#!/usr/bin/env python3
"""In-container X11 desktop automation controller (CLI stdin + in-process daemon).

Provides direct libXtst (<1ms) cursor & keyboard control, zero-copy raw frame
hooks, ROI/multi-format capture, temporal filmstrip/burst rendering, 60Hz
reflex triggers (wait_for / hold_until), pinned HUD ROI OCR, AT-SPI2 + Thai/Eng
OCR Set-of-Mark UI inspection, and H.264 MP4 clip recording.
"""

from __future__ import annotations

import base64
import ctypes
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps, ImageStat

DISPLAY = os.environ.get("DISPLAY", ":1")
BASE_ENV: dict[str, str] = {**os.environ, "DISPLAY": DISPLAY}


def _load_session_env() -> None:
    """Propagate container XFCE D-Bus & GPU variables into os.environ and BASE_ENV."""
    env_file = "/tmp/whale_dbus.env"
    if not os.path.exists(env_file):
        return
    try:
        with open(env_file, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if key and val and not os.environ.get(key):
                    os.environ[key] = val
                    BASE_ENV[key] = val
    except OSError:
        pass


_load_session_env()

try:
    import pyatspi  # type: ignore[import-not-found]
except Exception:
    pyatspi = None  # type: ignore[assignment]

BUTTON_MAP: dict[str, int] = {"left": 1, "middle": 2, "right": 3}
SCROLL_DIR_MAP: dict[str, int] = {"up": 4, "down": 5, "left": 6, "right": 7}
_ACTION_LOCK = threading.Lock()
_FAST_FRAME_PROVIDER: Optional[Callable[[], tuple[bytes, str]]] = None
_RAW_FRAME_PROVIDER: Optional[Callable[[], Optional[tuple[int, int, int, bytes]]]] = None
_RING_PROVIDER: Optional[Callable[[float, int], list[tuple[int, float, int, int, bytes]]]] = None

INTERACTIVE_ROLES = {
    "push button",
    "toggle button",
    "check box",
    "radio button",
    "menu item",
    "check menu item",
    "radio menu item",
    "combo box",
    "page tab",
    "entry",
    "password text",
    "spin button",
    "slider",
    "link",
    "icon",
    "list item",
    "table cell",
    "tree item",
}

# Common hotkey alias -> X11 KeySym string mapping for direct libXtst dispatch
_KEYSYM_ALIASES: dict[str, str] = {
    "ctrl": "Control_L",
    "control": "Control_L",
    "lctrl": "Control_L",
    "rctrl": "Control_R",
    "alt": "Alt_L",
    "lalt": "Alt_L",
    "ralt": "Alt_R",
    "shift": "Shift_L",
    "lshift": "Shift_L",
    "rshift": "Shift_R",
    "super": "Super_L",
    "win": "Super_L",
    "meta": "Meta_L",
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "space",
    "backspace": "BackSpace",
    "del": "Delete",
    "delete": "Delete",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "page_up": "Prior",
    "pagedown": "Next",
    "page_down": "Next",
}


class _XWindowAttrs(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("border_width", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p),
        ("root", ctypes.c_ulong),
        ("c_class", ctypes.c_int),
        ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int),
        ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int),
        ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


class _XTestController:
    """In-process libX11 + libXtst ctypes controller eliminating xdotool fork overhead."""

    def __init__(self, display_name: str) -> None:
        self._display_bytes = display_name.encode("ascii", "replace")
        self._lock = threading.Lock()
        self._x11: Any = None
        self._xtst: Any = None
        self._dpy: Any = None
        self.available = False
        try:
            x11 = ctypes.CDLL("libX11.so.6")
            xtst = ctypes.CDLL("libXtst.so.6")
            x11.XInitThreads()
            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
            x11.XDefaultScreen.restype = ctypes.c_int
            x11.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
            x11.XDisplayWidth.restype = ctypes.c_int
            x11.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
            x11.XDisplayHeight.restype = ctypes.c_int
            x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            x11.XDefaultRootWindow.restype = ctypes.c_ulong
            x11.XGetWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XWindowAttrs)]
            x11.XGetWindowAttributes.restype = ctypes.c_int
            x11.XQueryPointer.argtypes = [
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_uint),
            ]
            x11.XQueryPointer.restype = ctypes.c_int
            x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
            x11.XStringToKeysym.restype = ctypes.c_ulong
            x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            x11.XKeysymToKeycode.restype = ctypes.c_ubyte
            x11.XFlush.argtypes = [ctypes.c_void_p]
            x11.XFlush.restype = ctypes.c_int

            xtst.XTestQueryExtension.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
            ]
            xtst.XTestQueryExtension.restype = ctypes.c_int
            xtst.XTestFakeMotionEvent.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_ulong,
            ]
            xtst.XTestFakeMotionEvent.restype = ctypes.c_int
            xtst.XTestFakeButtonEvent.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_int,
                ctypes.c_ulong,
            ]
            xtst.XTestFakeButtonEvent.restype = ctypes.c_int
            xtst.XTestFakeKeyEvent.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_int,
                ctypes.c_ulong,
            ]
            xtst.XTestFakeKeyEvent.restype = ctypes.c_int

            self._x11 = x11
            self._xtst = xtst
            dpy = self._ensure_dpy()
            if dpy:
                ev, err, maj, min_v = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
                if xtst.XTestQueryExtension(dpy, ctypes.byref(ev), ctypes.byref(err), ctypes.byref(maj), ctypes.byref(min_v)):
                    self.available = True
        except Exception:
            self.available = False

    def _ensure_dpy(self) -> Any:
        if not self._x11:
            return None
        if not self._dpy:
            self._dpy = self._x11.XOpenDisplay(self._display_bytes)
        return self._dpy

    def get_display_and_mouse(self) -> Optional[tuple[str, int, int]]:
        if not self.available:
            return None
        with self._lock:
            dpy = self._ensure_dpy()
            if not dpy:
                return None
            root = self._x11.XDefaultRootWindow(dpy)
            attrs = _XWindowAttrs()
            if not self._x11.XGetWindowAttributes(dpy, root, ctypes.byref(attrs)):
                return None
            w, h = int(attrs.width), int(attrs.height)
            r_ret, c_ret = ctypes.c_ulong(), ctypes.c_ulong()
            rx, ry, wx, wy = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
            mask = ctypes.c_uint()
            ok = self._x11.XQueryPointer(
                dpy,
                root,
                ctypes.byref(r_ret),
                ctypes.byref(c_ret),
                ctypes.byref(rx),
                ctypes.byref(ry),
                ctypes.byref(wx),
                ctypes.byref(wy),
                ctypes.byref(mask),
            )
            if not ok or w <= 0 or h <= 0:
                return None
            return f"{w}x{h}", int(rx.value), int(ry.value)

    def move_abs(self, x: int, y: int) -> bool:
        if not self.available:
            return False
        with self._lock:
            dpy = self._ensure_dpy()
            if not dpy:
                return False
            rc = self._xtst.XTestFakeMotionEvent(dpy, -1, int(x), int(y), 0)
            self._x11.XFlush(dpy)
            return rc != 0

    def button_event(self, button_num: int, is_press: bool) -> bool:
        if not self.available:
            return False
        with self._lock:
            dpy = self._ensure_dpy()
            if not dpy:
                return False
            rc = self._xtst.XTestFakeButtonEvent(dpy, int(button_num), 1 if is_press else 0, 0)
            self._x11.XFlush(dpy)
            return rc != 0

    def resolve_combo_keycodes(self, combo: str) -> Optional[list[int]]:
        """Map a combo like 'ctrl+l' or 'Shift_L' to X11 keycodes; returns None for fallback."""
        if not self.available:
            return None
        with self._lock:
            dpy = self._ensure_dpy()
            if not dpy:
                return None
            codes: list[int] = []
            for raw_part in combo.split("+"):
                token = raw_part.strip()
                if not token:
                    return None
                mapped = _KEYSYM_ALIASES.get(token.lower(), token)
                keysym = self._x11.XStringToKeysym(mapped.encode("ascii", "ignore"))
                if keysym == 0 and len(mapped) == 1:
                    keysym = ord(mapped)
                if keysym == 0:
                    return None
                kc = int(self._x11.XKeysymToKeycode(dpy, keysym))
                if kc == 0:
                    return None
                codes.append(kc)
            return codes if codes else None

    def key_event(self, keycode: int, is_press: bool) -> bool:
        if not self.available:
            return False
        with self._lock:
            dpy = self._ensure_dpy()
            if not dpy:
                return False
            rc = self._xtst.XTestFakeKeyEvent(dpy, int(keycode), 1 if is_press else 0, 0)
            self._x11.XFlush(dpy)
            return rc != 0


_XTEST = _XTestController(DISPLAY)


def set_fast_frame_provider(fn: Optional[Callable[[], tuple[bytes, str]]]) -> None:
    """Allow whale_stream_proxy's in-memory X11 cache to supply zero-copy PNG frames."""
    global _FAST_FRAME_PROVIDER
    _FAST_FRAME_PROVIDER = fn


