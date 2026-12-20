// 提示词组合 —— Pixaroma 的 Prompt Multi 改写版（zzm 2026-12-14 定制）
//
// 与上游 node_prompt_multi / js/prompt_multi 的差别：
//   · 全中文
//   · Queue Text / List Prompts 两个模式药丸删掉，不再 queuePrompt 循环跑 N 次
//   · 只留一个输出：所有启用行压掉换行、去掉首尾成对引号，行与行直接相接
//     （标点写在你自己的行里，没有连接符；拼接在后端做，后端是唯一权威）
//   · 节点上不放输出预览
//
// 状态存 node.properties.zzmPromptCombo —— LiteGraph 原生序列化 properties，
// 存盘/重载/复制节点都自动带上。提交时 app.graphToPrompt 钩子把启用行的
// 文本塞进隐藏输入 PromptComboState。
//
// 有意没做的事：不碰 app.queuePrompt。上游靠它把一次 Run 变成 N 次排队，
// 这里不需要，动了反而和其他队列驱动抢 Run。

import { app } from "/scripts/app.js";
import {
  injectTheme, el, btn, chip, applyThemeVars, onThemeChange,
  keepWidthAuto, markChanged,
} from "./zzm_theme.mjs?v=20261116";

const NODE_CLASS = "ZZM Prompt Combo";
const STATE_PROP = "zzmPromptCombo";
const HIDDEN_INPUT = "PromptComboState";

const DEFAULT_W = 460;
const DEFAULT_H = 360;
const MIN_W = 380;
const MIN_H = 240;
const LIST_MAX_H = 1200;     // 列表最高 1200px，再多的行在内部滚动
const LINE_H = 18;           // 与 CSS 的 line-height 一致
const TA_CHROME = 14;        // 文本区上下 padding 6×2 + 边框 1×2
const MIN_LINES = 1;
const MAX_LINES = 20;
const DEFAULT_LINES = 2;     // 每列默认 2 行高

// ---------------------------------------------------------------------------
// 状态（与后端 JSON 契约：{version, rows:[{id, enabled, label, text, lines}]}）
// ---------------------------------------------------------------------------
let _idSeq = 0;
function nextId() {
  _idSeq += 1;
  return `c${Date.now().toString(36)}${_idSeq.toString(36)}`;
}

function clampLines(value) {
  const n = Math.round(Number(value));
  if (!Number.isFinite(n)) return DEFAULT_LINES;
  return Math.min(MAX_LINES, Math.max(MIN_LINES, n));
}

function taHeight(lines) {
  return lines * LINE_H + TA_CHROME;
}

function freshRow(over = {}) {
  return { id: nextId(), enabled: true, label: "", text: "", lines: DEFAULT_LINES, ...over };
}

function defaultState() {
  return { version: 1, rows: [freshRow(), freshRow()] };
}

function readState(node) {
  const s = node.properties?.[STATE_PROP];
  if (!s || typeof s !== "object" || !Array.isArray(s.rows) || !s.rows.length) {
    return defaultState();
  }
  // 返回规整过的副本，不原地改存盘对象 —— 否则单纯打开工作流就会被
  // 变更追踪当成「已修改」，关窗时逼着保存。
  return {
    version: 1,
    rows: s.rows.map((r) => ({
      id: typeof r?.id === "string" && r.id ? r.id : nextId(),
      enabled: typeof r?.enabled === "boolean" ? r.enabled : true,
      label: typeof r?.label === "string" ? r.label : "",
      text: typeof r?.text === "string" ? r.text : "",
      lines: clampLines(r?.lines ?? DEFAULT_LINES),
    })),
  };
}

function writeState(node, state, touch = true) {
  node.properties = node.properties || {};
  node.properties[STATE_PROP] = state;
  // 加载工作流时 ensureState 也会写默认值，那次不能标脏，否则一打开就提示「已修改」
  if (touch) markChanged(node);
}

// 只在状态真的缺失时才写默认值，正常加载不碰 properties（避免误标已修改）
function ensureState(node) {
  const s = node.properties?.[STATE_PROP];
  if (!s || typeof s !== "object" || !Array.isArray(s.rows) || !s.rows.length) {
    writeState(node, defaultState(), false);
  }
}

function findRow(state, id) {
  return state.rows.find((r) => r.id === id);
}

