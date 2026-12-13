// 多段提示词联结：连几段就长几个入口。
//
// 节点上先只有「文本1 / 文本2」，最后一个被连上时补一个空的，最多 20 个。
// 文本3 起是这里用 addInput 加出来的，后端没声明它们 —— ComfyUI 提交时
// 只校验声明过的输入，多出来的同名参数会原样进 kwargs，后端收得住。
import { app } from "/scripts/app.js";

const MAX_SLOTS = 20;
const SLOT_RE = /^文本(\d+)$/;

function grow(node) {
  const slots = (node.inputs || []).filter((i) => i && SLOT_RE.test(i.name || ""));
  const last = slots[slots.length - 1];
  if (!last || slots.length >= MAX_SLOTS) return;

  const linked = last.link !== null && last.link !== undefined && last.link !== -1;
  if (!linked) return;

  const name = `文本${slots.length + 1}`;
  if (node.inputs.some((i) => i.name === name)) return;

  node.addInput(name, "STRING");
  try {
    node.setSize(node.computeSize());
  } catch (_) { /* 尺寸算不出来不影响功能 */ }
  node.setDirtyCanvas?.(true, true);
}

app.registerExtension({
  name: "AIzzm.PromptLink",

  async beforeRegisterNodeDef(nodeType, nodeData) {
    if (nodeData.name !== "ZZM Prompt Link") return;

    const onConnectionsChange = nodeType.prototype.onConnectionsChange;
    nodeType.prototype.onConnectionsChange = function (type) {
      const r = onConnectionsChange?.apply(this, arguments);
      if (type === (window.LiteGraph?.INPUT ?? 1)) grow(this);
      return r;
    };

    const onConfigure = nodeType.prototype.onConfigure;
    nodeType.prototype.onConfigure = function () {
      const r = onConfigure?.apply(this, arguments);
      requestAnimationFrame(() => grow(this));   // 加载工作流时槽是逐条恢复的
      return r;
    };
  },
});
