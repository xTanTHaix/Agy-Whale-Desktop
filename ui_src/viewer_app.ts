import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

interface ActiveOp {
  id: string;
  ts: string;
  text: string;
  status: "running" | "done" | "error";
}

interface BackupState {
  running: boolean;
  stage: string;
  progress: number;
  error?: string | null;
}

interface PollState {
  running: boolean;
  docker_online: boolean;
  container: string;
  state: string;
  novnc_url: string;
  backup_exists: boolean;
  backup_mb: number;
  backup_state?: BackupState;
  gpu_backend?: string;
  gl_renderer?: string;
  vk_device?: string;
  geometry?: string;
  image_mime?: string;
  image_b64?: string;
  active_ops?: ActiveOp[];
  logs?: string[];
  error?: string;
}

type ViewMode = "stream" | "png" | "vnc";
type FsrMode = "quality" | "rcas" | "off";

const app = new App({ name: "Whale Desktop", version: "1.1.188" }, {});

let currentState: PollState | null = null;
let autoRefresh = true;
let pollInFlight = false;
let actionInFlightCount = 0;
let streamInFlight = false;
let timerId: number | null = null;
let screenW = 1280;
let screenH = 720;
let zoomSetting = "fit";
let viewMode: ViewMode = "stream";
let fsrMode: FsrMode = "quality";
let keysArmed = false;
let activeVncSrc = "";
let streamFailStreak = 0;
let lastMetaPollTs = 0;
let fpsWindowStart = performance.now();
let fpsFrameCount = 0;
let measuredFps = 0;
let wsConn: WebSocket | null = null;
let wsConnected = false;
let wsReconnectAfter = 0;
let wsPendingBlob: Blob | null = null;
let wsDecoding = false;
let hasDrawnCanvasFrame = false;
let lastBitmap: ImageBitmap | null = null;

// 85ms pixel-square neon glow spinner state
let spinnerTick = 0;
let spinnerTimerId: number | null = null;

const elStatusBadge = document.getElementById("statusBadge") as HTMLElement;
const elMetaInfo = document.getElementById("metaInfo") as HTMLElement;
const elScreenCanvas = document.getElementById("screenCanvas") as HTMLCanvasElement;
const elScreenImg = document.getElementById("screenImg") as HTMLImageElement;
const elVncShell = document.getElementById("vncShell") as HTMLElement;
const elVncFrame = document.getElementById("vncFrame") as HTMLIFrameElement;
const elPlaceholder = document.getElementById("placeholder") as HTMLElement;
const elCoords = document.getElementById("coords") as HTMLElement;
const elLogs = document.getElementById("logs") as HTMLElement;
const elTypeInput = document.getElementById("typeInput") as HTMLInputElement;
const elResSelect = document.getElementById("resSelect") as HTMLSelectElement;
const elZoomSelect = document.getElementById("zoomSelect") as HTMLSelectElement;
const elFsrSelect = document.getElementById("fsrSelect") as HTMLSelectElement;
const btnStart = document.getElementById("btnStart") as HTMLButtonElement;
const btnStop = document.getElementById("btnStop") as HTMLButtonElement;
const btnMode = document.getElementById("btnMode") as HTMLButtonElement;
const btnKeys = document.getElementById("btnKeys") as HTMLButtonElement;
const btnCmd = document.getElementById("btnCmd") as HTMLButtonElement;
const btnNoVnc = document.getElementById("btnNoVnc") as HTMLButtonElement;
const btnBackup = document.getElementById("btnBackup") as HTMLButtonElement;
const btnLive = document.getElementById("btnLive") as HTMLButtonElement;
const btnRefresh = document.getElementById("btnRefresh") as HTMLButtonElement;
const btnSendText = document.getElementById("btnSendText") as HTMLButtonElement;
const elStage = document.getElementById("stage") as HTMLElement;

function getStreamEndpoints(): { httpBase: string; wsUrl: string } {
  const raw = currentState?.novnc_url || "http://127.0.0.1:16080/vnc.html";
  try {
    const u = new URL(raw);
    const httpBase = `${u.protocol}//${u.host}`;
    const wsProto = u.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${wsProto}//${u.host}/ws-stream?q=93&s=444`;
    return { httpBase, wsUrl };
  } catch {
    return {
      httpBase: "http://127.0.0.1:16080",
      wsUrl: "ws://127.0.0.1:16080/ws-stream?q=93&s=444",
    };
  }
}

// =========================================================================
// WebGL2 AMD FSR 1.0 (EASU + RCAS) Renderer with automatic 2D-Canvas fallback
// =========================================================================

const VS_QUAD = `#version 300 es
in vec2 aPos;
out vec2 vUv;
void main() {
  vUv = aPos * 0.5 + 0.5;
  gl_Position = vec4(aPos, 0.0, 1.0);
}`;

const FS_COPY = `#version 300 es
precision highp float;
in vec2 vUv;
uniform sampler2D uTex;
out vec4 oCol;
void main() {
  oCol = texture(uTex, vec2(vUv.x, 1.0 - vUv.y));
}`;

