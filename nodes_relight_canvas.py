"""
打光画布 — 在照片上画形状，对形状内（或形状外）做局部打光 / 压暗。

后端只做一件事：把前端画布存下的形状 JSON（lighting）变成逐层遮罩，再在
遮罩里对像素做 曝光 / 色温 / 色调 / 对比 / 伽马 / 混合模式 / 彩色发光叠加，
输出一张新的图，原图不动（非破坏式，随时改参数重跑）。

lighting JSON（v1）：
    {"v": 1, "layers": [
      {"kind": "rect" | "ellipse", "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.2, "angle": 0,
       "feather": 0.03, "opacity": 1, "invert": false,
       "ev": 0.7, "temp": 0, "tint": 0, "contrast": 1, "gamma": 1,
       "blend": "normal", "light": 0, "color": "#ffe9c4"},
      {"kind": "ray", "x1": 0.2, "y1": 0.0, "x2": 0.4, "y2": 0.9,
       "width": 0.06, "fade": 0.85, ...同上},
      {"kind": "poly", "points": [[0.1, 0.2], ...], "smooth": true, ...同上}
    ]}

坐标约定：x / y 都是画布比例（0~1，x 相对宽、y 相对高），可略微越界（-1~2）。
- rect / ellipse：x,y 是外接框左上角，w,h 是外接框宽高；angle 是屏幕顺时针角度（绕框中心）。
- ray（光柱）：从 (x1,y1) 光源端 到 (x2,y2) 尾端 的一条带子；width 是带子宽度（相对图宽）；
  fade 是沿光柱方向的渐隐程度（0 = 整条一样亮，1 = 尾端完全消失）。
- poly：任意多边形；smooth=true 时把顶点当作闭合 Catmull-Rom 样条（曲线）。
- feather：羽化，高斯 sigma 相对短边的比例（0~0.3），0 = 硬边。
- opacity：该层总强度（0~1）。
- invert：反相遮罩 —— 效果作用在形状以外（画椭圆+压暗+反相 = 暗角）。
- ev：曝光（档，-4~+4）；temp：色温（-100 冷 ~ +100 暖）；tint：色调（-100 绿 ~ +100 品红）。
- contrast：线性光里绕中灰 0.18 的幂次对比（1 = 不变）；gamma：伽马（>1 提亮暗部，1 = 不变）。
- blend：调光结果与原图的混合方式 normal / screen / add / multiply / softlight / overlay。
- light：彩色发光叠加强度（0~3，线性光里直接加到像素上，做丁达尔光柱用）；color：光色 #rrggbb。

所有参数都有钳制与缺省值，JSON 坏了也只当日志 + 原图返回，绝不抛异常。
"""

import json
import math
import re
import time

import cv2
import numpy as np

EMPTY_LIGHTING = '{"v": 1, "layers": []}'
BLEND_MODES = ("normal", "screen", "add", "multiply", "softlight", "overlay")
KINDS = ("rect", "ellipse", "ray", "poly")
DEFAULT_LIGHT_COLOR = "#fff1d0"

# sRGB <-> 线性光 的查表（输入多是 8bit 解码来的浮点；4096 级，非 8bit 的浮点输入也不失真）
_LIN_LUT = None
_LUT_SIZE = 4096


def _lin_lut():
    global _LIN_LUT
    if _LIN_LUT is None:
        x = np.linspace(0.0, 1.0, _LUT_SIZE, dtype=np.float64)
        lin = np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4)
        _LIN_LUT = lin.astype(np.float32)
    return _LIN_LUT


def srgb_to_linear(rgb):
    """[...,3] 0..1 sRGB 浮点 → 线性光 float32。"""
    idx = np.clip(rgb * (_LUT_SIZE - 1) + 0.5, 0.0, _LUT_SIZE - 1).astype(np.int32)
    return _lin_lut()[idx]


def linear_to_srgb(lin):
    """[...,3] 线性光 0..1 → sRGB float32 0..1。"""
    x = np.clip(lin, 0.0, 1.0).astype(np.float32, copy=False)
    s = np.float32(1.055) * np.power(x, np.float32(1.0 / 2.4)) - np.float32(0.055)
    return np.where(x <= 0.0031308, x * np.float32(12.92), s).astype(np.float32)


# ---------------------------------------------------------------------------
# JSON 解析与钳制
# ---------------------------------------------------------------------------

def _num(value, default, lo, hi):
    if isinstance(value, bool) or value is None:
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(number):
        return float(default)
    return float(max(lo, min(hi, number)))


