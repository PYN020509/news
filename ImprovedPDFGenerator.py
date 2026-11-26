#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从已归档的本地正文生成 PDF，禁止再次依赖远端懒加载。"""

import hashlib
import json
import logging
import os
from pathlib import Path


class ImprovedPDFGenerator:
    """保留既有生成入口，只接受本次已完成资源归档的正文。"""

    def __init__(self, output_dir="./pdf_output"):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.logger = logging.getLogger(__name__)

    @staticmethod
    def generate_filename(title):
        """沿用原有 PDF 文件命名约定。"""
        return hashlib.md5(title.encode("utf-8")).hexdigest() + ".pdf"

    async def generate_pdf(self, url, save_path, title, archived_html=None):
        """本地所有正文图片解码成功后生成 PDF；失败不得保留成功结果。"""
        try:
            from playwright.async_api import async_playwright

            directory = Path(save_path).resolve()
            html_path = Path(archived_html or directory / "content.html").resolve()
            if html_path.parent != directory or not html_path.is_file():
                raise ValueError("PDF 必须使用当前文章目录内已归档的 content.html")
            asset_manifest = json.loads((directory / "assets.json").read_text(encoding="utf-8"))
            image_urls = []
            for asset in asset_manifest:
                resource = (directory / asset["file"]).resolve()
                if resource.parent != directory or not resource.is_file():
                    raise ValueError("归档资源不存在或超出当前文章目录")
                with resource.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if resource.stat().st_size != asset["bytes"] or digest != asset["sha256"]:
                    raise ValueError("归档资源 SHA-256 与清单不一致")
                if asset["kind"] == "image":
                    image_urls.append(resource.as_uri())
            target = directory / self.generate_filename(title)
            temporary = Path(str(target) + ".part")
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True)
                try:
                    context = await browser.new_context(java_script_enabled=True)

                    async def local_only(route):
                        if route.request.url.startswith(("file://", "data:", "blob:")):
                            await route.continue_()
                        else:
                            await route.abort()

                    await context.route("**/*", local_only)
                    page = await context.new_page()
                    await page.goto(html_path.as_uri(), wait_until="load", timeout=60000)
                    # 候选图、背景图及 SVG 引用也必须实际解码，不能只检查当前 img.src。
                    await page.evaluate("""async sources => {
                        await Promise.all(sources.map(src => new Promise((resolve, reject) => {
                            const image = new Image();
                            image.onload = async () => {
                                try {
                                    await image.decode();
                                    if (image.naturalWidth === 0) throw new Error('归档图片尺寸为零');
                                    resolve();
                                } catch (error) { reject(error); }
                            };
                            image.onerror = () => reject(new Error('归档图片无法加载'));
                            image.src = src;
                        })));
                    }""", image_urls)
                    await page.wait_for_function("""
                        () => Array.from(document.images).every(image => image.complete)
                    """, timeout=60000)
                    await page.evaluate("""async () => {
                        await document.fonts.ready;
                        const nodes = Array.from(document.images);
                        await Promise.all(nodes.map(image => image.decode()));
                        const missing = nodes.filter(image => !image.complete || image.naturalWidth === 0);
                        if (missing.length) throw new Error(`正文仍有 ${missing.length} 张图片未完成解码`);
                        const backgroundUrls = [];
                        for (const node of document.querySelectorAll('[style]')) {
                            for (const match of getComputedStyle(node).backgroundImage.matchAll(/url\\(["']?([^"')]+)["']?\\)/g)) {
                                backgroundUrls.push(match[1]);
                            }
                        }
                        await Promise.all(backgroundUrls.map(src => new Promise((resolve, reject) => {
                            const image = new Image();
                            image.onload = () => image.naturalWidth > 0 ? resolve() : reject(new Error('背景图片为空'));
                            image.onerror = () => reject(new Error('背景图片加载失败'));
                            image.src = src;
                        })));
                    }""")
                    await page.pdf(
                        path=str(temporary), format="A4", print_background=True,
                        margin={"top": "12mm", "right": "12mm", "bottom": "12mm", "left": "12mm"},
                        display_header_footer=False,
                    )
                    with temporary.open("rb") as stream:
                        if stream.read(5) != b"%PDF-":
                            raise ValueError("生成结果不是有效 PDF")
                    os.replace(temporary, target)
                    return str(target)
                finally:
                    await browser.close()
        except Exception:
            self.logger.exception("本地归档 PDF 生成失败：%s", url)
            return None
