/* 百度网盘视图：通过 AstrBot bridge 读取插件后端数据。 */

import { createSettingsPane } from "./settings.js";

const BRIDGE_WAIT_ATTEMPTS = 20;
const BRIDGE_WAIT_INTERVAL_MS = 100;
const POLL_INTERVAL_MS = 2000;
// 没有进行中的任务时没必要 2 秒一问：退避到 10 秒，有任务立刻回到 2 秒
const POLL_IDLE_MS = 10000;

const state = {
  bridge: null,
  tab: "downloads",
  path: "/",
  overview: null,
  cloud: null,
  cloudError: "",
  cloudFilter: "",
  cloudSort: "name",
  recentFilter: "",
  shareSizes: new Map(),
  settingsPane: null,
  timer: null,
  toastTimer: null,
};

const els = {
  loginPill: document.getElementById("login-pill"),
  vipBadge: document.getElementById("vip-badge"),
  loginBtn: document.getElementById("login-btn"),
  logoutBtn: document.getElementById("logout-btn"),
  qrModal: document.getElementById("qr-modal"),
  qrImage: document.getElementById("qr-image"),
  qrStatus: document.getElementById("qr-status"),
  qrClose: document.getElementById("qr-close"),
  toolPill: document.getElementById("tool-pill"),
  activeBadge: document.getElementById("active-badge"),
  stats: document.getElementById("stats"),
  activeList: document.getElementById("active-list"),
  activeHint: document.getElementById("active-hint"),
  recentList: document.getElementById("recent-list"),
  recentHint: document.getElementById("recent-hint"),
  sidebarFooter: document.getElementById("sidebar-footer"),
  crumbs: document.getElementById("crumbs"),
  cloudList: document.getElementById("cloud-list"),
  cloudQuota: document.getElementById("cloud-quota"),
  quotaText: document.getElementById("quota-text"),
  quotaFill: document.getElementById("quota-fill"),
  cloudUp: document.getElementById("cloud-up"),
  cloudMkdir: document.getElementById("cloud-mkdir"),
  shareLink: document.getElementById("share-link"),
  sharePwd: document.getElementById("share-pwd"),
  shareParse: document.getElementById("share-parse"),
  sharePicker: document.getElementById("share-picker"),
  sharePickerTitle: document.getElementById("share-picker-title"),
  shareList: document.getElementById("share-list"),
  shareSelectAll: document.getElementById("share-select-all"),
  shareSelectNone: document.getElementById("share-select-none"),
  shareSelected: document.getElementById("share-selected"),
  shareDownload: document.getElementById("share-download"),
  cloudSearch: document.getElementById("cloud-search"),
  cloudSort: document.getElementById("cloud-sort"),
  recentSearch: document.getElementById("recent-search"),
  toast: document.getElementById("toast"),
  viewError: document.getElementById("view-error"),
  modal: document.getElementById("modal"),
  modalTitle: document.getElementById("modal-title"),
  modalDesc: document.getElementById("modal-desc"),
  modalInput: document.getElementById("modal-input"),
  modalOk: document.getElementById("modal-ok"),
  modalCancel: document.getElementById("modal-cancel"),
};

/* ---- bridge ---- */

function currentBridge() {
  return window.AstrBotPluginView ?? window.AstrBotPluginPage ?? null;
}

async function waitForBridge() {
  for (let attempt = 0; attempt < BRIDGE_WAIT_ATTEMPTS; attempt += 1) {
    const sdk = currentBridge();
    if (sdk) return sdk;
    await new Promise((resolve) => setTimeout(resolve, BRIDGE_WAIT_INTERVAL_MS));
  }
  throw new Error("bridge 未就绪：请从 AstrBot 插件详情页打开本视图");
}

/* ---- 工具函数 ---- */

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[ch]));
}

