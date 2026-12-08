"""Whale Desktop MCP Server for Antigravity on Windows.

Manages an isolated Docker Linux virtual desktop (Xvfb + XFCE4 + x11vnc + noVNC)
with WSL2 GPU passthrough (Mesa D3D12 + Vulkan Dozen) & llvmpipe fallback,
zero-copy XShm capture, direct libXtst input, temporal Filmstrip/Burst vision,
60Hz in-container reflex triggers, H.264 clip recording, async non-blocking
image backup, and live Windows CMD HUD + Antigravity Whale Screen telemetry.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from mcp.server.mcpserver import Image, MCPServer
from mcp.types import TextContent

PLUGIN_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
DOCKER_DIR: Final[Path] = PLUGIN_ROOT / "docker"
IMAGES_DIR: Final[Path] = PLUGIN_ROOT / "images"
IMAGE_ARCHIVE: Final[Path] = IMAGES_DIR / "whale-desktop-v1.1.tar.gz"
MANIFEST_PATH: Final[Path] = IMAGES_DIR / "manifest.json"
LAUNCH_HUD_CMD: Final[Path] = PLUGIN_ROOT / "bin" / "launch_hud.cmd"

DEFAULT_DATA_DIR: Final[Path] = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "whale-desktop"
DATA_DIR: Final[Path] = Path(os.environ.get("WHALE_DESKTOP_DATA") or DEFAULT_DATA_DIR)
SANDBOX_WORKSPACE: Final[Path] = DATA_DIR / "workspace"
ACTIVITY_LOG: Final[Path] = DATA_DIR / "activity.log"
ACTIVE_OPS_FILE: Final[Path] = DATA_DIR / "active_ops.json"
HUD_PID_FILE: Final[Path] = DATA_DIR / "hud.pid"
CONFIG_FILE: Final[Path] = DATA_DIR / "desktop_config.json"

DEFAULT_WIDTH: Final[int] = 1280
DEFAULT_HEIGHT: Final[int] = 720
DEFAULT_CPUS: Final[float] = 6.0
DEFAULT_MEMORY: Final[str] = "6g"

CONTAINER_NAME: Final[str] = os.environ.get("WHALE_DESKTOP_CONTAINER", "whale-desktop")
IMAGE_TAG: Final[str] = os.environ.get("WHALE_DESKTOP_IMAGE", "whale-desktop:v1.1")
NOVNC_PORT: Final[int] = int(os.environ.get("WHALE_DESKTOP_NOVNC_PORT", "16080"))
NOVNC_URL: Final[str] = f"http://127.0.0.1:{NOVNC_PORT}/vnc.html?autoconnect=1&resize=off"

VIEWER_URI: Final[str] = "ui://whale-desktop/viewer.html"
VIEWER_HTML_PATH: Final[Path] = PLUGIN_ROOT / "bin" / "viewer.html"
VIEWER_CSP: Final[dict[str, Any]] = {
    "frameDomains": [
        f"http://127.0.0.1:{NOVNC_PORT}",
        f"http://localhost:{NOVNC_PORT}",
    ],
    "connectDomains": [
        f"http://127.0.0.1:{NOVNC_PORT}",
        f"http://localhost:{NOVNC_PORT}",
        f"ws://127.0.0.1:{NOVNC_PORT}",
        f"ws://localhost:{NOVNC_PORT}",
    ],
}
PANE_META: Final[dict[str, Any]] = {
    "ui": {"resourceUri": VIEWER_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Whale Screen"},
            {"type": "global", "title": "Whale Screen"},
        ]
    },
}
APP_ONLY_META: Final[dict[str, Any]] = {"ui": {"visibility": ["app"]}}

DOCKER_CANDIDATES: Final[list[Path]] = [
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "DockerDesktop" / "Docker Desktop.exe",
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker" / "Docker" / "Docker Desktop.exe",
    Path(os.environ.get("ProgramW6432", r"C:\Program Files")) / "Docker" / "Docker" / "Docker Desktop.exe",
]

CREATE_NO_WINDOW: Final[int] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_NEW_CONSOLE: Final[int] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)

_LOG_LOCK = threading.Lock()
_LIFECYCLE_LOCK = threading.Lock()
_BACKUP_STATE_LOCK = threading.Lock()
_OP_SEQ = 0
_OPS_LIST: list[dict[str, Any]] = []
_BACKUP_STATE: dict[str, Any] = {
    "running": False,
    "stage": "idle",
    "progress": 0,
    "error": None,
    "manifest": None,
    "started_at": None,
    "finished_at": None,
}


def _find_docker_desktop_exe() -> Path | None:
    """Locate Docker Desktop across per-user and machine-wide Windows installs."""
    for candidate in DOCKER_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


mcp = MCPServer(
    name="whale-desktop",
    instructions=(
        "Isolated Docker virtual desktop with WSL2 GPU acceleration (D3D12 + Vulkan Dozen), "
        "noVNC + WebGL2 FSR viewer, zero-copy XShm capture, Filmstrip/Burst clips, 60Hz reflex "
        "triggers, and offline plugin-local image backups. Always start with desktop_start(), "
        "observe via desktop_inspect_ui() / desktop_screenshot() / desktop_clip(), act via "
        "desktop_act() / mouse/keyboard tools, and verify outcomes."
    ),
)


def _atomic_write_text(path: Path, text: str) -> None:
    """Write text atomically to avoid partial reads by the live HUD monitor."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _flush_ops_locked() -> None:
    payload = json.dumps({"ops": _OPS_LIST[-20:]}, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_text(ACTIVE_OPS_FILE, payload)


def _op_begin(label: str) -> str:
    """Register an in-flight GUI/container operation so HUD & UI animate its 85ms spinner."""
    global _OP_SEQ
    with _LOG_LOCK:
        _OP_SEQ += 1
        op_id = f"op-{int(time.time() * 1000)}-{_OP_SEQ}"
        ts = datetime.now().strftime("%H:%M:%S")
        _OPS_LIST.append({"id": op_id, "ts": ts, "text": label, "status": "running"})
        if len(_OPS_LIST) > 40:
            del _OPS_LIST[:-40]
        _flush_ops_locked()
        return op_id


def _op_finish(op_id: str, final_label: str | None = None, *, ok: bool = True) -> None:
    """Transition an active operation to done/error and append to activity.log atomically."""
    status = "done" if ok else "error"
    with _LOG_LOCK:
        ts = datetime.now().strftime("%H:%M:%S")
        target_text = final_label
        found = False
        for entry in _OPS_LIST:
            if entry["id"] == op_id:
                entry["status"] = status
                entry["ts"] = ts
                if target_text:
                    entry["text"] = target_text
                else:
                    target_text = str(entry["text"])
                found = True
                break
        if not found:
            target_text = target_text or "(completed)"
            _OPS_LIST.append({"id": op_id, "ts": ts, "text": target_text, "status": status})
        _flush_ops_locked()

        lines: list[str] = []
        if ACTIVITY_LOG.exists():
            lines = ACTIVITY_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-199:]
        lines.append(f"  [{ts}] {target_text}")
        _atomic_write_text(ACTIVITY_LOG, "\n".join(lines) + "\n")


def _log_activity(event: str, *, status: str = "done") -> None:
    """Thread-safe log append updating both activity.log and active_ops.json."""
    global _OP_SEQ
    with _LOG_LOCK:
        _OP_SEQ += 1
        op_id = f"op-{int(time.time() * 1000)}-{_OP_SEQ}"
        ts = datetime.now().strftime("%H:%M:%S")
        _OPS_LIST.append({"id": op_id, "ts": ts, "text": event, "status": status})
        if len(_OPS_LIST) > 40:
            del _OPS_LIST[:-40]
        _flush_ops_locked()

        lines: list[str] = []
        if ACTIVITY_LOG.exists():
            lines = ACTIVITY_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-199:]
        lines.append(f"  [{ts}] {event}")
        _atomic_write_text(ACTIVITY_LOG, "\n".join(lines) + "\n")


