// 打光画布 — ZZM_RelightCanvas 的前端画布。
//
// 左边是节点背后真正的照片（上游 image 输入的预览），画布上画形状：
//   矩形 / 椭圆（Shift 锁正圆）/ 光柱（从光源端拖到衰减端，做丁达尔光）/
//   曲线（点顶点，闭合后是平滑样条，可在面板里关掉平滑变直线多边形）
// 每层参数（曝光、色温、色调、对比、伽马、混合、发光、光色、羽化、强度、反相…）
// 存在节点隐藏控件 layers 里（JSON），由后端 nodes_relight_canvas.py 精算。
// 画布上的半透明色块只是形状示意，最终亮度/颜色以前端 Queue 跑完的结果为准。

import { api } from "/scripts/api.js";
import { app } from "/scripts/app.js";
import { BRAND, chainCallback, keepDomWidgetWidthAuto, notifyZzmChange } from "../shared/index.mjs?v=20261116";
import { keepKeyInField } from "../shared/canvas_passthrough.mjs?v=20261116";
import { upstreamNode, describeSourcePreview } from "../shared/input_preview.mjs?v=20261116";
import { WIDGET_FRAME, fillNodeHeight } from "../shared/panel_layout.mjs?v=20261116";
import { hideInputsInDef, hideWidget } from "../shared/widget_visibility.mjs?v=20261116";
import { commitWidgetValue } from "../shared/widget_card_math.mjs?v=20261116";

const NODE_CLASS = "ZZM_RelightCanvas";
const WIDGET_NAME = "zzmaus_relight_canvas";
const STATE_WIDGET = "ZZM_RELIGHT_CANVAS_STATE";
const SVG_NS = "http://www.w3.org/2000/svg";

const REF_W = 1000;                      // SVG 参考宽度（px，等价于归一化 × 1000）
const DEFAULT_SIZE = { width: 1024, height: 1024 };
const RAY_WIDTH = 0.07;                  // 新光柱默认宽度（相对图宽）

const MIN_WIDTH = 470;
const OPENING_WIDTH = 560;
const OPENING_ROOM = 240;
const BAR_HEIGHT = 26;
const CHIPS_HEIGHT = 22;
const CHIPS_GAP = 4;
const CHIPS_MAX_HEIGHT = CHIPS_HEIGHT * 2 + CHIPS_GAP; // 最多显示两排（每排 10 个），再多就滚动
const EDITOR_WIDTH = 212;                 // 右侧单列参数区宽度
const EDITOR_MIN = 380;                  // 单列参数区不滚动所需高度（10 行滑块 + 3~4 行选项）
const STAGE_MIN = 150;
const GAP = 6;
const MAIN_MIN = Math.max(STAGE_MIN, EDITOR_MIN);
const PANEL_MIN = BAR_HEIGHT + GAP + CHIPS_MAX_HEIGHT + GAP + MAIN_MIN;
const STAGE_MARGIN = 8;
const INPUT_SIDE = 1;                    // LiteGraph.INPUT
const FONT = `'Segoe UI',system-ui,'Microsoft YaHei',sans-serif`;
const MONO = `ui-monospace,"Cascadia Mono",Consolas,monospace`;

const PALETTE = ["#5fc9c0", "#e0a030", "#8a7cf0", "#6fc26a", "#e0607e", "#4aa3e8", "#c9b45e", "#e07a6a"];
const KIND_NAMES = { rect: "矩形", ellipse: "椭圆", ray: "光柱", poly: "曲线" };
const TOOL_ORDER = ["select", "rect", "ellipse", "ray", "poly"];
const TOOL_NAMES = { select: "选择", rect: "矩形", ellipse: "椭圆", ray: "光柱", poly: "曲线" };
const TOOL_HINTS = {
  select: "点形状选中 · 拖形状移动 · 拖圆点改大小",
  rect: "在照片上拖一个矩形（Shift 锁正方形）· 可连续画 · Esc 回选择",
  ellipse: "在照片上拖一个椭圆（Shift 锁正圆）· 可连续画 · Esc 回选择",
  ray: "从光源端拖到衰减端画一条光柱（Shift 锁 15°）· 可连续画 · Esc 回选择",
  poly: "依次点顶点 · 回车 / 双击 / 点回起点闭合 · Esc 取消 / 回选择",
};
const BLEND_OPTIONS = [
  ["normal", "正常"],
  ["screen", "滤色"],
  ["add", "相加"],
  ["multiply", "正片叠底"],
  ["softlight", "柔光"],
  ["overlay", "叠加"],
];
const CORNER_SIGNS = [[-1, -1], [1, -1], [1, 1], [-1, 1]];

const SLIDERS = [
  { key: "ev", label: "曝光", min: -4, max: 4, step: 0.05, scale: 1, decimals: 2, tooltip: "曝光（档）：正数提亮、负数压暗，调整的是原像素" },
  { key: "temp", label: "色温", min: -100, max: 100, step: 1, scale: 1, decimals: 0, tooltip: "色温：正数偏暖（加红减蓝），负数偏冷" },
  { key: "tint", label: "色调", min: -100, max: 100, step: 1, scale: 1, decimals: 0, tooltip: "色调：正数偏品红，负数偏绿" },
  { key: "contrast", label: "对比", min: 0.4, max: 1.8, step: 0.01, scale: 1, decimals: 2, tooltip: "对比：绕中灰压/提反差（1.00 = 不变）" },
  { key: "gamma", label: "伽马", min: 0.4, max: 2.2, step: 0.01, scale: 1, decimals: 2, tooltip: "伽马：大于 1 提亮暗部，小于 1 压暗暗部（1.00 = 不变）" },
  { key: "light", label: "发光", min: 0, max: 2, step: 0.01, scale: 1, decimals: 2, tooltip: "发光：在线性光里直接叠加彩色光，做光柱、光晕用" },
  { key: "feather", label: "羽化", min: 0, max: 0.3, step: 0.005, scale: 100, decimals: 1, unit: "%", tooltip: "羽化：柔边宽度（相对图短边的百分比）" },
  { key: "opacity", label: "强度", min: 0, max: 1, step: 0.01, scale: 100, decimals: 1, unit: "%", tooltip: "强度：这一层的总不透明度" },
  { key: "fade", label: "渐隐", min: 0, max: 1, step: 0.01, scale: 100, decimals: 1, unit: "%", tooltip: "渐隐：沿光柱从光源端到尾部衰减多少（100% = 尾端完全消失）", kinds: ["ray"] },
  { key: "width", label: "宽度", min: 0.005, max: 0.5, step: 0.005, scale: 100, decimals: 1, unit: "%", tooltip: "宽度：光柱的宽度（相对图宽）", kinds: ["ray"] },
  { key: "angle", label: "角度", min: -180, max: 180, step: 0.5, scale: 1, decimals: 1, unit: "°", tooltip: "角度：绕形状中心顺时针旋转", kinds: ["rect", "ellipse"] },
];

const clamp = (value, lo, hi) => Math.max(lo, Math.min(hi, value));
const findWidget = (node, name) => node?.widgets?.find((widget) => widget?.name === name) ?? null;
const cloneLayer = (layer) => JSON.parse(JSON.stringify(layer));
const round = (value, digits = 4) => Math.round(value * 10 ** digits) / 10 ** digits;

function displayValue(spec, value) {
  const text = (Number(value) * (spec.scale ?? 1)).toFixed(spec.decimals ?? 2);
  return /^-0\.?0*$/.test(text) ? text.slice(1) : text;
}

// ---------------------------------------------------------------------------
// 图层数据：缺省值、校验、序列化
// ---------------------------------------------------------------------------

function baseLayer(kind) {
  return {
    kind,
    feather: 0.03,
    opacity: 1,
    invert: false,
    ev: 0.7,
    temp: 0,
    tint: 0,
    contrast: 1,
    gamma: 1,
    blend: "normal",
    light: 0,
    color: "#ffe9c4",
  };
}

function newRay(p1, p2) {
  return {
    ...baseLayer("ray"),
    x1: p1.x, y1: p1.y, x2: p2.x, y2: p2.y,
    width: RAY_WIDTH, fade: 0.85,
    ev: 0, light: 0.85, color: "#fff1d0", feather: 0.02,
  };
}

function numOr(value, fallback, lo, hi) {
  const n = Number(value);
  return Number.isFinite(n) ? clamp(n, lo, hi) : fallback;
}

