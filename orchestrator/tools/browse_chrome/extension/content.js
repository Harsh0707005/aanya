/**
 * Page-side operations for Aanya Bridge.
 * Protocol: {id, action, params} -> {id, ok:true, result} | {id, ok:false, error}
 *
 * Limitation: iframes are best-effort only — this script runs in the top frame;
 * selectors inside cross-origin iframes are not reachable.
 */

(function () {
  "use strict";

  function reply(msg, ok, payload) {
    return { id: msg.id, ok: ok, ...(ok ? { result: payload } : { error: payload }) };
  }

  function qsAll(selector) {
    try {
      return Array.from(document.querySelectorAll(selector));
    } catch (e) {
      throw new Error("invalid selector: " + selector + " (" + e.message + ")");
    }
  }

  function resolveEl(selector, index) {
    if (!selector) throw new Error("selector is required");
    const nodes = qsAll(selector);
    if (nodes.length === 0) {
      throw new Error("selector not found: " + selector);
    }
    const i = Math.max(0, index || 0);
    const el = nodes[Math.min(i, nodes.length - 1)];
    const note =
      nodes.length > 1
        ? " (matched " + nodes.length + " elements; using index " + i + ")"
        : "";
    return { el, note };
  }

  function centerPoint(el) {
    const r = el.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
  }

  function dispatchMouse(el, type, x, y) {
    const opts = {
      bubbles: true,
      cancelable: true,
      view: window,
      clientX: x,
      clientY: y,
      button: 0,
      buttons: type === "mouseup" || type === "click" ? 0 : 1,
    };
    el.dispatchEvent(new MouseEvent(type, opts));
  }

  async function doClick(params) {
    const { el, note } = resolveEl(params.selector, params.index);
    el.scrollIntoView({ block: "center", inline: "center" });
    await new Promise((r) => setTimeout(r, 50));
    const { x, y } = centerPoint(el);
    dispatchMouse(el, "mousemove", x, y);
    dispatchMouse(el, "mousedown", x, y);
    dispatchMouse(el, "mouseup", x, y);
    dispatchMouse(el, "click", x, y);
    return { clicked: true, tag: el.tagName, note: note.trim() || undefined };
  }

  function setNativeValue(el, value) {
    const proto =
      el instanceof HTMLTextAreaElement
        ? HTMLTextAreaElement.prototype
        : HTMLInputElement.prototype;
    const desc = Object.getOwnPropertyDescriptor(proto, "value");
    if (desc && desc.set) desc.set.call(el, value);
    else el.value = value;
  }

  async function doType(params) {
    const { el, note } = resolveEl(params.selector, params.index);
    const text = params.text == null ? "" : String(params.text);
    const opts = params.options || {};
    el.focus();
    if (opts.clear !== false) {
      setNativeValue(el, "");
      el.dispatchEvent(new Event("input", { bubbles: true }));
    }
    // Character-by-character so frameworks see key events + value updates.
    let current = opts.clear === false ? el.value || "" : "";
    for (const ch of text) {
      el.dispatchEvent(
        new KeyboardEvent("keydown", { key: ch, bubbles: true, cancelable: true })
      );
      el.dispatchEvent(
        new KeyboardEvent("keypress", { key: ch, bubbles: true, cancelable: true })
      );
      current += ch;
      setNativeValue(el, current);
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(
        new KeyboardEvent("keyup", { key: ch, bubbles: true, cancelable: true })
      );
    }
    el.dispatchEvent(new Event("change", { bubbles: true }));
    if (opts.submit) {
      const form = el.form || el.closest("form");
      if (form) form.requestSubmit ? form.requestSubmit() : form.submit();
    }
    return { typed: text.length, note: note.trim() || undefined };
  }

  function doPressKey(params) {
    const key = params.key || "Enter";
    const target = document.activeElement || document.body;
    const common = {
      Enter: { key: "Enter", code: "Enter", keyCode: 13 },
      Tab: { key: "Tab", code: "Tab", keyCode: 9 },
      Escape: { key: "Escape", code: "Escape", keyCode: 27 },
      Backspace: { key: "Backspace", code: "Backspace", keyCode: 8 },
      ArrowUp: { key: "ArrowUp", code: "ArrowUp", keyCode: 38 },
      ArrowDown: { key: "ArrowDown", code: "ArrowDown", keyCode: 40 },
      ArrowLeft: { key: "ArrowLeft", code: "ArrowLeft", keyCode: 37 },
      ArrowRight: { key: "ArrowRight", code: "ArrowRight", keyCode: 39 },
    };
    const info = common[key] || { key: key, code: key, keyCode: 0 };
    const base = {
      key: info.key,
      code: info.code,
      keyCode: info.keyCode,
      which: info.keyCode,
      bubbles: true,
      cancelable: true,
    };
    target.dispatchEvent(new KeyboardEvent("keydown", base));
    target.dispatchEvent(new KeyboardEvent("keypress", base));
    target.dispatchEvent(new KeyboardEvent("keyup", base));
    return { pressed: info.key };
  }

  function doExtractText(params) {
    if (params.selector) {
      const { el, note } = resolveEl(params.selector, params.index);
      return { text: (el.innerText || "").trim(), note: note.trim() || undefined };
    }
    return { text: (document.body && document.body.innerText
      ? document.body.innerText
      : ""
    ).trim() };
  }

  function doGetHtml(params) {
    if (params.selector) {
      const { el, note } = resolveEl(params.selector, params.index);
      return { html: el.outerHTML, note: note.trim() || undefined };
    }
    const root = document.documentElement || document.body;
    return { html: root ? root.outerHTML : "" };
  }

  function doScroll(params) {
    const amount = typeof params.amount === "number" ? params.amount : 600;
    const dir = (params.direction || "down").toLowerCase();
    const dy = dir === "up" ? -amount : amount;
    if (params.selector) {
      const { el } = resolveEl(params.selector, params.index);
      el.scrollBy(0, dy);
    } else {
      window.scrollBy(0, dy);
    }
    return { scrolled: dy };
  }

  function doScrollTo(params) {
    const { el, note } = resolveEl(params.selector, params.index);
    el.scrollIntoView({ block: "center", inline: "nearest" });
    return { scrolled_to: true, note: note.trim() || undefined };
  }

  function doEvalJs(params) {
    const code = params.code;
    if (!code) throw new Error("code is required");
    // Run in the page's MAIN world via a temporary <script> tag so we see
    // the same globals as the site (not the isolated content-script world).
    const marker = "__aanya_eval_" + Math.random().toString(36).slice(2);
    const script = document.createElement("script");
    // JSON.stringify the user code so quotes/newlines can't break out of the
    // wrapper; Function('return (' + code + ')') still evaluates expressions,
    // and a bare statement block works via the trailing fallback.
    script.textContent =
      "(function(){try{" +
      "var __code=" +
      JSON.stringify(code) +
      ";" +
      "var __r;(function(){ __r = eval(__code); })();" +
      "document.documentElement.setAttribute(" +
      JSON.stringify(marker) +
      ", JSON.stringify({ok:true, result: __r}));" +
      "}catch(e){document.documentElement.setAttribute(" +
      JSON.stringify(marker) +
      ", JSON.stringify({ok:false, error: String(e && e.message || e)}));}})();";
    (document.documentElement || document.head || document.body).appendChild(script);
    script.remove();
    const raw = document.documentElement.getAttribute(marker);
    document.documentElement.removeAttribute(marker);
    if (!raw) {
      throw new Error(
        "eval_js produced no result (page may have blocked script injection)"
      );
    }
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (e) {
      throw new Error("eval_js result was not JSON-serializable");
    }
    if (!parsed.ok) throw new Error(parsed.error || "eval_js failed");
    return { value: parsed.result };
  }

  async function doWaitFor(params) {
    const selector = params.selector;
    if (!selector) throw new Error("selector is required");
    const timeoutMs = Math.max(100, (params.timeout_seconds || 10) * 1000);
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      try {
        const nodes = qsAll(selector);
        if (nodes.length > 0) {
          return {
            found: true,
            count: nodes.length,
            waited_ms: Date.now() - start,
          };
        }
      } catch (e) {
        throw e;
      }
      await new Promise((r) => setTimeout(r, 100));
    }
    throw new Error(
      "wait_for timed out after " +
        params.timeout_seconds +
        "s waiting for selector: " +
        selector
    );
  }

  async function handle(msg) {
    const action = msg.action;
    const params = msg.params || {};
    switch (action) {
      case "click":
        return reply(msg, true, await doClick(params));
      case "type":
        return reply(msg, true, await doType(params));
      case "press_key":
        return reply(msg, true, doPressKey(params));
      case "extract_text":
        return reply(msg, true, doExtractText(params));
      case "get_html":
        return reply(msg, true, doGetHtml(params));
      case "get_url":
        return reply(msg, true, { url: location.href });
      case "get_title":
        return reply(msg, true, { title: document.title });
      case "scroll":
        return reply(msg, true, doScroll(params));
      case "scroll_to":
        return reply(msg, true, doScrollTo(params));
      case "eval_js":
        return reply(msg, true, await doEvalJs(params));
      case "wait_for":
        return reply(msg, true, await doWaitFor(params));
      case "ping":
        return reply(msg, true, { pong: true, href: location.href });
      default:
        return reply(msg, false, "unknown content action: " + action);
    }
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!msg || typeof msg !== "object" || msg.id == null) return;
    Promise.resolve()
      .then(() => handle(msg))
      .then((res) => sendResponse(res))
      .catch((e) =>
        sendResponse({
          id: msg.id,
          ok: false,
          error: String(e && e.message ? e.message : e),
        })
      );
    return true; // async
  });
})();
