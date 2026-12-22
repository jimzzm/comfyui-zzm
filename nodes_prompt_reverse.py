"""ComfyUI node: 提示词反推与优化 (Prompt Reverse & Optimize) — v2, single-call prose, llama.cpp only."""
from __future__ import annotations

import atexit
import hashlib
import threading
import time
from collections import OrderedDict
from pathlib import Path

from . import prompt_reverse_postprocess as pp
from . import prompt_reverse_prompts as P
from . import prompt_reverse_skills as skills_mod
from .prompt_reverse_backends import (AUTO_MODEL, BIG_MODEL_MB, FIT_TARGET_BIG_MODEL, FIT_TARGET_DEFAULT, NO_MODEL_LABEL,
                       LlamaServer, find_llama_server, free_comfy_vram, list_gguf_models, models_llm_dir,
                       resolve_mmproj_detail, resolve_model, resolve_model_choice, tensor_to_png_b64)

CATEGORY = "⚡ zzm工具箱"

UNLOAD_RESIDENT = "模型常驻"
UNLOAD_BOTH = "运行前后卸载"
UNLOAD_AFTER = "运行后卸载"
UNLOAD_OPTIONS = [UNLOAD_RESIDENT, UNLOAD_BOTH, UNLOAD_AFTER]

# 模型常驻：llama-server 子进程在两次运行之间保持存活，下次同一模型/上下文直接复用
_RESIDENT = {"key": None, "srv": None, "info": None}

# 节点内结果备忘：ComfyUI 默认的 RAMPressureCache 在内存/显存吃紧时会把上一次的缓存结果
# （包括本节点输出的提示词）整个驱逐掉，即使输入完全相同、种子固定，下一轮也会重新执行本节点。
# 这里只保存最近几组很小的文本结果（不落盘，重启 ComfyUI 清空），作为 ComfyUI 缓存的兜底。
_RESULT_MEMO = OrderedDict()
_RESULT_MEMO_MAX = 4
_MEMO_LOCK = threading.Lock()


def _memo_put(key: str, value):
    with _MEMO_LOCK:
        _RESULT_MEMO[key] = value
        _RESULT_MEMO.move_to_end(key)
        while len(_RESULT_MEMO) > _RESULT_MEMO_MAX:
            _RESULT_MEMO.popitem(last=False)


def _memo_get(key: str):
    with _MEMO_LOCK:
        value = _RESULT_MEMO.get(key)
        if value is not None:
            _RESULT_MEMO.move_to_end(key)
        return value


def _signature_payload(mode, skill, model, temperature, top_p, top_k, seed, max_tokens,
                       ctx_size, retries, prefix, suffix, unload_policy, precise,
                       原始提示词, 补充说明) -> str:
    sk = skills_mod.get_skill(skill)
    body = (sk or {}).get("body", "") or ""
    return "\x1f".join(str(x) for x in (
        mode, skill, hashlib.sha256(body.encode("utf-8")).hexdigest(), model,
        temperature, top_p, top_k, seed, max_tokens, ctx_size, retries,
        prefix, suffix, unload_policy, bool(precise), 原始提示词, 补充说明,
    ))


def _image_digest(image) -> str:
    if image is None:
        return "none"
    try:
        t = image.detach()
        if hasattr(t, "is_cuda") and t.is_cuda:
            t = t.cpu()
        t = t.contiguous()
        h = hashlib.sha256()
        h.update(str(tuple(t.shape)).encode("ascii"))
        h.update(str(t.dtype).encode("ascii"))
        try:
            buf = t.numpy().tobytes()
        except Exception:
            buf = t.float().numpy().tobytes()
        h.update(buf)
        return h.hexdigest()
    except Exception:
        try:
            return hashlib.sha256(repr(image).encode("utf-8")).hexdigest()
        except Exception:
            return "unhashable"


def _stop_resident():
    srv = _RESIDENT.get("srv")
    _RESIDENT.update(key=None, srv=None, info=None)
    if srv is not None:
        try:
            srv.stop()
        except Exception:
            pass


atexit.register(_stop_resident)