// 确认框里怎么称呼这一行：有备注用备注，否则「第 N 行 + 开头几个字」
function rowTitle(row, index) {
  const label = (row?.label || "").trim();
  if (label) return `「${label}」`;
  const text = String(row?.text || "").replace(/\s+/g, " ").trim();
  if (text) {
    const head = text.length > 12 ? `${text.slice(0, 12)}…` : text;
    return `第 ${index + 1} 行「${head}」`;
  }
  return `第 ${index + 1} 行`;
}

// ---------------------------------------------------------------------------
// 拼接（与 nodes_prompt_combo.py 逐条对齐）
// ---------------------------------------------------------------------------
const QUOTE_PAIRS = [
  ['"', '"'], ["'", "'"], ["\u201c", "\u201d"], ["\u2018", "\u2019"],
  ["\u300c", "\u300d"], ["\u300e", "\u300f"], ["`", "`"],
];

function flattenRow(text) {
  let s = String(text ?? "").replace(/\s+/g, " ").trim();
  let changed = true;
  while (changed && s.length >= 2) {
    changed = false;
    for (const [l, r] of QUOTE_PAIRS) {
      if (s.startsWith(l) && s.endsWith(r) && s.length >= l.length + r.length) {
        s = s.slice(l.length, s.length - r.length).trim();
        changed = true;
      }
    }
  }
  return s.trim();
}

// 直接相接；只有前段末尾和后段开头都没标点时补一个空格，免得
// "a cat" + "sitting" 粘成 "a catsitting"。行尾写了标点就完全按原样接。