// GLSL ES 3.00 port of AMD FidelityFX FSR 1.0 EASU using explicit texelFetch()
const FS_FSR_EASU = `#version 300 es
precision highp float;
in vec2 vUv;
uniform sampler2D uTex;
uniform vec2 uInSize;
out vec4 oCol;

float luma(vec3 c) { return dot(c, vec3(0.299, 0.587, 0.114)); }

void easuTap(inout vec3 aC, inout float aW, vec2 off, vec2 dir, vec2 len, float lob, float clp, vec3 c) {
  vec2 v;
  v.x = (off.x * dir.x) + (off.y * dir.y);
  v.y = (off.x * (-dir.y)) + (off.y * dir.x);
  v *= len;
  float d2 = min(dot(v, v), clp);
  float wB = 0.4 * d2 - 1.0;
  float wA = lob * d2 - 1.0;
  wB *= wB;
  wA *= wA;
  wB = 1.5625 * wB - 0.5625;
  float w = wB * wA;
  aC += c * w;
  aW += w;
}

void easuSet(inout vec2 dir, inout float len, vec2 pp, bool biS, bool biT, bool biU, bool biV,
             float lA, float lB, float lC, float lD, float lE) {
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
}

vec3 fetchPx(ivec2 p) {
  ivec2 c = clamp(p, ivec2(0), ivec2(uInSize) - 1);
  return texelFetch(uTex, c, 0).rgb;
}

void main() {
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
}`;

const FS_FSR_RCAS = `#version 300 es
precision highp float;
in vec2 vUv;
uniform sampler2D uTex;
uniform float uSharp;
out vec4 oCol;
void main() {
  ivec2 sz = textureSize(uTex, 0);
  ivec2 p = ivec2(gl_FragCoord.xy);
  vec3 b = texelFetch(uTex, clamp(p + ivec2(0, -1), ivec2(0), sz - 1), 0).rgb;
  vec3 d = texelFetch(uTex, clamp(p + ivec2(-1, 0), ivec2(0), sz - 1), 0).rgb;
  vec3 e = texelFetch(uTex, clamp(p, ivec2(0), sz - 1), 0).rgb;
  vec3 f = texelFetch(uTex, clamp(p + ivec2(1, 0), ivec2(0), sz - 1), 0).rgb;
  vec3 h = texelFetch(uTex, clamp(p + ivec2(0, 1), ivec2(0), sz - 1), 0).rgb;
  vec3 mn = min(min(min(b, d), min(f, h)), e);
  vec3 mx = max(max(max(b, d), max(f, h)), e);
  vec3 hitMin = mn / max(4.0 * mx, vec3(1e-5));
  vec3 hitMax = (1.0 - mx) / max(4.0 * mn - 4.0, vec3(-1e-5));
  vec3 lobeRGB = max(-hitMin, hitMax);
  float lobe = max(-0.1875, min(max(lobeRGB.r, max(lobeRGB.g, lobeRGB.b)), 0.0)) * uSharp;
  vec3 col = (lobe * (b + d + f + h) + e) / (4.0 * lobe + 1.0);
  oCol = vec4(clamp(col, 0.0, 1.0), 1.0);
}`;

interface GlFsrState {
  gl: WebGL2RenderingContext;
  progCopy: WebGLProgram;
  progEasu: WebGLProgram;
  progRcas: WebGLProgram;
  vao: WebGLVertexArrayObject;
  srcTex: WebGLTexture;
  midTex: WebGLTexture;
  midFbo: WebGLFramebuffer;
  midW: number;
  midH: number;
}

function compileShader(gl: WebGL2RenderingContext, type: number, src: string): WebGLShader | null {
  const sh = gl.createShader(type);
  if (!sh) return null;
  gl.shaderSource(sh, src);
  gl.compileShader(sh);
  if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
    gl.deleteShader(sh);
    return null;
  }
  return sh;
}

function createProgram(gl: WebGL2RenderingContext, vsSrc: string, fsSrc: string): WebGLProgram | null {
  const vs = compileShader(gl, gl.VERTEX_SHADER, vsSrc);
  const fs = compileShader(gl, gl.FRAGMENT_SHADER, fsSrc);
  if (!vs || !fs) return null;
  const prog = gl.createProgram();
  if (!prog) return null;
  gl.attachShader(prog, vs);
  gl.attachShader(prog, fs);
  gl.linkProgram(prog);
  if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
    gl.deleteProgram(prog);
    return null;
  }
  return prog;
}

function initWebGlFsr(): GlFsrState | null {
  const gl = elScreenCanvas.getContext("webgl2", {
    alpha: false,
    antialias: false,
    preserveDrawingBuffer: false,
  });
  if (!gl) return null;

  const progCopy = createProgram(gl, VS_QUAD, FS_COPY);
  const progEasu = createProgram(gl, VS_QUAD, FS_FSR_EASU);
  const progRcas = createProgram(gl, VS_QUAD, FS_FSR_RCAS);
  const vao = gl.createVertexArray();
  const srcTex = gl.createTexture();
  const midTex = gl.createTexture();
  const midFbo = gl.createFramebuffer();
  if (!progCopy || !progEasu || !progRcas || !vao || !srcTex || !midTex || !midFbo) return null;

  gl.bindVertexArray(vao);
  const vbo = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
  gl.enableVertexAttribArray(0);
  gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);

  gl.bindTexture(gl.TEXTURE_2D, srcTex);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

  return { gl, progCopy, progEasu, progRcas, vao, srcTex, midTex, midFbo, midW: 0, midH: 0 };
}