def _read_recent_ops() -> list[dict[str, Any]]:
    """Return structured recent ops for Whale Screen & HUD (seeding from activity.log if empty)."""
    with _LOG_LOCK:
        if _OPS_LIST:
            return [dict(item) for item in _OPS_LIST[-8:]]
        if ACTIVE_OPS_FILE.exists():
            try:
                loaded = json.loads(ACTIVE_OPS_FILE.read_text(encoding="utf-8"))
                ops = loaded.get("ops", [])
                if isinstance(ops, list) and ops:
                    return ops[-8:]
            except Exception:
                pass
        if ACTIVITY_LOG.exists():
            out: list[dict[str, Any]] = []
            for raw_line in ACTIVITY_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-8:]:
                s = raw_line.strip()
                m = re.match(r"^\[(\d{2}:\d{2}:\d{2})\]\s*(.*)$", s)
                if m:
                    out.append({"id": f"hist-{len(out)}", "ts": m.group(1), "text": m.group(2), "status": "done"})
                elif s:
                    out.append({"id": f"hist-{len(out)}", "ts": "--:--:--", "text": s, "status": "done"})
            return out
        return []


def _run(
    args: list[str],
    *,
    input_bytes: bytes | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[bytes]:
    """Run a host CLI command suppressing console window flashes."""
    return subprocess.run(
        args,
        input=input_bytes,
        capture_output=True,
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
        check=False,
    )


def _docker_ok() -> bool:
    """Return True if Docker daemon responds cleanly."""
    try:
        res = _run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=5.0)
        return res.returncode == 0
    except Exception:
        return False


def _ensure_docker_ready(wait_sec: float = 60.0) -> str:
    """Start Docker Desktop if stopped and wait until the daemon responds."""
    if _docker_ok():
        return "already_running"
    docker_exe = _find_docker_desktop_exe()
    if docker_exe is None:
        raise RuntimeError(
            "Docker daemon is not responding and Docker Desktop.exe was not found in standard Windows locations."
        )
    op = _op_begin("Starting Docker Desktop...")
    subprocess.Popen([str(docker_exe)], creationflags=CREATE_NO_WINDOW)
    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        if _docker_ok():
            _op_finish(op, "Docker Desktop ready.", ok=True)
            return "started"
        time.sleep(2.0)
    _op_finish(op, "Docker Desktop start timed out.", ok=False)
    raise RuntimeError(f"Docker daemon did not become ready within {int(wait_sec)}s.")


def _wsl_gpu_available() -> bool:
    """Detect whether WSL2 docker-desktop exposes /dev/dxg and libd3d12.so."""
    if os.name != "nt":
        return False
    try:
        res = _run(
            ["wsl", "-d", "docker-desktop", "test", "-e", "/dev/dxg", "-a", "-f", "/usr/lib/wsl/lib/libd3d12.so"],
            timeout=4.0,
        )
        return res.returncode == 0
    except Exception:
        return False


def _image_exists() -> bool:
    """Return True if the target Docker image exists locally."""
    res = _run(["docker", "image", "inspect", IMAGE_TAG, "--format", "{{.Id}}"], timeout=10.0)
    return res.returncode == 0


def _container_state() -> str:
    """Return lowercase container state ('running', 'paused', 'exited', 'missing', etc.)."""
    res = _run(
        ["docker", "ps", "-a", "--filter", f"name=^{CONTAINER_NAME}$", "--format", "{{.State}}"],
        timeout=10.0,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return "missing"
    return res.stdout.decode("utf-8", "replace").strip().splitlines()[0].lower()


def _export_image_archive() -> dict[str, Any]:
    """Stream `docker save` into compressed plugin archive with fast compression & clean teardown."""
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = IMAGE_ARCHIVE.with_name(f"{IMAGE_ARCHIVE.name}.{os.getpid()}.tmp")
    op = _op_begin(f"Exporting {IMAGE_ARCHIVE.name}...")

    proc = subprocess.Popen(
        ["docker", "save", IMAGE_TAG],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=CREATE_NO_WINDOW,
    )
    assert proc.stdout is not None
    sha = hashlib.sha256()
    raw_bytes = 0
    success = False
    try:
        # compresslevel=1 avoids spending ~40s CPU re-compressing already-compressed OCI blobs
        with gzip.open(tmp_path, "wb", compresslevel=1) as gz:
            while True:
                chunk = proc.stdout.read(1024 * 1024)
                if not chunk:
                    break
                raw_bytes += len(chunk)
                sha.update(chunk)
                gz.write(chunk)
        stderr_bytes = proc.stderr.read() if proc.stderr else b""
        rc = proc.wait(timeout=30.0)
        if rc != 0:
            raise RuntimeError(f"docker save failed: {stderr_bytes.decode('utf-8', 'replace')}")

        os.replace(tmp_path, IMAGE_ARCHIVE)
        compressed_bytes = IMAGE_ARCHIVE.stat().st_size
        manifest = {
            "image": IMAGE_TAG,
            "archive": IMAGE_ARCHIVE.name,
            "tar_sha256": sha.hexdigest(),
            "tar_bytes": raw_bytes,
            "compressed_bytes": compressed_bytes,
            "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        _op_finish(op, f"Backup saved ({compressed_bytes / (1024 * 1024):.1f} MB)", ok=True)
        success = True
        return manifest
    except Exception as exc:
        _op_finish(op, f"Backup export failed: {exc}", ok=False)
        raise
    finally:
        if not success:
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)
            except Exception:
                pass
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass


def _restore_image_archive() -> dict[str, Any]:
    """Verify archive SHA-256 (when manifest exists) and stream into `docker load`."""
    if not IMAGE_ARCHIVE.exists():
        raise FileNotFoundError(f"No offline backup archive found at {IMAGE_ARCHIVE}")

    expected_sha: str | None = None
    if MANIFEST_PATH.exists():
        try:
            manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            if manifest.get("archive") == IMAGE_ARCHIVE.name and manifest.get("tar_sha256"):
                expected_sha = str(manifest["tar_sha256"]).lower()
        except Exception:
            expected_sha = None

    op = _op_begin(f"Restoring {IMAGE_ARCHIVE.name}...")
    proc = subprocess.Popen(
        ["docker", "load"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=CREATE_NO_WINDOW,
    )
    assert proc.stdin is not None
    sha = hashlib.sha256()
    try:
        with gzip.open(IMAGE_ARCHIVE, "rb") as gz:
            while True:
                chunk = gz.read(1024 * 1024)
                if not chunk:
                    break
                sha.update(chunk)
                try:
                    proc.stdin.write(chunk)
                except BrokenPipeError:
                    break
        try:
            proc.stdin.close()
        except OSError:
            pass
        out, err = proc.communicate(timeout=300)
        if proc.returncode != 0:
            raise RuntimeError(f"docker load failed: {err.decode('utf-8', 'replace')}")
        if expected_sha and sha.hexdigest().lower() != expected_sha:
            raise RuntimeError(
                f"Backup archive SHA-256 mismatch (expected {expected_sha}, got {sha.hexdigest()})"
            )
        _op_finish(op, "Image restored cleanly from plugin backup.", ok=True)
        return {"restored": True, "sha256_verified": bool(expected_sha), "output": out.decode("utf-8", "replace").strip()}
    except Exception as exc:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        _op_finish(op, f"Restore failed: {exc}", ok=False)
        raise


def _ensure_image() -> str:
    """Ensure IMAGE_TAG exists in Docker, restoring from backup or building if needed."""
    if _image_exists():
        return "cached_in_docker"
    if IMAGE_ARCHIVE.exists():
        _restore_image_archive()
        if _image_exists():
            return "restored_from_plugin_backup"
    op = _op_begin(f"Building Docker image {IMAGE_TAG}...")
    res = _run(["docker", "build", "-t", IMAGE_TAG, str(DOCKER_DIR)], timeout=1200.0)
    if res.returncode != 0:
        _op_finish(op, "Docker build failed.", ok=False)
        raise RuntimeError(f"docker build failed:\n{res.stderr.decode('utf-8', 'replace')[-1500:]}")
    _op_finish(op, f"Built Docker image {IMAGE_TAG}.", ok=True)
    _export_image_archive()
    return "built_and_backed_up"


def _is_hud_pid_running(pid: int) -> bool:
    """Verify HUD PID is alive AND belongs to a Python process (defeats Windows PID reuse)."""
    if os.name != "nt" or pid <= 0:
        return False
    res = _run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], timeout=5.0)
    out = res.stdout.decode("utf-8", "replace").strip().lower()
    if not out or "no tasks" in out:
        return False
    return f'"{pid}"' in out and "python" in out


