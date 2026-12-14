// 提示词合并：连几段就长几个入口，断开就收回去。
//
// 节点上先只有「文本1 / 文本2」；最后一个被连上时补一个空的，最多 20 个。
// 断开后把尾部多出来的空入口删掉（文本1、文本2 永远保留）—— 否则连过 8 段
// 再全断开，节点会一直挂着 8 个空槽，越用越长。
//
// 文本3 起是这里 addInput 加出来的，后端没声明它们 —— ComfyUI 提交时
// 只校验声明过的输入，多出来的同名参数会原样进 kwargs，后端收得住。
import { app } from "/scripts/app.js";

const MAX_SLOTS = 20;
const MIN_SLOTS = 2;          // 文本1 / 文本2 常驻
const SLOT_RE = /^文本(\d+)$/;

function slotsOf(node) {
  return (node.inputs || []).filter((i) => i && SLOT_RE.test(i.name || ""));
}

// LiteGraph 里断开后 link 是 null（老版本可能是 -1）
function isLinked(slot) {
  const link = slot?.link;
  return link !== null && link !== undefined && link !== -1;
}

// 槽数 = 「最后一个已连接的槽的序号 + 1」，那个空槽等下一次连接；
// 再夹在 MIN_SLOTS..MAX_SLOTS 之间。同一个公式同时管长槽和收槽，
// 所以不会出现「刚加一个又被收掉」的来回抖。
function balance(node) {
  if (!node || !node.inputs) return;
  const slots = slotsOf(node);
  if (!slots.length) return;

  let lastLinked = 0;
  slots.forEach((slot, i) => { if (isLinked(slot)) lastLinked = i + 1; });
  const target = Math.min(MAX_SLOTS, Math.max(MIN_SLOTS, lastLinked + 1));

  // 多出来的尾部空槽删掉；有连接的槽绝不删
  while (slots.length > target) {
    const last = slots[slots.length - 1];
    if (isLinked(last)) break;
    const index = node.inputs.indexOf(last);
    if (index < 0) break;
    node.removeInput(index);
    slots.pop();
  }

  while (slots.length < target) {
    const name = `文本${slots.length + 1}`;
    if (node.inputs.some((i) => i.name === name)) break;
    node.addInput(name, "STRING");
    slots.push(node.inputs[node.inputs.length - 1]);
  }

  try {
    const size = node.computeSize?.();
    if (size) node.setSize?.(size);
  } catch (_) { /* 尺寸算不出来不影响功能 */ }
  node.setDirtyCanvas?.(true, true);
}

// 放到下一帧做：removeInput 在连接事件的回调里同步改 inputs，
// 会让 LiteGraph 的 link 索引和它正在处理的事件状态打架。
function settle(node) {
  requestAnimationFrame(() => balance(node));
}

app.registerExtension({
  name: "AIzzm.PromptLink",

  async beforeRegisterNodeDef(nodeType, nodeData) {
    if (nodeData.name !== "ZZM Prompt Link") return;

    const onConnectionsChange = nodeType.prototype.onConnectionsChange;
    nodeType.prototype.onConnectionsChange = function (type) {
      const r = onConnectionsChange?.apply(this, arguments);
      if (type === (window.LiteGraph?.INPUT ?? 1)) settle(this);
      return r;
    };

    const onConfigure = nodeType.prototype.onConfigure;
    nodeType.prototype.onConfigure = function () {
      const r = onConfigure?.apply(this, arguments);
      settle(this);   // 加载工作流时槽是逐条恢复的，等这轮布局结束再算
      return r;
    };
  },
});
