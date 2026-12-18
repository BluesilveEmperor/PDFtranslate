"""Functions that can be used for the most common use-cases for pdf2zh.six"""

from __future__ import annotations

import asyncio
import io
import os
import re
import sys
import tempfile
import logging
from time import perf_counter
from asyncio import CancelledError
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from pathlib import Path
from string import Template
from typing import Any, BinaryIO, List, Optional, Dict, TYPE_CHECKING

import numpy as np
import requests

from pdf2zh.converter_docx import convert_to_pdf, is_convertible
from pdfminer.pdfdocument import PDFDocument
from pdfminer.pdfexceptions import PDFValueError
from pdfminer.pdfinterp import PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser
from pymupdf import Document, Font, Page

from pdf2zh.converter import TranslateConverter

if TYPE_CHECKING:
    from pdf2zh.doclayout import OnnxModel
from pdf2zh.pdfinterp import PDFPageInterpreterEx

from pdf2zh.config import ConfigManager
from pdf2zh.app_paths import cache_dir
from pdf2zh.progress import ProgressInfo, create_renderer

NOTO_NAME = "noto"

logger = logging.getLogger(__name__)

noto_list = [
    "am",  # Amharic
    "ar",  # Arabic
    "bn",  # Bengali
    "bg",  # Bulgarian
    "chr",  # Cherokee
    "el",  # Greek
    "gu",  # Gujarati
    "iw",  # Hebrew
    "hi",  # Hindi
    "kn",  # Kannada
    "ml",  # Malayalam
    "mr",  # Marathi
    "ru",  # Russian
    "sr",  # Serbian
    "ta",  # Tamil
    "te",  # Telugu
    "th",  # Thai
    "ur",  # Urdu
    "uk",  # Ukrainian
]


def _xy_cut_cells(
    rects: List[tuple[float, float, float, float]],
    clip: tuple[float, float, float, float],
    axis: int = 0,
    depth: int = 0,
    x_gap: float = 5.0,
    y_gap: float = 4.5,
) -> List[tuple[float, float, float, float]]:
    """对矩形集合做递归 XY 切割，返回叶子单元格矩形。

    rects/clip 均为页面坐标系 (x0, y0, x1, y1)（y 向下）。
    axis=0 沿 x 轴切（切分列），axis=1 沿 y 轴切（切分行）。
    间隔小于阈值的投影区间会被合并，因此单元格内的词间距、
    换行行距不会触发切割，而列间距/行间距会触发切割。
    """
    if depth > 8:
        return [clip]
    a = axis  # (x0, x1) 或 (y0, y1) 在 tuple 中的起始下标
    gap = x_gap if axis == 0 else y_gap
    intervals = sorted((r[a], r[a + 2]) for r in rects)
    merged: list[list[float]] = []
    for s, e in intervals:
        if merged and s - merged[-1][1] < gap:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    if len(merged) <= 1:
        return [clip]
    lo, hi = clip[a], clip[a + 2]
    cuts = [lo] + [
        (merged[k][1] + merged[k + 1][0]) / 2 for k in range(len(merged) - 1)
    ] + [hi]
    result: List[tuple[float, float, float, float]] = []
    for k in range(len(cuts) - 1):
        if axis == 0:
            sub = (cuts[k], clip[1], cuts[k + 1], clip[3])
        else:
            sub = (clip[0], cuts[k], clip[2], cuts[k + 1])
        sub_rects = [
            r for r in rects if sub[a] <= (r[a] + r[a + 2]) / 2 <= sub[a + 2]
        ]
        if not sub_rects:
            continue
        result.extend(
            _xy_cut_cells(sub_rects, sub, 1 - axis, depth + 1, x_gap, y_gap)
        )
    return result or [clip]