function parseLayers(text) {
  let data;
  try {
    data = typeof text === "string" ? JSON.parse(text) : text;
  } catch {
    return [];
  }
  const list = Array.isArray(data) ? data : data?.layers;
  if (!Array.isArray(list)) return [];
  const out = [];
  for (const item of list) {
    if (!item || typeof item !== "object" || !KIND_NAMES[item.kind]) continue;
    const base = {
      kind: item.kind,
      feather: numOr(item.feather, 0.03, 0, 0.5),
      opacity: numOr(item.opacity, 1, 0, 1),
      invert: item.invert === true,
      ev: numOr(item.ev, 0, -4, 4),
      temp: numOr(item.temp, 0, -100, 100),
      tint: numOr(item.tint, 0, -100, 100),
      contrast: numOr(item.contrast, 1, 0.4, 1.8),
      gamma: numOr(item.gamma, 1, 0.4, 2.2),
      blend: BLEND_OPTIONS.some(([id]) => id === item.blend) ? item.blend : "normal",
      light: numOr(item.light, 0, 0, 2),
      color: /^#[0-9a-fA-F]{6}$/.test(String(item.color ?? "")) ? String(item.color).toLowerCase() : "#fff1d0",
    };
    if (item.kind === "rect" || item.kind === "ellipse") {
      const w = numOr(item.w, 0, 0, 3);
      const h = numOr(item.h, 0, 0, 3);
      if (w <= 1e-4 || h <= 1e-4) continue;
      out.push({
        ...base,
        x: numOr(item.x, 0, -1, 2), y: numOr(item.y, 0, -1, 2), w, h,
        angle: numOr(item.angle, 0, -180, 180),
      });
    } else if (item.kind === "ray") {
      out.push({
        ...base,
        x1: numOr(item.x1, 0, -1, 2), y1: numOr(item.y1, 0, -1, 2),
        x2: numOr(item.x2, 0, -1, 2), y2: numOr(item.y2, 0, -1, 2),
        width: numOr(item.width, 0.06, 0.002, 0.9),
        fade: numOr(item.fade, 0.85, 0, 1),
      });
    } else {
      const points = Array.isArray(item.points)
        ? item.points
          .filter((p) => Array.isArray(p) && p.length >= 2)
          .map((p) => [numOr(p[0], 0, -1, 2), numOr(p[1], 0, -1, 2)])
        : [];
      if (points.length < 3) continue;
      out.push({ ...base, points: points.slice(0, 256), smooth: item.smooth !== false });
    }
  }
  return out;
}

function serializeLayers(layers) {
  return JSON.stringify({
    v: 1,
    layers: layers.map((layer) => {
      const base = {
        kind: layer.kind,
        feather: round(layer.feather, 4),
        opacity: round(layer.opacity, 3),
        invert: Boolean(layer.invert),
        ev: round(layer.ev, 3),
        temp: round(layer.temp, 1),
        tint: round(layer.tint, 1),
        contrast: round(layer.contrast, 3),
        gamma: round(layer.gamma, 3),
        blend: layer.blend,
        light: round(layer.light, 3),
        color: layer.color,
      };
      if (layer.kind === "ray") {
        Object.assign(base, {
          x1: round(layer.x1), y1: round(layer.y1), x2: round(layer.x2), y2: round(layer.y2),
          width: round(layer.width), fade: round(layer.fade, 3),
        });
      } else if (layer.kind === "poly") {
        Object.assign(base, {
          points: layer.points.map(([x, y]) => [round(x), round(y)]),
          smooth: layer.smooth !== false,
        });
      } else {
        Object.assign(base, {
          x: round(layer.x), y: round(layer.y), w: round(layer.w), h: round(layer.h),
          angle: round(layer.angle || 0, 2),
        });
      }
      return base;
    }),
  });
}

// ---------------------------------------------------------------------------
// 几何（SVG 参考坐标：refW=1000，refH=1000×图高/图宽，和像素空间等比）
// ---------------------------------------------------------------------------

function rotateVec(u, v, degrees) {
  const a = (degrees * Math.PI) / 180;
  const c = Math.cos(a);
  const s = Math.sin(a);
  return [u * c - v * s, u * s + v * c];
}

function boxFrame(layer, refW, refH) {
  return {
    cx: (layer.x + layer.w / 2) * refW,
    cy: (layer.y + layer.h / 2) * refH,
    hw: (layer.w / 2) * refW,
    hh: (layer.h / 2) * refH,
    angle: layer.angle || 0,
  };
}

function rectCornersRef(layer, refW, refH) {
  const f = boxFrame(layer, refW, refH);
  return CORNER_SIGNS.map(([sx, sy]) => {
    const [u, v] = rotateVec(sx * f.hw, sy * f.hh, f.angle);
    return [f.cx + u, f.cy + v];
  });
}

function rayGeomRef(layer, refW, refH) {
  const p1 = [layer.x1 * refW, layer.y1 * refH];
  const p2 = [layer.x2 * refW, layer.y2 * refH];
  const dx = p2[0] - p1[0];
  const dy = p2[1] - p1[1];
  const len = Math.hypot(dx, dy) || 1e-6;
  const d = [dx / len, dy / len];
  const n = [-d[1], d[0]];
  const hw = (layer.width * refW) / 2;
  return {
    p1, p2, d, n, len, hw,
    corners: [
      [p1[0] + n[0] * hw, p1[1] + n[1] * hw],
      [p1[0] - n[0] * hw, p1[1] - n[1] * hw],
      [p2[0] - n[0] * hw, p2[1] - n[1] * hw],
      [p2[0] + n[0] * hw, p2[1] + n[1] * hw],
    ],
  };
}

function splineRef(points, refW, refH, samples = 12) {
  const pts = points.map(([x, y]) => [x * refW, y * refH]);
  const n = pts.length;
  if (n < 3) return pts;
  const out = [];
  for (let i = 0; i < n; i += 1) {
    const p0 = pts[(i - 1 + n) % n];
    const p1 = pts[i];
    const p2 = pts[(i + 1) % n];
    const p3 = pts[(i + 2) % n];
    for (let k = 0; k < samples; k += 1) {
      const t = k / samples;
      const t2 = t * t;
      const t3 = t2 * t;
      out.push([0, 1].map((j) => 0.5 * (
        2 * p1[j]
        + (-p0[j] + p2[j]) * t
        + (2 * p0[j] - 5 * p1[j] + 4 * p2[j] - p3[j]) * t2
        + (-p0[j] + 3 * p1[j] - 3 * p2[j] + p3[j]) * t3
      )));
    }
  }
  return out;
}

function polyPointsRef(layer, refW, refH) {
  if (layer.smooth !== false && layer.points.length >= 3) return splineRef(layer.points, refW, refH);
  return layer.points.map(([x, y]) => [x * refW, y * refH]);
}

