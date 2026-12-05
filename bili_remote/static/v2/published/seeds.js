/* Published-seed history: read-only site, upload and torrent facts. */
(() => {
  "use strict";

  const host = document.querySelector("#seeds-view");
  if (!host) return;

  const publicationStatuses = {
    queued: "待发布", uploading: "上传中", uploaded: "已发布待做种",
    seeding: "做种中", seed_failed: "已发布，做种失败", failed: "发布失败",
    auth_required: "需要登录", needs_review: "需要核对"
  };
  const seedStatuses = {
    seeding: "做种中", seed_failed: "做种失败", failed: "失败", pending: "等待做种"
  };
  const siteNames = {hdv: "HDV"};
  const list = host.querySelector("#seeds-list");
  const errorLine = host.querySelector("#seeds-error");
  const resultCount = host.querySelector("#seeds-result-count");
  const siteFilter = host.querySelector("#seeds-site-filter");
  const statusFilter = host.querySelector("#seeds-status-filter");
  const search = host.querySelector("#seeds-search");
  const refreshButton = host.querySelector("#seeds-refresh");
  let items = [];
  let busy = false;
  let loaded = false;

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
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hourCycle: "h23"
    }).format(date);
  }

  function formatBytes(value) {
    const bytes = Number(value);
    if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
    return `${(bytes / 1024 ** index).toFixed(index > 1 ? 2 : 0)} ${units[index]}`;
  }

  function formatOptionalBytes(value) {
    return value === null || value === undefined || value === "" ? "—" : formatBytes(value);
  }

  function safeLink(value) {
    if (!value) return null;
    try {
      const url = new URL(value, window.location.href);
      if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) return null;
      return url.href;
    } catch {
      return null;
    }
  }

  function publicationOf(seed) {
    return seed.publication || {};
  }

  function titleOf(seed) {
    const publication = publicationOf(seed);
    const input = publication.input || {};
    const result = publication.result || {};
    return input.title || result.title || result.name
      || `发布记录 #${seed.publication_id}`;
  }

  function siteOf(seed) {
    const publication = publicationOf(seed);
    return publication.site_name || siteNames[publication.site] || publication.site || "HDV";
  }

  function publicationStatusOf(seed) {
    const status = publicationOf(seed).status || "";
    return publicationStatuses[status] || status || "未知";
  }

  function statusClass(seed) {
    if (seed.status === "seeding") return "completed";
    if (["seed_failed", "failed"].includes(seed.status)) return "failed";
    return "queued";
  }

  function detail(label, value, options = {}) {
    const row = node("div", null, "seed-detail");
    row.append(node("dt", label));
    const cell = node("dd");
    if (options.code && value) cell.append(node("code", value));
    else if (options.link) {
      const link = node("a", value);
      link.href = options.link;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      cell.append(link);
    } else if (value instanceof Node) cell.append(value);
    else cell.textContent = value || "—";
    row.append(cell);
    return row;
  }

  function copyButton(label, value) {
    const button = node("button", label, "button ghost small");
    button.type = "button";
    button.addEventListener("click", async () => {
      if (!value) return;
      button.disabled = true;
      try {
        if (navigator.clipboard && window.isSecureContext) {
          await navigator.clipboard.writeText(value);
        } else {
          const area = node("textarea");
          area.value = value;
          area.setAttribute("readonly", "");
          area.style.cssText = "position:fixed;top:-1000px;left:-1000px;opacity:0";
          document.body.append(area);
          area.select();
          const copied = document.execCommand("copy");
          area.remove();
          if (!copied) throw new Error("复制失败，请手动选择文本");
        }
        window.AppNotice?.show(`${label.replace("复制", "").trim()} 已复制`);
      } catch (error) {
        window.AppNotice?.show(error.message, true);
      } finally {
        button.disabled = false;
      }
    });
    return button;
  }

  function card(seed) {
    const publication = publicationOf(seed);
    const article = node("article", null, "seed-card");
    const head = node("div", null, "seed-card-head");
    const heading = node("div");
    const titleLine = node("div", null, "seed-card-title");
    titleLine.append(
      node("span", siteOf(seed), "seed-site"),
      node("h2", titleOf(seed)),
      node("span", seedStatuses[seed.status] || seed.status || "未知", `status-pill ${statusClass(seed)}`)
    );
    const subtitle = publication.input?.subtitle || "";
    heading.append(
      titleLine,
      node("p", `${publicationStatusOf(seed)} · 发布记录 #${seed.publication_id} · 更新于 ${formatTime(seed.updated_at)}${subtitle ? ` · ${subtitle}` : ""}`, "seed-subtitle")
    );

    const actions = node("div", null, "seed-card-actions");
    const hdvUrl = safeLink(publication.hdv_url);
    if (hdvUrl) {
      const link = node("a", "打开发布页", "button secondary small");
      link.href = hdvUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      actions.append(link);
    }
    if (seed.info_hash) actions.append(copyButton("复制 Info Hash", seed.info_hash));
    head.append(heading, actions);
    article.append(head);

    const facts = node("dl", null, "seed-facts");
    const factValues = [
      ["上传站点", siteOf(seed)],
      ["上传状态", publicationStatusOf(seed)],
      ["内容大小", formatBytes(seed.size_bytes)],
      ["文件数量", seed.file_count ? `${seed.file_count} 个` : "—"]
    ];
    for (const [label, value] of factValues) {
      const item = node("div");
      item.append(node("dt", label), node("dd", value));
      facts.append(item);
    }
    article.append(facts);

    const details = node("details", null, "seed-details");
    details.append(node("summary", "查看种子与上传详情"));
    const grid = node("dl", null, "seed-details-grid");
    grid.append(
      detail("种子文件", seed.filename || "—"),
      detail("上传种子大小", formatOptionalBytes(publication.result?.official_torrent_size)),
      detail("Info Hash", seed.info_hash || "—", {code: true}),
      detail("Tracker", seed.announce || "—"),
      detail("下载器", seed.downloader_name || "—"),
      detail("下载器地址", seed.downloader_host || "—", {code: true}),
      detail("保存路径", seed.save_path || "—"),
      detail("分类", seed.category || "—"),
      detail("添加方式", seed.paused ? "暂停添加" : "自动开始"),
      detail("发布时间", formatTime(publication.result?.uploaded_at || seed.created_at)),
      detail("发布地址", hdvUrl ? "打开 HDV 发布页" : "—", {link: hdvUrl}),
      detail("流水线", publication.pipeline_id || "—", {code: true}),
      detail("种子文件可用", seed.torrent_available ? "是" : "否")
    );
    details.append(grid);
    article.append(details);

    if (seed.error) article.append(node("p", seed.error, "seed-card-warning"));
    return article;
  }

  function matchesStatus(seed) {
    const value = statusFilter.value;
    if (!value) return true;
    if (value === "other") return !["seeding", "seed_failed"].includes(seed.status);
    return seed.status === value;
  }

  function matchesSite(seed) {
    const value = siteFilter.value;
    return !value || publicationOf(seed).site === value;
  }

  function matchesSearch(seed) {
    const query = search.value.trim().toLowerCase();
    if (!query) return true;
    const publication = publicationOf(seed);
    return [
      titleOf(seed),
      publication.input?.subtitle || "",
      seed.info_hash,
      seed.filename,
      seed.downloader_name,
      seed.downloader_host,
      siteOf(seed)
    ].some(value => String(value || "").toLowerCase().includes(query));
  }

  function renderStats(visible) {
    const seeding = items.filter(seed => seed.status === "seeding").length;
    const failed = items.filter(seed => ["seed_failed", "failed"].includes(seed.status)).length;
    const totalSize = items.reduce((sum, seed) => sum + Number(seed.size_bytes || 0), 0);
    host.querySelector("#seeds-stat-total").textContent = String(items.length);
    host.querySelector("#seeds-stat-seeding").textContent = String(seeding);
    host.querySelector("#seeds-stat-size").textContent = formatBytes(totalSize);
    host.querySelector("#seeds-stat-failed").textContent = String(failed);
    resultCount.textContent = visible.length === items.length
      ? `共 ${items.length} 条`
      : `显示 ${visible.length} / ${items.length} 条`;
  }

  function render() {
    const visible = items.filter(seed => matchesSite(seed) && matchesStatus(seed) && matchesSearch(seed));
    renderStats(visible);
    if (!visible.length) {
      const empty = node("div", null, "seeds-empty");
      empty.append(
        node("strong", items.length ? "没有符合筛选条件的记录" : "还没有已发布的种子"),
        node("p", items.length ? "调整站点、状态或搜索词后再试。" : "在发种工作台上传并做种后，这里会记录站点和种子信息。", "muted")
      );
      list.replaceChildren(empty);
      return;
    }
    list.replaceChildren(...visible.map(card));
  }

  async function load() {
    if (busy) return;
    busy = true;
    refreshButton.disabled = true;
    refreshButton.textContent = "读取中…";
    errorLine.textContent = "";
    try {
      const payload = await request("/api/v2/pt/seeds?limit=200");
      items = Array.isArray(payload.items) ? payload.items : [];
      loaded = true;
      render();
    } catch (error) {
      errorLine.textContent = error.message;
      if (!loaded) list.replaceChildren(node("p", "暂时无法读取已发布种子，请稍后重试。", "empty"));
    } finally {
      busy = false;
      refreshButton.disabled = false;
      refreshButton.textContent = "刷新记录";
    }
  }

  siteFilter.addEventListener("change", render);
  statusFilter.addEventListener("change", render);
  search.addEventListener("input", render);
  refreshButton.addEventListener("click", load);
  document.addEventListener("app:view", event => {
    if (event.detail?.view === "seeds") load();
  });
  if (!host.classList.contains("hidden")) load();
})();
