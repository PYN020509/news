import asyncio
import base64
import hashlib
import html as html_text
import json
import logging
import mimetypes
import os
import re
import socket
import threading
import time
import uuid
import weakref
from contextvars import ContextVar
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
_article_budget = ContextVar("news_article_budget", default=None)


class ArticleBudget:
    """隔离每篇文章的资源预算，并在停止或超时后中断当前连接。"""

    def __init__(self, stop_event=None):
        self.stop_event = stop_event
        self.image_limit = self._positive_integer("NEWS_IMAGE_MAX_BYTES", 20 * 1024 * 1024)
        self.media_limit = self._positive_integer("NEWS_MEDIA_MAX_BYTES", 256 * 1024 * 1024)
        self.attachment_limit = self._positive_integer("NEWS_ATTACHMENT_MAX_BYTES", 64 * 1024 * 1024)
        self.total_limit = self._positive_integer("NEWS_ARTICLE_MAX_BYTES", 512 * 1024 * 1024)
        self.resource_limit = self._positive_integer("NEWS_ARTICLE_MAX_RESOURCES", 200)
        self.timeout = self._positive_integer("NEWS_ARTICLE_TIMEOUT_SECONDS", 600)
        self.deadline = time.monotonic() + self.timeout
        self.used_bytes = 0
        self.resource_count = 0
        self._responses = weakref.WeakSet()
        self._response_lock = threading.Lock()
        self._finished = threading.Event()
        self._watcher = None

    @staticmethod
    def _positive_integer(name, default):
        try:
            value = int(os.getenv(name, str(default)))
        except ValueError as exc:
            raise ValueError(name + " 必须为正整数") from exc
        if value <= 0:
            raise ValueError(name + " 必须为正整数")
        return value

    def is_set(self):
        """兼容停止事件，同时让 PDF 父进程感知文章截止时间。"""
        return ((self.stop_event is not None and self.stop_event.is_set())
                or time.monotonic() >= self.deadline)

    def wait(self, timeout=None):
        """等待期间同时检查外部停止信号和文章截止时间。"""
        end = self.deadline if timeout is None else min(self.deadline, time.monotonic() + timeout)
        while not self.is_set() and time.monotonic() < end:
            self._finished.wait(min(0.1, max(0, end - time.monotonic())))
        return self.is_set()

    def check(self):
        if self.stop_event is not None and self.stop_event.is_set():
            raise InterruptedError("服务已接到停止信号，当前文章未完成")
        if time.monotonic() >= self.deadline:
            raise TimeoutError(f"单篇文章超过 {self.timeout} 秒总时限")

    def remaining_seconds(self):
        self.check()
        return max(0.001, self.deadline - time.monotonic())

    def begin_resource(self, expect_image=False, kind=None):
        self.check()
        if self.resource_count >= self.resource_limit:
            raise ValueError(f"单篇文章资源数量超过 {self.resource_limit} 个")
        self.resource_count += 1
        return self.image_limit if expect_image else self.media_limit if kind == "media" else self.attachment_limit

    def check_size(self, size, resource_limit):
        self.check()
        if size > resource_limit:
            raise ValueError(f"单个资源超过 {resource_limit} 字节上限")
        if self.used_bytes + size > self.total_limit:
            raise ValueError(f"单篇文章资源总量超过 {self.total_limit} 字节上限")

    def charge(self, amount, resource_size, resource_limit):
        self.check()
        if resource_size + amount > resource_limit:
            raise ValueError(f"单个资源超过 {resource_limit} 字节上限")
        if self.used_bytes + amount > self.total_limit:
            raise ValueError(f"单篇文章资源总量超过 {self.total_limit} 字节上限")
        self.used_bytes += amount

    def observe(self, response):
        """请求头返回后登记响应，避免持续细流绕过分块检查。"""
        self.check()
        with self._response_lock:
            self._responses.add(response)
            if self._watcher is None:
                watcher = threading.Thread(target=self._watch, name="news-article-deadline", daemon=True)
                watcher.start()
                self._watcher = watcher

    @staticmethod
    def _interrupt_response(response):
        """先关闭当前连接的读写方向，唤醒阻塞读取，响应由主线程关闭。"""
        raw = getattr(response, "raw", None)
        connection = getattr(raw, "_connection", None)
        stream = getattr(getattr(raw, "_fp", None), "fp", None)
        candidates = (getattr(connection, "sock", None),
                      getattr(getattr(stream, "raw", None), "_sock", None))
        for connection_socket in candidates:
            if connection_socket is not None:
                try:
                    connection_socket.shutdown(socket.SHUT_RDWR)
                    return
                except OSError:
                    continue

    def _watch(self):
        while not self._finished.wait(0.1):
            if self.is_set():
                with self._response_lock:
                    responses = list(self._responses)
                for response in responses:
                    self._interrupt_response(response)
                return

    def close(self):
        self._finished.set()
        if self._watcher is not None:
            self._watcher.join()
        with self._response_lock:
            responses = list(self._responses)
        for response in responses:
            try:
                response.close()
            except Exception:
                logger.warning("关闭当前文章 HTTP 响应失败", exc_info=True)


