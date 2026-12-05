(function () {
  "use strict";

  let root = null;
  let drafts = [];
  let loading = false;
  let saving = false;
  let hydrated = false;
  let newCounter = 0;
  let statusText = "";
  let statusKind = "";

  function clone(value) {
    return JSON.parse(JSON.stringify(value));
  }

  function draftFrom(record) {
    return {
      id: record.id || null,
      isNew: !record.id,
      password: "",
      credential_configured: Boolean(record.credential_configured),
      data: {
        name: record.name || "",
        kind: "qbittorrent",
        host: record.host || "",
        username: record.username || "",
        category: record.category || "",
        save_path: record.save_path || "",
        paused: Boolean(record.paused),
        enabled: record.enabled !== false,
        is_default: Boolean(record.is_default),
        timeout_seconds: Number(record.timeout_seconds || 15),
        path_mappings: clone(record.path_mappings || [])
      }
    };
  }

  function newDraft() {
    newCounter += 1;
    return {
      uid: "new-" + newCounter,
      id: null,
      isNew: true,
      password: "",
      credential_configured: false,
      data: {
        name: "",
        kind: "qbittorrent",
        host: "",
        username: "",
        category: "bili-remote",
        save_path: "",
        paused: false,
        enabled: true,
        is_default: false,
        timeout_seconds: 15,
        path_mappings: []
      },
      original: null,
      testResult: ""
    };
  }

  function attachDraft(draft, record) {
    const next = draftFrom(record);
    draft.id = next.id;
    draft.isNew = false;
    draft.credential_configured = next.credential_configured;
    draft.password = "";
    draft.data = next.data;
    draft.original = clone(next.data);
    draft.testResult = "";
    return draft;
  }

  function isDirty(draft) {
    if (draft.password) return true;
    if (!draft.original) return true;
    return JSON.stringify(draft.data) !== JSON.stringify(draft.original);
  }

  function fieldInput(draft, key, label, options = {}) {
    const row = document.createElement("label");
    row.className = "downloader-field";
    const copy = document.createElement("span");
    copy.className = "downloader-field-label";
    copy.textContent = label;
    if (options.help) {
      const help = document.createElement("small");
      help.textContent = options.help;
      copy.append(help);
    }
    const input = document.createElement("input");
    input.type = options.type || "text";
    input.dataset.field = key;
    input.value = key === "password" ? draft.password : (draft.data[key] ?? "");
    input.placeholder = options.placeholder || "";
    if (options.min !== undefined) input.min = String(options.min);
    if (options.max !== undefined) input.max = String(options.max);
    if (options.autocomplete) input.autocomplete = options.autocomplete;
    row.append(copy, input);
    return row;
  }

  function switchField(draft, key, label, help) {
    const row = document.createElement("label");
    row.className = "downloader-field downloader-switch-field";
    const copy = document.createElement("span");
    copy.className = "downloader-field-label";
    copy.textContent = label;
    if (help) {
      const small = document.createElement("small");
      small.textContent = help;
      copy.append(small);
    }
    const input = document.createElement("input");
    input.type = "checkbox";
    input.dataset.field = key;
    input.checked = Boolean(draft.data[key]);
    row.append(copy, input);
    return row;
  }

  function mappingRows(draft) {
    const wrap = document.createElement("div");
    wrap.className = "downloader-mappings";
    const heading = document.createElement("div");
    heading.className = "downloader-mapping-heading";
    heading.append(element("strong", null, `路径映射（${draft.data.path_mappings.length}）`));

    const add = element("button", "button ghost small", "添加映射");
    add.type = "button";
    add.addEventListener("click", () => {
      draft.data.path_mappings.push({remote: "", local: ""});
      render();
      const rows = root.querySelectorAll(`[data-draft-uid="${draft.uid}"] .downloader-mapping-row`);
      rows[rows.length - 1]?.querySelector("input")?.focus();
    });
    heading.append(add);
    wrap.append(heading);

    if (!draft.data.path_mappings.length) {
      wrap.append(element("p", "downloader-muted", "未设置。路径映射只用于记录下载器路径与本地路径的对应关系，不会移动文件。"));
      return wrap;
    }
    draft.data.path_mappings.forEach((mapping, index) => {
      const row = document.createElement("div");
      row.className = "downloader-mapping-row";
      const remote = document.createElement("input");
      remote.type = "text";
      remote.value = mapping.remote || "";
      remote.placeholder = "下载器路径，例如 /downloads";
      remote.dataset.mappingIndex = String(index);
      remote.dataset.mappingKey = "remote";
      const arrow = element("span", "downloader-mapping-arrow", "→");
      const local = document.createElement("input");
      local.type = "text";
      local.value = mapping.local || "";
      local.placeholder = "本地路径，例如 /mnt/downloads";
      local.dataset.mappingIndex = String(index);
      local.dataset.mappingKey = "local";
      const remove = element("button", "button ghost small", "移除");
      remove.type = "button";
      remove.addEventListener("click", () => {
        draft.data.path_mappings.splice(index, 1);
        render();
      });
      row.append(remote, arrow, local, remove);
      wrap.append(row);
    });
    return wrap;
  }

  function updateDirtyMarker(card, draft) {
    const marker = card.querySelector("[data-role=dirty]");
    marker.textContent = isDirty(draft) ? "未保存" : "已保存";
    marker.classList.toggle("dirty", isDirty(draft));
    updateToolbar();
  }

  function cardFor(draft) {
    const card = element("article", "downloader-card");
    card.dataset.draftUid = draft.uid;

    const header = element("header", "downloader-card-header");
    const identity = element("div", "downloader-card-identity");
    const title = element("strong", "downloader-card-name", draft.data.name || "新下载器");
    const badges = element("span", "downloader-badges");
    badges.append(element("span", "downloader-type", "qBittorrent"));
    if (draft.data.is_default) badges.append(element("span", "downloader-default", "默认做种"));
    badges.append(element("span", "downloader-dirty", "已保存"));
    badges.lastChild.dataset.role = "dirty";
    identity.append(title, badges);

    const controls = element("div", "downloader-card-controls");
    const enabledLabel = element("label", "downloader-compact-switch");
    const enabled = document.createElement("input");
    enabled.type = "checkbox";
    enabled.dataset.field = "enabled";
    enabled.checked = Boolean(draft.data.enabled);
    enabledLabel.append(enabled, document.createTextNode("启用"));
    const remove = element("button", "button ghost small danger-text", "删除");
    remove.type = "button";
    controls.append(enabledLabel, remove);
    header.append(identity, controls);
    card.append(header);

    const body = element("div", "downloader-card-body");
    body.append(
      fieldInput(draft, "name", "名称", {placeholder: "例如：家庭服务器 qB"}),
      fieldInput(draft, "host", "主机地址", {
        placeholder: "192.168.1.10:8080 或 http://host:8080",
        help: "可填写 http:// 或 https://，只保存地址，不在此处保存种子。"
      }),
      fieldInput(draft, "username", "用户名", {placeholder: "Web API 登录用户名", autocomplete: "username"}),
      fieldInput(draft, "password", "密码", {
        type: "password",
        placeholder: draft.credential_configured ? "已保存，留空保持不变" : "Web API 登录密码",
        help: "密码单独加密保存，接口不会回显。"
      }),
      fieldInput(draft, "category", "默认分类", {placeholder: "bili-remote"}),
      fieldInput(draft, "save_path", "默认保存路径", {placeholder: "留空使用 qBittorrent 默认路径"}),
      fieldInput(draft, "timeout_seconds", "连接超时（秒）", {type: "number", min: 3, max: 120})
    );
    body.append(
      switchField(draft, "paused", "添加后暂停", "仅作为后续手动添加种子时的默认值。"),
      switchField(draft, "is_default", "设为默认做种下载器", "发布到 PT 时默认使用此下载器；同一时间只会有一个默认下载器。")
    );

    const mappings = document.createElement("details");
    mappings.className = "downloader-mapping-panel";
    const summary = element("summary", null, `路径映射（${draft.data.path_mappings.length}）`);
    mappings.append(summary, mappingRows(draft));
    body.append(mappings);
    card.append(body);

    const footer = element("footer", "downloader-card-footer");
    const result = element("span", "downloader-test-result", draft.testResult || "");
    result.dataset.role = "test-result";
    const actions = element("div", "button-row");
    const test = element("button", "button secondary small", "测试连接");
    test.type = "button";
    const save = element("button", "button primary small", "保存此下载器");
    save.type = "button";
    actions.append(test, save);
    footer.append(result, actions);
    card.append(footer);

    card.addEventListener("input", event => {
      const input = event.target;
      if (input.dataset.field) {
        const key = input.dataset.field;
        if (key === "password") {
          draft.password = input.value;
        } else {
          draft.data[key] = input.type === "checkbox" ? input.checked : input.value;
        }
        if (key === "name") title.textContent = input.value.trim() || "新下载器";
      }
      if (input.dataset.mappingIndex !== undefined) {
        const index = Number(input.dataset.mappingIndex);
        const key = input.dataset.mappingKey;
        if (draft.data.path_mappings[index]) {
          draft.data.path_mappings[index][key] = input.value;
        }
      }
      updateDirtyMarker(card, draft);
    });
    card.addEventListener("change", event => {
      if (event.target.dataset.field) {
        const key = event.target.dataset.field;
        if (key === "password") {
          draft.password = event.target.value;
        } else {
          draft.data[key] = event.target.type === "checkbox"
            ? event.target.checked
            : event.target.value;
        }
        updateDirtyMarker(card, draft);
      }
    });
    test.addEventListener("click", () => testDraft(draft, card));
    save.addEventListener("click", () => saveDraft(draft.uid));
    remove.addEventListener("click", () => removeDraft(draft));
    return card;
  }

  function render() {
    if (!root) return;
    const wrapper = element("div", "downloaders-settings");
    const toolbar = element("div", "downloaders-toolbar");
    const copy = element("div", "downloaders-toolbar-copy");
    copy.append(
      element("strong", null, drafts.length ? `${drafts.length} 个下载器` : "尚未添加下载器"),
      element("span", "downloader-muted", "下载器配置独立保存，不会随上方全局设置一起提交。")
    );
    const actions = element("div", "button-row");
    const add = element("button", "button secondary small", "添加 qBittorrent");
    add.type = "button";
    const saveAll = element("button", "button primary small", "保存全部");
    saveAll.type = "button";
    saveAll.dataset.role = "save-all";
    add.addEventListener("click", () => {
      drafts.push(newDraft());
      render();
      root.querySelector(".downloader-card:last-child input[data-field=name]")?.focus();
    });
    saveAll.addEventListener("click", saveAllDrafts);
    actions.append(add, saveAll);
    toolbar.append(copy, actions);
    wrapper.append(toolbar);

    const globalStatus = element("p", "downloader-status", statusText);
    globalStatus.dataset.role = "status";
    globalStatus.classList.toggle("error", statusKind === "error");
    globalStatus.classList.toggle("success", statusKind === "success");
    wrapper.append(globalStatus);

    if (!drafts.length) {
      const empty = element("div", "downloader-empty");
      empty.append(
        element("strong", null, "还没有 qBittorrent 下载器"),
        element("p", "downloader-muted", "添加后可以在这里保存多个实例、测试 Web API 连接，并维护路径映射。")
      );
      const button = element("button", "button primary", "添加第一个下载器");
      button.type = "button";
      button.addEventListener("click", () => {
        drafts.push(newDraft());
        render();
        root.querySelector("input[data-field=name]")?.focus();
      });
      empty.append(button);
      wrapper.append(empty);
    } else {
      const grid = element("div", "downloader-grid");
      drafts.forEach(draft => grid.append(cardFor(draft)));
      wrapper.append(grid);
    }
    root.replaceChildren(wrapper);
    updateToolbar();
  }

  function updateToolbar() {
    if (!root) return;
    const saveAll = root.querySelector('[data-role="save-all"]');
    if (saveAll) {
      saveAll.disabled = saving || !drafts.some(isDirty);
      saveAll.textContent = saving ? "保存中…" : "保存全部";
    }
  }

  function setStatus(text, kind = "") {
    statusText = text || "";
    statusKind = kind;
    const node = root?.querySelector('[data-role="status"]');
    if (!node) return;
    node.textContent = statusText;
    node.classList.toggle("error", kind === "error");
    node.classList.toggle("success", kind === "success");
  }

  function payloadFor(draft) {
    const mappings = (draft.data.path_mappings || []).map(item => ({
      remote: String(item.remote || "").trim(),
      local: String(item.local || "").trim()
    }));
    const incomplete = mappings.some(item => !item.remote || !item.local);
    if (incomplete) throw new Error("路径映射的两侧都必须填写，或先移除空行");
    const payload = {
      name: String(draft.data.name || "").trim(),
      kind: "qbittorrent",
      host: String(draft.data.host || "").trim(),
      username: String(draft.data.username || "").trim(),
      category: String(draft.data.category || "").trim(),
      save_path: String(draft.data.save_path || "").trim(),
      paused: Boolean(draft.data.paused),
      enabled: Boolean(draft.data.enabled),
      timeout_seconds: Number(draft.data.timeout_seconds || 15),
      path_mappings: mappings
    };
    if (draft.password) payload.password = draft.password;
    if (draft.id) payload.id = draft.id;
    return payload;
  }

  async function saveDraft(uid, options = {}) {
    const draft = drafts.find(item => item.uid === uid);
    if (!draft) return false;
    if (!draft.data.name.trim()) {
      setStatus("请填写下载器名称", "error");
      root.querySelector(`[data-draft-uid="${uid}"] input[data-field=name]`)?.focus();
      return false;
    }
    if (!draft.data.host.trim()) {
      setStatus("请填写 qBittorrent 主机地址", "error");
      root.querySelector(`[data-draft-uid="${uid}"] input[data-field=host]`)?.focus();
      return false;
    }
    saving = true;
    updateToolbar();
    if (!options.silent) setStatus("正在保存下载器…");
    try {
      const payload = payloadFor(draft);
      delete payload.id;
      const result = draft.id
        ? await window.api(`/api/downloaders/${draft.id}`, {
          method: "PATCH",
          body: JSON.stringify(payload)
        })
        : await window.api("/api/downloaders", {
          method: "POST",
          body: JSON.stringify(payload)
        });
      attachDraft(draft, result);
      setStatus(`已保存下载器“${result.name}”`, "success");
      if (options.rerender !== false) render();
      return true;
    } catch (error) {
      setStatus(error.message, "error");
      if (options.rerender !== false) updateDirtyMarker(root.querySelector(`[data-draft-uid="${uid}"]`), draft);
      return false;
    } finally {
      saving = false;
      updateToolbar();
    }
  }

  async function saveAllDrafts() {
    const pending = drafts.filter(isDirty);
    if (!pending.length) {
      setStatus("没有需要保存的下载器修改", "success");
      return;
    }
    for (const draft of pending) {
      const saved = await saveDraft(draft.uid, {silent: true, rerender: false});
      if (!saved) {
        render();
        return;
      }
    }
    render();
    setStatus("下载器配置已全部保存", "success");
  }

  async function testDraft(draft, card) {
    const result = card.querySelector('[data-role="test-result"]');
    result.textContent = "正在连接…";
    result.classList.remove("error", "success");
    try {
      const payload = payloadFor(draft);
      if (!payload.name || !payload.host) {
        throw new Error("请先填写名称和主机地址");
      }
      const response = await window.api("/api/downloaders/test", {
        method: "POST",
        body: JSON.stringify(payload)
      });
      const speed = Number(response.download_speed);
      const suffix = Number.isFinite(speed) && speed > 0
        ? ` · 下载 ${formatSpeed(speed)}`
        : "";
      draft.testResult = `连接成功 · ${response.version || "qBittorrent"}${suffix}`;
      result.textContent = draft.testResult;
      result.classList.add("success");
    } catch (error) {
      draft.testResult = error.message;
      result.textContent = error.message;
      result.classList.add("error");
    }
  }

  function formatSpeed(value) {
    if (value >= 1024 ** 3) return `${(value / 1024 ** 3).toFixed(1)} GiB/s`;
    if (value >= 1024 ** 2) return `${(value / 1024 ** 2).toFixed(1)} MiB/s`;
    if (value >= 1024) return `${(value / 1024).toFixed(1)} KiB/s`;
    return `${value} B/s`;
  }

  async function removeDraft(draft) {
    if (draft.isNew) {
      drafts = drafts.filter(item => item.uid !== draft.uid);
      render();
      setStatus("已移除未保存的下载器");
      return;
    }
    if (!confirm(`删除下载器“${draft.data.name || "未命名"}”？此操作不会删除 qBittorrent 中的任务。`)) {
      return;
    }
    try {
      await window.api(`/api/downloaders/${draft.id}`, {method: "DELETE"});
      drafts = drafts.filter(item => item.uid !== draft.uid);
      render();
      setStatus("下载器已删除", "success");
    } catch (error) {
      setStatus(error.message, "error");
    }
  }

  async function load(force = false) {
    if (!root || loading) return;
    if (hydrated && !force) {
      render();
      return;
    }
    loading = true;
    root.replaceChildren(element("p", "downloader-muted", "正在读取下载器配置…"));
    try {
      const records = await window.api("/api/downloaders");
      drafts = (Array.isArray(records) ? records : []).map((record, index) => {
        const draft = draftFrom(record);
        draft.uid = `saved-${record.id || index}`;
        draft.original = clone(draft.data);
        return draft;
      });
      hydrated = true;
      statusText = "";
      statusKind = "";
      render();
    } catch (error) {
      root.replaceChildren(element("p", "form-error", `下载器配置读取失败：${error.message}`));
    } finally {
      loading = false;
    }
  }

  function mount(host) {
    root = host;
    if (hydrated) {
      render();
    } else {
      drafts = [];
      load();
    }
  }

  function hasUnsavedChanges() {
    return drafts.some(isDirty);
  }

  window.DownloaderSettings = {
    mount,
    hasUnsavedChanges,
    reload: () => load(true)
  };
})();
