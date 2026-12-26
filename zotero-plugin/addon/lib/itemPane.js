// Copyright 2026 Google LLC
// Licensed under the Apache License, Version 2.0

var ZocratesItemPane = {
  sectionId: "zocrates-converter-section",
  pluginID: "zocrates@alexplaka.dev",
  registeredID: null,
  _activePanes: new Map(), // Map<HTMLElement (body), { item, renderId }>
  _refreshTimer: null,
  _renderCounter: 0,
  _observer: null,
  _notePaneNoteEditor: null,
  _notePaneItemDescriptor: null,
  _notePaneSection: null,
  _notePaneSectionBody: null,
  _notePaneHookRetryTimer: null,
  _notePaneIconTimers: [],
  _notePaneUnregistered: false,
  _noteActionFeedback: null,

  _getObserver() {
    if (!this._observer) {
      this._observer = {
        observe: (subject, topic, data) => {
          if (topic === "zocrates-document-converted") {
            this.refresh();
          }
        },
      };
    }
    return this._observer;
  },

  getServerUrl() {
    // Single source of truth installed by bootstrap.js, with defensive fallback.
    try {
      const url = Zotero?.Zocrates?.getBackendUrl?.();
      if (url) return url;
    } catch (e) {}
    return "http://127.0.0.1:8765";
  },

  getAuthHeaders(extraHeaders = {}) {
    try {
      if (typeof Zotero !== "undefined" && Zotero?.Zocrates?.getAuthHeaders) {
        return Zotero.Zocrates.getAuthHeaders(extraHeaders);
      }
      const token = (typeof Zotero !== "undefined" && (Zotero?.Zocrates?.getAuthToken?.() || Zotero?.Zocrates?._authToken)) || "";
      if (token) {
        return { ...extraHeaders, Authorization: "Bearer " + token };
      }
    } catch (e) {}
    return { ...extraHeaders };
  },

  register() {
    if (!Zotero.ItemPaneManager || typeof Zotero.ItemPaneManager.registerSection !== "function") {
      Zotero.debug("Zocrates: ItemPaneManager not supported in this Zotero version");
      return;
    }

    try {
      this.registeredID = Zotero.ItemPaneManager.registerSection({
        paneID: this.sectionId,
        pluginID: this.pluginID,
        header: {
          l10nID: "zocrates-section-header",
          icon: "chrome://zocrates/content/icons/icon-16.png",
        },
        sidenav: {
          l10nID: "zocrates-section-sidenav",
          icon: "chrome://zocrates/content/icons/icon-20.png",
        },
        onInit: ({ paneID }) => {
          Zotero.debug("Zocrates: ItemPane section initialized: " + paneID);
        },
        onItemChange: ({ item, setEnabled }) => {
          if (setEnabled) {
            setEnabled(!!item);
          }
        },
        onRender: this.onRender.bind(this),
        onUnmount: this.onUnmount.bind(this),
      });

      Zotero.debug("Zocrates: ItemPane section registered with ID: " + this.registeredID);

      // Zotero 10 renders `note-editor` (not `item-details`) for notes, so custom
      // ItemPaneManager sections are not mounted in note mode. Inject a native
      // collapsible section into the item-pane note editor for note parity.
      this._notePaneUnregistered = false;
      this._hookNotePane();
      try {
        if (typeof Zotero !== "undefined" && Zotero.uiReadyPromise && typeof Zotero.uiReadyPromise.then === "function") {
          Zotero.uiReadyPromise.then(() => this._hookNotePane()).catch(() => {});
        }
      } catch (e) {}

      // Register observer for document conversion events
      if (typeof Services !== "undefined" && Services.obs) {
        Services.obs.addObserver(this._getObserver(), "zocrates-document-converted", false);
      }
    } catch (e) {
      Zotero.debug("Zocrates: Error registering ItemPane section: " + e);
    }
  },

  unregister() {
    this._unhookNotePane();
    if (this._refreshTimer) {
      clearTimeout(this._refreshTimer);
      this._refreshTimer = null;
    }
    this._activePanes.clear();

    // Unregister observer
    if (this._observer && typeof Services !== "undefined" && Services.obs) {
      try {
        Services.obs.removeObserver(this._observer, "zocrates-document-converted");
        this._observer = null;
      } catch (e) {}
    }

    let idToUnregister = this.registeredID || this.sectionId;
    if (Zotero.ItemPaneManager && typeof Zotero.ItemPaneManager.unregisterSection === "function") {
      try {
        Zotero.ItemPaneManager.unregisterSection(idToUnregister);
        Zotero.debug("Zocrates: ItemPane section unregistered: " + idToUnregister);
      } catch (e) {
        Zotero.debug("Zocrates: Error unregistering ItemPane section: " + e);
      }
    }
  },

  _hookNotePane(attempt = 0) {
    if (this._notePaneUnregistered || this._notePaneNoteEditor) return;
    let win = null;
    try {
      if (typeof Zotero !== "undefined" && typeof Zotero.getMainWindow === "function") {
        win = Zotero.getMainWindow();
      }
    } catch (e) {}
    if (!win && typeof document !== "undefined") {
      win = { document };
    }
    let doc = win && win.document;
    let noteEditor = doc && typeof doc.getElementById === "function" ? doc.getElementById("zotero-note-editor") : null;

    let descriptor = null;
    if (noteEditor) {
      let proto = Object.getPrototypeOf(noteEditor);
      while (proto && !descriptor) {
        descriptor = Object.getOwnPropertyDescriptor(proto, "item");
        proto = Object.getPrototypeOf(proto);
      }
    }

    if (!noteEditor || !descriptor || typeof descriptor.get !== "function" || typeof descriptor.set !== "function") {
      if (attempt < 60) {
        if (this._notePaneHookRetryTimer) {
          clearTimeout(this._notePaneHookRetryTimer);
        }
        this._notePaneHookRetryTimer = setTimeout(() => {
          this._notePaneHookRetryTimer = null;
          this._hookNotePane(attempt + 1);
        }, 500);
      }
      return;
    }

    let pane = this;
    this._notePaneNoteEditor = noteEditor;
    this._notePaneItemDescriptor = descriptor;
    try {
      Object.defineProperty(noteEditor, "item", {
        configurable: true,
        enumerable: false,
        get() {
          return descriptor.get.call(this);
        },
        set(value) {
          descriptor.set.call(this, value);
          try {
            pane.onNotePaneItemChanged(this, value);
          } catch (e) {
            Zotero.debug("Zocrates: Error updating note pane: " + e);
          }
        },
      });
    } catch (e) {
      Zotero.debug("Zocrates: Error hooking note editor item setter: " + e);
      this._notePaneNoteEditor = null;
      this._notePaneItemDescriptor = null;
      return;
    }

    this._ensureNotePaneSection(noteEditor);
    let currentItem = null;
    try {
      currentItem = descriptor.get.call(noteEditor);
    } catch (e) {}
    if (currentItem) {
      this.onNotePaneItemChanged(noteEditor, currentItem);
    }
  },

  _unhookNotePane() {
    this._notePaneUnregistered = true;
    if (this._notePaneHookRetryTimer) {
      clearTimeout(this._notePaneHookRetryTimer);
      this._notePaneHookRetryTimer = null;
    }
    if (this._notePaneIconTimers && this._notePaneIconTimers.length) {
      for (let timer of this._notePaneIconTimers) {
        clearTimeout(timer);
      }
    }
    this._notePaneIconTimers = [];

    let body = this._notePaneSectionBody;
    if (body && this._activePanes) {
      this._activePanes.delete(body);
    }
    let section = this._notePaneSection;
    if (section && section.parentNode) {
      try {
        section.parentNode.removeChild(section);
      } catch (e) {}
    }
    if (this._notePaneNoteEditor) {
      try {
        delete this._notePaneNoteEditor.item;
      } catch (e) {}
    }
    this._notePaneNoteEditor = null;
    this._notePaneItemDescriptor = null;
    this._notePaneSection = null;
    this._notePaneSectionBody = null;
    this._noteActionFeedback = null;
  },

  _ensureNotePaneSection(noteEditor) {
    if (!noteEditor) return null;
    let existing = this._notePaneSection;
    if (existing && (existing.parentNode === noteEditor || (typeof noteEditor.contains === "function" && noteEditor.contains(existing)))) {
      return existing;
    }
    if (existing && this._notePaneSectionBody && this._activePanes) {
      this._activePanes.delete(this._notePaneSectionBody);
    }

    let doc = noteEditor.ownerDocument || (typeof document !== "undefined" ? document : null);
    if (!doc) return null;

    let section = doc.createXULElement ? doc.createXULElement("collapsible-section") : doc.createElement("collapsible-section");
    section.setAttribute("data-pane", "zocrates-note-status");
    section.setAttribute("custom", "true");
    section.setAttribute("no-context-menu", "true");
    section.setAttribute("label", "Zocrates: Document Status");
    try {
      if (typeof Zotero !== "undefined" && Zotero.Prefs) {
        let prefKey = "panes.zocrates-note-status.open";
        let seedMarker = "panes.zocrates-note-status.collapsed-seeded";
        let seeded = Zotero.Prefs.get(seedMarker);
        if (seeded === undefined || Zotero.Prefs.get(prefKey) === undefined) {
          Zotero.Prefs.set(prefKey, false);
          if (seeded === undefined) {
            Zotero.Prefs.set(seedMarker, true);
          }
        }
      }
    } catch (e) {}
    if (section.style) {
      section.style.flexShrink = "0";
      section.style.borderBottom = "1px solid var(--fill-quinary, rgba(128,128,128,0.25))";
      section.style.paddingInline = "8px";
    }

    try {
      if (doc.l10n && typeof doc.l10n.formatValue === "function") {
        doc.l10n.formatValue("zocrates-section-header").then((label) => {
          if (label) section.setAttribute("label", label);
        }).catch(() => {});
      }
    } catch (e) {}

    let body = doc.createElementNS
      ? doc.createElementNS("http://www.w3.org/1999/xhtml", "div")
      : doc.createElement("div");
    body.setAttribute("data-type", "body");
    body.className = "body zocrates-note-status-body";
    if (!body.ownerDocument) {
      try {
        body.ownerDocument = doc;
      } catch (e) {}
    }
    section.appendChild(body);

    let children = noteEditor.children ? Array.prototype.slice.call(noteEditor.children) : [];
    let box = null;
    let boxIndex = -1;
    for (let i = 0; i < children.length; i++) {
      let child = children[i];
      if (child && typeof child.tagName === "string" && child.tagName.toLowerCase() === "box") {
        box = child;
        boxIndex = i;
        break;
      }
    }
    let refChild = box && boxIndex >= 0 && boxIndex + 1 < children.length ? children[boxIndex + 1] : null;
    if (box && refChild && typeof noteEditor.insertBefore === "function") {
      noteEditor.insertBefore(section, refChild);
    } else if (typeof noteEditor.appendChild === "function") {
      noteEditor.appendChild(section);
    }

    this._notePaneSection = section;
    this._notePaneSectionBody = body;

    this._installNotePaneIcon(section);
    let scheduleIconRetry = (delay) => {
      let timer = setTimeout(() => {
        this._notePaneIconTimers = this._notePaneIconTimers.filter((t) => t !== timer);
        if (!this._notePaneUnregistered && section.parentNode) {
          this._installNotePaneIcon(section);
        }
      }, delay);
      this._notePaneIconTimers.push(timer);
    };
    scheduleIconRetry(0);
    scheduleIconRetry(100);
    return section;
  },

  _installNotePaneIcon(section) {
    try {
      if (!section || typeof section.querySelector !== "function") return false;
      let titleBox = section.querySelector(".title-box");
      if (!titleBox) return false;
      if (typeof titleBox.querySelector === "function" && titleBox.querySelector("img.zocrates-note-section-icon")) {
        return true;
      }
      let doc = section.ownerDocument || (this._notePaneNoteEditor && this._notePaneNoteEditor.ownerDocument) || (typeof document !== "undefined" ? document : null);
      if (!doc) return false;
      let img = doc.createElementNS
        ? doc.createElementNS("http://www.w3.org/1999/xhtml", "img")
        : doc.createElement("img");
      img.className = "zocrates-note-section-icon";
      img.setAttribute("src", "chrome://zocrates/content/icons/icon-16.png");
      if (img.style) {
        img.style.width = "16px";
        img.style.height = "16px";
        img.style.flexShrink = "0";
        img.style.display = "block";
      }
      let title = typeof titleBox.querySelector === "function" ? titleBox.querySelector(".title") : null;
      if (title && typeof titleBox.insertBefore === "function") {
        titleBox.insertBefore(img, title);
      } else {
        titleBox.appendChild(img);
      }
      return true;
    } catch (e) {
      Zotero.debug("Zocrates: Error installing note pane icon: " + e);
      return false;
    }
  },

  onNotePaneItemChanged(noteEditor, item) {
    try {
      if (!noteEditor || !item) return;
      if (typeof item.isNote === "function" && !item.isNote()) return;
      this._ensureNotePaneSection(noteEditor);
      let body = this._notePaneSectionBody;
      if (!body) return;
      try {
        let result = this.onRender({ body, item });
        if (result && typeof result.catch === "function") {
          result.catch((e) => Zotero.debug("Zocrates: Note pane render failed: " + e));
        }
      } catch (e) {
        Zotero.debug("Zocrates: Note pane render error: " + e);
      }
    } catch (e) {
      Zotero.debug("Zocrates: Error handling note pane item change: " + e);
    }
  },

  async getTargetDescriptor(item) {
    if (!item) return null;
    try {
      if (typeof item.isNote === "function" && item.isNote()) {
        return { kind: "note", key: item.key };
      }
      if (typeof item.isAttachment === "function" && item.isAttachment()) {
        return { kind: "attachment", key: item.key };
      }
      if (typeof item.isRegularItem === "function" && item.isRegularItem()) {
        return { kind: "regular", key: item.key };
      }
    } catch (e) {
      Zotero.debug("Zocrates: Error resolving item target descriptor: " + e);
    }
    return null;
  },

  async getTargetAttachmentKey(item) {
    // Compatibility wrapper for attachment/regular targeting; notes are excluded.
    let descriptor = await this.getTargetDescriptor(item);
    if (!descriptor || descriptor.kind === "note") return null;
    return descriptor.key;
  },

  _notify(message, kind) {
    try {
      let zoteroGlobal = (typeof Zotero !== "undefined") ? Zotero : (window.parent && window.parent.Zotero ? window.parent.Zotero : null);
      if (zoteroGlobal && zoteroGlobal.Zocrates && zoteroGlobal.Zocrates.Notifier) {
        zoteroGlobal.Zocrates.Notifier.add(message, kind);
        return;
      }
    } catch (e) {}
    try {
      Zotero.debug("Zocrates: " + message);
    } catch (e) {}
  },

  _createHashCell(doc, XHTMLNS, sourceHash) {
    let hashTrunc = sourceHash ? sourceHash.substring(0, 12) + "..." : "N/A";
    let tdVal = doc.createElementNS(XHTMLNS, "td");
    tdVal.style.cssText = "font-family: monospace; font-size: 10px; display: flex; align-items: center; justify-content: space-between; gap: 4px;";

    let hashSpan = doc.createElementNS(XHTMLNS, "span");
    hashSpan.textContent = hashTrunc;
    if (sourceHash) hashSpan.setAttribute("title", sourceHash);
    tdVal.appendChild(hashSpan);

    if (sourceHash) {
      let copyBtn = doc.createElementNS(XHTMLNS, "button");
      copyBtn.textContent = "Copy";
      copyBtn.style.cssText = "padding: 1px 5px; font-size: 10px; cursor: pointer; border-radius: 3px; background: var(--zotero-button-background, rgba(99, 102, 241, 0.12)); color: var(--zotero-text-color, inherit); border: 1px solid var(--zotero-border-color, rgba(99, 102, 241, 0.3)); font-weight: 500;";

      copyBtn.addEventListener("click", (e) => {
        e.preventDefault();
        try {
          if (typeof Zotero !== "undefined" && Zotero.Utilities && Zotero.Utilities.Internal && typeof Zotero.Utilities.Internal.copyTextToClipboard === "function") {
            Zotero.Utilities.Internal.copyTextToClipboard(sourceHash);
          } else if (navigator.clipboard) {
            navigator.clipboard.writeText(sourceHash);
          }
          copyBtn.textContent = "Copied!";
          setTimeout(() => { copyBtn.textContent = "Copy"; }, 1500);
        } catch (err) {
          alert("Full SHA-256 Hash:\n\n" + sourceHash);
        }
      });
      tdVal.appendChild(copyBtn);
    }
    return tdVal;
  },

  _createViewMarkdownButton(doc, XHTMLNS, targetKey, meta, statusData) {
    let viewBtn = doc.createElementNS(XHTMLNS, "button");
    viewBtn.className = "zocrates-view-markdown-btn";
    viewBtn.textContent = "View Markdown";
    viewBtn.style.cssText = "width: 100%; margin-top: 4px; margin-bottom: 8px; padding: 5px 8px; font-size: 11px; cursor: pointer; border-radius: 4px; background: var(--zotero-button-background, rgba(99, 102, 241, 0.12)); color: var(--zotero-text-color, inherit); border: 1px solid var(--zotero-border-color, rgba(99, 102, 241, 0.3)); font-weight: 500;";

    viewBtn.addEventListener("click", () => {
      try {
        let mdPath = (statusData && statusData.markdown_path) || (meta && meta.markdown_path) || "";
        if (!mdPath && typeof Zotero !== "undefined" && Zotero.DataDirectory && Zotero.DataDirectory.dir) {
          mdPath = Zotero.DataDirectory.dir + "/zocrates-data/corpus/" + targetKey + "/document.md";
        }
        if (mdPath && typeof Zotero !== "undefined" && typeof Zotero.launchFile === "function") {
          Zotero.launchFile(mdPath);
        } else if (mdPath) {
          alert("Markdown document path:\n" + mdPath);
        } else {
          alert("Markdown file path not found for target key: " + targetKey);
        }
      } catch (e) {
        alert("Failed to launch Markdown viewer: " + e.message);
      }
    });
    return viewBtn;
  },

  async onRender(context) {
    if (!context || !context.body || !context.body.isConnected) return;
    let { body, item } = context;

    // Track active mounted pane with a unique render ID to ignore stale async responses
    let renderId = ++this._renderCounter;
    this._activePanes.set(body, { item, renderId });

    let doc = body.ownerDocument;
    const XHTMLNS = "http://www.w3.org/1999/xhtml";

    let sectionEl = body.closest ? body.closest("collapsible-section") : body.parentElement;
    if (sectionEl) {
      sectionEl.setAttribute("label", "Zocrates: Document Status");
      sectionEl.label = "Zocrates: Document Status";
    }

    body.innerHTML = "";
    body.className = "zocrates-item-pane-container";
    body.style.cssText = "padding: 8px 12px; font-size: 12px; line-height: 1.4; color: var(--zotero-text-color, inherit);";

    let target = await this.getTargetDescriptor(item);
    if (!body.isConnected || this._activePanes.get(body)?.renderId !== renderId) return;

    if (!target) {
      let msg = doc.createElementNS(XHTMLNS, "div");
      msg.style.cssText = "color: var(--zotero-text-muted, #777); font-style: italic;";
      msg.textContent = "No convertible document attachment found for selected item.";
      body.appendChild(msg);
      return;
    }

    let itemKey = target.key;
    let loadingDiv = doc.createElementNS(XHTMLNS, "div");
    loadingDiv.className = "zocrates-loading";
    loadingDiv.style.cssText = "color: var(--zotero-text-muted, #777);";
    loadingDiv.textContent = target.kind === "note" ? "Loading note status..." : "Loading converter status...";
    body.appendChild(loadingDiv);

    let fetchFn = (body.ownerGlobal && body.ownerGlobal.fetch) || (body.ownerDocument && body.ownerDocument.defaultView && body.ownerDocument.defaultView.fetch) || fetch;

    try {
      let serverUrl = this.getServerUrl();
      let authHeaders = this.getAuthHeaders();

      if (target.kind === "note") {
        let statusRes = await fetchFn(`${serverUrl}/items/${itemKey}/status`, { headers: authHeaders });
        if (!body.isConnected || this._activePanes.get(body)?.renderId !== renderId) return;
        if (!statusRes.ok) {
          let text = await statusRes.text().catch(() => statusRes.statusText);
          throw new Error(`Item status endpoint returned HTTP ${statusRes.status}: ${text}`);
        }
        let statusData = await statusRes.json();
        if (!body.isConnected || this._activePanes.get(body)?.renderId !== renderId) return;
        this.renderNoteContent(body, item, itemKey, statusData);
        return;
      }

      let [statusRes, convertersRes] = await Promise.all([
        fetchFn(`${serverUrl}/items/${itemKey}/status`, { headers: authHeaders }),
        fetchFn(`${serverUrl}/converters`, { headers: authHeaders })
      ]);

      if (!body.isConnected || this._activePanes.get(body)?.renderId !== renderId) return;

      if (!statusRes.ok) {
        let text = await statusRes.text().catch(() => statusRes.statusText);
        throw new Error(`Item status endpoint returned HTTP ${statusRes.status}: ${text}`);
      }
      if (!convertersRes.ok) {
        let text = await convertersRes.text().catch(() => convertersRes.statusText);
        throw new Error(`Converters endpoint returned HTTP ${convertersRes.status}: ${text}`);
      }

      let statusData = await statusRes.json();
      let convertersData = await convertersRes.json();

      if (!body.isConnected || this._activePanes.get(body)?.renderId !== renderId) return;

      this.renderWidgetContent(body, item, itemKey, statusData, convertersData.converters || []);
    } catch (err) {
      if (!body.isConnected || this._activePanes.get(body)?.renderId !== renderId) return;
      Zotero.debug("Zocrates: ItemPane render error: " + err);
      body.innerHTML = "";
      let errBox = doc.createElementNS(XHTMLNS, "div");
      errBox.style.cssText = "color: var(--zotero-text-error, #d97706); background: rgba(217, 119, 6, 0.1); padding: 8px; border-radius: 4px;";
      
      let errTitle = doc.createElementNS(XHTMLNS, "strong");
      errTitle.textContent = "Zocrates Server Disconnected";
      errBox.appendChild(errTitle);

      errBox.appendChild(doc.createElementNS(XHTMLNS, "br"));

      let errDetail = doc.createElementNS(XHTMLNS, "span");
      errDetail.style.cssText = "font-size: 11px;";
      errDetail.textContent = err.message || String(err);
      errBox.appendChild(errDetail);

      body.appendChild(errBox);
    }
  },

  renderNoteContent(body, item, itemKey, statusData) {
    body.innerHTML = "";
    let doc = body.ownerDocument;
    const XHTMLNS = "http://www.w3.org/1999/xhtml";

    if (!statusData || statusData.item_kind !== "note") {
      let unavailable = doc.createElementNS(XHTMLNS, "div");
      unavailable.style.cssText = "color: var(--zotero-text-muted, #777); font-style: italic;";
      unavailable.textContent = "Note status unavailable. Try refreshing the library.";
      body.appendChild(unavailable);
      return;
    }

    if (statusData.is_trashed || statusData.note_state === "trashed") {
      let trashed = doc.createElementNS(XHTMLNS, "div");
      trashed.style.cssText = "color: var(--zotero-text-muted, #777); font-style: italic;";
      trashed.textContent = "This note is in the trash or unavailable.";
      body.appendChild(trashed);
      return;
    }

    if (this._noteActionFeedback && this._noteActionFeedback.itemKey !== itemKey) {
      this._noteActionFeedback = null;
    }

    let meta = statusData.metadata || null;
    let noteTitle = statusData.title || "Note";
    let state = statusData.note_state || "unknown";
    const stateBadges = {
      indexed: { text: "Ingested & Indexed", color: "#16a34a" },
      pending_index: { text: "Bundle Ready (Pending Index)", color: "#ca8a04" },
      stale: { text: "Needs Refresh", color: "#d97706" },
      not_materialized: { text: "Not Materialized", color: "#6b7280" },
      empty: { text: "No Indexable Content", color: "#6b7280" },
      trashed: { text: "In Trash", color: "#6b7280" },
      unknown: { text: "Status Unavailable", color: "#6b7280" },
    };
    let badgeInfo = stateBadges[state] || stateBadges.unknown;

    // Status Badge
    let statusRow = doc.createElementNS(XHTMLNS, "div");
    statusRow.style.cssText = "margin-bottom: 8px; display: flex; align-items: center; justify-content: space-between;";

    let statusLabel = doc.createElementNS(XHTMLNS, "span");
    statusLabel.style.cssText = "font-weight: 600;";
    statusLabel.textContent = "Status:";
    statusRow.appendChild(statusLabel);

    let badgeSpan = doc.createElementNS(XHTMLNS, "span");
    badgeSpan.className = "zocrates-note-state-badge";
    badgeSpan.setAttribute("data-note-state", state);
    badgeSpan.style.cssText = `background-color: ${badgeInfo.color}; color: #ffffff; padding: 2px 6px; border-radius: 4px; font-size: 11px; font-weight: 500;`;
    badgeSpan.textContent = badgeInfo.text;
    statusRow.appendChild(badgeSpan);
    body.appendChild(statusRow);

    // Applicable note metadata only (no Engine/Parse Quality/Checkpoint rows).
    let metaTable = doc.createElementNS(XHTMLNS, "table");
    metaTable.style.cssText = "width: 100%; border-collapse: collapse; margin-bottom: 10px; font-size: 11px;";

    let parentValue = statusData.parent_title || statusData.parent_item_key || "Standalone";
    let rowsData = [["Parent:", parentValue]];
    if (meta) {
      let convertedDate = meta.converted_at ? new Date(meta.converted_at).toLocaleString() : 'N/A';
      let charCount = meta.char_count != null ? Number(meta.char_count).toLocaleString() : '0';
      rowsData.push(["Converted:", convertedDate]);
      rowsData.push(["Char Count:", charCount]);
      rowsData.push(["Source Hash:", meta.source_hash ? meta.source_hash.substring(0, 12) + '...' : 'N/A']);
    }

    rowsData.forEach(([label, val]) => {
      let tr = doc.createElementNS(XHTMLNS, "tr");

      let tdLabel = doc.createElementNS(XHTMLNS, "td");
      tdLabel.style.cssText = "color: var(--zotero-text-muted, #666); padding: 2px 0; width: 35%;";
      tdLabel.textContent = label;
      tr.appendChild(tdLabel);

      let tdVal;
      if (label === "Source Hash:") {
        tdVal = this._createHashCell(doc, XHTMLNS, meta ? meta.source_hash : null);
      } else {
        tdVal = doc.createElementNS(XHTMLNS, "td");
        tdVal.textContent = val;
      }
      tr.appendChild(tdVal);

      metaTable.appendChild(tr);
    });
    body.appendChild(metaTable);

    // View Markdown whenever cached, even with missing/legacy metadata.
    if (statusData.is_cached) {
      body.appendChild(this._createViewMarkdownButton(doc, XHTMLNS, itemKey, meta, statusData));
    }

    // Re-index Note action (single button; no converter selector).
    let controlsBox = doc.createElementNS(XHTMLNS, "div");
    controlsBox.style.cssText = "margin-top: 10px; border-top: 1px solid var(--zotero-border-color, #e5e7eb); padding-top: 10px;";

    let refreshBtn = doc.createElementNS(XHTMLNS, "button");
    refreshBtn.className = "zocrates-note-refresh-btn";
    refreshBtn.textContent = "Re-index Note";
    refreshBtn.setAttribute("title", "Updates the note bundle and search index from the current Zotero note");
    refreshBtn.style.cssText = "width: 100%; padding: 4px 8px; font-size: 11px; cursor: pointer; border-radius: 4px; background: var(--zotero-button-background, rgba(99, 102, 241, 0.12)); color: var(--zotero-text-color, inherit); border: 1px solid var(--zotero-border-color, rgba(99, 102, 241, 0.3)); font-weight: 500;";

    let feedbackDiv = doc.createElementNS(XHTMLNS, "div");
    feedbackDiv.className = "zocrates-note-action-feedback";
    feedbackDiv.setAttribute("role", "status");
    feedbackDiv.setAttribute("aria-live", "polite");
    feedbackDiv.style.cssText = "margin-top: 6px; font-size: 11px; line-height: 1.3; display: none;";

    let setFeedback = (message, kind = "info") => {
      feedbackDiv.textContent = message || "";
      feedbackDiv.style.display = message ? "block" : "none";
      feedbackDiv.style.color = kind === "error" ? "#dc2626" : (kind === "success" ? "#16a34a" : "var(--zotero-text-muted, #777)");
    };

    if (this._noteActionFeedback && this._noteActionFeedback.itemKey === itemKey) {
      let pending = this._noteActionFeedback;
      this._noteActionFeedback = null;
      setFeedback(pending.message, pending.kind);
    }

    refreshBtn.addEventListener("click", async () => {
      refreshBtn.disabled = true;
      refreshBtn.textContent = "Re-indexing Note...";
      setFeedback("");
      let paneInfo = this._activePanes.get(body);
      let shouldRefresh = false;
      let serverUrl = this.getServerUrl();
      let fetchFn = (body.ownerGlobal && body.ownerGlobal.fetch) || (body.ownerDocument && body.ownerDocument.defaultView && body.ownerDocument.defaultView.fetch) || fetch;
      try {
        let res = await fetchFn(`${serverUrl}/items/ingest`, {
          method: "POST",
          headers: this.getAuthHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify({ item_keys: [itemKey] })
        });
        if (!res.ok) {
          let text = await res.text().catch(() => res.statusText || "");
          throw new Error(`HTTP ${res.status}${text ? ": " + text : ""}`);
        }
        let data = await res.json().catch(() => ({}));
        if (!body.isConnected || (paneInfo !== undefined && this._activePanes.get(body) !== paneInfo)) return;
        let result = data && data.results ? data.results[itemKey] : undefined;
        if (result === "processed") {
          setFeedback("Note re-indexed.", "success");
          this._noteActionFeedback = { itemKey, message: "Note re-indexed.", kind: "success" };
          this._notify(`✅ Note re-indexed: ${noteTitle}`, "info");
          shouldRefresh = true;
        } else if (result === "skipped") {
          setFeedback("Already up to date — no changes needed.", "info");
          this._notify("Note is already up to date — no changes needed", "info");
        } else if (typeof result === "string" && result.startsWith("error:")) {
          let detail = result.slice(6).trim();
          setFeedback(`Re-index failed: ${detail}`, "error");
          this._notify(`Re-index failed for ${noteTitle}: ${detail}`, "error");
        } else if (result === undefined || result === null) {
          setFeedback("Re-index failed: unexpected empty response", "error");
          this._notify(`Re-index failed for ${noteTitle}: unexpected empty response`, "error");
        } else {
          setFeedback(`Re-index failed: ${String(result)}`, "error");
          this._notify(`Re-index failed for ${noteTitle}: ${String(result)}`, "error");
        }
      } catch (e) {
        let detail = e.message || String(e);
        setFeedback(`Re-index failed: ${detail}`, "error");
        this._notify(`Re-index failed for ${noteTitle}: ${detail}`, "error");
      } finally {
        refreshBtn.disabled = false;
        refreshBtn.textContent = "Re-index Note";
        if (shouldRefresh) {
          this.refresh();
        }
      }
    });
    controlsBox.appendChild(refreshBtn);
    controlsBox.appendChild(feedbackDiv);
    body.appendChild(controlsBox);
  },

  renderWidgetContent(body, item, itemKey, statusData, availableConverters) {
    body.innerHTML = "";
    let doc = body.ownerDocument;
    const XHTMLNS = "http://www.w3.org/1999/xhtml";

    let attachments = statusData.attachments || [];
    if (attachments.length === 0) {
      let emptyMsg = doc.createElementNS(XHTMLNS, "div");
      emptyMsg.style.cssText = "color: var(--zotero-text-muted, #777); font-style: italic;";
      emptyMsg.textContent = "No convertible document attachment found.";
      body.appendChild(emptyMsg);
      return;
    }

    let selectedIndex = 0;

    let renderCurrent = () => {
      body.innerHTML = "";
      let att = attachments[selectedIndex];

      if (attachments.length > 1) {
        let attSelectBox = doc.createElementNS(XHTMLNS, "div");
        attSelectBox.style.cssText = "margin-bottom: 8px;";

        let attLabel = doc.createElementNS(XHTMLNS, "label");
        attLabel.textContent = `Attachment (${selectedIndex + 1} of ${attachments.length}):`;
        attLabel.style.cssText = "display: block; font-weight: 600; font-size: 11px; margin-bottom: 4px;";
        attSelectBox.appendChild(attLabel);

        let attSelect = doc.createElementNS(XHTMLNS, "select");
        attSelect.style.cssText = "width: 100%; padding: 4px; font-size: 11px; border-radius: 4px; border: 1px solid var(--zotero-border-color, #ccc); background: var(--zotero-background-color, #fff); color: var(--zotero-text-color, inherit);";

        attachments.forEach((a, idx) => {
          let opt = doc.createElementNS(XHTMLNS, "option");
          opt.value = idx;
          opt.textContent = `${a.filename || a.item_key} (${a.content_type || 'document'})`;
          if (idx === selectedIndex) opt.selected = true;
          attSelect.appendChild(opt);
        });

        attSelect.addEventListener("change", (e) => {
          selectedIndex = parseInt(e.target.value, 10);
          renderCurrent();
        });

        attSelectBox.appendChild(attSelect);
        body.appendChild(attSelectBox);
      }

      let targetKey = att.item_key;
      let meta = att.metadata || {};
      let isCached = att.is_cached;
      let isIndexed = att.is_indexed;
      let failedConverters = att.failed_converters || statusData.failed_converters || {};

      // Status Badge
      let badgeColor = isIndexed ? "#16a34a" : (isCached ? "#ca8a04" : "#6b7280");
      let badgeText = isIndexed ? "Ingested & Indexed" : (isCached ? "Cached (Pending Index)" : "Not Converted");

      let statusRow = doc.createElementNS(XHTMLNS, "div");
      statusRow.style.cssText = "margin-bottom: 8px; display: flex; align-items: center; justify-content: space-between;";
      
      let statusLabel = doc.createElementNS(XHTMLNS, "span");
      statusLabel.style.cssText = "font-weight: 600;";
      statusLabel.textContent = "Status:";
      statusRow.appendChild(statusLabel);

      let badgeSpan = doc.createElementNS(XHTMLNS, "span");
      badgeSpan.style.cssText = `background-color: ${badgeColor}; color: #ffffff; padding: 2px 6px; border-radius: 4px; font-size: 11px; font-weight: 500;`;
      badgeSpan.textContent = badgeText;
      statusRow.appendChild(badgeSpan);

      body.appendChild(statusRow);

      // Failure Alert Box if previous conversion failed
      if (failedConverters && Object.keys(failedConverters).length > 0) {
        let failedBox = doc.createElementNS(XHTMLNS, "div");
        failedBox.style.cssText = "background: rgba(239, 68, 68, 0.1); border: 1px solid rgba(239, 68, 68, 0.3); border-radius: 4px; padding: 6px 8px; font-size: 11px; color: #ef4444; margin-bottom: 8px; line-height: 1.4;";
        let failedLines = [];
        for (let [fConv, fInfo] of Object.entries(failedConverters)) {
          let rawMsg = (typeof fInfo === "object" && fInfo.error_message) ? fInfo.error_message : String(fInfo);
          if (rawMsg.length > 90) rawMsg = rawMsg.substring(0, 90) + "...";
          let activeEngine = meta.converter_id || "MarkItDown";
          failedLines.push(`⚠️ ${fConv} failed on this document: ${rawMsg}. Working bundle remains ${activeEngine}.`);
        }
        failedBox.textContent = failedLines.join("\n");
        body.appendChild(failedBox);
      }

      if (isCached && meta) {
        let metaTable = doc.createElementNS(XHTMLNS, "table");
        metaTable.style.cssText = "width: 100%; border-collapse: collapse; margin-bottom: 10px; font-size: 11px;";
        
        let convertedDate = meta.converted_at ? new Date(meta.converted_at).toLocaleString() : 'N/A';
        let indexedDate = meta.indexed_at ? new Date(meta.indexed_at).toLocaleString() : 'N/A';
        let hashTrunc = meta.source_hash ? meta.source_hash.substring(0, 12) + '...' : 'N/A';
        let charCount = meta.char_count ? meta.char_count.toLocaleString() : '0';

        // The recorded Datalab processing mode is merged into the Engine row
        // (absent for non-Datalab engines, which keep the plain label).
        let engineText = `${meta.converter_id || 'unknown'} (v${meta.converter_version || '1.0'})`;
        if (meta.converter_mode) engineText += ` · ${meta.converter_mode}`;

        let rowsData = [
          ["Engine:", engineText],
          ["Converted:", convertedDate],
          ["Indexed:", indexedDate],
          ["Char Count:", charCount],
          ["Source Hash:", hashTrunc]
        ];

        if (meta.parse_quality_score != null) {
          let scoreNum = parseFloat(meta.parse_quality_score);
          let scoreFormatted = isNaN(scoreNum) ? String(meta.parse_quality_score) : `${scoreNum.toFixed(2)} / 5.0`;
          rowsData.push(["Parse Quality:", scoreFormatted]);
        }
        if (meta.checkpoint_id) {
          let cpTrunc = meta.checkpoint_id.length > 12 ? meta.checkpoint_id.substring(0, 12) + "..." : meta.checkpoint_id;
          rowsData.push(["Checkpoint ID:", cpTrunc]);
        }

        rowsData.forEach(([label, val]) => {
          let tr = doc.createElementNS(XHTMLNS, "tr");
          
          let tdLabel = doc.createElementNS(XHTMLNS, "td");
          tdLabel.style.cssText = "color: var(--zotero-text-muted, #666); padding: 2px 0; width: 35%;";
          tdLabel.textContent = label;
          tr.appendChild(tdLabel);

          let tdVal;
          if (label === "Source Hash:") {
            tdVal = this._createHashCell(doc, XHTMLNS, meta.source_hash);
          } else {
            tdVal = doc.createElementNS(XHTMLNS, "td");
            if (label === "Engine:") tdVal.style.cssText = "font-weight: 500;";
            if (label === "Parse Quality:") {
              let scoreNum = parseFloat(meta.parse_quality_score);
              let scoreColor = (!isNaN(scoreNum) && scoreNum >= 4.0) ? "#16a34a" : ((!isNaN(scoreNum) && scoreNum >= 3.0) ? "#ca8a04" : "#ef4444");
              tdVal.style.cssText = `font-weight: 600; color: ${scoreColor};`;
            }
            if (label === "Checkpoint ID:" && meta.checkpoint_id) {
              tdVal.setAttribute("title", meta.checkpoint_id);
              tdVal.style.cssText = "font-family: monospace; font-size: 10px;";
            }
            tdVal.textContent = val;
          }
          tr.appendChild(tdVal);

          metaTable.appendChild(tr);
        });

        body.appendChild(metaTable);

        // "View Markdown" button right under Status metadata
        body.appendChild(this._createViewMarkdownButton(doc, XHTMLNS, targetKey, meta, null));
      }

      // Action Controls
      let controlsBox = doc.createElementNS(XHTMLNS, "div");
      controlsBox.style.cssText = "margin-top: 10px; border-top: 1px solid var(--zotero-border-color, #e5e7eb); padding-top: 10px;";

      let isPdf = (att.content_type === "application/pdf") || (att.filename && att.filename.toLowerCase().endsWith(".pdf"));
      // Mirrors the backend's is_image_attachment(): an explicit non-generic MIME
      // type wins; the extension is only a fallback when no usable MIME was recorded.
      let imageCt = String(att.content_type || "").trim().toLowerCase();
      let imageExtMatch = /\.(png|jpe?g|gif|webp|bmp|tiff?|svg)$/i.test(att.filename || "");
      const IMAGE_MIME_TYPES = [
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/tiff",
        "image/svg+xml",
      ];
      let isImage = imageCt && imageCt !== "application/octet-stream"
        ? IMAGE_MIME_TYPES.includes(imageCt)
        : imageExtMatch;
      let filteredConverters = availableConverters.filter(conv => {
        if (conv.id === "direct_read") return false;
        // Images are owned exclusively by the VLM image converter.
        if (isImage) return conv.id === "vlm_image";
        if (conv.id === "vlm_image") return false;
        if (!isPdf && conv.id === "datalab") return false;
        return true;
      });

      if (filteredConverters.length > 0) {
        let selectLabel = doc.createElementNS(XHTMLNS, "label");
        selectLabel.textContent = "Re-convert with engine:";
        selectLabel.style.cssText = "display: block; font-size: 11px; font-weight: 500; margin-bottom: 4px; color: var(--zotero-text-color, inherit);";
        controlsBox.appendChild(selectLabel);

        let select = doc.createElementNS(XHTMLNS, "select");
        select.className = "zocrates-converter-select";
        select.style.cssText = "width: 100%; padding: 4px 6px; font-size: 11px; margin-bottom: 8px; border-radius: 4px; border: 1px solid var(--zotero-border-color, #ccc); background: var(--zotero-input-background, var(--zotero-background-color, transparent)); color: var(--zotero-input-color, var(--zotero-text-color, inherit));";

        let currentConverterId = meta ? meta.converter_id : null;
        let firstSelectableSet = false;
        // A lone engine option (every image attachment) stays re-convertible with
        // itself so the pane can force-refresh it (e.g. after changing the VLM).
        let allowSelfReconvert = filteredConverters.length === 1;

        const displayNameMap = {
          "markitdown": "MarkItDown (Local)",
          "docling_local": "Docling (Local)",
          "docling": "Docling (Local)",
          "datalab": "Datalab (Cloud)",
          "vlm_image": "VLM (Image)",
        };

        filteredConverters.forEach(conv => {
          let opt = doc.createElementNS(XHTMLNS, "option");
          opt.value = conv.id;
          let isCurrent = (currentConverterId === conv.id);
          let hasFailed = !!(failedConverters && (failedConverters[conv.id] || (conv.id === "docling_local" && failedConverters["docling"])));
          let failTag = hasFailed ? ' ⚠️ (Failed previously)' : '';
          let nameStr = displayNameMap[conv.id] || conv.id;
          let hasKey = conv.has_api_key !== false;

          if (!hasKey && conv.id === "datalab") {
            opt.textContent = `${nameStr} (v${conv.version}) [API Key Required]`;
            opt.disabled = true;
          } else {
            opt.textContent = `${nameStr} (v${conv.version})${conv.is_active ? ' [Active Global]' : ''}${isCurrent ? ' [Current]' : ''}${failTag}`;
            if (isCurrent && !allowSelfReconvert) {
              opt.disabled = true;
            } else if (!firstSelectableSet) {
              opt.selected = true;
              firstSelectableSet = true;
            }
          }
          select.appendChild(opt);
        });

        // If no selectable converter alternative exists, disable select & button
        if (!firstSelectableSet) {
          select.disabled = true;
        }

        controlsBox.appendChild(select);

        let btnRow = doc.createElementNS(XHTMLNS, "div");
        btnRow.style.cssText = "display: flex; gap: 6px;";

        let convertBtn = doc.createElementNS(XHTMLNS, "button");
        convertBtn.textContent = "Re-convert Attachment";
        convertBtn.style.cssText = "flex: 1; padding: 4px 8px; font-size: 11px; cursor: pointer; border-radius: 4px; background: var(--zotero-button-background, rgba(99, 102, 241, 0.12)); color: var(--zotero-text-color, inherit); border: 1px solid var(--zotero-border-color, rgba(99, 102, 241, 0.3)); font-weight: 500;";
        if (!firstSelectableSet) {
          convertBtn.disabled = true;
        }
        
        convertBtn.addEventListener("click", async () => {
          convertBtn.disabled = true;
          let selectedEngine = select.value || "converter";
          let engineName = displayNameMap[select.value] || select.value;
          let docTitle = att.filename || (item && typeof item.getField === "function" && item.getField("title")) || targetKey;
          let jobId = "recon_" + targetKey + "_" + Date.now();
          let zoteroGlobal = (typeof Zotero !== "undefined") ? Zotero : (window.parent && window.parent.Zotero ? window.parent.Zotero : null);

          convertBtn.textContent = (selectedEngine === "docling_local" || selectedEngine === "docling")
            ? "Converting with Docling..."
            : `Converting with ${selectedEngine}...`;

          if (zoteroGlobal && zoteroGlobal.Zocrates && zoteroGlobal.Zocrates.Notifier) {
            zoteroGlobal.Zocrates.Notifier.add(`⚡ Re-converting: ${docTitle} with ${engineName}...`, "info");
          }

          if (zoteroGlobal && zoteroGlobal.Zocrates && zoteroGlobal.Zocrates.BatchProgress) {
            zoteroGlobal.Zocrates.BatchProgress.update({
              id: jobId,
              isSingleItem: true,
              status: "converting",
              converterLabel: engineName,
              converterId: select.value,
              currentTitle: docTitle,
              currentIndex: 1,
              total: 1,
              processed: 0,
              skipped: 0,
              failed: 0,
              abort: null,
            });
          }

          try {
            let serverUrl = this.getServerUrl();
            let fetchFn = (body.ownerGlobal && body.ownerGlobal.fetch) || (body.ownerDocument && body.ownerDocument.defaultView && body.ownerDocument.defaultView.fetch) || fetch;
            let res = await fetchFn(`${serverUrl}/convert/${targetKey}`, {
              method: "POST",
              headers: this.getAuthHeaders({ "Content-Type": "application/json" }),
              body: JSON.stringify({ converter_id: select.value, force: true })
            });
            if (!res.ok) {
              let errData = await res.json().catch(() => ({}));
              let detail = errData.detail;
              let errMsg = typeof detail === "object" ? (detail.message || JSON.stringify(detail)) : (detail || `HTTP ${res.status}`);
              throw new Error(errMsg);
            }

            let resData = await res.json().catch(() => ({}));
            let reportedConverterId =
              (typeof resData.converter_id === "string" && resData.converter_id)
                ? resData.converter_id
                : select.value;
            let reportedEngineName = displayNameMap[reportedConverterId] || reportedConverterId;
            let successMsg = `✅ Converted: ${docTitle} with ${reportedEngineName}`;

            try {
              if (zoteroGlobal && zoteroGlobal.Zocrates && zoteroGlobal.Zocrates.Notifier) {
                zoteroGlobal.Zocrates.Notifier.add(successMsg, "info");
              }
            } catch (err) {
              Zotero.debug("Zocrates: Error dispatching conversion success notification: " + err);
            }

            if (zoteroGlobal && zoteroGlobal.Zocrates && zoteroGlobal.Zocrates.BatchProgress) {
              zoteroGlobal.Zocrates.BatchProgress.update({
                id: jobId,
                isSingleItem: true,
                status: "completed",
                converterLabel: reportedEngineName,
                converterId: reportedConverterId,
                currentTitle: docTitle,
                currentIndex: 1,
                total: 1,
                processed: 1,
                skipped: 0,
                failed: 0,
                abort: null,
              });
              setTimeout(() => {
                let cur = zoteroGlobal.Zocrates.BatchProgress.get();
                if (cur && cur.id === jobId) {
                  zoteroGlobal.Zocrates.BatchProgress.clear();
                }
              }, 4000);
            }

            try {
              if (typeof Services !== "undefined" && Services.obs) {
                Services.obs.notifyObservers(null, "zocrates-document-converted", targetKey);
              }
            } catch (obsErr) {
              Zotero.debug("Zocrates: Error notifying zocrates-document-converted observer: " + obsErr);
            }
          } catch (e) {
            let notifText = `Re-conversion failed for ${att.filename || targetKey} (${select.value}): ${e.message}`;
            try {
              if (zoteroGlobal && zoteroGlobal.Zocrates && zoteroGlobal.Zocrates.Notifier) {
                zoteroGlobal.Zocrates.Notifier.add(notifText, "error");
              }
            } catch (err) {
              Zotero.debug("Zocrates: Error dispatching conversion failure notification: " + err);
            }

            if (zoteroGlobal && zoteroGlobal.Zocrates && zoteroGlobal.Zocrates.BatchProgress) {
              zoteroGlobal.Zocrates.BatchProgress.update({
                id: jobId,
                isSingleItem: true,
                status: "error",
                converterLabel: engineName,
                converterId: select.value,
                currentTitle: docTitle,
                error: e.message || String(e),
                currentIndex: 1,
                total: 1,
                processed: 0,
                skipped: 0,
                failed: 1,
                abort: null,
              });
              setTimeout(() => {
                let cur = zoteroGlobal.Zocrates.BatchProgress.get();
                if (cur && cur.id === jobId) {
                  zoteroGlobal.Zocrates.BatchProgress.clear();
                }
              }, 4000);
            }

            convertBtn.disabled = false;
            convertBtn.textContent = "Re-convert Attachment";
          }
        });

        btnRow.appendChild(convertBtn);
        controlsBox.appendChild(btnRow);
        body.appendChild(controlsBox);
      }
    };

    renderCurrent();
  },

  onUnmount(context) {
    if (context && context.body) {
      this._activePanes.delete(context.body);
      context.body.innerHTML = "";
      this._noteActionFeedback = null;
    }
  },

  _isRefreshEntryCurrent(body, paneInfo) {
    return !!body && body.isConnected && this._activePanes.get(body) === paneInfo;
  },

  refresh() {
    if (this._refreshTimer) {
      clearTimeout(this._refreshTimer);
    }
    this._refreshTimer = setTimeout(async () => {
      this._refreshTimer = null;
      let entries = Array.from(this._activePanes.entries());
      for (let [body, paneInfo] of entries) {
        try {
          if (!body || !body.isConnected) {
            if (body && this._activePanes.get(body) === paneInfo) {
              this._activePanes.delete(body);
            }
            continue;
          }
          if (this._activePanes.get(body) !== paneInfo) continue;
          let currentItem = paneInfo.item;
          if (
            currentItem &&
            currentItem.id &&
            typeof Zotero !== "undefined" &&
            Zotero.Items &&
            typeof Zotero.Items.getAsync === "function"
          ) {
            try {
              let latest = await Zotero.Items.getAsync(currentItem.id);
              if (latest) currentItem = latest;
            } catch (e) {}
            if (!this._isRefreshEntryCurrent(body, paneInfo)) continue;
          }
          if (!this._isRefreshEntryCurrent(body, paneInfo)) continue;
          await this.onRender({ body, item: currentItem });
        } catch (err) {
          Zotero.debug("Zocrates: Error refreshing ItemPane context: " + err);
        }
      }
    }, 200);
  }
};

if (typeof module !== "undefined" && module.exports) {
  module.exports = ZocratesItemPane;
}