const glFsr = initWebGlFsr();
const ctx2d = glFsr ? null : elScreenCanvas.getContext("2d");

function renderBitmapToCanvas(bitmap: ImageBitmap): void {
  const srcW = bitmap.width;
  const srcH = bitmap.height;
  if (srcW !== screenW || srcH !== screenH) {
    screenW = srcW;
    screenH = srcH;
    applyScaleStyles();
  }

  const outW = glFsr && fsrMode === "quality" ? Math.min(2880, Math.round(srcW * 1.5)) : srcW;
  const outH = glFsr && fsrMode === "quality" ? Math.min(1800, Math.round(srcH * 1.5)) : srcH;
  if (elScreenCanvas.width !== outW || elScreenCanvas.height !== outH) {
    elScreenCanvas.width = outW;
    elScreenCanvas.height = outH;
  }

  if (!glFsr) {
    if (ctx2d) ctx2d.drawImage(bitmap, 0, 0, outW, outH);
    hasDrawnCanvasFrame = true;
    return;
  }

  const { gl, progCopy, progEasu, progRcas, vao, srcTex, midTex, midFbo } = glFsr;
  gl.bindTexture(gl.TEXTURE_2D, srcTex);
  gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, bitmap);
  gl.bindVertexArray(vao);

  if (fsrMode === "off") {
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    gl.viewport(0, 0, outW, outH);
    gl.useProgram(progCopy);
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, srcTex);
    gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    hasDrawnCanvasFrame = true;
    return;
  }

  if (glFsr.midW !== outW || glFsr.midH !== outH) {
    glFsr.midW = outW;
    glFsr.midH = outH;
    gl.bindTexture(gl.TEXTURE_2D, midTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, outW, outH, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.bindFramebuffer(gl.FRAMEBUFFER, midFbo);
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, midTex, 0);
  } else {
    gl.bindFramebuffer(gl.FRAMEBUFFER, midFbo);
  }

  gl.viewport(0, 0, outW, outH);
  if (fsrMode === "quality") {
    gl.useProgram(progEasu);
    gl.uniform2f(gl.getUniformLocation(progEasu, "uInSize"), srcW, srcH);
  } else {
    gl.useProgram(progCopy);
  }
  gl.activeTexture(gl.TEXTURE0);
  gl.bindTexture(gl.TEXTURE_2D, srcTex);
  gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);

  gl.bindFramebuffer(gl.FRAMEBUFFER, null);
  gl.viewport(0, 0, outW, outH);
  gl.useProgram(progRcas);
  gl.uniform1f(gl.getUniformLocation(progRcas, "uSharp"), 0.35);
  gl.activeTexture(gl.TEXTURE0);
  gl.bindTexture(gl.TEXTURE_2D, midTex);
  gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
  hasDrawnCanvasFrame = true;
}

// =========================================================================
// 85ms Pixel-Square Neon Glow Ring Renderer for Activity Logs
// =========================================================================

// 8 pixel-square positions around a wider 15x15 circle (3x3 px squares)
const RING_COORDS: Array<[number, number]> = [
  [6, 0],
  [10, 2],
  [12, 6],
  [10, 10],
  [6, 12],
  [2, 10],
  [0, 6],
  [2, 2],
];

function renderLogIconHtml(status: "running" | "done" | "error", text: string): string {
  if (status === "running") {
    const rects = RING_COORDS.map(([x, y], idx) => {
      const dist = (spinnerTick - idx + 8) % 8;
      let fill = "#1e293b";
      let opacity = "0.28";
      let filter = "";
      if (dist === 0) {
        fill = "#67e8f9";
        opacity = "1";
        filter = ' style="filter:drop-shadow(0 0 3px #22d3ee)"';
      } else if (dist === 1) {
        fill = "#22d3ee";
        opacity = "0.85";
      } else if (dist === 2) {
        fill = "#38bdf8";
        opacity = "0.55";
      } else if (dist === 3) {
        fill = "#0284c7";
        opacity = "0.35";
      }
      return `<rect x="${x}" y="${y}" width="3" height="3" rx="0.4" fill="${fill}" opacity="${opacity}"${filter}/>`;
    }).join("");
    return `<svg width="15" height="15" viewBox="0 0 15 15" aria-hidden="true">${rects}</svg>`;
  }
  if (status === "error") {
    return `<svg width="15" height="15" viewBox="0 0 15 15" aria-hidden="true"><path d="M3 3L12 12M12 3L3 12" stroke="#f87171" stroke-width="2.2" stroke-linecap="square"/></svg>`;
  }
  const isBackup = text.toLowerCase().includes("backup saved");
  if (isBackup) {
    return `<svg width="15" height="15" viewBox="0 0 15 15" aria-hidden="true" style="filter:drop-shadow(0 0 2px #22c55e)"><path d="M2.5 8L6 11.5L12.5 4" fill="none" stroke="#4ade80" stroke-width="2.3" stroke-linecap="square"/></svg>`;
  }
  return `<svg width="15" height="15" viewBox="0 0 15 15" aria-hidden="true"><path d="M2.5 8L6 11.5L12.5 4" fill="none" stroke="#4ade80" stroke-width="2.1" stroke-linecap="square"/></svg>`;
}

