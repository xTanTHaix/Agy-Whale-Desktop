"""Whale Desktop live console status HUD for Windows.

Displays a Docker-whale ASCII banner, non-blocking real-time container/GPU &
backup status, noVNC URL, and live action logs with an 85ms TrueColor pixel
glow spinner for active operations transitioning to emerald checkmark on finish.
"""

from __future__ import annotations

import ctypes
import json
import msvcrt
import os
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = PLUGIN_ROOT / "images" / "manifest.json"
IMAGE_ARCHIVE = PLUGIN_ROOT / "images" / "whale-desktop-v1.1.tar.gz"
DEFAULT_DATA_DIR = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "whale-desktop"
DATA_DIR = Path(os.environ.get("WHALE_DESKTOP_DATA") or DEFAULT_DATA_DIR)
ACTIVITY_LOG = DATA_DIR / "activity.log"
ACTIVE_OPS_FILE = DATA_DIR / "active_ops.json"

CONTAINER_NAME = os.environ.get("WHALE_DESKTOP_CONTAINER", "whale-desktop")
IMAGE_TAG = os.environ.get("WHALE_DESKTOP_IMAGE", "whale-desktop:v1.1")
NOVNC_PORT = int(os.environ.get("WHALE_DESKTOP_NOVNC_PORT", "16080"))
NOVNC_URL = f"http://127.0.0.1:{NOVNC_PORT}/vnc.html?autoconnect=1&resize=off"

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
CYAN = "\x1b[96m"
BLUE = "\x1b[94m"
GREEN = "\x1b[92m"
YELLOW = "\x1b[93m"
RED = "\x1b[91m"
WHITE = "\x1b[97m"

# 2-cell wide Braille pixel circle frames + TrueColor cyan-blue neon glow palette (85ms per step)
SPINNER_FRAMES = ["⠋⠙", "⠙⠹", "⠹⠸", "⠸⠼", "⠼⠴", "⠴⠦", "⠦⠧", "⠧⠇", "⠇⠏", "⠏⠋"]
SPINNER_GLOW = [
    "\x1b[38;2;34;211;238m",   # Bright Neon Cyan
    "\x1b[38;2;56;189;248m",   # Sky Glow
    "\x1b[38;2;96;165;250m",   # Electric Blue
    "\x1b[38;2;125;211;252m",  # Ice Highlight
    "\x1b[38;2;34;211;238m",
    "\x1b[38;2;14;165;233m",
    "\x1b[38;2;56;189;248m",
    "\x1b[38;2;103;232;249m",
    "\x1b[38;2;34;211;238m",
    "\x1b[38;2;56;189;248m",
]
DONE_BADGE = "\x1b[38;2;74;222;128m✓ \x1b[0m"
ERR_BADGE = "\x1b[38;2;248;113;113m✕ \x1b[0m"

WHALE_ART = rf"""{CYAN}{BOLD}
                    ##         .
              ## ## ##        ==
           ## ## ## ##       ===
       /\"\"\"\"\"\"\"\"\"\"\"\"\"\"\"\"\"___/ ===
  ~~~ {{  ~~ ~~~~ ~~~ ~~~~ ~~ ~ /  ===- ~~~
       \______ o           __/
         \    \         __/
          \____\_______/      {WHITE}WHALE DESKTOP v1.1{CYAN} (GPU + FSR + noVNC)
{RESET}"""


def configure_utf8_console() -> None:
    """Force UTF-8 stdout/stderr and enable VT100 ANSI escapes on Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleOutputCP(65001)
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        kernel32.SetConsoleTitleW("Whale Desktop HUD - Docker Sandbox Monitor")
    except Exception:
        pass


def run_docker(args: list[str], timeout: float = 4.0) -> tuple[int, str]:
    """Run a quick docker CLI query suppressing console popups."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=flags,
        )
        return res.returncode, res.stdout.strip()
    except Exception as exc:
        return 1, str(exc)


