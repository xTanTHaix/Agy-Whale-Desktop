#!/usr/bin/env python3
"""High-FPS zero-copy XShm X11 frame server, HTTP/WS proxy, and persistent /ctl daemon on port 6080.

Serves `/frame.jpg`, `/frame.png`, and `/ws-stream` (4:4:4 TurboJPEG + lossless PNG settle),
maintains a RAM rolling frame ring buffer for temporal Filmstrip/Burst vision, routes `/ctl`
automation commands directly in-process to `desktop_ctl`, and proxies noVNC on 127.0.0.1:6081.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import ctypes
import hashlib
import io
import json
import os
import struct
import sys
import threading
import time
from collections import deque
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from PIL import Image

sys.path.insert(0, "/usr/local/bin")
import desktop_ctl  # noqa: E402

DISPLAY_NAME = os.environ.get("DISPLAY", ":1").encode("ascii")
LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = int(os.environ.get("NOVNC_PORT", "6080"))
TARGET_HOST = "127.0.0.1"
TARGET_PORT = 6081
ALL_PLANES = 0xFFFFFFFF
ZPIXMAP = 2
WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
TARGET_INTERVAL_SEC = 0.0175
PNG_SETTLE_SEC = 0.25
RING_MAX_FRAMES = 45
RING_MIN_SAMPLE_SEC = 0.08
TJPF_BGRX = 3
TJSAMP_444 = 0
TJSAMP_422 = 1
TJSAMP_420 = 2
SUBSAMP_MAP = {"444": TJSAMP_444, "422": TJSAMP_422, "420": TJSAMP_420}
TJFLAG_ACCURATE = 0
MAX_CTL_BODY_BYTES = 2_000_000
IPC_PRIVATE = 0
IPC_CREAT = 0o1000
IPC_RMID = 0


class _TurboJpeg:
    """SIMD libturbojpeg.so.0 wrapper for fast BGRX -> JPEG encoding."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lib: Any = None
        self._handle: Any = None
        try:
            lib = ctypes.CDLL("libturbojpeg.so.0")
            lib.tjInitCompress.restype = ctypes.c_void_p
            lib.tjCompress2.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_ulong),
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
            ]
            lib.tjCompress2.restype = ctypes.c_int
            lib.tjFree.argtypes = [ctypes.c_void_p]
            lib.tjFree.restype = None
            handle = lib.tjInitCompress()
            if handle:
                self._lib = lib
                self._handle = handle
        except Exception:
            self._lib = None
            self._handle = None

    def encode_bgrx(
        self,
        raw_bytes: bytes,
        w: int,
        stride: int,
        h: int,
        quality: int,
        subsamp: int = TJSAMP_444,
    ) -> Optional[bytes]:
        if not self._lib or not self._handle:
            return None
        with self._lock:
            out_buf = ctypes.c_void_p()
            out_size = ctypes.c_ulong(0)
            rc = self._lib.tjCompress2(
                self._handle,
                ctypes.c_char_p(raw_bytes),
                w,
                stride,
                h,
                TJPF_BGRX,
                ctypes.byref(out_buf),
                ctypes.byref(out_size),
                subsamp,
                quality,
                TJFLAG_ACCURATE,
            )
            if rc != 0 or not out_buf.value or out_size.value == 0:
                if out_buf.value:
                    self._lib.tjFree(out_buf)
                return None
            try:
                return ctypes.string_at(out_buf.value, out_size.value)
            finally:
                self._lib.tjFree(out_buf)


class XWindowAttributes(ctypes.Structure):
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


class XImage(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int),
        ("format", ctypes.c_int),
        ("data", ctypes.POINTER(ctypes.c_ubyte)),
        ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int),
        ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int),
        ("bits_per_pixel", ctypes.c_int),
        ("red_mask", ctypes.c_ulong),
        ("green_mask", ctypes.c_ulong),
        ("blue_mask", ctypes.c_ulong),
        ("obdata", ctypes.c_void_p),
    ]