// ---------------------------------------------------------------------------
// 补充样式（只引用 zzm 主题变量，深浅色自动跟着换）
// ---------------------------------------------------------------------------
const CSS_ID = "zzm-combo-css";
const CSS = `
.zzm-combo-root{width:100%;height:100%;box-sizing:border-box;color:var(--zzm-text,#edeef0);
  font-family:'Segoe UI',system-ui,'Microsoft YaHei',sans-serif;}
/* 子项一律 flex:0 0 auto（不收缩），所以 offsetHeight 反映的是「内容需要多少」，
   与容器分到多少无关 —— contentHeight 因此可靠，不会被分配高度带进死循环 */
.zzm-combo-inner{height:100%;display:flex;flex-direction:column;gap:8px;padding:8px 10px 6px;
  box-sizing:border-box;}
.zzm-combo-list{display:flex;flex-direction:column;gap:6px;flex:0 0 auto;
  /* 取「1200px」和「容器实际高度」的较小值：容器不够高时列表跟着缩，
     不会溢出到节点框外被裁 */
  max-height:min(${LIST_MAX_H}px,100%);overflow-y:auto;overflow-x:hidden;
  padding:0;overscroll-behavior:contain;}
/* 列表不显示滚动条：左右边距保留原样（不加 gutter），行多了靠滚轮翻 */
.zzm-combo-root .zzm-combo-list::-webkit-scrollbar{width:0;height:0;}
.zzm-combo-row{display:flex;flex-direction:column;gap:4px;flex:0 0 auto;min-height:fit-content;
  background:var(--zzm-chip-bg,#2e3135);border:1px solid var(--zzm-line-soft,#363a3f);
  border-radius:5px;padding:6px 7px;box-sizing:border-box;transition:opacity .12s ease;}
.zzm-combo-row.off{opacity:.45;}
.zzm-combo-row.dragging{opacity:.35;}
.zzm-combo-row.drop-above{box-shadow:0 -2px 0 0 var(--zzm-acc,#C05C43);}
.zzm-combo-row.drop-below{box-shadow:0 2px 0 0 var(--zzm-acc,#C05C43);}
.zzm-combo-head{display:flex;align-items:center;gap:6px;min-height:22px;}
.zzm-combo-handle{cursor:grab;color:var(--zzm-dim,#b0b4ba);font-size:13px;line-height:13px;
  letter-spacing:-2px;user-select:none;padding:0 1px;flex:0 0 auto;}
.zzm-combo-handle:active{cursor:grabbing;}
.zzm-combo-handle:hover{color:var(--zzm-text,#edeef0);}
.zzm-combo-ta{width:100%;flex:0 0 auto;box-sizing:border-box;resize:none;
  background:var(--zzm-field,#212225);border:1px solid var(--zzm-line,#43484e);
  border-radius:4px;color:var(--zzm-text,#edeef0);
  font:12px Consolas,ui-monospace,monospace;line-height:${LINE_H}px;padding:6px 8px;
  outline:none;overflow-y:auto;}
.zzm-combo-ta:focus{border-color:var(--zzm-acc,#C05C43);}
.zzm-combo-ta::placeholder{color:var(--zzm-dim,#b0b4ba);opacity:.7;}
/* 文本框不显示滚动条：高度是上面那个控件定的，超出的内容滚轮照样能翻 */
.zzm-combo-root .zzm-combo-ta::-webkit-scrollbar{width:0;height:0;}
/* 行高控件：数字 + 上下箭头，手感跟 LoRA 强度那种数值框一样，点一次一格 */
.zzm-combo-lines{display:flex;align-items:stretch;flex:0 0 auto;height:22px;
  box-sizing:border-box;background:var(--zzm-field,#212225);
  border:1px solid var(--zzm-line,#43484e);border-radius:4px;overflow:hidden;}
.zzm-combo-lines-input{width:24px;border:0;background:transparent;padding:0;outline:none;
  color:var(--zzm-text,#edeef0);font:11px Consolas,ui-monospace,monospace;text-align:center;
  cursor:default;}
.zzm-combo-lines-arrows{display:flex;flex-direction:column;
  border-left:1px solid var(--zzm-line-soft,#363a3f);}
.zzm-combo-lines-btn{flex:1 1 0;width:13px;border:0;padding:0;background:transparent;
  color:var(--zzm-dim,#b0b4ba);display:flex;align-items:center;justify-content:center;
  cursor:pointer;}
.zzm-combo-lines-btn:hover{background:var(--zzm-acc,#C05C43);color:#fff;}
.zzm-combo-lines-btn:active{background:var(--zzm-acc-hi,#f0763a);color:#fff;}
.zzm-combo-lines-btn:disabled{color:var(--zzm-line,#43484e);cursor:default;background:transparent;}
/* 清空本段：悬停是橙色，跟「删除这一行」的红色区分开 */
.zzm-clear:hover{background:color-mix(in srgb,var(--zzm-acc,#C05C43) 28%,transparent);
  color:var(--zzm-text,#edeef0);}
/* 清空确认弹窗：挂在 body 上，配色走 html 上的主题变量 */
.zzm-confirm-backdrop{position:fixed;inset:0;z-index:10000;display:flex;align-items:center;
  justify-content:center;background:rgba(0,0,0,.45);}
.zzm-confirm{background:var(--zzm-panel,#212225);border:1px solid var(--zzm-line,#43484e);
  border-radius:6px;padding:16px 18px;min-width:300px;max-width:420px;box-sizing:border-box;
  box-shadow:0 10px 34px rgba(0,0,0,.5);color:var(--zzm-text,#edeef0);
  font-family:'Segoe UI',system-ui,'Microsoft YaHei',sans-serif;}
.zzm-confirm-title{font-size:13px;font-weight:600;margin-bottom:8px;}
.zzm-confirm-msg{font-size:12.5px;line-height:1.55;color:var(--zzm-dim,#b0b4ba);margin-bottom:14px;}
.zzm-confirm-actions{display:flex;gap:8px;justify-content:flex-end;}
`;

function injectCSS() {
  if (document.getElementById(CSS_ID)) return;
  const s = document.createElement("style");
  s.id = CSS_ID;
  s.textContent = CSS;
  document.head.appendChild(s);
}

// ---------------------------------------------------------------------------
// 高度
// ---------------------------------------------------------------------------
function contentHeight(root) {
  const inner = root?._inner;
  if (!inner) return 240;
  const list = root._list;
  let h = 0;
  let n = 0;
  for (const child of inner.children) {
    if (child.offsetParent === null && child.getClientRects().length === 0) continue;
    // 行列表有 max-height：一旦到顶，offsetHeight 就不再随行数增长，
    // 节点会跟着停止增高，新加的行被裁在可视区外（「加到第 6 行没反应」的根因）。
    // 所以这里必须用 scrollHeight 取内容的真实高度，再用 max-height 封顶。
    h += (child === list && list)
      ? Math.min(list.scrollHeight, LIST_MAX_H)
      : child.offsetHeight;
    n += 1;
  }
  const cs = getComputedStyle(inner);
  const gap = parseFloat(cs.rowGap || cs.gap) || 0;
  if (n > 1) h += gap * (n - 1);
  h += (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0);
  return Math.round(h / 2) * 2 || 240;
}

