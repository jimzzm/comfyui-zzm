"""Skill loading for the reverse-prompt node.

A skill is a folder with SKILL.md (WorkBuddy / Claude style), or a flat <id>.md file
in built-in roots:

    ---
    name: 严格反推
    description: 补充反推时的硬规则
    suffix: ""                # 可选，追加在最终提示词末尾
    modes: reverse,optimize   # 可选，默认全部模式
    replace_system: true      # 可选，true 表示用技能正文替换默认系统提示词（官方 skill 用）
    source: ""                # 可选，来源说明
    ---
    (markdown body = standing instructions appended to the system prompt, or
     the complete system prompt when replace_system is true)

Search roots (in order):
  1. <this package>/skills/
  2. <ComfyUI>/user/default/skills/
  3. directories listed in env COMFY_PROMPT_REVERSE_SKILLS (os.pathsep separated)
  4. the `extra_skill_dir` widget on the node (one directory)
"""
from __future__ import annotations

import os
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent


def _comfy_roots() -> list[Path]:
    roots = []
    env = os.environ.get("COMFY_PROMPT_REVERSE_SKILLS", "")
    for p in env.split(os.pathsep):
        if p.strip():
            roots.append(Path(p.strip()))
    # ComfyUI user dir: this package sits in <ComfyUI>/custom_nodes/<pkg>
    try:
        comfy = PKG_DIR.parent.parent
        cand = comfy / "user" / "default" / "skills"
        roots.append(cand)
    except Exception:
        pass
    return roots


def _parse_frontmatter(text: str):
    meta, body = {}, text
    t = text.lstrip("\ufeff")
    if t.startswith("---"):
        lines = t.splitlines()
        end = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end = i
                break
        if end is not None:
            for ln in lines[1:end]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    meta[k.strip()] = v.strip().strip('"').strip("'")
            body = "\n".join(lines[end + 1:]).strip()
    return meta, body


def _load_skill_file(path: Path, root: Path, source: str):
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return None
    meta, body = _parse_frontmatter(text)
    sid = path.parent.name if path.name.lower() == "skill.md" else path.stem
    modes = meta.get("modes", "reverse,optimize,reverse_optimize")
    replace_system = str(meta.get("replace_system", "")).strip().lower() in ("1", "true", "yes", "on")
    return {
        "id": sid,
        "name": meta.get("name") or sid,
        "description": meta.get("description", ""),
        "suffix": meta.get("suffix", ""),
        "modes": [m.strip() for m in modes.split(",") if m.strip()],
        "replace_system": replace_system,
        "source": meta.get("source", ""),
        "body": body,
        "path": str(path),
        "root": str(root),
        "source_root": source,
    }


def discover(extra_dir: str = "") -> list[dict]:
    """Return all skills, deduplicated by id (first root wins)."""
    roots: list[tuple[Path, str]] = [(PKG_DIR / "skills", "builtin")]
    for r in _comfy_roots():
        roots.append((r, "user"))
    if extra_dir and str(extra_dir).strip():
        roots.append((Path(str(extra_dir).strip()), "extra"))

    seen, out = set(), []
    for root, source in roots:
        try:
            if not root.is_dir():
                continue
            # 官方 skill 排在内置列表前面，其余按目录名排序
            children = sorted(root.iterdir(), key=lambda p: (0 if p.name.startswith("official_") else 1, p.name.lower()))
            for child in children:
                if child.is_dir():
                    f = child / "SKILL.md"
                    if not f.is_file():
                        f = child / "skill.md"
                    if f.is_file():
                        sk = _load_skill_file(f, root, source)
                        if sk and sk["id"] not in seen:
                            seen.add(sk["id"])
                            out.append(sk)
                elif child.suffix.lower() == ".md" and child.name.lower() != "readme.md":
                    sk = _load_skill_file(child, root, source)
                    if sk and sk["id"] not in seen:
                        seen.add(sk["id"])
                        out.append(sk)
        except Exception:
            continue
    return out


NONE_LABEL = "不使用"


def _label(sk: dict, counts: dict) -> str:
    name = sk["name"]
    return name if counts.get(name, 0) <= 1 else f"{name}（{sk['id']}）"


def skill_options(extra_dir: str = "") -> list[str]:
    """下拉选项：中文技能名（重名时附带 id），第一项为“不使用”."""
    sks = discover(extra_dir)
    counts: dict = {}
    for s in sks:
        counts[s["name"]] = counts.get(s["name"], 0) + 1
    return [NONE_LABEL] + [_label(s, counts) for s in sks]


def get_skill(skill_selector: str, extra_dir: str = ""):
    """接受下拉显示的中文名或技能 id；none / 不使用 / 空 -> None."""
    raw = (skill_selector or "").strip()
    if raw in ("", "none", NONE_LABEL):
        return None
    sks = discover(extra_dir)
    counts: dict = {}
    for s in sks:
        counts[s["name"]] = counts.get(s["name"], 0) + 1
    for s in sks:
        if raw in (s["id"], _label(s, counts)):
            return s
    return None
