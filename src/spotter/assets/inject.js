(function () {
  const _injectedKey = Symbol.for("spotter.injected");
  if (window[_injectedKey]) return;
  Object.defineProperty(window, _injectedKey, {
    value: true,
    configurable: false,
    writable: false,
    enumerable: false
  });
  const _currentScript = document.currentScript;
  if (_currentScript && _currentScript.parentNode) {
    _currentScript.parentNode.removeChild(_currentScript);
  }
  const _parentPostMessage = window.parent.postMessage.bind(window.parent);
  const _channelToken = "__SPOTTER_CHANNEL_TOKEN__";
  const _mc = new MessageChannel();
  const _port = _mc.port1;
  const _portPostMessage = MessagePort.prototype.postMessage.bind(_port);
  _parentPostMessage({ type: "spotter:handshake", _spotterChannel: _channelToken }, "*", [_mc.port2]);

  const I18N = {
    en: {
      addNote: "+ Note",
      placeholder: "Write feedback (Cmd/Ctrl+Enter to save, Esc to cancel)...",
      save: "Add",
      cancel: "Cancel"
    },
    ru: {
      addNote: "+ Заметка",
      placeholder: "Комментарий (Cmd/Ctrl+Enter — сохранить, Esc — отмена)...",
      save: "Добавить",
      cancel: "Отмена"
    }
  };

  let lang = "en";
  let pickerEnabled = false;
  let hoveredEl = null;
  let sidebarHighlightEl = null;
  let historyFrame = null;
  let altHeld = false;
  let pins = [];
  let pendingDraft = null;
  let pendingTargetEl = null;
  let lastMouseX = null;
  let lastMouseY = null;
  let scrollRaf = null;
  let scrollFlushTimer = null;
  let lastScrollSent = 0;

  const host = document.createElement("spotter-overlay");
  host.setAttribute("data-spotter-host", "true");
  host.style.cssText = "all:initial !important;display:block !important;position:fixed !important;inset:0 !important;width:100% !important;height:100% !important;margin:0 !important;padding:0 !important;border:0 !important;background:transparent !important;pointer-events:none !important;z-index:2147483647 !important;overflow:visible !important;";
  document.documentElement.appendChild(host);

  const shadow = host.attachShadow({ mode: "closed" });

  const style = document.createElement("style");
  style.textContent = `
    :host { all: initial !important; display: block !important; position: fixed !important; inset: 0 !important; background: transparent !important; pointer-events: none !important; z-index: 2147483647 !important; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif !important; }
    .box { position: fixed; pointer-events: none; border: 2px solid #5b8cff; background: rgba(91, 140, 255, 0.12); border-radius: 4px; display: none; box-sizing: border-box; }
    .box.active-target { border-width: 2.5px; border-color: #3b82f6; background: rgba(59, 130, 246, 0.18); box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.25); }
    .box.sidebar-hl { border-color: #f59e0b; background: rgba(245, 158, 11, 0.16); }
    .tag-badge { position: fixed; pointer-events: none; background: #151922; color: #dbeafe; border: 1px solid #5b8cff; font-size: 11px; font-family: ui-monospace, Menlo, monospace; padding: 2px 6px; border-radius: 4px; display: none; white-space: nowrap; max-width: 280px; overflow: hidden; text-overflow: ellipsis; }
    .float-btn { position: fixed; pointer-events: auto; background: #151922; color: #fff; border: 1px solid #5b8cff; border-radius: 6px; padding: 4px 10px; font-size: 12px; font-weight: 600; cursor: pointer; box-shadow: 0 4px 14px rgba(0,0,0,0.35); display: none; }
    .float-btn:hover { background: #5b8cff; }
    .popover { position: fixed; pointer-events: auto; width: 290px; background: #151922; color: #e6eaf2; border: 1px solid #3a445b; border-radius: 8px; padding: 10px; box-shadow: 0 10px 28px rgba(0,0,0,0.45); display: none; box-sizing: border-box; }
    .popover-quote { font-size: 11.5px; color: #9fb0cc; background: rgba(0,0,0,0.28); border-left: 2px solid #5b8cff; padding: 4px 6px; margin-bottom: 8px; border-radius: 3px; max-height: 52px; overflow: hidden; }
    .popover textarea { width: 100%; min-height: 64px; box-sizing: border-box; resize: vertical; background: #0e1015; color: #e6eaf2; border: 1px solid #2a3142; border-radius: 6px; padding: 6px 8px; font-family: inherit; font-size: 12px; outline: none; }
    .popover textarea:focus { border-color: #5b8cff; }
    .popover-actions { display: flex; justify-content: flex-end; gap: 6px; margin-top: 8px; }
    .popover button { font-family: inherit; font-size: 12px; padding: 4px 10px; border-radius: 5px; border: 1px solid #2a3142; background: #1b202b; color: #e6eaf2; cursor: pointer; }
    .popover button.primary { background: #5b8cff; border-color: #5b8cff; color: #fff; font-weight: 600; }
    .pins-layer { position: fixed; inset: 0; pointer-events: none; }
    .pin { position: fixed; pointer-events: auto; min-width: 20px; height: 20px; padding: 0 5px; border-radius: 999px; background: #5b8cff; color: #fff; border: 2px solid #fff; font-size: 11px; font-weight: 700; display: flex; align-items: center; justify-content: center; cursor: pointer; box-shadow: 0 2px 8px rgba(0,0,0,0.4); transform: translate(-50%, -50%); }
    .pin:hover { background: #3b73f5; transform: translate(-50%, -50%) scale(1.1); }
  `;

  const hoverBox = document.createElement("div");
  hoverBox.className = "box";

  const activeBox = document.createElement("div");
  activeBox.className = "box active-target";

  const sidebarBox = document.createElement("div");
  sidebarBox.className = "box sidebar-hl";

  const tagBadge = document.createElement("div");
  tagBadge.className = "tag-badge";

  const floatBtn = document.createElement("button");
  floatBtn.type = "button";
  floatBtn.className = "float-btn";

  const popover = document.createElement("div");
  popover.className = "popover";

  const popQuote = document.createElement("div");
  popQuote.className = "popover-quote";

  const popTextarea = document.createElement("textarea");

  const popActions = document.createElement("div");
  popActions.className = "popover-actions";

  const cancelBtn = document.createElement("button");
  cancelBtn.type = "button";

  const saveBtn = document.createElement("button");
  saveBtn.type = "button";
  saveBtn.className = "primary";

  popActions.append(cancelBtn, saveBtn);
  popover.append(popQuote, popTextarea, popActions);

  const pinsLayer = document.createElement("div");
  pinsLayer.className = "pins-layer";

  shadow.append(style, pinsLayer, sidebarBox, activeBox, hoverBox, tagBadge, floatBtn, popover);

  function t(key) {
    return (I18N[lang] && I18N[lang][key]) || I18N.en[key] || key;
  }

  function applyLang() {
    floatBtn.textContent = t("addNote");
    popTextarea.placeholder = t("placeholder");
    saveBtn.textContent = t("save");
    cancelBtn.textContent = t("cancel");
  }

  function postToShell(msg) {
    _portPostMessage(msg);
  }

  function normalizeText(raw, limit) {
    const clean = (raw || "").replace(/\s+/g, " ").trim();
    if (!clean) return "";
    return clean.length > limit ? clean.slice(0, limit - 1) + "…" : clean;
  }

  function isMeaningfulSvgGroup(el) {
    if (!el || el.tagName.toLowerCase() !== "g") return false;
    if (el.id) return true;
    const cls = typeof el.className === "string" ? el.className : (el.className && el.className.baseVal) || "";
    return /\b(node|cluster|edgeLabel|actor|label|task|slice|legend)\b/i.test(cls);
  }

  function resolveTargetElement(node) {
    if (!node) return null;
    let el = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
    if (!el || el === host || host.contains(el)) return null;
    if (el === document.documentElement || el === document.body) return el;

    if (el instanceof SVGElement && el.tagName.toLowerCase() !== "svg") {
      let cur = el;
      let svgRoot = null;
      while (cur && cur !== document.body) {
        if (isMeaningfulSvgGroup(cur)) return cur;
        if (cur.tagName && cur.tagName.toLowerCase() === "svg") {
          svgRoot = cur;
          break;
        }
        cur = cur.parentElement;
      }
      if (svgRoot) return svgRoot;
    }
    return el;
  }

  const _INLINE_TAGS = new Set([
    "a", "abbr", "b", "cite", "code", "em", "i", "kbd", "mark",
    "q", "s", "small", "span", "strong", "sub", "sup", "time", "u"
  ]);

  function _uniqueDataSpotterId(el) {
    if (!el || !el.getAttribute) return "";
    const val = (el.getAttribute("data-spotter-id") || "").trim();
    if (!val) return "";
    try {
      if (document.querySelectorAll('[data-spotter-id="' + CSS.escape(val) + '"]').length === 1) {
        return val;
      }
    } catch (_) {}
    return "";
  }

  function _uniqueDomId(el) {
    if (!el || !el.id) return "";
    try {
      if (document.querySelectorAll("#" + CSS.escape(el.id)).length === 1) {
        return el.id;
      }
    } catch (_) {}
    return "";
  }

  function extractTargetId(el) {
    let cur = el;
    let steps = 0;
    while (cur && cur.nodeType === Node.ELEMENT_NODE && cur !== document.body && steps < 8) {
      const dataId = _uniqueDataSpotterId(cur);
      if (dataId) return "data-spotter-id:" + dataId;
      const domId = _uniqueDomId(cur);
      if (domId) return domId;
      if (!_INLINE_TAGS.has(cur.tagName.toLowerCase())) break;
      cur = cur.parentElement;
      steps += 1;
    }
    return "";
  }

  function findUniqueByTargetId(targetId) {
    const clean = (targetId || "").trim();
    if (!clean) return null;
    try {
      if (clean.startsWith("data-spotter-id:")) {
        const attrVal = clean.slice("data-spotter-id:".length);
        if (!attrVal) return null;
        const byData = document.querySelectorAll('[data-spotter-id="' + CSS.escape(attrVal) + '"]');
        if (byData.length === 1) return byData[0];
        if (byData.length > 1) return "ambiguous";
        return null;
      }
      const byId = document.querySelectorAll("#" + CSS.escape(clean));
      if (byId.length === 1) return byId[0];
      if (byId.length > 1) return "ambiguous";
    } catch (_) {}
    return null;
  }

  function buildSelector(el) {
    if (!el || el.nodeType !== Node.ELEMENT_NODE) return "";
    if (el === document.documentElement) return "html";
    const dataId = _uniqueDataSpotterId(el);
    if (dataId) {
      return '[data-spotter-id="' + CSS.escape(dataId) + '"]';
    }
    const domId = _uniqueDomId(el);
    if (domId) {
      return "#" + CSS.escape(domId);
    }

    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === Node.ELEMENT_NODE && cur !== document.documentElement && depth < 64) {
      const tag = CSS.escape(cur.tagName.toLowerCase());
      if (cur.id && document.querySelectorAll("#" + CSS.escape(cur.id)).length === 1) {
        parts.unshift("#" + CSS.escape(cur.id));
        break;
      }
      if (cur === document.body) {
        parts.unshift("body");
        break;
      }
      let part = tag;
      const parent = cur.parentElement;
      if (parent) {
        const siblings = Array.from(parent.children).filter((c) => c.tagName === cur.tagName);
        if (siblings.length > 1) {
          part += ":nth-of-type(" + (siblings.indexOf(cur) + 1) + ")";
        }
      }
      parts.unshift(part);
      if (parts.length >= 2) {
        try {
          if (document.querySelectorAll(parts.join(" > ")).length === 1) {
            break;
          }
        } catch (_) {}
      }
      cur = parent;
      depth += 1;
    }
    return parts.join(" > ");
  }

  function findNearestHeading(el, opts) {
    if (!el) return "";
    const excludeLabels = Boolean(opts && opts.excludeLabels);
    if (!excludeLabels && el.matches && el.matches("h1, h2, h3")) {
      return normalizeText(el.innerText || el.textContent, 120);
    }
    if (!excludeLabels && el.querySelector) {
      const inner = el.querySelector("h1, h2, h3");
      if (inner) return normalizeText(inner.innerText || inner.textContent, 120);
    }
    const headings = Array.from(document.querySelectorAll("h1, h2, h3"));
    let nearest = "";
    for (const h of headings) {
      if (excludeLabels && (h.closest("label") || h.closest("[data-spotter-choice]"))) {
        continue;
      }
      if (h === el || h.contains(el) || el.contains(h)) {
        return normalizeText(h.innerText || h.textContent, 120);
      }
      const pos = h.compareDocumentPosition(el);
      if (pos & Node.DOCUMENT_POSITION_FOLLOWING) {
        nearest = normalizeText(h.innerText || h.textContent, 120);
      } else {
        break;
      }
    }
    return nearest;
  }

  function describeElement(el) {
    const tag = el.tagName.toLowerCase();
    const idPart = el.id ? "#" + el.id : "";
    const clsRaw = typeof el.className === "string" ? el.className : (el.className && el.className.baseVal) || "";
    const clsPart = clsRaw
      .trim()
      .split(/\s+/)
      .filter(Boolean)
      .slice(0, 2)
      .map((c) => "." + c)
      .join("");
    return tag + idPart + clsPart;
  }

  function positionRectBox(boxEl, rect) {
    boxEl.style.display = "block";
    boxEl.style.left = rect.left + "px";
    boxEl.style.top = rect.top + "px";
    boxEl.style.width = Math.max(4, rect.width) + "px";
    boxEl.style.height = Math.max(4, rect.height) + "px";
  }

  function hideHover() {
    hoveredEl = null;
    hoverBox.style.display = "none";
    tagBadge.style.display = "none";
  }

  function updateHover(el) {
    if (!el || el === document.documentElement || el === document.body) {
      hideHover();
      return;
    }
    hoveredEl = el;
    const rect = el.getBoundingClientRect();
    positionRectBox(hoverBox, rect);
    tagBadge.textContent = describeElement(el);
    tagBadge.style.display = "block";
    tagBadge.style.left = Math.max(6, Math.min(window.innerWidth - 200, rect.left)) + "px";
    tagBadge.style.top = Math.max(6, rect.top > 26 ? rect.top - 24 : rect.bottom + 4) + "px";
  }

  function clampPopoverPosition(anchorRect) {
    const width = 290;
    const left = Math.max(8, Math.min(window.innerWidth - width - 8, anchorRect.left));
    const top = anchorRect.bottom + 170 < window.innerHeight
      ? anchorRect.bottom + 8
      : Math.max(8, anchorRect.top - 165);
    popover.style.left = left + "px";
    popover.style.top = top + "px";
  }

  function renderActiveTarget() {
    if (!pendingDraft) {
      activeBox.style.display = "none";
      return;
    }
    if (pendingTargetEl && document.documentElement.contains(pendingTargetEl)) {
      positionRectBox(activeBox, pendingTargetEl.getBoundingClientRect());
    }
  }

  function openPopover(draft, anchorRect, targetEl) {
    pendingDraft = draft;
    pendingTargetEl = targetEl || null;
    floatBtn.style.display = "none";
    popQuote.textContent = draft.quote || draft.selector;
    popTextarea.value = "";
    popover.style.display = "block";
    if (pendingTargetEl) {
      positionRectBox(activeBox, pendingTargetEl.getBoundingClientRect());
    } else if (anchorRect) {
      positionRectBox(activeBox, anchorRect);
    }
    clampPopoverPosition(anchorRect);
    setTimeout(() => popTextarea.focus(), 0);
  }

  function closePopover() {
    pendingDraft = null;
    pendingTargetEl = null;
    activeBox.style.display = "none";
    popover.style.display = "none";
    popTextarea.value = "";
  }

  function submitPopover() {
    if (!pendingDraft) return;
    const comment = popTextarea.value.trim();
    if (!comment) return;
    const payload = Object.assign({}, pendingDraft, { comment });
    closePopover();
    window.getSelection()?.removeAllRanges();
    postToShell({ type: "spotter:add_annotation", payload });
  }

  function buildDraft(kind, el, quoteOverride) {
    const quote = normalizeText(quoteOverride || el.innerText || el.textContent, 160);
    const heading = findNearestHeading(el);
    const selector = buildSelector(el);
    const target_id = extractTargetId(el);
    const html_snippet = normalizeText(el.outerHTML, 300);
    return { kind, quote, heading, selector, target_id, html_snippet };
  }

  function isDirectTarget(el, original) {
    const selector = original && original.selector;
    if (!selector) return true;
    try {
      return el.matches(selector);
    } catch (_) {
      return true;
    }
  }

  function matchesCapturedText(el, original) {
    if (!original || !original.quote) return true;
    const text = el.innerText || el.textContent;
    if (original.kind === "element" && isDirectTarget(el, original)) {
      return normalizeText(text, 160) === original.quote;
    }
    // Text selections and inline children promoted to a parent block ID match by substring.
    const quote = original.quote;
    const fragment = quote.length === 160 && quote.endsWith("…") ? quote.slice(0, -1) : quote;
    return normalizeText(text, Infinity).includes(fragment);
  }

  // A positional selector can point to a different block after a reload.
  function historyTarget(selector, original) {
    if (!selector) return null;
    const matches = document.querySelectorAll(selector);
    if (matches.length !== 1) return null;
    const el = matches[0];
    if (original.heading && findNearestHeading(el) !== original.heading) return null;
    if (original.html_snippet && normalizeText(el.outerHTML, 300) !== original.html_snippet) return null;
    if (!original.quote) return original.html_snippet ? el : null;
    return matchesCapturedText(el, original) ? el : null;
  }

  function clearSidebarHighlight() {
    if (historyFrame !== null) cancelAnimationFrame(historyFrame);
    historyFrame = null;
    sidebarHighlightEl = null;
    sidebarBox.style.display = "none";
  }

  function visibleRect(el) {
    const rect = el.getBoundingClientRect();
    if (!rect.width || !rect.height || getComputedStyle(el).visibility !== "visible") return null;
    if (el.checkVisibility && !el.checkVisibility({ opacityProperty: true })) return null;
    return rect;
  }

  function highlightSource(msg) {
    // Crossing the drafts or history panel must not interrupt a click jump.
    if ((msg.draftHover || msg.hover) && historyFrame !== null) return;
    clearSidebarHighlight();
    const hasTargetId = Boolean(msg.original && msg.original.target_id);
    if (!msg.selector && !hasTargetId) return;

    let el = null;
    let isUpdated = false;
    if (msg.original && hasTargetId) {
      const found = findUniqueByTargetId(msg.original.target_id);
      if (found === null || found === "ambiguous") {
        if (!msg.hover) {
          postToShell({
            type: "spotter:source_unavailable",
            reason: found === "ambiguous" ? "ambiguous" : "deleted"
          });
        }
        return;
      }
      el = found;
      const checkOrig = Object.assign({}, msg.original, {
        selector: msg.selector || msg.original.selector || ""
      });
      if (msg.original.quote && !matchesCapturedText(el, checkOrig)) {
        isUpdated = true;
      }
    } else if (msg.original) {
      el = historyTarget(msg.selector, msg.original);
      if (!el) {
        if (!msg.hover) postToShell({ type: "spotter:source_unavailable" });
        return;
      }
    } else {
      el = document.querySelector(msg.selector);
      if (!el) return;
    }

    if (msg.hover) {
      const rect = visibleRect(el);
      if (!rect) return;
      sidebarHighlightEl = el;
      positionRectBox(sidebarBox, rect);
      return;
    }

    if (msg.original) {
      // Only reveal verified targets. Leave the disclosure closed for its own summary.
      for (let child = el; child.parentElement; child = child.parentElement) {
        const parent = child.parentElement;
        if (parent.localName === "details" && child !== parent.querySelector(":scope > summary")) {
          parent.open = true;
        }
      }
      if (!visibleRect(el)) {
        postToShell({ type: "spotter:source_unavailable", hidden: true });
        return;
      }
    }
    if (msg.scrollIntoView) el.scrollIntoView({ behavior: "smooth", block: "center" });
    if (isUpdated) {
      postToShell({ type: "spotter:source_updated" });
    }
    if (!msg.original) {
      sidebarHighlightEl = el;
      positionRectBox(sidebarBox, el.getBoundingClientRect());
      return;
    }
    // Follow smooth scrolling and stop immediately if the source disappears.
    const until = performance.now() + 2000;
    function draw() {
      const rect = visibleRect(el);
      if (!rect || performance.now() >= until) return clearSidebarHighlight();
      positionRectBox(sidebarBox, rect);
      historyFrame = requestAnimationFrame(draw);
    }
    draw();
  }

  function renderPins() {
    pinsLayer.innerHTML = "";
    for (const pin of pins) {
      if (!pin.selector) continue;
      let target = null;
      try {
        target = document.querySelector(pin.selector);
      } catch (_) {
        target = null;
      }
      if (!target) continue;
      const rect = target.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) continue;
      if (
        rect.bottom < 0 ||
        rect.top > window.innerHeight ||
        rect.right < 0 ||
        rect.left > window.innerWidth
      ) {
        continue;
      }

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "pin";
      btn.textContent = "#" + pin.index;
      btn.style.left = Math.max(12, Math.min(window.innerWidth - 12, rect.right - 4)) + "px";
      btn.style.top = Math.max(12, Math.min(window.innerHeight - 12, rect.top + 4)) + "px";
      btn.addEventListener("click", (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        postToShell({ type: "spotter:focus_annotation", id: pin.id });
      });
      pinsLayer.appendChild(btn);
    }
  }

  function renderHighlights() {
    if (sidebarHighlightEl && document.documentElement.contains(sidebarHighlightEl)) {
      positionRectBox(sidebarBox, sidebarHighlightEl.getBoundingClientRect());
    } else if (historyFrame === null) {
      sidebarHighlightEl = null;
      sidebarBox.style.display = "none";
    }
    if (hoveredEl && document.documentElement.contains(hoveredEl) && (pickerEnabled || altHeld) && !pendingDraft) {
      updateHover(hoveredEl);
    } else if (hoveredEl && !pendingDraft) {
      hideHover();
    }
    renderActiveTarget();
  }

  function schedulePinRender() {
    if (scrollRaf) return;
    scrollRaf = requestAnimationFrame(() => {
      scrollRaf = null;
      renderPins();
      renderHighlights();
    });
  }

  cancelBtn.addEventListener("click", closePopover);
  saveBtn.addEventListener("click", submitPopover);

  popTextarea.addEventListener("keydown", (ev) => {
    if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") {
      ev.preventDefault();
      submitPopover();
    } else if (ev.key === "Escape") {
      ev.preventDefault();
      ev.stopPropagation();
      closePopover();
    }
  });

  document.addEventListener("mousemove", (ev) => {
    lastMouseX = ev.clientX;
    lastMouseY = ev.clientY;
    altHeld = ev.altKey;
    if (pendingDraft) return;
    if (!pickerEnabled && !altHeld) {
      if (hoveredEl) hideHover();
      return;
    }
    const target = resolveTargetElement(document.elementFromPoint(ev.clientX, ev.clientY));
    if (target !== hoveredEl) {
      updateHover(target);
    }
  }, true);

  document.addEventListener("click", (ev) => {
    if (ev.composedPath().includes(host)) return;
    if (pendingDraft) {
      ev.preventDefault();
      ev.stopPropagation();
      if (popTextarea.value.trim()) {
        popTextarea.focus();
        popover.style.borderColor = "#5b8cff";
        setTimeout(() => { popover.style.borderColor = ""; }, 400);
      } else {
        closePopover();
      }
      return;
    }
    if (!pickerEnabled && !ev.altKey) {
      return;
    }

    const target = resolveTargetElement(ev.target);
    if (!target) return;
    ev.preventDefault();
    ev.stopPropagation();
    hideHover();
    openPopover(buildDraft("element", target), target.getBoundingClientRect(), target);
  }, true);

  document.addEventListener("click", (ev) => {
    const rawTarget = ev.target && ev.target.closest ? ev.target : null;
    if (rawTarget) {
      const labelEl = rawTarget.closest("label");
      const ctrl = rawTarget.tagName === "INPUT" ? rawTarget : (labelEl ? labelEl.control : null);
      if (ctrl && (ctrl.type === "radio" || ctrl.type === "checkbox")) {
        if (ev.isTrusted) {
          markTrustedActivation(ctrl);
        } else if (rawTarget.tagName === "INPUT" && !recentTrustedLabelClicks.has(ctrl)) {
          clearTrustedActivation(ctrl);
        }
      }
    }
    if (ev.defaultPrevented || ev.composedPath().includes(host) || pickerEnabled || ev.altKey || pendingDraft) {
      return;
    }
    const commitBtn = ev.target && ev.target.closest ? ev.target.closest("[data-spotter-commit]") : null;
    if (commitBtn) {
      if (!ev.isTrusted) return;
      ev.preventDefault();
      const scope = resolveCommitScope(commitBtn);
      if (!scope.bound) {
        postToShell({ type: "spotter:commit_unbound" });
        return;
      }
      const selectedInputs = scope.inputs.filter((inp) => inp.checked && interactedInputs.has(inp));
      if (selectedInputs.length === 0) {
        postToShell({ type: "spotter:commit_empty" });
        return;
      }
      const allInputs = getChoiceInputs();
      const targetAnchor =
        scope.container ||
        commitBtn.closest("[data-spotter-question], form, fieldset, section") ||
        commitBtn;
      const target_id = extractTargetId(targetAnchor);
      const committed = selectedInputs.map((inp) => {
        const idx = allInputs.indexOf(inp);
        const question = extractChoiceQuestion(inp);
        const label = extractChoiceLabel(inp);
        return {
          key: buildChoiceKey(inp, idx, question, label),
          kind: inp.type,
          inputId: inp.id || "",
          formId: formId(inp),
          group: inp.name || "",
          question,
          label,
          value: inp.value || "",
          target_id
        };
      });
      const commitId = "c" + nextCommitId++;
      pendingCommits.set(
        commitId,
        selectedInputs.map((inp) => ({ input: inp, seq: getInputSeq(inp) }))
      );
      postToShell({ type: "spotter:commit_choices", commitId, choices: committed });
      return;
    }
    const link = ev.target && ev.target.closest ? ev.target.closest("a[href]") : null;
    if (!link || link.hasAttribute("download")) return;
    const rawHref = (link.getAttribute("href") || "").trim();
    if (!rawHref || rawHref.startsWith("#")) return;
    try {
      const url = new URL(rawHref, window.location.href);
      if (url.protocol === "http:" || url.protocol === "https:") {
        if (
          url.origin === window.location.origin &&
          url.pathname === window.location.pathname &&
          url.search === window.location.search &&
          url.hash
        ) {
          return;
        }
        ev.preventDefault();
        postToShell({ type: "spotter:open_link", url: url.href });
      }
    } catch (_) {}
  }, false);

  document.addEventListener("submit", (ev) => {
    const submitter = ev.submitter || null;
    if (submitter && submitter.closest && submitter.closest("[data-spotter-commit]")) {
      ev.preventDefault();
    }
  }, true);

  let cspScriptViolations = 0;
  document.addEventListener("securitypolicyviolation", (ev) => {
    const dir = ev.effectiveDirective || ev.violatedDirective || "";
    if (dir.startsWith("script-src")) {
      cspScriptViolations += 1;
      postToShell({ type: "spotter:csp_script_blocked", count: cspScriptViolations });
    }
  });

  document.addEventListener("mouseup", (ev) => {
    if (ev.composedPath().includes(host) || pickerEnabled || ev.altKey) return;
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
      floatBtn.style.display = "none";
      return;
    }
    const text = normalizeText(sel.toString(), 160);
    if (text.length < 2) {
      floatBtn.style.display = "none";
      return;
    }
    const range = sel.getRangeAt(0);
    const anchorEl = resolveTargetElement(range.commonAncestorContainer);
    if (!anchorEl) return;

    const rect = range.getBoundingClientRect();
    if (rect.width === 0 && rect.height === 0) {
      floatBtn.style.display = "none";
      return;
    }
    floatBtn.style.display = "block";
    floatBtn.style.left = Math.max(8, Math.min(window.innerWidth - 110, rect.right - 30)) + "px";
    floatBtn.style.top = Math.max(8, rect.top > 34 ? rect.top - 32 : rect.bottom + 6) + "px";

    floatBtn.onclick = (btnEv) => {
      btnEv.preventDefault();
      btnEv.stopPropagation();
      openPopover(buildDraft("text", anchorEl, text), rect, anchorEl);
    };
  });

  document.addEventListener("mousedown", (ev) => {
    if (ev.composedPath().includes(host)) return;
    floatBtn.style.display = "none";
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Alt") {
      altHeld = true;
      if (!pickerEnabled && !pendingDraft && lastMouseX !== null && lastMouseY !== null) {
        const target = resolveTargetElement(document.elementFromPoint(lastMouseX, lastMouseY));
        updateHover(target);
      }
      return;
    }

    if (ev.key === "Escape") {
      if (pendingDraft) {
        closePopover();
        return;
      }
      if (pickerEnabled) {
        pickerEnabled = false;
        hideHover();
        postToShell({ type: "spotter:picker_state", enabled: false });
      }
      return;
    }

    if (pendingDraft) {
      return;
    }
    const origin = (ev.composedPath && ev.composedPath()[0]) || ev.target;
    if (isTextEditable(origin)) {
      return;
    }
    if ((ev.code === "KeyI" || ev.key === "i" || ev.key === "I") && !ev.metaKey && !ev.ctrlKey && !ev.altKey) {
      ev.preventDefault();
      pickerEnabled = !pickerEnabled;
      if (!pickerEnabled) hideHover();
      postToShell({ type: "spotter:picker_state", enabled: pickerEnabled });
    }
  });

  document.addEventListener("keyup", (ev) => {
    if (ev.key === "Alt") {
      altHeld = false;
      if (!pickerEnabled) hideHover();
    }
  });

  window.addEventListener("blur", () => {
    altHeld = false;
    if (!pickerEnabled) {
      hideHover();
    }
  });

  function isTextEditable(el) {
    if (!el) return false;
    if (el.isContentEditable) return true;
    const tag = el.tagName;
    if (tag === "TEXTAREA" || tag === "SELECT") return true;
    if (tag === "INPUT") {
      const inputType = (el.type || "text").toLowerCase();
      return !["radio", "checkbox", "button", "submit", "reset", "range", "color"].includes(inputType);
    }
    return false;
  }

  window.addEventListener("scroll", () => {
    schedulePinRender();
    const now = Date.now();
    if (now - lastScrollSent >= 150) {
      lastScrollSent = now;
      if (scrollFlushTimer) {
        clearTimeout(scrollFlushTimer);
        scrollFlushTimer = null;
      }
      postToShell({ type: "spotter:scroll", y: window.scrollY });
    } else if (!scrollFlushTimer) {
      scrollFlushTimer = setTimeout(() => {
        scrollFlushTimer = null;
        lastScrollSent = Date.now();
        postToShell({ type: "spotter:scroll", y: window.scrollY });
      }, 150);
    }
  }, { passive: true });

  document.addEventListener("scroll", schedulePinRender, { capture: true, passive: true });

  window.addEventListener("resize", schedulePinRender, { passive: true });

  _port.addEventListener("message", (event) => {
    const msg = event.data;
    if (!msg || typeof msg !== "object") return;

    if (msg.type === "spotter:set_lang" && msg.lang) {
      lang = msg.lang === "ru" ? "ru" : "en";
      applyLang();
    } else if (msg.type === "spotter:set_picker") {
      pickerEnabled = Boolean(msg.enabled);
      if (!pickerEnabled) hideHover();
    } else if (msg.type === "spotter:restore_scroll" && typeof msg.y === "number") {
      window.scrollTo(0, msg.y);
      requestAnimationFrame(() => window.scrollTo(0, msg.y));
    } else if (msg.type === "spotter:sync_pins" && Array.isArray(msg.pins)) {
      pins = msg.pins;
      schedulePinRender();
    } else if (msg.type === "spotter:uncheck_choice" && msg.choice && typeof msg.choice === "object") {
      const inputs = getChoiceInputs();
      uncheckChoiceTargets(inputs, msg.choice);
      emitChoices(null, { synced: true });
    } else if (msg.type === "spotter:clear_choices" && Array.isArray(msg.choices)) {
      if (msg.commitId && pendingCommits.has(msg.commitId)) {
        const refs = pendingCommits.get(msg.commitId);
        pendingCommits.delete(msg.commitId);
        for (const ref of refs) {
          if (ref.input && ref.input.isConnected && getInputSeq(ref.input) === ref.seq) {
            ref.input.checked = false;
            interactedInputs.delete(ref.input);
          }
        }
        emitChoices(null, { synced: true });
      } else {
        const inputs = getChoiceInputs();
        const opts = { exactOnly: Boolean(msg.exactOnly) };
        for (const c of msg.choices) {
          uncheckChoiceTargets(inputs, c, opts);
        }
        emitChoices(null, { synced: true });
      }
    } else if (msg.type === "spotter:restore_choices" && Array.isArray(msg.choices)) {
      const inputs = getChoiceInputs();
      if (Array.isArray(msg.unchecked)) {
        for (const u of msg.unchecked) {
          uncheckChoiceTargets(inputs, u);
        }
      }
      for (const saved of msg.choices) {
        if (!saved || typeof saved !== "object") continue;
        const matched = findMatchingChoiceInput(inputs, saved);
        if (matched) {
          matched.checked = true;
          interactedInputs.add(matched);
          if (matched.name) {
            interactedGroups.add(groupKey(matched));
          }
        }
      }
      emitChoices(null, { restored: true });
    } else if (msg.type === "spotter:check_targets" && Array.isArray(msg.targets)) {
      const states = {};
      for (const entry of msg.targets) {
        if (!entry || !entry.item_id || !entry.target_id) continue;
        const found = findUniqueByTargetId(entry.target_id);
        if (found === null) {
          states[entry.item_id] = "deleted";
        } else if (found === "ambiguous") {
          states[entry.item_id] = "ambiguous";
        } else if (entry.quote && !matchesCapturedText(found, entry)) {
          states[entry.item_id] = "updated";
        } else {
          states[entry.item_id] = "ok";
        }
      }
      postToShell({ type: "spotter:target_states", states });
    } else if (msg.type === "spotter:highlight") {
      try {
        highlightSource(msg);
      } catch (_) {
        clearSidebarHighlight();
        if (msg.original) postToShell({ type: "spotter:source_unavailable" });
      }
    }
  });
  _port.start();

  const interactedGroups = new Set();
  const interactedInputs = new Set();
  const trustedActivationInputs = new Map();
  const trustedActivationGroups = new Map();
  const recentTrustedLabelClicks = new WeakSet();
  let nextActivationToken = 1;
  let nextCommitId = 1;
  const pendingCommits = new Map();
  const inputChangeSeq = new WeakMap();

  function getInputSeq(input) {
    return inputChangeSeq.get(input) || 0;
  }

  function bumpInputSeq(input) {
    const next = getInputSeq(input) + 1;
    inputChangeSeq.set(input, next);
    return next;
  }

  function clearTrustedActivation(ctrl) {
    trustedActivationInputs.delete(ctrl);
    if (ctrl.type === "radio" && ctrl.name) {
      trustedActivationGroups.delete(groupKey(ctrl));
    }
  }

  function markTrustedActivation(ctrl) {
    const token = nextActivationToken++;
    trustedActivationInputs.set(ctrl, token);
    recentTrustedLabelClicks.add(ctrl);
    const gKey = ctrl.type === "radio" && ctrl.name ? groupKey(ctrl) : null;
    if (gKey) trustedActivationGroups.set(gKey, token);
    setTimeout(() => {
      if (trustedActivationInputs.get(ctrl) === token) {
        trustedActivationInputs.delete(ctrl);
        recentTrustedLabelClicks.delete(ctrl);
      }
      if (gKey && trustedActivationGroups.get(gKey) === token) {
        trustedActivationGroups.delete(gKey);
      }
    }, 0);
  }

  function consumeTrustedActivation(ctrl) {
    if (trustedActivationInputs.has(ctrl)) {
      clearTrustedActivation(ctrl);
      return true;
    }
    if (ctrl.type === "radio" && ctrl.name && trustedActivationGroups.has(groupKey(ctrl))) {
      trustedActivationGroups.delete(groupKey(ctrl));
      return true;
    }
    return false;
  }

  document.addEventListener("keydown", (ev) => {
    if (!ev.isTrusted) return;
    const target = ev.target;
    if (!target || target.tagName !== "INPUT") return;
    if (target.type !== "radio" && target.type !== "checkbox") return;
    if (
      ev.key === "ArrowUp" ||
      ev.key === "ArrowDown" ||
      ev.key === "ArrowLeft" ||
      ev.key === "ArrowRight"
    ) {
      markTrustedActivation(target);
    }
  }, true);

  document.addEventListener("keyup", (ev) => {
    if (!ev.isTrusted) return;
    const target = ev.target;
    if (!target || target.tagName !== "INPUT") return;
    if (target.type !== "radio" && target.type !== "checkbox") return;
    if (ev.key === " " || ev.key === "Spacebar") {
      markTrustedActivation(target);
    }
  }, true);

  function formId(input) {
    const form = input.form;
    if (!form) return "";
    if (form.id) return "id:" + form.id;
    if (form.name && document.forms.namedItem(form.name) === form) return "name:" + form.name;
    return "index:" + Array.prototype.indexOf.call(document.forms, form);
  }

  function groupKey(input) {
    return JSON.stringify([formId(input), input.type, input.name]);
  }

  function isExplicitSpotterChoice(input) {
    return input.hasAttribute("data-spotter-choice") || Boolean(input.closest("[data-spotter-choice]"));
  }

  function extractChoiceLabel(input) {
    if (input.dataset && input.dataset.spotterLabel) {
      return normalizeText(input.dataset.spotterLabel, 120);
    }
    const aria = input.getAttribute("aria-label");
    if (aria) {
      return normalizeText(aria, 120);
    }
    let labelEl = null;
    if (input.id) {
      try {
        labelEl = document.querySelector('label[for="' + CSS.escape(input.id) + '"]');
      } catch (_) {
        labelEl = null;
      }
    }
    if (!labelEl) {
      labelEl = input.closest("label");
    }
    if (labelEl) {
      const heading = labelEl.querySelector("h2, h3, h4, strong");
      if (heading) {
        const headingText = normalizeText(heading.innerText || heading.textContent, 120);
        if (headingText) return headingText;
      }
      const fullText = normalizeText(labelEl.innerText || labelEl.textContent, 120);
      if (fullText) return fullText;
    }
    const val = (input.value || "").trim();
    if (val && val.toLowerCase() !== "on") {
      return normalizeText(val, 120);
    }
    return input.name || "option";
  }

  function extractChoiceQuestion(input) {
    if (input.dataset && input.dataset.spotterQuestion) {
      return normalizeText(input.dataset.spotterQuestion, 120);
    }
    const holder = input.closest("[data-spotter-question]");
    if (holder) {
      const q = holder.getAttribute("data-spotter-question");
      if (q) return normalizeText(q, 120);
    }
    const fs = input.closest("fieldset");
    if (fs) {
      const legend = fs.querySelector(":scope > legend") || fs.querySelector("legend");
      if (legend) {
        const legendText = normalizeText(legend.innerText || legend.textContent, 120);
        if (legendText) return legendText;
      }
    }
    const heading = findNearestHeading(input, { excludeLabels: true });
    if (heading) return heading;
    return input.name || "";
  }

  function uncheckChoiceTargets(inputs, saved, opts) {
    if (!saved || typeof saved !== "object") return;
    if (!(opts && opts.exactOnly) && saved.kind === "radio" && saved.group) {
      for (const input of inputs) {
        if (input.type === "radio" && input.name === saved.group && formId(input) === saved.formId) {
          input.checked = false;
          interactedInputs.delete(input);
        }
      }
      return;
    }
    const matched = findMatchingChoiceInput(inputs, saved);
    if (matched) {
      matched.checked = false;
      interactedInputs.delete(matched);
    }
  }

  function findMatchingChoiceInput(inputs, saved) {
    if (!saved || typeof saved !== "object") return null;
    inputs = inputs.filter((input) => formId(input) === (saved.formId || ""));
    if (saved.inputId) {
      const byId = inputs.find(
        (input) => input.id === saved.inputId && (!saved.kind || input.type === saved.kind)
      );
      if (byId) return byId;
    }
    if (saved.group && saved.value && String(saved.value).toLowerCase() !== "on") {
      const byGroupVal = inputs.find(
        (input) =>
          input.type === (saved.kind || input.type) &&
          input.name === saved.group &&
          input.value === saved.value
      );
      if (byGroupVal) return byGroupVal;
    }
    const byExact = inputs.find(
      (input) =>
        (!saved.kind || input.type === saved.kind) &&
        (input.name || "") === (saved.group || "") &&
        extractChoiceQuestion(input) === (saved.question || "") &&
        extractChoiceLabel(input) === (saved.label || "")
    );
    if (byExact) return byExact;
    return inputs.find(
      (input) =>
        (!saved.kind || input.type === saved.kind) &&
        extractChoiceQuestion(input) === (saved.question || "") &&
        extractChoiceLabel(input) === (saved.label || "")
    ) || null;
  }

  function getChoiceInputs() {
    return Array.from(document.querySelectorAll('input[type="radio"], input[type="checkbox"]')).filter(
      (input) =>
        !host.contains(input) &&
        !input.hasAttribute("data-spotter-ignore") &&
        !input.closest("[data-spotter-ignore]")
    );
  }

  function buildChoiceKey(input, idx, question, label) {
    const group = groupKey(input);
    if (input.type === "radio" && input.name) {
      return "radio:" + group;
    }
    if (input.id) {
      return "item:id:" + input.id;
    }
    const val = (input.value || "").trim();
    if (val && val.toLowerCase() !== "on") {
      return "item:" + input.type + ":" + group + ":" + val + ":" + question + ":" + label;
    }
    return "item:" + input.type + ":" + group + ":" + idx + ":" + label;
  }

  function resolveCommitScope(btn) {
    if (!btn) return { bound: false, inputs: [], container: null };
    const group = (btn.getAttribute("data-spotter-commit") || "").trim();
    const allInputs = getChoiceInputs();
    if (group) {
      const ownerForm = btn.form || btn.closest("form");
      if (ownerForm) {
        const byName = allInputs.filter((inp) => inp.form === ownerForm && inp.name === group);
        if (byName.length > 0) return { bound: true, inputs: byName, container: ownerForm };
      }
      let scopeEl = null;
      try {
        const byScope = document.querySelectorAll(
          '[data-spotter-commit-scope="' + CSS.escape(group) + '"]'
        );
        if (byScope.length === 1) {
          scopeEl = byScope[0];
        } else if (byScope.length === 0) {
          const byId = document.querySelectorAll("#" + CSS.escape(group));
          if (byId.length === 1) {
            scopeEl = byId[0];
          }
        }
      } catch (_) {
        scopeEl = null;
      }
      if (scopeEl) {
        return {
          bound: true,
          inputs: allInputs.filter((inp) => scopeEl.contains(inp)),
          container: scopeEl
        };
      }
      return { bound: false, inputs: [], container: null };
    }
    const container = btn.closest("form, fieldset, [data-spotter-question], section");
    if (!container) return { bound: false, inputs: [], container: null };
    return {
      bound: true,
      inputs: allInputs.filter((inp) => container.contains(inp)),
      container
    };
  }

  function resolveCommitScopeInputs(btn) {
    return resolveCommitScope(btn).inputs;
  }

  function isInCommitScope(input) {
    const buttons = document.querySelectorAll("[data-spotter-commit]");
    for (const btn of buttons) {
      if (resolveCommitScopeInputs(btn).includes(input)) {
        return true;
      }
    }
    return false;
  }

  function clearInitialDefaultChoices() {
    const inputs = getChoiceInputs();
    for (const input of inputs) {
      if (isExplicitSpotterChoice(input) && input.checked && !interactedInputs.has(input)) {
        input.checked = false;
      }
    }
  }

  function collectChoices() {
    const inputs = getChoiceInputs();
    const out = [];
    for (let i = 0; i < inputs.length; i += 1) {
      const input = inputs[i];
      if (!input.checked) continue;
      if (!interactedInputs.has(input)) continue;
      if (isInCommitScope(input)) continue;

      const group = input.name || "";
      const question = extractChoiceQuestion(input);
      const label = extractChoiceLabel(input);
      const value = input.value || "";
      const kind = input.type;
      const inputId = input.id || "";
      const key = buildChoiceKey(input, i, question, label);
      out.push({ key, kind, inputId, formId: formId(input), group, question, label, value });
    }
    return out;
  }

  function emitChoices(changedInput, opts) {
    let changedKey = null;
    let changedGroup = null;
    let changedChoice = null;
    let uncheckedChoice = null;
    if (changedInput) {
      const inputs = getChoiceInputs();
      const idx = inputs.indexOf(changedInput);
      const question = extractChoiceQuestion(changedInput);
      const label = extractChoiceLabel(changedInput);
      const choiceObj = {
        kind: changedInput.type,
        inputId: changedInput.id || "",
        formId: formId(changedInput),
        group: changedInput.name || "",
        question,
        label,
        value: changedInput.value || ""
      };
      changedKey = buildChoiceKey(changedInput, idx, question, label);
      if (changedInput.type === "radio" && changedInput.name) {
        changedGroup = changedInput.name;
      }
      if (changedInput.checked) {
        changedChoice = choiceObj;
      } else if (changedInput.type === "checkbox") {
        uncheckedChoice = choiceObj;
      }
    }
    postToShell({
      type: "spotter:choices",
      choices: collectChoices(),
      changedGroup,
      changedKey,
      changedChoice,
      uncheckedChoice,
      restored: Boolean(opts && opts.restored),
      synced: Boolean(opts && opts.synced)
    });
  }

  document.addEventListener("change", (ev) => {
    const target = ev.target;
    if (!target || target.tagName !== "INPUT") return;
    if (target.type !== "radio" && target.type !== "checkbox") return;
    if (host.contains(target)) return;
    if (target.hasAttribute("data-spotter-ignore") || target.closest("[data-spotter-ignore]")) return;

    bumpInputSeq(target);
    if (!ev.isTrusted || !consumeTrustedActivation(target)) return;

    if (target.checked) {
      interactedInputs.add(target);
    } else {
      interactedInputs.delete(target);
    }
    if (target.name) {
      interactedGroups.add(groupKey(target));
    }
    if (!isInCommitScope(target)) {
      emitChoices(target);
    } else {
      emitChoices(null, { synced: true });
    }
  }, true);

  applyLang();
  function notifyReady() {
    document.documentElement.appendChild(host);
    clearInitialDefaultChoices();
    postToShell({ type: "spotter:ready", revision: "__SPOTTER_REVISION__" });
    emitChoices(null);
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", notifyReady, { once: true });
  } else {
    notifyReady();
  }
})();
