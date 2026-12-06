/* CookieCloud multi-site sync: connection status, sync action and site CRUD. */
(() => {
  "use strict";

  const host = document.querySelector("#cookiecloud-view");
  if (!host) return;

  const statusList = host.querySelector("#cookiecloud-status");
  const statusPill = host.querySelector("#cookiecloud-status-pill");
  const errorLine = host.querySelector("#cookiecloud-error");
  const syncButton = host.querySelector("#cookiecloud-sync");
  const refreshButton = host.querySelector("#cookiecloud-refresh");
  const addSiteButton = host.querySelector("#cookiecloud-add-site");
  const sitesBody = host.querySelector("#cookiecloud-sites-body");
  let busy = false;

  function node(tag, text, cls) {
    const item = document.createElement(tag);
    if (text !== undefined && text !== null) item.textContent = String(text);
    if (cls) item.className = cls;
    return item;
  }

  function csrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.content || "";
  }

  async function request(url, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = new Headers(options.headers || {});
    if (options.body && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    if (!["GET", "HEAD"].includes(method)) {
      const token = csrfToken();
      if (token) headers.set("X-CSRF-Token", token);
    }
    const response = await fetch(url, {cache: "no-store", ...options, method, headers});
    let data = {};
    try { data = await response.json(); } catch { /* empty response */ }
    if (response.status === 401) {
      window.location.assign("/");
      throw new Error("登录已失效");
    }
    if (!response.ok) {
      const detail = data.detail;
      throw new Error(detail?.message || (typeof detail === "string" ? detail : `请求失败（${response.status}）`));
    }
    return data;
  }

  function formatTime(value) {
    if (!value) return "尚未同步";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hourCycle: "h23"
    }).format(date);
  }

  function statusMeta(item) {
    if (!item) return {label: "未知", cls: "pending"};
    if (item.last_status === "ok") return {label: "已同步", cls: "completed"};
    if (item.last_status === "error") return {label: "失败", cls: "failed"};
    return {label: "尚未同步", cls: "pending"};
  }

  function renderSyncResult(status) {
    const rows = [
      ["连接配置", status.configured ? "已填写 CookieCloud 地址和 KEY" : "未填写，请到账号与发布设置配置"]
    ];
    const updated = Number(status.updated_count || 0);
    const created = Number(status.created_count || 0);
    const skipped = Number(status.skipped_count ?? status.unmatched_count ?? 0);
    const summary = [];
    if (updated) summary.push(`更新 ${updated} 个站点`);
    if (created) summary.push(`自动发现 ${created} 个新站点`);
    if (skipped) summary.push(`${skipped} 个空 Cookie 域名已跳过`);
    rows.push(["同步结果", summary.length ? summary.join("，") : status.message || "尚未同步"]);
    statusList.replaceChildren(...rows.map(([label, value]) => {
      const row = document.createElement("div");
      row.append(node("dt", label), node("dd", value));
      return row;
    }));
    const failed = status.items?.some(item => item.last_status === "error");
    statusPill.textContent = failed ? "部分失败" : updated ? "已同步" : status.configured ? "待同步" : "未配置";
    statusPill.className = `status-pill ${failed ? "failed" : updated ? "completed" : status.configured ? "pending" : "pending"}`;
    errorLine.textContent = status.items?.find(item => item.last_error)?.last_error || "";
  }

  function credentialCell(item) {
    return node("span", item.credential_configured ? "已保存" : "未获取", item.credential_configured ? "cookiecloud-cred-yes" : "cookiecloud-cred-no");
  }

  function statusCell(item) {
    const meta = statusMeta(item);
    return node("span", meta.label, `status-pill ${meta.cls}`);
  }

  function actionCell(item) {
    const actions = node("div", null, "cookiecloud-actions");
    const edit = node("button", "编辑", "button ghost small");
    edit.type = "button";
    edit.addEventListener("click", () => openSiteDialog(item));
    const remove = node("button", "删除", "button ghost small danger-text");
    remove.type = "button";
    remove.addEventListener("click", () => removeSite(item));
    actions.append(edit, remove);
    return actions;
  }

  function siteRow(item) {
    const row = document.createElement("tr");
    const cells = [
      node("td", item.site, "cookiecloud-site-code"),
      node("td", item.nickname || "—"),
      node("td", item.base_url || "—", "cookiecloud-muted"),
      node("td").append(credentialCell(item)),
      node("td", formatTime(item.last_sync_at)),
      node("td").append(statusCell(item)),
      node("td").append(actionCell(item))
    ];
    cells.forEach(cell => row.append(cell));
    return row;
  }

  function renderSites(items) {
    if (!items || !items.length) {
      sitesBody.replaceChildren(node("td", "还没有站点。点击“立即同步”会自动发现 CookieCloud 中保存的所有站点，无需逐个添加。", "cookiecloud-empty"));
      return;
    }
    sitesBody.replaceChildren(...items.map(siteRow));
  }

  function setBusy(value) {
    busy = value;
    syncButton.disabled = value;
    refreshButton.disabled = value;
    addSiteButton.disabled = value;
    syncButton.textContent = value ? "同步中…" : "立即同步";
  }

  async function refresh() {
    if (busy) return;
    setBusy(true);
    errorLine.textContent = "";
    try {
      const status = await request("/api/v2/cookiecloud/status");
      renderSyncResult(status);
      renderSites(status.items);
    } catch (error) {
      errorLine.textContent = error.message;
      statusPill.textContent = "读取失败";
      statusPill.className = "status-pill failed";
    } finally {
      setBusy(false);
    }
  }

  async function sync() {
    if (busy) return;
    setBusy(true);
    errorLine.textContent = "";
    try {
      const status = await request("/api/v2/cookiecloud/sync", {method: "POST", body: "{}"});
      renderSyncResult(status);
      renderSites(status.items);
      window.AppNotice?.show(`CookieCloud 已同步：${status.message || "完成"}`);
    } catch (error) {
      errorLine.textContent = error.message;
      statusPill.textContent = "同步失败";
      statusPill.className = "status-pill failed";
      window.AppNotice?.show(`CookieCloud 同步失败：${error.message}`, true);
      refresh();
    } finally {
      setBusy(false);
    }
  }

  function openSiteDialog(item) {
    const editing = Boolean(item);
    const form = document.createElement("form");
    form.className = "cookiecloud-dialog-form";
    const title = node("h2", editing ? `编辑站点 ${item.site}` : "添加站点");
    title.style.margin = "0";
    form.append(title);

    function field(label, key, value, placeholder, disabled) {
      const wrap = document.createElement("label");
      wrap.append(node("span", label));
      const input = document.createElement("input");
      input.name = key;
      input.value = value || "";
      input.placeholder = placeholder || "";
      input.disabled = Boolean(disabled);
      wrap.append(input);
      form.append(wrap);
      return input;
    }

    const siteInput = field("站点标识（site）", "site", editing ? item.site : "", "例如 hdv", editing);
    if (!editing) siteInput.placeholder = "例如 hdv 或 mypt";
    const nicknameInput = field("昵称", "nickname", editing ? item.nickname : "", "例如 HDV");
    const baseInput = field("CookieCloud 域名", "base_url", editing ? item.base_url : "", "例如 https://hdvideo.top");
    const error = node("p", "", "form-error");
    form.append(error);

    const actions = node("div", null, "button-row");
    const cancel = node("button", "取消", "button ghost");
    cancel.type = "button";
    cancel.addEventListener("click", () => window.closeModal());
    const save = node("button", editing ? "保存修改" : "添加站点", "button primary");
    save.type = "submit";
    actions.append(cancel, save);
    form.append(actions);

    form.addEventListener("submit", async event => {
      event.preventDefault();
      save.disabled = true;
      error.textContent = "";
      const payload = {
        site: siteInput.value.trim(),
        nickname: nicknameInput.value.trim(),
        base_url: baseInput.value.trim()
      };
      try {
        if (editing) {
          await request(`/api/v2/cookiecloud/sites/${encodeURIComponent(item.site)}`, {
            method: "PATCH",
            body: JSON.stringify({nickname: payload.nickname, base_url: payload.base_url})
          });
          window.AppNotice?.show(`站点 ${item.site} 已更新`);
        } else {
          await request("/api/v2/cookiecloud/sites", {
            method: "POST",
            body: JSON.stringify(payload)
          });
          window.AppNotice?.show(`站点 ${payload.site} 已添加`);
        }
        window.closeModal();
        refresh();
      } catch (err) {
        error.textContent = err.message || "保存失败";
        save.disabled = false;
      }
    });
    window.showModal(form);
    if (!editing) siteInput.focus();
    else nicknameInput.focus();
  }

  async function removeSite(item) {
    if (!confirm(`删除站点“${item.site}”及其已保存的凭据？此操作不影响 CookieCloud 中的数据。`)) return;
    try {
      await request(`/api/v2/cookiecloud/sites/${encodeURIComponent(item.site)}`, {method: "DELETE"});
      window.AppNotice?.show(`站点 ${item.site} 已删除`);
      refresh();
    } catch (error) {
      errorLine.textContent = error.message;
      window.AppNotice?.show(error.message, true);
    }
  }

  function openSettings() {
    if (typeof window.openSettingsPage === "function") window.openSettingsPage();
    else window.location.assign("/settings");
    window.SettingsPage?.openGroup?.("account");
  }

  syncButton.addEventListener("click", sync);
  refreshButton.addEventListener("click", refresh);
  addSiteButton.addEventListener("click", () => openSiteDialog(null));
  host.querySelector("#cookiecloud-settings")?.addEventListener("click", openSettings);
  document.addEventListener("app:view", event => {
    if (event.detail?.view === "cookiecloud") refresh();
  });
  if (!host.classList.contains("hidden")) refresh();
})();
