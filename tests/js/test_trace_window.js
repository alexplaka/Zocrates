/**
 * test_trace_window.js — Tests for the execution-trace standalone window header
 * model badge in trace.js.
 *
 * trace.js is a browser IIFE with no exports (it registers window.updateTraceData),
 * so the suite drives it the way the app does: install a mock environment, point
 * document.getElementById("trace-root") at a plain stub root, require the script
 * exactly once per process (Node module caching guarantees the IIFE runs once and
 * its window listeners install exactly once), then call window.updateTraceData()
 * per test and assert on the rendered root.innerHTML.
 *
 * Covered: multi-distinct-model badge counts (distinct *values*, not role count),
 * single-model fallback to the model id, metadata.agent_models vs
 * metadata.usage.agent_models sources, internal workflow node / user / checkpoint /
 * system / empty-value exclusion, absent agent_models fallback to meta.model and to
 * "Dialogue Agent", tooltip presence gating, unknown-key label fallback, attribute
 * escaping of hostile model ids, and a source-level key-set drift guard keeping the
 * trace window's role labels in sync with the sidebar's.
 */

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const { test, getTestStats, printTestSummary, setupMockEnvironment } = require("./test_helpers.js");
const ADDON_DIR = path.join(__dirname, "../../zotero-plugin/addon");

// Local entity decoder (test_helpers.js does not export decodeHTMLEntities).
// `&amp;` is decoded last so encoded ampersands are never double-decoded; trace.js
// additionally encodes `'` as `&#039;`.
function decodeHTMLEntities(str) {
  return String(str)
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#0?39;/g, "'")
    .replace(/&amp;/g, "&");
}

