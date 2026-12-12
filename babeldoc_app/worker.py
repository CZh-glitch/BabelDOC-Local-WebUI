#!/usr/bin/env python3
"""
BabelDOC structured translation worker with automatic Scanned PDF detection
and OCRmyPDF preprocessing support.
Reads JSON job config from stdin (so API keys never appear in CLI args or on disk)
and emits structured JSON events prefixed with __BD_EVT__ on stdout.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import multiprocessing as mp
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any

EVENT_PREFIX = "__BD_EVT__"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def emit(event_type: str, **payload: Any) -> None:
    record = {"type": event_type, "ts": round(time.time(), 3), **payload}
    try:
        sys.stdout.write(EVENT_PREFIX + json.dumps(record, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


class EventLogHandler(logging.Handler):
    """Forward relevant BabelDOC log records as structured JSON events."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            if not msg:
                return
            emit(
                "log",
                level=record.levelname.lower(),
                logger=record.name,
                message=msg,
            )
        except Exception:
            pass


def setup_logging(debug: bool = False) -> None:
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.DEBUG if debug else logging.INFO)

    handler = EventLogHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(handler)

    noisy = ("httpx", "httpcore", "http11", "openai", "pdfminer", "peewee", "urllib3")
    for name in noisy:
        lg = logging.getLogger(name)
        lg.setLevel(logging.CRITICAL)
        lg.propagate = False


def check_file_not_locked(path: Path) -> None:
    """Fail fast before spending LLM tokens if a target PDF is currently open/locked."""
    if not path.exists():
        return
    try:
        with open(path, "r+b"):
            pass
    except PermissionError as exc:
        raise PermissionError(
            f"目标文件正被占用（WinError 5），请先在 PDF 阅读器或浏览器中关闭后再试：{path}"
        ) from exc


def compute_final_targets(
    src_path: Path,
    output_raw: str,
    version_mode: str,
    lang_out: str,
    watermark_mode: str = "no_watermark",
) -> tuple[bool, Path, dict[str, Path]]:
    """
    Determine whether output_raw is a file path (.pdf) or directory path,
    and return (is_file_mode, parent_or_dir, expected_final_paths_by_kind).
    """
    cleaned = output_raw.strip().strip("\"'")
    if not cleaned:
        out_dir = src_path.parent / "translated"
        is_file = False
    else:
        is_file = cleaned.lower().endswith(".pdf")
        out_dir = Path(cleaned).parent if is_file else Path(cleaned)

    targets: dict[str, Path] = {}
    if is_file:
        out_file = Path(cleaned)
        if version_mode == "mono":
            targets["mono"] = out_file
        elif version_mode == "dual":
            targets["dual"] = out_file
        else:
            targets["mono"] = out_file.with_name(f"{out_file.stem}_纯中文.pdf")
            targets["dual"] = out_file.with_name(f"{out_file.stem}_中英对照.pdf")
    else:
        lang_tag = (lang_out or "zh").replace("_", "-")
        wm_suffix = ".no_watermark" if watermark_mode != "watermarked" else ""
        if version_mode in ("mono", "both"):
            targets["mono"] = out_dir / f"{src_path.stem}{wm_suffix}.{lang_tag}.mono.pdf"
        if version_mode in ("dual", "both"):
            targets["dual"] = out_dir / f"{src_path.stem}{wm_suffix}.{lang_tag}.dual.pdf"

    return is_file, out_dir, targets


