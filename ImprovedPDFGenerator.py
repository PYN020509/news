#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在受监督的独立进程中生成本地 PDF，限制解码预算并回收浏览器进程组。"""

import asyncio
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
from urllib.request import url2pathname
import uuid
import warnings


PDF_SLOT = threading.BoundedSemaphore(1)


def _positive_limit(name, default, maximum):
    """读取有明确上界的资源预算，配置错误时停止当前 PDF。"""
    value = int(os.environ.get(name, str(default)))
    if not 1 <= value <= maximum:
        raise ValueError("PDF 资源配置超出范围：" + name)
    return value


def _terminate_worker(process):
    """只终止本次创建的进程组，并等待直接子进程被回收。"""
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        # 直接子进程已退出时，组内仍可能留有浏览器后代。
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=10, check=False)
        if process.poll() is None:
            process.kill()
    process.wait(timeout=10)


def _svg_pixels(path):
    """只读取 SVG 尺寸，禁止实体声明和无界画布。"""
    from lxml import etree

    if path.stat().st_size > 10 * 1024 * 1024:
        raise ValueError("SVG 超过十兆字节")
    content = path.read_bytes()
    if b"<!DOCTYPE" in content.upper() or b"<!ENTITY" in content.upper():
        raise ValueError("SVG 包含不允许的实体声明")
    root = etree.fromstring(content, etree.XMLParser(resolve_entities=False, no_network=True))
    dimensions = []
    factors = {None: 1, "px": 1, "pt": 96 / 72, "in": 96, "cm": 96 / 2.54, "mm": 96 / 25.4}
    for key in ("width", "height"):
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)(px|pt|in|cm|mm)?\s*", root.get(key, ""))
        if match:
            dimensions.append(float(match[1]) * factors[match[2]])
    if len(dimensions) != 2:
        viewbox = re.split(r"[\s,]+", root.get("viewBox", "").strip())
        if len(viewbox) != 4:
            raise ValueError("SVG 缺少可核验的固定尺寸或 viewBox")
        dimensions = [float(viewbox[2]), float(viewbox[3])]
    if any(not math.isfinite(value) or value <= 0 for value in dimensions):
        raise ValueError("SVG 画布尺寸不正确")
    return math.ceil(dimensions[0]) * math.ceil(dimensions[1])


def _verify_assets(directory, limits):
    """逐项核验完整资源及图像像素预算，不裁剪或丢弃原始图片。"""
    from PIL import Image

    manifest = directory / "assets.json"
    if manifest.stat().st_size > 1024 * 1024:
        raise ValueError("归档资源清单超过一兆字节")
    assets = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(assets, list) or len(assets) > 500:
        raise ValueError("归档资源清单格式不正确或条目过多")
    paths = set()
    pixels = images = 0
    Image.MAX_IMAGE_PIXELS = limits["image_pixels"]
    for asset in assets:
        resource = (directory / asset["file"]).resolve()
        if resource.parent != directory or not resource.is_file():
            raise ValueError("归档资源不存在或超出当前文章目录")
        with resource.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if resource.stat().st_size != asset["bytes"] or digest != asset["sha256"]:
            raise ValueError("归档资源 SHA-256 与清单不一致")
        paths.add(resource)
        if asset["kind"] != "image":
            continue
        images += 1
        if images > limits["images"]:
            raise ValueError("单篇 PDF 图片数量超过预算")
        if resource.suffix.lower() == ".svg":
            count = _svg_pixels(resource)
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(resource) as image:
                    frame_pixels = image.width * image.height
                    if frame_pixels <= 0 or frame_pixels > limits["image_pixels"]:
                        raise ValueError("单张图片像素超过 PDF 解码预算")
                    count = frame_pixels * getattr(image, "n_frames", 1)
                    image.verify()
        if count > limits["image_pixels"]:
            raise ValueError("单张图片及动画帧像素超过 PDF 解码预算")
        pixels += count
        if pixels > limits["total_pixels"]:
            raise ValueError("单篇 PDF 图片总像素超过预算，原图已保留")
    return paths


