/* Marks the page with the platform it runs on, before anything is drawn, so a
 * stylesheet can make platform-only corrections (platform-win.css).
 * The Mac layout is the base; platform-mac exists for small optical nudges.
 *
 * It also holds the words that depend on the computer: a lot of the interface
 * was written on a Mac ("on your Mac", ⌘⇧L). On Windows and Linux this renames
 * the computer ("your PC", "your computer") and writes shortcuts as Ctrl+Shift+L,
 * in text that is already on the page and in anything drawn later. On a Mac
 * nothing is changed. */
(function () {
  'use strict';
  if (typeof document === 'undefined' || typeof navigator === 'undefined') return;
  var p = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || '';
  var isWin = /win/i.test(p);
  var isMac = !isWin && /mac/i.test(p);
  if (isWin) document.documentElement.classList.add('platform-win');
  else if (isMac) document.documentElement.classList.add('platform-mac');

  // "Mac" on a Mac, "PC" on Windows, "computer" anywhere else.
  var word = isMac ? 'Mac' : isWin ? 'PC' : 'computer';
  var MODS = { '⌘': 'Ctrl', '⇧': 'Shift', '⌥': 'Alt', '⌃': 'Ctrl' };
  var KEYS = { '↩': 'Enter', '⌫': 'Backspace', '⎋': 'Esc' };

  /** Shortcut glyphs written the way the platform writes them. */
  function keys(text) {
    if (isMac || typeof text !== 'string') return text;
    return text.replace(/([⌘⇧⌥⌃]+)(\S)/g, function (_, mods, key) {
      var out = [];
      mods.split('').forEach(function (m) { if (MODS[m] && out.indexOf(MODS[m]) < 0) out.push(MODS[m]); });
      // Ctrl first, then Shift, the usual order on Windows and Linux.
      out.sort(function (a, b) { return ['Ctrl', 'Alt', 'Shift'].indexOf(a) - ['Ctrl', 'Alt', 'Shift'].indexOf(b); });
      return out.concat([KEYS[key] || key]).join('+');
    });
  }

  /** "your Mac" -> "your PC" (or "your computer"); the macOS name is left. */
  function mac(text) {
    if (isMac || typeof text !== 'string' || text.indexOf('Mac') < 0) return text;
    return text
      .replace(/\b(your|this|my|the|a|an|their|his|her|any)\s+Mac\b/g, function (_, w) { return w + ' ' + word; })
      .replace(/\bon Mac\b/g, 'on ' + word)
      .replace(/\bMac(?:'s|’s)\b/g, word === 'PC' ? 'PC’s' : 'computer’s');
  }

  /** macOS's names for its settings, in the words of this system. */
  function settingsWords(text) {
    if (isMac || typeof text !== 'string' || text.indexOf('System Settings') < 0) return text;
    return text
      .replace(/System Settings \u2192 Privacy & Security \u2192 Microphone/g,
               isWin ? 'Settings \u2192 Privacy & security \u2192 Microphone' : 'your system settings')
      .replace(/Open System Settings/g, isWin ? 'Open Settings' : 'Open settings')
      .replace(/in System Settings/g, isWin ? 'in Settings' : 'in your system settings')
      .replace(/System Settings/g, isWin ? 'Settings' : 'your system settings');
  }

  /** Both of the above. */
  function say(text) { return settingsWords(mac(keys(text))); }

  var finder = isMac ? 'Finder' : isWin ? 'File Explorer' : 'your file manager';
  window.AanyaDevice = { isMac: isMac, isWin: isWin, word: word, keys: keys, mac: mac, say: say, fileManager: finder };
  if (isMac) return;

  var ATTRS = ['title', 'aria-label', 'placeholder', 'alt'];
  function fixNode(node) {
    if (!node) return;
    if (node.nodeType === 3) {
      var t = node.nodeValue;
      if (t && (t.indexOf('Mac') >= 0 || /[⌘⇧⌥⌃]/.test(t))) {
        var n = say(t);
        if (n !== t) node.nodeValue = n;
      }
      return;
    }
    if (node.nodeType !== 1) return;
    var tag = node.tagName;
    if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'TEXTAREA' || tag === 'CODE' || tag === 'PRE') return;
    for (var i = 0; i < ATTRS.length; i++) {
      var v = node.getAttribute && node.getAttribute(ATTRS[i]);
      if (v) { var nv = say(v); if (nv !== v) node.setAttribute(ATTRS[i], nv); }
    }
    for (var c = node.firstChild; c; c = c.nextSibling) fixNode(c);
  }

  function start() {
    fixNode(document.body);
    new MutationObserver(function (list) {
      for (var i = 0; i < list.length; i++) {
        var m = list[i];
        if (m.type === 'childList') {
          for (var j = 0; j < m.addedNodes.length; j++) fixNode(m.addedNodes[j]);
        } else if (m.type === 'characterData') {
          fixNode(m.target);
        } else if (m.type === 'attributes') {
          var el = m.target, v = el.getAttribute(m.attributeName);
          if (v) { var nv = say(v); if (nv !== v) el.setAttribute(m.attributeName, nv); }
        }
      }
    }).observe(document.body, { childList: true, subtree: true, characterData: true,
                                attributes: true, attributeFilter: ATTRS });
  }
  if (document.body) start();
  else document.addEventListener('DOMContentLoaded', start);
})();
