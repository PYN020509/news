import asyncio
import base64
import hashlib
import html as html_text
import json
import logging
import mimetypes
import os
import re
from datetime import date, datetime
from pathlib import Path
from urllib.parse import unquote, unquote_to_bytes, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import requests
from lxml import etree
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ConfigManager import config_manager
from ExternalContentExtractor import ExternalContentExtractor, validate_http_url
from WeChatContentExtractor import WeChatContentExtractor
import SqlClient


logger = logging.getLogger(__name__)
session = requests.Session()
session.headers.update({"User-Agent": "IMU-ArchiveCollector/1.0", "Accept": "*/*"})
session.verify = os.getenv("NEWS_VERIFY_TLS", "true").lower() not in ("false", "0", "no")
adapter = HTTPAdapter(max_retries=Retry(
    total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504], allowed_methods=["GET"],
))
session.mount("https://", adapter)
session.mount("http://", adapter)
CSS_URL = re.compile(r"url\(\s*(?:(['\"])(.*?)\1|([^)]*))\s*\)", re.I | re.S)
DOCUMENT_SUFFIXES = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".rar", ".7z", ".txt"}


def safe_get(url, max_retries=3, **kwargs):
    """复用连接池；关闭自动重定向，逐次核验资源地址。"""
    timeout = kwargs.pop("timeout", (10, 60))
    response = session.get(url, timeout=timeout, allow_redirects=False, **kwargs)
    response.raise_for_status()
    return response


