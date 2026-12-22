"""Local VLM backend: llama.cpp (llama-server subprocess, OpenAI compatible endpoint)."""
from __future__ import annotations

import base64
import concurrent.futures
import functools
import gc
import hashlib
import html as html_lib
import io
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
COMFY_ROOT = PKG_DIR.parent.parent  # <ComfyUI>/custom_nodes/<pkg> -> <ComfyUI>

# llama-server 的 --fit-target 显存留白（MiB）：把总显存占用控制在 18GB 左右。
# 18GB 以内的模型留 1.5GB 余量；超过 18GB 的大模型（如 Qwen4 31G）留 4.8GB 余量。
FIT_TARGET_DEFAULT = 1536
FIT_TARGET_BIG_MODEL = 4800
BIG_MODEL_MB = 18 * 1024

AUTO_MODEL = "自动选择（推荐）"
NO_MODEL_LABEL = "未检测到模型（请把 GGUF 放到 models/LLM）"
LLAMA_RELEASES_URL = "https://github.com/ggml-org/llama.cpp/releases"
LLAMA_RELEASES_ATOM_URL = "https://github.com/ggml-org/llama.cpp/releases.atom"
LLAMA_INSTALL_DIR = PKG_DIR / "bin" / "llama"
# 在线查询全部抽风时的兜底构建（已验证含 Windows x64 CUDA/Vulkan/CPU 资产）
DEFAULT_LLAMA_TAG = "b13604"


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------

def models_llm_dir() -> Path:
    """Primary LLM model directory (used in messages and as default scan root)."""
    try:
        import folder_paths  # type: ignore
        return Path(folder_paths.models_dir) / "LLM"
    except Exception:
        return COMFY_ROOT / "models" / "LLM"


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except Exception:
        return str(a).lower() == str(b).lower()


def models_llm_dirs() -> list[Path]:
    """All existing model roots: models/LLM, models/llm, folder_paths LLM registry (extra_model_paths), env override."""
    dirs: list[Path] = []

    def add(p) -> None:
        try:
            rp = Path(p)
            if rp.is_dir() and not any(_same_dir(rp, d) for d in dirs):
                dirs.append(rp)
        except Exception:
            pass

    try:
        import folder_paths  # type: ignore
        base = Path(folder_paths.models_dir)
        add(base / "LLM")
        add(base / "llm")
        reg = getattr(folder_paths, "folder_names_and_paths", {}).get("LLM")
        if reg:
            roots = reg[0] if isinstance(reg, tuple) else reg
            for r in roots:
                add(r)
    except Exception:
        add(COMFY_ROOT / "models" / "LLM")
    for part in os.environ.get("COMFY_PROMPT_REVERSE_MODEL_DIRS", "").split(os.pathsep):
        if part.strip():
            add(part.strip())
    return dirs


def _iterate_ggufs(only_mmproj: bool | None = None):
    """Yield (base_root, path) for GGUF files in every model root."""
    dirs = models_llm_dirs()
    if not dirs:
        dirs = [models_llm_dir()]
    seen_files: set[str] = set()
    for base in dirs:
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.gguf")):
            key = os.path.normcase(str(p.resolve()))
            if key in seen_files:
                continue
            seen_files.add(key)
            is_mm = "mmproj" in p.name.lower()
            if only_mmproj is True and not is_mm:
                continue
            if only_mmproj is False and is_mm:
                continue
            yield base, p


def list_gguf_models() -> list[str]:
    out, seen = [], set()
    for base, p in _iterate_ggufs(False):
        rel = p.relative_to(base).as_posix()
        if rel not in seen:
            seen.add(rel)
            out.append(rel)
    return sorted(out)


def list_mmproj_models() -> list[str]:
    out, seen = [], set()
    for base, p in _iterate_ggufs(True):
        rel = p.relative_to(base).as_posix()
        if rel not in seen:
            seen.add(rel)
            out.append(rel)
    return sorted(out)


def resolve_model(name: str, mmproj: bool = False) -> Path | None:
    name = (name or "").strip()
    if not name:
        return None
    p = Path(name)
    if p.is_absolute() and p.is_file():
        return p
    dirs = models_llm_dirs() or [models_llm_dir()]
    for root in dirs:
        cands = [root / name, root / Path(name).name]
        if root.is_dir():
            cands += list(root.rglob(Path(name).name))
        for c in cands:
            if c.is_file():
                return c
    return None


def pick_auto_model(use_vision: bool = False) -> str | None:
    """Choose a default model on this machine: preferred 27B if present, else best candidate."""
    models = list_gguf_models()
    if not models:
        return None
    preferred = "Qwen3.8/Qwen3.8-27B-Q4_K_M.gguf"
    if preferred in models:
        return preferred

    def rank(m: str):
        low = m.lower()
        score = 0
        if "qwen3.8" in low or "qwen3_8" in low:
            score += 2
        if "27b" in low:
            score += 2
        if use_vision and resolve_mmproj(m) is not None:
            score += 10
        return (-score, m)

    return sorted(models, key=rank)[0]