function renderLogs(ops: ActiveOp[] | undefined, fallbackLogs: string[] | undefined): void {
  let rows: ActiveOp[] = Array.isArray(ops) && ops.length > 0 ? ops.slice(-6) : [];
  if (rows.length === 0 && Array.isArray(fallbackLogs) && fallbackLogs.length > 0) {
    rows = fallbackLogs.slice(-6).map((line, i) => {
      const m = line.trim().match(/^\[(\d{2}:\d{2}:\d{2})\]\s*(.*)$/);
      return {
        id: `fb-${i}`,
        ts: m ? m[1] : "--:--:--",
        text: m ? m[2] : line.trim(),
        status: "done",
      };
    });
  }

  if (rows.length === 0) {
    elLogs.textContent = "No activity yet.";
    stopSpinnerLoop();
    return;
  }

  elLogs.innerHTML = "";
  let hasRunning = false;
  for (const row of rows) {
    if (row.status === "running") hasRunning = true;
    const div = document.createElement("div");
    div.className = `log-row ${row.status}`;
    const iconSpan = document.createElement("span");
    iconSpan.className = "log-icon";
    iconSpan.innerHTML = renderLogIconHtml(row.status, row.text);
    const tsSpan = document.createElement("span");
    tsSpan.className = "log-ts";
    tsSpan.textContent = `[${row.ts}]`;
    const msgSpan = document.createElement("span");
    msgSpan.className = "log-msg";
    const prefixEmoji = row.status === "done" && row.text.toLowerCase().includes("backup saved") ? "🐳 " : "";
    msgSpan.textContent = `${prefixEmoji}${row.text}`;
    div.append(iconSpan, tsSpan, msgSpan);
    elLogs.appendChild(div);
  }

  if (hasRunning) {
    ensureSpinnerLoop();
  } else {
    stopSpinnerLoop();
  }
}

function ensureSpinnerLoop(): void {
  if (spinnerTimerId !== null) return;
  spinnerTimerId = window.setInterval(() => {
    spinnerTick = (spinnerTick + 1) % 8;
    if (currentState) {
      renderLogs(currentState.active_ops, currentState.logs);
    }
  }, 85);
}

function stopSpinnerLoop(): void {
  if (spinnerTimerId !== null) {
    window.clearInterval(spinnerTimerId);
    spinnerTimerId = null;
  }
}

// =========================================================================
// Layout, Visibility & State Synchronization
// =========================================================================

function updateGeometry(geomStr?: string): void {
  if (!geomStr) return;
  const parts = geomStr.split(/[x\s]+/).map((n) => parseInt(n, 10));
  if (parts[0] > 0 && parts[1] > 0 && (parts[0] !== screenW || parts[1] !== screenH)) {
    screenW = parts[0];
    screenH = parts[1];
    const geomKey = `${screenW}x${screenH}`;
    const hasOption = Array.from(elResSelect.options).some((opt) => opt.value === geomKey);
    if (!hasOption) {
      const customOpt = document.createElement("option");
      customOpt.value = geomKey;
      customOpt.textContent = `${screenW}×${screenH}`;
      elResSelect.appendChild(customOpt);
    }
    elResSelect.value = geomKey;
    applyScaleStyles();
  }
}

function updateMetaBar(mimeTag: string): void {
  const bState = currentState?.backup_state;
  let backupTxt = currentState?.backup_exists ? `Backup: ${currentState.backup_mb} MB` : "No backup yet";
  if (bState?.running) {
    backupTxt = `Backup ${bState.stage} (${bState.progress}%)...`;
  } else if (bState?.stage === "error" && bState.error) {
    backupTxt = `Backup err: ${bState.error.slice(0, 32)}`;
  }

  const zoomLabel = zoomSetting === "fit" ? "Fit" : `${Math.round(parseFloat(zoomSetting) * 100)}%`;
  const fpsTxt = measuredFps > 0 ? ` • ${measuredFps} FPS` : "";
  const fsrTag = glFsr ? (fsrMode === "quality" ? " + FSR-Q" : fsrMode === "rcas" ? " + RCAS" : "") : "";
  const gpuTag = currentState?.gpu_backend ? ` • ${currentState.gpu_backend}` : "";
  elMetaInfo.textContent = `${screenW}×${screenH} @ ${zoomLabel} (${mimeTag}${fsrTag}${fpsTxt}${gpuTag})  |  ${backupTxt}`;
}

function recordFrameTick(): void {
  fpsFrameCount += 1;
  const now = performance.now();
  const elapsed = now - fpsWindowStart;
  if (elapsed >= 1000) {
    measuredFps = Math.round((fpsFrameCount * 1000) / elapsed);
    fpsFrameCount = 0;
    fpsWindowStart = now;
  }
}