def _flag(value, default=False):
    return value if isinstance(value, bool) else bool(default)


def _hex(value, default=DEFAULT_LIGHT_COLOR):
    text = str(value or "").strip().lower()
    if re.fullmatch(r"#[0-9a-f]{6}", text):
        return text
    if re.fullmatch(r"#[0-9a-f]{3}", text):
        return "#" + "".join(ch * 2 for ch in text[1:])
    return default


def _hex_linear(text):
    rgb = np.array([int(text[1:3], 16), int(text[3:5], 16), int(text[5:7], 16)], dtype=np.float32) / 255.0
    return srgb_to_linear(rgb)


def parse_layers(payload):
    """lighting JSON → 校验、钳制后的图层列表；认不出的层直接跳过。"""
    data = payload
    if isinstance(payload, str):
        if not payload.strip():
            return []
        try:
            data = json.loads(payload)
        except (ValueError, TypeError):
            print("[AI-zzm] 打光画布：layers 不是合法 JSON，按没有图层处理", flush=True)
            return []
    if isinstance(data, dict):
        data = data.get("layers", [])
    if not isinstance(data, list):
        return []

    layers = []
    for item in data:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind not in KINDS:
            continue
        layer = {
            "kind": kind,
            "feather": _num(item.get("feather"), 0.03, 0.0, 0.5),
            "opacity": _num(item.get("opacity"), 1.0, 0.0, 1.0),
            "invert": _flag(item.get("invert"), False),
            "ev": _num(item.get("ev"), 0.0, -4.0, 4.0),
            "temp": _num(item.get("temp"), 0.0, -100.0, 100.0),
            "tint": _num(item.get("tint"), 0.0, -100.0, 100.0),
            "contrast": _num(item.get("contrast"), 1.0, 0.25, 2.0),
            "gamma": _num(item.get("gamma"), 1.0, 0.3, 3.0),
            "blend": item.get("blend") if item.get("blend") in BLEND_MODES else "normal",
            "light": _num(item.get("light"), 0.0, 0.0, 3.0),
            "color": _hex(item.get("color")),
        }
        if kind in ("rect", "ellipse"):
            layer["x"] = _num(item.get("x"), 0.0, -1.0, 2.0)
            layer["y"] = _num(item.get("y"), 0.0, -1.0, 2.0)
            layer["w"] = _num(item.get("w"), 0.0, 0.0, 3.0)
            layer["h"] = _num(item.get("h"), 0.0, 0.0, 3.0)
            layer["angle"] = _num(item.get("angle"), 0.0, -180.0, 180.0)
            if layer["w"] <= 1e-4 or layer["h"] <= 1e-4:
                continue
        elif kind == "ray":
            layer["x1"] = _num(item.get("x1"), 0.0, -1.0, 2.0)
            layer["y1"] = _num(item.get("y1"), 0.0, -1.0, 2.0)
            layer["x2"] = _num(item.get("x2"), 0.0, -1.0, 2.0)
            layer["y2"] = _num(item.get("y2"), 0.0, -1.0, 2.0)
            layer["width"] = _num(item.get("width"), 0.06, 0.001, 0.9)
            layer["fade"] = _num(item.get("fade"), 0.85, 0.0, 1.0)
        else:  # poly
            raw = item.get("points")
            points = []
            if isinstance(raw, list):
                for point in raw:
                    if isinstance(point, (list, tuple)) and len(point) >= 2:
                        points.append([_num(point[0], 0.0, -1.0, 2.0), _num(point[1], 0.0, -1.0, 2.0)])
            if len(points) < 3:
                continue
            layer["points"] = points[:256]
            layer["smooth"] = _flag(item.get("smooth"), True)
        layers.append(layer)
    return layers


# ---------------------------------------------------------------------------
# 几何 → 像素多边形
# ---------------------------------------------------------------------------

def _rot(u, v, degrees):
    """屏幕坐标（y 向下）里顺时针旋转 degrees 度。"""
    a = math.radians(degrees)
    c, s = math.cos(a), math.sin(a)
    return u * c - v * s, u * s + v * c


def _box_frame(layer, width, height):
    cx = (layer["x"] + layer["w"] / 2.0) * width
    cy = (layer["y"] + layer["h"] / 2.0) * height
    hw = layer["w"] / 2.0 * width
    hh = layer["h"] / 2.0 * height
    return cx, cy, hw, hh