def _open_host_webview(url: str, title: str = "Whale Desktop — Live View", *, stream_mode: bool = False) -> None:
    """Launch scoped Edge WebView2 pywebview window (preferring WebGL2 FSR stream when requested)."""
    venv_pyw = PLUGIN_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    venv_py = PLUGIN_ROOT / ".venv" / "Scripts" / "python.exe"
    py_exe = venv_pyw if venv_pyw.exists() else venv_py if venv_py.exists() else None
    script = PLUGIN_ROOT / "bin" / "host_webview.py"
    if py_exe is not None and script.exists():
        args = [str(py_exe), str(script), url, "--title", title]
        if stream_mode:
            args.extend(["--stream-port", str(NOVNC_PORT)])
        subprocess.Popen(args, creationflags=CREATE_NO_WINDOW)
        return
    webbrowser.open(url)


def _launch_hud_window(*, force: bool = False) -> bool:
    """Launch the visible Whale CMD Status HUD console window on Windows."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not force and HUD_PID_FILE.exists():
        try:
            old_pid = int(HUD_PID_FILE.read_text(encoding="utf-8").strip())
            if _is_hud_pid_running(old_pid):
                return False
        except Exception:
            pass

    venv_py = PLUGIN_ROOT / ".venv" / "Scripts" / "python.exe"
    py_cmd = (
        str(venv_py)
        if venv_py.exists()
        else sys.executable
        if Path(sys.executable).exists()
        else (shutil.which("python") or "python")
    )
    proc = subprocess.Popen(
        [py_cmd, str(PLUGIN_ROOT / "bin" / "whale_hud.py")],
        creationflags=CREATE_NEW_CONSOLE,
    )
    HUD_PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    return True


def _ctl_via_http(action: str, params: dict[str, Any], timeout: float) -> dict[str, Any] | None:
    """Fast persistent /ctl HTTP call (~5ms) avoiding docker exec Python cold-start."""
    payload = json.dumps({"action": action, "params": params}).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{NOVNC_PORT}/ctl",
        data=payload,
        headers={"Content-Type": "application/json", "Host": f"127.0.0.1:{NOVNC_PORT}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    return None


def _ctl(action: str, params: dict[str, Any] | None = None, *, timeout: float = 20.0) -> dict[str, Any]:
    """Dispatch JSON control action via persistent HTTP /ctl daemon with docker-exec fallback."""
    state = _container_state()
    if state == "paused":
        _run(["docker", "unpause", CONTAINER_NAME], timeout=10.0)
        state = _container_state()
    if state != "running":
        raise RuntimeError(f"Whale Desktop container is not running (state={state}). Call desktop_start() first.")

    safe_params = params or {}
    data = _ctl_via_http(action, safe_params, timeout=timeout)
    if data is None:
        payload = json.dumps({"action": action, "params": safe_params}).encode("utf-8")
        res = _run(
            ["docker", "exec", "-i", CONTAINER_NAME, "python3", "/usr/local/bin/desktop_ctl.py"],
            input_bytes=payload,
            timeout=timeout,
        )
        stdout = res.stdout.decode("utf-8", "replace").strip()
        stderr = res.stderr.decode("utf-8", "replace").strip()
        if not stdout:
            raise RuntimeError(f"desktop_ctl action '{action}' returned empty output (rc={res.returncode}): {stderr}")
        data = json.loads(stdout)

    if not data.get("ok"):
        raise RuntimeError(f"desktop_ctl action '{action}' failed: {data.get('error') or data.get('stderr') or data}")
    return data


def _get_backup_snapshot() -> dict[str, Any]:
    with _BACKUP_STATE_LOCK:
        return dict(_BACKUP_STATE)


@mcp.tool()
def desktop_status() -> dict[str, Any]:
    """Check Docker daemon, container state, GPU backend, backup status, and noVNC URL."""
    daemon_ready = _docker_ok()
    state = _container_state() if daemon_ready else "docker_offline"
    img_ok = _image_exists() if daemon_ready else False
    backup_exists = IMAGE_ARCHIVE.exists()
    backup_mb = round(IMAGE_ARCHIVE.stat().st_size / (1024 * 1024), 2) if backup_exists else 0.0

    manifest: dict[str, Any] = {}
    if MANIFEST_PATH.exists():
        try:
            manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        except Exception:
            manifest = {}

    gpu_info: dict[str, Any] = {}
    if state == "running":
        gpu_res = _ctl_via_http("gpu_info", {}, timeout=3.0)
        if isinstance(gpu_res, dict) and gpu_res.get("ok"):
            gpu_info = gpu_res

    return {
        "docker_online": daemon_ready,
        "container": CONTAINER_NAME,
        "state": state,
        "image": IMAGE_TAG,
        "image_loaded": img_ok,
        "novnc_url": NOVNC_URL,
        "backup_archive": str(IMAGE_ARCHIVE),
        "backup_exists": backup_exists,
        "backup_mb": backup_mb,
        "backup_saved_at": manifest.get("saved_at"),
        "backup_state": _get_backup_snapshot(),
        "gpu_backend": gpu_info.get("backend") or ("wsl2-dxg-ready" if _wsl_gpu_available() else "llvmpipe"),
        "gpu_info": gpu_info,
        "workspace_dir": str(SANDBOX_WORKSPACE),
    }


def _validate_resolution(width: int, height: int) -> None:
    """Validate requested virtual desktop dimensions (supports mobile & desktop sizes)."""
    if not (360 <= width <= 2560 and 320 <= height <= 1600):
        raise ValueError("Screen resolution must be within 360x320 .. 2560x1600.")


def _validate_resources(cpus: float, memory: str) -> tuple[float, str]:
    """Validate CPU quota and Docker memory limit string."""
    if not (0.25 <= float(cpus) <= 64.0):
        raise ValueError("cpus must be between 0.25 and 64.0.")
    mem_norm = memory.strip().lower()
    if not re.fullmatch(r"\d+[mg]", mem_norm):
        raise ValueError("memory must look like '2g' or '2048m'.")
    num = int(mem_norm[:-1])
    if (mem_norm.endswith("m") and num < 512) or (mem_norm.endswith("g") and num < 1):
        raise ValueError("memory must be at least 512m or 1g.")
    return float(cpus), mem_norm


def _load_config() -> dict[str, Any]:
    """Load last saved container resolution, resource limits, mount, and GPU setting."""
    cfg: dict[str, Any] = {
        "width": DEFAULT_WIDTH,
        "height": DEFAULT_HEIGHT,
        "cpus": DEFAULT_CPUS,
        "memory": DEFAULT_MEMORY,
        "mount_path": None,
        "mount_rw": False,
        "gpu": "auto",
    }
    if CONFIG_FILE.exists():
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                w = int(loaded.get("width", cfg["width"]))
                h = int(loaded.get("height", cfg["height"]))
                _validate_resolution(w, h)
                cpus, mem = _validate_resources(float(loaded.get("cpus", cfg["cpus"])), str(loaded.get("memory", cfg["memory"])))
                cfg["width"] = w
                cfg["height"] = h
                cfg["cpus"] = cpus
                cfg["memory"] = mem
                cfg["mount_path"] = loaded.get("mount_path")
                cfg["mount_rw"] = bool(loaded.get("mount_rw", False))
                cfg["gpu"] = str(loaded.get("gpu", "auto"))
        except Exception:
            pass
    return cfg


def _save_config(
    width: int,
    height: int,
    cpus: float,
    memory: str,
    mount_path: str | None = None,
    mount_rw: bool = False,
    gpu: str = "auto",
) -> None:
    """Persist current container configuration cleanly."""
    _atomic_write_text(
        CONFIG_FILE,
        json.dumps(
            {
                "width": width,
                "height": height,
                "cpus": cpus,
                "memory": memory,
                "mount_path": mount_path,
                "mount_rw": mount_rw,
                "gpu": gpu,
            },
            indent=2,
        )
        + "\n",
    )


def _get_xrandr_bounds() -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """Return ((cur_w, cur_h), (max_w, max_h)) from DISPLAY=:1 xrandr inside container."""
    res = _run(["docker", "exec", CONTAINER_NAME, "bash", "-lc", "DISPLAY=:1 xrandr 2>&1"], timeout=8.0)
    if res.returncode != 0:
        return None, None
    out = res.stdout.decode("utf-8", "replace")
    m_cur = re.search(r"current\s+(\d+)\s*x\s*(\d+)", out)
    m_max = re.search(r"maximum\s+(\d+)\s*x\s*(\d+)", out)
    cur = (int(m_cur.group(1)), int(m_cur.group(2))) if m_cur else None
    mx = (int(m_max.group(1)), int(m_max.group(2))) if m_max else None
    return cur, mx


def _try_live_xrandr_resize(width: int, height: int) -> bool:
    """Apply live XRandR resolution change when target fits inside Xvfb framebuffer limits."""
    cur, mx = _get_xrandr_bounds()
    if cur == (width, height):
        return True
    if mx is not None and (width > mx[0] or height > mx[1]):
        return False

    mode_name = f"{width}x{height}"
    htotal = width + 96
    vtotal = height + 18
    pclk = round((htotal * vtotal * 60.0) / 1_000_000.0, 2)
    cmd = (
        f"DISPLAY=:1 xrandr --newmode '{mode_name}' {pclk} "
        f"{width} {width + 16} {width + 48} {htotal} "
        f"{height} {height + 3} {height + 8} {vtotal} -hsync +vsync 2>/dev/null || true; "
        f"DISPLAY=:1 xrandr --addmode screen '{mode_name}' 2>/dev/null || true; "
        f"DISPLAY=:1 xrandr --output screen --mode '{mode_name}'"
    )
    res = _run(["docker", "exec", CONTAINER_NAME, "bash", "-lc", cmd], timeout=8.0)
    if res.returncode != 0:
        return False
    after_cur, _ = _get_xrandr_bounds()
    return after_cur == (width, height)


def _start_new_container(
    width: int,
    height: int,
    cpus: float,
    memory: str,
    mount_path: str | None = None,
    mount_rw: bool = False,
    gpu: str = "auto",
) -> str:
    """Create and boot a fresh Whale Desktop container with optional WSL2 GPU passthrough."""
    SANDBOX_WORKSPACE.mkdir(parents=True, exist_ok=True)
    gpu_norm = gpu.strip().lower()
    if gpu_norm not in ("auto", "on", "off"):
        raise ValueError("gpu must be 'auto', 'on', or 'off'.")

    use_gpu = False
    if gpu_norm != "off":
        use_gpu = _wsl_gpu_available()
        if gpu_norm == "on" and not use_gpu:
            raise RuntimeError("GPU passthrough requested (gpu='on'), but WSL2 /dev/dxg or /usr/lib/wsl/lib/libd3d12.so is unavailable.")

    op = _op_begin(f"Starting container ({width}x{height}, gpu={'d3d12+dzn' if use_gpu else 'cpu'})...")
    if _container_state() != "missing":
        _run(["docker", "rm", "-f", CONTAINER_NAME], timeout=35.0)

    cmd = [
        "docker",
        "run",
        "-d",
        "--name",
        CONTAINER_NAME,
        "--label",
        "managed-by=whale-desktop",
        "--cpus",
        str(cpus),
        "--memory",
        memory.strip().lower(),
        "--shm-size",
        "1g",
        "--pids-limit",
        "256",
        "-p",
        f"127.0.0.1:{NOVNC_PORT}:6080",
        "-e",
        f"SCREEN_WIDTH={width}",
        "-e",
        f"SCREEN_HEIGHT={height}",
        "-e",
        f"WHALE_GPU_MODE={'on' if use_gpu else 'off'}",
        "-v",
        f"{SANDBOX_WORKSPACE}:/home/whale/workspace",
    ]
    if use_gpu:
        cmd.extend(["--device", "/dev/dxg", "-v", "/usr/lib/wsl:/usr/lib/wsl:ro"])
    if mount_path:
        host_path = Path(mount_path).resolve()
        if not host_path.exists():
            _op_finish(op, f"mount_path missing: {host_path}", ok=False)
            raise FileNotFoundError(f"mount_path does not exist: {host_path}")
        mode = "rw" if mount_rw else "ro"
        cmd.extend(["-v", f"{host_path}:/home/whale/host:{mode}"])
    cmd.append(IMAGE_TAG)

    res = _run(cmd, timeout=30.0)
    if res.returncode != 0:
        err_txt = res.stderr.decode("utf-8", "replace")
        _op_finish(op, "docker run failed.", ok=False)
        raise RuntimeError(f"docker run failed: {err_txt}")

    deadline = time.monotonic() + 25.0
    while time.monotonic() < deadline:
        try:
            _ctl("windows", timeout=4.0)
            break
        except Exception:
            time.sleep(0.5)
    else:
        _op_finish(op, "X11 desktop failed to respond in 25s.", ok=False)
        raise RuntimeError("Container started, but X11 desktop did not become responsive within 25s.")

    gpu_mode_label = "d3d12+dzn" if use_gpu else "llvmpipe"
    _op_finish(op, f"Started container ({width}x{height}, {cpus} CPU, {memory}, {gpu_mode_label})", ok=True)
    return gpu_mode_label


@mcp.tool()
def desktop_start(
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    cpus: float = DEFAULT_CPUS,
    memory: str = DEFAULT_MEMORY,
    open_console: bool = True,
    open_browser: bool = False,
    mount_path: str | None = None,
    mount_rw: bool = False,
    gpu: str = "auto",
) -> dict[str, Any]:
    """Start the isolated Docker virtual desktop with WSL2 GPU auto-passthrough and backup auto-restore."""
    _validate_resolution(width, height)
    cpus, memory_norm = _validate_resources(cpus, memory)
    gpu_norm = gpu.strip().lower()

    with _LIFECYCLE_LOCK:
        prev_cfg = _load_config()
        daemon_action = _ensure_docker_ready()
        image_source = _ensure_image()
        _save_config(width, height, cpus, memory_norm, mount_path, mount_rw, gpu_norm)

        current = _container_state()
        if current == "paused":
            _run(["docker", "unpause", CONTAINER_NAME], timeout=10.0)
            current = _container_state()

        need_recreate = (
            current != "running"
            or prev_cfg.get("cpus") != cpus
            or prev_cfg.get("memory") != memory_norm
            or prev_cfg.get("mount_path") != mount_path
            or prev_cfg.get("mount_rw") != mount_rw
            or prev_cfg.get("gpu") != gpu_norm
        )

        if not need_recreate:
            cur_dim, _ = _get_xrandr_bounds()
            if cur_dim != (width, height):
                if _try_live_xrandr_resize(width, height):
                    _log_activity(f"Resized running container live -> {width}x{height}")
                else:
                    _start_new_container(width, height, cpus, memory_norm, mount_path, mount_rw, gpu_norm)
            else:
                _log_activity("desktop_start requested (already running)")
        else:
            _start_new_container(width, height, cpus, memory_norm, mount_path, mount_rw, gpu_norm)

    hud_opened = _launch_hud_window(force=False) if open_console else False
    if open_browser:
        _open_host_webview(NOVNC_URL, stream_mode=True)

    gpu_res = _ctl_via_http("gpu_info", {}, timeout=8.0) or {}
    return {
        "ok": True,
        "docker_daemon": daemon_action,
        "image_source": image_source,
        "container": CONTAINER_NAME,
        "state": _container_state(),
        "resolution": f"{width}x{height}",
        "gpu_backend": gpu_res.get("backend", "unknown"),
        "gl_renderer": gpu_res.get("gl_renderer", ""),
        "vk_device": gpu_res.get("vk_device", ""),
        "novnc_url": NOVNC_URL,
        "hud_window_launched": hud_opened,
        "workspace_dir": str(SANDBOX_WORKSPACE),
    }


@mcp.tool()
def desktop_resize(width: int, height: int) -> dict[str, Any]:
    """Resize the running Whale Desktop display (live via XRandR; preserves mounts & GPU if restarted)."""
    _validate_resolution(width, height)
    with _LIFECYCLE_LOCK:
        cfg = _load_config()
        _save_config(width, height, cfg["cpus"], cfg["memory"], cfg["mount_path"], cfg["mount_rw"], cfg["gpu"])
        if _container_state() != "running":
            pass_res = None
        elif _try_live_xrandr_resize(width, height):
            _log_activity(f"Live resized -> {width}x{height}")
            return {"ok": True, "mode": "xrandr_live", "resolution": f"{width}x{height}"}
        else:
            _start_new_container(width, height, cfg["cpus"], cfg["memory"], cfg["mount_path"], cfg["mount_rw"], cfg["gpu"])
            return {"ok": True, "mode": "container_recreated", "resolution": f"{width}x{height}"}
    if pass_res is None:
        return desktop_start(
            width=width,
            height=height,
            cpus=cfg["cpus"],
            memory=cfg["memory"],
            open_console=False,
            mount_path=cfg["mount_path"],
            mount_rw=cfg["mount_rw"],
            gpu=cfg["gpu"],
        )
    return {"ok": True}


@mcp.tool()
def desktop_stop(remove: bool = True) -> dict[str, Any]:
    """Stop (and optionally remove) the running Whale Desktop container."""
    with _LIFECYCLE_LOCK:
        if not _docker_ok():
            return {"ok": True, "state": "docker_offline"}
        state = _container_state()
        if state == "missing":
            return {"ok": True, "state": "already_removed"}
        if remove:
            _run(["docker", "rm", "-f", CONTAINER_NAME], timeout=35.0)
            _log_activity("Container stopped and removed.")
            return {"ok": True, "state": "removed"}
        _run(["docker", "stop", CONTAINER_NAME], timeout=35.0)
        _log_activity("Container stopped.")
        return {"ok": True, "state": "stopped"}


@mcp.tool()
def desktop_console(open_novnc_browser: bool = False, force: bool = False) -> dict[str, Any]:
    """Launch or pop open the visible Whale CMD Status HUD console window on Windows."""
    launched = _launch_hud_window(force=force)
    if open_novnc_browser:
        _open_host_webview(NOVNC_URL, stream_mode=True)
    _log_activity("Opened Whale CMD HUD window." if launched else "Whale CMD HUD already running.")
    return {"ok": True, "hud_launched": launched, "novnc_url": NOVNC_URL}


def _decode_and_attach_image(out: list[Image | TextContent], b64_data: str, mime: str) -> None:
    fmt = mime.split("/", 1)[-1].lower() if "/" in mime else "png"
    if fmt == "jpg":
        fmt = "jpeg"
    out.append(Image(data=base64.b64decode(b64_data), format=fmt))


@mcp.tool()
def desktop_screenshot(
    roi: list[int] | None = None,
    max_width: int | None = None,
    format: str = "png",
    quality: int = 90,
) -> list[Image | TextContent]:
    """Capture the virtual desktop screen (optionally cropped to ROI, downscaled, or encoded as jpeg/webp)."""
    op = _op_begin("Capturing screenshot...")
    try:
        data = _ctl(
            "screenshot",
            {"roi": roi, "max_width": max_width, "format": format, "quality": quality},
            timeout=15.0,
        )
        _op_finish(op, f"screenshot ({data['geometry']}, mouse={data['mouse']})", ok=True)
    except Exception as exc:
        _op_finish(op, f"screenshot failed: {exc}", ok=False)
        raise
    meta = {
        "geometry": data["geometry"],
        "mouse": data["mouse"],
        "bytes": data["bytes"],
        "format": data.get("format", format),
        "novnc_url": NOVNC_URL,
    }
    if "roi" in data:
        meta["roi"] = data["roi"]
    out: list[Image | TextContent] = []
    _decode_and_attach_image(out, data["image_b64"], data.get("mime", "image/png"))
    out.append(TextContent(type="text", text=json.dumps(meta)))
    return out


@mcp.tool()
def desktop_click(x: int, y: int, button: str = "left", clicks: int = 1, smooth: bool = True) -> dict[str, Any]:
    """Glide mouse to pixel (x, y) inside the virtual desktop and click (1=single, 2=double)."""
    res = _ctl("click", {"x": x, "y": y, "button": button, "clicks": clicks, "smooth": smooth})
    _log_activity(f"click ({x}, {y}) btn={button} x{clicks}")
    return res


@mcp.tool()
def desktop_move(x: int, y: int, smooth: bool = True) -> dict[str, Any]:
    """Move mouse cursor to pixel (x, y) inside the virtual desktop."""
    res = _ctl("move", {"x": x, "y": y, "smooth": smooth})
    _log_activity(f"move ({x}, {y})")
    return res


@mcp.tool()
def desktop_drag(
    x1: int, y1: int, x2: int, y2: int, button: str = "left", duration_ms: int = 240
) -> dict[str, Any]:
    """Smoothly press and drag across intermediate pixels from (x1, y1) to (x2, y2)."""
    res = _ctl("drag", {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "button": button, "duration_ms": duration_ms})
    _log_activity(f"drag ({x1},{y1}) -> ({x2},{y2})")
    return res


@mcp.tool()
def desktop_scroll(
    direction: str = "down",
    clicks: int = 3,
    x: int | None = None,
    y: int | None = None,
) -> dict[str, Any]:
    """Scroll up/down/left/right at optional pixel coordinates (x, y)."""
    res = _ctl("scroll", {"direction": direction, "clicks": clicks, "x": x, "y": y})
    _log_activity(f"scroll {direction} x{clicks}" + (f" at ({x},{y})" if x is not None else ""))
    return res


@mcp.tool()
def desktop_type(text: str, enter: bool = False) -> dict[str, Any]:
    """Type UTF-8 text (English, Thai, URLs, code) into the currently focused window."""
    res = _ctl("type", {"text": text, "enter": enter}, timeout=35.0)
    preview = text.replace("\n", " ")[:36]
    _log_activity(f'type "{preview}" (enter={enter})')
    return res


@mcp.tool()
def desktop_key(combo: str) -> dict[str, Any]:
    """Send a keyboard key or shortcut combination (e.g. 'Return', 'Escape', 'Tab', 'ctrl+l', 'alt+F4')."""
    res = _ctl("key", {"combo": combo})
    _log_activity(f"key {combo}")
    return res


@mcp.tool()
def desktop_key_hold(key: str, duration_ms: int = 400) -> dict[str, Any]:
    """Hold a key down for duration_ms milliseconds then release cleanly (useful for games, sliders, selection)."""
    op = _op_begin(f"key_hold {key} ({duration_ms}ms)...")
    try:
        res = _ctl("key_hold", {"key": key, "duration_ms": duration_ms}, timeout=max(10.0, duration_ms / 1000.0 + 5.0))
        _op_finish(op, f"key_hold {key} ({duration_ms}ms)", ok=True)
        return res
    except Exception as exc:
        _op_finish(op, f"key_hold failed: {exc}", ok=False)
        raise


@mcp.tool()
def desktop_clipboard_get() -> dict[str, Any]:
    """Read current UTF-8 text from the X11 clipboard inside Whale Desktop."""
    res = _ctl("clipboard_get", timeout=8.0)
    _log_activity(f"clipboard_get ({res.get('chars', 0)} chars)")
    return res


@mcp.tool()
def desktop_clipboard_set(text: str) -> dict[str, Any]:
    """Write UTF-8 text directly into the X11 clipboard inside Whale Desktop."""
    res = _ctl("clipboard_set", {"text": text}, timeout=8.0)
    _log_activity(f"clipboard_set ({len(text)} chars)")
    return res


@mcp.tool()
def desktop_inspect_ui(
    include_ocr: bool = True,
    annotate_image: bool = True,
    max_elements: int = 70,
) -> list[Image | TextContent]:
    """Extract clickable AT-SPI UI controls + Thai/English OCR targets with Set-of-Mark (#N) overlay image."""
    op = _op_begin("Inspecting UI tree + OCR...")
    try:
        data = _ctl(
            "inspect_ui",
            {"include_ocr": include_ocr, "annotate_image": annotate_image, "max_elements": max_elements},
            timeout=25.0,
        )
        _op_finish(op, f"inspect_ui (atspi={data.get('atspi_count', 0)}, ocr={data.get('ocr_count', 0)})", ok=True)
    except Exception as exc:
        _op_finish(op, f"inspect_ui failed: {exc}", ok=False)
        raise
    raw_png = base64.b64decode(data["image_b64"])
    meta = {
        "geometry": data["geometry"],
        "mouse": data["mouse"],
        "active_window": data.get("active_window", ""),
        "windows": data.get("windows", []),
        "atspi_count": data.get("atspi_count", 0),
        "ocr_count": data.get("ocr_count", 0),
        "elements": data.get("elements", []),
    }
    return [
        Image(data=raw_png, format="png"),
        TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)),
    ]