async function runTests() {
  console.log("\n--- Suite: Execution Trace Window (header model badge) ---");
  const env = setupMockEnvironment();

  // Plain stub root that only needs to absorb innerHTML — trace.js renders a
  // template string and wires its card listeners through document.querySelectorAll,
  // which returns no live nodes in the mock DOM.
  const root = { innerHTML: "", querySelectorAll: () => [], addEventListener() {} };
  env.window.document.getElementById = (id) => (id === "trace-root" ? root : null);
  env.window.document.body = env.window.document.body || { setAttribute() {}, getAttribute() { return "slate"; } };

  // Executes the IIFE once (cached by Node's module registry on any later require),
  // which registers window.updateTraceData.
  require("../../zotero-plugin/addon/trace.js");

  /**
   * Extracts the model badge (the FIRST stat-badge inside header-stats) and decodes
   * its text and title attribute, so assertions target the badge element itself and
   * can never be satisfied by step content elsewhere in the document.
   */
  function readModelBadge() {
    const html = root.innerHTML;
    const statsMatch = html.match(/<div class="header-stats">([\s\S]*?)<\/div>/);
    assert.ok(statsMatch, "header-stats block must be rendered");
    const badgeMatch = statsMatch[1].match(/<span class="stat-badge"([^>]*)>([\s\S]*?)<\/span>/);
    assert.ok(badgeMatch, "model stat badge (first stat-badge) must be rendered");
    const attrs = badgeMatch[1];
    const titleMatch = attrs.match(/title="([^"]*)"/);
    return {
      attrs,
      text: decodeHTMLEntities(badgeMatch[2].trim()),
      title: titleMatch ? decodeHTMLEntities(titleMatch[1]) : null,
    };
  }

  function render(metadata) {
    env.window.updateTraceData({ steps: [], metadata });
  }

  // --- 1. Three distinct models across three roles -------------------------
  test("badge counts distinct models and the tooltip lists all labeled role lines", () => {
    render({
      model: "openrouter/x/glm",
      agent_models: {
        coordinator: "model-coordinator",
        library_search_agent: "model-search",
        online_synthesizer_agent: "model-synth",
      },
    });
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "3 models");
    assert.strictEqual(
      badge.title,
      "Models used this turn:\n" +
        "Dialogue Agent: model-coordinator\n" +
        "Library Search: model-search\n" +
        "Discovery Synthesis: model-synth"
    );
  });

  // --- 2. Distinct values, not role count, drive the number -----------------
  test("two distinct values across three roles yield '2 models', not the role count", () => {
    render({
      model: "model-search",
      agent_models: {
        coordinator: "model-coordinator",
        library_search_agent: "model-search",
        online_search_agent: "model-search",
      },
    });
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "2 models");
    assert.ok(badge.title.includes("Library Search: model-search"));
    assert.ok(badge.title.includes("Online Discovery: model-search"));
  });

  // --- 3. Three roles sharing one model → model id, not a count -------------
  test("three roles all sharing one model fall back to the model id instead of a count", () => {
    render({
      model: "model-shared",
      agent_models: {
        coordinator: "model-shared",
        library_search: "model-shared",
        library_synthesizer_agent: "model-shared",
      },
    });
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "model-shared");
    assert.ok(!/^\d+ models$/.test(badge.text), "must not render a count for a single distinct model");
    assert.ok(badge.title.includes("Dialogue Agent: model-shared"));
    assert.ok(badge.title.includes("Library Search: model-shared"));
    assert.ok(badge.title.includes("Library Synthesis: model-shared"));
  });

  // --- 4. Single role → model id --------------------------------------------
  test("a single role turn shows the model id on the badge", () => {
    render({
      model: "model-only",
      agent_models: { coordinator: "model-only" },
    });
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "model-only");
  });

  // --- 5. agent_models nested under metadata.usage --------------------------
  test("usage.agent_models still drives the distinct-model count", () => {
    render({
      usage: {
        agent_models: {
          coordinator: "model-coordinator",
          library_search_agent: "model-search",
          online_synthesizer_agent: "model-synth",
        },
      },
    });
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "3 models");
    assert.ok(badge.title.includes("Discovery Synthesis: model-synth"));
  });

  // --- 6. Internal workflow nodes and empty values are excluded -------------
  test("internal workflow nodes, user, checkpoints, system, and empty values are excluded from count and tooltip", () => {
    render({
      model: "model-coordinator",
      agent_models: {
        search_pipeline_node: "model-pipeline",
        user: "model-user",
        checkpoint_progress: "model-checkpoint-a",
        synthesis_checkpoint: "model-checkpoint-b",
        system: "model-system",
        library_search: "",
        coordinator: "model-coordinator",
      },
    });
    const badge = readModelBadge();
    // Only `coordinator` survives: distinct count is 1, so the model id shows.
    assert.strictEqual(badge.text, "model-coordinator");
    assert.ok(!badge.text.includes("models"), "excluded keys must not inflate the count");
    assert.strictEqual(badge.title, "Models used this turn:\nDialogue Agent: model-coordinator");
    assert.ok(!badge.title.includes("model-pipeline"));
    assert.ok(!badge.title.includes("model-user"));
    assert.ok(!badge.title.includes("model-checkpoint"));
    assert.ok(!badge.title.includes("model-system"));
  });

  // --- 7. No agent_models → meta.model, and no tooltip ----------------------
  test("without agent_models the badge shows meta.model and carries no title attribute", () => {
    render({ model: "openrouter/anthropic/claude" });
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "openrouter/anthropic/claude");
    assert.strictEqual(badge.title, null, "model badge must have no title attribute without agent_models");
    assert.ok(!badge.attrs.includes("title="), "no raw title attribute may leak onto the model badge");
  });

  // --- 8. Neither meta.model nor agent_models → default label ---------------
  test("empty metadata falls back to the 'Dialogue Agent' badge text", () => {
    render({});
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "Dialogue Agent");
    assert.strictEqual(badge.title, null);
  });

  // --- 9. Hostile model id is escaped inside the title attribute ------------
  test("a model id with quotes and angle brackets is escaped and cannot break out of the title attribute", () => {
    const hostile = 'bad"<script>';
    render({
      model: "model-safe",
      steps: undefined,
      agent_models: { custom_role: hostile },
    });
    const html = root.innerHTML;
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "model-safe");

    // The captured title value runs to the real closing quote: no raw '"' can
    // terminate the attribute early, and no executable markup survives decoding.
    assert.ok(badge.attrs.includes('title="'), "tooltip must be attached for a surviving entry");
    assert.ok(!/<script>/i.test(badge.attrs), "no raw <script> may appear inside the attribute");
    assert.ok(!badge.attrs.includes('bad"'), "raw double quote must be escaped, not embedded");
    assert.ok(badge.attrs.includes("&lt;script&gt;"), "angle brackets must be entity-encoded");
    assert.strictEqual(badge.title, `Models used this turn:\ncustom_role: ${hostile}`);
  });

  // --- 10. agent_models: {} → tooltip gated off ------------------------------
  test("an empty agent_models map attaches no tooltip while keeping the model id badge", () => {
    render({ model: "model-solo", agent_models: {} });
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "model-solo");
    assert.strictEqual(badge.title, null, "empty surviving-entry set must suppress the title attribute");
  });

  // --- 11. Unlabeled key falls back to the raw key ---------------------------
  test("unknown role keys fall back to the raw key in the tooltip", () => {
    render({
      model: "model-custom",
      agent_models: { custom_role: "model-custom" },
    });
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "model-custom");
    assert.strictEqual(badge.title, "Models used this turn:\ncustom_role: model-custom");
  });

  // --- 12. Role-label maps must not drift --------------------------------
  test("roleLabels keys stay in sync with the sidebar's AGENT_DISPLAY_NAMES", () => {
    // Both maps are hand-duplicated (trace.js and sidebar.js cannot load each
    // other), so a role added to one must not silently render as a raw slug in
    // the other. Parsed from source, like tests/unit/test_config_drift_guard.py
    // does for preferences.js::ROLE_DEFAULT_THINKING.
    const readObjectKeys = (file, name) => {
      const src = fs.readFileSync(path.join(ADDON_DIR, file), "utf8");
      const body = src.match(new RegExp(`const ${name} = \\{([\\s\\S]*?)\\n\\s*\\};`));
      assert.ok(body, `const ${name} = { ... }; not found in ${file}`);
      return [...body[1].matchAll(/(?:^|[\s,{])"?([A-Za-z0-9_]+)"?\s*:/g)].map((m) => m[1]).sort();
    };

    const traceKeys = readObjectKeys("trace.js", "roleLabels");
    const sidebarKeys = readObjectKeys("sidebar.js", "AGENT_DISPLAY_NAMES");
    assert.deepStrictEqual(
      traceKeys,
      sidebarKeys,
      "role label maps drifted: add the new role to both trace.js::roleLabels and sidebar.js::AGENT_DISPLAY_NAMES"
    );

    // Documented deviation, not drift: the trace window names the coordinator
    // "Dialogue Agent" (matching its own formatAuthorName); the sidebar says
    // "Zocrates". Key membership is what must match.
    assert.ok(traceKeys.includes("coordinator"), "coordinator key must be present");
  });

  root.innerHTML = "";
}

if (require.main === module) {
  runTests().then(() => {
    printTestSummary();
    if (getTestStats().failed > 0) process.exit(1);
  });
}

module.exports = runTests;
