(() => {
  "use strict";

  const host = document.querySelector("#cookiecloud-view");
  if (!host) return;

  const statusList = host.querySelector("#cookiecloud-status");
  const statusPill = host.querySelector("#cookiecloud-status-pill");
  const errorLine = host.querySelector("#cookiecloud-error");
  const syncButton = host.querySelector("#cookiecloud-sync");
  const refreshButton = host.querySelector("#cookiecloud-refresh");
  let busy = false;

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

  function rows(status) {
    const result = [
      ["连接配置", status.configured ? "已填写 CookieCloud 地址和 KEY" : "未填写，请到账号与发布设置配置"],
      ["站点凭据", status.credential_configured ? "已保存 HDV 凭据" : "尚未获取到 HDV 凭据"],
      ["最近同步", formatTime(status.last_sync_at)],
      ["同步结果", status.last_status === "ok" ? "成功" : status.last_status === "error" ? "失败" : "尚未同步"]
    ];
    return result;
  }

  function render(status) {
    statusList.replaceChildren(...rows(status).map(([label, value]) => {
      const row = document.createElement("div");
      const term = document.createElement("dt");
      term.textContent = label;
      const detail = document.createElement("dd");
      detail.textContent = value;
      row.append(term, detail);
      return row;
    }));
    const ok = status.last_status === "ok" && status.credential_configured;
    const failed = status.last_status === "error";
    statusPill.textContent = ok ? "已同步" : failed ? "同步失败" : status.configured ? "待同步" : "未配置";
    statusPill.className = `status-pill ${ok ? "completed" : failed ? "failed" : "pending"}`;
    errorLine.textContent = status.last_error || "";
  }

  function setBusy(value) {
    busy = value;
    syncButton.disabled = value;
    refreshButton.disabled = value;
    syncButton.textContent = value ? "同步中…" : "立即同步";
  }

  async function refresh() {
    if (busy) return;
    setBusy(true);
    errorLine.textContent = "";
    try {
      render(await request("/api/v2/cookiecloud/status"));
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
      render(await request("/api/v2/cookiecloud/sync", {method: "POST", body: "{}"}));
      window.AppNotice?.show("CookieCloud 已同步");
    } catch (error) {
      errorLine.textContent = error.message;
      statusPill.textContent = "同步失败";
      statusPill.className = "status-pill failed";
      window.AppNotice?.show(`CookieCloud 同步失败：${error.message}`, true);
    } finally {
      setBusy(false);
    }
  }

  function openSettings() {
    if (typeof window.openSettingsPage === "function") window.openSettingsPage();
    else window.location.assign("/settings");
    window.SettingsPage?.openGroup?.("account");
  }

  syncButton.addEventListener("click", sync);
  refreshButton.addEventListener("click", refresh);
  host.querySelector("#cookiecloud-settings")?.addEventListener("click", openSettings);
  document.addEventListener("app:view", event => {
    if (event.detail?.view === "cookiecloud") refresh();
  });
  if (!host.classList.contains("hidden")) refresh();
})();