def _rect_points(layer, width, height):
    cx, cy, hw, hh = _box_frame(layer, width, height)
    angle = layer["angle"]
    pts = []
    for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
        u, v = _rot(sx * hw, sy * hh, angle)
        pts.append((cx + u, cy + v))
    return np.asarray(pts, dtype=np.float32)


def _ellipse_points(layer, width, height, samples=96):
    cx, cy, hw, hh = _box_frame(layer, width, height)
    angle = layer["angle"]
    pts = []
    for i in range(samples):
        theta = 2.0 * math.pi * i / samples
        u, v = _rot(hw * math.cos(theta), hh * math.sin(theta), angle)
        pts.append((cx + u, cy + v))
    return np.asarray(pts, dtype=np.float32)


def _ray_geometry(layer, width, height):
    p1 = np.array([layer["x1"] * width, layer["y1"] * height], dtype=np.float64)
    p2 = np.array([layer["x2"] * width, layer["y2"] * height], dtype=np.float64)
    delta = p2 - p1
    length = float(np.hypot(delta[0], delta[1]))
    if length < 0.5:
        return None
    d = delta / length
    n = np.array([-d[1], d[0]], dtype=np.float64)
    hw = layer["width"] * width / 2.0
    corners = np.array([p1 + n * hw, p1 - n * hw, p2 - n * hw, p2 + n * hw], dtype=np.float32)
    return corners, p1, d, length


def catmull_rom(points, samples=12):
    """闭合 Catmull-Rom 样条采样 → 稠密多边形。points: [[x,y],...] 像素坐标。"""
    pts = np.asarray(points, dtype=np.float64)
    n = len(pts)
    if n < 3:
        return pts
    out = []
    for i in range(n):
        p0, p1, p2, p3 = pts[(i - 1) % n], pts[i], pts[(i + 1) % n], pts[(i + 2) % n]
        for k in range(samples):
            t = k / samples
            t2 = t * t
            t3 = t2 * t
            q = 0.5 * (2.0 * p1 + (-p0 + p2) * t + (2.0 * p0 - 5.0 * p1 + 4.0 * p2 - p3) * t2
                       + (-p0 + 3.0 * p1 - 3.0 * p2 + p3) * t3)
            out.append(q)
    return np.asarray(out, dtype=np.float64)


def _shape_polygon(layer, width, height):
    """图层 → (像素多边形 float32 / None, 光柱渐变信息 / None)。"""
    kind = layer["kind"]
    if kind == "rect":
        return _rect_points(layer, width, height), None
    if kind == "ellipse":
        return _ellipse_points(layer, width, height), None
    if kind == "ray":
        geo = _ray_geometry(layer, width, height)
        if geo is None:
            return None, None
        corners, p1, d, length = geo
        return corners, (p1, d, length, layer["fade"])
    pts = np.asarray(layer["points"], dtype=np.float64) * np.array([width, height], dtype=np.float64)
    if layer.get("smooth", True) and len(pts) >= 3:
        pts = catmull_rom(pts, 12)
    return pts.astype(np.float32), None


# ---------------------------------------------------------------------------
# 遮罩
# ---------------------------------------------------------------------------

def _gaussian(mask, sigma):
    """float32 遮罩高斯模糊；大 sigma 先降采样再模糊，视觉一致、速度快。"""
    h, w = mask.shape
    if sigma <= 0.3 or h < 2 or w < 2:
        return mask
    if sigma <= 12.0:
        return cv2.GaussianBlur(mask, (0, 0), sigmaX=sigma, sigmaY=sigma, borderType=cv2.BORDER_REFLECT_101)
    factor = int(max(2, min(16, round(sigma / 4.0))))
    sw, sh = max(1, w // factor), max(1, h // factor)
    small = cv2.resize(mask, (sw, sh), interpolation=cv2.INTER_AREA)
    small = cv2.GaussianBlur(small, (0, 0), sigmaX=sigma / factor, sigmaY=sigma / factor,
                             borderType=cv2.BORDER_REFLECT_101)
    return cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)


