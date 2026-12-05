/* One-click pipeline workbench: paste a link, watch durable progress, use the ready snapshot. */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const node = (tag, text, cls) => {
    const item = document.createElement(tag);
    if (text != null) item.textContent = text;
    if (cls) item.className = cls;
    return item;
  };
  const statuses = {
    queued: "排队中", parsing: "解析中", downloading: "下载中", finalizing: "自动制作中",
    needs_action: "需要处理", ready: "待发布资料已就绪", failed: "失败", cancelled: "已取消"
  };
  const stages = [
    ["resolve", "解析"], ["download", "下载"], ["metadata", "资料匹配"],
    ["screenshots", "截图"], ["report", "媒体报告"], ["torrent", "制种"], ["snapshot", "发布资料"]
  ];
  const publicationStatuses = {
    queued: "待发布", uploading: "上传中", uploaded: "已发布待做种", seeding: "做种中",
    seed_failed: "已发布，做种失败", failed: "发布失败", auth_required: "需要登录", needs_review: "需要核对"
  };
  const stageNames = Object.fromEntries(stages);
  const stageLabels = {...stageNames, finalizing: "自动制作", ready: "发布资料"};
  const itemStatus = {queued: "排队", running: "下载中", completed: "完成", failed: "失败", cancelled: "取消"};
  let runs = [], current = null, publication = null, timer = null, busy = false;

  function button(label, run, cls = "button ghost small") {
    const item = node("button", label, cls);
    item.type = "button";
    item.onclick = async () => {
      if (item.disabled) return;
      item.disabled = true;
      try { await run(); } catch (error) { notice(error.message, true); }
      finally { item.disabled = false; }
    };
    return item;
  }
  function notice(text, error = false) {
    if (window.AppNotice) AppNotice.show(text, error);
    else if (error) alert(text);
  }
  function time(value) {
    if (!value) return "";
    const date = new Date(value);
    return Number.isNaN(date.valueOf()) ? "" : date.toLocaleString("zh-CN", {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"});
  }
  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const area = node("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.cssText = "position:fixed;top:-1000px;left:-1000px;opacity:0";
    document.body.append(area);
    area.select();
    const copied = document.execCommand("copy");
    area.remove();
    if (!copied) throw new Error("复制失败，请手动选择文本");
  }
  function finalizingPosition(run) {
    const stepKeys = ["metadata", "screenshots", "report", "torrent", "snapshot"];
    const steps = run.state && run.state.steps || {};
    const cursor = stepKeys.findIndex(key => steps[key] !== "done");
    return cursor < 0 ? stages.length - 1 : cursor + 2;
  }
  function stepState(run, index) {
    if (run.status === "ready") return "done";
    if (run.status === "cancelled") return "cancelled";
    if (run.status === "needs_action") {
      const stage = run.stage || "resolve";
      const position = stage === "finalizing"
        ? finalizingPosition(run)
        : stages.findIndex(([key]) => key === stage || key === "snapshot" && stage === "ready");
      if (position < 0) return index === 0 ? "error" : "pending";
      return index < position ? "done" : index === position ? "error" : "pending";
    }
    if (run.status === "queued" || run.status === "parsing") return index === 0 ? "active" : "pending";
    if (run.status === "downloading") return index === 0 ? "done" : index === 1 ? "active" : "pending";
    if (run.status === "finalizing") {
      const position = finalizingPosition(run);
      return index < position ? "done" : index === position ? "active" : "pending";
    }
    return "pending";
  }
  function renderTimeline(run) {
    const timeline = node("ol", null, "pipeline-steps");
    stages.forEach(([key, label], index) => {
      const state = stepState(run, index);
      const item = node("li", null, `pipeline-step ${state}`);
      item.append(node("span", String(index + 1), "pipeline-step-index"), node("span", label));
      timeline.append(item);
    });
    return timeline;
  }
  function snapshotActions(run) {
    const actions = node("div", null, "button-row pipeline-snapshot-actions");
    const snapshot = run.snapshot || {};
    if (snapshot.release_title) actions.append(node("p", snapshot.release_title, "pipeline-release-title"));
    if (snapshot.bbcode) {
      actions.append(button("复制 BBCode", async () => {
        await copyText(snapshot.bbcode);
        notice("BBCode 已复制");
      }, "button secondary small"));
    }
    for (const artifact of run.artifacts || []) {
      if (!artifact.url) continue;
      let url;
      try { url = new URL(artifact.url, location.href); } catch { continue; }
      if (!["http:", "https:"].includes(url.protocol)) continue;
      const labels = {torrent: "下载种子", report: "查看媒体报告", screenshot: "打开截图", collage: "打开拼图"};
      if (!labels[artifact.kind]) continue;
      const link = node("a", labels[artifact.kind], "button ghost small");
      link.href = url.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      actions.append(link);
    }
    if (snapshot.warnings && snapshot.warnings.length) {
      actions.append(node("p", snapshot.warnings.slice(0, 3).join("；"), "muted"));
    }
    return actions;
  }
  function openPublish(run = current) {
    if (!run) return;
    if (typeof openBusinessView === "function") {
      openBusinessView("publish", {state: {pipelineId: run.id}});
    }
  }
  async function publicationAction(action) {
    if (!publication) return;
    if (action === "open") { openPublish(current); return; }
    if (action === "account") {
      if (typeof openSettingsPage === "function") openSettingsPage();
      await window.SettingsPage?.openGroup("account");
      return;
    }
    if (action === "sync") await api("/api/v2/cookiecloud/sync", {method: "POST"});
    else if (action === "retry") publication = await api(`/api/v2/pt/publications/${encodeURIComponent(publication.id)}/retry`, {method: "POST"});
    else if (action === "retry-seed") publication = await api(`/api/v2/pt/publications/${encodeURIComponent(publication.id)}/retry-seed`, {method: "POST"});
    await load();
  }
  function publicationCard(run) {
    const card = node("section", null, "pipeline-publication");
    const head = node("div", null, "pipeline-publication-head");
    head.append(node("h4", "发布与做种"), node("span", publicationStatuses[publication?.status] || (publication ? publication.status : "待确认"), `status-pill ${publication?.status || "pending"}`));
    card.append(head);
    if (!publication) {
      card.append(node("p", ["ready", "needs_action"].includes(run.status)
        ? "发布资料已准备。打开工作台核对标题和简介，确认后由后台自动上传 HDV 并加入 qBittorrent 做种。"
        : "自动流程完成制种和发布资料后，这里会显示发布与做种进度。", "muted"));
      const actions = node("div", null, "button-row");
      actions.append(button("打开发种工作台", async () => openPublish(run), "button primary small"));
      card.append(actions);
      return card;
    }
    const details = node("div", null, "pipeline-publication-detail");
    details.append(node("p", `${publicationStatuses[publication.status] || publication.status} · ${time(publication.updated_at)}`, "muted"));
    if (publication.hdv_url) {
      const link = node("a", "打开 HDV 发布页", "pipeline-publication-link");
      link.href = publication.hdv_url; link.target = "_blank"; link.rel = "noopener noreferrer";
      details.append(link);
    }
    if (publication.error) details.append(node("p", publication.error, "form-error"));
    if (publication.warnings?.length) details.append(node("p", publication.warnings.slice(0, 2).join("；"), "muted"));
    if (["queued", "uploading", "uploaded"].includes(publication.status)) {
      details.append(node("p", publication.status === "uploading" ? "后台正在上传 HDV…" : publication.status === "uploaded" ? "已发布，后台正在解析官方种子并加入 qBittorrent。" : "发布任务已排队，后台会自动开始。", "muted"));
    } else if (publication.status === "seeding") {
      details.append(node("p", "已完成发布并加入 qBittorrent 做种。", "muted"));
    }
    card.append(details);
    const actions = node("div", null, "button-row");
    if (["failed", "auth_required"].includes(publication.status) && !publication.hdv_url) actions.append(button("重试上传", () => publicationAction("retry"), "button primary small"));
    if (publication.status === "seed_failed") actions.append(button("重试做种", () => publicationAction("retry-seed"), "button primary small"));
    if (publication.status === "auth_required") {
      actions.append(button("立即同步 CookieCloud", () => publicationAction("sync")));
      actions.append(button("账号设置", () => publicationAction("account")));
    }
    if (["needs_review", "seed_failed"].includes(publication.status)) actions.append(button("打开发种工作台", () => openPublish(run)));
    if (actions.children.length) card.append(actions);
    return card;
  }
  async function removeRun(run) {
    const label = run.title || `流程 ${run.id.slice(0, 8)}`;
    const message = `删除流程“${label}”？将取消未完成的下载与制作任务，已下载文件保留在磁盘上，记录与发布资料快照一并删除。`;
    if (!confirm(message)) return;
    try {
      await api(`/api/v2/pipelines/${encodeURIComponent(run.id)}`, {method: "DELETE"});
      if (current && current.id === run.id) { current = null; publication = null; }
      notice("流程已删除");
      await load();
    } catch (error) {
      notice(error.message, true);
    }
  }
  function renderCurrent() {
    const host = $("pipeline-current");
    if (!host) return;
    host.replaceChildren();
    if (!current) {
      host.append(node("p", "还没有自动流程。把 B 站链接粘贴到上方即可开始。", "home-state"));
      return;
    }
    const head = node("div", null, "pipeline-current-head");
    const copy = node("div");
    copy.append(node("h3", current.title || `流程 ${current.id.slice(0, 8)}`));
    copy.append(node("p", `${statuses[current.status] || current.status}${current.stage ? " · " + (stageLabels[current.stage] || current.stage) : ""} · ${time(current.updated_at)}`, "muted"));
    head.append(copy, node("span", statuses[current.status] || current.status, `status-pill ${current.status}`));
    host.append(head, renderTimeline(current));
    const counts = current.item_counts || {};
    if (counts.total) {
      const progress = node("progress");
      progress.max = counts.total;
      progress.value = counts.completed || 0;
      progress.setAttribute("aria-label", "条目完成进度");
      host.append(progress, node("p", `条目 ${counts.completed || 0}/${counts.total} 完成${counts.failed ? ` · ${counts.failed} 个需要处理` : ""}`, "muted"));
    } else if (current.items && current.items.length) {
      host.append(node("p", `${current.items.filter(item => item.status === "completed").length}/${current.items.length} 个条目完成`, "muted"));
    }
    if (current.error) host.append(node("p", current.error, "form-error"));
    if (current.warnings && current.warnings.length) host.append(node("p", current.warnings.slice(0, 3).join("；"), "muted"));
    if (current.items && current.items.length > 0) {
      const list = node("div", null, "pipeline-items");
      for (const item of current.items.slice(0, 8)) {
        const row = node("div", null, "pipeline-item");
        row.append(node("span", item.title || item.episode_id || `条目 ${item.ordinal + 1}`), node("small", itemStatus[item.status] || item.status));
        if (item.error) row.append(node("small", item.error, "form-error"));
        list.append(row);
      }
      host.append(list);
    }
    if (current.snapshot) host.append(snapshotActions(current));
    host.append(publicationCard(current));
    const actions = node("div", null, "button-row");
    if (["needs_action", "failed"].includes(current.status)) {
      actions.append(button("重试未完成步骤", async () => {
        const updated = await api(`/api/v2/pipelines/${encodeURIComponent(current.id)}/retry`, {method: "POST"});
        current = updated; await load();
      }, "button primary small"));
    }
    if (["queued", "parsing", "downloading", "finalizing"].includes(current.status)) {
      actions.append(button("取消流程", async () => {
        if (!confirm("取消后已下载文件会保留，但不会再自动制作。确定取消？")) return;
        current = await api(`/api/v2/pipelines/${encodeURIComponent(current.id)}/cancel`, {method: "POST"});
        await load();
      }));
    }
    actions.append(button("删除流程", async () => {
      await removeRun(current);
    }, "button ghost small danger"));
    if (actions.children.length) host.append(actions);
  }
  function renderList() {
    const host = $("pipeline-list");
    if (!host) return;
    host.replaceChildren();
    if (!runs.length) {
      host.append(node("p", "还没有流程记录。", "home-state"));
      return;
    }
    for (const run of runs.slice(0, 8)) {
      const copy = node("span");
      copy.append(node("strong", run.title || `流程 ${run.id.slice(0, 8)}`), node("small", `${statuses[run.status] || run.status} · ${time(run.updated_at)}`));
      const remove = button("删除", async () => {
        await removeRun(run);
      }, "button ghost small danger");
      remove.setAttribute("aria-label", `删除流程 ${run.title || run.id.slice(0, 8)}`);
      const mark = node("span", run.status === "ready" ? "✓" : "›", "pipeline-run-mark");
      const row = node("div", null, `pipeline-run${current && current.id === run.id ? " active" : ""}`);
      row.setAttribute("role", "button");
      row.tabIndex = 0;
      row.append(copy, remove, mark);
      const select = async () => {
        current = await api(`/api/v2/pipelines/${encodeURIComponent(run.id)}`);
        try {
          const publications = await api(`/api/v2/pt/publications?pipeline_id=${encodeURIComponent(current.id)}&limit=1`);
          publication = publications.items?.[0] || null;
        } catch (error) {
          publication = null;
        }
        renderCurrent(); renderList();
      };
      row.onclick = event => {
        if (event.target instanceof Element && event.target.closest("button")) return;
        select();
      };
      row.onkeydown = event => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          if (event.target instanceof Element && event.target.closest("button")) return;
          select();
        }
      };
      host.append(row);
    }
  }
  async function submit(value, automatic = false) {
    const url = String(value || "").trim();
    if (!url) return;
    $("pipeline-message").textContent = "";
    $("pipeline-submit").disabled = true;
    try {
      const run = await api("/api/v2/pipelines", {method: "POST", body: JSON.stringify({url})});
      current = run; publication = null;
      $("pipeline-url").value = "";
      notice(run.created === false ? "该链接已在处理中，已打开现有流程" : "已开始自动处理");
      await load();
    } catch (error) {
      $("pipeline-message").textContent = error.message;
      if (automatic) notice(`分享链接启动失败：${error.message}`, true);
    } finally {
      $("pipeline-submit").disabled = false;
    }
  }
  async function load() {
    if (busy || !$("pipeline-current")) return;
    if ($("home-view").classList.contains("hidden")) return;
    busy = true;
    try {
      const result = await api("/api/v2/pipelines?limit=30");
      runs = result.items || [];
      if (current) {
        const fresh = runs.find(run => run.id === current.id);
        if (fresh) {
          current = await api(`/api/v2/pipelines/${encodeURIComponent(current.id)}`);
          try {
            const publications = await api(`/api/v2/pt/publications?pipeline_id=${encodeURIComponent(current.id)}&limit=1`);
            publication = publications.items?.[0] || null;
          } catch (error) {
            publication = null;
          }
        } else {
          current = null; publication = null;
        }
      }
      if (!current) {
        const active = runs.find(run => ["queued", "parsing", "downloading", "finalizing", "needs_action"].includes(run.status));
        if (active) {
          current = await api(`/api/v2/pipelines/${encodeURIComponent(active.id)}`);
          try {
            const publications = await api(`/api/v2/pt/publications?pipeline_id=${encodeURIComponent(current.id)}&limit=1`);
            publication = publications.items?.[0] || null;
          } catch (error) {
            publication = null;
          }
        }
      }
      renderCurrent();
      renderList();
      $("home-system-status").textContent = "自动流程服务可用";
      $("home-updated").textContent = `更新于 ${new Date().toLocaleTimeString("zh-CN")}`;
    } catch (error) {
      $("home-system-status").textContent = `状态读取失败：${error.message}`;
    } finally {
      busy = false;
    }
  }
  function bind() {
    if (!$("pipeline-form")) return;
    $("pipeline-form").addEventListener("submit", event => {
      event.preventDefault();
      submit($("pipeline-url").value);
    });
    $("home-refresh").addEventListener("click", load);
    document.addEventListener("app:view", event => {
      if (event.detail.view === "home") load();
    });
    const share = document.querySelector('meta[name="share-url"]');
    if (share && share.content.trim()) {
      const value = share.content.trim();
      share.content = "";
      window.history.replaceState({view: "home"}, "", "/");
      submit(value, true);
    }
    load();
    timer = setInterval(() => {
      if (document.visibilityState === "visible") load();
    }, 3000);
    window.addEventListener("beforeunload", () => clearInterval(timer));
  }
  window.V2Home = {load, submit};
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bind);
  else bind();
})();