class XShmSegmentInfo(ctypes.Structure):
    _fields_ = [
        ("shmseg", ctypes.c_ulong),
        ("shmid", ctypes.c_int),
        ("shmaddr", ctypes.c_void_p),
        ("readOnly", ctypes.c_int),
    ]


XERROR_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)


def _ignore_x11_error(_dpy: Any, _err: Any) -> int:
    return 0


class FrameCache:
    """Thread-safe MIT-SHM X11 capture cache + rolling RAM ring buffer."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cap_lock = threading.Lock()
        self._last_request_ts = 0.0
        self._active_ws_clients = 0
        self._ws_lock = threading.Lock()
        self._last_jpg: bytes = b""
        self._last_ws_frame: bytes = b""
        self._prev_raw: bytes = b""
        self._last_change_ts = 0.0
        self._last_ring_ts = 0.0
        self._png_settled = False
        self._frame_seq: int = 0
        self._last_geom: str = "1280x720"
        self._last_frame_ts = 0.0
        self._quality = 93
        self._subsamp = TJSAMP_444
        self._cached_quality = 93
        self._cached_subsamp = TJSAMP_444
        self._tj = _TurboJpeg()
        self._ring: deque[tuple[int, float, int, int, bytes]] = deque(maxlen=RING_MAX_FRAMES)

        self._libx11 = ctypes.CDLL("libX11.so.6")
        self._libx11.XInitThreads()
        self._err_cb = XERROR_CB(_ignore_x11_error)
        self._libx11.XSetErrorHandler(self._err_cb)
        self._libx11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self._libx11.XOpenDisplay.restype = ctypes.c_void_p
        self._libx11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        self._libx11.XDefaultRootWindow.restype = ctypes.c_ulong
        self._libx11.XGetWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(XWindowAttributes)]
        self._libx11.XGetWindowAttributes.restype = ctypes.c_int
        self._libx11.XGetImage.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_ulong,
            ctypes.c_int,
        ]
        self._libx11.XGetImage.restype = ctypes.POINTER(XImage)
        self._libx11.XDestroyImage.argtypes = [ctypes.POINTER(XImage)]
        self._libx11.XDestroyImage.restype = ctypes.c_int
        self._libx11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self._libx11.XSync.restype = ctypes.c_int

        self._libc: Any = None
        self._libxext: Any = None
        self._shm_supported = False
        self._shm_w = 0
        self._shm_h = 0
        self._shm_info: Optional[XShmSegmentInfo] = None
        self._shm_ximg: Any = None
        self._init_shm()

        self._dpy: Any = None
        atexit.register(self._cleanup_shm)
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _init_shm(self) -> None:
        try:
            libc = ctypes.CDLL("libc.so.6")
            xext = ctypes.CDLL("libXext.so.6")
            libc.shmget.argtypes = [ctypes.c_int, ctypes.c_size_t, ctypes.c_int]
            libc.shmget.restype = ctypes.c_int
            libc.shmat.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
            libc.shmat.restype = ctypes.c_void_p
            libc.shmdt.argtypes = [ctypes.c_void_p]
            libc.shmdt.restype = ctypes.c_int
            libc.shmctl.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
            libc.shmctl.restype = ctypes.c_int

            xext.XShmQueryExtension.argtypes = [ctypes.c_void_p]
            xext.XShmQueryExtension.restype = ctypes.c_int
            xext.XShmCreateImage.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.POINTER(XShmSegmentInfo),
                ctypes.c_uint,
                ctypes.c_uint,
            ]
            xext.XShmCreateImage.restype = ctypes.POINTER(XImage)
            xext.XShmAttach.argtypes = [ctypes.c_void_p, ctypes.POINTER(XShmSegmentInfo)]
            xext.XShmAttach.restype = ctypes.c_int
            xext.XShmDetach.argtypes = [ctypes.c_void_p, ctypes.POINTER(XShmSegmentInfo)]
            xext.XShmDetach.restype = ctypes.c_int
            xext.XShmGetImage.argtypes = [
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.POINTER(XImage),
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_ulong,
            ]
            xext.XShmGetImage.restype = ctypes.c_int

            self._libc = libc
            self._libxext = xext
            self._shm_supported = True
        except Exception:
            self._shm_supported = False

    def _cleanup_shm(self) -> None:
        if not self._shm_info and not self._shm_ximg:
            return
        try:
            if self._dpy and self._libxext and self._shm_info:
                self._libxext.XShmDetach(self._dpy, ctypes.byref(self._shm_info))
                self._libx11.XSync(self._dpy, 0)
        except Exception:
            pass
        try:
            if self._shm_ximg:
                self._shm_ximg.contents.data = None
                self._libx11.XDestroyImage(self._shm_ximg)
        except Exception:
            pass
        try:
            if self._libc and self._shm_info:
                if self._shm_info.shmaddr and self._shm_info.shmaddr != ctypes.c_void_p(-1).value:
                    self._libc.shmdt(self._shm_info.shmaddr)
                if self._shm_info.shmid >= 0:
                    self._libc.shmctl(self._shm_info.shmid, IPC_RMID, None)
        except Exception:
            pass
        self._shm_info = None
        self._shm_ximg = None
        self._shm_w = 0
        self._shm_h = 0

    def _ensure_shm_image(self, attrs: XWindowAttributes, w: int, h: int) -> bool:
        if not self._shm_supported or not self._dpy or not self._libxext:
            return False
        if self._shm_ximg and self._shm_w == w and self._shm_h == h:
            return True
        if self._libxext.XShmQueryExtension(self._dpy) == 0:
            self._shm_supported = False
            return False

        self._cleanup_shm()
        shminfo = XShmSegmentInfo()
        shminfo.shmid = -1
        shminfo.shmaddr = None
        shminfo.readOnly = 0
        ximg_ptr = self._libxext.XShmCreateImage(
            self._dpy,
            attrs.visual,
            int(attrs.depth),
            ZPIXMAP,
            None,
            ctypes.byref(shminfo),
            w,
            h,
        )
        if not ximg_ptr:
            return False
        ximg = ximg_ptr.contents
        if int(ximg.bits_per_pixel) != 32:
            self._libx11.XDestroyImage(ximg_ptr)
            return False

        buf_size = int(ximg.bytes_per_line) * h
        shmid = int(self._libc.shmget(IPC_PRIVATE, buf_size, IPC_CREAT | 0o600))
        if shmid < 0:
            self._libx11.XDestroyImage(ximg_ptr)
            return False
        addr = self._libc.shmat(shmid, None, 0)
        if not addr or addr == ctypes.c_void_p(-1).value:
            self._libc.shmctl(shmid, IPC_RMID, None)
            self._libx11.XDestroyImage(ximg_ptr)
            return False

        shminfo.shmid = shmid
        shminfo.shmaddr = addr
        ximg.data = ctypes.cast(addr, ctypes.POINTER(ctypes.c_ubyte))
        if self._libxext.XShmAttach(self._dpy, ctypes.byref(shminfo)) == 0:
            self._libc.shmdt(addr)
            self._libc.shmctl(shmid, IPC_RMID, None)
            ximg.data = None
            self._libx11.XDestroyImage(ximg_ptr)
            return False
        self._libx11.XSync(self._dpy, 0)
        # Mark segment for kernel auto-removal as soon as last process detaches.
        self._libc.shmctl(shmid, IPC_RMID, None)
        self._shm_info = shminfo
        self._shm_ximg = ximg_ptr
        self._shm_w = w
        self._shm_h = h
        return True

    def _capture_bgrx(self) -> Optional[tuple[int, int, int, str, bytes]]:
        with self._cap_lock:
            if not self._dpy:
                self._dpy = self._libx11.XOpenDisplay(DISPLAY_NAME)
            if not self._dpy:
                return None

            root = self._libx11.XDefaultRootWindow(self._dpy)
            attrs = XWindowAttributes()
            if not self._libx11.XGetWindowAttributes(self._dpy, root, ctypes.byref(attrs)):
                return None
            w, h = int(attrs.width), int(attrs.height)
            if w <= 0 or h <= 0:
                return None

            if self._ensure_shm_image(attrs, w, h) and self._shm_ximg:
                if self._libxext.XShmGetImage(self._dpy, root, self._shm_ximg, 0, 0, ALL_PLANES):
                    ximg = self._shm_ximg.contents
                    stride = int(ximg.bytes_per_line)
                    raw = ctypes.string_at(self._shm_info.shmaddr, stride * h)
                    return w, h, stride, f"{w}x{h}", raw
                # Screen resized mid-capture or SHM failed: reset SHM and retry once via XGetImage
                self._cleanup_shm()

            ximg_ptr = self._libx11.XGetImage(self._dpy, root, 0, 0, w, h, ALL_PLANES, ZPIXMAP)
            if not ximg_ptr:
                return None
            try:
                ximg = ximg_ptr.contents
                if int(ximg.bits_per_pixel) != 32:
                    return None
                stride = int(ximg.bytes_per_line)
                raw = ctypes.string_at(ximg.data, stride * h)
                return w, h, stride, f"{w}x{h}", raw
            finally:
                self._libx11.XDestroyImage(ximg_ptr)

    def get_raw_bgrx(self) -> Optional[tuple[int, int, int, bytes]]:
        """Expose raw BGRX buffer (w, h, stride, bytes) for 60Hz reflex checks & MP4 recording."""
        self._last_request_ts = time.monotonic()
        captured = self._capture_bgrx()
        if captured is None:
            return None
        w, h, stride, _geom, raw = captured
        return w, h, stride, raw

    def add_ws_client(self, delta: int) -> None:
        with self._ws_lock:
            self._active_ws_clients = max(0, self._active_ws_clients + delta)

    def set_quality(self, quality: int, subsamp_name: str = "444") -> None:
        self._quality = max(60, min(98, quality))
        self._subsamp = SUBSAMP_MAP.get(subsamp_name, TJSAMP_444)

    def snapshot_seq(self) -> tuple[int, bytes, str]:
        with self._lock:
            return self._frame_seq, (self._last_ws_frame or self._last_jpg), self._last_geom

    def get_ring_frames(self, window_sec: float = 2.0, max_frames: int = 6) -> list[tuple[int, float, int, int, bytes]]:
        """Sample up to max_frames compressed frames across the last window_sec seconds."""
        now = time.monotonic()
        cutoff = now - max(0.2, window_sec)
        with self._lock:
            items = [entry for entry in self._ring if entry[1] >= cutoff]
            if not items and self._ring:
                items = [self._ring[-1]]
        if not items or len(items) <= max_frames:
            return items
        step = (len(items) - 1) / float(max_frames - 1)
        sampled: list[tuple[int, float, int, int, bytes]] = []
        last_idx = -1
        for i in range(max_frames):
            idx = int(round(i * step))
            if idx != last_idx and idx < len(items):
                sampled.append(items[idx])
                last_idx = idx
        return sampled

    def _encode_jpeg(self, w: int, h: int, stride: int, raw: bytes, quality: int, subsamp: int) -> bytes:
        jpg = self._tj.encode_bgrx(raw, w, stride, h, quality, subsamp)
        if jpg is not None:
            return jpg
        img = Image.frombuffer("RGB", (w, h), raw, "raw", "BGRX", stride, 1)
        buf = io.BytesIO()
        pil_sub = 0 if subsamp == TJSAMP_444 else 1 if subsamp == TJSAMP_422 else 2
        img.save(buf, format="JPEG", quality=quality, subsampling=pil_sub)
        return buf.getvalue()

    def _encode_png(self, w: int, h: int, stride: int, raw: bytes) -> bytes:
        img = Image.frombuffer("RGB", (w, h), raw, "raw", "BGRX", stride, 1)
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        return buf.getvalue()

    def _loop(self) -> None:
        while True:
            now = time.monotonic()
            with self._ws_lock:
                ws_active = self._active_ws_clients > 0
            recent_req = (now - self._last_request_ts) <= 5.0
            if not ws_active and not recent_req:
                # Keep low-frequency ring buffer warm (10 Hz) only briefly after last activity; otherwise sleep
                if (now - self._last_request_ts) > 20.0:
                    time.sleep(0.08)
                    continue

            t0 = time.monotonic()
            captured = self._capture_bgrx()
            if captured is not None:
                w, h, stride, geom, raw = captured
                q = self._quality
                ss = self._subsamp
                now_cap = time.monotonic()
                if raw != self._prev_raw or not self._last_jpg:
                    jpg = self._encode_jpeg(w, h, stride, raw, q, ss)
                    self._prev_raw = raw
                    self._last_change_ts = now_cap
                    self._png_settled = False
                    with self._lock:
                        self._last_jpg = jpg
                        self._last_ws_frame = jpg
                        self._cached_quality = q
                        self._cached_subsamp = ss
                        self._last_geom = geom
                        self._last_frame_ts = now_cap
                        self._frame_seq += 1
                        if (now_cap - self._last_ring_ts) >= RING_MIN_SAMPLE_SEC:
                            self._ring.append((self._frame_seq, now_cap, w, h, jpg))
                            self._last_ring_ts = now_cap
                elif ws_active and not self._png_settled and (now_cap - self._last_change_ts) >= PNG_SETTLE_SEC:
                    png = self._encode_png(w, h, stride, raw)
                    self._png_settled = True
                    with self._lock:
                        self._last_ws_frame = png
                        self._last_geom = geom
                        self._last_frame_ts = now_cap
                        self._frame_seq += 1
                else:
                    with self._lock:
                        self._last_frame_ts = now_cap

            elapsed = time.monotonic() - t0
            sleep_for = max(0.001, TARGET_INTERVAL_SEC - elapsed)
            time.sleep(sleep_for)

    def get_jpeg(self, quality: int = 93, subsamp_name: str = "444") -> tuple[bytes, str]:
        self.set_quality(quality, subsamp_name)
        now = time.monotonic()
        self._last_request_ts = now
        with self._lock:
            if (
                self._last_jpg
                and (now - self._last_frame_ts) < 0.06
                and self._cached_quality == self._quality
                and self._cached_subsamp == self._subsamp
            ):
                return self._last_jpg, self._last_geom

        captured = self._capture_bgrx()
        if captured is not None:
            w, h, stride, geom, raw = captured
            q = self._quality
            ss = self._subsamp
            jpg = self._encode_jpeg(w, h, stride, raw, q, ss)
            self._prev_raw = raw
            self._last_change_ts = time.monotonic()
            self._png_settled = False
            with self._lock:
                self._last_jpg = jpg
                self._last_ws_frame = jpg
                self._cached_quality = q
                self._cached_subsamp = ss
                self._last_geom = geom
                self._last_frame_ts = self._last_change_ts
                self._frame_seq += 1
                self._ring.append((self._frame_seq, self._last_change_ts, w, h, jpg))
                self._last_ring_ts = self._last_change_ts
            return jpg, geom
        with self._lock:
            return self._last_jpg, self._last_geom

    def get_png(self) -> tuple[bytes, str]:
        self._last_request_ts = time.monotonic()
        captured = self._capture_bgrx()
        if captured is None:
            return b"", self._last_geom
        w, h, stride, geom, raw = captured
        return self._encode_png(w, h, stride, raw), geom


CACHE = FrameCache()
desktop_ctl.set_fast_frame_provider(CACHE.get_png)
desktop_ctl.set_raw_frame_provider(CACHE.get_raw_bgrx)
desktop_ctl.set_ring_provider(CACHE.get_ring_frames)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


def _encode_ws_frame(opcode: int, payload: bytes) -> bytes:
    n = len(payload)
    first = 0x80 | (opcode & 0x0F)
    if n < 126:
        header = struct.pack("!BB", first, n)
    elif n < 65536:
        header = struct.pack("!BBH", first, 126, n)
    else:
        header = struct.pack("!BBQ", first, 127, n)
    return header + payload


async def _read_ws_frame(reader: asyncio.StreamReader) -> Optional[tuple[int, bytes]]:
    """Decode a single RFC 6455 client WebSocket frame cleanly."""
    hdr = await reader.readexactly(2)
    opcode = hdr[0] & 0x0F
    masked = (hdr[1] & 0x80) != 0
    length = hdr[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    if length > 1_048_576:
        return None
    mask_key = await reader.readexactly(4) if masked else b""
    payload = await reader.readexactly(length) if length > 0 else b""
    if masked and payload:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return opcode, payload


async def _serve_ws_stream(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    headers_map: dict[str, str],
    qs: dict[str, list[str]],
) -> None:
    ws_key = headers_map.get("sec-websocket-key", "")
    if not ws_key:
        client_writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
        await client_writer.drain()
        client_writer.close()
        return

    accept = base64.b64encode(hashlib.sha1(ws_key.strip().encode("ascii") + WS_GUID).digest()).decode("ascii")
    handshake = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
        "Access-Control-Allow-Origin: *\r\n\r\n"
    ).encode("ascii")
    client_writer.write(handshake)
    await client_writer.drain()

    if qs.get("q") or qs.get("s"):
        try:
            q_val = int(qs["q"][0]) if qs.get("q") else 93
        except ValueError:
            q_val = 93
        s_val = qs.get("s", ["444"])[0]
        CACHE.set_quality(q_val, s_val)

    CACHE.add_ws_client(1)
    closed = asyncio.Event()

    async def _watch_control_frames() -> None:
        try:
            while True:
                frame = await _read_ws_frame(client_reader)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x08:
                    try:
                        client_writer.write(_encode_ws_frame(0x08, payload[:2]))
                        await client_writer.drain()
                    except Exception:
                        pass
                    break
                if opcode == 0x09:
                    client_writer.write(_encode_ws_frame(0x0A, payload))
                    await client_writer.drain()
        except Exception:
            pass
        finally:
            closed.set()

    reader_task = asyncio.create_task(_watch_control_frames())
    last_seq = -1
    try:
        while not closed.is_set() and not client_writer.is_closing():
            seq, frame_bytes, _geom = CACHE.snapshot_seq()
            if not frame_bytes:
                frame_bytes, _geom = await asyncio.get_running_loop().run_in_executor(None, CACHE.get_jpeg, 93, "444")
                seq, _, _ = CACHE.snapshot_seq()
            # Push only on actual frame updates instead of re-sending idle PNGs every 200ms
            if frame_bytes and seq != last_seq:
                client_writer.write(_encode_ws_frame(0x02, frame_bytes))
                await client_writer.drain()
                last_seq = seq
            await asyncio.sleep(0.006)
    except Exception:
        pass
    finally:
        reader_task.cancel()
        CACHE.add_ws_client(-1)
        try:
            client_writer.close()
        except Exception:
            pass


async def _send_json_response(
    client_writer: asyncio.StreamWriter, status_line: str, payload: dict[str, object]
) -> None:
    body = json.dumps(payload).encode("utf-8")
    headers = (
        f"HTTP/1.1 {status_line}\r\n"
        "Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    client_writer.write(headers)
    client_writer.write(body)
    await client_writer.drain()
    client_writer.close()


async def _handle_ctl(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    headers_map: dict[str, str],
    leftover: bytes,
) -> None:
    host_hdr = headers_map.get("host", "").split(":", 1)[0].lower()
    origin_hdr = headers_map.get("origin", "").lower()
    if origin_hdr or (host_hdr and host_hdr not in ("127.0.0.1", "localhost")):
        await _send_json_response(client_writer, "403 Forbidden", {"ok": False, "error": "Forbidden"})
        return

    try:
        content_len = int(headers_map.get("content-length", "0"))
    except ValueError:
        content_len = -1
    if content_len <= 0 or content_len > MAX_CTL_BODY_BYTES:
        await _send_json_response(client_writer, "400 Bad Request", {"ok": False, "error": "Invalid Content-Length"})
        return

    body_chunks = [leftover]
    received = len(leftover)
    try:
        while received < content_len:
            chunk = await asyncio.wait_for(client_reader.read(min(65536, content_len - received)), timeout=10.0)
            if not chunk:
                break
            body_chunks.append(chunk)
            received += len(chunk)
    except Exception:
        await _send_json_response(client_writer, "408 Request Timeout", {"ok": False, "error": "Incomplete body"})
        return

    raw_body = b"".join(body_chunks)[:content_len]
    try:
        req = json.loads(raw_body.decode("utf-8"))
        action = str(req.get("action", "")).strip()
        params = req.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError("params must be a JSON object")
    except Exception as exc:
        await _send_json_response(client_writer, "400 Bad Request", {"ok": False, "error": str(exc)})
        return

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(None, desktop_ctl.dispatch, action, params)
    except Exception as exc:
        await _send_json_response(client_writer, "500 Internal Server Error", {"ok": False, "error": str(exc)})
        return
    await _send_json_response(client_writer, "200 OK", result)


async def handle_client(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
    try:
        raw_head_and_rest = await asyncio.wait_for(client_reader.readuntil(b"\r\n\r\n"), timeout=10.0)
    except Exception:
        client_writer.close()
        return

    sep_idx = raw_head_and_rest.index(b"\r\n\r\n") + 4
    raw_head = raw_head_and_rest[:sep_idx]
    leftover = raw_head_and_rest[sep_idx:]

    lines = raw_head.split(b"\r\n")
    request_line = lines[0].decode("latin1", "replace")
    parts = request_line.split(" ", 2)
    if len(parts) < 2:
        client_writer.close()
        return

    headers_map: dict[str, str] = {}
    for raw_line in lines[1:]:
        if b":" in raw_line:
            k, v = raw_line.split(b":", 1)
            headers_map[k.decode("latin1", "replace").strip().lower()] = v.decode("latin1", "replace").strip()

    method, target = parts[0].upper(), parts[1]
    parsed = urlparse(target)

    if method == "POST" and parsed.path == "/ctl":
        await _handle_ctl(client_reader, client_writer, headers_map, leftover)
        return

    if method == "GET" and parsed.path == "/ws-stream":
        await _serve_ws_stream(client_reader, client_writer, headers_map, parse_qs(parsed.query))
        return

    if method in ("GET", "HEAD") and parsed.path in ("/frame.jpg", "/frame.png"):
        qs = parse_qs(parsed.query)
        loop = asyncio.get_running_loop()
        if parsed.path == "/frame.png":
            body, geom = await loop.run_in_executor(None, CACHE.get_png)
            mime = "image/png"
        else:
            try:
                q = int(qs.get("q", ["93"])[0]) if qs.get("q") else 93
            except ValueError:
                q = 93
            s = qs.get("s", ["444"])[0]
            body, geom = await loop.run_in_executor(None, CACHE.get_jpeg, q, s)
            mime = "image/jpeg"

        status = b"200 OK" if body else b"503 Service Unavailable"
        headers = (
            f"HTTP/1.1 {status.decode('ascii')}\r\n"
            f"Content-Type: {mime}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"X-Whale-Geometry: {geom}\r\n"
            "Cache-Control: no-store, no-cache, must-revalidate, max-age=0\r\n"
            "Access-Control-Allow-Origin: *\r\n"
            "Access-Control-Expose-Headers: X-Whale-Geometry\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        client_writer.write(headers)
        if method == "GET" and body:
            client_writer.write(body)
        await client_writer.drain()
        client_writer.close()
        return

    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(TARGET_HOST, TARGET_PORT)
    except Exception:
        client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
        await client_writer.drain()
        client_writer.close()
        return

    upstream_writer.write(raw_head + leftover)
    await upstream_writer.drain()
    await asyncio.gather(_pipe(client_reader, upstream_writer), _pipe(upstream_reader, client_writer))


async def main() -> None:
    server = await asyncio.start_server(handle_client, LISTEN_HOST, LISTEN_PORT, reuse_address=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