function formatSize(bytes) {
  const n = Number(bytes) || 0;
  if (n <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = n;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value >= 100 || index === 0 ? value.toFixed(0) : value.toFixed(1)} ${units[index]}`;
}

function formatTime(seconds) {
  const n = Number(seconds) || 0;
  if (n <= 0) return "-";
  try {
    return new Date(n * 1000).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  } catch {
    return "-";
  }
}

function formatElapsed(seconds) {
  const n = Math.max(0, Number(seconds) || 0);
  if (n >= 3600) return `${Math.floor(n / 3600)}h${Math.floor((n % 3600) / 60)}m`;
  if (n >= 60) return `${Math.floor(n / 60)}m${n % 60}s`;
  return `${n}s`;
}

function toast(message) {
  if (!message) return;
  els.toast.textContent = message;
  els.toast.hidden = false;
  if (state.toastTimer) clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => {
    els.toast.hidden = true;
  }, 3600);
}

async function apiGet(endpoint, params) {
  if (!state.bridge) throw new Error("bridge 未就绪");
  const result = await state.bridge.apiGet(endpoint, params || {});
  // bridge 可能已自动解包 {status:"ok",data}；没解包时这里兜一层，避免数据莫名为空
  if (result && typeof result === "object" && "status" in result && "data" in result) {
    return result.data;
  }
  return result;
}

async function apiPost(endpoint, body) {
  if (!state.bridge) throw new Error("bridge 未就绪");
  const result = await state.bridge.apiPost(endpoint, body || {});
  if (result && typeof result === "object" && "status" in result && "data" in result) {
    return result.data;
  }
  return result;
}

/* ---- 自定义确认 / 输入弹窗（沙箱没有 allow-modals，不能用 window.confirm） ---- */

let modalResolve = null;

function openModal({ title, desc, value = "", withInput = false, confirmText = "确定" }) {
  return new Promise((resolve) => {
    modalResolve = resolve;
    els.modalTitle.textContent = title;
    els.modalDesc.textContent = desc || "";
    els.modalInput.hidden = !withInput;
    els.modalInput.value = value;
    els.modalOk.textContent = confirmText;
    els.modal.hidden = false;
    if (withInput) {
      setTimeout(() => {
        els.modalInput.focus();
        els.modalInput.select();
      }, 30);
    } else {
      els.modalOk.focus();
    }
  });
}

function closeModal(value) {
  els.modal.hidden = true;
  const resolve = modalResolve;
  modalResolve = null;
  if (resolve) resolve(value);
}

async function confirmAction(title, desc, confirmText = "确定") {
  return (await openModal({ title, desc, confirmText })) === true;
}

async function promptAction(title, desc, value = "", confirmText = "保存") {
  const result = await openModal({ title, desc, value, withInput: true, confirmText });
  if (result === false || result === null || result === undefined) return "";
  return String(result).trim();
}

async function runAction(op, payload) {
  try {
    const result = await apiPost("action", { op, ...payload });
    if (result && result.message) toast(result.message);
    else toast("操作已完成");
    if (op.startsWith("cloud_") && op !== "cloud_download") {
      await loadCloud(state.path, { silent: true });
    }
    await loadOverview({ silent: true });
    return true;
  } catch (error) {
    toast(`操作失败：${error instanceof Error ? error.message : String(error)}`);
    return false;
  }
}

function updateShareSelection() {
  const boxes = Array.from(els.shareList.querySelectorAll("input[type=checkbox]"));
  const picked = boxes.filter((box) => box.checked);
  const bytes = picked.reduce((sum, box) => sum + (state.shareSizes.get(box.value) || 0), 0);
  els.shareSelected.textContent = picked.length
    ? `已选 ${picked.length} 项 · 合计 ${formatSize(bytes)}`
    : "已选 0 项";
  els.shareDownload.disabled = picked.length === 0;
}

function renderShareItems(data) {
  const items = data.items || [];
  els.sharePicker.hidden = false;
  els.sharePickerTitle.textContent = data.surl
    ? `分享 ${data.surl}（${items.length} 项，缩进表示子目录）`
    : `${items.length} 项（缩进表示子目录）`;
  if (!items.length) {
    els.shareList.innerHTML = `<div class="empty"><p>这个分享里没有可下载的内容</p></div>`;
    updateShareSelection();
    return;
  }
  const childCount = new Map();
  const sizes = new Map();
  for (const item of items) {
    const bytes = item.is_dir ? 0 : (Number(item.size) || 0);
    sizes.set(item.path, bytes);
    let idx = item.path.lastIndexOf("/");
    while (idx > 0) {
      const parent = item.path.slice(0, idx);
      childCount.set(parent, (childCount.get(parent) || 0) + 1);
      sizes.set(parent, (sizes.get(parent) || 0) + bytes);
      idx = parent.lastIndexOf("/");
    }
  }
  state.shareSizes = sizes;
  els.shareList.innerHTML = items.map((item) => {
    const depth = Math.max(0, item.path.replace(/^\/+/, "").split("/").length - 1);
    const size = item.is_dir
      ? (childCount.has(item.path) ? `${childCount.get(item.path)} 项` : "空文件夹")
      : formatSize(item.size);
    const hint = item.num ? `#${item.num}` : "按路径";
    return `<label class="share-item${item.is_dir ? " is-dir" : ""}"
        style="padding-left:${12 + depth * 18}px" title="${escapeHtml(item.path)}">
      <input type="checkbox" value="${escapeHtml(item.path)}" />
      <span class="share-item-icon" aria-hidden="true">${fileIcon(item.name, item.is_dir)}</span>
      <span class="share-item-name">${escapeHtml(item.name)}${item.is_dir ? "/" : ""}</span>
      <span class="share-item-size">${escapeHtml(size)} · ${escapeHtml(hint)}</span>
    </label>`;
  }).join("");
  updateShareSelection();
}