def _split_table_cells(
    page: Page,
    region: tuple[float, float, float, float],
    x_gap: float = 5.0,
    y_gap: float = 4.5,
) -> List[tuple[float, float, float, float]]:
    """把表格区域细分为单元格矩形（页面坐标系，y 向下）。

    仅依赖词的几何分布做递归 XY 切割，不依赖表格线，
    因此可以处理三线表等没有竖线的表格。
    切割失败时返回 []，调用方应回退为整表处理。
    """
    x0r, y0r, x1r, y1r = region
    words = page.get_text("words") or []
    rects = [
        (w[0], w[1], w[2], w[3])
        for w in words
        if x0r <= (w[0] + w[2]) / 2 <= x1r and y0r <= (w[1] + w[3]) / 2 <= y1r
    ]
    if not rects:
        return []
    return _xy_cut_cells(rects, (x0r, y0r, x1r, y1r), 0, 0, x_gap, y_gap)


def _bbox_iou(a, b) -> float:
    """计算两个 (x0, y0, x1, y1) 矩形的交并比。"""
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    iw, ih = max(0.0, ix1 - ix0), max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    return inter / (area_a + area_b - inter)


def _dedup_layout_boxes(page_layout) -> List[tuple[str, list[float]]]:
    """合并版式模型输出的高度重叠检测框，返回 (类别名, bbox) 列表。

    模型会对同一区域输出多个框（如同一段表题同时命中 figure_caption 与
    table_caption，或同一个表格输出两个 table 框）。掩码按序填充时这些
    框会互相覆盖，把一段文字切成多个错位段落。这里把 同类别 或 同为
    caption 且 IoU>=0.55 的框合并为并集。
    """
    boxes: List[tuple[str, list[float]]] = []
    for d in page_layout.boxes:
        cls_name = page_layout.names[int(d.cls)]
        bb = d.xyxy.squeeze().tolist()
        target = None
        for k, (mname, mb) in enumerate(boxes):
            if mname == cls_name or (
                mname.endswith("caption") and cls_name.endswith("caption")
            ):
                if _bbox_iou(bb, mb) >= 0.55:
                    target = k
                    break
        if target is None:
            boxes.append((cls_name, bb))
        else:
            mb = boxes[target][1]
            boxes[target] = (
                boxes[target][0],
                [
                    min(mb[0], bb[0]),
                    min(mb[1], bb[1]),
                    max(mb[2], bb[2]),
                    max(mb[3], bb[3]),
                ],
            )
    return boxes


def check_files(files: List[str]) -> List[str]:
    files = [
        f for f in files if not f.startswith("http://")
    ]  # exclude online files, http
    files = [
        f for f in files if not f.startswith("https://")
    ]  # exclude online files, https
    missing_files = [file for file in files if not os.path.exists(file)]
    return missing_files