function pointsToPath(points, closed = true) {
  if (!points.length) return "";
  return points.map((p, i) => `${i ? "L" : "M"}${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(" ")
    + (closed ? " Z" : "");
}

function shiftLayer(layer, dx, dy) {
  if (layer.kind === "ray") {
    layer.x1 += dx; layer.y1 += dy; layer.x2 += dx; layer.y2 += dy;
  } else if (layer.kind === "poly") {
    layer.points = layer.points.map(([x, y]) => [x + dx, y + dy]);
  } else {
    layer.x += dx; layer.y += dy;
  }
}

function badgePoint(layer, refW, refH) {
  let pts;
  if (layer.kind === "ray") pts = rayGeomRef(layer, refW, refH).corners;
  else if (layer.kind === "poly") pts = layer.points.map(([x, y]) => [x * refW, y * refH]);
  else pts = rectCornersRef(layer, refW, refH);
  const xs = pts.map((p) => p[0]);
  const ys = pts.map((p) => p[1]);
  return [clamp(Math.min(...xs), 2, refW * 0.9), clamp(Math.min(...ys), 2, refH * 0.94)];
}

// ---------------------------------------------------------------------------
// 样式
// ---------------------------------------------------------------------------

function ensureCss() {
  if (document.getElementById("zzmaus-lc-css")) return;
  const style = document.createElement("style");
  style.id = "zzmaus-lc-css";
  style.textContent = `
.zzmaus-lc{box-sizing:border-box;width:100%;height:100%;display:flex;flex-direction:column;gap:${GAP}px;overflow:hidden;font:12px/1.3 ${FONT};color:var(--zzm-text,#edeef0)}
.zzmaus-lc *{box-sizing:border-box}
.zzmaus-lc [hidden]{display:none!important}
.zzmaus-lc-bar{flex:none;height:${BAR_HEIGHT}px;display:flex;align-items:center;gap:5px;min-width:0}
.zzmaus-lc-main{flex:1 1 auto;min-height:0;min-width:0;display:flex;gap:${GAP}px}
.zzmaus-lc-btn{flex:none;height:24px;display:inline-flex;align-items:center;gap:5px;padding:0 8px;border:1px solid var(--zzm-chip-line,#43484e);border-radius:4px;background:var(--zzm-chip-bg,#2e3135);color:var(--zzm-text,#edeef0);font:600 10.5px/1 ${FONT};cursor:pointer;white-space:nowrap}
.zzmaus-lc-btn:hover{border-color:var(--zzm-acc,#C05C43);background:var(--zzm-acc,#C05C43);color:#fff}
.zzmaus-lc-btn.on{border-color:var(--zzm-acc,#C05C43);background:var(--zzm-acc,#C05C43);color:#fff}
.zzmaus-lc-size{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;text-align:right;white-space:nowrap;color:var(--zzm-dim,#b0b4ba);font:600 10.5px ${MONO}}
.zzmaus-lc-size.warn{color:var(--zzm-acc-text,#e8a184)}
.zzmaus-lc-stage{flex:1 1 auto;min-width:0;min-height:0;position:relative;overflow:hidden;border:1px solid var(--zzm-line-soft,#363a3f);border-radius:6px;background:var(--zzm-view,#18191b);outline:none;touch-action:none}
.zzmaus-lc-stage:focus-visible{border-color:var(--zzm-acc,#C05C43)}
.zzmaus-lc-frame{position:absolute;overflow:hidden;background:var(--zzm-field,#212225);box-shadow:0 0 0 1px var(--zzm-line,#43484e);touch-action:none}
.zzmaus-lc-bg{position:absolute;inset:0;width:100%;height:100%;object-fit:fill;pointer-events:none;user-select:none;-webkit-user-drag:none}
.zzmaus-lc-svg{position:absolute;inset:0;width:100%;height:100%;display:block;touch-action:none;user-select:none;cursor:crosshair}
.zzmaus-lc-svg.select-mode{cursor:default}
.zzmaus-lc-svg.drawing-mode *{pointer-events:none!important}
.zzmaus-lc-shape{cursor:move}
.zzmaus-lc-shape.sel{stroke-linejoin:round}
.zzmaus-lc-handle{fill:#fff;stroke:var(--zzm-view,#18191b);pointer-events:all}
.zzmaus-lc-handle:hover{fill:var(--zzm-acc-hi,#f0763a)}
.zzmaus-lc-ghost{stroke:var(--zzm-acc,#C05C43);stroke-width:1.4;stroke-dasharray:5 4;fill:rgba(192,92,67,.12);pointer-events:none}
.zzmaus-lc-empty{position:absolute;inset:0;display:grid;place-items:center;padding:14px;text-align:center;color:var(--zzm-dim,#b0b4ba);font:12px/1.45 ${FONT};pointer-events:none}
.zzmaus-lc-readout{position:absolute;left:6px;bottom:5px;right:6px;z-index:8;padding:2px 6px;border-radius:4px;background:rgba(24,25,27,.78);color:var(--zzm-text,#edeef0);font:500 10.5px/1.4 ${FONT};pointer-events:none;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.zzmaus-lc-chips{flex:none;display:grid;grid-template-columns:repeat(10,minmax(0,1fr));gap:${CHIPS_GAP}px;min-height:${CHIPS_HEIGHT}px;max-height:${CHIPS_MAX_HEIGHT}px;min-width:0;overflow-y:auto;overflow-x:hidden;scrollbar-width:thin;scrollbar-color:var(--zzm-line-soft,#363a3f) transparent}
.zzmaus-lc-chip{width:100%;min-width:0;height:${CHIPS_HEIGHT}px;padding:0 4px;border:1px solid var(--zzm-chip-line,#43484e);border-radius:4px;background:var(--zzm-chip-bg,#2e3135);color:var(--zzm-text,#edeef0);font:500 10.5px/1 ${FONT};text-align:center;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;cursor:pointer}
.zzmaus-lc-chip:hover{border-color:var(--zzm-acc,#C05C43);color:#fff}
.zzmaus-lc-chip.on{border-color:var(--zzm-acc,#C05C43);background:var(--zzm-acc,#C05C43);color:#fff}
.zzmaus-lc-editor{flex:none;width:${EDITOR_WIDTH}px;min-height:0;display:flex;flex-direction:column;padding:6px 8px;overflow:hidden;border:1px solid var(--zzm-line-soft,#363a3f);border-radius:6px;background:var(--zzm-panel,#212225)}
.zzmaus-lc-body{flex:1 1 auto;min-height:0;min-width:0;display:flex;flex-direction:column;gap:5px;overflow-y:auto;overflow-x:hidden;scrollbar-width:thin;scrollbar-color:var(--zzm-line-soft,#363a3f) transparent}
.zzmaus-lc-head{flex:none;height:22px;display:flex;align-items:center;gap:4px;min-width:0}
.zzmaus-lc-head>b{flex:none;font:500 10.5px ${FONT};white-space:nowrap;margin-right:2px;color:var(--zzm-acc-text,#e8a184)}
.zzmaus-lc-spacer{flex:1 1 auto;min-width:0}
.zzmaus-lc-tool{flex:none;min-width:22px;height:22px;display:grid;place-items:center;padding:0 5px;border:1px solid var(--zzm-chip-line,#43484e);border-radius:4px;background:var(--zzm-chip-bg,#2e3135);color:var(--zzm-text,#edeef0);font:600 10.5px/1 ${FONT};cursor:pointer}
.zzmaus-lc-tool:hover{border-color:var(--zzm-acc,#C05C43);background:var(--zzm-acc,#C05C43);color:#fff}
.zzmaus-lc-tool.danger:hover{border-color:var(--zzm-err,#ff9592);background:color-mix(in srgb,var(--zzm-err,#ff9592) 24%,transparent);color:var(--zzm-text,#edeef0)}
.zzmaus-lc-grid{flex:none;display:flex;flex-direction:column;gap:2px;min-width:0}
.zzmaus-lc-cell{display:flex;align-items:center;gap:4px;height:23px;min-width:0}
.zzmaus-lc-cell-name{flex:none;width:28px;color:var(--zzm-dim,#b0b4ba);font:500 10.5px ${FONT}}
.zzmaus-lc-cell input[type=range]{flex:1 1 auto;min-width:36px;width:100%;height:16px;margin:0;padding:0;accent-color:var(--zzm-acc,#C05C43);background:transparent;cursor:pointer}
.zzmaus-lc-num{flex:none;width:46px;height:20px;padding:0 3px;border:1px solid var(--zzm-line-soft,#363a3f);border-radius:4px;background:var(--zzm-field,#212225);color:var(--zzm-text,#edeef0);font:600 10.5px/1 ${MONO};text-align:right;outline:none;appearance:textfield;-moz-appearance:textfield}
.zzmaus-lc-num::-webkit-outer-spin-button,.zzmaus-lc-num::-webkit-inner-spin-button{-webkit-appearance:none;margin:0}
.zzmaus-lc-num:hover{border-color:var(--zzm-line,#43484e)}
.zzmaus-lc-num:focus{border-color:var(--zzm-acc,#C05C43);color:#fff}
.zzmaus-lc-unit{flex:none;width:9px;color:var(--zzm-dim,#b0b4ba);font:600 10px ${MONO}}
.zzmaus-lc-opts{flex:none;display:flex;flex-direction:column;gap:2px;min-width:0;padding-top:6px}
.zzmaus-lc-opt{flex:none;display:flex;align-items:center;gap:6px;min-height:24px;color:var(--zzm-dim,#b0b4ba);font:500 10.5px ${FONT};white-space:nowrap;cursor:pointer;user-select:none}
.zzmaus-lc-opt-name{flex:none;width:28px;color:var(--zzm-dim,#b0b4ba);font:500 10.5px ${FONT}}
.zzmaus-lc-color{flex:none;width:60px;height:24px;margin:0;padding:2px;border:1px solid var(--zzm-line,#43484e);border-radius:4px;background:var(--zzm-field,#212225);cursor:pointer}
.zzmaus-lc-color:hover{border-color:var(--zzm-acc,#C05C43)}
.zzmaus-lc-color::-webkit-color-swatch-wrapper{padding:0}
.zzmaus-lc-color::-webkit-color-swatch{border:none;border-radius:2px}
.zzmaus-lc-opt select{flex:none;width:112px;height:22px;padding:0 4px;border:1px solid var(--zzm-line,#43484e);border-radius:4px;background:var(--zzm-field,#212225);color:var(--zzm-text,#edeef0);font:500 10.5px ${FONT};outline:none}
.zzmaus-lc-opt select:focus{border-color:var(--zzm-acc,#C05C43)}
.zzmaus-lc-opt input[type=checkbox]{width:18px;height:18px;margin:0;accent-color:var(--zzm-acc,#C05C43);cursor:pointer}
.zzmaus-lc-hint{flex:1 1 auto;display:grid;place-items:center;padding:4px 8px;text-align:center;color:var(--zzm-dim,#b0b4ba);font:11.5px/1.5 ${FONT}}
`;
  document.head.append(style);
}

// ---------------------------------------------------------------------------
// 小工具
// ---------------------------------------------------------------------------

function el(tag, className = "", text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function button(className, text, title, onClick) {
  const node = el("button", className, text);
  node.type = "button";
  if (title) node.title = title;
  node.addEventListener("click", (event) => {
    event.stopPropagation();
    onClick(event);
  });
  return node;
}

// ---------------------------------------------------------------------------
// 画布尺寸与背景
// ---------------------------------------------------------------------------

function layoutFrame(state) {
  if (state.disposed || !state.stage) return;
  const { width, height } = state.size;
  const roomW = Math.max(20, state.stage.clientWidth - STAGE_MARGIN * 2);
  const roomH = Math.max(20, state.stage.clientHeight - STAGE_MARGIN * 2);
  const scale = Math.min(roomW / width, roomH / height);
  const w = Math.max(10, Math.floor(width * scale));
  const h = Math.max(10, Math.floor(height * scale));
  state.frameW = w;
  state.frameH = h;
  state.refW = REF_W;
  state.refH = REF_W * (height / width);
  Object.assign(state.frame.style, {
    width: `${w}px`,
    height: `${h}px`,
    left: `${Math.round((state.stage.clientWidth - w) / 2)}px`,
    top: `${Math.round((state.stage.clientHeight - h) / 2)}px`,
  });
  state.svg.setAttribute("viewBox", `0 0 ${state.refW} ${state.refH}`);
  state.sizeEl.textContent = state.hasImage ? `${width} × ${height} · 输入图` : "未接图片 · 1:1";
  state.sizeEl.classList.toggle("warn", !state.hasImage);
  state.empty.hidden = state.hasImage || state.layers.length > 0;
  state.empty.textContent = state.hasImage
    ? "选上面的工具，在照片上画第一个形状"
    : "把照片接到 image 输入，画布会把它显示成底图";
  renderShapes(state);
}

function applySize(state, wh) {
  const width = wh?.[0] || DEFAULT_SIZE.width;
  const height = wh?.[1] || DEFAULT_SIZE.height;
  const key = `${width}x${height}|${wh ? 1 : 0}`;
  if (state.sizeKey === key) return;
  state.sizeKey = key;
  state.size = { width, height };
  state.hasImage = Boolean(wh);
  layoutFrame(state);
}

function backgroundWanted(state) {
  const source = upstreamNode(state.node, "image");
  const shown = describeSourcePreview(source);
  if (shown?.kind === "url") return shown.url;
  if (shown?.kind === "view" && !shown.isVideo) return api.apiURL(`/view?${shown.query}`);
  return "";
}

function refreshBackground(state) {
  if (state.disposed) return;
  const url = backgroundWanted(state);
  if (url === state.backgroundTried) return;
  state.backgroundTried = url;
  if (!url) {
    state.backgroundUrl = "";
    state.bg.hidden = true;
    state.bg.removeAttribute("src");
    applySize(state, null);
    return;
  }
  const picture = new Image();
  picture.onload = () => {
    if (state.disposed || state.backgroundTried !== url) return;
    state.bg.src = url;
    state.bg.hidden = false;
    state.backgroundUrl = url;
    applySize(state, [picture.naturalWidth, picture.naturalHeight]);
  };
  picture.onerror = () => {
    if (state.backgroundTried === url) {
      state.backgroundUrl = "";
      state.bg.hidden = true;
    }
  };
  picture.src = url;
}

// ---------------------------------------------------------------------------
// SVG 绘制
// ---------------------------------------------------------------------------

function makeHandle(state, index, kind, x, y, r, cursor) {
  const circle = document.createElementNS(SVG_NS, "circle");
  circle.setAttribute("cx", String(x));
  circle.setAttribute("cy", String(y));
  circle.setAttribute("r", String(r));
  circle.setAttribute("class", "zzmaus-lc-handle");
  circle.dataset.handle = kind;
  circle.style.cursor = cursor;
  circle.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    event.stopPropagation();
    event.preventDefault();
    state.stage.focus({ preventScroll: true });
    beginResize(state, index, kind, event);
  });
  return circle;
}

function handlesFor(state, layer, index, u, refW, refH) {
  const radius = 5.5 * u;
  const out = [];
  if (layer.kind === "rect" || layer.kind === "ellipse") {
    const corners = rectCornersRef(layer, refW, refH);
    corners.forEach(([x, y], i) => {
      out.push(makeHandle(state, index, `c${i}`, x, y, radius, i % 2 === 0 ? "nwse-resize" : "nesw-resize"));
    });
  } else if (layer.kind === "ray") {
    const g = rayGeomRef(layer, refW, refH);
    const mid = [(g.p1[0] + g.p2[0]) / 2 + g.n[0] * g.hw, (g.p1[1] + g.p2[1]) / 2 + g.n[1] * g.hw];
    out.push(makeHandle(state, index, "width", mid[0], mid[1], radius * 0.9, "ew-resize"));
    out.push(makeHandle(state, index, "p1", g.p1[0], g.p1[1], radius, "move"));
    out.push(makeHandle(state, index, "p2", g.p2[0], g.p2[1], radius, "move"));
  } else if (layer.kind === "poly") {
    layer.points.forEach(([nx, ny], i) => {
      out.push(makeHandle(state, index, `v${i}`, nx * refW, ny * refH, radius, "move"));
    });
  }
  return out;
}

function appendGhost(state, frag, u, refW, refH) {
  const drag = state.drag;
  if (drag && drag.mode.startsWith("draw-")) {
    const a = drag.startP;
    const b = drag.curP || drag.startP;
    const x = Math.min(a.x, b.x) * refW;
    const y = Math.min(a.y, b.y) * refH;
    const w = Math.abs(b.x - a.x) * refW;
    const h = Math.abs(b.y - a.y) * refH;
    let shape = null;
    if (drag.mode === "draw-rect") {
      shape = document.createElementNS(SVG_NS, "rect");
      shape.setAttribute("x", x); shape.setAttribute("y", y);
      shape.setAttribute("width", w); shape.setAttribute("height", h);
    } else if (drag.mode === "draw-ellipse") {
      shape = document.createElementNS(SVG_NS, "ellipse");
      shape.setAttribute("cx", x + w / 2); shape.setAttribute("cy", y + h / 2);
      shape.setAttribute("rx", w / 2); shape.setAttribute("ry", h / 2);
    } else if (drag.mode === "draw-ray") {
      const temp = newRay(a, b);
      const g = rayGeomRef(temp, refW, refH);
      shape = document.createElementNS(SVG_NS, "polygon");
      shape.setAttribute("points", g.corners.map((p) => `${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" "));
      const line = document.createElementNS(SVG_NS, "line");
      line.setAttribute("x1", g.p1[0]); line.setAttribute("y1", g.p1[1]);
      line.setAttribute("x2", g.p2[0]); line.setAttribute("y2", g.p2[1]);
      line.setAttribute("class", "zzmaus-lc-ghost");
      line.setAttribute("vector-effect", "non-scaling-stroke");
      frag.append(line);
    }
    if (shape && (w > 0.5 || h > 0.5 || drag.mode === "draw-ray")) {
      shape.setAttribute("class", "zzmaus-lc-ghost");
      shape.setAttribute("vector-effect", "non-scaling-stroke");
      frag.append(shape);
    }
  }
  const draft = state.polyDraft;
  if (draft && draft.points.length) {
    const pts = draft.points.map(([nx, ny]) => [nx * refW, ny * refH]);
    const hover = draft.hover ? [draft.hover.x * refW, draft.hover.y * refH] : null;
    const preview = [...pts, ...(hover ? [hover] : [])];
    const line = document.createElementNS(SVG_NS, "path");
    line.setAttribute("d", pointsToPath(preview, false));
    line.setAttribute("fill", "none");
    line.setAttribute("stroke", BRAND);
    line.setAttribute("stroke-width", "1.4");
    line.setAttribute("stroke-dasharray", "5 4");
    line.setAttribute("vector-effect", "non-scaling-stroke");
    line.setAttribute("class", "zzmaus-lc-ghost-line");
    frag.append(line);
    pts.forEach(([x, y], i) => {
      const dot = document.createElementNS(SVG_NS, "circle");
      dot.setAttribute("cx", x); dot.setAttribute("cy", y);
      dot.setAttribute("r", String((i === 0 ? 5.5 : 3.5) * u));
      dot.setAttribute("class", "zzmaus-lc-handle");
      if (i === 0) dot.style.fill = "#7fe9e2";
      frag.append(dot);
    });
  }
}

function renderShapes(state) {
  const svg = state.svg;
  if (!svg || !state.frameW) return;
  const refW = state.refW;
  const refH = state.refH;
  const u = refW / Math.max(40, state.frameW);        // 1 屏幕像素 ≈ 多少参考单位
  const frag = document.createDocumentFragment();
  const defs = document.createElementNS(SVG_NS, "defs");
  frag.append(defs);

  state.layers.forEach((layer, index) => {
    const color = PALETTE[index % PALETTE.length];
    const selected = index === state.selected;
    let shape;
    if (layer.kind === "rect") {
      shape = document.createElementNS(SVG_NS, "polygon");
      shape.setAttribute("points", rectCornersRef(layer, refW, refH).map((p) => p.join(",")).join(" "));
    } else if (layer.kind === "ellipse") {
      const f = boxFrame(layer, refW, refH);
      shape = document.createElementNS(SVG_NS, "ellipse");
      shape.setAttribute("cx", String(f.cx));
      shape.setAttribute("cy", String(f.cy));
      shape.setAttribute("rx", String(f.hw));
      shape.setAttribute("ry", String(f.hh));
      if (f.angle) shape.setAttribute("transform", `rotate(${f.angle} ${f.cx} ${f.cy})`);
    } else if (layer.kind === "ray") {
      const g = rayGeomRef(layer, refW, refH);
      const gradId = `zzmaus-lc-grad-${index}`;
      const grad = document.createElementNS(SVG_NS, "linearGradient");
      grad.setAttribute("id", gradId);
      grad.setAttribute("gradientUnits", "userSpaceOnUse");
      grad.setAttribute("x1", g.p1[0].toFixed(1)); grad.setAttribute("y1", g.p1[1].toFixed(1));
      grad.setAttribute("x2", g.p2[0].toFixed(1)); grad.setAttribute("y2", g.p2[1].toFixed(1));
      for (const [offset, opacity] of [[0, 0.5], [1, 0.5 * (1 - layer.fade) + 0.03]]) {
        const stop = document.createElementNS(SVG_NS, "stop");
        stop.setAttribute("offset", String(offset));
        stop.setAttribute("stop-color", layer.color);
        stop.setAttribute("stop-opacity", String(opacity));
        grad.append(stop);
      }
      defs.append(grad);
      shape = document.createElementNS(SVG_NS, "polygon");
      shape.setAttribute("points", g.corners.map((p) => `${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" "));
      shape.setAttribute("fill", `url(#${gradId})`);
    } else {
      shape = document.createElementNS(SVG_NS, "path");
      shape.setAttribute("d", pointsToPath(polyPointsRef(layer, refW, refH), true));
      shape.setAttribute("fill", color);
      shape.setAttribute("fill-opacity", selected ? "0.2" : "0.1");
    }
    if (layer.kind === "rect" || layer.kind === "ellipse") {
      // 和曲线一样只铺一层淡色示意，不能留默认的纯黑填充把照片挡住
      shape.setAttribute("fill", color);
      shape.setAttribute("fill-opacity", selected ? "0.2" : "0.1");
    }
    shape.setAttribute("class", `zzmaus-lc-shape${selected ? " sel" : ""}`);
    shape.dataset.layer = String(index);
    shape.setAttribute("stroke", color);
    shape.setAttribute("stroke-width", selected ? "2" : "1.2");
    shape.setAttribute("vector-effect", "non-scaling-stroke");
    frag.append(shape);

    // 编号角标
    const [bx, by] = badgePoint(layer, refW, refH);
    const badge = document.createElementNS(SVG_NS, "text");
    badge.setAttribute("x", (bx + 4 * u).toFixed(1));
    badge.setAttribute("y", (by + 12 * u).toFixed(1));
    badge.setAttribute("font-size", (11 * u).toFixed(1));
    badge.setAttribute("font-weight", "700");
    badge.setAttribute("font-family", FONT);
    badge.setAttribute("fill", color);
    badge.setAttribute("stroke", "#061010");
    badge.setAttribute("stroke-width", (3 * u).toFixed(1));
    badge.setAttribute("paint-order", "stroke");
    badge.setAttribute("pointer-events", "none");
    badge.textContent = String(index + 1);
    frag.append(badge);

    if (selected && state.tool === "select") {
      for (const handle of handlesFor(state, layer, index, u, refW, refH)) frag.append(handle);
    }
  });

  appendGhost(state, frag, u, refW, refH);
  svg.replaceChildren(frag);
}

// ---------------------------------------------------------------------------
// 图层操作与编辑器
// ---------------------------------------------------------------------------

function commit(state) {
  const text = serializeLayers(state.layers);
  state.layersValue = text;
  const widget = findWidget(state.node, "layers");
  if (widget && widget.value !== text) commitWidgetValue(state.node, widget, text, app.canvas);
  state.node.graph?.setDirtyCanvas?.(true, true);
  notifyZzmChange();
}

function syncFromWidget(state, force = false) {
  if (state.disposed) return;
  const raw = findWidget(state.node, "layers")?.value;
  const key = typeof raw === "string" ? raw : JSON.stringify(raw ?? null);
  if (!force && key === state.layersValue) return;
  state.layersValue = key;
  state.layers = parseLayers(raw);
  state.selected = clamp(state.selected, -1, state.layers.length - 1);
  state.polyDraft = null;
  renderShapes(state);
  renderChips(state);
  buildEditor(state);
  layoutFrame(state);
}

function selectLayer(state, index) {
  state.selected = index;
  renderShapes(state);
  renderChips(state);
  buildEditor(state);
}

function layerBrief(layer) {
  if (layer.light > 0.005) return `光${layer.light.toFixed(2)}`;
  if (Math.abs(layer.ev) > 0.005) return `EV${layer.ev >= 0 ? "+" : ""}${layer.ev.toFixed(1)}`;
  if (layer.blend !== "normal") return BLEND_OPTIONS.find(([id]) => id === layer.blend)?.[1] ?? "";
  return "";
}

function chipLabel(layer, index) {
  return `${index + 1} ${KIND_NAMES[layer.kind]}`;
}

function renderChips(state) {
  const row = state.chipsRow;
  if (!row) return;
  row.hidden = false;
  row.replaceChildren();
  state.layers.forEach((layer, index) => {
    const info = layerBrief(layer);
    const chip = button(
      `zzmaus-lc-chip${index === state.selected ? " on" : ""}`,
      chipLabel(layer, index),
      `选择第 ${index + 1} 层${info ? ` · ${info}` : ""}`,
      () => selectLayer(state, index),
    );
    row.append(chip);
  });
}

function checkOpt(state, label, title, checked, onChange, key) {
  const wrap = el("label", "zzmaus-lc-opt");
  wrap.title = title;
  wrap.append(el("span", "zzmaus-lc-opt-name", label));
  const input = document.createElement("input");
  input.type = "checkbox";
  input.checked = Boolean(checked);
  input.addEventListener("change", () => onChange(input.checked));
  input.addEventListener("keydown", (event) => keepKeyInField(event));
  wrap.append(input);
  state.controls[key] = { input };
  return wrap;
}

function buildEditor(state) {
  const body = state.editorBody;
  if (!body) return;
  body.replaceChildren();
  state.controls = {};
  const layer = state.layers[state.selected];
  if (!layer) {
    body.append(el("div", "zzmaus-lc-hint", "选一个工具在照片上画形状；画好后可调 曝光 / 色温 / 发光 / 光色 / 羽化 等。"));
    return;
  }
  const head = el("div", "zzmaus-lc-head");
  const title = el("b", "", `层 ${state.selected + 1} · ${KIND_NAMES[layer.kind]}`);
  head.append(title, el("div", "zzmaus-lc-spacer"));
  head.append(
    button("zzmaus-lc-tool", "↑", "提前叠加（更早应用）", () => moveLayer(state, state.selected, -1)),
    button("zzmaus-lc-tool", "↓", "推后叠加（更晚应用）", () => moveLayer(state, state.selected, 1)),
    button("zzmaus-lc-tool", "⧉", "复制这一层", () => duplicateLayer(state)),
    button("zzmaus-lc-tool danger", "✕", "删除这一层（Delete）", () => removeLayer(state, state.selected)),
  );
  body.append(head);

  const grid = el("div", "zzmaus-lc-grid");
  for (const spec of SLIDERS) {
    if (spec.kinds && !spec.kinds.includes(layer.kind)) continue;
    const cell = el("div", "zzmaus-lc-cell");
    cell.title = spec.tooltip ?? spec.label;
    const input = document.createElement("input");
    input.type = "range";
    input.min = String(spec.min);
    input.max = String(spec.max);
    input.step = String(spec.step);
    input.value = String(layer[spec.key]);
    const num = document.createElement("input");
    num.type = "number";
    num.className = "zzmaus-lc-num";
    num.step = String(spec.step * (spec.scale ?? 1));
    num.value = displayValue(spec, layer[spec.key]);
    num.title = `${spec.label}：可直接输入数值，回车确认`;
    input.addEventListener("input", () => {
      layer[spec.key] = Number(input.value);
      num.value = displayValue(spec, layer[spec.key]);
      renderShapes(state);
      renderChips(state);
      commit(state);
    });
    input.addEventListener("keydown", (event) => keepKeyInField(event));
    const applyNumber = () => {
      const parsed = Number(String(num.value).trim().replace(",", "."));
      if (String(num.value).trim() === "" || !Number.isFinite(parsed)) {
        num.value = displayValue(spec, layer[spec.key]);
        return;
      }
      const next = round(clamp(parsed / (spec.scale ?? 1), spec.min, spec.max), 4);
      layer[spec.key] = next;
      input.value = String(next);
      num.value = displayValue(spec, next);
      renderShapes(state);
      renderChips(state);
      commit(state);
    };
    num.addEventListener("focus", () => num.select());
    num.addEventListener("change", applyNumber);
    num.addEventListener("keydown", (event) => {
      keepKeyInField(event);
      if (event.key === "Enter") {
        event.preventDefault();
        num.blur();
      } else if (event.key === "Escape") {
        num.value = displayValue(spec, layer[spec.key]);
        num.blur();
      }
    });
    cell.append(el("span", "zzmaus-lc-cell-name", spec.label), input, num);
    if (spec.unit) cell.append(el("span", "zzmaus-lc-unit", spec.unit));
    grid.append(cell);
    state.controls[spec.key] = { input, num, spec };
  }
  body.append(grid);

  const opts = el("div", "zzmaus-lc-opts");
  // 光色
  const colorWrap = el("label", "zzmaus-lc-opt");
  colorWrap.title = "发光与光柱的颜色";
  colorWrap.append(el("span", "zzmaus-lc-opt-name", "光色"));
  const colorInput = document.createElement("input");
  colorInput.type = "color";
  colorInput.className = "zzmaus-lc-color";
  colorInput.value = layer.color;
  colorInput.addEventListener("input", () => {
    layer.color = colorInput.value;
    renderShapes(state);
    commit(state);
  });
  colorWrap.append(colorInput);
  state.controls.color = { input: colorInput };
  opts.append(colorWrap);
  // 混合
  const blendWrap = el("label", "zzmaus-lc-opt");
  blendWrap.title = "调光结果和原图的混合方式：滤色/相加适合加光，正片叠底适合压光，柔光/叠加增强质感";
  blendWrap.append(el("span", "zzmaus-lc-opt-name", "混合"));
  const select = document.createElement("select");
  for (const [id, label] of BLEND_OPTIONS) {
    const option = document.createElement("option");
    option.value = id;
    option.textContent = label;
    select.append(option);
  }
  select.value = layer.blend;
  select.addEventListener("change", () => {
    layer.blend = select.value;
    renderChips(state);
    commit(state);
  });
  select.addEventListener("keydown", (event) => keepKeyInField(event));
  blendWrap.append(select);
  state.controls.blend = { input: select };
  opts.append(blendWrap);
  // 反相
  opts.append(checkOpt(state, "反相", "把效果作用到形状以外（椭圆 + 压暗 + 反相 = 暗角）", layer.invert, (value) => {
    layer.invert = value;
    renderShapes(state);
    commit(state);
  }, "invert"));
  if (layer.kind === "poly") {
    opts.append(checkOpt(state, "平滑", "顶点连成平滑曲线；关掉就是直线多边形", layer.smooth !== false, (value) => {
      layer.smooth = value;
      renderShapes(state);
      commit(state);
    }, "smooth"));
  }
  body.append(opts);
}

function syncEditorValues(state) {
  const layer = state.layers[state.selected];
  if (!layer || !state.controls) return;
  for (const [key, control] of Object.entries(state.controls)) {
    if (key === "color") {
      if (control.input.value !== layer.color) control.input.value = layer.color;
      continue;
    }
    if (key === "blend") continue;
    if (key === "invert" || key === "smooth") {
      control.input.checked = Boolean(layer[key]);
      continue;
    }
    const value = Number(layer[key]);
    if (!Number.isFinite(value)) continue;
    if (document.activeElement !== control.input) control.input.value = String(value);
    if (control.num && document.activeElement !== control.num) control.num.value = displayValue(control.spec, value);
  }
}

function moveLayer(state, index, dir) {
  const target = index + dir;
  if (index < 0 || target < 0 || target >= state.layers.length) return;
  const [layer] = state.layers.splice(index, 1);
  state.layers.splice(target, 0, layer);
  state.selected = target;
  commit(state);
  renderShapes(state);
  renderChips(state);
  buildEditor(state);
}

function duplicateLayer(state) {
  const source = state.layers[state.selected];
  if (!source) return;
  const copy = cloneLayer(source);
  shiftLayer(copy, 0.02, 0.02);
  state.layers.splice(state.selected + 1, 0, copy);
  state.selected += 1;
  commit(state);
  renderShapes(state);
  renderChips(state);
  buildEditor(state);
}

function removeLayer(state, index) {
  if (index < 0 || index >= state.layers.length) return;
  state.layers.splice(index, 1);
  state.selected = clamp(index - 1, -1, state.layers.length - 1);
  commit(state);
  renderShapes(state);
  renderChips(state);
  buildEditor(state);
}

function clearAll(state) {
  if (!state.layers.length) return;
  state.layers = [];
  state.selected = -1;
  state.polyDraft = null;
  commit(state);
  renderShapes(state);
  renderChips(state);
  buildEditor(state);
  if (state.tool === "poly") setTool(state, "select");
}

function setTool(state, tool) {
  if (state.tool === tool) return;
  state.tool = tool;
  if (tool !== "poly") state.polyDraft = null;
  for (const [id, btn] of Object.entries(state.toolBtns ?? {})) btn.classList.toggle("on", id === tool);
  state.svg?.classList.toggle("drawing-mode", tool !== "select");
  state.svg?.classList.toggle("select-mode", tool === "select");
  if (state.hintEl) {
    state.hintEl.hidden = false;
    state.hintEl.textContent = TOOL_HINTS[tool] || "";
  }
  if (tool !== "select") state.stage?.focus({ preventScroll: true });
  renderShapes(state);
}

// ---------------------------------------------------------------------------
// 鼠标 / 键盘交互
// ---------------------------------------------------------------------------

function eventNorm(state, event) {
  const rect = state.frame.getBoundingClientRect();
  return {
    x: clamp((event.clientX - rect.left) / Math.max(1, rect.width), 0, 1),
    y: clamp((event.clientY - rect.top) / Math.max(1, rect.height), 0, 1),
  };
}

function watchDrag(state) {
  state.dragAbort?.abort();
  const abort = new AbortController();
  state.dragAbort = abort;
  const cleanup = () => {
    abort.abort();
    if (state.dragAbort === abort) state.dragAbort = null;
  };
  window.addEventListener("pointermove", (event) => onDragMove(state, event), { signal: abort.signal });
  window.addEventListener("pointerup", (event) => {
    const drag = state.drag;
    if (!drag) { cleanup(); return; }
    onDragEnd(state, event, drag);
    cleanup();
  }, { signal: abort.signal });
  window.addEventListener("pointercancel", () => {
    state.drag = null;
    cleanup();
    renderShapes(state);
  }, { signal: abort.signal });
}

function onSvgPointerDown(state, event) {
  if (state.disposed || event.button !== 0) return;
  state.stage.focus({ preventScroll: true });
  const p = eventNorm(state, event);
  const tool = state.tool;

  if (tool === "select") {
    const target = event.target.closest?.("[data-layer]");
    if (!target) {
      if (state.selected !== -1) selectLayer(state, -1);
      return;
    }
    const index = Number(target.dataset.layer);
    if (index !== state.selected) selectLayer(state, index);
    const layer = state.layers[index];
    if (!layer) return;
    event.preventDefault();
    state.drag = { mode: "move", index, startP: p, orig: cloneLayer(layer), moved: false };
    watchDrag(state);
    return;
  }

  if (tool === "poly") {
    handlePolyClick(state, p, event);
    return;
  }

  event.preventDefault();
  state.drag = { mode: `draw-${tool}`, startP: p, curP: p };
  watchDrag(state);
  renderShapes(state);
}

function handlePolyClick(state, p, event) {
  event.preventDefault();
  if (!state.polyDraft) state.polyDraft = { points: [], hover: null };
  const draft = state.polyDraft;
  const pts = draft.points;
  if (pts.length >= 3) {
    const first = pts[0];
    const distPx = Math.hypot((p.x - first[0]) * state.frameW, (p.y - first[1]) * state.frameH);
    if (distPx < 10) {
      closePoly(state, event);
      return;
    }
  }
  pts.push([p.x, p.y]);
  draft.hover = p;
  renderShapes(state);
  if (state.hintEl) state.hintEl.textContent = `已点 ${pts.length} 个点 · 回车 / 双击 / 点回起点闭合 · Backspace 撤一个点 · Esc 取消`;
}

function dropTinyPoints(state, pts) {
  const out = [];
  for (const point of pts) {
    const last = out[out.length - 1];
    if (last && Math.hypot((point[0] - last[0]) * state.frameW, (point[1] - last[1]) * state.frameH) < 5) continue;
    out.push(point);
  }
  return out;
}

function closePoly(state, event) {
  const draft = state.polyDraft;
  state.polyDraft = null;
  const points = dropTinyPoints(state, draft?.points ?? []);
  if (points.length >= 3) {
    const layer = { ...baseLayer("poly"), points, smooth: true, ev: 0.7, feather: 0.04 };
    state.layers.push(layer);
    state.selected = state.layers.length - 1;
    commit(state);
    renderShapes(state);
    renderChips(state);
    buildEditor(state);
  } else {
    renderShapes(state);
  }
  if (state.hintEl) state.hintEl.textContent = `${TOOL_HINTS[state.tool] || ""} · 可继续点下一个`;
}

function finishPolyByDoubleClick(state) {
  const draft = state.polyDraft;
  if (!draft) return;
  const pts = draft.points;
  // 双击时 pointerdown 已经多记了 1~2 个几乎重合的点，把尾部贴在一起的点去掉
  while (pts.length > 1) {
    const a = pts[pts.length - 1];
    const b = pts[pts.length - 2];
    if (Math.hypot((a[0] - b[0]) * state.frameW, (a[1] - b[1]) * state.frameH) < 8) pts.pop();
    else break;
  }
  if (pts.length >= 3) closePoly(state, null);
  else {
    state.polyDraft = null;
    renderShapes(state);
    if (state.hintEl) state.hintEl.textContent = TOOL_HINTS[state.tool] || "";
  }
}

function beginResize(state, index, handle, event) {
  const layer = state.layers[index];
  if (!layer) return;
  state.drag = {
    mode: "resize",
    index,
    handle,
    startP: eventNorm(state, event),
    orig: cloneLayer(layer),
  };
  watchDrag(state);
}

function onDragMove(state, event) {
  const drag = state.drag;
  if (!drag) return;
  const p = eventNorm(state, event);
  const refW = state.refW;
  const refH = state.refH;

  if (drag.mode === "move") {
    const layer = state.layers[drag.index];
    if (!layer) return;
    const dx = p.x - drag.startP.x;
    const dy = p.y - drag.startP.y;
    if (!drag.moved && Math.hypot(dx * state.frameW, dy * state.frameH) < 2) return;
    drag.moved = true;
    const copy = cloneLayer(drag.orig);
    shiftLayer(copy, dx, dy);
    Object.assign(layer, copy);
    renderShapes(state);
    syncEditorValues(state);
    return;
  }

  if (drag.mode === "draw-rect" || drag.mode === "draw-ellipse") {
    let nx = p.x;
    let ny = p.y;
    if (event.shiftKey) {
      const dxn = nx - drag.startP.x;
      const dyn = ny - drag.startP.y;
      const side = Math.max(Math.abs(dxn) * state.size.width, Math.abs(dyn) * state.size.height);
      nx = clamp(drag.startP.x + (Math.sign(dxn || 1) * side) / state.size.width, 0, 1);
      ny = clamp(drag.startP.y + (Math.sign(dyn || 1) * side) / state.size.height, 0, 1);
    }
    drag.curP = { x: nx, y: ny };
    renderShapes(state);
    return;
  }

  if (drag.mode === "draw-ray") {
    let nx = p.x;
    let ny = p.y;
    if (event.shiftKey) {
      const dxp = (nx - drag.startP.x) * state.size.width;
      const dyp = (ny - drag.startP.y) * state.size.height;
      const len = Math.hypot(dxp, dyp);
      const step = Math.PI / 12; // 15°
      const angle = Math.round(Math.atan2(dyp, dxp) / step) * step;
      nx = clamp(drag.startP.x + (Math.cos(angle) * len) / state.size.width, 0, 1);
      ny = clamp(drag.startP.y + (Math.sin(angle) * len) / state.size.height, 0, 1);
    }
    drag.curP = { x: nx, y: ny };
    renderShapes(state);
    return;
  }

  if (drag.mode === "resize") {
    const layer = state.layers[drag.index];
    if (!layer) return;
    const orig = drag.orig;
    const handle = drag.handle;
    if (orig.kind === "ray") {
      if (handle === "p1" || handle === "p2") {
        layer[`x${handle.slice(1)}`] = p.x;
        layer[`y${handle.slice(1)}`] = p.y;
      } else if (handle === "width") {
        const g = rayGeomRef(orig, refW, refH);
        const px = p.x * refW;
        const py = p.y * refH;
        const mid = [(g.p1[0] + g.p2[0]) / 2, (g.p1[1] + g.p2[1]) / 2];
        const proj = Math.abs((px - mid[0]) * g.n[0] + (py - mid[1]) * g.n[1]);
        layer.width = clamp((2 * proj) / refW, 0.005, 0.9);
      }
    } else if (orig.kind === "poly") {
      const idx = Number(handle.slice(1));
      if (Number.isInteger(idx) && layer.points[idx]) layer.points[idx] = [p.x, p.y];
    } else {
      const corner = Number(handle.slice(1));
      const [sx, sy] = CORNER_SIGNS[corner] ?? CORNER_SIGNS[2];
      const f = boxFrame(orig, refW, refH);
      const a = f.angle || 0;
      const [fu, fv] = rotateVec(-sx * f.hw, -sy * f.hh, a);
      const fx = f.cx + fu;
      const fy = f.cy + fv;
      const [du0, dv0] = rotateVec(p.x * refW - fx, p.y * refH - fy, -a);
      const MIN = 6; // 参考单位，约 0.4% 图宽
      const du = Math.abs(du0) < MIN ? Math.sign(du0 || 1) * MIN : du0;
      const dv = Math.abs(dv0) < MIN ? Math.sign(dv0 || 1) * MIN : dv0;
      const [cu, cv] = rotateVec(du / 2, dv / 2, a);
      const cx = fx + cu;
      const cy = fy + cv;
      const w = Math.abs(du) / refW;
      const h = Math.abs(dv) / refH;
      layer.x = cx / refW - w / 2;
      layer.y = cy / refH - h / 2;
      layer.w = w;
      layer.h = h;
      layer.angle = orig.angle;
    }
    renderShapes(state);
    syncEditorValues(state);
  }
}

function onDragEnd(state, event, drag) {
  if (drag.mode === "move") {
    state.drag = null;
    if (drag.moved) {
      commit(state);
      renderChips(state);
      syncEditorValues(state);
    }
    renderShapes(state);
    return;
  }

  if (drag.mode === "resize") {
    state.drag = null;
    commit(state);
    renderChips(state);
    renderShapes(state);
    return;
  }

  if (drag.mode.startsWith("draw-")) {
    const a = drag.startP;
    const b = drag.curP || drag.startP;
    const dxPx = Math.abs(b.x - a.x) * state.frameW;
    const dyPx = Math.abs(b.y - a.y) * state.frameH;
    const distPx = Math.hypot(dxPx, dyPx);
    state.drag = null;
    if (distPx < 5) {
      renderShapes(state);
      return;
    }
    let layer = null;
    if (drag.mode === "draw-rect" || drag.mode === "draw-ellipse") {
      const x = Math.min(a.x, b.x);
      const y = Math.min(a.y, b.y);
      const w = Math.abs(b.x - a.x);
      const h = Math.abs(b.y - a.y);
      if (w < 0.004 || h < 0.004) { renderShapes(state); return; }
      const kind = drag.mode === "draw-rect" ? "rect" : "ellipse";
      layer = { ...baseLayer(kind), x, y, w, h, angle: 0 };
    } else if (drag.mode === "draw-ray") {
      layer = newRay(a, b);
    }
    if (!layer) { renderShapes(state); return; }
    state.layers.push(layer);
    state.selected = state.layers.length - 1;
    commit(state);
    renderShapes(state);
    renderChips(state);
    buildEditor(state);
    // 工具保持不变，可以直接接着画下一个；要移动 / 改手柄点「选择」或按 Esc
  }
}

function onStageKey(state, event) {
  const key = event.key;
  if (key === "Escape") {
    if (state.polyDraft) {
      state.polyDraft = null;
      if (state.hintEl) state.hintEl.textContent = TOOL_HINTS[state.tool] || "";
      renderShapes(state);
      event.preventDefault();
      return;
    }
    if (state.tool !== "select") {
      setTool(state, "select");
      event.preventDefault();
      return;
    }
    if (state.selected !== -1) selectLayer(state, -1);
    return;
  }
  if (key === "Enter" && state.polyDraft) {
    if (state.polyDraft.points.length >= 3) closePoly(state, event);
    event.preventDefault();
    return;
  }
  if (key === "Backspace" && state.tool === "poly" && state.polyDraft) {
    state.polyDraft.points.pop();
    if (!state.polyDraft.points.length) state.polyDraft = null;
    renderShapes(state);
    event.preventDefault();
    return;
  }
  if (key === "Delete" || key === "Backspace") {
    if (state.selected >= 0) {
      removeLayer(state, state.selected);
      event.preventDefault();
    }
    return;
  }
  if (key.startsWith("Arrow") && state.selected >= 0) {
    const layer = state.layers[state.selected];
    if (!layer) return;
    const step = event.shiftKey ? 10 : 1;
    const dx = (key === "ArrowRight" ? 1 : key === "ArrowLeft" ? -1 : 0) * step / Math.max(1, state.frameW);
    const dy = (key === "ArrowDown" ? 1 : key === "ArrowUp" ? -1 : 0) * step / Math.max(1, state.frameH);
    shiftLayer(layer, dx, dy);
    renderShapes(state);
    syncEditorValues(state);
    commit(state);
    event.preventDefault();
  }
}

// ---------------------------------------------------------------------------
// 面板与安装
// ---------------------------------------------------------------------------

function buildPanel(state) {
  const root = state.root;
  const bar = el("div", "zzmaus-lc-bar");
  state.toolBtns = {};
  for (const tool of TOOL_ORDER) {
    const btn = button(`zzmaus-lc-btn${tool === state.tool ? " on" : ""}`, TOOL_NAMES[tool], TOOL_HINTS[tool], () => setTool(state, tool));
    state.toolBtns[tool] = btn;
    bar.append(btn);
  }
  state.sizeEl = el("span", "zzmaus-lc-size", "");
  const clear = button("zzmaus-lc-btn", "清空", "删掉所有层。", () => clearAll(state));
  bar.append(state.sizeEl, clear);

  const stage = el("div", "zzmaus-lc-stage");
  stage.tabIndex = 0;
  const frame = el("div", "zzmaus-lc-frame");
  const bg = el("img", "zzmaus-lc-bg");
  bg.alt = "";
  bg.hidden = true;
  bg.draggable = false;
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "zzmaus-lc-svg select-mode");
  frame.append(bg, svg);
  const empty = el("div", "zzmaus-lc-empty", "");
  const readout = el("div", "zzmaus-lc-readout", TOOL_HINTS[state.tool]);
  stage.append(frame, empty, readout);
  stage.addEventListener("pointerdown", () => state.stage.focus({ preventScroll: true }));
  stage.addEventListener("keydown", (event) => onStageKey(state, event));
  svg.addEventListener("pointerdown", (event) => onSvgPointerDown(state, event));
  svg.addEventListener("pointermove", (event) => {
    if (state.polyDraft && state.tool === "poly" && !state.drag) {
      state.polyDraft.hover = eventNorm(state, event);
      renderShapes(state);
    }
  });
  svg.addEventListener("dblclick", (event) => {
    if (state.tool === "poly" && state.polyDraft) {
      event.preventDefault();
      event.stopPropagation();
      finishPolyByDoubleClick(state);
    }
  });
  Object.assign(state, { stage, frame, bg, svg, empty, readout, hintEl: readout });

  const chipsRow = el("div", "zzmaus-lc-chips");
  const editor = el("div", "zzmaus-lc-editor");
  const editorBody = el("div", "zzmaus-lc-body");
  editor.append(editorBody);
  const main = el("div", "zzmaus-lc-main");
  main.append(stage, editor);
  Object.assign(state, { editor, chipsRow, editorBody });

  root.append(bar, chipsRow, main);

  state.resizeObserver = new ResizeObserver(() => {
    if (state.disposed) return;
    layoutFrame(state);
  });
  state.resizeObserver.observe(stage);
  root.addEventListener("pointerenter", () => refreshBackground(state));
}

const LEGACY_NODE_COLORS = new Set(["#223", "#335"]);

function normalizeLegacyNodeColor(node) {
  const color = String(node?.color ?? "").trim().toLowerCase();
  const bgcolor = String(node?.bgcolor ?? "").trim().toLowerCase();
  if (!LEGACY_NODE_COLORS.has(color) && !LEGACY_NODE_COLORS.has(bgcolor)) return;
  node.color = BRAND;
  node.bgcolor = undefined;
}

function install(node) {
  if (node.__zzmausRelightCanvas) return node.__zzmausRelightCanvas;
  ensureCss();
  normalizeLegacyNodeColor(node);
  const layersWidget = findWidget(node, "layers");
  if (layersWidget) hideWidget(layersWidget);

  const root = el("div", "zzmaus-lc");
  const state = {
    node, root,
    layers: [], selected: -1, tool: "select",
    size: { ...DEFAULT_SIZE }, sizeKey: "", hasImage: false,
    refW: REF_W, refH: REF_W, frameW: 0, frameH: 0,
    backgroundUrl: "", backgroundTried: "",
    layersValue: null, controls: {}, drag: null, polyDraft: null,
    dragAbort: null, disposed: false, sized: false,
  };
  node.__zzmausRelightCanvas = state;

  const widget = node.addDOMWidget(WIDGET_NAME, WIDGET_NAME, root, {
    serialize: false,
    hideOnZoom: false,
    getMinHeight: () => PANEL_MIN + WIDGET_FRAME,
  });
  widget.serialize = false;
  keepDomWidgetWidthAuto(widget);
  fillNodeHeight(widget, {
    minWidth: MIN_WIDTH,
    minHeight: PANEL_MIN + WIDGET_FRAME,
    minNodeSize: [MIN_WIDTH, PANEL_MIN + WIDGET_FRAME],
    exactMinWidth: true,
  });
  state.widget = widget;

  buildPanel(state);
  syncFromWidget(state, true);
  layoutFrame(state);

  if (layersWidget) chainCallback(layersWidget, "callback", () => syncFromWidget(state));

  chainCallback(node, "onAdded", () => {
    if (state.sized) return;
    state.sized = true;
    const floor = Number(node.computeSize?.()?.[1]);
    if (Number.isFinite(floor) && node.size?.[1] <= floor + 1) {
      node.setSize?.([Math.max(node.size[0], OPENING_WIDTH), floor + OPENING_ROOM]);
    }
  });
  return state;
}

app.registerExtension({
  name: "zzm.relight_canvas",
  getCustomWidgets() {
    return {
      [STATE_WIDGET](node, inputName, inputData) {
        const spec = inputData?.[1] ?? {};
        const widget = node.addWidget("text", inputName, spec.default ?? "", () => {}, {});
        widget.options.socketless = true;
        return { widget };
      },
    };
  },
  beforeRegisterNodeDef(nodeType, nodeData) {
    if (nodeData?.name !== NODE_CLASS) return;
    hideInputsInDef(nodeData, ["layers"]);
    for (const spec of [nodeData?.input?.optional?.layers?.[1], nodeData?.inputs?.layers]) {
      if (spec && typeof spec === "object") Object.assign(spec, { widgetType: STATE_WIDGET, socketless: true });
    }
    chainCallback(nodeType.prototype, "onNodeCreated", function () {
      install(this);
    });
    chainCallback(nodeType.prototype, "onConfigure", function (info) {
      normalizeLegacyNodeColor(this);
      const state = install(this);
      if (info?.size) state.sized = true;
      queueMicrotask(() => {
        if (state.disposed) return;
        hideWidget(findWidget(this, "layers"));
        state.backgroundTried = "";
        syncFromWidget(state, true);
        layoutFrame(state);
        refreshBackground(state);
      });
    });
    chainCallback(nodeType.prototype, "onConnectionsChange", function (side) {
      if (side !== undefined && side !== INPUT_SIDE) return;
      const state = this.__zzmausRelightCanvas;
      if (!state) return;
      queueMicrotask(() => {
        if (state.disposed) return;
        state.backgroundTried = "";
        refreshBackground(state);
      });
    });
    chainCallback(nodeType.prototype, "onExecuted", function () {
      const state = this.__zzmausRelightCanvas;
      if (!state || state.disposed) return;
      queueMicrotask(() => {
        state.backgroundTried = "";
        refreshBackground(state);
      });
    });
    // 经典渲染每帧回调：低成本看一眼上游预览和隐藏控件有没有被外部改动
    chainCallback(nodeType.prototype, "onDrawForeground", function () {
      const state = this.__zzmausRelightCanvas;
      if (!state || state.disposed) return;
      refreshBackground(state);
      syncFromWidget(state);
    });
    chainCallback(nodeType.prototype, "onRemoved", function () {
      const state = this.__zzmausRelightCanvas;
      if (!state) return;
      state.disposed = true;
      state.dragAbort?.abort();
      state.resizeObserver?.disconnect();
    });
  },
});