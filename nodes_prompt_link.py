"""提示词合并：把多个文本入口按顺序拼成一段。

入口是「文本1 / 文本2 …」，前端每连上一个就补一个空的，最多 20 个；
断开后又把尾部多出来的空入口收回去。
后端只声明前两个，第三个起由前端动态加出来，提交时以同名参数进 **kwargs。
"""
import re

MAX_SLOTS = 20
_SLOT = re.compile(r"^文本(\d+)$")


def _as_text(value):
    if isinstance(value, (list, tuple)):
        return ", ".join(_as_text(v) for v in value)
    return "" if value is None else str(value)


class PromptLink:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {},
            "optional": {
                "文本1": ("STRING", {"forceInput": True}),
                "文本2": ("STRING", {"forceInput": True}),
                "分隔符": ("STRING", {"default": "", "multiline": False}),
            },
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("提示词",)
    FUNCTION = "concat"
    CATEGORY = "⚡ zzm工具箱"
    SEARCH_ALIASES = ["zzm", "prompt link", "提示词合并", "文本合并", "多段提示词"]
    DESCRIPTION = "多个文本按顺序拼成一段。连上最后一个入口自动多出一个，断开后收回空入口，最多 20 个。"

    def concat(self, 文本1="", 文本2="", 分隔符="", **kwargs):
        slots = {"文本1": 文本1, "文本2": 文本2}
        for key, value in kwargs.items():
            match = _SLOT.match(str(key))
            if match and int(match.group(1)) <= MAX_SLOTS:
                slots[key] = value

        order = sorted(slots, key=lambda k: int(_SLOT.match(k).group(1)))
        parts = [t for t in (_as_text(slots[k]).strip() for k in order) if t]
        return (str(分隔符 or "").join(parts),)


NODE_CLASS_MAPPINGS = {"ZZM Prompt Link": PromptLink}
NODE_DISPLAY_NAME_MAPPINGS = {"ZZM Prompt Link": "提示词合并"}