def build_mask(layer, width, height):
    """图层 → (ROI 遮罩 float32 [rh,rw] 0~1, x0, y0)；空形状返回 None。"""
    pts, ray = _shape_polygon(layer, width, height)
    if pts is None or len(pts) < 3:
        return None
    pts = pts.astype(np.float32)
    x0 = int(math.floor(float(pts[:, 0].min())))
    x1 = int(math.ceil(float(pts[:, 0].max()))) + 1
    y0 = int(math.floor(float(pts[:, 1].min())))
    y1 = int(math.ceil(float(pts[:, 1].max()))) + 1
    if x1 <= x0 or y1 <= y0:
        return None
    sigma = layer["feather"] * min(width, height)
    if layer["invert"]:
        # 反相遮罩作用在形状以外 —— 外面是整张画布，ROI 必须是全图
        rx0, ry0, rx1, ry1 = 0, 0, width, height
    else:
        pad = int(math.ceil(3.0 * sigma)) + 2
        rx0, rx1 = max(0, x0 - pad), min(width, x1 + pad)
        ry0, ry1 = max(0, y0 - pad), min(height, y1 + pad)
    if rx1 - rx0 < 1 or ry1 - ry0 < 1:
        return None
    rw, rh = rx1 - rx0, ry1 - ry0

    mask = np.zeros((rh, rw), dtype=np.uint8)
    shifted = (pts - np.array([rx0, ry0], dtype=np.float32)) * 16.0
    poly = np.round(shifted).astype(np.int32)
    cv2.fillPoly(mask, [poly], 255, lineType=cv2.LINE_AA, shift=4)
    m = mask.astype(np.float32) / 255.0

    if sigma > 0.3:
        m = _gaussian(m, sigma)

    if ray is not None:
        p1, d, length, fade = ray
        xs = np.arange(rx0, rx1, dtype=np.float32) + 0.5
        ys = np.arange(ry0, ry1, dtype=np.float32) + 0.5
        t = ((xs[None, :] - p1[0]) * d[0] + (ys[:, None] - p1[1]) * d[1]) / length
        np.clip(t, 0.0, 1.0, out=t)
        m *= (1.0 - fade * t)

    if layer["invert"]:
        m = 1.0 - m
    opacity = layer["opacity"]
    if opacity < 1.0:
        m *= opacity
    return m, rx0, ry0


# ---------------------------------------------------------------------------
# 单层合成
# ---------------------------------------------------------------------------

def _is_adjust_neutral(layer):
    return (layer["ev"] == 0.0 and layer["temp"] == 0.0 and layer["tint"] == 0.0
            and layer["contrast"] == 1.0 and layer["gamma"] == 1.0)


def _adjust(O, layer):
    """O: ROI 线性光 [h,w,3] → 调光后的层像素（0~1）。"""
    t = layer["temp"] / 100.0
    u = layer["tint"] / 100.0
    gain = np.array([
        max(0.05, (1.0 + 0.30 * t) * (1.0 + 0.12 * u)),
        max(0.05, 1.0 - 0.22 * u),
        max(0.05, (1.0 - 0.30 * t) * (1.0 + 0.12 * u)),
    ], dtype=np.float32) * np.float32(2.0 ** layer["ev"])
    x = O * gain
    contrast = layer["contrast"]
    if contrast != 1.0:
        x = np.float32(0.18) * np.power(np.maximum(x, 0.0) / np.float32(0.18), np.float32(contrast))
    gamma = layer["gamma"]
    if gamma != 1.0:
        x = np.power(np.maximum(x, 0.0), np.float32(1.0 / gamma))
    return np.minimum(x, 1.0)


def _blend(O, adj, mode):
    if mode == "screen":
        return 1.0 - (1.0 - O) * (1.0 - adj)
    if mode == "add":
        return np.minimum(O + adj, 1.0)
    if mode == "multiply":
        return O * adj
    if mode == "softlight":
        d = np.where(O <= 0.25, ((16.0 * O - 12.0) * O + 4.0) * O, np.sqrt(np.maximum(O, 0.0)))
        return np.where(adj <= 0.5, O - (1.0 - 2.0 * adj) * O * (1.0 - O), O + (2.0 * adj - 1.0) * (d - O))
    if mode == "overlay":
        return np.where(O <= 0.5, 2.0 * O * adj, 1.0 - 2.0 * (1.0 - O) * (1.0 - adj))
    return adj


def apply_layer(img_lin, layer, width, height):
    """就地修改 img_lin（线性光 [H,W,3] float32）。"""
    if layer["opacity"] <= 0.0:
        return
    mode = layer["blend"]
    light = layer["light"]
    adjust_active = not _is_adjust_neutral(layer)
    if not adjust_active and mode == "normal" and light <= 0.0:
        return
    info = build_mask(layer, width, height)
    if info is None:
        return
    m, rx0, ry0 = info
    if float(m.max()) <= 0.0:
        return
    rh, rw = m.shape
    roi = img_lin[ry0:ry0 + rh, rx0:rx0 + rw, :]
    O = np.array(roi, dtype=np.float32, copy=True)      # 本层输入的一份快照
    out = None

    if adjust_active or mode != "normal":
        adj = _adjust(O, layer)
        eff = adj if mode == "normal" else _blend(O, adj, mode)
        out = O + (eff - O) * m[..., None]

    if light > 0.0:
        color = _hex_linear(layer["color"])
        add = color[None, None, :] * (np.float32(light) * m[..., None])
        out = (O if out is None else out) + add

    if out is not None:
        np.clip(out, 0.0, 1.0, out=out)
        roi[:] = out


