"""LoRA Loader 🆎."""

from __future__ import annotations

from ._execution_helpers import ignore_extra_inputs
from ._lora_helpers import (
    MISSING_MODES,
    apply_lora_stack,
    collect_tela_stack,
    collect_trigger_words,
    missing_lora_rows,
    parse_lora_stack,
    register_lora_routes,
    resolve_lora_path,
    stack_fingerprint,
    strict_missing_message,
    unreadable_lora_message,
    unreadable_lora_rows,
)


class ZZMLoraLoader:
    CATEGORY = "⚡ zzm工具箱"
    DESCRIPTION = (
        "用一个紧凑的节点管一整栈 LoRA。每行有开关、可搜索的选择、模型/CLIP 强度拖动条，\n名字后面还有一条以 0 为中心的强度条；所有启用行的触发词会合并成一个字符串输出。\n"
        "· 每行可设置 Tela 适配方式；不接模型也能运行。Tela 栈可把上游 stack 接进来串成一条链\n"
        "· 强度条旁的 ▤ 可以保存/套用整套模板\n"
        "· 齿轮菜单里能把模型链上（上游和下游）的 LoRA 加载器一并吸收进来\n"
        "· 文件被挪走会按文件名找回；真找不到默认在采样前报错并指出文件名"
    )
    SEARCH_ALIASES = [
        "lora", "lora stack", "lora loader", "trigger words",
        "strength bars", "import loras", "zzmaus", "zzm", "tela", "mietela",
    ]

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "loras": (
                    "STRING",
                    {
                        "default": "[]",
                        "multiline": True,
                        "tooltip": (
                            "Serialized LoRA stack managed by the node's row "
                            "editor; edit the rows, not this value."
                        ),
                    },
                ),
            },
            "optional": {
                # Optional so the node also works as a pure Tela LoRA stack
                # (MIE_TELA_LORA_STACK output) without a ComfyUI model; keep
                # this order so the input slots stay model, clip as before.
                "model": (
                    "MODEL",
                    {"tooltip": "The diffusion model the LoRA stack patches. Leave unconnected to use the node as a Tela LoRA stack only."},
                ),
                "clip": ("CLIP", {"tooltip": "Optional CLIP to patch; without it, CLIP strengths are ignored."}),
                "trigger_separator": (
                    "STRING",
                    {
                        "default": ", ",
                        "tooltip": (
                            "Joins the enabled rows' trigger words into the "
                            "triggers output. Set from the node's gear "
                            "menu; hidden on the canvas."
                        ),
                    },
                ),
                "on_missing": (
                    list(MISSING_MODES),
                    {
                        "default": "error",
                        "tooltip": (
                            "What happens when an enabled row's file cannot be "
                            "found. error (the default) fails validation before "
                            "sampling and names the file, so an unattended or "
                            "scripted run never renders without a LoRA it asked "
                            "for; skip warns once in the console and applies the "
                            "rest of the stack. Set from the node's gear menu "
                            "(Stop on missing LoRA); hidden on the canvas."
                        ),
                    },
                ),
                # Same name and type Mie-Tela's own Tela Add LoRA uses for
                # chaining; an optional link, so it sits after the two model
                # slots and never shifts their slot indices.
                "stack": (
                    "MIE_TELA_LORA_STACK",
                    {
                        "tooltip": (
                            "Upstream Tela LoRA stack (Tela Add LoRA or another "
                            "loader's Tela output) to put in front of this node's rows."
                        ),
                    },
                ),
            },
        }

    RETURN_TYPES = ("MODEL", "CLIP", "STRING", "MIE_TELA_LORA_STACK")
    # "triggers", not "trigger_words": output links ride slot indices, so the
    # label is free to be short - and the narrow name is what leaves room for
    # the control cluster floating in the slot band on the frontend.
    RETURN_NAMES = ("模型", "CLIP", "触发词", "Tela")
    OUTPUT_TOOLTIPS = (
        "The model with every enabled LoRA applied in row order.",
        "The CLIP with every enabled LoRA applied in row order.",
        "Enabled rows' trigger words, deduplicated and joined with "
        "trigger_separator (set in the gear menu). A row skipped for a "
        "missing file adds none.",
        "Incoming Tela stack followed by enabled rows as Tela's lora_stack "
        "(path, strength, mode), for Mie-Tela nodes. Ignores strength_clip "
        "and skips strength 0.",
    )
    FUNCTION = "load_loras"

    def load_loras(self, model=None, loras: str = "", clip=None, trigger_separator=", ", on_missing="报错", stack=None):
        rows = parse_lora_stack(loras)
        missing: list[dict] = []
        if model is not None:
            model, clip = apply_lora_stack(model, clip, rows, on_missing=on_missing, missing=missing)
        else:
            # No model connected: nothing to patch. Still apply the same
            # missing-file policy so skip mode drops those rows' triggers too.
            clip = None
            for row in rows:
                if not row["enabled"] or row["strength"] == 0:
                    continue
                try:
                    resolve_lora_path(row["name"])
                except ValueError as exc:
                    if on_missing != "跳过":
                        raise ValueError(strict_missing_message(row["name"], exc))
                    missing.append(row)
        # A row skipped for a missing file loaded nothing, so its words stay
        # out of the prompt. A row parked at strength 0 keeps them on purpose
        # (see the node docs): comparing with and without it changes only
        # the weights.
        worded = [row for row in rows if not any(row is gone for gone in missing)]
        # Same order Mie-Tela's own Tela Add LoRA builds: the incoming stack
        # first, this node's rows appended after it.
        tela_stack = tuple(stack or ()) + collect_tela_stack(rows, missing)
        return (
            model,
            clip,
            collect_trigger_words(worded, str(trigger_separator)),
            tela_stack,
        )

    @classmethod
    @ignore_extra_inputs
    def VALIDATE_INPUTS(cls, loras, on_missing="报错"):
        # Structural validation always. A row whose FILE is gone blocks the
        # queue unless the node was switched to 'skip': apply_lora_stack
        # resolves moved files by basename either way, so only a genuinely
        # missing file gets this far. Old graphs saved without the input get
        # the default, which is strict. Only the two inputs read here are
        # named: ComfyUI keeps checking the rest, and files a failure once
        # per named input. The LoRA names live inside the loras text, so no
        # list check ever applied to them.
        try:
            rows = parse_lora_stack(loras)
        except ValueError as exc:
            return f"LoRA Loader: {exc}"
        # A file that is plainly not a LoRA stops the run in both modes: it
        # would fail at load either way, after the models were loaded.
        unreadable = unreadable_lora_rows(rows)
        if unreadable:
            return " ".join(unreadable_lora_message(name, reason) for name, reason in unreadable)
        if on_missing != "跳过":
            missing = missing_lora_rows(rows)
            if missing:
                detail = "; ".join(f"'{name}' - {reason}" for name, reason in missing)
                return (
                    f"LoRA Loader: missing LoRA file, so the run stopped before sampling: {detail} "
                    "Stop on missing LoRA is on (the default). Fix or remove the row, or turn "
                    "'缺文件时停止' off in the node's settings menu (the gear icon on "
                    "the node) to warn and skip instead; in API graphs that is on_missing: skip."
                )
        return True

    @classmethod
    def IS_CHANGED(cls, loras, **_values):
        try:
            return stack_fingerprint(parse_lora_stack(loras))
        except ValueError:
            return loras


NODE_CLASS_MAPPINGS = {"ZZM_NODES_LoraLoader": ZZMLoraLoader}
NODE_DISPLAY_NAME_MAPPINGS = {"ZZM_NODES_LoraLoader": "LoRA Loader 🆎"}

register_lora_routes()

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS"]