def _observe_article_response(response, **kwargs):
    """复用请求库响应钩子，正文读取和媒体下载共享停止边界。"""
    budget = _article_budget.get()
    if budget is not None:
        try:
            budget.observe(response)
        except BaseException:
            response.close()
            raise
    return response


session = requests.Session()
session.headers.update({"User-Agent": "XJU-ArchiveCollector/1.0", "Accept": "*/*"})
session.verify = os.getenv("NEWS_VERIFY_TLS", "true").lower() not in ("false", "0", "no")
adapter = HTTPAdapter(max_retries=Retry(
    total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504], allowed_methods=["GET"],
))
session.mount("https://", adapter)
session.mount("http://", adapter)
session.hooks["response"].append(_observe_article_response)
CSS_URL = re.compile(r"url\(\s*(?:(['\"])(.*?)\1|([^)]*))\s*\)", re.I | re.S)
DOCUMENT_SUFFIXES = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".rar", ".7z", ".txt"}


def safe_get(url, max_retries=3, **kwargs):
    """复用连接池；关闭自动重定向，逐次核验资源地址。"""
    timeout = kwargs.pop("timeout", (10, 60))
    budget = _article_budget.get()
    if budget is not None:
        remaining = budget.remaining_seconds()
        timeout = tuple(min(part, remaining) for part in timeout) if isinstance(timeout, tuple) else min(timeout, remaining)
    response = session.get(url, timeout=timeout, allow_redirects=False, **kwargs)
    try:
        response.raise_for_status()
        if budget is not None:
            budget.check()
        return response
    except BaseException:
        response.close()
        raise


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
    """读取新疆大学及其栏目直链公众号，全部资源完成后才入库。"""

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
            raise ValueError("详情地址不属于配置的新疆大学栏目")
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
        article = {"id": Path(urlsplit(url).path).stem, "title": title, "source_kind": "xju"}
        fields = {"信息日期": config["date_field"], "发布日期": config["date_field"],
                  "作者": "author", "来源": "source", "编辑": "editor"}
        for node in html.xpath(config["metadata_xpath"]):
            value = "".join(node.itertext()).strip()
            match = re.match(r"^(信息日期|发布日期|作者|来源|编辑)\s*[：:]\s*(.*)$", value, re.S)
            if match:
                name, value = match.groups()
                field = fields[name]
                if field in article:
                    raise ValueError("详情元信息重复：" + name)
                article[field] = value.strip()
        article[config["date_field"]] = _publication_date(article.get(config["date_field"])).isoformat()
        bodies = []
        for xpath in config["content_xpath"]:
            bodies = html.xpath(xpath)
            if bodies:
                break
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
            elif not (frame.get("src") or frame.get("data-src")) and not "".join(frame.itertext()).strip():
                # 新华网纠错区包含无内容、无地址的布局框，不属于新闻媒体资源。
                frame.getparent().remove(frame)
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
                    start_date=None, end_date=None, stop_event=None):
        """正文、图片、媒体、附件及 PDF 全部成功后才登记新闻记录。"""
        budget = None
        budget_token = None
        try:
            budget = ArticleBudget(stop_event)
            budget_token = _article_budget.set(budget)
            budget.check()
            config = config_manager.get_category_config(category)
            if not config:
                raise ValueError("未配置的栏目：" + category)
            article = Cl._request_article(url, config)
            budget.check()
            original_value = article.get(config["date_field"])
            original_published = _publication_date(original_value) if original_value else None
            if article.get("source_kind") == "xju" and list_date and original_published != _publication_date(list_date):
                raise ValueError("站内列表与详情的发布日期不一致，需重新扫描")
            # 有列表日期时沿用学校的栏目上架日期，原文发表日期另行保留。
            published = _publication_date(list_date) if list_date else _publication_date(original_value)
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
                             if part.strip() and not part.getparent().tag.lower() == "style")
            if not text and not attachments and not html.xpath("//img|//video|//audio|//*[local-name()='image']"):
                raise ValueError("文章正文及附件均为空")
            article_dir = (Path(os.getenv("NEWS_DATA_DIR", "/var/lib/news/data"))
                           / os.getenv("NEWS_SITE_ID", "xju") / category / str(published.year)
                           / hashlib.sha256(url.encode("utf-8")).hexdigest())
            article_dir.mkdir(parents=True, exist_ok=True)
            assets = []
            resource_page = article.get("resolved_url") or url
            images = Cl._save_images(html, article_dir, title, category, resource_page, assets)
            videos = Cl._save_videos(html, article_dir, title, category, resource_page, assets)
            documents = Cl._save_attachments(attachments, html, article_dir, resource_page, assets)
            budget.check()
            Cl._write_archived_html(html, article_dir / "content.html", title, published.isoformat(), url)
            Cl._write_file(article_dir / "assets.json", json.dumps(
                assets, ensure_ascii=False, indent=2,
            ).encode("utf-8"))
            if os.getenv("NEWS_PDF_ENABLED", "true").lower() not in ("false", "0", "no"):
                budget.check()
                pdf_path = Cl._generate_pdf(url, article_dir, title, stop_event=budget,
                                            timeout_seconds=budget.remaining_seconds())
                budget.check()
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
            budget.check()
            news_id = SqlClient.Cs.ins(title, url, payload, images, videos, documents, {})
            if not isinstance(news_id, int) or isinstance(news_id, bool) or news_id <= 0:
                raise RuntimeError("新闻表入库失败")
            logger.info("文章已采集：%s %s %s", category, published, url)
            return {**payload, "success": True,
                    "article_record": {"id": news_id, "url": url, "category": category}}
        except InterruptedError:
            logger.warning("文章采集已停止：%s %s", category, url)
            raise
        except Exception as exc:
            if budget is not None and budget.is_set():
                try:
                    budget.check()
                except InterruptedError:
                    raise
                except TimeoutError as deadline_error:
                    exc = deadline_error
            logger.exception("文章详情采集失败：%s %s", category, url)
            return {"success": False, "reason": str(exc)}
        finally:
            if budget is not None:
                budget.close()
            if budget_token is not None:
                _article_budget.reset(budget_token)

    @staticmethod
    def _asset_url(value, page_url):
        """只归档新疆大学及微信已知资源域，禁止扩大为任意站点下载。"""
        parsed = urlsplit(urljoin(page_url, html_text.unescape(str(value).strip())))
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username
                or parsed.password or parsed.port not in (None, 80, 443)):
            raise ValueError("不支持的资源地址")
        host = parsed.hostname.lower()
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
        return validate_http_url(urlunsplit((scheme, host, re.sub(r"/{2,}", "/", parsed.path), parsed.query, "")))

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
    def _data_image(value, budget, resource_limit):
        """先核实编码及解码后长度，禁止巨大内嵌图片直接分配内存。"""
        metadata, separator, encoded = value.partition(",")
        if not separator or len(metadata) > 512:
            raise ValueError("内嵌图片格式不正确")
        content_type = metadata[5:].split(";", 1)[0].lower()
        if not re.fullmatch(r"image/[a-z0-9.+-]+", content_type):
            raise ValueError("仅允许内嵌图片资源")
        if metadata.lower().endswith(";base64"):
            if len(encoded) > 4 * ((resource_limit + 2) // 3):
                raise ValueError(f"内嵌图片超过 {resource_limit} 字节上限")
            if len(encoded) % 4 or not re.fullmatch(r"[A-Za-z0-9+/]*={0,2}", encoded):
                raise ValueError("内嵌图片的 base64 编码不正确")
            decoded_size = len(encoded) // 4 * 3 - (len(encoded) - len(encoded.rstrip("=")))
            budget.check_size(decoded_size, resource_limit)
            content = base64.b64decode(encoded, validate=True)
        else:
            if any(part.lower() == "base64" for part in metadata.split(";")[1:]):
                raise ValueError("内嵌图片的 base64 标记位置不正确")
            if len(encoded) > resource_limit * 3:
                raise ValueError(f"内嵌图片超过 {resource_limit} 字节上限")
            encoded_size = 0
            for position in range(0, len(encoded), 65536):
                budget.check()
                encoded_size += len(encoded[position:position + 65536].encode("utf-8"))
            escapes = 0
            for match in re.finditer(r"%[0-9a-fA-F]{2}", encoded):
                escapes += 1
                if escapes % 4096 == 0:
                    budget.check()
            budget.check_size(encoded_size - escapes * 2, resource_limit)
            content = unquote_to_bytes(encoded)
        budget.check_size(len(content), resource_limit)
        return content, content_type

    @staticmethod
    def _download(value, save_dir, page_url, display_name=None, expect_image=False, assets=None, kind=None):
        """统一执行资源数量、实际字节、总时限与停止检查，成功后再原子落盘。"""
        budget = _article_budget.get()
        own_budget = budget is None
        budget = budget or ArticleBudget()
        budget_token = _article_budget.set(budget) if own_budget else None
        temporary = None
        response = None
        try:
            resource_limit = budget.begin_resource(expect_image, kind)
            raw_value = str(value).strip()
            resource_url = raw_value if raw_value.startswith("data:") else Cl._asset_url(raw_value, page_url)
            content = None
            if resource_url.startswith("data:"):
                if not expect_image:
                    raise ValueError("仅允许内嵌图片资源")
                content, content_type = Cl._data_image(resource_url, budget, resource_limit)
            token = hashlib.sha256(resource_url.encode("utf-8")).hexdigest()
            temporary = Path(save_dir) / (token + "." + uuid.uuid4().hex + ".download.part")
            digest = hashlib.sha256()
            size = 0
            prefix = b""
            final_url = resource_url
            if content is not None:
                budget.charge(len(content), 0, resource_limit)
                temporary.write_bytes(content)
                digest.update(content)
                size = len(content)
                prefix = content[:65536]
            else:
                for attempt in range(6):
                    budget.check()
                    response = safe_get(final_url, stream=True, headers={"Referer": page_url})
                    budget.observe(response)
                    if not 300 <= response.status_code < 400:
                        break
                    location = response.headers.get("Location")
                    response.close()
                    response = None
                    if not location:
                        raise ValueError("资源重定向缺少目标地址")
                    final_url = Cl._asset_url(urljoin(final_url, location), page_url)
                else:
                    raise ValueError("资源重定向次数过多")
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                if (expect_image and not content_type.startswith("image/")
                        and content_type not in {"application/octet-stream", "binary/octet-stream"}) or content_type in {"text/html", "application/json"}:
                    raise ValueError("资源下载返回了错误的内容类型：" + content_type)
                if kind == "media" and not content_type.startswith(("video/", "audio/", "application/octet-stream")):
                    raise ValueError("媒体下载返回了错误的内容类型：" + content_type)
                declared = response.headers.get("Content-Length")
                if declared is not None:
                    if not re.fullmatch(r"[0-9]+", declared.strip()):
                        raise ValueError("资源 Content-Length 格式不正确")
                    budget.check_size(int(declared), resource_limit)
                disposition = response.headers.get("Content-Disposition", "")
                if not display_name:
                    match = re.search(r"filename\*?=(?:UTF-8''|\")?([^\";]+)", disposition, re.I)
                    if match:
                        display_name = unquote(match.group(1)).strip()
                # 视频可能较大，边下载边校验，不把完整资源堆放到进程内存。
                with temporary.open("wb") as output:
                    for chunk in response.iter_content(128 * 1024):
                        budget.check()
                        if not chunk:
                            continue
                        budget.charge(len(chunk), size, resource_limit)
                        output.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                        if len(prefix) < 65536:
                            prefix += chunk[:65536 - len(prefix)]
            budget.check()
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
            budget.check()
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
        except BaseException:
            budget.check()
            raise
        finally:
            try:
                if response is not None:
                    response.close()
            finally:
                try:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
                finally:
                    if own_budget:
                        budget.close()
                        _article_budget.reset(budget_token)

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
                raise ValueError("正文图片缺少有效资源地址")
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
                raise ValueError("正文媒体没有可下载直链")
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
    def _generate_pdf(url, save_dir, title, stop_event=None, timeout_seconds=None):
        """只将已归档正文交给生产 PDF 流程，不二次访问远端页面。"""
        from ImprovedPDFGenerator import ImprovedPDFGenerator
        generator = ImprovedPDFGenerator(output_dir=str(save_dir))
        return asyncio.run(generator.generate_pdf(url, str(save_dir), title,
                                                  stop_event=stop_event, timeout_seconds=timeout_seconds))