def move_with_replace(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    check_file_not_locked(dst)
    if src.resolve() == dst.resolve():
        return dst
    if dst.exists():
        dst.unlink()
    shutil.move(str(src), str(dst))
    return dst


def find_ocr_binaries() -> dict[str, str | None]:
    """Locate ocrmypdf, tesseract, and optional ghostscript on Windows without requiring reboot."""
    ocrmypdf_exe = shutil.which("ocrmypdf")
    if not ocrmypdf_exe:
        for cand in (
            Path.home() / ".local" / "bin" / "ocrmypdf.exe",
            Path(os.environ.get("APPDATA", "")) / "uv" / "tools" / "ocrmypdf" / "Scripts" / "ocrmypdf.exe",
            Path.home() / "AppData" / "Roaming" / "uv" / "tools" / "ocrmypdf" / "Scripts" / "ocrmypdf.exe",
        ):
            if cand.exists():
                ocrmypdf_exe = str(cand)
                break

    tesseract_exe = shutil.which("tesseract")
    if not tesseract_exe:
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        for cand in (
            local_app / "Programs" / "Tesseract-OCR" / "Library" / "bin" / "tesseract.exe",
            local_app / "Programs" / "Tesseract-OCR" / "tesseract.exe",
            Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe"),
            Path(r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"),
            local_app / "Tesseract-OCR" / "tesseract.exe",
            Path(r"D:\Program Files\Tesseract-OCR\tesseract.exe"),
        ):
            if cand.exists():
                tesseract_exe = str(cand)
                break

    tessdata_dir: str | None = None
    if tesseract_exe:
        t_path = Path(tesseract_exe)
        for td in (
            t_path.parent.parent.parent / "share" / "tessdata",
            t_path.parent / "tessdata",
            t_path.parent.parent / "share" / "tessdata",
        ):
            if td.exists() and (td / "eng.traineddata").exists():
                tessdata_dir = str(td)
                break

    gs_bin_dir: str | None = None
    gs_exe = shutil.which("gswin64c") or shutil.which("gs")
    if gs_exe:
        gs_bin_dir = str(Path(gs_exe).parent)
    else:
        gs_root = Path(r"C:\Program Files\gs")
        if gs_root.exists():
            for child in sorted(gs_root.iterdir(), reverse=True):
                bin_dir = child / "bin"
                if (bin_dir / "gswin64c.exe").exists():
                    gs_bin_dir = str(bin_dir)
                    break

    return {
        "ocrmypdf_exe": ocrmypdf_exe,
        "tesseract_exe": tesseract_exe,
        "tessdata_dir": tessdata_dir,
        "gs_bin_dir": gs_bin_dir,
    }


def classify_pdf_scan(pdf_path: Path) -> dict[str, Any]:
    """Fast scan classifier using PyMuPDF: digital vs scanned_with_text vs scanned_image_only."""
    import pymupdf

    doc = pymupdf.open(str(pdf_path))
    try:
        total_pages = len(doc)
        sample_count = min(total_pages, 6)
        full_img_pages = 0
        low_text_pages = 0
        total_chars = 0

        for idx in range(sample_count):
            pg = doc[idx]
            area = max(pg.rect.width * pg.rect.height, 1.0)
            txt_len = len(pg.get_text("text").strip())
            total_chars += txt_len
            if txt_len < 180:
                low_text_pages += 1

            max_cov = 0.0
            sum_cov = 0.0
            for img in pg.get_image_info(xrefs=True):
                bbox = pymupdf.Rect(img["bbox"])
                inter = bbox & pg.rect
                if not inter.is_empty:
                    cov = (inter.width * inter.height) / area
                    sum_cov += cov
                    if cov > max_cov:
                        max_cov = cov
            if max_cov >= 0.55 or sum_cov >= 0.75:
                full_img_pages += 1

        avg_chars = round(total_chars / max(sample_count, 1), 1)
        if sample_count > 0 and (
            low_text_pages >= sample_count * 0.6 or (avg_chars < 180 and full_img_pages > 0)
        ):
            kind = "scanned_image_only"
            label = "纯图片扫描件（无正文文字层）"
        elif sample_count > 0 and full_img_pages >= sample_count * 0.6:
            kind = "scanned_with_text"
            label = "含文字层扫描件"
        else:
            kind = "digital"
            label = "常规文字版 PDF"

        return {
            "total_pages": total_pages,
            "sampled_pages": sample_count,
            "full_img_pages": full_img_pages,
            "low_text_pages": low_text_pages,
            "avg_chars_per_page": avg_chars,
            "scan_kind": kind,
            "scan_label": label,
        }
    finally:
        doc.close()


def normalize_pages_for_ocrmypdf(pages_str: str | None, total_pages: int) -> str | None:
    """Convert BabelDOC page spec (e.g. '1,2,3-,-5,6-') to OCRmyPDF spec ('1,2,3-N,1-5,6-N')."""
    if not pages_str or not pages_str.strip():
        return None
    parts: list[str] = []
    for raw_part in pages_str.split(","):
        part = raw_part.strip()
        if not part:
            continue
        if "-" in part:
            s_str, e_str = part.split("-", 1)
            start = max(1, int(s_str)) if s_str.strip() else 1
            end = min(total_pages, int(e_str)) if e_str.strip() else total_pages
            if start <= end:
                parts.append(f"{start}-{end}" if start != end else str(start))
        else:
            p = int(part)
            if 1 <= p <= total_pages:
                parts.append(str(p))
    return ",".join(parts) if parts else None


def postprocess_ocrmypdf_output(pdf_path: Path) -> tuple[int, int]:
    """
    Critical fix for OCRmyPDF + BabelDOC compatibility:
    1. OCRmyPDF places its invisible text Form XObject (/OCR-... Do) BEFORE the opaque
       full-page scan image (/Im0 Do). When BabelDOC (--ocr-workaround) writes white
       mask rectangles + translated Chinese text back into /OCR-..., /Im0 paints right
       over the translated text and hides it completely!
       Reordering /OCR-... Do AFTER /Im... Do makes BabelDOC's masks and Chinese text
       render visibly on top while leaving the OCR input PDF visually identical.
    2. Re-encodes bloated >1.5 MB uncompressed/Flate RGB full-page raster scans as
       high-quality JPEG (q=88) so a 4-page scan stays ~2-3 MB instead of 22+ MB.
    Returns (reordered_streams, compressed_images).
    """
    import io
    import pymupdf
    from PIL import Image

    ocr_q_block_re = re.compile(rb"q\s+[^qQ]*?/OCR-[^\s]+\s+Do\s*Q", re.S)
    ocr_bare_re = re.compile(rb"/OCR-[^\s]+\s+Do")

    def reorder_stream_bytes(stream: bytes) -> bytes:
        if b"/OCR-" not in stream or b" Do" not in stream:
            return stream
        matches = list(ocr_q_block_re.finditer(stream))
        if not matches:
            matches = list(ocr_bare_re.finditer(stream))
        if not matches:
            return stream
        parts: list[bytes] = []
        ocr_chunks: list[bytes] = []
        last = 0
        for m in matches:
            parts.append(stream[last : m.start()])
            ocr_chunks.append(m.group(0))
            last = m.end()
        parts.append(stream[last:])
        base = b"".join(parts).strip()
        tail = b"\n".join(ocr_chunks).strip()
        return (base + b"\n" + tail).strip() if base else tail

    reordered = 0
    compressed = 0
    tmp_path = pdf_path.with_name(f".zfix_{pdf_path.name}")

    doc = pymupdf.open(str(pdf_path))
    try:
        # 1. Normalize each page's content stream(s) and move /OCR-... Do to the end
        for pg in doc:
            contents = pg.get_contents()
            if len(contents) > 1:
                pg.clean_contents()
                contents = pg.get_contents()
            for xref in contents:
                s = doc.xref_stream(xref)
                new_s = reorder_stream_bytes(s)
                if new_s != s:
                    doc.update_stream(xref, new_s)
                    reordered += 1

        # Also check any Form XObjects that combine /OCR- and /Im
        for xref in range(1, doc.xref_length()):
            try:
                if not doc.xref_is_stream(xref):
                    continue
                obj_str = doc.xref_object(xref)
                if "/Subtype /Form" not in obj_str:
                    continue
                s = doc.xref_stream(xref)
                if b"/OCR-" in s and b"/Im" in s:
                    new_s = reorder_stream_bytes(s)
                    if new_s != s:
                        doc.update_stream(xref, new_s)
                        reordered += 1
            except Exception:
                continue

        # 2. Compress bloated FlateDecode RGB full-page scans (>1.5 MB per image)
        seen_img_xrefs: set[int] = set()
        for pg in doc:
            for img in pg.get_images(full=True):
                xref = img[0]
                if xref in seen_img_xrefs:
                    continue
                seen_img_xrefs.add(xref)
                try:
                    raw_len = int(doc.xref_get_key(xref, "Length")[1] or "0")
                    if raw_len < 1_500_000:
                        continue
                    flt = doc.xref_get_key(xref, "Filter")[1] or ""
                    if "DCTDecode" in flt or "JPXDecode" in flt:
                        continue
                    smask = doc.xref_get_key(xref, "SMask")[1]
                    if smask and smask != "null":
                        continue
                    pix = pymupdf.Pixmap(doc, xref)
                    if pix.n not in (1, 3):
                        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                    mode = "L" if pix.n == 1 else "RGB"
                    pil_img = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
                    buf = io.BytesIO()
                    pil_img.save(buf, format="JPEG", quality=88, optimize=True)
                    jpg_bytes = buf.getvalue()
                    if len(jpg_bytes) < raw_len * 0.7:
                        pg.replace_image(xref, stream=jpg_bytes)
                        compressed += 1
                except Exception:
                    continue

        doc.save(str(tmp_path), deflate=True, garbage=3)
    finally:
        doc.close()

    if tmp_path.exists():
        if pdf_path.exists():
            pdf_path.unlink()
        shutil.move(str(tmp_path), str(pdf_path))

    return reordered, compressed


def run_ocrmypdf_preprocess(
    src_path: Path,
    working_dir: Path,
    ocr_lang: str,
    ocr_deskew: bool,
    pages_spec: str | None,
    total_pages: int,
    ignore_cache: bool,
) -> Path:
    """Run OCRmyPDF (--force-ocr) to embed a word-level invisible text layer and cache the result."""
    bins = find_ocr_binaries()
    ocrmypdf_exe = bins["ocrmypdf_exe"]
    tesseract_exe = bins["tesseract_exe"]

    if not ocrmypdf_exe:
        raise RuntimeError(
            "未检测到 OCRmyPDF。请先在终端安装：uv tool install ocrmypdf"
        )
    if not tesseract_exe:
        raise RuntimeError(
            "未检测到 Tesseract-OCR 引擎（OCRmyPDF 依赖它进行文字识别）。请先安装 Tesseract-OCR。"
        )

    norm_pages = normalize_pages_for_ocrmypdf(pages_spec, total_pages)
    stat = src_path.stat()
    cache_sig = json.dumps(
        {
            "v": 2,
            "name": src_path.name,
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "lang": ocr_lang,
            "deskew": ocr_deskew,
            "pages": norm_pages or "all",
        },
        sort_keys=True,
    )
    cache_hash = hashlib.sha256(cache_sig.encode("utf-8")).hexdigest()[:12]
    cache_subdir = working_dir / "ocr_cache" / cache_hash
    cache_subdir.mkdir(parents=True, exist_ok=True)
    # Preserve the exact original filename so BabelDOC output filenames match the original PDF stem!
    ocr_out_path = cache_subdir / src_path.name

    if ocr_out_path.exists() and ocr_out_path.stat().st_size > 1000 and not ignore_cache:
        emit(
            "log",
            level="info",
            logger="ocrmypdf",
            message=f"命中 OCRmyPDF 缓存，直接复用已识别的双层 PDF：{ocr_out_path.name}",
        )
        return ocr_out_path

    tmp_out = cache_subdir / f".tmp_{src_path.name}"
    if tmp_out.exists():
        tmp_out.unlink()

    cmd = [
        ocrmypdf_exe,
        "--force-ocr",
        "--output-type",
        "pdf",
        "--optimize",
        "0",
        "--tagged-pdf-mode",
        "ignore",
        "--no-progress-bar",
        "--tesseract-timeout",
        "180",
        "-l",
        ocr_lang or "eng",
    ]
    if ocr_deskew:
        cmd.append("--deskew")
    if norm_pages:
        cmd.extend(["--pages", norm_pages])
    cmd.extend([str(src_path), str(tmp_out)])

    env = os.environ.copy()
    extra_paths = [str(Path(tesseract_exe).parent), str(Path(ocrmypdf_exe).parent)]
    if bins["gs_bin_dir"]:
        extra_paths.append(bins["gs_bin_dir"])
    path_key = next((k for k in env if k.lower() == "path"), "PATH")
    existing_path = env.get(path_key, "")
    env[path_key] = os.pathsep.join(extra_paths) + (
        os.pathsep + existing_path if existing_path else ""
    )
    if bins.get("tessdata_dir"):
        env["TESSDATA_PREFIX"] = str(bins["tessdata_dir"])
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    emit(
        "progress_start",
        stage="OCRmyPDF",
        stage_progress=0.0,
        stage_current=0,
        stage_total=total_pages,
        overall_progress=2.0,
        part_index=1,
        total_parts=1,
    )
    emit(
        "log",
        level="info",
        logger="ocrmypdf",
        message=(
            f"开始 OCRmyPDF 预处理（语言：{ocr_lang or 'eng'}"
            f"{'，自动纠偏' if ocr_deskew else ''}"
            f"{f'，页码：{norm_pages}' if norm_pages else f'，共 {total_pages} 页'}）..."
        ),
    )

    t0 = time.time()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    page_re = re.compile(r"^\s*(\d+)\s+of\s+(\d+)|(\d+)/(\d+)", re.I)

    rc = -1
    last_lines: list[str] = []
    for attempt in range(1, 4):
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
        last_lines = []
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=creationflags,
        )

        assert proc.stdout is not None
        for raw_line in proc.stdout:
            text = raw_line.strip()
            if not text:
                continue
            last_lines.append(text)
            if len(last_lines) > 25:
                last_lines.pop(0)
            emit("log", level="info", logger="ocrmypdf", message=f"[OCRmyPDF] {text}")
            m = page_re.search(text)
            if m:
                cur = int(m.group(1) or m.group(3) or 0)
                tot = int(m.group(2) or m.group(4) or total_pages or 1)
                if tot > 0 and cur <= tot:
                    sp = round(min(100.0, cur * 100.0 / tot), 1)
                    emit(
                        "progress_update",
                        stage="OCRmyPDF",
                        stage_progress=sp,
                        stage_current=cur,
                        stage_total=tot,
                        overall_progress=round(2.0 + sp * 0.13, 2),
                        part_index=1,
                        total_parts=1,
                    )

        rc = proc.wait()
        if rc == 0 and tmp_out.exists():
            break
        tail_joined = " | ".join(last_lines[-6:])
        transient_tess = (
            "did not report its version" in tail_joined
            or "not enough values to unpack" in tail_joined
        )
        if transient_tess and attempt < 3:
            emit(
                "log",
                level="warning",
                logger="ocrmypdf",
                message=f"检测到 Windows 下 Tesseract 偶发空输出，正在自动重试（第 {attempt + 1}/3 次）...",
            )
            continue
        break

    if rc != 0 or not tmp_out.exists():
        tail = " | ".join(last_lines[-5:])
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
        raise RuntimeError(
            f"OCRmyPDF 预处理失败（退出码 {rc}）：{tail or '请检查 OCR 语言包或源 PDF 是否损坏'}"
        )

    if ocr_out_path.exists():
        ocr_out_path.unlink()
    shutil.move(str(tmp_out), str(ocr_out_path))

    reordered, compressed = postprocess_ocrmypdf_output(ocr_out_path)
    emit(
        "log",
        level="info",
        logger="ocrmypdf",
        message=(
            f"OCR 图层置顶校准完成（重排 {reordered} 处文字层，优化 {compressed} 张高体积扫描图，"
            f"处理后大小 {round(ocr_out_path.stat().st_size / (1024 * 1024), 2)} MB）"
        ),
    )

    ocr_elapsed = round(time.time() - t0, 1)
    post_info = classify_pdf_scan(ocr_out_path)
    emit(
        "progress_end",
        stage="OCRmyPDF",
        stage_progress=100.0,
        stage_current=total_pages,
        stage_total=total_pages,
        overall_progress=15.0,
        part_index=1,
        total_parts=1,
    )
    emit(
        "log",
        level="info",
        logger="ocrmypdf",
        message=(
            f"OCRmyPDF 完成（耗时 {ocr_elapsed}s），"
            f"识别后平均每页约 {int(post_info['avg_chars_per_page'])} 字符，即将送入 BabelDOC 翻译..."
        ),
    )
    return ocr_out_path


def make_dummy_translator(lang_in: str, lang_out: str):
    """Used only when skip_translation=True (local pipeline verification without API calls)."""
    from babeldoc.translator.translator import BaseTranslator

    class DummyCounter:
        value = 0

    class NoOpTranslator(BaseTranslator):
        name = "noop"

        def __init__(self, lang_in: str, lang_out: str):
            super().__init__(lang_in=lang_in, lang_out=lang_out, ignore_cache=True)
            self.token_count = DummyCounter()
            self.prompt_token_count = DummyCounter()
            self.completion_token_count = DummyCounter()
            self.cache_hit_prompt_token_count = DummyCounter()

        def do_translate(self, text, rate_limit_params=None):
            return text

        def do_llm_translate(self, text, rate_limit_params=None):
            return text

    return NoOpTranslator(lang_in, lang_out)


async def run_job(cfg: dict[str, Any]) -> int:
    start_ts = time.time()
    debug = bool(cfg.get("debug", False))
    setup_logging(debug=debug)

    src_raw = str(cfg.get("source_file", "")).strip().strip("\"'")
    output_raw = str(cfg.get("output_path", "")).strip().strip("\"'")
    version_mode = str(cfg.get("version_mode", "both")).strip().lower()
    if version_mode not in ("mono", "dual", "both"):
        version_mode = "both"

    lang_in = str(cfg.get("lang_in", "en")).strip() or "en"
    lang_out = str(cfg.get("lang_out", "zh")).strip() or "zh"
    api_base_url = str(cfg.get("api_base_url", "")).strip()
    api_key = str(cfg.get("api_key", "")).strip()
    model = str(cfg.get("model", "")).strip()
    pages = str(cfg.get("pages", "")).strip() or None
    qps = max(1, int(cfg.get("qps", 5) or 5))
    ignore_cache = bool(cfg.get("ignore_cache", False))
    working_dir_raw = str(cfg.get("working_dir", "")).strip().strip("\"'")
    watermark_mode_str = str(cfg.get("watermark_mode", "no_watermark")).strip().lower()
    use_alternating_dual = bool(cfg.get("use_alternating_pages_dual", False))
    no_send_temperature = bool(cfg.get("no_send_temperature", False))
    openai_thinking = str(cfg.get("openai_thinking", "")).strip().lower() or None
    if openai_thinking not in ("enabled", "disabled"):
        openai_thinking = None
    auto_extract_glossary = bool(cfg.get("auto_extract_glossary", True))
    only_include_translated_page = bool(cfg.get("only_include_translated_page", False))
    skip_translation = bool(cfg.get("skip_translation", False))

    ocr_strategy = str(cfg.get("ocr_strategy", "auto")).strip().lower()
    if ocr_strategy not in ("auto", "force_ocr", "workaround_only", "off"):
        ocr_strategy = "auto"
    ocr_lang = str(cfg.get("ocr_lang", "eng")).strip() or "eng"
    ocr_deskew = bool(cfg.get("ocr_deskew", True))

    src_path = Path(src_raw)
    if not src_path.exists() or not src_path.is_file():
        emit("error", message=f"源 PDF 文件不存在：{src_path}")
        return 1
    if src_path.suffix.lower() != ".pdf":
        emit("error", message=f"源文件不是 PDF 格式：{src_path.name}")
        return 1

    if not skip_translation:
        if not api_key:
            emit("error", message="未填写模型 API Key。")
            return 1
        if not model:
            emit("error", message="未填写模型名称。")
            return 1

    is_file_mode, out_dir, expected_targets = compute_final_targets(
        src_path, output_raw, version_mode, lang_out, watermark_mode_str
    )

    # Pre-check locks on target paths before doing heavy work
    for target_path in expected_targets.values():
        check_file_not_locked(target_path)

    out_dir.mkdir(parents=True, exist_ok=True)
    staging_dir: Path | None = None
    babeldoc_output_dir = out_dir
    if is_file_mode:
        staging_dir = Path(tempfile.mkdtemp(prefix="babeldoc_stage_", dir=str(out_dir)))
        babeldoc_output_dir = staging_dir

    working_dir = Path(working_dir_raw) if working_dir_raw else (out_dir / ".babeldoc_work")
    working_dir.mkdir(parents=True, exist_ok=True)

    emit(
        "status",
        stage="initializing",
        message="正在检测 PDF 文字层结构并初始化引擎...",
    )

    try:
        # 1. Inspect scan status and decide OCRmyPDF preprocessing & BabelDOC workaround flags
        scan_info = classify_pdf_scan(src_path)
        scan_kind = scan_info["scan_kind"]
        emit(
            "log",
            level="info",
            logger="scanner",
            message=(
                f"文献预检：{scan_info['scan_label']}（共 {scan_info['total_pages']} 页，"
                f"抽检均页字符约 {int(scan_info['avg_chars_per_page'])}）"
            ),
        )

        effective_input_pdf = src_path
        use_ocr_workaround = False
        use_auto_ocr_workaround = False
        ran_ocrmypdf = False

        if ocr_strategy == "force_ocr":
            effective_input_pdf = run_ocrmypdf_preprocess(
                src_path=src_path,
                working_dir=working_dir,
                ocr_lang=ocr_lang,
                ocr_deskew=ocr_deskew,
                pages_spec=pages,
                total_pages=scan_info["total_pages"],
                ignore_cache=ignore_cache,
            )
            use_ocr_workaround = True
            ran_ocrmypdf = True
        elif ocr_strategy == "auto":
            if scan_kind == "scanned_image_only":
                emit(
                    "log",
                    level="info",
                    logger="scanner",
                    message="检测到纯图片无文字层扫描件，自动启动 OCRmyPDF 写入透明文字层...",
                )
                effective_input_pdf = run_ocrmypdf_preprocess(
                    src_path=src_path,
                    working_dir=working_dir,
                    ocr_lang=ocr_lang,
                    ocr_deskew=ocr_deskew,
                    pages_spec=pages,
                    total_pages=scan_info["total_pages"],
                    ignore_cache=ignore_cache,
                )
                use_ocr_workaround = True
                ran_ocrmypdf = True
            elif scan_kind == "scanned_with_text":
                emit(
                    "log",
                    level="info",
                    logger="scanner",
                    message="检测到含文字层扫描件，已自动启用 BabelDOC 扫描件白底覆盖模式（如发现旧文字层错字较多，可切换「强制 OCR 重建文字层」）。",
                )
                use_auto_ocr_workaround = True
            else:
                # Digital PDF: keep auto_enable_ocr_workaround on as safety net for tiled scans
                use_auto_ocr_workaround = True
        elif ocr_strategy == "workaround_only":
            if scan_kind == "scanned_image_only":
                emit(
                    "log",
                    level="warning",
                    logger="scanner",
                    message="警告：该 PDF 为纯图片扫描件（几乎无文字层），当前策略跳过了 OCRmyPDF，译文可能为空白；建议切换「智能自动」或「强制 OCR」。",
                )
            use_auto_ocr_workaround = True
        else:
            # strict off
            use_ocr_workaround = False
            use_auto_ocr_workaround = False

        # 2. Initialize BabelDOC engine
        import babeldoc.format.pdf.high_level as high_level
        from babeldoc.docvision.doclayout import DocLayoutModel
        from babeldoc.format.pdf.translation_config import (
            TranslationConfig,
            WatermarkOutputMode,
        )
        from babeldoc.translator.translator import (
            OpenAITranslator,
            set_translate_rate_limiter,
        )

        high_level.init()

        if skip_translation:
            translator = make_dummy_translator(lang_in, lang_out)
        else:
            translator_kwargs: dict[str, Any] = {}
            if openai_thinking is not None:
                translator_kwargs["thinking"] = openai_thinking
            translator = OpenAITranslator(
                lang_in=lang_in,
                lang_out=lang_out,
                model=model,
                base_url=api_base_url or None,
                api_key=api_key,
                ignore_cache=ignore_cache,
                send_temperature=not no_send_temperature,
                **translator_kwargs,
            )

        set_translate_rate_limiter(qps)
        doc_layout_model = DocLayoutModel.load_onnx()

        if watermark_mode_str == "watermarked":
            wm_mode = WatermarkOutputMode.Watermarked
        elif watermark_mode_str == "both":
            wm_mode = WatermarkOutputMode.Both
        else:
            wm_mode = WatermarkOutputMode.NoWatermark

        no_dual = version_mode == "mono"
        no_mono = version_mode == "dual"

        config = TranslationConfig(
            input_file=str(effective_input_pdf),
            font=None,
            pages=pages,
            output_dir=str(babeldoc_output_dir),
            translator=translator,
            term_extraction_translator=translator,
            debug=debug,
            lang_in=lang_in,
            lang_out=lang_out,
            no_dual=no_dual,
            no_mono=no_mono,
            qps=qps,
            doc_layout_model=doc_layout_model,
            use_rich_pbar=False,
            use_alternating_pages_dual=use_alternating_dual,
            watermark_output_mode=wm_mode,
            report_interval=0.2,
            working_dir=working_dir,
            ocr_workaround=use_ocr_workaround,
            auto_enable_ocr_workaround=use_auto_ocr_workaround,
            auto_extract_glossary=auto_extract_glossary if not skip_translation else False,
            only_include_translated_page=only_include_translated_page if pages else False,
            skip_translation=skip_translation,
        )

        getattr(doc_layout_model, "init_font_mapper", lambda _x: None)(config)

        emit(
            "status",
            stage="started",
            message=f"开始执行 BabelDOC 翻译管线：{src_path.name}",
        )

        # If OCRmyPDF ran (0 -> 15%), scale BabelDOC overall progress cleanly into 15% -> 100%
        progress_offset = 15.0 if ran_ocrmypdf else 0.0
        progress_scale = 0.85 if ran_ocrmypdf else 1.0

        translate_result = None
        async for event in high_level.async_translate(config):
            ev_type = event.get("type")
            if ev_type == "stage_summary":
                stages = list(event.get("stages", []))
                if ran_ocrmypdf:
                    stages.insert(0, {"name": "OCRmyPDF", "percent": 0.15})
                emit(
                    "stage_summary",
                    stages=stages,
                    part_index=event.get("part_index", 0),
                    total_parts=event.get("total_parts", 1),
                    ocr_done=ran_ocrmypdf,
                )
            elif ev_type in ("progress_start", "progress_update", "progress_end"):
                raw_overall = float(event.get("overall_progress", 0.0))
                scaled_overall = round(progress_offset + raw_overall * progress_scale, 2)
                emit(
                    ev_type,
                    stage=event.get("stage", ""),
                    stage_progress=round(float(event.get("stage_progress", 0.0)), 2),
                    stage_current=int(event.get("stage_current", 0)),
                    stage_total=int(event.get("stage_total", 0)),
                    overall_progress=scaled_overall,
                    part_index=int(event.get("part_index", 1) or 1),
                    total_parts=int(event.get("total_parts", 1) or 1),
                )
            elif ev_type == "error":
                err_obj = event.get("error")
                err_text = str(err_obj) if err_obj else "BabelDOC 返回未知翻译错误"
                if "Scanned PDF" in err_text:
                    err_text = (
                        f"{err_text}（请在界面中将「扫描件处理策略」设为「智能自动」或「强制 OCRmyPDF 重建文字层」）"
                    )
                emit("error", message=err_text)
                return 1
            elif ev_type == "finish":
                translate_result = event.get("translate_result")
                break

        if translate_result is None:
            emit("error", message="翻译流程提前结束，未生成输出文件。")
            return 1

        generated: list[tuple[str, Path]] = []
        mono_src = getattr(translate_result, "mono_pdf_path", None)
        dual_src = getattr(translate_result, "dual_pdf_path", None)

        if mono_src and Path(mono_src).exists():
            generated.append(("mono", Path(mono_src)))
        if dual_src and Path(dual_src).exists():
            generated.append(("dual", Path(dual_src)))

        if not generated:
            emit("error", message="未检测到生成的 PDF 输出文件，请检查日志。")
            return 1

        final_outputs: list[dict[str, Any]] = []
        for kind, gen_path in generated:
            if is_file_mode and kind in expected_targets:
                final_path = move_with_replace(gen_path, expected_targets[kind])
            else:
                final_path = gen_path
            size_bytes = final_path.stat().st_size if final_path.exists() else 0
            final_outputs.append(
                {
                    "kind": kind,
                    "label": "纯中文版" if kind == "mono" else "中英对照版",
                    "path": str(final_path),
                    "name": final_path.name,
                    "size_bytes": size_bytes,
                }
            )

        term_usage = getattr(config, "term_extraction_token_usage", {}) or {}
        tokens = {
            "total": int(getattr(getattr(translator, "token_count", None), "value", 0)),
            "prompt": int(
                getattr(getattr(translator, "prompt_token_count", None), "value", 0)
            ),
            "completion": int(
                getattr(getattr(translator, "completion_token_count", None), "value", 0)
            ),
            "cache_hit": int(
                getattr(
                    getattr(translator, "cache_hit_prompt_token_count", None),
                    "value",
                    0,
                )
            ),
            "term_total": int(term_usage.get("total_tokens", 0)),
        }

        elapsed = round(time.time() - start_ts, 2)
        emit(
            "finish",
            outputs=final_outputs,
            total_seconds=elapsed,
            tokens=tokens,
            ocr_used=ran_ocrmypdf,
            scan_kind=scan_kind,
        )
        return 0

    except PermissionError as exc:
        emit("error", message=str(exc))
        return 1
    except Exception as exc:
        tb = traceback.format_exc()
        emit("log", level="error", logger="worker", message=tb)
        emit("error", message=f"翻译执行失败：{type(exc).__name__}: {exc}")
        return 1
    finally:
        if staging_dir and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            emit("error", message="未收到任务配置数据。")
            return 1
        cfg = json.loads(raw)
    except Exception as exc:
        emit("error", message=f"任务配置解析失败：{exc}")
        return 1

    return asyncio.run(run_job(cfg))


if __name__ == "__main__":
    if sys.platform in ("darwin", "win32"):
        try:
            mp.set_start_method("spawn")
        except RuntimeError:
            pass
    raise SystemExit(main())
