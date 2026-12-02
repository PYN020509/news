import json
import os
from pathlib import Path
import re
import socket
from typing import Any, Dict, List, Optional

from urllib3.util import connection as http_connection


# 重载配置模块时仍保留首次导入的原始实现，避免把 IPv4 补丁误当成默认实现。
if "_native_address_family" not in globals():
    _native_address_family = http_connection.allowed_gai_family


def _force_ipv4(environment):
    """缺省按内蒙古大学现场要求使用 IPv4，错误配置不得静默回退。"""
    value = str(environment.get("NEWS_FORCE_IPV4", "true")).strip().lower()
    if value not in ("true", "1", "yes", "false", "0", "no"):
        raise RuntimeError("NEWS_FORCE_IPV4 必须为明确的布尔值")
    return value in ("true", "1", "yes")


def _ipv4_address_family():
    """仅限制 urllib3 的 HTTP 连接，不改写数据库使用的全局域名解析。"""
    return socket.AF_INET


def configure_http_network(environment=None):
    """在线程及连接池建立前统一限定 Requests 的 TCP 地址族，保留域名和 TLS 校验。"""
    enabled = _force_ipv4(os.environ if environment is None else environment)
    http_connection.allowed_gai_family = _ipv4_address_family if enabled else _native_address_family
    return enabled


# 仅允许三个栏目真实出现的外部文章来源，其他域名必须先核实再配置。
EXTERNAL_ARTICLE_HOSTS = (
    "apicnrapp.cnr.cn",
    "app.gmdaily.cn",
    "app.people.cn",
    "article.xuexi.cn",
    "cyy.nmgcyy.com.cn",
    "economy.gmw.cn",
    "epaper.gmw.cn",
    "h.xinhuaxmt.com",
    "inews.nmgnews.com.cn",
    "jswm.nmgnews.com.cn",
    "m-bt.nmtv.cn",
    "m.chinanews.com",
    "m.jyb.cn",
    "mp.weixinbridge.com",
    "news.cnr.cn",
    "news.gmw.cn",
    "news.youth.cn",
    "nginx-qcrm.0471tv.org.cn",
    "nm.cnr.cn",
    "nm.people.com.cn",
    "nmg.news.cn",
    "szb.northnews.cn",
    "t.m.youth.cn",
    "topics.gmw.cn",
    "wap.peopleapp.com",
    "www.cfsn.cn",
    "www.imline.cn",
    "www.neac.gov.cn",
    "www.nmg.chinanews.com.cn",
    "www.nmgnews.com.cn",
    "www.nmtv.cn",
    "www.peopleapp.com",
    "www.rmzxw.com.cn",
    "www.youth.cn",
)


