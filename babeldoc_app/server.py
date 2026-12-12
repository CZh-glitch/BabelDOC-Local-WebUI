#!/usr/bin/env python3
"""
Local HTTP + SSE backend for BabelDOC PDF Translation Web UI.
Includes automatic Scanned PDF detection and OCRmyPDF toolchain status discovery.
Uses Python 3 standard library only (zero extra pip dependencies required).
Binds strictly to 127.0.0.1.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

APP_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = APP_DIR.parent
HTML_FILE = WORKSPACE_DIR / "babeldoc_webui.html"
WORKER_SCRIPT = APP_DIR / "worker.py"
HISTORY_FILE = APP_DIR / "history.json"
EVENT_PREFIX = "__BD_EVT__"

STAGE_ZH_MAP = {
    "initializing": "初始化引擎与预检文献",
    "OCRmyPDF": "OCRmyPDF 文字层识别",
    "started": "准备解析文献",
    "Parse PDF and Create Intermediate Representation": "解析 PDF 与构建中间结构",
    "DetectScannedFile": "扫描件与版面类型检测",
    "Parse Page Layout": "版面布局识别 (ONNX)",
    "Parse Table": "表格结构解析",
    "Parse Paragraphs": "段落切分与重组",
    "Parse Formulas and Styles": "公式与排版样式识别",
    "Extract Terms": "自动提取专业术语",
    "Translate Paragraphs": "大模型段落翻译",
    "Typesetting": "中文排版与行距重排",
    "Add Fonts": "嵌入中文字体",
    "Generate drawing instructions": "生成 PDF 绘制指令",
    "Subset font": "字体子集化压缩",
    "Save PDF": "保存输出 PDF 文件",
}


def stage_to_zh(name: str) -> str:
    if not name:
        return "处理中"
    return STAGE_ZH_MAP.get(name, name)


def clean_path_str(raw: str) -> str:
    return (raw or "").strip().strip("\"'")


def find_babeldoc_cli() -> str | None:
    found = shutil.which("babeldoc")
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / "babeldoc.exe"
    if local_bin.exists():
        return str(local_bin)
    return None


def detect_ocr_runtime() -> dict[str, Any]:
    """Detect OCRmyPDF and Tesseract-OCR availability dynamically."""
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

    ocrmypdf_ver = None
    if ocrmypdf_exe:
        try:
            r = subprocess.run(
                [ocrmypdf_exe, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
            if r.returncode == 0:
                ocrmypdf_ver = (r.stdout or r.stderr).strip().splitlines()[0]
        except Exception:
            pass

    tesseract_ver = None
    if tesseract_exe:
        for _ in range(5):
            try:
                r = subprocess.run(
                    [tesseract_exe, "--version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=8,
                )
                txt = (r.stdout or r.stderr or "").strip()
                if r.returncode == 0 and txt:
                    first = txt.splitlines()[0]
                    tesseract_ver = first.replace("tesseract ", "").strip()
                    break
            except Exception:
                break

    ready = bool(ocrmypdf_exe and tesseract_exe and ocrmypdf_ver and tesseract_ver)
    missing: list[str] = []
    if not ocrmypdf_exe:
        missing.append("OCRmyPDF")
    if not tesseract_exe:
        missing.append("Tesseract-OCR")

    return {
        "ready": ready,
        "ocrmypdf_version": ocrmypdf_ver,
        "tesseract_version": tesseract_ver,
        "missing": missing,
    }


def detect_babeldoc_runtime() -> dict[str, Any]:
    """Locate BabelDOC's uv/venv Python interpreter and CLI binary."""
    candidates: list[Path] = []

    uv_bin = shutil.which("uv")
    if uv_bin:
        try:
            proc = subprocess.run(
                [uv_bin, "tool", "dir"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                tool_dir = Path(proc.stdout.strip())
                candidates.append(tool_dir / "babeldoc" / "Scripts" / "python.exe")
                candidates.append(tool_dir / "babeldoc" / "bin" / "python")
        except Exception:
            pass

    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(
            Path(appdata) / "uv" / "tools" / "babeldoc" / "Scripts" / "python.exe"
        )
    candidates.append(
        Path.home() / "AppData" / "Roaming" / "uv" / "tools" / "babeldoc" / "Scripts" / "python.exe"
    )
    candidates.append(Path(sys.executable))

    seen: set[str] = set()
    for py_path in candidates:
        key = str(py_path).lower()
        if key in seen or not py_path.exists():
            continue
        seen.add(key)
        try:
            res = subprocess.run(
                [
                    str(py_path),
                    "-c",
                    "import babeldoc; print(getattr(babeldoc, '__version__', 'installed'))",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if res.returncode == 0 and res.stdout.strip():
                version = res.stdout.strip().splitlines()[-1]
                return {
                    "ready": True,
                    "mode": "python_worker",
                    "python_exe": str(py_path),
                    "cli_exe": find_babeldoc_cli(),
                    "version": version,
                }
        except Exception:
            continue

    cli_exe = find_babeldoc_cli()
    if cli_exe:
        ver = "unknown"
        try:
            res = subprocess.run([cli_exe, "--version"], capture_output=True, text=True, timeout=8)
            if res.returncode == 0:
                ver = (res.stdout or res.stderr).strip()
        except Exception:
            pass
        return {
            "ready": True,
            "mode": "cli_fallback",
            "python_exe": None,
            "cli_exe": cli_exe,
            "version": ver,
        }

    return {
        "ready": False,
        "mode": "missing",
        "python_exe": None,
        "cli_exe": None,
        "version": None,
    }


def inspect_pdf_info(pdf_path_raw: str, runtime: dict[str, Any]) -> dict[str, Any]:
    cleaned = clean_path_str(pdf_path_raw)
    if not cleaned:
        return {"exists": False, "error": "路径为空"}
    p = Path(cleaned)
    if not p.exists():
        return {"exists": False, "error": "文件不存在"}
    if not p.is_file():
        return {"exists": False, "error": "该路径不是文件"}
    if p.suffix.lower() != ".pdf":
        return {"exists": False, "error": "文件扩展名不是 .pdf"}

    size_bytes = p.stat().st_size
    pages = None
    title = ""
    scan_kind = "unknown"
    scan_label = ""
    avg_chars_per_page = None

    py_exe = runtime.get("python_exe") or sys.executable
    try:
        code = r"""
import json, sys, pymupdf
doc = pymupdf.open(sys.argv[1])
meta = doc.metadata or {}
n = len(doc)
sample = min(n, 6)
full_img = 0
low_txt = 0
total_chars = 0
for i in range(sample):
    pg = doc[i]
    area = max(pg.rect.width * pg.rect.height, 1.0)
    tlen = len(pg.get_text("text").strip())
    total_chars += tlen
    if tlen < 180:
        low_txt += 1
    max_cov = 0.0
    sum_cov = 0.0
    for img in pg.get_image_info(xrefs=True):
        inter = pymupdf.Rect(img["bbox"]) & pg.rect
        if not inter.is_empty:
            cov = (inter.width * inter.height) / area
            sum_cov += cov
            if cov > max_cov:
                max_cov = cov
    if max_cov >= 0.55 or sum_cov >= 0.75:
        full_img += 1
avg = round(total_chars / max(sample, 1), 1)
if sample > 0 and (low_txt >= sample * 0.6 or (avg < 180 and full_img > 0)):
    kind = "scanned_image_only"
    label = "纯图片扫描件（需 OCRmyPDF 识别文字层）"
elif sample > 0 and full_img >= sample * 0.6:
    kind = "scanned_with_text"
    label = "含文字层扫描件（支持自动兼容覆盖或强制重 OCR）"
else:
    kind = "digital"
    label = "常规文字版 PDF"
doc.close()
print(json.dumps({
    "pages": n,
    "title": meta.get("title") or "",
    "scan_kind": kind,
    "scan_label": label,
    "avg_chars_per_page": avg
}, ensure_ascii=False))
"""
        res = subprocess.run(
            [str(py_exe), "-c", code, str(p)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if res.returncode == 0 and res.stdout.strip():
            info = json.loads(res.stdout.strip().splitlines()[-1])
            pages = info.get("pages")
            title = info.get("title", "")
            scan_kind = info.get("scan_kind", "unknown")
            scan_label = info.get("scan_label", "")
            avg_chars_per_page = info.get("avg_chars_per_page")
    except Exception:
        pass

    return {
        "exists": True,
        "path": str(p),
        "name": p.name,
        "stem": p.stem,
        "size_bytes": size_bytes,
        "pages": pages,
        "title": title,
        "scan_kind": scan_kind,
        "scan_label": scan_label,
        "avg_chars_per_page": avg_chars_per_page,
    }


def list_workspace_pdfs() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not WORKSPACE_DIR.exists():
        return items
    for entry in sorted(WORKSPACE_DIR.iterdir(), key=lambda x: x.name.lower()):
        if entry.is_file() and entry.suffix.lower() == ".pdf":
            lower = entry.name.lower()
            if lower.endswith(".mono.pdf") or lower.endswith(".dual.pdf"):
                continue
            items.append(
                {
                    "name": entry.name,
                    "path": str(entry),
                    "size_bytes": entry.stat().st_size,
                }
            )
    return items


def run_tk_dialog(mode: str, initial_dir: str = "", default_name: str = "") -> dict[str, Any]:
    """Open a native Windows file/folder dialog in an isolated subprocess so Tk always runs on main thread."""
    init_dir = clean_path_str(initial_dir)
    if init_dir:
        p = Path(init_dir)
        if p.is_file():
            init_dir = str(p.parent)
        elif not p.exists():
            init_dir = str(p.parent) if p.parent.exists() else str(WORKSPACE_DIR)
    else:
        init_dir = str(WORKSPACE_DIR)

    script = r"""
import json, sys, tkinter as tk
from tkinter import filedialog

mode, init_dir, default_name = sys.argv[1], sys.argv[2], sys.argv[3]
root = tk.Tk()
root.withdraw()
try:
    root.attributes("-topmost", True)
except Exception:
    pass
root.update()

path = ""
if mode == "open_pdf":
    path = filedialog.askopenfilename(
        parent=root,
        title="选择需要翻译的英文 PDF 文献",
        initialdir=init_dir,
        filetypes=[("PDF 文献", "*.pdf"), ("所有文件", "*.*")],
    )
elif mode == "pick_dir":
    path = filedialog.askdirectory(
        parent=root,
        title="选择翻译输出文件夹",
        initialdir=init_dir,
        mustexist=False,
    )
elif mode == "save_pdf":
    path = filedialog.asksaveasfilename(
        parent=root,
        title="指定翻译输出 PDF 文件路径",
        initialdir=init_dir,
        initialfile=default_name or "translated.pdf",
        defaultextension=".pdf",
        filetypes=[("PDF 文件", "*.pdf")],
    )
root.destroy()
print(json.dumps({"path": path or ""}, ensure_ascii=False))
"""
    try:
        res = subprocess.run(
            [sys.executable, "-c", script, mode, init_dir, default_name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout.strip().splitlines()[-1])
            chosen = data.get("path", "")
            if chosen:
                chosen = str(Path(chosen))
            return {"ok": True, "path": chosen, "cancelled": not bool(chosen)}
        return {"ok": False, "error": res.stderr.strip() or "打开文件选择框失败"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "文件选择超时"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def test_openai_compatible_api(payload: dict[str, Any]) -> dict[str, Any]:
    base_url = str(payload.get("api_base_url", "")).strip().rstrip("/")
    api_key = str(payload.get("api_key", "")).strip()
    model = str(payload.get("model", "")).strip()
    thinking = str(payload.get("openai_thinking", "")).strip().lower()
    no_send_temperature = bool(payload.get("no_send_temperature", False))

    if not base_url:
        base_url = "https://api.openai.com/v1"
    if not api_key:
        return {"ok": False, "error": "请先填写 API Key"}
    if not model:
        return {"ok": False, "error": "请先填写模型名称"}

    endpoint = (
        base_url
        if base_url.endswith("/chat/completions")
        else f"{base_url}/chat/completions"
    )

    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with OK only."}],
        "max_tokens": 16,
    }
    if not no_send_temperature:
        body["temperature"] = 0
    if thinking in ("enabled", "disabled"):
        body["thinking"] = {"type": thinking}

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "BabelDOC-WebUI/1.1",
        },
        method="POST",
    )

    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            latency_ms = int((time.perf_counter() - t0) * 1000)
            preview = ""
            try:
                parsed = json.loads(raw)
                choices = parsed.get("choices") or []
                if choices:
                    msg = choices[0].get("message") or {}
                    preview = str(msg.get("content") or msg.get("reasoning_content") or "").strip()
            except Exception:
                preview = raw[:120]
            return {
                "ok": True,
                "status_code": resp.status,
                "latency_ms": latency_ms,
                "endpoint": endpoint,
                "reply_preview": preview[:120],
            }
    except urllib.error.HTTPError as exc:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            pass
        detail = err_body
        try:
            j = json.loads(err_body)
            if isinstance(j, dict):
                e = j.get("error")
                if isinstance(e, dict) and e.get("message"):
                    detail = str(e["message"])
                elif isinstance(e, str):
                    detail = e
                elif j.get("message"):
                    detail = str(j["message"])
        except Exception:
            pass
        hint = ""
        if exc.code == 401:
            hint = "（API Key 无效或未授权）"
        elif exc.code == 404:
            hint = "（接口地址或模型名称不存在，请检查 Base URL 是否包含 /v1 或 /paas/v4）"
        elif exc.code == 400:
            hint = "（请求参数或模型名称不被接受，可尝试开启「关闭思考模式」或「不发送 temperature」）"
        elif exc.code == 429:
            hint = "（触发限流或额度不足）"
        return {
            "ok": False,
            "status_code": exc.code,
            "latency_ms": latency_ms,
            "endpoint": endpoint,
            "error": f"HTTP {exc.code}{hint}: {detail or exc.reason}",
        }
    except Exception as exc:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "endpoint": endpoint,
            "error": f"网络请求失败：{type(exc).__name__}: {exc}",
        }


def load_history() -> list[dict[str, Any]]:
    if not HISTORY_FILE.exists():
        return []
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def append_history(entry: dict[str, Any]) -> None:
    items = load_history()
    items.insert(0, entry)
    items = items[:30]
    try:
        HISTORY_FILE.write_text(
            json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


class JobManager:
    """Manages BabelDOC translation subprocesses and broadcasts SSE updates."""

    def __init__(self, runtime: dict[str, Any]):
        self.runtime = runtime
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._jobs: dict[str, dict[str, Any]] = {}
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self._active_job_id: str | None = None

    def get_active_job_id(self) -> str | None:
        with self._lock:
            return self._active_job_id

    def get_job_snapshot(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            return json.loads(json.dumps(job, ensure_ascii=False))

    def start_job(self, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        with self._lock:
            if self._active_job_id:
                active = self._jobs.get(self._active_job_id)
                if active and active["status"] in ("queued", "running"):
                    return None, "当前已有翻译任务正在运行，请等待完成或先点击停止。"

        if not self.runtime.get("ready"):
            return None, "未检测到 BabelDOC 运行环境，请先安装：uv tool install --python 3.12 BabelDOC"

        src_raw = clean_path_str(str(payload.get("source_file", "")))
        if not src_raw:
            return None, "请先选择或输入源 PDF 文件路径。"
        src_path = Path(src_raw)
        if not src_path.exists() or not src_path.is_file():
            return None, f"源 PDF 文件不存在：{src_path}"
        if src_path.suffix.lower() != ".pdf":
            return None, "源文件必须是 .pdf 文件。"

        skip_translation = bool(payload.get("skip_translation", False))
        api_key = str(payload.get("api_key", "")).strip()
        model = str(payload.get("model", "")).strip()
        if not skip_translation:
            if not api_key:
                return None, "请填写模型 API Key。"
            if not model:
                return None, "请填写模型名称。"

        output_raw = clean_path_str(str(payload.get("output_path", "")))
        if not output_raw:
            output_raw = str(WORKSPACE_DIR / "output")

        version_mode = str(payload.get("version_mode", "both")).strip().lower()
        if version_mode not in ("mono", "dual", "both"):
            version_mode = "both"

        working_dir_raw = clean_path_str(str(payload.get("working_dir", "")))
        if not working_dir_raw:
            working_dir_raw = str(WORKSPACE_DIR / "work")

        ocr_strategy = str(payload.get("ocr_strategy", "auto")).strip().lower()
        if ocr_strategy not in ("auto", "force_ocr", "workaround_only", "off"):
            ocr_strategy = "auto"

        job_id = uuid.uuid4().hex[:12]
        now = time.time()
        job_state: dict[str, Any] = {
            "job_id": job_id,
            "status": "running",
            "seq": 1,
            "started_at": now,
            "finished_at": None,
            "overall_progress": 0.0,
            "current_stage": "initializing",
            "stage_label": stage_to_zh("initializing"),
            "stage_progress": 0.0,
            "stage_current": 0,
            "stage_total": 0,
            "part_index": 1,
            "total_parts": 1,
            "stages": [],
            "logs": [
                {
                    "ts": round(now, 3),
                    "level": "info",
                    "message": f"任务已创建，准备翻译：{src_path.name}",
                }
            ],
            "outputs": [],
            "tokens": None,
            "total_seconds": None,
            "ocr_used": False,
            "error_message": None,
            "summary": {
                "source_file": str(src_path),
                "source_name": src_path.name,
                "output_path": output_raw,
                "version_mode": version_mode,
                "ocr_strategy": ocr_strategy,
                "model": model or "(跳过翻译测试)",
                "api_base_url": str(payload.get("api_base_url", "")).strip(),
                "lang_in": str(payload.get("lang_in", "en")).strip() or "en",
                "lang_out": str(payload.get("lang_out", "zh")).strip() or "zh",
                "pages": str(payload.get("pages", "")).strip(),
            },
        }

        worker_cfg = {
            "source_file": str(src_path),
            "output_path": output_raw,
            "version_mode": version_mode,
            "api_base_url": str(payload.get("api_base_url", "")).strip(),
            "api_key": api_key,
            "model": model,
            "lang_in": str(payload.get("lang_in", "en")).strip() or "en",
            "lang_out": str(payload.get("lang_out", "zh")).strip() or "zh",
            "pages": str(payload.get("pages", "")).strip(),
            "qps": int(payload.get("qps", 5) or 5),
            "ignore_cache": bool(payload.get("ignore_cache", False)),
            "working_dir": working_dir_raw,
            "watermark_mode": str(payload.get("watermark_mode", "no_watermark")).strip(),
            "use_alternating_pages_dual": bool(
                payload.get("use_alternating_pages_dual", False)
            ),
            "no_send_temperature": bool(payload.get("no_send_temperature", False)),
            "openai_thinking": str(payload.get("openai_thinking", "")).strip(),
            "auto_extract_glossary": bool(payload.get("auto_extract_glossary", True)),
            "only_include_translated_page": bool(
                payload.get("only_include_translated_page", False)
            ),
            "ocr_strategy": ocr_strategy,
            "ocr_lang": str(payload.get("ocr_lang", "eng")).strip() or "eng",
            "ocr_deskew": bool(payload.get("ocr_deskew", True)),
            "skip_translation": skip_translation,
            "debug": bool(payload.get("debug", False)),
        }

        with self._lock:
            self._jobs[job_id] = job_state
            self._active_job_id = job_id

        thread = threading.Thread(
            target=self._run_worker_thread,
            args=(job_id, worker_cfg),
            daemon=True,
        )
        thread.start()

        return self.get_job_snapshot(job_id), None

    def _notify(self, job: dict[str, Any]) -> None:
        job["seq"] += 1
        self._cond.notify_all()

    def _append_log_locked(self, job: dict[str, Any], level: str, message: str) -> None:
        logs = job["logs"]
        logs.append(
            {
                "ts": round(time.time(), 3),
                "level": level,
                "message": message,
            }
        )
        if len(logs) > 450:
            del logs[: len(logs) - 450]

    def _run_worker_thread(self, job_id: str, worker_cfg: dict[str, Any]) -> None:
        py_exe = self.runtime.get("python_exe")
        if not py_exe:
            with self._lock:
                job = self._jobs[job_id]
                job["status"] = "error"
                job["error_message"] = "未找到 BabelDOC 的 Python 运行环境。"
                job["finished_at"] = time.time()
                self._active_job_id = None
                self._notify(job)
            return

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        try:
            proc = subprocess.Popen(
                [str(py_exe), "-u", str(WORKER_SCRIPT)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=creationflags,
            )
        except Exception as exc:
            with self._lock:
                job = self._jobs[job_id]
                job["status"] = "error"
                job["error_message"] = f"无法启动 BabelDOC 进程：{exc}"
                job["finished_at"] = time.time()
                self._active_job_id = None
                self._notify(job)
            return

        with self._lock:
            self._procs[job_id] = proc

        try:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(worker_cfg, ensure_ascii=False))
            proc.stdin.close()
        except Exception as exc:
            with self._lock:
                job = self._jobs[job_id]
                job["status"] = "error"
                job["error_message"] = f"传递任务配置失败：{exc}"
                job["finished_at"] = time.time()
                self._active_job_id = None
                self._notify(job)
            return

        def read_stderr() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                text = line.rstrip("\r\n")
                if not text:
                    continue
                with self._lock:
                    job = self._jobs[job_id]
                    self._append_log_locked(job, "warning", text)
                    self._notify(job)

        stderr_thread = threading.Thread(target=read_stderr, daemon=True)
        stderr_thread.start()

        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            if line.startswith(EVENT_PREFIX):
                try:
                    ev = json.loads(line[len(EVENT_PREFIX) :])
                except Exception:
                    continue
                self._handle_worker_event(job_id, ev)
            else:
                with self._lock:
                    job = self._jobs[job_id]
                    self._append_log_locked(job, "info", line)
                    self._notify(job)

        rc = proc.wait()
        stderr_thread.join(timeout=2)

        with self._lock:
            self._procs.pop(job_id, None)
            job = self._jobs[job_id]
            if job["status"] == "running":
                if rc == 0 and job["outputs"]:
                    job["status"] = "completed"
                    job["overall_progress"] = 100.0
                else:
                    job["status"] = "error"
                    if not job["error_message"]:
                        job["error_message"] = f"BabelDOC 进程异常退出（退出码 {rc}），请查看详细日志。"
                job["finished_at"] = time.time()
                if job["total_seconds"] is None:
                    job["total_seconds"] = round(job["finished_at"] - job["started_at"], 2)
            if self._active_job_id == job_id:
                self._active_job_id = None
            self._notify(job)

    def _handle_worker_event(self, job_id: str, ev: dict[str, Any]) -> None:
        ev_type = ev.get("type")
        history_entry: dict[str, Any] | None = None

        with self._lock:
            job = self._jobs[job_id]
            if job["status"] == "cancelled":
                return

            if ev_type == "status":
                stage = str(ev.get("stage", ""))
                msg = str(ev.get("message", ""))
                if stage:
                    job["current_stage"] = stage
                    job["stage_label"] = stage_to_zh(stage)
                if msg:
                    self._append_log_locked(job, "info", msg)

            elif ev_type == "stage_summary":
                ocr_done = bool(ev.get("ocr_done", False))
                stages = []
                for item in ev.get("stages", []):
                    name = str(item.get("name", ""))
                    stages.append(
                        {
                            "name": name,
                            "label": stage_to_zh(name),
                            "weight": round(float(item.get("percent", 0)) * 100, 1),
                            "state": "done" if (ocr_done and name == "OCRmyPDF") else "pending",
                            "current": 0,
                            "total": 0,
                        }
                    )
                job["stages"] = stages
                job["total_parts"] = int(ev.get("total_parts", 1) or 1)

            elif ev_type in ("progress_start", "progress_update", "progress_end"):
                stage = str(ev.get("stage", ""))
                job["current_stage"] = stage
                job["stage_label"] = stage_to_zh(stage)
                job["stage_progress"] = float(ev.get("stage_progress", 0.0))
                job["stage_current"] = int(ev.get("stage_current", 0))
                job["stage_total"] = int(ev.get("stage_total", 0))
                job["overall_progress"] = max(
                    job["overall_progress"], float(ev.get("overall_progress", 0.0))
                )
                job["part_index"] = int(ev.get("part_index", 1) or 1)
                job["total_parts"] = int(ev.get("total_parts", 1) or 1)

                if stage == "OCRmyPDF" and not any(s["name"] == "OCRmyPDF" for s in job["stages"]):
                    job["stages"].insert(
                        0,
                        {
                            "name": "OCRmyPDF",
                            "label": stage_to_zh("OCRmyPDF"),
                            "weight": 15.0,
                            "state": "active",
                            "current": job["stage_current"],
                            "total": job["stage_total"],
                        },
                    )

                for st in job["stages"]:
                    if st["name"] == stage:
                        st["current"] = job["stage_current"]
                        st["total"] = job["stage_total"]
                        st["state"] = "done" if ev_type == "progress_end" else "active"
                if ev_type == "progress_start" and stage != "OCRmyPDF":
                    self._append_log_locked(
                        job,
                        "info",
                        f"开始阶段：{stage_to_zh(stage)} ({job['stage_total']} 项)",
                    )

            elif ev_type == "log":
                msg = str(ev.get("message", "")).strip()
                if msg:
                    self._append_log_locked(job, str(ev.get("level", "info")), msg)

            elif ev_type == "error":
                msg = str(ev.get("message", "翻译失败"))
                job["status"] = "error"
                job["error_message"] = msg
                job["finished_at"] = time.time()
                job["total_seconds"] = round(job["finished_at"] - job["started_at"], 2)
                self._append_log_locked(job, "error", msg)

            elif ev_type == "finish":
                job["status"] = "completed"
                job["overall_progress"] = 100.0
                job["stage_progress"] = 100.0
                job["outputs"] = ev.get("outputs", [])
                job["tokens"] = ev.get("tokens")
                job["total_seconds"] = ev.get("total_seconds")
                job["ocr_used"] = bool(ev.get("ocr_used", False))
                job["finished_at"] = time.time()
                for st in job["stages"]:
                    if st["state"] == "active":
                        st["state"] = "done"
                names = "、".join(o.get("name", "") for o in job["outputs"])
                self._append_log_locked(
                    job,
                    "info",
                    f"翻译完成！用时 {job['total_seconds']} 秒，生成文件：{names}",
                )
                history_entry = {
                    "job_id": job_id,
                    "finished_at": job["finished_at"],
                    "source_file": job["summary"]["source_file"],
                    "source_name": job["summary"]["source_name"],
                    "version_mode": job["summary"]["version_mode"],
                    "model": job["summary"]["model"],
                    "pages": job["summary"]["pages"],
                    "ocr_used": job["ocr_used"],
                    "total_seconds": job["total_seconds"],
                    "tokens": job["tokens"],
                    "outputs": job["outputs"],
                }

            self._notify(job)

        if history_entry:
            append_history(history_entry)

    def cancel_job(self, job_id: str | None = None) -> tuple[bool, str]:
        with self._lock:
            target_id = job_id or self._active_job_id
            if not target_id or target_id not in self._jobs:
                return False, "当前没有运行中的翻译任务。"
            job = self._jobs[target_id]
            proc = self._procs.get(target_id)
            if job["status"] not in ("queued", "running"):
                return False, "任务已结束，无需停止。"
            job["status"] = "cancelled"
            job["finished_at"] = time.time()
            job["total_seconds"] = round(job["finished_at"] - job["started_at"], 2)
            job["error_message"] = "已手动停止翻译（已翻译段落与 OCR 缓存仍会保留，下次可直接续翻）。"
            self._append_log_locked(job, "warning", job["error_message"])
            if self._active_job_id == target_id:
                self._active_job_id = None
            self._notify(job)

        if proc and proc.poll() is None:
            try:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        timeout=5,
                    )
                else:
                    proc.terminate()
                    proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return True, "已停止翻译任务。"

    def wait_for_update(self, job_id: str, last_seq: int, timeout: float = 15.0) -> dict[str, Any] | None:
        with self._cond:
            job = self._jobs.get(job_id)
            if not job:
                return None
            if job["seq"] <= last_seq and job["status"] in ("queued", "running"):
                self._cond.wait(timeout=timeout)
            job = self._jobs.get(job_id)
            if not job:
                return None
            return json.loads(json.dumps(job, ensure_ascii=False))


def make_handler(runtime: dict[str, Any], job_manager: JobManager):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 2 * 1024 * 1024))
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            route = parsed.path
            qs = parse_qs(parsed.query)

            if route in ("/", "/index.html", "/babeldoc_webui.html"):
                if not HTML_FILE.exists():
                    self._send_json({"error": f"找不到界面文件：{HTML_FILE}"}, 404)
                    return
                content = HTML_FILE.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
                return

            if route == "/api/status":
                active_id = job_manager.get_active_job_id()
                active_job = job_manager.get_job_snapshot(active_id) if active_id else None
                ocr_rt = detect_ocr_runtime()
                self._send_json(
                    {
                        "ok": True,
                        "runtime": {
                            "ready": runtime.get("ready"),
                            "mode": runtime.get("mode"),
                            "version": runtime.get("version"),
                            "ocr": ocr_rt,
                        },
                        "workspace_dir": str(WORKSPACE_DIR),
                        "default_output_dir": str(WORKSPACE_DIR / "output"),
                        "default_working_dir": str(WORKSPACE_DIR / "work"),
                        "workspace_pdfs": list_workspace_pdfs(),
                        "active_job": active_job,
                    }
                )
                return

            if route == "/api/history":
                self._send_json({"ok": True, "items": load_history()})
                return

            if route == "/api/translate/job":
                job_id = (qs.get("job_id") or [""])[0]
                snap = job_manager.get_job_snapshot(job_id)
                if not snap:
                    self._send_json({"ok": False, "error": "任务不存在"}, 404)
                    return
                self._send_json({"ok": True, "job": snap})
                return

            if route == "/api/translate/stream":
                job_id = (qs.get("job_id") or [""])[0]
                snap = job_manager.get_job_snapshot(job_id)
                if not snap:
                    self._send_json({"ok": False, "error": "任务不存在"}, 404)
                    return

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()

                last_seq = 0
                try:
                    while True:
                        state = job_manager.wait_for_update(job_id, last_seq, timeout=15.0)
                        if not state:
                            break
                        if state["seq"] != last_seq:
                            last_seq = state["seq"]
                            chunk = f"data: {json.dumps(state, ensure_ascii=False)}\n\n".encode("utf-8")
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        else:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                        if state["status"] in ("completed", "error", "cancelled"):
                            break
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                return

            self._send_json({"error": "Not Found"}, 404)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            route = parsed.path

            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json({"ok": False, "error": f"无效的 JSON 请求：{exc}"}, 400)
                return

            if route == "/api/pdf-info":
                info = inspect_pdf_info(str(body.get("path", "")), runtime)
                self._send_json({"ok": True, **info})
                return

            if route == "/api/pick-file":
                res = run_tk_dialog("open_pdf", str(body.get("initial_dir", "")))
                if res.get("ok") and res.get("path"):
                    res["pdf_info"] = inspect_pdf_info(res["path"], runtime)
                self._send_json(res)
                return

            if route == "/api/pick-dir":
                res = run_tk_dialog("pick_dir", str(body.get("initial_dir", "")))
                self._send_json(res)
                return

            if route == "/api/pick-save":
                res = run_tk_dialog(
                    "save_pdf",
                    str(body.get("initial_dir", "")),
                    str(body.get("default_name", "")),
                )
                self._send_json(res)
                return

            if route == "/api/test-api":
                res = test_openai_compatible_api(body)
                self._send_json(res)
                return

            if route == "/api/translate/start":
                job, err = job_manager.start_job(body)
                if err:
                    self._send_json({"ok": False, "error": err}, 400)
                    return
                self._send_json({"ok": True, "job": job})
                return

            if route == "/api/translate/cancel":
                ok, msg = job_manager.cancel_job(body.get("job_id"))
                self._send_json({"ok": ok, "message": msg})
                return

            if route == "/api/open-path":
                target_raw = clean_path_str(str(body.get("path", "")))
                mode = str(body.get("mode", "open")).strip().lower()
                p = Path(target_raw)
                if not target_raw or not p.exists():
                    self._send_json({"ok": False, "error": f"路径不存在：{target_raw}"}, 404)
                    return
                try:
                    if sys.platform == "win32":
                        if mode == "reveal" and p.is_file():
                            subprocess.Popen(["explorer", "/select,", str(p)])
                        else:
                            os.startfile(str(p))  # type: ignore[attr-defined]
                    else:
                        webbrowser.open(p.as_uri())
                    self._send_json({"ok": True})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 500)
                return

            self._send_json({"error": "Not Found"}, 404)

    return Handler


def find_free_port(preferred: int) -> int:
    for port in range(preferred, preferred + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return preferred


def main() -> int:
    parser = argparse.ArgumentParser(description="BabelDOC PDF Translation Web UI Server")
    parser.add_argument("--port", type=int, default=18765, help="Preferred localhost port")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    args = parser.parse_args()

    runtime = detect_babeldoc_runtime()
    ocr_rt = detect_ocr_runtime()
    job_manager = JobManager(runtime)
    port = find_free_port(args.port)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(runtime, job_manager))
    url = f"http://127.0.0.1:{port}/"

    print("=" * 60, flush=True)
    print("  BabelDOC PDF 文献翻译工具（本地 Web 界面）", flush=True)
    print(f"  访问地址: {url}", flush=True)
    if runtime.get("ready"):
        print(
            f"  翻译引擎: BabelDOC v{runtime.get('version')} ({runtime.get('mode')})",
            flush=True,
        )
    else:
        print("  翻译引擎: 未检测到 BabelDOC，请先运行 uv tool install --python 3.12 BabelDOC", flush=True)
    if ocr_rt.get("ready"):
        print(
            f"  OCR 引擎: OCRmyPDF v{ocr_rt.get('ocrmypdf_version')} + Tesseract {ocr_rt.get('tesseract_version')}",
            flush=True,
        )
    else:
        missing = "、".join(ocr_rt.get("missing") or ["未知组件"])
        print(f"  OCR 引擎: 未就绪（缺少 {missing}，纯图片扫描件需安装后使用）", flush=True)
    print("  提示: 翻译期间请保持本窗口开启，按 Ctrl+C 可退出服务。", flush=True)
    print("=" * 60, flush=True)

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务...", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