def translate_patch(
    inf: BinaryIO,
    pages: Optional[list[int]] = None,
    vfont: str = "",
    vchar: str = "",
    thread: int = 0,
    doc_zh: Document = None,
    lang_in: str = "",
    lang_out: str = "",
    service: str = "",
    noto_name: str = "",
    noto: Font = None,
    callback: object = None,
    cancellation_event: asyncio.Event = None,
    model: OnnxModel = None,
    envs: Dict = None,
    prompt: Template = None,
    ignore_cache: bool = False,
    ocr_pages: Optional[set[int]] = None,
    ultrafast: bool = False,
    perf=None,
    text_items=None,
    conf: float = 0.25,
    reserved_classes: str = "abandon,figure,table,isolate_formula,formula_caption",
    **kwarg: Any,
) -> None:
    if ultrafast and not thread:
        thread = 16
    rsrcmgr = PDFResourceManager()
    layout = {}
    device = TranslateConverter(
        rsrcmgr,
        vfont,
        vchar,
        thread,
        layout,
        lang_in,
        lang_out,
        service,
        noto_name,
        noto,
        envs,
        prompt,
        ignore_cache,
    )

    assert device is not None
    device.perf = perf
    device.translator.no_cache = ultrafast and ignore_cache
    obj_patch = {}
    interpreter = PDFPageInterpreterEx(rsrcmgr, device, obj_patch)
    if pages:
        total_pages = len(pages)
    else:
        total_pages = doc_zh.page_count

    parser = PDFParser(inf)
    doc = PDFDocument(parser)
    if ultrafast:
        from pdf2zh.ultrafast import extract_layout, layout_mask

        if text_items is None:
            inf.seek(0)
            started = perf_counter()
            text_items = extract_layout(inf.read(), pages)
            if perf:
                perf.add("layout_extract", perf_counter() - started)
            inf.seek(0)
    pending_pages = []
    # 终端进度渲染器（rich 彩色 / plain 纯色，样式见 pdf2zh/progress.py）。
    # overall 跨阶段单调不减；ultrafast 三阶段权重：
    #   page_scan 0–10% → translate_paragraphs 10–90% → typeset 90–100%
    progress = create_renderer()
    progress.start(total=total_pages, message="Translating")
    overall = 0.0

    def report_progress(
        stage: str, message: str, base: float, span: float
    ) -> None:
        """构造 ProgressInfo 并回调消费方（GUI 网页 / celery / MCP）。"""
        nonlocal overall
        current = progress.current
        total = progress.total or 0
        frac = current / total if total else 1.0
        value = base + span * frac
        if value > overall:
            overall = value
        if callback:
            callback(
                ProgressInfo(
                    stage=stage,
                    current=current,
                    total=total,
                    overall=overall,
                    message=message,
                )
            )

    with (
        progress,
        ThreadPoolExecutor(max_workers=thread) if ultrafast else nullcontext() as pool,
    ):
        if ultrafast:
            device.translation_pool = pool
            device.translation_futures = deque()
        for pageno, page in enumerate(PDFPage.create_pages(doc)):
            if cancellation_event and cancellation_event.is_set():
                raise CancelledError("task cancelled")
            if pages and (pageno not in pages):
                continue
            progress.advance()
            report_progress("page_scan", "Translating", 0.0, 0.1 if ultrafast else 1.0)
            page.pageno = pageno
            page_started = perf_counter() if perf else 0
            if ultrafast:
                if not text_items.get(pageno):
                    logger.info(
                        "[ultrafast perf] page_scan %d: skipped (no native text)",
                        pageno + 1,
                    )
                    continue
                # Inspector coordinates ignore /Rotate; keep content in that frame.
                # The output page retains its original rotation metadata.
                page.rotate = 0
                started = perf_counter()
                layout[page.pageno] = layout_mask(page, text_items.get(pageno, []))
                if perf:
                    perf.add("layout_mask", perf_counter() - started)
            else:
                pix = doc_zh[page.pageno].get_pixmap()
                image = np.frombuffer(pix.samples, np.uint8).reshape(
                    pix.height, pix.width, 3
                )[:, :, ::-1]
                page_layout = model.predict(
                    image,
                    imgsz=int(pix.height / 32) * 32,
                    conf=conf,
                )[0]
                if ocr_pages and pageno in ocr_pages:
                    from pdf2zh.ocr import translate_ocr_page

                    translate_ocr_page(
                        doc_zh[pageno],
                        page_layout,
                        device.translator,
                        noto,
                        thread,
                        cancellation_event,
                    )
                    continue
                # kdtree 是不可能 kdtree 的，不如直接渲染成图片，用空间换时间
                box = np.ones((pix.height, pix.width))
                h, w = box.shape
                vcls = [c.strip() for c in reserved_classes.split(",") if c.strip()]
                # table 不在保护类中 = 用户要求翻译表格内容。
                # 此时把每个表格区域细分为单元格，一个单元格一个段落，
                # 避免整表合并成一个大段落导致译文串列、版式错乱。
                translate_table = "table" not in vcls
                boxes = _dedup_layout_boxes(page_layout)
                next_cls = len(boxes) + 2
                for i, (cls_name, bb) in enumerate(boxes):
                    if cls_name not in vcls:
                        bx0, by0, bx1, by1 = bb
                        x0, y0, x1, y1 = (
                            np.clip(int(bx0 - 1), 0, w - 1),
                            np.clip(int(h - by1 - 1), 0, h - 1),
                            np.clip(int(bx1 + 1), 0, w - 1),
                            np.clip(int(h - by0 + 1), 0, h - 1),
                        )
                        box[y0:y1, x0:x1] = i + 2
                        if translate_table and cls_name == "table":
                            cells = _split_table_cells(
                                doc_zh[page.pageno],
                                (bx0, by0, bx1, by1),
                            )
                            for cx0, cy0, cx1, cy1 in cells:
                                rx0 = np.clip(int(cx0 - 1), 0, w - 1)
                                ry0 = np.clip(int(h - cy1 - 1), 0, h - 1)
                                rx1 = np.clip(int(cx1 + 1), 0, w - 1)
                                ry1 = np.clip(int(h - cy0 + 1), 0, h - 1)
                                if ry1 > ry0 and rx1 > rx0:
                                    box[ry0:ry1, rx0:rx1] = next_cls
                                    next_cls += 1
                for cls_name, bb in boxes:
                    if cls_name in vcls:
                        bx0, by0, bx1, by1 = bb
                        x0, y0, x1, y1 = (
                            np.clip(int(bx0 - 1), 0, w - 1),
                            np.clip(int(h - by1 - 1), 0, h - 1),
                            np.clip(int(bx1 + 1), 0, w - 1),
                            np.clip(int(h - by0 + 1), 0, h - 1),
                        )
                        box[y0:y1, x0:x1] = 0
                layout[page.pageno] = box
            # 新建一个 xref 存放新指令流
            page.page_xref = doc_zh.get_new_xref()  # hack 插入页面的新 xref
            doc_zh.update_object(page.page_xref, "<<>>")
            doc_zh.update_stream(page.page_xref, b"")
            doc_zh[page.pageno].set_contents(page.page_xref)
            interpreter.process_page(page)
            if ultrafast:
                pending_pages.append(page)
            if perf:
                logger.info(
                    "[ultrafast perf] page_scan %d: %.3fs",
                    pageno + 1,
                    perf_counter() - page_started,
                )
        if ultrafast:
            logger.info(
                "[ultrafast perf] document pool: %d tasks, %d workers",
                len(device.translation_futures),
                thread,
            )
            started = perf_counter()
            progress.reset(
                total=len(device.translation_futures),
                message="Translate paragraphs",
            )
            for future in as_completed(device.translation_futures):
                future.result()  # Surface failures before the interpreter's form guards.
                if cancellation_event and cancellation_event.is_set():
                    raise CancelledError("task cancelled")
                progress.advance()
                report_progress(
                    "translate_paragraphs", "Translate paragraphs", 0.1, 0.8
                )
            if perf:
                perf.add("translation", perf_counter() - started)
            device.translation_pool = None
            # ponytail: replay the cheap parser to retain per-page/form font state.
            # A stored paragraph plan is only worthwhile if parsing becomes costly.
            progress.reset(total=len(pending_pages), message="Typeset pages")
            for page in pending_pages:
                if cancellation_event and cancellation_event.is_set():
                    raise CancelledError("task cancelled")
                started = perf_counter()
                interpreter.process_page(page)
                progress.advance()
                report_progress("typeset", "Typeset pages", 0.9, 0.1)
                if perf:
                    logger.info(
                        "[ultrafast perf] page_render %d: %.3fs",
                        page.pageno + 1,
                        perf_counter() - started,
                    )
            assert not device.translation_futures

    device.close()
    return obj_patch


