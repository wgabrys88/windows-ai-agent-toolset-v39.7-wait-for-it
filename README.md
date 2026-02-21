I have all the information I need. Let me build the complete system from scratch.

---

## Architecture Summary Before Code

**Files:**
- `config.py` — all configuration
- `main.py` — server + engine + capture + actuator + VLM caller
- `panel.html` — web panel (modern HTML5/CSS/JS, latest Chrome only)

**Flow per turn:**
1. VLM output (real or fake) arrives → split into PART 1 / PART 2
2. Regex 1 on PART 1 → extract bboxes → `run_NNN/bboxes.json`
3. Store PART 1 → `run_NNN/part1.json`
4. Regex 2 on PART 2 → extract actions → `run_NNN/actions.json`
5. Execute actions via WinAPI
6. Capture screenshot (with crop + resize) → `run_NNN/screenshot_raw.png`
7. Browser annotates → `run_NNN/screenshot_annotated.png` + base64
8. Pack → POST to LM Studio → response loops to step 1
9. Panel shows annotated image + VLM text (developer view)

---

## `config.py`

```python
# ============================================================
# FRANZ CONFIG
# ============================================================

HOST = "127.0.0.1"
PORT = 1234

LOG_LEVEL = "INFO"
LOG_TO_FILE = True

# ---- VLM API -----------------------------------------------
API_URL = "http://127.0.0.1:1235/v1/chat/completions"
MODEL = "huihui-qwen3-vl-2b-instruct-abliterated"
TEMPERATURE = 0.7
TOP_P = 0.9
MAX_TOKENS = 1000
VLM_HTTP_TIMEOUT_SECONDS = 0.0  # 0 = no timeout

# ---- System prompt sent to VLM every turn ------------------
SYSTEM_PROMPT = (
    "You are controlling a Windows desktop via a vision loop.\n"
    "You receive an annotated screenshot where:\n"
    "  - Orange heatmap = regions where actions were previously executed (avoid repeating unless intentional)\n"
    "  - Blue heatmap = regions you previously marked as interesting\n\n"
    "You MUST respond in exactly two parts:\n\n"
    "PART 1\n"
    "<your story: observations, updated world model, regions of interest>\n"
    "Mark interesting regions like: (x1, y1, x2, y2)\n\n"
    "PART 2\n"
    "<your actions, one per line>\n"
    "click(x, y)\n"
    "drag(x1, y1, x2, y2)\n\n"
    "Rules:\n"
    "Never write action(click(...)). Write click(...) directly.\n"
    "Never fabricate world feedback. Only describe what you see in the screenshot.\n"
    "Keep PART 1 under 200 words. Keep PART 2 to at most 6 actions.\n"
)

# ---- Screenshot capture ------------------------------------
# Crop box applied to full screen before resize (pixels, absolute screen coords)
# Set to None to capture full screen
CAPTURE_CROP = {"x1": 0, "y1": 0, "x2": 1920, "y2": 1080}

# Output resolution sent to VLM (after crop + resize)
CAPTURE_WIDTH = 512
CAPTURE_HEIGHT = 288

CAPTURE_DELAY = 0.0  # seconds to wait before capturing (let animations settle)

# ---- Run storage -------------------------------------------
# Each run gets its own folder: runs/run_NNN/
RUNS_DIR = "runs"

# ---- Boot (fake VLM to spark the loop) ---------------------
BOOT_ENABLED = True
BOOT_VLM_OUTPUT = """\
PART 1
I observe the desktop. There is a canvas area in the center of the screen.
I will begin by clicking in the center to focus it, then drawing a shape.
Interesting region: (200, 150, 800, 600)

PART 2
click(500, 400)
drag(300, 300, 700, 300)
drag(700, 300, 700, 600)
drag(700, 600, 300, 600)
drag(300, 600, 300, 300)
"""

# ---- Regexps (configurable for VLM output experimentation) -
# Splits VLM response into PART 1 and PART 2
PART_SPLIT_PATTERN = r"PART\s*2"

# Regexp 1: extracts bounding boxes from PART 1
# Must have 4 named or positional groups: x1, y1, x2, y2
BBOX_REGEX = r"\(\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*\)"
BBOX_MAX = 8

# Regexp 2: extracts action calls from PART 2
# Groups: (action_name, x1, y1, x2_optional, y2_optional)
ACTION_REGEX = (
    r"(click|right_click|double_click|drag|move)"
    r"\s*\(\s*(\d{1,4})\s*,\s*(\d{1,4})"
    r"(?:\s*,\s*(\d{1,4})\s*,\s*(\d{1,4}))?\s*\)"
)
ACTION_MAX = 10

# ---- Physical execution ------------------------------------
PHYSICAL_EXECUTION = True
ACTION_DELAY_SECONDS = 0.05   # pause between actions
DRAG_DURATION_STEPS = 20      # how many intermediate mouse positions for drag
DRAG_STEP_DELAY = 0.01        # seconds between drag steps

# ---- UI overlay appearance (sent to browser) ---------------
UI_CONFIG = {
    "executed_heat": {
        "enabled": True,
        "radius_scale": 0.22,
        "stops": [
            [0.00, "rgba(255,40,0,0.88)"],
            [0.25, "rgba(255,80,0,0.70)"],
            [0.55, "rgba(255,120,0,0.35)"],
            [1.00, "rgba(255,160,0,0.00)"],
        ],
    },
    "bbox_heat": {
        "enabled": True,
        "border": "rgba(80,160,255,0.75)",
        "border_width": 2,
        "fill_stops": [
            [0.00, "rgba(80,160,255,0.28)"],
            [0.50, "rgba(80,160,255,0.12)"],
            [1.00, "rgba(80,160,255,0.00)"],
        ],
    },
}
```

---

## `main.py`

