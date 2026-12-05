/* 百度网盘视图：通过 AstrBot bridge 读取插件后端数据。 */

const BRIDGE_WAIT_ATTEMPTS = 20;
const BRIDGE_WAIT_INTERVAL_MS = 100;
const POLL_INTERVAL_MS = 5000;

const state = {
  bridge: null,
  tab: "downloads",
  path: "/",
  overview: null,
  cloud: null,
  cloudError: "",
  timer: null,
  toastTimer: null,
};

const els = {
  loginPill: document.getElementById("login-pill"),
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
  cloudUp: document.getElementById("cloud-up"),
  toast: document.getElementById("toast"),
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

/* ---- 概览 ---- */

async function loadOverview(options = {}) {
  try {
    const data = await apiGet("overview");
    state.overview = data;
    renderHeader(data);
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

  els.toolPill.textContent = data.tool_ready ? "工具就绪" : "工具未安装";
  els.toolPill.classList.toggle("is-off", !data.tool_ready);

  const count = Number(data.counts?.active || 0);
  els.activeBadge.textContent = String(count);
  els.activeBadge.hidden = count === 0;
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
    const percent = Math.max(0, Math.min(100, Number(task.percent) || 0));
    const active = task.phase === "下载中";
    const progressClass = active && total > 0 ? "" : " is-pending";
    const width = active && total > 0 ? percent : 0;
    const side = active && total > 0
      ? `<div class="task-percent">${percent.toFixed(1)}%</div>
         <div class="task-size">${escapeHtml(formatSize(current))} / ${escapeHtml(formatSize(total))}</div>`
      : `<div class="task-percent">—</div><div class="task-size">${escapeHtml(task.phase || "")}</div>`;
    return `
      <div class="task">
        <div class="task-icon" aria-hidden="true">${taskIcon(task.phase)}</div>
        <div class="task-body">
          <div class="task-title">
            <span>${escapeHtml(task.label)}</span>
            ${task.uid ? `<span class="task-uid">${escapeHtml(task.uid)}</span>` : ""}
          </div>
          <div class="task-meta">${escapeHtml(task.phase || "下载中")} · 已用时 ${escapeHtml(formatElapsed(task.elapsed))}</div>
          <div class="progress${progressClass}"><span style="width:${width}%"></span></div>
        </div>
        <div class="task-side">${side}</div>
      </div>`;
  }).join("");
}

function renderRecent(files) {
  els.recentHint.textContent = files.length ? "最近 50 个文件" : "";
  if (!files.length) {
    els.recentList.innerHTML = emptyState("📄", "还没有下载记录", "下载完成的文件会出现在这里。");
    return;
  }
  els.recentList.innerHTML = `<div class="file-list">${files.map((file) => `
    <div class="file-row">
      <span class="file-icon" aria-hidden="true">${fileIcon(file.name, false)}</span>
      <div class="file-main">
        <span class="file-name">${escapeHtml(file.name)}</span>
        <span class="file-path" title="${escapeHtml(file.path)}">${escapeHtml(file.path)}</span>
      </div>
      <span class="file-size">${escapeHtml(formatSize(file.size))}</span>
      <span class="file-time">${escapeHtml(formatTime(file.mtime))}</span>
    </div>`).join("")}</div>`;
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

function renderCloud() {
  if (!state.cloud) {
    renderCloudError(state.cloudError || "暂时无法读取网盘目录");
    return;
  }
  const path = state.cloud.path || "/";
  const items = state.cloud.items || [];
  renderCrumbs(path);
  els.cloudUp.disabled = path === "/";
  els.cloudUp.dataset.path = path;
  if (!items.length) {
    els.cloudList.innerHTML = emptyState("📂", "这个目录是空的", "换一个目录看看，或在聊天里把文件转存到网盘。");
    return;
  }
  const rows = items.map((item) => {
    const icon = fileIcon(item.name, item.is_dir);
    const size = item.is_dir ? "—" : formatSize(item.size);
    const time = formatTime(item.mtime);
    if (item.is_dir) {
      return `
        <button class="file-row" type="button" data-path="${escapeHtml(item.path)}">
          <span class="file-icon is-dir" aria-hidden="true">${icon}</span>
          <span class="file-main">
            <span class="file-name">${escapeHtml(item.name)}</span>
            <span class="file-path">文件夹</span>
          </span>
          <span class="file-size">${size}</span>
          <span class="file-time">${time}</span>
        </button>`;
    }
    return `
      <div class="file-row">
        <span class="file-icon" aria-hidden="true">${icon}</span>
        <div class="file-main">
          <span class="file-name">${escapeHtml(item.name)}</span>
          <span class="file-path" title="${escapeHtml(item.path)}">${escapeHtml(item.path)}</span>
        </div>
        <span class="file-size">${size}</span>
        <span class="file-time">${time}</span>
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
  document.getElementById("pane-downloads").hidden = tab !== "downloads";
  document.getElementById("pane-cloud").hidden = tab !== "cloud";
  if (tab === "downloads") {
    loadOverview({ silent: true });
  } else {
    // 每次切到「我的网盘」都刷新一次；已有数据时静默刷新，不打断浏览
    loadCloud(state.path, { silent: Boolean(state.cloud) });
  }
}

function startPolling() {
  stopPolling();
  state.timer = setInterval(() => {
    if (state.tab === "downloads" && document.visibilityState !== "hidden") {
      loadOverview({ silent: true });
    }
  }, POLL_INTERVAL_MS);
}

function stopPolling() {
  if (state.timer) clearInterval(state.timer);
  state.timer = null;
}

function bindEvents() {
  document.querySelectorAll(".nav-item").forEach((item) => {
    item.addEventListener("click", () => setTab(item.dataset.tab || "downloads"));
  });

  document.getElementById("refresh-downloads").addEventListener("click", () => loadOverview());
  document.getElementById("cloud-refresh").addEventListener("click", () => loadCloud(state.path));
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
    const row = event.target.closest("button.file-row");
    if (row && row.dataset.path) loadCloud(row.dataset.path);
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
  bindEvents();
  els.activeList.innerHTML = `<div class="empty"><p>正在加载…</p></div>`;
  await loadOverview();
  startPolling();
}

main().catch((error) => {
  const message = error instanceof Error ? error.message : String(error);
  els.loginPill.classList.add("is-off");
  els.loginPill.querySelector(".pill-text").textContent = "无法连接";
  els.activeList.innerHTML = emptyState("⚠️", "无法加载页面", message);
});