def load_image_configuration(file_path=None, environment=None):
    """先读取镜像专用配置；进程环境优先，禁止插值和回显现场值。"""
    target = os.environ if environment is None else environment
    explicit = file_path is not None or bool(target.get("NEWS_CONFIG_FILE"))
    path = Path(file_path or target.get("NEWS_CONFIG_FILE") or "/app/config/news.env")
    if not path.exists():
        if explicit:
            raise RuntimeError("指定的镜像配置文件不存在")
        configure_http_network(target)
        return False
    try:
        if not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise RuntimeError("镜像配置必须为不超过一兆字节的普通文件")
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise RuntimeError("镜像配置文件不可读取或不是有效 UTF-8 文本") from None

    def value_text(name, value):
        if not re.fullmatch(r"(?:NEWS_|ERMS_)[A-Z0-9_]+|TZ", name):
            raise RuntimeError("镜像配置包含非采集服务参数")
        if isinstance(value, bool):
            value = "true" if value else "false"
        elif isinstance(value, (int, float)):
            value = str(value)
        if not isinstance(value, str) or "\x00" in value:
            raise RuntimeError("镜像配置参数类型不正确：" + name)
        return value

    def unique_values(pairs):
        values = {}
        for name, value in pairs:
            if name in values:
                raise RuntimeError("镜像配置存在重复参数")
            values[name] = value
        return values

    def reject_constant(_value):
        raise ValueError("镜像 JSON 配置不允许非有限数值")

    values = {}
    if path.suffix.lower() == ".json":
        try:
            parsed = json.loads(text, object_pairs_hook=unique_values, parse_constant=reject_constant)
        except (ValueError, TypeError):
            raise RuntimeError("镜像配置不是有效 JSON") from None
        if not isinstance(parsed, dict):
            raise RuntimeError("镜像 JSON 配置必须是参数对象")
        for name, value in parsed.items():
            values[name] = value_text(name, value)
    else:
        for line_number, line in enumerate(text.splitlines(), start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            match = re.fullmatch(r"([A-Z][A-Z0-9_]*)\s*=(.*)", line)
            if not match:
                raise RuntimeError(f"镜像配置第 {line_number} 行格式不正确")
            name, value = match.groups()
            if name in values:
                raise RuntimeError(f"镜像配置第 {line_number} 行参数重复")
            value = value.strip()
            if value.startswith('"'):
                try:
                    value, ending = json.JSONDecoder().raw_decode(value)
                    trailing = match.group(2).strip()[ending:].strip()
                    if not isinstance(value, str) or (trailing and not trailing.startswith("#")):
                        raise ValueError()
                except (ValueError, TypeError):
                    raise RuntimeError(f"镜像配置第 {line_number} 行双引号字符串不正确") from None
            elif value.startswith("'"):
                ending = value.find("'", 1)
                if ending < 0 or (value[ending + 1:].strip() and not value[ending + 1:].strip().startswith("#")):
                    raise RuntimeError(f"镜像配置第 {line_number} 行单引号字符串不正确")
                value = value[1:ending]
            else:
                value = re.sub(r"\s+#.*$", "", value).rstrip()
            values[name] = value_text(name, value)
    # 网络开关也必须先完成校验，避免错误配置留下部分环境变量。
    effective = {**values, **target}
    _force_ipv4(effective)
    # 所有参数校验完成后一次写入，不能留下只加载了一半的现场配置。
    for name, value in values.items():
        target.setdefault(name, value)
    configure_http_network(target)
    return True


class ConfigManager:
    """内蒙古大学三个新闻栏目的配置及兼容访问器。"""

    def __init__(self):
        news_domain = "https://news.imu.edu.cn"
        main_domain = "https://www.imu.edu.cn"
        categories = (
            # 栏目名称, 短码, 分类号, 栏目编号, 列表站, 详情栏目, 分页模板, 标题 XPath
            ("内大要闻", "ndyw", "WY11", "01", news_domain, "1003", "classic",
             "https://news.imu.edu.cn/xwyl/ndyw.htm",
             "https://news.imu.edu.cn/xwyl/ndyw/{index}.htm",
             "//div[@class='page']",
             "//form[@name='_newscontent_fromname']/h3",
             "https://news.imu.edu.cn/info/1003/", r"/info/1003/\d+\.htm"),
            ("学术科研", "xsky", "WY12", "02", main_domain, "1375", "pb",
             "https://www.imu.edu.cn/xsky.htm",
             "https://www.imu.edu.cn/xsky/{index}.htm",
             "//div[contains(concat(' ',normalize-space(@class),' '),' pb_sys_common ')]",
             "//h2[@id='title']",
             "https://www.imu.edu.cn/info/1375/", r"/info/1375/\d+\.htm"),
            ("媒体内大", "mtnd", "WY13", "03", main_domain, None, "pb",
             "https://www.imu.edu.cn/mtnd.htm",
             "https://www.imu.edu.cn/mtnd/{index}.htm",
             "//div[contains(concat(' ',normalize-space(@class),' '),' pb_sys_common ')]",
             "//h2[@id='title']",
             "https://www.imu.edu.cn/info/", r"/info/\d+/\d+\.htm"),
        )
        self.categories_config = {}
        for (name, slug, classification, category_code, base_domain, detail_channel,
             pagination_style, base_url, page_url_template, pagination_xpath,
             title_xpath, valid_prefix, detail_pattern) in categories:
            self.categories_config[name] = {
                "slug": slug,
                "site_name": "内蒙古大学",
                "base_url": base_url,
                "page_url_template": page_url_template,
                "pagination_style": pagination_style,
                "pagination_xpath": pagination_xpath,
                "list_xpath": ("//div[contains(concat(' ',normalize-space(@class),' '),' xwlist_l ')]"
                               "/ul/li/a"),
                "list_title_xpath": ".//text()",
                "list_date_xpath": "../span",
                "title_xpath": title_xpath,
                "metadata_xpath": None,
                "content_xpath": (["//div[@id='vsb_content']",
                                   "//div[contains(concat(' ',normalize-space(@class),' '),' v_news_content ')]"]
                                  if slug == "ndyw" else ["//div[@id='vsb_content']"]),
                "date_field": "release_time",
                "detail_date_optional": True,
                "classification": classification,
                "category_code": category_code,
                "detail_channel": detail_channel,
                "base_domain": base_domain,
                "items_per_page": 15,
                "is_active": True,
                "valid_url_patterns": [valid_prefix],
                "detail_path_pattern": detail_pattern,
                "external_hosts": EXTERNAL_ARTICLE_HOSTS,
                "special_handling": {},
            }

    def get_active_categories(self) -> Dict[str, Any]:
        """获取启用栏目的列表页面地址。"""
        return {name: config["base_url"] for name, config in self.categories_config.items()
                if config.get("is_active", True)}

    def get_category_config(self, category_name: str) -> Optional[Dict[str, Any]]:
        """获取指定栏目的完整配置。"""
        return self.categories_config.get(category_name)

    def get_xpath_config(self, category_name: str, xpath_type: str) -> List[str]:
        """保留原有解析模块使用的 XPath 配置访问方式。"""
        value = (self.get_category_config(category_name) or {}).get(xpath_type)
        if isinstance(value, str):
            return [value]
        return value if isinstance(value, list) else []

    def get_content_xpaths(self, category_name: str) -> List[str]:
        """获取正文 XPath 配置。"""
        return self.get_xpath_config(category_name, "content_xpath")

    def get_valid_url_patterns(self, category_name: str) -> List[str]:
        """获取允许的文章地址前缀。"""
        return (self.get_category_config(category_name) or {}).get("valid_url_patterns", [])

    def get_base_domain(self, category_name: str) -> Optional[str]:
        """获取栏目所属网站。"""
        return (self.get_category_config(category_name) or {}).get("base_domain")

    def get_items_per_page(self, category_name: str) -> int:
        """获取站点每页条数。"""
        return (self.get_category_config(category_name) or {}).get("items_per_page", 10)

    def get_special_handling(self, category_name: str) -> Dict[str, Any]:
        """保留原有特殊配置访问方式。"""
        return (self.get_category_config(category_name) or {}).get("special_handling", {})

    def is_special_category(self, category_name: str) -> bool:
        """检查是否启用特殊 XPath 解析。"""
        return self.get_special_handling(category_name).get("special_xpath", False)

    def should_filter_non_future_net(self, category_name: str) -> bool:
        """兼容旧调用方，地址验证由栏目地址前缀统一完成。"""
        return False

    def get_link_filter_pattern(self, category_name: str) -> Optional[str]:
        """获取兼容的链接过滤配置。"""
        return self.get_special_handling(category_name).get("link_filter_pattern")

    def has_multiple_base_urls(self, category_name: str) -> bool:
        """检查是否配置多个列表页面。"""
        return self.get_special_handling(category_name).get("multiple_base_urls", False)


configure_http_network()
config_manager = ConfigManager()
