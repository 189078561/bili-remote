/* Published-seed monitor: live qBittorrent torrents plus site publication tags. */
(() => {
  "use strict";

  const host = document.querySelector("#seeds-view");
  if (!host) return;

  const publicationStatuses = {
    queued: "待发布", uploading: "上传中", uploaded: "已发布待做种",
    seeding: "做种中", seed_failed: "已发布，做种失败", failed: "发布失败",
    auth_required: "需要登录", needs_review: "需要核对", inferred: "Tracker 推断"
  };
  const seedStatuses = {
    seeding: "做种中", paused: "已暂停", downloading: "下载中",
    checking: "校验中", pending: "处理中", missing: "下载器中未找到",
    seed_failed: "做种失败", failed: "异常", unknown: "未知"
  };
  const list = host.querySelector("#seeds-list");
  const errorLine = host.querySelector("#seeds-error");
  const resultCount = host.querySelector("#seeds-result-count");
  const siteFilter = host.querySelector("#seeds-site-filter");
  const statusFilter = host.querySelector("#seeds-status-filter");
  const search = host.querySelector("#seeds-search");
  const refreshButton = host.querySelector("#seeds-refresh");
  let items = [];
  let errors = [];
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

  function formatRatio(value) {
    const ratio = Number(value);
    if (!Number.isFinite(ratio) || ratio < 0) return "—";
    return ratio.toFixed(2);
  }

  function formatPercent(value) {
    const progress = Number(value);
    if (!Number.isFinite(progress) || progress < 0) return "—";
    return `${(Math.min(progress, 1) * 100).toFixed(progress >= 1 ? 0 : 1)}%`;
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

  function sitesOf(seed) {
    return Array.isArray(seed.sites) ? seed.sites.filter(site => site && site.site) : [];
  }

  function infoHashesOf(seed) {
    const values = Array.isArray(seed.info_hashes) ? seed.info_hashes : [];
    if (values.length) return values.filter(item => item && item.info_hash);
    return seed.info_hash ? [{info_hash: seed.info_hash}] : [];
  }

  function siteLabel(site) {
    return site.site_name || String(site.site || "").toUpperCase() || "站点";
  }

  function titleOf(seed) {
    if (seed.name || seed.filename) return seed.name || seed.filename;
    const site = sitesOf(seed)[0];
    return site?.title || site?.subtitle || `种子 ${String(seed.info_hash || "").slice(0, 8) || "未知"}`;
  }

  function statusLabel(seed) {
    return seedStatuses[seed.status] || seed.status || "未知";
  }

  function statusClass(seed) {
    if (seed.status === "seeding") return "completed";
    if (["failed", "seed_failed", "missing"].includes(seed.status)) return "failed";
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

  function siteTags(seed) {
    const wrap = node("div", null, "seed-site-tags");
    const sites = sitesOf(seed);
    if (!sites.length) {
      wrap.append(node("span", "未记录站点", "seed-site missing"));
      return wrap;
    }
    for (const site of sites) {
      const href = safeLink(site.hdv_url);
      const tag = node(href ? "a" : "span", siteLabel(site), "seed-site");
      if (site.inferred) tag.classList.add("inferred");
      if (href) {
        tag.href = href;
        tag.target = "_blank";
        tag.rel = "noopener noreferrer";
        tag.title = `${publicationStatuses[site.status] || site.status || "已发布"}，打开发布页`;
      } else {
        tag.title = site.inferred
          ? "根据 Tracker 域名推断，未找到发布记录"
          : publicationStatuses[site.status] || site.status || "已发布";
      }
      wrap.append(tag);
    }
    return wrap;
  }

  function sitePublicationList(seed) {
    const sites = sitesOf(seed).filter(site => !site.inferred);
    if (!sites.length) return null;
    const wrap = node("div", null, "seed-site-publications");
    for (const site of sites) {
      const row = node("div", null, "seed-site-publication");
      row.append(node("strong", siteLabel(site)));
      row.append(node("span", publicationStatuses[site.status] || site.status || "已发布"));
      row.append(node("span", formatTime(site.uploaded_at)));
      const href = safeLink(site.hdv_url);
      if (href) {
        const link = node("a", "打开发布页");
        link.href = href;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        row.append(link);
      }
      wrap.append(row);
    }
    return wrap;
  }

  function hashList(seed) {
    const hashes = infoHashesOf(seed);
    if (hashes.length <= 1) return null;
    const wrap = node("div", null, "seed-hash-list");
    for (const hash of hashes) {
      const row = node("div", null, "seed-hash-row");
      row.append(node("code", hash.info_hash));
      row.append(node(
        "span",
        [hash.downloader_name, hash.tracker_host].filter(Boolean).join(" · ") || "—",
        "muted"
      ));
      wrap.append(row);
    }
    return wrap;
  }

  function card(seed) {
    const article = node("article", null, "seed-card");
    const head = node("div", null, "seed-card-head");
    const heading = node("div");
    const titleLine = node("div", null, "seed-card-title");
    titleLine.append(
      node("h2", titleOf(seed)),
      node("span", statusLabel(seed), `status-pill ${statusClass(seed)}`)
    );
    heading.append(titleLine, siteTags(seed));
    const hashes = infoHashesOf(seed);
    const torrentCount = Math.max(1, Number(seed.torrent_count || hashes.length || 1));
    const meta = [
      torrentCount > 1 ? `${torrentCount} 个站点做种任务` : "",
      seed.downloader_name || "未知下载器",
      seed.category ? `分类 ${seed.category}` : "",
      seed.state ? `qB ${seed.state}` : "",
      seed.added_on ? `添加于 ${formatTime(seed.added_on)}` : ""
    ].filter(Boolean);
    heading.append(node("p", meta.join(" · "), "seed-subtitle"));

    const actions = node("div", null, "seed-card-actions");
    const firstSite = sitesOf(seed).find(site => safeLink(site.hdv_url));
    const hdvUrl = firstSite ? safeLink(firstSite.hdv_url) : null;
    if (hdvUrl) {
      const link = node("a", "打开发布页", "button secondary small");
      link.href = hdvUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      actions.append(link);
    }
    const hashValues = hashes.map(item => item.info_hash).filter(Boolean);
    if (hashValues.length) {
      actions.append(copyButton(
        hashValues.length > 1 ? "复制全部 Info Hash" : "复制 Info Hash",
        hashValues.join("\n")
      ));
    }
    head.append(heading, actions);
    article.append(head);

    const sites = sitesOf(seed);
    const facts = node("dl", null, "seed-facts");
    const factValues = [
      ["发布站点", sites.length ? `${sites.length} 个` : "未记录"],
      ["做种状态", statusLabel(seed)],
      ["内容大小", formatBytes(seed.size_bytes)],
      ["完成度", formatPercent(seed.progress)]
    ];
    for (const [label, value] of factValues) {
      const item = node("div");
      item.append(node("dt", label), node("dd", value));
      facts.append(item);
    }
    article.append(facts);

    const details = node("details", null, "seed-details");
    details.append(node("summary", "查看种子、下载器与站点详情"));
    const grid = node("dl", null, "seed-details-grid");
    const publicationList = sitePublicationList(seed);
    const allHashes = hashList(seed);
    const trackerText = (seed.tracker_hosts || []).join(" / ") || seed.announce || "—";
    grid.append(
      detail(
        "Info Hash",
        hashes.length > 1 ? `${seed.info_hash} 等 ${hashes.length} 个` : seed.info_hash || "—",
        hashes.length > 1 ? {} : {code: true}
      ),
      detail("Tracker", trackerText),
      detail("下载器", seed.downloader_name || "—"),
      detail("下载器地址", seed.downloader_host || "—", {code: true}),
      detail("保存路径", seed.save_path || "—"),
      detail("分类", seed.category || "—"),
      detail("做种任务", `${torrentCount} 个`),
      detail("qB 状态", (seed.states || []).join(" / ") || seed.state || "—"),
      detail("上传量", formatOptionalBytes(seed.uploaded_bytes)),
      detail("分享率", formatRatio(seed.ratio)),
      detail("上传速度", `${formatBytes(seed.upload_speed)}/s`),
      detail("下载速度", `${formatBytes(seed.download_speed)}/s`),
      detail("文件数量", seed.file_count ? `${seed.file_count} 个` : "—"),
      detail("添加时间", formatTime(seed.added_on)),
      detail("发布记录", seed.recorded ? "已关联" : "未找到"),
      detail("种子文件可用", seed.torrent_available ? "是" : "否")
    );
    if (allHashes) grid.append(detail("全部 Info Hash", allHashes));
    if (publicationList) grid.append(detail("站点发布", publicationList));
    details.append(grid);
    article.append(details);

    if (seed.error) article.append(node("p", seed.error, "seed-card-warning"));
    if (!seed.recorded) {
      article.append(node("p", "这个种子没有对应的发布记录，站点标签可能不完整。", "seed-card-note"));
    }
    if (seed.in_downloader === false && !errors.length) {
      article.append(node("p", "发布记录对应的种子当前不在做种下载器中。", "seed-card-warning"));
    }
    return article;
  }

  function matchesStatus(seed) {
    const value = statusFilter.value;
    if (!value) return true;
    if (value === "other") {
      return !["seeding", "paused", "downloading"].includes(seed.status)
        && !["failed", "seed_failed", "missing"].includes(seed.status);
    }
    if (value === "failed") return ["failed", "seed_failed", "missing"].includes(seed.status);
    if (value === "downloading") return ["downloading", "checking", "pending"].includes(seed.status);
    return seed.status === value;
  }

  function matchesSite(seed) {
    const value = siteFilter.value;
    return !value || sitesOf(seed).some(site => site.site === value);
  }

  function matchesSearch(seed) {
    const query = search.value.trim().toLowerCase();
    if (!query) return true;
    return [
      titleOf(seed),
      seed.info_hash,
      seed.filename,
      seed.name,
      seed.downloader_name,
      seed.downloader_host,
      seed.tracker,
      ...(seed.tracker_hosts || []),
      ...(seed.states || []),
      ...infoHashesOf(seed).flatMap(item => [item.info_hash, item.downloader_name, item.tracker_host]),
      seed.category,
      ...sitesOf(seed).flatMap(site => [siteLabel(site), site.title, site.subtitle])
    ].some(value => String(value || "").toLowerCase().includes(query));
  }

  function renderSiteOptions() {
    const selected = siteFilter.value;
    const sites = new Map();
    for (const item of items) {
      for (const site of sitesOf(item)) sites.set(site.site, siteLabel(site));
    }
    siteFilter.replaceChildren(new Option("全部站点", ""));
    for (const [value, label] of [...sites.entries()].sort((a, b) => a[1].localeCompare(b[1], "zh-CN"))) {
      siteFilter.append(new Option(label, value));
    }
    if (sites.has(selected)) siteFilter.value = selected;
  }

  function renderStats(visible) {
    const seeding = items.filter(seed => seed.status === "seeding").length;
    const failed = items.filter(seed => ["failed", "seed_failed", "missing"].includes(seed.status)).length;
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
        node("strong", items.length ? "没有符合筛选条件的种子" : "做种下载器里还没有种子"),
        node(
          "p",
          items.length
            ? "调整站点、状态或搜索词后再试。"
            : "发布并自动做种后，这里会实时显示下载器中的种子和站点标签。",
          "muted"
        )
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
      const payload = await request("/api/v2/pt/seeding-torrents?limit=200");
      items = Array.isArray(payload.items) ? payload.items : [];
      errors = Array.isArray(payload.errors) ? payload.errors : [];
      errorLine.textContent = errors.length
        ? `部分下载器读取失败：${errors.map(item => `${item.downloader_name}：${item.message}`).join("；")}`
        : "";
      loaded = true;
      renderSiteOptions();
      render();
    } catch (error) {
      errorLine.textContent = error.message;
      if (!loaded) list.replaceChildren(node("p", "暂时无法读取做种下载器，请稍后重试。", "empty"));
    } finally {
      busy = false;
      refreshButton.disabled = false;
      refreshButton.textContent = "刷新种子";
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
