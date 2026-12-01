#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通过公众号原始正文提取真实发表日期和完整富文本。"""

import logging
import os
import re
from datetime import datetime
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests
from lxml import etree
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ConfigManager import configure_http_network


logger = logging.getLogger(__name__)


class WeChatContentExtractor:
    """复用 HTTP 连接；验证页、失效文章和缺失日期均明确失败。"""

    def __init__(self, session=None):
        configure_http_network()
        self.session = session or requests.Session()
        if session is None:
            self.session.verify = os.getenv("NEWS_VERIFY_TLS", "true").lower() not in ("false", "0", "no")
            adapter = HTTPAdapter(max_retries=Retry(
                total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504],
                allowed_methods=["GET"],
            ))
            self.session.mount("https://", adapter)
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }

    @staticmethod
    def is_wechat_url(url):
        """按精确主机及文章路径识别公众号，拒绝伪造域名。"""
        parsed = urlsplit(url)
        return (parsed.scheme in ("http", "https") and parsed.hostname == "mp.weixin.qq.com"
                and parsed.port in (None, 80, 443) and not parsed.username and not parsed.password
                and (parsed.path == "/s" or parsed.path.startswith("/s/")))

    @staticmethod
    def _publication_date(html, raw_html):
        """优先使用微信发表时间戳，再读取可核验的完整日期。"""
        timestamps = re.findall(r"\b(?:var\s+)?ct\s*[:=]\s*['\"]?(\d{10})\b", raw_html)
        if timestamps:
            values = {datetime.fromtimestamp(int(value), ZoneInfo("Asia/Shanghai")).date()
                      for value in timestamps}
            if len(values) != 1:
                raise ValueError("公众号发表时间戳存在冲突")
            return values.pop().isoformat()
        candidates = html.xpath('//*[@id="publish_time"]//text()')
        candidates += html.xpath('//meta[@property="article:published_time"]/@content')
        candidates += re.findall(r"\b(?:var\s+)?publish_time\s*[:=]\s*['\"]([^'\"]+)['\"]", raw_html)
        for value in candidates:
            match = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", value)
            if match:
                return datetime(*(int(part) for part in match.groups())).date().isoformat()
        raise ValueError("公众号缺少真实发表日期，不能用采集日期或列表上架日期代替")

    @classmethod
    def parse_content(cls, raw_html, url):
        """保留完整正文结构与懒加载属性，交由统一归档入口落盘。"""
        html = etree.HTML(raw_html)
        if html is None:
            raise ValueError("公众号未返回有效 HTML")
        bodies = html.xpath('//*[@id="js_content"]')
        if len(bodies) != 1:
            message = "".join(html.itertext())
            if any(value in message for value in ("环境异常", "完成验证", "访问过于频繁", "去验证")):
                raise ValueError("微信返回访问验证页，请在服务器网络及合法会话可用后重试")
            raise ValueError("公众号正文不可用，可能已删除、失效或受访问限制")
        title_nodes = html.xpath('//*[@id="activity-name"]')
        if len(title_nodes) != 1:
            title_nodes = html.xpath('//*[contains(concat(" ",normalize-space(@class)," ")," rich_media_title ")]')
        title = "".join(title_nodes[0].itertext()).strip() if len(title_nodes) == 1 else ""
        if not title:
            raise ValueError("公众号缺少唯一文章标题")
        author = "".join(html.xpath('//*[@id="js_name"]//text()')).strip()
        body = bodies[0]
        images = []
        for node in body.xpath(".//img"):
            value = node.get("data-src") or node.get("data-original") or node.get("src")
            if value:
                images.append(urljoin(url, value))
        return {
            "url": url, "title": title, "date": cls._publication_date(html, raw_html),
            "author": author, "source": author or "微信公众号", "source_kind": "wechat",
            "content": [part.strip() for part in body.itertext() if part.strip()],
            "content_html": etree.tostring(body, encoding="unicode", method="html"),
            "images": list(dict.fromkeys(images)), "raw_html": raw_html,
        }

    def extract_content(self, url):
        """只请求合法公众号文章，禁止跟随跳转到验证或其他站点。"""
        if not self.is_wechat_url(url):
            return {"error": "不是允许的微信公众号文章地址", "url": url}
        try:
            response = self.session.get(url, headers=self.headers, timeout=(10, 60), allow_redirects=False)
            try:
                if 300 <= response.status_code < 400:
                    target = urljoin(url, response.headers.get("Location", ""))
                    raise ValueError("公众号发生重定向，文章可能需要访问验证" if not self.is_wechat_url(target)
                                     else "公众号文章地址已重定向，请核对原始链接后重试")
                response.raise_for_status()
                return self.parse_content(response.content.decode("utf-8-sig"), url)
            finally:
                response.close()
        except (requests.RequestException, UnicodeError, ValueError) as exc:
            logger.warning("公众号内容读取失败：%s", exc)
            return {"error": str(exc), "url": url}

    def format_for_database(self, extracted_data, category="微信公众号"):
        """兼容既有调用方；分类号由实际栏目配置提供。"""
        if "error" in extracted_data:
            return {"error": extracted_data["error"], "url": extracted_data.get("url", "")}
        return {
            "网站名称": "微信公众号", "网站域名": "https://mp.weixin.qq.com",
            "网址": extracted_data["url"], "所属栏目": category,
            "标题": extracted_data["title"], "发布时间": extracted_data["date"],
            "来源": extracted_data["source"], "作者": extracted_data["author"],
            "具体新闻内容": extracted_data["content"], "采集人": "档案馆",
        }