// 标题栏 + 每个 slot 一行：DOM 主体不含这部分，算高度时必须补上，
// 否则底部按钮会被裁在节点边框外（上游踩过的坑）
function chromeAllowance(node) {
  const LG = window.LiteGraph || {};
  const titleH = LG.NODE_TITLE_HEIGHT || 30;
  const slotH = LG.NODE_SLOT_HEIGHT || 20;
  const slots = Math.max(node.outputs?.length || 0, node.inputs?.length || 0);
  return titleH + slots * slotH;
}

// 默认只增不减：用户手动拉高之后，改行数不会把节点缩回去。
// shrink=true 只给「删行 / 重置」用 —— 那时候留白很明显。
function fitNode(node, shrink = false) {
  const root = node._zzmComboRoot;
  if (!root) return;
  const h = contentHeight(root);
  const want = Math.max(MIN_H, h + chromeAllowance(node));
  const cur = node.size?.[1] || 0;
  // 布局还没就绪（节点在隐藏的工作流标签页里）时量出来的高度不可信，只增不减
  const mayShrink = shrink && h >= 200;
  if (want > cur || (mayShrink && want < cur)) {
    try { node.setSize([node.size[0], want]); } catch (_) { node.size[1] = want; }
    node.setDirtyCanvas?.(true, true);
  }
}

// ---------------------------------------------------------------------------
// 面板
// ---------------------------------------------------------------------------
function buildPanel(node) {
  const root = el("div", "zzm-combo-root");
  applyThemeVars(root);
  onThemeChange(() => applyThemeVars(root));

  const inner = el("div", "zzm-combo-inner");

  // 顶部：标题 + 计数
  const top = el("div", "zzm-top");
  const title = el("div", "", "提示词组合");
  title.style.cssText = "font-size:12px;font-weight:600;color:var(--zzm-text,#edeef0);flex:0 0 auto;";
  const badge = el("div", "zzm-badge", "共 0 条");
  badge.style.marginLeft = "auto";
  top.append(title, badge);

  // 行列表
  const list = el("div", "zzm-combo-list");

  // 底部按钮
  const actions = el("div", "zzm-row");
  const addBtn = btn("＋ 添加提示词");
  addBtn.title = "在末尾追加一个空行";
  const clearBtn = btn("清空文本", "sq");
  clearBtn.title = "清空所有行的文本（会先确认），行数、备注和开关都保留";
  clearBtn.style.marginLeft = "auto";
  actions.append(addBtn, clearBtn);

  inner.append(top, list, actions);
  root.appendChild(inner);
  root._inner = inner;
  root._list = list;
  root._badge = badge;
  root._actions = actions;

  return root;
}