def resolve_model_choice(requested: str, use_vision: bool = True) -> tuple[str, Path]:
    """Resolve dropdown value (or 自动选择) to (display_name, path); raise clear Chinese errors."""
    models = list_gguf_models()
    if not models:
        raise FileNotFoundError(
            f"未检测到任何 GGUF 模型。请把主模型（以及配套的 *mmproj*.gguf 视觉模型）放到：\n"
            f"{models_llm_dir()}\n放好后重启或刷新页面，本节点会自动扫描出来。")
    req = (requested or "").strip()
    if req in (AUTO_MODEL, "", NO_MODEL_LABEL):
        chosen = pick_auto_model(use_vision)
    elif req in models:
        chosen = req
    else:
        p = resolve_model(req, mmproj=False)
        if p is not None and "mmproj" not in p.name.lower():
            chosen = req
        else:
            raise FileNotFoundError(
                f"找不到模型 {req!r}。当前可用模型：{models}。请在节点“模型”下拉重新选择，或选“{AUTO_MODEL}”。")
    path = resolve_model(chosen or "", mmproj=False)
    if path is None:
        raise FileNotFoundError(f"模型文件不存在：{chosen}（查找目录：{models_llm_dir()}）。请检查 models/LLM 目录。")
    return chosen, path


# ---------------------------------------------------------------------------
# GGUF metadata (header only) + vision projector (mmproj) auto pairing
# ---------------------------------------------------------------------------

_GGUF_SCALARS = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
_GGUF_TYPE_SIZE = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
_META_CACHE: dict = {}


def _gguf_str(f) -> str:
    n = struct.unpack("<Q", f.read(8))[0]
    return f.read(n).decode("utf-8", "replace")


def gguf_meta(path) -> dict:
    """Read scalar/string metadata from a GGUF header (arrays are skipped, not stored)."""
    p = Path(path)
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    if key in _META_CACHE:
        return _META_CACHE[key]
    meta: dict = {}
    try:
        with open(p, "rb") as f:
            if f.read(4) != b"GGUF":
                return {}
            f.read(4)  # version
            f.read(8)  # tensor count
            n_kv = struct.unpack("<Q", f.read(8))[0]
            for _ in range(n_kv):
                k = _gguf_str(f)
                t = struct.unpack("<I", f.read(4))[0]
                if t == 8:
                    meta[k] = _gguf_str(f)
                elif t in _GGUF_SCALARS:
                    meta[k] = struct.unpack(_GGUF_SCALARS[t], f.read(struct.calcsize(_GGUF_SCALARS[t])))[0]
                elif t == 9:
                    et = struct.unpack("<I", f.read(4))[0]
                    n = struct.unpack("<Q", f.read(8))[0]
                    if et == 8:
                        for _ in range(n):
                            ln = struct.unpack("<Q", f.read(8))[0]
                            f.seek(ln, 1)
                    elif et in _GGUF_TYPE_SIZE:
                        f.seek(n * _GGUF_TYPE_SIZE[et], 1)
                    else:
                        break
                else:
                    break
    except Exception:
        pass
    _META_CACHE[key] = meta
    return meta


def model_arch(path) -> str:
    return str(gguf_meta(path).get("general.architecture") or "")


_QUANT_TOKENS = {
    "mmproj", "gguf", "f16", "f32", "fp16", "fp32", "bf16", "fp8", "f8",
    "q2", "q3", "q4", "q5", "q6", "q8", "q8_0", "q4_k", "q4_k_m", "q4_k_s", "q4_0", "q4_1",
    "q5_k", "q5_k_m", "q5_k_s", "q5_0", "q5_1", "q6_k", "q3_k", "q3_k_m", "q3_k_s", "q3_k_l",
    "q2_k", "iq1", "iq2", "iq3", "iq4", "iq4_xs", "iq3_s", "iq3_xxs", "iq3_xs", "iq2_xs", "iq2_xxs",
    "k", "m", "s", "l", "xl", "xxl",
}


def _name_tokens(name: str) -> set[str]:
    stem = Path(name).name.lower()
    if stem.endswith(".gguf"):
        stem = stem[:-5]
    out = set()
    for tok in re.split(r"[-_.\s]+", stem):
        if not tok or tok in _QUANT_TOKENS:
            continue
        if tok.isdigit():  # 版本号/序号（3.8 里的 8、Q8_0 里的 0）
            continue
        out.add(tok)
    return out


def _mmproj_score(model_name: str, model_meta: dict, mm_name: str, mm_meta: dict, same_dir: bool):
    """Return a compatibility rank or None if the projector is clearly incompatible."""
    arch = str(model_meta.get("general.architecture") or "")
    emb = model_meta.get(f"{arch}.embedding_length")
    dim = mm_meta.get("clip.vision.projection_dim")
    if emb and dim:
        try:
            if int(emb) != int(dim):
                return None
        except (TypeError, ValueError):
            pass
    score = 0
    if emb and dim:
        score += 100  # 模型隐藏维度 == 视觉投影维度，硬匹配
    score += 10 * len(_name_tokens(model_name) & _name_tokens(mm_name))
    if same_dir:
        score += 5
    return score


def resolve_mmproj_detail(model_name: str) -> tuple[str | None, list[str], str]:
    """Pick the mmproj for a main model; returns (chosen, candidates, reason).

    candidates lists the relevant mmproj names to show when pairing fails, so the
    user can tell which projectors exist and what to rename/place.
    """
    all_mm = list_mmproj_models()
    model_path = resolve_model(model_name, mmproj=False)
    if model_path is None:
        return None, all_mm, f"找不到主模型 {model_name!r}"
    if not all_mm:
        return None, [], f"{models_llm_dir()} 下没有任何 *mmproj*.gguf 视觉模型文件"
    mmeta = gguf_meta(model_path)
    scored: list[tuple[int, str]] = []
    for rel in all_mm:
        p = resolve_model(rel, mmproj=True)
        if p is None:
            continue
        pmeta = gguf_meta(p)
        sc = _mmproj_score(model_name, mmeta, rel, pmeta, p.parent.resolve() == model_path.parent.resolve())
        if sc is not None and sc > 0:
            scored.append((sc, rel))
    if not scored:
        details = []
        for rel in all_mm:
            p = resolve_model(rel, mmproj=True)
            pmeta = gguf_meta(p) if p else {}
            details.append(f"{rel}（vision projection_dim={pmeta.get('clip.vision.projection_dim', '?')}）")
        return None, all_mm, "所有视觉模型都与该主模型不匹配；候选：" + "；".join(details)
    scored.sort(key=lambda x: (-x[0], x[1]))
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        tied = [rel for sc, rel in scored if sc == scored[0][0]]
        return None, tied, "有多个并列候选视觉模型，无法确定该配哪个：" + "、".join(tied)
    return scored[0][1], [rel for _, rel in scored], "ok"


