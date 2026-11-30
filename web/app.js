/* DockerKeeper 前端（M1：节点管理 + 只读浏览）—— vanilla JS，无构建链 */
"use strict";

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));

const state = {
  strings: {},
  selections: {},   // 全局：nodeId -> {task: bool}（跨源累积）
  status: {},        // task -> {status,last,next,error}（M4 前为模拟数据）
  destination: null, // 备份目的地（单例）
  plan: null,        // 计划执行记录（plan.last_run）
  destConnected: false,   // 目的地连接已建立（远程类型路径浏览前置条件）
  destPaths: {},          // type -> {src, arc}：三类路径语义不同，切换不串值
  destPathsCur: null,     // 当前正在编辑的 type
  epTasks: {},        // "nodeId:epId" -> Set(任务名)：endpoint 计数用
  epPrefetch: {},     // nodeId -> 已预取过其他端点
  lang: "auto",
  theme: "auto",
  nodes: [],
  editingId: null,
  view: (typeof window !== "undefined" && window.__dkBoot) || "nodes",
  stackOpen: {},      // Compose 展开态（顶层；renderBrowse 首载即读，缺失会报错）
  containerOpen: {},  // 容器展开态
  browse: { nodeId: null, data: null, endpointId: null, selection: {} },
};

/* ---------------- 基础 ---------------- */
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function langResolved() {
  if (state.lang !== "auto") return state.lang;
  // auto：优先看浏览器完整语言列表（languages 通常含首选与次选），任一为中文即中文
  const list = (navigator.languages && navigator.languages.length)
    ? navigator.languages : [navigator.language || ""];
  return list.some(x => String(x || "").toLowerCase().startsWith("zh")) ? "zh" : "en";
}
function t(k) {
  const L = langResolved();
  return (state.strings[L] && state.strings[L][k]) || state.strings.zh?.[k] || k;
}
function applyI18n(root = document) {
  $$("[data-i18n]", root).forEach(el => { el.textContent = t(el.dataset.i18n); });
  $$("[data-i18n-ph]", root).forEach(el => { el.placeholder = t(el.dataset.i18nPh); });
  $$("[data-i18n-title]", root).forEach(el => { el.title = t(el.dataset.i18nTitle); });
  syncSticky();
  syncToggles();
  updateFormTitle();
}
function resolveTheme() {
  if (state.theme !== "auto") return state.theme;
  return matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}
function applyTheme() { document.documentElement.dataset.theme = resolveTheme(); }
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
  if (state.theme === "auto") applyTheme();
});

let toastTimer = null;
function toast(msg, kind = "ok") {
  const el = $("#toast");
  el.textContent = msg;
  el.className = "toast " + kind;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 3600);
}
async function api(path, opts) {
  const r = await fetch(path, opts);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || ("HTTP " + r.status));
  return d;
}
const postJSON = (path, body) => api(path, {
  method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
});
function busy(btn, on) { btn.classList.toggle("busy", on); }

/* ---------------- 语言 / 主题 / 设置 ---------------- */
async function saveSettings(patch) {
  try { await postJSON("/api/settings", patch); } catch (e) { /* 静默：本地偏好仍生效 */ }
}
function syncSticky() {
  // sticky 偏移 = 实际标题栏高度（语言切换/换行都会改高度）
  const tb = document.querySelector(".topbar");
  if (tb) document.documentElement.style.setProperty("--sticky-top", tb.offsetHeight + "px");
}
const LANG_ORDER = ["auto", "zh", "en"];
const THEME_ORDER = ["auto", "light", "dark"];
const LANG_ICON = { auto: "\ud83c\udf10", zh: "\u4e2d", en: "EN" };
const THEME_ICON = { auto: `<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="8" cy="8" r="6.6" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M8 1.4A6.6 6.6 0 0 0 8 14.6Z" fill="currentColor"/></svg>`, light: "\u2600", dark: "\u263e" };  // 自动 = SVG 半黑半白圆（分割线=直径，居中）
function syncToggles() {
  const lb = $("#langBtn"), tb = $("#themeBtn");
  if (lb) { lb.innerHTML = LANG_ICON[state.lang] || LANG_ICON.auto;
            lb.title = t("lang.label") + ": " + t("opt." + state.lang); }
  if (tb) { tb.innerHTML = THEME_ICON[state.theme] || THEME_ICON.auto;
            tb.title = t("theme.label") + ": " + t("opt." + state.theme); }
}
function bindControls() {
  // 单图标点击循环切换（学 tinyauth-mgmt）：auto -> 中/亮 -> EN/黑 -> auto
  $("#langBtn").addEventListener("click", () => {
    state.lang = LANG_ORDER[(Math.max(0, LANG_ORDER.indexOf(state.lang)) + 1) % LANG_ORDER.length];
    localStorage.setItem("dk_lang", state.lang);
    document.documentElement.lang = langResolved();
    // 动态内容（日志行/计划卡/浏览树）没有 data-i18n，必须按新语言重绘
    applyI18n();
    renderNodes();
    renderBrowse();
    if (state.view === "log") queryLogs();
    if (state.view === "plan") renderPlan();
    if (state.view === "notify") renderNotify();
    saveSettings({ lang: state.lang });
  });
  $("#themeBtn").addEventListener("click", () => {
    state.theme = THEME_ORDER[(Math.max(0, THEME_ORDER.indexOf(state.theme)) + 1) % THEME_ORDER.length];
    localStorage.setItem("dk_theme", state.theme);
    applyTheme();
    syncToggles();
    saveSettings({ theme: state.theme });
  });
}

/* ---------------- 视图切换 ---------------- */
function bindTabs() {
  $$("#tabs .tab[data-view]").forEach(btn => {
    btn.addEventListener("click", () => {
      state.view = btn.dataset.view;
      try { localStorage.setItem("dk.view", state.view); } catch (e) { /* 隐私模式等：忽略 */ }
      $$("#tabs .tab").forEach(b => b.classList.toggle("active", b === btn));
      $$(".view").forEach(v => { v.hidden = v.id !== "view-" + state.view; });
      if (state.view === "browse") fillBrowseNodes();
      if (state.view === "dest") renderDestView();
      if (state.view === "plan") renderPlan();
      if (state.view === "notify") renderNotify();
      if (state.view === "log") {
        const lim = $("#logLimit");
        if (lim && state.logLimit != null) lim.value = state.logLimit;
        queryLogs();
      }
      onBrowseScroll();
    });
  });
}

/* ---------------- 节点视图 ---------------- */
function typeOfForm() { return $('input[name="ntype"]:checked').value; }
function setFieldVisible(el, visible) {
  // 双保险：hidden 属性 + .off 类（display:contents 与 hidden 的组合在部分移动浏览器有兼容差异）
  if (!el) return;
  el.hidden = !visible;
  el.classList.toggle("off", !visible);
}
function syncFormVisibility() {
  const root = $("#nodeForm");   // 限定节点表单，避免波及目的地表单的同名类
  const type = typeOfForm();
  $$(".type-fields", root).forEach(el => setFieldVisible(el, el.classList.contains("only-" + type)));
  const auth = $("#f_auth").value;
  $$(".only-key_path, .only-key_paste, .only-password", root).forEach(el => {
    setFieldVisible(el, el.classList.contains("only-" + auth) && type === "ssh");
  });
}
function updateFormTitle() {
  const el = $("#formTitle");
  if (!el || $("#nodeForm").hidden) return;
  el.textContent = state.editingName
    ? t("form.editing").replace("{name}", state.editingName)
    : t("nodes.add");
}
function showForm(node = null) {
  state.editingId = node ? node.id : null;
  state.editingName = node ? node.name : null;
  $("#nodeForm").hidden = false;
  updateFormTitle();
  $("#f_name").value = node?.name || "";
  const type = node?.type || "ssh";
  $(`input[name="ntype"][value="${type}"]`).checked = true;
  const ssh = node?.ssh || {};
  $("#f_host").value = ssh.primary_host || "";
  $("#f_port").value = ssh.primary_port || 22;
  $("#f_bhost").value = ssh.backup_host || "";
  $("#f_bport").value = ssh.backup_port || "";
  $("#f_user").value = ssh.user || "root";
  $("#f_auth").value = ssh.auth_type || "key_path";
  $("#f_keypath").value = ssh.key_path || "";
  $("#f_keypaste").value = "";
  $("#f_password").value = "";
  $("#f_dockercmd").value = ssh.docker_cmd || "";
  const sock = node?.socket || {};
  $("#f_sockpath").value = sock.path || "/var/run/docker.sock";
  const p = node?.portainer || {};
  $("#f_apiurl").value = p.api_url || "";
  $("#f_apikey").value = "";
  $("#f_skiptables").checked = !!p.skip_tls;
  // 端点下拉：探活后缓存在 node.endpoints；没缓存时只留“自动”，保存探活后即出现
  {
    const eps = node?.endpoints || [];
    const sel = $("#f_endpoint");
    sel.innerHTML = "";
    sel.appendChild(new Option(t("form.endpoint.auto"), ""));
    eps.forEach(e => sel.appendChild(new Option(e.name || `#${e.id}`, String(e.id))));
    sel.value = p.endpoint_id ? String(p.endpoint_id) : "";   // 端点已删时自动回落“自动”
  }
  // 已设置的密钥：留空即保持
  $("#f_password").placeholder = node?.secrets?.password ? t("form.pw_keep") : t("auth.password");
  $("#f_keypaste").placeholder = node?.secrets?.key_paste ? t("form.key_keep") : t("form.key_paste");
  $("#f_apikey").placeholder = node?.secrets?.api_key ? t("form.api_key") : t("auth.password");
  syncFormVisibility();
  // 表单在列表下方：平滑滚过去，保持列表上下文
  requestAnimationFrame(() => $("#nodeForm").scrollIntoView({ behavior: "smooth", block: "start" }));
  $("#f_name").focus({ preventScroll: true });
}
function hideForm() { $("#nodeForm").hidden = true; state.editingId = null; state.editingName = null; }

async function applyOrder(ids) {
  try {
    await postJSON("/api/nodes/order", { ids });
    await loadConfig({ keepView: true });
  } catch (e) { toast(e.message, "err"); }
}
function moveNode(id, dir) {
  const ids = state.nodes.map(n => n.id);
  const i = ids.indexOf(id);
  const j = i + dir;
  if (i < 0 || j < 0 || j >= ids.length) return;
  [ids[i], ids[j]] = [ids[j], ids[i]];
  applyOrder(ids);
}
function wireNodeDrag() {
  // HTML5 拖放（委托在 #nodeList 上，重渲染后依然有效）
  const list = $("#nodeList");
  if (!list) return;
  const clearMarks = () => $$(".node-card", list)
    .forEach(c => c.classList.remove("drag-before", "drag-after", "dragging"));
  list.addEventListener("dragstart", e => {
    const card = e.target.closest(".node-card");
    if (!card) return;
    state.dragId = card.dataset.id;
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", card.dataset.id);
    card.classList.add("dragging");
  });
  list.addEventListener("dragover", e => {
    const card = e.target.closest(".node-card");
    if (!card || !state.dragId || card.dataset.id === state.dragId) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    const r = card.getBoundingClientRect();
    const before = e.clientY < r.top + r.height / 2;
    $$(".node-card", list).forEach(c => c.classList.remove("drag-before", "drag-after"));
    card.classList.add(before ? "drag-before" : "drag-after");
  });
  list.addEventListener("drop", async e => {
    const card = e.target.closest(".node-card");
    if (!card || !state.dragId) return;
    e.preventDefault();
    const before = card.classList.contains("drag-before");
    const dragged = state.dragId;
    clearMarks();
    state.dragId = null;
    if (card.dataset.id === dragged) return;
    const ids = state.nodes.map(n => n.id);
    const from = ids.indexOf(dragged);
    if (from < 0) return;
    ids.splice(from, 1);
    const target = ids.indexOf(card.dataset.id);
    if (target < 0) return;
    ids.splice(before ? target : target + 1, 0, dragged);
    await applyOrder(ids);
  });
  list.addEventListener("dragend", () => { clearMarks(); state.dragId = null; });
}

async function probeNode(id, name) {
  let res = null;
  try {
    res = await postJSON(`/api/nodes/${id}/probe`, {});
  } catch (e) { toast(e.message, "err"); return null; }
  // 结果直接回写卡片（服务端已持久化 health；本地立即反映 -> 不再有“toast 到了灯没到”的滞后与错序）
  const nn = (state.nodes || []).find(n => n.id === id);
  if (nn) {
    nn.health = res.health || { ok: !!res.ok, checked_at: null };
    renderNodes();
  }
  toast(res.ok ? `${name}: ${t("probe.ok")}` : `${name}: ${t("probe.fail")} — ${(res.health || {}).error || ""}`,
        res.ok ? "ok" : "err");
  return res;
}

function renderNodes() {
  const list = $("#nodeList");
  if (!state.nodes.length) {
    list.innerHTML = `<div class="empty">${esc(t("nodes.empty"))}</div>`;
    return;
  }
  list.innerHTML = state.nodes.map((n, idx) => {
    const h = n.health || {};
    const cls = h.ok === true ? "ok" : h.ok === false ? "fail" : "";
    const healthText = h.ok === true ? t("health.ok") : h.ok === false ? t("health.fail") : t("health.unknown");
    const path = n.active_path ? ` · ${t("health.path")}: ${esc(n.active_path)}` : "";
    const server = h.server ? `<div><span class="k">${esc(t("health.server"))}:</span> ${esc(h.server)}</div>` : "";
    const last = h.checked_at ? `<div><span class="k">${esc(t("health.last"))}:</span> ${esc(h.checked_at)}</div>` : "";
    const err = h.ok === false && h.error ? `<div class="node-err">${esc(h.error)}</div>` : "";
    const isFirst = idx === 0, isLast = idx === state.nodes.length - 1;
    return `
    <div class="card node-card" data-id="${n.id}" draggable="true">
      <div class="node-top">
        <span class="health-dot ${cls}" title="${esc(healthText)}"></span>
        <span class="node-name">${esc(n.name)}</span>
        <span class="type-tag">${esc(t("type." + n.type))}</span>
      </div>
      <div class="node-meta">
        <div><span class="k">${esc(t("health.server"))}:</span> ${esc(healthText)}${path}</div>
        ${server}${last}
      </div>
      ${err}
      <div class="node-actions">
        <span class="na-left">
          <button class="btn small act-up" aria-label="${esc(t("nodes.up"))}" ${isFirst ? "disabled" : ""}>&#9650;</button>
          <button class="btn small act-down" aria-label="${esc(t("nodes.down"))}" ${isLast ? "disabled" : ""}>&#9660;</button>
        </span>
        <span class="na-right">
          <button class="btn small primary act-probe">${esc(t("nodes.probe"))}</button>
          <button class="btn small act-edit">${esc(t("nodes.edit"))}</button>
          <button class="btn small danger act-del">${esc(t("nodes.delete"))}</button>
        </span>
      </div>
    </div>`;
  }).join("");

  $$(".node-card").forEach(card => {
    const id = card.dataset.id;
    const node = state.nodes.find(n => n.id === id);
    const up = $(".act-up", card), down = $(".act-down", card);
    if (up) up.addEventListener("click", () => moveNode(id, -1));
    if (down) down.addEventListener("click", () => moveNode(id, 1));
    $(".act-probe", card).addEventListener("click", async ev => {
      const btn = ev.currentTarget;
      busy(btn, true);
      btn.innerHTML = `<span class="spin"></span>${esc(t("nodes.probing"))}`;
      await probeNode(id, node.name);
      await loadConfig({ keepView: true });
    });
       $(".act-edit", card).addEventListener("click", () => showForm(node));
    $(".act-del", card).addEventListener("click", async () => {
      if (!confirm(t("nodes.confirm_delete"))) return;
      try {
        await api(`/api/nodes/${id}`, { method: "DELETE" });
        toast("OK");
        await loadConfig({ keepView: true });
      } catch (e) { toast(e.message, "err"); }
    });
  });
}

