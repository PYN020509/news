from ConfigManager import load_image_configuration


load_image_configuration()


import argparse
import hashlib
import json
import logging
import os
import signal
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


logger = logging.getLogger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")


def state_identity():
    """把任务报告绑定到数据库和栏目配置，避免更换目标后混用报告。"""
    from ConfigManager import config_manager
    identity = {
        "database_host": os.environ.get("NEWS_DB_HOST"),
        "database_port": os.environ.get("NEWS_DB_PORT", "3306"),
        "database_name": os.environ.get("NEWS_DB_NAME"),
        "site": os.environ.get("NEWS_SITE_ID", "xju"),
        "categories": config_manager.categories_config,
    }
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


@contextmanager
def task_lock(directory):
    """阻止服务和手动补采同时写入同一份状态及文件。"""
    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True)
    lock_path = path / "collector.lock"
    lock_file = lock_path.open("a+b")
    locked = False
    try:
        lock_file.seek(0)
        if lock_path.stat().st_size == 0:
            lock_file.write(b"0")
            lock_file.flush()
        lock_file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            raise RuntimeError("同一目录已有采集进程，请先停止已有服务") from exc
        yield
    finally:
        if locked:
            lock_file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()


@contextmanager
def collection_locks(directory):
    """同时锁定状态目录和资料目录，防止多实例在共享资料目录并发采集。"""
    paths = {Path(directory).resolve(), Path(os.environ.get("NEWS_DATA_DIR", "/var/lib/news/data")).resolve()}
    with ExitStack() as stack:
        for path in sorted(paths, key=str):
            stack.enter_context(task_lock(path))
        yield


def collect(mode, year=None, dry_run=False, stop_event=None):
    """复用既有采集器执行全量或固定年度任务，不在服务中决定执行时间。"""
    collector = None
    try:
        if mode not in ("all", "previous_year"):
            raise ValueError("采集参数只允许 all 或 previous_year")
        if mode == "previous_year":
            year = year if year is not None else datetime.now(SHANGHAI).year - 1
            if not isinstance(year, int) or isinstance(year, bool) or not 1900 <= year < datetime.now(SHANGHAI).year:
                raise ValueError("采集年度必须是已经结束的一九〇〇年及以后的自然年")
        elif year is not None:
            raise ValueError("全量采集不得指定年度")
        if not dry_run:
            from SqlClient import Cs
            Cs.check_schema()
        from CollectLinks import NewsCollector
        collector = NewsCollector(start_date=f"{year}-01-01" if year is not None else None,
                                  end_date=f"{year}-12-31" if year is not None else None,
                                  dry_run=dry_run, stop_event=stop_event)
        return collector.collect_news()
    except Exception as exc:
        logger.exception("采集失败：%s %s", mode, year)
        report = collector.summary if collector is not None and isinstance(collector.summary, dict) else {
            "article_records": [], "article_urls": [], "errors": [],
        }
        report["success"] = False
        report.setdefault("errors", []).append({"reason": str(exc)})
        return report
    finally:
        if collector is not None:
            collector.close()


def collect_year(year, dry_run=False, stop_event=None):
    """保留手动年度补采入口，复用与 HTTP 服务相同的采集逻辑。"""
    return collect("previous_year", year=year, dry_run=dry_run, stop_event=stop_event)