let qrTimer = null;

function stopQrPolling() {
  if (qrTimer) clearInterval(qrTimer);
  qrTimer = null;
}

function closeQrModal() {
  stopQrPolling();
  els.qrModal.hidden = true;
}

async function pollQrLogin() {
  try {
    const status = await apiPost("action", { op: "login_qr_poll" });
    if (!status) return;
    if (status.state === "done") {
      closeQrModal();
      toast("✅ 百度网盘登录成功");
      await loadOverview({ silent: true });
      return;
    }
    els.qrStatus.textContent = status.message || "等待扫码…";
    if (status.state === "expired") stopQrPolling();
  } catch (error) {
    toast(`登录状态查询失败：${error instanceof Error ? error.message : String(error)}`);
    stopQrPolling();
  }
}

async function handleTaskAction(button) {
  const act = button.dataset.taskAct || "";
  const key = button.dataset.key || "";
  let op = "";
  if (act === "pause") op = "task_pause";
  else if (act === "resume") op = "task_resume";
  else if (act === "cancel") {
    if (!(await confirmAction("取消下载", "确定取消这个下载任务？\n已下载的部分会留在本地。", "取消任务"))) return;
    op = "task_cancel";
  }
  if (!op) return;
  try {
    const result = await apiPost("action", { op, key });
    toast((result && result.phase) ? `任务${result.phase}` : "操作已完成");
    await loadOverview({ silent: true });
  } catch (error) {
    toast(`操作失败：${error instanceof Error ? error.message : String(error)}`);
  }
}

async function startQrLogin() {
  els.qrModal.hidden = false;
  els.qrImage.hidden = true;
  els.qrStatus.textContent = "正在获取二维码…";
  stopQrPolling();
  try {
    const result = await apiPost("action", { op: "login_qr" });
    if (result && result.logged_in) {
      closeQrModal();
      toast("百度网盘已登录");
      await loadOverview({ silent: true });
      return;
    }
    if (result && result.qr) {
      els.qrImage.src = result.qr;
      els.qrImage.hidden = false;
      els.qrStatus.textContent = result.message || "请用百度网盘 APP 扫码登录";
      qrTimer = setInterval(pollQrLogin, 2000);
      return;
    }
    els.qrStatus.textContent = (result && result.message) || "二维码生成失败，请重试";
  } catch (error) {
    els.qrStatus.textContent = `获取二维码失败：${error instanceof Error ? error.message : String(error)}`;
  }
}

async function logoutAccount() {
  if (!(await confirmAction("退出登录", "确定退出当前百度网盘账号？\n退出后所有人都会暂时无法下载，直到重新登录。", "退出"))) return;
  try {
    const result = await apiPost("action", { op: "login_logout" });
    toast((result && result.message) || "已退出登录");
    await loadOverview({ silent: true });
  } catch (error) {
    toast(`退出失败：${error instanceof Error ? error.message : String(error)}`);
  }
}

async function submitShareParse() {
  const link = els.shareLink.value.trim();
  const pwd = els.sharePwd.value.trim();
  if (!link) {
    toast("请先粘贴百度网盘分享链接或整段分享文案");
    els.shareLink.focus();
    return;
  }
  els.shareParse.disabled = true;
  els.shareParse.textContent = "解析中…";
  try {
    const data = await apiPost("action", { op: "share_parse", link, pwd });
    const payload = data && data.data ? data.data : data;
    if (!payload || !payload.items) {
      toast("解析完成，但没有返回目录内容");
      return;
    }
    renderShareItems(payload);
    toast(`解析完成，共 ${payload.items.length} 项，请勾选要下载的内容`);
  } catch (error) {
    els.sharePicker.hidden = true;
    toast(`解析失败：${error instanceof Error ? error.message : String(error)}`);
  } finally {
    els.shareParse.disabled = false;
    els.shareParse.textContent = "解析目录";
  }
}

async function submitShareDownload() {
  const picked = Array.from(els.shareList.querySelectorAll("input[type=checkbox]"))
    .filter((box) => box.checked)
    .map((box) => box.value);
  if (!picked.length) {
    toast("请先勾选要下载的内容");
    return;
  }
  els.shareDownload.disabled = true;
  els.shareDownload.textContent = "提交中…";
  let accepted = 0;
  try {
    for (const path of picked) {
      try {
        const result = await apiPost("action", { op: "share_download", path });
        if (result && result.message) toast(result.message);
        accepted += 1;
      } catch (error) {
        toast(`「${path}」提交失败：${error instanceof Error ? error.message : String(error)}`);
      }
    }
    if (accepted) {
      toast(`已提交 ${accepted} 项下载，完成后会出现在「最近下载」`);
      els.sharePicker.hidden = true;
      els.shareLink.value = "";
      els.sharePwd.value = "";
      await loadOverview({ silent: true });
    }
  } finally {
    els.shareDownload.textContent = "下载所选";
    updateShareSelection();
  }
}