async def _render_pdf(payload):
    """单个工作进程只打开一个浏览器、上下文及页面。"""
    from playwright.async_api import async_playwright

    directory, html_path = Path(payload["directory"]), Path(payload["html_path"])
    if html_path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("归档 HTML 超过十六兆字节")
    allowed = _verify_assets(directory, payload["limits"]) | {html_path}
    blocked = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, timeout=30000)
        context = None
        try:
            context = await browser.new_context(java_script_enabled=True,
                                                viewport={"width": 704, "height": 1000})
            context.set_default_timeout(15000)

            async def local_only(route):
                address = urlsplit(route.request.url)
                if route.request.resource_type == "media":
                    # PDF 只打印封面，原视频仍完整保存在归档目录。
                    await route.abort()
                elif address.scheme == "file" and Path(url2pathname(address.path)).resolve() in allowed:
                    await route.continue_()
                elif address.scheme in {"data", "blob"}:
                    await route.continue_()
                else:
                    blocked.append(route.request.url[:200])
                    await route.abort()

            await context.route("**/*", local_only)
            page = await context.new_page()
            await page.emulate_media(media="print")
            await page.goto(html_path.as_uri(), wait_until="load", timeout=45000)
            # 原图已逐项核验，浏览器顺序解码正文，避免并行重复解码候选图。
            await page.evaluate("""async limits => {
                await document.fonts.ready;
                const nodes = Array.from(document.querySelectorAll('*'));
                if (nodes.length > 20000) throw new Error('正文节点数量超过 PDF 预算');
                if (document.images.length > limits.images) throw new Error('正文图片数量超过 PDF 预算');
                for (const image of document.images) {
                    await image.decode();
                    if (!image.complete || image.naturalWidth === 0) throw new Error('正文图片未完整解码');
                }
                const sources = new Set();
                for (const node of nodes) {
                    for (const match of getComputedStyle(node).backgroundImage.matchAll(/url\\(["']?([^"')]+)["']?\\)/g)) {
                        sources.add(match[1]);
                    }
                }
                if (sources.size > limits.images) throw new Error('背景图片数量超过 PDF 预算');
                for (const source of sources) {
                    const image = new Image();
                    image.src = source;
                    await image.decode();
                    if (image.naturalWidth === 0) throw new Error('背景图片未完整解码');
                    image.src = '';
                }
                if (document.documentElement.scrollHeight > limits.pages * 1032) {
                    throw new Error('正文版面高度超过 PDF 预算');
                }
            }""", payload["limits"])
            if blocked:
                raise ValueError("PDF 正文包含未归档的资源引用")
            await page.pdf(path=payload["temporary"], format="A4", print_background=True,
                           margin={"top": "12mm", "right": "12mm", "bottom": "12mm", "left": "12mm"},
                           display_header_footer=False)
        finally:
            if context is not None:
                try:
                    await asyncio.wait_for(context.close(), timeout=5)
                except Exception:
                    pass
            try:
                await asyncio.wait_for(browser.close(), timeout=5)
            except Exception:
                pass


def _pdf_worker():
    """内部子进程入口，异常只返回当前 PDF 的失败信息。"""
    try:
        data = sys.stdin.buffer.read(65537)
        if len(data) > 65536:
            raise ValueError("PDF 工作参数超过长度限制")
        payload = json.loads(data.decode("utf-8"))
        asyncio.run(asyncio.wait_for(_render_pdf(payload), timeout=payload["timeout"]))
        print(json.dumps({"success": True}), flush=True)
        return 0
    except BaseException as error:
        print(json.dumps({"success": False, "error": str(error)[:2000]}, ensure_ascii=False), flush=True)
        return 1


