"""提取学校栏目已核实的外部媒体正文，拒绝错误页与动态空壳。"""

import base64
import hashlib
import json
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote, urljoin, urlsplit
from zoneinfo import ZoneInfo

from lxml import etree


def _uint32(value):
    return value & 0xFFFFFFFF


def _xxtea_decrypt(payload, key):
    """奔腾融媒网页使用的 XXTEA 解密（Base64 密文、16 字节密钥）。"""
    def to_uint32(data, include_length):
        count = len(data) >> 2
        if len(data) & 3:
            count += 1
        values = [0] * (count + 1 if include_length else count)
        if include_length:
            values[count] = len(data)
        for index, byte in enumerate(data):
            values[index >> 2] |= byte << ((index & 3) << 3)
        return values

    def to_bytes(values, include_length):
        size = len(values) << 2
        if include_length:
            expected = values[-1]
            size -= 4
            if expected < size - 3 or expected > size:
                raise ValueError("XXTEA 填充长度无效")
            size = expected
        return bytes((values[index >> 2] >> ((index & 3) << 3)) & 0xFF for index in range(size))

    raw_key = key.encode("utf-8") if isinstance(key, str) else key
    raw_key = raw_key.ljust(16, b"\0")[:16]
    values = to_uint32(base64.b64decode(payload), False)
    keys = to_uint32(raw_key, False)
    if not values:
        raise ValueError("XXTEA 密文为空")
    length = len(values)
    tail = length - 1
    y = values[0]
    rounds = int(6 + 52 / length)
    total = _uint32(rounds * 0x9E3779B9)
    while total:
        e = (total >> 2) & 3
        for p in range(tail, 0, -1):
            z = values[p - 1]
            mixed = ((z >> 5 ^ (y << 2)) + (y >> 3 ^ (z << 4))) ^ ((total ^ y) + (keys[p & 3 ^ e] ^ z))
            values[p] = _uint32(values[p] - mixed)
            y = values[p]
        z = values[tail]
        mixed = ((z >> 5 ^ (y << 2)) + (y >> 3 ^ (z << 4))) ^ ((total ^ y) + (keys[e] ^ z))
        values[0] = _uint32(values[0] - mixed)
        y = values[0]
        total = _uint32(total - 0x9E3779B9)
    return to_bytes(values, True).decode("utf-8")


def validate_http_url(url):
    """校验 HTTP 协议、身份与端口，主机范围由调用方精确白名单控制。"""
    parsed = urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username
            or parsed.password or parsed.port not in (None, 80, 443)):
        raise ValueError("地址必须使用不含凭据的标准 HTTP 端口")
    return url