// ---------------------------------------------------------------------------
// 渲染
// ---------------------------------------------------------------------------
function buildRow(node, root, row, total) {
  const card = el("div", "zzm-combo-row" + (row.enabled ? "" : " off"));
  card.dataset.id = row.id;
  card.draggable = false;

  const head = el("div", "zzm-combo-head");

  const handle = el("span", "zzm-combo-handle", "⋮⋮");
  handle.draggable = true;                 // 只有把手是拖动源，否则选文字会被当成拖行
  handle.title = "拖动调整顺序";
  head.appendChild(handle);

  const tg = chip(row.enabled ? "开启" : "关闭");
  tg.classList.toggle("on", row.enabled);
  tg.style.cssText = "min-width:44px;text-align:center;padding:2px 6px;flex:0 0 auto;";
  tg.title = row.enabled ? "点击：这一行不参与拼接" : "点击：这一行参与拼接";
  tg.addEventListener("click", (e) => {
    e.stopPropagation();
    const s = readState(node);
    const r = findRow(s, row.id);
    if (!r) return;
    r.enabled = !r.enabled;
    writeState(node, s);
    card.classList.toggle("off", !r.enabled);
    tg.classList.toggle("on", r.enabled);
    tg.textContent = r.enabled ? "开启" : "关闭";
    refreshBadge(node, root);
  });
  head.appendChild(tg);

  const name = el("input", "zzm-field");
  name.type = "text";
  name.value = row.label || "";
  name.placeholder = "备注，只给你自己看，不进入提示词";
  name.style.flex = "1 1 0";
  name.style.minWidth = "0";
  name.addEventListener("input", (e) => {
    e.stopImmediatePropagation();
    const s = readState(node);
    const r = findRow(s, row.id);
    if (r) { r.label = name.value; writeState(node, s); }
  });
  stopCanvasKeys(name);
  head.appendChild(name);

  const del = el("button", "zzm-x", "✕");
  del.type = "button";
  del.title = "删除这一行（会先确认）";
  del.disabled = total <= 1;
  del.addEventListener("click", async (e) => {
    e.stopPropagation();
    const before = readState(node);
    if (before.rows.length <= 1) return;
    const idx = before.rows.findIndex((r) => r.id === row.id);
    const ok = await zzmConfirm({
      title: "删除这一行？",
      message: `${rowTitle(row, idx)}会整行删掉，备注、开关和文本一起消失，撤不回来。`,
      okText: "删除",
    });
    if (!ok) return;
    const s = readState(node);
    s.rows = s.rows.filter((r) => r.id !== row.id);
    writeState(node, s);
    renderRows(node, root, { shrink: true });
  });
  head.appendChild(del);

  // 只清空这一行的文本（不动行本身），所以放在删除旁边、单独一枚。
  // 跟行数控件挨着，容易误碰 —— 清空也要确认。
  const clearOne = el("button", "zzm-x zzm-clear");
  clearOne.type = "button";
  clearOne.title = "清空本段文本（会先确认）";
  clearOne.innerHTML =
    '<svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" ' +
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">' +
    '<path d="M2.5 4h11M6 4V2.6h4V4M4.2 4l.7 9.2h6.2L11.8 4"/>' +
    '<path d="M6.6 6.6v4.4M9.4 6.6v4.4"/></svg>';
  clearOne.addEventListener("click", async (e) => {
    e.stopPropagation();
    const before = readState(node);
    const current = findRow(before, row.id);
    if (!current || !(current.text || "").trim()) return;     // 本来就空，不烦人
    const idx = before.rows.findIndex((r) => r.id === row.id);
    const ok = await zzmConfirm({
      title: "清空本段文本？",
      message: `${rowTitle(current, idx)}的文本会清空，行本身、备注和开关都保留。`,
      okText: "清空",
    });
    if (!ok) return;
    ta.value = "";
    const s = readState(node);
    const r = findRow(s, row.id);
    if (r) { r.text = ""; writeState(node, s); }
    refreshBadge(node, root);
  });
  head.insertBefore(clearOne, del);

  card.appendChild(head);

  // 文本区：高度由表头那个行数控件决定，不随内容伸缩
  const ta = el("textarea", "zzm-combo-ta");
  ta.value = row.text || "";
  ta.spellcheck = false;
  ta.style.height = taHeight(row.lines) + "px";
  ta.placeholder = "这一行的提示词。启用且有内容的行才会被拼进输出。";
  ta.addEventListener("input", (e) => {
    e.stopImmediatePropagation();
    const s = readState(node);
    const r = findRow(s, row.id);
    if (r) { r.text = ta.value; writeState(node, s); }
    refreshBadge(node, root);
  });
  stopCanvasKeys(ta);
  card.appendChild(ta);

  // 行数控件插在「清空本段」左边
  head.insertBefore(buildLinesControl(node, row, ta), clearOne);

  attachDrag(node, root, card, row.id);
  return card;
}