function collectNodeBody() {
  const type = typeOfForm();
  const body = { name: $("#f_name").value.trim(), type };
  if (type === "ssh") {
    body.ssh = {
      primary_host: $("#f_host").value.trim(),
      primary_port: +$("#f_port").value || 22,
      backup_host: $("#f_bhost").value.trim(),
      backup_port: $("#f_bport").value ? +$("#f_bport").value : "",
      user: $("#f_user").value.trim() || "root",
      auth_type: $("#f_auth").value,
      key_path: $("#f_keypath").value.trim(),
      docker_cmd: $("#f_dockercmd").value.trim(),
    };
    if ($("#f_password").value) body.ssh.password = $("#f_password").value;
    if ($("#f_keypaste").value.trim()) body.ssh.key_paste = $("#f_keypaste").value;
  } else if (type === "socket") {
    body.socket = { path: $("#f_sockpath").value.trim() };
  } else {
    body.portainer = { api_url: $("#f_apiurl").value.trim(), skip_tls: $("#f_skiptables").checked };
    if ($("#f_apikey").value) body.portainer.api_key = $("#f_apikey").value;
    if ($("#f_endpoint").value) body.portainer.endpoint_id = +$("#f_endpoint").value;
  }
  return body;
}

/* ---------------- 浏览视图 ---------------- */
function countSelection(nodeId) {
  const sel = state.selections[nodeId] || {};
  return Object.values(sel).filter(Boolean).length;
}
function collectTasks(d) {
  // 与前端任务模型同构：stack 的 compose.yml + 各容器 mounts/dump + 独立容器 + 孤儿卷
  const set = new Set();
  const byName = Object.fromEntries(((d || {}).containers || []).map(c => [c.name, c]));
  const addContainer = c => {
    if (!c) return;
    (c.mounts || []).forEach(m => set.add(m.task_name));
    if (c.db_engine) set.add(`${c.stack || c.name}-dump.sql`);
  };
  ((d || {}).stacks || []).forEach(st => {
    set.add(st.name + "-compose.yml");
    (st.containers || []).forEach(n => addContainer(byName[n]));
  });
  ((d || {}).standalone || []).forEach(n => addContainer(byName[n]));
  ((d || {}).orphans || []).forEach(o => set.add(o.name));
  return set;
}
function epCount(nodeId, epId) {
  const tasks = state.epTasks[`${nodeId}:${epId}`];
  if (!tasks) return null;   // 该端点任务集未知（未浏览且未预取）
  const sel = state.selections[nodeId] || {};
  let n = 0;
  tasks.forEach(t => { if (sel[t]) n++; });
  return n;
}
function maybePrefetchEndpoints(nodeId, data, activeId) {
  if (state.epPrefetch[nodeId]) return;
  const sel = state.selections[nodeId] || {};
  if (!Object.values(sel).some(Boolean)) return;   // 无选择时计数全为0，无需预取
  state.epPrefetch[nodeId] = true;
  const eps = (data.endpoints || []).filter(e => e.id !== activeId);
  if (!eps.length) return;
  eps.forEach(async e => {
    try {
      const d2 = await api(`/api/nodes/${nodeId}/browse?endpoint_id=${e.id}&include_stopped=1`);
      state.epTasks[`${nodeId}:${e.id}`] = collectTasks(d2);
      renderEndpointChips();
    } catch (_) { /* 端点不可达 -> 该 chip 不显示计数 */ }
  });
}
function renderEndpointChips() {
  const chipsEl = $("#endpointChips");
  const data = state.browse.data;
  if (!chipsEl) return;
  if (!data || !data.endpoints || !data.endpoints.length) { chipsEl.innerHTML = ""; return; }
  const active = state.browse.endpointId
    ?? (data.node && data.node.endpoint_id)     // 节点默认端点（与运行侧同口径）
    ?? data.endpoints[0].id;
  state.browse.endpointId = active;
  const nid = state.browse.nodeId;
  state.epTasks[`${nid}:${active}`] = collectTasks(data);
  chipsEl.innerHTML = data.endpoints.map(e => {
    const cnt = epCount(nid, e.id);
    return `<button class="chip-btn ${e.id === active ? "active" : ""}" data-ep="${e.id}">${esc(t("browse.endpoint"))}: ${esc(e.name)}${cnt ? ` \u00b7 ${cnt}` : ""}</button>`;
  }).join("");
  $$(".chip-btn", chipsEl).forEach(b => b.addEventListener("click", () => {
    state.browse.endpointId = +b.dataset.ep;
    loadBrowse();
  }));
  maybePrefetchEndpoints(nid, data, active);
}
// 源胶囊状态点：该源下【上次执行】的汇总（复用树聚合语义：全ok绿/全fail红/全skip跳过/其余琥珀）
// 没启用任何子项 -> 不显示；该源从未执行过 -> 不显示（账本 + last_run 双源合并）
function nodeChipDot(nodeName, cnt) {
  if (!cnt) return "";
  const plan = state.plan || {};
  const byTask = {};
  (((plan.last_run || {}).results) || []).forEach(r => {
    if (r && r.task && r.node === nodeName) byTask[r.task] = r;
  });
  const ts = ((plan.task_status || {})[nodeName]) || {};
  Object.keys(ts).forEach(k => { byTask[k] = { ...ts[k], task: k }; });
  const rows = Object.values(byTask);
  if (!rows.length) return "";
  const eff = r => (r.status === "ok" || (r.status === "skip"
      && (r.up_to_date || r.code === "uptodate" || (r.error || "").indexOf("远端存档仍在") !== -1))) ? "ok"
    : r.status === "fail" ? "fail" : "skip";
  const es = rows.map(eff);
  const status = es.every(x => x === "ok") ? "ok"
    : es.every(x => x === "fail") ? "fail"
    : es.every(x => x === "skip") ? "skip" : "partial";
  return `<span class="status-dot ${status} chip-dot"></span>`;
}
function renderSourceChips() {
  const wrap = $("#sourceChips");
  if (!wrap) return;
  wrap.innerHTML = state.nodes.map(n => {
    const cnt = countSelection(n.id);
    const active = n.id === state.browse.nodeId;
    return `<button type="button" class="chip-btn ${active ? "active" : ""}" data-node="${esc(n.id)}" title="${esc(t("type." + n.type))}">${nodeChipDot(n.name, cnt)}${esc(n.name)}${cnt ? ` \u00b7 ${cnt}` : ""}</button>`;
  }).join("");
  $$(".chip-btn", wrap).forEach(b => b.addEventListener("click", () => {
    if (b.dataset.node === state.browse.nodeId) return;
    state.browse.nodeId = b.dataset.node;
    state.browse.endpointId = null;
    state.browse.data = null;
    state.stackOpen = {};
    state.containerOpen = {};
    loadBrowse();
  }));
}
function renderSelectionSummary() {
  const el = $("#selSummary");
  if (!el) return;
  let total = 0;
  for (const id of Object.keys(state.selections)) {
    total += countSelection(id);
  }
  if (total === 0) {
    el.textContent = t("sel.none");
    el.classList.remove("has");
  } else {
    // 各源明细已在 chips 数字上，这里只显示总数
    el.textContent = t("sel.summary").replace("{n}", total);
    el.classList.add("has");
  }
}
function renderCollapsedView() {
  const el = $("#collapsedView");
  if (!el) return;
  const active = state.nodes.find(n => n.id === state.browse.nodeId);
  const eps = (state.browse.data && state.browse.data.endpoints) || [];
  const ep = eps.find(e => e.id === state.browse.endpointId) || (eps.length === 1 ? eps[0] : null);
  const stop = $("#showStopped") && $("#showStopped").checked;
  // 第一行：源名（含"含停止"徽标）；第二行：endpoint（仅 portainer 类源存在，否则整体一行）
  const line1 = (active || stop)
    ? `<div class="cv-line">${active ? `<span class="cv-item cv-source">${esc(active.name)}</span>` : ""}${stop ? `<span class="cv-item cv-stop">${esc(t("cv.stop"))}</span>` : ""}</div>`
    : "";
  const line2 = ep ? `<div class="cv-line"><span class="cv-item cv-ep">${esc(ep.name)}</span></div>` : "";
  el.innerHTML = line1 + line2;
}
function renderSourceBar() {
  renderSourceChips();
  renderSelectionSummary();
  renderCollapsedView();
  renderEndpointChips();
}
function fillBrowseNodes() {
  renderSourceBar();
  if (state.nodes.length) {
    if (!state.browse.nodeId || !state.nodes.some(n => n.id === state.browse.nodeId)) {
      // 默认落到最近探测健康的源，避免开机就打到连不上的节点（如502）
      const healthy = state.nodes.find(n => n.health && n.health.ok === true);
      state.browse.nodeId = (healthy || state.nodes[0]).id;
      state.browse.endpointId = null;
      state.browse.data = null;
    }
    if (!state.browse.data) loadBrowse();
    else {
      renderBrowse();   // 数据已在：重绘以套用已入库的历史清单
      if (!state.history || !state.history[state.browse.nodeId]) loadHistory(state.browse.nodeId);
    }
  } else {
    $("#browseBody").innerHTML = `<div class="empty">${esc(t("nodes.empty"))}</div>`;
    $("#browseStats").textContent = "";
    $("#endpointChips").innerHTML = "";
  }
}

async function loadBrowse() {
  const id = state.browse.nodeId;
  if (!id) return;
  $("#browseBody").innerHTML = `<div class="empty"><span class="spin"></span>${esc(t("browse.loading"))}</div>`;
  $("#endpointChips").innerHTML = "";
  try {
    const stopped = $("#showStopped").checked ? "1" : "0";
    const ep = state.browse.endpointId ? `&endpoint_id=${state.browse.endpointId}` : "";
    const data = await api(`/api/nodes/${id}/browse?include_stopped=${stopped}${ep}`);
    state.browse.data = data;
    state.browse.selection = data.selection || {};
    state.selections[state.browse.nodeId] = state.browse.selection;
    loadStatus(data);
    renderBrowse();
    loadHistory(id);
  } catch (e) {
    $("#browseBody").innerHTML = `<div class="empty">${esc(e.message)}</div>`;
    $("#browseStats").textContent = "";
  }
}

