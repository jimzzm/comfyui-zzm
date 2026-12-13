"""
图像分辨率 — 由「宽高比 + 百万像素 + 倍数」算出宽高，或直接用自定义宽高，并给出对应空 Latent。

固定比例走 ComfyUI 官方 ResolutionSelector 的算法（comfy_extras/nodes_resolution.py）：
    scale = sqrt(百万像素 × 1024² / (宽比 × 高比))
    宽度  = round(宽比 × scale / 倍数) × 倍数
    高度  = round(高比 × scale / 倍数) × 倍数
选「自定义」时忽略百万像素与倍数，直接用「宽度」「高度」两个值。

比例表用的都是通用画幅（1:1 / 2:3 / 16:9 这类），没有引入外部实现。
倍数只给 8 / 16 / 32 / 64：本节点要顺手产出 Latent，宽高必须能被 8 整除，
否则 latent 与像素尺寸对不齐（官方节点不建 latent，所以它敢用 4 作步长）。

⚠️ 参数顺序尽量保持原样：前四项是 宽度 / 高度 / 宽高比 / 批量大小。
ComfyUI 载入工作流时按顺序把 widgets_values 填回各控件，顺序一变老工作流的存档值就会错位。

2026-12-14 删掉了「512×512、1024×1024 …」那批固定尺寸预设：它们在 run() 里直接返回
固定宽高、根本不看百万像素，调节百万像素时输出纹丝不动。老工作流里存着的旧值改由
_ratio() 从字符串里抠出比例，照常用百万像素重算。

前端 web/js/resolution_preview.js 会把最终分辨率实时写到输出插槽左侧，
它内置了一份同样的比例表 —— 改这里的数据时记得同步那一份。
"""

import math
import re

import torch

CUSTOM = "自定义"

# ---------------------------------------------------------------------------
# 比例表（宽比, 高比）
# ---------------------------------------------------------------------------
ASPECT_RATIOS = {
    "1:1（方形）": (1, 1),
    "2:3（竖版照片）": (2, 3),
    "3:2（横版照片）": (3, 2),
    "3:4（竖版标准）": (3, 4),
    "4:3（标准）": (4, 3),
    "5:7（竖版）": (5, 7),
    "9:16（竖屏）": (9, 16),
    "16:9（宽屏）": (16, 9),
    "21:9（超宽）": (21, 9),
    "1:2（长竖）": (1, 2),
    "2:1（长横）": (2, 1),
}

# 老工作流里被删掉的固定尺寸选项，值形如「1024×1024（1:1）」
_OLD_SIZE = re.compile(r"^\s*(\d+)\s*[\u00d7xX*]\s*(\d+)")
_WARNED = set()          # 未知比例只提示一次，别每条都刷


class AspectRatio:
    """算宽高 + 直接产出对应的空 Latent。"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                # 前四项顺序不可动：老工作流按位置恢复这些值
                "宽度": ("INT", {"default": 1024, "min": 64, "max": 8192, "step": 8}),
                "高度": ("INT", {"default": 1536, "min": 64, "max": 8192, "step": 8}),
                "宽高比": (
                    list(ASPECT_RATIOS.keys()) + [CUSTOM],
                    {"default": "1:1（方形）"},
                ),
                "批量大小": ("INT", {"default": 1, "min": 1, "max": 64}),
                # 以下两项是新增的，追加在末尾
                "百万像素": (
                    "FLOAT",
                    {"default": 1.0, "min": 0.1, "max": 16.0, "step": 0.1},
                ),
                "倍数": (
                    ["8", "16", "32", "64"],
                    {"default": "8"},
                ),
            },
        }

    RETURN_TYPES = ("INT", "INT", "INT", "LATENT")
    RETURN_NAMES = ("宽度", "高度", "批量大小", "Latent图像")
    FUNCTION = "run"
    CATEGORY = "⚡ zzm工具箱"
    SEARCH_ALIASES = [
        "zzm", "resolution", "分辨率", "图像分辨率",
        "宽高比", "图像高宽比", "aspect ratio", "megapixel", "latent", "自定义尺寸",
    ]
    DESCRIPTION = (
        "两种用法：\n"
        "· 选固定宽高比（1:1、16:9 这类）→ 由「百万像素」算出像素尺寸，每条边取到「倍数」的整数倍，宽高栏被忽略。\n"
        "· 选「自定义」→ 直接用「宽度」「高度」，百万像素与倍数不参与。\n"
        "同时输出同尺寸的空 Latent，可直接接 KSampler。\n"
        "算法与官方分辨率选择器一致：1.0 百万像素 ≈ 1024×1024（方形）。"
    )

    @staticmethod
    def _ratio(option):
        """宽高比选项 → (宽比, 高比)。

        老工作流里可能还存着「1024×1024（1:1）」这类已删除的固定尺寸预设，
        这里从字符串里把两个数字抠出来当比例用 —— 尺寸仍由百万像素决定，
        认不出来就退回 1:1。
        """
        pair = ASPECT_RATIOS.get(option)
        if pair:
            return pair

        match = _OLD_SIZE.match(str(option))
        if match:
            w, h = int(match.group(1)), int(match.group(2))
            if w > 0 and h > 0:
                if option not in _WARNED:
                    _WARNED.add(option)
                    print(f"[AI-zzm] 图像分辨率：旧预设「{option}」已移除，"
                          f"按 {w}:{h} 的比例结合百万像素重算", flush=True)
                return w, h

        if option not in _WARNED:
            _WARNED.add(option)
            print(f"[AI-zzm] 图像分辨率：不认识的比例「{option}」，按 1:1 处理", flush=True)
        return 1, 1

    def run(self, 宽度, 高度, 宽高比, 批量大小, 百万像素, 倍数):
        if 宽高比 == CUSTOM:
            width = int(宽度)
            height = int(高度)
        else:
            w_ratio, h_ratio = self._ratio(宽高比)
            multiple = int(倍数)
            total_pixels = float(百万像素) * 1024 * 1024
            scale = math.sqrt(total_pixels / (w_ratio * h_ratio))
            width = int(round(w_ratio * scale / multiple) * multiple)
            height = int(round(h_ratio * scale / multiple) * multiple)

        latent = torch.zeros([批量大小, 4, height // 8, width // 8])

        # 必须声明「这份 latent 是按 8 倍空间压缩造的」。
        # ComfyUI 的 KSampler 会把它换算到当前模型的 latent 格式：
        #   · SD/SDXL 等 8 倍格式 → 原样使用
        #   · Flux2 / MOSS 等 16 倍格式 → 尺寸减半，通道数由采样器补齐（fix_empty_latent_channels）
        # 少了这个键，16 倍格式的模型会把 8 倍 latent 直接按 16 倍解码 ——
        # 出图正好是设定值的 2 倍（例：设定 1248×1664 → 实出 2496×3328）。
        return (
            width,
            height,
            批量大小,
            {"samples": latent, "downscale_ratio_spacial": 8},
        )