def relight_numpy(rgb, layers):
    """numpy [H,W,3] 0..1 sRGB → 打光后的 float32 [H,W,3] 0..1。"""
    height, width = rgb.shape[:2]
    lin = srgb_to_linear(rgb)
    for layer in layers:
        apply_layer(lin, layer, width, height)
    return linear_to_srgb(lin)


# ---------------------------------------------------------------------------
# ComfyUI 节点
# ---------------------------------------------------------------------------

class RelightCanvas:
    """画形状 → 局部打光 / 压暗。"""

    DESCRIPTION = (
        "在照片上画形状，对形状内（或形状外）做局部打光 / 压暗。\n"
        "· 工具：选择、矩形、椭圆（按住 Shift 锁正圆）、光柱（从光源端拖到衰减端，做丁达尔光）、曲线（点选顶点，平滑样条）\n"
        "· 每层可调：曝光 EV、色温、色调、对比、伽马、混合模式、发光强度与光色、羽化、强度、反相\n"
        "· 「光柱」层自带沿长度方向的渐隐（尾端渐隐）与宽度，默认暖白光，适合做丁达尔光束\n"
        "· 发光 > 0 时在形状内直接叠加彩色光；曝光、色温等调整的是原像素\n"
        "· 背景直接显示输入照片（上游节点预览），所有参数存在节点里，改完重新排队即可，原图不动"
    )

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {"tooltip": "要重新打光的照片；画布会直接把它显示为底图。"}),
            },
            "optional": {
                "layers": ("STRING", {"default": EMPTY_LIGHTING, "multiline": False,
                                      "tooltip": "画布上画的形状与调光参数，由画布自己写，不用手改。"}),
            },
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("图像",)
    OUTPUT_TOOLTIPS = ("打光后的图，尺寸与输入一致，可直接接保存 / 放大节点。",)
    FUNCTION = "relight"
    CATEGORY = "⚡ zzm工具箱"
    SEARCH_ALIASES = [
        "zzm", "relight", "relight canvas", "打光", "打光画布", "重新打光", "调光",
        "丁达尔", "光束", "光柱", "局部提亮", "暗角", "power window", "mask", "light",
    ]

    def relight(self, image, layers=EMPTY_LIGHTING):
        import torch

        started = time.perf_counter()
        parsed = parse_layers(layers)
        if not parsed:
            print("[AI-zzm] 打光画布：没有图层，原图直通", flush=True)
            return (image.clone(),)

        if not isinstance(image, torch.Tensor):
            raise TypeError("打光画布：image 需要是 IMAGE 张量")
        if image.dim() == 3:
            image = image.unsqueeze(0)
        batch, height, width, channels = image.shape
        if height <= 0 or width <= 0:
            return (image.clone(),)

        results = []
        for index in range(batch):
            source = image[index, :, :, :3].detach().to(device="cpu", dtype=torch.float32).numpy()
            out_rgb = relight_numpy(np.ascontiguousarray(source, dtype=np.float32), parsed)
            results.append(torch.from_numpy(np.ascontiguousarray(out_rgb)))

        result = torch.stack(results, dim=0).to(device=image.device, dtype=image.dtype)
        if channels > 3:
            result = torch.cat([result, image[:, :, :, 3:].to(device=result.device, dtype=result.dtype)], dim=-1)

        kinds = {}
        for layer in parsed:
            kinds[layer["kind"]] = kinds.get(layer["kind"], 0) + 1
        summary = " / ".join(f"{k} {v}" for k, v in kinds.items())
        print(f"[AI-zzm] 打光画布：{len(parsed)} 层（{summary}）· {width}×{height} ×{batch} · "
              f"{time.perf_counter() - started:.2f}s", flush=True)
        return (result,)


NODE_CLASS_MAPPINGS = {"ZZM_RelightCanvas": RelightCanvas}
NODE_DISPLAY_NAME_MAPPINGS = {"ZZM_RelightCanvas": "打光画布"}