def _supervise_application(application, shutdown_timeout=90.0, reap_timeout=5.0):
    """由容器 PID1 监督唯一应用进程，只在监督父进程回收被收养的子进程。"""
    watched_signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT)
    previous_handlers = {number: signal.getsignal(number) for number in watched_signals}
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, watched_signals)
    pending_signals = []

    def receive_signal(number, _frame):
        pending_signals.append(number)

    def restore_signals():
        for number, handler in previous_handlers.items():
            signal.signal(number, handler)
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)

    try:
        for number in watched_signals:
            signal.signal(number, receive_signal)
        application_pid = os.fork()
    except BaseException:
        restore_signals()
        raise

    if application_pid == 0:
        # 派生前尚未启动工作线程；独立会话只包含本应用及其未另建进程组的子进程。
        for number, handler in previous_handlers.items():
            signal.signal(number, handler)
        try:
            os.setsid()
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        # 正常退出仍交给解释器执行清理，不使用会跳过清理的 os._exit。
        raise SystemExit(application())

    def signal_application(number):
        try:
            os.killpg(application_pid, number)
        except ProcessLookupError:
            # 父进程可能先于子进程 setsid；信号在子进程解除屏蔽后生效。
            try:
                os.kill(application_pid, number)
            except ProcessLookupError:
                pass

    application_status = None
    shutdown_deadline = None
    kill_deadline = None

    def reap_children():
        nonlocal application_status
        for _ in range(256):
            try:
                child_pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return False
            except InterruptedError:
                continue
            if child_pid == 0:
                return True
            if child_pid == application_pid:
                application_status = status
        return True

    def application_exit_code():
        if application_status is None:
            return 128 + signal.SIGKILL
        code = os.waitstatus_to_exitcode(application_status)
        return code if code >= 0 else 128 - code

    try:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        while True:
            while pending_signals:
                number = pending_signals.pop(0)
                signal_application(number)
                if shutdown_deadline is None:
                    shutdown_deadline = time.monotonic() + shutdown_timeout
            has_children = reap_children()
            if not has_children and application_status is None:
                raise RuntimeError("监督进程未取得应用子进程的退出状态")
            if application_status is not None:
                if not has_children:
                    return application_exit_code()
                # 应用已退出时不再等待新业务，只清理仍留在所属进程组内的子进程。
                orphan_deadline = time.monotonic() + reap_timeout
                if shutdown_deadline is None or orphan_deadline < shutdown_deadline:
                    signal_application(signal.SIGTERM)
                    shutdown_deadline = orphan_deadline
            now = time.monotonic()
            if shutdown_deadline is not None and now >= shutdown_deadline and kill_deadline is None:
                logger.warning("应用进程组停止超时，强制结束本应用进程组：%s", application_pid)
                signal_application(signal.SIGKILL)
                kill_deadline = now + reap_timeout
            if kill_deadline is not None and now >= kill_deadline:
                reap_children()
                return application_exit_code()
            time.sleep(0.05)
    except BaseException:
        # 监督自身异常也只处理所属应用，不扫描或终止其它进程组。
        signal_application(signal.SIGKILL)
        deadline = time.monotonic() + reap_timeout
        while reap_children() and time.monotonic() < deadline:
            time.sleep(0.05)
        raise
    finally:
        restore_signals()


def _run_application(argv=None):
    parser = argparse.ArgumentParser(description="新疆大学新闻中心归档采集服务")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="采集后退出，未指定年度时默认采集上一年")
    mode.add_argument("--dry-run", action="store_true", help="只读遍历列表统计，不下载正文、不入库")
    mode.add_argument("--check-db", action="store_true", help="只读检查现有新闻采集表结构")
    mode.add_argument("--init-archive", action="store_true", help="通过电子档案业务接口建立归档库、标签及栏目映射")
    parser.add_argument("--year", type=int, help="手动补采或只读统计的自然年")
    parser.add_argument("--mode", choices=("all", "previous_year"),
                        help="手动采集范围：全部历史或上一自然年")
    args = parser.parse_args(argv)
    if args.year is not None and not (args.once or args.dry_run):
        parser.error("--year 必须与 --once 或 --dry-run 一起使用")
    if args.mode is not None and not (args.once or args.dry_run):
        parser.error("--mode 必须与 --once 或 --dry-run 一起使用")
    if args.mode == "all" and args.year is not None:
        parser.error("--mode all 不允许指定 --year")
    if args.year is not None and not 1900 <= args.year < datetime.now(SHANGHAI).year:
        parser.error("手动年度必须是已经结束的一九〇〇年及以后的自然年")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.check_db:
            from SqlClient import Cs
            Cs.check_schema()
            logger.info("新闻采集表结构检查通过")
            return 0
        if args.init_archive:
            from ArchiveInitializer import initialize_archive
            state_dir = os.environ.get("NEWS_STATE_DIR", "/var/lib/news/state")
            with task_lock(state_dir):
                result = initialize_archive()
            logger.info("归档库初始化完成：%s", json.dumps(result, ensure_ascii=False))
            return 0
        directory = os.environ.get("NEWS_STATE_DIR", "/var/lib/news/state")
        if args.dry_run:
            report = collect(args.mode or "previous_year", year=args.year, dry_run=True)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report.get("success") else 1
        with collection_locks(directory):
            stop = threading.Event()
            signal.signal(signal.SIGTERM, lambda *_: stop.set())
            signal.signal(signal.SIGINT, lambda *_: stop.set())
            if args.once:
                report = collect(args.mode or "previous_year", year=args.year, stop_event=stop)
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return 0 if report.get("success") else 1
            from NewsApp import serve_app
            return serve_app(directory, stop, collect, state_identity())
    except Exception:
        logger.exception("采集服务未完成")
        return 1


def main(argv=None):
    """只有 Linux 容器 PID1 派生监督进程，其他调用保留原有命令行为。"""
    if sys.platform.startswith("linux") and os.getpid() == 1:
        return _supervise_application(lambda: _run_application(argv))
    return _run_application(argv)


if __name__ == "__main__":
    raise SystemExit(main())