def resolve_mmproj(model_name: str) -> str | None:
    """Pick the vision projector (mmproj) that belongs to the chosen main model.

    Pairing is decided by GGUF metadata (model embedding_length == projector
    clip.vision.projection_dim) plus filename/folder affinity, never by a manual dropdown.
    """
    return resolve_mmproj_detail(model_name)[0]


# ---------------------------------------------------------------------------
# llama-server executable discovery (pick the newest build)
# ---------------------------------------------------------------------------

def _server_build(exe: Path) -> int:
    try:
        r = subprocess.run([str(exe), "--version"], capture_output=True, text=True, timeout=15,
                           cwd=str(exe.parent), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        m = re.search(r"build\s+(\d+)", (r.stdout or "") + "\n" + (r.stderr or ""))
        return int(m.group(1)) if m else 0
    except Exception:
        return 0


@functools.lru_cache(maxsize=1)
def find_llama_server() -> Path | None:
    env = os.environ.get("LLAMA_SERVER_EXE", "").strip()
    if env and Path(env).is_file():
        return Path(env)
    cands: list[Path] = []
    h3 = COMFY_ROOT / "custom_nodes" / "ComfyUI_Qwen_H3_Prompt"
    cfg = h3 / "runtime_config.json"
    if cfg.is_file():
        try:
            exe = json.loads(cfg.read_text(encoding="utf-8")).get("executable")
            if exe and (h3 / exe).is_file():
                cands.append((h3 / exe).resolve())
        except Exception:
            pass
    # 本机独立编译的新版 llama.cpp（Qwen4 需要较新的 llama-server）；
    # 兼容 <盘>/ComfyUI/ComfyUI 的启动器目录结构和 <盘>/ComfyUI 的直接安装结构
    base_dirs = [COMFY_ROOT.parent, COMFY_ROOT.parent.parent, COMFY_ROOT]
    for bd in base_dirs:
        for extra in (bd / "llama.cpp" / "llama-server.exe",
                      bd / "llama.cpp" / "build" / "bin" / "llama-server.exe"):
            if extra.is_file():
                cands.append(extra.resolve())
    for base in (h3, PKG_DIR):
        if base.is_dir():
            cands += sorted(base.rglob("llama-server.exe"), reverse=True)
            cands += sorted(base.rglob("llama-server"), reverse=True)
    uniq: list[Path] = []
    for c in cands:
        c = c.resolve()
        if c.is_file() and c not in uniq:
            uniq.append(c)
    best, best_build = None, -1
    for c in uniq:
        b = _server_build(c)
        if b > best_build:
            best, best_build = c, b
    return best


def llama_server_status() -> dict:
    """Dependency status for the frontend hint button (when llama.cpp is missing)."""
    status = {
        "available": False,
        "needs_install": True,
        "exe": None,
        "build": 0,
        "release_url": LLAMA_RELEASES_URL,
        "install_dir": str(LLAMA_INSTALL_DIR),
        "env_var": "LLAMA_SERVER_EXE",
        "message": "未检测到 llama-server（llama.cpp）",
        "install": llama_install_state(),
    }
    try:
        exe = find_llama_server()
    except Exception:
        exe = None
    if exe is not None:
        status.update({
            "available": True,
            "needs_install": False,
            "exe": str(exe),
            "build": _server_build(exe),
            "message": f"llama-server 可用（build {_server_build(exe)}）",
        })
    return status


# ---------------------------------------------------------------------------
# One-click llama.cpp installer (Windows prebuilt binaries from GitHub releases)
# ---------------------------------------------------------------------------

_LLAMA_UA = "Mozilla/5.0 (compatible; zzm-prompt-reverse-optimize/1.0)"
_LLAMA_INSTALL_LOCK = threading.RLock()
_LLAMA_INSTALL_ACTIVE = ("resolving", "downloading", "extracting", "verifying")
_LLAMA_INSTALL_STATE = {
    "state": "idle",
    "message": "",
    "error": "",
    "tag": "",
    "variant": "",
    "asset": "",
    "downloaded": 0,
    "total": 0,
    "exe": None,
    "build": 0,
    "started": 0.0,
    "finished": 0.0,
}


def _set_install_state(**kw):
    with _LLAMA_INSTALL_LOCK:
        _LLAMA_INSTALL_STATE.update(kw)


def llama_install_state() -> dict:
    with _LLAMA_INSTALL_LOCK:
        return dict(_LLAMA_INSTALL_STATE)


def _http_get_text(url: str, timeout: float = 30.0) -> tuple[str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": _LLAMA_UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        return data.decode("utf-8", "replace"), r.geturl()


def _extract_llama_tags(txt: str, limit: int = 8) -> list[str]:
    tags: list[str] = []
    for m in re.findall(r"/releases/tag/(b\d+)", txt or ""):
        if m not in tags:
            tags.append(m)
        if len(tags) >= limit:
            break
    return tags


def _tags_from_releases_page(limit: int = 8) -> list[str]:
    txt, _ = _http_get_text(LLAMA_RELEASES_URL, timeout=25)
    return _extract_llama_tags(txt, limit)


def _tags_from_atom(limit: int = 8) -> list[str]:
    txt, _ = _http_get_text(LLAMA_RELEASES_ATOM_URL, timeout=25)
    return _extract_llama_tags(txt, limit)


def _tags_from_api(limit: int = 8) -> list[str]:
    req = urllib.request.Request(
        "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=15",
        headers={"User-Agent": _LLAMA_UA, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=25) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    tags = []
    for item in data if isinstance(data, list) else []:
        t = str(item.get("tag_name") or "")
        if re.fullmatch(r"b\d+", t) and t not in tags:
            tags.append(t)
        if len(tags) >= limit:
            break
    return tags


def _tags_from_latest(limit: int = 8) -> list[str]:
    _, final_url = _http_get_text(LLAMA_RELEASES_URL + "/latest", timeout=25)
    latest = final_url.rstrip("/").split("/")[-1]
    tags = _extract_llama_tags("/releases/tag/" + latest, limit)
    if not tags:
        # semver release page carries nightly-tag.txt pointing at the newest b#### build
        txt, _ = _http_get_text(
            f"https://github.com/ggml-org/llama.cpp/releases/download/{latest}/nightly-tag.txt", timeout=20)
        tags = _extract_llama_tags("/releases/tag/" + txt.strip().strip("/").split("/")[-1], limit)
    return tags


def _latest_llama_tags(limit: int = 8) -> list[str]:
    """Return newest llama.cpp build tags (b####) with resilient multi-source lookup.

    GitHub access from some networks is flaky, so race the releases HTML / Atom / API / latest-redirect
    sources, then fall back to the last verified bundled build tag if every endpoint is unreachable.
    """
    sources = (_tags_from_releases_page, _tags_from_atom, _tags_from_api, _tags_from_latest)
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=len(sources), thread_name_prefix="zzm-llama-tags")
    pending = {ex.submit(fn, min(limit, 8)) for fn in sources}
    deadline = time.time() + 30.0
    try:
        while pending:
            remain = deadline - time.time()
            if remain <= 0:
                break
            done, pending = concurrent.futures.wait(
                pending, timeout=remain, return_when=concurrent.futures.FIRST_COMPLETED)
            for fut in done:
                try:
                    tags = fut.result()
                except Exception:
                    continue
                if tags:
                    return tags[:limit]
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return [DEFAULT_LLAMA_TAG]


def _llama_mirrors() -> list[str]:
    """GitHub release 下载镜像前缀（仅作直连失败时的备用，下载后会校验官方 SHA256）。"""
    if os.environ.get("LLAMA_DISABLE_MIRROR", "").strip().lower() in ("1", "true", "yes", "on"):
        return []
    raw = os.environ.get("LLAMA_DOWNLOAD_MIRRORS", "").strip()
    if raw:
        items = [p.strip().rstrip("/") + "/" for p in raw.split(",") if p.strip()]
    else:
        items = ["https://gh-proxy.com/", "https://ghproxy.net/"]
    return items


def _mirror_url(url: str, prefix: str) -> str:
    return prefix + url


def _parse_release_api(data) -> list[dict]:
    out = []
    for item in (data.get("assets") if isinstance(data, dict) else []) or []:
        name = str(item.get("name") or "")
        url = str(item.get("browser_download_url") or "")
        if not name.lower().endswith(".zip") or not url:
            continue
        out.append({
            "name": name,
            "url": url,
            "size": int(item.get("size") or 0),
            "digest": str(item.get("digest") or ""),
        })
    return out


def _llama_release_assets(tag: str) -> list[dict]:
    """Return release assets; prefer GitHub API JSON (includes size + SHA256 digest), fallback HTML fragment."""
    errors: list[str] = []
    api_url = f"https://api.github.com/repos/ggml-org/llama.cpp/releases/tags/{tag}"
    api_sources: list[tuple[str, int]] = [(api_url, 10)]
    for prefix in _llama_mirrors()[:2]:
        api_sources.append((_mirror_url(api_url, prefix), 20))
    for url, timeout in api_sources:
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": _LLAMA_UA, "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            assets = _parse_release_api(data)
            if assets:
                return assets
        except Exception as e:
            errors.append(f"{urllib.parse.urlsplit(url).netloc}: {e}")
    try:
        frag, _ = _http_get_text(
            f"https://github.com/ggml-org/llama.cpp/releases/expanded_assets/{tag}", timeout=25)
        out, seen = [], set()
        for href in re.findall(r'href="([^"]+)"', frag):
            href = html_lib.unescape(href)
            if "/releases/download/" not in href or not href.lower().endswith(".zip"):
                continue
            name = href.rstrip("/").split("/")[-1]
            if name in seen:
                continue
            seen.add(name)
            if href.startswith("/"):
                href = "https://github.com" + href
            out.append({"name": name, "url": href, "size": 0, "digest": ""})
        if out:
            return out
    except Exception as e:
        errors.append(f"expanded_assets: {e}")
    raise RuntimeError(f"无法获取 llama.cpp {tag} 的发布资产列表：" + "；".join(errors[-2:]))


def _find_nvidia_smi() -> Path | None:
    cands = [shutil.which("nvidia-smi"), shutil.which("nvidia-smi.exe")]
    if os.name == "nt":
        windir = os.environ.get("SystemRoot", r"C:\Windows")
        cands += [
            os.path.join(windir, "System32", "nvidia-smi.exe"),
            r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
        ]
    for c in cands:
        if c and Path(c).is_file():
            return Path(c)
    return None


def detect_gpu_cuda() -> tuple[tuple[int, int] | None, str]:
    """Return ((cuda_major, cuda_minor), gpu_name) from nvidia-smi; (None, '') if no NVIDIA GPU."""
    smi = _find_nvidia_smi()
    if smi is None:
        return None, ""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    gpu = ""
    try:
        r = subprocess.run([str(smi), "--query-gpu=name", "--format=csv,noheader"],
                           capture_output=True, text=True, timeout=15, creationflags=flags)
        lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
        if lines:
            gpu = lines[0]
    except Exception:
        pass
    try:
        r = subprocess.run([str(smi)], capture_output=True, text=True, timeout=15, creationflags=flags)
        txt = (r.stdout or "") + "\n" + (r.stderr or "")
        m = re.search(r"CUDA(?:\s+UMD)?\s+Version\s*:\s*(\d+)\.(\d+)", txt, re.I)
        if m:
            return (int(m.group(1)), int(m.group(2))), gpu
    except Exception:
        pass
    return None, gpu


def _select_llama_assets(assets, cuda_version=None, force_variant: str | None = None) -> dict | None:
    """Pick the best Windows x64 prebuilt zip(s) for the machine's GPU/CUDA driver."""
    norm = []
    for a in assets or []:
        if isinstance(a, str):
            name = a.rstrip("/").split("/")[-1]
            url = a if a.startswith("http") else ("https://github.com" + a if a.startswith("/") else "")
            norm.append({"name": name, "url": url})
        elif isinstance(a, dict) and a.get("name"):
            d = {"name": str(a["name"]), "url": str(a.get("url") or "")}
            if a.get("size"):
                d["size"] = int(a["size"])
            if a.get("digest"):
                d["digest"] = str(a["digest"])
            norm.append(d)

    def find(pattern: str):
        for a in norm:
            if re.match(pattern, a["name"], re.I):
                return a
        return None

    # Candidates: core llama-*.zip + matching cudart-*.zip for CUDA variants.
    cuda_opts = []
    for a in norm:
        m = re.match(r"^llama-.*-bin-win-cuda-(\d+)\.(\d+)-x64\.zip$", a["name"], re.I)
        if not m:
            continue
        ver = (int(m.group(1)), int(m.group(2)))
        ver_s = f"{ver[0]}.{ver[1]}"
        cudart = find(rf"^cudart-.*win-cuda-{re.escape(ver_s)}-x64\.zip$")
        if cudart is not None:
            cuda_opts.append((ver, a, cudart))
    cuda_opts.sort(key=lambda x: x[0], reverse=True)

    vulkan = find(r"^llama-.*-bin-win-vulkan-x64\.zip$")
    cpu = find(r"^llama-.*-bin-win-cpu-x64\.zip$")

    chosen = None
    fv = (force_variant or os.environ.get("LLAMA_SERVER_VARIANT", "")).strip().lower()
    if fv:
        if fv in ("cpu", "vulkan"):
            core_asset = vulkan if fv == "vulkan" else cpu
            chosen = (fv, None, core_asset, None)
        elif fv.startswith("cuda"):
            want = re.sub(r"^cuda[-_]?", "", fv)
            for ver, core, cudart in cuda_opts:
                ver_s = f"{ver[0]}.{ver[1]}"
                if want in ("", "auto") or want == str(ver[0]) or want == ver_s:
                    chosen = (f"cuda-{ver_s}", ver, core, cudart)
                    break
    if chosen is None:
        picked = None
        if cuda_version:
            cv = tuple(cuda_version[:2])
            for ver, core, cudart in cuda_opts:
                if ver <= cv:
                    picked = (f"cuda-{ver[0]}.{ver[1]}", ver, core, cudart)
                    break
        if picked is not None:
            chosen = picked
        elif vulkan is not None:
            chosen = ("vulkan", None, vulkan, None)
        elif cpu is not None:
            chosen = ("cpu", None, cpu, None)
        elif cuda_opts:
            ver, core, cudart = cuda_opts[0]
            chosen = (f"cuda-{ver[0]}.{ver[1]}", ver, core, cudart)
    if chosen is None:
        return None
    variant, ver, core, extra = chosen
    if core is None:
        return None
    label = f"CUDA {ver[0]}.{ver[1]}" if variant.startswith("cuda-") else variant.capitalize()
    files = [core] + ([extra] if extra is not None else [])
    return {
        "variant": variant,
        "label": label,
        "core": core,
        "cudart": extra,
        "files": files,
        "asset": core["name"],
    }


def resolve_llama_download(force_variant: str | None = None) -> dict:
    """Resolve newest llama.cpp build with usable Windows x64 assets for this machine."""
    tags = _latest_llama_tags()
    if not tags:
        raise RuntimeError("无法访问 GitHub 获取 llama.cpp 最新版本，请检查网络或代理后重试。")
    cuda_version, gpu = detect_gpu_cuda()
    last_err = ""
    for tag in tags:
        assets = None
        for attempt in range(2):
            try:
                assets = _llama_release_assets(tag)
                break
            except Exception as e:
                last_err = str(e)
                if attempt == 0:
                    time.sleep(1.0)
        if assets is None:
            continue
        pick = _select_llama_assets(assets, cuda_version, force_variant=force_variant)
        if pick:
            pick.update({
                "tag": tag,
                "cuda_version": cuda_version,
                "gpu": gpu,
                "page_url": f"https://github.com/ggml-org/llama.cpp/releases/tag/{tag}",
            })
            return pick
    raise RuntimeError(
        "在 llama.cpp 最新发布中没有找到可用的 Windows x64 预编译包（已尝试："
        + "、".join(tags) + "）。" + (f" 最后错误：{last_err}" if last_err else ""))


def _remote_size(url: str) -> int:
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": _LLAMA_UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            return int(r.headers.get("Content-Length") or 0)
    except Exception:
        return 0


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download_file(url: str, dest: Path, on_progress=None, attempts: int = 5,
                   prefer_mirror: bool = False) -> tuple[int, str]:
    """Stream-download with direct/mirror fallback + HTTP Range resume.

    Returns (file_size, final_source_url). Callback signature: on_progress(file_done, file_total).
    GitHub direct is tried first with a short timeout; if it fails, common GitHub mirrors are tried
    in order. Files are verified against the official release SHA256 after download when available.
    """
    mirrors = []
    if url.startswith("https://github.com/"):
        for prefix in _llama_mirrors():
            if prefix:
                mirrors.append(_mirror_url(url, prefix))
    cands = (mirrors + [url]) if (prefer_mirror and mirrors) else ([url] + mirrors)
    if not cands:
        cands = [url]
    total_attempts = max(attempts, len(cands) + 1)
    file_done = 0
    last_err = None
    for attempt in range(1, total_attempts + 1):
        candidate = cands[(attempt - 1) % len(cands)]
        host = urllib.parse.urlsplit(candidate).netloc.lower()
        timeout = 45.0
        if attempt == 1:
            timeout = 18.0 if ("github.com" in host or "githubusercontent.com" in host) else 40.0
        headers = {"User-Agent": _LLAMA_UA}
        if file_done > 0:
            headers["Range"] = f"bytes={file_done}-"
        try:
            req = urllib.request.Request(candidate, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                status = getattr(r, "status", 200)
                clen = int(r.headers.get("Content-Length") or 0)
                if status == 206 and file_done > 0:
                    mode = "ab"
                    file_total = file_done + clen if clen else 0
                else:
                    # 服务器不支持断点续传时从头下载
                    file_done = 0
                    mode = "wb"
                    file_total = clen
                if on_progress:
                    on_progress(file_done, file_total)
                with open(dest, mode) as f:
                    while True:
                        chunk = r.read(64 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        f.flush()
                        file_done += len(chunk)
                        if on_progress:
                            on_progress(file_done, file_total)
                return file_done, candidate
        except urllib.error.HTTPError as e:
            if e.code == 416 and file_done > 0 and dest.exists():
                return dest.stat().st_size, candidate
            last_err = e
        except Exception as e:
            last_err = e
        try:
            file_done = dest.stat().st_size if dest.exists() else 0
        except Exception:
            file_done = 0
        if attempt < total_attempts:
            time.sleep(min(4.0, 1.0 * attempt))
    raise RuntimeError(f"下载失败（直连与镜像共尝试 {total_attempts} 次）：{last_err}")


def _extract_zip_safe(zip_path: Path, dest_dir: Path):
    dest_dir = dest_dir.resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            target = (dest_dir / info.filename).resolve()
            try:
                target.relative_to(dest_dir)
            except ValueError:
                raise RuntimeError(f"压缩包包含不安全的路径：{info.filename!r}")
        z.extractall(dest_dir)


def _extract_llama_archives(core_zip: Path, cudart_zip: Path | None, staging_dir: Path) -> Path:
    """Extract core+cudart zips and return a bundle dir containing llama-server.exe and DLLs."""
    core_dir = staging_dir / "core"
    _extract_zip_safe(core_zip, core_dir)
    exes = list(core_dir.rglob("llama-server.exe" if os.name == "nt" else "llama-server"))
    if not exes:
        raise RuntimeError("下载的压缩包中未找到 llama-server.exe")
    exe = min(exes, key=lambda p: (len(p.parts), str(p)))
    bundle = staging_dir / "bundle"
    if bundle.exists():
        shutil.rmtree(bundle, ignore_errors=True)
    shutil.copytree(exe.parent, bundle, dirs_exist_ok=True)
    if cudart_zip is not None:
        cudart_dir = staging_dir / "cudart"
        _extract_zip_safe(cudart_zip, cudart_dir)
        dlls = list(cudart_dir.rglob("cublas64_*.dll")) + list(cudart_dir.rglob("cudart64_*.dll"))
        croot = dlls[0].parent if dlls else cudart_dir
        shutil.copytree(croot, bundle, dirs_exist_ok=True)
    if not (bundle / ("llama-server.exe" if os.name == "nt" else "llama-server")).is_file():
        raise RuntimeError("整理安装文件后缺少 llama-server 可执行文件")
    return bundle


def _verify_llama_exe(exe: Path) -> tuple[bool, str]:
    try:
        r = subprocess.run([str(exe), "--version"], cwd=str(exe.parent), capture_output=True, text=True,
                           timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        return False, str(e)
    txt = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
    return r.returncode == 0, txt[-1200:]


def install_llama_cpp(force_variant: str | None = None) -> dict:
    """Download + extract + verify llama.cpp into <pkg>/bin/llama. Blocking; call from a worker thread."""
    if os.name != "nt":
        raise RuntimeError("一键安装目前仅支持 Windows（从 llama.cpp 官方发布页下载 Windows 预编译包）。")
    pick = resolve_llama_download(force_variant=force_variant)
    label, tag = pick["label"], pick["tag"]
    files = pick["files"]
    _set_install_state(state="resolving",
                       message=f"已找到 llama.cpp {tag}（{label}），正在准备下载…",
                       variant=label, tag=tag, asset=pick["asset"], error="",
                       downloaded=0, total=0, exe=None, build=0)
    sizes = [int(a.get("size") or 0) or _remote_size(a["url"]) for a in files]
    total = sum(s for s in sizes if s)
    install_parent = LLAMA_INSTALL_DIR.parent
    install_parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".llama_install_", dir=str(install_parent)))
    try:
        _set_install_state(state="downloading",
                           message=f"正在下载 llama.cpp {tag}（{label}）…",
                           downloaded=0, total=total)
        completed = 0
        local_files: list[Path] = []
        prefer_mirror = False

        def on_progress(file_done: int, file_total: int, base: int = 0):
            nonlocal total
            if file_total and base + file_total > total:
                total = base + file_total
            _set_install_state(downloaded=base + file_done, total=total)

        for idx, a in enumerate(files, 1):
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", a["name"]) or f"asset_{idx}.zip"
            dst = tmp_dir / f"{idx:02d}_{safe_name}"
            base = completed

            def cb(done: int, ftotal: int, base=base):
                on_progress(done, ftotal, base)

            got, used_url = _download_file(a["url"], dst, on_progress=cb, prefer_mirror=prefer_mirror)
            host = urllib.parse.urlsplit(used_url).netloc.lower()
            prefer_mirror = ("github.com" not in host and "githubusercontent.com" not in host)
            completed += got
            digest = str(a.get("digest") or "").strip()
            if digest.lower().startswith("sha256:"):
                expected = digest.split(":", 1)[1].strip().lower()
                _set_install_state(state="verifying", message=f"正在校验 {a['name']} 的 SHA256…")
                actual = _sha256_file(dst)
                if actual != expected:
                    raise RuntimeError(
                        f"下载文件 {a['name']} 的 SHA256 校验失败，已中止安装（期望 {expected[:16]}…，"
                        f"实际 {actual[:16]}…）；请检查网络代理或关闭镜像后重试。")
            local_files.append(dst)
            if idx < len(files):
                _set_install_state(state="downloading", message=f"正在下载 llama.cpp {tag}（{label}）…")
        core_zip = local_files[0]
        cudart_zip = local_files[1] if len(local_files) > 1 else None
        _set_install_state(state="extracting", message="正在解压并整理 llama.cpp 文件…")
        bundle = _extract_llama_archives(core_zip, cudart_zip, tmp_dir)
        _set_install_state(state="verifying", message="正在校验 llama-server.exe…")
        exe_tmp = bundle / "llama-server.exe"
        ok, detail = _verify_llama_exe(exe_tmp)
        if not ok:
            raise RuntimeError("llama-server.exe 校验失败（可能缺少运行库或显卡驱动不兼容）：\n" + detail)
        if LLAMA_INSTALL_DIR.exists():
            shutil.rmtree(LLAMA_INSTALL_DIR)
        shutil.move(str(bundle), str(LLAMA_INSTALL_DIR))
        find_llama_server.cache_clear()
        exe = LLAMA_INSTALL_DIR / "llama-server.exe"
        build = _server_build(exe)
        return {"exe": str(exe), "build": build, "tag": tag, "variant": label, "page_url": pick["page_url"]}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _llama_install_worker(force_variant: str | None = None):
    try:
        res = install_llama_cpp(force_variant=force_variant)
        _set_install_state(state="done",
                           message=f"llama.cpp 安装完成（build {res['build']}，{res['variant']}）",
                           exe=res["exe"], build=res["build"], error="", finished=time.time())
    except Exception as e:
        _set_install_state(state="error", message="llama.cpp 自动安装失败", error=str(e), finished=time.time())


def start_llama_install(force_variant: str | None = None) -> dict:
    """Start one-click install in background; idempotent while already running."""
    with _LLAMA_INSTALL_LOCK:
        if _LLAMA_INSTALL_STATE.get("state") in _LLAMA_INSTALL_ACTIVE:
            return dict(_LLAMA_INSTALL_STATE)
        _LLAMA_INSTALL_STATE.update({
            "state": "resolving",
            "message": "正在获取 llama.cpp 最新版本…",
            "error": "",
            "tag": "",
            "variant": "",
            "asset": "",
            "downloaded": 0,
            "total": 0,
            "exe": None,
            "build": 0,
            "started": time.time(),
            "finished": 0.0,
        })
    t = threading.Thread(target=_llama_install_worker, args=(force_variant,), daemon=True,
                         name="zzm-llama-install")
    t.start()
    return llama_install_state()


def _runtime_env(exe: Path) -> dict:
    env = dict(os.environ)
    # ComfyUI plugins sometimes export backend overrides that break the bundled llama-server
    for k in ("GGML_BACKEND_PATH", "GGML_BACKEND_PATH_OVERRIDE"):
        env.pop(k, None)
    libdir = exe.parent
    env["PATH"] = str(libdir) + os.pathsep + env.get("PATH", "")
    return env


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---------------------------------------------------------------------------
# ComfyUI VRAM helpers
# ---------------------------------------------------------------------------

def free_comfy_vram():
    try:
        import comfy.model_management as mm  # type: ignore
        mm.unload_all_models()
        try:
            mm.soft_empty_cache()
        except Exception:
            pass
    except Exception:
        pass
    gc.collect()


# ---------------------------------------------------------------------------
# image helpers
# ---------------------------------------------------------------------------

def tensor_to_png_b64(image, max_edge: int = 1536) -> str:
    """image: torch tensor [B,H,W,C] float 0..1 (ComfyUI IMAGE). Returns base64 PNG."""
    import numpy as np
    from PIL import Image
    arr = image[0].detach().cpu().numpy() if hasattr(image, "detach") else np.asarray(image)[0]
    arr = np.clip(arr * 255.0, 0, 255).astype(np.uint8)
    if arr.ndim == 2:
        arr = np.stack([arr] * 3, axis=-1)
    arr = arr[..., :3]
    im = Image.fromarray(arr, "RGB")
    w, h = im.size
    scale = max_edge / max(w, h)
    if scale < 1.0:
        im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


# ---------------------------------------------------------------------------
# llama.cpp backend (llama-server subprocess, OpenAI compatible endpoint)
# ---------------------------------------------------------------------------

class LlamaServer:
    def __init__(self, model: Path, mmproj: Path | None, ctx: int = 16384, timeout: float = 600.0,
                 exe: Path | None = None, extra_args: list[str] | None = None,
                 fit_target: int = FIT_TARGET_DEFAULT):
        self.model = model
        self.mmproj = mmproj
        self.ctx = ctx
        self.timeout = timeout
        self.exe = exe or find_llama_server()
        if self.exe is None:
            raise FileNotFoundError(
                "找不到 llama-server（llama.cpp）。\n"
                f"请到 llama.cpp 官方发布页下载预编译包：{LLAMA_RELEASES_URL}\n"
                f"解压后把 llama-server.exe 及同目录的 DLL 放到：{PKG_DIR / 'bin' / 'llama'}，"
                "或设置环境变量 LLAMA_SERVER_EXE 指向 llama-server.exe，然后重启 ComfyUI。")
        self.build = _server_build(self.exe)
        self.arch = model_arch(model)
        self.fit_target = int(fit_target)
        self.port = _free_port()
        self.proc = None
        self.log = None
        self.extra_args = extra_args or []

    def start(self):
        self.log = tempfile.TemporaryFile(mode="w+b")
        args = [
            str(self.exe), "--model", str(self.model), "--alias", "local-vlm",
            "--api-key", "comfyui-local", "--host", "127.0.0.1", "--port", str(self.port),
            "--ctx-size", str(self.ctx), "--parallel", "1", "--n-gpu-layers", "auto",
            "--flash-attn", "auto", "--cache-type-k", "q8_0", "--cache-type-v", "q8_0",
            "--jinja", "--no-webui",
        ]
        if self.mmproj is not None:
            args += ["--mmproj", str(self.mmproj), "--image-min-tokens", "1024", "--image-max-tokens", "1024"]
        args += ["--fit", "on", "--fit-target", str(self.fit_target)]
        args += self.extra_args
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(args, cwd=str(self.exe.parent), env=_runtime_env(self.exe),
                                     stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT,
                                     creationflags=flags)
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("llama-server 启动失败：\n" + self._log_tail())
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.4)
        raise TimeoutError("llama-server 未在限定时间内就绪：\n" + self._log_tail())

    def _log_tail(self, n=3000):
        try:
            self.log.flush(); self.log.seek(0)
            return self.log.read().decode("utf-8", "replace")[-n:]
        except Exception:
            return ""

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=10)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None
        try:
            if self.log is not None:
                self.log.close()
        except Exception:
            pass
        self.log = None

    def chat(self, messages, schema: dict | None = None, temperature=0.2, top_p=0.9, top_k=20,
             seed=0, max_tokens=1600, presence_penalty=1.5):
        body = {
            "model": "local-vlm", "messages": messages,
            "temperature": float(temperature), "top_p": float(top_p), "top_k": int(top_k),
            "min_p": 0.0, "presence_penalty": float(presence_penalty), "repeat_penalty": 1.0,
            "seed": int(seed) & 0xFFFFFFFF, "max_tokens": int(max_tokens),
            # Qwen3.8 / Qwen4 are thinking models: switch thinking off explicitly, otherwise the
            # whole budget is spent on reasoning and content comes back empty.
            "chat_template_kwargs": {"enable_thinking": False, "preserve_thinking": False},
        }
        # Qwen4 (qwen4exp) template only accepts xhigh / high / low / off (not "none")
        if self.arch == "qwen4exp":
            body["reasoning_effort"] = "off"
        if schema is not None:
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": "observe", "strict": True, "schema": schema}}
        last_err = None
        for _ in range(4):
            try:
                return self._post(body)
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "ignore")[:400]
                last_err = f"llama-server HTTP {e.code}: {detail}"
                if e.code not in (400, 422):
                    raise RuntimeError(last_err)
                # newer templates are picky about optional fields: drop them one by one and retry
                for key in ("reasoning_effort", "chat_template_kwargs", "response_format"):
                    if key in body:
                        body.pop(key)
                        break
                else:
                    raise RuntimeError(last_err)
        raise RuntimeError(last_err or "llama-server HTTP error")

    def _post(self, body):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer comfyui-local"},
        )
        with urllib.request.urlopen(req, timeout=900) as r:
            data = json.loads(r.read().decode("utf-8"))
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        content = (msg.get("content") or "").strip()
        reasoning = (msg.get("reasoning_content") or "").strip()
        if not content and reasoning:
            content = reasoning
        return {"content": content, "usage": data.get("usage") or {},
                "finish_reason": choice.get("finish_reason")}