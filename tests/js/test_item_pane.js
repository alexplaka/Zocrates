/**
 * test_item_pane.js — Tests for itemPane.js module.
 */

const assert = require("assert");
const { test, testAsync, getTestStats, printTestSummary, createMockElement, setupMockEnvironment } = require("./test_helpers.js");

async function runTests() {
  console.log("\n--- Suite: ZocratesItemPane ---");
  const env = setupMockEnvironment();
  const ZocratesItemPane = require("../../zotero-plugin/addon/lib/itemPane.js");

  // 1. getTargetAttachmentKey
  await testAsync("getTargetAttachmentKey: returns attachment key for attachment items", async () => {
    const attItem = {
      key: "ATT_KEY_123",
      isAttachment: () => true,
      isRegularItem: () => false,
    };
    const key = await ZocratesItemPane.getTargetAttachmentKey(attItem);
    assert.strictEqual(key, "ATT_KEY_123");
  });

  await testAsync("getTargetAttachmentKey: returns regular item key for top-level paper items", async () => {
    const regularItem = {
      key: "ITEM_KEY_456",
      isAttachment: () => false,
      isRegularItem: () => true,
    };
    const key = await ZocratesItemPane.getTargetAttachmentKey(regularItem);
    assert.strictEqual(key, "ITEM_KEY_456");
  });

  await testAsync("getTargetAttachmentKey: returns null for null or unsupported items", async () => {
    assert.strictEqual(await ZocratesItemPane.getTargetAttachmentKey(null), null);

    const unsupportedItem = {
      key: "OTHER_789",
      isAttachment: () => false,
      isRegularItem: () => false,
    };
    assert.strictEqual(await ZocratesItemPane.getTargetAttachmentKey(unsupportedItem), null);
  });

  // 2. Server status error rendering
  await testAsync("onRender: renders 'No convertible document attachment found' when item key is null", async () => {
    const body = createMockElement("div");
    body.ownerDocument = env.document;

    await ZocratesItemPane.onRender({ body, item: null });

    assert.ok(body.textContent.includes("No convertible document attachment found"));
  });

  await testAsync("onRender: renders 'Zocrates Server Disconnected' banner on network fetch error", async () => {
    const body = createMockElement("div");
    body.ownerDocument = env.document;

    const mockItem = {
      key: "ITEM_TEST_ERR",
      isAttachment: () => false,
      isRegularItem: () => true,
    };

    const originalFetch = global.fetch;
    global.fetch = async () => {
      throw new Error("Connection refused: 127.0.0.1:8765");
    };

    try {
      await ZocratesItemPane.onRender({ body, item: mockItem });

      assert.ok(
        body.textContent.includes("Zocrates Server Disconnected"),
        "Body should display 'Zocrates Server Disconnected'"
      );
      assert.ok(
        body.textContent.includes("Connection refused"),
        "Body should include error detail text"
      );
    } finally {
      global.fetch = originalFetch;
    }
  });

  await testAsync("onRender: renders error banner when backend status endpoint returns HTTP 500", async () => {
    const body = createMockElement("div");
    body.ownerDocument = env.document;

    const mockItem = {
      key: "ITEM_TEST_500",
      isAttachment: () => true,
      isRegularItem: () => false,
    };

    const originalFetch = global.fetch;
    global.fetch = async (url) => {
      return {
        ok: false,
        status: 500,
        text: async () => "Internal Server Error in database query",
        statusText: "Internal Server Error",
      };
    };

    try {
      await ZocratesItemPane.onRender({ body, item: mockItem });

      assert.ok(
        body.textContent.includes("Zocrates Server Disconnected"),
        "Body should display disconnected error banner"
      );
      assert.ok(
        body.textContent.includes("HTTP 500"),
        "Body should include HTTP 500 status message"
      );
    } finally {
      global.fetch = originalFetch;
    }
  });

  // 3. Engine row (Datalab processing mode merge)
  const renderEngineRow = async (meta) => {
    const body = createMockElement("div");
    body.ownerDocument = env.document;

    const mockItem = {
      key: "ITEM_ENGINE_ROW",
      isAttachment: () => true,
      isRegularItem: () => false,
    };

    const statusPayload = {
      attachments: [
        {
          item_key: "ATT_ENGINE_ROW",
          filename: "paper.pdf",
          content_type: "application/pdf",
          is_cached: true,
          is_indexed: true,
          metadata: meta,
        },
      ],
    };
    const convertersPayload = {
      converters: [
        { id: meta.converter_id, name: meta.converter_id, version: meta.converter_version },
      ],
    };

    const originalFetch = global.fetch;
    global.fetch = async (url) => {
      if (String(url).includes("/items/")) {
        return { ok: true, json: async () => statusPayload };
      }
      return { ok: true, json: async () => convertersPayload };
    };

    try {
      await ZocratesItemPane.onRender({ body, item: mockItem });
      return body.textContent;
    } finally {
      global.fetch = originalFetch;
    }
  };

  await testAsync("onRender: appends the Datalab processing mode to the Engine row", async () => {
    const text = await renderEngineRow({
      converter_id: "datalab",
      converter_version: "1.0",
      converter_mode: "fast",
      char_count: 1234,
    });

    assert.ok(
      text.includes("datalab (v1.0) · fast"),
      `Engine row should merge the recorded mode, got: ${text}`
    );
  });

  await testAsync("onRender: renders the Engine row unchanged when no mode is recorded", async () => {
    const text = await renderEngineRow({
      converter_id: "markitdown",
      converter_version: "1.0",
      char_count: 1234,
    });

    assert.ok(
      text.includes("markitdown (v1.0)"),
      `Engine row should keep the plain label, got: ${text}`
    );
    assert.ok(!text.includes("markitdown (v1.0) ·"), "No mode separator should be appended");
  });

  await testAsync("onRender: image attachment offers only the VLM image converter", async () => {
    const body = createMockElement("div");
    body.ownerDocument = env.document;
    const mockItem = {
      key: "ATT_IMG_PANE",
      isAttachment: () => true,
      isRegularItem: () => false,
    };
    const statusPayload = {
      attachments: [
        {
          item_key: "ATT_IMG_PANE",
          filename: "diagram.png",
          content_type: "image/png",
          is_cached: false,
          is_indexed: false,
          metadata: null,
        },
      ],
    };
    const convertersPayload = {
      converters: [
        { id: "markitdown", name: "markitdown", version: "1.0.0" },
        { id: "docling_local", name: "docling_local", version: "1.0.0" },
        { id: "vlm_image", name: "vlm_image", version: "1.0.0" },
      ],
    };

    const originalFetch = global.fetch;
    global.fetch = async (url) => {
      if (String(url).includes("/items/")) {
        return { ok: true, json: async () => statusPayload };
      }
      return { ok: true, json: async () => convertersPayload };
    };

    try {
      await ZocratesItemPane.onRender({ body, item: mockItem });
    } finally {
      global.fetch = originalFetch;
    }

    const select = body.querySelector(".zocrates-converter-select");
    assert.ok(select, "Converter select should render for an image attachment");
    assert.deepStrictEqual(
      select.children.map((opt) => opt.value),
      ["vlm_image"],
      "Image attachments must offer only the VLM image engine"
    );
  });

  await testAsync("onRender: explicit non-image MIME wins over an image-looking filename", async () => {
    const body = createMockElement("div");
    body.ownerDocument = env.document;
    const mockItem = {
      key: "ATT_ZIP_NAMED_PNG",
      isAttachment: () => true,
      isRegularItem: () => false,
    };
    const statusPayload = {
      attachments: [
        {
          item_key: "ATT_ZIP_NAMED_PNG",
          filename: "archive.png",
          content_type: "application/zip",
          is_cached: false,
          is_indexed: false,
          metadata: null,
        },
      ],
    };
    const convertersPayload = {
      converters: [
        { id: "markitdown", name: "markitdown", version: "1.0.0" },
        { id: "docling_local", name: "docling_local", version: "1.0.0" },
        { id: "vlm_image", name: "vlm_image", version: "1.0.0" },
      ],
    };

    const originalFetch = global.fetch;
    global.fetch = async (url) => {
      if (String(url).includes("/items/")) {
        return { ok: true, json: async () => statusPayload };
      }
      return { ok: true, json: async () => convertersPayload };
    };

    try {
      await ZocratesItemPane.onRender({ body, item: mockItem });
    } finally {
      global.fetch = originalFetch;
    }

    const select = body.querySelector(".zocrates-converter-select");
    assert.ok(select, "Converter select should render for the attachment");
    const optionIds = select.children.map((opt) => opt.value);
    assert.strictEqual(
      optionIds.includes("vlm_image"),
      false,
      "A non-image MIME type must not be offered the VLM image engine"
    );
    assert.ok(optionIds.includes("markitdown"), "Document engines should remain listed");
  });

  await testAsync("onRender: already-converted image stays re-convertible with the VLM engine", async () => {
    const body = createMockElement("div");
    body.ownerDocument = env.document;
    const mockItem = {
      key: "ATT_IMG_CONVERTED",
      isAttachment: () => true,
      isRegularItem: () => false,
    };
    const statusPayload = {
      attachments: [
        {
          item_key: "ATT_IMG_CONVERTED",
          filename: "diagram.png",
          content_type: "image/png",
          is_cached: true,
          is_indexed: true,
          metadata: {
            converter_id: "vlm_image",
            converter_version: "1.0.0",
            content_type: "image/png",
            converted_at: "2026-03-30T14:20:00Z",
            source_hash: "abcdef1234567890abcdef",
            char_count: 640,
            markdown_path: "/meta/ATT_IMG_CONVERTED/document.md",
          },
        },
      ],
    };
    const convertersPayload = {
      converters: [
        { id: "markitdown", name: "markitdown", version: "1.0.0" },
        { id: "vlm_image", name: "vlm_image", version: "1.0.0" },
      ],
    };

    const originalFetch = global.fetch;
    global.fetch = async (url) => {
      if (String(url).includes("/items/")) {
        return { ok: true, json: async () => statusPayload };
      }
      return { ok: true, json: async () => convertersPayload };
    };

    try {
      await ZocratesItemPane.onRender({ body, item: mockItem });
    } finally {
      global.fetch = originalFetch;
    }

    const select = body.querySelector(".zocrates-converter-select");
    assert.ok(select, "Converter select should render for a converted image");
    assert.strictEqual(
      select.disabled,
      false,
      "The lone VLM engine option must stay re-convertible for images"
    );
    assert.strictEqual(select.children.length, 1, "Only the VLM engine option should render");
    assert.strictEqual(select.children[0].value, "vlm_image", "VLM engine option should be present");
    assert.strictEqual(select.children[0].selected, true, "VLM engine option should be selected");
    assert.ok(!select.children[0].disabled, "VLM engine option must not be disabled for images");
  });

  // 4. Note target descriptors and note item-pane parity
  const makeNoteItem = (key = "NOTE_1") => ({
    key,
    isNote: () => true,
    isAttachment: () => false,
    isRegularItem: () => false,
  });

  const makeNotePayload = (overrides = {}) => ({
    status: "success",
    item_kind: "note",
    item_key: "NOTE_1",
    title: "Test Note",
    parent_title: "",
    parent_item_key: "",
    is_cached: true,
    is_indexed: true,
    metadata: {
      converter_id: "zotero_note_converter",
      converter_version: "1.0",
      content_type: "text/note",
      converted_at: "2026-03-30T14:20:00Z",
      source_hash: "abcdef1234567890abcdef",
      char_count: 1234,
      parse_quality_score: 4.5,
      checkpoint_id: "cp_1234567890abcdef",
      markdown_path: "/meta/NOTE_1/document.md",
    },
    markdown_path: "/cache/NOTE_1/document.md",
    failed_converters: {},
    attachments: [],
    is_trashed: false,
    note_state: "indexed",
    ...overrides,
  });

  const renderNotePane = async (payload, options = {}) => {
    const body = createMockElement("div");
    body.ownerDocument = env.document;
    const calls = [];
    const originalFetch = global.fetch;
    let restored = false;
    const restore = () => {
      if (!restored) {
        global.fetch = originalFetch;
        restored = true;
      }
    };
    global.fetch = async (url, init = {}) => {
      calls.push({ url: String(url), init });
      if (options.fetch) return options.fetch(url, init, calls);
      return { ok: true, json: async () => payload };
    };
    try {
      await ZocratesItemPane.onRender({ body, item: makeNoteItem(options.key || "NOTE_1") });
    } catch (err) {
      restore();
      throw err;
    }
    if (!options.keepFetch) restore();
    return { body, calls, restore };
  };

  await testAsync("getTargetDescriptor: resolves notes, attachments, and regular items", async () => {
    const noteDesc = await ZocratesItemPane.getTargetDescriptor(makeNoteItem("NOTE_DESC"));
    assert.deepStrictEqual(noteDesc, { kind: "note", key: "NOTE_DESC" });

    const attDesc = await ZocratesItemPane.getTargetDescriptor({
      key: "ATT_DESC",
      isNote: () => false,
      isAttachment: () => true,
      isRegularItem: () => false,
    });
    assert.deepStrictEqual(attDesc, { kind: "attachment", key: "ATT_DESC" });

    const regDesc = await ZocratesItemPane.getTargetDescriptor({
      key: "REG_DESC",
      isNote: () => false,
      isAttachment: () => false,
      isRegularItem: () => true,
    });
    assert.deepStrictEqual(regDesc, { kind: "regular", key: "REG_DESC" });

    assert.strictEqual(await ZocratesItemPane.getTargetDescriptor(null), null);
    assert.strictEqual(
      await ZocratesItemPane.getTargetAttachmentKey(makeNoteItem("NOTE_DESC")),
      null
    );
  });

  await testAsync("onRender: note pane renders status badge and note-only metadata", async () => {
    const { body, calls } = await renderNotePane(makeNotePayload({ parent_title: "Parent Paper" }));
    const text = body.textContent;

    assert.ok(text.includes("Ingested & Indexed"), `expected Ingested & Indexed badge, got: ${text}`);
    assert.ok(text.includes("Parent Paper"));
    assert.ok(text.includes("1,234"));
    assert.ok(text.includes("abcdef123456..."));
    assert.ok(!text.includes("Engine:"), "Engine row must be omitted for notes");
    assert.ok(!text.includes("Parse Quality"), "Parse Quality row must be omitted for notes");
    assert.ok(!text.includes("Checkpoint ID"), "Checkpoint row must be omitted for notes");
    assert.strictEqual(body.querySelector(".zocrates-converter-select"), null);
    assert.strictEqual(body.querySelector(".zocrates-note-refresh-btn").textContent, "Re-index Note");
    assert.ok(body.querySelector(".zocrates-view-markdown-btn"));
    const badge = body.querySelector(".zocrates-note-state-badge");
    assert.strictEqual(badge.getAttribute("data-note-state"), "indexed");
    assert.strictEqual(calls.length, 1, "note pane must only fetch /items/{key}/status");
    assert.ok(calls[0].url.endsWith("/items/NOTE_1/status"));
  });

  await testAsync("onRender: note pane maps every note_state to its badge label", async () => {
    const cases = [
      ["indexed", "Ingested & Indexed"],
      ["pending_index", "Bundle Ready (Pending Index)"],
      ["stale", "Needs Refresh"],
      ["not_materialized", "Not Materialized"],
      ["empty", "No Indexable Content"],
      ["unknown", "Status Unavailable"],
    ];
    for (const [state, label] of cases) {
      const { body } = await renderNotePane(makeNotePayload({ note_state: state }));
      assert.ok(body.textContent.includes(label), `${state} should render ${label}`);
      assert.strictEqual(
        body.querySelector(".zocrates-note-state-badge").getAttribute("data-note-state"),
        state
      );
    }
  });

  await testAsync("onRender: note View Markdown prefers top-level markdown_path", async () => {
    const launched = [];
    env.zotero.launchFile = (p) => launched.push(p);
    try {
      const { body } = await renderNotePane(makeNotePayload());
      body.querySelector(".zocrates-view-markdown-btn").dispatchEvent("click");
      assert.deepStrictEqual(launched, ["/cache/NOTE_1/document.md"]);
    } finally {
      delete env.zotero.launchFile;
    }
  });

  await testAsync("onRender: note View Markdown falls back to metadata markdown_path", async () => {
    const launched = [];
    env.zotero.launchFile = (p) => launched.push(p);
    try {
      const { body } = await renderNotePane(
        makeNotePayload({
          markdown_path: null,
          metadata: { markdown_path: "/meta/NOTE_1/document.md" },
        })
      );
      body.querySelector(".zocrates-view-markdown-btn").dispatchEvent("click");
      assert.deepStrictEqual(launched, ["/meta/NOTE_1/document.md"]);
    } finally {
      delete env.zotero.launchFile;
    }
  });

  await testAsync("onRender: cached note with null metadata still exposes View Markdown fallback", async () => {
    const launched = [];
    env.zotero.launchFile = (p) => launched.push(p);
    try {
      const { body } = await renderNotePane(
        makeNotePayload({ metadata: null, markdown_path: "/cache/NOTE_1/document.md" })
      );
      assert.ok(body.textContent.includes("Standalone"));
      const viewBtn = body.querySelector(".zocrates-view-markdown-btn");
      assert.ok(viewBtn, "View Markdown should exist whenever cached");
      viewBtn.dispatchEvent("click");
      assert.deepStrictEqual(launched, ["/cache/NOTE_1/document.md"]);
    } finally {
      delete env.zotero.launchFile;
    }
  });

  await testAsync("onRender: uncached note hides View Markdown", async () => {
    const { body } = await renderNotePane(
      makeNotePayload({ is_cached: false, markdown_path: null, note_state: "not_materialized" })
    );
    assert.strictEqual(body.querySelector(".zocrates-view-markdown-btn"), null);
  });

  await testAsync("onRender: unknown/unregistered response for known note renders note-specific unavailable state", async () => {
    const { body, calls } = await renderNotePane(
      makeNotePayload({ item_kind: "unknown", note_state: null })
    );
    assert.ok(body.textContent.includes("Note status unavailable"));
    assert.ok(!body.textContent.includes("No convertible document attachment found"));
    assert.strictEqual(body.querySelector(".zocrates-note-refresh-btn"), null);
    assert.strictEqual(body.querySelector(".zocrates-converter-select"), null);
    assert.strictEqual(calls.length, 1);
  });

  await testAsync("onRender: trashed and parent-trashed notes show unavailable message without actions", async () => {
    for (const payload of [
      makeNotePayload({ is_trashed: true, note_state: "trashed", is_cached: false, metadata: null }),
      makeNotePayload({
        is_trashed: true,
        note_state: "trashed",
        parent_item_key: "PARENT_TRASH",
        is_cached: false,
        metadata: null,
      }),
    ]) {
      const { body } = await renderNotePane(payload);
      assert.ok(body.textContent.includes("trash or unavailable"));
      assert.strictEqual(body.querySelector(".zocrates-note-refresh-btn"), null);
      assert.strictEqual(body.querySelector(".zocrates-view-markdown-btn"), null);
    }
  });

  const flushAsync = async () => {
    for (let i = 0; i < 5; i++) await new Promise((r) => setTimeout(r, 0));
  };

  const runNoteRefresh = async (ingestResponse) => {
    const notifications = [];
    let refreshCalls = 0;
    const originalRefresh = ZocratesItemPane.refresh;
    env.zotero.Zocrates.Notifier = {
      add: (message, kind) => notifications.push({ message, kind }),
    };
    ZocratesItemPane.refresh = () => {
      refreshCalls++;
    };
    try {
      const { body, calls, restore } = await renderNotePane(makeNotePayload(), {
        keepFetch: true,
        fetch: async (url) => {
          if (String(url).endsWith("/items/ingest")) return ingestResponse;
          return { ok: true, json: async () => makeNotePayload() };
        },
      });
      try {
        const btn = body.querySelector(".zocrates-note-refresh-btn");
        btn.dispatchEvent("click");
        const disabledDuring = btn.disabled;
        const textDuring = btn.textContent;
        await flushAsync();
        const feedback = body.querySelector(".zocrates-note-action-feedback");
        const result = {
          body,
          calls,
          notifications,
          refreshCalls,
          disabledDuring,
          textDuring,
          disabledAfter: btn.disabled,
          textAfter: btn.textContent,
          feedbackText: feedback ? feedback.textContent : "",
          pendingFeedback: ZocratesItemPane._noteActionFeedback,
        };
        return result;
      } finally {
        restore();
      }
    } finally {
      ZocratesItemPane._noteActionFeedback = null;
      ZocratesItemPane.refresh = originalRefresh;
      delete env.zotero.Zocrates.Notifier;
    }
  };

  await testAsync("onRender: Re-index Note posts /items/ingest and handles processed", async () => {
    const res = await runNoteRefresh({
      ok: true,
      json: async () => ({ status: "success", results: { NOTE_1: "processed" } }),
    });
    const ingestCall = res.calls.find((c) => c.url.endsWith("/items/ingest"));
    assert.ok(ingestCall, "Re-index Note must POST /items/ingest");
    assert.strictEqual(ingestCall.init.method, "POST");
    assert.deepStrictEqual(JSON.parse(ingestCall.init.body), { item_keys: ["NOTE_1"] });
    assert.deepStrictEqual(res.notifications, [
      { message: "✅ Note re-indexed: Test Note", kind: "info" },
    ]);
    assert.strictEqual(res.refreshCalls, 1);
    assert.strictEqual(res.disabledDuring, true);
    assert.strictEqual(res.textDuring, "Re-indexing Note...");
    assert.strictEqual(res.feedbackText, "Note re-indexed.");
    assert.deepStrictEqual(res.pendingFeedback, {
      itemKey: "NOTE_1",
      message: "Note re-indexed.",
      kind: "success",
    });
  });

  await testAsync("onRender: processed Re-index feedback is shown after refresh re-render", async () => {
    let resolveIngest;
    const pending = new Promise((resolve) => {
      resolveIngest = resolve;
    });
    const originalRefresh = ZocratesItemPane.refresh;
    let refreshCalls = 0;
    ZocratesItemPane.refresh = () => {
      refreshCalls++;
    };
    env.zotero.Zocrates.Notifier = { add: () => {} };
    try {
      const { body, restore } = await renderNotePane(makeNotePayload(), {
        keepFetch: true,
        fetch: (url) =>
          String(url).endsWith("/items/ingest")
            ? pending
            : Promise.resolve({ ok: true, json: async () => makeNotePayload() }),
      });
      try {
        body.querySelector(".zocrates-note-refresh-btn").dispatchEvent("click");
        resolveIngest({
          ok: true,
          json: async () => ({ status: "success", results: { NOTE_1: "processed" } }),
        });
        await flushAsync();
        assert.strictEqual(refreshCalls, 1);

        // Simulate the refresh re-render on the same body/item.
        await ZocratesItemPane.onRender({ body, item: makeNoteItem("NOTE_1") });
        const feedback = body.querySelector(".zocrates-note-action-feedback");
        assert.strictEqual(feedback.textContent, "Note re-indexed.");
        assert.strictEqual(feedback.style.display, "block");
        assert.strictEqual(ZocratesItemPane._noteActionFeedback, null, "pending feedback consumed once");
      } finally {
        restore();
      }
    } finally {
      ZocratesItemPane._noteActionFeedback = null;
      ZocratesItemPane.refresh = originalRefresh;
      delete env.zotero.Zocrates.Notifier;
    }
  });

  await testAsync("onRender: Re-index Note handles skipped with inline up-to-date feedback", async () => {
    const res = await runNoteRefresh({
      ok: true,
      json: async () => ({ status: "success", results: { NOTE_1: "skipped" } }),
    });
    assert.deepStrictEqual(res.notifications, [
      { message: "Note is already up to date — no changes needed", kind: "info" },
    ]);
    assert.strictEqual(res.feedbackText, "Already up to date — no changes needed.");
    assert.strictEqual(res.disabledAfter, false);
    assert.strictEqual(res.textAfter, "Re-index Note");
    assert.strictEqual(res.refreshCalls, 0, "skipped re-index must not re-render/flicker");
  });

  await testAsync("onRender: Re-index Note reports per-key error strings", async () => {
    const res = await runNoteRefresh({
      ok: true,
      json: async () => ({ status: "success", results: { NOTE_1: "error: disk full" } }),
    });
    assert.strictEqual(res.notifications.length, 1);
    assert.strictEqual(res.notifications[0].kind, "error");
    assert.ok(res.notifications[0].message.includes("disk full"));
    assert.strictEqual(res.feedbackText, "Re-index failed: disk full");
    assert.strictEqual(res.disabledAfter, false);
    assert.strictEqual(res.refreshCalls, 0);
  });

  await testAsync("onRender: Re-index Note reports non-OK HTTP status", async () => {
    const res = await runNoteRefresh({
      ok: false,
      status: 500,
      statusText: "Server Error",
      text: async () => "backend exploded",
    });
    assert.strictEqual(res.notifications.length, 1);
    assert.strictEqual(res.notifications[0].kind, "error");
    assert.ok(res.notifications[0].message.includes("HTTP 500"));
    assert.ok(res.notifications[0].message.includes("backend exploded"));
    assert.ok(res.feedbackText.includes("HTTP 500"));
    assert.ok(res.feedbackText.includes("backend exploded"));
    assert.strictEqual(res.disabledAfter, false);
    assert.strictEqual(res.refreshCalls, 0);
  });

  await testAsync("onRender: Re-index Note disables the button while running", async () => {
    let resolveIngest;
    const pending = new Promise((resolve) => {
      resolveIngest = resolve;
    });
    const notifications = [];
    const originalRefresh = ZocratesItemPane.refresh;
    let refreshCalls = 0;
    env.zotero.Zocrates.Notifier = {
      add: (message, kind) => notifications.push({ message, kind }),
    };
    ZocratesItemPane.refresh = () => {
      refreshCalls++;
    };
    try {
      const { body, restore } = await renderNotePane(makeNotePayload(), {
        keepFetch: true,
        fetch: (url) =>
          String(url).endsWith("/items/ingest")
            ? pending
            : Promise.resolve({ ok: true, json: async () => makeNotePayload() }),
      });
      try {
        const btn = body.querySelector(".zocrates-note-refresh-btn");
        btn.dispatchEvent("click");
        assert.strictEqual(btn.disabled, true);
        assert.strictEqual(btn.textContent, "Re-indexing Note...");
        resolveIngest({
          ok: true,
          json: async () => ({ status: "success", results: { NOTE_1: "processed" } }),
        });
        await flushAsync();
        assert.strictEqual(refreshCalls, 1);
      } finally {
        restore();
      }
    } finally {
      ZocratesItemPane._noteActionFeedback = null;
      ZocratesItemPane.refresh = originalRefresh;
      delete env.zotero.Zocrates.Notifier;
    }
  });

  await testAsync("onRender: selection change during Refresh cannot overwrite the newer pane", async () => {
    let resolveIngest;
    const pending = new Promise((resolve) => {
      resolveIngest = resolve;
    });
    const originalFetch = global.fetch;
    const originalRefresh = ZocratesItemPane.refresh;
    ZocratesItemPane.refresh = () => {};
    global.fetch = async (url) => {
      if (String(url).endsWith("/items/ingest")) return pending;
      if (String(url).includes("NOTE_2")) {
        return {
          ok: true,
          json: async () =>
            makeNotePayload({
              item_key: "NOTE_2",
              metadata: { char_count: 2222 },
              markdown_path: "/cache/NOTE_2/document.md",
            }),
        };
      }
      return {
        ok: true,
        json: async () =>
          makeNotePayload({
            item_key: "NOTE_1",
            metadata: { char_count: 1111 },
            markdown_path: "/cache/NOTE_1/document.md",
          }),
      };
    };
    try {
      const body = createMockElement("div");
      body.ownerDocument = env.document;
      await ZocratesItemPane.onRender({ body, item: makeNoteItem("NOTE_1") });
      body.querySelector(".zocrates-note-refresh-btn").dispatchEvent("click");

      await ZocratesItemPane.onRender({ body, item: makeNoteItem("NOTE_2") });
      assert.ok(body.textContent.includes("2,222"));

      resolveIngest({
        ok: true,
        json: async () => ({ status: "success", results: { NOTE_1: "processed" } }),
      });
      await flushAsync();
      assert.ok(body.textContent.includes("2,222"), "newer selection must remain rendered");
      assert.ok(!body.textContent.includes("1,111"));
    } finally {
      ZocratesItemPane._noteActionFeedback = null;
      global.fetch = originalFetch;
      ZocratesItemPane.refresh = originalRefresh;
    }
  });

  await testAsync("onUnmount during Refresh cannot resurrect the unmounted pane", async () => {
    let resolveIngest;
    const pending = new Promise((resolve) => {
      resolveIngest = resolve;
    });
    const originalRefresh = ZocratesItemPane.refresh;
    ZocratesItemPane.refresh = () => {};
    try {
      const { body, restore } = await renderNotePane(makeNotePayload(), {
        keepFetch: true,
        fetch: (url) =>
          String(url).endsWith("/items/ingest")
            ? pending
            : Promise.resolve({ ok: true, json: async () => makeNotePayload() }),
      });
      try {
        body.querySelector(".zocrates-note-refresh-btn").dispatchEvent("click");
        ZocratesItemPane.onUnmount({ body });
        resolveIngest({
          ok: true,
          json: async () => ({ status: "success", results: { NOTE_1: "skipped" } }),
        });
        await flushAsync();
        assert.strictEqual(body.innerHTML, "");
      } finally {
        restore();
      }
    } finally {
      ZocratesItemPane.refresh = originalRefresh;
    }
  });

  const makeRefreshableNoteItem = (key, id) => ({
    key,
    id,
    isNote: () => true,
    isAttachment: () => false,
    isRegularItem: () => false,
  });

  const makeRefreshRaceFetch = () => async (url) => {
    if (String(url).includes("NOTE_RACE_2")) {
      return {
        ok: true,
        json: async () =>
          makeNotePayload({
            item_key: "NOTE_RACE_2",
            metadata: { char_count: 2222 },
            markdown_path: "/cache/NOTE_RACE_2/document.md",
          }),
      };
    }
    return {
      ok: true,
      json: async () =>
        makeNotePayload({
          item_key: "NOTE_RACE_1",
          metadata: { char_count: 1111 },
          markdown_path: "/cache/NOTE_RACE_1/document.md",
        }),
    };
  };

  await testAsync("refresh: stale Zotero.Items.getAsync selection change cannot overwrite newer pane", async () => {
    let resolveLookup;
    const lookupPending = new Promise((resolve) => {
      resolveLookup = resolve;
    });
    const originalGetAsync = env.zotero.Items.getAsync;
    const originalFetch = global.fetch;
    const note1 = makeRefreshableNoteItem("NOTE_RACE_1", 901);
    const note2 = makeRefreshableNoteItem("NOTE_RACE_2", 902);
    env.zotero.Items.getAsync = async (id) => (id === 901 ? lookupPending : note2);
    global.fetch = makeRefreshRaceFetch();
    const body = createMockElement("div");
    body.ownerDocument = env.document;
    try {
      ZocratesItemPane._activePanes.clear();
      await ZocratesItemPane.onRender({ body, item: note1 });
      assert.ok(body.textContent.includes("1,111"));

      ZocratesItemPane.refresh();
      await new Promise((r) => setTimeout(r, 250));

      await ZocratesItemPane.onRender({ body, item: note2 });
      assert.ok(body.textContent.includes("2,222"));

      resolveLookup(note1);
      await flushAsync();
      await new Promise((r) => setTimeout(r, 10));
      assert.ok(body.textContent.includes("2,222"), "newer selection must remain rendered");
      assert.ok(!body.textContent.includes("1,111"), "stale refresh must be skipped");
    } finally {
      global.fetch = originalFetch;
      env.zotero.Items.getAsync = originalGetAsync;
      if (ZocratesItemPane._refreshTimer) {
        clearTimeout(ZocratesItemPane._refreshTimer);
        ZocratesItemPane._refreshTimer = null;
      }
      ZocratesItemPane.onUnmount({ body });
      ZocratesItemPane._activePanes.clear();
    }
  });

  await testAsync("refresh: Zotero.Items.getAsync resolving after onUnmount cannot resurrect pane", async () => {
    let resolveLookup;
    const lookupPending = new Promise((resolve) => {
      resolveLookup = resolve;
    });
    const originalGetAsync = env.zotero.Items.getAsync;
    const originalFetch = global.fetch;
    const note1 = makeRefreshableNoteItem("NOTE_RACE_1", 911);
    env.zotero.Items.getAsync = async () => lookupPending;
    global.fetch = makeRefreshRaceFetch();
    const body = createMockElement("div");
    body.ownerDocument = env.document;
    try {
      ZocratesItemPane._activePanes.clear();
      await ZocratesItemPane.onRender({ body, item: note1 });
      ZocratesItemPane.refresh();
      await new Promise((r) => setTimeout(r, 250));

      ZocratesItemPane.onUnmount({ body });
      resolveLookup(note1);
      await flushAsync();
      await new Promise((r) => setTimeout(r, 10));

      assert.strictEqual(body.innerHTML, "", "unmounted pane must not be resurrected");
      assert.strictEqual(ZocratesItemPane._activePanes.has(body), false);
    } finally {
      global.fetch = originalFetch;
      env.zotero.Items.getAsync = originalGetAsync;
      if (ZocratesItemPane._refreshTimer) {
        clearTimeout(ZocratesItemPane._refreshTimer);
        ZocratesItemPane._refreshTimer = null;
      }
      ZocratesItemPane.onUnmount({ body });
      ZocratesItemPane._activePanes.clear();
    }
  });

  // 5. Note-mode item pane collapsible section injection (Zotero 10 note-editor)
  await testAsync("_hookNotePane: injects native section into note-editor and renders note selections", async () => {
    const noteEditor = createMockElement("note-editor");
    noteEditor.id = "zotero-note-editor";
    const box = createMockElement("box");
    const popupset = createMockElement("popupset");
    noteEditor.appendChild(box);
    noteEditor.appendChild(popupset);
    const proto = {
      get item() {
        return this._item;
      },
      set item(value) {
        this._item = value;
      },
    };
    Object.setPrototypeOf(noteEditor, proto);

    const fakeDoc = {
      getElementById: (id) => (id === "zotero-note-editor" ? noteEditor : null),
      createElement: (t) => {
        const el = env.document.createElement(t);
        el.ownerDocument = fakeDoc;
        return el;
      },
      createElementNS: (ns, t) => {
        const el = env.document.createElementNS(ns, t);
        el.ownerDocument = fakeDoc;
        return el;
      },
      createXULElement: (t) => {
        const el = env.document.createXULElement(t);
        el.ownerDocument = fakeDoc;
        return el;
      },
    };
    noteEditor.ownerDocument = fakeDoc;

    const hadGetMainWindow = Object.prototype.hasOwnProperty.call(env.zotero, "getMainWindow");
    const originalGetMainWindow = env.zotero.getMainWindow;
    const originalFetch = global.fetch;
    const requestedUrls = [];
    env.zotero.getMainWindow = () => ({ document: fakeDoc });
    global.fetch = async (url) => {
      requestedUrls.push(String(url));
      if (String(url).includes("NOTE_PANE_1")) {
        return {
          ok: true,
          json: async () =>
            makeNotePayload({
              item_key: "NOTE_PANE_1",
              metadata: { char_count: 1111 },
              markdown_path: "/cache/NOTE_PANE_1/document.md",
            }),
        };
      }
      return {
        ok: true,
        json: async () =>
          makeNotePayload({
            item_key: "NOTE_PANE_2",
            metadata: { char_count: 2222 },
            markdown_path: "/cache/NOTE_PANE_2/document.md",
          }),
      };
    };

    const prefKey = "panes.zocrates-note-status.open";
    const seedMarker = "panes.zocrates-note-status.collapsed-seeded";
    const hadPref = env.zotero.Prefs.get(prefKey) !== undefined;
    const previousPref = env.zotero.Prefs.get(prefKey);
    const hadSeedMarker = env.zotero.Prefs.get(seedMarker) !== undefined;
    const previousSeedMarker = env.zotero.Prefs.get(seedMarker);
    try {
      env.zotero.Prefs.clear(prefKey);
      env.zotero.Prefs.clear(seedMarker);
      // Simulate an existing profile where the pre-fix default saved open=true.
      env.zotero.Prefs.set(prefKey, true);
      ZocratesItemPane._notePaneUnregistered = false;
      ZocratesItemPane._hookNotePane();
      assert.strictEqual(ZocratesItemPane._notePaneNoteEditor, noteEditor);

      const section = noteEditor.children.find((c) => c.tagName === "COLLAPSIBLE-SECTION");
      assert.ok(section, "collapsible-section injected into note-editor");
      assert.strictEqual(section.getAttribute("data-pane"), "zocrates-note-status");
      assert.strictEqual(section.getAttribute("label"), "Zocrates: Document Status");
      assert.strictEqual(noteEditor.children[0], box, "note box remains first");
      assert.strictEqual(noteEditor.children[1], section, "section inserted after note box");
      assert.strictEqual(noteEditor.children[2], popupset, "popupset remains last");
      assert.strictEqual(env.zotero.Prefs.get(prefKey), false, "section defaults to collapsed, even from stale true");
      assert.strictEqual(env.zotero.Prefs.get(seedMarker), true, "collapsed default migration marker seeded");
      const body = section.querySelector("[data-type=body]");
      assert.ok(body, "section body present");

      noteEditor.item = makeNoteItem("NOTE_PANE_1");
      await flushAsync();
      await flushAsync();
      assert.ok(body.textContent.includes("Indexed"), `first note rendered: ${body.textContent}`);
      assert.ok(body.textContent.includes("1,111"));
      assert.ok(requestedUrls.some((u) => u.includes("NOTE_PANE_1/status")));

      noteEditor.item = makeNoteItem("NOTE_PANE_2");
      await flushAsync();
      await flushAsync();
      assert.ok(body.textContent.includes("2,222"), `second note rendered: ${body.textContent}`);
      assert.ok(!body.textContent.includes("1,111"));

      ZocratesItemPane._unhookNotePane();
      assert.strictEqual(noteEditor.querySelector("collapsible-section"), null, "section removed on unhook");
      assert.strictEqual(Object.getOwnPropertyDescriptor(noteEditor, "item"), undefined, "item property restored");

      // A user-expanded state after the one-time migration must be preserved.
      env.zotero.Prefs.set(prefKey, true);
      ZocratesItemPane._notePaneUnregistered = false;
      ZocratesItemPane._hookNotePane();
      await flushAsync();
      assert.strictEqual(env.zotero.Prefs.get(prefKey), true, "user toggle preserved after seeding");
      ZocratesItemPane._unhookNotePane();
    } finally {
      ZocratesItemPane._unhookNotePane();
      global.fetch = originalFetch;
      if (hadGetMainWindow) {
        env.zotero.getMainWindow = originalGetMainWindow;
      } else {
        delete env.zotero.getMainWindow;
      }
      if (hadPref) {
        env.zotero.Prefs.set(prefKey, previousPref);
      } else {
        env.zotero.Prefs.clear(prefKey);
      }
      if (hadSeedMarker) {
        env.zotero.Prefs.set(seedMarker, previousSeedMarker);
      } else {
        env.zotero.Prefs.clear(seedMarker);
      }
      ZocratesItemPane._activePanes.clear();
      ZocratesItemPane._notePaneUnregistered = false;
    }
  });

  await testAsync("_installNotePaneIcon: inserts 16px Zocrates icon before section title idempotently", async () => {
    const section = createMockElement("collapsible-section");
    const titleBox = createMockElement("div");
    titleBox.className = "title-box";
    const title = createMockElement("span");
    title.className = "title";
    title.textContent = "Zocrates: Document Status";
    titleBox.appendChild(title);
    section.appendChild(titleBox);
    section.ownerDocument = env.document;

    assert.strictEqual(ZocratesItemPane._installNotePaneIcon(section), true);
    const img = titleBox.children.find((c) => c.tagName === "IMG");
    assert.ok(img, "icon image inserted");
    assert.strictEqual(img.getAttribute("src"), "chrome://zocrates/content/icons/icon-16.png");
    assert.strictEqual(img.className, "zocrates-note-section-icon");
    assert.strictEqual(titleBox.children[0], img);
    assert.strictEqual(titleBox.children[1], title);

    assert.strictEqual(ZocratesItemPane._installNotePaneIcon(section), true);
    assert.strictEqual(titleBox.children.filter((c) => c.tagName === "IMG").length, 1);
  });
}

if (require.main === module) {
  runTests().then(() => {
    printTestSummary();
    if (getTestStats().failed > 0) process.exit(1);
  });
}

module.exports = runTests;
