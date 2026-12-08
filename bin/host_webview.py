"""Standalone pywebview (Edge WebView2) window launcher for Whale Desktop on Windows.

Supports direct URL mode (legacy noVNC) or crisp WebSocket /ws-stream mode with
hardware-accelerated WebGL2 AMD FSR 1.0 (EASU + RCAS) upscaling.
"""

from __future__ import annotations

import argparse
import os
import sys
import webbrowser
from pathlib import Path

import webview


def _build_stream_html(port: int) -> str:
    """Return lightweight standalone HTML with WebGL2 FSR 1.0 (Quality) consuming ws-stream."""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>Whale Desktop — Live Stream + FSR 1.0</title>
<style>
  html, body {{ margin: 0; height: 100%; background: #05080d; color: #e6edf3; font-family: system-ui, sans-serif; display: flex; flex-direction: column; overflow: hidden; }}
  .bar {{ display: flex; align-items: center; gap: 10px; padding: 6px 10px; background: #111827; border-bottom: 1px solid #1f2937; font-size: 12px; }}
  .bar select {{ background: #1f2937; color: #e6edf3; border: 1px solid #374151; border-radius: 5px; padding: 3px 7px; font-size: 11px; }}
  .stage {{ flex: 1; display: flex; align-items: center; justify-content: center; overflow: hidden; }}
  canvas {{ max-width: 100%; max-height: 100%; object-fit: contain; }}
</style>
</head>
<body>
  <div class="bar">
    <strong>Whale Stream</strong>
    <span id="info">Connecting...</span>
    <select id="fsrSel">
      <option value="quality" selected>FSR 1.0: Quality (EASU+RCAS)</option>
      <option value="rcas">FSR 1.0: Sharpness (RCAS 1:1)</option>
      <option value="off">FSR 1.0: Off</option>
    </select>
  </div>
  <div class="stage"><canvas id="glc" width="1920" height="1080"></canvas></div>
<script>
const canvas = document.getElementById('glc');
const info = document.getElementById('info');
const fsrSel = document.getElementById('fsrSel');
let fsrMode = 'quality';
fsrSel.onchange = () => {{ fsrMode = fsrSel.value; }};

const gl = canvas.getContext('webgl2', {{ alpha: false, antialias: false, preserveDrawingBuffer: false }});
const ctx2d = gl ? null : canvas.getContext('2d');

const VS = `#version 300 es
in vec2 aPos;
out vec2 vUv;
void main() {{ vUv = aPos * 0.5 + 0.5; gl_Position = vec4(aPos, 0.0, 1.0); }}`;

const FS_COPY = `#version 300 es
precision highp float;
in vec2 vUv;
uniform sampler2D uTex;
out vec4 oCol;
void main() {{ oCol = texture(uTex, vec2(vUv.x, 1.0 - vUv.y)); }}`;

// WebGL2 port of AMD FSR 1.0 EASU (using 4 explicit texelFetch calls) + RCAS
const FS_EASU = `#version 300 es
precision highp float;
in vec2 vUv;
uniform sampler2D uTex;
uniform vec2 uInSize;
uniform vec2 uOutSize;
out vec4 oCol;

float luma(vec3 c) {{ return dot(c, vec3(0.299, 0.587, 0.114)); }}

void easuTap(inout vec3 aC, inout float aW, vec2 off, vec2 dir, vec2 len, float lob, float clp, vec3 c) {{
  vec2 v;
  v.x = (off.x * dir.x) + (off.y * dir.y);
  v.y = (off.x * (-dir.y)) + (off.y * dir.x);
  v *= len;
  float d2 = min(dot(v, v), clp);
  float wB = 0.4 * d2 - 1.0;
  float wA = lob * d2 - 1.0;
  wB *= wB; wA *= wA;
  wB = 1.5625 * wB - 0.5625;
  float w = wB * wA;
  aC += c * w;
  aW += w;
}}

void easuSet(inout vec2 dir, inout float len, vec2 pp, bool biS, bool biT, bool biU, bool biV,
             float lA, float lB, float lC, float lD, float lE) {{
  float w = 0.0;
  if (biS) w = (1.0 - pp.x) * (1.0 - pp.y);
  if (biT) w = pp.x * (1.0 - pp.y);
  if (biU) w = (1.0 - pp.x) * pp.y;
  if (biV) w = pp.x * pp.y;
  float dc = lD - lC;
  float cb = lC - lB;
  float lenX = max(abs(dc), abs(cb));
  lenX = lenX > 0.0 ? 1.0 / lenX : 0.0;
  float dirX = lD - lB;
  dir.x += dirX * w;
  lenX = clamp(abs(dirX) * lenX, 0.0, 1.0);
  lenX *= lenX;
  len += lenX * w;
  float ec = lE - lC;
  float ca = lC - lA;
  float lenY = max(abs(ec), abs(ca));
  lenY = lenY > 0.0 ? 1.0 / lenY : 0.0;
  float dirY = lE - lA;
  dir.y += dirY * w;
  lenY = clamp(abs(dirY) * lenY, 0.0, 1.0);
  lenY *= lenY;
  len += lenY * w;
}}

vec3 fetchPx(ivec2 p) {{
  ivec2 c = clamp(p, ivec2(0), ivec2(uInSize) - 1);
  return texelFetch(uTex, c, 0).rgb;
}}

void main() {{
  vec2 uv = vec2(vUv.x, 1.0 - vUv.y);
  vec2 pp = uv * uInSize - 0.5;
  vec2 fp = floor(pp);
  pp -= fp;
  ivec2 ip = ivec2(fp);

  vec3 b = fetchPx(ip + ivec2(0, -1));
  vec3 c = fetchPx(ip + ivec2(1, -1));
  vec3 e = fetchPx(ip + ivec2(-1, 0));
  vec3 f = fetchPx(ip + ivec2(0, 0));
  vec3 g = fetchPx(ip + ivec2(1, 0));
  vec3 h = fetchPx(ip + ivec2(2, 0));
  vec3 i = fetchPx(ip + ivec2(-1, 1));
  vec3 j = fetchPx(ip + ivec2(0, 1));
  vec3 k = fetchPx(ip + ivec2(1, 1));
  vec3 l = fetchPx(ip + ivec2(2, 1));
  vec3 n = fetchPx(ip + ivec2(0, 2));
  vec3 o = fetchPx(ip + ivec2(1, 2));

  vec2 dir = vec2(0.0);
  float len = 0.0;
  easuSet(dir, len, pp, true, false, false, false, luma(b), luma(e), luma(f), luma(g), luma(j));
  easuSet(dir, len, pp, false, true, false, false, luma(c), luma(f), luma(g), luma(h), luma(k));
  easuSet(dir, len, pp, false, false, true, false, luma(f), luma(i), luma(j), luma(k), luma(n));
  easuSet(dir, len, pp, false, false, false, true, luma(g), luma(j), luma(k), luma(l), luma(o));

  vec2 dir2 = dir * dir;
  float dirR = dir2.x + dir2.y;
  bool zro = dirR < (1.0 / 32768.0);
  dirR = inversesqrt(max(dirR, 1e-8));
  dir = zro ? vec2(1.0, 0.0) : dir * dirR;
  len = len * 0.5;
  len *= len;
  float stretch = (dir.x * dir.x + dir.y * dir.y) / max(abs(dir.x), abs(dir.y));
  vec2 len2 = vec2(1.0 + (stretch - 1.0) * len, 1.0 - 0.5 * len);
  float lob = 0.5 + ((1.0 / 4.0 - 0.04) - 0.5) * len;
  float clp = 1.0 / lob;

  vec3 min4 = min(min(f, g), min(j, k));
  vec3 max4 = max(max(f, g), max(j, k));
  vec3 aC = vec3(0.0);
  float aW = 0.0;
  easuTap(aC, aW, vec2(0.0, -1.0) - pp, dir, len2, lob, clp, b);
  easuTap(aC, aW, vec2(1.0, -1.0) - pp, dir, len2, lob, clp, c);
  easuTap(aC, aW, vec2(-1.0, 1.0) - pp, dir, len2, lob, clp, i);
  easuTap(aC, aW, vec2(2.0, 1.0) - pp, dir, len2, lob, clp, l);
  easuTap(aC, aW, vec2(-1.0, 0.0) - pp, dir, len2, lob, clp, e);
  easuTap(aC, aW, vec2(0.0, 0.0) - pp, dir, len2, lob, clp, f);
  easuTap(aC, aW, vec2(1.0, 0.0) - pp, dir, len2, lob, clp, g);
  easuTap(aC, aW, vec2(2.0, 0.0) - pp, dir, len2, lob, clp, h);
  easuTap(aC, aW, vec2(0.0, 1.0) - pp, dir, len2, lob, clp, j);
  easuTap(aC, aW, vec2(1.0, 1.0) - pp, dir, len2, lob, clp, k);
  easuTap(aC, aW, vec2(0.0, 2.0) - pp, dir, len2, lob, clp, n);
  easuTap(aC, aW, vec2(1.0, 2.0) - pp, dir, len2, lob, clp, o);

  vec3 pix = clamp(aC / max(aW, 1e-6), min4, max4);
  oCol = vec4(pix, 1.0);
}}`;

const FS_RCAS = `#version 300 es
precision highp float;
in vec2 vUv;
uniform sampler2D uTex;
uniform float uSharp;
out vec4 oCol;
void main() {{
  ivec2 sz = textureSize(uTex, 0);
  ivec2 p = ivec2(gl_FragCoord.xy);
  vec3 b = texelFetch(uTex, clamp(p + ivec2(0, -1), ivec2(0), sz - 1), 0).rgb;
  vec3 d = texelFetch(uTex, clamp(p + ivec2(-1, 0), ivec2(0), sz - 1), 0).rgb;
  vec3 e = texelFetch(uTex, clamp(p, ivec2(0), sz - 1), 0).rgb;
  vec3 f = texelFetch(uTex, clamp(p + ivec2(1, 0), ivec2(0), sz - 1), 0).rgb;
  vec3 h = texelFetch(uTex, clamp(p + ivec2(0, 1), ivec2(0), sz - 1), 0).rgb;
  vec3 mn = min(min(b, d), min(f, h));
  vec3 mx = max(max(b, d), max(f, h));
  mn = min(mn, e);
  mx = max(mx, e);
  vec3 hitMin = mn / max(4.0 * mx, vec3(1e-5));
  vec3 hitMax = (1.0 - mx) / max(4.0 * mn - 4.0, vec3(-1e-5));
  vec3 lobeRGB = max(-hitMin, hitMax);
  float lobe = max(-0.1875, min(max(lobeRGB.r, max(lobeRGB.g, lobeRGB.b)), 0.0)) * uSharp;
  vec3 col = (lobe * (b + d + f + h) + e) / (4.0 * lobe + 1.0);
  oCol = vec4(clamp(col, 0.0, 1.0), 1.0);
}}`;

function makeProg(vsSrc, fsSrc) {{
  const vs = gl.createShader(gl.VERTEX_SHADER); gl.shaderSource(vs, vsSrc); gl.compileShader(vs);
  const fs = gl.createShader(gl.FRAGMENT_SHADER); gl.shaderSource(fs, fsSrc); gl.compileShader(fs);
  const p = gl.createProgram(); gl.attachShader(p, vs); gl.attachShader(p, fs); gl.linkProgram(p);
  return p;
}}

let progCopy, progEasu, progRcas, vao, srcTex, midTex, midFbo, midW = 0, midH = 0;
if (gl) {{
  progCopy = makeProg(VS, FS_COPY);
  progEasu = makeProg(VS, FS_EASU);
  progRcas = makeProg(VS, FS_RCAS);
  vao = gl.createVertexArray();
  gl.bindVertexArray(vao);
  const vbo = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1,-1, 1,-1, -1,1, 1,1]), gl.STATIC_DRAW);
  gl.enableVertexAttribArray(0);
  gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
  srcTex = gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D, srcTex);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  midTex = gl.createTexture();
  midFbo = gl.createFramebuffer();
}}

function renderBitmap(bmp) {{
  const targetW = fsrMode === 'quality' ? Math.max(bmp.width, Math.round(bmp.width * 1.5)) : bmp.width;
  const targetH = fsrMode === 'quality' ? Math.max(bmp.height, Math.round(bmp.height * 1.5)) : bmp.height;
  if (canvas.width !== targetW || canvas.height !== targetH) {{
    canvas.width = targetW; canvas.height = targetH;
  }}
  if (!gl) {{ ctx2d.drawImage(bmp, 0, 0, targetW, targetH); return; }}

  gl.bindTexture(gl.TEXTURE_2D, srcTex);
  gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, bmp);
  gl.bindVertexArray(vao);

  if (fsrMode === 'off') {{
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    gl.viewport(0, 0, targetW, targetH);
    gl.useProgram(progCopy);
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, srcTex);
    gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    return;
  }}

  if (midW !== targetW || midH !== targetH) {{
    midW = targetW; midH = targetH;
    gl.bindTexture(gl.TEXTURE_2D, midTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, midW, midH, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.bindFramebuffer(gl.FRAMEBUFFER, midFbo);
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, midTex, 0);
  }} else {{
    gl.bindFramebuffer(gl.FRAMEBUFFER, midFbo);
  }}
  gl.viewport(0, 0, midW, midH);
  if (fsrMode === 'quality') {{
    gl.useProgram(progEasu);
    gl.uniform2f(gl.getUniformLocation(progEasu, 'uInSize'), bmp.width, bmp.height);
    gl.uniform2f(gl.getUniformLocation(progEasu, 'uOutSize'), midW, midH);
  }} else {{
    gl.useProgram(progCopy);
  }}
  gl.activeTexture(gl.TEXTURE0);
  gl.bindTexture(gl.TEXTURE_2D, srcTex);
  gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);

  gl.bindFramebuffer(gl.FRAMEBUFFER, null);
  gl.viewport(0, 0, targetW, targetH);
  gl.useProgram(progRcas);
  gl.uniform1f(gl.getUniformLocation(progRcas, 'uSharp'), 0.35);
  gl.activeTexture(gl.TEXTURE0);
  gl.bindTexture(gl.TEXTURE_2D, midTex);
  gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
}}

