import logging
import os
import re
import time
from datetime import date
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests
from lxml import etree
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ConfigManager import config_manager


logger = logging.getLogger(__name__)


class NewsCollector:
    """遍历内蒙古大学三个新闻栏目，按发布时间采集站内、微信及外媒文章。"""

    def __init__(self, start_date=None, end_date=None, dry_run=False, stop_event=None):
        self.start_date = self._parse_date(start_date) if start_date is not None else None
        self.end_date = self._parse_date(end_date) if end_date is not None else None
        if self.start_date is not None and self.end_date is not None and self.start_date > self.end_date:
            raise ValueError("采集开始日期不得晚于结束日期")
        self.dry_run = dry_run
        self.stop_event = stop_event
        self.request_interval = float(os.getenv("NEWS_REQUEST_INTERVAL", os.getenv("CRAWL_REQUEST_INTERVAL", "1.0")))
        if self.request_interval < 0:
            raise ValueError("请求间隔不得为负数")
        self.session = requests.Session()
        self.session.verify = os.environ.get("NEWS_VERIFY_TLS", "true").lower() not in ("false", "0", "no")
        retry = Retry(total=3, backoff_factor=1,
                      status_forcelist=[429, 500, 502, 503, 504], allowed_methods=["GET", "POST"])
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers.update({
            "User-Agent": "IMU-ArchiveCollector/1.0", "Accept": "text/html,application/xhtml+xml",
            "Referer": "https://news.imu.edu.cn/xwyl/ndyw.htm",
        })
        self.base_urls = config_manager.get_active_categories()
        self.discovered_articles = []
        self._seen = set()
        self._reported_records = {}
        self._reported_urls = set()
        self.summary = None
        self._stopped_reason = None

    @staticmethod
    def _parse_date(value):
        """校验日期参数并允许直接传入日期对象。"""
        if isinstance(value, date):
            return date(value.year, value.month, value.day)
        try:
            return date.fromisoformat(str(value)[:10])
        except (ValueError, TypeError) as exc:
            raise ValueError(f"日期缺失或格式不正确：{value!r}") from exc

    def collect_news(self):
        """返回可供调用方判断是否完成的统计，失败不会标记为成功。"""
        self.discovered_articles = []
        self._seen = set()
        self._reported_records = {}
        self._reported_urls = set()
        self._stopped_reason = None
        self.summary = {
            "start_date": self.start_date.isoformat() if self.start_date is not None else None,
            "end_date": self.end_date.isoformat() if self.end_date is not None else None,
            "dry_run": self.dry_run, "success": False, "matched": 0, "collected": 0,
            "existing": 0, "skipped": 0, "failed": 0, "page_failures": 0,
            "date_pending": 0, "categories": {}, "errors": [], "skipped_links": [],
            "article_records": [], "article_urls": [],
        }
        for category in self.base_urls:
            stats = {
                "pages_expected": 0, "pages_processed": 0, "total_reported": 0, "listed": 0,
                "matched": 0, "collected": 0, "existing": 0, "duplicates": 0,
                "outside_range": 0, "skipped": 0, "failed": 0, "page_failures": 0,
                "date_pending": 0,
            }
            self.summary["categories"][category] = stats
            try:
                if self._stopped_reason:
                    raise InterruptedError(self._stopped_reason)
                self._check_running()
                self._collect_category(category, stats)
            except InterruptedError as exc:
                self._stopped_reason = str(exc)
                self._failure(category, self._stopped_reason, page_failure=True)
                logger.warning("栏目采集已停止：%s %s", category, exc)
            except Exception as exc:
                self._failure(category, str(exc), page_failure=True)
                logger.exception("栏目采集失败：%s", category)
            stats["complete"] = (
                stats["page_failures"] == 0 and stats["failed"] == 0
                and stats["pages_processed"] == stats["pages_expected"]
                and stats["listed"] == stats["total_reported"]
            )
            logger.info("栏目统计：%s %s", category, stats)
        for name in ("matched", "collected", "existing", "skipped", "failed", "page_failures", "date_pending"):
            self.summary[name] = sum(stats[name] for stats in self.summary["categories"].values())
        self.summary["success"] = all(stats["complete"] for stats in self.summary["categories"].values())
        return self.summary

    def _get_html(self, url):
        """按既有节流和停止机制读取 UTF-8 列表。"""
        self._check_running()
        if self.request_interval:
            if self.stop_event is not None:
                if self.stop_event.wait(self.request_interval):
                    raise InterruptedError("服务已接到停止信号，采集任务保持未完成")
            else:
                time.sleep(self.request_interval)
        response = self.session.get(url, timeout=(10, 45))
        response.raise_for_status()
        response.encoding = "utf-8"
        html = etree.HTML(response.text)
        if html is None:
            raise ValueError("列表未返回有效 HTML")
        if urlsplit(response.url).hostname != urlsplit(url).hostname:
            raise ValueError("列表被重定向至其他网站")
        return html

    def _request_page(self, config, page, total_pages=None):
        """按首页与倒序历史页规则读取，并核对实际页码。"""
        if page == 1:
            url = config["base_url"]
        else:
            if total_pages is None or not 1 < page <= total_pages:
                raise ValueError("历史分页缺少有效总页数")
            url = config["page_url_template"].format(index=total_pages - page + 1)
        return self._parse_page(self._get_html(url), config, url, page)

    @staticmethod
    def _parse_page(html, config, url, page):
        """从分页栏及新闻卡片提取数据，结构异常时保留失败统计。"""
        pagination = html.xpath(config["pagination_xpath"])
        if len(pagination) != 1:
            raise ValueError("列表缺少唯一分页栏")
        page_size = config["items_per_page"]
        if config.get("pagination_style") == "classic":
            info = "".join(pagination[0].itertext())
            match = re.search(r"共\s*(\d+)\s*条\s+(\d+)\s*/\s*(\d+)", info)
            if not match:
                raise ValueError("列表总条数或页码格式不正确")
            total, current_page, pages = (int(value) for value in match.groups())
            current = str(current_page)
            next_links = pagination[0].xpath(".//a[normalize-space(text())='下页']/@href")
        else:
            total_text = "".join(pagination[0].xpath(".//span[@class='p_t']//text()"))
            match = re.fullmatch(r"\s*共\s*(\d+)\s*条\s*", total_text) if total_text else None
            if total_text and not match:
                raise ValueError("列表总条数格式不正确")
            total = int(match.group(1)) if match else None
            current = "".join(pagination[0].xpath(".//span[@class='p_no_d']//text()")).strip()
            page_labels = pagination[0].xpath(".//span[@class='p_no']/a/text()") + [current]
            if any(not value.strip().isdigit() for value in page_labels):
                raise ValueError("列表页码格式不正确")
            pages = max(map(int, page_labels))
            next_links = pagination[0].xpath(
                ".//span[contains(concat(' ',normalize-space(@class),' '),' p_next ')]/a/@href")
        if current != str(page) or not 1 <= page <= pages:
            raise ValueError(f"请求第 {page} 页却返回第 {current or '未知'} 页")
        if total is not None and max((total + page_size - 1) // page_size, 1) != pages:
            raise ValueError("列表显示的总页数与总条数不一致")
        if page < pages:
            expected_next = config["page_url_template"].format(index=pages - page)
            if len(next_links) != 1 or urljoin(url, next_links[0]) != expected_next:
                raise ValueError("列表下页链接与倒序分页规则不一致")
        elif next_links:
            raise ValueError("列表尾页仍存在下页链接")
        items = []
        for anchor in html.xpath(config["list_xpath"]):
            href = anchor.get("href") or ""
            title = (anchor.get("title") or "".join(anchor.xpath(config["list_title_xpath"]))).strip()
            date_nodes = anchor.xpath(config["list_date_xpath"])
            published = None
            if date_nodes:
                date_text = "".join(date_nodes[0].itertext()).strip()
                match = re.fullmatch(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?", date_text)
                if match:
                    published = date(*(int(value) for value in match.groups()))
            if not href.strip() or not title or (published is None and not config.get("list_date_optional")):
                raise ValueError("新闻卡片缺少链接、标题或发布日期")
            items.append({"url": urljoin(url, href.strip()), "title": title,
                          config["date_field"]: published.isoformat() if published else None})
        return {"totalRow": total, "totalPage": pages, "pageNumber": page,
                "pageSize": page_size, "list": items}

    def _collect_category(self, category, stats):
        config = config_manager.get_category_config(category)
        first_page = self._request_page(config, 1)
        stats["pages_expected"] = max(first_page["totalPage"], 1)
        # 该站分页不显示总条数，读取尾页以核实实际数量，避免将末页误判为满页。
        last_page = (first_page if stats["pages_expected"] == 1 else
                     self._request_page(config, stats["pages_expected"], stats["pages_expected"]))
        if last_page["totalPage"] != stats["pages_expected"] or not 0 < len(last_page["list"]) <= config["items_per_page"]:
            raise ValueError("列表尾页数量或总页数不正确")
        stats["total_reported"] = (stats["pages_expected"] - 1) * config["items_per_page"] + len(last_page["list"])
        if first_page["totalRow"] is not None and first_page["totalRow"] != stats["total_reported"]:
            raise ValueError("列表总条数与实际尾页数量不一致")
        logger.info("开始采集 %s，共 %s 页、%s 条，日期 %s 至 %s",
                    category, stats["pages_expected"], stats["total_reported"],
                    self.start_date, self.end_date)
        consecutive_failures = 0
        for page in range(1, stats["pages_expected"] + 1):
            try:
                self._check_running()
                data = (first_page if page == 1 else last_page if page == stats["pages_expected"] else
                        self._request_page(config, page, stats["pages_expected"]))
                if ((data["totalRow"] is not None and data["totalRow"] != stats["total_reported"])
                        or max(data["totalPage"], 1) != stats["pages_expected"]):
                    raise ValueError("采集期间列表总数发生变化，请重新运行以保证完整性")
                expected_count = min(data["pageSize"], max(stats["total_reported"] - (page - 1) * data["pageSize"], 0))
                if len(data["list"]) != expected_count:
                    raise ValueError(f"第 {page} 页应有 {expected_count} 条，实际 {len(data['list'])} 条")
                stats["pages_processed"] += 1
                stats["listed"] += len(data["list"])
                consecutive_failures = 0
                # 置顶和编辑后的历史文章可能乱序，必须遍历所有分页。
                for item in data["list"]:
                    self._process_news_item(item, category, config, stats)
                if page == 1 or page % 20 == 0 or page == stats["pages_expected"]:
                    logger.info("列表进度：%s %s/%s 页，匹配文章 %s 条", category, page,
                                stats["pages_expected"], stats["matched"])
            except InterruptedError:
                raise
            except Exception as exc:
                self._failure(category, str(exc), page=page, page_failure=True)
                logger.error("列表页采集失败：%s 第 %s 页：%s", category, page, exc)
                network_failure = (
                    isinstance(exc, requests.exceptions.RequestException)
                    and not isinstance(exc, requests.exceptions.JSONDecodeError)
                )
                consecutive_failures = consecutive_failures + 1 if network_failure else 0
                if consecutive_failures >= 3:
                    raise RuntimeError("连续三个列表页 HTTP 请求失败，已停止该栏目，请查看失败报告后重试") from exc
        if stats["listed"] != stats["total_reported"]:
            self._failure(category, f"列表总数不一致：读取 {stats['listed']} 条，接口报告 {stats['total_reported']} 条", page_failure=True)

    def _process_news_item(self, item, category, config, stats):
        url = ""
        try:
            self._check_running()
            if not isinstance(item, dict):
                raise ValueError("文章列表项必须是对象")
            url = str(item.get("url") or "").strip()
            url = self._resolve_link(url, category)
            date_value = item.get(config["date_field"])
            list_date = self._parse_date(date_value) if date_value else None
            if list_date is None and not config.get("list_date_optional"):
                raise ValueError("文章列表项缺少发布日期")
            if list_date is not None and ((self.start_date is not None and list_date < self.start_date)
                    or (self.end_date is not None and list_date > self.end_date)):
                stats["outside_range"] += 1
                return
            key = (category, url)
            if key in self._seen:
                stats["duplicates"] += 1
                # 同一栏目可能出现同一微信文章的重复上架项，保留列表总量但只归档一份。
                return
            self._seen.add(key)
            stats["matched"] += 1
            if self.dry_run and list_date is None:
                stats["date_pending"] += 1
            self.discovered_articles.append({
                "category": category, "classification": config["classification"],
                "url": url, "date": list_date.isoformat() if list_date else None,
                "requires_detail_date": list_date is None, "title": item.get("title") or "",
                "article_data": item,
            })
            if self.dry_run:
                return
            from SqlClient import Cs
            existing = Cs.get_successful_record(url, category)
            if existing is not None:
                # 已有记录也必须按其真实发布时间核验年度。
                published = self._parse_date(existing.get("published_date"))
                if ((self.start_date is not None and published < self.start_date)
                        or (self.end_date is not None and published > self.end_date)):
                    stats["outside_range"] += 1
                    return
                self._check_running()
                self._report_successful_record(existing, url, category)
                stats["existing"] += 1
                return
            self._check_running()
            from CollectDetail import Cl
            result = Cl.Collect_dea(
                url, category, list_title=item.get("title"),
                list_date=list_date.isoformat() if list_date else None, article_data=item,
                start_date=self.start_date.isoformat() if self.start_date is not None else None,
                end_date=self.end_date.isoformat() if self.end_date is not None else None,
            )
            if not isinstance(result, dict):
                raise ValueError("详情或附件采集、数据库入库未成功")
            if result.get("success") is not True:
                raise ValueError(result.get("reason") or "详情或附件采集、数据库入库未成功")
            if result.get("skipped"):
                stats["skipped"] += 1
            else:
                self._check_running()
                self._report_successful_record(result.get("article_record"), url, category)
                stats["collected"] += 1
        except InterruptedError:
            raise
        except Exception as exc:
            self._failure(category, str(exc), url=url)
            logger.error("文章采集失败：%s %s：%s", category, url, exc)

    def _check_running(self):
        """在分页和文章边界响应停止信号，不将未完任务标记为成功。"""
        if self.stop_event is not None and self.stop_event.is_set():
            raise InterruptedError("服务已接到停止信号，采集任务保持未完成")

    def _report_successful_record(self, record, url, category):
        """仅登记已确认的采集表主键，跨栏目独立并兼容旧版主网址清单。"""
        if not isinstance(record, dict):
            raise ValueError("采集结果缺少成功入库的记录身份")
        news_id = record.get("id")
        if (not isinstance(news_id, int) or isinstance(news_id, bool) or news_id <= 0
                or record.get("url") != url or record.get("category") != category):
            raise ValueError("成功记录的主键、网址或栏目与本次采集不一致")
        identity = (category, url)
        if news_id in self._reported_records:
            if self._reported_records[news_id] != identity:
                raise ValueError("不同栏目或网址错误复用了同一采集记录主键")
            return
        if identity in self._reported_records.values():
            raise ValueError("同一栏目网址出现多个不同的采集记录主键")
        self._reported_records[news_id] = identity
        self.summary["article_records"].append({"id": news_id, "url": url, "category": category})
        if url not in self._reported_urls:
            self._reported_urls.add(url)
            self.summary["article_urls"].append(url)

    def _failure(self, category, reason, page=None, url=None, page_failure=False):
        """汇总失败原因，供补采和任务完成判断使用。"""
        stats = self.summary["categories"][category]
        stats["page_failures" if page_failure else "failed"] += 1
        self.summary["errors"].append({
            "category": category, "page": page, "url": url, "reason": reason,
        })

    def _resolve_link(self, link, category=None):
        """核对文章来源；微信去除跟踪参数，其他外媒保留原始协议和查询。"""
        base = config_manager.get_base_domain(category)
        if not base:
            raise ValueError(f"未配置栏目网站：{category}")
        absolute = urlsplit(urljoin(base + "/", link.strip()))
        expected = urlsplit(base)
        config = config_manager.get_category_config(category)
        allowed_hosts = (expected.hostname, "mp.weixin.qq.com", *config["external_hosts"])
        if absolute.scheme not in ("http", "https") or absolute.hostname not in allowed_hosts:
            raise ValueError(f"文章地址不属于目标网站：{link}")
        if absolute.port not in (None, 80, 443) or absolute.username or absolute.password:
            raise ValueError(f"文章地址包含非标准端口或身份信息：{link}")
        path = re.sub(r"/{2,}", "/", absolute.path)
        if absolute.hostname == "mp.weixin.qq.com":
            if not re.fullmatch(r"/s(?:/[A-Za-z0-9_-]+)?", path):
                raise ValueError("微信地址不是有效文章路径")
            tracking = {"token", "lang", "scene", "from", "isappinstalled", "clicktime", "enterid",
                        "ascene", "wx_header", "fontgear"}
            parameters = sorted((key, value) for key, value in parse_qsl(absolute.query, keep_blank_values=True)
                                if key not in tracking)
            if path == "/s" and not any(key == "__biz" and value for key, value in parameters):
                raise ValueError("微信文章地址缺少公众号身份")
            return urlunsplit(("https", "mp.weixin.qq.com", path, urlencode(parameters), ""))
        if absolute.hostname in config["external_hosts"]:
            # 外媒查询可能参与签名，片段也可能承载单页应用的文章路由，必须完整保留。
            return urlunsplit((absolute.scheme, absolute.netloc, absolute.path, absolute.query, absolute.fragment))
        if not re.fullmatch(config["detail_path_pattern"], path):
            raise ValueError("文章地址不属于当前栏目详情")
        canonical = urlunsplit(("https", expected.netloc, path, absolute.query, ""))
        patterns = config_manager.get_valid_url_patterns(category)
        if patterns and not any(canonical.startswith(pattern) for pattern in patterns):
            raise ValueError(f"文章地址不属于允许的栏目路径：{canonical}")
        return canonical

    def close(self):
        """释放 HTTP 连接池。"""
        self.session.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    collector = NewsCollector()
    try:
        result = collector.collect_news()
        raise SystemExit(0 if result["success"] else 1)
    finally:
        collector.close()
