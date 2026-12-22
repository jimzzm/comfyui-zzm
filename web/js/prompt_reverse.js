import { app } from "../../../scripts/app.js";
import { api } from "../../../scripts/api.js";

const NODE_NAME = "ZZM_PromptReverseOptimize";
const LLAMA_STATUS_ROUTE = "/zzm_prompt_reverse/llama_status";
const LLAMA_INSTALL_ROUTE = "/zzm_prompt_reverse/install_llama";
const ACTIVE_STATES = ["resolving", "downloading", "extracting", "verifying"];

function mb(bytes) {
    return (Math.max(0, Number(bytes) || 0) / 1048576).toFixed(0);
}

function progressLabel(ins) {
    const st = ins?.state || "";
    if (st === "resolving") return "正在获取 llama.cpp 最新版…";
    if (st === "downloading") {
        const done = Number(ins.downloaded) || 0;
        const total = Number(ins.total) || 0;
        if (total > 0) {
            const pct = Math.min(99, Math.floor((done * 100) / total));
            return `正在下载 llama.cpp… ${pct}%（${mb(done)}MB）`;
        }
        return `正在下载 llama.cpp… 已下载 ${mb(done)}MB`;
    }
    if (st === "extracting") return ins.message || "正在解压 llama.cpp…";
    if (st === "verifying") return ins.message || "正在校验 llama-server…";
    return "正在安装 llama.cpp…";
}

function applySeedControlTooltip(node) {
    const seed = (node.widgets || []).find((w) => w.name === "seed");
    if (seed) seed.label = "种子";
    const ctrl = (node.widgets || []).find((w) => w.name === "control_after_generate");
    if (ctrl) {
        ctrl.label = "生成后控制";
        ctrl.tooltip = "固定（fixed）：种子不变，输入相同时再次运行会直接复用上次结果，不重新反推；"
            + "随机（randomize）/递增/递减：运行后自动改种子并重新反推";
    }
}

function installLlamaHintButton(node) {
    if (node._zzmLlamaHintChecked) return;
    node._zzmLlamaHintChecked = true;
    api.fetchApi(LLAMA_STATUS_ROUTE, { cache: "no-store" })
        .then(async (response) => (response.ok ? response.json() : null))
        .then((status) => {
            if (!status?.needs_install || node._zzmLlamaHintWidget) return;
            const installDir = status.install_dir
                || "custom_nodes/comfyui-zzm/bin/llama";
            const label = "未检测到 llama.cpp，点击一键下载安装";
            let widget = null;
            const refreshSize = () => {
                node.setSize?.([
                    Math.max(1, Number(node.size?.[0]) || 340),
                    node.computeSize?.()[1] || node.size?.[1] || 0,
                ]);
                node.setDirtyCanvas?.(true, true);
            };
            const setLabel = (text) => {
                if (!widget) return;
                widget.name = text;
                refreshSize();
            };

            const applyStatus = (st) => {
                const ins = st?.install || {};
                if (st?.available) {
                    const b = st.build ? `（build ${st.build}）` : "";
                    setLabel(`llama.cpp 已安装${b}`);
                    node._zzmInstalling = false;
                    node._zzmInstalled = true;
                    return true;
                }
                if (ins.state === "error") {
                    setLabel("安装失败，点击重试");
                    node._zzmInstalling = false;
                    return true;
                }
                if (ACTIVE_STATES.includes(ins.state)) {
                    node._zzmInstalling = true;
                    setLabel(progressLabel(ins));
                    return false;
                }
                return false;
            };

            let lastErrorShown = "";
            const poll = async () => {
                if (!node._zzmInstalling) return;
                try {
                    const response = await api.fetchApi(LLAMA_STATUS_ROUTE, { cache: "no-store" });
                    if (response.ok) {
                        const st = await response.json();
                        if (applyStatus(st)) {
                            const err = st?.install?.error;
                            if (st?.install?.state === "error" && err && err !== lastErrorShown) {
                                lastErrorShown = err;
                                window.alert(`llama.cpp 自动安装失败：\n${err}`);
                            }
                            return;
                        }
                    }
                } catch (_) {
                    // 临时网络/服务重启时继续轮询
                }
                setTimeout(poll, 1000);
            };

            widget = node.addWidget("button", label, null, async () => {
                if (node._zzmInstalled) {
                    window.alert("llama.cpp 已安装，可以直接运行本节点。");
                    return;
                }
                if (node._zzmInstalling) return;
                const message =
                    "将自动从 GitHub 下载 llama.cpp 官方 Windows 预编译包（自动匹配显卡："
                    + "NVIDIA 选 CUDA，其他显卡选 Vulkan，约几百 MB），并解压安装到：\n\n"
                    + installDir
                    + "\n\n下载期间请不要关闭 ComfyUI，完成后本节点即可直接使用。\n\n确定开始一键下载安装吗？";
                if (!window.confirm(message)) return;
                node._zzmInstalling = true;
                node._zzmInstalled = false;
                setLabel("正在获取 llama.cpp 最新版…");
                try {
                    const response = await api.fetchApi(LLAMA_INSTALL_ROUTE, {
                        method: "POST",
                        cache: "no-store",
                    });
                    if (!response.ok) {
                        const detail = await response.text();
                        throw new Error(`HTTP ${response.status} ${detail}`);
                    }
                    const data = await response.json().catch(() => ({}));
                    if (data?.install) applyStatus({ install: data.install });
                    setTimeout(poll, 800);
                } catch (err) {
                    node._zzmInstalling = false;
                    setLabel("安装失败，点击重试");
                    window.alert(`无法启动 llama.cpp 自动安装：\n${err?.message || String(err)}`);
                }
            });
            widget.serialize = false;
            widget.options = { ...(widget.options || {}), serialize: false };
            node._zzmLlamaHintWidget = widget;
            refreshSize();
        })
        .catch(() => {});
}

app.registerExtension({
    name: "zzm.prompt_reverse.llama_hint",
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData?.name !== NODE_NAME) return;
        const originalCreated = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            originalCreated?.apply(this, arguments);
            applySeedControlTooltip(this);
            installLlamaHintButton(this);
        };
        // 旧工作流在别人机器上打开时，如果保存的模型名在本机不存在，自动回退到“自动选择（推荐）”
        const originalConfigure = nodeType.prototype.configure;
        nodeType.prototype.configure = function () {
            const result = originalConfigure?.apply(this, arguments);
            const widget = (this.widgets || []).find((w) => w.name === "model");
            const values = widget?.options?.values;
            if (widget && Array.isArray(values) && values.length
                && !values.includes(widget.value) && values.includes("自动选择（推荐）")) {
                widget.value = "自动选择（推荐）";
            }
            applySeedControlTooltip(this);
            return result;
        };
    },
});