def set_raw_frame_provider(fn: Optional[Callable[[], Optional[tuple[int, int, int, bytes]]]]) -> None:
    """Allow direct raw BGRX frame access (w, h, stride, raw) for 60Hz reflex & MP4 recording."""
    global _RAW_FRAME_PROVIDER
    _RAW_FRAME_PROVIDER = fn


def set_ring_provider(fn: Optional[Callable[[float, int], list[tuple[int, float, int, int, bytes]]]]) -> None:
    """Allow reading recent compressed frames from whale_stream_proxy's RAM ring buffer."""
    global _RING_PROVIDER
    _RING_PROVIDER = fn


def run_cmd(
    args: list[str],
    *,
    input_bytes: bytes | None = None,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess[bytes]:
    """Execute a command against the virtual X11 display."""
    return subprocess.run(
        args,
        input=input_bytes,
        env=BASE_ENV,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _get_display_and_mouse() -> tuple[str, int | None, int | None]:
    """Read current X11 display WxH and pointer coordinates via libX11 with xdotool fallback."""
    fast = _XTEST.get_display_and_mouse()
    if fast is not None:
        return fast
    geom_raw = run_cmd(["xdotool", "getdisplaygeometry"]).stdout.decode("utf-8", "replace").strip().split()
    geom = "x".join(geom_raw) if len(geom_raw) == 2 else "1280x720"
    loc = run_cmd(["xdotool", "getmouselocation", "--shell"]).stdout.decode("utf-8", "replace")
    mx, my = None, None
    for line in loc.splitlines():
        if line.startswith("X="):
            mx = int(line.split("=", 1)[1])
        elif line.startswith("Y="):
            my = int(line.split("=", 1)[1])
    return geom, mx, my


def _capture_pil_image() -> tuple[Image.Image, str, int | None, int | None]:
    """Grab current screen as a PIL RGB Image using raw SHM provider first, then fast PNG/scrot."""
    geom, mx, my = _get_display_and_mouse()
    if _RAW_FRAME_PROVIDER is not None:
        try:
            raw_info = _RAW_FRAME_PROVIDER()
            if raw_info is not None:
                w, h, stride, raw_bytes = raw_info
                img = Image.frombuffer("RGB", (w, h), raw_bytes, "raw", "BGRX", stride, 1).copy()
                return img, f"{w}x{h}", mx, my
        except Exception:
            pass
    raw_png, fast_geom, mx, my = _capture_png_bytes()
    img = Image.open(io.BytesIO(raw_png)).convert("RGB")
    return img, fast_geom, mx, my


def _capture_png_bytes() -> tuple[bytes, str, int | None, int | None]:
    """Grab current screen as PNG bytes plus geometry and pointer coordinates."""
    geom, mx, my = _get_display_and_mouse()
    if _FAST_FRAME_PROVIDER is not None:
        try:
            raw_png, fast_geom = _FAST_FRAME_PROVIDER()
            if raw_png:
                return raw_png, (fast_geom or geom), mx, my
        except Exception:
            pass

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        res = run_cmd(["scrot", "-p", "-o", tmp_path], timeout=10.0)
        if res.returncode != 0:
            res = run_cmd(["scrot", "-o", tmp_path], timeout=10.0)
        if res.returncode != 0:
            raise RuntimeError(f"scrot failed: {res.stderr.decode('utf-8', 'replace')}")
        with open(tmp_path, "rb") as fh:
            raw = fh.read()
        return raw, geom, mx, my
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _clamp_roi(roi: Any, width: int, height: int) -> Optional[tuple[int, int, int, int]]:
    """Validate and clamp [x, y, w, h] ROI to display boundaries."""
    if roi is None:
        return None
    if not isinstance(roi, (list, tuple)) or len(roi) != 4:
        raise ValueError("roi must be [x, y, w, h]")
    rx, ry, rw, rh = (int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3]))
    rx = max(0, min(rx, width - 1))
    ry = max(0, min(ry, height - 1))
    rw = max(8, min(rw, width - rx))
    rh = max(8, min(rh, height - ry))
    return rx, ry, rw, rh


def _encode_image_payload(
    img: Image.Image,
    *,
    roi: Any = None,
    max_width: Optional[int] = None,
    fmt: str = "png",
    quality: int = 90,
) -> tuple[bytes, str, str, Optional[tuple[int, int, int, int]]]:
    """Optionally crop to ROI, downscale to max_width, and encode as png/jpeg/webp."""
    w, h = img.size
    clamped = _clamp_roi(roi, w, h)
    out_img = img.crop((clamped[0], clamped[1], clamped[0] + clamped[2], clamped[1] + clamped[3])) if clamped else img
    if max_width and max_width > 0 and out_img.width > max_width:
        new_h = max(1, int(round((out_img.height * max_width) / out_img.width)))
        out_img = out_img.resize((int(max_width), new_h), Image.Resampling.LANCZOS)

    norm_fmt = fmt.strip().lower()
    buf = io.BytesIO()
    if norm_fmt in ("jpg", "jpeg"):
        out_img.convert("RGB").save(buf, format="JPEG", quality=max(50, min(98, int(quality))), subsampling=0)
        return buf.getvalue(), "jpeg", "image/jpeg", clamped
    if norm_fmt == "webp":
        out_img.convert("RGB").save(buf, format="WEBP", quality=max(50, min(98, int(quality))), method=2)
        return buf.getvalue(), "webp", "image/webp", clamped
    out_img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue(), "png", "image/png", clamped


def _glide_mouse(target_x: int, target_y: int, *, smooth: bool = True, duration_ms: int = 100) -> bool:
    """Move cursor smoothly along an ease-out trajectory using libXtst (<1ms overhead)."""
    if not smooth:
        if _XTEST.move_abs(target_x, target_y):
            return True
        return run_cmd(["xdotool", "mousemove", str(target_x), str(target_y)]).returncode == 0

    _, cur_x, cur_y = _get_display_and_mouse()
    if cur_x is None or cur_y is None:
        if _XTEST.move_abs(target_x, target_y):
            return True
        return run_cmd(["xdotool", "mousemove", str(target_x), str(target_y)]).returncode == 0

    dx = target_x - cur_x
    dy = target_y - cur_y
    dist = (dx * dx + dy * dy) ** 0.5
    if dist < 12.0:
        if _XTEST.move_abs(target_x, target_y):
            time.sleep(0.015)
            return True
        res = run_cmd(["xdotool", "mousemove", str(target_x), str(target_y)])
        time.sleep(0.02)
        return res.returncode == 0

    steps = max(8, min(22, int(dist / 35.0) + 6)) if _XTEST.available else max(6, min(16, int(dist / 50.0) + 5))
    step_delay = max(0.004, min(0.02, (duration_ms / 1000.0) / steps))
    for i in range(1, steps + 1):
        t = i / steps
        eased = 1.0 - (1.0 - t) ** 3
        px = int(round(cur_x + dx * eased))
        py = int(round(cur_y + dy * eased))
        if _XTEST.available:
            if not _XTEST.move_abs(px, py):
                return False
        else:
            if run_cmd(["xdotool", "mousemove", str(px), str(py)]).returncode != 0:
                return False
        if i < steps:
            time.sleep(step_delay)
    return True


def handle_screenshot(params: dict[str, Any]) -> dict[str, Any]:
    """Capture the virtual desktop (supports roi, max_width, and png/jpeg/webp format)."""
    roi = params.get("roi")
    max_width = params.get("max_width")
    fmt = str(params.get("format", "png"))
    quality = int(params.get("quality", 90))

    if roi is None and max_width is None and fmt.lower() == "png":
        raw, geom, mx, my = _capture_png_bytes()
        return {
            "ok": True,
            "format": "png",
            "mime": "image/png",
            "bytes": len(raw),
            "geometry": geom,
            "mouse": {"x": mx, "y": my},
            "image_b64": base64.b64encode(raw).decode("ascii"),
        }

    img, geom, mx, my = _capture_pil_image()
    raw, out_fmt, mime, clamped = _encode_image_payload(
        img,
        roi=roi,
        max_width=int(max_width) if max_width else None,
        fmt=fmt,
        quality=quality,
    )
    out: dict[str, Any] = {
        "ok": True,
        "format": out_fmt,
        "mime": mime,
        "bytes": len(raw),
        "geometry": geom,
        "mouse": {"x": mx, "y": my},
        "image_b64": base64.b64encode(raw).decode("ascii"),
    }
    if clamped:
        out["roi"] = list(clamped)
    return out


def handle_move(params: dict[str, Any]) -> dict[str, Any]:
    """Move cursor to exact (x, y) pixel coordinates (smooth ease-out by default)."""
    if "x" not in params or "y" not in params:
        return {"ok": False, "error": "Missing required parameters 'x' and 'y'"}
    try:
        x = int(params["x"])
        y = int(params["y"])
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": f"Invalid coordinates: {exc}"}
    smooth = bool(params.get("smooth", True))
    duration_ms = max(20, min(int(params.get("duration_ms", 100)), 1500))
    ok = _glide_mouse(x, y, smooth=smooth, duration_ms=duration_ms)
    return {"ok": ok, "x": x, "y": y, "smooth": smooth}