```python
"""
Franz main.py — single file: server + engine + capture + actuator + VLM
No pip installs. stdlib + WinAPI via ctypes only.
Python 3.13, Windows 11, latest Chrome.
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as W
import http.client
import http.server
import json
import logging
import os
import re
import signal
import socketserver
import struct
import threading
import time
import urllib.parse
import webbrowser
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final, cast

# ------------------------------------------------------------------ #
#  Paths                                                               #
# ------------------------------------------------------------------ #
HERE: Final[Path] = Path(__file__).resolve().parent
CONFIG_PATH: Final[Path] = HERE / "config.py"
PANEL_HTML: Final[Path] = HERE / "panel.html"


# ------------------------------------------------------------------ #
#  Config loader                                                       #
# ------------------------------------------------------------------ #
def _load_config():
    import importlib.util
    spec = importlib.util.spec_from_file_location("config", str(CONFIG_PATH))
    mod = importlib.util.module_from_spec(spec)      # type: ignore[arg-type]
    spec.loader.exec_module(mod)                     # type: ignore[union-attr]
    return mod


CFG = _load_config()

HOST: Final[str] = str(getattr(CFG, "HOST", "127.0.0.1"))
PORT: Final[int] = int(getattr(CFG, "PORT", 1234))

log = logging.getLogger("franz")


# ------------------------------------------------------------------ #
#  Logging                                                             #
# ------------------------------------------------------------------ #
def setup_logging(run_dir: Path) -> None:
    level = getattr(logging, str(getattr(CFG, "LOG_LEVEL", "INFO")).upper(), logging.INFO)
    fmt = logging.Formatter(
        "[%(name)s][%(asctime)s.%(msecs)03d][%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)

    if bool(getattr(CFG, "LOG_TO_FILE", True)):
        fh = logging.FileHandler(run_dir / "main.log", encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)

    log.info("logging ready level=%s run_dir=%s", logging.getLevelName(level), run_dir)


# ------------------------------------------------------------------ #
#  Run directory                                                       #
# ------------------------------------------------------------------ #
def make_run_dir() -> Path:
    runs_base = HERE / str(getattr(CFG, "RUNS_DIR", "runs"))
    runs_base.mkdir(exist_ok=True)
    existing = sorted(
        [d for d in runs_base.iterdir() if d.is_dir() and d.name.startswith("run_")],
        key=lambda d: d.name,
    )
    next_n = len(existing) + 1
    run_dir = runs_base / f"run_{next_n:04d}"
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


# ------------------------------------------------------------------ #
#  Shared state                                                        #
# ------------------------------------------------------------------ #
@dataclass
class EngineState:
    lock: threading.Lock = field(default_factory=threading.Lock)

    # lifecycle
    phase: str = "init"          # init | boot | running | error
    error: str | None = None
    turn: int = 0

    # current run directory
    run_dir: Path | None = None

    # what the panel shows
    annotated_b64: str = ""      # latest annotated image (base64 PNG)
    raw_b64: str = ""            # latest raw screenshot (base64 PNG)
    vlm_text: str = ""           # latest full VLM output
    part1_text: str = ""
    part2_text: str = ""
    bboxes: list[dict] = field(default_factory=list)
    actions: list[dict] = field(default_factory=list)
    msg_id: int = 0

    # handshake: engine waits for browser to annotate
    pending_seq: int = 0         # seq number engine published
    annotated_seq: int = -1      # seq number browser returned
    annotated_event: threading.Event = field(default_factory=threading.Event)

    # next loop trigger
    next_vlm_text: str | None = None
    next_event: threading.Event = field(default_factory=threading.Event)


S = EngineState()
STOP = threading.Event()


def set_phase(phase: str, error: str | None = None) -> None:
    with S.lock:
        S.phase = phase
        S.error = error
    log.info("phase=%s error=%s", phase, error)


# ------------------------------------------------------------------ #
#  WinAPI capture (stdlib + ctypes only)                              #
# ------------------------------------------------------------------ #
_SRCCOPY: Final[int] = 0x00CC0020
_CAPTUREBLT: Final[int] = 0x40000000
_BI_RGB: Final[int] = 0
_DIB_RGB: Final[int] = 0
_HALFTONE: Final[int] = 4

try:
    ctypes.WinDLL("shcore", use_last_error=True).SetProcessDpiAwareness(2)
    log.debug("DPI awareness set to per-monitor v2")
except Exception as _e:
    log.debug("DPI awareness not set: %s", _e)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)


def _sig(dll, name, argtypes, restype):
    fn = getattr(dll, name)
    fn.argtypes = argtypes
    fn.restype = restype


_sig(_user32, "GetDC",            [W.HWND],                                                  W.HDC)
_sig(_user32, "ReleaseDC",        [W.HWND, W.HDC],                                           ctypes.c_int)
_sig(_user32, "GetSystemMetrics", [ctypes.c_int],                                            ctypes.c_int)
_sig(_gdi32,  "CreateCompatibleDC",  [W.HDC],                                               W.HDC)
_sig(_gdi32,  "CreateDIBSection",
     [W.HDC, ctypes.c_void_p, W.UINT, ctypes.POINTER(ctypes.c_void_p), W.HANDLE, W.DWORD], W.HBITMAP)
_sig(_gdi32,  "SelectObject",     [W.HDC, W.HGDIOBJ],                                       W.HGDIOBJ)
_sig(_gdi32,  "BitBlt",
     [W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
      W.HDC, ctypes.c_int, ctypes.c_int, W.DWORD],                                          W.BOOL)
_sig(_gdi32,  "StretchBlt",
     [W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
      W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.DWORD],             W.BOOL)
_sig(_gdi32,  "SetStretchBltMode",[W.HDC, ctypes.c_int],                                    ctypes.c_int)
_sig(_gdi32,  "SetBrushOrgEx",    [W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p],    W.BOOL)
_sig(_gdi32,  "DeleteObject",     [W.HGDIOBJ],                                              W.BOOL)
_sig(_gdi32,  "DeleteDC",         [W.HDC],                                                  W.BOOL)


class _BIH(ctypes.Structure):
    _fields_ = [
        ("biSize",          W.DWORD), ("biWidth",         W.LONG),
        ("biHeight",        W.LONG),  ("biPlanes",        W.WORD),
        ("biBitCount",      W.WORD),  ("biCompression",   W.DWORD),
        ("biSizeImage",     W.DWORD), ("biXPelsPerMeter", W.LONG),
        ("biYPelsPerMeter", W.LONG),  ("biClrUsed",       W.DWORD),
        ("biClrImportant",  W.DWORD),
    ]


class _BMI(ctypes.Structure):
    _fields_ = [("bmiHeader", _BIH), ("bmiColors", W.DWORD * 3)]


def _make_bmi(w: int, h: int) -> _BMI:
    bmi = _BMI()
    hdr = bmi.bmiHeader
    hdr.biSize        = ctypes.sizeof(_BIH)
    hdr.biWidth       = w
    hdr.biHeight      = -h   # top-down
    hdr.biPlanes      = 1
    hdr.biBitCount    = 32
    hdr.biCompression = _BI_RGB
    return bmi


def _screen_size() -> tuple[int, int]:
    w = int(_user32.GetSystemMetrics(0))
    h = int(_user32.GetSystemMetrics(1))
    return (w, h) if w > 0 and h > 0 else (1920, 1080)


def _create_dib(dc: Any, w: int, h: int) -> tuple[Any, int]:
    bits = ctypes.c_void_p()
    hbmp = _gdi32.CreateDIBSection(
        dc, ctypes.byref(_make_bmi(w, h)), _DIB_RGB,
        ctypes.byref(bits), None, 0,
    )
    if not hbmp or not bits.value:
        return None, 0
    return hbmp, int(bits.value)


def _capture_bgra_full() -> tuple[bytes, int, int] | None:
    sw, sh = _screen_size()
    log.debug("capture_bgra_full %dx%d", sw, sh)
    sdc = _user32.GetDC(0)
    if not sdc:
        log.warning("capture: GetDC failed")
        return None
    memdc = _gdi32.CreateCompatibleDC(sdc)
    if not memdc:
        log.warning("capture: CreateCompatibleDC failed")
        _user32.ReleaseDC(0, sdc)
        return None
    hbmp, bits = _create_dib(sdc, sw, sh)
    if not hbmp:
        _gdi32.DeleteDC(memdc)
        _user32.ReleaseDC(0, sdc)
        return None
    old = _gdi32.SelectObject(memdc, hbmp)
    ok  = _gdi32.BitBlt(memdc, 0, 0, sw, sh, sdc, 0, 0, _SRCCOPY | _CAPTUREBLT)
    log.debug("BitBlt ok=%s", bool(ok))
    raw = bytes((ctypes.c_ubyte * (sw * sh * 4)).from_address(bits))
    _gdi32.SelectObject(memdc, old)
    _gdi32.DeleteObject(hbmp)
    _gdi32.DeleteDC(memdc)
    _user32.ReleaseDC(0, sdc)
    return raw, sw, sh


def _crop_bgra(bgra: bytes, sw: int, sh: int, crop: dict) -> tuple[bytes, int, int]:
    x1 = max(0, min(int(crop["x1"]), sw))
    y1 = max(0, min(int(crop["y1"]), sh))
    x2 = max(x1, min(int(crop["x2"]), sw))
    y2 = max(y1, min(int(crop["y2"]), sh))
    cw, ch = x2 - x1, y2 - y1
    if cw <= 0 or ch <= 0:
        log.warning("crop produced zero-size region, using full frame")
        return bgra, sw, sh
    out  = bytearray(cw * ch * 4)
    ss   = sw * 4
    ds   = cw * 4
    for y in range(ch):
        src_off = (y1 + y) * ss + x1 * 4
        dst_off = y * ds
        out[dst_off : dst_off + ds] = bgra[src_off : src_off + ds]
    log.debug("crop (%d,%d,%d,%d) -> %dx%d", x1, y1, x2, y2, cw, ch)
    return bytes(out), cw, ch


def _stretch_bgra(bgra: bytes, sw: int, sh: int, dw: int, dh: int) -> bytes | None:
    log.debug("stretch %dx%d -> %dx%d", sw, sh, dw, dh)
    sdc = _user32.GetDC(0)
    if not sdc:
        return None
    src_dc = _gdi32.CreateCompatibleDC(sdc)
    dst_dc = _gdi32.CreateCompatibleDC(sdc)
    if not src_dc or not dst_dc:
        if src_dc: _gdi32.DeleteDC(src_dc)
        if dst_dc: _gdi32.DeleteDC(dst_dc)
        _user32.ReleaseDC(0, sdc)
        return None
    src_bmp, src_bits = _create_dib(sdc, sw, sh)
    if not src_bmp:
        _gdi32.DeleteDC(src_dc); _gdi32.DeleteDC(dst_dc)
        _user32.ReleaseDC(0, sdc)
        return None
    ctypes.memmove(src_bits, bgra, sw * sh * 4)
    old_src = _gdi32.SelectObject(src_dc, src_bmp)
    dst_bmp, dst_bits = _create_dib(sdc, dw, dh)
    if not dst_bmp:
        _gdi32.SelectObject(src_dc, old_src)
        _gdi32.DeleteObject(src_bmp)
        _gdi32.DeleteDC(src_dc); _gdi32.DeleteDC(dst_dc)
        _user32.ReleaseDC(0, sdc)
        return None
    old_dst = _gdi32.SelectObject(dst_dc, dst_bmp)
    _gdi32.SetStretchBltMode(dst_dc, _HALFTONE)
    _gdi32.SetBrushOrgEx(dst_dc, 0, 0, None)
    ok = _gdi32.StretchBlt(dst_dc, 0, 0, dw, dh, src_dc, 0, 0, sw, sh, _SRCCOPY)
    log.debug("StretchBlt ok=%s", bool(ok))
    result = bytes((ctypes.c_ubyte * (dw * dh * 4)).from_address(dst_bits))
    _gdi32.SelectObject(dst_dc, old_dst)
    _gdi32.SelectObject(src_dc, old_src)
    _gdi32.DeleteObject(dst_bmp); _gdi32.DeleteObject(src_bmp)
    _gdi32.DeleteDC(dst_dc);      _gdi32.DeleteDC(src_dc)
    _user32.ReleaseDC(0, sdc)
    return result


def _bgra_to_png(bgra: bytes, w: int, h: int) -> bytes:
    """Pure Python BGRA->RGBA PNG encoder using only zlib + struct."""
    stride = w * 4
    raw = bytearray()
    for y in range(h):
        raw.append(0)  # filter type None
        row = bgra[y * stride : (y + 1) * stride]
        for i in range(0, len(row), 4):
            b, g, r = row[i], row[i + 1], row[i + 2]
            raw.extend((r, g, b, 255))

    def png_chunk(tag: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(tag + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", crc)

    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + png_chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + png_chunk(b"IEND", b"")
    )


def capture_screenshot() -> tuple[str, int, int]:
    """
    Capture screen, apply crop + resize from config.
    Returns (base64_png, width, height) or ("", 0, 0) on failure.
    """
    delay = float(getattr(CFG, "CAPTURE_DELAY", 0.0))
    if delay > 0:
        time.sleep(delay)

    cap = _capture_bgra_full()
    if cap is None:
        log.error("capture_screenshot: _capture_bgra_full returned None")
        return "", 0, 0
    bgra, w, h = cap

    crop = getattr(CFG, "CAPTURE_CROP", None)
    if isinstance(crop, dict) and all(k in crop for k in ("x1", "y1", "x2", "y2")):
        bgra, w, h = _crop_bgra(bgra, w, h, crop)

    out_w = int(getattr(CFG, "CAPTURE_WIDTH",  0))
    out_h = int(getattr(CFG, "CAPTURE_HEIGHT", 0))
    if out_w > 0 and out_h > 0 and (w, h) != (out_w, out_h):
        s = _stretch_bgra(bgra, w, h, out_w, out_h)
        if s is not None:
            bgra, w, h = s, out_w, out_h
        else:
            log.warning("stretch failed, using pre-stretch size %dx%d", w, h)

    png  = _bgra_to_png(bgra, w, h)
    b64  = base64.b64encode(png).decode("ascii")
    log.info("capture done %dx%d b64len=%d", w, h, len(b64))
    return b64, w, h


# ------------------------------------------------------------------ #
#  VLM text parsing                                                    #
# ------------------------------------------------------------------ #
def split_parts(text: str) -> tuple[str, str]:
    """Split VLM output into (part1, part2) using PART_SPLIT_PATTERN."""
    pattern = str(getattr(CFG, "PART_SPLIT_PATTERN", r"PART\s*2"))
    m = re.search(pattern, text, re.IGNORECASE)
    if m:
        part1 = text[: m.start()].strip()
        part2 = text[m.end():].strip()
    else:
        part1 = text.strip()
        part2 = ""
    log.info("split_parts part1_len=%d part2_len=%d", len(part1), len(part2))
    return part1, part2


def extract_bboxes(part1: str) -> list[dict]:
    pattern = str(getattr(CFG, "BBOX_REGEX", r"\(\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*\)"))
    max_n   = int(getattr(CFG, "BBOX_MAX", 8))
    results = []
    for m in re.finditer(pattern, part1):
        if len(results) >= max_n:
            break
        try:
            x1, y1, x2, y2 = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
            results.append({"x1": x1, "y1": y1, "x2": x2, "y2": y2})
        except (IndexError, ValueError) as e:
            log.debug("bbox parse skip: %s", e)
    log.info("extract_bboxes found=%d", len(results))
    return results


def extract_actions(part2: str) -> list[dict]:
    pattern = str(getattr(CFG, "ACTION_REGEX",
        r"(click|right_click|double_click|drag|move)"
        r"\s*\(\s*(\d{1,4})\s*,\s*(\d{1,4})"
        r"(?:\s*,\s*(\d{1,4})\s*,\s*(\d{1,4}))?\s*\)"
    ))
    max_n   = int(getattr(CFG, "ACTION_MAX", 10))
    results = []
    for m in re.finditer(pattern, part2, re.IGNORECASE):
        if len(results) >= max_n:
            break
        try:
            name = m.group(1).lower()
            x1   = int(m.group(2))
            y1   = int(m.group(3))
            x2   = int(m.group(4)) if m.group(4) is not None else None
            y2   = int(m.group(5)) if m.group(5) is not None else None
            entry: dict[str, Any] = {"name": name, "x1": x1, "y1": y1}
            if x2 is not None and y2 is not None:
                entry["x2"] = x2
                entry["y2"] = y2
            results.append(entry)
        except (IndexError, ValueError) as e:
            log.debug("action parse skip: %s", e)
    log.info("extract_actions found=%d", len(results))
    return results


# ------------------------------------------------------------------ #
#  Disk persistence (per-turn)                                         #
# ------------------------------------------------------------------ #
def save_turn_data(
    run_dir: Path,
    turn: int,
    part1: str,
    part2: str,
    bboxes: list[dict],
    actions: list[dict],
    raw_b64: str,
) -> None:
    t = f"turn_{turn:04d}"
    td = run_dir / t
    td.mkdir(exist_ok=True)

    (td / "part1.json").write_text(
        json.dumps({"turn": turn, "text": part1}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (td / "part2.json").write_text(
        json.dumps({"turn": turn, "text": part2}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (td / "bboxes.json").write_text(
        json.dumps({"turn": turn, "bboxes": bboxes}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (td / "actions.json").write_text(
        json.dumps({"turn": turn, "actions": actions}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    if raw_b64:
        try:
            png_bytes = base64.b64decode(raw_b64)
            (td / "screenshot_raw.png").write_bytes(png_bytes)
        except Exception as e:
            log.warning("save raw png failed: %s", e)

    log.info("save_turn_data turn=%d dir=%s", turn, td)


def save_annotated(run_dir: Path, turn: int, annotated_b64: str) -> None:
    td = run_dir / f"turn_{turn:04d}"
    td.mkdir(exist_ok=True)
    try:
        png_bytes = base64.b64decode(annotated_b64)
        (td / "screenshot_annotated.png").write_bytes(png_bytes)
        log.info("save_annotated turn=%d len=%d", turn, len(annotated_b64))
    except Exception as e:
        log.warning("save annotated png failed: %s", e)


# ------------------------------------------------------------------ #
#  WinAPI mouse actuator                                               #
# ------------------------------------------------------------------ #
_sig(_user32, "SetCursorPos",    [ctypes.c_int, ctypes.c_int],           W.BOOL)
_sig(_user32, "mouse_event",
     [W.DWORD, W.DWORD, W.DWORD, W.DWORD, ctypes.c_ulong],              None)

_MOUSEEVENTF_MOVE       : Final[int] = 0x0001
_MOUSEEVENTF_LEFTDOWN   : Final[int] = 0x0002
_MOUSEEVENTF_LEFTUP     : Final[int] = 0x0004
_MOUSEEVENTF_RIGHTDOWN  : Final[int] = 0x0008
_MOUSEEVENTF_RIGHTUP    : Final[int] = 0x0010
_MOUSEEVENTF_ABSOLUTE   : Final[int] = 0x8000


def _move_to(x: int, y: int) -> None:
    _user32.SetCursorPos(x, y)


def _left_down()  -> None: _user32.mouse_event(_MOUSEEVENTF_LEFTDOWN,  0, 0, 0, 0)
def _left_up()    -> None: _user32.mouse_event(_MOUSEEVENTF_LEFTUP,    0, 0, 0, 0)
def _right_down() -> None: _user32.mouse_event(_MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
def _right_up()   -> None: _user32.mouse_event(_MOUSEEVENTF_RIGHTUP,   0, 0, 0, 0)


def execute_actions(actions: list[dict]) -> None:
    if not bool(getattr(CFG, "PHYSICAL_EXECUTION", True)):
        log.info("PHYSICAL_EXECUTION=False, skipping %d actions", len(actions))
        return

    action_delay  = float(getattr(CFG, "ACTION_DELAY_SECONDS",  0.05))
    drag_steps    = int(getattr(CFG,   "DRAG_DURATION_STEPS",   20))
    drag_step_d   = float(getattr(CFG, "DRAG_STEP_DELAY",       0.01))

    for a in actions:
        name = a.get("name", "")
        x1   = int(a.get("x1", 0))
        y1   = int(a.get("y1", 0))
        x2   = int(a.get("x2", x1))
        y2   = int(a.get("y2", y1))

        log.info("execute action=%s x1=%d y1=%d x2=%d y2=%d", name, x1, y1, x2, y2)

        if name == "move":
            _move_to(x1, y1)

        elif name == "click":
            _move_to(x1, y1)
            time.sleep(0.03)
            _left_down()
            time.sleep(0.03)
            _left_up()

        elif name == "right_click":
            _move_to(x1, y1)
            time.sleep(0.03)
            _right_down()
            time.sleep(0.03)
            _right_up()

        elif name == "double_click":
            _move_to(x1, y1)
            time.sleep(0.03)
            _left_down(); time.sleep(0.03); _left_up()
            time.sleep(0.08)
            _left_down(); time.sleep(0.03); _left_up()

        elif name == "drag":
            _move_to(x1, y1)
            time.sleep(0.05)
            _left_down()
            time.sleep(0.05)
            for step in range(1, drag_steps + 1):
                t = step / drag_steps
                ix = int(x1 + (x2 - x1) * t)
                iy = int(y1 + (y2 - y1) * t)
                _move_to(ix, iy)
                time.sleep(drag_step_d)
            _left_up()

        else:
            log.warning("unknown action name=%s, skipping", name)

        time.sleep(action_delay)


# ------------------------------------------------------------------ #
#  VLM HTTP call                                                       #
# ------------------------------------------------------------------ #
def call_vlm(part1_text: str, annotated_b64: str) -> tuple[str, dict, str | None]:
    """POST to LM Studio OpenAI-compatible endpoint. Returns (text, usage, error)."""
    url     = str(getattr(CFG, "API_URL", ""))
    u       = urllib.parse.urlparse(url)
    host    = u.hostname or "127.0.0.1"
    port    = u.port or 80
    path    = u.path or "/v1/chat/completions"
    t       = float(getattr(CFG, "VLM_HTTP_TIMEOUT_SECONDS", 0) or 0)
    timeout = None if t <= 0 else t

    system_prompt = str(getattr(CFG, "SYSTEM_PROMPT", ""))

    payload = {
        "model":       str(getattr(CFG, "MODEL", "")),
        "temperature": float(getattr(CFG, "TEMPERATURE", 0.7)),
        "top_p":       float(getattr(CFG, "TOP_P", 0.9)),
        "max_tokens":  int(getattr(CFG,   "MAX_TOKENS", 1000)),
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": part1_text},
                    {"type": "image_url", "image_url": {
                        "url": f"data:image/png;base64,{annotated_b64}"
                    }},
                ],
            },
        ],
    }
    body = json.dumps(payload).encode("utf-8")
    log.info("vlm POST %s:%d%s story_len=%d img_len=%d", host, port, path, len(part1_text), len(annotated_b64))

    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("POST", path, body=body, headers={
            "Content-Type":  "application/json",
            "Accept":        "application/json",
            "Connection":    "close",
        })
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        log.info("vlm response status=%d bytes=%d", resp.status, len(data))
        if resp.status < 200 or resp.status >= 300:
            return "", {}, f"HTTP {resp.status}"
        obj   = json.loads(data.decode("utf-8", "replace"))
        text  = cast(str, obj["choices"][0]["message"]["content"])
        usage = cast(dict, obj.get("usage", {}) or {})
        return text, usage, None
    except Exception as e:
        log.error("vlm error: %s", e)
        return "", {}, str(e)


# ------------------------------------------------------------------ #
#  Engine loop                                                         #
# ------------------------------------------------------------------ #
def engine_loop(run_dir: Path) -> None:
    with S.lock:
        S.run_dir = run_dir

    boot_enabled = bool(getattr(CFG, "BOOT_ENABLED", True))
    boot_text    = str(getattr(CFG, "BOOT_VLM_OUTPUT", ""))

    set_phase("boot" if boot_enabled else "running")

    # Inject boot text OR wait for first /inject from panel
    if boot_enabled and boot_text.strip():
        log.info("engine: injecting boot VLM text len=%d", len(boot_text))
        with S.lock:
            S.next_vlm_text = boot_text
            S.next_event.set()
    else:
        log.info("engine: waiting for first /inject")
        set_phase("waiting_inject")

    while not STOP.is_set():
        # ---- Wait for VLM text (boot or from previous iteration) ----
        if not S.next_event.wait(timeout=0.5):
            continue

        with S.lock:
            vlm_text = S.next_vlm_text or ""
            S.next_vlm_text = None
            S.next_event.clear()

        if not vlm_text.strip():
            log.warning("engine: empty vlm_text, skipping turn")
            continue

        with S.lock:
            S.turn += 1
            turn = S.turn
        log.info("engine: === TURN %d ===", turn)
        set_phase("running")

        # ---- Parse ----
        part1, part2 = split_parts(vlm_text)
        bboxes  = extract_bboxes(part1)
        actions = extract_actions(part2)

        with S.lock:
            S.vlm_text  = vlm_text
            S.part1_text = part1
            S.part2_text = part2
            S.bboxes    = bboxes
            S.actions   = actions
            S.msg_id   += 1

        # ---- Execute actions ----
        set_phase("executing")
        execute_actions(actions)

        # ---- Capture screenshot ----
        set_phase("capturing")
        raw_b64, w, h = capture_screenshot()
        if not raw_b64:
            set_phase("error", "capture failed")
            continue

        with S.lock:
            S.raw_b64 = raw_b64

        # ---- Save turn data to disk ----
        save_turn_data(run_dir, turn, part1, part2, bboxes, actions, raw_b64)

        # ---- Publish render job for browser to annotate ----
        with S.lock:
            S.pending_seq      = turn
            S.annotated_seq    = -1
            S.annotated_b64    = ""
            S.annotated_event.clear()

        set_phase("waiting_annotated")
        log.info("engine: waiting for browser annotated seq=%d", turn)

        # Wait for browser to POST /annotated
        while not STOP.is_set():
            if S.annotated_event.wait(timeout=0.5):
                break
            log.debug("engine: still waiting for annotated seq=%d", turn)

        if STOP.is_set():
            break

        with S.lock:
            annotated_b64 = S.annotated_b64

        save_annotated(run_dir, turn, annotated_b64)

        # ---- Call VLM ----
        set_phase("calling_vlm")
        new_vlm_text, usage, err = call_vlm(part1, annotated_b64)

        if err:
            log.error("vlm error turn=%d: %s", turn, err)
            # On error we stay in loop but don't advance — operator can inject
            with S.lock:
                S.error = err
            set_phase("vlm_error")
            # Don't inject next_event — will stall until operator reacts
            # (or could add retry here in future)
            continue

        log.info("vlm ok turn=%d response_len=%d usage=%s", turn, len(new_vlm_text), usage)

        with S.lock:
            S.next_vlm_text = new_vlm_text
            S.next_event.set()

        set_phase("running")


# ------------------------------------------------------------------ #
#  HTTP server                                                         #
# ------------------------------------------------------------------ #
class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads    = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError)):
            return
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054):
            return
        log.warning("server handle_error: %s", exc)
        super().handle_error(request, client_address)


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        return  # suppress default httpd output

    # ---- helpers ----
    def _send_json(self, obj: Any, code: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type",   "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control",  "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> bytes:
        try:
            n = int(self.headers.get("Content-Length", "0"))
            return self.rfile.read(n) if n > 0 else b""
        except Exception:
            return b""

    def _read_json(self) -> dict:
        try:
            return json.loads(self._read_body().decode("utf-8")) or {}
        except Exception:
            return {}

    # ---- GET ----
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        log.info("GET %s", path)

        if path in ("/", "/index.html"):
            b = PANEL_HTML.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type",   "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control",  "no-cache")
            self.end_headers()
            self.wfile.write(b)
            return

        if path == "/config":
            self._send_json({
                "ui":             getattr(CFG, "UI_CONFIG",        {}),
                "bbox_regex":     getattr(CFG, "BBOX_REGEX",       ""),
                "bbox_max":       int(getattr(CFG, "BBOX_MAX",     8)),
                "action_regex":   getattr(CFG, "ACTION_REGEX",     ""),
                "action_max":     int(getattr(CFG, "ACTION_MAX",   10)),
                "part_split":     getattr(CFG, "PART_SPLIT_PATTERN",""),
                "capture_width":  int(getattr(CFG, "CAPTURE_WIDTH", 512)),
                "capture_height": int(getattr(CFG, "CAPTURE_HEIGHT",288)),
            })
            return

        if path == "/state":
            with S.lock:
                self._send_json({
                    "phase":          S.phase,
                    "error":          S.error,
                    "turn":           S.turn,
                    "msg_id":         S.msg_id,
                    "pending_seq":    S.pending_seq,
                    "annotated_seq":  S.annotated_seq,
                    "raw_b64":        S.raw_b64,
                    "bboxes":         S.bboxes,
                    "actions":        S.actions,
                    "part1_text":     S.part1_text,
                    "part2_text":     S.part2_text,
                    "vlm_text":       S.vlm_text,
                })
            return

        self.send_error(404)

    # ---- POST ----
    def do_POST(self):
        path = self.path.split("?", 1)[0]
        log.info("POST %s", path)

        if path == "/annotated":
            body = self._read_json()
            seq  = body.get("seq")
            img  = body.get("image_b64", "")
            log.info("/annotated seq=%s imglen=%d", seq, len(img) if isinstance(img, str) else -1)

            with S.lock:
                expected = S.pending_seq

            if seq != expected:
                self._send_json({"ok": False, "err": f"seq mismatch: got {seq} expected {expected}"}, 409)
                return
            if not isinstance(img, str) or len(img) < 100:
                self._send_json({"ok": False, "err": "image_b64 too short"}, 400)
                return

            with S.lock:
                S.annotated_b64  = img
                S.annotated_seq  = seq
                S.annotated_event.set()

            self._send_json({"ok": True, "seq": seq})
            return

        if path == "/inject":
            # Operator manually injects VLM output (fake or real)
            body = self._read_json()
            text = body.get("vlm_text", "")
            log.info("/inject len=%d", len(text))
            if not isinstance(text, str) or not text.strip():
                self._send_json({"ok": False, "err": "vlm_text empty"}, 400)
                return
            with S.lock:
                S.next_vlm_text = text
                S.next_event.set()
            self._send_json({"ok": True})
            return

        self.send_error(404)


# ------------------------------------------------------------------ #
#  Entry point                                                         #
# ------------------------------------------------------------------ #
def main() -> None:
    run_dir = make_run_dir()
    setup_logging(run_dir)

    log.info("Franz starting run_dir=%s", run_dir)
    log.info("panel=%s config=%s", PANEL_HTML, CONFIG_PATH)

    srv = _Server((HOST, PORT), _Handler)

    def on_sigint(_s, _f):
        log.info("SIGINT — stopping")
        STOP.set()
        try:
            srv.shutdown()
        finally:
            os._exit(0)

    signal.signal(signal.SIGINT, on_sigint)

    engine_thread = threading.Thread(target=engine_loop, args=(run_dir,), daemon=True)
    engine_thread.start()

    log.info("server http://%s:%d", HOST, PORT)
    try:
        webbrowser.open(f"http://{HOST}:{PORT}")
    except Exception as e:
        log.warning("webbrowser.open failed: %s", e)

    srv.serve_forever(poll_interval=0.25)


if __name__ == "__main__":
    main()
```

