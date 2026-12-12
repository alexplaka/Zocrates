/**
 * test_sidebar_citations.js — Tests for citations and evidence popover in sidebar.js.
 */

const assert = require("assert");
const { test, testAsync, getTestStats, printTestSummary, createMockElement, setupMockEnvironment } = require("./test_helpers.js");

async function runTests() {
  console.log("\n--- Suite: Sidebar Citations & Evidence Peeks ---");
  const env = setupMockEnvironment();
  const sidebar = require("../../zotero-plugin/addon/sidebar.js");

  // 1. hasMessageCitations
  test("hasMessageCitations: detects brackets and cited sources, suppresses for discovery responses", () => {
    const textWithCitations = "Here is some text citing paper [1] and [2] and # Cited Sources.";

    // Online discovery suppression
    assert.strictEqual(sidebar.hasMessageCitations(textWithCitations, { candidates: [{ candidate_id: "c1" }] }), false);
    assert.strictEqual(sidebar.hasMessageCitations(textWithCitations, { author: "online_search_agent" }), false);
    assert.strictEqual(sidebar.hasMessageCitations(textWithCitations, { author: "Online Synthesizer" }), false);

    // Citations present
    assert.strictEqual(sidebar.hasMessageCitations(textWithCitations, null), true);
    assert.strictEqual(sidebar.hasMessageCitations("Claims supported by evidence.", { citations: [{ index: 1 }] }), true);
    assert.strictEqual(sidebar.hasMessageCitations("Considered literature.", { references: [{ title: "Ref" }] }), true);

    // No citations
    assert.strictEqual(sidebar.hasMessageCitations("Plain answer without any citations or sources.", null), false);
  });

  // 2. ensureCitationToggleBtn
  test("ensureCitationToggleBtn: manages citation toggle button presence based on citation metadata", () => {
    const wrapper = createMockElement("div");
    wrapper.className = "message-wrapper assistant";
    const bubble = createMockElement("div");
    bubble.className = "message-bubble";
    bubble._rawText = "Online discovery text [1]";
    bubble._metadata = { candidates: [{ candidate_id: "cand1" }] };
    wrapper.appendChild(bubble);

    const actionsDiv = createMockElement("div");
    actionsDiv.className = "message-actions";
    const actionsLeft = createMockElement("div");
    actionsLeft.className = "message-actions-left";
    const existingToggle = createMockElement("button");
    existingToggle.className = "citation-toggle-btn";
    actionsLeft.appendChild(existingToggle);
    actionsDiv.appendChild(actionsLeft);
    wrapper.appendChild(actionsDiv);

    // Suppressed when discovery candidates present
    assert.ok(wrapper.querySelector(".citation-toggle-btn"));
    sidebar.ensureCitationToggleBtn(wrapper);
    assert.strictEqual(wrapper.querySelector(".citation-toggle-btn"), null);

    // Added when normal citations present
    bubble._metadata = { citations: [{ index: 1 }] };
    sidebar.ensureCitationToggleBtn(wrapper);
    assert.ok(wrapper.querySelector(".citation-toggle-btn"), "Toggle button should be restored for cited message");
  });

  // 3. stripCitationsFromText
  test("stripCitationsFromText: removes bracket tokens and sources section while protecting code", () => {
    const raw = "Result shows 95% accuracy [1, 2] and [Chunk 3].\n\n```python\nval = arr[1]\n```\n\n# Cited Sources\n- [1] Paper A";
    const clean = sidebar.stripCitationsFromText(raw);

    assert.ok(clean.includes("Result shows 95% accuracy"));
    assert.ok(!clean.includes("[1, 2]"));
    assert.ok(!clean.includes("[Chunk 3]"));
    assert.ok(!clean.includes("# Cited Sources"));
    assert.ok(clean.includes("val = arr[1]"), "Code block brackets must be preserved");
  });

  // 4. buildReferencesMarkdown
  test("buildReferencesMarkdown: partitions Tier 1 Cited Sources and Tier 2 Considered Sources", () => {
    const refs = [
      {
        authors: "He & Zhang",
        year: 2016,
        title: "Deep Residual Learning",
        publication: "CVPR",
        tier: 1,
      },
      {
        authors: "Vaswani et al.",
        year: 2017,
        title: "Attention Is All You Need",
        publication: "NeurIPS",
        tier: 2,
      },
    ];

    const md = sidebar.buildReferencesMarkdown(refs);

    assert.ok(md.includes("# Cited Sources"));
    assert.ok(md.includes("- **He & Zhang (2016)**. *Deep Residual Learning*. CVPR."));
    assert.ok(md.includes("**1 Uncited Source Considered by the Agent**"));
    assert.ok(md.includes("- **Vaswani et al. (2017)**. *Attention Is All You Need*. NeurIPS."));
  });

  // 5. showEvidencePopover & closeEvidencePopover
  test("showEvidencePopover: constructs popover DOM with breadcrumbs, calibrated badges, and action buttons", () => {
    sidebar.closeEvidencePopover();

    const pill = createMockElement("span");
    pill.setAttribute("data-citation-occ", "1");

    // Case A: High support probability (>= 0.80)
    const citationHigh = {
      title: "FlashAttention-2",
      authors: "Dao",
      year: 2023,
      publication: "ICLR",
      section: "Hardware Benchmarks",
      quote: "Achieved 2x speedup on A100 GPUs.",
      attachment_key: "ATT_FA2",
      item_key: "ITEM_FA2",
      support_probability: 0.92,
    };

    sidebar.showEvidencePopover(pill, citationHigh);
    const popover = env.document.body.querySelector(".evidence-popover");
    assert.ok(popover, "Popover should be appended to document.body");

    // Header row and title
    const headerRow = popover.querySelector(".evidence-popover-header");
    assert.ok(headerRow, "Header row should exist");
    assert.strictEqual(popover.querySelector(".evidence-popover-title").textContent, "FlashAttention-2");

    const maxBtn = headerRow.querySelector(".evidence-popover-maximize-btn");
    assert.ok(maxBtn, "Maximize button should exist");
    assert.strictEqual(maxBtn.textContent, "⤢");
    assert.strictEqual(maxBtn.getAttribute("title"), "Maximize in sidebar");

    // 8 Resizer elements
    const resizers = popover.querySelectorAll(".evidence-popover-resizer");
    assert.strictEqual(resizers.length, 8, "Should create 8 resizers");
    const directions = ["n", "s", "e", "w", "nw", "ne", "sw", "se"];
    directions.forEach((dir) => {
      const resizerEl = popover.querySelector(`.evidence-popover-resizer.resizer-${dir}`);
      assert.ok(resizerEl, `Resizer for direction ${dir} should exist`);
      assert.strictEqual(resizerEl.getAttribute("data-direction"), dir);
    });

    // Maximize button click toggles is-maximized
    maxBtn.dispatchEvent("click");
    assert.ok(popover.classList.contains("is-maximized"), "Clicking maximize button should add is-maximized");
    assert.strictEqual(maxBtn.textContent, "⤡");
    assert.strictEqual(maxBtn.getAttribute("title"), "Restore size");
    assert.ok(popover._prevGeometry, "Should store previous geometry");

    // Restore via maximize button click
    maxBtn.dispatchEvent("click");
    assert.strictEqual(popover.classList.contains("is-maximized"), false, "Clicking restore button should remove is-maximized");
    assert.strictEqual(maxBtn.textContent, "⤢");
    assert.strictEqual(maxBtn.getAttribute("title"), "Maximize in sidebar");

    // Header double-click toggles is-maximized
    headerRow.dispatchEvent("dblclick");
    assert.ok(popover.classList.contains("is-maximized"), "Double-clicking header should maximize");
    headerRow.dispatchEvent("dblclick");
    assert.strictEqual(popover.classList.contains("is-maximized"), false, "Double-clicking header again should restore");

    // Meta
    assert.strictEqual(popover.querySelector(".evidence-popover-author-year").textContent, "Dao (2023)");

    // Section badge
    assert.strictEqual(popover.querySelector(".evidence-popover-section-badge").textContent, "§ Hardware Benchmarks");

    // Support score badge (high)
    const highBadge = popover.querySelector(".evidence-support-badge.high");
    assert.ok(highBadge);
    assert.strictEqual(highBadge.textContent, "✓ Support Probability: 0.92");

    // Badges row should NOT contain inspect button
    const badgesRow = popover.querySelector(".evidence-popover-badges-row");
    assert.ok(badgesRow, "Badges row should exist");
    assert.strictEqual(badgesRow.querySelector(".popover-inspect-claim-btn"), null, "badgesRow must NOT contain inspect button");
    assert.strictEqual(badgesRow.querySelector(".inspect-claim-badge"), null, "badgesRow must NOT contain inspect claim badge");

    // Quote
    assert.ok(popover.querySelector(".evidence-popover-quote").textContent.includes("Achieved 2x speedup"));

    // Footer and action buttons
    const footerDiv = popover.querySelector(".evidence-popover-footer");
    assert.ok(footerDiv, "Footer should exist");

    const inspectBtn = footerDiv.querySelector(".popover-inspect-claim-btn");
    assert.ok(inspectBtn, "popover-inspect-claim-btn should exist in footer");
    assert.strictEqual(inspectBtn.textContent, "Inspect Claim");
    assert.ok(inspectBtn.querySelector(".claims-inspector-icon"), "Shield icon SVG must exist");
    assert.strictEqual(inspectBtn.querySelector(".claims-inspector-label")?.textContent, "Inspect Claim");
    assert.strictEqual(inspectBtn.getAttribute("title"), "Inspect claim in Claim Verification Inspector");

    const readerBtn = footerDiv.querySelector(".popover-open-reader-btn");
    assert.ok(readerBtn);
    assert.ok(readerBtn.textContent.includes("📖") && readerBtn.textContent.includes("Open in Reader"));
    assert.strictEqual(readerBtn.textContent, "📖 Open in Reader");
    assert.strictEqual(readerBtn.getAttribute("data-attachment-key"), "ATT_FA2");
    assert.strictEqual(readerBtn.getAttribute("data-section"), "Hardware Benchmarks");

    const selectBtn = footerDiv.querySelector(".popover-select-item-btn");
    assert.ok(selectBtn);
    assert.ok(selectBtn.textContent.includes("📁") && selectBtn.textContent.includes("Select in Library"));
    assert.strictEqual(selectBtn.textContent, "📁 Select in Library");
    assert.strictEqual(selectBtn.getAttribute("data-item-key"), "ITEM_FA2");

    // Close
    sidebar.closeEvidencePopover();
    assert.strictEqual(env.document.body.querySelector(".evidence-popover"), null);

    // Case B: Moderate support probability (0.50 - 0.80)
    const citationMod = {
      title: "Moderate Paper",
      support_probability: 0.65,
    };
    sidebar.showEvidencePopover(pill, citationMod);
    const popoverMod = env.document.body.querySelector(".evidence-popover");
    assert.ok(popoverMod.querySelector(".evidence-support-badge.moderate"));
    assert.strictEqual(popoverMod.querySelector(".evidence-support-badge.moderate").textContent, "ⓘ Support Probability: 0.65");
    sidebar.closeEvidencePopover();

    // Case C: Low support probability (< 0.50)
    const citationLow = {
      title: "Low Support Paper",
      support_probability: 0.35,
    };
    sidebar.showEvidencePopover(pill, citationLow);
    const popoverLow = env.document.body.querySelector(".evidence-popover");
    assert.ok(popoverLow.querySelector(".evidence-support-badge.low"));
    assert.strictEqual(popoverLow.querySelector(".evidence-support-badge.low").textContent, "Support Probability: 0.35");
    sidebar.closeEvidencePopover();

    // Case D: Markdown and LaTeX math in section badge renders formatted HTML in innerHTML
    const prevKatex = env.window.katex;
    env.window.katex = {
      renderToString: (math) => `<span class="katex">${math}</span>`,
    };
    try {
      const citationMath = {
        title: "Complexity Analysis",
        section: "Analysis of **$O(N)$** Bounds",
        support_probability: 0.85,
      };
      sidebar.showEvidencePopover(pill, citationMath);
      const popoverMath = env.document.body.querySelector(".evidence-popover");
      const secBadge = popoverMath.querySelector(".evidence-popover-section-badge");
      assert.ok(secBadge, "Section badge should exist");
      assert.strictEqual(
        secBadge.innerHTML,
        "§ Analysis of <strong><span class=\"katex\">O(N)</span></strong> Bounds",
        "Section badge should render formatted markdown and math in secDiv.innerHTML"
      );
      assert.strictEqual(secBadge.textContent, "§ Analysis of O(N) Bounds");
      sidebar.closeEvidencePopover();

      // Case E: Plain section, script tags, and XSS sanitization
      const citationXss = {
        title: "Security Test",
        section: "Methods <script>alert(1)</script> <img src=x onerror=alert(1)> > Implementation",
      };
      sidebar.showEvidencePopover(pill, citationXss);
      const popoverXss = env.document.body.querySelector(".evidence-popover");
      const secBadgeXss = popoverXss.querySelector(".evidence-popover-section-badge");
      assert.ok(secBadgeXss, "Section badge should exist");
      assert.ok(!secBadgeXss.innerHTML.includes("<script"), "Script tags must be stripped");
      assert.ok(!secBadgeXss.innerHTML.includes("onerror"), "Event handlers must be sanitized");
      assert.ok(secBadgeXss.textContent.startsWith("§ Methods"), "Prefix § must be present");
      assert.ok(secBadgeXss.textContent.includes("Implementation"), "Section title text must be preserved");
      sidebar.closeEvidencePopover();
    } finally {
      env.window.katex = prevKatex;
    }
  });

  // 6. Smart placement in narrow sidebars (< 420px)
  test("showEvidencePopover: smart placement in narrow sidebars (< 420px)", () => {
    sidebar.closeEvidencePopover();
    const pill = createMockElement("span");
    pill.offsetLeft = 50;
    pill.offsetWidth = 20;
    const citation = { title: "Narrow Sidebar Test" };

    const origInnerWidth = env.window.innerWidth;
    try {
      // 1. Sidebar width 360px (< 420): width = Math.max(260, 360 - 20) = 340px, left = 10px
      env.window.innerWidth = 360;
      sidebar.showEvidencePopover(pill, citation);
      let popover = env.document.body.querySelector(".evidence-popover");
      assert.ok(popover);
      assert.strictEqual(popover.style.width, "340px");
      assert.strictEqual(popover.style.left, "10px");
      sidebar.closeEvidencePopover();

      // 2. Very narrow sidebar 270px: width = Math.max(260, 270 - 20) = 260px (minWidth clamp)
      env.window.innerWidth = 270;
      sidebar.showEvidencePopover(pill, citation);
      popover = env.document.body.querySelector(".evidence-popover");
      assert.ok(popover);
      assert.strictEqual(popover.style.width, "260px");
      assert.strictEqual(popover.style.left, "10px");
      sidebar.closeEvidencePopover();

      // 3. Normal sidebar width 800px (>= 420): standard clamped positioning
      env.window.innerWidth = 800;
      sidebar.showEvidencePopover(pill, citation);
      popover = env.document.body.querySelector(".evidence-popover");
      assert.ok(popover);
      assert.strictEqual(popover.style.left, "50px");
      sidebar.closeEvidencePopover();
    } finally {
      env.window.innerWidth = origInnerWidth;
      sidebar.closeEvidencePopover();
    }
  });

  // 7. Multi-directional resizers and dragging
  test("showEvidencePopover: multi-directional resizers resize popover and clear maximized state on drag", () => {
    sidebar.closeEvidencePopover();
    const pill = createMockElement("span");
    pill.offsetLeft = 40;
    const citation = { title: "Resize Test", quote: "Testing multi-directional resize." };

    sidebar.showEvidencePopover(pill, citation);
    const popover = env.document.body.querySelector(".evidence-popover");
    assert.ok(popover);

    const maxBtn = popover.querySelector(".evidence-popover-maximize-btn");
    const origLeft = popover.style.left;
    const origTop = popover.style.top;
    const origWidth = popover.style.width;
    const origHeight = popover.style.height;

    // Maximize first
    maxBtn.dispatchEvent("click");
    assert.ok(popover.classList.contains("is-maximized"));

    // Toggle back (restore)
    maxBtn.dispatchEvent("click");
    assert.strictEqual(popover.classList.contains("is-maximized"), false);
    assert.strictEqual(popover.style.left, origLeft, "Restored left must match pre-maximize left");
    assert.strictEqual(popover.style.top, origTop, "Restored top must match pre-maximize top");
    assert.strictEqual(popover.style.width, origWidth, "Restored width must match pre-maximize width");

    // Maximize again for the drag test
    maxBtn.dispatchEvent("click");
    assert.ok(popover.classList.contains("is-maximized"));

    // 1. Start drag on resizer-se: should clear maximized state and update width/height
    const seResizer = popover.querySelector(".evidence-popover-resizer.resizer-se");
    assert.ok(seResizer);
    seResizer.dispatchEvent({
      type: "mousedown",
      clientX: 100,
      clientY: 100,
      preventDefault() {},
      stopPropagation() {},
    });

    env.window.dispatchEvent({
      type: "mousemove",
      clientX: 150,
      clientY: 160,
    });

    assert.strictEqual(popover.classList.contains("is-maximized"), false, "Manual drag should clear is-maximized");
    assert.strictEqual(maxBtn.textContent, "⤢", "Maximize button icon should reset to unmaximized");
    assert.strictEqual(maxBtn.getAttribute("title"), "Maximize in sidebar");
    assert.strictEqual(popover.style.width, "350px"); // startWidth (300) + 50
    assert.strictEqual(popover.style.height, "260px"); // startHeight (200) + 60
    assert.strictEqual(popover.style.maxHeight, "260px");

    env.window.dispatchEvent({ type: "mouseup" });

    // 2. Drag west resizer (resizer-w): shrinks left and grows width
    const wResizer = popover.querySelector(".evidence-popover-resizer.resizer-w");
    assert.ok(wResizer);
    wResizer.dispatchEvent({
      type: "mousedown",
      clientX: 100,
      clientY: 100,
      preventDefault() {},
      stopPropagation() {},
    });

    // Move left by 20px -> left should become startLeft (40) - 20 = 20px, width grows by 20px (from 350 to 370)
    env.window.dispatchEvent({
      type: "mousemove",
      clientX: 80,
      clientY: 100,
    });

    assert.strictEqual(popover.style.left, "20px");
    assert.strictEqual(popover.style.width, "370px");

    env.window.dispatchEvent({ type: "mouseup" });

    // 3. Drag north resizer (resizer-n): shrinks top and grows height
    const nResizer = popover.querySelector(".evidence-popover-resizer.resizer-n");
    assert.ok(nResizer);
    nResizer.dispatchEvent({
      type: "mousedown",
      clientX: 100,
      clientY: 100,
      preventDefault() {},
      stopPropagation() {},
    });

    const currTop = parseFloat(popover.style.top);
    // Move up by 30px
    env.window.dispatchEvent({
      type: "mousemove",
      clientX: 100,
      clientY: 70,
    });

    assert.strictEqual(popover.style.top, `${Math.max(10, currTop - 30)}px`);
    assert.strictEqual(popover.style.height, "290px"); // startHeight (260) + 30
    assert.strictEqual(popover.style.maxHeight, "290px");

    env.window.dispatchEvent({ type: "mouseup" });

    // 4. Enforce minWidth (260) and minHeight (180) clamps
    seResizer.dispatchEvent({
      type: "mousedown",
      clientX: 100,
      clientY: 100,
      preventDefault() {},
      stopPropagation() {},
    });

    // Try to shrink width and height by 500px (beyond minWidth 260 and minHeight 180)
    env.window.dispatchEvent({
      type: "mousemove",
      clientX: -400,
      clientY: -400,
    });

    assert.strictEqual(popover.style.width, "260px", "Width must not shrink below minWidth 260");
    assert.strictEqual(popover.style.height, "180px", "Height must not shrink below minHeight 180");

    env.window.dispatchEvent({ type: "mouseup" });
    sidebar.closeEvidencePopover();
  });

  // 6. Citation pills inside Markdown tables
  test("formatMessageContent: renders citation pills inside markdown tables without breaking cells, unescaped spans, or pipe splitting", () => {
    const tableMd = [
      "| Model | Architecture | Benchmark |",
      "| --- | --- | --- |",
      "| ResNet-50 | Residual learning [1] | 92.5% [2] |",
      "| Transformer | Self-attention [2, 3] | 94.1% [1] |",
    ].join("\n");

    const metadata = {
      citations: [
        {
          index: 1,
          title: "Deep Residual Learning | CVPR 2016",
          authors: "He et al.",
          year: 2016,
          section: "Architecture & ResNet Details",
          support_probability: 0.95,
        },
        {
          index: 2,
          title: "Attention Is All You Need | NeurIPS 2017",
          authors: "Vaswani et al.",
          year: 2017,
          section: "Model Architecture",
          support_probability: 0.88,
        },
        {
          index: 3,
          title: "BERT: Pre-training of Deep Bidirectional Transformers",
          authors: "Devlin et al.",
          year: 2019,
          section: "Pre-training BERT",
          support_probability: 0.76,
        },
      ],
    };

    const renderedHtml = sidebar.formatMessageContent(tableMd, metadata);

    // 1. Table structure must remain intact
    assert.ok(renderedHtml.includes("<table"), "Output should contain <table> element");
    assert.ok(renderedHtml.includes("</table>"), "Output should contain </table> element");
    assert.ok(renderedHtml.includes("<th>Model</th>"), "Table header Model should exist");
    assert.ok(renderedHtml.includes("<th>Architecture</th>"), "Table header Architecture should exist");
    assert.ok(renderedHtml.includes("<th>Benchmark</th>"), "Table header Benchmark should exist");

    // 2. No escaped HTML spans (<span must NOT become &lt;span)
    assert.ok(!renderedHtml.includes("&lt;span"), "Output must not contain escaped &lt;span");
    assert.ok(!renderedHtml.includes("&lt;/span&gt;"), "Output must not contain escaped &lt;/span&gt;");

    // 3. Spans are properly present as live HTML elements
    assert.ok(renderedHtml.includes('<span class="citation-pill" data-citation-idx="1"'), "Citation pill 1 should be present");
    assert.ok(renderedHtml.includes('<span class="citation-pill" data-citation-idx="2"'), "Citation pill 2 should be present");
    assert.ok(renderedHtml.includes('<span class="citation-pill" data-citation-idx="3"'), "Citation pill 3 should be present");

    // 4. Pipes in titles (e.g. '| CVPR 2016' or '| NeurIPS 2017') must not split table cells
    assert.ok(renderedHtml.includes("Deep Residual Learning | CVPR 2016"), "Title with pipe should be preserved in tooltip attribute");
    assert.ok(renderedHtml.includes("Attention Is All You Need | NeurIPS 2017"), "Second title with pipe should be preserved in tooltip attribute");

    // 5. Tooltip newlines must be encoded as &#10;, not literal newlines
    assert.ok(renderedHtml.includes("&#10;Section:"), "Tooltip newline must be encoded as &#10;");
    assert.ok(renderedHtml.includes("&#10;Support probability:"), "Tooltip newline must be encoded as &#10;");
    // Ensure no raw unescaped newlines inside the title attribute
    const pillTitleMatches = renderedHtml.match(/title="([^"]*)"/g) || [];
    assert.ok(pillTitleMatches.length >= 4, "Should find title attributes for citation pills");
    for (const match of pillTitleMatches) {
      assert.ok(!match.includes("\n"), "Title attribute must not contain raw unencoded newlines");
      assert.ok(!match.includes("\r"), "Title attribute must not contain raw unencoded carriage returns");
    }
  });

  // 7. extractLeafHeading & normalizeForComparison
  test("extractLeafHeading: extracts leaf headings, breadcrumbs, strips symbols, and rejects synthetic labels", () => {
    // Single heading
    const single = sidebar.extractLeafHeading("3.2.2 Multi-Head Attention");
    assert.strictEqual(single.leaf, "3.2.2 Multi-Head Attention");
    assert.deepStrictEqual(single.parents, []);

    // Breadcrumbs
    const crumbs = sidebar.extractLeafHeading("A > B > C");
    assert.strictEqual(crumbs.leaf, "C");
    assert.deepStrictEqual(crumbs.parents, ["A", "B"]);

    const deepCrumbs = sidebar.extractLeafHeading("Attention Is All You Need > 3 Model Architecture > 3.2 Attention > 3.2.2 Multi-Head Attention");
    assert.strictEqual(deepCrumbs.leaf, "3.2.2 Multi-Head Attention");
    assert.deepStrictEqual(deepCrumbs.parents, ["Attention Is All You Need", "3 Model Architecture", "3.2 Attention"]);

    // Section symbol
    const secSym = sidebar.extractLeafHeading("§ 4.1");
    assert.strictEqual(secSym.leaf, "4.1");
    assert.deepStrictEqual(secSym.parents, []);

    const secSymWithCrumbs = sidebar.extractLeafHeading("Paper > § 4.1 Setup");
    assert.strictEqual(secSymWithCrumbs.leaf, "4.1 Setup");
    assert.deepStrictEqual(secSymWithCrumbs.parents, ["Paper"]);

    // Markdown symbols and math formatting
    const formatted = sidebar.extractLeafHeading("§ *4.2* `$W_i^Q$` `Projections`");
    assert.strictEqual(formatted.leaf, "4.2 Wi^Q Projections");

    const mathHeading = sidebar.extractLeafHeading("A leaky integrator of $[Ca^{2+}]$ signals");
    assert.strictEqual(mathHeading.leaf, "A leaky integrator of [Ca^{2+}] signals");

    // Real sections starting with Table / Figure should NOT be rejected
    assert.strictEqual(sidebar.extractLeafHeading("Table Detection Methods").leaf, "Table Detection Methods");
    assert.strictEqual(sidebar.extractLeafHeading("Figure Generation Algorithms").leaf, "Figure Generation Algorithms");

    // Synthetic or document-level labels return empty leaf
    assert.deepStrictEqual(sidebar.extractLeafHeading("Frontmatter"), { leaf: "", parents: [] });
    assert.deepStrictEqual(sidebar.extractLeafHeading("Full Document"), { leaf: "", parents: [] });
    assert.deepStrictEqual(sidebar.extractLeafHeading("Abstract"), { leaf: "", parents: [] });
    assert.deepStrictEqual(sidebar.extractLeafHeading("Figure 3: Attention diagram"), { leaf: "", parents: [] });
    assert.deepStrictEqual(sidebar.extractLeafHeading("Table 1: BLEU scores"), { leaf: "", parents: [] });
    assert.deepStrictEqual(sidebar.extractLeafHeading(""), { leaf: "", parents: [] });
    assert.deepStrictEqual(sidebar.extractLeafHeading(null), { leaf: "", parents: [] });

    // Document title match returns empty leaf
    const docTitleMatch = sidebar.extractLeafHeading("Deep Residual Learning for Image Recognition", "Deep Residual Learning for Image Recognition");
    assert.deepStrictEqual(docTitleMatch, { leaf: "", parents: [] });

    // isSyntheticOrTitle
    assert.strictEqual(sidebar.isSyntheticOrTitle("Frontmatter"), true);
    assert.strictEqual(sidebar.isSyntheticOrTitle("Full Document"), true);
    assert.strictEqual(sidebar.isSyntheticOrTitle("Abstract"), true);
    assert.strictEqual(sidebar.isSyntheticOrTitle("Figure 1: Attention diagram"), true);
    assert.strictEqual(sidebar.isSyntheticOrTitle("Table 2: BLEU score comparison"), true);
    assert.strictEqual(sidebar.isSyntheticOrTitle("Attention Is All You Need", "Attention Is All You Need"), true);
    assert.strictEqual(sidebar.isSyntheticOrTitle("attention is all you need", "Attention Is All You Need"), true);
    assert.strictEqual(sidebar.isSyntheticOrTitle("§ 3.2.2 Multi-Head Attention", "Attention Is All You Need"), false);
    assert.strictEqual(sidebar.isSyntheticOrTitle("Table Detection Methods"), false);
    assert.strictEqual(sidebar.isSyntheticOrTitle("Figure Generation Algorithms"), false);
    assert.strictEqual(sidebar.isSyntheticOrTitle(""), true);
    assert.strictEqual(sidebar.isSyntheticOrTitle(null), true);

    // normalizeForComparison
    assert.strictEqual(sidebar.normalizeForComparison("Café naïve résumé"), "cafe naive resume");
    assert.strictEqual(sidebar.normalizeForComparison("Multi-Head  Attention: [2023]"), "multi head attention 2023");
    assert.strictEqual(sidebar.normalizeForComparison("Multi-Head Attention"), "multi head attention");
    assert.strictEqual(sidebar.normalizeForComparison("Multi Head Attention"), "multi head attention");
    assert.strictEqual(sidebar.normalizeForComparison("Self-Attention"), "self attention");
    assert.strictEqual(sidebar.normalizeForComparison("Self Attention"), "self attention");
    assert.strictEqual(
      sidebar.normalizeForComparison("Self-Attention"),
      sidebar.normalizeForComparison("Self Attention")
    );
    assert.strictEqual(sidebar.normalizeForComparison("A leaky integrator of [Ca^{2+}] signals"), "a leaky integrator of ca2 signals");
    assert.strictEqual(sidebar.normalizeForComparison("A leaky integrator of Ca2+ signals"), "a leaky integrator of ca2 signals");
    assert.strictEqual(
      sidebar.normalizeForComparison("A leaky integrator of [Ca^{2+}] signals"),
      sidebar.normalizeForComparison("A leaky integrator of Ca2+ signals")
    );
    assert.strictEqual(sidebar.normalizeForComparison(""), "");
    assert.strictEqual(sidebar.normalizeForComparison(null), "");
  });

  // 8. parseHeadingParts
  test("parseHeadingParts: isolates numbering and core titles, preserving unnumbered words via case sensitivity", () => {
    // Numbered
    const numbered = sidebar.parseHeadingParts("3.2.2 Multi-Head Attention");
    assert.strictEqual(numbered.numbering, "3.2.2");
    assert.strictEqual(numbered.core, "multi head attention");

    // Roman
    const roman = sidebar.parseHeadingParts("III. Methodology");
    assert.strictEqual(roman.numbering, "iii");
    assert.strictEqual(roman.core, "methodology");

    // Appendix
    const appendix = sidebar.parseHeadingParts("Appendix B. Implementation");
    assert.strictEqual(appendix.numbering, "appendixb");
    assert.strictEqual(appendix.core, "implementation");

    // Unnumbered
    const unnumbered = sidebar.parseHeadingParts("Discussion");
    assert.strictEqual(unnumbered.numbering, null);
    assert.strictEqual(unnumbered.core, "discussion");

    // Pure numbering
    const pureNum = sidebar.parseHeadingParts("3.2.2");
    assert.strictEqual(pureNum.numbering, "3.2.2");
    assert.strictEqual(pureNum.core, "");

    const pureRoman = sidebar.parseHeadingParts("IV");
    assert.strictEqual(pureRoman.numbering, "iv");
    assert.strictEqual(pureRoman.core, "");

    // Case-sensitive guard: words like "Mix of Experts" or "A Survey" must NOT have their first word falsely stripped as numbering
    const moe = sidebar.parseHeadingParts("Mix of Experts");
    assert.strictEqual(moe.numbering, null);
    assert.strictEqual(moe.core, "mix of experts");

    const survey = sidebar.parseHeadingParts("A Survey");
    assert.strictEqual(survey.numbering, null);
    assert.strictEqual(survey.core, "a survey");

    const simple = sidebar.parseHeadingParts("A Simple Baseline for Speech");
    assert.strictEqual(simple.numbering, null);
    assert.strictEqual(simple.core, "a simple baseline for speech");

    // Explicit lettered numbering with punctuation is recognized
    const letteredWithDot = sidebar.parseHeadingParts("A. Survey of Methods");
    assert.strictEqual(letteredWithDot.numbering, "a");
    assert.strictEqual(letteredWithDot.core, "survey of methods");

    const subLettered = sidebar.parseHeadingParts("B.1 Proof of Theorem");
    assert.strictEqual(subLettered.numbering, "b.1");
    assert.strictEqual(subLettered.core, "proof of theorem");
  });

  // 9. findOutlineDestination
  test("findOutlineDestination: traverses PDF outline with scoring, prefix matching, conflict rejection, and parent disambiguation", () => {
    const mockOutline = [
      { title: "1. Introduction", dest: "dest-intro" },
      {
        title: "2. Related Work",
        dest: "dest-related",
        items: [
          { title: "2.1 Traditional Methods", dest: "dest-traditional" },
          { title: "2.2 Deep Learning", dest: "dest-dl" },
        ],
      },
      {
        title: "3. Methodology",
        dest: "dest-method",
        items: [
          {
            title: "3.1 Overview",
            dest: "dest-overview",
            items: [
              { title: "3.1.1 Problem Formulation", dest: "dest-formulation" },
            ],
          },
          { title: "3.2 Multi-Head Attention", dest: "dest-mha" },
          { title: "Data Processing", dest: "dest-method-dp" },
        ],
      },
      {
        title: "4. Experiments",
        dest: "dest-exp",
        items: [
          { title: "4.1 Setup", dest: "dest-setup" },
          { title: "4.2 Results", dest: "dest-results-4.2" },
          { title: "Data Processing", dest: "dest-exp-dp" },
        ],
      },
      { title: "Discussion and Future Work", dest: "dest-discussion" },
      { title: "Appendix A. Proofs", dest: "named.dest.appendix" },
    ];

    // Flat and nested outline exact match
    assert.deepStrictEqual(sidebar.findOutlineDestination(mockOutline, "1. Introduction"), { dest: "dest-intro" });
    assert.deepStrictEqual(sidebar.findOutlineDestination(mockOutline, "3.2 Multi-Head Attention"), { dest: "dest-mha" });
    assert.deepStrictEqual(sidebar.findOutlineDestination(mockOutline, "3.1.1 Problem Formulation"), { dest: "dest-formulation" });

    // Numbered prefix match
    assert.deepStrictEqual(sidebar.findOutlineDestination(mockOutline, "3.2"), { dest: "dest-mha" });
    assert.deepStrictEqual(sidebar.findOutlineDestination(mockOutline, "2.1"), { dest: "dest-traditional" });

    // Numbering conflict rejection (3.2 Results vs 4.2 Results rejected)
    assert.strictEqual(sidebar.findOutlineDestination(mockOutline, "3.2 Results"), null);

    // Parent chain disambiguation: duplicate "Data Processing" disambiguated by parent
    const methodDp = sidebar.findOutlineDestination(mockOutline, "Data Processing", ["3. Methodology"]);
    assert.deepStrictEqual(methodDp, { dest: "dest-method-dp" });

    const expDp = sidebar.findOutlineDestination(mockOutline, "Data Processing", ["4. Experiments"]);
    assert.deepStrictEqual(expDp, { dest: "dest-exp-dp" });

    // Tied scores across distinct destinations returns null (safe fail-open)
    const tiedDp = sidebar.findOutlineDestination(mockOutline, "Data Processing", []);
    assert.strictEqual(tiedDp, null);

    // Named destination string preserved intact
    assert.deepStrictEqual(sidebar.findOutlineDestination(mockOutline, "Appendix A. Proofs"), { dest: "named.dest.appendix" });

    // Token-boundary core containment (min 8 chars)
    assert.deepStrictEqual(sidebar.findOutlineDestination(mockOutline, "Discussion and Future"), { dest: "dest-discussion" });

    // Unmatched returns null
    assert.strictEqual(sidebar.findOutlineDestination(mockOutline, "Nonexistent Section"), null);
    assert.strictEqual(sidebar.findOutlineDestination([], "1. Introduction"), null);
    assert.strictEqual(sidebar.findOutlineDestination(null, "1. Introduction"), null);
  });

  // 9b. findOutlineDestination: synthesized outline schema
  test("findOutlineDestination: accepts Zotero synthesized outline schema with location and no dest", () => {
    const synthOutline = [
      {
        title: "1 Introduction",
        location: { position: { pageIndex: 0, rects: [[10, 20, 30, 40]] } },
      },
      {
        title: "2 Methodology",
        location: { position: { pageIndex: 2, rects: [[15, 25, 35, 45]] } },
        items: [
          {
            title: "2.1 Signal Integration",
            location: { position: { pageIndex: 3, rects: [[5, 10, 50, 60]] } },
          },
        ],
      },
      {
        title: "3 Direct Page Index",
        pageIndex: 7,
      },
    ];

    assert.deepStrictEqual(
      sidebar.findOutlineDestination(synthOutline, "1 Introduction"),
      { position: { pageIndex: 0, rects: [[10, 20, 30, 40]] } }
    );
    assert.deepStrictEqual(
      sidebar.findOutlineDestination(synthOutline, "2.1 Signal Integration"),
      { position: { pageIndex: 3, rects: [[5, 10, 50, 60]] } }
    );
    assert.deepStrictEqual(
      sidebar.findOutlineDestination(synthOutline, "3 Direct Page Index"),
      { pageIndex: 7 }
    );
  });

  // 9d. findOutlineDestination: location with dest schema
  test("findOutlineDestination: correctly handles location with dest object schema", () => {
    const outlineWithLocationDest = [
      {
        title: "4. Experimental Setup",
        location: { dest: "named.dest.exp" },
      },
    ];

    assert.deepStrictEqual(
      sidebar.findOutlineDestination(outlineWithLocationDest, "4. Experimental Setup"),
      { dest: "named.dest.exp" }
    );
  });

  // 9c. findOutlineDestination: math heading unwrap and normalization
  test("findOutlineDestination: matches unwrapped LaTeX math heading against outline node", () => {
    const outlineWithCa2 = [
      {
        title: "A leaky integrator of Ca2+ signals",
        location: { position: { pageIndex: 4, rects: [[20, 40, 60, 80]] } },
      },
    ];

    const { leaf } = sidebar.extractLeafHeading("A leaky integrator of $[Ca^{2+}]$ signals");
    assert.strictEqual(leaf, "A leaky integrator of [Ca^{2+}] signals");

    const match = sidebar.findOutlineDestination(outlineWithCa2, leaf);
    assert.deepStrictEqual(match, { position: { pageIndex: 4, rects: [[20, 40, 60, 80]] } });
  });

  // 10. findHtmlSnapshotHeading
  test("findHtmlSnapshotHeading: locates matching semantic heading in HTML snapshot DOM and rejects conflicts", () => {
    const doc = createMockElement("div");

    const h1 = createMockElement("h1");
    h1.textContent = "A Survey of Language Models";
    doc.appendChild(h1);

    const h2_1 = createMockElement("h2");
    h2_1.textContent = "1. Introduction";
    doc.appendChild(h2_1);

    const h2_2 = createMockElement("h2");
    h2_2.textContent = "2. Architecture Overview";
    doc.appendChild(h2_2);

    const h3_2_1 = createMockElement("h3");
    h3_2_1.textContent = "2.1 Attention Layers";
    doc.appendChild(h3_2_1);

    const h2_3 = createMockElement("h2");
    h2_3.textContent = "3.2 Results";
    doc.appendChild(h2_3);

    const roleHeading = createMockElement("div");
    roleHeading.setAttribute("role", "heading");
    roleHeading.textContent = "Discussion & Conclusions";
    doc.appendChild(roleHeading);

    // Matches <h2> in mock DOM
    assert.strictEqual(sidebar.findHtmlSnapshotHeading(doc, "2. Architecture Overview"), h2_2);
    assert.strictEqual(sidebar.findHtmlSnapshotHeading(doc, "2.1 Attention Layers"), h3_2_1);

    // Matches unnumbered and role=heading
    assert.strictEqual(sidebar.findHtmlSnapshotHeading(doc, "Discussion & Conclusions"), roleHeading);

    // Rejects conflicting numbering
    assert.strictEqual(sidebar.findHtmlSnapshotHeading(doc, "4.2 Results"), null);

    // Returns null if unmatched
    assert.strictEqual(sidebar.findHtmlSnapshotHeading(doc, "Nonexistent Heading"), null);
    assert.strictEqual(sidebar.findHtmlSnapshotHeading(null, "1. Introduction"), null);
    assert.strictEqual(sidebar.findHtmlSnapshotHeading(doc, ""), null);
  });

  // 11. openItemInReader & click delegation
  await testAsync("openItemInReader: coalesces duplicate clicks, queries PDF outline, and jumps to section destination", async () => {
    const origReader = env.window.Zotero?.Reader;
    const origGetByLib = env.window.Zotero?.Items?.getByLibraryAndKey;
    let goToDestinationCalledWith = null;
    let readerOpenedWithID = null;

    try {
      const mockOutline = [
        { title: "1. Introduction", dest: "dest-intro" },
        { title: "2. Architecture", dest: "dest-arch" },
        { title: "3.2 Multi-Head Attention", dest: "dest-mha" },
      ];

      const mockInternalReader = {
        _state: { outline: mockOutline },
        _primaryView: {
          _iframeWindow: {
            PDFViewerApplication: {
              pdfLinkService: {
                goToDestination: async (dest) => {
                  goToDestinationCalledWith = dest;
                },
              },
            },
          },
        },
      };

      const mockItem = {
        id: 991,
        isAttachment: () => true,
        attachmentReaderType: "pdf",
        attachmentContentType: "application/pdf",
      };

      if (!env.window.Zotero) env.window.Zotero = {};
      env.window.Zotero.Reader = {
        open: async (id) => {
          readerOpenedWithID = id;
          return mockInternalReader;
        },
      };
      if (!env.window.Zotero.Items) env.window.Zotero.Items = {};
      env.window.Zotero.Items.getByLibraryAndKey = (libId, key) => (key === "ATT_TEST" ? mockItem : null);

      // Concurrent double-click coalescing
      const p1 = sidebar.openItemInReader("ATT_TEST", "§ 3.2 Multi-Head Attention");
      const p2 = sidebar.openItemInReader("ATT_TEST", "§ 3.2 Multi-Head Attention");
      assert.strictEqual(p1, p2, "Concurrent calls for same key and section must return the same coalesced promise");

      await p1;

      assert.strictEqual(readerOpenedWithID, 991);
      assert.strictEqual(goToDestinationCalledWith, "dest-mha");

      // Fail-open for synthetic section
      goToDestinationCalledWith = null;
      await sidebar.openItemInReader("ATT_TEST", "Frontmatter");
      assert.strictEqual(goToDestinationCalledWith, null, "Synthetic headings must not trigger outline jump");

      // Verify unresolvable key does not leave dead promise in coalescing map
      await sidebar.openItemInReader("NON_EXISTENT_KEY", "§ 1 Introduction");
      // Subsequent call for real key must proceed normally and navigate
      goToDestinationCalledWith = null;
      await sidebar.openItemInReader("ATT_TEST", "§ 3.2 Multi-Head Attention");
      assert.strictEqual(goToDestinationCalledWith, "dest-mha", "Subsequent navigation must succeed after early-return key");
    } finally {
      if (origReader !== undefined) {
        env.window.Zotero.Reader = origReader;
      } else {
        delete env.window.Zotero.Reader;
      }
      if (origGetByLib !== undefined) {
        env.window.Zotero.Items.getByLibraryAndKey = origGetByLib;
      } else if (env.window.Zotero?.Items) {
        delete env.window.Zotero.Items.getByLibraryAndKey;
      }
    }
  });

  // 12. openItemInReader: hierarchical parent breadcrumb fallback
  await testAsync("openItemInReader: falls back to parent breadcrumb hierarchy when leaf heading is absent in shallow outline", async () => {
    const origReader = env.window.Zotero?.Reader;
    const origGetByLib = env.window.Zotero?.Items?.getByLibraryAndKey;
    let navigatedWith = null;

    try {
      const shallowOutline = [
        {
          title: "Introduction",
          location: { position: { pageIndex: 0, rects: [[0, 0, 100, 100]] } },
        },
        {
          title: "Results",
          location: { position: { pageIndex: 5, rects: [[100, 200, 300, 400]] } },
        },
      ];

      const mockInternalReader = {
        _state: { outline: shallowOutline },
        navigate: async (targetLoc) => {
          navigatedWith = targetLoc;
        },
      };

      const mockItem = {
        id: 995,
        isAttachment: () => true,
        attachmentReaderType: "pdf",
        attachmentContentType: "application/pdf",
      };

      if (!env.window.Zotero) env.window.Zotero = {};
      env.window.Zotero.Reader = { open: async () => mockInternalReader };
      if (!env.window.Zotero.Items) env.window.Zotero.Items = {};
      env.window.Zotero.Items.getByLibraryAndKey = () => mockItem;

      // Query "Results > Leaky Integrator" against outline containing only "Results"
      await sidebar.openItemInReader("ATT_SHALLOW", "Results > Leaky Integrator");

      assert.deepStrictEqual(
        navigatedWith,
        { position: { pageIndex: 5, rects: [[100, 200, 300, 400]] } },
        "Should navigate to parent 'Results' location when child 'Leaky Integrator' is missing in outline"
      );
    } finally {
      if (origReader !== undefined) {
        env.window.Zotero.Reader = origReader;
      } else {
        delete env.window.Zotero.Reader;
      }
      if (origGetByLib !== undefined) {
        env.window.Zotero.Items.getByLibraryAndKey = origGetByLib;
      } else if (env.window.Zotero?.Items) {
        delete env.window.Zotero.Items.getByLibraryAndKey;
      }
    }
  });

  // 13. openItemInReader: outline polling checks pdfDoc.getOutline2() before getOutline()
  await testAsync("openItemInReader: queries pdfDoc.getOutline2() before getOutline() when internal state is empty", async () => {
    const origReader = env.window.Zotero?.Reader;
    const origGetByLib = env.window.Zotero?.Items?.getByLibraryAndKey;
    let navigatedWith = null;
    let getOutline2Called = false;
    let getOutlineCalled = false;

    try {
      const synthOutline = [
        {
          title: "Synthesized Section",
          location: { position: { pageIndex: 2, rects: [[1, 2, 3, 4]] } },
        },
      ];

      const mockInternalReader = {
        _state: { outline: null },
        _primaryView: {
          _iframeWindow: {
            PDFViewerApplication: {
              pdfDocument: {
                getOutline2: async () => {
                  getOutline2Called = true;
                  return synthOutline;
                },
                getOutline: async () => {
                  getOutlineCalled = true;
                  return [{ title: "Legacy Section", dest: "legacy-dest" }];
                },
              },
            },
          },
        },
        navigate: async (loc) => {
          navigatedWith = loc;
        },
      };

      const mockItem = {
        id: 996,
        isAttachment: () => true,
        attachmentReaderType: "pdf",
        attachmentContentType: "application/pdf",
      };

      if (!env.window.Zotero) env.window.Zotero = {};
      env.window.Zotero.Reader = { open: async () => mockInternalReader };
      if (!env.window.Zotero.Items) env.window.Zotero.Items = {};
      env.window.Zotero.Items.getByLibraryAndKey = () => mockItem;

      await sidebar.openItemInReader("ATT_SYNTH", "Synthesized Section");

      assert.strictEqual(getOutline2Called, true, "pdfDoc.getOutline2() must be checked first");
      assert.strictEqual(getOutlineCalled, false, "pdfDoc.getOutline() must not be called when getOutline2() succeeds");
      assert.deepStrictEqual(navigatedWith, { position: { pageIndex: 2, rects: [[1, 2, 3, 4]] } });
    } finally {
      if (origReader !== undefined) {
        env.window.Zotero.Reader = origReader;
      } else {
        delete env.window.Zotero.Reader;
      }
      if (origGetByLib !== undefined) {
        env.window.Zotero.Items.getByLibraryAndKey = origGetByLib;
      } else if (env.window.Zotero?.Items) {
        delete env.window.Zotero.Items.getByLibraryAndKey;
      }
    }
  });

  // 12b. openItemInReader: parent fallback skips synthetic labels and documentTitle
  await testAsync("openItemInReader: parent fallback skips synthetic labels and headings equal to documentTitle", async () => {
    const origReader = env.window.Zotero?.Reader;
    const origGetByLib = env.window.Zotero?.Items?.getByLibraryAndKey;
    let navigatedWith = null;

    try {
      const mockOutline = [
        {
          title: "Attention Is All You Need",
          location: { position: { pageIndex: 0, rects: [[0, 0, 100, 100]] } },
        },
        {
          title: "Frontmatter",
          location: { position: { pageIndex: 0, rects: [[0, 0, 100, 100]] } },
        },
        {
          title: "Abstract",
          location: { position: { pageIndex: 1, rects: [[0, 0, 100, 100]] } },
        },
        {
          title: "Figure 1: Architecture",
          location: { position: { pageIndex: 2, rects: [[0, 0, 100, 100]] } },
        },
        {
          title: "3 Model Architecture",
          location: { position: { pageIndex: 3, rects: [[10, 20, 30, 40]] } },
        },
      ];

      const mockInternalReader = {
        _state: { outline: mockOutline },
        navigate: async (targetLoc) => {
          navigatedWith = targetLoc;
        },
      };

      const mockItem = {
        id: 998,
        isAttachment: () => true,
        attachmentReaderType: "pdf",
        attachmentContentType: "application/pdf",
        getField: (field) => (field === "title" ? "Attention Is All You Need" : ""),
      };

      if (!env.window.Zotero) env.window.Zotero = {};
      env.window.Zotero.Reader = { open: async () => mockInternalReader };
      if (!env.window.Zotero.Items) env.window.Zotero.Items = {};
      env.window.Zotero.Items.getByLibraryAndKey = () => mockItem;

      // Case 1: Breadcrumb contains Title > Frontmatter > Abstract > Missing Section
      // All parents are synthetic or equal to docTitle, so none should be matched.
      await sidebar.openItemInReader("ATT_SYNTH_PARENTS", "Attention Is All You Need > Frontmatter > Abstract > Missing Subheading");
      assert.strictEqual(navigatedWith, null, "Parent fallback must skip Frontmatter, Abstract, and document title");

      // Case 2: Breadcrumb contains Title > 3 Model Architecture > Missing Subheading
      // Parent "3 Model Architecture" is valid and should be matched, skipping Title.
      navigatedWith = null;
      await sidebar.openItemInReader("ATT_SYNTH_PARENTS", "Attention Is All You Need > 3 Model Architecture > Missing Subheading");
      assert.deepStrictEqual(
        navigatedWith,
        { position: { pageIndex: 3, rects: [[10, 20, 30, 40]] } },
        "Parent fallback should navigate to '3 Model Architecture' while skipping document title"
      );
    } finally {
      if (origReader !== undefined) {
        env.window.Zotero.Reader = origReader;
      } else {
        delete env.window.Zotero.Reader;
      }
      if (origGetByLib !== undefined) {
        env.window.Zotero.Items.getByLibraryAndKey = origGetByLib;
      } else if (env.window.Zotero?.Items) {
        delete env.window.Zotero.Items.getByLibraryAndKey;
      }
    }
  });

  // 13b. openItemInReader: getOutline2 returning empty or null gracefully falls back to getOutline()
  await testAsync("openItemInReader: getOutline2 returning empty or null gracefully falls back to getOutline()", async () => {
    const origReader = env.window.Zotero?.Reader;
    const origGetByLib = env.window.Zotero?.Items?.getByLibraryAndKey;
    let navigatedWith = null;
    let getOutline2CallCount = 0;
    let getOutlineCallCount = 0;

    try {
      const legacyOutline = [
        {
          title: "Legacy Section",
          location: { position: { pageIndex: 1, rects: [[5, 6, 7, 8]] } },
        },
      ];

      const mockInternalReader = {
        _state: { outline: null },
        _primaryView: {
          _iframeWindow: {
            PDFViewerApplication: {
              pdfDocument: {
                getOutline2: async () => {
                  getOutline2CallCount++;
                  return null; // Empty or null returned by getOutline2
                },
                getOutline: async () => {
                  getOutlineCallCount++;
                  return legacyOutline;
                },
              },
            },
          },
        },
        navigate: async (loc) => {
          navigatedWith = loc;
        },
      };

      const mockItem = {
        id: 997,
        isAttachment: () => true,
        attachmentReaderType: "pdf",
        attachmentContentType: "application/pdf",
      };

      if (!env.window.Zotero) env.window.Zotero = {};
      env.window.Zotero.Reader = { open: async () => mockInternalReader };
      if (!env.window.Zotero.Items) env.window.Zotero.Items = {};
      env.window.Zotero.Items.getByLibraryAndKey = () => mockItem;

      await sidebar.openItemInReader("ATT_FALLBACK_OUTLINE", "Legacy Section");

      assert.strictEqual(getOutline2CallCount, 1, "getOutline2() should be attempted first");
      assert.strictEqual(getOutlineCallCount, 1, "getOutline() should be called when getOutline2() returns null/empty");
      assert.deepStrictEqual(navigatedWith, { position: { pageIndex: 1, rects: [[5, 6, 7, 8]] } });
    } finally {
      if (origReader !== undefined) {
        env.window.Zotero.Reader = origReader;
      } else {
        delete env.window.Zotero.Reader;
      }
      if (origGetByLib !== undefined) {
        env.window.Zotero.Items.getByLibraryAndKey = origGetByLib;
      } else if (env.window.Zotero?.Items) {
        delete env.window.Zotero.Items.getByLibraryAndKey;
      }
    }
  });

  // 14. openItemInReader: bounded timeout race prevents hanging host navigate from permanently blocking
  await testAsync("openItemInReader: bounded timeout race prevents hanging host navigate from permanently blocking", async () => {
    const origReader = env.window.Zotero?.Reader;
    const origGetByLib = env.window.Zotero?.Items?.getByLibraryAndKey;

    try {
      const mockOutline = [
        { title: "Hanging Section", dest: "dest-hang" },
      ];

      let navigateCalled = false;
      const mockInternalReader = {
        _state: { outline: mockOutline },
        navigate: () => {
          navigateCalled = true;
          return new Promise(() => {}); // never resolves
        },
      };

      const mockItem = {
        id: 999,
        isAttachment: () => true,
        attachmentReaderType: "pdf",
        attachmentContentType: "application/pdf",
      };

      if (!env.window.Zotero) env.window.Zotero = {};
      env.window.Zotero.Reader = { open: async () => mockInternalReader };
      if (!env.window.Zotero.Items) env.window.Zotero.Items = {};
      env.window.Zotero.Items.getByLibraryAndKey = () => mockItem;

      // First call: navigate hangs, but openItemInReader resolves due to timeout race
      await sidebar.openItemInReader("ATT_HANG", "Hanging Section");
      assert.strictEqual(navigateCalled, true);

      // Now verify that after timeout, coalescing map has cleared and subsequent call is not stuck
      let secondNavigateCalled = false;
      mockInternalReader.navigate = async () => {
        secondNavigateCalled = true;
      };

      await sidebar.openItemInReader("ATT_HANG", "Hanging Section");
      assert.strictEqual(secondNavigateCalled, true, "Subsequent call must proceed after timeout cleared hanging navigation");
    } finally {
      if (origReader !== undefined) {
        env.window.Zotero.Reader = origReader;
      } else {
        delete env.window.Zotero.Reader;
      }
      if (origGetByLib !== undefined) {
        env.window.Zotero.Items.getByLibraryAndKey = origGetByLib;
      } else if (env.window.Zotero?.Items) {
        delete env.window.Zotero.Items.getByLibraryAndKey;
      }
    }
  });

  // 12. formatMessageContent: enriched_text vs raw unpruned text with canonical data-citation-occ
  test("formatMessageContent: handles enriched_text with surviving occurrences and canonical data-citation-occ", () => {
    // Occurrence 1 was rejected by verification (support_probability: 0.20, survived: false)
    // Occurrence 2 survived (support_probability: 0.92, survived: true)
    const metadata = {
      citations: [
        {
          index: 1,
          title: "Twins Study",
          authors: "Jonsson et al.",
          year: 2021,
          section: "Methods",
          occurrences: [
            { occurrence: 1, survived: false, support_probability: 0.20 },
            { occurrence: 2, survived: true, support_probability: 0.92 },
          ],
        },
      ],
      references: [
        { title: "Twins Study", authors: "Jonsson et al.", year: 2021, tier: 1 },
      ],
    };

    // Case A: enriched_text (where occurrence 1 was already removed from prose)
    const enrichedText = "Only the second claim was verified [1].";
    const renderedEnriched = sidebar.formatMessageContent(enrichedText, metadata);

    assert.ok(renderedEnriched.includes('data-citation-idx="1"'));
    assert.ok(renderedEnriched.includes('data-citation-occ="2"'), "Should attach canonical occurrence 2 to pill");
    assert.ok(renderedEnriched.includes("Support probability: 0.92"), "Tooltip should show surviving occurrence probability");

    // Case B: showEvidencePopover with this pill resolves canonical occurrence 2
    sidebar.closeEvidencePopover();
    const pill = createMockElement("span");
    pill.setAttribute("data-citation-occ", "2");
    sidebar.showEvidencePopover(pill, metadata.citations[0]);
    const popover = env.document.body.querySelector(".evidence-popover");
    assert.ok(popover, "Evidence popover should render");
    const badge = popover.querySelector(".evidence-support-badge.high");
    assert.ok(badge, "High support badge should be rendered for canonical occurrence 2");
    assert.strictEqual(badge.textContent, "✓ Support Probability: 0.92");
    const inspBtn = popover.querySelector(".popover-inspect-claim-btn");
    assert.ok(inspBtn, "Inspect button should render in footer");
    assert.strictEqual(inspBtn.textContent, "Inspect Claim");
    assert.ok(inspBtn.querySelector(".claims-inspector-icon"), "Shield icon SVG must exist");
    assert.strictEqual(inspBtn.querySelector(".claims-inspector-label")?.textContent, "Inspect Claim");
    sidebar.closeEvidencePopover();
  });

  test("formatMessageContent: handles raw unpruned text fallback and canonical data-citation-occ", () => {
    const metadata = {
      citations: [
        {
          index: 1,
          title: "Twins Study",
          authors: "Jonsson et al.",
          year: 2021,
          section: "Methods",
          occurrences: [
            { occurrence: 1, survived: false, support_probability: 0.20 },
            { occurrence: 2, survived: true, support_probability: 0.92 },
          ],
        },
      ],
      references: [
        { title: "Twins Study", authors: "Jonsson et al.", year: 2021, tier: 1 },
      ],
    };

    // Raw unpruned text containing both occurrences in text
    const rawText = "First ungrounded claim [1]. Second verified claim [1].";
    const renderedRaw = sidebar.formatMessageContent(rawText, metadata);

    // First [1] must NOT have a citation pill
    assert.ok(!renderedRaw.includes("First ungrounded claim <span"), "First ungrounded claim must not have citation pill");
    // Second [1] must have a citation pill with canonical occ 2
    assert.ok(renderedRaw.includes('data-citation-idx="1"'));
    assert.ok(renderedRaw.includes('data-citation-occ="2"'), "Surviving occurrence must have canonical occ 2");
    assert.ok(renderedRaw.includes("Support probability: 0.92"));

    // Verify only ONE pill is rendered total
    const pillMatches = renderedRaw.match(/class="citation-pill"/g) || [];
    assert.strictEqual(pillMatches.length, 1, "Only the surviving occurrence should be rendered as a pill");
  });

  test("formatMessageContent: deduplicates repeated numbers within the same bracket token", () => {
    const metadata = {
      citations: [
        {
          index: 1,
          title: "Paper A",
          authors: "Author A",
          year: 2021,
          support_probability: 0.85,
        },
      ],
    };

    const text = "Duplicate citation in token [1, 1].";
    const rendered = sidebar.formatMessageContent(text, metadata);

    const pillMatches = rendered.match(/data-citation-idx="1"/g) || [];
    assert.strictEqual(pillMatches.length, 1, "Token [1, 1] must only render one citation pill for index 1");
  });

  test("formatMessageContent: strips lingering citation tokens when citations is empty and citation_verification is present", () => {
    const metadata = {
      citations: [],
      citation_verification: {
        model: "inception/mercury-decide:free",
        summary: { batch_size: 1, kept: 0, demoted: 1 },
      },
    };

    const text = "Claim that failed verification [1].";
    const rendered = sidebar.formatMessageContent(text, metadata);
    assert.ok(!rendered.includes("[1]"), "Bracket [1] should be stripped when citation verification demoted all citations");
    assert.ok(rendered.includes("Claim that failed verification."), "Prose should be preserved");
  });

  test("finalizeChatStream: updates rawText with streamEnrichedText and verifies copy / citation toggle parity", () => {
    const wrapper = createMockElement("div");
    wrapper.className = "message-wrapper assistant";
    const bubble = createMockElement("div");
    bubble.className = "message-bubble";
    wrapper.appendChild(bubble);

    const actionsDiv = createMockElement("div");
    actionsDiv.className = "message-actions";
    const actionsLeft = createMockElement("div");
    actionsLeft.className = "message-actions-left";
    actionsDiv.appendChild(actionsLeft);
    wrapper.appendChild(actionsDiv);

    env.document.getElementById("chat-messages").appendChild(wrapper);

    const rawStreamingText = "Raw streaming text with unverified citation [1].";
    const verifiedEnrichedText = "Clean verified text without unverified citation.\n\n# Cited Sources\n- **Jonsson (2021)**. *Twins Study*.";

    const streamCtx = {
      assistantBubble: bubble,
      currentResponseText: rawStreamingText,
      streamEnrichedText: verifiedEnrichedText,
      streamCitations: [],
      streamReferences: [
        { title: "Twins Study", authors: "Jonsson", year: 2021, tier: 1 },
      ],
      streamCitationVerification: { model: "inception/mercury-decide:free" },
      streamModel: "google/gemini-2.5-flash",
      streamUsage: { prompt_tokens: 100, candidates_tokens: 50, total_tokens: 150 },
      streamFinishReason: "stop",
      streamEventId: "evt-final-test",
      streamInvocationId: "inv-final-test",
      stepsBubble: null,
      liveSteps: [],
      payloadItems: [],
      requestStartTime: Date.now() - 1000,
      session: { messages: [] },
    };

    sidebar.finalizeChatStream(streamCtx, false);

    // 1. Bubble raw text and currentResponseText should match streamEnrichedText
    assert.strictEqual(streamCtx.currentResponseText, verifiedEnrichedText, "streamCtx.currentResponseText must be updated to streamEnrichedText");
    assert.strictEqual(bubble._rawText, verifiedEnrichedText, "bubble._rawText must store verifiedEnrichedText");
    assert.ok(bubble.innerHTML.includes("Clean verified text"), "Rendered innerHTML must reflect verified text");
    assert.ok(!bubble.innerHTML.includes("[1]"), "Lingering [1] should be stripped");

    // 2. Session messages must store verifiedEnrichedText
    assert.strictEqual(streamCtx.session.messages.length, 1);
    assert.strictEqual(streamCtx.session.messages[0].text, verifiedEnrichedText);

    // 3. stripCitationsFromText preserves clean prose for copy-to-clipboard
    const copiedCleanText = sidebar.stripCitationsFromText(bubble._rawText);
    assert.strictEqual(copiedCleanText, "Clean verified text without unverified citation.");

    // 4. Citation toggle functionality
    assert.ok(sidebar.hasMessageCitations(bubble._rawText, bubble._metadata));
    sidebar.ensureCitationToggleBtn(wrapper);
    const toggleBtn = wrapper.querySelector(".citation-toggle-btn");
    assert.ok(toggleBtn, "Citation toggle button should be present");

    // Toggle off: citations hidden
    toggleBtn.dispatchEvent("click");
    assert.ok(wrapper.classList.contains("citations-hidden"));
    assert.ok(toggleBtn.classList.contains("muted"));

    // Toggle on: citations restored
    toggleBtn.dispatchEvent("click");
    assert.strictEqual(wrapper.classList.contains("citations-hidden"), false);
    assert.strictEqual(toggleBtn.classList.contains("muted"), false);

    wrapper.remove();
  });

  // 27. buildClaimsInspectorData: passes session_id and handles sentence_attribution
  test("buildClaimsInspectorData: passes session_id and handles sentence_attribution", () => {
    const metaWithSid = {
      sessionId: "sess_custom_123",
      invocationId: "inv_turn_456",
      citation_verification: {
        model: "inception/mercury-decide:free",
        assessments: [
          {
            chunk_index: 1,
            occurrence: 1,
            claim: "Sentence level claim A",
            source_text: "Passage containing supporting evidence.",
            support_probability: 0.92,
            verdict: "KEPT",
            sentence_attribution: {
              status: "ok",
              supporting_indices: [1],
              spans: ["Passage containing supporting evidence."],
              unsupported_aspects: "",
              model: "nvidia/nemotron-3.5-lightning:free",
            },
          },
        ],
      },
    };

    const data = sidebar.buildClaimsInspectorData(metaWithSid);
    assert.strictEqual(data.sessionId, "sess_custom_123");
    assert.strictEqual(data.invocationId, "inv_turn_456");
    assert.strictEqual(data.assessments.length, 1);
    assert.ok(data.assessments[0].sentence_attribution, "sentence_attribution must be preserved");
    assert.strictEqual(data.assessments[0].sentence_attribution.support_level, undefined, "support_level must not be present");
    assert.deepStrictEqual(data.assessments[0].sentence_attribution.supporting_indices, [1]);

    // Test fallback from currentSessionId when meta.sessionId is omitted
    sidebar.setCurrentSessionId?.("sess_active_789");
    const metaNoSid = {
      invocation_id: "inv_999",
      citation_verification: {
        assessments: [
          {
            chunk_index: 1,
            occurrence: 1,
            claim: "Claim without sid",
            source_text: "Passage",
            support_probability: 0.88,
          },
        ],
      },
    };
    const dataActive = sidebar.buildClaimsInspectorData(metaNoSid);
    assert.strictEqual(dataActive.sessionId, "sess_active_789");
    assert.strictEqual(dataActive.invocationId, "inv_999");

    // Test nested invocation_id in citation_verification
    const metaVerInv = {
      citation_verification: {
        invocation_id: "inv_nested_ver_42",
        assessments: [],
      },
    };
    const dataVerInv = sidebar.buildClaimsInspectorData(metaVerInv);
    assert.strictEqual(dataVerInv.invocationId, "inv_nested_ver_42", "Must resolve invocation_id from citation_verification");

    // Test citation occurrence fallback preserves sentence_attribution
    const metaCitationOcc = {
      sessionId: "sess_occ_1",
      citations: [
        {
          index: 1,
          claim: "Citation claim",
          occurrences: [
            {
              occurrence: 1,
              support_probability: 0.85,
              sentence_attribution: {
                status: "ok",
                supporting_indices: [2],
                unsupported_aspects: "missing date",
              },
            },
          ],
        },
      ],
    };
    const dataOcc = sidebar.buildClaimsInspectorData(metaCitationOcc);
    assert.strictEqual(dataOcc.sessionId, "sess_occ_1");
    assert.strictEqual(dataOcc.assessments.length, 1);
    assert.strictEqual(dataOcc.assessments[0].sentence_attribution.support_level, undefined);
    assert.deepStrictEqual(dataOcc.assessments[0].sentence_attribution.supporting_indices, [2]);
    assert.strictEqual(dataOcc.assessments[0].sentence_attribution.unsupported_aspects, "missing date");
  });

  // 28. buildHighlightedPassage: prose span wrapping
  test("buildHighlightedPassage: wraps supporting prose spans in sentence-attr-highlight", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const sourceText = "Deep learning architectures have evolved rapidly. Attention mechanisms enable effective sequence modeling. Residual connections mitigate gradient vanishing.";
    const spans = [
      "Deep learning architectures have evolved rapidly.",
      "Attention mechanisms enable effective sequence modeling.",
      "Residual connections mitigate gradient vanishing.",
    ];
    // Span index 2 (1-based: spanNum 2) is supporting
    const highlighted = claims.buildHighlightedPassage(sourceText, spans, [2]);

    assert.ok(
      highlighted.includes('<span class="sentence-attr-highlight">Attention mechanisms enable effective sequence modeling.</span>'),
      "Supporting span must be wrapped in sentence-attr-highlight"
    );
    assert.ok(
      highlighted.startsWith("Deep learning architectures have evolved rapidly. "),
      "Unsupporting span 1 must not be wrapped"
    );
    assert.ok(
      highlighted.endsWith(" Residual connections mitigate gradient vanishing."),
      "Unsupporting span 3 must not be wrapped"
    );
  });

  // 29. buildHighlightedPassage: table row highlighting marker
  test("buildHighlightedPassage: injects data-attr-highlight-tr marker into table row spans", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const tableText = [
      "| Model | Accuracy | F1 |",
      "|---|---|---|",
      "| Baseline | 76.2% | 0.74 |",
      "| Proposed | 84.9% | 0.83 |",
    ].join("\n");

    const spans = [
      "| Baseline | 76.2% | 0.74 |",
      "| Proposed | 84.9% | 0.83 |",
    ];

    // Span 2 (Proposed) is supporting
    const highlighted = claims.buildHighlightedPassage(tableText, spans, [2]);

    assert.ok(
      highlighted.includes('| <span data-attr-highlight-tr="true"></span>Proposed | 84.9% | 0.83 |'),
      "Supporting table row must contain data-attr-highlight-tr marker"
    );
    assert.ok(
      !highlighted.includes('<span class="sentence-attr-highlight">| Proposed'),
      "Table row must NOT be wrapped in generic inline span"
    );
    assert.ok(
      highlighted.includes("| Baseline | 76.2% | 0.74 |"),
      "Non-supporting row must remain unchanged without marker"
    );
  });

  // 30. buildHighlightedPassage: empty, null, and missing spans fallback
  test("buildHighlightedPassage: handles empty, null, and missing spans without duplicating text or misaligning cursor", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const sourceText = "Sentence one. Sentence two. Sentence three.";

    // A. Empty / null fallbacks
    assert.strictEqual(claims.buildHighlightedPassage("", ["Span"], [1]), "");
    assert.strictEqual(claims.buildHighlightedPassage(sourceText, [], [1]), sourceText);
    assert.strictEqual(claims.buildHighlightedPassage(sourceText, null, [1]), sourceText);
    assert.strictEqual(claims.buildHighlightedPassage(null, ["Span"], [1]), "");

    // B. Missing span (idx === -1) between valid spans
    const spansWithMissing = [
      "Sentence one.",
      "Sentence phantom that does not exist in source text.",
      "Sentence three.",
    ];
    // Supporting spans 1 and 3 (spanNum 1 and 3)
    const result = claims.buildHighlightedPassage(sourceText, spansWithMissing, [1, 3]);

    assert.ok(
      result.includes('<span class="sentence-attr-highlight">Sentence one.</span>'),
      "First span must be highlighted"
    );
    assert.ok(
      result.includes(" Sentence two. "),
      "Middle unmentioned sentence must be preserved verbatim once"
    );
    assert.ok(
      result.includes('<span class="sentence-attr-highlight">Sentence three.</span>'),
      "Third span must be highlighted despite missing intermediate span"
    );
    assert.ok(
      !result.includes("phantom"),
      "Phantom missing span must not be injected into output"
    );
    // Crucial: ensure Sentence two is not duplicated
    const countSentenceTwo = (result.match(/Sentence two\./g) || []).length;
    assert.strictEqual(countSentenceTwo, 1, "Sentence two must appear exactly once (no duplication)");
  });

  // 31. renderRichContent: isBlock produces table rows with sentence-attr-highlight
  test("renderRichContent: produces table rows with sentence-attr-highlight when isBlock is true", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const tableText = [
      "| Model | Score |",
      "|---|---|",
      "| Baseline | 70% |",
      "| Proposed | 85% |",
    ].join("\n");

    const spans = [
      "| Baseline | 70% |",
      "| Proposed | 85% |",
    ];

    // Highlight row 2
    const highlightedMd = claims.buildHighlightedPassage(tableText, spans, [2]);
    assert.ok(highlightedMd.includes('data-attr-highlight-tr="true"'));

    // Render with isBlock = true
    const html = claims.renderRichContent(highlightedMd, true);
    assert.ok(html.includes("<table"), "Output must contain <table> element");
    assert.ok(html.includes("<tr"), "Output must contain <tr> elements");

    // Mount to DOM element and execute closest('tr') post-processing as done in updatePassageDisplay
    const passageBox = createMockElement("div");
    passageBox.innerHTML = html;

    passageBox.querySelectorAll("span[data-attr-highlight-tr]").forEach((marker) => {
      const trEl = marker.closest("tr");
      if (trEl) trEl.classList.add("sentence-attr-highlight");
      marker.remove();
    });

    const trs = passageBox.querySelectorAll("tr");
    assert.strictEqual(trs.length, 3, "Expected 1 header tr + 2 data trs");

    // tr 0: header, tr 1: Baseline (not highlighted), tr 2: Proposed (highlighted)
    assert.strictEqual(trs[0].classList.contains("sentence-attr-highlight"), false);
    assert.strictEqual(trs[1].classList.contains("sentence-attr-highlight"), false);
    assert.strictEqual(trs[2].classList.contains("sentence-attr-highlight"), true, "Target row must have sentence-attr-highlight class");

    // Marker span must have been removed
    const remainingMarkers = passageBox.querySelectorAll("span[data-attr-highlight-tr]");
    assert.strictEqual(remainingMarkers.length, 0, "All data-attr-highlight-tr markers must be cleaned up");
  });

  // 32. sentence_attribution: formatAttributionNoteHtml renders error, supporting, and unsupported notes
  test("sentence_attribution: formatAttributionNoteHtml renders distinct structures without support_level", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");

    function renderNote(item) {
      const noteWrap = createMockElement("div");
      noteWrap.className = "sentence-attr-note-wrap";
      const attr = item.sentence_attribution;
      if (!attr || item._showSentenceAttribution === false) {
        noteWrap.style.display = "none";
        return noteWrap;
      }
      noteWrap.style.display = "block";
      noteWrap.innerHTML = claims.formatAttributionNoteHtml(attr);
      return noteWrap;
    }

    // A: Error status
    const itemError = {
      claim: "Testing error",
      sentence_attribution: {
        status: "error",
        error: "OpenRouter rate limit reached",
        supporting_indices: [],
      },
      _showSentenceAttribution: true,
    };
    const wrapError = renderNote(itemError);
    const errEl = wrapError.querySelector(".sentence-attr-note.error");
    assert.ok(errEl, "Must render .sentence-attr-note.error");
    assert.ok(errEl.textContent.includes("⚠️ Attribution Error: OpenRouter rate limit reached"));
    assert.ok(!wrapError.textContent.includes("No direct supporting sentences"));

    // B: Supporting sentences > 0, fully substantiated
    const itemFull = {
      claim: "Accuracy is 95%",
      sentence_attribution: {
        status: "ok",
        supporting_indices: [1, 2],
        unsupported_aspects: "",
      },
      _showSentenceAttribution: true,
    };
    const wrapFull = renderNote(itemFull);
    const fullEl = wrapFull.querySelector(".sentence-attr-note.full");
    assert.ok(fullEl, "Must render .sentence-attr-note.full");
    assert.ok(fullEl.textContent.includes("🎯 2 supporting sentences highlighted above"));
    assert.strictEqual(wrapFull.querySelector(".sentence-attr-missing"), null);

    // C: Supporting sentences > 0, partial (unsupported aspects present)
    const itemPartial = {
      claim: "Concentration is 20 uM at 37C",
      sentence_attribution: {
        status: "ok",
        supporting_indices: [1],
        unsupported_aspects: "temperature 37C is not mentioned",
      },
      _showSentenceAttribution: true,
    };
    const wrapPartial = renderNote(itemPartial);
    const partEl = wrapPartial.querySelector(".sentence-attr-note.partial");
    assert.ok(partEl, "Must render .sentence-attr-note.partial");
    assert.ok(partEl.textContent.includes("🎯 1 supporting sentence highlighted above"));
    const missingEl = wrapPartial.querySelector(".sentence-attr-missing");
    assert.ok(missingEl, "Must render .sentence-attr-missing");
    assert.ok(missingEl.innerHTML.includes("<strong>Not found in this passage:</strong>"));
    assert.ok(missingEl.textContent.includes("temperature 37C is not mentioned"));

    // D: Supporting sentences === 0, missing explanation present
    const itemNone = {
      claim: "Model uses Pepke et al ODE solver",
      sentence_attribution: {
        status: "ok",
        supporting_indices: [],
        unsupported_aspects: "Passage discusses general kinetics but does not name Pepke et al.",
      },
      _showSentenceAttribution: true,
    };
    const wrapNone = renderNote(itemNone);
    const noneEl = wrapNone.querySelector(".sentence-attr-note.none");
    assert.ok(noneEl, "Must render .sentence-attr-note.none");
    assert.ok(noneEl.textContent.includes("❌ No direct supporting sentences found in this passage"));
    const noneMissingEl = wrapNone.querySelector(".sentence-attr-missing");
    assert.ok(noneMissingEl, "Must render .sentence-attr-missing");
    assert.ok(noneMissingEl.innerHTML.includes("<strong>Missing from passage:</strong>"));
    assert.ok(noneMissingEl.textContent.includes("Passage discusses general kinetics"));
  });

  // 33. claims.js: getSidebarWindow resolution and syncSentenceAttribution
  test("claims.js: getSidebarWindow and syncSentenceAttribution update DOM and sessions", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");

    const mockBubble = createMockElement("div");
    mockBubble.className = "message-bubble";
    mockBubble._metadata = {
      turn_cost_usd: 0.005,
      usage: { prompt_tokens: 500, candidates_tokens: 100, total_tokens: 600, cost_usd: 0.005 },
      citation_verification: {
        assessments: [
          {
            chunk_index: 1,
            occurrence: 1,
            claim: "Claim A",
            source_text: "Passage text",
            sentence_attribution: null,
          },
        ],
      },
    };

    const mockDoc = {
      querySelectorAll: (sel) => {
        if (sel === ".message-bubble") return [mockBubble];
        return [];
      },
    };

    const mockSession = {
      id: "sess_test",
      messages: [
        {
          role: "assistant",
          citation_verification: {
            assessments: [
              {
                chunk_index: 1,
                occurrence: 1,
                claim: "Claim A",
                source_text: "Passage text",
                sentence_attribution: null,
              },
            ],
          },
        },
      ],
    };

    let openedInReader = null;
    let selectedInLibrary = null;

    const mockSidebarWindow = {
      document: mockDoc,
      sessions: [mockSession],
      openItemInReader: (key, section) => { openedInReader = { key, section }; },
      selectItemInLibrary: (key) => { selectedInLibrary = key; },
      closed: false,
    };

    // Update window.Zotero mock for test
    const origZot = global.Zotero;
    const origWinZot = typeof window !== "undefined" ? window.Zotero : undefined;
    const mockZot = {
      Zocrates: {
        _sidebarWindow: mockSidebarWindow,
      },
    };
    global.Zotero = mockZot;
    if (typeof window !== "undefined") window.Zotero = mockZot;

    try {
      const resolvedWin = claims.getSidebarWindow();
      assert.strictEqual(resolvedWin, mockSidebarWindow, "Must resolve sidebar window from Zotero.Zocrates._sidebarWindow");

      // Test reader and library methods on resolved window
      resolvedWin.openItemInReader("ATT123", "Introduction");
      assert.deepStrictEqual(openedInReader, { key: "ATT123", section: "Introduction" });
      resolvedWin.selectItemInLibrary("ITEM456");
      assert.strictEqual(selectedInLibrary, "ITEM456");

      // Test syncSentenceAttribution updates bubble._metadata and session message
      const targetItem = {
        chunk_index: 1,
        occurrence: 1,
        claim: "Claim A",
        source_text: "Passage text",
      };
      const attrResult = {
        status: "ok",
        supporting_indices: [1],
        spans: ["Passage text"],
        unsupported_aspects: "",
        model: "nvidia/nemotron-3.5-lightning:free",
        latency_ms: 120,
        usage: { prompt_tokens: 100, completion_tokens: 25, total_tokens: 125 },
        cost_usd: 0.00015,
      };

      claims.syncSentenceAttribution(targetItem, attrResult);

      // Verify item updated
      assert.strictEqual(targetItem.sentence_attribution, attrResult);

      // Verify bubble._metadata updated
      const bubbleAssessment = mockBubble._metadata.citation_verification.assessments[0];
      assert.strictEqual(bubbleAssessment.sentence_attribution, attrResult, "bubble assessment must have sentence_attribution");
      assert.strictEqual(mockBubble._metadata.turn_cost_usd, 0.00515);
      assert.strictEqual(mockBubble._metadata.usage.prompt_tokens, 500);
      assert.strictEqual(mockBubble._metadata.usage.candidates_tokens, 100);
      assert.strictEqual(mockBubble._metadata.usage.total_tokens, 725);
      assert.strictEqual(mockBubble._metadata.usage.cost_usd, 0.00515);

      // Verify _syncedCost and _syncedTotalTokens tracked
      assert.strictEqual(bubbleAssessment._syncedCost, 0.00015);
      assert.strictEqual(bubbleAssessment._syncedTotalTokens, 125);

      // Idempotency: re-syncing with identical result does NOT double-increment
      claims.syncSentenceAttribution(targetItem, attrResult);
      assert.strictEqual(mockBubble._metadata.turn_cost_usd, 0.00515, "Re-sync must not double-count cost");
      assert.strictEqual(mockBubble._metadata.usage.total_tokens, 725, "Re-sync must not double-count tokens");

      // Verify mockSession message updated
      const sessAssessment = mockSession.messages[0].citation_verification.assessments[0];
      assert.strictEqual(sessAssessment.sentence_attribution, attrResult, "session message assessment must have sentence_attribution");
    } finally {
      global.Zotero = origZot;
      if (typeof window !== "undefined") window.Zotero = origWinZot;
    }
  });

  // 34. claims.js: updateAttributionHeaderStats calculation and DOM updates
  test("claims.js: updateAttributionHeaderStats calculation and DOM updates", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    let badge = document.getElementById("badge-attr-cost");
    if (!badge) {
      badge = createMockElement("span");
      badge.id = "badge-attr-cost";
      document.body.appendChild(badge);
    }

    // 1. When count === 0 or assessments empty -> display none
    claims.updateClaimsData({
      assessments: [
        { claim: "Claim 1", sentence_attribution: null },
      ],
    });
    assert.strictEqual(badge.style.display, "none", "updateClaimsData must auto-refresh header stats");

    // 1b. When status !== 'ok' even if supporting_indices exists -> display none
    claims.updateClaimsData({
      assessments: [
        {
          claim: "Claim 1",
          sentence_attribution: {
            status: "error",
            supporting_indices: [1],
            cost_usd: 0.0001,
            usage: { total_tokens: 100 },
          },
        },
      ],
    });
    assert.strictEqual(badge.style.display, "none", "Non-ok status must not be counted even with supporting_indices");

    // 2. When count > 0 and free (cost_usd === 0)
    claims.updateClaimsData({
      assessments: [
        {
          claim: "Claim 1",
          sentence_attribution: {
            status: "ok",
            cost_usd: 0.0,
            usage: { prompt_tokens: 150, completion_tokens: 50, total_tokens: 200 },
          },
        },
      ],
    });
    claims.updateAttributionHeaderStats();
    assert.strictEqual(badge.style.display, "inline-flex");
    assert.ok(badge.textContent.includes("200 tokens"));
    assert.ok(badge.textContent.includes("(Free)"));
    assert.ok(badge.title.includes("Sentence Attribution: 1 evaluated"));
    assert.ok(badge.title.includes("Exact Cost: $0.000000"));

    // 3. When count > 0 and cost_usd > 0
    claims.updateClaimsData({
      assessments: [
        {
          claim: "Claim 1",
          sentence_attribution: {
            status: "ok",
            cost_usd: 0.00012,
            usage: { prompt_tokens: 200, completion_tokens: 40, total_tokens: 240 },
          },
        },
        {
          claim: "Claim 2",
          sentence_attribution: {
            status: "ok",
            cost_usd: 0.00018,
            usage: { prompt_tokens: 300, completion_tokens: 60, total_tokens: 360 },
          },
        },
      ],
    });
    claims.updateAttributionHeaderStats();
    assert.strictEqual(badge.style.display, "inline-flex");
    assert.ok(badge.textContent.includes("600 tokens"));
    assert.ok(badge.textContent.includes("$"));
    assert.ok(badge.title.includes("Sentence Attribution: 2 evaluated"));
    assert.ok(badge.title.includes("Tokens: 600"));
    assert.ok(badge.title.includes("Exact Cost: $0.000300"));
  });

  // 35. sidebar.js: openMessageInfoModal renders sentence attribution row
  test("sidebar.js: openMessageInfoModal renders sentence attribution token count and cost row", () => {
    // 1. With completed sentence attribution and cost > 0
    const metaWithCost = {
      role: "assistant",
      author: "Zocrates",
      text: "Synthesized text [1].",
      citation_verification: {
        provider: "openrouter",
        model: "inception/mercury-decide",
        threshold: 0.60,
        summary: { batch_size: 1, kept: 1, demoted: 0, fail_open: 0, mean_support: 0.85 },
        assessments: [
          {
            claim: "Claim A.",
            support_probability: 0.85,
            verdict: "KEPT",
            sentence_attribution: {
              status: "ok",
              cost_usd: 0.00015,
              usage: { prompt_tokens: 100, completion_tokens: 25, total_tokens: 125 },
            },
          },
        ],
      },
    };

    try {
      sidebar.openMessageInfoModal(metaWithCost);
      const overlay = document.querySelector(".info-modal-overlay");
      assert.ok(overlay, "Modal overlay must exist");
      const citRow = overlay.querySelector(".citation-support-row");
      assert.ok(citRow, "Citation Support row must exist");
      const saBox = citRow.querySelector(".citation-support-attribution");
      assert.ok(saBox, "Sentence attribution row must exist");
      assert.strictEqual(saBox.textContent, "Sentence Attribution: 1 evaluated (125 tokens • $0.00015)");
    } finally {
      const leftover = document.querySelector(".info-modal-overlay");
      if (leftover) leftover.remove();
    }

    // 2. With completed sentence attribution and cost === 0 (Free)
    const metaFree = {
      role: "assistant",
      author: "Zocrates",
      text: "Synthesized text [1].",
      citation_verification: {
        provider: "openrouter",
        model: "inception/mercury-decide",
        threshold: 0.60,
        summary: { batch_size: 1, kept: 1, demoted: 0, fail_open: 0, mean_support: 0.85 },
        assessments: [
          {
            claim: "Claim A.",
            support_probability: 0.85,
            verdict: "KEPT",
            sentence_attribution: {
              status: "ok",
              cost_usd: 0.0,
              usage: { prompt_tokens: 80, completion_tokens: 20, total_tokens: 100 },
            },
          },
        ],
      },
    };

    try {
      sidebar.openMessageInfoModal(metaFree);
      const overlay = document.querySelector(".info-modal-overlay");
      const citRow = overlay.querySelector(".citation-support-row");
      const saBox = citRow.querySelector(".citation-support-attribution");
      assert.ok(saBox, "Sentence attribution row must exist for free attribution");
      assert.strictEqual(saBox.textContent, "Sentence Attribution: 1 evaluated (100 tokens • Free)");
    } finally {
      const leftover = document.querySelector(".info-modal-overlay");
      if (leftover) leftover.remove();
    }

    // 3. Without sentence attribution -> row should NOT exist
    const metaNoSa = {
      role: "assistant",
      author: "Zocrates",
      text: "Synthesized text [1].",
      citation_verification: {
        provider: "openrouter",
        model: "inception/mercury-decide",
        threshold: 0.60,
        summary: { batch_size: 1, kept: 1, demoted: 0, fail_open: 0, mean_support: 0.85 },
        assessments: [
          {
            claim: "Claim A.",
            support_probability: 0.85,
            verdict: "KEPT",
          },
        ],
      },
    };

    try {
      sidebar.openMessageInfoModal(metaNoSa);
      const overlay = document.querySelector(".info-modal-overlay");
      const citRow = overlay.querySelector(".citation-support-row");
      const saBox = citRow.querySelector(".citation-support-attribution");
      assert.strictEqual(saBox, null, "Sentence attribution row must not exist when no assessments have sentence attribution");
    } finally {
      const leftover = document.querySelector(".info-modal-overlay");
      if (leftover) leftover.remove();
    }
  });

  // 36. openClaimsInspectorWindow: passes target options into payload and delegates to window methods
  test("openClaimsInspectorWindow: passes target options into payload and delegates to window methods", () => {
    let capturedPayload = null;
    let highlightCalls = [];
    let updateCalls = [];

    const mockWin = {
      updateClaimsData: (p) => { updateCalls.push(p); },
      highlightAndScrollToClaim: (chunkIdx, occ, claimIdx) => { highlightCalls.push({ chunkIdx, occ, claimIdx }); },
      focus: () => {},
    };

    const origTop = window.top;
    try {
      window.top = {
        openDialog: (url, name, features, payload) => {
          capturedPayload = payload;
          return mockWin;
        },
      };

      const sampleMeta = {
        citation_verification: {
          assessments: [
            { chunk_index: 2, occurrence: 3, claim: "Test Claim Deep Link" },
          ],
        },
      };

      const options = { targetChunkIndex: 2, targetOccurrence: 3, targetClaimIndex: 1 };
      sidebar.openClaimsInspectorWindow(sampleMeta, options);

      assert.ok(capturedPayload, "Payload must be passed to openDialog");
      assert.strictEqual(capturedPayload.targetChunkIndex, 2, "targetChunkIndex must be passed in payload");
      assert.strictEqual(capturedPayload.targetOccurrence, 3, "targetOccurrence must be passed in payload");
      assert.strictEqual(capturedPayload.targetClaimIndex, 1, "targetClaimIndex must be passed in payload");

      assert.strictEqual(updateCalls.length, 1, "updateClaimsData should be called on existing/opened window");
      assert.strictEqual(updateCalls[0], capturedPayload);
      assert.strictEqual(highlightCalls.length, 1, "highlightAndScrollToClaim should be called with target options");
      assert.strictEqual(highlightCalls[0].chunkIdx, 2);
      assert.strictEqual(highlightCalls[0].occ, 3);
    } finally {
      window.top = origTop;
    }
  });

  // 37. claims.js: highlightAndScrollToClaim resets filters and applies pulse class
  test("claims.js: highlightAndScrollToClaim resets filters and applies pulse class", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");

    // Set up mock DOM elements required by claims.js
    let tbody = document.getElementById("claims-tbody");
    if (!tbody) {
      tbody = createMockElement("tbody");
      tbody.id = "claims-tbody";
      document.body.appendChild(tbody);
    }

    let filterVerified = createMockElement("div");
    filterVerified.className = "filter-tab";
    filterVerified.setAttribute("data-filter", "KEPT");
    document.body.appendChild(filterVerified);

    let filterAll = createMockElement("div");
    filterAll.className = "filter-tab active";
    filterAll.setAttribute("data-filter", "all");
    document.body.appendChild(filterAll);

    let paperSelect = document.getElementById("claims-paper-filter");
    if (!paperSelect) {
      paperSelect = createMockElement("select");
      paperSelect.id = "claims-paper-filter";
      document.body.appendChild(paperSelect);
    }

    claims.setupEventListeners();

    const testClaimsData = {
      threshold: 0.60,
      assessments: [
        {
          _originalIndex: 1,
          chunk_index: 1,
          occurrence: 1,
          claim: "Verified claim",
          verdict: "KEPT",
          support_probability: 0.90,
        },
        {
          _originalIndex: 2,
          chunk_index: 2,
          occurrence: 1,
          claim: "Demoted claim to find",
          verdict: "DEMOTED",
          support_probability: 0.20,
        },
      ],
    };

    claims.updateClaimsData(testClaimsData);

    // Initial table has both rows
    let row2 = document.getElementById("claim-row-2-1");
    assert.ok(row2, "Row 2-1 should initially exist");
    assert.strictEqual(row2.getAttribute("data-chunk-index"), "2");
    assert.strictEqual(row2.getAttribute("data-occurrence"), "1");

    // Switch filter to 'KEPT' (verified), which hides row 2-1
    filterAll.classList.remove("active");
    filterVerified.classList.add("active");
    filterVerified.dispatchEvent("click");

    // Row 2-1 should now be absent from DOM because it's DEMOTED
    row2 = document.getElementById("claim-row-2-1");
    assert.strictEqual(row2, null, "Row 2-1 must be hidden when verified filter is active");

    // Call highlightAndScrollToClaim(2, 1)
    const targetRow = claims.highlightAndScrollToClaim(2, 1);
    assert.ok(targetRow, "highlightAndScrollToClaim must locate and return target row after resetting filters");
    assert.strictEqual(targetRow.id, "claim-row-2-1");
    assert.ok(targetRow.classList.contains("highlight-pulse"), "Target row must receive highlight-pulse class");
    assert.ok(targetRow._scrolledIntoView, "Target row must be scrolled into view");
    assert.ok(filterAll.classList.contains("active"), "Status filter must be reset to 'all'");
  });

  // 38. showEvidencePopover: renders clickable support badge with ↗ and deep-link payload
  test("showEvidencePopover: renders clickable support badge with ↗ and deep-link payload", () => {
    sidebar.closeEvidencePopover();

    const pill = createMockElement("span");
    pill.className = "citation-pill";
    pill.setAttribute("data-citation-occ", "2");

    const wrapper = createMockElement("div");
    wrapper.className = "message-wrapper";
    wrapper._metadata = {
      citation_verification: {
        assessments: [
          { chunk_index: 1, occurrence: 2, claim: "Deep linked claim", support_probability: 0.88 },
        ],
      },
    };
    wrapper.appendChild(pill);
    document.body.appendChild(wrapper);

    const citation = {
      index: 1,
      title: "Attention Is All You Need",
      support_probability: 0.88,
      quote: "Transformer model architecture.",
      section: "Introduction",
    };

    let openedMeta = null;
    let openedOptions = null;
    const origOpen = window.openClaimsInspectorWindow;
    window.openClaimsInspectorWindow = (meta, options) => {
      openedMeta = meta;
      openedOptions = options;
    };

    try {
      sidebar.showEvidencePopover(pill, citation);
      const popover = document.body.querySelector(".evidence-popover");
      assert.ok(popover, "Evidence popover must be rendered");

      const badge = popover.querySelector(".evidence-support-badge.high");
      assert.ok(badge, "Support badge must be created");
      assert.strictEqual(badge.textContent, "✓ Support Probability: 0.88");
      assert.ok(badge.getAttribute("title").includes("Calibrated support probability: 0.88"));

      // Badges row should NOT contain inspect button
      const badgesRow = popover.querySelector(".evidence-popover-badges-row");
      assert.ok(badgesRow, "Badges row must exist");
      assert.strictEqual(badgesRow.querySelector(".popover-inspect-claim-btn"), null, "badgesRow must NOT contain inspect button");
      assert.strictEqual(badgesRow.querySelector(".inspect-claim-badge"), null, "badgesRow must NOT contain inspect claim badge");

      // Footer action buttons
      const footer = popover.querySelector(".evidence-popover-footer");
      assert.ok(footer, "Evidence popover footer must be rendered");
      const inspectBtn = footer.querySelector(".popover-inspect-claim-btn");
      assert.ok(inspectBtn, "Inspect claim button must exist in footer");
      assert.strictEqual(inspectBtn.textContent, "Inspect Claim");
      assert.ok(inspectBtn.querySelector(".claims-inspector-icon"), "Shield icon SVG must exist");
      assert.strictEqual(inspectBtn.querySelector(".claims-inspector-label")?.textContent, "Inspect Claim");
      assert.strictEqual(inspectBtn.getAttribute("title"), "Inspect claim in Claim Verification Inspector");

      // Click inspect button in footer
      inspectBtn.dispatchEvent("click");
      assert.strictEqual(openedOptions?.targetChunkIndex, 1, "Must pass targetChunkIndex = 1");
      assert.strictEqual(openedOptions?.targetOccurrence, 2, "Must pass targetOccurrence = 2");
      assert.strictEqual(document.body.querySelector(".evidence-popover"), null, "Popover must close on inspect button click");
    } finally {
      window.openClaimsInspectorWindow = origOpen;
      sidebar.closeEvidencePopover();
      wrapper.remove();
    }
  });

  // 39. showEvidencePopover: renders inspect-claim-btn in footer when support probability is null
  test("showEvidencePopover: renders inspect-claim-btn in footer when support probability is null", () => {
    sidebar.closeEvidencePopover();

    const pill = createMockElement("span");
    pill.className = "citation-pill";
    pill.setAttribute("data-citation-occ", "1");

    const wrapper = createMockElement("div");
    wrapper.className = "message-wrapper";
    wrapper._metadata = {
      citation_verification: {
        assessments: [],
      },
    };
    wrapper.appendChild(pill);
    document.body.appendChild(wrapper);

    const citation = {
      index: 3,
      title: "Unverified Source Paper",
      support_probability: null,
      quote: "Some quote text without probability.",
      section: "Background",
    };

    let openedMeta = null;
    let openedOptions = null;
    const origOpen = window.openClaimsInspectorWindow;
    window.openClaimsInspectorWindow = (meta, options) => {
      openedMeta = meta;
      openedOptions = options;
    };

    try {
      sidebar.showEvidencePopover(pill, citation);
      const popover = document.body.querySelector(".evidence-popover");
      assert.ok(popover, "Evidence popover must be rendered");

      const highOrLow = popover.querySelector(".evidence-support-badge.high, .evidence-support-badge.low, .evidence-support-badge.moderate");
      assert.strictEqual(highOrLow, null, "No probability badge should be rendered");

      // Badges row should NOT contain inspect button
      const badgesRow = popover.querySelector(".evidence-popover-badges-row");
      assert.ok(badgesRow, "Badges row must be rendered (section badge present)");
      assert.strictEqual(badgesRow.querySelector(".popover-inspect-claim-btn"), null, "badgesRow must NOT contain inspect button");
      assert.strictEqual(badgesRow.querySelector(".inspect-claim-badge"), null, "badgesRow must NOT contain inspect claim badge");

      // Footer action buttons
      const footer = popover.querySelector(".evidence-popover-footer");
      assert.ok(footer, "Evidence popover footer must be rendered");
      const inspectBtn = footer.querySelector(".popover-inspect-claim-btn");
      assert.ok(inspectBtn, "Inspect claim button must be rendered in footer");
      assert.strictEqual(inspectBtn.textContent, "Inspect Claim");
      assert.ok(inspectBtn.querySelector(".claims-inspector-icon"), "Shield icon SVG must exist");
      assert.strictEqual(inspectBtn.querySelector(".claims-inspector-label")?.textContent, "Inspect Claim");

      // Click inspect button in footer
      inspectBtn.dispatchEvent("click");
      assert.strictEqual(openedOptions?.targetChunkIndex, 3, "Must pass targetChunkIndex = 3");
      assert.strictEqual(openedOptions?.targetOccurrence, 1, "Must pass targetOccurrence = 1");
      assert.strictEqual(document.body.querySelector(".evidence-popover"), null, "Popover must close on inspect button click");
    } finally {
      window.openClaimsInspectorWindow = origOpen;
      sidebar.closeEvidencePopover();
      wrapper.remove();
    }
  });

  // 40. showEvidencePopover: renders highlighted spans and attr-active badge when sentence attribution is cached
  test("showEvidencePopover: renders highlighted spans and attr-active badge when sentence attribution is cached", () => {
    sidebar.closeEvidencePopover();

    const pill = createMockElement("span");
    pill.className = "citation-pill";
    pill.setAttribute("data-citation-occ", "1");

    const wrapper = createMockElement("div");
    wrapper.className = "message-wrapper";

    const cachedAttr = {
      status: "ok",
      spans: [
        "First background statement.",
        "Second pivotal supporting finding.",
        "Third concluding remark.",
      ],
      supporting_indices: [2],
    };

    wrapper._metadata = {
      citation_verification: {
        assessments: [
          {
            chunk_index: 1,
            occurrence: 1,
            sentence_attribution: cachedAttr,
          },
        ],
      },
    };
    wrapper.appendChild(pill);
    document.body.appendChild(wrapper);

    const citation = {
      index: 1,
      title: "Attributed Paper",
      quote: "First background statement. Second pivotal supporting finding. Third concluding remark.",
      section: "Results",
      support_probability: 0.95,
    };

    try {
      sidebar.showEvidencePopover(pill, citation);
      const popover = document.body.querySelector(".evidence-popover");
      assert.ok(popover, "Popover must be present");

      // Verify .evidence-support-badge.attr-active badge in badges row
      const attrBadge = popover.querySelector(".evidence-support-badge.attr-active");
      assert.ok(attrBadge, "Attribution active badge must be rendered in badgesRow");
      assert.strictEqual(attrBadge.textContent, "Sentence Attribution");

      // Verify highlighted quote body
      const quoteEl = popover.querySelector(".evidence-popover-quote");
      assert.ok(quoteEl, "Quote element must be present");

      const highlightedSpan = quoteEl.querySelector(".sentence-attr-highlight");
      assert.ok(highlightedSpan, "Supporting sentence must be wrapped in .sentence-attr-highlight");
      assert.strictEqual(highlightedSpan.textContent, "Second pivotal supporting finding.");

      assert.ok(quoteEl.textContent.includes("First background statement."));
      assert.ok(!quoteEl.innerHTML.includes('<span class="sentence-attr-highlight">First background statement.</span>'));
      assert.ok(quoteEl.textContent.includes("Third concluding remark."));
      assert.ok(!quoteEl.innerHTML.includes('<span class="sentence-attr-highlight">Third concluding remark.</span>'));
    } finally {
      sidebar.closeEvidencePopover();
      wrapper.remove();
    }
  });

  // 41. buildClaimsInspectorData: populates has_attachment on constructed rows
  test("buildClaimsInspectorData: populates has_attachment on constructed rows", () => {
    const origWinZot = typeof window !== "undefined" ? window.Zotero : undefined;
    const mockZot = {
      Libraries: { userLibraryID: 1 },
      Items: {
        getByLibraryAndKey: (libId, key) => {
          if (key === "KEY_WITH_PDF") {
            return { id: 101, isAttachment: () => false, getAttachments: () => [201] };
          }
          if (key === "KEY_NO_PDF") {
            return { id: 102, isAttachment: () => false, getAttachments: () => [] };
          }
          if (key === "ATT_DIRECT") {
            return { id: 201, isAttachment: () => true };
          }
          return null;
        },
      },
    };
    if (typeof window !== "undefined") window.Zotero = mockZot;

    try {
      // Branch 1: citation_verification assessments present
      const metaVer = {
        citation_verification: {
          assessments: [
            { chunk_index: 1, occurrence: 1, claim: "Paper with PDF attachment", item_key: "KEY_WITH_PDF" },
            { chunk_index: 2, occurrence: 1, claim: "Abstract-only paper without PDF", item_key: "KEY_NO_PDF" },
            { chunk_index: 3, occurrence: 1, claim: "Pre-existing boolean false preserved", item_key: "KEY_WITH_PDF", has_attachment: false },
            { chunk_index: 4, occurrence: 1, claim: "Pre-existing boolean true preserved", item_key: "KEY_NO_PDF", has_attachment: true },
          ],
        },
      };

      const dataVer = sidebar.buildClaimsInspectorData(metaVer);
      assert.strictEqual(dataVer.assessments.length, 4);
      assert.strictEqual(dataVer.assessments[0].has_attachment, true, "Item with PDF attachments must have has_attachment: true");
      assert.strictEqual(dataVer.assessments[1].has_attachment, false, "Item without PDF attachments must have has_attachment: false");
      assert.strictEqual(dataVer.assessments[2].has_attachment, false, "Pre-existing has_attachment: false must not be overwritten");
      assert.strictEqual(dataVer.assessments[3].has_attachment, true, "Pre-existing has_attachment: true must not be overwritten");

      // Branch 2: citations occurrences fallback
      const metaCit = {
        citations: [
          {
            index: 1,
            item_key: "KEY_WITH_PDF",
            occurrences: [{ occurrence: 1, claim: "Occurrence with PDF", support_probability: 0.9 }],
          },
          {
            index: 2,
            item_key: "KEY_NO_PDF",
            occurrences: [{ occurrence: 1, claim: "Occurrence without PDF", support_probability: 0.85 }],
          },
        ],
      };

      const dataCit = sidebar.buildClaimsInspectorData(metaCit);
      assert.strictEqual(dataCit.assessments.length, 2);
      assert.strictEqual(dataCit.assessments[0].has_attachment, true, "Citation occurrence row with PDF must have has_attachment: true");
      assert.strictEqual(dataCit.assessments[1].has_attachment, false, "Citation occurrence row without PDF must have has_attachment: false");

      // Verify sidebar.checkItemHasAttachment is exposed on window and module.exports
      assert.strictEqual(typeof sidebar.checkItemHasAttachment, "function", "checkItemHasAttachment must be exported in sidebar module.exports");
      if (typeof window !== "undefined") {
        assert.strictEqual(typeof window.checkItemHasAttachment, "function", "checkItemHasAttachment must be exposed on window");
      }
    } finally {
      if (typeof window !== "undefined") {
        if (origWinZot !== undefined) window.Zotero = origWinZot;
        else delete window.Zotero;
      }
    }
  });

  // 42. claims.js: renderTable renders Open in Reader when has_attachment is true, and omits it when false
  test("claims.js: renderTable renders Open in Reader when has_attachment is true, and omits it when false", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");

    // Ensure claims table mock DOM container exists
    let tbody = document.getElementById("claims-tbody");
    if (!tbody) {
      tbody = createMockElement("tbody");
      tbody.id = "claims-tbody";
      document.body.appendChild(tbody);
    }

    // Verify checkItemHasAttachment export
    assert.strictEqual(typeof claims.checkItemHasAttachment, "function", "checkItemHasAttachment must be in claims module.exports");
    assert.strictEqual(typeof claims.renderTable, "function", "renderTable must be in claims module.exports");

    // Test checkItemHasAttachment unit behaviors
    assert.strictEqual(claims.checkItemHasAttachment(null), false, "null item returns false");
    assert.strictEqual(claims.checkItemHasAttachment(undefined), false, "undefined item returns false");
    assert.strictEqual(claims.checkItemHasAttachment({ has_attachment: true }), true, "explicit true returns true");
    assert.strictEqual(claims.checkItemHasAttachment({ has_attachment: false }), false, "explicit false returns false");

    // Test delegation to sidebarWindow
    const mockSidebar = {
      checkItemHasAttachment: (it) => it.customFlag === "delegated_yes",
    };
    claims.updateClaimsData({
      _sidebarWindow: mockSidebar,
      threshold: 0.60,
      assessments: [],
    });
    assert.strictEqual(claims.checkItemHasAttachment({ customFlag: "delegated_yes" }), true, "delegates to sidebar window");
    assert.strictEqual(claims.checkItemHasAttachment({ customFlag: "no" }), false, "delegates to sidebar window false");

    // Test renderTable rendering of source action buttons
    const testClaimsPayload = {
      threshold: 0.60,
      assessments: [
        {
          _originalIndex: 1,
          chunk_index: 10,
          occurrence: 1,
          claim: "Claim from paper with full PDF attachment",
          verdict: "KEPT",
          support_probability: 0.95,
          item_key: "PAPER_WITH_PDF",
          has_attachment: true,
          title: "Full PDF Paper",
          section: "Methods",
        },
        {
          _originalIndex: 2,
          chunk_index: 20,
          occurrence: 1,
          claim: "Claim from abstract/metadata-only paper",
          verdict: "KEPT",
          support_probability: 0.88,
          item_key: "PAPER_NO_ATTACHMENT",
          has_attachment: false,
          title: "Metadata-Only Paper",
          section: "Abstract",
        },
      ],
    };

    claims.updateClaimsData(testClaimsPayload);

    // Row 10-1 (has_attachment: true)
    const row1 = document.getElementById("claim-row-10-1");
    assert.ok(row1, "Row 10-1 should be rendered");
    const actions1 = row1.querySelector(".source-actions");
    assert.ok(actions1, "Row 10-1 must contain .source-actions");
    const btns1 = Array.from(actions1.querySelectorAll(".source-action-btn"));
    const readerBtn1 = btns1.find(b => b.textContent.includes("Open in Reader") || b.innerHTML.includes("Open in Reader"));
    const libBtn1 = btns1.find(b => b.textContent.includes("Select in Library") || b.innerHTML.includes("Select in Library"));
    assert.ok(readerBtn1, "Row with has_attachment: true MUST render '📖 Open in Reader' button");
    assert.ok(libBtn1, "Row with has_attachment: true MUST render '📁 Select in Library' button");

    // Row 20-1 (has_attachment: false)
    const row2 = document.getElementById("claim-row-20-1");
    assert.ok(row2, "Row 20-1 should be rendered");
    const actions2 = row2.querySelector(".source-actions");
    assert.ok(actions2, "Row 20-1 must contain .source-actions");
    const btns2 = Array.from(actions2.querySelectorAll(".source-action-btn"));
    const readerBtn2 = btns2.find(b => b.textContent.includes("Open in Reader") || b.innerHTML.includes("Open in Reader"));
    const libBtn2 = btns2.find(b => b.textContent.includes("Select in Library") || b.innerHTML.includes("Select in Library"));
    assert.strictEqual(readerBtn2, undefined, "Row with has_attachment: false MUST NOT render '📖 Open in Reader' button");
    assert.ok(libBtn2, "Row with has_attachment: false MUST still render '📁 Select in Library' button");
  });

  // 43. formatMarkdown: renderer.code must not capture an enclosing call's arguments
  test("formatMarkdown: renders indented code blocks after a 2-arg call without throwing", () => {
    // formatMessageContent() calls formatMarkdown(text, citationPlaceholders) with 2 args, and
    // the marked renderer singleton is configured on the FIRST formatMarkdown call in the
    // process. A renderer closing over `arguments` therefore permanently captures that first
    // call's citation-placeholder array, which throws on `.trim()` for indented (lang-less)
    // code tokens. Force a fresh configuration here so the capture hazard is exercised no
    // matter which earlier test already latched window._markedConfigured.
    const origConfigured = window._markedConfigured;
    window._markedConfigured = false;
    let out;
    try {
      sidebar.formatMarkdown("# Heading", []);
      out = sidebar.formatMarkdown("| a | b |\n| --- | --- |\n    ],\n)");
    } finally {
      window._markedConfigured = origConfigured;
    }

    assert.ok(out.includes("<table"), "Markdown table must co-render with the indented code block");
    assert.ok(out.includes("code-block-wrapper"), "Indented code block must render through the code renderer");
    assert.ok(out.includes("],"), "Indented code content must be preserved");
  });

  // 44. formatMarkdown: fenced and indented code blocks share the same renderer path
  test("formatMarkdown: fenced and indented code blocks render with language parity", () => {
    const fenced = sidebar.formatMarkdown("```python\nprint(1)\n```");
    assert.ok(fenced.includes("code-block-wrapper"), "Fenced block must render a wrapper");
    assert.ok(fenced.includes("hljs python"), "Fenced python block must be labelled python");
    assert.ok(fenced.includes("print(1)"), "Fenced code content must be preserved");

    const indented = sidebar.formatMarkdown("para\n\n    indented()\n");
    assert.ok(indented.includes("code-block-wrapper"), "Indented block must render a wrapper");
    assert.ok(indented.includes("indented()"), "Indented code content must be preserved");
    assert.ok(indented.includes('<span class="code-lang-label">code</span>'), "Indented block must use the default 'code' language label");
    assert.ok(indented.includes('class="hljs code"'), "Indented block must carry the default hljs code class");
  });

  // 45. showEvidencePopover: table quote followed by a truncated indented listing still opens
  test("showEvidencePopover: opens for a quote containing a table plus indented code", () => {
    sidebar.closeEvidencePopover();

    const pill = createMockElement("span");
    pill.className = "citation-pill";
    pill.setAttribute("data-citation-idx", "8");
    pill.setAttribute("data-citation-occ", "3");

    const citation = {
      index: 8,
      title: "PDF",
      authors: "A & B",
      year: 2025,
      section: "Report Structure",
      quote: "| a | b |\n| --- | --- |\n    ],\n)",
      item_key: "K1",
      attachment_key: "A1",
      support_probability: 0.98,
    };

    try {
      sidebar.showEvidencePopover(pill, citation);

      const popover = document.body.querySelector(".evidence-popover");
      assert.ok(popover, "Popover must open for a quote with an indented code block");
      const body = popover.querySelector(".evidence-popover-body");
      assert.ok(body, "Quote body must be rendered");
      const quoteCell = popover.querySelector(".evidence-popover-quote");
      assert.ok(quoteCell, "Quote cell must be rendered");
      assert.ok(quoteCell.innerHTML.includes("code-block-wrapper"), "Quote cell must render the indented code block");
      assert.ok(quoteCell.innerHTML.includes("<table"), "Quote cell must render the markdown table alongside the code block");
    } finally {
      sidebar.closeEvidencePopover();
    }
  });

  // 46. showEvidencePopover: fail-open guards when formatMarkdown throws
  test("showEvidencePopover: opens and falls back to plain text when marked.parse throws", () => {
    sidebar.closeEvidencePopover();

    const pill = createMockElement("span");
    pill.className = "citation-pill";
    pill.setAttribute("data-citation-idx", "2");
    pill.setAttribute("data-citation-occ", "1");

    const plainText = "Plain evidence quote that must survive a parser failure.";
    const quote = "<script>alert(1)</script>" + plainText;
    const citation = {
      index: 2,
      title: "Guard Paper",
      authors: "Guard & Rail",
      year: 2024,
      section: "Methods <img src=x onerror=alert(1)>",
      quote: quote,
      item_key: "K2",
      support_probability: 0.9,
    };

    const origMarked = window.marked;
    const origConfigured = window._markedConfigured;
    window.marked = { parse: () => { throw new Error("boom"); } };
    window._markedConfigured = true;

    try {
      sidebar.showEvidencePopover(pill, citation);

      const popover = document.body.querySelector(".evidence-popover");
      assert.ok(popover, "Popover must still open when formatMarkdown throws");

      const quoteCell = popover.querySelector(".evidence-popover-quote");
      assert.ok(quoteCell, "Quote cell must exist");
      assert.ok(quoteCell.textContent.includes(plainText), "Quote cell must fall back to the plain quote text");

      const secBadge = popover.querySelector(".evidence-popover-section-badge");
      assert.ok(secBadge, "Section badge must still render");
      assert.ok(secBadge.textContent.includes("Methods"), "Section badge must fall back to plain text");

      // The plain-text fallback paths must not resurrect markup as live DOM nodes
      assert.strictEqual(popover.querySelector("script"), null, "Fallback quote must not create a <script> element");
      assert.strictEqual(popover.querySelector("img"), null, "Fallback section badge must not create an <img> element");
    } finally {
      window.marked = origMarked;
      window._markedConfigured = origConfigured;
      sidebar.closeEvidencePopover();
    }
  });

  // 47. renderRichContent: underscores inside \text{} render as math, not KaTeX error styling
  test("renderRichContent: renders underscores inside \\text{} math without KaTeX error styling", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      // '_' is invalid in KaTeX text mode, so this exact inspected claim previously rendered
      // as <span class="katex-error" title="ParseError: ..."> instead of real math.
      const html = claims.renderRichContent("$$\\text{(:Chunk)} \\longleftrightarrow \\text{[:HAS_ENTITY]} \\longleftrightarrow \\text{(:Entity)}$$");

      assert.ok(!html.includes("katex-error"), "\\text{} with '_' must not render as KaTeX error styling");
      assert.ok(html.includes("katex-display"), "Block math must render through KaTeX");
      assert.ok(html.includes("HAS_ENTITY"), "Text-mode content must be preserved");
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });

  // 48. renderRichContent: pre-escaped underscores inside \text{} are not escaped twice
  test("renderRichContent: does not double-escape already escaped underscores inside \\text{}", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      const inline = claims.renderRichContent("$\\text{HAS\\_ENTITY}$");

      assert.ok(!inline.includes("katex-error"), "Pre-escaped text-mode math must render without error styling");
      assert.ok(inline.includes("HAS_ENTITY"), "Escaped underscore in \\text{} must render as a literal underscore");
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });

  // 49. renderRichContent: escaping covers all text-mode commands, not just \text{}
  test("renderRichContent: escapes underscores in \\textbf{} and other text-mode commands", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      // KaTeX 0.16.9 rejects '_' inside every text-mode command; each must escape to render
      const commands = [
        "\\textbf{HAS_ENTITY}",
        "\\textit{a_b}",
        "\\texttt{a_b}",
        "\\textrm{a_b}",
        "\\textsf{a_b}",
        "\\textup{a_b}",
        "\\textnormal{a_b}",
        "\\textmd{a_b}",
      ];
      for (const cmd of commands) {
        const html = claims.renderRichContent(`$$${cmd}$$`);
        assert.ok(!html.includes("katex-error"), `${cmd} must not render as KaTeX error styling`);
        assert.ok(html.includes("katex-display"), `${cmd} must render through KaTeX as block math`);
      }
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });

  // 50. renderRichContent: nested inline math inside \text{} keeps its real subscript
  test("renderRichContent: preserves nested inline math inside \\text{}", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      // KaTeX supports inline math ($...$) inside \text{}; '_' there is a real subscript,
      // so the escaping helper must leave $-delimited segments untouched.
      const html = claims.renderRichContent("$$\\text{rate $x_i$}$$");

      assert.ok(!html.includes("katex-error"), "Nested inline math inside \\text{} must render without KaTeX error styling");
      assert.ok(html.includes("<msub") || html.includes("msupsub"), "Nested $x_i$ must keep its subscript markup (underscore must not be escaped)");
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });

  // 51. renderRichContent: nested-brace groups now escape underscores and render
  test("renderRichContent: nested-brace groups escape underscores and render", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      // The balanced-brace scan now matches groups with nested braces, so the unescaped
      // '_' inside them is escaped and KaTeX renders instead of erroring.
      const html = claims.renderRichContent("$$\\text{a_b{c}}$$");

      assert.ok(!html.includes("katex-error"), "Nested-brace groups with unescaped '_' must render without KaTeX error styling");
      assert.ok(html.includes("katex-display"), "Nested-brace group must render through KaTeX display output");
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });

  // 52. renderRichContent: math-mode and non-text commands are never escaped
  test("renderRichContent: leaves math-mode and non-text commands untouched", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      const html = claims.renderRichContent("$$\\mathrm{a_b} + \\mathbf{c_d} + \\textstyle{x_1} + \\textcolor{red}{a_b}$$");

      assert.ok(!html.includes("katex-error"), "Math-mode subscripts must render without KaTeX error styling");
      assert.ok(/<msub|msupsub/.test(html), "Math-mode subscripts must keep their subscript markup (underscores must not be escaped)");
      assert.ok(html.includes("\\mathrm{a_b}"), "KaTeX TeX annotation must contain the unescaped math-mode source");
      assert.ok(html.includes("\\textstyle{x_1}"), "KaTeX TeX annotation must contain the unescaped \\textstyle source");
      assert.ok(html.includes("\\textcolor{red}{a_b}"), "KaTeX TeX annotation must contain the unescaped \\textcolor source");
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });

  // 53. escapeTextModeUnderscores: pure-function contract
  test("escapeTextModeUnderscores: pure-function contract", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");

    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{a_b}"), "\\text{a\\_b}");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{HAS\\_ENTITY}"), "\\text{HAS\\_ENTITY}", "Already escaped underscores must not be double-escaped");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{rate $x_i$}"), "\\text{rate $x_i$}", "Nested inline math must be left untouched");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{a $x_i$ b_y $z_1$}"), "\\text{a $x_i$ b\\_y $z_1$}", "Split parity must handle multiple math segments in one group");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{cost \\$a_b\\$}"), "\\text{cost \\$a\\_b\\$}", "Escaped dollars (\\$) must not be misread as a nested-math segment");
    // A lone unescaped $ toggles math mode for the rest of the group (paired-
    // $-segment protection would need a lookahead scan that buys nothing). Verified that
    // KaTeX fails on "\\text{a $ b_c}" either way (Expected '$', got 'EOF'), so this pin
    // documents an error-text-only choice, not a render regression vs the previous
    // paired-split implementation.
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{a $ b_c}"), "\\text{a $ b_c}", "A lone unescaped $ toggles math mode: KaTeX fails on it either way (Expected '$', got 'EOF'), so the group is left unescaped");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\mathrm{a_b}"), "\\mathrm{a_b}", "Math-mode commands must be left untouched");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\textstyle{x_1}"), "\\textstyle{x_1}", "Non-text-mode commands must be left untouched");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text {a_b}"), "\\text {a\\_b}", "Space before the brace must still match");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{a_b{c}}"), "\\text{a\\_b{c}}", "Grouping braces must be handled by the balanced-brace scan");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{a_b} \\text{c_d}"), "\\text{a\\_b} \\text{c\\_d}", "Multiple text commands must each be paired with their own closing brace");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{a} x_y \\text{b_c}"), "\\text{a} x_y \\text{b\\_c}", "Underscores outside text commands must stay untouched even when a later text command follows");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{a_b"), "\\text{a_b", "Unbalanced input without a closing brace must be returned unchanged");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{a_b{"), "\\text{a_b{", "Unbalanced input with an unclosed inner brace must be returned unchanged");
    assert.doesNotThrow(() => claims.escapeTextModeUnderscores("\\text{a_b"), "Unbalanced input must not throw");
    assert.doesNotThrow(() => claims.escapeTextModeUnderscores("\\text{a_b{"), "Unbalanced input must not throw");
    assert.doesNotThrow(() => claims.escapeTextModeUnderscores(null), "null input must not throw");
    assert.doesNotThrow(() => claims.escapeTextModeUnderscores(undefined), "undefined input must not throw");
    assert.strictEqual(claims.escapeTextModeUnderscores(null), "");
    assert.strictEqual(claims.escapeTextModeUnderscores(undefined), "");

    // Performance/safety: the one-pass brace map must stay O(n) on pathological input.
    // All inputs are BALANCED so they hit the real hot path (brace map, command loop, and
    // escapeUnderscoresInText) instead of the bracePairs.size === 0 early return.
    const perfInputs = [
      "\\text{".repeat(5000) + "}".repeat(5000),
      "\\text{" + "_".repeat(20000) + "}",
      "\\text{_} \\text{_}".repeat(5000),
    ];
    for (const input of perfInputs) {
      const start = process.hrtime.bigint();
      let perfResult;
      assert.doesNotThrow(() => { perfResult = claims.escapeTextModeUnderscores(input); }, "Large input must be handled without throwing");
      const elapsedMs = Number(process.hrtime.bigint() - start) / 1e6;
      assert.ok(elapsedMs < 500, `Large input must complete quickly (took ${elapsedMs.toFixed(1)}ms)`);
      assert.strictEqual(typeof perfResult, "string");
    }

    const sidebar = require("../../zotero-plugin/addon/sidebar.js");
    // The two helper copies live at different indent depths (top-level vs IIFE), so compare
    // whitespace-normalized source: any logic drift between the copies must fail here.
    // (fn.toString() excludes the preceding header comment, so comment drift is caught by
    // review only.)
    const normalizeSource = (fn) => fn.toString().replace(/\s+/g, " ").trim();
    assert.strictEqual(
      normalizeSource(claims.escapeTextModeUnderscores),
      normalizeSource(sidebar.escapeTextModeUnderscores),
      "Duplicated helper copies must stay identical (modulo indentation)"
    );
    assert.strictEqual(
      normalizeSource(claims.buildBracePairs),
      normalizeSource(sidebar.buildBracePairs),
      "Duplicated buildBracePairs copies must stay identical (modulo indentation)"
    );
    assert.strictEqual(
      normalizeSource(claims.escapeUnderscoresInText),
      normalizeSource(sidebar.escapeUnderscoresInText),
      "Duplicated escapeUnderscoresInText copies must stay identical (modulo indentation)"
    );
  });

  // 53b. escapeTextModeUnderscores: line-break backslash parity and \(...\)/\[...\] math regions
  test("escapeTextModeUnderscores: line-break parity and \\(…\\)/\\[…\\] math regions", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");

    // B1: backslash parity. The command regex /\\text(?:bf|...)?\s*\{/ also matches the
    // second backslash of a LaTeX line break, which must NOT be treated as a command:
    // "\\\\text{x_i}" is "\\\\" (newline) followed by math "text{x_i}". Count the run of
    // backslashes before the match; odd runs are escaped backslashes (skip), even runs
    // (including 0) are real commands.
    assert.strictEqual(claims.escapeTextModeUnderscores("\\\\text{x_i}"), "\\\\text{x_i}",
      "One line break (\\\\text): odd preceding run, group must stay unchanged");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\\\\\\\text{x_i}"), "\\\\\\\\text{x_i}",
      "Two line breaks (\\\\\\\\text): odd preceding run, group must stay unchanged");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{x_i}"), "\\text{x\\_i}",
      "No preceding backslash: a real text command");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\\\\\text{x_i}"), "\\\\\\text{x\\_i}",
      "Line break then command (\\\\\\text): even preceding run, so the \\text IS a command");

    // B2: \(...\) and \[…\] are math inside \text{} (KaTeX renders <msub> there), so
    // their underscores are real subscripts and must stay untouched.
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{rate \\(x_i\\)}"), "\\text{rate \\(x_i\\)}",
      "Inline \\(…\\) inside \\text{} is math: its subscript must survive");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{rate \\(a_b\\) c_d}"), "\\text{rate \\(a_b\\) c\\_d}",
      "Only text-mode underscores are escaped; \\(…\\) content stays raw");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{rate \\[a_b\\] c_d}"), "\\text{rate \\[a_b\\] c\\_d}",
      "Display \\[…\\] inside \\text{} is math too");

    // Unmatched openers must not throw and must not leave the scan stuck: the tail of
    // the group simply stays in math mode (unescaped).
    assert.doesNotThrow(() => claims.escapeTextModeUnderscores("\\text{rate \\(a_b c_d}"),
      "Unmatched \\( must not throw");
    assert.strictEqual(claims.escapeTextModeUnderscores("\\text{rate \\(a_b c_d}"), "\\text{rate \\(a_b c_d}",
      "Unmatched \\( leaves the rest of the group in math mode instead of getting stuck");

    // Idempotence under double application for every case above.
    const cases = [
      "\\\\text{x_i}",
      "\\\\\\\\text{x_i}",
      "\\text{x_i}",
      "\\\\\\text{x_i}",
      "\\text{rate \\(x_i\\)}",
      "\\text{rate \\(a_b\\) c_d}",
      "\\text{rate \\[a_b\\] c_d}",
      "\\text{rate \\(a_b c_d}",
    ];
    for (const input of cases) {
      const once = claims.escapeTextModeUnderscores(input);
      assert.strictEqual(claims.escapeTextModeUnderscores(once), once,
        `Must be idempotent under double application: ${JSON.stringify(input)}`);
    }
  });

  // 54. renderRichContent: nested styling commands escape underscores and render
  test("renderRichContent: nested styling commands escape underscores and render", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      const html = claims.renderRichContent("$$\\textbf{\\textcolor{red}{HAS_ENTITY}}$$");

      assert.ok(!html.includes("katex-error"), "Nested styling command with unescaped '_' must render without KaTeX error styling");
      assert.ok(html.includes("katex-display") || html.includes("katex"), "Nested styling command must render through KaTeX");
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });

  // 55. renderRichContent: grouping braces inside \text{} still escape underscores
  test("renderRichContent: grouping braces inside \\text{} escape underscores", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      const html = claims.renderRichContent("$$\\text{rate {per} second_x}$$");

      assert.ok(!html.includes("katex-error"), "Grouping braces with unescaped '_' must render without KaTeX error styling");
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });

  // 56. renderRichContent: nested command inside braces escapes underscores
  test("renderRichContent: nested command inside braces escapes underscores", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      const html = claims.renderRichContent("$$\\text{a_b {\\small c_d}}$$");

      assert.ok(!html.includes("katex-error"), "Nested command inside braces with unescaped '_' must render without KaTeX error styling");
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });

  // 57. renderRichContent: nested \textit inside \text{} keeps rendering (regression guard)
  test("renderRichContent: nested \\textit inside \\text{} keeps rendering", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      // The inner command's own group was already matched before the balanced-brace fix;
      // the scan-based implementation must keep handling this previously-working case.
      const html = claims.renderRichContent("$$\\text{see \\textit{raw_data}}$$");

      assert.ok(!html.includes("katex-error"), "Nested \\textit inside \\text{} must render without KaTeX error styling");
      assert.ok(html.includes("katex-display") || html.includes("katex"), "Nested \\textit must render through KaTeX");
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });

  // 58. renderRichContent: nested math with braces inside \text{} keeps its subscript
  test("renderRichContent: nested math with braces keeps its subscript", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      // '_x' sits inside a $...$ segment with braces: it is a real subscript and must not
      // be escaped, while the balanced-brace scan still matches the outer \text group.
      const html = claims.renderRichContent("$$\\text{a $\\frac{1}{2}_x$}$$");

      assert.ok(!html.includes("katex-error"), "Nested math with braces inside \\text{} must render without KaTeX error styling");
      assert.ok(html.includes("<msub") || html.includes("msupsub"), "_x inside $...$ must keep its subscript markup (underscore must not be escaped)");
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });

  // 59. renderRichContent: escaped braces inside \text{} escape underscores and render
  test("renderRichContent: escaped braces inside \\text{} escape underscores", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      // \{ must not participate in brace pairing and must not confuse the scan.
      assert.strictEqual(
        claims.escapeTextModeUnderscores("\\text{a_b \\{ c_d}"),
        "\\text{a\\_b \\{ c\\_d}",
        "Escaped braces (\\{) must not break the balanced-brace pairing"
      );
      const html = claims.renderRichContent("$$\\text{a_b \\{ c_d}$$");

      assert.ok(!html.includes("katex-error"), "Escaped braces with unescaped '_' must render without KaTeX error styling");
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });

  // 60. renderRichContent: multiple text commands in one math string pair independently
  test("renderRichContent: multiple \\text commands in one math string render", () => {
    const claims = require("../../zotero-plugin/addon/claims.js");
    const hadKatex = Object.prototype.hasOwnProperty.call(env.window, "katex");
    const origKatex = env.window.katex;
    env.window.katex = require("../../zotero-plugin/addon/lib/katex.min.js");
    try {
      // Each command must pair with its own closing brace (not a naive lastIndexOf), and
      // math-mode subscripts between commands must keep their markup.
      const html = claims.renderRichContent("$$\\text{a_b} + x_y \\text{c_d}$$");

      assert.ok(!html.includes("katex-error"), "Multiple \\text commands with unescaped '_' must render without KaTeX error styling");
      assert.ok(html.includes("katex-display"), "Multiple \\text commands must render through KaTeX display output");
      assert.ok(html.includes("<msub") || html.includes("msupsub"), "x_y between \\text commands must keep its subscript markup (underscore must not be escaped)");
    } finally {
      if (hadKatex) env.window.katex = origKatex;
      else delete env.window.katex;
    }
  });
}

if (require.main === module) {
  runTests().then(() => {
    printTestSummary();
    if (getTestStats().failed > 0) process.exit(1);
  });
}

module.exports = runTests;