function applyScaleStyles(): void {
  const availW = Math.max(200, (elStage?.clientWidth || 720) - 10);
  const availH = Math.max(120, (elStage?.clientHeight || 420) - 10);
  const fitFactor = Math.min(availW / screenW, availH / screenH);

  let factor = fitFactor;
  if (zoomSetting !== "fit") {
    const requested = parseFloat(zoomSetting);
    factor = Number.isFinite(requested) && requested > 0 ? requested : fitFactor;
  }

  const boxW = Math.max(160, Math.round(screenW * factor));
  const boxH = Math.max(100, Math.round(screenH * factor));

  elStage.style.overflow = zoomSetting === "fit" ? "hidden" : "auto";
  elScreenCanvas.style.width = `${boxW}px`;
  elScreenCanvas.style.height = `${boxH}px`;
  elScreenImg.style.width = `${boxW}px`;
  elScreenImg.style.height = `${boxH}px`;
  const nearNative = Math.abs(boxW - screenW) <= 4 && Math.abs(boxH - screenH) <= 4;
  elScreenCanvas.style.imageRendering = nearNative && fsrMode === "off" ? "pixelated" : "auto";

  if (viewMode === "vnc") {
    elVncShell.style.width = `${boxW}px`;
    elVncShell.style.height = `${boxH}px`;
    elVncFrame.style.width = `${screenW}px`;
    elVncFrame.style.height = `${screenH}px`;
    elVncFrame.style.transform = `scale(${factor})`;
  }
}

if (typeof ResizeObserver !== "undefined" && elStage) {
  new ResizeObserver(() => applyScaleStyles()).observe(elStage);
}

function syncStageVisibility(): void {
  const running = Boolean(currentState?.running);
  if (!running) {
    closeStreamSocket();
    elScreenCanvas.style.display = "none";
    elScreenImg.style.display = "none";
    elVncShell.style.display = "none";
    if (activeVncSrc) {
      elVncFrame.src = "about:blank";
      activeVncSrc = "";
    }
    elPlaceholder.style.display = "flex";
    return;
  }

  if (viewMode === "vnc") {
    closeStreamSocket();
    const { httpBase } = getStreamEndpoints();
    const baseUrl = currentState?.novnc_url || `${httpBase}/vnc_lite.html?autoconnect=1&resize=off`;
    const desired = baseUrl.replace("vnc.html", "vnc_lite.html").replace(/resize=\w+/g, "resize=off");
    if (activeVncSrc !== desired) {
      activeVncSrc = desired;
      elVncFrame.src = desired;
    }
    elScreenCanvas.style.display = "none";
    elScreenImg.style.display = "none";
    elPlaceholder.style.display = "none";
    elVncShell.style.display = "block";
    applyScaleStyles();
    return;
  }

  if (viewMode !== "stream") closeStreamSocket();
  if (activeVncSrc) {
    elVncFrame.src = "about:blank";
    activeVncSrc = "";
  }
  elVncShell.style.display = "none";
  if (hasDrawnCanvasFrame) {
    elScreenCanvas.style.display = "block";
    elScreenImg.style.display = "none";
    elPlaceholder.style.display = "none";
    applyScaleStyles();
  } else if (elScreenImg.src) {
    elScreenCanvas.style.display = "none";
    elScreenImg.style.display = "block";
    elPlaceholder.style.display = "none";
    applyScaleStyles();
  } else {
    elScreenCanvas.style.display = "none";
    elScreenImg.style.display = "none";
    elPlaceholder.style.display = "flex";
  }
}

async function drawBlobToCanvas(blob: Blob): Promise<void> {
  const bitmap = await createImageBitmap(blob);
  if (lastBitmap) lastBitmap.close();
  lastBitmap = bitmap;
  renderBitmapToCanvas(bitmap);
}

function applyState(state: PollState | undefined): void {
  if (!state) return;
  currentState = state;

  const isPaused = state.state === "paused";
  elStatusBadge.textContent = state.running ? "RUNNING" : state.state.toUpperCase();
  elStatusBadge.className = "badge " + (state.running ? "ok" : isPaused ? "warn" : "off");
  updateGeometry(state.geometry);

  const backupRunning = Boolean(state.backup_state?.running);
  btnBackup.disabled = backupRunning || (!state.running && !state.docker_online);
  btnBackup.textContent = backupRunning ? `Saving ${state.backup_state?.progress ?? 0}%` : "Save Backup";

  if (state.image_b64 && (viewMode !== "stream" || streamFailStreak > 0 || !hasDrawnCanvasFrame)) {
    const mime = state.image_mime || "image/png";
    const dataUrl = `data:${mime};base64,${state.image_b64}`;
    elScreenImg.src = dataUrl;
    void fetch(dataUrl)
      .then((r) => r.blob())
      .then((b) => drawBlobToCanvas(b))
      .then(() => {
        recordFrameTick();
        updateMetaBar(mime === "image/jpeg" ? "JPEG-444" : "PNG");
        syncStageVisibility();
      })
      .catch(() => {
        syncStageVisibility();
      });
  } else if (!state.running) {
    hasDrawnCanvasFrame = false;
    elPlaceholder.textContent = state.error
      ? state.error
      : "Whale Desktop is stopped. Click Start to boot container.";
    updateMetaBar("OFFLINE");
    syncStageVisibility();
  } else {
    updateMetaBar(viewMode === "stream" ? (wsConnected ? "WS-444" : "STREAM") : viewMode === "vnc" ? "VNC" : "PNG");
    syncStageVisibility();
  }

  btnStart.disabled = state.running;
  btnStop.disabled = !state.running;
  elResSelect.disabled = !state.running;

  renderLogs(state.active_ops, state.logs);
}