class ExternalContentExtractor:
    """复用采集 HTTP 会话、已核实入口及正式公开文章接口。"""

    API_HOSTS = {"api-app.people.cn", "api-bt.nmtv.cn", "dw.chinanews.com", "img-xhpfm.xinhuaxmt.com"}
    REDIRECT_HOSTS = {"m.dutenews.com", "t.m.youth.cn", "news.youth.cn", "www.youth.cn"}
    SPA_HOSTS = {"article.xuexi.cn"}
    RESOURCE_HOSTS = {
        "cdn2-app.people.cn", "cdnjdout.aikan.pdnews.cn", "cdnjdphoto.aikan.pdnews.cn",
        "gm-s01.gmdaily.cn", "img.dutenews.com", "mmecoa.qpic.cn", "mmbiz.qpic.cn",
        "mmbiz.qlogo.cn", "res.wx.qq.com", "player.v.news.cn", "rmrbcmsonline.peopleapp.com",
        "www.xinhuanet.com", "ys-newoss.xjmty.com", "zqb.cyol.com",
        "vodpub1.v.news.cn",
        "vdse.bdstatic.com", "t14.baidu.com", "univs-news-1256833609.file.myqcloud.com",
        "poss-videocloud.cns.com.cn", "image.cns.com.cn",
        "img-xhpfm.xinhuaxmt.com",
        "mediastorage.cnr.cn", "mediabluk.cnr.cn", "picture.cnr.cn", "www.cnr.cn",
        "pic.nmgnews.com.cn", "pic1.nmgnews.com.cn", "nginx-qcrm.0471tv.org.cn",
        "www.news.cn", "i2.chinanews.com.cn", "imgtopics.gmw.cn",
        "cfsn-2024upload.oss-cn-beijing.aliyuncs.com", "cyytcoss.nmgcyy.com.cn",
        "rmt.imu.edu.cn",
        "1500019606.vod2.myqcloud.com", "cdn-bt.nmtv.cn", "vodpub6.v.news.cn",
    }
    CONTENT_XPATHS = {
        "nginx-qcrm.0471tv.org.cn": ["//*[@id='content']"],
        "szb.northnews.cn": ["//*[@id='ozoom']"],
        "economy.gmw.cn": ["//*[@id='article_inbox']"],
        "news.gmw.cn": ["//*[@id='article_inbox']"],
        "topics.gmw.cn": ["//*[@id='article_inbox']"],
        "epaper.gmw.cn": ["//*[contains(concat(' ',normalize-space(@class),' '),' m-article-text ')]"],
        "www.imline.cn": ["//*[@id='picshow']"],
        "www.neac.gov.cn": ["//div[contains(concat(' ',normalize-space(@class),' '),' p3 ')]"],
        "www.rmzxw.com.cn": ["//*[@id='content']"],
        "www.cfsn.cn": ["//*[@class='content']"],
        "www.nmg.chinanews.com.cn": ["//*[contains(concat(' ',normalize-space(@class),' '),' news_content_content ')]"],
        "m.jyb.cn": ["//*[@id='content']"],
        "nm.cnr.cn": ["//*[contains(concat(' ',normalize-space(@class),' '),' article-body ')]"],
        "tnews.xjmty.com": ["//*[@id='content_size']", "//article"],
        "www.news.cn": ["//*[@id='detail']"],
        "www.peopleapp.com": ["//*[@id='newsContent']"],
        "wap.peopleapp.com": ["//*[@id='newsContent']"],
        "app2.gmdaily.cn": ["//*[contains(concat(' ',normalize-space(@class),' '),' article-content ')]"],
        "xj.people.com.cn": ["//*[contains(concat(' ',normalize-space(@class),' '),' rm_txt_con ')]"],
        "www.xj.chinanews.com.cn": ["//*[@id='cont_1_1_2']"],
        "vip.people.com.cn": ["//*[contains(concat(' ',normalize-space(@class),' '),' detailBody ')]"],
        "www.spp.gov.cn": ["//*[@id='fontzoom']"],
        "share.gmw.cn": ["//*[contains(concat(' ',normalize-space(@class),' '),' u-mainText ')]"],
        "difang.gmw.cn": ["//*[contains(concat(' ',normalize-space(@class),' '),' u-mainText ')]"],
        "www.cssn.cn": ["//*[contains(concat(' ',normalize-space(@class),' '),' TRS_Editor ')]"],
        "slstnews.xjtvs.com.cn": ["//*[contains(concat(' ',normalize-space(@class),' '),' zhengwen ')]"],
        "mk.haiwainet.cn": ["//*[contains(concat(' ',normalize-space(@class),' '),' mb-content ')]"],
        "edu.cctv.com": ["//*[@id='content_area']"],
        "m.dutenews.com": ["//*[contains(concat(' ',normalize-space(@class),' '),' article_cent ')]"],
        "dxs.moe.gov.cn": ["//*[@id='video1']"],
    }
    GENERIC_CONTENT_XPATHS = [
        "//*[contains(concat(' ',normalize-space(@class),' '),' v_news_content ')]",
        "//*[@id='Content' or @id='content' or @id='articleContent' or @id='article_content' or @id='p_content' "
        "or @id='contentText' or @id='newsContent' or @id='detail' or @id='article-content']",
        "//*[contains(concat(' ',normalize-space(@class),' '),' article-content ') "
        "or contains(concat(' ',normalize-space(@class),' '),' article_content ') "
        "or contains(concat(' ',normalize-space(@class),' '),' article-con ') "
        "or contains(concat(' ',normalize-space(@class),' '),' article_text ') "
        "or contains(concat(' ',normalize-space(@class),' '),' rm_txt_con ')]",
        "//article",
    ]

    def __init__(self, session, allowed_hosts):
        self.session = session
        self.allowed_hosts = set(allowed_hosts)

    def _get(self, url, api=False, headers=None, params=None):
        """每次跳转重新检查精确来源白名单，禁用请求库自动跳转。"""
        allowed = self.allowed_hosts | self.REDIRECT_HOSTS | (self.API_HOSTS if api else set())
        for attempt in range(6):
            if urlsplit(url).hostname not in allowed:
                raise ValueError("外媒重定向到未经核实的来源：" + str(urlsplit(url).hostname))
            validate_http_url(url)
            request_headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Cache-Control": "max-age=0",
                "Connection": "keep-alive",
            }
            if api:
                request_headers["Accept"] = "application/json, text/plain, */*"
            else:
                request_headers.update({
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                              "image/avif,image/webp,image/apng,*/*;q=0.8",
                    "Upgrade-Insecure-Requests": "1",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "same-origin",
                    "Sec-Fetch-User": "?1",
                })
            request_headers.update(headers or {})
            response = self.session.get(url, timeout=(10, 60), allow_redirects=False,
                                        headers=request_headers, params=params)
            response.raise_for_status()
            if not 300 <= response.status_code < 400:
                return response
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise ValueError("外媒重定向缺少目标地址")
            url = urljoin(url, location)
        raise ValueError("外媒重定向次数过多")

    @staticmethod
    def _date(value):
        text = str(value or "").strip()
        if re.fullmatch(r"\d{13}", text):
            from datetime import datetime
            return datetime.fromtimestamp(int(text) / 1000, ZoneInfo("Asia/Shanghai")).date().isoformat()
        if re.fullmatch(r"\d{10}", text):
            from datetime import datetime
            return datetime.fromtimestamp(int(text), ZoneInfo("Asia/Shanghai")).date().isoformat()
        match = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", text)
        if not match:
            return None
        from datetime import date
        return date(*(int(item) for item in match.groups())).isoformat()

    @staticmethod
    def _text(node):
        return "".join(node.itertext()).strip()

    @classmethod
    def _meaningful(cls, node):
        if node.tag == "video" and (node.get("src") or node.xpath("./source/@src")):
            return True
        text = "".join(node.xpath(".//text()[not(ancestor::script) and not(ancestor::style)]")).strip()
        linked = "".join(node.xpath(".//a//text()")).strip()
        playable = node.xpath(".//video[@src]|.//audio[@src]|.//*[@video_src]")
        media = node.xpath(".//img[@src or @data-src]")
        return ((len(text) >= 80 and len(linked) < len(text) * 0.5)
                or bool(playable)
                or (len(text) >= 20 and len(media) >= 1))

    def _people_api(self, url):
        match = re.fullmatch(r"/h5/detail/(?:normal|video)/(\d+)", urlsplit(url).path)
        if not match:
            raise ValueError("人民网客户端文章地址格式未适配")
        response = self._get("https://api-app.people.cn/api/v2/articles/detail/" + match.group(1), api=True,
                             headers={"Referer": url, "Accept": "application/json"})
        try:
            data = response.json()
        finally:
            response.close()
        item = data.get("item")
        if data.get("code") != 0 or not isinstance(item, dict):
            raise ValueError("人民网公开文章接口未返回有效正文")
        content = item.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("人民网公开接口正文为空，不能只归档文章摘要")
        return {"title": str(item.get("title") or "").strip(),
                "release_time": self._date(item.get("date") or item.get("onlineTime")),
                "source": str(item.get("source") or "人民网"), "content_html": content,
                "source_kind": "external", "resolved_url": url}

    def _chinanews_api(self, url):
        """复用移动端公开脚本的正文 JSON 接口及实际版本请求头。"""
        match = re.fullmatch(r"/wap/detail/(chs|cht)/(?:zw|zwsp|sp|paike)/([A-Za-z0-9]+)\.shtml", urlsplit(url).path)
        if not match:
            raise ValueError("中新网移动文章地址尚未适配")
        language, article_id = match.groups()
        api = "https://dw.chinanews.com/cns/app/v1/wapDetail/content/" + article_id + ".json?language=" + language
        response = self._get(api, api=True, headers={"Content-Type": "application/json", "version_chinanews": "7.6.7"})
        try:
            data = response.json()
        finally:
            response.close()
        item = data.get("data")
        if data.get("msgcode") != 0 or not isinstance(item, dict) or str(item.get("id")) != article_id:
            raise ValueError("中新网公开接口未返回当前文章正文")
        title = str(item.get("title") or "").strip()
        content = item.get("content")
        if not title or not isinstance(content, str) or not content.strip():
            raise ValueError("中新网公开接口缺少标题或完整正文")
        wrapper = etree.Element("div")
        fragment = etree.HTML(content)
        body = fragment.find("body") if fragment is not None else None
        if body is None:
            raise ValueError("中新网公开接口正文不是有效 HTML")
        wrapper.text = body.text
        for node in list(body):
            wrapper.append(node)
        if item.get("video"):
            video = etree.SubElement(wrapper, "video", src=str(item["video"]), controls="controls")
            if item.get("picture"):
                video.set("poster", str(item["picture"]))
        return {"title": title, "release_time": self._date(item.get("pubtime")),
                "source": str(item.get("source") or "中国新闻网"), "author": str(item.get("author") or ""),
                "content_html": etree.tostring(wrapper, encoding="unicode", method="html"),
                "source_kind": "external", "resolved_url": url}

    def _xinhua_json(self, url):
        """沿用分享页公开脚本的日期换算和正文 JSON 地址，并核对记录身份。"""
        parsed = urlsplit(url)
        match = re.fullmatch(r"/vh512/share/(\d+)", parsed.path)
        dates = parse_qs(parsed.query).get("d", [])
        if not match or len(dates) != 1 or not re.fullmatch(r"[0-9a-fA-F]{1,8}", dates[0]):
            raise ValueError("新华社分享地址缺少有效文章编号或日期参数")
        date_text = str(int(dates[0], 16))
        if len(date_text) != 8:
            raise ValueError("新华社分享日期参数格式不正确")
        published_day = datetime.strptime(date_text, "%Y%m%d").date()
        article_id = match.group(1)
        date_path = f"{published_day.year}/{published_day.month}/{published_day.day}"
        api = f"https://img-xhpfm.xinhuaxmt.com/json/detail/{date_path}/{article_id}.json"
        response = self._get(api, api=True, headers={"Referer": url})
        try:
            data = response.json()
        finally:
            response.close()
        if not isinstance(data, dict) or str(data.get("code")) != "0":
            raise ValueError("新华社公开 JSON 未返回有效文章数据")
        item = data.get("data")
        if isinstance(item, str):
            item = json.loads(item)
        if not isinstance(item, dict) or str(item.get("id")) != article_id:
            raise ValueError("新华社公开 JSON 的记录编号与分享地址不一致")
        title = str(item.get("topic") or "").strip()
        content = item.get("content")
        if not title or not isinstance(content, str) or not content.strip():
            raise ValueError("新华社公开 JSON 缺少标题或完整正文")
        body = etree.HTML(content)
        if body is None or not self._meaningful(body):
            raise ValueError("新华社公开 JSON 正文为空或只包含提示信息")
        return {"title": title, "release_time": self._date(item.get("releasedate")),
                "source": str(item.get("docSource") or "新华社"), "content_html": content,
                "source_kind": "external", "resolved_url": url}

    def _cnr_api(self, url):
        """复用央广网分享页公开接口，并将 m3u8 媒体还原为同源直链文件。"""
        parameters = parse_qs(urlsplit(url).query)
        ids = parameters.get("id", [])
        if len(ids) != 1 or not ids[0].isdigit():
            raise ValueError("央广网分享地址缺少有效文章编号")
        article_id = ids[0]
        params = {"id": article_id}
        if parameters.get("ui"):
            params["ui"] = parameters["ui"][0]
        response = self._get("https://apicnrapp.cnr.cn/api/h5news", api=True,
                             headers={"appName": "ygw", "accessToken": "", "Referer": url},
                             params=params)
        try:
            data = response.json()
        finally:
            response.close()
        if not isinstance(data, dict) or str(data.get("code")) != "200":
            raise ValueError("央广网公开接口未返回有效文章数据")
        categories = (data.get("data") or {}).get("categories")
        if not isinstance(categories, list) or not categories:
            raise ValueError("央广网公开接口缺少文章栏目数据")
        details = categories[0].get("detail") if isinstance(categories[0], dict) else None
        if not isinstance(details, list) or not details:
            raise ValueError("央广网公开接口缺少文章正文")
        item = details[0]
        if not isinstance(item, dict) or str(item.get("id")) != article_id:
            raise ValueError("央广网公开接口记录编号与分享地址不一致")
        title = str(item.get("name") or item.get("other_info27") or "").strip()
        content = item.get("newsContent")
        if not title or not isinstance(content, str) or not content.strip():
            raise ValueError("央广网公开接口缺少标题或完整正文")

        def direct_media(match):
            address = match.group(0)
            suffix = ".mp4" if "/video/" in address else ".mp3"
            return address.replace(".m3u8", suffix)

        content = re.sub(r"https?://[^\s\"']+\.m3u8[^\s\"']*", direct_media, content)
        return {"title": title, "release_time": self._date(item.get("other_info38") or item.get("other_info33")),
                "source": str(item.get("other_info1") or "央广网"), "content_html": content,
                "source_kind": "external", "resolved_url": url}

    def _nmtv_api(self, url):
        """读取奔腾融媒公开文章接口，接口正文经站点自有 XXTEA 密钥解密。"""
        parameters = parse_qs(urlsplit(url).query)
        ids = parameters.get("contentId") or parameters.get("id") or []
        if len(ids) != 1 or not ids[0].isdigit():
            raise ValueError("奔腾融媒地址缺少有效文章编号")
        article_id = ids[0]
        endpoint = "video" if urlsplit(url).path.startswith("/video") else "article"
        response = self._get(f"https://api-bt.nmtv.cn/detail/{endpoint}/{article_id}", api=True,
                             headers={"Referer": url, "Client-Type": "wechat"},
                             params={"backend": "false"})
        try:
            raw = response.text.strip()
        finally:
            response.close()
        payload = json.loads(raw) if raw.startswith('"') else raw
        try:
            data = json.loads(_xxtea_decrypt(payload, "5b28bae827e651b3"))
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("奔腾融媒公开接口返回数据无法解密") from exc
        if str(data.get("code")) != "0" or not isinstance(data.get("data"), dict):
            raise ValueError("奔腾融媒公开接口未返回有效文章数据")
        item = data["data"]
        if str(item.get("id")) != article_id:
            raise ValueError("奔腾融媒公开接口记录编号与分享地址不一致")
        title = str(item.get("title") or "").strip()
        content = (item.get("data") or {}).get("content") if isinstance(item.get("data"), dict) else None
        video = (item.get("data") or {}).get("url") if isinstance(item.get("data"), dict) else None
        if not title:
            raise ValueError("奔腾融媒公开接口缺少标题")
        if not isinstance(content, str) or not content.strip():
            if not video:
                raise ValueError("奔腾融媒公开接口缺少正文或视频地址")
            wrapper = etree.Element("div")
            etree.SubElement(wrapper, "video", src=str(video), controls="controls")
            content = etree.tostring(wrapper, encoding="unicode", method="html")
        return {"title": title, "release_time": self._date(item.get("publishTime")),
                "source": str(item.get("source") or (item.get("author") or {}).get("name") or "奔腾融媒"),
                "content_html": content, "source_kind": "external", "resolved_url": url}

    def _xjmty_api(self, url):
        """复用眼界新闻公开 H5 的文章接口、请求参数与客户端签名规则。"""
        route = urlsplit(url).fragment
        route_path, separator, query = route.partition("?")
        parameters = parse_qs(query)
        if (not separator or route_path != "/pages/detail/articleDetail"
                or len(parameters.get("id", [])) != 1 or len(parameters.get("siteid", [])) != 1):
            raise ValueError("眼界新闻地址缺少有效文章路由及站点编号")
        article_id, site_id = parameters["id"][0], parameters["siteid"][0]
        if not article_id.isdigit() or not site_id.isdigit():
            raise ValueError("眼界新闻文章编号及站点编号必须为数字")
        response = self._get("https://xm-app.xjmty.com/h5/")
        try:
            html = etree.HTML(response.content)
        finally:
            response.close()
        if html is None:
            raise ValueError("眼界新闻 H5 未返回有效页面")
        scripts = {urljoin("https://xm-app.xjmty.com/h5/", value) for value in html.xpath("//script/@src")}
        scripts = [value for value in scripts if urlsplit(value).hostname == "xm-app.xjmty.com"
                   and re.fullmatch(r"/h5/static/js/index\.[a-fA-F0-9]+\.js", urlsplit(value).path)]
        if len(scripts) != 1:
            raise ValueError("眼界新闻 H5 缺少唯一正式入口脚本")
        response = self._get(scripts[0])
        try:
            # 此值属于源站公开客户端协议，只在内存中使用，不落入现场配置及日志。
            signing_values = re.findall(r"APP_SECRET\s*[:=]\s*['\"]([A-Za-z0-9]{16,128})['\"]", response.text)
        finally:
            response.close()
        if len(set(signing_values)) != 1:
            raise ValueError("眼界新闻公开客户端签名规则已变化，需重新核实")
        request_data = {"cid": article_id, "siteid": site_id, "timestamp": str(int(time.time())),
                        "uniqueid": str(100000000 + secrets.randbelow(100000001))}
        encoded = "&".join(key + "=" + quote(value, safe="~!*'()-._")
                           for key, value in sorted(request_data.items()))
        signature = hashlib.md5((encoded + signing_values[0]).encode("utf-8")).hexdigest()
        api = "https://xm-app.xjmty.com/appapi/news/article"
        validate_http_url(api)
        response = self.session.post(api, data=request_data, timeout=(10, 60), allow_redirects=False, headers={
            "APPKEY": "xinjiang", "SIGN": signature, "Referer": "https://xm-app.xjmty.com/h5/",
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "User-Agent": "Mozilla/5.0",
        })
        try:
            response.raise_for_status()
            if 300 <= response.status_code < 400:
                raise ValueError("眼界新闻文章接口发生未经核实的重定向")
            item = response.json()
        finally:
            response.close()
        if (not isinstance(item, dict) or item.get("error_code") != 0
                or str(item.get("contentid")) != article_id or str(item.get("siteid")) != site_id):
            raise ValueError("眼界新闻公开接口未返回当前站点的对应文章")
        title = str(item.get("title") or "").strip()
        content = (item.get("extend") or {}).get("content")
        if not title or not isinstance(content, str) or not content.strip():
            raise ValueError("眼界新闻公开接口缺少标题或完整正文")
        body = etree.HTML(content)
        if body is None or not self._meaningful(body):
            raise ValueError("眼界新闻公开接口正文为空或只包含提示信息")
        published = datetime.fromtimestamp(int(item["published"]), timezone(timedelta(hours=8))).date().isoformat()
        return {"title": title, "release_time": published,
                "source": str(item.get("source_title") or "眼界新闻"), "content_html": content,
                "source_kind": "external", "resolved_url": url}

    @classmethod
    def _chinanews_video(cls, html, url):
        """读取视频页自身 options.source 的高清直链，不混入推荐或广告视频。"""
        descriptions = html.xpath("//*[contains(concat(' ',normalize-space(@class),' '),' content_desc ')]")
        titles = html.xpath("//*[contains(concat(' ',normalize-space(@class),' '),' content_title ')]"
                            "/*[contains(concat(' ',normalize-space(@class),' '),' title ')]")
        if len(descriptions) != 1 or len(titles) != 1:
            return None
        script = "\n".join(html.xpath("//script[not(@src)]/text()"))
        addresses = re.findall(r"\bsource\s*:\s*['\"](https://poss-videocloud\.cns\.com\.cn/[^'\"]+\.mp4)['\"]", script)
        if len(set(addresses)) != 1:
            raise ValueError("中新网视频页未提供唯一的正式 MP4 播放源")
        wrapper = etree.Element("div")
        video = etree.SubElement(wrapper, "video", src=addresses[0], controls="controls")
        posters = re.findall(r"addVariable\(\s*['\"]vsimg['\"]\s*,\s*['\"](https://poss-videocloud\.cns\.com\.cn/[^'\"]+)['\"]", script)
        if len(set(posters)) == 1:
            video.set("poster", posters[0])
        wrapper.append(descriptions[0])
        metadata = " ".join(html.xpath("//*[contains(concat(' ',normalize-space(@class),' '),' content_title ')]//text()"))
        return {"title": cls._text(titles[0]), "release_time": cls._date(metadata), "source": "中国新闻网",
                "content_html": etree.tostring(wrapper, encoding="unicode", method="html"),
                "source_kind": "external", "resolved_url": url}

    @classmethod
    def _peopleapp_state(cls, html):
        values = html.xpath('//script[@id="__NUXT_DATA__"]/text()')
        if len(values) != 1:
            return None
        try:
            state = json.loads(values[0])
        except ValueError:
            raise ValueError("人民日报文章状态不是有效 JSON") from None
        if not isinstance(state, list):
            return None

        def dereference(value):
            return state[value] if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < len(state) else None

        records = [item for item in state if isinstance(item, dict)
                   and "newsTitle" in item and "newsContent" in item]
        if len(records) != 1:
            return None
        record = records[0]
        title = dereference(record["newsTitle"])
        content = dereference(record["newsContent"])
        wrapper = etree.Element("div")
        if isinstance(content, str) and content.strip():
            fragment = etree.HTML(content)
            for node in list(fragment.find("body")):
                wrapper.append(node)
        videos = dereference(record.get("videoInfo"))
        if isinstance(videos, list):
            for reference in videos:
                info = dereference(reference)
                if not isinstance(info, dict) or "videoUrl" not in info:
                    continue
                address = dereference(info["videoUrl"])
                if isinstance(address, str) and re.search(r"\.mp4(?:\?|$)", address, re.I):
                    video = etree.SubElement(wrapper, "video", src=address, controls="controls")
                    poster = dereference(record.get("firstFrameImageUri"))
                    if isinstance(poster, str) and poster:
                        video.set("poster", poster)
                elif address:
                    raise ValueError("人民日报媒体不是可离线归档的 MP4 直链")
        if not len(wrapper) and not wrapper.text:
            return None
        return {"title": str(title or "").strip(),
                "release_time": cls._date(dereference(record.get("publishTime"))),
                "source": str(dereference(record.get("newsSourceName")) or "人民日报"),
                "content_html": etree.tostring(wrapper, encoding="unicode", method="html")}

    @classmethod
    def _baidu_video_state(cls, html, url):
        """读取视频原页公开 JSON 中的真实播放地址，保留其签名及封面。"""
        records = []
        for value in html.xpath('//script[@type="application/json" and starts-with(@id,"atom-data-")]/text()'):
            try:
                state = json.loads(value)
            except ValueError:
                continue
            data = state.get("data") if isinstance(state, dict) else None
            if isinstance(data, dict) and data.get("url") and data.get("title"):
                records.append(data)
        if len(records) != 1:
            return None
        record = records[0]
        address = urljoin(url, str(record["url"]))
        if urlsplit(address).hostname != "vdse.bdstatic.com" or not re.search(r"\.mp4(?:\?|$)", address, re.I):
            raise ValueError("百度视频状态未返回已核实的 MP4 播放地址")
        wrapper = etree.Element("div")
        video = etree.SubElement(wrapper, "video", src=address, controls="controls")
        poster = record.get("poster")
        if isinstance(poster, str) and poster:
            video.set("poster", urljoin(url, poster))
        return {"title": str(record["title"]).strip(), "release_time": cls._date(record.get("publishTime")),
                "source": "央视网", "content_html": etree.tostring(wrapper, encoding="unicode", method="html")}

    @classmethod
    def _photo_gallery_content(cls, html):
        """保留图库公开展示的组图和图片说明，不收录下载、购买及登录界面。"""
        galleries = html.xpath('//*[@id="top_img_slider"]')
        if len(galleries) != 1:
            return None
        gallery = galleries[0]
        wrapper = etree.Element("div")
        for node in gallery.xpath('.//span[contains(concat(" ",normalize-space(@class)," ")," photo-explain ") '
                                  'or contains(concat(" ",normalize-space(@class)," ")," zutu-explain ")]'):
            text = cls._text(node)
            if text:
                etree.SubElement(wrapper, "p").text = text
        for node in gallery.xpath('.//img[@src]'):
            image = etree.SubElement(wrapper, "img", src=node.get("src"))
            if node.get("alt"):
                image.set("alt", node.get("alt"))
        return wrapper if cls._meaningful(wrapper) else None

    def _cyy_api(self, url):
        """读取草原云公开文章接口，兼容 H5 哈希路由中的 id 参数。"""
        parsed = urlsplit(url)
        parameters = parse_qs(parsed.fragment.partition("?")[2] or parsed.query)
        ids = parameters.get("id", [])
        if len(ids) != 1 or not ids[0].isdigit():
            raise ValueError("草原云地址缺少有效文章编号")
        article_id = ids[0]
        response = self._get("https://cyy.nmgcyy.com.cn/fcinformation/information/informationInfoFront",
                             headers={"Referer": url}, params={"information_id": article_id})
        try:
            data = response.json()
        finally:
            response.close()
        item = data.get("data") if isinstance(data, dict) else None
        if not isinstance(data, dict) or data.get("code") != 200 or not isinstance(item, dict):
            raise ValueError("草原云公开接口未返回有效文章数据")
        if str(item.get("information_id")) != article_id:
            raise ValueError("草原云公开接口记录编号与分享地址不一致")
        title = str(item.get("information_title") or "").strip()
        content = item.get("content")
        if not title or not isinstance(content, str) or not content.strip():
            raise ValueError("草原云公开接口缺少标题或完整正文")
        return {"title": title, "release_time": self._date(item.get("state_time")),
                "source": str(item.get("resource") or "草原云"), "content_html": content,
                "source_kind": "external", "resolved_url": url}

    def _render_page(self, url):
        """对必须执行脚本的公开页面使用镜像内 Chromium 渲染后提取正文。"""
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            except Exception:
                browser = playwright.chromium.launch(headless=True, channel="msedge")
            try:
                context = browser.new_context(
                    user_agent="Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                               "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36",
                    locale="zh-CN", viewport={"width": 420, "height": 900})
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(3500)
                html = etree.HTML(page.content())
                return html, page.url
            finally:
                browser.close()

    def extract_content(self, url):
        """优先复用源站正式正文容器和公开文章数据，不采集首页或推荐摘要。"""
        host = urlsplit(url).hostname
        if host == "app.people.cn":
            return self._people_api(url)
        if host == "m.chinanews.com":
            return self._chinanews_api(url)
        if host == "h.xinhuaxmt.com":
            return self._xinhua_json(url)
        if host == "apicnrapp.cnr.cn":
            return self._cnr_api(url)
        if host == "www.nmtv.cn" or host == "m-bt.nmtv.cn":
            return self._nmtv_api(url)
        if host == "mp.weixinbridge.com":
            targets = parse_qs(urlsplit(url).query).get("url", [])
            if len(targets) != 1 or urlsplit(targets[0]).hostname not in self.allowed_hosts:
                raise ValueError("公众号中转地址指向未经核实的来源")
            return self.extract_content(targets[0])
        if host == "xm-app.xjmty.com":
            return self._xjmty_api(url)
        if host == "cyy.nmgcyy.com.cn":
            return self._cyy_api(url)
        if host in self.SPA_HOSTS:
            html, final_url = self._render_page(url)
        else:
            response = self._get(url)
            try:
                content = response.content
                final_url = response.url
                try:
                    text = content.decode("utf-8-sig")
                except UnicodeDecodeError:
                    text = content.decode("gb18030", "replace")
                html = etree.HTML(text)
            finally:
                response.close()
        if html is None:
            raise ValueError("外媒未返回有效 HTML")
        host = urlsplit(final_url).hostname
        if host == "www.chinanews.com.cn" and "/shipin/" in urlsplit(final_url).path:
            video_article = self._chinanews_video(html, final_url)
            if video_article:
                return video_article
        if host == "m.baidu.com":
            state_article = self._baidu_video_state(html, final_url)
            if state_article:
                return {**state_article, "source_kind": "external", "resolved_url": final_url}
        if host in {"www.peopleapp.com", "wap.peopleapp.com"}:
            state_article = self._peopleapp_state(html)
            if state_article:
                return {**state_article, "source_kind": "external", "resolved_url": final_url}
        body = self._photo_gallery_content(html) if host == "www.asianewsphoto.com" else None
        for xpath in self.CONTENT_XPATHS.get(host, []) + self.GENERIC_CONTENT_XPATHS:
            if body is not None:
                break
            candidates = html.xpath(xpath)
            usable = [node for node in candidates if self._meaningful(node)]
            if len(usable) == 1:
                body = usable[0]
                break
        if body is None:
            raise ValueError("外媒缺少可验证的完整正文；可能失效、需要脚本加载或受访问限制")
        title = ""
        for xpath in ("//meta[@property='og:title']/@content", "//*[@id='NewsArticleTitle']",
                      "//*[@data-content-id and contains(concat(' ',normalize-space(@class),' '),' title ')]",
                      "//*[contains(concat(' ',normalize-space(@class),' '),' article-title ')]",
                      "//p[contains(concat(' ',normalize-space(@class),' '),' BSHARE_TEXT ')]",
                      "//h1", "//title"):
            candidates = html.xpath(xpath)
            if len(candidates) == 1:
                title = self._text(candidates[0]) if isinstance(candidates[0], etree._Element) else str(candidates[0]).strip()
                if title:
                    break
        if not title:
            raise ValueError("外媒缺少唯一文章标题")
        published = None
        dates = html.xpath("//meta[contains(translate(@name,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'pub') "
                           "or @property='article:published_time']/@content")
        dates += html.xpath("//time/@datetime|//time//text()")
        for value in dates:
            published = self._date(value)
            if published:
                break
        if not published:
            # 仅用于保留可核实原文日期，采集范围优先使用学校栏目上架日期。
            published = self._date(" ".join(html.xpath("//body//text()[not(ancestor::script) and not(ancestor::style)]")))
        return {"title": title, "release_time": published, "source": host,
                "content_html": etree.tostring(body, encoding="unicode", method="html"),
                "source_kind": "external", "resolved_url": final_url}
