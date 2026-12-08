---
name: whale-desktop
description: Operate the isolated Docker Linux virtual desktop (Xvfb + XFCE + noVNC) with WSL2 GPU acceleration (Mesa D3D12 + Vulkan Dozen), WebGL2 AMD FSR 1.0 Quality viewer, zero-copy XShm + libXtst input, temporal Filmstrip/Burst vision, 60Hz reflex triggers, AT-SPI + Thai/English OCR UI inspection, MP4 clip recording, and non-blocking offline image backup/restore. Use when the user asks to open or operate GUI apps inside the isolated Docker desktop or view/save the container desktop image.
---

# Whale Desktop Operator

You have an isolated Linux graphical computer running inside Docker (`whale-desktop:v1.1`), with automatic WSL2 `/dev/dxg` GPU passthrough (**Mesa D3D12 OpenGL + Dozen `dzn` Vulkan**, falling back cleanly to `llvmpipe` when unavailable), exposed via **noVNC**, the **Whale Screen** pane (with **WebGL2 AMD FSR 1.0 Quality**), and the **Whale CMD Status HUD** on Windows.

## Recommended Human-Like GUI Workflow (Inspect -> Act -> Verify)

1. **Ensure Desktop is Running:** Call `desktop_start()` (`gpu="auto"` attaches `/dev/dxg` automatically; pass `open_console=True` for Whale CMD HUD or `open_browser=True` for standalone WebView2 + FSR). Use `desktop_gpu_info()` to verify active OpenGL/Vulkan renderer.
2. **Understand Screen Semantically First:**
   - Prefer `desktop_inspect_ui()` when clicking menus, buttons, links, or Thai/English text — combines **AT-SPI2** + **Tesseract (`tha+eng`) OCR** into numbered **`#N` Set-of-Mark** boxes.
   - Use `desktop_screenshot(roi=..., max_width=..., format="jpeg"|"webp"|"png")` for fast cropped or downscaled peeks.
   - Use `desktop_read_rois(rois)` to extract live numbers/text from pinned HUD regions in milliseconds.
3. **High-Frequency Video-Like Perception & Reflexes:**
   - `desktop_clip(window_sec=2.0, max_frames=6, mode="filmstrip"|"burst")` — inspect continuous motion from the rolling RAM ring buffer in one turn.
   - `desktop_act(steps, capture_mode="filmstrip"|"burst"|"single")` — execute multi-step actions with `<1ms` `libXtst` input and inspect motion across the entire sequence.
   - `desktop_wait_for(condition="roi_change"|"text"|"color", roi=..., text=...)` — watch at 60Hz inside container and return immediately with a filmstrip when triggered.
   - `desktop_hold_until(key=..., condition=..., roi=...)` — hold a key while monitoring at 60Hz, releasing on the exact frame the condition fires.
   - `desktop_record_clip(duration_sec=3.0, fps=20)` — save an H.264 `.mp4` clip into `workspace/clips/` to inspect real motion via `read_file`.
4. **Standard Direct Control:**
   - `desktop_click_text`, `desktop_click`, `desktop_move`, `desktop_drag`, `desktop_scroll`, `desktop_type`, `desktop_key`, `desktop_key_hold`, `desktop_wait_stable`, `desktop_clipboard_get`, `desktop_clipboard_set`, `desktop_open_app`, `desktop_install_chromium`.
5. **Persist Custom Software & Clean Shutdown:**
   - Call `desktop_save_image()` (non-freezing `--pause=false` by default) to commit into `whale-desktop:v1.1` and export `images/whale-desktop-v1.1.tar.gz`.
   - Call `desktop_stop()` when finished.