async function callAppTool(name: string, args: Record<string, unknown> = {}): Promise<PollState | undefined> {
  const isPoll = name === "app_poll_screen";
  if (isPoll && (pollInFlight || actionInFlightCount > 0)) return undefined;
  if (isPoll) pollInFlight = true;
  else actionInFlightCount += 1;

  try {
    const res = await app.callServerTool({ name, arguments: args });
    const sc = res?.structuredContent as PollState | undefined;
    if (sc) applyState(sc);
    return sc;
  } catch (err) {
    elMetaInfo.textContent = `Error: ${err instanceof Error ? err.message : String(err)}`;
    return undefined;
  } finally {
    if (isPoll) pollInFlight = false;
    else actionInFlightCount = Math.max(0, actionInFlightCount - 1);
  }
}

function closeStreamSocket(): void {
  wsConnected = false;
  wsPendingBlob = null;
  if (wsConn) {
    try {
      wsConn.close();
    } catch {
      // Ignore socket close error
    }
    wsConn = null;
  }
}

async function drainWsFrames(): Promise<void> {
  if (wsDecoding) return;
  wsDecoding = true;
  try {
    while (wsPendingBlob && viewMode === "stream" && autoRefresh && !document.hidden) {
      const nextBlob = wsPendingBlob;
      wsPendingBlob = null;
      await drawBlobToCanvas(nextBlob);
      streamFailStreak = 0;
      recordFrameTick();
      updateMetaBar("WS-STREAM");
      syncStageVisibility();
    }
  } catch {
    // Next frame overwrites cleanly
  } finally {
    wsDecoding = false;
  }
}

function ensureStreamSocket(): boolean {
  if (wsConn && (wsConn.readyState === WebSocket.OPEN || wsConn.readyState === WebSocket.CONNECTING)) {
    return wsConnected;
  }
  const now = performance.now();
  if (now < wsReconnectAfter) return false;
  try {
    const { wsUrl } = getStreamEndpoints();
    const sock = new WebSocket(wsUrl);
    sock.binaryType = "blob";
    wsConn = sock;
    sock.onopen = () => {
      wsConnected = true;
      streamFailStreak = 0;
    };
    sock.onmessage = (ev) => {
      if (!(ev.data instanceof Blob) || viewMode !== "stream" || !autoRefresh || document.hidden) return;
      wsPendingBlob = ev.data;
      void drainWsFrames();
    };
    sock.onerror = () => {
      wsConnected = false;
    };
    sock.onclose = () => {
      if (wsConn === sock) wsConn = null;
      wsConnected = false;
      wsReconnectAfter = performance.now() + 1500;
    };
  } catch {
    wsReconnectAfter = now + 2000;
  }
  return wsConnected;
}