/* ---- 概览 ---- */

async function loadOverview(options = {}) {
  try {
    const data = await apiGet("overview");
    state.overview = data;
    renderHeader(data);
    renderViewError(data.last_error);
    renderStats(data);
    renderActive(data.active || []);
    renderRecent(data.recent || []);
    renderSidebarFooter(data);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    if (!options.silent) toast(`读取概览失败：${message}`);
    els.loginPill.classList.add("is-off");
    els.loginPill.querySelector(".pill-text").textContent = "连接失败";
  }
}

function renderHeader(data) {
  const loginText = data.login
    ? `已登录${data.account ? ` · ${data.account}` : ""}`
    : "未登录";
  els.loginPill.classList.toggle("is-off", !data.login);
  els.loginPill.querySelector(".pill-text").textContent = loginText;

  const vip = data.account_vip || {};
  const isSvip = Boolean(vip.is_svip);
  const isVip = Boolean(vip.is_vip) || isSvip;
  els.vipBadge.hidden = !isVip;
  els.vipBadge.textContent = isSvip ? "SVIP" : "VIP";
  els.vipBadge.classList.toggle("is-svip", isSvip);

  renderQuota(data.quota);

  els.loginBtn.hidden = Boolean(data.login);
  els.logoutBtn.hidden = !data.login;

  els.toolPill.textContent = data.tool_ready ? "工具就绪" : "工具未安装";
  els.toolPill.classList.toggle("is-off", !data.tool_ready);

  const count = Number(data.counts?.active || 0);
  els.activeBadge.textContent = String(count);
  els.activeBadge.hidden = count === 0;
}

function renderViewError(message) {
  const text = String(message || "").trim();
  els.viewError.textContent = text;
  els.viewError.hidden = !text;
}

function renderStats(data) {
  const counts = data.counts || {};
  const cards = [
    { label: "正在传输", value: String(counts.active ?? 0), foot: "个任务" },
    { label: "最近文件", value: String(counts.recent ?? 0), foot: "个文件" },
    { label: "本地占用", value: formatSize(counts.recent_bytes), foot: "最近文件合计" },
  ];
  els.stats.innerHTML =
    cards.map((card) => `
      <article class="stat">
        <span class="stat-label">${escapeHtml(card.label)}</span>
        <strong>${escapeHtml(card.value)}</strong>
        <span class="stat-foot">${escapeHtml(card.foot)}</span>
      </article>`).join("") +
    `<article class="stat stat--path">
       <span class="stat-label">下载目录</span>
       <code title="${escapeHtml(data.download_dir || "")}">${escapeHtml(data.download_dir || "未设置")}</code>
     </article>`;
}

function taskIcon(phase) {
  if (phase === "排队中") return "⏳";
  if (phase === "转存中") return "📤";
  if (phase === "处理中") return "⚙️";
  return "⬇️";
}

function renderActive(tasks) {
  els.activeHint.textContent = tasks.length ? `${tasks.length} 个任务` : "";
  if (!tasks.length) {
    els.activeList.innerHTML = emptyState("☁️", "当前没有正在传输的任务", "在聊天里发起下载后，这里会显示进度。");
    return;
  }
  els.activeList.innerHTML = tasks.map((task) => {
    const total = Number(task.total) || 0;
    const current = Number(task.current) || 0;
    const speed = Number(task.speed) || 0;
    const speedReady = Boolean(task.speed_ready) || speed > 0;
    const eta = Number(task.eta) || 0;
    const percent = Math.max(0, Math.min(100, Number(task.percent) || 0));
    const paused = task.phase === "已暂停";
    const active = task.phase === "下载中" || paused;
    const hasPercent = active && total > 0 && percent > 0;
    const progressClass = hasPercent ? "" : " is-pending";
    const width = hasPercent ? percent : 0;
    const percentText = active && total > 0 ? `${percent.toFixed(1)}%` : "—";
    const speedText = paused
      ? "已暂停"
      : (speed > 0 ? `${formatSize(speed)}/s` : (speedReady ? "0 B/s" : "测速中…"));
    const sizeText = total > 0
      ? `${formatSize(current)} / ${formatSize(total)}`
      : (current > 0 ? `已下载 ${formatSize(current)}` : "");
    const etaText = eta > 0 && !paused ? `剩余 ${formatElapsed(eta)}` : "";
    let taskActions = "";
    if (task.phase === "下载中") {
      taskActions = `<button class="icon-btn" type="button" data-task-act="pause" data-key="${escapeHtml(task.key || "")}">暂停</button>`;
    } else if (paused) {
      taskActions = `<button class="icon-btn is-primary" type="button" data-task-act="resume" data-key="${escapeHtml(task.key || "")}">继续</button>`;
    }
    if (task.phase === "下载中" || paused) {
      taskActions += `<button class="icon-btn is-danger" type="button" data-task-act="cancel" data-key="${escapeHtml(task.key || "")}">取消</button>`;
    }
    return `
      <div class="task">
        <div class="task-icon" aria-hidden="true">${taskIcon(task.phase)}</div>
        <div class="task-body">
          <div class="task-line task-line--head">
            <div class="task-title">
              <span>${escapeHtml(task.label)}</span>
              ${task.uid ? `<span class="task-uid">${escapeHtml(task.uid)}</span>` : ""}
            </div>
            <div class="task-percent">${escapeHtml(percentText)}</div>
          </div>
          <div class="task-line task-line--meta">
            <div class="task-meta">${escapeHtml(task.phase || "下载中")} · 已用时 ${escapeHtml(formatElapsed(task.elapsed))}${etaText ? ` · ${escapeHtml(etaText)}` : ""}</div>
            ${active ? `<div class="task-speed">${escapeHtml(speedText)}</div>` : ""}
          </div>
          <div class="progress${progressClass}"><span style="width:${width}%"></span></div>
          <div class="task-line task-line--foot">
            <div class="task-size">${escapeHtml(sizeText)}</div>
            <div class="task-actions">${taskActions}</div>
          </div>
        </div>
      </div>`;
  }).join("");
}