def _publication_date(value):
    """只接受真实发布日期，不能用采集日期代替。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    match = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", str(value or ""))
    if not match:
        raise ValueError("文章发布日期缺失或格式不正确")
    return date(*(int(part) for part in match.groups()))


class Cl:
    """读取内蒙古大学及其栏目直链公众号、外媒文章，全部资源完成后才入库。"""

    @staticmethod
    def _request_article(url, config):
        """只请求栏目已发现的站内详情或公众号文章。"""
        if WeChatContentExtractor.is_wechat_url(url):
            article = WeChatContentExtractor(session).extract_content(url)
            if article.get("error"):
                raise ValueError(article["error"])
            article[config["date_field"]] = article["date"]
            return article
        parsed = urlsplit(url)
        if parsed.hostname in config.get("external_hosts", ()):
            return ExternalContentExtractor(session, config["external_hosts"]).extract_content(url)
        expected = urlsplit(config["base_domain"])
        prefixes = config.get("valid_url_patterns", [])
        if (parsed.scheme != "https" or parsed.netloc != expected.netloc
                or not re.fullmatch(r"/info/\d+/\d+\.htm", parsed.path)
                or (prefixes and not any(url.startswith(prefix) for prefix in prefixes))):
            raise ValueError("详情地址不属于配置的内蒙古大学栏目")
        response = safe_get(url, headers={"Referer": config["base_url"]})
        try:
            if 300 <= response.status_code < 400:
                raise ValueError("详情发生重定向，需重新核对原始栏目链接")
            return Cl._parse_article(response.content.decode("utf-8-sig"), config, url)
        finally:
            response.close()

    @staticmethod
    def _parse_article(content, config, url):
        """解析标题、信息日期、正文及正文以外的正式附件。"""
        html = etree.HTML(content)
        if html is None:
            raise ValueError("详情未返回有效 HTML")
        titles = html.xpath(config["title_xpath"])
        if len(titles) != 1:
            raise ValueError("详情缺少唯一新闻标题")
        title = "".join(titles[0].itertext()).strip()
        if not title:
            raise ValueError("文章标题为空")
        article = {"id": Path(urlsplit(url).path).stem, "title": title, "source_kind": "imu"}
        fields = {"信息日期": config["date_field"], "发布日期": config["date_field"],
                  "作者": "author", "来源": "source", "编辑": "editor"}
        metadata_xpath = config.get("metadata_xpath")
        for node in (html.xpath(metadata_xpath) if metadata_xpath else []):
            value = "".join(node.itertext()).strip()
            match = re.match(r"^(信息日期|发布日期|作者|来源|编辑)\s*[：:]\s*(.*)$", value, re.S)
            if match:
                name, value = match.groups()
                field = fields[name]
                if field in article:
                    raise ValueError("详情元信息重复：" + name)
                article[field] = value.strip()
        if article.get(config["date_field"]):
            article[config["date_field"]] = _publication_date(article[config["date_field"]]).isoformat()
        elif not config.get("detail_date_optional"):
            raise ValueError("详情缺少发布日期")
        bodies = []
        for xpath in config["content_xpath"]:
            bodies = html.xpath(xpath)
            if bodies:
                break
        # 部分历史页面重复嵌套同名容器，只保留最外层正文，避免误判为多篇正文。
        if len(bodies) > 1:
            bodies = [node for node in bodies
                      if not any(other is not node and other in node.iterancestors() for other in bodies)]
        if len(bodies) != 1:
            raise ValueError("详情缺少唯一新闻正文")
        article["content_html"] = etree.tostring(bodies[0], encoding="unicode", method="html")
        article["attachments"] = [
            {"url": anchor.get("href"), "name": "".join(anchor.itertext()).strip()}
            for anchor in html.xpath('//a[contains(@href,"/system/_content/download.jsp")]')
        ]
        return article

    @staticmethod
    def _prepare_body(content_html):
        """保留有效富文本，将站内脚本视频转换为明确的媒体节点。"""
        html = etree.HTML(content_html)
        if html is None:
            raise ValueError("文章正文不是有效 HTML")
        for script in html.xpath('//script[@name="_videourl"]'):
            value = script.get("vurl")
            if not value:
                raise ValueError("站内视频脚本缺少 vurl，不能标记资源完整")
            video = etree.Element("video", src=value, controls="controls")
            script.getparent().replace(script, video)
        for frame in html.xpath("//iframe"):
            if frame.get("video_src"):
                video = etree.Element("video", src=frame.get("video_src"), controls="controls")
                frame.getparent().replace(frame, video)
            elif frame.get("data-mpvid") or "video_player_tmpl" in (frame.get("data-src") or ""):
                # 微信公众号视频无法直接导出 MP4，保留封面和原始播放入口，正文仍可离线阅读。
                wrapper = etree.Element("div", attrib={"class": "wechat-video-link"})
                cover = frame.get("data-cover")
                if cover:
                    etree.SubElement(wrapper, "img", src=html_text.unescape(unquote(cover)), alt="视频封面")
                link = etree.SubElement(wrapper, "a", href=frame.get("data-src") or "#")
                link.text = "微信视频"
                frame.getparent().replace(frame, wrapper)
            elif not (frame.get("src") or frame.get("data-src")) and not "".join(frame.itertext()).strip():
                # 新华网纠错区包含无内容、无地址的布局框，不属于新闻媒体资源。
                frame.getparent().remove(frame)
        for node in html.xpath("//*[@video_src]"):
            video = etree.Element("video", src=node.get("video_src"), controls="controls")
            if node.get("poster"):
                video.set("poster", node.get("poster"))
            node.getparent().replace(node, video)
        if html.xpath("//iframe|//embed|//object|//mpvoice|//qqmusic|//mp-video|//mpvideo"):
            raise ValueError("正文含尚不支持离线归档的嵌入媒体，需补充直链后重试")
        for node in html.xpath("//script|//noscript|//link|//base|//meta"):
            node.getparent().remove(node)
        for node in html.iter():
            for name in list(node.attrib):
                if name.lower().startswith("on"):
                    del node.attrib[name]
        return html

    @staticmethod
    def Collect_dea(url, category, list_title=None, list_date=None, article_data=None,
                    start_date=None, end_date=None):
        """正文、图片、媒体、附件及 PDF 全部成功后才登记新闻记录。"""
        try:
            config = config_manager.get_category_config(category)
            if not config:
                raise ValueError("未配置的栏目：" + category)
            article = Cl._request_article(url, config)
            original_value = article.get(config["date_field"])
            original_published = _publication_date(original_value) if original_value else None
            if (article.get("source_kind") == "imu" and list_date and original_published is not None
                    and original_published != _publication_date(list_date)):
                raise ValueError("站内列表与详情的发布日期不一致，需重新扫描")
            # 有列表日期时沿用学校的栏目上架日期，原文发表日期另行保留。
            published = _publication_date(list_date) if list_date else original_published
            if published is None:
                raise ValueError("文章发布日期缺失，列表和详情均未提供")
            first = _publication_date(start_date) if start_date else None
            last = _publication_date(end_date) if end_date else None
            if (first and published < first) or (last and published > last):
                return {"success": True, "skipped": True}
            title = str(article.get("title") or list_title or "").strip()
            if not title:
                raise ValueError("文章标题为空")
            source_html = str(article.get("content_html") or "")
            html = Cl._prepare_body(source_html)
            attachments = Cl._attachment_items(article.get("attachments"))
            text = "\n".join(part.strip() for part in html.xpath("//body//text()")
                             if part.strip() and not (
                                 isinstance(part.getparent().tag, str)
                                 and part.getparent().tag.lower() == "style"))
            if not text and not attachments and not html.xpath("//img|//video|//audio|//*[local-name()='image']"):
                raise ValueError("文章正文及附件均为空")
            # 目录名使用 17 位北京时间戳（精确到毫秒，纯数字），避免长哈希目录。
            directory_stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d%H%M%S%f")[:17]
            article_dir = (Path(os.getenv("NEWS_DATA_DIR", "/var/lib/news/data"))
                           / os.getenv("NEWS_SITE_ID", "imu") / category / str(published.year)
                           / directory_stamp)
            article_dir.mkdir(parents=True, exist_ok=True)
            assets = []
            resource_page = article.get("resolved_url") or url
            images = Cl._save_images(html, article_dir, title, category, resource_page, assets)
            videos = Cl._save_videos(html, article_dir, title, category, resource_page, assets)
            documents = Cl._save_attachments(attachments, html, article_dir, resource_page, assets)
            Cl._write_archived_html(html, article_dir / "content.html", title, published.isoformat(), url)
            Cl._write_file(article_dir / "assets.json", json.dumps(
                assets, ensure_ascii=False, indent=2,
            ).encode("utf-8"))
            if os.getenv("NEWS_PDF_ENABLED", "true").lower() not in ("false", "0", "no"):
                pdf_path = Cl._generate_pdf(url, article_dir, title)
                if not pdf_path:
                    raise RuntimeError("PDF 生成失败，文章未标记为采集成功")
                documents.insert(0, {title + ".pdf": pdf_path})
            payload = {
                "网站名称": config["site_name"], "网站域名": config["base_domain"],
                "网址": url, "所属栏目": category, "标题": title,
                "发布时间": published.isoformat(), "年度": str(published.year),
                "分类号": config["classification"], "所属栏目编号": config["category_code"],
                "来源": str(article.get("source") or ""),
                "作者": str(article.get("author") or ""), "编辑": str(article.get("editor") or ""),
                "具体新闻内容": text, "摘要": text[:500], "采集人": "档案馆",
                "采集时间": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S"),
                "来源链接": url if article.get("source_kind") in {"wechat", "external"} else "",
                "原文发表日期": original_published.isoformat() if original_published else "",
            }
            if list_date:
                payload["栏目上架日期"] = _publication_date(list_date).isoformat()
            Cl._write_file(article_dir / "article.json", json.dumps(
                payload, ensure_ascii=False, indent=2,
            ).encode("utf-8"))
            Cl._write_file(article_dir / "source.json", json.dumps(
                article, ensure_ascii=False, indent=2,
            ).encode("utf-8"))
            news_id = SqlClient.Cs.ins(title, url, payload, images, videos, documents, {})
            if not isinstance(news_id, int) or isinstance(news_id, bool) or news_id <= 0:
                raise RuntimeError("新闻表入库失败")
            logger.info("文章已采集：%s %s %s", category, published, url)
            return {**payload, "success": True,
                    "article_record": {"id": news_id, "url": url, "category": category}}
        except Exception as exc:
            logger.exception("文章详情采集失败：%s %s", category, url)
            return {"success": False, "reason": str(exc)}

    # 学校自建媒体服务器使用非标准端口，仅按“主机+端口”精确放行。
    EXTRA_ASSET_PORTS = {("rmt.imu.edu.cn", 40069)}

    @staticmethod
    def _asset_url(value, page_url):
        """只归档内蒙古大学、外媒及微信已知资源域，禁止扩大为任意站点下载。"""
        parsed = urlsplit(urljoin(page_url, html_text.unescape(str(value).strip())))
        host = parsed.hostname.lower() if parsed.hostname else ""
        special_port = (host, parsed.port) in Cl.EXTRA_ASSET_PORTS
        if (parsed.scheme not in ("http", "https") or not host or parsed.username
                or parsed.password or (parsed.port not in (None, 80, 443) and not special_port)):
            raise ValueError("不支持的资源地址")
        site_hosts = {urlsplit(config["base_domain"]).hostname
                      for config in config_manager.categories_config.values()}
        external_hosts = {item for config in config_manager.categories_config.values()
                          for item in config.get("external_hosts", ())}
        extra_hosts = {item.strip().lower() for item in os.getenv("NEWS_EXTRA_RESOURCE_HOSTS", "").split(",")
                       if item.strip()}
        approved = (host in site_hosts or host in external_hosts or host == urlsplit(page_url).hostname
                    or host in ExternalContentExtractor.RESOURCE_HOSTS or host in extra_hosts)
        if not approved:
            raise ValueError("资源域名未在当前站点允许范围内：" + host)
        scheme = "https" if host in site_hosts else parsed.scheme
        netloc = host if parsed.port in (None, 80, 443) else host + ":" + str(parsed.port)
        canonical = urlunsplit((scheme, netloc, re.sub(r"/{2,}", "/", parsed.path), parsed.query, ""))
        return canonical if special_port else validate_http_url(canonical)

    @staticmethod
    def _write_file(path, content):
        """同目录原子替换，防止任务中断后留下半份文件。"""
        temporary = Path(str(path) + ".part")
        temporary.write_bytes(content)
        temporary.replace(path)

    @staticmethod
    def _image_type(content):
        """检查图片真实文件头，拒绝伪装成图片的错误页面。"""
        if content.startswith(b"\xff\xd8\xff"):
            return ".jpg"
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            return ".png"
        if content[:6] in (b"GIF87a", b"GIF89a"):
            return ".gif"
        if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
            return ".webp"
        if content.startswith(b"BM"):
            return ".bmp"
        if content[4:12] in (b"ftypavif", b"ftypavis"):
            return ".avif"
        try:
            root = etree.fromstring(content, parser=etree.XMLParser(resolve_entities=False, no_network=True))
            if etree.QName(root).localname == "svg":
                if root.xpath("//*[local-name()='script']|//*[@*[starts-with(name(),'on')]]"):
                    raise ValueError("SVG 图片包含脚本，不支持直接离线归档")
                if any(not value.startswith("#") for value in root.xpath("//@href|//@*[local-name()='href']")):
                    raise ValueError("SVG 图片包含额外引用，需要展开资源后再归档")
                for value in root.xpath("//@style|//*[local-name()='style']/text()"):
                    references = CSS_URL.findall(value)
                    if re.search(r"@import\b", value, re.I) or any(
                            not (quoted or plain).strip().startswith("#") for _, quoted, plain in references):
                        raise ValueError("SVG 图片样式含额外资源，需要展开后再归档")
                return ".svg"
        except etree.XMLSyntaxError:
            pass
        raise ValueError("图片文件头不正确或格式尚不支持")

    @staticmethod
    def _download(value, save_dir, page_url, display_name=None, expect_image=False, assets=None, kind=None):
        """校验每次跳转、响应类型及文件头，并记录资源 SHA-256。"""
        raw_value = str(value).strip()
        resource_url = raw_value if raw_value.startswith("data:") else Cl._asset_url(raw_value, page_url)
        token = hashlib.sha256(resource_url.encode("utf-8")).hexdigest()
        temporary = Path(save_dir) / (token + ".download.part")
        digest = hashlib.sha256()
        size = 0
        prefix = b""
        response = None
        if resource_url.startswith("data:"):
            if not expect_image:
                raise ValueError("仅允许内嵌图片资源")
            metadata, encoded = resource_url.split(",", 1)
            content = base64.b64decode(encoded, validate=True) if metadata.endswith(";base64") else unquote_to_bytes(encoded)
            content_type = metadata[5:].split(";")[0]
            final_url = resource_url
            temporary.write_bytes(content)
            digest.update(content)
            size = len(content)
            prefix = content[:65536]
        else:
            final_url = resource_url
            for attempt in range(6):
                response = safe_get(final_url, stream=True, headers={"Referer": page_url})
                if not 300 <= response.status_code < 400:
                    break
                location = response.headers.get("Location")
                response.close()
                if not location:
                    raise ValueError("资源重定向缺少目标地址")
                final_url = Cl._asset_url(urljoin(final_url, location), page_url)
            else:
                raise ValueError("资源重定向次数过多")
            try:
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                # 个别校内资源服务器不返回 Content-Type，此时以文件头校验为准。
                if content_type in {"text/html", "application/json"} or (
                        expect_image and content_type
                        and not content_type.startswith("image/")
                        and content_type not in {"application/octet-stream", "binary/octet-stream"}):
                    raise ValueError("资源下载返回了错误的内容类型：" + content_type)
                if kind == "media" and not content_type.startswith(("video/", "audio/", "application/octet-stream")):
                    raise ValueError("媒体下载返回了错误的内容类型：" + content_type)
                disposition = response.headers.get("Content-Disposition", "")
                if not display_name:
                    match = re.search(r"filename\*?=(?:UTF-8''|\")?([^\";]+)", disposition, re.I)
                    if match:
                        display_name = unquote(match.group(1)).strip()
                # 视频可能较大，边下载边校验，不把完整资源堆放到进程内存。
                with temporary.open("wb") as output:
                    for chunk in response.iter_content(128 * 1024):
                        if not chunk:
                            continue
                        output.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                        if len(prefix) < 65536:
                            prefix += chunk[:65536 - len(prefix)]
            finally:
                response.close()
        if not size:
            raise ValueError("下载得到空文件")
        if expect_image:
            if "svg" in content_type or prefix.lstrip().startswith((b"<svg", b"<?xml")):
                if size > 10 * 1024 * 1024:
                    raise ValueError("SVG 图片超出可安全解析的大小")
                extension = Cl._image_type(temporary.read_bytes())
            else:
                extension = Cl._image_type(prefix)
        else:
            extension = Path(urlsplit(final_url).path).suffix.lower()
            if not re.fullmatch(r"\.[a-z0-9]{1,10}", extension) or extension in {".jsp", ".php", ".asp", ".aspx"}:
                extension = Path(display_name or "").suffix.lower()
            if not re.fullmatch(r"\.[a-z0-9]{1,10}", extension):
                extension = mimetypes.guess_extension(content_type) or ".bin"
        if prefix.lstrip().lower().startswith((b"<!doctype html", b"<html")):
            raise ValueError("资源文件内容实际为 HTML 错误页面")
        path = Path(save_dir) / (token + extension)
        temporary.replace(path)
        default_name = Path(urlsplit(resource_url).path).name or "attachment"
        name = re.sub(r'[\\/\x00-\x1f]', "_", str(display_name or default_name).strip()) or "attachment"
        if not Path(name).suffix or expect_image:
            name = (Path(name).stem if expect_image else name) + extension
        if assets is not None:
            assets.append({"url": resource_url if not resource_url.startswith("data:") else "data:" + digest.hexdigest(),
                           "file": path.name, "sha256": digest.hexdigest(),
                           "bytes": size, "kind": kind or ("image" if expect_image else "attachment")})
        return {name: str(path)}

    @staticmethod
    def _save_images(html, save_dir, title, category, page_url=None, assets=None):
        """下载懒加载、候选图、背景图及 SVG 引用，并全部改为本地路径。"""
        page_url = page_url or config_manager.get_base_domain(category)
        saved = {}

        def local_image(value):
            value = html_text.unescape(value.strip())
            if not value or value.startswith("#"):
                return value
            key = value if value.startswith("data:") else Cl._asset_url(value, page_url)
            if key not in saved:
                saved[key] = Cl._download(value, save_dir, page_url,
                                          title + "_" + str(len(saved) + 1), True, assets)
            return Path(next(iter(saved[key].values()))).name

        def local_srcset(value):
            candidates = []
            position = 0
            while position < len(value):
                while position < len(value) and (value[position].isspace() or value[position] == ","):
                    position += 1
                start = position
                while position < len(value) and not value[position].isspace():
                    position += 1
                source = value[start:position]
                if not source:
                    break
                descriptor = ""
                if source.endswith(","):
                    source = source.rstrip(",")
                else:
                    start = position
                    while position < len(value) and value[position] != ",":
                        position += 1
                    descriptor = value[start:position].strip()
                if descriptor and not re.fullmatch(r"(?:\d+w|(?:\d+(?:\.\d+)?|\.\d+)x)", descriptor):
                    raise ValueError("图片候选集描述符不受支持")
                candidates.append(local_image(source) + (" " + descriptor if descriptor else ""))
            return ", ".join(candidates)

        for image in html.xpath("//img"):
            value = next((image.get(name) for name in ("data-src", "data-original", "data-lazy-src", "data-url", "src")
                          if image.get(name) and image.get(name).strip()), None)
            srcset = image.get("data-srcset") or image.get("srcset")
            if value:
                image.set("src", local_image(value))
            elif not srcset:
                # 微信等页面会留下完全无地址的占位图，删除节点而不中断整篇归档。
                image.getparent().remove(image)
                continue
            if srcset:
                image.set("srcset", local_srcset(srcset))
            if image.get("orisrc"):
                image.set("orisrc", local_image(image.get("orisrc")))
            for name in ("data-src", "data-original", "data-lazy-src", "data-url", "data-srcset", "loading", "crossorigin"):
                image.attrib.pop(name, None)
            image.set("loading", "eager")
        for source in html.xpath("//picture/source[@srcset or @data-srcset]"):
            source.set("srcset", local_srcset(source.get("data-srcset") or source.get("srcset")))
            source.attrib.pop("data-srcset", None)
        for image in html.xpath("//*[local-name()='image']"):
            names = [name for name in image.attrib if name == "href" or name.endswith("}href") or name == "xlink:href"]
            if not names:
                raise ValueError("SVG 图片缺少资源引用")
            for name in names:
                image.set(name, local_image(image.get(name)))
        for video in html.xpath("//video[@poster]"):
            video.set("poster", local_image(video.get("poster")))

        def local_css(value):
            if re.search(r"@import\b", value, re.I):
                raise ValueError("正文样式包含外部导入，需要先归档依赖")
            def replace_url(match):
                source = (match.group(2) if match.group(1) else match.group(3)).strip()
                return 'url("' + local_image(source) + '")' if source else "none"
            return CSS_URL.sub(replace_url, value)

        for node in html.xpath("//*[@style]"):
            node.set("style", local_css(node.get("style")))
        for style in html.xpath("//style"):
            style.text = local_css(style.text or "")
        return list(saved.values())

    @staticmethod
    def _save_videos(html, save_dir, title, category, page_url=None, assets=None):
        """下载直链视频和音频；无可用直链时保留失败，不假装资源完整。"""
        page_url = page_url or config_manager.get_base_domain(category)
        saved = {}
        for media in html.xpath("//video|//audio"):
            nodes = [media] + media.xpath("./source")
            if not any(node.get("src") or node.get("data-src") for node in nodes):
                # 部分站点播放器地址由脚本注入，静态页面无直链；移除空播放器但保留正文。
                logger.warning("正文媒体没有可下载直链，已移除空媒体节点")
                media.getparent().remove(media)
                continue
            for node in nodes:
                value = node.get("data-src") or node.get("src")
                if not value:
                    continue
                canonical = Cl._asset_url(value, page_url)
                if canonical not in saved:
                    saved[canonical] = Cl._download(value, save_dir, page_url, assets=assets, kind="media")
                node.set("src", Path(next(iter(saved[canonical].values()))).name)
                node.attrib.pop("data-src", None)
            media.set("controls", "controls")
        return list(saved.values())

    @staticmethod
    def _save_attachments(attachments, html, save_dir, page_url, assets=None):
        """同时归档接口附件及正文文件链接，并改写链接为本地文件。"""
        urls = {}
        for item in attachments:
            if isinstance(item, str):
                value, name = item, None
            elif isinstance(item, dict):
                value = next((item[key] for key in ("url", "file_path", "file_url", "path", "src", "filePath", "fileUrl")
                              if item.get(key)), None)
                name = item.get("file_name") or item.get("fileName") or item.get("name") or item.get("title")
            else:
                raise ValueError("附件条目格式不正确")
            if not value:
                raise ValueError("附件缺少下载地址")
            urls[Cl._asset_url(value, page_url)] = name
        if html is not None:
            for anchor in html.xpath("//a[@href]"):
                value = anchor.get("href")
                if Path(urlsplit(value).path).suffix.lower() in DOCUMENT_SUFFIXES or "/system/_content/download.jsp" in value:
                    urls.setdefault(Cl._asset_url(value, page_url), "".join(anchor.itertext()).strip() or None)
                elif value and not value.startswith(("#", "javascript:", "mailto:")):
                    anchor.set("href", urljoin(page_url, value))
        saved = {url: Cl._download(url, save_dir, page_url, name, assets=assets)
                 for url, name in urls.items()}
        if html is not None:
            for anchor in html.xpath("//a[@href]"):
                try:
                    canonical = Cl._asset_url(anchor.get("href"), page_url)
                except ValueError:
                    continue
                if canonical in saved:
                    anchor.set("href", Path(next(iter(saved[canonical].values()))).name)
        return list(saved.values())

    @staticmethod
    def _attachment_items(value, display_name=None):
        """兼容原有空值、资源地址与 JSON 数组格式。"""
        if not value:
            return []
        if isinstance(value, str):
            value = value.strip()
            if value in ("", "null"):
                return []
            if value.startswith(("[", "{")):
                value = json.loads(value)
            else:
                return [{"url": value, "name": display_name}] if display_name else [value]
        if isinstance(value, dict):
            return [value]
        if isinstance(value, list):
            return value
        raise ValueError("文章附件字段格式不正确")

    @staticmethod
    def _write_archived_html(html, path, title, published, url):
        """输出可离线读取及打印的正文，保留原始富文本和本地媒体。"""
        body = html.find("body")
        document = etree.Element("html", lang="zh-CN")
        head = etree.SubElement(document, "head")
        etree.SubElement(head, "meta", charset="utf-8")
        etree.SubElement(head, "meta", attrib={"http-equiv": "Content-Security-Policy", "content":
                         "default-src 'none'; img-src file: data:; media-src file:; style-src 'unsafe-inline'; font-src file: data:; script-src 'none'"})
        etree.SubElement(head, "title").text = title
        # HTML 解析器会将正文开头的 style 归入 head，离线输出须保留其本地背景引用。
        for style in html.xpath("//head/style"):
            head.append(style)
        etree.SubElement(head, "style").text = (
            "body { font-family: 'Noto Sans CJK SC', sans-serif; line-height: 1.8; margin: 24px auto; max-width: 960px; }"
            "img, video, svg { max-width: 100%; height: auto; }"
            "#js_content { visibility: visible !important; opacity: 1 !important; }"
            "h1 { line-height: 1.4; } .archive-source { color: #555; overflow-wrap: anywhere; }"
        )
        target = etree.SubElement(document, "body")
        etree.SubElement(target, "h1").text = title
        etree.SubElement(target, "p", attrib={"class": "archive-source"}).text = published + " | " + url
        if body is not None:
            target.text = body.text
            for child in list(body):
                target.append(child)
        Cl._write_file(path, b"<!DOCTYPE html>\n" + etree.tostring(document, encoding="utf-8", method="html"))

    @staticmethod
    def _generate_pdf(url, save_dir, title):
        """只将已归档正文交给生产 PDF 流程，不二次访问远端页面。"""
        from ImprovedPDFGenerator import ImprovedPDFGenerator
        generator = ImprovedPDFGenerator(output_dir=str(save_dir))
        return asyncio.run(generator.generate_pdf(url, str(save_dir), title))
