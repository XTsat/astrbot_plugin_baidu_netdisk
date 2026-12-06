/* 设置页：字段与取值范围全部由后端按 _conf_schema.json 生成（见 core/settings.py），
   这里只负责渲染、收集改动与提交——新增配置项不用改这个文件。 */

const SAVE_SUCCESS_TIP = "配置已保存";
// 「今日用量」不是配置项，但需要在左栏有个自己的位置，别跟着每个分类重复显示
const USAGE_SECTION = "__usage__";

export function createSettingsPane({ apiGet, apiPost, toast, escapeHtml, formatSize, emptyState }) {
  const els = {
    nav: document.getElementById("settings-nav"),
    groups: document.getElementById("settings-groups"),
    dirty: document.getElementById("settings-dirty"),
    save: document.getElementById("settings-save"),
    reset: document.getElementById("settings-reset"),
    reload: document.getElementById("settings-reload"),
    usage: document.getElementById("settings-usage"),
    usageList: document.getElementById("usage-list"),
    usageHint: document.getElementById("usage-hint"),
  };

  const state = {
    data: null,
    dirty: new Map(),
    loading: false,
    group: "",  // 当前分类：左栏切换，一次只渲染一组字段
  };

  function fieldInputId(key) {
    return `field-${key}`;
  }

  function markDirty(key, value) {
    state.dirty.set(key, value);
    const row = els.groups.querySelector(`[data-key="${key}"]`);
    if (row) row.classList.add("is-dirty");
    const count = state.dirty.size;
    els.save.disabled = count === 0;
    els.dirty.hidden = count === 0;
    els.dirty.textContent = count ? `未保存 ${count} 项` : "";
  }

  function flagHtml(field) {
    const flags = [];
    if (field.restart) flags.push(`<span class="field-flag is-restart">需重载生效</span>`);
    if (field.danger) flags.push(`<span class="field-flag is-danger">有风险</span>`);
    return flags.join("");
  }

  function currentValue(field) {
    // 有未保存的改动就用改动值：切换分类重新渲染时不能把它冲掉
    if (state.dirty.has(field.key)) return state.dirty.get(field.key);
    return field.value === undefined || field.value === null ? "" : field.value;
  }

  function controlHtml(field) {
    const id = fieldInputId(field.key);
    const value = currentValue(field);
    if (field.type === "bool") {
      return `<label class="switch">
        <input type="checkbox" id="${id}" data-key="${escapeHtml(field.key)}" data-type="bool"${value ? " checked" : ""} />
        <span class="switch-track" aria-hidden="true"><span class="switch-thumb"></span></span>
        <span class="switch-text">${value ? "已开启" : "已关闭"}</span>
      </label>`;
    }
    if (field.type === "select") {
      const options = field.options.map((opt, index) => {
        const label = field.labels[index] || opt;
        const selected = String(value) === String(opt) ? " selected" : "";
        return `<option value="${escapeHtml(opt)}"${selected}>${escapeHtml(label)}</option>`;
      }).join("");
      return `<select class="select-input" id="${id}" data-key="${escapeHtml(field.key)}" data-type="select">${options}</select>`;
    }
    if (field.type === "provider") {
      const options = [`<option value="">跟随当前会话的对话模型</option>`]
        .concat((state.data.providers || []).map((item) => {
          const selected = String(value) === String(item.id) ? " selected" : "";
          return `<option value="${escapeHtml(item.id)}"${selected}>${escapeHtml(item.label)}</option>`;
        }))
        .concat(value && !(state.data.providers || []).some((item) => item.id === value)
          ? [`<option value="${escapeHtml(value)}" selected>${escapeHtml(value)}（当前，已不在列表里）</option>`]
          : [])
        .join("");
      return `<select class="select-input" id="${id}" data-key="${escapeHtml(field.key)}" data-type="provider">${options}</select>`;
    }
    if (field.type === "int") {
      const attrs = [
        field.min === null || field.min === undefined ? "" : ` min="${field.min}"`,
        field.max === null || field.max === undefined ? "" : ` max="${field.max}"`,
        field.step ? ` step="${field.step}"` : "",
      ].join("");
      const range = field.min !== null && field.min !== undefined && field.max !== null && field.max !== undefined
        ? `${field.min} ~ ${field.max}`
        : "";
      return `<input class="text-input text-input--num" type="number"${attrs} inputmode="numeric"
        id="${id}" data-key="${escapeHtml(field.key)}" data-type="int"
        value="${escapeHtml(value)}" placeholder="${escapeHtml(String(field.default ?? 0))}" />`
        + (range ? `<span class="field-unit">${escapeHtml(range)}</span>` : "");
    }
    if (field.type === "secret") {
      const status = field.is_set
        ? `<span class="field-badge is-set">${escapeHtml(field.preview || "已设置")}</span>`
        : `<span class="field-badge">未设置</span>`;
      return `<div class="secret-row">
        <input class="text-input" type="password" autocomplete="off"
          id="${id}" data-key="${escapeHtml(field.key)}" data-type="secret"
          placeholder="${field.is_set ? "留空表示不修改" : "填写后保存"}" />
        <button class="icon-btn is-danger" type="button" data-clear-key="${escapeHtml(field.key)}"${
          field.is_set ? "" : " hidden"}>清除</button>
        ${status}
      </div>`;
    }
    return `<input class="text-input" type="text" autocomplete="off"
      id="${id}" data-key="${escapeHtml(field.key)}" data-type="text"
      value="${escapeHtml(value)}" placeholder="${escapeHtml(String(field.default ?? ""))}" />`;
  }

  function groupHtml(group) {
    const fields = group.fields.map((field) => `
      <div class="field${field.danger ? " is-danger" : ""}${state.dirty.has(field.key) ? " is-dirty" : ""}"
        data-key="${escapeHtml(field.key)}">
        <div class="field-main">
          <label class="field-title" for="${fieldInputId(field.key)}">${escapeHtml(field.title)}${flagHtml(field)}</label>
          ${field.hint ? `<p class="field-hint">${escapeHtml(field.hint)}</p>` : ""}
          <code class="field-key">${escapeHtml(field.key)}</code>
        </div>
        <div class="field-control">${controlHtml(field)}</div>
      </div>`).join("");
    return `<section class="card settings-group" data-group="${escapeHtml(group.id)}">
      <div class="card-head">
        <h2>${escapeHtml(group.title)}</h2>
        ${group.hint ? `<span class="card-hint">${escapeHtml(group.hint)}</span>` : ""}
      </div>
      <div class="field-list">${fields}</div>
    </section>`;
  }

  function renderUsage(usage) {
    const rows = usage.rows || [];
    const limits = [];
    if (Number(usage.count_limit) > 0) limits.push(`每人每日 ${usage.count_limit} 次`);
    if (Number(usage.mb_limit) > 0) limits.push(`每人每日 ${formatSize(Number(usage.mb_limit) * 1024 * 1024)}`);
    els.usageHint.textContent = limits.length
      ? `${usage.day} · 限制：${limits.join(" / ")}`
      : `${usage.day} · 未设置每日限额`;
    if (!rows.length) {
      els.usageList.innerHTML = emptyState("📊", "今天还没有下载记录", "有用户下载后，这里会列出每人的次数与流量。");
      return;
    }
    els.usageList.innerHTML = `<div class="usage-list">${rows.map((row) => {
      // 网页面板发起的下载没有聊天用户 ID，插件按 webui 记账：这里标清楚免得看着像陌生人
      const name = row.uid === "webui" ? "网页面板下载" : row.uid;
      return `
      <div class="usage-row">
        <span class="usage-uid" title="${escapeHtml(row.uid)}">${escapeHtml(name)}</span>
        <span class="usage-count">${escapeHtml(String(row.count))} 次</span>
        <span class="usage-bytes">${escapeHtml(formatSize(row.bytes))}</span>
        <button class="icon-btn is-danger" type="button" data-usage-reset="${escapeHtml(row.uid)}">清零</button>
      </div>`;
    }).join("")}</div>`
      + (usage.total > rows.length
        ? `<div class="empty"><p>共 ${usage.total} 位用户，仅显示前 ${rows.length} 位。</p></div>`
        : "");
  }

  function renderPane() {
    const groups = (state.data && state.data.groups) || [];
    const active = groups.find((group) => group.id === state.group);
    const showUsage = state.group === USAGE_SECTION;
    els.usage.hidden = !showUsage;
    els.groups.innerHTML = !showUsage && active ? groupHtml(active) : "";
  }

  function render() {
    const data = state.data;
    if (!data) return;
    renderUsage(data.usage || {});
    const groups = data.groups || [];
    if (state.group !== USAGE_SECTION && !groups.some((group) => group.id === state.group)) {
      state.group = groups.length ? groups[0].id : "";
    }
    els.nav.innerHTML = [
      ...groups.map((group) => `
      <button class="settings-nav-item${group.id === state.group ? " is-active" : ""}"
        type="button" data-group="${escapeHtml(group.id)}">
        <span>${escapeHtml(group.title)}</span>
      </button>`),
      `<span class="settings-nav-divider" aria-hidden="true"></span>`,
      `<button class="settings-nav-item${state.group === USAGE_SECTION ? " is-active" : ""}"
        type="button" data-group="${USAGE_SECTION}">
        <span>今日用量</span>
      </button>`,
    ].join("");
    renderPane();
    state.dirty.clear();
    els.save.disabled = true;
    els.save.textContent = "保存修改";
    els.dirty.hidden = true;
  }

  async function load(options = {}) {
    if (state.loading) return;
    state.loading = true;
    els.save.disabled = true;
    if (!options.silent) {
      els.groups.innerHTML = `<div class="pane-loading" aria-label="加载中"><span class="spinner"></span></div>`;
    }
    try {
      const data = await apiGet("settings");
      state.data = data || null;
      render();
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      els.groups.innerHTML = emptyState("⚙️", "读不到插件设置", message);
      els.dirty.hidden = true;
      if (!options.silent) toast(`读取设置失败：${message}`);
    } finally {
      state.loading = false;
    }
  }

  async function save() {
    if (!state.dirty.size) {
      toast("还没有改动");
      return;
    }
    const values = Object.fromEntries(state.dirty);
    els.save.disabled = true;
    els.save.textContent = "保存中…";
    try {
      const result = await apiPost("settings/save", { values });
      toast((result && result.message) || SAVE_SUCCESS_TIP);
      await load({ silent: true });
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      toast(`保存失败：${message}`);
      els.save.disabled = state.dirty.size === 0;
    }
  }

  function readValue(input) {
    const type = input.dataset.type;
    if (type === "bool") return input.checked;
    if (type === "int") return input.value.trim();
    return input.value.trim();
  }

  function bindEvents() {
    els.groups.addEventListener("input", (event) => {
      const input = event.target.closest("[data-key]");
      if (!input) return;
      if (input.dataset.type === "bool") {
        const text = input.parentElement.querySelector(".switch-text");
        if (text) text.textContent = input.checked ? "已开启" : "已关闭";
      }
      markDirty(input.dataset.key, readValue(input));
    });
    els.groups.addEventListener("change", (event) => {
      const input = event.target.closest("[data-key]");
      if (!input || input.dataset.type === "bool") return;
      markDirty(input.dataset.key, readValue(input));
    });
    els.groups.addEventListener("click", (event) => {
      const clearBtn = event.target.closest("[data-clear-key]");
      if (!clearBtn) return;
      const key = clearBtn.dataset.clearKey;
      const input = document.getElementById(fieldInputId(key));
      if (input) input.value = "";
      markDirty(key, "");
      clearBtn.hidden = true;
      toast("保存后该凭证会被清空");
    });
    els.nav.addEventListener("click", (event) => {
      const item = event.target.closest("[data-group]");
      if (!item || item.dataset.group === state.group) return;
      state.group = item.dataset.group;
      els.nav.querySelectorAll("[data-group]").forEach((btn) => {
        btn.classList.toggle("is-active", btn.dataset.group === state.group);
      });
      renderPane();
    });
    els.usageList.addEventListener("click", async (event) => {
      const btn = event.target.closest("[data-usage-reset]");
      if (!btn) return;
      const uid = btn.dataset.usageReset || "";
      btn.disabled = true;
      try {
        const result = await apiPost("action", { op: "usage_reset", uid });
        toast((result && result.message) || "已清零");
        await load({ silent: true });
      } catch (error) {
        btn.disabled = false;
        toast(`清零失败：${error instanceof Error ? error.message : String(error)}`);
      }
    });
    els.save.addEventListener("click", save);
    els.reset.addEventListener("click", () => {
      if (!state.dirty.size) return;
      render();
      toast("已放弃未保存的修改");
    });
    els.reload.addEventListener("click", () => load());
  }

  bindEvents();
  return { load };
}