async function fetchStreamFrame(): Promise<boolean> {
  if (streamInFlight || !currentState?.running) return false;
  streamInFlight = true;
  try {
    const { httpBase } = getStreamEndpoints();
    const resp = await fetch(`${httpBase}/frame.jpg?q=93&s=444&t=${Date.now()}`, {
      cache: "no-store",
      mode: "cors",
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const geom = resp.headers.get("X-Whale-Geometry") || undefined;
    const blob = await resp.blob();
    await drawBlobToCanvas(blob);

    streamFailStreak = 0;
    updateGeometry(geom);
    recordFrameTick();
    updateMetaBar("STREAM");
    syncStageVisibility();
    return true;
  } catch {
    streamFailStreak += 1;
    return false;
  } finally {
    streamInFlight = false;
  }
}

function scheduleNextPoll(delayMs = 34): void {
  if (timerId !== null) window.clearTimeout(timerId);
  timerId = window.setTimeout(async () => {
    let nextDelay = 1200;
    if (autoRefresh && !document.hidden) {
      const now = performance.now();
      const backupActive = Boolean(currentState?.backup_state?.running);
      const hasRunningOp = Boolean(currentState?.active_ops?.some((op) => op.status === "running"));
      const metaInterval = backupActive || hasRunningOp ? 900 : 2500;

      if (!currentState?.running) {
        // Keep polling even in Stream mode while stopped so external starts / unpauses appear automatically
        if (now - lastMetaPollTs > 1400) {
          lastMetaPollTs = now;
          await callAppTool("app_poll_screen", {});
        }
        nextDelay = 1400;
      } else if (viewMode === "stream") {
        const wsLive = ensureStreamSocket();
        if (wsLive) {
          if (now - lastMetaPollTs > metaInterval) {
            lastMetaPollTs = now;
            void callAppTool("app_poll_screen", {});
          }
          nextDelay = 250;
        } else {
          const ok = await fetchStreamFrame();
          if (!ok && streamFailStreak >= 3) {
            await callAppTool("app_poll_screen", {});
            nextDelay = 150;
          } else {
            if (now - lastMetaPollTs > metaInterval) {
              lastMetaPollTs = now;
              void callAppTool("app_poll_screen", {});
            }
            nextDelay = ok ? 16 : 220;
          }
        }
      } else if (viewMode === "png") {
        await callAppTool("app_poll_screen", {});
        nextDelay = 80;
      } else if (viewMode === "vnc" && now - lastMetaPollTs > metaInterval) {
        lastMetaPollTs = now;
        await callAppTool("app_poll_screen", {});
        nextDelay = 1000;
      }
    }
    scheduleNextPoll(nextDelay);
  }, delayMs);
}

app.ontoolinput = () => {
  elStatusBadge.textContent = "LOADING";
};

app.ontoolresult = (result) => {
  applyState(result?.structuredContent as PollState | undefined);
};

app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

btnStart.addEventListener("click", () => {
  elStatusBadge.textContent = "STARTING";
  btnStart.disabled = true;
  void callAppTool("app_control", { op: "start" });
});

btnStop.addEventListener("click", () => {
  btnStop.disabled = true;
  void callAppTool("app_control", { op: "stop" });
});

elResSelect.addEventListener("change", () => {
  const parts = elResSelect.value.split("x").map((n) => parseInt(n, 10));
  if (parts.length === 2 && parts[0] > 0 && parts[1] > 0) {
    elMetaInfo.textContent = `Resizing to ${parts[0]}x${parts[1]}...`;
    void callAppTool("app_resize", { width: parts[0], height: parts[1] });
  }
});

elZoomSelect.addEventListener("change", () => {
  zoomSetting = elZoomSelect.value;
  syncStageVisibility();
  updateMetaBar(viewMode === "stream" ? (wsConnected ? "WS-444" : "STREAM") : viewMode === "vnc" ? "VNC" : "PNG");
});

elFsrSelect.addEventListener("change", () => {
  fsrMode = (elFsrSelect.value as FsrMode) || "quality";
  if (lastBitmap) {
    renderBitmapToCanvas(lastBitmap);
  }
  updateMetaBar(viewMode === "stream" ? (wsConnected ? "WS-444" : "STREAM") : viewMode === "vnc" ? "VNC" : "PNG");
});

btnMode.addEventListener("click", () => {
  viewMode = viewMode === "stream" ? "png" : viewMode === "png" ? "vnc" : "stream";
  btnMode.textContent =
    viewMode === "stream" ? "View: Stream" : viewMode === "png" ? "View: PNG" : "View: Live VNC";
  btnMode.classList.toggle("active", viewMode !== "png");
  measuredFps = 0;
  fpsFrameCount = 0;
  fpsWindowStart = performance.now();
  syncStageVisibility();
  updateMetaBar(viewMode === "stream" ? "WS-444" : viewMode === "vnc" ? "VNC" : "PNG");
});

btnKeys.addEventListener("click", () => {
  keysArmed = !keysArmed;
  btnKeys.textContent = keysArmed ? "Keys: ON" : "Keys: OFF";
  btnKeys.classList.toggle("active", keysArmed);
  elStage.classList.toggle("keys-armed", keysArmed);
  if (keysArmed) elStage.focus();
});

btnCmd.addEventListener("click", () => {
  void callAppTool("app_control", { op: "console" });
});

btnBackup.addEventListener("click", () => {
  if (btnBackup.disabled) return;
  btnBackup.disabled = true;
  btnBackup.textContent = "Saving...";
  elMetaInfo.textContent = "Starting non-blocking Docker image backup...";
  void callAppTool("app_control", { op: "save_image" });
});

btnNoVnc.addEventListener("click", () => {
  void callAppTool("app_control", { op: "open_webview" });
});

btnRefresh.addEventListener("click", () => {
  if (viewMode === "stream" && currentState?.running) {
    if (!ensureStreamSocket()) void fetchStreamFrame();
  }
  void callAppTool("app_poll_screen", {});
});

btnLive.addEventListener("click", () => {
  autoRefresh = !autoRefresh;
  btnLive.textContent = autoRefresh ? "Live: ON" : "Live: OFF";
  btnLive.classList.toggle("active", autoRefresh);
  if (!autoRefresh) closeStreamSocket();
  else if (viewMode === "stream" && currentState?.running) ensureStreamSocket();
});

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    closeStreamSocket();
  } else if (autoRefresh) {
    if (viewMode === "stream" && currentState?.running) {
      if (!ensureStreamSocket()) void fetchStreamFrame();
    } else if (!pollInFlight) {
      void callAppTool("app_poll_screen", {});
    }
  }
});

// =========================================================================
// Full Interactive Mouse (Click / Double-Click / Right-Click / Drag / Wheel) & Keyboard
// =========================================================================