function renderRecent(files) {
  const keyword = state.recentFilter.trim().toLowerCase();
  const shown = keyword
    ? files.filter((file) => `${file.name || ""} ${file.path || ""}`.toLowerCase().includes(keyword))
    : files;
  els.recentHint.textContent = keyword
    ? `${shown.length} / ${files.length} 个文件`
    : (files.length ? "最近 50 个文件" : "");
  if (!files.length) {
    els.recentList.innerHTML = emptyState("📄", "还没有下载记录", "下载完成的文件会出现在这里。");
    return;
  }
  if (!shown.length) {
    els.recentList.innerHTML = emptyState("🔍", "没有匹配的文件", `最近下载里没有包含「${keyword}」的文件。`);
    return;
  }
  els.recentList.innerHTML = `<div class="file-list">${shown.map((file) => {
    const incomplete = Boolean(file.incomplete || file.partial);
    const badge = file.active
      ? `<span class="file-badge is-active">下载中</span>`
      : (incomplete ? `<span class="file-badge is-partial">未完成</span>` : "");
    let actions = "";
    if (file.active) {
      actions = `<span class="file-badge-hint">完成后可操作</span>`;
    } else {
      const resumeBtn = file.can_resume
        ? `<button class="icon-btn is-primary" type="button" data-act="resume_download"
             data-path="${escapeHtml(file.path)}">继续下载</button>`
        : "";
      const renameBtn = incomplete ? "" : `<button class="icon-btn" type="button" data-act="local_rename"
             data-path="${escapeHtml(file.path)}" data-name="${escapeHtml(file.name)}">重命名</button>`;
      const deleteBtn = `<button class="icon-btn is-danger" type="button" data-act="local_delete"
             data-path="${escapeHtml(file.path)}" data-name="${escapeHtml(file.name)}">删除</button>`;
      actions = `<div class="row-actions">${resumeBtn}${renameBtn}${deleteBtn}</div>`;
    }
    return `
    <div class="file-row">
      <span class="file-icon" aria-hidden="true">${fileIcon(file.name, false)}</span>
      <div class="file-main">
        <span class="file-name">${escapeHtml(file.name)}${badge}</span>
        <span class="file-path" title="${escapeHtml(file.path)}">${escapeHtml(file.path)}</span>
        ${file.share_url ? `<span class="file-link" title="${escapeHtml(file.share_url)}">
          <span class="file-link-text">${escapeHtml(file.share_url)}</span>
          <button class="icon-btn" type="button" data-act="copy_link"
            data-url="${escapeHtml(file.share_url)}">复制链接</button>
        </span>` : ""}
      </div>
      <span class="file-size">${escapeHtml(formatSize(file.size))}</span>
      <span class="file-time">${escapeHtml(formatTime(file.mtime))}</span>
      ${actions}
    </div>`;
  }).join("")}</div>`;
}

function renderQuota(quota) {
  const total = Number(quota && quota.total) || 0;
  const used = Number(quota && quota.used) || 0;
  if (!total) {
    els.cloudQuota.hidden = true;
    return;
  }
  const free = Math.max(total - used, 0);
  const percent = Math.max(0, Math.min(100, (used / total) * 100));
  els.cloudQuota.hidden = false;
  els.quotaText.textContent = `已用 ${formatSize(used)} / ${formatSize(total)} · 剩余 ${formatSize(free)}`;
  els.quotaFill.style.width = `${percent.toFixed(2)}%`;
}

