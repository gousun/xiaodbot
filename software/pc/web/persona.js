(() => {
  const button = document.getElementById("persona-btn");
  const panel = document.getElementById("persona-editor");
  const backdrop = document.getElementById("persona-editor-backdrop");
  const closeButton = document.getElementById("persona-editor-close");
  const textarea = document.getElementById("persona-editor-text");
  const version = document.getElementById("persona-editor-version");
  const count = document.getElementById("persona-editor-count");
  const dirtyLabel = document.getElementById("persona-editor-dirty");
  const status = document.getElementById("persona-editor-status");
  const saveButton = document.getElementById("persona-editor-save");
  const revertButton = document.getElementById("persona-editor-revert");
  const checkButton = document.getElementById("persona-editor-check");
  const reloadButton = document.getElementById("persona-editor-reload");
  if (!button || !panel || !backdrop || !textarea) return;

  const model = {
    open: false,
    loading: false,
    saving: false,
    editable: false,
    initialized: false,
    dirty: false,
    conflict: false,
    revision: null,
    remoteRevision: null,
    maxChars: 8000,
    savedText: "",
    timer: null,
    returnFocus: null,
  };

  const charLength = (text) => Array.from(text).length;
  const validText = (text) => text.trim().length > 0 && charLength(text) <= model.maxChars;
  const setStatus = (message, kind = "") => {
    status.textContent = message;
    status.dataset.kind = kind;
  };
  const sourceLabel = (source) => ({
    local_override: "已保存",
    sqlite_readonly: "原有人格",
    safe_default: "默认人格",
  }[source] || "人格");
  const updateView = () => {
    const dirty = model.initialized && textarea.value !== model.savedText;
    model.dirty = dirty;
    count.textContent = `${charLength(textarea.value)} / ${model.maxChars} 字`;
    dirtyLabel.textContent = !model.initialized ? "尚未加载" : dirty ? "有未保存修改" : "已保存";
    dirtyLabel.dataset.dirty = String(dirty);
    textarea.disabled = !model.editable || (!model.initialized && model.loading) || model.saving;
    textarea.readOnly = !model.editable;
    saveButton.disabled = !model.editable || !dirty || !validText(textarea.value) ||
      model.conflict || model.loading || model.saving;
    saveButton.textContent = model.saving ? "正在保存…" : "保存人格";
    revertButton.disabled = !model.editable || !dirty || model.saving;
    checkButton.disabled = model.loading || model.saving;
    reloadButton.hidden = !(dirty || model.conflict);
    reloadButton.disabled = model.loading || model.saving;
    if (model.revision === null) {
      version.textContent = model.initialized ? "版本 —" : "正在读取…";
    } else if (model.conflict) {
      version.textContent = `版本 ${model.revision} · 服务器已有更新`;
    } else {
      version.textContent = `版本 ${model.revision} · ${sourceLabel(model.source)}`;
    }
  };
  const responseData = async (response) => {
    let data = {};
    try { data = await response.json(); } catch (_) { /* handled as an API error below */ }
    return { response, data };
  };
  const applyPersona = (persona) => {
    if (!persona || typeof persona !== "object") throw new Error("persona_missing");
    const text = typeof persona.text === "string" ? persona.text : "";
    model.revision = persona.revision ?? null;
    model.source = persona.source;
    model.maxChars = Number.isInteger(persona.max_chars) && persona.max_chars > 0
      ? Math.min(persona.max_chars, 8000) : 8000;
    model.editable = persona.editable === true;
    model.savedText = text;
    textarea.value = text;
    model.initialized = true;
    model.conflict = false;
    model.remoteRevision = null;
    updateView();
  };
  const refresh = async ({ discardDraft = false, quiet = false } = {}) => {
    if (model.loading || model.saving) return false;
    model.loading = true;
    updateView();
    if (!quiet) setStatus("正在读取人格…");
    try {
      const { response, data } = await responseData(await fetch("/api/persona", {
        method: "GET", headers: { Accept: "application/json" }, cache: "no-store",
      }));
      if (!response.ok || data.ok !== true) {
        if (response.status === 403 || response.status === 404) {
          model.editable = false;
          setStatus("当前运行模式不支持编辑人格。", "error");
        } else {
          setStatus("暂时无法读取人格，请检查连接后重试。", "error");
        }
        return false;
      }
      const persona = data.persona || {};
      const incomingRevision = persona.revision ?? null;
      const incomingText = typeof persona.text === "string" ? persona.text : "";
      if (model.initialized && !discardDraft) {
        if (model.dirty) {
          if (incomingRevision !== model.revision) {
            model.conflict = true;
            model.remoteRevision = incomingRevision;
            updateView();
            setStatus("服务器上的人格已更新。草稿仍保留；加载最新人格会放弃草稿。", "error");
          }
          return true;
        }
        if (incomingRevision === model.revision && incomingText === model.savedText) {
          model.editable = persona.editable === true;
          model.source = persona.source;
          model.maxChars = Number.isInteger(persona.max_chars) && persona.max_chars > 0
            ? Math.min(persona.max_chars, 8000) : 8000;
          updateView();
          if (!quiet) setStatus("");
          return true;
        }
      }
      applyPersona(persona);
      if (!model.editable) {
        setStatus("当前人格为只读内容。", "");
      } else if (!quiet) {
        setStatus(discardDraft ? "已加载最新人格，草稿已放弃。" : "人格已加载。", "success");
      }
      return true;
    } catch (_) {
      setStatus("暂时无法读取人格，请检查连接后重试。", "error");
      return false;
    } finally {
      model.loading = false;
      updateView();
    }
  };
  const save = async () => {
    if (!model.editable || !model.dirty || !validText(textarea.value) || model.conflict ||
        model.saving || model.revision === null) return false;
    model.saving = true;
    updateView();
    setStatus("正在保存人格…");
    try {
      const { response, data } = await responseData(await fetch("/api/persona", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ text: textarea.value, expected_revision: model.revision }),
      }));
      if (response.status === 409 || data.error === "persona_conflict") {
        model.conflict = true;
        model.remoteRevision = data.current_revision ?? null;
        setStatus("人格已被其他窗口更新，草稿已保留。请加载最新人格后再编辑。", "error");
        return false;
      }
      if (response.status === 400) {
        setStatus("人格内容未通过校验。请检查内容后重试。", "error");
        return false;
      }
      if (response.status === 503) {
        setStatus("人格暂时无法保存，请稍后重试。草稿已保留。", "error");
        return false;
      }
      if (!response.ok || data.ok !== true || !data.persona) {
        setStatus("保存失败，草稿已保留。请检查连接后重试。", "error");
        return false;
      }
      applyPersona(data.persona);
      setStatus("人格已保存，从下一轮对话生效。", "success");
      return true;
    } catch (_) {
      setStatus("保存未完成，草稿已保留。请检查连接后重试。", "error");
      return false;
    } finally {
      model.saving = false;
      updateView();
    }
  };
  const open = () => {
    if (model.open) return;
    model.open = true;
    model.returnFocus = document.activeElement;
    panel.hidden = false;
    backdrop.hidden = panel.dataset.inline === "true";
    if (panel.dataset.inline !== "true") document.body.classList.add("drawer-open");
    updateView();
    if (panel.dataset.inline !== "true") closeButton.focus();
    refresh({ quiet: model.initialized }).catch(() => {});
    model.timer = window.setInterval(() => {
      if (model.open) refresh({ quiet: true }).catch(() => {});
    }, 15000);
  };
  const close = () => {
    if (!model.open) return;
    model.open = false;
    panel.hidden = true;
    backdrop.hidden = true;
    const settingsDrawer = document.getElementById("settings-drawer");
    if (!settingsDrawer || settingsDrawer.hidden) document.body.classList.remove("drawer-open");
    if (model.timer !== null) window.clearInterval(model.timer);
    model.timer = null;
    if (panel.dataset.inline !== "true" && model.returnFocus && typeof model.returnFocus.focus === "function") model.returnFocus.focus();
  };
  const revert = () => {
    textarea.value = model.savedText;
    updateView();
    setStatus(model.conflict
      ? "已撤销本地修改；服务器已有更新，请加载最新人格。"
      : "已撤销未保存修改。", model.conflict ? "error" : "success");
  };
  const focusables = () => Array.from(panel.querySelectorAll(
    'button:not([disabled]):not([hidden]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])'
  )).filter((element) => !element.hidden && element.getAttribute("aria-hidden") !== "true");

  button.addEventListener("click", open);
  window.addEventListener("robot:page-changed",event=>{if(panel.dataset.inline === "true"){if(event.detail.page === "settings")open();else close();}});
  closeButton.addEventListener("click", close);
  backdrop.addEventListener("click", close);
  saveButton.addEventListener("click", () => save().catch(() => {}));
  revertButton.addEventListener("click", revert);
  checkButton.addEventListener("click", () => refresh().catch(() => {}));
  reloadButton.addEventListener("click", () => refresh({ discardDraft: true }).catch(() => {}));
  textarea.addEventListener("input", () => {
    if (charLength(textarea.value) > model.maxChars) {
      setStatus(`人格最多 ${model.maxChars} 字；草稿已保留，请缩短后再保存。`, "error");
    } else if (!textarea.value.trim()) {
      setStatus("人格内容不能为空。", "error");
    } else if (model.conflict) {
      setStatus("服务器上的人格已更新。草稿仍保留；加载最新人格会放弃草稿。", "error");
    } else {
      setStatus("");
    }
    updateView();
  });
  panel.addEventListener("keydown", (event) => {
    if (panel.dataset.inline === "true" || event.key !== "Tab") return;
    const items = focusables();
    if (!items.length) { event.preventDefault(); panel.focus(); return; }
    const first = items[0], last = items[items.length - 1];
    if (event.shiftKey && (document.activeElement === first || document.activeElement === panel)) {
      event.preventDefault(); last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault(); first.focus();
    }
  });
  document.addEventListener("keydown", (event) => {
    if (!model.open || panel.dataset.inline === "true") return;
    if (event.key === "Escape") {
      event.preventDefault();
      close();
    } else if (event.key === "Tab" && !panel.contains(document.activeElement)) {
      event.preventDefault();
      const items = focusables();
      (event.shiftKey ? items[items.length - 1] : items[0] || panel).focus();
    }
  });
  window.personaEditor = Object.freeze({
    open, close, refresh, save,
    getState: () => ({
      open: model.open, loading: model.loading, saving: model.saving,
      editable: model.editable, dirty: model.dirty, conflict: model.conflict,
      revision: model.revision, remoteRevision: model.remoteRevision,
      maxChars: model.maxChars, charCount: charLength(textarea.value),
      validText: validText(textarea.value), text: textarea.value,
    }),
  });
})();