@mcp.tool()
def desktop_click_text(
    query: str,
    button: str = "left",
    clicks: int = 1,
    match_index: int = 0,
    smooth: bool = True,
) -> dict[str, Any]:
    """Locate a visible button or text label via AT-SPI + Thai/English OCR and click its exact center."""
    res = _ctl(
        "click_text",
        {
            "query": query,
            "button": button,
            "clicks": clicks,
            "match_index": match_index,
            "smooth": smooth,
        },
        timeout=25.0,
    )
    _log_activity(f'click_text "{query}" -> {res.get("x")},{res.get("y")}')
    return res


@mcp.tool()
def desktop_wait_stable(timeout_sec: float = 4.0, stable_ms: int = 300) -> list[Image | TextContent]:
    """Wait until screen animations/loading settle for stable_ms, then return a fresh PNG screenshot."""
    op = _op_begin("Waiting for screen stability...")
    try:
        data = _ctl(
            "wait_stable",
            {"timeout_sec": timeout_sec, "stable_ms": stable_ms, "return_screenshot": True},
            timeout=max(10.0, timeout_sec + 5.0),
        )
        _op_finish(op, f"wait_stable settled={data.get('settled')}", ok=True)
    except Exception as exc:
        _op_finish(op, f"wait_stable failed: {exc}", ok=False)
        raise
    raw_png = base64.b64decode(data["image_b64"])
    meta = {
        "geometry": data["geometry"],
        "mouse": data["mouse"],
        "settled": data.get("settled", True),
        "bytes": data["bytes"],
    }
    return [
        Image(data=raw_png, format="png"),
        TextContent(type="text", text=json.dumps(meta)),
    ]


