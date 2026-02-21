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
    pattern = str(getattr(CFG, "BBOX_REGEX", r"$\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*$"))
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
        r"\s*$\s*(\d{1,4})\s*,\s*(\d{1,4})"
        r"(?:\s*,\s*(\d{1,4})\s*,\s*(\d{1,4}))?\s*$"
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