function functionalWarn(src) {
  if (/localtime|timezone|_tz\.ini/i.test(src)) return t("warn.time");
  if (/\.ssh|id_rsa|id_ed25519|authorized_keys|known_hosts|\.gnupg|\.kube|\.pem$/i.test(src)) return t("warn.secret");
  if (/docker\.sock|containerd\.sock|^\/(dev|sys|proc|run)\//.test(src)) return t("warn.socket");
  return t("warn.functional");
}

function mountRow(m, opts = {}) {
  const checked = state.browse.selection[m.task_name] ? "checked" : "";
  const tags = [];
  if (opts.functional) {
    tags.push(`<span class="tag func">${esc(t("mod.functional"))}</span>`);
  } else {
    if (m.kind === "volume" && m.anonymous) tags.push(`<span class="tag anon">${esc(t("browse.anon"))}</span>`);
    if (m.shared) tags.push(`<span class="tag shared">${esc(t("browse.shared"))}: ${esc(m.shared_with.join(", "))}</span>`);
    if (opts.dbEngine) tags.push(`<span class="tag db">${esc(t("browse.db"))}: ${esc(opts.dbEngine)}</span>`);
  }
  tags.push(`<span class="tag kind">${esc(m.kind === "bind" ? t("browse.bind") : "volume")}</span>`);
  const src = m.kind === "bind" ? (m.source || "") : (m.name || "");
  const hint = `${esc(src)}<span class="arrow">\u2192</span>${esc(m.dest || "")}`;
  const funcAttrs = opts.functional
    ? ` data-functional="1" data-src="${esc(m.source || "")}"` : "";
  return `
  <div class="mount-row${opts.functional ? " func-row" : ""}">
    <input type="checkbox" data-task="${esc(m.task_name)}"${funcAttrs} ${checked}>
    <div style="min-width:0">
      <div class="mount-task">${esc(m.task_name)}${dotFor(m.task_name)}${histBtn(ownerOfTask(m.task_name), m.task_name, null, ".tar.gz")}</div>
      <div class="mount-hint">${hint}</div>
    </div>
    <div class="mount-tags">${tags.join("")}</div>
  </div>`;
}

function modHead(title, count, hint) {
  return `<div class="mod-head"><span class="mod-title">${esc(title)}</span>` +
    (count != null ? `<span class="mod-count">${count}</span>` : "") +
    (hint ? `<span class="mod-hint">${esc(hint)}</span>` : "") + `</div>`;
}

function containerBlock(c) {
  const open = !!state.containerOpen[c.name];
  const byCat = { volume: [], database: [], bind: [], functional: [], anonymous: [] };
  for (const m of c.mounts) {
    const cat = m.category || (m.kind === "bind" ? "bind" : (m.anonymous ? "anonymous" : "volume"));
    (byCat[cat] || byCat.volume).push(m);
  }
  byCat.volume.sort((a, b) => ((a.shared ? 1 : 0) - (b.shared ? 1 : 0)) ||
    String(a.name || "").localeCompare(String(b.name || "")));
  byCat.database.sort((a, b) => String(a.dest || "").localeCompare(String(b.dest || "")));
  byCat.bind.sort((a, b) => String(a.source || "").localeCompare(String(b.source || "")));
  byCat.anonymous.sort((a, b) => String(a.name || "").localeCompare(String(b.name || "")));

  const badges = [];
  if (c.db_engine) badges.push(`<span class="tag db">${esc(t("browse.db"))}: ${esc(c.db_engine)}</span>`);
  if (c.state !== "running") badges.push(`<span class="tag stopped">${esc(t("browse.stopped_badge"))}</span>`);

  const parts = [];
  const pushMod = (title, list, hint, render) => {
    if (list.length) parts.push(`<div class="mod-block">${modHead(title, list.length, hint)}${list.map(render).join("")}</div>`);
  };
  pushMod(t("mod.volumes"), byCat.volume, "", m => mountRow(m));
  if (c.db_engine) {
    // 模块最上：dump 数据库选项（与持久化目录独立勾选：可仅dump / 仅目录 / 都选 / 都否）
    const owner = c.stack || c.name;
    const dumpTask = `${owner}-dump.sql`;
    const dumpChecked = state.browse.selection[dumpTask] ? "checked" : "";
    const dumpRow = `<div class="mount-row compose-row dump-row">
      <input type="checkbox" data-task="${esc(dumpTask)}" ${dumpChecked}>
      <div style="min-width:0">
        <div class="mount-task">${esc(dumpTask)}${dotFor(dumpTask)}${histBtn(c.stack || c.name, dumpTask, c.name, ".sql")}</div>
      </div>
      <div class="mount-tags"><span class="tag db">${esc(t("mod.dump"))} \u00b7 ${esc(c.db_engine)}</span></div>
    </div>`;
    const dirRows = byCat.database.map(m => mountRow(m, { dbEngine: c.db_engine })).join("");
    const note = byCat.database.length ? "" : `<div class="mod-note">${esc(t("mod.database.hint"))}</div>`;
    parts.push(`<div class="mod-block">${modHead(`${t("mod.database")} \u00b7 ${c.db_engine}`)}${dumpRow}${dirRows}${note}</div>`);
  }
  pushMod(t("mod.bind"), byCat.bind, "", m => mountRow(m));
  pushMod(t("mod.functional"), byCat.functional, t("functional.hint"), m => mountRow(m, { functional: true }));
  pushMod(t("mod.anon"), byCat.anonymous, "", m => mountRow(m));

  const anySel = containerTasks(c).some(i => state.browse.selection[i.task]);
  return `<div class="container-block${open ? " open" : ""}" data-cname="${esc(c.name)}">
    <div class="container-head">
      <input type="checkbox" class="tri" data-tri-container>
      <span class="c-box">&#128230;</span>
      <span class="stack-title">${esc(c.name)}</span>${anySel ? dotRollup("container", c.name) : ""}
      <span class="mount-hint c-img" title="${esc(c.image)}">${esc(c.image)}</span>
      <div class="mount-tags">${badges.join("")}</div>
    </div>
    ${open ? parts.join("") : ""}
  </div>`;
}

// ---------- 折叠树 + 三态勾选 ----------
// 关键：三态一律基于 selection 模型计算，与 DOM 是否展开无关
// （收起时子项不在 DOM 里，用 DOM 计算会导致收起态父级不反映下方勾选）
function containerTasks(c) {
  const stopped = !!(c && c.state && c.state !== "running");
  const out = (c && c.mounts ? c.mounts : []).map(m => ({ task: m.task_name, functional: !!m.functional, stopped }));
  if (c && c.db_engine) out.push({ task: `${c.stack || c.name}-dump.sql`, functional: false, stopped });
  return out;
}
function stackTaskList(stackName) {
  const d = state.browse.data;
  const out = [];
  const st = ((d || {}).stacks || []).find(x => x.name === stackName);
  if (!st) return out;
  out.push({ task: stackName + "-compose.yml", functional: false });
  const byName = Object.fromEntries(((d || {}).containers || []).map(c => [c.name, c]));
  (st.containers || []).forEach(n => out.push(...containerTasks(byName[n])));
  return out;
}
function triFromItems(items) {
  // 功能性挂载与已停容器不参与全选判定（默认不打勾）：其余全部选中即视为"全选"
  const selectable = items.filter(i => !i.functional && !i.stopped);
  if (!selectable.length) return "none";
  const on = selectable.filter(i => state.browse.selection[i.task]).length;
  return on === 0 ? "none" : on === selectable.length ? "all" : "some";
}
function setTri(el, st) {
  if (!el) return;
  el.checked = st === "all";
  el.indeterminate = st === "some";
}
function updateTriState() {
  renderSourceBar();   // 选择变化 -> 刷新源chips计数与全局汇总
  const d = state.browse.data;
  if (!d) return;
  const byName = Object.fromEntries(d.containers.map(c => [c.name, c]));
  $$(".container-block[data-cname]").forEach(b =>
    setTri(b.querySelector("input.tri"), triFromItems(containerTasks(byName[b.dataset.cname]))));
  $$(".stack-section[data-stack]").forEach(c =>
    setTri(c.querySelector("input.tri"), triFromItems(stackTaskList(c.dataset.stack))));
}
function applyBulk(root, checked) {
  const isStack = root.hasAttribute("data-stack");
  const items = isStack
    ? stackTaskList(root.dataset.stack)
    : containerTasks((state.browse.data.containers || []).find(c => c.name === root.dataset.cname));
  items.forEach(it => {
    if (checked && (it.functional || it.stopped)) return;   // 功能性/已停：批量勾选跳过（需逐个确认）
    state.browse.selection[it.task] = checked;
  });
  // 同步已渲染的复选框（收起的子项本来就没有 DOM；先同步再重绘，保住外部持有的旧引用值）
  $$("#browseBody input[type=checkbox][data-task]").forEach(i => {
    i.checked = !!state.browse.selection[i.dataset.task];
  });
  renderBrowseKeepFocus();   // 重绘：灯（含灰点）立即刷新，三态/汇总随之更新
}
function wireTree() {
  $$(".container-block[data-cname]").forEach(b => {
    const tri = b.querySelector("input.tri");
    if (tri) tri.addEventListener("click", () => applyBulk(b, tri.checked));
    const head = b.querySelector(".container-head");
    if (head) head.addEventListener("click", ev => {
      if (ev.target.closest("input,button")) return;
      state.containerOpen[b.dataset.cname] = !state.containerOpen[b.dataset.cname];
      renderBrowse();
    });
  });
  $$(".stack-section[data-stack]").forEach(card => {
    const name = card.dataset.stack;
    const tri = card.querySelector("input.tri");
    if (tri) tri.addEventListener("click", () => applyBulk(card, tri.checked));
    // 左侧展开箭头（点标题空白区）= 只收展本层（容器列表显隐），不动子节点状态
    const toggleLayer = () => {
      state.stackOpen[name] = !state.stackOpen[name];
      renderBrowse();
    };
    // 右侧「全展/全收」按钮 = 本层 + 全部子节点整体开合
    const toggleComposeAll = () => {
      const st = ((state.browse.data || {}).stacks || []).find(x => x.name === name);
      const names = st ? st.containers : [];
      const next = !state.stackOpen[name];
      state.stackOpen[name] = next;
      names.forEach(n => { state.containerOpen[n] = next; });
      renderBrowse();
    };
    const head = card.querySelector(".stack-head");
    if (head) head.addEventListener("click", ev => {
      if (ev.target.closest("input,button")) return;
      toggleLayer();
    });
    const fold = card.querySelector(".act-stack-fold");
    if (fold) fold.addEventListener("click", toggleComposeAll);
  });
}

function renderBrowse() {
  hideStatusPop();   // 重绘即换 DOM：旧灯上的弹层（含备份按钮）已失锚，先关掉
  const data = state.browse.data;
  if (!data) return;
  const s = data.stats || {};
  $("#browseStats").textContent =
    `${s.containers ?? 0} containers \u00b7 ${s.stacks ?? 0} stacks \u00b7 ${s.anonymous ?? 0} anon \u00b7 ${s.shared ?? 0} shared \u00b7 ${s.orphans ?? 0} orphans`;

  renderEndpointChips();

  const byName = Object.fromEntries(data.containers.map(c => [c.name, c]));
  let html = "";
  for (const st of (data.stacks || [])) {
    const cs = st.containers.map(n => byName[n]).filter(Boolean);
    if (!cs.length) continue;
    const open = !!state.stackOpen[st.name];
    const cf = (cs.find(x => x.config_files) || {}).config_files || "";
    const composeTask = st.name + "-compose.yml";
    const composeChecked = state.browse.selection[composeTask] ? "checked" : "";
    const foldLabel = open ? t("tree.collapse_short") : t("tree.expand_short");
    const stackSel = stackTaskList(st.name).some(i => state.browse.selection[i.task]);
    html += `<div class="card stack-section${open ? " open" : ""}" data-stack="${esc(st.name)}">
      <div class="stack-head">
        <input type="checkbox" class="tri" data-tri-stack>
        <span class="stack-logo" role="img" aria-label="compose"></span>
        <span class="stack-title">${esc(st.name)}</span>
        <span class="mod-count">${cs.length}</span>${stackSel ? dotRollup("stack", st.name) : ""}
        <button type="button" class="btn small act-stack-fold head-fold">${esc(foldLabel)}</button>
      </div>
      <div class="stack-compose mount-row compose-row">
        ${cf ? `<input type="checkbox" data-task="${esc(composeTask)}" ${composeChecked}>` : ""}
        <div style="min-width:0">
          <div class="mount-task">${esc(cf || t("compose.standalone"))}${cf ? dotFor(composeTask) + histBtn(st.name, composeTask, st.name, ".yml") : ""}</div>
        </div>
        <div class="mount-tags">
          ${cf ? `<button type="button" class="btn small act-yaml" data-path="${esc(cf)}" data-stack="${esc(st.name)}">${esc(t("compose.view"))}</button>` : ""}
        </div>
      </div>
      ${open ? cs.map(containerBlock).join("") : ""}
    </div>`;
  }
  for (const n of (data.standalone || [])) {
    const c = byName[n];
    if (!c) continue;
    html += `<div class="card stack-section">
      <div class="stack-compose mount-row compose-row">
        <div style="min-width:0"><div class="mount-task">${esc(t("compose.standalone"))}</div></div>
      </div>
      ${containerBlock(c)}
    </div>`;
  }
  if (!html) html = `<div class="empty">${esc(t("browse.empty"))}</div>`;

  if (data.orphans && data.orphans.length) {
    const rows = data.orphans.map(o => {
      const checked = state.browse.selection[o.name] ? "checked" : "";
      const anon = o.anonymous ? `<span class="tag anon">${esc(t("browse.anon"))}</span>` : "";
      return `
      <div class="mount-row">
        <input type="checkbox" data-task="${esc(o.name)}" ${checked}>
        <div style="min-width:0">
          <div class="mount-task">${esc(o.name)}</div>
          <div class="mount-hint">${esc(o.created || "")}</div>
        </div>
        <div class="mount-tags">${anon}<span class="tag kind">orphan</span></div>
      </div>`;
    }).join("");
    html += `
    <div class="card stack-section">
      <div class="orphan-head">
        <span class="stack-title">${esc(t("browse.orphans"))}</span>
        <span class="orphan-hint">${esc(t("browse.orphans.hint"))}</span>
      </div>
      <div class="mount-table">${rows}</div>
    </div>`;
  }
  $("#browseBody").innerHTML = html;

  $$("#browseBody input[type=checkbox]:not(.tri)").forEach(cb => cb.addEventListener("change", () => {
    state.browse.selection[cb.dataset.task] = cb.checked;
    renderBrowseKeepFocus();   // 重绘：灯（含灰点）随勾选立即出现/消失
  }));
  // 功能性挂载：勾选前二次确认（警告详情只在弹窗展示）
  $$("#browseBody input[type=checkbox][data-functional]").forEach(cb => {
    cb.addEventListener("click", ev => {
      if (!cb.checked) return;             // 事件时状态已翻转：false = 用户在取消 → 直接放行，不弹窗
      ev.preventDefault();                 // true = 用户要勾选 → 拦截并弹窗确认
      askConfirm(t("mod.functional"), t("func.confirm"),
                 functionalWarn(cb.dataset.src || ""), () => {
        cb.checked = true;
        state.browse.selection[cb.dataset.task] = true;
        renderBrowseKeepFocus();
      }, "warn");
    });
  });
  $$("#browseBody .act-yaml").forEach(b => b.addEventListener("click", () => openYaml(b)));
  wireTree();
  bindStatusDots();
  bindHistBtns();
  updateTriState();
}

// 勾选变化 -> 重绘整棵折叠树（灯即时刷新），并把焦点还回原复选框（键盘连打不丢位）
function renderBrowseKeepFocus() {
  const ae = document.activeElement;
  let task = null, triBlk = null;
  if (ae && $("#browseBody") && $("#browseBody").contains(ae)) {
    if (ae.dataset && ae.dataset.task) task = ae.dataset.task;
    else if (ae.classList && ae.classList.contains("tri")) {
      triBlk = ae.closest("[data-cname]") || ae.closest("[data-stack]");
    }
  }
  renderBrowse();
  if (task != null) {
    const again = $$("#browseBody input[type=checkbox][data-task]").find(i => i.dataset.task === task);
    if (again) again.focus();
  } else if (triBlk) {
    const attr = triBlk.hasAttribute("data-cname") ? "data-cname" : "data-stack";
    const val = triBlk.getAttribute(attr);
    const blk = $$("#browseBody .container-block, #browseBody .stack-section")
      .find(b => b.getAttribute(attr) === val);
    const tri = blk && blk.querySelector("input.tri");
    if (tri) tri.focus();
  }
}

let _confirmCb = null;
function askConfirm(title, msg, detail, onYes, kind) {
  $("#confirmTitle").textContent = title;
  $("#confirmMsg").textContent = msg;
  $("#confirmDetail").textContent = detail || "";
  $("#confirmModal .modal-card").classList.toggle("warn", kind === "warn");
  _confirmCb = onYes;
  $("#confirmModal").hidden = false;
}

async function openYaml(btn) {
  const id = state.browse.nodeId;
  const q = new URLSearchParams({ path: btn.dataset.path || "" });
  if (btn.dataset.stack) q.set("stack", btn.dataset.stack);
  $("#yamlTitle").textContent = btn.dataset.stack || btn.dataset.path || "";
  $("#yamlBody").textContent = t("common.loading") + "\u2026";
  $("#yamlModal").hidden = false;
  try {
    const res = await api(`/api/nodes/${id}/compose?${q.toString()}`);
    $("#yamlBody").textContent = res.content || "(empty)";
  } catch (e) {
    $("#yamlBody").textContent = `${t("compose.loadfail")}: ${e.message}`;
  }
}

async function saveSelection() {
  const id = state.browse.nodeId;
  if (!id) return;
  try {
    const res = await postJSON(`/api/nodes/${id}/selection`, { selection: state.browse.selection });
    state.selections[id] = res.selection || state.browse.selection;
    renderSourceBar();
    toast(t("browse.saved"));
    if ((res.mirror_pruned || 0) > 0) {
      toast(t("browse.mirror_pruned").replace("{n}", res.mirror_pruned), "ok");
    }
    if (res.warn_own_cfg) toast("⚠ " + t("browse.warn_own_cfg"), "err");
  } catch (e) { toast(e.message, "err"); }
}

/* ---------------- 装载 ---------------- */
async function loadConfig({ keepView = false } = {}) {
  const c = await api("/api/config");
  state.nodes = c.nodes || [];
  state.selections = c.selections || {};
  state.destination = c.destination || null;
  state.plan = c.plan || null;
    state.logLimit = c.log_limit;
    const bv = $("#brandVer");
    if (bv) bv.textContent = c.version ? "v" + c.version : "";
    state.notify = c.notify || null;
    state.notifyEnv = c.notify_env || {};
  state.lang = c.settings?.lang || "auto";
  state.theme = c.settings?.theme || "auto";
  syncToggles();
  applyTheme();
  applyI18n();
  renderNodes();
  if (!keepView || state.view === "browse") fillBrowseNodes();
  if (state.view === "dest") renderDestView();
  if (state.view === "plan") renderPlan();
  if (state.view === "notify") renderNotify();
}

function bindEvents() {
  wireNodeDrag();
  $("#addNodeBtn").addEventListener("click", () => showForm(null));
  $("#cancelNodeBtn").addEventListener("click", hideForm);
  $("#saveNodeBtn").addEventListener("click", async () => {
    const body = collectNodeBody();
    if (!body.name) { toast(t("form.required"), "err"); return; }
    busy($("#saveNodeBtn"), true);
    try {
      const editingId = state.editingId;   // hideForm 会清掉，先存
      let savedId = editingId || null;
      if (editingId) {
        await api(`/api/nodes/${editingId}`, {
          method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
        });
      } else {
        const res = await postJSON("/api/nodes", body);
        savedId = (res && res.node && res.node.id) || null;
      }
      hideForm();
      toast("OK");
      await loadConfig({ keepView: true });
      // 保存即自动连通测试（新增/修改都测，不等手动点）
      if (!savedId) {
        const nn = (state.nodes || []).find(n => n.name === body.name);
        savedId = (nn && nn.id) || null;
      }
      if (savedId) {
        toast(t("nodes.probing"));
        await probeNode(savedId, body.name);
      }
    } catch (e) { toast(e.message, "err"); }
    busy($("#saveNodeBtn"), false);
  });
  $$('input[name="ntype"]').forEach(r => r.addEventListener("change", syncFormVisibility));
  $("#f_auth").addEventListener("change", syncFormVisibility);

  $("#refreshBtn").addEventListener("click", loadBrowse);
  $("#expandAllBtn").addEventListener("click", () => {
    const d = state.browse.data; if (!d) return;
    (d.stacks || []).forEach(x => {
      state.stackOpen[x.name] = true;
      (x.containers || []).forEach(n => { state.containerOpen[n] = true; });
    });
    (d.standalone || []).forEach(n => { state.containerOpen[n] = true; });
    renderBrowse();
  });
  $("#collapseAllBtn").addEventListener("click", () => {
    state.stackOpen = {};
    state.containerOpen = {};
    renderBrowse();
  });
  $("#showStopped").addEventListener("change", () => { renderCollapsedView(); loadBrowse(); });
  $("#saveSelBtn").addEventListener("click", saveSelection);
  $("#yamlClose").addEventListener("click", () => { $("#yamlModal").hidden = true; });
  $("#yamlModal").addEventListener("click", ev => { if (ev.target.id === "yamlModal") $("#yamlModal").hidden = true; });
  document.addEventListener("keydown", ev => { if (ev.key === "Escape") $("#yamlModal").hidden = true; });
  $("#confirmNo").addEventListener("click", () => { $("#confirmModal").hidden = true; _confirmCb = null; });
  $("#confirmYes").addEventListener("click", () => {
    $("#confirmModal").hidden = true;
    const cb = _confirmCb; _confirmCb = null; if (cb) cb();
  });
  $("#confirmModal").addEventListener("click", ev => {
    if (ev.target.id === "confirmModal") { $("#confirmModal").hidden = true; _confirmCb = null; }
  });
  document.addEventListener("keydown", ev => { if (ev.key === "Escape") { $("#confirmModal").hidden = true; _confirmCb = null; } });
  document.addEventListener("click", ev => {
    if (!ev.target.closest("#statusPop") && !ev.target.closest(".status-dot")) hideStatusPop();
  });
  window.addEventListener("scroll", hideStatusPop, { passive: true });
  // 备份目的地（单例：连接先行 -> 认证 -> 路径）
  $$('input[name="dtype"]').forEach(r => r.addEventListener("change", onDestTypeChange));
  $$('input[name="rtransport"]').forEach(r => r.addEventListener("change", markDestDirty));
  ["d_fs", "d_remote", "d_username", "d_host", "d_port", "d_bhost", "d_bport",
   "d_user", "d_auth", "d_keypath", "d_keypaste", "d_password", "d_password2",
   "d_dhost", "d_dport", "d_dmodule", "d_duser", "d_dpw"].forEach(id => {
    const el = $("#" + id);
    if (el) { el.addEventListener("input", markDestDirty); el.addEventListener("change", markDestDirty); }
  });
  $("#d_connect").addEventListener("click", () => doProbeDest(false, true));
  $("#probeDestBtn").addEventListener("click", () => doProbeDest(true));   // 全量测试 + 自动写哨兵
  $("#saveDestBtn").addEventListener("click", async () => {
    const body = collectDestBody();
    if (!body.archive_path) { toast(t("form.required"), "err"); return; }
    busy($("#saveDestBtn"), true);
    try {
      const resp = await postJSON("/api/destinations", body);
      state.destination = resp;
      renderDestView();
      toast("OK");
      state.history = {};   // 目的地变更 -> 历史清单失效，下次进容器页重拉
      await doProbeDest(true, true);    // 保存即测试：全量检查 + 自动写哨兵 + 远程存储保持挂载
    } catch (e) { toast(e.message, "err"); }
    busy($("#saveDestBtn"), false);
  });
  $("#runBackupBtn").addEventListener("click", startBackupJob);
  const schSave = $("#schSave");
  if (schSave) schSave.addEventListener("click", async () => {
    const enabled = $("#schEnabled").checked;
    const time = $("#schTime").value || "05:00";
    if (!/^\d{2}:\d{2}$/.test(time)) { toast(t("plan.sch.badtime"), "err"); return; }
    try {
      const res = await postJSON("/api/plan/schedule", {
        enabled,
        preset: $("#schPreset").value,
        cron: cronFromPreset(),
        time,
        weekday: parseInt($("#schWeekday").value, 10),
        dom: parseInt($("#schDom").value, 10),
      });
      state.plan = res.plan || state.plan;
      renderPlan();
      toast(t("plan.sch.saved"), "ok");
    } catch (e) { toast(e.message, "err"); }
  });
  // 预设/时间/星期/日期变化 -> 实时刷新 cron 预览与下次执行
  ["schPreset", "schTime", "schWeekday", "schDom"].forEach(id => {
    const el = $("#" + id);
    if (el) el.addEventListener("change", syncSchControls);
  });
  const schEn = $("#schEnabled");
  if (schEn) schEn.addEventListener("change", syncSchControls);
  const retSave = $("#retSave");
  if (retSave) retSave.addEventListener("click", async () => {
    const days = parseInt($("#retDays").value, 10) || 0;
    try {
      const res = await postJSON("/api/plan/retention", { days });
      state.plan = res.plan || state.plan;
      renderPlan();
      toast(t("plan.sch.saved"), "ok");
    } catch (e) { toast(e.message, "err"); }
  });
  // ---------- 日志页 ----------
  const logQuery = $("#logQuery");
  if (logQuery) logQuery.addEventListener("click", () => { state.logs = { page: 1 }; queryLogs(); });
  const logRefresh = $("#logRefresh");
  if (logRefresh) logRefresh.addEventListener("click", () => queryLogs());
  ["logLevel", "logModule"].forEach(id => {
    const el = $("#" + id);
    if (el) el.addEventListener("change", () => { state.logs = { page: 1 }; queryLogs(); });
  });
  const logPrev = $("#logPrev");
  if (logPrev) logPrev.addEventListener("click", () => { state.logs.page = Math.max(1, (state.logs.page || 1) - 1); queryLogs(); });
  const logNext = $("#logNext");
  if (logNext) logNext.addEventListener("click", () => { state.logs.page = (state.logs.page || 1) + 1; queryLogs(); });
  const logLimitSave = $("#logLimitSave");
  if (logLimitSave) logLimitSave.addEventListener("click", async () => {
    const max = parseInt($("#logLimit").value, 10) || 2000;
    try {
      const res = await postJSON("/api/logs/limit", { max });
      state.logLimit = res.max;
      $("#logLimit").value = res.max;
      toast(t("log.limit_saved"), "ok");
    } catch (e) { toast(e.message, "err"); }
  });
  const nchannel = $$('input[name="nchannel"]');
  nchannel.forEach(r => r.addEventListener("change", () => renderNotify(true)));
  $$('input[name="nlang"]').forEach(r => r.addEventListener("change", () => renderNotify(true)));
  $$('input[name="nmode"]').forEach(r => r.addEventListener("change", () => renderNotify(true)));
  const notifySave = $("#notifySave");
  if (notifySave) notifySave.addEventListener("click", async () => {
    try {
      const res = await postJSON("/api/notify", collectNotifyBody());
      state.notify = res.notify || state.notify;
      state.notifyEnv = res.notify_env || state.notifyEnv;
      renderNotify();
      toast(t("notify.saved"), "ok");
    } catch (e) { toast(e.message, "err"); }
  });
  const notifyTest = $("#notifyTest");
  if (notifyTest) notifyTest.addEventListener("click", async () => {
    busy(notifyTest, true);
    try {
      await postJSON("/api/notify/test", collectNotifyBody());
      toast(t("notify.tested"), "ok");
    } catch (e) { toast(e.message, "err"); }
    busy(notifyTest, false);
  });
  // 日志页自动刷新：低频3s轮询（内容没变不重建），事件发生几秒内即可见
  setInterval(() => { if (state.view === "log") queryLogs(); }, 3000);
  let logClearArm = null;
  const logClear = $("#logClear");
  if (logClear) logClear.addEventListener("click", async () => {
    if (!logClearArm) {                     // 二次确认：3秒内再点一次才执行
      logClearArm = setTimeout(() => { logClearArm = null; logClear.textContent = t("log.clear"); }, 3000);
      logClear.textContent = t("log.confirm");
      return;
    }
    clearTimeout(logClearArm); logClearArm = null; logClear.textContent = t("log.clear");
    try {
      await postJSON("/api/logs/clear", {});
      toast(t("log.cleared"), "ok");
      state.logs = { page: 1 };
      queryLogs();
    } catch (e) { toast(e.message, "err"); }
  });
  $("#clearDestBtn").addEventListener("click", () => {
    askConfirm(t("nav.dest"), t("dest.clear_confirm"), "", async () => {
      try {
        await api("/api/destinations", { method: "DELETE" });
        state.destination = null;
        renderDestView();
        toast("OK");
      } catch (e) { toast(e.message, "err"); }
    });
  });
  // 路径文件浏览器
  $$(".fs-browse").forEach(b => b.addEventListener("click", () => openFsBrowser(b.dataset.target)));
  $("#fsClose").addEventListener("click", closeFsBrowser);
  $("#histClose").addEventListener("click", closeHist);
  $("#fsUp").addEventListener("click", fsGoUp);
  $("#fsRefresh").addEventListener("click", async () => {
    $("#fsBody").innerHTML = `<div class="empty" style="padding:16px"><span class="spin"></span>${esc(t("common.loading"))}</div>`;
    try { await loadFsEntries(fsState.abs || "/"); } catch (e) { toast(e.message, "err"); }
  });
  $("#fsPick").addEventListener("click", fsPick);
  $("#fsNew").addEventListener("click", async () => {
    const name = (window.prompt(t("fs.newfolder")) || "").trim();
    if (!name) return;
    if (name.includes("/") || name === "." || name === "..") { toast(t("fs.badname"), "err"); return; }
    const body = { path: fsState.abs || "/", name, kind: fsState.kind };
    if (fsState.kind === "ssh") body.ssh = fsState.ssh;
    if (fsState.kind === "daemon") {
      body.daemon = fsState.daemon;
      if (fsState.password) body.password = fsState.password;
    }
    if (state.destination && state.destination.id) body.id = state.destination.id;
    try {
      await postJSON("/api/fs/mkdir", body);
      await loadFsEntries(body.path);
    } catch (e) { toast(e.message, "err"); }
  });
  $("#fsModal").addEventListener("click", ev => { if (ev.target.id === "fsModal") closeFsBrowser(); });
  document.addEventListener("keydown", ev => { if (ev.key === "Escape") closeFsBrowser(); });
}

// ---------- 备份目的地（单例：一个目标存储节点，选协议即展示对应设置） ----------
function destTypeOfForm() { return $('input[name="dtype"]:checked').value; }
function syncDestForm() {
  const root = $("#destForm");
  const type = destTypeOfForm();
  $$(".type-fields", root).forEach(el =>
    setFieldVisible(el, el.classList.contains("only-" + type)
      || (type === "ssh" && el.classList.contains("only-rsync"))));
  // 纯 SSH 是一级类型：复用 rsync 字段块，但隐藏"传输方式"选择（它本身就是传输方式）
  const rtPick = $(".rt-pick", root);
  if (rtPick) rtPick.hidden = type !== "rsync";
  // rsync 类型下两通道：rsync·SSH / rsync 服务（daemon）
  const transport = type === "ssh" ? "ssh" : (($('input[name="rtransport"]:checked') || {}).value || "rsync_ssh");
  // rsync·SSH 与纯 SSH 共用 SSH 字段组（only-t-ssh）
  const tCls = transport === "rsync_ssh" ? "ssh" : transport;
  $$(".rt-fields", root).forEach(el =>
    setFieldVisible(el, (type === "rsync" || type === "ssh") && el.classList.contains("only-t-" + tCls)));
  const auth = $("#d_auth").value;
  $$(".only-key_path, .only-key_paste, .only-password", root).forEach(el =>
    setFieldVisible(el, (type === "rsync" || type === "ssh") && tCls === "ssh" && el.classList.contains("only-" + auth)));
  const fs = $("#d_fs").value;
  $$(".only-cifs", root).forEach(el => setFieldVisible(el, fs === "cifs"));
  // 认证列：本地路径无需连接
  setFieldVisible($("#destColAuth"), type !== "local_path");
  // 认证列隐藏时网格切两列，避免最宽的第三轨留空（右侧空背景区域的根因）
  $("#destCols").classList.toggle("two", type === "local_path");   // 仅本地路径隐藏认证列 -> 两列
  // 连接按钮状态
  const cbtn = $("#d_connect");
  if (cbtn) {
    cbtn.textContent = state.destConnected ? t("dest.connected") : t("dest.connect");
    cbtn.classList.toggle("primary", !!state.destConnected);
    cbtn.disabled = false;
  }
  // 路径语义对齐：local_mount = share 内相对路径；其余 = 绝对路径（mirror 已固定 /opt/mirror，前台只留 archive）
  const arcIn = $("#d_archive");
  if (arcIn) arcIn.placeholder = type === "local_mount" ? "archive" : "/backup/archive";
  // 路径浏览闸门：仅「远程存储」需要先挂载（物理前置）；
  // rsync 用表单实时参数即可浏览（连接失败会在弹窗里给出明确错误），不设闸
  const needConnect = type === "local_mount";
  $$("#destForm .fs-browse").forEach(b => {
    const gated = b.dataset.target === "d_archive";
    b.disabled = gated && needConnect && !state.destConnected;
  });
}
function onDestTypeChange() {
  // 三类 mirror/archive 语义不同（本地绝对 / share 内相对 / 目标机绝对）：按类型隔离输入值
  const prev = state.destPathsCur;
  if (prev) state.destPaths[prev] = { arc: $("#d_archive").value };
  const next = destTypeOfForm();
  const slot = state.destPaths[next];
  $("#d_archive").value = slot ? slot.arc : "";
  state.destPathsCur = next;
  markDestDirty();
  // 切离远程存储：卸掉固定挂载点（本地/其他类型不需要挂载；未挂载时服务端无操作）
  if (next !== "local_mount") {
    postJSON("/api/destinations/disconnect").catch(() => {});
  }
}
function markDestDirty() {
  // 连接参数变化 -> 连接失效，重新建立后才可浏览
  state.destConnected = false;
  syncDestForm();
}
function fillDestForm() {
  const d = state.destination;
  const rawType = d ? d.type : "local_path";
  // legacy {type:rsync, transport:ssh} = 纯 SSH 目的地 -> 按一级类型"纯 SSH"显示
  const legacySsh = rawType === "rsync" && !d.daemon && (d.transport || "ssh") === "ssh";
  const isRsync = rawType === "rsync" || rawType === "rsync_ssh";
  const type = legacySsh ? "ssh" : (isRsync ? "rsync" : rawType);
  $(`input[name="dtype"][value="${type}"]`).checked = true;
  $("#d_name").value = (d && d.name) || "";
  $("#d_archive").value = (d && d.archive_path) || "";
  const m = (d && d.type === "local_mount") ? d : {};
  $("#d_fs").value = m.fstype || "cifs";
  $("#d_remote").value = m.remote || "";
  $("#d_username").value = m.username || "";
  $("#d_password").value = "";
  const tr = isRsync ? (d.transport || (d.daemon ? "daemon" : "ssh")) : "ssh";
  const trRadio = $(`input[name="rtransport"][value="${tr}"]`);
  if (trRadio) trRadio.checked = true;
  else {
    const def = $('input[name="rtransport"][value="rsync_ssh"]');
    if (def) def.checked = true;
  }
  const dae = (isRsync && tr === "daemon" && d.daemon) ? d.daemon : {};
  $("#d_dhost").value = dae.host || "";
  $("#d_dport").value = dae.port || 873;
  $("#d_dmodule").value = dae.module || "";
  $("#d_duser").value = dae.user || "root";
  $("#d_dpw").value = "";
  const ssh = ((isRsync || rawType === "ssh") && tr === "ssh" && d.ssh) || {};
  $("#d_host").value = ssh.primary_host || "";
  $("#d_port").value = ssh.primary_port || 22;
  $("#d_bhost").value = ssh.backup_host || "";
  $("#d_bport").value = ssh.backup_port || "";
  $("#d_user").value = ssh.user || "root";
  $("#d_auth").value = ssh.auth_type || "key_path";
  $("#d_keypath").value = ssh.key_path || "";
  $("#d_keypaste").value = "";
  $("#d_password2").value = "";
  const sec = (d && d.secrets) || {};
  $("#d_password").placeholder = (type === "local_mount" ? sec.mount_password : sec.password)
    ? t("form.pw_keep") : t("dest.password");
  $("#d_password2").placeholder = sec.password ? t("form.pw_keep") : t("dest.password");
  $("#d_keypaste").placeholder = sec.key_paste ? t("form.key_keep") : t("form.key_paste");
  $("#d_dpw").placeholder = (isRsync && tr === "daemon" && sec.mount_password)
    ? t("form.pw_keep") : t("dest.password");
  $("#probeResult").hidden = true;
  state.destConnected = false;
  state.destPaths = {};
  state.destPaths[type] = { arc: $("#d_archive").value };
  state.destPathsCur = type;
  syncDestForm();
}
function renderDestStatus() {
  const el = $("#destStatus");
  if (!el) return;
  const d = state.destination;
  if (!d) {
    el.innerHTML = `<span class="ds-badge ds-none">${esc(t("dest.status.unsaved"))}</span>`;
    return;
  }
  const h = d.health || {};
  const cls = h.ok === true ? "ds-ok" : h.ok === false ? "ds-fail" : "ds-none";
  const txt = h.ok === true ? t("probe.ok") : h.ok === false ? t("probe.fail") : t("dest.status.saved");
  el.innerHTML = `<span class="ds-badge ${cls}">${esc(txt)}</span>`
    + (h.checked_at ? `<span class="ds-time">${esc(h.checked_at)}</span>` : "");
}
function renderDestView() { fillDestForm(); renderDestStatus(); }
function collectDestBody() {
  const type = destTypeOfForm();
  const body = {
    name: $("#d_name").value.trim() || "默认目的地",
    type,
    archive_path: $("#d_archive").value.trim(),
  };
  if (type === "local_mount") {
    body.fstype = $("#d_fs").value;
    body.remote = $("#d_remote").value.trim();
    body.username = $("#d_username").value.trim();
    if ($("#d_password").value) body.password = $("#d_password").value;
  } else {
    const transport = type === "ssh" ? "ssh" : (($('input[name="rtransport"]:checked') || {}).value || "rsync_ssh");
    body.transport = transport;
    if (transport === "daemon") {
      body.daemon = {
        host: $("#d_dhost").value.trim(),
        port: $("#d_dport").value.trim() || "873",
        module: $("#d_dmodule").value.trim(),
        user: $("#d_duser").value.trim() || "root",
      };
      if ($("#d_dpw").value) body.daemon.password = $("#d_dpw").value;
    } else {
      body.ssh = {
        primary_host: $("#d_host").value.trim(),
        primary_port: +$("#d_port").value || 22,
        backup_host: $("#d_bhost").value.trim(),
        backup_port: $("#d_bport").value ? +$("#d_bport").value : "",
        user: $("#d_user").value.trim() || "root",
        auth_type: $("#d_auth").value,
        key_path: $("#d_keypath").value.trim(),
      };
      if ($("#d_keypaste").value.trim()) body.ssh.key_paste = $("#d_keypaste").value.trim();
      if ($("#d_password2").value) body.ssh.password = $("#d_password2").value;
    }
  }
  return body;
}
function renderProbeResult(res) {
  const el = $("#probeResult");
  el.hidden = false;
  const labels = {
    reach: "dest.c.reach", mount: "dest.c.mount", sentinel: "dest.c.sentinel",
    write: "dest.c.write", initialized: "dest.c.initialized",
    rsync: "dest.c.rsync_ver", server_mode: "dest.c.server_mode",
  };
  const rows = Object.entries(res.checks || {}).map(([k, v]) => {
    let disp, cls;
    if (k === "initialized") { disp = t("dest.inited"); cls = "ok"; }
    else if (v === true) { disp = "\u2713"; cls = "ok"; }
    else if (v === false) { disp = "\u2717"; cls = "bad"; }
    else if (v === null) { disp = t("dest.sentinel_missing"); cls = "warn"; }
    else if (typeof v === "string" && v.charAt(0) === "!") { disp = v.slice(1); cls = "warn"; }
    else { disp = String(v); cls = "ok"; }
    const labelKey = labels[k] || k;
    return `<div class="pr-row"><span class="pr-k">${esc(t(labelKey))}</span><span class="pr-v ${cls}">${esc(disp)}</span></div>`;
  }).join("");
  const errs = (res.errors || []).map(e => `<div class="pr-err">${esc(e)}</div>`).join("");
  // 哨兵写入已自动化（幂等：缺才写），无需手动按钮
  el.innerHTML = `<div class="pr-title">${esc(t("dest.probe_result"))}</div>${rows}${errs}`;
}
async function doProbeDest(init, connect) {
  const body = { destination: collectDestBody(), init: !!init, connect: !!connect };
  if (state.destination && state.destination.id) body.id = state.destination.id;
  const btn = connect ? $("#d_connect") : $("#probeDestBtn");
  busy(btn, true);
  try {
    const res = await postJSON("/api/destinations/probe", body);
    renderProbeResult(res);
    if (connect) { state.destConnected = !!res.ok; syncDestForm(); }
    if (body.id && res.health_saved && state.destination) {
      state.destination.health = {
        ok: res.ok, checked_at: new Date().toISOString().slice(0, 19).replace("T", " "),
        errors: res.errors, checks: res.checks,
      };
      renderDestStatus();
    }
    if (!init) toast(res.ok ? t("probe.ok") : t("probe.fail"), res.ok ? "ok" : "err");
  } catch (e) {
    renderProbeResult({ ok: false, checks: {}, errors: [e.message] });
  } finally {
    busy(btn, false);
  }
}

// ---------- 路径文件浏览器（本地容器文件系统 / rsync_ssh 目标机） ----------
const fsState = { inputId: null, kind: "local", ssh: null, daemon: null, password: null, path: "/", rel: false, abs: "/" };
function fsDisplay(abs) {
  // rel 模式：/mnt/remote/source -> /source（呈现远端绝对路径观感，不暴露容器挂载点）
  if (!fsState.rel) return abs;
  return "/" + abs.replace(/^\/mnt\/remote\/?/, "").replace(/^\/+/, "");
}
async function loadFsEntries(path) {
  fsState.abs = path;
  const body = { path, kind: fsState.kind };
  if (fsState.kind === "ssh") body.ssh = fsState.ssh;
  if (fsState.kind === "daemon") {
    body.daemon = fsState.daemon;
    if (fsState.password) body.password = fsState.password;
  }
  if (state.destination && state.destination.id) body.id = state.destination.id;
  const res = await postJSON("/api/fs/list", body);
  renderFsList(res);
}
function renderFsList(res) {
  const abs = res.path || "/";
  fsState.abs = abs;
  $("#fsPath").textContent = fsDisplay(abs);
  // 根部禁用「上级」：rel 模式钳制在 /mnt/remote，其余钳制在 /
  $("#fsUp").disabled = fsState.rel ? abs === "/mnt/remote" : abs === "/";
  const dirs = res.entries || [];
  $("#fsBody").innerHTML = dirs.length
    ? dirs.map(d => `<div class="fs-row" data-name="${esc(d)}">&#128193; ${esc(d)}</div>`).join("")
    : `<div class="empty" style="padding:16px">${esc(t("fs.empty"))}</div>`;
  $$("#fsBody .fs-row").forEach(r => r.addEventListener("click", () => {
    const base = abs.replace(/\/+$/, "");
    loadFsEntries(base + "/" + r.dataset.name);
  }));
}
function openFsBrowser(inputId) {
  fsState.inputId = inputId;
  const type = destTypeOfForm();
  fsState.rel = false;
  if (type === "rsync" || type === "ssh") {
    const body = collectDestBody();
    fsState.kind = body.transport === "daemon" ? "daemon" : "ssh";
    fsState.ssh = body.ssh || null;
    fsState.daemon = body.daemon || null;
    fsState.password = (body.daemon && body.daemon.password) || null;
  } else {
    fsState.kind = "local";
    fsState.ssh = null;
    fsState.daemon = null;
    fsState.password = null;
  }
  let start;
  if (type === "local_mount") {
    // 挂载点固定 /mnt/remote：浏览的是远端 share 内容，回填时转为 share 内相对路径
    fsState.rel = true;
    const val = ($("#" + inputId).value || "").trim().replace(/^\/+/, "");
    start = "/mnt/remote" + (val ? "/" + val : "");
  } else {
    start = ($("#" + inputId).value || "/").trim();
    if (!start.startsWith("/")) start = "/" + start;
  }
  fsState.path = start;
  fsState.abs = start;
  $("#fsModal").hidden = false;
  $("#fsBody").innerHTML = `<div class="empty" style="padding:16px"><span class="spin"></span>${esc(t("common.loading"))}</div>`;
  $("#fsPath").textContent = fsDisplay(start);
  loadFsEntries(start).catch(e => {
    $("#fsBody").innerHTML = `<div class="pr-err" style="padding:12px">${esc(e.message)}</div>`;
  });
}
function closeFsBrowser() { $("#fsModal").hidden = true; }
function closeHist() { $("#histModal").hidden = true; }
async function fsGoUp() {
  const cur = fsState.abs || "/";
  const root = fsState.rel ? "/mnt/remote" : "/";
  if (cur === root) return;   // 根部钳制：rel 模式不出挂载点
  const parent = cur.replace(/\/[^/]+\/?$/, "") || "/";
  $("#fsBody").innerHTML = `<div class="empty" style="padding:16px"><span class="spin"></span>${esc(t("common.loading"))}</div>`;
  try { await loadFsEntries(parent); } catch (e) { toast(e.message, "err"); }
}
function fsPick() {
  const input = $("#" + fsState.inputId);
  if (input) {
    let v = $("#fsPath").textContent || "/";
    if (fsState.rel) v = v.replace(/^\/mnt\/remote\/?/, "") || "/";
    input.value = v;
  }
  closeFsBrowser();
}

// ---------- 计划页（手动执行 v0：ssh→mirror 增量 / portainer·socket→archive tar 快照） ----------
function planLineHtml(r) {
  const mark = r.status === "ok" ? "\u2713" : r.status === "fail" ? "\u2717" : "\u25cb";
  // 类型标签（取代 archive）：只用非状态色（蓝/青/灰蓝/紫），绝不碰红绿琥珀（那是状态语义）
  const TYPE_TAGS = { compose: ["compose", "tcompose"], volume: ["volume", "tvol"],
                      folder: ["folder", "tfolder"], dump: ["db", "tdb"] };
  const tm = TYPE_TAGS[r.type];
  const typeTag = tm ? `<span class="tag plane ${tm[1]}">${tm[0]}</span>` : "";
  const nodePre = r.node ? `<span class="run-node">${esc(r.node)} / </span>` : "";
  // 结果行 code 优先（可翻译），无 code 回落原文
  const rk = r.code ? "res." + r.code : "";
  const rTxt = rk && t(rk) !== rk ? tf(t(rk), r.args || {}) : null;
  const errDisp = rTxt || r.error || "";
  const noteDisp = (r.code === "repaired" && rTxt) ? rTxt : (r.note || "");
  // 健康跳过：带标记，或原因文本即"远端存档仍在"（兼容 up_to_date 标记出现前的旧记录）
  const uptodate = r.status === "skip"
    && (r.up_to_date || r.code === "uptodate" || (r.error || "").indexOf("远端存档仍在") !== -1);
  return `<div class="pr-row run-${esc(r.status)}${uptodate ? " run-uptodate" : ""}">
    <span class="run-mark">${mark}</span>${typeTag}
    <span class="run-task">${nodePre}${esc(r.task)}</span>
    ${errDisp ? `<span class="run-err">${esc(errDisp)}</span>` : ""}
    ${noteDisp ? `<span class="run-note">${esc(noteDisp)}</span>` : ""}
  </div>`;
}
// ---------- crond 表达式（与后端 _cron_match 同语义） ----------
function cronFieldHit(f, val, lo) {
  for (const part of String(f).split(",")) {
    const p = part.trim();
    if (p === "*") return true;
    try {
      if (p.includes("/")) {
        const [base, stepS] = p.split("/");
        const step = parseInt(stepS, 10);
        if (!step) continue;
        if (base === "*") { if ((val - lo) % step === 0) return true; }
        else if (base.includes("-")) {
          const [a, b] = base.split("-").map(Number);
          if (a <= val && val <= b && (val - a) % step === 0) return true;
        } else if (parseInt(base, 10) === val) return true;
      } else if (p.includes("-")) {
        const [a, b] = p.split("-").map(Number);
        if (a <= val && val <= b) return true;
      } else if (parseInt(p, 10) === val) return true;
    } catch (e) { /* 忽略非法片段 */ }
  }
  return false;
}
function cronHit(cron, d) {
  const f = String(cron || "").trim().split(/\s+/);
  if (f.length !== 5) return false;
  if (!cronFieldHit(f[0], d.getMinutes(), 0)) return false;
  if (!cronFieldHit(f[1], d.getHours(), 0)) return false;
  if (!cronFieldHit(f[3], d.getMonth() + 1, 1)) return false;
  const domAny = f[2] === "*", dowAny = f[4] === "*";
  const domHit = cronFieldHit(f[2], d.getDate(), 1);
  const dowHit = cronFieldHit(f[4], d.getDay(), 0);   // JS: 周日=0，与 cron 一致
  if (domAny && dowAny) return true;
  if (!domAny && !dowAny) return domHit || dowHit;
  return domAny ? dowHit : domHit;
}
function nextCronRun(cron, from) {
  const n = new Date((from || new Date()).getTime());
  n.setSeconds(0, 0);
  n.setMinutes(n.getMinutes() + 1);
  for (let i = 0; i < 366 * 24 * 60; i++) {   // 不跨年：最多扫一年
    if (cronHit(cron, n)) return n;
    n.setMinutes(n.getMinutes() + 1);
  }
  return null;
}
function cronFromPreset() {
  const preset = $("#schPreset").value;
  const hm = ($("#schTime").value || "05:00").split(":");
  const mm = parseInt(hm[1], 10) || 0;
  const hh = parseInt(hm[0], 10) || 0;
  const wd = $("#schWeekday").value || "1";
  const dom = Math.min(Math.max(parseInt($("#schDom").value, 10) || 1, 1), 31);
  if (preset === "every15") return "*/15 * * * *";
  if (preset === "every30") return "*/30 * * * *";
  if (preset === "hourly") return `${mm} * * * *`;
  if (preset === "weekly") return `${mm} ${hh} * * ${wd}`;
  if (preset === "monthly") return `${mm} ${hh} ${dom} * *`;
  return `${mm} ${hh} * * *`;                    // daily
}
function syncSchControls() {
  const preset = $("#schPreset").value;
  const timed = preset === "daily" || preset === "weekly" || preset === "monthly";
  $("#schTimeWrap").hidden = !timed;
  $("#schWeekWrap").hidden = preset !== "weekly";
  $("#schDomWrap").hidden = preset !== "monthly";
  const cron = cronFromPreset();
  $("#schCron").textContent = cron;
  const nextEl = $("#schNext");
  if (nextEl) {
    if ($("#schEnabled").checked) {
      const n = nextCronRun(cron, new Date());
      if (n) {
        const pad = x => String(x).padStart(2, "0");
        nextEl.textContent = t("plan.sch.next")
          .replace("{t}", `${n.getFullYear()}-${pad(n.getMonth() + 1)}-${pad(n.getDate())} ${pad(n.getHours())}:${pad(n.getMinutes())}`);
      } else nextEl.textContent = t("plan.sch.off");
    } else nextEl.textContent = t("plan.sch.off");
  }
}
function scheduledNextText() {
  const sch = state.plan && state.plan.schedule;
  if (!sch || !sch.enabled) return t("st.noplan");
  const n = nextCronRun(sch.cron || "0 5 * * *", new Date());
  if (!n) return t("st.noplan");
  const pad = x => String(x).padStart(2, "0");
  return `${n.getFullYear()}-${pad(n.getMonth() + 1)}-${pad(n.getDate())} ${pad(n.getHours())}:${pad(n.getMinutes())}`;
}
let _logSig = "";
// 模块标签：新行为 code（backup/plan/dest/sys），历史行为中文原名
function modLabel(m) {
  if (!m) return "";
  const k = "log.m." + m;
  return (t(k) !== k) ? t(k) : m;
}
async function queryLogs() {
  if (state._logBusy) return;              // 防重入：轮询与手动刷新不叠请求
  state._logBusy = true;
  state.logs = state.logs || { page: 1 };
  const L = state.logs;
  const p = new URLSearchParams();
  const lv = $("#logLevel").value, md = $("#logModule").value;
  const q = $("#logQ").value.trim(), fr = $("#logFrom").value, to = $("#logTo").value;
  if (lv) p.set("level", lv);
  if (md) p.set("module", md);
  if (q) p.set("q", q);
  if (fr) p.set("from", fr);
  if (to) p.set("to", to);
  p.set("page", L.page || 1);
  p.set("page_size", 50);
  try {
    const _list0 = $("#logList");
    if (_list0 && !_list0.children.length) {
      _list0.innerHTML = `<div class="empty" style="padding:18px">${esc(t("common.loading"))}…</div>`;
    }
    const res = await api("/api/logs?" + p.toString());
    L.total = res.total || 0;
    L.pages = Math.max(1, Math.ceil((res.total || 0) / (res.page_size || 50)));
    L.page = res.page || 1;
    const list = $("#logList");
    const items = res.items || [];
    // 内容没变就不重建（3s轮询下保滚动位置/防闪烁）
    // 语言也进签名：切换语言必须重绘（否则 code 渲染仍是旧语言）
    const sig = [langResolved(), L.page, lv, md, q, fr, to, res.total,
      items.length ? items[0].t + "|" + items[0].msg + "|" + items[items.length - 1].t : ""].join("#");
    if (sig === _logSig && list.children.length) return;
    _logSig = sig;
    const _keepScroll = list.scrollTop;
    list.innerHTML = items.length ? items.map(e => {
      const lv = e.level || "info";
      const cls = lv === "error" ? "lv-error" : lv === "warn" ? "lv-warn" : "lv-info";
      const time = String(e.t || "").replace("T", " ").replace(/([+-]\d{2}:\d{2}|Z)$/, "");
      // 结构化日志：有 code 且当前语言存在该键 -> 按语言渲染；否则回落写入时文本
      const k = e.code ? "logc." + e.code : "";
      const txt = k && t(k) !== k ? tf(t(k), e.args || {}) : (e.msg || "");
      return `<div class="log-row"><span class="log-t">${esc(time)}</span>`
        + `<span class="lv ${cls}">${esc(lv)}</span>`
        + `<span class="tag log-m">${esc(modLabel(e.module))}</span>`
        + `<span class="log-msg">${esc(txt)}</span></div>`;
    }).join("") : `<div class="empty" style="padding:18px">${esc(t("log.empty"))}</div>`;
    list.scrollTop = _keepScroll;
    $("#logPageInfo").textContent = `${L.total} · ${L.page}/${L.pages}`;
    $("#logPrev").disabled = L.page <= 1;
    $("#logNext").disabled = L.page >= L.pages;
  } catch (e) {
    $("#logList").innerHTML = `<div class="pr-err" style="padding:12px">${esc(e.message)}</div>`;
  } finally {
    state._logBusy = false;
  }
}
function collectNotifyBody() {
  const channel = ($('input[name="nchannel"]:checked') || {}).value || "none";
  const mode = ($('input[name="nmode"]:checked') || {}).value || "fail_only";
  const body = { channel, mode };
  const langPick = $('input[name="nlang"]:checked');
  if (langPick && langPick.value) body.notify_lang = langPick.value;
  if (channel === "email") {
    body.email = {
      host: $("#n_host").value.trim(), port: $("#n_port").value.trim(),
      user: $("#n_user").value.trim(), from: $("#n_from").value.trim(),
      to: $("#n_to").value.trim(), ssl: $("#n_ssl").checked,
    };
    if ($("#n_password").value) body.email.password = $("#n_password").value;
  } else if (channel === "dingtalk") {
    body.dingtalk = { webhook: $("#n_webhook").value.trim() };
    if ($("#n_secret").value) body.dingtalk.secret = $("#n_secret").value;
  }
  return body;
}
function renderNotify(keepChecked) {
  const n = state.notify || {};
  const env = state.notifyEnv || {};
  // env 优先：有 env 通道参数时以 env 裁决为准（邮件/钉钉双设 -> env_info 邮件优先），
  // 高亮该选中项（type-box 的 checked 高亮与目的地同款）并锁定系统内单选
  const envCh = (env.channel && env.channel !== "none") ? env.channel : null;
  // keepChecked=true 来自用户点击：读当前选中作为“查看视图”，绝不能拨回存储值
  //（否则 change 里刚点的选项被当场改回 -> 点击永远无效，这正是“点不了”的根因）
  const ch = keepChecked
    ? (($('input[name="nchannel"]:checked') || {}).value || "none")
    : (envCh || n.channel || "none");
  const md = keepChecked
    ? (($('input[name="nmode"]:checked') || {}).value || "fail_only")
    : (env.mode || n.mode || "fail_only");
  $$('input[name="nchannel"]').forEach(r => { r.disabled = false; });
  const chEnv = $("#chEnv");
  if (chEnv) {
    chEnv.hidden = !envCh;
    if (envCh) chEnv.textContent = t("notify.env_chosen").replace("{c}", t("notify.c." + envCh));
  }
  // 生效项锁定标记：env 决定的通道/时机 -> 选择卡琥珀虚框 + env 徽标（仍可点开查看设置项）
  $$('input[name="nchannel"]').forEach(r => {
    const opt = r.closest(".type-opt");
    if (opt) opt.classList.toggle("env-choice", !!envCh && r.value === envCh);
  });
  const envMode = env.mode || null;
  $$('input[name="nmode"]').forEach(r => {
    const opt = r.closest(".type-opt");
    if (opt) opt.classList.toggle("env-choice", !!envMode && r.value === envMode);
  });
  if (!keepChecked) {
    const chR = $(`input[name="nchannel"][value="${ch}"]`);
    if (chR) chR.checked = true;
    const mdR = $(`input[name="nmode"][value="${md}"]`);
    if (mdR) mdR.checked = true;
  }
  $("#emailFields").hidden = ch !== "email";
  $("#dingFields").hidden = ch !== "dingtalk";
  const hint = $("#nChannelHint");
  if (hint) hint.hidden = ch !== "none";
  // env 透传优先：对应通道的系统内设置整体灰显
  $("#emailEnv").hidden = !env.email;
  $("#dingEnv").hidden = !env.dingtalk;
  $$("#emailFields input").forEach(i => { i.disabled = !!env.email; });
  $$("#dingFields input").forEach(i => { i.disabled = !!env.dingtalk; });
  const e = n.email || {};
  const d = n.dingtalk || {};
  const ef = (env.fields || {}).email || {};
  const df = (env.fields || {}).dingtalk || {};
  // 逐字段 env 优先：有 env -> 显示 env 值且灰显禁改；无 env -> 系统内值可编辑
  // 锁定显性化：琥珀虚框+env徽标+悬停显示来源变量名（值保持可读，灰的是“不可改”）
  const markLock = (el, envKey) => {
    const lab = el && el.closest ? el.closest("label") : null;
    if (lab) lab.classList.toggle("env-locked", !!envKey);
    if (el) el.title = envKey ? "环境变量 " + envKey : "";
  };
  const setF = (id, envVal, stored, envKey) => {
    const el = $(id);
    if (!el) return;
    if (envVal != null && envVal !== "") {
      el.value = envVal;
      el.disabled = true;
      markLock(el, envKey);
    } else {
      el.value = stored == null ? "" : stored;
      el.disabled = false;
      markLock(el, null);
    }
  };
  setF("#n_host", ef.host, e.host, "NOTIFY_EMAIL_HOST");
  setF("#n_port", ef.port, e.port, "NOTIFY_EMAIL_PORT");
  setF("#n_user", ef.user, e.user, "NOTIFY_EMAIL_USER");
  setF("#n_from", ef.from, e.from, "NOTIFY_EMAIL_FROM");
  setF("#n_to", ef.to, e.to, "NOTIFY_EMAIL_TO");
  setF("#n_webhook", df.webhook, d.webhook, "NOTIFY_DINGTALK_WEBHOOK");
  const sslEl = $("#n_ssl");
  if (ef.ssl != null && ef.ssl !== "") {
    sslEl.checked = !(ef.ssl === "0" || ef.ssl === "false");
    sslEl.disabled = true;
    markLock(sslEl, "NOTIFY_EMAIL_SSL");
  } else {
    sslEl.checked = e.ssl !== false;
    sslEl.disabled = false;
    markLock(sslEl, null);
  }
  const pw = $("#n_password");
  pw.value = "";
  if (ef.password_set) {
    pw.disabled = true;
    pw.placeholder = t("notify.env_set");
    markLock(pw, "NOTIFY_EMAIL_PASSWORD");
  } else {
    pw.disabled = false;
    pw.placeholder = e.has_password ? t("form.pw_keep") : t("dest.password");
    markLock(pw, null);
  }
  // 通知语言：胶囊单选（未设默认英语）；NOTIFY_LANG 存在时锁定并高亮为生效项
  const langEnv = ((env.fields || {}).notify_lang || "");
  // keepChecked=用户刚点击：以当前选中为准，绝不回弹到存储值
  const langCur = keepChecked ? (($('input[name="nlang"]:checked') || {}).value || "") : "";
  const langVal = langEnv || langCur || n.notify_lang || n.lang || "en-US";
  const langBadge = $("#langEnv");
  if (langBadge) {
    langBadge.hidden = !langEnv;
    if (langEnv) {
      langBadge.textContent = t("notify.env_lang").replace("{c}", langEnv) + " · NOTIFY_LANG";
    }
  }
  $$('input[name="nlang"]').forEach(r => {
    r.checked = r.value === langVal;
    r.disabled = !!langEnv;
    const opt = r.closest(".type-opt");
    // 只标记“生效项”（值相等的那个），不能两个都亮
    if (opt) opt.classList.toggle("env-choice", !!langEnv && r.value === langVal);
  });
  const sec = $("#n_secret");
  sec.value = "";
  if (df.secret_set) {
    sec.disabled = true;
    sec.placeholder = t("notify.env_set");
    markLock(sec, "NOTIFY_DINGTALK_SECRET");
  } else {
    sec.disabled = false;
    sec.placeholder = d.has_secret ? t("form.pw_keep") : t("dest.password");
    markLock(sec, null);
  }
}
function renderSchedule() {
  const p = state.plan || {};
  const sch = p.schedule || {};
  const en = $("#schEnabled"), tm = $("#schTime");
  if (!en || !tm) return;
  en.checked = !!sch.enabled;
  if (/^\d{2}:\d{2}$/.test(sch.time || "")) tm.value = sch.time;
  if (sch.weekday != null) $("#schWeekday").value = String(sch.weekday);
  if (sch.dom != null) $("#schDom").value = String(sch.dom);
  // 预设还原：优先 preset；否则由 cron 反推
  let preset = sch.preset;
  if (!preset && sch.cron) {
    const c = sch.cron.trim().split(/\s+/);
    if (c.length === 5) {
      if (c[0] === "*/15" && c[1] === "*") preset = "every15";
      else if (c[0] === "*/30" && c[1] === "*") preset = "every30";
      else if (c[0].includes("/") && c[1] === "*") preset = "hourly";
      else if (c[4] !== "*") preset = "weekly";
      else if (c[2] !== "*") preset = "monthly";
      else preset = "daily";
    }
  }
  $("#schPreset").value = preset || "daily";
  syncSchControls();
  const ret = $("#retDays"), retHint = $("#retHint");
  if (ret) ret.value = p.retention_days != null ? p.retention_days : "";
  if (retHint) {
    const d = state.destination;
    retHint.textContent = (d && (d.transport === "daemon" || d.daemon)) ? t("plan.ret.unsupported") : "";
  }
}
async function renderPlan() {
  renderSchedule();
  // 有任务在跑（可能是另一个浏览器发起的）→ 卡片切到实时进度视图
  try {
    const j = await api("/api/backup/progress");
    if (j && j.status === "running") {
      renderRunProgress(j);
      pollRun();
      return;
    }
  } catch (e) { /* 进度不可达：照常渲染执行记录 */ }
  const el = $("#lastRunCard");
  if (!el) return;
  delete el.dataset.runSig;   // 回到记录态：清签名，下次执行从头渲染
  renderLastManual();         // 单组/单任务手动执行卡：独立显示在完整报告上方
  const rec = state.plan && state.plan.last_run;
  if (!rec) {
    el.innerHTML = `<div class="dest-col-title">${esc(t("plan.last"))}</div>
      <div class="empty-hint">${esc(t("plan.none"))}</div>`;
    return;
  }
  const lines = (rec.results || []).map(planLineHtml).join("");
  const sum = t("plan.summary")
    .replace("{a}", rec.ok).replace("{b}", rec.fail).replace("{c}", rec.skip);
  const prunedNote =
    (rec.pruned && rec.pruned.removed > 0
      ? " · " + esc(t("plan.pruned").replace("{n}", rec.pruned.removed)) : "")
    + (rec.mirror_pruned > 0
      ? " · " + esc(t("plan.mirror_pruned").replace("{n}", rec.mirror_pruned)) : "")
    // 手动终止：明示终止与未执行数量
    + (rec.canceled ? " · " + esc(t("plan.canceled")) : "")
    + (rec.canceled && rec.not_run > 0
      ? " · " + esc(t("plan.not_run").replace("{n}", rec.not_run)) : "");
  el.innerHTML = `<div class="dest-col-title">${esc(t("plan.last"))} · ${esc(rec.at)} · ${esc(sum)} · ${esc(t("plan.duration").replace("{s}", fmtDur(rec.duration_s)))}${prunedNote}</div>
    <div class="run-list">${lines || `<div class="empty-hint">${esc(t("plan.none"))}</div>`}</div>`;
}

// 单组/单任务手动执行记录（plan.last_manual）：显示在完整报告上方，
// 与 last_run（完整手动/计划报告）互不覆盖
function renderLastManual() {
  const mEl = $("#lastManualCard");
  if (!mEl) return;
  const m = state.plan && state.plan.last_manual;
  if (!m) { mEl.hidden = true; mEl.innerHTML = ""; return; }
  mEl.hidden = false;
  const sum = t("plan.summary")
    .replace("{a}", m.ok).replace("{b}", m.fail).replace("{c}", m.skip);
  const note = (m.canceled ? " · " + esc(t("plan.canceled")) : "")
    + (m.canceled && m.not_run > 0
      ? " · " + esc(t("plan.not_run").replace("{n}", m.not_run)) : "");
  const lines = (m.results || []).map(planLineHtml).join("");
  mEl.innerHTML = `<div class="dest-col-title">${esc(t("plan.last_manual"))}${m.label ? " · " + esc(m.label) : ""} · ${esc(m.at)} · ${esc(sum)} · ${esc(t("plan.duration").replace("{s}", fmtDur(m.duration_s)))}${note}</div>
    <div class="run-list">${lines || `<div class="empty-hint">${esc(t("plan.none"))}</div>`}</div>`;
}

// 模板参数替换：tf("执行开始（{scope}）", {scope:"全量"})
function tf(tpl, args) {
  if (!args) return tpl;
  return String(tpl).replace(/\{(\w+)\}/g, (m, k) => (args[k] != null ? args[k] : m));
}
// 耗时人读化：45s / 2m35s / 2h5m / 3d4h（一眼看出量级）
function fmtDur(sec) {
  sec = Math.max(0, Math.round(Number(sec) || 0));
  if (sec < 60) return sec + "s";
  const m = Math.floor(sec / 60), s = sec % 60;
  if (m < 60) return m + "m" + (s ? s + "s" : "");
  const h = Math.floor(m / 60), mm = m % 60;
  if (h < 24) return h + "h" + (mm ? mm + "m" : "");
  const d = Math.floor(h / 24), hh = h % 24;
  return d + "d" + (hh ? hh + "h" : "");
}

// ---------- 手动备份弹窗进度（后台任务 +500ms 轮询） ----------
let runPoll = null;
function renderRunProgress(j) {
  // 实时进度直接渲染在“上次执行”卡内 —— 进度是服务端状态，任何浏览器打开计划页都能看到
  const el = $("#lastRunCard");
  if (!el || !j || j.status !== "running") return;
  const total = j.total || 0, done = j.done || 0;
  // 签名门：进度无变化不重建 DOM —— 否则每500ms重绘会把列表滚动/焦点顶回最上方
  const sg = j.stage ? [j.stage.key, j.stage.bytes_done, j.stage.pct, j.stage.speed_bps].join(",") : "";
  const sig = [total, done, j.ok, j.fail, j.skip, j.current, j.label, (j.results || []).length, sg].join("|");
  if (el.dataset.runSig === sig) return;
  const prevList = el.querySelector(".run-list");
  const keepScroll = prevList ? prevList.scrollTop : 0;
  el.dataset.runSig = sig;
  const elapsed = j.started_at ? (Date.now() - new Date(j.started_at).getTime()) / 1000 : null;
  const elapsedTxt = elapsed != null ? ` · ${fmtDur(elapsed)}` : "";
  const labelTxt = j.label ? ` · ${esc(j.label)}` : "";   // 单组备份：标题标明是哪一组
  // 终止按钮放在标题行右侧（固定在卡片顶部，不会被不断增长的结果列表往下顶）
  el.innerHTML = `<div class="run-head">`
    + `<div class="dest-col-title">${esc(t("plan.running"))} · ${done}/${total}${elapsedTxt}${labelTxt}`
    + ` · ${j.ok || 0}✓ ${j.fail || 0}✗ ${j.skip || 0}○</div>`
    + `<button class="btn small danger" id="runStop">${esc(t("plan.stop"))}</button></div>`
    + `<div class="run-bar"><div class="run-bar-fill" style="width:${total ? Math.round(done * 100 / total) : 0}%"></div></div>`
    + (() => {
        const g = j.stage;
        if (!g) return "";
        const waiting = !g.note && !g.bytes_done && g.pct == null;
        return `<div class="stage-row${waiting ? " wait" : ""}">`
          + `<span class="stage-tag">[${esc(t("stage." + g.key))}]</span>`
          + (g.note ? `<span class="stage-note">${esc(t("stage." + g.note))}</span>` : "")
          + (g.pct != null
              ? `<span class="stage-bar"><i style="width:${g.pct}%"></i></span>`
                + `<span class="stage-pct">${g.est ? "≈" : ""}${g.pct}%</span>`
              : "")
          + (g.note ? "" : `<span class="stage-bytes">${fmtSize(g.bytes_done)}`
            + `${g.bytes_total ? " / " + fmtSize(g.bytes_total) : ""}</span>`)
          + (g.speed_bps > 0 ? `<span class="stage-speed">${fmtSize(g.speed_bps)}/s</span>` : "")
          + `</div>`;
      })()
    + `<div class="run-meta"><span id="runCounts">${done}/${total}</span>`
    + `<span class="run-current">${esc(j.current ? t("plan.current").replace("{t}", j.current) : t("plan.running"))}</span></div>`
    + `<div id="runList" class="run-list">${(j.results || []).map(planLineHtml).join("")}</div>`;
  const list = el.querySelector(".run-list");
  if (list && keepScroll) list.scrollTop = keepScroll;   // 换内容也保住滚动位置
  const sb = $("#runStop");
  if (sb) sb.onclick = async () => {
    sb.disabled = true;
    try {
      const r = await postJSON("/api/backup/stop", {});
      toast(r.ok ? t("plan.stopping") : (r.message || t("plan.canceled")), r.ok ? "ok" : "err");
    } catch (e) { toast(e.message, "err"); }
    sb.disabled = false;
  };
}
function pollRun() {
  if (runPoll) return;
  runPoll = setInterval(async () => {
    let j = null;
    try { j = await api("/api/backup/progress"); }
    catch (e) { clearInterval(runPoll); runPoll = null; toast(e.message, "err"); return; }
    renderRunProgress(j);
    if (j && j.status !== "running") {
      clearInterval(runPoll); runPoll = null;
      const btn = $("#runBackupBtn");
      busy(btn, false);
      btn.textContent = t("plan.run");
      if (j.status === "done" || j.status === "canceled") {
        state.plan = state.plan || {};
        // 逐任务账本镜像：本批结果先覆盖，再用旧 last_run 只补缺（与服务端 set_plan_last_run 同构）
        mergeTaskStatus(j.results);
        mergeTaskStatus((state.plan.last_run && state.plan.last_run.results) || [], { fillOnly: true });
        // 仅全量执行更新“上次执行”记录；范围/单组备份不冒充全量报告
        if (!j.node_id && !j.tasks) {
          state.plan.last_run = j.last_run || { at: j.started_at, ok: j.ok, fail: j.fail,
                                                skip: j.skip, duration_s: j.duration_s, results: j.results };
        } else {
          // 单组/单任务：结果进“上次手动执行”卡，完整报告原样保留
          state.plan.last_manual = j.last_run || { at: j.started_at, ok: j.ok, fail: j.fail,
                                                   skip: j.skip, duration_s: j.duration_s,
                                                   results: j.results, label: j.label };
        }
        renderPlan();
        renderSourceBar();
        if (state.browse.data) {
          loadStatus(state.browse.data);
          if (state.view === "browse") renderBrowse();   // 灯要立即变色（含容器页发起的单组备份）
        }
        if (j.status === "canceled") {
          toast(t("plan.canceled"), "ok");
        } else {
          toast((j.fail ? t("plan.summary").replace("{a}", j.ok || 0).replace("{b}", j.fail || 0).replace("{c}", j.skip || 0) : t("st.ok")),
                j.fail ? "err" : "ok");
        }
      } else if (j.status === "error") {
        toast(j.error || "error", "err");
      }
    }
  }, 500);
}
async function startBackupJob() {
  if (runPoll) { renderPlan(); return; }   // 已在跑：卡片直接切到实时进度（跨浏览器可见）
  let res;
  try { res = await postJSON("/api/backup/start", {}); }
  catch (e) { toast(e.message, "err"); return; }
  const btn = $("#runBackupBtn");
  busy(btn, true);
  btn.textContent = t("plan.running");
  renderRunProgress(res.job);
  pollRun();
}

// ---------- 备份状态（真数据：每任务账本 plan.task_status + last_run 兜底；无计划时 next 恒空） ----------
function fmtLast(iso) {
  // "2026-11-26T18:35:55+08:00" -> "2026-11-26 18:35:55"
  return iso ? String(iso).replace("T", " ").replace(/([+-]\d{2}:\d{2}|Z)$/, "") : null;
}
// 每任务账本写入（与服务端 store.record_task_status 同构）：
// 本批结果覆盖旧值；fillOnly=true 只补缺失（用于把旧 last_run 的历史状态保进账本，不回退新值）
function mergeTaskStatus(results, { fillOnly = false } = {}) {
  const plan = state.plan = state.plan || {};
  const ts = plan.task_status = plan.task_status || {};
  (results || []).forEach(r => {
    if (!r || !r.task || !r.node) return;
    const bucket = ts[r.node] = ts[r.node] || {};
    if (fillOnly && bucket[r.task]) return;
    bucket[r.task] = { status: r.status, at: r.at || null,
                       error: r.error, code: r.code,
                       up_to_date: r.up_to_date, note: r.note };
  });
}
function loadStatus(data) {
  const plan = state.plan || {};
  const lr = plan.last_run || null;
  const nodeName = (data.node && data.node.name) || "";
  const byTask = {};
  // 基底：上次全量执行记录（升级前尚无账本的历史兜底；跨源同名任务不串）
  ((lr && lr.results) || []).forEach(r => {
    if (!r || !r.task) return;
    if (nodeName && r.node && r.node !== nodeName) return;
    byTask[r.task] = r;
  });
  // 覆盖：每任务状态账本 —— 任何一次执行结束即写入，直到该任务下次执行才被覆盖
  const ts = ((plan.task_status || {})[nodeName]) || {};
  Object.keys(ts).forEach(k => { byTask[k] = { ...ts[k], task: k }; });
  state.status = {};   // 每次按最新账本重算，杜绝陈旧占位
  const add = (task) => {
    const rec = byTask[task];
    if (!rec) return;                       // 从未执行 -> 无状态、无灯
    if (rec.status !== "ok" && rec.status !== "fail" && rec.status !== "skip") return;
    const healthy = rec.up_to_date || rec.code === "uptodate"
      || (rec.status === "skip" && (rec.error || "").indexOf("远端存档仍在") !== -1);
    state.status[task] = {
      status: healthy ? "ok" : rec.status,   // 健康跳过 = 正常（绿灯）
      last: fmtLast(rec.at || (lr && lr.at)),
      next: null,                           // 无计划（M4 接入后由 plan.schedule 推导）
      error: rec.error || rec.note || null,
    };
  };
  (data.stacks || []).forEach(st => add(st.name + "-compose.yml"));
  (data.containers || []).forEach(c => {
    (c.mounts || []).forEach(m => add(m.task_name));
    if (c.db_engine) add(`${c.stack || c.name}-dump.sql`);
  });
}
function ownerOfTask(task) {
  const d = state.browse.data || {};
  const c = (d.containers || []).find(x => (x.mounts || []).some(mm => mm.task_name === task));
  return c ? (c.stack || c.name) : null;
}
function histPrefix(task) {
  return String(task).replace(/[^A-Za-z0-9_.-]/g, "_");   // 与引擎 _sanitize 同规则
}
function histBtn(owner, task, prefixBase, ext) {
  if (!owner) return "";
  ext = ext || ".tar.gz";
  // prefixBase：dump=容器名、yaml=Stack名（存档命名与任务名不同构，需显式前缀+后缀过滤）
  const base = histPrefix(prefixBase != null ? prefixBase : task);
  const h = state.history && state.history[state.browse.nodeId];
  const files = h ? (h[owner] || []) : null;              // null = 清单未加载
  const has = !!files && files.some(f => {
    const n = String((f && f.name) || f);
    return n.startsWith(base + "-") && n.endsWith(ext);
  });
  const pending = !!h && h[owner] === undefined;          // 该 owner 清单在途
  const cls = has ? " on" : (pending ? " pending" : "");
  // 标签按屏宽由 JS 直接决定（CSS display交换在移动端不可靠）
  const narrow = (typeof matchMedia === "function") && matchMedia("(max-width: 720px)").matches;
  const label = esc(narrow ? t("hist.btn_short") : t("hist.btn"));
  return `<button class="btn small hist-btn${cls}" data-owner="${esc(owner)}"`
    + ` data-task="${esc(task)}" data-prefix="${esc(base)}" data-ext="${ext}"`
    + `${has || pending ? "" : " disabled"}><span class="hist-label">${label}</span></button>`;
}
async function loadHistory(nodeId) {
  try {
    const d = state.browse.data;
    if (!d) return;
    const owners = [...new Set([
      ...(d.stacks || []).map(st => st.name),
      ...(d.containers || []).map(c => c.stack || c.name),
    ])].filter(Boolean);
    if (!owners.length) return;
    state.history = state.history || {};
    state.history[nodeId] = state.history[nodeId] || {};   // 骨架：owner 未到 = 在途(pending)
    owners.forEach(async owner => {
      try {
        const res = await postJSON("/api/backup/history", { node_id: nodeId, owner });
        if (state.browse.nodeId !== nodeId) return;        // 已切源：丢弃
        state.history[nodeId][owner] = (res.history && res.history[owner]) || [];
      } catch (e) {
        if (state.browse.nodeId !== nodeId) return;
        state.history[nodeId][owner] = [];                 // 失败 = 空（按钮虚线，不缓存失败重试语义在 catch 外）
      }
      if (state.view === "browse") renderBrowse();         // 到一个亮一个
      const cur = state.histCur;
      if (cur && cur.owner === owner && !$("#histModal").hidden) openHist(cur.owner, cur.task, cur.prefix);
    });
  } catch (e) { /* 静默 */ }
}
function fmtSize(n) {
  if (n == null || isNaN(n)) return "";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0, v = Number(n);
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return (i === 0 ? v : v.toFixed(1)) + " " + u[i];
}
function openHist(owner, task, prefixBase, ext) {
  const h = (state.history && state.history[state.browse.nodeId]) || {};
  const pre = prefixBase || histPrefix(task);
  ext = ext || ".tar.gz";
  state.histCur = { owner, task, prefix: pre, ext };
  $("#histTitle").textContent = task;
  if (h[owner] === undefined) {
    // 清单在途：先出弹窗给反馈，owner 到达后自动补内容
    $("#histBody").innerHTML = `<div class="hist-loading"><span class="spin"></span>${esc(t("common.loading"))}</div>`;
    const lm = $("#histModal");
    lm.hidden = false;
    lm.scrollTop = 0; lm.scrollLeft = 0;
    return;
  }
  const mine = (h[owner] || []).filter(f => {
    const n = String((f && f.name) || f);
    return n.startsWith(pre + "-") && n.endsWith(ext);
  });
  if (!mine.length) return;
  $("#histBody").innerHTML = mine.map(f => {
    const name = String((f && f.name) || f);
    const size = f && f.size != null ? `<span class="hist-size">${esc(fmtSize(f.size))}</span>` : "";
    return `<div class="hist-item"><span class="hist-name">&#128193; ${esc(name)}</span>${size}</div>`;
  }).join("");
  const mask = $("#histModal");
  mask.hidden = false;
  mask.scrollTop = 0; mask.scrollLeft = 0;   // 清掉上次残留滚动
}
function bindHistBtns() {
  $$("#browseBody .hist-btn:not([disabled])").forEach(b => {
    b.addEventListener("click", () => openHist(b.dataset.owner, b.dataset.task, b.dataset.prefix, b.dataset.ext));
  });
}
function dotFor(task) {
  if (!state.browse.selection[task]) return "";
  const st = (state.status[task] || {}).status;
  if (!st) return "";
  return `<span class="status-dot ${st}" data-leaf="${esc(task)}" role="button"></span>`;
}
function selectedItemsOf(kind, key) {
  const items = kind === "stack"
    ? stackTaskList(key)
    : containerTasks((state.browse.data.containers || []).find(c => c.name === key) || null);
  return items.filter(i => state.browse.selection[i.task]);
}
function rollupFor(kind, key) {
  // 聚合：全绿才绿、全红才红、其余琥珀；父项时间 = 最后完成的子项
  const sel = selectedItemsOf(kind, key);
  if (!sel.length) return null;
  const infos = sel.map(i => state.status[i.task]).filter(Boolean);
  if (!infos.length) return null;
  const sts = infos.map(x => x.status);
  const status = sts.every(x => x === "ok") ? "ok"
    : sts.every(x => x === "fail") ? "fail"
    : sts.every(x => x === "skip") ? "skip" : "partial";
  const lasts = infos.map(x => x.last).filter(Boolean).sort();
  const last = lasts.length ? lasts[lasts.length - 1] : null;
  const next = (infos.find(x => x.next) || {}).next || null;
  let error = null;
  if (status === "fail") error = t("st.all_fail");
  else if (status === "partial") {
    const failed = sts.filter(x => x === "fail").length;
    if (failed > 0) error = t("st.some_fail").replace("{a}", failed).replace("{b}", sts.length);
  }
  return { status, last, next, error };
}
function dotRollup(kind, key) {
  const info = rollupFor(kind, key);
  if (!info) {
    // 启用（全勾/虚勾）但从未执行 -> 默认灰点（红绿灯的“默认态”，点开即可手动备份）
    const items = kind === "stack" ? stackTaskList(key)
      : containerTasks((state.browse.data.containers || []).find(c => c.name === key) || null);
    if (triFromItems(items) === "none") return "";
    return `<span class="status-dot idle" data-${kind}="${esc(key)}" role="button"></span>`;
  }
  return `<span class="status-dot ${info.status}" data-${kind}="${esc(key)}" role="button"></span>`;
}
const IDLE_INFO = { status: "idle", last: null, next: null, error: null };
function infoForDot(dot) {
  if (dot.dataset.leaf) {
    const st = state.status[dot.dataset.leaf];
    if (!st) return null;
    return { status: st.status, last: st.last, next: st.next, error: st.error || null };
  }
  // 灰点（启用未执行）：rollupFor 返回 null -> 用 idle 信息，弹层照常显示并带备份按钮
  if (dot.dataset.container) return rollupFor("container", dot.dataset.container) || IDLE_INFO;
  if (dot.dataset.stack) return rollupFor("stack", dot.dataset.stack) || IDLE_INFO;
  return null;
}
function hideStatusPop() { const p = $("#statusPop"); if (p) p.hidden = true; }
function showStatusPop(dot) {
  const info = infoForDot(dot);
  const pop = $("#statusPop");
  if (!info || !pop) return;
  // 备份按钮标签按屏宽选（与历史按钮同策略：CSS display 交换在移动端不可靠）
  const narrow = (typeof matchMedia === "function") && matchMedia("(max-width: 720px)").matches;
  const bkLabel = esc(narrow ? t("st.bk_short") : t("st.bk"));
  pop.innerHTML = `
    <div class="sp-row sp-head">
      <span class="status-dot ${info.status}"></span><b>${esc(t("st." + info.status))}</b>
      <button type="button" class="btn small sp-bk">${bkLabel}</button>
    </div>
    <div class="sp-row"><span class="sp-k">${esc(t("st.k_last"))}</span><span>${esc(info.last || t("st.none"))}</span></div>
    <div class="sp-row"><span class="sp-k">${esc(t("st.k_next"))}</span><span>${esc(info.next || scheduledNextText())}</span></div>
    ${info.error ? `<div class="sp-row${info.status === "fail" ? " sp-err" : ""}">${esc(info.error)}</div>` : ""}`;
  pop.hidden = false;
  const bk = pop.querySelector(".sp-bk");
  if (bk) bk.addEventListener("click", ev => { ev.stopPropagation(); startScopedBackup(dot); });
  const r = dot.getBoundingClientRect();
  const w = pop.offsetWidth, h = pop.offsetHeight;
  pop.style.left = Math.max(8, Math.min(r.left - w / 2, window.innerWidth - w - 8)) + "px";
  pop.style.top = (r.bottom + 8 + h > window.innerHeight ? r.top - h - 8 : r.bottom + 8) + "px";
}
// 单组/单容器/单任务手动备份：只跑该灯范围内的已启用任务（结构化日志 + 按模式通知）
async function startScopedBackup(dot) {
  const kind = dot.dataset.leaf ? "leaf" : (dot.dataset.container ? "container" : "stack");
  const key = dot.dataset.leaf || dot.dataset.container || dot.dataset.stack;
  if (!state.browse.nodeId || !key) return;
  const items = kind === "leaf" ? [{ task: key }] : selectedItemsOf(kind, key);
  const tasks = items.map(i => i.task);
  if (!tasks.length) { toast(t("st.bk_none"), "err"); return; }
  hideStatusPop();
  let res;
  try {
    // 带上浏览时选中的端点：看到哪跑哪（多端点 Portainer 不再错位）
    res = await postJSON("/api/backup/start",
      { node_id: state.browse.nodeId, tasks, label: key, endpoint_id: state.browse.endpointId });
  } catch (e) { toast(e.message, "err"); return; }
  if (!res.started) { toast(t("st.bk_busy"), "err"); return; }
  toast(t("st.bk_started").replace("{t}", key), "ok");
  renderRunProgress(res.job);
  pollRun();
}
function bindStatusDots() {
  const pop = $("#statusPop");
  let hideTimer = null;
  $$(".status-dot").forEach(d => {
    d.addEventListener("mouseenter", () => { clearTimeout(hideTimer); showStatusPop(d); });
    d.addEventListener("mouseleave", () => { hideTimer = setTimeout(hideStatusPop, 180); });
    d.addEventListener("click", ev => { ev.stopPropagation(); clearTimeout(hideTimer); showStatusPop(d); });
  });
  if (pop) {
    pop.addEventListener("mouseenter", () => clearTimeout(hideTimer));
    pop.addEventListener("mouseleave", () => { hideTimer = setTimeout(hideStatusPop, 180); });
  }
}

// ---------- 移动端：滚动收缩源卡片 + 悬浮回顶 ----------
let _browseScrolled = false;
function isMobileLayout() { return window.matchMedia("(max-width: 720px)").matches; }
function onBrowseScroll() {
  const bar = document.querySelector("#view-browse .controls-bar");
  const toTop = $("#toTopBtn");
  if (!bar || !toTop) return;
  if (state.view !== "browse" || !isMobileLayout()) {
    bar.classList.remove("collapsed");
    toTop.hidden = true;
    _browseScrolled = false;
    return;
  }
  const y = window.scrollY || document.documentElement.scrollTop || 0;
  // 迟滞防抖：>80 收缩，<40 才恢复
  if (!_browseScrolled && y > 80) _browseScrolled = true;
  else if (_browseScrolled && y < 40) _browseScrolled = false;
  bar.classList.toggle("collapsed", _browseScrolled);
  toTop.hidden = !_browseScrolled;
}
function bindScrollUI() {
  window.addEventListener("scroll", onBrowseScroll, { passive: true });
  window.addEventListener("resize", onBrowseScroll);
  $("#toTopBtn").addEventListener("click", () => {
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
  // 收缩卡整体是回顶热区：点卡片任意处回顶，刷新/保存按钮除外
  document.addEventListener("click", ev => {
    const bar = ev.target.closest("#view-browse .controls-bar");
    if (!bar || !bar.classList.contains("collapsed")) return;
    if (ev.target.closest(".bar-actions")) return;
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
}

async function boot() {
  window.addEventListener("resize", syncSticky);
  bindScrollUI();
  bindControls();
  bindTabs();
  // 字符串必须先于首绘：动态卡片（进度/记录）没有 data-i18n，后补 applyI18n 救不回，
  // 且首绘若在部署窗口撞上 i18n 请求失败会中断 boot -> 卡片永远英文 key
  try {
    const i18nData = await api("/api/i18n");
    state.strings = i18nData.strings || {};
  } catch (e) {
    for (let i = 0; i < 3 && !Object.keys(state.strings || {}).length; i++) {
      await new Promise(r => setTimeout(r, 400));
      try {
        const d2 = await api("/api/i18n");
        state.strings = d2.strings || {};
      } catch (e2) { /* 下一轮再试；全败则 key 兜底，绝不中断 boot */ }
    }
  }
  // 内联脚本已在首绘前完成 Tab/视图切换（反 FOUC）：这里只补目标视图的首次渲染
  if (state.view === "dest") renderDestView();
  else if (state.view === "plan") renderPlan();
  else if (state.view === "notify") renderNotify();
  // browse 由 loadConfig->fillBrowseNodes 覆盖；nodes 由 renderNodes 覆盖
  bindEvents();
  await loadConfig();
  syncSticky();
  onBrowseScroll();
}

document.addEventListener("DOMContentLoaded", boot);