@mcp.tool()
def desktop_act(
    steps: list[dict[str, Any]],
    wait_after_ms: int = 200,
    return_screenshot: bool = True,
    capture_mode: str = "single",
    roi: list[int] | None = None,
    max_width: int | None = None,
    format: str = "png",
) -> list[Image | TextContent]:
    """Execute a multi-step GUI batch and return single screenshot, temporal filmstrip, or burst frames."""
    op = _op_begin(f"Executing batch ({len(steps)} steps)...")
    try:
        data = _ctl(
            "act",
            {
                "steps": steps,
                "wait_after_ms": wait_after_ms,
                "return_screenshot": return_screenshot,
                "capture_mode": capture_mode,
                "roi": roi,
                "max_width": max_width,
                "format": format,
            },
            timeout=45.0,
        )
        _op_finish(op, f"act x{data.get('steps_executed', 0)} changed={data.get('screen_changed')}", ok=True)
    except Exception as exc:
        _op_finish(op, f"act failed: {exc}", ok=False)
        raise
    meta = {
        "ok": True,
        "steps_executed": data.get("steps_executed", 0),
        "screen_changed": data.get("screen_changed", False),
        "changed_pct": data.get("changed_pct", 0.0),
        "changed_bbox": data.get("changed_bbox"),
        "capture_mode": data.get("capture_mode", capture_mode),
        "geometry": data.get("geometry"),
        "mouse": data.get("mouse"),
        "active_window": data.get("active_window", ""),
        "timeline": data.get("timeline"),
        "results": data.get("results", []),
    }
    out: list[Image | TextContent] = []
    if return_screenshot:
        if isinstance(data.get("burst_frames"), list):
            for frame in data["burst_frames"]:
                _decode_and_attach_image(out, frame["image_b64"], frame.get("mime", "image/jpeg"))
        elif data.get("image_b64"):
            _decode_and_attach_image(out, data["image_b64"], data.get("mime", "image/png"))
    out.append(TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)))
    return out


