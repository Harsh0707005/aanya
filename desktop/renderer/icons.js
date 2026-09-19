/**
 * Inline SVG icon strings for the desktop UI.
 */
(function (root) {
  'use strict';

  const stroke = 'currentColor';
  const common = `fill="none" stroke="${stroke}" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"`;

  function svg(body, size = 16) {
    return `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" viewBox="0 0 24 24" aria-hidden="true" ${common}>${body}</svg>`;
  }

  root.Icons = {
    plus: () => svg('<path d="M12 5v14M5 12h14"/>'),
    gear: () => svg('<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"/>'),
    activity: () => svg('<path d="M4 14h3l2-5 3 10 2-7h4"/>'),
    trash: () => svg('<path d="M3 6h18M8 6V4h8v2M6 6l1 14h10l1-14"/>'),
    pencil: () => svg('<path d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/>'),
    x: () => svg('<path d="M18 6L6 18M6 6l12 12"/>'),
    menu: () => svg('<path d="M4 7h16M4 12h16M4 17h16"/>'),
    chevron: () => svg('<path d="M9 6l6 6-6 6"/>'),
    chevronDown: () => svg('<path d="M6 9l6 6 6-6"/>'),
    search: () => svg('<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>'),
    send: () => svg('<path d="M5 12h14M13 6l6 6-6 6"/>'),
    theme: () => svg('<path d="M21 12.8A9 9 0 1 1 11.2 3 7 7 0 0 0 21 12.8z"/>'),
    sidebar: () => svg('<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>'),
    more: () => svg('<circle cx="6" cy="12" r="1.2" fill="currentColor" stroke="none"/><circle cx="12" cy="12" r="1.2" fill="currentColor" stroke="none"/><circle cx="18" cy="12" r="1.2" fill="currentColor" stroke="none"/>'),
    stop: () => svg('<rect x="7" y="7" width="10" height="10" rx="1.5"/>'),
    office: () => svg('<rect x="3" y="10" width="18" height="4" rx="1"/><path d="M6 14v6M18 14v6M9 10V6h6v4M12 4v2"/>'),
  };
})(typeof window !== 'undefined' ? window : globalThis);