// 行数控件：数字 + 上下箭头，点一次一行（1–20）。
// 手感对齐 LoRA 强度那种原生数值框 —— 不用拖，点得准。
function buildLinesControl(node, row, ta) {
  const box = el("div", "zzm-combo-lines");
  box.title = "列高度（1–20 行），点箭头每次调一行";

  const input = el("input", "zzm-combo-lines-input");
  input.type = "text";
  input.value = String(row.lines);
  input.readOnly = true;
  input.tabIndex = -1;
  box.appendChild(input);

  const arrows = el("div", "zzm-combo-lines-arrows");
  const up = el("button", "zzm-combo-lines-btn");
  const down = el("button", "zzm-combo-lines-btn");
  up.type = "button";
  down.type = "button";
  up.title = "加一行";
  down.title = "减一行";
  up.innerHTML = '<svg viewBox="0 0 10 6" width="7" height="5" fill="none" ' +
    'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">' +
    '<path d="M1 5l4-4 4 4"/></svg>';
  down.innerHTML = '<svg viewBox="0 0 10 6" width="7" height="5" fill="none" ' +
    'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">' +
    '<path d="M1 1l4 4 4-4"/></svg>';
  arrows.append(up, down);
  box.appendChild(arrows);

  const apply = (value) => {
    const lines = clampLines(value);
    if (lines === row.lines) return;

    row.lines = lines;
    input.value = String(lines);
    up.disabled = lines >= MAX_LINES;
    down.disabled = lines <= MIN_LINES;
    ta.style.height = taHeight(lines) + "px";

    const s = readState(node);
    const r = s.rows.find((x) => x.id === row.id);
    if (r) { r.lines = lines; writeState(node, s); }
    requestAnimationFrame(() => fitNode(node, true));
  };

  up.disabled = row.lines >= MAX_LINES;
  down.disabled = row.lines <= MIN_LINES;
  up.addEventListener("click", (e) => { e.stopPropagation(); apply(row.lines + 1); });
  down.addEventListener("click", (e) => { e.stopPropagation(); apply(row.lines - 1); });

  // 滚轮也能调，指到控件上才生效，不抢画布缩放
  box.addEventListener("wheel", (e) => {
    e.preventDefault();
    e.stopPropagation();
    apply(row.lines + (e.deltaY < 0 ? 1 : -1));
  }, { passive: false });

  return box;
}

// 输入框里的按键不要漏到画布上（Delete / 空格 会误删节点或平移画布）
function stopCanvasKeys(elm) {
  elm.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") return;  // 留给「运行」快捷键
    e.stopImmediatePropagation();
  });
  elm.addEventListener("pointerdown", (e) => e.stopImmediatePropagation());
  elm.addEventListener("mousedown", (e) => e.stopImmediatePropagation());
}

// 破坏性操作前的确认框。不用 window.confirm —— 那是浏览器原生弹框，
// 在 ComfyUI 里会抢焦点、样式也割裂。返回 Promise<boolean>。
function zzmConfirm({ title = "", message = "", okText = "确定", cancelText = "取消" } = {}) {
  return new Promise((resolve) => {
    const backdrop = el("div", "zzm-confirm-backdrop");
    const box = el("div", "zzm-confirm");
    const acts = el("div", "zzm-confirm-actions");
    const cancel = btn(cancelText, "sq");
    const ok = btn(okText, "sq on");

    box.append(el("div", "zzm-confirm-title", title), el("div", "zzm-confirm-msg", message), acts);
    acts.append(cancel, ok);
    backdrop.appendChild(box);

    // 弹窗上的鼠标/滚轮事件不要漏到画布（否则会在弹窗下面拖节点、缩放）。
    // 必须是冒泡阶段：捕获阶段 stopPropagation 会把事件堵在 backdrop 上，
    // 里面的按钮就永远收不到 click 了。
    for (const ev of ["pointerdown", "mousedown", "click", "wheel"]) {
      backdrop.addEventListener(ev, (e) => e.stopPropagation());
    }
    // 但是点 backdrop 空白处仍然算取消 —— 用捕获前的判断放在 bubble 阶段
    backdrop.addEventListener("mousedown", (e) => {
      if (e.target === backdrop) finish(false);
    });

    document.body.appendChild(backdrop);

    let done = false;
    function finish(val) {
      if (done) return;
      done = true;
      window.removeEventListener?.("keydown", onKey, true);
      backdrop.remove();
      resolve(val);
    }
    function onKey(e) {
      if (e.key === "Escape") { e.preventDefault(); finish(false); }
      else if (e.key === "Enter") { e.preventDefault(); finish(true); }
    }
    window.addEventListener?.("keydown", onKey, true);
    cancel.addEventListener("click", () => finish(false));
    ok.addEventListener("click", () => finish(true));
    queueMicrotask(() => ok.focus?.());
  });
}