---

## `panel.html`

```html
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Franz</title>
<style>
  /* ── Reset & base ─────────────────────────────────────────── */
  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

  :root {
    --bg:        #0d0d0f;
    --surface:   #16161a;
    --border:    #2a2a35;
    --accent:    #4a9eff;
    --accent2:   #ff6b35;
    --text:      #e8e8f0;
    --text-dim:  #6b6b80;
    --text-mid:  #a0a0b8;
    --ok:        #3ecf8e;
    --warn:      #f0a000;
    --err:       #ff4455;
    --radius:    8px;
    --mono:      "Cascadia Code","Fira Code","Consolas",monospace;
    --split-x:   62%;
    --split-y:   55%;
  }

  html, body {
    width: 100%; height: 100%; overflow: hidden;
    background: var(--bg); color: var(--text);
    font-family: system-ui, -apple-system, sans-serif;
    font-size: 13px;
  }

  /* ── Layout ────────────────────────────────────────────────── */
  #root {
    display: grid;
    width: 100vw; height: 100vh;
    grid-template-columns: var(--split-x) 4px 1fr;
    grid-template-rows:    var(--split-y) 4px 1fr;
  }

  /* Gutter bars */
  #gutter-v {
    grid-column: 2; grid-row: 1 / 4;
    background: var(--border);
    cursor: col-resize;
    transition: background .15s;
    z-index: 10;
  }
  #gutter-v:hover { background: var(--accent); }

  #gutter-h {
    grid-column: 3; grid-row: 2;
    background: var(--border);
    cursor: row-resize;
    transition: background .15s;
    z-index: 10;
  }
  #gutter-h:hover { background: var(--accent); }

  /* Cross handle at intersection */
  #cross {
    grid-column: 2; grid-row: 2;
    background: var(--accent);
    cursor: move;
    z-index: 20;
    border-radius: 2px;
  }

  /* Panes */
  #pane-canvas  { grid-column: 1; grid-row: 1;     overflow: hidden; position: relative; }
  #pane-vlm     { grid-column: 3; grid-row: 1;     overflow: hidden; display: flex; flex-direction: column; }
  #pane-log     { grid-column: 1; grid-row: 3;     overflow: hidden; display: flex; flex-direction: column; }
  #pane-inject  { grid-column: 3; grid-row: 3;     overflow: hidden; display: flex; flex-direction: column; }

  /* ── Pane chrome ────────────────────────────────────────────── */
  .pane-header {
    display: flex; align-items: center; gap: 8px;
    padding: 6px 10px;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    flex-shrink: 0;
    font-size: 11px; font-weight: 600; letter-spacing: .06em;
    text-transform: uppercase; color: var(--text-dim);
  }
  .pane-header .badge {
    margin-left: auto;
    padding: 1px 7px; border-radius: 20px;
    font-size: 10px; font-weight: 700; letter-spacing: .04em;
    background: var(--border); color: var(--text-mid);
  }
  .pane-header .badge.ok   { background: #1a3d2e; color: var(--ok); }
  .pane-header .badge.warn { background: #3d2e00; color: var(--warn); }
  .pane-header .badge.err  { background: #3d0a10; color: var(--err); }

  .pane-body {
    flex: 1; overflow: auto; padding: 10px;
    scrollbar-width: thin;
    scrollbar-color: var(--border) transparent;
  }

  /* ── Canvas pane ────────────────────────────────────────────── */
  #canvas-wrap {
    width: 100%; height: 100%;
    display: flex; align-items: center; justify-content: center;
    background: #080809;
    position: relative;
  }

  #canvas-stack {
    position: relative;
    /* sized dynamically */
  }

  #canvas-stack canvas {
    position: absolute; top: 0; left: 0;
  }

  #c-base    { position: relative; display: block; }  /* base image */
  #c-heat    { pointer-events: none; }
  #c-label   { pointer-events: none; }

  .canvas-status {
    position: absolute; bottom: 8px; right: 10px;
    font-size: 10px; color: var(--text-dim);
    font-family: var(--mono);
    pointer-events: none;
  }

  /* ── VLM text ────────────────────────────────────────────────── */
  #vlm-raw {
    font-family: var(--mono); font-size: 12px;
    line-height: 1.6; white-space: pre-wrap; word-break: break-word;
    color: var(--text-mid);
  }

  #vlm-raw .part1 { color: #a0d4ff; }
  #vlm-raw .part2 { color: #ffd080; }
  #vlm-raw .action-hit { color: var(--ok); font-weight: 600; }
  #vlm-raw .bbox-hit   { color: var(--accent); font-weight: 600; }

  /* ── Log ─────────────────────────────────────────────────────── */
  #log-list {
    font-family: var(--mono); font-size: 11px;
    line-height: 1.5; list-style: none;
  }
  #log-list li { padding: 1px 0; border-bottom: 1px solid #1a1a20; }
  #log-list li.info  { color: var(--text-dim); }
  #log-list li.ok    { color: var(--ok); }
  #log-list li.warn  { color: var(--warn); }
  #log-list li.error { color: var(--err); }
  #log-list li time  { color: #3a3a50; margin-right: 6px; }

  /* ── Inject pane ─────────────────────────────────────────────── */
  #inject-area {
    flex: 1;
    display: flex; flex-direction: column; gap: 8px;
    padding: 10px;
  }

  #inject-textarea {
    flex: 1;
    background: #0a0a0e; border: 1px solid var(--border);
    border-radius: var(--radius);
    color: var(--text); font-family: var(--mono); font-size: 12px;
    padding: 8px; resize: none; outline: none;
    transition: border-color .15s;
    line-height: 1.6;
  }
  #inject-textarea:focus { border-color: var(--accent); }

  .inject-row {
    display: flex; gap: 8px; align-items: center; flex-shrink: 0;
  }

  button {
    padding: 6px 16px; border-radius: var(--radius);
    border: 1px solid var(--border);
    background: var(--surface); color: var(--text);
    font-size: 12px; font-weight: 600; cursor: pointer;
    transition: background .12s, border-color .12s, color .12s;
    white-space: nowrap;
  }
  button:hover { background: var(--border); }

  button.primary {
    background: var(--accent); color: #000;
    border-color: var(--accent);
  }
  button.primary:hover { background: #6ab8ff; }

  button.danger {
    background: transparent; color: var(--err);
    border-color: var(--err);
  }
  button.danger:hover { background: #3d0a10; }

  #inject-status {
    font-size: 11px; font-family: var(--mono);
    color: var(--text-dim); flex: 1;
  }

  /* ── Status bar ─────────────────────────────────────────────── */
  #statusbar {
    position: fixed; bottom: 0; left: 0; right: 0;
    height: 22px; line-height: 22px;
    background: var(--surface);
    border-top: 1px solid var(--border);
    display: flex; gap: 0; font-size: 11px;
    z-index: 100;
  }
  .sb-item {
    padding: 0 12px;
    border-right: 1px solid var(--border);
    color: var(--text-dim);
  }
  .sb-item span { color: var(--text-mid); }
  .sb-phase { color: var(--accent) !important; }

  /* ── Scrollbars ─────────────────────────────────────────────── */
  ::-webkit-scrollbar { width: 6px; height: 6px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: var(--border); border-radius: 3px; }
  ::-webkit-scrollbar-thumb:hover { background: #44445a; }
</style>
</head>
<body>

<div id="root">
  <!-- Left pane: canvas -->
  <div id="pane-canvas">
    <div class="pane-header">
      Annotated View
      <span class="badge" id="badge-img">—</span>
    </div>
    <div id="canvas-wrap">
      <div id="canvas-stack">
        <canvas id="c-base"></canvas>
        <canvas id="c-heat"></canvas>
        <canvas id="c-label"></canvas>
      </div>
      <div class="canvas-status" id="canvas-status">no frame</div>
    </div>
  </div>

  <!-- Vertical gutter -->
  <div id="gutter-v"></div>

  <!-- Top-right pane: VLM text -->
  <div id="pane-vlm">
    <div class="pane-header">
      VLM Output
      <span class="badge" id="badge-turn">turn 0</span>
    </div>
    <div class="pane-body">
      <pre id="vlm-raw">Waiting for first response…</pre>
    </div>
  </div>

  <!-- Cross handle -->
  <div id="cross"></div>

  <!-- Horizontal gutter -->
  <div id="gutter-h"></div>

  <!-- Bottom-left pane: log -->
  <div id="pane-log">
    <div class="pane-header">
      Event Log
      <span class="badge" id="badge-phase">init</span>
    </div>
    <div class="pane-body">
      <ul id="log-list"></ul>
    </div>
  </div>

  <!-- Bottom-right pane: inject -->
  <div id="pane-inject">
    <div class="pane-header">
      Manual Inject
      <span class="badge" id="badge-inject">idle</span>
    </div>
    <div id="inject-area">
      <textarea id="inject-textarea" placeholder="Paste fake or real VLM output here (PART 1 … PART 2 …) then click Inject."></textarea>
      <div class="inject-row">
        <button class="primary" id="btn-inject">⚡ Inject</button>
        <button id="btn-clear-inject">Clear</button>
        <span id="inject-status"></span>
      </div>
    </div>
  </div>
</div>

<div id="statusbar">
  <div class="sb-item">Franz</div>
  <div class="sb-item">phase: <span class="sb-phase" id="sb-phase">—</span></div>
  <div class="sb-item">turn: <span id="sb-turn">0</span></div>
  <div class="sb-item">msg: <span id="sb-msg">0</span></div>
  <div class="sb-item">seq: <span id="sb-seq">—</span></div>
  <div class="sb-item" id="sb-error" style="color:var(--err);display:none"></div>
</div>

<script type="module">
'use strict';

// ── Config from server ──────────────────────────────────────────────
let CFG = {
  ui: {},
  bbox_regex: "",
  bbox_max: 8,
  action_regex: "",
  action_max: 10,
  capture_width: 512,
  capture_height: 288,
};

async function loadConfig() {
  try {
    const r = await fetch('/config');
    if (r.ok) CFG = await r.json();
    uiLog('config loaded', 'ok');
  } catch (e) {
    uiLog(`config load failed: ${e}`, 'error');
  }
}

// ── Logging ─────────────────────────────────────────────────────────
const logList = document.getElementById('log-list');
const MAX_LOG = 200;
function uiLog(msg, level = 'info') {
  const li = document.createElement('li');
  li.className = level;
  const t = document.createElement('time');
  t.textContent = new Date().toLocaleTimeString('en-GB', { hour12: false });
  li.appendChild(t);
  li.appendChild(document.createTextNode(msg));
  logList.prepend(li);
  while (logList.children.length > MAX_LOG) logList.removeChild(logList.lastChild);
  console.info(`[franz][${level}] ${msg}`);
}

// ── Resizable split ──────────────────────────────────────────────────
const root = document.getElementById('root');
const LS_KEY_X = 'franz_split_x';
const LS_KEY_Y = 'franz_split_y';

let splitX = parseFloat(localStorage.getItem(LS_KEY_X) || '62');
let splitY = parseFloat(localStorage.getItem(LS_KEY_Y) || '55');

function applyLayout() {
  root.style.gridTemplateColumns = `${splitX}% 4px 1fr`;
  root.style.gridTemplateRows    = `${splitY}% 4px 1fr`;
}
applyLayout();

function makeDragger(onMove) {
  return function startDrag(e) {
    e.preventDefault();
    const move = (ev) => onMove(ev);
    const up   = () => { window.removeEventListener('mousemove', move); window.removeEventListener('mouseup', up); };
    window.addEventListener('mousemove', move);
    window.addEventListener('mouseup', up);
  };
}

document.getElementById('gutter-v').addEventListener('mousedown', makeDragger(e => {
  splitX = Math.max(15, Math.min(85, (e.clientX / window.innerWidth) * 100));
  localStorage.setItem(LS_KEY_X, splitX);
  applyLayout(); fitCanvas();
}));

document.getElementById('gutter-h').addEventListener('mousedown', makeDragger(e => {
  splitY = Math.max(15, Math.min(85, (e.clientY / window.innerHeight) * 100));
  localStorage.setItem(LS_KEY_Y, splitY);
  applyLayout(); fitCanvas();
}));

document.getElementById('cross').addEventListener('mousedown', makeDragger(e => {
  splitX = Math.max(15, Math.min(85, (e.clientX / window.innerWidth) * 100));
  splitY = Math.max(15, Math.min(85, (e.clientY / window.innerHeight) * 100));
  localStorage.setItem(LS_KEY_X, splitX);
  localStorage.setItem(LS_KEY_Y, splitY);
  applyLayout(); fitCanvas();
}));

// ── Canvas layer setup ───────────────────────────────────────────────
const cBase  = document.getElementById('c-base');
const cHeat  = document.getElementById('c-heat');
const cLabel = document.getElementById('c-label');
const stack  = document.getElementById('canvas-stack');
const wrap   = document.getElementById('canvas-wrap');
const ctxBase  = cBase.getContext('2d');
const ctxHeat  = cHeat.getContext('2d');
const ctxLabel = cLabel.getContext('2d');

let canvasW = 0, canvasH = 0;

function resizeCanvases(w, h) {
  if (canvasW === w && canvasH === h) return;
  canvasW = w; canvasH = h;
  [cBase, cHeat, cLabel].forEach(c => { c.width = w; c.height = h; });
  stack.style.width  = `${w}px`;
  stack.style.height = `${h}px`;
}

function fitCanvas() {
  if (!canvasW || !canvasH) return;
  const ww = wrap.clientWidth  - 4;
  const wh = wrap.clientHeight - 4;
  const scale = Math.min(ww / canvasW, wh / canvasH, 1);
  const dw = Math.round(canvasW * scale);
  const dh = Math.round(canvasH * scale);
  stack.style.width  = `${dw}px`;
  stack.style.height = `${dh}px`;
  [cBase, cHeat, cLabel].forEach(c => {
    c.style.width  = `${dw}px`;
    c.style.height = `${dh}px`;
  });
}

window.addEventListener('resize', fitCanvas);

// ── Overlay rendering ────────────────────────────────────────────────
function clearLayer(ctx) {
  ctx.clearRect(0, 0, canvasW, canvasH);
}

/** Draw orange radial heat for executed actions */
function drawExecutedHeat(actions) {
  const cfg = (CFG.ui?.executed_heat) || {};
  if (cfg.enabled === false) return;
  clearLayer(ctxHeat);
  const radiusScale = cfg.radius_scale ?? 0.22;
  const stops = cfg.stops ?? [
    [0.00, 'rgba(255,40,0,0.88)'],
    [0.25, 'rgba(255,80,0,0.70)'],
    [0.55, 'rgba(255,120,0,0.35)'],
    [1.00, 'rgba(255,160,0,0.00)'],
  ];
  const r = Math.max(canvasW, canvasH) * radiusScale;

  for (const a of actions) {
    const x = a.x1;
    const y = a.y1;
    const grad = ctxHeat.createRadialGradient(x, y, 0, x, y, r);
    for (const [pos, col] of stops) grad.addColorStop(pos, col);
    ctxHeat.beginPath();
    ctxHeat.arc(x, y, r, 0, Math.PI * 2);
    ctxHeat.fillStyle = grad;
    ctxHeat.fill();

    // Also draw endpoint for drag
    if (a.x2 !== undefined && a.y2 !== undefined) {
      const x2 = a.x2, y2 = a.y2;
      const grad2 = ctxHeat.createRadialGradient(x2, y2, 0, x2, y2, r * 0.6);
      for (const [pos, col] of stops) grad2.addColorStop(pos, col);
      ctxHeat.beginPath();
      ctxHeat.arc(x2, y2, r * 0.6, 0, Math.PI * 2);
      ctxHeat.fillStyle = grad2;
      ctxHeat.fill();

      // Line connecting drag endpoints
      ctxHeat.beginPath();
      ctxHeat.moveTo(x, y);
      ctxHeat.lineTo(x2, y2);
      ctxHeat.strokeStyle = 'rgba(255,100,20,0.35)';
      ctxHeat.lineWidth = 2;
      ctxHeat.stroke();
    }
  }
}

/** Draw blue gradient box heat for bboxes */
function drawBboxHeat(bboxes) {
  const cfg = (CFG.ui?.bbox_heat) || {};
  if (cfg.enabled === false) return;
  const border      = cfg.border       ?? 'rgba(80,160,255,0.75)';
  const borderWidth = cfg.border_width ?? 2;
  const fillStops   = cfg.fill_stops   ?? [
    [0.00, 'rgba(80,160,255,0.28)'],
    [0.50, 'rgba(80,160,255,0.12)'],
    [1.00, 'rgba(80,160,255,0.00)'],
  ];

  for (const bb of bboxes) {
    const { x1, y1, x2, y2 } = bb;
    const bw = x2 - x1, bh = y2 - y1;
    if (bw <= 0 || bh <= 0) continue;

    const cx = x1 + bw / 2, cy = y1 + bh / 2;
    const rr = Math.max(bw, bh) / 2;
    const grad = ctxHeat.createRadialGradient(cx, cy, 0, cx, cy, rr);
    for (const [pos, col] of fillStops) grad.addColorStop(pos, col);
    ctxHeat.fillStyle = grad;
    ctxHeat.fillRect(x1, y1, bw, bh);

    ctxHeat.strokeStyle  = border;
    ctxHeat.lineWidth    = borderWidth;
    ctxHeat.strokeRect(x1 + borderWidth / 2, y1 + borderWidth / 2, bw - borderWidth, bh - borderWidth);
  }
}

/** Draw text labels for actions */
function drawLabels(actions) {
  clearLayer(ctxLabel);
  ctxLabel.font         = 'bold 10px "Cascadia Code","Fira Code",Consolas,monospace';
  ctxLabel.textBaseline = 'bottom';
  actions.forEach((a, i) => {
    const label = `${i + 1}. ${a.name}(${a.x1},${a.y1})`;
    const x     = a.x1 + 6;
    const y     = a.y1 - 3;
    ctxLabel.fillStyle = 'rgba(0,0,0,0.7)';
    const m = ctxLabel.measureText(label);
    ctxLabel.fillRect(x - 2, y - 11, m.width + 4, 13);
    ctxLabel.fillStyle = '#fff';
    ctxLabel.fillText(label, x, y);
  });
}

/** Load base image from b64 string */
function loadBaseImage(b64) {
  return new Promise((resolve, reject) => {
    const img  = new Image();
    img.onload  = () => {
      resizeCanvases(img.naturalWidth, img.naturalHeight);
      ctxBase.drawImage(img, 0, 0);
      fitCanvas();
      resolve();
    };
    img.onerror = reject;
    img.src = `data:image/png;base64,${b64}`;
  });
}

/** Export annotated canvas (base + heat + label merged) as base64 PNG */
function exportAnnotated() {
  const off = new OffscreenCanvas(canvasW, canvasH);
  const ctx = off.getContext('2d');
  ctx.drawImage(cBase,  0, 0);
  ctx.drawImage(cHeat,  0, 0);
  ctx.drawImage(cLabel, 0, 0);
  return new Promise(resolve => {
    off.convertToBlob({ type: 'image/png' }).then(blob => {
      const reader = new FileReader();
      reader.onload = () => {
        const b64 = reader.result.split(',')[1];
        resolve(b64);
      };
      reader.readAsDataURL(blob);
    });
  });
}

// ── VLM text renderer ─────────────────────────────────────────────────
const vlmRaw = document.getElementById('vlm-raw');

function highlightVlmText(text, bboxes, actions) {
  // Build a simple highlighted version
  // We'll escape HTML then re-highlight matched regions
  const escape = s => s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');

  // Split on PART 2 boundary first
  const splitPat = new RegExp(CFG.part_split || 'PART\\s*2', 'i');
  const m = text.match(splitPat);
  let p1html, p2html;
  if (m) {
    const idx = text.indexOf(m[0]);
    const p1  = text.slice(0, idx);
    const p2  = text.slice(idx);
    p1html = `<span class="part1">${escape(p1)}</span>`;
    p2html = `<span class="part2">${escape(p2)}</span>`;
  } else {
    p1html = `<span class="part1">${escape(text)}</span>`;
    p2html = '';
  }
  vlmRaw.innerHTML = p1html + p2html;
}

// ── Status bar ────────────────────────────────────────────────────────
function updateStatusBar(state) {
  document.getElementById('sb-phase').textContent = state.phase ?? '—';
  document.getElementById('sb-turn').textContent  = state.turn  ?? 0;
  document.getElementById('sb-msg').textContent   = state.msg_id ?? 0;
  document.getElementById('sb-seq').textContent   = state.pending_seq ?? '—';

  const errEl = document.getElementById('sb-error');
  if (state.error) {
    errEl.style.display = '';
    errEl.textContent   = `error: ${state.error}`;
  } else {
    errEl.style.display = 'none';
  }

  document.getElementById('badge-phase').textContent = state.phase ?? '—';
  document.getElementById('badge-phase').className =
    state.phase === 'error' || state.phase === 'vlm_error' ? 'badge err' :
    state.phase === 'running' || state.phase === 'calling_vlm' ? 'badge ok' :
    'badge warn';

  document.getElementById('badge-turn').textContent = `turn ${state.turn}`;
  document.getElementById('canvas-status').textContent =
    canvasW ? `${canvasW}×${canvasH}` : 'no frame';
}

// ── Polling loop ──────────────────────────────────────────────────────
let lastMsgId    = -1;
let lastPendingSeq = -1;
let processing   = false;

async function postAnnotated(seq, b64) {
  try {
    const r = await fetch('/annotated', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ seq, image_b64: b64 }),
    });
    const j = await r.json();
    uiLog(`/annotated seq=${seq} ok=${j.ok}`, j.ok ? 'ok' : 'error');
    return j.ok;
  } catch (e) {
    uiLog(`/annotated POST failed: ${e}`, 'error');
    return false;
  }
}

async function handleNewFrame(state) {
  if (processing) return;
  processing = true;
  try {
    const seq  = state.pending_seq;
    const b64  = state.raw_b64;
    uiLog(`new frame seq=${seq} b64len=${b64?.length}`, 'info');

    document.getElementById('badge-img').textContent = `seq ${seq}`;
    document.getElementById('badge-img').className   = 'badge warn';

    // Load base image
    await loadBaseImage(b64);

    // Draw overlays
    clearLayer(ctxHeat);
    drawBboxHeat(state.bboxes  || []);
    drawExecutedHeat(state.actions || []);
    drawLabels(state.actions || []);

    // Update VLM text panel
    if (state.vlm_text) {
      highlightVlmText(state.vlm_text, state.bboxes, state.actions);
    }

    // Export annotated
    const annotatedB64 = await exportAnnotated();
    uiLog(`exported annotated len=${annotatedB64.length}`, 'ok');

    // POST back
    const ok = await postAnnotated(seq, annotatedB64);
    document.getElementById('badge-img').textContent = ok ? `seq ${seq} ✓` : `seq ${seq} ✗`;
    document.getElementById('badge-img').className   = ok ? 'badge ok' : 'badge err';

  } catch (e) {
    uiLog(`handleNewFrame error: ${e}`, 'error');
  } finally {
    processing = false;
  }
}

async function poll() {
  try {
    const r = await fetch('/state');
    if (!r.ok) { uiLog(`/state HTTP ${r.status}`, 'warn'); return; }
    const state = await r.json();
    updateStatusBar(state);

    // New VLM message?
    if (state.msg_id !== lastMsgId && state.vlm_text) {
      lastMsgId = state.msg_id;
      uiLog(`new vlm msg_id=${state.msg_id} turn=${state.turn}`, 'ok');
      highlightVlmText(state.vlm_text, state.bboxes, state.actions);
    }

    // New frame to annotate?
    const needsAnnotation =
      state.phase === 'waiting_annotated' &&
      state.pending_seq > 0 &&
      state.pending_seq !== lastPendingSeq &&
      state.raw_b64?.length > 100;

    if (needsAnnotation) {
      lastPendingSeq = state.pending_seq;
      await handleNewFrame(state);
    }

  } catch (e) {
    uiLog(`poll error: ${e}`, 'warn');
  }
}

// Poll every 400ms
setInterval(poll, 400);

// ── Inject panel ───────────────────────────────────────────────────────
const injectTA     = document.getElementById('inject-textarea');
const injectStatus = document.getElementById('inject-status');
const badgeInject  = document.getElementById('badge-inject');

document.getElementById('btn-inject').addEventListener('click', async () => {
  const text = injectTA.value.trim();
  if (!text) { injectStatus.textContent = 'nothing to inject'; return; }
  try {
    badgeInject.textContent = 'sending…';
    badgeInject.className   = 'badge warn';
    const r = await fetch('/inject', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ vlm_text: text }),
    });
    const j = await r.json();
    if (j.ok) {
      injectStatus.textContent  = '✓ injected';
      badgeInject.textContent   = 'ok';
      badgeInject.className     = 'badge ok';
      uiLog('manual inject sent', 'ok');
    } else {
      injectStatus.textContent = `✗ ${j.err}`;
      badgeInject.textContent  = 'error';
      badgeInject.className    = 'badge err';
      uiLog(`inject failed: ${j.err}`, 'error');
    }
  } catch (e) {
    injectStatus.textContent = `✗ ${e}`;
    badgeInject.textContent  = 'error';
    badgeInject.className    = 'badge err';
    uiLog(`inject error: ${e}`, 'error');
  }
});

document.getElementById('btn-clear-inject').addEventListener('click', () => {
  injectTA.value           = '';
  injectStatus.textContent = '';
  badgeInject.textContent  = 'idle';
  badgeInject.className    = 'badge';
});

// ── Boot ──────────────────────────────────────────────────────────────
(async () => {
  uiLog('Franz panel starting', 'info');
  await loadConfig();
  uiLog(`capture size: ${CFG.capture_width}×${CFG.capture_height}`, 'info');
  uiLog('polling /state every 400ms', 'info');
})();
</script>
</body>
</html>
```

---

## What you get

| File | Role |
|---|---|
| `config.py` | All tunable knobs — regexps, crop, resize, boot text, VLM URL |
| `main.py` | Engine + capture + actuator + HTTP server — no pip |
| `panel.html` | Modern HTML5/CSS/JS — Chrome only, no frameworks |

**Turn folder layout:**
```
runs/run_0001/
  turn_0001/
    part1.json
    part2.json
    bboxes.json
    actions.json
    screenshot_raw.png
    screenshot_annotated.png
  turn_0002/
    ...
  main.log
```

**To spark without LM Studio:** set `BOOT_ENABLED = True` and fill `BOOT_VLM_OUTPUT` in `config.py`. The engine injects it automatically on start. You can also paste any text into the inject panel and hit ⚡ Inject at any time — including while the loop is running to override or restart it.