def collect_docker_snapshot() -> dict[str, str]:
    """Gather current Docker daemon, container, GPU, and backup archive state."""
    rc_info, _ = run_docker(["info", "--format", "{{.ServerVersion}}"])
    daemon_ok = rc_info == 0

    container_state = "STOPPED"
    uptime = "-"
    cpu_mem = "-"
    gpu_mode = "-"
    image_present = False

    if daemon_ok:
        rc_img, _ = run_docker(["image", "inspect", IMAGE_TAG, "--format", "{{.Id}}"])
        image_present = rc_img == 0

        rc_ps, ps_out = run_docker(
            ["ps", "-a", "--filter", f"name=^{CONTAINER_NAME}$", "--format", "{{.State}}|{{.Status}}"]
        )
        if rc_ps == 0 and ps_out:
            parts = ps_out.splitlines()[0].split("|", 1)
            container_state = parts[0].upper()
            uptime = parts[1] if len(parts) > 1 else "-"

        if container_state == "RUNNING":
            rc_st, st_out = run_docker(
                ["stats", "--no-stream", "--format", "{{.CPUPerc}} CPU | {{.MemUsage}}", CONTAINER_NAME],
                timeout=6.0,
            )
            if rc_st == 0 and st_out:
                cpu_mem = st_out.splitlines()[0]
            rc_gpu, gpu_out = run_docker(
                ["exec", CONTAINER_NAME, "bash", "-lc", "grep '^WHALE_GPU_BACKEND=' /tmp/whale_dbus.env 2>/dev/null | cut -d= -f2"],
                timeout=3.0,
            )
            gpu_mode = gpu_out.strip() if rc_gpu == 0 and gpu_out.strip() else "llvmpipe"

    backup_info = "Not saved yet"
    if IMAGE_ARCHIVE.exists():
        size_mb = IMAGE_ARCHIVE.stat().st_size / (1024 * 1024)
        saved_at = ""
        if MANIFEST_PATH.exists():
            try:
                manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
                saved_at = f" ({manifest.get('saved_at', '')})"
            except Exception:
                pass
        backup_info = f"READY - {size_mb:.1f} MB{saved_at}"

    return {
        "daemon": "ONLINE" if daemon_ok else "OFFLINE",
        "image": "LOADED" if image_present else "MISSING (backup available)" if IMAGE_ARCHIVE.exists() else "NOT BUILT",
        "state": container_state,
        "uptime": uptime,
        "stats": cpu_mem,
        "gpu": gpu_mode,
        "backup": backup_info,
    }


def read_recent_ops() -> list[dict[str, Any]]:
    """Read structured active/recent GUI operations cleanly without blocking."""
    if ACTIVE_OPS_FILE.exists():
        try:
            loaded = json.loads(ACTIVE_OPS_FILE.read_text(encoding="utf-8", errors="replace"))
            ops = loaded.get("ops", [])
            if isinstance(ops, list) and ops:
                return ops[-8:]
        except Exception:
            pass
    if ACTIVITY_LOG.exists():
        try:
            lines = ACTIVITY_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-8:]
            return [{"ts": "", "text": ln.strip(), "status": "done"} for ln in lines if ln.strip()]
        except Exception:
            pass
    return []


def format_op_lines(ops: list[dict[str, Any]], tick: int) -> list[str]:
    """Render activity rows with 85ms glowing pixel ring for running ops and ✓/✕ when finished."""
    if not ops:
        return [f"  {DIM}(no activity recorded yet){RESET}"]

    spinner = SPINNER_FRAMES[tick % len(SPINNER_FRAMES)]
    glow = SPINNER_GLOW[tick % len(SPINNER_GLOW)]
    rendered: list[str] = []
    for entry in ops:
        status = str(entry.get("status", "done"))
        ts = str(entry.get("ts", ""))
        text = str(entry.get("text", ""))
        prefix = f"{glow}{BOLD}{spinner}{RESET}" if status == "running" else ERR_BADGE if status == "error" else DONE_BADGE
        ts_part = f"[{ts}] " if ts else ""
        color = WHITE if status == "running" else DIM
        rendered.append(f"  {prefix} {color}{ts_part}{text[:68]}{RESET}")
    return rendered


