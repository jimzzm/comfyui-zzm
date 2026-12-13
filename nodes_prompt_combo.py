# ---------------------------------------------------------------------------
# 提示词组合 —— 多行提示词拼成一段
#
# 由 ComfyUI-Pixaroma 的 Prompt Multi（PixaromaPromptMulti）改写，保留它的
# 多行卡片交互，按 zzm 的要求改了几处：
#   1. 全部中文化
#   2. 去掉 Queue Text / List Prompts 两个模式按钮，不再排队跑 N 次
#   3. 只留一个输出：所有启用的行压掉换行，首尾成对引号去掉
#   4. 没有连接符 —— 标点自己写在行里，行与行直接相接
#
# 数据通路：前端把「启用且非空」的行文本塞进隐藏输入 PromptComboState
# （JSON），拼接在后端完成 —— 后端是唯一权威。
# ---------------------------------------------------------------------------
import json
import re

# 首尾成对才去掉，中间和孤立的引号一律不动（那是用户内容）
_QUOTE_PAIRS = (
    ('"', '"'),
    ("'", "'"),
    ("\u201c", "\u201d"),      # “ ”
    ("\u2018", "\u2019"),      # ‘ ’
    ("\u300c", "\u300d"),      # 「 」
    ("\u300e", "\u300f"),      # 『 』
    ("`", "`"),
)

# 直接相接时的兜底：两头都没标点才补一个空格，免得 "a cat" + "sitting"
# 粘成 "a catsitting"。行尾写了标点就完全按原样接（标点后不再补空格）。
_TAIL_PUNCT = tuple(",.!?;:、，。！？；：…—·）》」』】\"'")
_HEAD_PUNCT = tuple(",.!?;:、，。！？；：…（(《「『【\"'")


def _strip_wrapping_quotes(s):
    changed = True
    while changed and len(s) >= 2:
        changed = False
        for left, right in _QUOTE_PAIRS:
            if s.startswith(left) and s.endswith(right) and len(s) >= len(left) + len(right):
                s = s[len(left):len(s) - len(right)].strip()
                changed = True
    return s


def flatten_row(text):
    """一行 → 一段：换行和连续空白压成一个空格，首尾成对引号去掉。

    \\s 在 Python 里默认就包含全角空格 \\u3000 和不换行空格，所以中文
    提示词里用全角空格分行的也能压实。
    """
    s = re.sub(r"\s+", " ", str(text if text is not None else ""))
    return _strip_wrapping_quotes(s.strip()).strip()


def join_segments(parts):
    """直接相接；只有前段末尾和后段开头都没标点时补一个空格。"""
    out = ""
    for p in parts:
        if out and not out.endswith(_TAIL_PUNCT) and not p.startswith(_HEAD_PUNCT):
            out += " "
        out += p
    return out


def rows_from_state(payload):
    """隐藏输入 → 文本列表。兼容三种形态：{"rows":[...]} / [...] / 纯字符串项。"""
    if not payload:
        return []
    try:
        data = json.loads(payload)
    except (ValueError, TypeError):
        print("[AI-zzm] 提示词组合：PromptComboState 不是合法 JSON，按空处理", flush=True)
        return []

    if isinstance(data, dict):
        data = data.get("rows", [])
    if not isinstance(data, list):
        return []

    out = []
    for item in data:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            if not item.get("enabled", True):
                continue          # 前端已经滤过一遍，这里再兜一次
            text = item.get("text")
            if isinstance(text, str):
                out.append(text)
    return out


class PromptCombo:
    """多行提示词 → 一段。"""

    DESCRIPTION = (
        "把多行提示词直接拼成一段，接 CLIP Text Encode。\n"
        "· 每行一个片段，标点写在行里 —— 行与行之间不加任何分隔符\n"
        "· ON/OFF 控制这一行参不参与拼接（不删行，只跳过），拖动 ⋮⋮ 排序\n"
        "· 输出压掉换行、去掉首尾成对引号；只有一个输出、只跑一次"
    )

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {},
            "hidden": {"PromptComboState": ("STRING", {"default": "{}"})},
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("提示词",)
    OUTPUT_TOOLTIPS = ("所有启用行拼成的一段文本：无换行、无引号、无分隔符。",)
    FUNCTION = "combine"
    CATEGORY = "⚡ zzm工具箱"
    SEARCH_ALIASES = ["zzm", "prompt combo", "提示词组合", "多段提示词", "拼接提示词"]

    def combine(self, PromptComboState="{}"):
        rows = rows_from_state(PromptComboState)
        parts = [p for p in (flatten_row(r) for r in rows) if p]
        text = join_segments(parts)

        if not rows:
            print("[AI-zzm] 提示词组合：没有任何启用行（PromptComboState 为空）", flush=True)
        else:
            print(f"[AI-zzm] 提示词组合：{len(parts)}/{len(rows)} 行 → {len(text)} 字", flush=True)
        return (text,)


NODE_CLASS_MAPPINGS = {"ZZM Prompt Combo": PromptCombo}
NODE_DISPLAY_NAME_MAPPINGS = {"ZZM Prompt Combo": "提示词组合"}