@mcp.tool()
def desktop_clip(
    window_sec: float = 2.0,
    max_frames: int = 6,
    mode: str = "filmstrip",
    record_sec: float = 0.0,
    roi: list[int] | None = None,
    format: str = "jpeg",
) -> list[Image | TextContent]:
    """Return a labeled temporal Filmstrip or multi-frame Burst from the ring buffer (or live capture)."""
    op = _op_begin(f"Sampling {mode} clip ({max_frames} frames)...")
    try:
        data = _ctl(
            "clip",
            {
                "window_sec": window_sec,
                "max_frames": max_frames,
                "mode": mode,
                "record_sec": record_sec,
                "roi": roi,
                "format": format,
            },
            timeout=25.0,
        )
        _op_finish(op, f"clip {mode} ({data.get('frame_count', 0)} frames)", ok=True)
    except Exception as exc:
        _op_finish(op, f"clip failed: {exc}", ok=False)
        raise

    out: list[Image | TextContent] = []
    if data.get("mode") == "burst":
        for frame in data.get("frames", []):
            _decode_and_attach_image(out, frame["image_b64"], frame.get("mime", "image/jpeg"))
    elif data.get("image_b64"):
        _decode_and_attach_image(out, data["image_b64"], data.get("mime", "image/jpeg"))

    meta = {k: v for k, v in data.items() if k not in ("image_b64", "frames")}
    out.append(TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)))
    return out


@mcp.tool()
def desktop_wait_for(
    condition: str = "roi_change",
    roi: list[int] | None = None,
    text: str = "",
    target_rgb: list[int] | None = None,
    tolerance: int = 24,
    threshold_pct: float = 1.5,
    timeout_sec: float = 5.0,
    return_mode: str = "filmstrip",
) -> list[Image | TextContent]:
    """60Hz in-container reflex watcher returning immediately with filmstrip once condition triggers."""
    op = _op_begin(f"60Hz wait_for ({condition})...")
    try:
        data = _ctl(
            "wait_for",
            {
                "condition": condition,
                "roi": roi,
                "text": text,
                "target_rgb": target_rgb,
                "tolerance": tolerance,
                "threshold_pct": threshold_pct,
                "timeout_sec": timeout_sec,
                "return_mode": return_mode,
            },
            timeout=max(10.0, timeout_sec + 5.0),
        )
        _op_finish(op, f"wait_for {condition} triggered={data.get('triggered')} ({data.get('elapsed_ms')}ms)", ok=True)
    except Exception as exc:
        _op_finish(op, f"wait_for failed: {exc}", ok=False)
        raise

    out: list[Image | TextContent] = []
    if data.get("image_b64"):
        _decode_and_attach_image(out, data["image_b64"], data.get("mime", "image/jpeg"))
    meta = {k: v for k, v in data.items() if k != "image_b64"}
    out.append(TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)))
    return out


@mcp.tool()
def desktop_hold_until(
    key: str,
    condition: str = "roi_change",
    roi: list[int] | None = None,
    text: str = "",
    target_rgb: list[int] | None = None,
    tolerance: int = 24,
    threshold_pct: float = 2.0,
    max_duration_ms: int = 4000,
    return_mode: str = "filmstrip",
) -> list[Image | TextContent]:
    """Hold key while watching screen at 60Hz, releasing immediately when condition fires."""
    op = _op_begin(f"60Hz hold_until {key} ({condition})...")
    try:
        data = _ctl(
            "hold_until",
            {
                "key": key,
                "condition": condition,
                "roi": roi,
                "text": text,
                "target_rgb": target_rgb,
                "tolerance": tolerance,
                "threshold_pct": threshold_pct,
                "max_duration_ms": max_duration_ms,
                "return_mode": return_mode,
            },
            timeout=max(10.0, max_duration_ms / 1000.0 + 5.0),
        )
        _op_finish(op, f"hold_until {key} held={data.get('held_ms')}ms triggered={data.get('triggered')}", ok=True)
    except Exception as exc:
        _op_finish(op, f"hold_until failed: {exc}", ok=False)
        raise

    out: list[Image | TextContent] = []
    if data.get("image_b64"):
        _decode_and_attach_image(out, data["image_b64"], data.get("mime", "image/jpeg"))
    meta = {k: v for k, v in data.items() if k != "image_b64"}
    out.append(TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)))
    return out