def render(snap: dict[str, str], ops: list[dict[str, Any]], tick: int) -> None:
    """Render flicker-free HUD frame using VT cursor home + erase-to-EOL."""
    state = snap["state"]
    if state == "RUNNING":
        badge = f"{GREEN}{BOLD}[*] RUNNING{RESET}"
    elif state in ("CREATED", "RESTARTING", "PAUSED"):
        badge = f"{YELLOW}{BOLD}[~] {state}{RESET}"
    else:
        badge = f"{RED}{BOLD}[ ] {state}{RESET}"

    daemon_badge = f"{GREEN}ONLINE{RESET}" if snap["daemon"] == "ONLINE" else f"{RED}OFFLINE{RESET}"
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    op_lines = format_op_lines(ops, tick)

    lines = [
        WHALE_ART.rstrip("\n"),
        f" {BLUE}{'=' * 76}{RESET}",
        f"  {BOLD}Time:{RESET} {now}   {BOLD}Docker:{RESET} {daemon_badge}   {BOLD}Desktop:{RESET} {badge}",
        f"  {BOLD}Container:{RESET} {CONTAINER_NAME} ({snap['uptime']})",
        f"  {BOLD}Resources:{RESET} {snap['stats']}   {BOLD}GPU:{RESET} {CYAN}{snap['gpu']}{RESET}",
        f"  {BOLD}Image:{RESET}     {IMAGE_TAG} -> {snap['image']}",
        f"  {BOLD}Backup:{RESET}    {snap['backup']}",
        f"  {BOLD}Stream:{RESET}    {CYAN}{NOVNC_URL}{RESET}",
        f" {BLUE}{'=' * 76}{RESET}",
        f"  {BOLD}Recent GUI Activity:{RESET}",
        *op_lines,
        f" {BLUE}{'-' * 76}{RESET}",
        f"  {YELLOW}[O]{RESET} Open Stream+FSR View   {YELLOW}[R]{RESET} Refresh Now   {YELLOW}[Q]{RESET} Close Window",
    ]
    # Overwrite lines cleanly with \x1b[K and clear trailing space once via \x1b[J
    buf = "\x1b[H" + "\n".join(f"{ln}\x1b[K" for ln in "\n".join(lines).splitlines()) + "\x1b[J\n"
    sys.stdout.write(buf)
    sys.stdout.flush()


def main() -> int:
    """Run non-blocking live HUD monitor loop at 85ms animation cadence."""
    configure_utf8_console()
    snap_lock = threading.Lock()
    shared_snap: dict[str, str] = {
        "daemon": "...",
        "image": "...",
        "state": "CHECKING",
        "uptime": "-",
        "stats": "-",
        "gpu": "-",
        "backup": "-",
    }
    stop_event = threading.Event()
    force_poll = threading.Event()

    def _poller() -> None:
        while not stop_event.is_set():
            new_snap = collect_docker_snapshot()
            with snap_lock:
                shared_snap.update(new_snap)
            force_poll.wait(timeout=1.5)
            force_poll.clear()

    threading.Thread(target=_poller, daemon=True).start()

    tick = 0
    sys.stdout.write("\x1b[2J\x1b[?25l")
    sys.stdout.flush()
    try:
        while True:
            with snap_lock:
                snap_copy = dict(shared_snap)
            ops = read_recent_ops()
            render(snap_copy, ops, tick)
            tick += 1

            if os.name == "nt" and msvcrt.kbhit():
                ch = msvcrt.getwch().lower()
                if ch == "q":
                    return 0
                if ch == "o":
                    venv_pyw = PLUGIN_ROOT / ".venv" / "Scripts" / "pythonw.exe"
                    venv_py = PLUGIN_ROOT / ".venv" / "Scripts" / "python.exe"
                    py_exe = venv_pyw if venv_pyw.exists() else venv_py if venv_py.exists() else None
                    script = PLUGIN_ROOT / "bin" / "host_webview.py"
                    if py_exe is not None and script.exists():
                        subprocess.Popen(
                            [str(py_exe), str(script), NOVNC_URL, "--stream-port", str(NOVNC_PORT)],
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    else:
                        webbrowser.open(NOVNC_URL)
                elif ch == "r":
                    force_poll.set()
            time.sleep(0.085)
    finally:
        stop_event.set()
        force_poll.set()
        sys.stdout.write("\x1b[?25h\n")
        sys.stdout.flush()


if __name__ == "__main__":
    raise SystemExit(main())