def handle_click(params: dict[str, Any]) -> dict[str, Any]:
    """Move cursor to (x, y) smoothly and click button N times."""
    x = params.get("x")
    y = params.get("y")
    button_name = str(params.get("button", "left")).lower()
    button_num = BUTTON_MAP.get(button_name)
    if button_num is None:
        return {"ok": False, "error": f"Invalid button: {button_name}"}
    clicks = max(1, min(int(params.get("clicks", 1)), 4))
    smooth = bool(params.get("smooth", True))

    if x is not None and y is not None:
        if not _glide_mouse(int(x), int(y), smooth=smooth, duration_ms=95):
            return {"ok": False, "error": "Failed to move cursor"}
        time.sleep(0.02)

    if _XTEST.available:
        for i in range(clicks):
            if not _XTEST.button_event(button_num, True):
                return {"ok": False, "error": "XTest button press failed"}
            time.sleep(0.025)
            _XTEST.button_event(button_num, False)
            if i + 1 < clicks:
                time.sleep(0.05)
        return {"ok": True, "x": x, "y": y, "button": button_name, "clicks": clicks}

    res = run_cmd(["xdotool", "click", "--repeat", str(clicks), "--delay", "70", str(button_num)])
    return {"ok": res.returncode == 0, "x": x, "y": y, "button": button_name, "clicks": clicks}


def handle_drag(params: dict[str, Any]) -> dict[str, Any]:
    """Press, smoothly drag across intermediate points, and release mouse button."""
    for req_k in ("x1", "y1", "x2", "y2"):
        if req_k not in params:
            return {"ok": False, "error": f"Missing required drag parameter '{req_k}'"}
    try:
        x1, y1 = int(params["x1"]), int(params["y1"])
        x2, y2 = int(params["x2"]), int(params["y2"])
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": f"Invalid drag coordinates: {exc}"}
    button_num = BUTTON_MAP.get(str(params.get("button", "left")).lower(), 1)
    smooth = bool(params.get("smooth", True))
    duration_ms = max(60, min(int(params.get("duration_ms", 240)), 2500))

    if not _glide_mouse(x1, y1, smooth=smooth, duration_ms=80):
        return {"ok": False, "error": "Failed to reach drag origin"}
    time.sleep(0.03)
    if _XTEST.available:
        _XTEST.button_event(button_num, True)
        time.sleep(0.03)
        try:
            ok = _glide_mouse(x2, y2, smooth=True, duration_ms=duration_ms)
            time.sleep(0.03)
        finally:
            _XTEST.button_event(button_num, False)
        return {"ok": ok, "from": [x1, y1], "to": [x2, y2]}

    run_cmd(["xdotool", "mousedown", str(button_num)])
    time.sleep(0.05)
    try:
        _glide_mouse(x2, y2, smooth=True, duration_ms=duration_ms)
        time.sleep(0.05)
    finally:
        res = run_cmd(["xdotool", "mouseup", str(button_num)])
    return {"ok": res.returncode == 0, "from": [x1, y1], "to": [x2, y2]}


def handle_scroll(params: dict[str, Any]) -> dict[str, Any]:
    """Scroll wheel up/down/left/right at optional (x, y)."""
    x = params.get("x")
    y = params.get("y")
    if x is not None and y is not None:
        _glide_mouse(int(x), int(y), smooth=True, duration_ms=70)
        time.sleep(0.02)
    direction = str(params.get("direction", "down")).lower()
    btn = SCROLL_DIR_MAP.get(direction)
    if btn is None:
        return {"ok": False, "error": f"Invalid scroll direction: {direction}"}
    clicks = max(1, min(int(params.get("clicks", 3)), 30))

    if _XTEST.available:
        for i in range(clicks):
            _XTEST.button_event(btn, True)
            _XTEST.button_event(btn, False)
            if i + 1 < clicks:
                time.sleep(0.02)
        return {"ok": True, "direction": direction, "clicks": clicks}

    res = run_cmd(["xdotool", "click", "--repeat", str(clicks), "--delay", "35", str(btn)])
    return {"ok": res.returncode == 0, "direction": direction, "clicks": clicks}