// 拖动排序：HTML5 DnD，只有 ⋮⋮ 把手能发起，drop 时 preventDefault，
// 冒泡到 document 时 defaultPrevented=true，不会误触发工作流拖入。
const _drag = { id: null };

function attachDrag(node, root, card, rowId) {
  card.addEventListener("dragstart", (e) => {
    if (!e.target.closest || !e.target.closest(".zzm-combo-handle")) {
      e.preventDefault();
      return;
    }
    _drag.id = rowId;
    card.classList.add("dragging");
    try { e.dataTransfer.effectAllowed = "move"; } catch (_) {}
    try { e.dataTransfer.setData("text/plain", rowId); } catch (_) {}
  });

  card.addEventListener("dragover", (e) => {
    if (!_drag.id || _drag.id === rowId) return;
    e.preventDefault();
    try { e.dataTransfer.dropEffect = "move"; } catch (_) {}
    const rect = card.getBoundingClientRect();
    const above = (e.clientY - rect.top) < rect.height / 2;
    card.classList.toggle("drop-above", above);
    card.classList.toggle("drop-below", !above);
  });

  card.addEventListener("dragleave", () => {
    card.classList.remove("drop-above", "drop-below");
  });

  card.addEventListener("drop", (e) => {
    if (!_drag.id || _drag.id === rowId) return;
    e.preventDefault();
    e.stopPropagation();
    const above = card.classList.contains("drop-above");
    card.classList.remove("drop-above", "drop-below");
    const fromId = _drag.id;
    _drag.id = null;

    const s = readState(node);
    const from = s.rows.findIndex((r) => r.id === fromId);
    const to = s.rows.findIndex((r) => r.id === rowId);
    if (from < 0 || to < 0) return;
    let dest = above ? to : to + 1;
    if (from < dest) dest -= 1;
    if (dest === from) return;
    const [moved] = s.rows.splice(from, 1);
    s.rows.splice(dest, 0, moved);
    writeState(node, s);
    renderRows(node, root);
  });

  card.addEventListener("dragend", () => {
    card.classList.remove("dragging", "drop-above", "drop-below");
    _drag.id = null;
    root._list?.querySelectorAll(".zzm-combo-row").forEach((c) => {
      c.classList.remove("dragging", "drop-above", "drop-below");
    });
  });
}

function renderRows(node, root, opts = {}) {
  const list = root._list;
  if (!list) return;
  const state = readState(node);
  list.innerHTML = "";
  state.rows.forEach((row) => list.appendChild(buildRow(node, root, row, state.rows.length)));

  refreshBadge(node, root);
  requestAnimationFrame(() => {
    fitNode(node, !!opts.shrink);
  });
}

function refreshBadge(node, root) {
  const state = readState(node);
  const used = state.rows.filter((r) => r.enabled && flattenRow(r.text)).length;
  root._badge.textContent = `可用 ${used} / 共 ${state.rows.length} 条`;
}

function syncFromState(node, root) {
  renderRows(node, root);
}

// ---------------------------------------------------------------------------
// graphToPrompt 钩子：把启用行塞进隐藏输入
// ---------------------------------------------------------------------------
// 子图里的节点在 prompt 里是 "5:12" 这种复合 id，app.graph.getNodeById
// 拿不到，得自己走一遍所有子图（上游同样的坑）。
function buildNodeIndex() {
  const index = new Map();
  const visit = (graph) => {
    if (!graph) return;
    const nodes = graph._nodes || graph.nodes || [];
    for (const n of nodes) {
      if (!n) continue;
      if (n.comfyClass === NODE_CLASS || n.type === NODE_CLASS) index.set(String(n.id), n);
      const sub = n.subgraph || n.graph || n._graph;
      if (sub && sub !== graph) visit(sub);
    }
  };
  visit(app.graph);
  return index;
}

function findNode(index, promptId) {
  const sId = String(promptId);
  if (index.has(sId)) return index.get(sId);
  const tail = sId.includes(":") ? sId.slice(sId.lastIndexOf(":") + 1) : null;
  return tail && index.has(tail) ? index.get(tail) : null;
}

