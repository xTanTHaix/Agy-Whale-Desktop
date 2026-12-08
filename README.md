<div align="center">

<img width="100%" alt="Whale Desktop Hero Banner" src="assets/banner.jpg" />

# Whale Desktop

**เดสก์ท็อป Linux แยกตัวใน Docker สำหรับใช้งานร่วมกับ Antigravity บน Windows — พร้อม GPU Passthrough (`D3D12 + Vulkan Dozen`), WebGL2 AMD FSR 1.0 (Quality) และระบบมองเห็นความเร็วสูงสำหรับ AI Agent**

[![Platform Windows](https://img.shields.io/badge/Windows-10%20%7C%2011%20(x64)-0078D6?style=for-the-badge&logo=windows&logoColor=white)](#-ความต้องการของระบบ)
[![Docker Desktop](https://img.shields.io/badge/Docker-Desktop%20Container-2496ED?style=for-the-badge&logo=docker&logoColor=white)](#-วิธีติดตั้งและเริ่มต้นใช้งาน)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](requirements.txt)
[![Version 1.1.188](https://img.shields.io/badge/Version-v1.1.188-0EA5E9?style=for-the-badge&logo=semver&logoColor=white)](plugin.json)
[![GPU Vulkan D3D12](https://img.shields.io/badge/GPU-Mesa%20D3D12%20%2B%20Vulkan%20dzn-E11D48?style=for-the-badge&logo=amd&logoColor=white)](docker/Dockerfile)
[![FSR Quality](https://img.shields.io/badge/Upscaler-AMD%20FSR%201.0%20Quality-F97316?style=for-the-badge&logo=webgl&logoColor=white)](ui_src/viewer_app.ts)
[![Thai Eng OCR](https://img.shields.io/badge/Vision-AT--SPI2%20%2B%20OCR%20TH%2FEN-059669?style=for-the-badge&logo=tesseract&logoColor=white)](docker/desktop_ctl.py)
[![License MIT](https://img.shields.io/badge/License-MIT-F59E0B?style=for-the-badge&logo=opensourceinitiative&logoColor=white)](LICENSE)
[![Ko-fi Support](https://img.shields.io/badge/Support-Ko--fi-FF5E5B?style=for-the-badge&logo=kofi&logoColor=white)](https://ko-fi.com/xtanthaix)

</div>

---

สวัสดีเพื่อน ๆ นักพัฒนาครับ โปรเจกต์ **Whale Desktop** เกิดขึ้นตอนที่ผมอยากให้ AI ใน Antigravity เปิดเบราว์เซอร์หรือโปรแกรมหน้าต่าง (GUI) และงาน 3D WebGL มาช่วยกดทดสอบแทนเราได้จริง แต่ไม่อยากให้มันมาขยับเมาส์แย่งหน้าจอ Windows หลักที่เรากำลังทำงานอยู่

ตัวปลั๊กอินจะจำลองคอมพิวเตอร์ Linux (`Debian Trixie + Xvfb + XFCE4 + x11vnc + noVNC + pywebview`) ไว้ในคอนเทนเนอร์ Docker ของตัวเอง ต่อเครื่องมือเข้าหา Antigravity ผ่านโปรโตคอล MCP พร้อมส่งการ์ดจอผ่าน WSL2 `/dev/dxg` (รองรับทั้ง **AMD Radeon**, NVIDIA และ Intel), อัปสเกลภาพฝั่งดูจอด้วย **WebGL2 AMD FSR 1.0 (Quality)** และเก็บโปรแกรมที่ติดตั้งเพิ่มไว้เป็นไฟล์แบ็กอัปแยกต่างหากได้

> [!NOTE]
> **ขอบเขตที่ทดสอบแล้ว:** ปลั๊กอินนี้พัฒนาและทดสอบบน **Windows 10 / 11 (x64) ร่วมกับ Docker Desktop (WSL2 Backend) และ Antigravity** เท่านั้น ยังไม่รองรับ macOS อย่างเป็นทางการ

<br />

<table>
  <tr>
    <td width="50%" align="center" valign="top">
      <img src="assets/antigravity_showcase.jpg" alt="Whale Screen live viewer inside Antigravity" width="100%" />
      <br /><br />
      <sub><b>1. แผง Whale Screen สดใน Antigravity:</b> สตรีมภาพจากคอนเทนเนอร์พร้อมแถบปรับขนาดจอ, Zoom, FSR และ Log แบบเรียลไทม์</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <img src="assets/antigravity_vision_showcase.jpg" alt="Antigravity AI chat inspecting Whale Desktop output" width="100%" />
      <br /><br />
      <sub><b>2. ลูป AI Agent สั่งงานและตรวจสอบภาพจริง:</b> แชตฝั่งซ้ายวิเคราะห์ผลจากภาพ 3D WebGL (<code>whale-webview</code>) ที่รันอยู่ในตู้ฝั่งขวา</sub>
    </td>
  </tr>
</table>

---

## มีอะไรใหม่ในเวอร์ชัน 1.1.188 (18 Bugfixes + 8 Features)

### 1. GPU Passthrough (`AMD RX 5700 XT` / Cross-Vendor WSL2) + Vulkan API (`dzn`)
อัปเกรดฐานคอนเทนเนอร์เป็น `debian:trixie-slim` (Mesa 25+) พร้อมคอมไพล์ **Mesa Dozen (`libvulkan_dzn.so` + `dzn_icd.x86_64.json`)** ในขั้นตอน multi-stage build และส่งผ่าน `/dev/dxg` + `/usr/lib/wsl` เข้าคอนเทนเนอร์อัตโนมัติ (`gpu="auto"`):
- **OpenGL / GLES / WebGL2:** ทำงานบนการ์ดจอจริงผ่าน **Mesa Gallium `d3d12`** (ทดสอบจริงบน `AMD Radeon RX 5700 XT`) และปลดล็อก GPU compositing ให้ `whale-webview`
- **Vulkan API:** รองรับ Vulkan-over-D3D12 ผ่าน Mesa Dozen (`dzn`) โดยเครื่องที่ไม่มี `/dev/dxg` จะสลับกลับไปใช้ CPU `llvmpipe` อัตโนมัติไม่พัง
- **Option A Image Lean + Optional Chromium:** คงขนาดอิมเมจหลักให้เบาด้วย `whale-webview` พร้อมคำสั่ง `desktop_install_chromium` สำหรับผู้ที่ต้องการติดตั้ง Chromium GPU (`--use-angle=gl`) เพิ่มภายหลัง

### 2. AMD FSR 1.0 (Quality) บนฝั่ง Viewer (`Whale Screen` & `host_webview.py`)
แทนที่จะส่งเฟรม 1080p เต็มขนาดผ่านสตรีม คอนเทนเนอร์สามารถเรนเดอร์ที่ความละเอียดคล่องตัว (เช่น `1280×720`) แล้วให้ **WebGL2 Fragment Shader 2-Pass (EASU Edge-Adaptive Upsampling + RCAS Contrast-Adaptive Sharpening)** บนการ์ดจอ Windows ขยายภาพเป็น **FSR Quality (`1.5×`)** หรือเปิดเฉพาะ **RCAS Sharp (`1:1`)** ให้ตัวหนังสือและขอบ 3D คมชัดโดยไม่เพิ่มภาระ CPU ในคอนเทนเนอร์

### 3. ตอบสนองไวเสมือนดูวิดีโอ (Zero-Copy `XShm` + `libXtst` + Filmstrip + 60Hz Reflex)
- **Zero-Copy `XShmGetImage` + `libXtst` (`<1 ms`):** เลิกการก๊อปเฟรมผ่าน X11 socket และเลิก spawn `xdotool` ทีละหลายโปรเซสต่อการคลิก เหลือเวลากด/ขยับเมาส์ต่ำกว่า `1 ms`
- **RAM Ring Buffer & Temporal Filmstrip (`desktop_clip` / `desktop_act`):** สร้างภาพ Contact-Sheet เรียงลำดับเวลา (`t+0ms`, `t+250ms`...) พร้อมกรอบ Diff การเคลื่อนไหวในภาพเดียว หรือคืนเป็น `burst` หลายเฟรม รวมถึงรองรับ `roi`, `max_width` และ `jpeg`/`webp`
- **60Hz Reflex Engine (`desktop_wait_for` / `desktop_hold_until`):** ให้คอนเทนเนอร์เฝ้าพิกเซล/ข้อความ ROI ที่ 60 Hz แล้วตอบกลับหรือปล่อยคีย์ทันทีเมื่อเงื่อนไขทำงาน แถม `desktop_record_clip` สำหรับอัดคลิป H.264 `.mp4` ให้ AI เปิดดู motion จริงผ่าน `read_file` และ `desktop_read_rois` สำหรับอ่านค่าตัวเลข HUD แบบเร็ว

### 4. แก้บั๊กปุ่ม Save Backup + Pixel Glow Loader `@ 85 ms` + Full Interactive Controls
- **Non-Blocking Save Backup (`--pause=false`):** แก้บั๊กกดปุ่ม `Save Backup` แล้วจอดับ/คอนเทนเนอร์ค้างหรือชน timeout 60 วินาที ย้ายไปรันเบื้องหลังพร้อมรายงานเปอร์เซ็นต์, ล็อกปุ่มกันกดเบิ้ล, ใช้ `compresslevel=1` ลดเวลารอจาก ~45 วิเหลือไม่กี่วินาที และตรวจ `tar_sha256` ตอนกู้คืน
- **85 ms Pixel-Square Neon Glow Loader:** เพิ่มตัวโหลดพิกเซลสีไซอันเรืองแสงหมุนที่ความเร็ว `85 ms` หน้า `[HH:MM:SS]` ขณะคำสั่งกำลังทำงาน แล้วเปลี่ยนเป็นเครื่องหมาย `✓` สีเขียวมรกตเมื่อเสร็จสมบูรณ์ทั้งใน `Whale Screen` และ `Whale CMD Status HUD`
- **คุมเมาส์/คีย์บอร์ดครบใน `Whale Screen`:** รองรับคลิกขวา, ดับเบิลคลิก, ลาก (Drag), สกรอลล์เมาส์ และปุ่ม `Keys: ON/OFF` ส่งคีย์บอร์ดตรงเข้าคอนเทนเนอร์ พร้อมแก้บั๊ก polling ค้างเมื่อตู้หยุด, พอร์ตฮาร์ดโค้ด, Zoom clamp, XRandR `2560×1600` และการซิงก์ `activity.log`

<div align="center">
  <img src="assets/hud_animated.svg" alt="Whale Desktop Live HUD" width="88%" />
  <p><i>คอนโซล Whale CMD Status HUD แบบ SVG เคลื่อนไหว แสดงสถานะ Docker, GPU, แบ็กอัป และตัวโหลด 85ms แบบเรียลไทม์</i></p>
</div>

---

## ความต้องการของระบบ

| รายการ | ขั้นต่ำที่ต้องมี | รายละเอียด |
| :--- | :--- | :--- |
| ระบบปฏิบัติการ | Windows 10 หรือ Windows 11 (x64) | ใช้ Win32 Console (UTF-8) และ Edge WebView2 (`pywebview` + WebGL2) |
| Container Engine | Docker Desktop (WSL2) | แนะนำ WSL2 backend เพื่อส่งผ่าน `/dev/dxg` GPU และจำกัด CPU/RAM |
| การ์ดจอ (ทางเลือก) | AMD Radeon / NVIDIA / Intel (D3D12) | ใช้งาน GPU ในตู้ผ่าน WSL2 `/dev/dxg` อัตโนมัติ (ไม่มี GPU จะใช้ `llvmpipe` ให้เอง) |
| Python (Host) | Python 3.10 ขึ้นไป | แนะนำ 3.12 และติ๊กเลือก Add Python to PATH ตอนติดตั้ง |
| MCP Client | Antigravity | รองรับ Stdio MCP Server และ MCP App (`ui://`) |

---

## วิธีติดตั้งและเริ่มต้นใช้งาน

### 1. นำโฟลเดอร์ปลั๊กอินไปวาง
คัดลอกหรือโคลนโฟลเดอร์ `whale-desktop` ไปไว้ในโฟลเดอร์ปลั๊กอินของ Antigravity:

```text
%USERPROFILE%\.gemini\config\plugins\whale-desktop
```

### 2. รันสคริปต์ติดตั้ง (`install.ps1`)
เปิด PowerShell ในโฟลเดอร์ `whale-desktop` แล้วเลือกวิธีเตรียมอิมเมจ Docker ที่สะดวก

**วิธีที่ 1 สร้างอิมเมจใหม่จาก Dockerfile บนเครื่อง**
```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

**วิธีที่ 2 โหลดไฟล์ Backup Image จากหน้า GitHub Releases (เร็วกว่า ไม่ต้องรอคอมไพล์ Mesa Dozen)**
ดาวน์โหลดไฟล์ `whale-desktop-v1.1.tar.gz` จากหน้า [Releases v1.1.188](https://github.com/xTanTHaix/Agy-Whale-Desktop/releases/tag/v1.1.188) ไปวางไว้ใน `images\whale-desktop-v1.1.tar.gz` แล้วรัน `.\install.ps1` หรือสั่งให้สคริปต์ดาวน์โหลด ตรวจ SHA-256 และโหลดเข้า Docker อัตโนมัติได้ทันที:
```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -ReleaseArchiveUrl "https://github.com/xTanTHaix/Agy-Whale-Desktop/releases/download/v1.1.188/whale-desktop-v1.1.tar.gz"
```

สคริปต์ `install.ps1` จะตรวจ Python 3.10+, สร้าง `.venv` เฉพาะของปลั๊กอิน, ลงแพ็กเกจจาก [`requirements.txt`](requirements.txt) (`mcp`, `pillow`, `pywebview`), แก้ Path ใน [`mcp_config.json`](mcp_config.json) ให้ตรงกับเครื่องของคุณ, ตรวจสถานะ Docker Desktop แล้วจึงโหลดหรือ Build อิมเมจ `whale-desktop:v1.1` ให้เสร็จในครั้งเดียว

### 3. เปิดใช้งานใน Antigravity
เข้าไปที่หน้า Customizations หรือ Plugins ใน Antigravity แล้วเปิดสวิตช์ปลั๊กอิน `whale-desktop` จากนั้นพิมพ์สั่งงานเป็นภาษาไทยหรืออังกฤษได้เลย

---

## รายการเครื่องมือ MCP ทั้งหมด (`bin/whale_mcp.py`)

<details>
<summary>คลิกเพื่อดูตาราง MCP Tools ทั้งหมด 32 คำสั่ง</summary>

| คำสั่ง (Tool) | หน้าที่การทำงาน |
| :--- | :--- |
| `desktop_start` | สตาร์ท Docker Desktop, โหลด/กู้คืนอิมเมจ, แนบ WSL2 GPU (`/dev/dxg`, `gpu="auto"`) และเปิดคอนเทนเนอร์ |
| `desktop_stop` | หยุดและลบคอนเทนเนอร์ชั่วคราว (`remove=True` โดยค่าเริ่มต้น) |
| `desktop_status` | ตรวจสถานะ Docker, คอนเทนเนอร์, GPU Backend, สถานะแบ็กอัป และโฟลเดอร์ workspace |
| `desktop_gpu_info` | ตรวจสอบ OpenGL (`D3D12`) และ Vulkan (`dzn`) device จริงภายในคอนเทนเนอร์ |
| `desktop_resize` | เปลี่ยนขนาดจอ `360x320` ถึง `2560x1600` (ปรับสดผ่าน `xrandr` ได้ทุกขนาดโดยไม่รีสตาร์ทตู้) |
| `desktop_console` | เปิดหน้าต่าง Whale CMD Status HUD บน Windows (เลือกเปิด Stream+FSR WebView2 เพิ่มได้) |
| `desktop_viewer` | เปิดแผงดูจอ Whale Screen (WebGL2 FSR 1.0 + 85ms Activity Glow) ภายใน Antigravity |
| `desktop_inspect_ui` | สแกนปุ่มด้วย AT-SPI2 และ OCR ไทย/อังกฤษ คืนรายการพิกัดพร้อมภาพตีกรอบ `#N` |
| `desktop_screenshot` | จับภาพหน้าจอ (รองรับ `roi`, `max_width`, `format="png"\|"jpeg"\|"webp"`) พร้อมพิกัดเคอร์เซอร์ |
| `desktop_clip` | ดึงภาพจาก RAM Ring Buffer เป็น Contact-Sheet `filmstrip` พร้อม Diff Box หรือชุด `burst` |
| `desktop_wait_for` | เฝ้าจอ 60 Hz ภายในตู้ (`roi_change`, `text`, `color`) แล้วคืน Filmstrip ทันทีที่เกิดเหตุการณ์ |
| `desktop_hold_until` | กดคีย์ค้างพร้อมเฝ้าจอ 60 Hz แล้วปล่อยปุ่มอัตโนมัติในมิลลิวินาทีที่เงื่อนไขตรง |
| `desktop_read_rois` | อ่านข้อความ OCR เฉพาะกรอบ HUD เล็ก ๆ ที่ปักหมุดไว้คืนค่าเป็น JSON อย่างรวดเร็ว |
| `desktop_record_clip` | อัดวิดีโอสั้น H.264 `.mp4` ลง `workspace/clips/` เพื่อให้ AI เปิดดู motion จริงผ่าน `read_file` |
| `desktop_click_text` | ค้นหาข้อความหรือชื่อปุ่มบนหน้าจอแล้วเลื่อนเมาส์คลิกตรงกลางให้อัตโนมัติ |
| `desktop_click` | เลื่อนเมาส์แบบนุ่มนวล (`libXtst`) ไปที่ `(x, y)` แล้วคลิก (`left`, `middle`, `right`, `clicks=1..4`) |
| `desktop_move` | เลื่อนเคอร์เซอร์ไปที่ `(x, y)` (ปรับปิด `smooth=False` ได้) |
| `desktop_drag` | คลิกค้างและลากผ่านจุดระหว่างทางจาก `(x1, y1)` ไปยัง `(x2, y2)` |
| `desktop_scroll` | เลื่อนเมาส์แนวตั้งหรือแนวนอน (`up`, `down`, `left`, `right`) |
| `desktop_type` | พิมพ์ข้อความ UTF-8 ทั้งภาษาไทย อังกฤษ หลายบรรทัด และกด Enter ได้ |
| `desktop_key` | กดปุ่มเดี่ยวหรือคีย์ลัด เช่น `Return`, `Escape`, `Tab`, `ctrl+l`, `alt+F4` |
| `desktop_key_hold` | กดคีย์บอร์ดค้างไว้ตามเวลา `duration_ms` แล้วปล่อยอย่างปลอดภัย |
| `desktop_act` | สั่งชุดคำสั่งหลายจังหวะรวดเดียว พร้อมเลือกโหมดผลลัพธ์ `single`, `filmstrip` หรือ `burst` |
| `desktop_wait_stable` | รอจนพิกเซลบนจอนิ่งตามเวลา `stable_ms` แล้วส่งภาพ PNG ล่าสุดกลับมา |
| `desktop_clipboard_get` | อ่านข้อความ UTF-8 จาก X11 Clipboard ภายใน Linux |
| `desktop_clipboard_set` | วางข้อความ UTF-8 ลง X11 Clipboard ภายใน Linux |
| `desktop_open_app` | เปิดโปรแกรม GUI ในหน้าจอ `:1` (เช่น `whale-webview`, `xfce4-terminal`, `mousepad`, `thunar`) |
| `desktop_install_chromium` | ตัวช่วยเสริมติดตั้ง `chromium` พร้อมสคริปต์ `chromium-gpu` (ANGLE/D3D12) ในตู้ |
| `desktop_windows` | แสดงรายชื่อหน้าต่างที่เปิดอยู่และหน้าต่างที่โฟกัสอยู่ปัจจุบัน |
| `desktop_exec` | รันคำสั่ง Shell ภายในคอนเทนเนอร์ (`as_root=True` เพื่อติดตั้งโปรแกรมเพิ่มด้วย `apt-get`) |
| `desktop_save_image` | บันทึกคอนเทนเนอร์ (`--pause=false` โดยค่าเริ่มต้น) และส่งออก `images/whale-desktop-v1.1.tar.gz` |
| `desktop_restore_image` | ตรวจ SHA-256 และโหลดไฟล์ `images/whale-desktop-v1.1.tar.gz` กลับเข้า Docker (`docker load`) |

</details>

---

## โครงสร้างไฟล์ในโปรเจกต์

<details>
<summary>คลิกเพื่อดูโครงสร้างไฟล์ทั้งหมดในโปรเจกต์ (<code>whale-desktop/</code>)</summary>

```text
whale-desktop/
├── plugin.json                     # เมตาเดตาเวอร์ชัน 1.1.188 ของ Antigravity Plugin
├── mcp_config.json                 # คอนฟิกเชื่อม MCP Server (กำหนด Path อัตโนมัติโดย install.ps1)
├── requirements.txt                # รายการแพ็กเกจ Python ฝั่ง Windows (.venv)
├── install.ps1                     # สคริปต์ติดตั้งครบชุดสำหรับ Windows + Docker Desktop
├── README.md                       # เอกสารแนะนำการใช้งานฉบับนี้
├── LICENSE                         # สัญญาอนุญาต MIT License
├── .gitignore                      # กันไฟล์ขนาดใหญ่ (เช่น images/*.tar.gz) และ .venv ไม่ให้เข้า Git
├── assets/
│   ├── antigravity_showcase.jpg    # ภาพเปิดแผง Whale Screen สดใน Antigravity
│   ├── antigravity_vision_showcase.jpg # ภาพ AI Vision Chat คู่กับพรีวิวใน Antigravity
│   ├── banner.jpg                  # แบนเนอร์หลักของโปรเจกต์
│   ├── hud_animated.svg            # ภาพเคลื่อนไหว Whale CMD Status HUD พร้อม 85ms Glow Loader
│   ├── social_preview.png          # ภาพ Social Preview (1280x640) สำหรับแชร์ลิงก์
│   └── logo.svg                    # ไอคอนปลั๊กอิน
├── bin/
│   ├── whale_mcp.py                # MCP Server หลัก, Async Backup, GPU Passthrough และตัวคุมหน้าจอ
│   ├── host_webview.py             # หน้าต่างแสดงผล Edge WebView2 (+ WebGL2 FSR Stream) บน Windows
│   ├── whale_hud.py                # คอนโซล Whale CMD Status HUD (non-blocking + 85ms pixel glow)
│   ├── launch_hud.cmd              # สคริปต์เปิด HUD โดยตั้งค่า UTF-8 และ .venv
│   └── viewer.html                 # ไฟล์ UI สำเร็จรูปของแผง Whale Screen
├── ui_src/                         # ซอร์ส TypeScript + esbuild สำหรับสร้าง bin/viewer.html (WebGL2 FSR 1.0)
├── docker/
│   ├── Dockerfile                  # Multi-stage Debian Trixie + Mesa Dozen Vulkan (dzn) + Xvfb + XFCE4 + ffmpeg
│   ├── requirements-docker.txt     # แพ็กเกจ Python ภายในคอนเทนเนอร์
│   ├── entrypoint.sh               # บูต XRandR (2560x1600 fb), GPU/CPU env, XFCE4, x11vnc และ Stream/CTL
│   ├── desktop_ctl.py              # ตัวสั่งการ libXtst, Filmstrip, 60Hz Reflex, OCR, AT-SPI2 และ MP4 recorder
│   ├── whale_stream_proxy.py       # Zero-copy XShm WS-Stream (JPEG 4:4:4 + PNG Settle), Ring Buffer และ /ctl
│   └── whale_webview.py            # ตัวเปิดหน้าเว็บ WebKit2GTK pywebview (ปลดล็อก GPU เมื่อพบ D3D12)
├── rules/
│   └── AGENTS.md                   # กฎความปลอดภัยและแนวทางการทำงานร่วมกับคอนเทนเนอร์
└── skills/
    └── whale-desktop/SKILL.md      # คู่มือขั้นตอน Inspect -> Act -> Verify สำหรับ AI Agent
```

</details>

---

## แนวทางความปลอดภัยและการแจกจ่ายไฟล์แบ็กอัป

พอร์ตควบคุมและแสดงผล (`16080` ไปยัง `6080`) ผูกเฉพาะ `127.0.0.1` ของเครื่องเท่านั้น ส่วนช่องทาง `POST /ctl` ตรวจสอบทั้ง Header `Host` และปฏิเสธคำขอที่มี `Origin` จากเบราว์เซอร์ภายนอกเพื่อกันการยิงข้ามเว็บไซต์ ตัวคอนเทนเนอร์รันด้วยสิทธิ์ผู้ใช้ `whale` แบบ Non-root พร้อมกำหนดเพดาน `--cpus`, `--memory`, `--shm-size 1g` และ `--pids-limit 256` รวมถึงปิดการเชื่อมโฟลเดอร์เครื่องหลักไว้โดยค่าเริ่มต้น

สำหรับผู้ดูแลรีโปที่ต้องการแจกไฟล์ภาพพร้อมใช้งาน: ไฟล์ `images/whale-desktop-v1.1.tar.gz` มีขนาดใหญ่เกินขีดจำกัด `100 MB` ของ Git ปกติ (และถูกแยกไว้ใน `.gitignore` แล้ว) ให้สร้างไฟล์แบ็กอัปด้วย `desktop_save_image` แล้วอัปโหลดไฟล์ `.tar.gz` ขึ้นหน้า **GitHub Releases** เพื่อให้ผู้ใช้งานคนอื่นดาวน์โหลดไปใช้ผ่าน `install.ps1` ได้โดยไม่ต้อง Build ใหม่ครับ

---

## สนับสนุนผู้พัฒนา (Support)

หาก Whale Desktop ช่วยประหยัดเวลาในการทดสอบงานหรือทำให้ใช้งาน Antigravity ได้สะดวกขึ้น สามารถแวะเลี้ยงกาแฟและเป็นกำลังใจในการพัฒนาต่อได้ที่ Ko-fi ของผมครับ ☕💙

<p align="left">
  <a href="https://ko-fi.com/xtanthaix" target="_blank">
    <img src="https://img.shields.io/badge/Support%20on-Ko--fi-FF5E5B?style=for-the-badge&logo=kofi&logoColor=white" alt="Support on Ko-fi" height="44" />
  </a>
</p>

ขอบคุณทุกกำลังใจครับ

---

## สัญญาอนุญาต (License)

โปรเจกต์นี้เผยแพร่ภายใต้สัญญาอนุญาต [MIT License](LICENSE) อนุญาตให้นำไปใช้งาน แก้ไข ดัดแปลง แจกจ่าย หรือใช้ร่วมกับโปรเจกต์เชิงพาณิชย์ได้อย่างเสรีครับ