@mcp.tool()
def desktop_read_rois(rois: list[dict[str, Any]]) -> dict[str, Any]:
    """Read structured OCR text from small pinned HUD ROIs (e.g. score/FPS/velocity counters)."""
    res = _ctl("read_rois", {"rois": rois}, timeout=15.0)
    _log_activity(f"read_rois x{len(rois)}")
    return res


@mcp.tool()
def desktop_record_clip(
    duration_sec: float = 3.0,
    fps: int = 20,
    filename: str = "",
    roi: list[int] | None = None,
) -> dict[str, Any]:
    """Record a short H.264 .mp4 clip into workspace/clips/ so the agent can watch motion via read_file."""
    op = _op_begin(f"Recording {duration_sec:.1f}s MP4 clip @ {fps} FPS...")
    try:
        data = _ctl(
            "record_clip",
            {"duration_sec": duration_sec, "fps": fps, "filename": filename, "roi": roi},
            timeout=max(20.0, duration_sec + 25.0),
        )
        host_path = SANDBOX_WORKSPACE / str(data["workspace_rel"])
        _op_finish(op, f"Clip saved: {host_path.name} ({data.get('frames')} frames)", ok=True)
        return {**data, "host_path": str(host_path)}
    except Exception as exc:
        _op_finish(op, f"record_clip failed: {exc}", ok=False)
        raise


@mcp.tool()
def desktop_gpu_info() -> dict[str, Any]:
    """Inspect live OpenGL (Mesa D3D12) and Vulkan (Mesa Dozen dzn) GPU acceleration inside container."""
    return _ctl("gpu_info", {}, timeout=12.0)


@mcp.tool()
def desktop_install_chromium() -> dict[str, Any]:
    """Optional Option-A helper: install Chromium inside running container for heavy WebGL2/WebGPU apps."""
    op = _op_begin("Installing Chromium inside container...")
    cmd = (
        "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends chromium "
        "&& apt-get clean && rm -rf /var/lib/apt/lists/* "
        "&& printf '#!/bin/sh\\nexec /usr/bin/chromium --no-sandbox --disable-dev-shm-usage "
        "--use-gl=angle --use-angle=gl --enable-gpu --ignore-gpu-blocklist \"$@\"\\n' > /usr/local/bin/chromium-gpu "
        "&& chmod +x /usr/local/bin/chromium-gpu && chromium --version"
    )
    res = desktop_exec(cmd, as_root=True, timeout_sec=300)
    _op_finish(op, "Chromium installed (/usr/local/bin/chromium-gpu)." if res["ok"] else "Chromium install failed.", ok=bool(res["ok"]))
    return res


@mcp.tool()
def desktop_open_app(command: str) -> dict[str, Any]:
    """Launch a graphical application on the virtual display (e.g. 'whale-webview https://example.com', 'xfce4-terminal', 'mousepad')."""
    op = _op_begin(f"open_app: {command[:50]}")
    try:
        res = _ctl("open_app", {"command": command})
        _op_finish(op, f"open_app: {command[:50]}", ok=True)
        return res
    except Exception as exc:
        _op_finish(op, f"open_app failed: {exc}", ok=False)
        raise


@mcp.tool()
def desktop_windows() -> dict[str, Any]:
    """List open GUI windows inside the virtual desktop with their coordinates and sizes."""
    return _ctl("windows")


@mcp.tool()
def desktop_exec(command: str, as_root: bool = False, timeout_sec: int = 120) -> dict[str, Any]:
    """Run a shell command inside the Whale Desktop container (set as_root=True to apt-get install new apps)."""
    if _container_state() != "running":
        raise RuntimeError("Whale Desktop container is not running.")
    op = _op_begin(f"exec{'(root)' if as_root else ''}: {command[:40]}...")
    cmd = ["docker", "exec"]
    if as_root:
        cmd.extend(["-u", "0"])
    cmd.extend([CONTAINER_NAME, "/bin/bash", "-lc", command])
    res = _run(cmd, timeout=float(max(5, min(timeout_sec, 600))))
    _op_finish(op, f"exec{'(root)' if as_root else ''}: {command[:45]} -> rc={res.returncode}", ok=res.returncode == 0)
    return {
        "ok": res.returncode == 0,
        "returncode": res.returncode,
        "stdout": res.stdout.decode("utf-8", "replace")[-6000:],
        "stderr": res.stderr.decode("utf-8", "replace")[-3000:],
    }