def _set_clipboard(text: str) -> bool:
    """Write UTF-8 text into the X11 clipboard and reap xclip cleanly."""
    proc = subprocess.Popen(
        ["xclip", "-selection", "clipboard", "-in"],
        stdin=subprocess.PIPE,
        env=BASE_ENV,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert proc.stdin is not None
    proc.stdin.write(text.encode("utf-8"))
    proc.stdin.close()
    try:
        proc.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        pass
    return True


def _press_combo(combo: str) -> tuple[bool, str]:
    """Send a single key or modifier+key combo using libXtst when resolvable, else xdotool."""
    codes = _XTEST.resolve_combo_keycodes(combo)
    if codes:
        for kc in codes:
            _XTEST.key_event(kc, True)
        time.sleep(0.02)
        for kc in reversed(codes):
            _XTEST.key_event(kc, False)
        return True, ""
    res = run_cmd(["xdotool", "key", "--clearmodifiers", combo])
    return res.returncode == 0, res.stderr.decode("utf-8", "replace")


def handle_type(params: dict[str, Any]) -> dict[str, Any]:
    """Type UTF-8 text reliably using xdotool for short ASCII or xclip+Ctrl+V for Unicode."""
    text = str(params.get("text", ""))
    enter = bool(params.get("enter", False))
    use_clipboard = any(ord(ch) > 127 for ch in text) or "\n" in text

    if use_clipboard:
        _set_clipboard(text)
        time.sleep(0.06)
        ok, _ = _press_combo("ctrl+v")
        mode = "clipboard"
    else:
        res = run_cmd(["xdotool", "type", "--clearmodifiers", "--delay", "10", "--", text], timeout=30.0)
        ok = res.returncode == 0
        mode = "xdotool"

    if enter and ok:
        time.sleep(0.04)
        _press_combo("Return")

    return {"ok": ok, "mode": mode, "chars": len(text), "enter": enter}


def handle_key(params: dict[str, Any]) -> dict[str, Any]:
    """Press a key or hotkey combo (e.g. Return, ctrl+l, alt+F4)."""
    combo = str(params.get("combo", "")).strip()
    if not combo:
        return {"ok": False, "error": "Empty key combo"}
    ok, err = _press_combo(combo)
    return {"ok": ok, "combo": combo, "stderr": err}


def handle_key_hold(params: dict[str, Any]) -> dict[str, Any]:
    """Hold a key down for duration_ms milliseconds and guarantee release cleanly."""
    combo = str(params.get("key") or params.get("combo") or "").strip()
    if not combo:
        return {"ok": False, "error": "Empty key name"}
    duration_ms = max(20, min(int(params.get("duration_ms", 400)), 10000))

    codes = _XTEST.resolve_combo_keycodes(combo)
    if codes:
        for kc in codes:
            _XTEST.key_event(kc, True)
        try:
            time.sleep(duration_ms / 1000.0)
        finally:
            for kc in reversed(codes):
                _XTEST.key_event(kc, False)
        return {"ok": True, "key": combo, "duration_ms": duration_ms}

    res_down = run_cmd(["xdotool", "keydown", "--clearmodifiers", combo])
    if res_down.returncode != 0:
        return {"ok": False, "error": res_down.stderr.decode("utf-8", "replace") or "keydown failed"}
    try:
        time.sleep(duration_ms / 1000.0)
    finally:
        res_up = run_cmd(["xdotool", "keyup", combo])
    return {"ok": res_up.returncode == 0, "key": combo, "duration_ms": duration_ms}


def handle_clipboard_get(_params: dict[str, Any]) -> dict[str, Any]:
    """Read current UTF-8 text from the X11 clipboard (falling back to primary selection)."""
    res = run_cmd(["xclip", "-o", "-selection", "clipboard"], timeout=4.0)
    sel = "clipboard"
    if res.returncode != 0 or not res.stdout:
        res2 = run_cmd(["xclip", "-o", "-selection", "primary"], timeout=4.0)
        if res2.returncode == 0 and res2.stdout:
            res = res2
            sel = "primary"
    txt = res.stdout.decode("utf-8", "replace") if res.stdout else ""
    return {"ok": True, "selection": sel, "text": txt, "chars": len(txt)}


def handle_clipboard_set(params: dict[str, Any]) -> dict[str, Any]:
    """Set UTF-8 text into the X11 clipboard cleanly."""
    text = str(params.get("text", ""))
    _set_clipboard(text)
    return {"ok": True, "chars": len(text)}


def handle_windows(_params: dict[str, Any]) -> dict[str, Any]:
    """List open GUI windows with geometry plus active window title."""
    res = run_cmd(["wmctrl", "-l", "-G"])
    lines = [line for line in res.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
    active_title = ""
    act = run_cmd(["xdotool", "getactivewindow", "getwindowname"], timeout=3.0)
    if act.returncode == 0:
        active_title = act.stdout.decode("utf-8", "replace").strip()
    return {"ok": res.returncode == 0, "active_window": active_title, "windows": lines}


def handle_open_app(params: dict[str, Any]) -> dict[str, Any]:
    """Launch a graphical application detached on DISPLAY=:1 while capturing logs."""
    cmd = str(params.get("command", "")).strip()
    if not cmd:
        return {"ok": False, "error": "Missing or empty 'command'"}
    with open("/var/log/whale/apps.log", "ab") as log_f:
        log_f.write(f"\n[open_app] {cmd}\n".encode("utf-8", "replace"))
        log_f.flush()
        proc = subprocess.Popen(
            ["/bin/bash", "-lc", f"nohup {cmd} >>/var/log/whale/apps.log 2>&1 &"],
            env=BASE_ENV,
            stdout=log_f,
            stderr=log_f,
            start_new_session=True,
        )
        proc.wait(timeout=5.0)
    time.sleep(0.45)
    return {"ok": True, "launched": cmd}


def _collect_atspi_elements(screen_w: int, screen_h: int, max_nodes: int = 600) -> list[dict[str, Any]]:
    """Walk accessible UI tree via AT-SPI2, recursing past non-visible layout wrappers."""
    _load_session_env()
    if pyatspi is None:
        return []
    elements: list[dict[str, Any]] = []
    seen_rects: set[tuple[int, int, str]] = set()
    visited = 0

    def walk(node: Any, depth: int = 0) -> None:
        nonlocal visited
        if depth > 22 or visited >= max_nodes or node is None:
            return
        visited += 1
        try:
            role_name = node.getRoleName()
            states = node.getState()
            showing = states.contains(pyatspi.STATE_VISIBLE) and states.contains(pyatspi.STATE_SHOWING)
        except Exception:
            return

        if showing and role_name in INTERACTIVE_ROLES:
            try:
                comp = node.queryComponent()
                ext = comp.getExtents(pyatspi.DESKTOP_COORDS)
                x, y, w, h = int(ext.x), int(ext.y), int(ext.width), int(ext.height)
                if w > 4 and h > 4 and 0 <= x < screen_w and 0 <= y < screen_h:
                    label = (node.name or "").strip()
                    if not label:
                        try:
                            ti = node.queryText()
                            label = ti.getText(0, min(80, ti.characterCount)).strip()
                        except Exception:
                            label = ""
                    if not label:
                        label = (node.description or "").strip()
                    if label:
                        cx = max(0, min(screen_w - 1, x + w // 2))
                        cy = max(0, min(screen_h - 1, y + h // 2))
                        dedup_key = (round(cx / 10), round(cy / 10), label.lower()[:40])
                        if dedup_key not in seen_rects:
                            seen_rects.add(dedup_key)
                            elements.append(
                                {
                                    "source": "atspi",
                                    "role": role_name,
                                    "text": label[:120],
                                    "bbox": [x, y, w, h],
                                    "center": [cx, cy],
                                }
                            )
            except Exception:
                pass

        try:
            child_count = min(80, int(node.childCount))
        except Exception:
            child_count = 0
        for idx in range(child_count):
            if visited >= max_nodes:
                break
            try:
                walk(node.getChildAtIndex(idx), depth + 1)
            except Exception:
                continue

    try:
        desktop = pyatspi.Registry.getDesktop(0)
        for app_idx in range(min(32, desktop.childCount)):
            try:
                walk(desktop.getChildAtIndex(app_idx), 0)
            except Exception:
                continue
    except Exception:
        pass
    return elements


def _is_thai_char(ch: str) -> bool:
    return "\u0E00" <= ch <= "\u0E7F"


def _join_ocr_tokens(words: list[tuple[int, int, int, int, str, float]]) -> str:
    """Join TSV words without inserting bogus spaces between adjacent Thai glyphs."""
    out = ""
    for _, _, _, _, token, _ in words:
        if not out:
            out = token
        elif _is_thai_char(out[-1]) and _is_thai_char(token[0]):
            out += token
        elif _is_thai_char(out[-1]) or _is_thai_char(token[0]):
            out += token if out[-1] in "\u0E31\u0E34\u0E35\u0E36\u0E37\u0E38\u0E39\u0E47\u0E48\u0E49\u0E4A\u0E4B\u0E4C" else (" " + token)
        else:
            out += " " + token
    return out.strip()


def _run_tesseract_tsv(img_obj: Image.Image, screen_w: int, screen_h: int) -> list[dict[str, Any]]:
    """Run Tesseract tha+eng TSV on an image variant and extract clickable line targets."""
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        img_obj.save(tmp_path, format="PNG")
        res = run_cmd(
            ["tesseract", tmp_path, "stdout", "-l", "tha+eng", "--psm", "11", "tsv"],
            timeout=12.0,
        )
        if res.returncode != 0:
            res = run_cmd(
                ["tesseract", tmp_path, "stdout", "-l", "eng", "--psm", "11", "tsv"],
                timeout=12.0,
            )
        if res.returncode != 0:
            return []
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    lines_map: dict[tuple[int, int, int], list[tuple[int, int, int, int, str, float]]] = {}
    tsv = res.stdout.decode("utf-8", "replace")
    for idx, row in enumerate(tsv.splitlines()):
        if idx == 0 or not row.strip():
            continue
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        try:
            blk, par, ln = int(cols[2]), int(cols[3]), int(cols[4])
            x, y, w, h = int(cols[6]), int(cols[7]), int(cols[8]), int(cols[9])
            conf = float(cols[10])
            word = cols[11].strip()
        except ValueError:
            continue
        if conf < 25.0 or not word or w < 3 or h < 6 or w > screen_w or h > screen_h // 2:
            continue
        lines_map.setdefault((blk, par, ln), []).append((x, y, w, h, word, conf))

    results: list[dict[str, Any]] = []
    for words in lines_map.values():
        words.sort(key=lambda item: item[0])
        min_x = min(w[0] for w in words)
        min_y = min(w[1] for w in words)
        max_x = max(w[0] + w[2] for w in words)
        max_y = max(w[1] + w[3] for w in words)
        bw, bh = max_x - min_x, max_y - min_y
        text = _join_ocr_tokens(words)
        if len(text) < 2 or bw < 6 or bh < 6:
            continue
        cx = max(0, min(screen_w - 1, min_x + bw // 2))
        cy = max(0, min(screen_h - 1, min_y + bh // 2))
        avg_conf = round(sum(w[5] for w in words) / len(words), 1)
        results.append(
            {
                "source": "ocr",
                "role": "text",
                "text": text[:120],
                "conf": avg_conf,
                "bbox": [min_x, min_y, bw, bh],
                "center": [cx, cy],
            }
        )
    return results


def _run_tesseract_text(img_obj: Image.Image) -> str:
    """Fast plain-text OCR on a small cropped ROI image."""
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        upscaled = img_obj.resize((max(32, img_obj.width * 2), max(16, img_obj.height * 2)), Image.Resampling.BICUBIC)
        upscaled.save(tmp_path, format="PNG")
        res = run_cmd(["tesseract", tmp_path, "stdout", "-l", "tha+eng", "--psm", "6"], timeout=4.0)
        if res.returncode != 0:
            res = run_cmd(["tesseract", tmp_path, "stdout", "-l", "eng", "--psm", "6"], timeout=4.0)
        return res.stdout.decode("utf-8", "replace").strip() if res.returncode == 0 else ""
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _collect_ocr_elements(raw_png: bytes, screen_w: int, screen_h: int) -> list[dict[str, Any]]:
    """Run light + dark-mode inverted Thai/English Tesseract OCR and merge results."""
    img = Image.open(io.BytesIO(raw_png)).convert("L")
    mean_luma = ImageStat.Stat(img).mean[0]

    passes: list[dict[str, Any]] = _run_tesseract_tsv(img, screen_w, screen_h)
    if mean_luma < 140.0 or len(passes) < 5:
        inv_img = ImageOps.invert(img)
        passes.extend(_run_tesseract_tsv(inv_img, screen_w, screen_h))

    deduped: list[dict[str, Any]] = []
    for cand in passes:
        cx, cy = cand["center"]
        c_txt = cand["text"].lower()
        replaced = False
        duplicate = False
        for i, existing in enumerate(deduped):
            ex, ey = existing["center"]
            if abs(cx - ex) <= 24 and abs(cy - ey) <= 18:
                e_txt = existing["text"].lower()
                if c_txt in e_txt or e_txt in c_txt:
                    if cand.get("conf", 0) > existing.get("conf", 0) and len(cand["text"]) >= len(existing["text"]):
                        deduped[i] = cand
                        replaced = True
                    duplicate = True
                    break
        if not duplicate and not replaced:
            deduped.append(cand)
    return deduped


def _merge_ui_elements(atspi_elems: list[dict[str, Any]], ocr_elems: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Combine AT-SPI semantic nodes and OCR targets without duplicate overlap."""
    merged: list[dict[str, Any]] = list(atspi_elems)
    for ocr_el in ocr_elems:
        ox, oy = ocr_el["center"]
        o_txt = ocr_el["text"].lower()
        duplicate = False
        for existing in merged:
            ex, ey = existing["center"]
            if abs(ox - ex) <= 22 and abs(oy - ey) <= 16:
                e_txt = existing["text"].lower()
                if o_txt in e_txt or e_txt in o_txt:
                    duplicate = True
                    break
        if not duplicate:
            merged.append(ocr_el)
        if len(merged) >= limit:
            break

    return [{"id": idx, **elem} for idx, elem in enumerate(merged[:limit], start=1)]


def _annotate_png(raw_png: bytes, elements: list[dict[str, Any]]) -> bytes:
    """Draw crisp Set-of-Mark numbered badges over detected interactive/text boxes."""
    img = Image.open(io.BytesIO(raw_png)).convert("RGB")
    draw = ImageDraw.Draw(img)
    for elem in elements:
        idx = elem["id"]
        x, y, w, h = elem["bbox"]
        color = (56, 189, 248) if elem["source"] == "atspi" else (250, 204, 21)
        draw.rectangle([x, y, x + w, y + h], outline=color, width=2)
        tag = f"#{idx}"
        tx = max(0, x)
        ty = max(0, y - 14) if y >= 14 else y + 1
        tw = len(tag) * 7 + 6
        draw.rectangle([tx, ty, tx + tw, ty + 13], fill=(15, 23, 42), outline=color, width=1)
        draw.text((tx + 3, ty + 1), tag, fill=(255, 255, 255))
    out = io.BytesIO()
    img.save(out, format="PNG", compress_level=3)
    return out.getvalue()


def handle_inspect_ui(params: dict[str, Any]) -> dict[str, Any]:
    """Extract clickable AT-SPI UI tree + Thai/English OCR text targets with optional SoM overlay."""
    include_ocr = bool(params.get("include_ocr", True))
    annotate_image = bool(params.get("annotate_image", True))
    max_elements = max(10, min(int(params.get("max_elements", 70)), 150))

    raw_png, geom, mx, my = _capture_png_bytes()
    parts = geom.split("x")
    sw = int(parts[0]) if len(parts) == 2 else 1280
    sh = int(parts[1]) if len(parts) == 2 else 720

    atspi_elems = _collect_atspi_elements(sw, sh)
    ocr_elems = _collect_ocr_elements(raw_png, sw, sh) if include_ocr else []
    elements = _merge_ui_elements(atspi_elems, ocr_elems, max_elements)
    win_info = handle_windows({})

    out_png = _annotate_png(raw_png, elements) if annotate_image and elements else raw_png
    return {
        "ok": True,
        "geometry": geom,
        "mouse": {"x": mx, "y": my},
        "active_window": win_info.get("active_window", ""),
        "windows": win_info.get("windows", []),
        "atspi_count": len(atspi_elems),
        "ocr_count": len(ocr_elems),
        "elements": elements,
        "bytes": len(out_png),
        "image_b64": base64.b64encode(out_png).decode("ascii"),
    }


def _find_matching_element(elements: list[dict[str, Any]], query: str, match_index: int) -> Optional[dict[str, Any]]:
    """Rank text matches cleanly: exact -> prefix -> substring."""
    q = " ".join(query.strip().lower().split())
    if not q:
        return None
    exact: list[dict[str, Any]] = []
    prefix: list[dict[str, Any]] = []
    substr: list[dict[str, Any]] = []
    for el in elements:
        t = " ".join(str(el.get("text", "")).lower().split())
        if t == q:
            exact.append(el)
        elif t.startswith(q):
            prefix.append(el)
        elif q in t:
            substr.append(el)
    ranked = exact + prefix + substr
    if not ranked:
        return None
    idx = max(0, min(match_index, len(ranked) - 1))
    return ranked[idx]


def handle_click_text(params: dict[str, Any]) -> dict[str, Any]:
    """Find a visible button/label via AT-SPI or Thai/English OCR and click its center."""
    query = str(params.get("query", "")).strip()
    if not query:
        return {"ok": False, "error": "Empty query string"}
    button = str(params.get("button", "left")).lower()
    clicks = int(params.get("clicks", 1))
    match_index = int(params.get("match_index", 0))
    smooth = bool(params.get("smooth", True))

    raw_png, geom, _, _ = _capture_png_bytes()
    parts = geom.split("x")
    sw = int(parts[0]) if len(parts) == 2 else 1280
    sh = int(parts[1]) if len(parts) == 2 else 720

    atspi_elems = _collect_atspi_elements(sw, sh)
    target = _find_matching_element(atspi_elems, query, match_index)
    if target is None:
        ocr_elems = _collect_ocr_elements(raw_png, sw, sh)
        elements = _merge_ui_elements(atspi_elems, ocr_elems, 120)
        target = _find_matching_element(elements, query, match_index)
    else:
        elements = _merge_ui_elements(atspi_elems, [], 120)

    if target is None:
        sample = [el["text"] for el in elements[:12]]
        return {"ok": False, "error": f"No visible UI text matching '{query}'", "visible_sample": sample}

    cx, cy = target["center"]
    click_res = handle_click({"x": cx, "y": cy, "button": button, "clicks": clicks, "smooth": smooth})
    return {**click_res, "matched": target}


def _diff_images(img_a: Image.Image, img_b: Image.Image) -> tuple[bool, float, Optional[list[int]]]:
    """Compute whether two RGB images changed, changed %, and full-res diff bounding box."""
    w, h = img_b.size
    thumb_w, thumb_h = 320, 180
    ta = img_a.convert("RGB").resize((thumb_w, thumb_h))
    tb = img_b.convert("RGB").resize((thumb_w, thumb_h))
    diff = ImageChops.difference(ta, tb)
    gray = diff.convert("L")
    # Threshold out tiny sub-pixel compression noise before computing bbox
    mask = gray.point(lambda p: 255 if p >= 12 else 0)
    bbox = mask.getbbox()
    if bbox is None:
        return False, 0.0, None
    hist = gray.histogram()
    changed_px = sum(hist[12:])
    total_px = thumb_w * thumb_h
    pct = round((changed_px * 100.0) / total_px, 2)
    full_bbox = [
        int(bbox[0] * w / thumb_w),
        int(bbox[1] * h / thumb_h),
        max(1, int((bbox[2] - bbox[0]) * w / thumb_w)),
        max(1, int((bbox[3] - bbox[1]) * h / thumb_h)),
    ]
    return changed_px > 4, pct, full_bbox


def _diff_summary(before_png: bytes, after_png: bytes) -> tuple[bool, float]:
    """Return whether visible pixels changed and changed area percentage (fast thumbnails)."""
    try:
        img_a = Image.open(io.BytesIO(before_png))
        img_b = Image.open(io.BytesIO(after_png))
        changed, pct, _ = _diff_images(img_a, img_b)
        return changed, pct
    except Exception:
        return True, 100.0


def _build_filmstrip(
    frames: list[tuple[float, Image.Image]],
    *,
    roi: Any = None,
    fmt: str = "jpeg",
    quality: int = 90,
) -> tuple[bytes, str, list[dict[str, Any]]]:
    """Render 2..12 timestamped frames into a labeled contact-sheet with motion bounding boxes."""
    if not frames:
        raise ValueError("No frames available to render filmstrip")
    first_w, first_h = frames[0][1].size
    clamped = _clamp_roi(roi, first_w, first_h)
    cropped_frames: list[tuple[float, Image.Image]] = [
        (ts, im.crop((clamped[0], clamped[1], clamped[0] + clamped[2], clamped[1] + clamped[3])) if clamped else im)
        for ts, im in frames
    ]

    n = len(cropped_frames)
    cols = 1 if n == 1 else 2 if n <= 4 else 3
    rows = (n + cols - 1) // cols
    src_w, src_h = cropped_frames[0][1].size
    tile_w = min(src_w, 480 if cols == 2 else 380)
    tile_h = max(80, int(round((src_h * tile_w) / max(1, src_w))))
    pad = 8
    header_h = 22
    sheet_w = cols * tile_w + (cols + 1) * pad
    sheet_h = rows * (tile_h + header_h) + (rows + 1) * pad

    sheet = Image.new("RGB", (sheet_w, sheet_h), (11, 16, 24))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()
    t0 = cropped_frames[0][0]
    timeline: list[dict[str, Any]] = []
    prev_im: Optional[Image.Image] = None

    for idx, (ts, im) in enumerate(cropped_frames):
        r, c = divmod(idx, cols)
        ox = pad + c * (tile_w + pad)
        oy = pad + r * (tile_h + header_h + pad)
        tile = im.resize((tile_w, tile_h), Image.Resampling.BILINEAR)
        sheet.paste(tile, (ox, oy + header_h))

        changed_pct = 0.0
        bbox_info: Optional[list[int]] = None
        if prev_im is not None:
            changed, changed_pct, bbox = _diff_images(prev_im, im)
            if changed and bbox is not None:
                bbox_info = bbox
                sx = tile_w / max(1, im.width)
                sy = tile_h / max(1, im.height)
                bx = ox + int(bbox[0] * sx)
                by = oy + header_h + int(bbox[1] * sy)
                bw = max(4, int(bbox[2] * sx))
                bh = max(4, int(bbox[3] * sy))
                draw.rectangle([bx, by, bx + bw, by + bh], outline=(249, 115, 22), width=2)
        prev_im = im

        rel_ms = int(round((ts - t0) * 1000.0))
        label = f"#{idx + 1} t+{rel_ms}ms" + (f" d={changed_pct:.1f}%" if idx > 0 else " start")
        draw.rectangle([ox, oy, ox + tile_w, oy + header_h - 1], fill=(22, 30, 46))
        draw.text((ox + 6, oy + 4), label, fill=(125, 211, 252), font=font)
        draw.rectangle([ox, oy + header_h, ox + tile_w - 1, oy + header_h + tile_h - 1], outline=(51, 65, 85), width=1)
        timeline.append({"index": idx + 1, "t_ms": rel_ms, "changed_pct": changed_pct, "changed_bbox": bbox_info})

    buf = io.BytesIO()
    if fmt.lower() in ("jpg", "jpeg"):
        sheet.save(buf, format="JPEG", quality=max(60, min(96, quality)), subsampling=0)
        return buf.getvalue(), "image/jpeg", timeline
    sheet.save(buf, format="PNG", compress_level=1)
    return buf.getvalue(), "image/png", timeline


def _sample_ring_frames(window_sec: float, max_frames: int) -> list[tuple[float, Image.Image]]:
    """Sample evenly spaced decoded frames from the stream proxy RAM ring buffer."""
    if _RING_PROVIDER is None:
        return []
    entries = _RING_PROVIDER(window_sec, max_frames)
    out: list[tuple[float, Image.Image]] = []
    for _seq, ts, _w, _h, jpg_bytes in entries:
        try:
            out.append((ts, Image.open(io.BytesIO(jpg_bytes)).convert("RGB")))
        except Exception:
            continue
    return out


def handle_clip(params: dict[str, Any]) -> dict[str, Any]:
    """Return a temporal Filmstrip contact sheet or multi-frame Burst from RAM ring buffer."""
    window_sec = max(0.2, min(float(params.get("window_sec", 2.0)), 6.0))
    max_frames = max(2, min(int(params.get("max_frames", 6)), 12))
    mode = str(params.get("mode", "filmstrip")).strip().lower()
    record_sec = max(0.0, min(float(params.get("record_sec", 0.0)), 5.0))
    roi = params.get("roi")
    fmt = str(params.get("format", "jpeg"))
    quality = int(params.get("quality", 90))

    frames: list[tuple[float, Image.Image]] = []
    if record_sec > 0.0:
        interval = max(0.03, record_sec / max_frames)
        for _ in range(max_frames):
            im, _, _, _ = _capture_pil_image()
            frames.append((time.monotonic(), im))
            time.sleep(interval)
    else:
        frames = _sample_ring_frames(window_sec, max_frames)
        if len(frames) < 2:
            im, _, _, _ = _capture_pil_image()
            frames = [(time.monotonic(), im)]

    geom, mx, my = _get_display_and_mouse()
    if mode == "burst":
        encoded_frames: list[dict[str, Any]] = []
        t0 = frames[0][0]
        for idx, (ts, im) in enumerate(frames):
            raw, _, mime, _ = _encode_image_payload(im, roi=roi, max_width=960, fmt=fmt, quality=quality)
            encoded_frames.append(
                {
                    "index": idx + 1,
                    "t_ms": int(round((ts - t0) * 1000.0)),
                    "mime": mime,
                    "bytes": len(raw),
                    "image_b64": base64.b64encode(raw).decode("ascii"),
                }
            )
        return {
            "ok": True,
            "mode": "burst",
            "frame_count": len(encoded_frames),
            "geometry": geom,
            "mouse": {"x": mx, "y": my},
            "frames": encoded_frames,
        }

    sheet_bytes, mime, timeline = _build_filmstrip(frames, roi=roi, fmt=fmt, quality=quality)
    return {
        "ok": True,
        "mode": "filmstrip",
        "frame_count": len(frames),
        "geometry": geom,
        "mouse": {"x": mx, "y": my},
        "mime": mime,
        "bytes": len(sheet_bytes),
        "timeline": timeline,
        "image_b64": base64.b64encode(sheet_bytes).decode("ascii"),
    }


def _check_trigger(
    cur_img: Image.Image,
    baseline_img: Image.Image,
    *,
    condition: str,
    clamped_roi: Optional[tuple[int, int, int, int]],
    threshold_pct: float,
    target_text: str,
    target_rgb: Optional[list[int]],
    rgb_tol: int,
    last_ocr_ts: list[float],
) -> tuple[bool, dict[str, Any]]:
    """Evaluate a 60Hz reflex trigger condition on full screen or cropped ROI."""
    crop_cur = cur_img.crop((clamped_roi[0], clamped_roi[1], clamped_roi[0] + clamped_roi[2], clamped_roi[1] + clamped_roi[3])) if clamped_roi else cur_img
    crop_base = baseline_img.crop((clamped_roi[0], clamped_roi[1], clamped_roi[0] + clamped_roi[2], clamped_roi[1] + clamped_roi[3])) if clamped_roi else baseline_img

    if condition == "roi_change":
        diff = ImageChops.difference(crop_base, crop_cur).convert("L")
        hist = diff.histogram()
        changed_px = sum(hist[12:])
        total_px = max(1, crop_cur.width * crop_cur.height)
        pct = round((changed_px * 100.0) / total_px, 2)
        return pct >= threshold_pct, {"changed_pct": pct}

    if condition == "color" and target_rgb and len(target_rgb) == 3:
        mean_rgb = ImageStat.Stat(crop_cur).mean[:3]
        dist = max(abs(mean_rgb[0] - target_rgb[0]), abs(mean_rgb[1] - target_rgb[1]), abs(mean_rgb[2] - target_rgb[2]))
        return dist <= rgb_tol, {"mean_rgb": [round(v, 1) for v in mean_rgb], "max_delta": round(dist, 1)}

    if condition == "text" and target_text:
        now = time.monotonic()
        if now - last_ocr_ts[0] >= 0.16:
            last_ocr_ts[0] = now
            txt = _run_tesseract_text(crop_cur)
            if target_text.lower() in txt.lower():
                return True, {"matched_text": txt[:200]}
            return False, {"ocr_sample": txt[:120]}
    return False, {}


def handle_wait_for(params: dict[str, Any]) -> dict[str, Any]:
    """60Hz in-container reflex watcher returning immediately when ROI/text/color triggers."""
    condition = str(params.get("condition", "roi_change")).strip().lower()
    timeout_sec = max(0.2, min(float(params.get("timeout_sec", 5.0)), 20.0))
    threshold_pct = max(0.05, min(float(params.get("threshold_pct", 1.5)), 100.0))
    target_text = str(params.get("text", "")).strip()
    target_rgb = params.get("target_rgb")
    rgb_tol = max(1, min(int(params.get("tolerance", 24)), 255))
    return_mode = str(params.get("return_mode", "filmstrip")).strip().lower()
    roi = params.get("roi")

    baseline_img, geom, mx, my = _capture_pil_image()
    clamped_roi = _clamp_roi(roi, baseline_img.width, baseline_img.height)
    start_ts = time.monotonic()
    deadline = start_ts + timeout_sec
    last_ocr_ts = [0.0]
    samples: list[tuple[float, Image.Image]] = [(start_ts, baseline_img)]
    triggered = False
    detail: dict[str, Any] = {}

    while time.monotonic() < deadline:
        time.sleep(0.016)
        cur_img, geom, mx, my = _capture_pil_image()
        now = time.monotonic()
        if len(samples) < 12 and (now - samples[-1][0]) >= max(0.06, timeout_sec / 8.0):
            samples.append((now, cur_img))
        matched, info = _check_trigger(
            cur_img,
            baseline_img,
            condition=condition,
            clamped_roi=clamped_roi,
            threshold_pct=threshold_pct,
            target_text=target_text,
            target_rgb=target_rgb,
            rgb_tol=rgb_tol,
            last_ocr_ts=last_ocr_ts,
        )
        detail = info
        if matched:
            triggered = True
            samples.append((now, cur_img))
            break
    else:
        cur_img, geom, mx, my = _capture_pil_image()
        samples.append((time.monotonic(), cur_img))

    elapsed_ms = int(round((time.monotonic() - start_ts) * 1000.0))
    res: dict[str, Any] = {
        "ok": True,
        "triggered": triggered,
        "condition": condition,
        "elapsed_ms": elapsed_ms,
        "geometry": geom,
        "mouse": {"x": mx, "y": my},
        **detail,
    }
    if return_mode == "filmstrip" and len(samples) >= 2:
        sheet_bytes, mime, timeline = _build_filmstrip(samples[-6:], roi=roi, fmt="jpeg", quality=90)
        res["mime"] = mime
        res["bytes"] = len(sheet_bytes)
        res["timeline"] = timeline
        res["image_b64"] = base64.b64encode(sheet_bytes).decode("ascii")
    elif return_mode != "none":
        raw, _, mime, _ = _encode_image_payload(samples[-1][1], roi=roi, fmt="png")
        res["mime"] = mime
        res["bytes"] = len(raw)
        res["image_b64"] = base64.b64encode(raw).decode("ascii")
    return res


def handle_hold_until(params: dict[str, Any]) -> dict[str, Any]:
    """Hold a key while monitoring screen at 60Hz, releasing immediately when trigger fires."""
    combo = str(params.get("key") or params.get("combo") or "").strip()
    if not combo:
        return {"ok": False, "error": "Empty key name"}
    condition = str(params.get("condition", "roi_change")).strip().lower()
    max_ms = max(80, min(int(params.get("max_duration_ms", 4000)), 15000))
    threshold_pct = max(0.05, min(float(params.get("threshold_pct", 2.0)), 100.0))
    target_text = str(params.get("text", "")).strip()
    target_rgb = params.get("target_rgb")
    rgb_tol = max(1, min(int(params.get("tolerance", 24)), 255))
    return_mode = str(params.get("return_mode", "filmstrip")).strip().lower()
    roi = params.get("roi")

    baseline_img, geom, mx, my = _capture_pil_image()
    clamped_roi = _clamp_roi(roi, baseline_img.width, baseline_img.height)
    codes = _XTEST.resolve_combo_keycodes(combo)
    if codes:
        for kc in codes:
            _XTEST.key_event(kc, True)
    else:
        res_down = run_cmd(["xdotool", "keydown", "--clearmodifiers", combo])
        if res_down.returncode != 0:
            return {"ok": False, "error": res_down.stderr.decode("utf-8", "replace") or "keydown failed"}

    start_ts = time.monotonic()
    deadline = start_ts + (max_ms / 1000.0)
    last_ocr_ts = [0.0]
    samples: list[tuple[float, Image.Image]] = [(start_ts, baseline_img)]
    triggered = False
    detail: dict[str, Any] = {}
    prev_img = baseline_img
    stable_since = start_ts

    try:
        while time.monotonic() < deadline:
            time.sleep(0.016)
            cur_img, geom, mx, my = _capture_pil_image()
            now = time.monotonic()
            if len(samples) < 12 and (now - samples[-1][0]) >= max(0.06, (max_ms / 1000.0) / 8.0):
                samples.append((now, cur_img))
            if condition == "stable":
                changed, pct, _ = _diff_images(prev_img, cur_img)
                prev_img = cur_img
                if changed:
                    stable_since = now
                if (now - stable_since) >= 0.25:
                    triggered = True
                    detail = {"settled_ms": int((now - stable_since) * 1000)}
                    samples.append((now, cur_img))
                    break
            else:
                matched, info = _check_trigger(
                    cur_img,
                    baseline_img,
                    condition=condition,
                    clamped_roi=clamped_roi,
                    threshold_pct=threshold_pct,
                    target_text=target_text,
                    target_rgb=target_rgb,
                    rgb_tol=rgb_tol,
                    last_ocr_ts=last_ocr_ts,
                )
                detail = info
                if matched:
                    triggered = True
                    samples.append((now, cur_img))
                    break
        else:
            cur_img, geom, mx, my = _capture_pil_image()
            samples.append((time.monotonic(), cur_img))
    finally:
        if codes:
            for kc in reversed(codes):
                _XTEST.key_event(kc, False)
        else:
            run_cmd(["xdotool", "keyup", combo])

    held_ms = int(round((time.monotonic() - start_ts) * 1000.0))
    res: dict[str, Any] = {
        "ok": True,
        "key": combo,
        "triggered": triggered,
        "held_ms": held_ms,
        "geometry": geom,
        "mouse": {"x": mx, "y": my},
        **detail,
    }
    if return_mode == "filmstrip" and len(samples) >= 2:
        sheet_bytes, mime, timeline = _build_filmstrip(samples[-6:], roi=roi, fmt="jpeg", quality=90)
        res["mime"] = mime
        res["bytes"] = len(sheet_bytes)
        res["timeline"] = timeline
        res["image_b64"] = base64.b64encode(sheet_bytes).decode("ascii")
    elif return_mode != "none":
        raw, _, mime, _ = _encode_image_payload(samples[-1][1], roi=roi, fmt="png")
        res["mime"] = mime
        res["bytes"] = len(raw)
        res["image_b64"] = base64.b64encode(raw).decode("ascii")
    return res


def handle_read_rois(params: dict[str, Any]) -> dict[str, Any]:
    """Run fast OCR on small pinned HUD ROI boxes and return structured JSON strings."""
    rois = params.get("rois")
    if not isinstance(rois, list) or not rois:
        return {"ok": False, "error": "rois must be a non-empty list of {name, roi:[x,y,w,h]}"}
    img, geom, _, _ = _capture_pil_image()
    results: dict[str, str] = {}
    for idx, entry in enumerate(rois[:16]):
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or f"roi_{idx}")
        clamped = _clamp_roi(entry.get("roi"), img.width, img.height)
        if not clamped:
            continue
        crop = img.crop((clamped[0], clamped[1], clamped[0] + clamped[2], clamped[1] + clamped[3]))
        results[name] = _run_tesseract_text(crop)
    return {"ok": True, "geometry": geom, "values": results}


def handle_record_clip(params: dict[str, Any]) -> dict[str, Any]:
    """Record a short H.264 .mp4 video clip directly from X11 frames into workspace/clips/."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return {"ok": False, "error": "ffmpeg is not installed inside container"}
    duration_sec = max(0.5, min(float(params.get("duration_sec", 3.0)), 10.0))
    fps = max(5, min(int(params.get("fps", 20)), 30))
    roi = params.get("roi")

    clips_dir = Path("/home/whale/workspace/clips")
    clips_dir.mkdir(parents=True, exist_ok=True)
    rel_name = str(params.get("filename") or f"clip_{int(time.time())}.mp4").strip()
    safe_name = os.path.basename(rel_name)
    if not safe_name.endswith(".mp4"):
        safe_name += ".mp4"
    out_file = clips_dir / safe_name

    first_img, geom, _, _ = _capture_pil_image()
    clamped = _clamp_roi(roi, first_img.width, first_img.height)
    frame_img = first_img.crop((clamped[0], clamped[1], clamped[0] + clamped[2], clamped[1] + clamped[3])) if clamped else first_img
    # libx264 yuv420p requires even width and height
    w = frame_img.width - (frame_img.width % 2)
    h = frame_img.height - (frame_img.height % 2)
    if w < 16 or h < 16:
        return {"ok": False, "error": "Clip dimensions too small for H.264 encoding"}

    proc = subprocess.Popen(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "rawvideo",
            "-vcodec",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{w}x{h}",
            "-r",
            str(fps),
            "-i",
            "-",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            str(out_file),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    total_frames = max(2, int(round(duration_sec * fps)))
    interval = 1.0 / fps
    frames_written = 0
    next_tick = time.monotonic()
    try:
        for _ in range(total_frames):
            im, _, _, _ = _capture_pil_image()
            if clamped:
                im = im.crop((clamped[0], clamped[1], clamped[0] + clamped[2], clamped[1] + clamped[3]))
            if im.size != (w, h):
                im = im.crop((0, 0, w, h)) if im.width >= w and im.height >= h else im.resize((w, h))
            proc.stdin.write(im.convert("RGB").tobytes())
            frames_written += 1
            next_tick += interval
            sleep_for = next_tick - time.monotonic()
            if sleep_for > 0:
                time.sleep(sleep_for)
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
    stderr_bytes = proc.stderr.read() if proc.stderr else b""
    rc = proc.wait(timeout=30.0)
    if rc != 0 or not out_file.exists():
        return {"ok": False, "error": f"ffmpeg failed (rc={rc}): {stderr_bytes.decode('utf-8', 'replace')[-600:]}"}

    return {
        "ok": True,
        "container_path": str(out_file),
        "workspace_rel": f"clips/{safe_name}",
        "geometry": f"{w}x{h}",
        "source_geometry": geom,
        "fps": fps,
        "frames": frames_written,
        "bytes": out_file.stat().st_size,
    }


_GPU_INFO_CACHE: Optional[dict[str, Any]] = None


def handle_gpu_info(_params: dict[str, Any]) -> dict[str, Any]:
    """Report actual OpenGL D3D12 and Vulkan Dozen availability inside container."""
    global _GPU_INFO_CACHE
    if _GPU_INFO_CACHE is not None:
        return dict(_GPU_INFO_CACHE)
    _load_session_env()
    dxg_present = os.path.exists("/dev/dxg")
    wsl_lib = os.path.exists("/usr/lib/wsl/lib/libd3d12.so")
    dzn_icd = os.path.exists("/usr/share/vulkan/icd.d/dzn_icd.x86_64.json")

    gl_renderer = ""
    gl_res = run_cmd(["glxinfo", "-B"], timeout=5.0)
    if gl_res.returncode == 0:
        for line in gl_res.stdout.decode("utf-8", "replace").splitlines():
            if "OpenGL renderer string:" in line:
                gl_renderer = line.split(":", 1)[1].strip()
                break

    vk_device = ""
    vk_driver = ""
    if shutil.which("vulkaninfo"):
        vk_res = run_cmd(["vulkaninfo", "--summary"], timeout=6.0)
        vk_out = vk_res.stdout.decode("utf-8", "replace") + "\n" + vk_res.stderr.decode("utf-8", "replace")
        for line in vk_out.splitlines():
            s = line.strip()
            if s.startswith("deviceName") and "=" in s and not vk_device:
                vk_device = s.split("=", 1)[1].strip()
            elif s.startswith("driverName") and "=" in s and not vk_driver:
                vk_driver = s.split("=", 1)[1].strip()

    res = {
        "ok": True,
        "backend": os.environ.get("WHALE_GPU_BACKEND", "llvmpipe"),
        "dxg_device": dxg_present,
        "wsl_d3d12_lib": wsl_lib,
        "vulkan_dzn_icd": dzn_icd,
        "gl_renderer": gl_renderer,
        "vk_device": vk_device,
        "vk_driver": vk_driver,
        "xtest_input": _XTEST.available,
    }
    _GPU_INFO_CACHE = dict(res)
    return res


def handle_wait_stable(params: dict[str, Any]) -> dict[str, Any]:
    """Wait until display pixels remain unchanged for stable_ms (or timeout_sec expires)."""
    timeout_sec = max(0.3, min(float(params.get("timeout_sec", 4.0)), 15.0))
    stable_ms = max(120, min(int(params.get("stable_ms", 300)), 3000))
    include_screenshot = bool(params.get("return_screenshot", True))

    deadline = time.monotonic() + timeout_sec
    prev_png, geom, mx, my = _capture_png_bytes()
    stable_since = time.monotonic()

    while time.monotonic() < deadline:
        time.sleep(0.08)
        cur_png, geom, mx, my = _capture_png_bytes()
        if cur_png != prev_png:
            changed, _ = _diff_summary(prev_png, cur_png)
            prev_png = cur_png
            if changed:
                stable_since = time.monotonic()
                continue
        if (time.monotonic() - stable_since) * 1000.0 >= stable_ms:
            break

    res: dict[str, Any] = {
        "ok": True,
        "geometry": geom,
        "mouse": {"x": mx, "y": my},
        "settled": (time.monotonic() - stable_since) * 1000.0 >= stable_ms,
    }
    if include_screenshot:
        res["bytes"] = len(prev_png)
        res["image_b64"] = base64.b64encode(prev_png).decode("ascii")
    return res


def handle_act(params: dict[str, Any]) -> dict[str, Any]:
    """Execute a human-style batch of GUI steps and report visual diff + screenshot or filmstrip."""
    steps = params.get("steps")
    if not isinstance(steps, list) or not steps:
        return {"ok": False, "error": "steps must be a non-empty list"}
    if len(steps) > 40:
        return {"ok": False, "error": "Maximum 40 steps per desktop_act batch"}

    wait_after_ms = max(0, min(int(params.get("wait_after_ms", 200)), 5000))
    return_screenshot = bool(params.get("return_screenshot", True))
    capture_mode = str(params.get("capture_mode", "single")).strip().lower()
    roi = params.get("roi")
    fmt = str(params.get("format", "png"))
    max_width = params.get("max_width")

    before_img, _, _, _ = _capture_pil_image()
    step_results: list[dict[str, Any]] = []
    film_frames: list[tuple[float, Image.Image]] = [(time.monotonic(), before_img)]

    op_handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        "move": handle_move,
        "click": handle_click,
        "click_text": handle_click_text,
        "drag": handle_drag,
        "scroll": handle_scroll,
        "type": handle_type,
        "key": handle_key,
        "key_hold": handle_key_hold,
        "open_app": handle_open_app,
        "clipboard_set": handle_clipboard_set,
    }

    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            return {"ok": False, "error": f"Step {idx} is not an object", "completed": step_results}
        op = str(step.get("op", "")).strip()
        if op == "wait":
            ms = max(10, min(int(step.get("ms", 200)), 10000))
            time.sleep(ms / 1000.0)
            step_results.append({"step": idx, "op": "wait", "ok": True, "ms": ms})
        elif op == "wait_stable":
            wres = handle_wait_stable({**step, "return_screenshot": False})
            step_results.append({"step": idx, "op": "wait_stable", "ok": wres.get("ok", True), "settled": wres.get("settled")})
        else:
            fn = op_handlers.get(op)
            if fn is None:
                return {"ok": False, "error": f"Unsupported op '{op}' at step {idx}", "completed": step_results}
            res = fn(step)
            step_results.append({"step": idx, "op": op, "ok": bool(res.get("ok")), "detail": {k: v for k, v in res.items() if k != "image_b64"}})
            if not res.get("ok"):
                return {"ok": False, "error": f"Step {idx} ({op}) failed: {res.get('error')}", "completed": step_results}

        if capture_mode in ("filmstrip", "burst") and len(film_frames) < 11:
            step_im, _, _, _ = _capture_pil_image()
            film_frames.append((time.monotonic(), step_im))

    if wait_after_ms > 0:
        time.sleep(wait_after_ms / 1000.0)

    after_img, geom, mx, my = _capture_pil_image()
    film_frames.append((time.monotonic(), after_img))
    changed, changed_pct, changed_bbox = _diff_images(before_img, after_img)
    win_info = handle_windows({})

    out: dict[str, Any] = {
        "ok": True,
        "steps_executed": len(step_results),
        "results": step_results,
        "screen_changed": changed,
        "changed_pct": changed_pct,
        "changed_bbox": changed_bbox,
        "geometry": geom,
        "mouse": {"x": mx, "y": my},
        "active_window": win_info.get("active_window", ""),
        "capture_mode": capture_mode,
    }
    if return_screenshot:
        if capture_mode == "filmstrip" and len(film_frames) >= 2:
            sheet_bytes, mime, timeline = _build_filmstrip(film_frames[-9:], roi=roi, fmt="jpeg", quality=90)
            out["mime"] = mime
            out["bytes"] = len(sheet_bytes)
            out["timeline"] = timeline
            out["image_b64"] = base64.b64encode(sheet_bytes).decode("ascii")
        elif capture_mode == "burst":
            burst_out: list[dict[str, Any]] = []
            t0 = film_frames[0][0]
            for f_idx, (ts, im) in enumerate(film_frames[-5:]):
                raw_b, _, mime_b, _ = _encode_image_payload(im, roi=roi, max_width=960, fmt=fmt)
                burst_out.append(
                    {
                        "index": f_idx + 1,
                        "t_ms": int(round((ts - t0) * 1000.0)),
                        "mime": mime_b,
                        "bytes": len(raw_b),
                        "image_b64": base64.b64encode(raw_b).decode("ascii"),
                    }
                )
            out["burst_frames"] = burst_out
        else:
            raw, _, mime, _ = _encode_image_payload(
                after_img,
                roi=roi,
                max_width=int(max_width) if max_width else None,
                fmt=fmt,
            )
            out["mime"] = mime
            out["bytes"] = len(raw)
            out["image_b64"] = base64.b64encode(raw).decode("ascii")
    return out


HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "screenshot": handle_screenshot,
    "move": handle_move,
    "click": handle_click,
    "drag": handle_drag,
    "scroll": handle_scroll,
    "type": handle_type,
    "key": handle_key,
    "key_hold": handle_key_hold,
    "clipboard_get": handle_clipboard_get,
    "clipboard_set": handle_clipboard_set,
    "windows": handle_windows,
    "open_app": handle_open_app,
    "inspect_ui": handle_inspect_ui,
    "click_text": handle_click_text,
    "wait_stable": handle_wait_stable,
    "act": handle_act,
    "clip": handle_clip,
    "wait_for": handle_wait_for,
    "hold_until": handle_hold_until,
    "read_rois": handle_read_rois,
    "record_clip": handle_record_clip,
    "gpu_info": handle_gpu_info,
}


def dispatch(action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Thread-safe entrypoint used both by standalone CLI mode and persistent /ctl HTTP daemon."""
    handler = HANDLERS.get(action.strip())
    if handler is None:
        return {"ok": False, "error": f"Unknown action: {action}"}
    with _ACTION_LOCK:
        try:
            return handler(params or {})
        except Exception as exc:
            return {"ok": False, "error": f"{action}: {exc}"}


def main() -> int:
    raw = sys.stdin.read()
    req = json.loads(raw)
    result = dispatch(str(req.get("action", "")), req.get("params") or {})
    print(json.dumps(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