function renderSidebarFooter(data) {
  els.sidebarFooter.innerHTML = `
    <div>下载目录<br /><code>${escapeHtml(data.download_dir || "未设置")}</code></div>
    <div style="margin-top:6px">转存目录<br /><code>${escapeHtml(data.cloud_dir || "未设置")}</code></div>`;
}

/* ---- 我的网盘 ---- */

async function loadCloud(path, options = {}) {
  const target = path || "/";
  try {
    const data = await apiGet("cloud", { path: target });
    state.cloud = data;
    state.cloudError = "";
    state.path = data.path || target;
    renderCloud();
  } catch (error) {
    state.cloud = null;
    state.cloudError = error instanceof Error ? error.message : String(error);
    renderCloudError(state.cloudError);
    if (!options.silent) toast(`读取网盘失败：${state.cloudError}`);
  }
}

function renderCrumbs(path) {
  const parts = String(path || "/").split("/").filter(Boolean);
  const crumbs = [`<button class="crumb" type="button" data-path="/">我的网盘</button>`];
  let current = "";
  parts.forEach((part) => {
    current += `/${part}`;
    crumbs.push(`<span class="crumb-sep">/</span>`);
    crumbs.push(`<button class="crumb" type="button" data-path="${escapeHtml(current)}">${escapeHtml(part)}</button>`);
  });
  els.crumbs.innerHTML = crumbs.join("");
}

function filterCloudItems(items) {
  const keyword = state.cloudFilter.trim().toLowerCase();
  if (!keyword) return items;
  return items.filter((item) => String(item.name || "").toLowerCase().includes(keyword));
}

function sortCloudItems(items) {
  const sorted = items.slice();
  sorted.sort((a, b) => {
    // 文件夹始终排在文件前面：排序只在同类之间比较
    if (Boolean(a.is_dir) !== Boolean(b.is_dir)) return a.is_dir ? -1 : 1;
    if (state.cloudSort === "time") return (Number(b.mtime) || 0) - (Number(a.mtime) || 0);
    if (state.cloudSort === "size") return (Number(b.size) || 0) - (Number(a.size) || 0);
    return String(a.name || "").localeCompare(String(b.name || ""), "zh-Hans-CN");
  });
  return sorted;
}

function renderCloud() {
  if (!state.cloud) {
    renderCloudError(state.cloudError || "暂时无法读取网盘目录");
    return;
  }
  const path = state.cloud.path || "/";
  const all = state.cloud.items || [];
  const items = sortCloudItems(filterCloudItems(all));
  renderCrumbs(path);
  els.cloudUp.disabled = path === "/";
  els.cloudUp.dataset.path = path;
  if (!all.length) {
    els.cloudList.innerHTML = emptyState("📂", "这个目录是空的", "换一个目录看看，或在聊天里把文件转存到网盘。");
    return;
  }
  if (!items.length) {
    els.cloudList.innerHTML = emptyState("🔍", "没有匹配的内容",
      `当前目录里没有包含「${state.cloudFilter.trim()}」的文件或文件夹。`);
    return;
  }
  const rows = items.map((item) => {
    const icon = fileIcon(item.name, item.is_dir);
    const size = item.is_dir ? "—" : formatSize(item.size);
    const time = formatTime(item.mtime);
    const nameHtml = item.is_dir
      ? `<button class="file-open" type="button" data-path="${escapeHtml(item.path)}">${escapeHtml(item.name)}</button>`
      : `<span class="file-name">${escapeHtml(item.name)}</span>`;
    const sub = item.is_dir ? "文件夹" : escapeHtml(item.path);
    return `
      <div class="file-row">
        <span class="file-icon${item.is_dir ? " is-dir" : ""}" aria-hidden="true">${icon}</span>
        <div class="file-main">
          ${nameHtml}
          <span class="file-path" title="${escapeHtml(item.path)}">${sub}</span>
        </div>
        <span class="file-size">${size}</span>
        <span class="file-time">${time}</span>
        <div class="row-actions">
          <button class="icon-btn" type="button" data-act="cloud_download"
            data-path="${escapeHtml(item.path)}" data-name="${escapeHtml(item.name)}">下载</button>
          <button class="icon-btn" type="button" data-act="cloud_rename"
            data-path="${escapeHtml(item.path)}" data-name="${escapeHtml(item.name)}"
            data-fs-id="${escapeHtml(item.fs_id || "")}">重命名</button>
          <button class="icon-btn is-danger" type="button" data-act="cloud_delete"
            data-path="${escapeHtml(item.path)}" data-name="${escapeHtml(item.name)}">删除</button>
        </div>
      </div>`;
  }).join("");
  els.cloudList.innerHTML = `<div class="file-list">${rows}</div>` +
    (state.cloud.has_more ? `<div class="empty"><p>目录内容较多，仅显示前 1000 项。</p></div>` : "");
}

