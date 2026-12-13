(() => {
  "use strict";

  const params = new URLSearchParams(window.location.search);
  const isMock = params.get("mock") === "1";
  const rawApiBase = (params.get("api") || "").trim();
  const apiBase = rawApiBase.replace(/\/+$/, "");

  // DOM references
  const modeIndicator = document.getElementById("mode-indicator");
  const askForm = document.getElementById("ask-form");
  const questionInput = document.getElementById("question-input");
  const askBtn = document.getElementById("ask-btn");
  const exampleChips = document.querySelectorAll(".example-chip");

  const errorBanner = document.getElementById("error-banner");
  const errorTitle = document.getElementById("error-title");
  const errorMessage = document.getElementById("error-message");
  const errorDismiss = document.getElementById("error-dismiss");

  const planSection = document.getElementById("plan-section");
  const planRunId = document.getElementById("plan-run-id");
  const planStatus = document.getElementById("plan-status");
  const assumptionsBox = document.getElementById("assumptions-box");
  const assumptionsList = document.getElementById("assumptions-list");
  const planStepsList = document.getElementById("plan-steps");
  const approveBtn = document.getElementById("approve-btn");
  const approveEditedBtn = document.getElementById("approve-edited-btn");
  const rejectBtn = document.getElementById("reject-btn");

  const timelineSection = document.getElementById("timeline-section");
  const streamStatus = document.getElementById("stream-status");
  const timelineList = document.getElementById("timeline-list");

  const answerSection = document.getElementById("answer-section");
  const verificationSummary = document.getElementById("verification-summary");
  const answerBody = document.getElementById("answer-body");
  const verificationDetails = document.getElementById("verification-details");
  const verificationList = document.getElementById("verification-list");

  // Application state
  const state = {
    runId: null,
    plan: null,
    planLocked: false,
    stepEditors: [],
    timelineNodes: new Map(),
    receiptBaseUrl: "",
    answerData: null,
    verificationData: null,
    activeController: null,
  };

  // Show mode badge if mock or custom API
  if (isMock) {
    modeIndicator.textContent = "Mock mode (?mock=1)";
    modeIndicator.hidden = false;
  } else if (apiBase) {
    modeIndicator.textContent = `API: ${apiBase}`;
    modeIndicator.hidden = false;
  }

  function apiUrl(path) {
    return `${apiBase}${path}`;
  }

  // Só aceita base http(s): um receipt_base_url como "javascript:..." vindo do
  // stream viraria código executado no clique.
  function safeBase(baseUrl) {
    if (!baseUrl) return "";
    try {
      const u = new URL(baseUrl, window.location.href);
      return u.protocol === "http:" || u.protocol === "https:" ? u.href : "";
    } catch (_) {
      return "";
    }
  }

  function receiptUrl(receiptId, baseUrl = state.receiptBaseUrl) {
    const cleanBase = safeBase(baseUrl).replace(/\/+$/, "");
    return `${cleanBase}/r/${encodeURIComponent(receiptId)}`;
  }

  function showError(title, message) {
    errorTitle.textContent = title || "Error";
    errorMessage.textContent = message || "An unexpected error occurred.";
    errorBanner.hidden = false;
  }

  function clearError() {
    errorBanner.hidden = true;
    errorTitle.textContent = "";
    errorMessage.textContent = "";
  }

  errorDismiss.addEventListener("click", clearError);

  function setStatusPill(el, text, variant) {
    el.textContent = text;
    el.className = `status-pill status-${variant}`;
  }

  function resetRunSections() {
    if (state.activeController) {
      state.activeController.abort();
      state.activeController = null;
    }
    state.runId = null;
    state.plan = null;
    state.planLocked = false;
    state.stepEditors = [];
    state.timelineNodes.clear();
    state.receiptBaseUrl = "";
    state.answerData = null;
    state.verificationData = null;

    planSection.hidden = true;
    timelineSection.hidden = true;
    answerSection.hidden = true;
    timelineList.replaceChildren();
    answerBody.replaceChildren();
    verificationSummary.hidden = true;
    verificationDetails.hidden = true;
    verificationList.replaceChildren();
  }

  async function parseHttpError(response) {
    const status = response.status;
    let detail = "";
    try {
      const contentType = response.headers.get("content-type") || "";
      if (contentType.includes("application/json")) {
        const body = await response.json();
        detail = body.detail || body.message || body.error || JSON.stringify(body);
      } else {
        detail = (await response.text()).trim();
      }
    } catch {
      detail = "";
    }

    if (status === 404) {
      return {
        title: "Run not found (HTTP 404)",
        message: detail || "The requested run_id was not found on the server.",
      };
    }
    if (status === 429) {
      const retry = response.headers.get("retry-after");
      return {
        title: "Too many requests (HTTP 429)",
        message: (detail || "The demo is busy.") + (retry && !detail ? ` Try again in ${retry} s.` : ""),
      };
    }
    if (status === 504) {
      return {
        title: "Timed out (HTTP 504)",
        message: detail || "An upstream service took too long to respond.",
      };
    }
    if (status === 409) {
      return {
        title: "Run already finalized (HTTP 409)",
        message: detail || "This plan has already been approved or rejected.",
      };
    }
    return {
      title: `Request failed (HTTP ${status})`,
      message: detail || response.statusText || "Unexpected server response.",
    };
  }

  // ---------------------------------------------------------------------------
  // Plan Rendering & Editing
  // ---------------------------------------------------------------------------

  function validateAllEditors() {
    let allValid = true;
    for (const editor of state.stepEditors) {
      const raw = editor.textarea.value.trim();
      try {
        const parsed = JSON.parse(raw);
        if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
          throw new Error("args must be a JSON object");
        }
        editor.textarea.classList.remove("is-invalid");
        editor.errorEl.hidden = true;
        editor.errorEl.textContent = "";
        editor.parsed = parsed;
      } catch (err) {
        allValid = false;
        editor.textarea.classList.add("is-invalid");
        editor.errorEl.hidden = false;
        editor.errorEl.textContent = `Invalid JSON: ${err.message}`;
        editor.parsed = null;
      }

      const isModified = editor.textarea.value.trim() !== editor.originalText.trim();
      editor.editedTag.hidden = !isModified;
    }

    if (!state.planLocked) {
      approveEditedBtn.disabled = !allValid;
    }
    return allValid;
  }

  function buildEditedPlan() {
    if (!state.plan || !validateAllEditors()) {
      return null;
    }
    return {
      run_id: state.plan.run_id || state.runId,
      question: state.plan.question,
      assumptions: Array.isArray(state.plan.assumptions) ? [...state.plan.assumptions] : [],
      steps: state.plan.steps.map((step, idx) => ({
        tool: step.tool,
        args: state.stepEditors[idx].parsed,
        why: step.why,
      })),
    };
  }

  function lockPlanControls() {
    state.planLocked = true;
    approveBtn.disabled = true;
    approveEditedBtn.disabled = true;
    rejectBtn.disabled = true;
    for (const editor of state.stepEditors) {
      editor.textarea.disabled = true;
    }
  }

  function renderPlan(runId, plan) {
    state.runId = runId;
    state.plan = plan;
    state.planLocked = false;
    state.stepEditors = [];

    planRunId.textContent = runId;
    setStatusPill(planStatus, "Awaiting approval", "pending");

    // Assumptions
    assumptionsList.replaceChildren();
    const assumptions = Array.isArray(plan.assumptions) ? plan.assumptions : [];
    if (assumptions.length > 0) {
      for (const item of assumptions) {
        const li = document.createElement("li");
        li.textContent = item;
        assumptionsList.appendChild(li);
      }
      assumptionsBox.hidden = false;
    } else {
      assumptionsBox.hidden = true;
    }

    // Steps
    planStepsList.replaceChildren();
    const steps = Array.isArray(plan.steps) ? plan.steps : [];
    steps.forEach((step, idx) => {
      const li = document.createElement("li");
      li.className = "plan-step";

      const header = document.createElement("div");
      header.className = "plan-step-header";

      const stepIndex = document.createElement("span");
      stepIndex.className = "step-index";
      stepIndex.textContent = `Step ${idx + 1}`;

      const toolBadge = document.createElement("span");
      toolBadge.className = "tool-name";
      toolBadge.textContent = step.tool;

      header.append(stepIndex, toolBadge);

      const whyEl = document.createElement("p");
      whyEl.className = "step-why";
      whyEl.textContent = step.why || "";

      const argsLabel = document.createElement("div");
      argsLabel.className = "args-label";

      const labelText = document.createElement("label");
      const editorId = `step-args-${idx}`;
      labelText.htmlFor = editorId;
      labelText.textContent = "Arguments (JSON)";

      const editedTag = document.createElement("span");
      editedTag.className = "edited-tag";
      editedTag.textContent = "edited";
      editedTag.hidden = true;

      argsLabel.append(labelText, editedTag);

      const originalText = JSON.stringify(step.args ?? {}, null, 2);
      const textarea = document.createElement("textarea");
      textarea.id = editorId;
      textarea.className = "args-editor";
      textarea.spellcheck = false;
      textarea.value = originalText;
      textarea.rows = Math.min(10, Math.max(3, originalText.split("\n").length));

      const errorEl = document.createElement("p");
      errorEl.className = "args-error";
      errorEl.hidden = true;

      const editorEntry = {
        textarea,
        errorEl,
        editedTag,
        originalText,
        parsed: step.args ?? {},
      };
      state.stepEditors.push(editorEntry);

      textarea.addEventListener("input", validateAllEditors);

      li.append(header, whyEl, argsLabel, textarea, errorEl);
      planStepsList.appendChild(li);
    });

    approveBtn.disabled = false;
    approveEditedBtn.disabled = false;
    rejectBtn.disabled = false;
    planSection.hidden = false;
  }

  // ---------------------------------------------------------------------------
  // Timeline Rendering (SSE events)
  // ---------------------------------------------------------------------------

  function createReceiptLink(receiptId) {
    const a = document.createElement("a");
    a.className = "receipt-link";
    a.dataset.receiptId = receiptId;
    a.href = receiptUrl(receiptId);
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.textContent = receiptId;
    return a;
  }

  function refreshAllReceiptLinks() {
    const links = document.querySelectorAll("a[data-receipt-id]");
    links.forEach((a) => {
      a.href = receiptUrl(a.dataset.receiptId);
    });
  }

  function addTimelineNote(label, stateText, variant) {
    const li = document.createElement("li");
    li.className = `timeline-item is-${variant}`;

    const top = document.createElement("div");
    top.className = "timeline-top";

    const title = document.createElement("div");
    title.className = "timeline-title";
    title.textContent = label;

    const status = document.createElement("span");
    status.className = "timeline-state";
    status.textContent = stateText;

    top.append(title, status);
    li.appendChild(top);
    timelineList.appendChild(li);
  }

  function handleToolCallEvent(data) {
    const stepNum = data.step ?? state.timelineNodes.size + 1;
    const key = `${stepNum}:${data.tool}`;

    const li = document.createElement("li");
    li.className = "timeline-item is-running";

    const top = document.createElement("div");
    top.className = "timeline-top";

    const title = document.createElement("div");
    title.className = "timeline-title";

    const idxEl = document.createElement("span");
    idxEl.className = "step-index";
    idxEl.textContent = `Step ${stepNum}`;

    const toolEl = document.createElement("span");
    toolEl.className = "tool-name";
    toolEl.textContent = data.tool || "tool";

    title.append(idxEl, toolEl);

    const stateEl = document.createElement("span");
    stateEl.className = "timeline-state";
    stateEl.textContent = "Calling...";

    top.append(title, stateEl);

    const argsPre = document.createElement("pre");
    argsPre.className = "timeline-args";
    argsPre.textContent = JSON.stringify(data.args ?? {}, null, 2);

    li.append(top, argsPre);
    timelineList.appendChild(li);

    state.timelineNodes.set(key, { li, stateEl });
  }

  function handleToolResultEvent(data) {
    const stepNum = data.step;
    const key = `${stepNum}:${data.tool}`;
    let entry = state.timelineNodes.get(key);

    if (!entry) {
      handleToolCallEvent({ step: stepNum, tool: data.tool, args: {} });
      entry = state.timelineNodes.get(key);
    }

    entry.li.classList.remove("is-running");
    entry.li.classList.add("is-complete");
    entry.stateEl.textContent = "Completed";

    if (data.summary) {
      const summaryEl = document.createElement("p");
      summaryEl.className = "timeline-summary";
      summaryEl.textContent = data.summary;
      entry.li.appendChild(summaryEl);
    }

    const receiptIds = Array.isArray(data.receipt_ids) ? data.receipt_ids : [];
    if (receiptIds.length > 0) {
      const row = document.createElement("div");
      row.className = "receipt-row";

      const label = document.createElement("span");
      label.className = "receipt-row-label";
      label.textContent = receiptIds.length === 1 ? "Receipt:" : "Receipts:";
      row.appendChild(label);

      for (const rid of receiptIds) {
        row.appendChild(createReceiptLink(rid));
      }
      entry.li.appendChild(row);
    }
  }

  // ---------------------------------------------------------------------------
  // Answer & Verification Rendering
  // ---------------------------------------------------------------------------

  function formatReason(reason) {
    if (!reason) return "";
    return String(reason).replace(/_/g, " ");
  }

  function createVerificationBadge(item) {
    const badge = document.createElement("span");
    const isVerified = item.status === "verified";
    badge.className = `badge ${isVerified ? "badge-verified" : "badge-unverified"}`;
    if (isVerified) {
      badge.textContent = "verified";
    } else {
      badge.textContent = item.reason ? `unverified: ${item.reason}` : "unverified";
      if (item.reason) {
        badge.title = formatReason(item.reason);
      }
    }
    return badge;
  }

  function renderRichParagraph(text, items) {
    const p = document.createElement("p");
    const tokens = [];

    // 1. Collect [rcpt_...] matches
    const receiptRegex = /\[(rcpt_[a-zA-Z0-9_-]+)\]/g;
    let match;
    while ((match = receiptRegex.exec(text)) !== null) {
      tokens.push({
        start: match.index,
        end: match.index + match[0].length,
        type: "receipt",
        receiptId: match[1],
      });
    }

    // 2. Collect verification item text_span matches (non-overlapping)
    const usedItems = new Set();
    if (Array.isArray(items)) {
      items.forEach((item, idx) => {
        if (!item.text_span || typeof item.text_span !== "string") return;
        let searchFrom = 0;
        while (searchFrom < text.length) {
          const foundAt = text.indexOf(item.text_span, searchFrom);
          if (foundAt === -1) break;
          const endAt = foundAt + item.text_span.length;
          const overlaps = tokens.some((t) => !(endAt <= t.start || foundAt >= t.end));
          if (!overlaps) {
            tokens.push({
              start: foundAt,
              end: endAt,
              type: "claim",
              item,
            });
            usedItems.add(idx);
            break;
          }
          searchFrom = foundAt + 1;
        }
      });
    }

    tokens.sort((a, b) => a.start - b.start);

    let cursor = 0;
    for (const token of tokens) {
      if (token.start > cursor) {
        p.appendChild(document.createTextNode(text.slice(cursor, token.start)));
      }
      if (token.type === "receipt") {
        p.appendChild(createReceiptLink(token.receiptId));
      } else if (token.type === "claim") {
        const item = token.item;
        const isVerified = item.status === "verified";
        const wrapper = document.createElement("span");
        wrapper.className = `claim-inline ${isVerified ? "is-verified" : "is-unverified"}`;

        if (item.receipt_id) {
          const link = document.createElement("a");
          link.className = "claim-number";
          link.dataset.receiptId = item.receipt_id;
          link.href = receiptUrl(item.receipt_id);
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.textContent = item.text_span;
          link.title = `Open receipt ${item.receipt_id}`;
          wrapper.appendChild(link);
        } else {
          const num = document.createElement("span");
          num.className = "claim-number";
          num.textContent = item.text_span;
          wrapper.appendChild(num);
        }

        wrapper.appendChild(createVerificationBadge(item));
        p.appendChild(wrapper);
      }
      cursor = token.end;
    }

    if (cursor < text.length) {
      p.appendChild(document.createTextNode(text.slice(cursor)));
    }

    return p;
  }

  function renderAnswerAndVerification() {
    if (!state.answerData) return;

    answerSection.hidden = false;
    answerBody.replaceChildren();

    const text = state.answerData.text || "";
    const items = state.verificationData && Array.isArray(state.verificationData.items)
      ? state.verificationData.items
      : [];

    const paragraphs = text.split(/\n{2,}/);
    for (const para of paragraphs) {
      const trimmed = para.trim();
      if (trimmed) {
        answerBody.appendChild(renderRichParagraph(trimmed, items));
      }
    }

    if (state.answerData.cached) {
      // Same question answered and fully verified recently: served from the cache,
      // pointing to the same receipts, without calling the model again.
      const note = document.createElement("p");
      note.className = "answer-cache-note";
      const when = state.answerData.cached_at ? ` (${state.answerData.cached_at})` : "";
      note.textContent = `Cached answer${when}: same receipts, no new model call.`;
      answerBody.appendChild(note);
    }

    if (state.verificationData) {
      const unverifiedCount = items.filter((i) => i.status !== "verified").length;
      const allVerified = Boolean(state.verificationData.all_verified) && unverifiedCount === 0;

      verificationSummary.hidden = false;
      if (allVerified) {
        verificationSummary.className = "verification-summary all-verified";
        verificationSummary.textContent = "All numbers verified \u2713";
      } else {
        verificationSummary.className = "verification-summary has-unverified";
        verificationSummary.textContent = `${unverifiedCount} unverified`;
      }

      verificationList.replaceChildren();
      if (items.length > 0) {
        for (const item of items) {
          const isVerified = item.status === "verified";
          const li = document.createElement("li");
          li.className = `verification-item ${isVerified ? "is-verified" : "is-unverified"}`;

          const left = document.createElement("div");
          left.className = "verification-item-main";

          const spanEl = document.createElement("span");
          spanEl.className = "verification-span";
          spanEl.textContent = item.text_span ?? String(item.value ?? "");

          const metaParts = [];
          if (item.metric) metaParts.push(item.metric);
          if (item.currency) metaParts.push(item.currency);
          const metaEl = document.createElement("span");
          metaEl.className = "verification-meta";
          metaEl.textContent = metaParts.join(" · ");

          left.append(spanEl, metaEl);

          const right = document.createElement("div");
          right.className = "verification-item-right";

          if (item.receipt_id) {
            right.appendChild(createReceiptLink(item.receipt_id));
          }
          right.appendChild(createVerificationBadge(item));

          li.append(left, right);
          verificationList.appendChild(li);
        }
        verificationDetails.hidden = false;
      } else {
        verificationDetails.hidden = true;
      }
    }
  }

  // ---------------------------------------------------------------------------
  // SSE Event Dispatcher & Manual ReadableStream Parser
  // ---------------------------------------------------------------------------

  function handleAgentEvent(eventType, data) {
    switch (eventType) {
      case "plan_approved": {
        const edited = Boolean(data && data.edited);
        setStatusPill(planStatus, edited ? "Approved (edited)" : "Approved", "approved");
        addTimelineNote(
          edited ? "Plan approved with edits" : "Plan approved",
          data && data.run_id ? data.run_id : state.runId || "",
          "complete"
        );
        break;
      }
      case "tool_call":
        handleToolCallEvent(data || {});
        break;
      case "tool_result":
        handleToolResultEvent(data || {});
        break;
      case "answer":
        state.answerData = data || {};
        if (data && typeof data.receipt_base_url === "string") {
          state.receiptBaseUrl = data.receipt_base_url;
          refreshAllReceiptLinks();
        }
        renderAnswerAndVerification();
        break;
      case "verification":
        state.verificationData = data || { all_verified: false, items: [] };
        renderAnswerAndVerification();
        break;
      case "error": {
        const msg = (data && data.message) || "The agent reported an execution error.";
        showError("Agent error", msg);
        addTimelineNote("Execution error", msg, "error");
        setStatusPill(streamStatus, "Error", "error");
        break;
      }
      case "done": {
        const ok = !data || data.status === "ok";
        setStatusPill(streamStatus, ok ? "Completed" : "Finished with error", ok ? "done" : "error");
        break;
      }
      default:
        break;
    }
  }

  async function consumeSseStream(readableStream) {
    const reader = readableStream.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let sawDone = false;

    function processFrame(rawFrame) {
      const lines = rawFrame.split("\n");
      let eventType = "message";
      const dataLines = [];

      for (const line of lines) {
        if (!line || line.startsWith(":")) continue;
        const colonIdx = line.indexOf(":");
        const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
        let value = colonIdx === -1 ? "" : line.slice(colonIdx + 1);
        if (value.startsWith(" ")) value = value.slice(1);

        if (field === "event") {
          eventType = value;
        } else if (field === "data") {
          dataLines.push(value);
        }
      }

      if (dataLines.length === 0) return;
      const rawData = dataLines.join("\n");
      let parsedData = {};
      try {
        parsedData = JSON.parse(rawData);
      } catch {
        parsedData = { raw: rawData };
      }

      if (eventType === "done") {
        sawDone = true;
      }
      handleAgentEvent(eventType, parsedData);
    }

    try {
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");

        let boundary = buffer.indexOf("\n\n");
        while (boundary !== -1) {
          const frame = buffer.slice(0, boundary);
          buffer = buffer.slice(boundary + 2);
          if (frame.trim()) {
            processFrame(frame);
          }
          boundary = buffer.indexOf("\n\n");
        }
      }

      buffer += decoder.decode().replace(/\r\n/g, "\n");
      if (buffer.trim()) {
        processFrame(buffer);
      }

      if (!sawDone) {
        // O stream fechou sem o evento "done": a execução não terminou.
        setStatusPill(streamStatus, "Incomplete", "error");
        showError("Stream ended early", "The connection closed before the agent finished. The answer and verification may be missing or incomplete.");
      }
    } finally {
      reader.releaseLock();
    }
  }

  // ---------------------------------------------------------------------------
  // Mock Backend (?mock=1)
  // ---------------------------------------------------------------------------

  function delay(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function mockAsk(question) {
    const runId = "run_7f3a9c21";
    return {
      run_id: runId,
      plan: {
        run_id: runId,
        question,
        assumptions: [
          "Interpreted 'obligate' as obligated (binding federal commitments), not outlays (cash disbursed).",
          "Using US federal fiscal year FY2025 (October 1, 2024 – September 30, 2025).",
        ],
        steps: [
          {
            tool: "agency_summary",
            args: {
              source: "usaspending",
              agency: "NASA",
              metric: "obligated",
              period: { type: "fiscal_year", value: 2025 },
            },
            why: "Fetch NASA's official FY2025 total obligations from USAspending.gov.",
          },
          {
            tool: "top_recipients",
            args: {
              source: "usaspending",
              agency: "NASA",
              metric: "obligated",
              period: { type: "fiscal_year", value: 2025 },
              limit: 3,
            },
            why: "Retrieve NASA's top 3 award recipients in FY2025 for context.",
          },
        ],
      },
    };
  }

  function createMockSseStream(runId, editedPlan) {
    const encoder = new TextEncoder();
    const isEdited = Boolean(editedPlan);
    const activeSteps = isEdited && Array.isArray(editedPlan.steps)
      ? editedPlan.steps
      : state.plan.steps;

    const baseUrl = window.location.origin;

    const events = [
      {
        delayMs: 120,
        type: "plan_approved",
        data: { run_id: runId, edited: isEdited },
      },
      {
        delayMs: 180,
        type: "tool_call",
        data: {
          step: 1,
          tool: activeSteps[0]?.tool || "agency_summary",
          args: activeSteps[0]?.args || {},
        },
      },
      {
        delayMs: 260,
        type: "tool_result",
        data: {
          step: 1,
          tool: activeSteps[0]?.tool || "agency_summary",
          receipt_ids: ["rcpt_7f3a9c21"],
          summary: "NASA FY2025 total obligations: $25.38B USD (fiscal_year 2025).",
        },
      },
      {
        delayMs: 160,
        type: "tool_call",
        data: {
          step: 2,
          tool: activeSteps[1]?.tool || "top_recipients",
          args: activeSteps[1]?.args || {},
        },
      },
      {
        delayMs: 240,
        type: "tool_result",
        data: {
          step: 2,
          tool: activeSteps[1]?.tool || "top_recipients",
          receipt_ids: ["rcpt_9c4e12b0"],
          summary: "Top recipient: California Institute of Technology ($3.42B obligated).",
        },
      },
      {
        delayMs: 180,
        type: "answer",
        data: {
          text:
            "In FY2025 (fiscal_year 2025), NASA obligated $25.38B [rcpt_7f3a9c21]. " +
            "Its largest award recipient was the California Institute of Technology with $3.42B obligated [rcpt_9c4e12b0].\n\n" +
            "For comparison, cash outlays were reported as $21.90B [rcpt_7f3a9c21].",
          receipt_ids: ["rcpt_7f3a9c21", "rcpt_9c4e12b0"],
          receipt_base_url: baseUrl,
        },
      },
      {
        delayMs: 160,
        type: "verification",
        data: {
          all_verified: false,
          items: [
            {
              text_span: "$25.38B",
              value: 25380000000,
              currency: "USD",
              metric: "obligated",
              status: "verified",
              receipt_id: "rcpt_7f3a9c21",
              reason: null,
            },
            {
              text_span: "$3.42B",
              value: 3420000000,
              currency: "USD",
              metric: "obligated",
              status: "verified",
              receipt_id: "rcpt_9c4e12b0",
              reason: null,
            },
            {
              text_span: "$21.90B",
              value: 21900000000,
              currency: "USD",
              metric: "outlay",
              status: "unverified",
              receipt_id: "rcpt_7f3a9c21",
              reason: "metric_mismatch",
            },
          ],
        },
      },
      {
        delayMs: 80,
        type: "done",
        data: { status: "ok" },
      },
    ];

    return new ReadableStream({
      async start(controller) {
        for (const ev of events) {
          await delay(ev.delayMs);
          const frame = `event: ${ev.type}\ndata: ${JSON.stringify(ev.data)}\n\n`;
          controller.enqueue(encoder.encode(frame));
        }
        controller.close();
      },
    });
  }

  // ---------------------------------------------------------------------------
  // User Actions
  // ---------------------------------------------------------------------------

  async function submitQuestion(question) {
    const trimmed = question.trim();
    if (!trimmed) return;

    clearError();
    resetRunSections();
    askBtn.disabled = true;
    askBtn.textContent = "Planning...";

    try {
      let data;
      if (isMock) {
        await delay(150);
        data = mockAsk(trimmed);
      } else {
        const response = await fetch(apiUrl("/ask"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ question: trimmed }),
        });
        if (!response.ok) {
          const err = await parseHttpError(response);
          showError(err.title, err.message);
          return;
        }
        data = await response.json();
      }

      if (!data || !data.run_id || !data.plan) {
        showError("Invalid server response", "Expected { run_id, plan } from POST /ask.");
        return;
      }

      renderPlan(data.run_id, data.plan);
    } catch (err) {
      showError("Network error", `Could not reach ${apiUrl("/ask")}: ${err.message}`);
    } finally {
      askBtn.disabled = false;
      askBtn.textContent = "Generate plan";
    }
  }

  async function approvePlan(withEdits) {
    if (!state.runId || state.planLocked) return;
    clearError();

    let payload = {};
    if (withEdits) {
      const editedPlan = buildEditedPlan();
      if (!editedPlan) {
        showError("Invalid JSON in plan arguments", "Fix the highlighted JSON errors before approving with edits.");
        return;
      }
      payload = { plan: editedPlan };
    }

    lockPlanControls();
    setStatusPill(planStatus, withEdits ? "Approving (edited)..." : "Approving...", "running");
    timelineSection.hidden = false;
    setStatusPill(streamStatus, "Streaming...", "running");

    try {
      if (isMock) {
        console.log(`[SpendProof mock] POST /approve/${state.runId}`, payload);
        const mockStream = createMockSseStream(state.runId, payload.plan || null);
        await consumeSseStream(mockStream);
        return;
      }

      const controller = new AbortController();
      state.activeController = controller;

      const response = await fetch(apiUrl(`/approve/${encodeURIComponent(state.runId)}`), {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "text/event-stream",
        },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });

      if (!response.ok) {
        const err = await parseHttpError(response);
        showError(err.title, err.message);
        setStatusPill(streamStatus, "Error", "error");
        setStatusPill(planStatus, "Approval failed", "error");
        return;
      }

      if (!response.body) {
        showError("Streaming unavailable", "The server response did not include a readable stream.");
        setStatusPill(streamStatus, "Error", "error");
        return;
      }

      await consumeSseStream(response.body);
    } catch (err) {
      if (err.name === "AbortError") return;
      showError("Stream error", `Connection lost while streaming execution: ${err.message}`);
      setStatusPill(streamStatus, "Error", "error");
    } finally {
      state.activeController = null;
    }
  }

  async function rejectPlan() {
    if (!state.runId || state.planLocked) return;
    clearError();
    lockPlanControls();
    setStatusPill(planStatus, "Rejecting...", "running");

    try {
      if (isMock) {
        await delay(80);
        console.log(`[SpendProof mock] POST /reject/${state.runId}`, {
          run_id: state.runId,
          status: "rejected",
        });
        setStatusPill(planStatus, "Rejected", "rejected");
        return;
      }

      const response = await fetch(apiUrl(`/reject/${encodeURIComponent(state.runId)}`), {
        method: "POST",
      });

      if (!response.ok) {
        const err = await parseHttpError(response);
        showError(err.title, err.message);
        setStatusPill(planStatus, "Reject failed", "error");
        return;
      }

      setStatusPill(planStatus, "Rejected", "rejected");
    } catch (err) {
      showError("Network error", `Could not reach ${apiUrl(`/reject/${state.runId}`)}: ${err.message}`);
      setStatusPill(planStatus, "Reject failed", "error");
    }
  }

  // Event listeners
  askForm.addEventListener("submit", (event) => {
    event.preventDefault();
    submitQuestion(questionInput.value);
  });

  exampleChips.forEach((chip) => {
    chip.addEventListener("click", () => {
      const q = chip.dataset.question || chip.textContent.trim();
      questionInput.value = q;
      submitQuestion(q);
    });
  });

  approveBtn.addEventListener("click", () => approvePlan(false));
  approveEditedBtn.addEventListener("click", () => approvePlan(true));
  rejectBtn.addEventListener("click", rejectPlan);
})();