def _execute_save_image(*, pause: bool) -> dict[str, Any]:
    """Commit container image and export compressed backup archive synchronously under _LIFECYCLE_LOCK."""
    if not _LIFECYCLE_LOCK.acquire(timeout=1.0):
        raise RuntimeError("Another container lifecycle operation is currently in progress.")
    op = _op_begin(f"Committing {CONTAINER_NAME} -> {IMAGE_TAG} (pause={pause})...")
    try:
        with _BACKUP_STATE_LOCK:
            _BACKUP_STATE.update(
                {
                    "running": True,
                    "stage": "committing",
                    "progress": 20,
                    "error": None,
                    "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "finished_at": None,
                }
            )
        _ensure_docker_ready()
        state = _container_state()
        committed = False
        if state in ("running", "paused"):
            commit_cmd = ["docker", "commit"]
            if not pause:
                commit_cmd.append("--pause=false")
            commit_cmd.extend([CONTAINER_NAME, IMAGE_TAG])
            res = _run(commit_cmd, timeout=180.0)
            if res.returncode != 0:
                raise RuntimeError(f"docker commit failed: {res.stderr.decode('utf-8', 'replace')}")
            committed = True
            _op_finish(op, f"Committed {IMAGE_TAG} (--pause={'true' if pause else 'false'}).", ok=True)
        elif _image_exists():
            _op_finish(op, f"Using existing image {IMAGE_TAG} for export.", ok=True)
        else:
            raise RuntimeError("Neither a running container nor an image exists to save.")

        with _BACKUP_STATE_LOCK:
            _BACKUP_STATE.update({"stage": "exporting", "progress": 60})
        manifest = _export_image_archive()

        with _BACKUP_STATE_LOCK:
            _BACKUP_STATE.update(
                {
                    "running": False,
                    "stage": "done",
                    "progress": 100,
                    "error": None,
                    "manifest": manifest,
                    "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
            )
        return {
            "ok": True,
            "committed_running_container": committed,
            "pause_during_commit": pause,
            "archive_path": str(IMAGE_ARCHIVE),
            **manifest,
        }
    except Exception as exc:
        _op_finish(op, f"Save Backup failed: {exc}", ok=False)
        with _BACKUP_STATE_LOCK:
            _BACKUP_STATE.update(
                {
                    "running": False,
                    "stage": "error",
                    "progress": 0,
                    "error": str(exc),
                    "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
            )
        raise
    finally:
        _LIFECYCLE_LOCK.release()


def _start_async_backup(*, pause: bool = False) -> dict[str, Any]:
    """Launch backup in a background thread so UI button never blocks or times out at 60s."""
    with _BACKUP_STATE_LOCK:
        if _BACKUP_STATE.get("running"):
            return {"already_running": True, **dict(_BACKUP_STATE)}
        _BACKUP_STATE.update(
            {
                "running": True,
                "stage": "queued",
                "progress": 5,
                "error": None,
                "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "finished_at": None,
            }
        )

    def _worker() -> None:
        try:
            _execute_save_image(pause=pause)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()
    return _get_backup_snapshot()


@mcp.tool()
def desktop_save_image(pause: bool = False, wait: bool = True) -> dict[str, Any]:
    """Commit container to whale-desktop:v1.1 and export offline archive (non-freezing by default)."""
    if not wait:
        return {"ok": True, "async": True, "backup_state": _start_async_backup(pause=pause)}
    return _execute_save_image(pause=pause)


@mcp.tool()
def desktop_restore_image() -> dict[str, Any]:
    """Force-restore whale-desktop:v1.1 into Docker from the plugin's offline backup archive."""
    with _LIFECYCLE_LOCK:
        _ensure_docker_ready()
        info = _restore_image_archive()
        return {"ok": True, "image": IMAGE_TAG, "archive_path": str(IMAGE_ARCHIVE), **info}


def _parse_png_geometry(raw_png: bytes) -> str | None:
    """Extract WxH directly from the PNG IHDR chunk without extra container subprocesses."""
    if len(raw_png) >= 24 and raw_png[:8] == b"\x89PNG\r\n\x1a\n" and raw_png[12:16] == b"IHDR":
        w, h = struct.unpack(">II", raw_png[16:24])
        return f"{w}x{h}"
    return None


def _fast_screenshot_png() -> tuple[bytes, str] | None:
    """Fetch true lossless PNG frame via in-container HTTP localhost X11 cache (falling back to scrot)."""
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{NOVNC_PORT}/frame.png")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            raw = resp.read()
            geom = resp.headers.get("X-Whale-Geometry") or f"{DEFAULT_WIDTH}x{DEFAULT_HEIGHT}"
            if raw:
                return raw, geom
    except Exception:
        pass

    res = _run(
        [
            "docker",
            "exec",
            CONTAINER_NAME,
            "bash",
            "-lc",
            "DISPLAY=:1 scrot -p -o /dev/shm/.whale_poll.png && cat /dev/shm/.whale_poll.png",
        ],
        timeout=8.0,
    )
    if res.returncode != 0 or not res.stdout:
        return None
    raw_png = res.stdout
    geom = _parse_png_geometry(raw_png)
    if geom is None:
        return None
    return raw_png, geom


def _collect_viewer_state(*, with_screen: bool = True) -> dict[str, Any]:
    """Collect state, active ops, GPU info, backup progress, and screen frame for Whale Screen."""
    ops = _read_recent_ops()
    logs = [f"[{item['ts']}] {item['text']}" for item in ops]

    backup_exists = IMAGE_ARCHIVE.exists()
    backup_mb = round(IMAGE_ARCHIVE.stat().st_size / (1024 * 1024), 2) if backup_exists else 0.0
    backup_state = _get_backup_snapshot()

    daemon_ready = _docker_ok()
    state = _container_state() if daemon_ready else "docker_offline"
    running = state == "running"

    payload: dict[str, Any] = {
        "running": running,
        "docker_online": daemon_ready,
        "container": CONTAINER_NAME,
        "state": state,
        "novnc_url": NOVNC_URL,
        "backup_exists": backup_exists,
        "backup_mb": backup_mb,
        "backup_state": backup_state,
        "active_ops": ops,
        "logs": logs,
    }

    if running:
        gpu_res = _ctl_via_http("gpu_info", {}, timeout=1.5)
        if isinstance(gpu_res, dict) and gpu_res.get("ok"):
            payload["gpu_backend"] = gpu_res.get("backend", "llvmpipe")
            payload["gl_renderer"] = gpu_res.get("gl_renderer", "")
            payload["vk_device"] = gpu_res.get("vk_device", "")

    if with_screen and running:
        try:
            fast = _fast_screenshot_png()
            if fast is not None:
                raw_bytes, geom = fast
                payload["geometry"] = geom
                if len(raw_bytes) > 1_200_000:
                    import io
                    from PIL import Image as PilImage

                    buf = io.BytesIO()
                    PilImage.open(io.BytesIO(raw_bytes)).convert("RGB").save(
                        buf, format="JPEG", quality=94, subsampling=0
                    )
                    payload["image_mime"] = "image/jpeg"
                    payload["image_b64"] = base64.b64encode(buf.getvalue()).decode("ascii")
                else:
                    payload["image_mime"] = "image/png"
                    payload["image_b64"] = base64.b64encode(raw_bytes).decode("ascii")
                return payload
        except Exception as exc:
            payload["error"] = str(exc)

    return payload


@mcp.resource(
    VIEWER_URI,
    name="Whale Desktop Viewer",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False, "csp": VIEWER_CSP}},
)
def viewer_resource() -> str:
    """Serve the bundled interactive Whale Screen MCP App HTML."""
    return VIEWER_HTML_PATH.read_text(encoding="utf-8")


@mcp.tool(title="Whale Screen", meta=PANE_META)
def desktop_viewer() -> dict[str, Any]:
    """Open the interactive Whale Screen live viewer pane inside Antigravity."""
    return _collect_viewer_state(with_screen=True)


@mcp.tool(meta=APP_ONLY_META)
def app_poll_screen() -> dict[str, Any]:
    """Refresh live Whale Desktop screen frame and telemetry for the MCP App UI."""
    return _collect_viewer_state(with_screen=True)


@mcp.tool(meta=APP_ONLY_META)
def app_click(x: int, y: int, button: str = "left", clicks: int = 1) -> dict[str, Any]:
    """Handle direct mouse click from the Whale Screen viewer and return updated frame."""
    desktop_click(x=x, y=y, button=button, clicks=clicks)
    time.sleep(0.12)
    return _collect_viewer_state(with_screen=True)


@mcp.tool(meta=APP_ONLY_META)
def app_drag(x1: int, y1: int, x2: int, y2: int, button: str = "left") -> dict[str, Any]:
    """Handle direct pointer drag from the Whale Screen canvas."""
    desktop_drag(x1=x1, y1=y1, x2=x2, y2=y2, button=button)
    time.sleep(0.12)
    return _collect_viewer_state(with_screen=True)


@mcp.tool(meta=APP_ONLY_META)
def app_scroll(direction: str = "down", clicks: int = 3, x: int | None = None, y: int | None = None) -> dict[str, Any]:
    """Handle mouse wheel scroll from the Whale Screen canvas."""
    desktop_scroll(direction=direction, clicks=clicks, x=x, y=y)
    time.sleep(0.08)
    return _collect_viewer_state(with_screen=True)


@mcp.tool(meta=APP_ONLY_META)
def app_key(combo: str) -> dict[str, Any]:
    """Forward captured key combo from Whale Screen directly into container."""
    desktop_key(combo=combo)
    time.sleep(0.08)
    return _collect_viewer_state(with_screen=True)


@mcp.tool(meta=APP_ONLY_META)
def app_type(text: str, enter: bool = True) -> dict[str, Any]:
    """Handle quick text input from the Whale Screen viewer and return updated frame."""
    desktop_type(text=text, enter=enter)
    time.sleep(0.12)
    return _collect_viewer_state(with_screen=True)


@mcp.tool(meta=APP_ONLY_META)
def app_resize(width: int, height: int) -> dict[str, Any]:
    """Resize the desktop display from the Whale Screen toolbar."""
    desktop_resize(width=width, height=height)
    time.sleep(0.12)
    return _collect_viewer_state(with_screen=True)


@mcp.tool(meta=APP_ONLY_META)
def app_control(op: str) -> dict[str, Any]:
    """Handle start/stop/console/open_webview/save_image/install_chromium from Whale Screen."""
    if op == "start":
        cfg = _load_config()
        desktop_start(
            width=cfg["width"],
            height=cfg["height"],
            cpus=cfg["cpus"],
            memory=cfg["memory"],
            open_console=True,
            open_browser=False,
            mount_path=cfg["mount_path"],
            mount_rw=cfg["mount_rw"],
            gpu=cfg["gpu"],
        )
    elif op == "stop":
        desktop_stop(remove=True)
    elif op == "console":
        desktop_console(open_novnc_browser=False, force=False)
    elif op == "open_webview":
        _open_host_webview(NOVNC_URL, stream_mode=True)
        _log_activity("Opened Live View (pywebview + FSR).")
    elif op == "save_image":
        # Non-blocking async backup with --pause=false so UI never stalls or freezes container
        _start_async_backup(pause=False)
    elif op == "install_chromium":
        threading.Thread(target=desktop_install_chromium, daemon=True).start()
    else:
        raise ValueError(f"Unsupported app_control op: {op}")
    return _collect_viewer_state(with_screen=True)


if __name__ == "__main__":
    mcp.run()