function renderCloudError(message) {
  els.crumbs.innerHTML = `<button class="crumb" type="button" data-path="/">我的网盘</button>`;
  els.cloudUp.disabled = true;
  els.cloudList.innerHTML = emptyState(
    "🔐",
    "暂时读不到网盘目录",
    `${message || "请稍后重试"}。若提示未登录，请让管理员先用 /pan login 登录。`,
  );
}

function fileIcon(name, isDir) {
  if (isDir) return "📁";
  const ext = String(name || "").split(".").pop().toLowerCase();
  if (["mp4", "mkv", "avi", "mov", "flv", "webm"].includes(ext)) return "🎬";
  if (["jpg", "jpeg", "png", "gif", "webp", "bmp"].includes(ext)) return "🖼️";
  if (["mp3", "flac", "wav", "aac", "m4a"].includes(ext)) return "🎵";
  if (["zip", "rar", "7z", "tar", "gz"].includes(ext)) return "🗜️";
  if (["pdf"].includes(ext)) return "📕";
  if (["doc", "docx", "txt", "md"].includes(ext)) return "📝";
  if (["xls", "xlsx", "csv"].includes(ext)) return "📊";
  if (["exe", "msi", "apk", "dmg"].includes(ext)) return "🧰";
  return "📄";
}

function emptyState(icon, title, desc) {
  return `<div class="empty">
    <span class="empty-icon" aria-hidden="true">${icon}</span>
    <strong>${escapeHtml(title)}</strong>
    <p>${escapeHtml(desc)}</p>
  </div>`;
}

/* ---- 标签切换与事件 ---- */

function setTab(tab) {
  state.tab = tab;
  document.querySelectorAll(".nav-item").forEach((item) => {
    item.classList.toggle("is-active", item.dataset.tab === tab);
  });
  ["downloads", "cloud", "settings"].forEach((name) => {
    const pane = document.getElementById(`pane-${name}`);
    if (pane) pane.hidden = name !== tab;
  });
  if (tab === "downloads") {
    loadOverview({ silent: true });
  } else if (tab === "cloud") {
    // 每次切到「我的网盘」都刷新一次；已有数据时静默刷新，不打断浏览
    loadCloud(state.path, { silent: Boolean(state.cloud) });
  } else if (state.settingsPane) {
    // 设置页每次进入都重新读一遍：可能在别的标签页改过配置
    state.settingsPane.load({ silent: Boolean(state.settingsPane) });
  }
}

function startPolling() {
  stopPolling();
  const tick = async () => {
    if (state.tab === "downloads" && document.visibilityState !== "hidden") {
      await loadOverview({ silent: true });
    }
    const active = Number(state.overview && state.overview.counts && state.overview.counts.active) || 0;
    state.timer = setTimeout(tick, active > 0 ? POLL_INTERVAL_MS : POLL_IDLE_MS);
  };
  state.timer = setTimeout(tick, POLL_INTERVAL_MS);
}

function stopPolling() {
  if (state.timer) clearTimeout(state.timer);
  state.timer = null;
}

async function handleCloudAction(button) {
  const act = button.dataset.act || "";
  const path = button.dataset.path || "";
  const name = button.dataset.name || "";
  if (act === "cloud_download") {
    await runAction(act, { path });
    return;
  }
  if (act === "cloud_rename") {
    const newName = await promptAction("重命名", `将「${name}」重命名为：`, name);
    if (!newName || newName === name) return;
    await runAction(act, { path, fs_id: button.dataset.fsId || "", name: newName });
    return;
  }
  if (act === "cloud_delete") {
    if (!(await confirmAction("删除文件", `确定删除「${name}」？\n删除后无法恢复。`, "删除"))) return;
    await runAction(act, { path, name });
  }
}

async function copyToClipboard(text) {
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制分享链接");
    return;
  } catch {
    // 沙箱/旧浏览器可能没有 clipboard 权限：退回选中复制
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  area.remove();
  toast(ok ? "已复制分享链接" : "复制失败，请手动选中链接复制");
}

async function handleLocalAction(button) {
  const act = button.dataset.act || "";
  const path = button.dataset.path || "";
  const name = button.dataset.name || "";
  if (act === "resume_download") {
    await runAction("resume_download", { path });
    return;
  }
  if (act === "copy_link") {
    await copyToClipboard(button.dataset.url || "");
    return;
  }
  if (act === "local_rename") {
    const newName = await promptAction("重命名本地文件", `将「${name}」重命名为：`, name);
    if (!newName || newName === name) return;
    await runAction(act, { path, name: newName });
    return;
  }
  if (act === "local_delete") {
    if (!(await confirmAction("删除本地文件", `确定删除「${name}」？\n只删除本地文件，云端不受影响。`, "删除"))) return;
    await runAction(act, { path, name });
  }
}

