"""Post-processing + lightweight rule checks for free-form prompt text."""
from __future__ import annotations

import re

WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'\-]*")

_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_CROP_RE = re.compile(r"(out of frame|outside the frame|cropped|cut off|edge of the frame|cuts across|past the frame|beyond the frame|below the bottom edge|bottom edge)", re.I)
_HANDS_RE = re.compile(r"(left side of the (frame|image)|right side of the (frame|image)|frame[- ]left|frame[- ]right)", re.I)
_NEG_RE = re.compile(r"\b(no|without)\s+[a-z]", re.I)
_QUALITY_RE = re.compile(r"\b(masterpiece|best quality|8k|4k|ultra detailed|highly detailed|cinematic)\b", re.I)


def word_count(text: str) -> int:
    return len(WORD_RE.findall(text or ""))


def clean_output(text: str) -> str:
    """Strip fences / preambles, normalise snake_case tokens, flatten to one paragraph."""
    t = (text or "").strip()
    # strip markdown code fences
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```\s*$", "", t)
    t = t.replace("```", "")
    # drop leading lines that are not English prose (e.g. "提示词：" / "以下是...")
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    while lines:
        first = lines[0]
        cjk = len(_CJK_RE.findall(first))
        latin = len(re.findall(r"[A-Za-z]", first))
        if cjk > latin * 0.2:
            lines.pop(0)
            continue
        m = re.match(r"^(here is (the )?(prompt|description)|below is (the )?(prompt|description)|prompt|英文提示词)\s*[:：]\s*", first, re.I)
        if m:
            rest = first[m.end():].strip()
            if rest:
                lines[0] = rest
                break
            lines.pop(0)
            continue
        break
    t = " ".join(lines)
    # snake_case identifiers -> phrases
    t = re.sub(r"\b([A-Za-z]{2,}(?:_[A-Za-z0-9]+)+)\b", lambda m: m.group(1).replace("_", " "), t)
    # collapse whitespace
    t = re.sub(r"\s+", " ", t).strip()
    # strip wrapping quotes
    if len(t) >= 2 and t[0] in "\"“" and t[-1] in "\"”":
        t = t[1:-1].strip()
    return t


def check_prompt(text: str, min_words: int = 230, max_words: int = 520) -> tuple[bool, list[str]]:
    """Lightweight generic checks; returns (ok, issues)."""
    issues: list[str] = []
    n = word_count(text)
    if n < min_words:
        issues.append(f"太短（{n} 词，目标 320~420）")
    if n > max_words:
        issues.append(f"太长（{n} 词，目标 300~420）")
    if _CJK_RE.search(text):
        issues.append("混入了中文")
    if text.count(".") + text.count("!") + text.count("?") < 4:
        issues.append("不像完整段落")
    return (not issues), issues


def soft_warnings(text: str) -> list[str]:
    """Non-blocking hints (never trigger a retry)."""
    w: list[str] = []
    if word_count(text) < 300:
        w.append(f"篇幅偏短（{word_count(text)} 词，目标 320~420）")
    if not _CROP_RE.search(text):
        w.append("没提到裁切/画外部位")
    if not _HANDS_RE.search(text):
        w.append("没写到画面左右的手")
    if _NEG_RE.search(text):
        w.append("出现否定句（no/without …）")
    if _QUALITY_RE.search(text):
        w.append("出现无来源质量词")
    return w


def apply_prefix_suffix(text: str, prefix: str = "", suffix: str = "") -> str:
    t = (text or "").strip()
    pre = (prefix or "").strip()
    suf = (suffix or "").strip()
    if pre:
        t = pre.rstrip(" ,") + ", " + t
    if suf:
        t = t.rstrip() + " " + suf.lstrip()
    return t
