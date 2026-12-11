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
 * "Dialogue Agent", in-window tooltip presence gating (one block row per surviving
 * entry, no native title attribute), unknown-key label fallback, escaping of hostile
 * model ids inside tooltip rows, re-render idempotence, and a source-level key-set
 * drift guard keeping the trace window's role labels in sync with the sidebar's.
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
   * Extracts the in-window model tooltip (#model-tooltip) and reconstructs the
   * legacy title string from its markup: the tt-header row text, then each
   * tt-row as "<role>: <model>", joined with "\n". The row regex pins the exact
   * block/span structure, so a single continuous text blob cannot satisfy it.
   */
  function readModelTooltip() {
    const html = root.innerHTML;
    if (!html.includes('id="model-tooltip"')) return null;
    const headerMatch = html.match(/<div class="tt-header">([\s\S]*?)<\/div>/);
    assert.ok(headerMatch, "tooltip header row must be rendered");
    const rows = [...html.matchAll(/<div class="tt-row"><span class="tt-role">([\s\S]*?)<\/span><span class="tt-model">([\s\S]*?)<\/span><\/div>/g)]
      .map((m) => `${decodeHTMLEntities(m[1])}: ${decodeHTMLEntities(m[2])}`);
    const header = decodeHTMLEntities(headerMatch[1]);
    return { header, rows, title: [header, ...rows].join("\n") };
  }

  function readModelBadge() {
    const html = root.innerHTML;
    const statsMatch = html.match(/<div class="header-stats">([\s\S]*?)<\/div>/);
    assert.ok(statsMatch, "header-stats block must be rendered");
    const badgeMatch = statsMatch[1].match(/<span class="stat-badge"([^>]*)>([\s\S]*?)<\/span>/);
    assert.ok(badgeMatch, "model stat badge (first stat-badge) must be rendered");
    const attrs = badgeMatch[1];
    // `title` is now reconstructed from the in-window tooltip markup (the badge
    // itself carries no title attribute); null when no tooltip is rendered.
    const tooltip = readModelTooltip();
    return {
      attrs,
      text: decodeHTMLEntities(badgeMatch[2].trim()),
      title: tooltip ? tooltip.title : null,
    };
  }

  function render(metadata) {
    env.window.updateTraceData({ steps: [], metadata });
  }

  function renderWithSteps(steps, metadata = {}) {
    env.window.updateTraceData({ steps, metadata });
  }

  // Shared XML-safety checks for the rendered template: trace.xhtml is served as
  // application/xhtml+xml, so innerHTML parses the template as XML — a valueless
  // attribute, an unbalanced tag or a raw "&" throws and blanks the whole window
  // (this actually happened with a bare `hidden` attribute). The mock DOM is HTML-ish
  // and silently accepts all three, so they must be checked explicitly.
  function assertXmlSafeMarkup(html) {
    // 1. No valueless attributes (XML requires a value for every attribute).
    const tags = html.match(/<[a-zA-Z][^>]*>/g) || [];
    for (const tag of tags) {
      const inner = tag.replace(/^<[a-zA-Z][\w:-]*/, "").replace(/\/>?>$/, "");
      // Drop every name="value" pair first, so words inside quoted values are
      // not mistaken for attributes.
      const withoutPairs = inner.replace(/[a-zA-Z_:][-\w:.]*\s*=\s*("[^"]*"|'[^']*')/g, "");
      const bare = withoutPairs.match(/(?:^|\s)([a-zA-Z_:][-\w:.]*)(?=\s|$)/g) || [];
      assert.deepStrictEqual(
        bare.map((b) => b.trim()),
        [],
        `valueless attribute(s) break XML parsing in trace.xhtml: ${tag}`
      );
    }

    // 2. Balanced tags.
    const voids = new Set();
    const stack = [];
    for (const m of html.matchAll(/<(\/?)([a-zA-Z][\w:-]*)([^>]*)>/g)) {
      const [, closing, name, rest] = m;
      if (rest.trimEnd().endsWith("/")) continue;   // self-closing
      if (voids.has(name.toLowerCase())) continue;
      if (closing) {
        assert.strictEqual(stack.pop(), name, `unbalanced closing tag </${name}>`);
      } else {
        stack.push(name);
      }
    }
    assert.deepStrictEqual(stack, [], "unclosed tags remain in the rendered markup");

    // 3. No bare ampersands (esc() must have encoded them).
    assert.ok(!/&(?!(amp|lt|gt|quot|#0?39|#\d+);)/.test(html), "raw & breaks XML parsing");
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
    assert.ok(!root.innerHTML.includes('id="model-tooltip"'), "no tooltip element may be rendered without agent_models");
  });

  // --- 8. Neither meta.model nor agent_models → default label ---------------
  test("empty metadata falls back to the 'Dialogue Agent' badge text", () => {
    render({});
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "Dialogue Agent");
    assert.strictEqual(badge.title, null);
    assert.ok(!root.innerHTML.includes('id="model-tooltip"'), "empty metadata must render no tooltip element");
  });

  // --- 9. Hostile model id is escaped inside its tooltip row ------------
  test("a model id with quotes and angle brackets is escaped and cannot break out of its tooltip row", () => {
    const hostile = 'bad"<script>';
    render({
      model: "model-safe",
      steps: undefined,
      agent_models: { custom_role: hostile },
    });
    const html = root.innerHTML;
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "model-safe");

    // The tooltip is real markup, not a title attribute on the badge.
    assert.ok(!badge.attrs.includes("title="), "badge must carry no native title attribute");
    assert.ok(!/<script>/i.test(html), "no raw <script> may appear in the rendered markup");
    assert.ok(html.includes("&lt;script&gt;"), "angle brackets must be entity-encoded");
    assert.ok(!html.includes('bad"'), "raw double quote must be escaped, not embedded");

    // The hostile id is contained inside exactly one well-formed row whose
    // span structure survives decoding.
    const tooltip = readModelTooltip();
    assert.ok(tooltip, "tooltip must be rendered for a surviving entry");
    assert.deepStrictEqual(tooltip.rows, [`custom_role: ${hostile}`]);
    assert.strictEqual(badge.title, `Models used this turn:\ncustom_role: ${hostile}`);
  });

  // --- 10. agent_models: {} → tooltip gated off ------------------------------
  test("an empty agent_models map attaches no tooltip while keeping the model id badge", () => {
    render({ model: "model-solo", agent_models: {} });
    const badge = readModelBadge();
    assert.strictEqual(badge.text, "model-solo");
    assert.strictEqual(badge.title, null, "empty surviving-entry set must suppress the tooltip");
    assert.ok(!root.innerHTML.includes('id="model-tooltip"'), "empty agent_models must render no tooltip element");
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

  // --- 13. One block row per surviving entry -------------------------------
  test("the tooltip renders one block row per surviving entry, not one text blob", () => {
    render({
      model: "model-e",
      agent_models: {
        coordinator: "model-a",
        library_search_agent: "model-b",
        library_synthesizer_agent: "model-c",
        online_search_agent: "model-d",
        online_synthesizer_agent: "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
      },
    });
    const html = root.innerHTML;
    const tooltip = readModelTooltip();
    assert.ok(tooltip, "tooltip must be rendered");
    assert.strictEqual(tooltip.header, "Models used this turn:");
    assert.strictEqual(tooltip.rows.length, 5, "exactly one row per surviving entry");
    assert.strictEqual(html.match(/<div class="tt-row">/g).length, 5, "rows must be distinct block elements");
    assert.strictEqual(
      tooltip.title,
      "Models used this turn:\n" +
        "Dialogue Agent: model-a\n" +
        "Library Search: model-b\n" +
        "Library Synthesis: model-c\n" +
        "Online Discovery: model-d\n" +
        "Discovery Synthesis: nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
    );

    // The badge is focusable, described by the tooltip, and carries no native title.
    const badge = readModelBadge();
    assert.ok(badge.attrs.includes('tabindex="0"'), "badge must be keyboard-focusable when the tooltip exists");
    assert.ok(badge.attrs.includes('aria-describedby="model-tooltip"'), "badge must describe itself via the tooltip");
    assert.ok(!badge.attrs.includes("title="), "no native title may coexist with the in-window tooltip");
  });

  // --- 14. Re-render does not duplicate the tooltip --------------------------
  test("re-rendering via a second updateTraceData call does not duplicate tooltip markup", () => {
    const metadata = {
      model: "model-a",
      agent_models: { coordinator: "model-a", library_search_agent: "model-b" },
    };
    render(metadata);
    render(metadata);
    const html = root.innerHTML;
    assert.strictEqual(html.split('id="model-tooltip"').length - 1, 1, "exactly one tooltip element after re-render");
    assert.strictEqual(html.match(/<div class="tt-row">/g).length, 2, "rows must not be duplicated on re-render");
    assert.strictEqual(html.match(/<div class="tt-header">/g).length, 1, "header row must not be duplicated");
  });

  // --- 15. No tooltip or focusability without surviving entries ---------------
  test("without surviving entries no tooltip element or tabindex is rendered", () => {
    render({ model: "model-solo" });
    const badge = readModelBadge();
    assert.strictEqual(badge.title, null);
    assert.ok(!root.innerHTML.includes('id="model-tooltip"'), "no tooltip element may be rendered");
    assert.ok(!badge.attrs.includes("tabindex"), "badge must not be focusable without a tooltip");
  });

  // --- 13. Rendered markup must be XML-safe (trace.xhtml is XHTML) ---------
  test("rendered markup is well-formed enough for the XHTML document's innerHTML", () => {
    render({
      model: "m/a",
      duration: 9.9,
      turn_cost_usd: 0.0123,
      usage: { total_tokens: 1234 },
      agent_models: { coordinator_agent: "qwen/qwen3.7-max", library_synthesizer_agent: "inception/mercury-2" },
    });
    const html = root.innerHTML;
    assertXmlSafeMarkup(html);

    // The boolean-attribute case specifically, as a readable regression pin.
    if (html.includes("model-tooltip")) {
      assert.ok(html.includes('hidden="hidden"'), 'hidden must be written as hidden="hidden" for XML');
    }
  });

  // --- 13b. Step templates must be XML-safe under hostile control characters ---
  test("step templates render XML-safe markup for all step types under hostile control characters", () => {
    // Step content is interpolated through esc(), but until esc() sanitized illegal
    // C0 controls, a single form feed (plausible in PDF-derived text) in a thought or
    // agent_text step aborted the XHTML innerHTML parse and blanked the whole trace
    // window. The step templates were never validated at all before this test: the
    // header-only renders above pass steps: [], which is how the bug escaped.
    renderWithSteps([
      { type: "thought", author: "coordinator_agent", content: "alpha\u000cbeta\ngamma\tdelta <b>& \"quoted\"</b> ]]> \u0001tail" },
      { type: "tool_call", name: "search_corpus", args: { query: "x\u0001y", filter: "v\u000bw" } },
      { type: "tool_return", name: "search_corpus", response: "raw\u000btext ]]> \u0007bell <tag>" },
      { type: "agent_text", author: "synthesizer_agent", text: "note\u0007with\u0001mix \tkeep\nme & <x> \"q\"" },
    ], { model: "m/a" });
    const html = root.innerHTML;

    // 1. Every step type actually rendered a template (the earlier renders in this
    // suite validate only the header because their steps array is empty).
    for (const cls of ["thought-body", "code-box", "note-body"]) {
      assert.ok(html.includes(cls), `the ${cls} step template must be exercised`);
    }
    assert.strictEqual(html.match(/id="step-\d+"/g).length, 4, "all four step cards must render");

    // 2. No illegal XML 1.0 C0 control may survive into the markup.
    assert.ok(!/[\u0000-\u0008\u000B\u000C\u000E-\u001F]/.test(html),
      "rendered markup must contain no illegal XML 1.0 C0 control character");
    // Explicit regression pins (covered by the class above, spelled out for readability):
    assert.ok(!html.includes("\u000c"), "a form feed in step content must no longer survive into the markup");
    assert.ok(!html.includes("\u0001"), "U+0001 must be sanitized away");
    assert.ok(!html.includes("\u0007"), "a bell must be sanitized away");
    assert.ok(!html.includes("\u000b"), "U+000B must be sanitized away");

    // 3. The form-feed replacement is a single space (documented esc() contract).
    assert.ok(html.includes("alpha beta"), "form feed must be replaced with a single space in step content");

    // 4. Legal whitespace controls survive (\t and \n are legal XML 1.0).
    assert.ok(html.includes("gamma\tdelta"), "tabs in step content must survive");
    assert.ok(html.includes("keep\nme"), "newlines in step content must survive");

    // 5. The markup must still be well-formed: tags, attributes and ampersands.
    assertXmlSafeMarkup(html);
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