function bindEvents() {
  document.querySelectorAll(".nav-item").forEach((item) => {
    item.addEventListener("click", () => setTab(item.dataset.tab || "downloads"));
  });

  document.getElementById("refresh-downloads").addEventListener("click", () => loadOverview());
  els.loginBtn.addEventListener("click", startQrLogin);
  els.logoutBtn.addEventListener("click", logoutAccount);
  els.qrClose.addEventListener("click", closeQrModal);
  els.qrModal.addEventListener("click", (event) => {
    if (event.target === els.qrModal) closeQrModal();
  });
  els.shareParse.addEventListener("click", submitShareParse);
  els.shareDownload.addEventListener("click", submitShareDownload);
  els.shareList.addEventListener("change", updateShareSelection);
  els.shareSelectAll.addEventListener("click", () => {
    els.shareList.querySelectorAll("input[type=checkbox]").forEach((box) => {
      box.checked = true;
    });
    updateShareSelection();
  });
  els.shareSelectNone.addEventListener("click", () => {
    els.shareList.querySelectorAll("input[type=checkbox]").forEach((box) => {
      box.checked = false;
    });
    updateShareSelection();
  });
  [els.shareLink, els.sharePwd].forEach((input) => {
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        submitShareParse();
      }
    });
  });
  els.cloudSearch.addEventListener("input", () => {
    state.cloudFilter = els.cloudSearch.value || "";
    renderCloud();
  });
  els.cloudSort.addEventListener("change", () => {
    state.cloudSort = els.cloudSort.value || "name";
    renderCloud();
  });
  els.recentSearch.addEventListener("input", () => {
    state.recentFilter = els.recentSearch.value || "";
    if (state.overview) renderRecent(state.overview.recent || []);
  });
  document.getElementById("cloud-refresh").addEventListener("click", () => loadCloud(state.path));
  els.cloudMkdir.addEventListener("click", async () => {
    const name = await promptAction("新建文件夹", `在 ${state.path || "/"} 下新建文件夹：`, "新建文件夹", "创建");
    if (name) await runAction("cloud_mkdir", { path: state.path || "/", name });
  });
  els.cloudUp.addEventListener("click", () => {
    const current = state.path || "/";
    if (current === "/") return;
    const parts = current.split("/").filter(Boolean);
    parts.pop();
    loadCloud(parts.length ? `/${parts.join("/")}` : "/");
  });

  els.crumbs.addEventListener("click", (event) => {
    const target = event.target.closest(".crumb");
    if (target && target.dataset.path) loadCloud(target.dataset.path);
  });

  els.cloudList.addEventListener("click", (event) => {
    const action = event.target.closest("button[data-act]");
    if (action) {
      handleCloudAction(action);
      return;
    }
    const open = event.target.closest("button.file-open");
    if (open && open.dataset.path) loadCloud(open.dataset.path);
  });

  els.recentList.addEventListener("click", (event) => {
    const action = event.target.closest("button[data-act]");
    if (action) handleLocalAction(action);
  });

  els.activeList.addEventListener("click", (event) => {
    const action = event.target.closest("button[data-task-act]");
    if (action) handleTaskAction(action);
  });

  els.modalOk.addEventListener("click", () => {
    if (els.modalInput.hidden) {
      closeModal(true);
      return;
    }
    closeModal(els.modalInput.value.trim() || false);
  });
  els.modalCancel.addEventListener("click", () => closeModal(false));
  els.modalInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      closeModal(els.modalInput.value.trim() || false);
    }
  });
  els.modal.addEventListener("click", (event) => {
    if (event.target === els.modal) closeModal(false);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !els.modal.hidden) closeModal(false);
  });

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      stopPolling();
      return;
    }
    if (state.tab === "downloads") loadOverview({ silent: true });
    startPolling();
  });

  window.addEventListener("beforeunload", () => {
    stopPolling();
    if (state.toastTimer) clearTimeout(state.toastTimer);
  });
}

/* ---- 启动 ---- */

async function main() {
  const bridge = await waitForBridge();
  state.bridge = bridge;
  await bridge.ready();
  state.settingsPane = createSettingsPane({ apiGet, apiPost, toast, escapeHtml, formatSize, emptyState });
  bindEvents();
  els.activeList.innerHTML = `<div class="pane-loading" aria-label="加载中"><span class="spinner"></span></div>`;
  await loadOverview();
  startPolling();
}

main().catch((error) => {
  const message = error instanceof Error ? error.message : String(error);
  els.loginPill.classList.add("is-off");
  els.loginPill.querySelector(".pill-text").textContent = "无法连接";
  els.activeList.innerHTML = emptyState("⚠️", "无法加载页面", message);
});