_TESSDATA_MIRRORS = [
    "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/4.1.0/{filename}",
    "https://cdn.jsdelivr.net/gh/tesseract-ocr/tessdata_fast@4.1.0/{filename}",
    "https://gcore.jsdelivr.net/gh/tesseract-ocr/tessdata_fast@4.1.0/{filename}",
    "https://ghfast.top/https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/4.1.0/{filename}",
]


def _tessdata_mirror_templates():
    """Mirror URL templates for tessdata; custom mirrors (env) come first."""
    templates = []
    custom = os.environ.get("PDF2ZH_TESSDATA_MIRRORS", "")
    for template in custom.split(","):
        template = template.strip()
        if template:
            templates.append(template)
    templates.extend(_TESSDATA_MIRRORS)
    return templates


def _ocr_tessdata(language):
    """Use explicit local data, or download requested languages once on demand."""
    if not re.fullmatch(r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*", language):
        raise ValueError("Invalid OCR language; use Tesseract codes such as eng+deu")
    if tessdata := os.environ.get("TESSDATA_PREFIX"):
        return tessdata
    # OCR tessdata 缓存落到程序根目录下的 config/pdf-cache（隐藏），不再写入 ~/.cache/pdf2zh
    cache = cache_dir() / "tessdata" / "4.1.0"
    for code in dict.fromkeys(language.split("+")):
        filename = f"{code}.traineddata"
        target = cache / filename
        if target.exists() and target.stat().st_size > 0:
            continue
        last_exc = None
        tried = []
        for template in _tessdata_mirror_templates():
            url = template.format(filename=filename)
            tried.append(url)
            try:
                response = requests.get(url, timeout=(5, 60))
                response.raise_for_status()
                if len(response.content) < 1024:  # mirror error pages are small
                    raise ValueError("suspiciously small response")
                cache.mkdir(parents=True, exist_ok=True)
                tmp = target.with_name(target.name + ".part")
                tmp.write_bytes(response.content)
                tmp.replace(target)
                logger.info("Downloaded OCR data for '%s' from %s", code, url)
                break
            except (requests.RequestException, OSError, ValueError) as exc:
                last_exc = exc
                logger.warning("OCR data download failed from %s: %s", url, exc)
        else:
            raise RuntimeError(
                f"Could not download OCR data for '{code}' from any of the "
                f"{len(tried)} mirrors tried. Check the language code and "
                f"network connection, or place '{filename}' into '{cache}' "
                "manually, or set TESSDATA_PREFIX to local data."
            ) from last_exc
    return str(cache)


def _ocr_pages(doc, pages, lang_in, cancellation_event):
    """Add a text layer only to selected image-only pages in the working copy."""
    language = os.environ.get("PDF2ZH_OCR_LANGUAGE") or {
        "en": "eng",
        "zh": "chi_sim",
        "zh-cn": "chi_sim",
        "zh-tw": "chi_tra",
        "ja": "jpn",
        "ko": "kor",
        "de": "deu",
        "fr": "fra",
        "es": "spa",
        "it": "ita",
        "pt": "por",
        "ru": "rus",
    }.get(lang_in.lower(), lang_in or "eng")
    ocr_pages = set()
    tessdata = None
    for pageno in range(len(doc)):
        if cancellation_event and cancellation_event.is_set():
            raise CancelledError("task cancelled")
        if pages and pageno not in pages:
            continue
        page = doc[pageno]
        # ponytail: image-only pages; partial scans need region-level OCR later.
        if page.get_text().strip() or not page.get_image_info():
            continue
        logger.info("OCR page %d (%s)", pageno + 1, language)
        if tessdata is None:
            tessdata = _ocr_tessdata(language)
        try:
            data = page.get_pixmap(dpi=300, alpha=False, annots=False).pdfocr_tobytes(
                language=language,
                tessdata=tessdata,
            )
        except RuntimeError as exc:
            raise RuntimeError(
                f"OCR failed on page {pageno + 1} using '{language}' data in {tessdata}. "
                "Check the language data and any TESSDATA_PREFIX override. "
                "Use PDF2ZH_OCR_LANGUAGE to override the OCR language."
            ) from exc
        with Document(stream=data) as recognized:
            if not recognized[0].get_text().strip():
                logger.warning("OCR found no text on page %d", pageno + 1)
                continue
            contents = doc.get_new_xref()
            doc.update_object(contents, "<<>>")
            doc.update_stream(contents, b"")
            page.set_contents(contents)
            page.show_pdf_page(
                page.rect * page.derotation_matrix,
                recognized,
                0,
                rotate=page.rotation,
            )
        ocr_pages.add(pageno)
    return ocr_pages


def translate_stream(
    stream: bytes,
    pages: Optional[list[int]] = None,
    lang_in: str = "",
    lang_out: str = "",
    service: str = "",
    thread: int = 0,
    vfont: str = "",
    vchar: str = "",
    callback: object = None,
    cancellation_event: asyncio.Event = None,
    model: OnnxModel = None,
    envs: Dict = None,
    prompt: Template = None,
    skip_subset_fonts: bool = False,
    ignore_cache: bool = False,
    ultrafast: bool = False,
    perf=None,
    conf: float = 0.25,
    reserved_classes: str = "abandon,figure,table,isolate_formula,formula_caption",
    **kwarg: Any,
):
    if ultrafast and not thread:
        thread = 16
    own_perf = perf is None
    text_items = None
    if ultrafast:
        from pdf2zh.ultrafast import PerfTimer, extract_layout

        if own_perf:
            perf = PerfTimer()
        logger.info(
            "[ultrafast perf] skipped: layout models, rasterization, OCR, font subsetting; "
            "translation cache: %s",
            "off (read/write)" if ignore_cache else "on",
        )
        text_items = extract_layout(stream, pages)
        perf.step("layout_extract")
    font_list = [("tiro", None)]

    font_path = download_remote_fonts(lang_out.lower())
    noto_name = NOTO_NAME
    noto = Font(noto_name, font_path)
    font_list.append((noto_name, font_path))
    if perf:
        perf.step("font_setup")

    doc_en = Document(stream=stream)
    if ultrafast:
        doc_zh = Document(stream=stream)
    else:
        stream = io.BytesIO()
        doc_en.save(stream)
        doc_zh = Document(stream=stream)
    ocr_pages = (
        set() if ultrafast else _ocr_pages(doc_zh, pages, lang_in, cancellation_event)
    )
    page_count = doc_zh.page_count
    if perf:
        perf.step("document_open")
    # font_list = [("GoNotoKurrent-Regular.ttf", font_path), ("tiro", None)]
    font_id = {}
    for pageno, page in enumerate(doc_zh):
        if ultrafast and (
            (pages and pageno not in pages) or not text_items.get(pageno)
        ):
            continue
        for font in font_list:
            font_id[font[0]] = page.insert_font(font[0], font[1])
    xreflen = doc_zh.xref_length()
    for xref in range(1, xreflen):
        for label in ["Resources/", ""]:  # 可能是基于 xobj 的 res
            try:  # xref 读写可能出错
                font_res = doc_zh.xref_get_key(xref, f"{label}Font")
                target_key_prefix = f"{label}Font/"
                if font_res[0] == "xref":
                    resource_xref_id = re.search("(\\d+) 0 R", font_res[1]).group(1)
                    xref = int(resource_xref_id)
                    font_res = ("dict", doc_zh.xref_object(xref))
                    target_key_prefix = ""

                if font_res[0] == "dict":
                    for font in font_list:
                        target_key = f"{target_key_prefix}{font[0]}"
                        font_exist = doc_zh.xref_get_key(xref, target_key)
                        if font_exist[0] == "null":
                            doc_zh.xref_set_key(
                                xref,
                                target_key,
                                f"{font_id[font[0]]} 0 R",
                            )
            except Exception:
                pass

    if perf:
        perf.step("font_resources")
    fp = io.BytesIO()

    doc_zh.save(fp)
    if perf:
        perf.step("working_copy_save")
    obj_patch: dict = translate_patch(fp, **locals())
    if perf:
        perf.step("page_processing")

    for obj_id, ops_new in obj_patch.items():
        # ops_old=doc_en.xref_stream(obj_id)
        # print(obj_id)
        # print(ops_old)
        # print(ops_new.encode())
        doc_zh.update_stream(obj_id, ops_new.encode())
    if perf:
        perf.step("apply_patches")

    doc_en.insert_file(doc_zh)
    for id in range(page_count):
        doc_en.move_page(page_count + id, id * 2 + 1)
    if perf:
        perf.step("bilingual_assembly")
    subset_fonts = not (skip_subset_fonts or ultrafast)
    if subset_fonts:
        doc_zh.subset_fonts(fallback=True)
    # Serialize mono immediately after subsetting it: on some PDFs calling
    # subset_fonts on both docs before either write corrupts the heap and
    # crashes inside pdf_write_document (ACCESS_VIOLATION / heap corruption).
    s_mono = doc_zh.write(deflate=True, garbage=3, use_objstms=1)
    if perf:
        perf.step("font_subset")
    if subset_fonts:
        doc_en.subset_fonts(fallback=True)
    s_dual = doc_en.write(deflate=True, garbage=3, use_objstms=1)
    result = (s_mono, s_dual)
    if perf:
        perf.step("pdf_serialize")
        if own_perf:
            perf.report()
    return result


def convert_to_pdfa(input_path, output_path):
    """
    Convert PDF to PDF/A format

    Args:
        input_path: Path to source PDF file
        output_path: Path to save PDF/A file
    """
    from pikepdf import Dictionary, Name, Pdf

    # Open the PDF file
    pdf = Pdf.open(input_path)

    # Add PDF/A conformance metadata
    metadata = {
        "pdfa_part": "2",
        "pdfa_conformance": "B",
        "title": pdf.docinfo.get("/Title", ""),
        "author": pdf.docinfo.get("/Author", ""),
        "creator": "PDF Math Translate",
    }

    with pdf.open_metadata() as meta:
        meta.load_from_docinfo(pdf.docinfo)
        meta["pdfaid:part"] = metadata["pdfa_part"]
        meta["pdfaid:conformance"] = metadata["pdfa_conformance"]

    # Create OutputIntent dictionary
    output_intent = Dictionary(
        {
            "/Type": Name("/OutputIntent"),
            "/S": Name("/GTS_PDFA1"),
            "/OutputConditionIdentifier": "sRGB IEC61966-2.1",
            "/RegistryName": "http://www.color.org",
            "/Info": "sRGB IEC61966-2.1",
        }
    )

    # Add output intent to PDF root
    if "/OutputIntents" not in pdf.Root:
        pdf.Root.OutputIntents = [output_intent]
    else:
        pdf.Root.OutputIntents.append(output_intent)

    # Save as PDF/A
    pdf.save(output_path, linearize=True)
    pdf.close()


def translate(
    files: list[str],
    output: str = "",
    pages: Optional[list[int]] = None,
    lang_in: str = "",
    lang_out: str = "",
    service: str = "",
    thread: int = 0,
    vfont: str = "",
    vchar: str = "",
    callback: object = None,
    compatible: bool = False,
    cancellation_event: asyncio.Event = None,
    model: OnnxModel = None,
    envs: Dict = None,
    prompt: Template = None,
    skip_subset_fonts: bool = False,
    ignore_cache: bool = False,
    ultrafast: bool = False,
    conf: float = 0.25,
    reserved_classes: str = "abandon,figure,table,isolate_formula,formula_caption",
    **kwarg: Any,
):
    if not files:
        raise PDFValueError("No files to process.")

    missing_files = check_files(files)

    if missing_files:
        print("The following files do not exist:", file=sys.stderr)
        for file in missing_files:
            print(f"  {file}", file=sys.stderr)
        raise PDFValueError("Some files do not exist.")

    result_files = []

    for file in files:
        perf = None
        if ultrafast:
            from pdf2zh.ultrafast import PerfTimer

            perf = PerfTimer()
        if type(file) is str and (
            file.startswith("http://") or file.startswith("https://")
        ):
            print("Online files detected, downloading...")
            try:
                r = requests.get(file, allow_redirects=True)
                if r.status_code == 200:
                    with tempfile.NamedTemporaryFile(
                        suffix=".pdf", delete=False
                    ) as tmp_file:
                        print(f"Writing the file: {file}...")
                        tmp_file.write(r.content)
                        file = tmp_file.name
                else:
                    r.raise_for_status()
            except Exception as e:
                raise PDFValueError(
                    f"Errors occur in downloading the PDF file. Please check the link(s).\nError:\n{e}"
                )

        # Convert doc/docx to PDF if needed
        _converted_pdf = None
        if is_convertible(file):
            _converted_pdf = convert_to_pdf(file)
            filename = os.path.splitext(os.path.basename(file))[0]
            file = _converted_pdf
        else:
            filename = os.path.splitext(os.path.basename(file))[0]

        # If the commandline has specified converting to PDF/A format
        # --compatible / -cp
        if compatible:
            with tempfile.NamedTemporaryFile(
                suffix="-pdfa.pdf", delete=False
            ) as tmp_pdfa:
                print(f"Converting {file} to PDF/A format...")
                convert_to_pdfa(file, tmp_pdfa.name)
                doc_raw = open(tmp_pdfa.name, "rb")
                os.unlink(tmp_pdfa.name)
        else:
            doc_raw = open(file, "rb")
        s_raw = doc_raw.read()
        doc_raw.close()
        if perf:
            perf.step("input_read")

        temp_dir = Path(tempfile.gettempdir())
        file_path = Path(file)
        try:
            if file_path.exists() and file_path.resolve().is_relative_to(
                temp_dir.resolve()
            ):
                file_path.unlink(missing_ok=True)
                logger.debug(f"Cleaned temp file: {file_path}")
        except Exception:
            logger.warning(f"Failed to clean temp file {file_path}", exc_info=True)

        s_mono, s_dual = translate_stream(
            s_raw,
            **locals(),
        )
        file_mono = Path(output) / f"{filename}-mono.pdf"
        file_dual = Path(output) / f"{filename}-dual.pdf"
        doc_mono = open(file_mono, "wb")
        doc_dual = open(file_dual, "wb")
        doc_mono.write(s_mono)
        doc_dual.write(s_dual)
        doc_mono.close()
        doc_dual.close()
        if perf:
            perf.step("output_write")
            perf.report()
        result_files.append((str(file_mono), str(file_dual)))

    return result_files


def download_remote_fonts(lang: str):
    lang = lang.lower()
    LANG_NAME_MAP = {
        **{la: "GoNotoKurrent-Regular.ttf" for la in noto_list},
        **{
            la: f"SourceHanSerif{region}-Regular.ttf"
            for region, langs in {
                "CN": ["zh-cn", "zh-hans", "zh"],
                "TW": ["zh-tw", "zh-hant"],
                "JP": ["ja"],
                "KR": ["ko"],
            }.items()
            for la in langs
        },
    }
    font_name = LANG_NAME_MAP.get(lang, "GoNotoKurrent-Regular.ttf")

    # docker
    font_path = ConfigManager.get("NOTO_FONT_PATH", Path("/app", font_name).as_posix())
    if not Path(font_path).exists():
        from babeldoc.assets.assets import get_font_and_metadata

        font_path, _ = get_font_and_metadata(font_name)
        font_path = font_path.as_posix()

    logger.info(f"use font: {font_path}")

    return font_path