class ImprovedPDFGenerator:
    """保留原调用入口，父进程对工作进程施加硬截止。"""

    def __init__(self, output_dir="./pdf_output"):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.logger = logging.getLogger(__name__)

    @staticmethod
    def generate_filename(title):
        """沿用原有 PDF 文件命名约定。"""
        return hashlib.md5(title.encode("utf-8")).hexdigest() + ".pdf"

    async def generate_pdf(self, url, save_path, title, archived_html=None,
                           stop_event=None, timeout_seconds=None):
        """超时、停止和失败均回收进程组，完整成功后才替换正式 PDF。"""
        acquired = False
        process = None
        temporary = None
        try:
            seconds = _positive_limit("NEWS_PDF_TIMEOUT_SECONDS", 180, 1800)
            if timeout_seconds is not None:
                seconds = min(seconds, float(timeout_seconds))
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("PDF 剩余处理时间必须为正数")
            deadline = time.monotonic() + seconds
            while not acquired:
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError("PDF 已接到停止信号或文章处理已超时")
                if time.monotonic() >= deadline:
                    raise TimeoutError("PDF 等待工作进程超过总时限")
                acquired = PDF_SLOT.acquire(blocking=False)
                if not acquired:
                    await asyncio.sleep(0.1)
            directory = Path(save_path).resolve()
            html_path = Path(archived_html or directory / "content.html").resolve()
            if html_path.parent != directory or not html_path.is_file():
                raise ValueError("PDF 必须使用当前文章目录内已归档的 content.html")
            target = directory / self.generate_filename(title)
            temporary = directory / (target.name + "." + uuid.uuid4().hex + ".part")
            limits = {
                "images": _positive_limit("NEWS_PDF_MAX_IMAGES", 120, 500),
                "image_pixels": _positive_limit("NEWS_PDF_MAX_IMAGE_PIXELS", 12000000, 100000000),
                "total_pixels": _positive_limit("NEWS_PDF_MAX_TOTAL_IMAGE_PIXELS", 24000000, 200000000),
                "pages": _positive_limit("NEWS_PDF_MAX_PAGES", 120, 2000),
                "pdf_bytes": _positive_limit("NEWS_PDF_MAX_BYTES", 32 * 1024 * 1024, 256 * 1024 * 1024),
            }
            payload = json.dumps({"directory": str(directory), "html_path": str(html_path),
                                  "temporary": str(temporary), "limits": limits,
                                  "timeout": max(0.1, deadline - time.monotonic())}).encode("utf-8")
            if len(payload) > 65536:
                raise ValueError("PDF 工作参数超过长度限制")
            command = [sys.executable, "-c",
                       "import sys; sys.path.insert(0, sys.argv[1]); "
                       "from ImprovedPDFGenerator import _pdf_worker; sys.exit(_pdf_worker())",
                       str(Path(__file__).resolve().parent)]
            environment = {key: value for key, value in os.environ.items()
                           if not key.startswith(("NEWS_DB_", "ERMS_"))
                           and key not in {"NEWS_API_TOKEN", "NEWS_CONFIG_FILE"}}
            environment.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
            with tempfile.TemporaryFile() as output:
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output,
                                           stderr=output, env=environment, start_new_session=os.name == "posix")
                process.stdin.write(payload)
                process.stdin.close()
                while process.poll() is None:
                    if stop_event is not None and stop_event.is_set():
                        raise InterruptedError("PDF 已接到停止信号或文章处理已超时")
                    if time.monotonic() >= deadline:
                        raise TimeoutError("PDF 生成超过总时限，已终止浏览器进程组")
                    if temporary.exists() and temporary.stat().st_size > limits["pdf_bytes"]:
                        raise ValueError("生成的 PDF 超过文件大小预算")
                    await asyncio.sleep(0.1)
                process.wait()
                output.seek(0, os.SEEK_END)
                output.seek(max(0, output.tell() - 8192))
                lines = output.read().decode("utf-8", "replace").splitlines()
                result = json.loads(lines[-1]) if lines else {}
                if process.returncode != 0 or result.get("success") is not True:
                    raise RuntimeError("PDF 工作进程失败：" + str(result.get("error", "未返回有效结果")))
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError("PDF 完成时收到停止信号，未登记成功")
                if not temporary.is_file() or temporary.stat().st_size > limits["pdf_bytes"]:
                    raise ValueError("PDF 结果不存在或超过文件大小预算")
                with temporary.open("rb") as stream:
                    if stream.read(5) != b"%PDF-":
                        raise ValueError("生成结果不是有效 PDF")
                os.replace(temporary, target)
                return str(target)
        except Exception:
            self.logger.exception("本地归档 PDF 生成失败：%s", url)
            return None
        finally:
            try:
                if process is not None:
                    _terminate_worker(process)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
                if acquired:
                    PDF_SLOT.release()