function mapClientCoords(ev: MouseEvent, targetEl: HTMLElement): { x: number; y: number } | null {
  const rect = targetEl.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return null;
  const x = Math.max(0, Math.min(screenW - 1, Math.round(((ev.clientX - rect.left) / rect.width) * screenW)));
  const y = Math.max(0, Math.min(screenH - 1, Math.round(((ev.clientY - rect.top) / rect.height) * screenH)));
  return { x, y };
}

let dragOrigin: { x: number; y: number; button: string } | null = null;
let suppressNextClick = false;
let wheelLockTs = 0;

function attachPointerHandlers(targetEl: HTMLElement): void {
  targetEl.addEventListener("mousemove", (ev) => {
    const pt = mapClientCoords(ev, targetEl);
    if (pt) elCoords.textContent = `(${pt.x}, ${pt.y})`;
  });

  targetEl.addEventListener("mousedown", (ev) => {
    if (!currentState?.running) return;
    if (keysArmed) elStage.focus();
    const pt = mapClientCoords(ev, targetEl);
    if (!pt) return;
    const btn = ev.button === 2 ? "right" : ev.button === 1 ? "middle" : "left";
    dragOrigin = { x: pt.x, y: pt.y, button: btn };
  });

  targetEl.addEventListener("mouseup", (ev) => {
    if (!dragOrigin || !currentState?.running) return;
    const origin = dragOrigin;
    dragOrigin = null;
    const pt = mapClientCoords(ev, targetEl);
    if (!pt) return;
    const dist = Math.hypot(pt.x - origin.x, pt.y - origin.y);
    if (dist > 8) {
      suppressNextClick = true;
      void callAppTool("app_drag", { x1: origin.x, y1: origin.y, x2: pt.x, y2: pt.y, button: origin.button });
      return;
    }
    if (ev.button === 1) {
      void callAppTool("app_click", { x: pt.x, y: pt.y, button: "middle", clicks: 1 });
    }
  });

  targetEl.addEventListener("click", (ev) => {
    if (suppressNextClick) {
      suppressNextClick = false;
      return;
    }
    if (!currentState?.running) return;
    const pt = mapClientCoords(ev, targetEl);
    if (!pt) return;
    const clicks = ev.detail >= 2 ? 2 : 1;
    void callAppTool("app_click", { x: pt.x, y: pt.y, button: "left", clicks });
  });

  targetEl.addEventListener("contextmenu", (ev) => {
    ev.preventDefault();
    if (!currentState?.running) return;
    const pt = mapClientCoords(ev, targetEl);
    if (!pt) return;
    void callAppTool("app_click", { x: pt.x, y: pt.y, button: "right", clicks: 1 });
  });

  targetEl.addEventListener(
    "wheel",
    (ev) => {
      if (!currentState?.running) return;
      ev.preventDefault();
      const now = performance.now();
      if (now - wheelLockTs < 120) return;
      wheelLockTs = now;
      const pt = mapClientCoords(ev, targetEl);
      const dir = Math.abs(ev.deltaX) > Math.abs(ev.deltaY)
        ? ev.deltaX > 0 ? "right" : "left"
        : ev.deltaY > 0 ? "down" : "up";
      void callAppTool("app_scroll", { direction: dir, clicks: 3, x: pt?.x ?? null, y: pt?.y ?? null });
    },
    { passive: false }
  );
}

attachPointerHandlers(elScreenCanvas);
attachPointerHandlers(elScreenImg);

function mapDomKeyToX11(ev: KeyboardEvent): string | null {
  const keyMap: Record<string, string> = {
    Enter: "Return",
    Escape: "Escape",
    Tab: "Tab",
    Backspace: "BackSpace",
    Delete: "Delete",
    ArrowUp: "Up",
    ArrowDown: "Down",
    ArrowLeft: "Left",
    ArrowRight: "Right",
    Home: "Home",
    End: "End",
    PageUp: "Prior",
    PageDown: "Next",
    " ": "space",
  };
  if (["Control", "Shift", "Alt", "Meta"].includes(ev.key)) return null;
  const base = keyMap[ev.key] || (ev.key.length === 1 ? ev.key : ev.key);
  const mods: string[] = [];
  if (ev.ctrlKey) mods.push("ctrl");
  if (ev.altKey) mods.push("alt");
  if (ev.shiftKey && ev.key.length > 1) mods.push("shift");
  return mods.length > 0 ? `${mods.join("+")}+${base}` : base;
}

elStage.addEventListener("keydown", (ev) => {
  if (!keysArmed || !currentState?.running) return;
  if (document.activeElement === elTypeInput) return;
  const combo = mapDomKeyToX11(ev);
  if (!combo) return;
  ev.preventDefault();
  void callAppTool("app_key", { combo });
});

function sendText(): void {
  const txt = elTypeInput.value;
  if (!txt || !currentState?.running) return;
  elTypeInput.value = "";
  void callAppTool("app_type", { text: txt, enter: true });
}

btnSendText.addEventListener("click", sendText);
elTypeInput.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") {
    ev.preventDefault();
    sendText();
  }
});

app.connect().then(() => {
  scheduleNextPoll(120);
});