const _origGraphToPrompt = app.graphToPrompt;
app.graphToPrompt = async function (...args) {
  const result = await _origGraphToPrompt.apply(this, args);
  try {
    const prompt = result?.output;
    if (prompt && typeof prompt === "object") {
      let index = null;
      for (const key of Object.keys(prompt)) {
        const entry = prompt[key];
        if (!entry || entry.class_type !== NODE_CLASS) continue;
        if (!index) index = buildNodeIndex();
        const node = findNode(index, key);
        if (!node) continue;
        const state = readState(node);
        const rows = state.rows
          .filter((r) => r.enabled && r.text && r.text.trim())
          .map((r) => r.text);
        entry.inputs = entry.inputs || {};
        entry.inputs[HIDDEN_INPUT] = JSON.stringify({ version: 1, rows });
      }
    }
  } catch (err) {
    console.error("[AI-zzm] 提示词组合：graphToPrompt 注入失败", err);
  }
  return result;
};

// ---------------------------------------------------------------------------
// 注册
// ---------------------------------------------------------------------------
app.registerExtension({
  name: "AIzzm.PromptCombo",

  async beforeRegisterNodeDef(nodeType, nodeData) {
    if (nodeData.name !== NODE_CLASS) return;

    const onCreated = nodeType.prototype.onNodeCreated;
    nodeType.prototype.onNodeCreated = function () {
      const r = onCreated?.apply(this, arguments);
      const node = this;
      injectTheme();
      injectCSS();

      if (!node.size || node.size[0] < MIN_W) node.size[0] = DEFAULT_W;
      if (!node.size || node.size[1] < MIN_H) node.size[1] = DEFAULT_H;

      // 节点名用 zzm_ui：zzm_theme 的 hideWidgets 里硬编码跳过了这个名字，
      // 万一以后又加原生 widget，叫别的名字会把面板本身一起 display:none。
      queueMicrotask(() => {
        ensureState(node);
        const root = buildPanel(node);
        node._zzmComboRoot = root;

        const widget = node.addDOMWidget("zzm_ui", "div", root, {
          serialize: false,
          getMinHeight: () => contentHeight(root),
        });
        keepWidthAuto(widget);

        // 按钮（重置留给了 ComfyUI 自己的「重置节点」，不自带）
        const [addBtn, clearBtn] = root._actions.children;
        addBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          const s = readState(node);
          s.rows.push(freshRow());
          writeState(node, s);
          renderRows(node, root);
          // 新行在列表底部，可能落在滚动区外，直接滚过去
          requestAnimationFrame(() => {
            const list = root._list;
            if (list) list.scrollTop = list.scrollHeight;
          });
        });
        clearBtn.addEventListener("click", async (e) => {
          e.stopPropagation();
          const before = readState(node);
          // 一个字都没写就别弹框烦人
          if (!before.rows.some((r) => r.text && r.text.trim())) return;
          const ok = await zzmConfirm({
            title: "清空所有提示词？",
            message: `${before.rows.length} 行的文本会全部清空，行数、备注和开关都保留。`,
            okText: "清空",
          });
          if (!ok) return;
          const s = readState(node);
          s.rows.forEach((r2) => { r2.text = ""; });
          writeState(node, s);
          renderRows(node, root, { shrink: true });
        });

        node._zzmComboRender = () => syncFromState(node, root);
        syncFromState(node, root);

        node.setDirtyCanvas?.(true, true);
      });

      return r;
    };

    // 这三个挂在注册阶段（不是 onNodeCreated 里面）—— 放里面会让每个新节点
    // 再包一层 prototype，批量建节点时叠成多级调用。
    const onConfigure = nodeType.prototype.onConfigure;
    nodeType.prototype.onConfigure = function () {
      const rr = onConfigure?.apply(this, arguments);
      // 只重渲染、不碰高度：加载时改 size 会把工作流误标成已修改
      if (this._zzmComboRender) this._zzmComboRender();
      return rr;
    };

    const onResize = nodeType.prototype.onResize;
    nodeType.prototype.onResize = function (size) {
      if (size) {
        if (size[0] < MIN_W) size[0] = MIN_W;
        if (size[1] < MIN_H) size[1] = MIN_H;
      }
      if (onResize) return onResize.apply(this, arguments);
    };

    const onRemoved = nodeType.prototype.onRemoved;
    nodeType.prototype.onRemoved = function () {
      this._zzmComboRoot = null;
      this._zzmComboRender = null;
      if (onRemoved) return onRemoved.apply(this, arguments);
    };
  },
});