let pending = null, busy = false, frames = 0, fpsTs = performance.now();
const ws = new WebSocket('ws://127.0.0.1:{port}/ws-stream?q=93&s=444');
ws.binaryType = 'blob';
ws.onmessage = async (ev) => {{
  pending = ev.data;
  if (busy) return;
  busy = true;
  try {{
    while (pending) {{
      const b = pending; pending = null;
      const bmp = await createImageBitmap(b);
      renderBitmap(bmp);
      frames++;
      const now = performance.now();
      if (now - fpsTs >= 1000) {{
        info.textContent = `${{bmp.width}}x${{bmp.height}} -> ${{canvas.width}}x${{canvas.height}} • ${{Math.round(frames * 1000 / (now - fpsTs))}} FPS`;
        frames = 0; fpsTs = now;
      }}
      bmp.close();
    }}
  }} finally {{ busy = false; }}
}};
</script>
</body>
</html>"""


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Open a clean pywebview window on Windows.")
    parser.add_argument("url", help="Target URL to open.")
    parser.add_argument("--title", default="Whale Desktop — Live View", help="Window title.")
    parser.add_argument("--width", type=int, default=1280, help="Initial window width.")
    parser.add_argument("--height", type=int, default=740, help="Initial window height.")
    parser.add_argument("--frameless", action="store_true", help="Open borderless window.")
    parser.add_argument("--stream-port", type=int, default=0, help="Open WebSocket + WebGL2 FSR viewer on given port.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    default_data = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "whale-desktop"
    data_dir = Path(os.environ.get("WHALE_DESKTOP_DATA") or default_data) / "webview_storage"
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        if args.stream_port > 0:
            webview.create_window(
                args.title,
                html=_build_stream_html(args.stream_port),
                width=max(360, args.width),
                height=max(240, args.height),
                frameless=args.frameless,
                resizable=True,
            )
        else:
            webview.create_window(
                args.title,
                args.url,
                width=max(360, args.width),
                height=max(240, args.height),
                frameless=args.frameless,
                resizable=True,
            )
        webview.start(gui="edgechromium", private_mode=False, storage_path=str(data_dir))
    except Exception:
        webbrowser.open(args.url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