def _skill_block(skill) -> str:
    if not skill or not skill.get("body"):
        return ""
    return f"\n\n# 额外技能指令（{skill.get('name') or skill.get('id')}）\n{skill['body'].strip()}"


def _skill_mode_ok(skill, mode_key: str) -> bool:
    if not skill:
        return True
    modes = skill.get("modes") or []
    return (not modes) or (mode_key in modes)


def _system_with_skill(base_prompt: str, skill, mode_key: str) -> str:
    """官方 skill 可带 replace_system: true，直接作为完整系统提示词；其余追加在默认系统提示词后。"""
    if not skill or not _skill_mode_ok(skill, mode_key):
        return base_prompt
    if skill.get("replace_system") and skill.get("body"):
        return skill["body"].strip()
    return base_prompt + _skill_block(skill)


class PromptReverseOptimize:
    @classmethod
    def INPUT_TYPES(cls):
        models = list_gguf_models()
        if models:
            model_options = [AUTO_MODEL] + models
            default_model = AUTO_MODEL
        else:
            # 空状态：下拉显示可读提示；同时保留“自动选择”，避免旧工作流保存的值触发前端校验报错
            model_options = [NO_MODEL_LABEL, AUTO_MODEL]
            default_model = NO_MODEL_LABEL
        skill_labels = skills_mod.skill_options()
        return {
            "required": {
                "mode": (["反推", "优化"], {"display_name": "模式", "default": "反推",
                    "tooltip": "反推：参考图 → 英文提示词；优化：原始提示词（可带图）→ 英文提示词"}),
                "skill": (skill_labels, {"display_name": "技能", "default": skills_mod.NONE_LABEL,
                    "tooltip": "本次运行套用的技能；技能正文追加到系统提示词，自带 suffix 追加到结果末尾。想新增技能就放到 ComfyUI/user/default/skills/<技能目录>/SKILL.md"}),
                "model": (model_options, {"display_name": "模型", "default": default_model,
                    "tooltip": "本地 GGUF 主模型；“自动选择”会优先用本机可用的 27B，否则用第一个可用模型；视觉模型（mmproj）按模型元数据自动匹配"}),
                "temperature": ("FLOAT", {"display_name": "温度", "default": 0.3, "min": 0.0, "max": 1.5, "step": 0.05}),
                "top_p": ("FLOAT", {"display_name": "top_p", "default": 0.9, "min": 0.0, "max": 1.0, "step": 0.05}),
                "top_k": ("INT", {"display_name": "top_k", "default": 20, "min": 0, "max": 100, "step": 1}),
                "seed": ("INT", {"display_name": "种子", "default": 0, "min": 0, "max": 0xFFFFFFFF,
                    "control_after_generate": "fixed",
                    "tooltip": "生成后控制=fixed（固定）时，相同输入在本进程内再次运行会直接复用上次结果（ComfyUI 内存不足清掉缓存也能命中）；改任何输入、改种子或重启 ComfyUI 才会重新反推"}),
                "max_tokens": ("INT", {"display_name": "最大生成长度", "default": 900, "min": 128, "max": 4096, "step": 64,
                    "tooltip": "max_tokens：生成 token 上限"}),
                "ctx_size": ("INT", {"display_name": "上下文长度", "default": 16384, "min": 4096, "max": 65536, "step": 1024}),
                "retries": ("INT", {"display_name": "重试次数", "default": 1, "min": 0, "max": 3, "step": 1,
                    "tooltip": "段落不合格（太短 / 混中文 / 不成段）时整轮重写次数"}),
                "prefix": ("STRING", {"display_name": "前缀", "default": "", "multiline": False,
                    "tooltip": "常驻开头词（LoRA 触发词、风格词）"}),
                "suffix": ("STRING", {"display_name": "后缀", "default": "", "multiline": False}),
                "unload_policy": (UNLOAD_OPTIONS, {"display_name": "卸载策略", "default": UNLOAD_BOTH,
                    "tooltip": "运行前后卸载：运行前腾显存、结束后卸载（默认）；运行后卸载：只用完卸载；模型常驻：模型留在显存里下次直接用"}),
                "precise": ("BOOLEAN", {"display_name": "精细模式", "default": False,
                    "tooltip": "两段式：先写 10 行通用观察笔记再成文，约多花 15 秒，细节更稳"}),
            },
            "optional": {
                "image": ("IMAGE", {"display_name": "图像"}),
                # 多行文本框在画布上显示的是 key 本身（display_name 不生效），所以这两个用中文 key
                "原始提示词": ("STRING", {"default": "", "multiline": True, "dynamicPrompts": False,
                    "tooltip": "仅“优化”模式使用：要优化的原始提示词；反推模式留空即可"}),
                "补充说明": ("STRING", {"default": "", "multiline": True, "dynamicPrompts": False,
                    "tooltip": "可选，反推 / 优化都生效：一句话补充或纠正，优先于模型观察，如：拉链只拉开到胸口"}),
            },
        }

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("提示词", "运行报告")
    FUNCTION = "run"
    CATEGORY = CATEGORY

    @classmethod
    def IS_CHANGED(cls, mode="反推", skill=skills_mod.NONE_LABEL, model="", temperature=0.3, top_p=0.9,
                   top_k=20, seed=0, max_tokens=900, ctx_size=16384, retries=1, prefix="", suffix="",
                   unload_policy=UNLOAD_BOTH, precise=False, 原始提示词="", 补充说明="", **kwargs):
        """固定签名（绝不返回 NaN）：相同输入 + 固定种子时 ComfyUI 直接复用上次结果，不重新反推。

        随机种子由前端生成后控制改成新的 seed 值，seed 改变 → 签名改变 → 正常重新执行；
        修改任何参数 / 技能正文 / 图片输入也会让缓存失效。
        """
        payload = _signature_payload(
            mode, skill, model, temperature, top_p, top_k, seed, max_tokens,
            ctx_size, retries, prefix, suffix, unload_policy, precise, 原始提示词, 补充说明,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    # -- backend plumbing ----------------------------------------------------
    def _make_caller(self, model, use_vision, ctx_size, unload_policy):
        chosen, model_path = resolve_model_choice(model, use_vision)
        mm_name, mm_path = None, None
        if use_vision:
            mm_name, candidates, reason = resolve_mmproj_detail(chosen)
            if mm_name is None:
                cand_text = "、".join(candidates) if candidates else "（无）"
                raise FileNotFoundError(
                    f"模型 {chosen!r} 没有匹配到配套的视觉模型（mmproj）：{reason}\n"
                    f"候选视觉模型：{cand_text}\n"
                    f"请把与主模型配套的 *mmproj*.gguf 放到 {models_llm_dir()} 下（与主模型同目录、文件名相近最容易被识别），"
                    "或者改选其他模型。")
            mm_path = resolve_model(mm_name, mmproj=True)
            if mm_path is None:
                raise FileNotFoundError(f"找不到视觉模型 {mm_name!r}（在 {models_llm_dir()} 下）")
        resident = unload_policy == UNLOAD_RESIDENT
        try:
            size_mb = model_path.stat().st_size / (1024 * 1024)
        except OSError:
            size_mb = 0
        # 大模型（>18GB，如 Qwen4 31G）多留显存余量，把总占用压在 18GB 以内
        fit_target = FIT_TARGET_BIG_MODEL if size_mb > BIG_MODEL_MB else FIT_TARGET_DEFAULT
        exe = find_llama_server()
        key = (str(model_path), str(mm_path) if mm_path else "", int(ctx_size), fit_target, str(exe))

        if resident:
            cur = _RESIDENT.get("srv")
            if cur is not None and _RESIDENT.get("key") == key and cur.proc is not None and cur.proc.poll() is None:
                info = dict(_RESIDENT.get("info") or {})
                srv = cur

                def call(messages, **kw):
                    return srv.chat(messages, schema=None, **kw)

                call.load_s = 0.0
                call.reused = True
                return call, (lambda: None), info
            _stop_resident()
            free_comfy_vram()  # 常驻模型首次加载也要先给显存腾位置
        else:
            _stop_resident()  # 之前常驻的模型现在改用卸载策略了
            if unload_policy == UNLOAD_BOTH:
                free_comfy_vram()

        srv = LlamaServer(model_path, mm_path, ctx=int(ctx_size), fit_target=fit_target, exe=exe)
        t0 = time.time()
        srv.start()
        load_s = time.time() - t0
        info = {
            "model": chosen,
            "requested_model": model,
            "mmproj": mm_name or "无（纯文本）",
            "exe": str(srv.exe),
            "build": srv.build,
            "arch": srv.arch,
        }
        if resident:
            _RESIDENT.update(key=key, srv=srv, info=info)
        unload_after = unload_policy in (UNLOAD_BOTH, UNLOAD_AFTER)
        closed = {"v": False}

        def close():
            if closed["v"]:
                return
            closed["v"] = True
            if resident:
                return  # 模型常驻：进程留在显存里，下次复用
            try:
                srv.stop()
            finally:
                if unload_after:
                    free_comfy_vram()

        def call(messages, **kw):
            return srv.chat(messages, schema=None, **kw)

        call.load_s = load_s
        call.reused = False
        return call, close, info

    @staticmethod
    def _img_part(b64: str):
        return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}}

    # -- main ----------------------------------------------------------------
    def run(self, mode="反推", skill=skills_mod.NONE_LABEL, model="", temperature=0.3, top_p=0.9, top_k=20, seed=0,
            max_tokens=900, ctx_size=16384, retries=1, prefix="", suffix="", unload_policy=UNLOAD_BOTH, precise=False,
            image=None, 原始提示词="", 补充说明=""):
        prompt, hint = 原始提示词, 补充说明
        t0 = time.time()
        memo_key = hashlib.sha256((
            _signature_payload(mode, skill, model, temperature, top_p, top_k, seed, max_tokens,
                               ctx_size, retries, prefix, suffix, unload_policy, precise,
                               原始提示词, 补充说明)
            + "\x1f" + _image_digest(image)
        ).encode("utf-8")).hexdigest()
        hit = _memo_get(memo_key)
        if hit is not None:
            return hit
        report: list[str] = []
        sk = skills_mod.get_skill(skill)
        if skill not in ("none", skills_mod.NONE_LABEL, "", None) and sk is None:
            report.append(f"[warn] 找不到技能 {skill!r}，按“不使用”处理")
        eff_suffix = " ".join(x for x in ((sk or {}).get("suffix", ""), (suffix or "").strip()) if x)
        hint_txt = ("\n\n用户补充（必须遵守，优先于你的观察）：" + hint.strip()) if (hint or "").strip() else ""
        sampling = dict(temperature=temperature, top_p=top_p, top_k=top_k, seed=seed, max_tokens=max_tokens)
        use_vision = (mode == "反推") or (image is not None)

        call, close, info = self._make_caller(model, use_vision, ctx_size, unload_policy)
        shown_model = info["model"]
        if model in (AUTO_MODEL, NO_MODEL_LABEL, "", None) and shown_model != model:
            shown_model += "（自动选择）"
        report.append(f"模式={mode} 模型={shown_model} 视觉模型={info['mmproj']} "
                      f"技能={((sk or {}).get('name') or skills_mod.NONE_LABEL)} 精细模式={bool(precise)} "
                      f"温度={temperature} top_p={top_p} top_k={top_k} 种子={seed} 最大生成长度={max_tokens} 卸载策略={unload_policy}")
        report.append(f"引擎=llama.cpp build={info['build']} ({Path(info['exe']).name})")
        try:
            if getattr(call, "reused", False):
                report.append("模型加载: 0.0s（模型常驻，直接复用）")
            elif getattr(call, "load_s", None) is not None:
                report.append(f"模型加载: {call.load_s:.1f}s")

            def _end_note():
                if unload_policy == UNLOAD_RESIDENT:
                    report.append("运行结束：模型保持常驻（下次同模型直接复用；切换模型/卸载策略时自动替换或关闭）")
                else:
                    report.append("运行结束：已卸载模型并释放显存")

            # ================= optimize =================
            if mode == "优化":
                src = (prompt or "").strip()
                if not src:
                    raise ValueError("优化模式需要在“原始提示词”输入框里填要优化的提示词")
                system = _system_with_skill(P.OPTIMIZE_SYSTEM, sk, "optimize")
                user_text = P.OPTIMIZE_USER.format(prompt=src) + hint_txt
                content = user_text if image is None else [{"type": "text", "text": user_text}, self._img_part(tensor_to_png_b64(image))]
                ts = time.time()
                resp = call([{"role": "system", "content": system}, {"role": "user", "content": content}], **sampling)
                out = pp.clean_output(resp.get("content", ""))
                report.append(f"optimize: {time.time() - ts:.1f}s usage={resp.get('usage')}")
                out = pp.apply_prefix_suffix(out, prefix, eff_suffix)
                words = pp.word_count(out)
                ok = words >= 80
                report.append(f"words={words} total={time.time() - t0:.1f}s")
                _end_note()
                result = (out, "\n".join(report))
                _memo_put(memo_key, result)
                return result

            # ================= reverse =================
            if image is None:
                raise ValueError("反推模式需要接入“图像”")
            img_b64 = tensor_to_png_b64(image)
            sk_active = _skill_mode_ok(sk, "reverse")
            replace_sys = bool(sk and sk_active and sk.get("replace_system") and sk.get("body"))
            notes = ""
            precise_on = bool(precise)
            if precise_on and replace_sys:
                precise_on = False
                report.append("技能自带完整系统提示词，已跳过两段式精细模式（按单次调用执行）")
            if precise_on:
                tn = time.time()
                nresp = call([
                    {"role": "system", "content": P.NOTES_SYSTEM},
                    {"role": "user", "content": [{"type": "text", "text": P.NOTES_USER + hint_txt}, self._img_part(img_b64)]},
                ], **dict(sampling, max_tokens=min(int(max_tokens), 320)))
                notes = (nresp.get("content") or "").strip()
                report.append(f"notes: {time.time() - tn:.1f}s usage={nresp.get('usage')}")
                if notes:
                    report.append("notes preview: " + notes.replace("\n", " / ")[:300])
                    system = _system_with_skill(P.WRITE_SYSTEM, sk, "reverse")
                    user = P.WRITE_USER.format(notes=notes) + hint_txt
                    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
                else:
                    report.append("[warn] 观察笔记为空，回退到单次调用")
                    precise_on = False
            if not precise_on:
                system = _system_with_skill(P.REVERSE_SYSTEM, sk, "reverse")
                messages = [
                    {"role": "system", "content": system},
                    {"role": "user", "content": [{"type": "text", "text": P.REVERSE_USER + hint_txt}, self._img_part(img_b64)]},
                ]

            raw_text, out, ok, issues, attempts = "", "", False, [], 0
            for attempt in range(int(retries) + 1):
                attempts = attempt + 1
                ts = time.time()
                resp = call(messages, **sampling)
                raw_text = resp.get("content", "")
                out = pp.clean_output(raw_text)
                ok, issues = pp.check_prompt(out)
                report.append(f"reverse#{attempts}: {time.time() - ts:.1f}s usage={resp.get('usage')} finish={resp.get('finish_reason')}")
                if ok:
                    break
                report.append("  check failed: " + "; ".join(issues))
                if attempt < int(retries):
                    messages.append({"role": "assistant", "content": raw_text})
                    messages.append({"role": "user", "content": P.RETRY_USER.format(issues="；".join(issues))})

            warns = pp.soft_warnings(out)
            final = pp.apply_prefix_suffix(out, prefix, eff_suffix)
            words = pp.word_count(final)
            report.append(f"check: {'PASS' if ok else 'FAIL'} attempts={attempts} issues={issues}")
            for w in warns:
                report.append("[warn] " + w)
            report.append(f"words={words} total={time.time() - t0:.1f}s")
            _end_note()
            result = (final, "\n".join(report))
            _memo_put(memo_key, result)
            return result
        finally:
            try:
                close()
            except Exception as e:
                report.append(f"[warn] 关闭后端失败: {e}")