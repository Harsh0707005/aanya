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
    eye: () => svg('<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>'),
    eyeOff: () => svg('<path d="M3 3l18 18M10.6 5.1A10.4 10.4 0 0 1 12 5c6.4 0 10 7 10 7a17 17 0 0 1-3.2 4M6.7 6.7C3.9 8.5 2 12 2 12s3.6 7 10 7c1.7 0 3.2-.4 4.5-1M9.9 9.9a3 3 0 0 0 4.2 4.2"/>'),
    mail: () => svg('<rect x="3" y="5" width="18" height="14" rx="2.5"/><path d="M3.5 7.5l8.5 6 8.5-6"/>'),
    lock: () => svg('<rect x="4.5" y="10.5" width="15" height="10" rx="2.5"/><path d="M8 10.5V8a4 4 0 0 1 8 0v2.5"/>'),
    user: () => svg('<circle cx="12" cy="8.5" r="3.6"/><path d="M4.5 20c.8-3.6 3.7-5.6 7.5-5.6s6.7 2 7.5 5.6"/>'),
    alert: () => svg('<circle cx="12" cy="12" r="9"/><path d="M12 7.5v5.2M12 16.3v.1"/>'),
    check: () => svg('<path d="M5 12.5l4.5 4.5L19 7.5"/>'),
    refresh: () => svg('<path d="M20 11a8 8 0 0 0-14.3-4.3L4 8.5M4 4v4.5h4.5M4 13a8 8 0 0 0 14.3 4.3L20 15.5M20 20v-4.5h-4.5"/>'),
    wifiOff: () => svg('<path d="M3 3l18 18M8.5 16.4a5 5 0 0 1 7 0M5 12.9a10 10 0 0 1 3.2-2.1M12 20h.01M19 12.9a10 10 0 0 0-4.6-2.6M2 9.4a15 15 0 0 1 5-3M22 9.4A15 15 0 0 0 12 5.5"/>'),
    copy: () => svg('<rect x="9" y="9" width="11" height="11" rx="2.2"/><path d="M5 15V6.5A2.5 2.5 0 0 1 7.5 4H15"/>'),
    logout: () => svg('<path d="M14 4h4.5A1.5 1.5 0 0 1 20 5.5v13a1.5 1.5 0 0 1-1.5 1.5H14M10 8l-4 4 4 4M6 12h10"/>'),
    shield: () => svg('<path d="M12 3l7.5 3v5.6c0 4.4-3 7.7-7.5 9.4-4.5-1.7-7.5-5-7.5-9.4V6L12 3z"/>'),
    link: () => svg('<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>'),
    sparkle: () => svg('<path d="M12 3.5l1.9 5.1 5.1 1.9-5.1 1.9L12 17.5l-1.9-5.1L5 10.5l5.1-1.9L12 3.5zM18.5 16l.7 1.8 1.8.7-1.8.7-.7 1.8-.7-1.8-1.8-.7 1.8-.7.7-1.8z"/>'),
    folder: () => svg('<path d="M3.5 7.5A1.5 1.5 0 0 1 5 6h4l2 2.2h8A1.5 1.5 0 0 1 20.5 9.7v8.8A1.5 1.5 0 0 1 19 20H5a1.5 1.5 0 0 1-1.5-1.5v-11z"/>'),
    globe: () => svg('<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.7 2.6 4 5.6 4 9s-1.3 6.4-4 9c-2.7-2.6-4-5.6-4-9s1.3-6.4 4-9z"/>'),
    chevronUp: () => svg('<path d="M6 15l6-6 6 6"/>'),
    download: (size = 16) => svg('<path d="M12 4v11M7.5 10.5 12 15l4.5-4.5M5 19.5h14"/>', size),
    external: (size = 16) => svg('<path d="M14 4h6v6M20 4l-9 9M18 14v4.5a1.5 1.5 0 0 1-1.5 1.5h-11A1.5 1.5 0 0 1 4 18.5v-11A1.5 1.5 0 0 1 5.5 6H10"/>', size),
    wrap: (size = 16) => svg('<path d="M4 6h16M4 12h11a3 3 0 0 1 0 6h-3M12 15.5 9.5 18l2.5 2.5M4 18h3"/>', size),
    locate: (size = 16) => svg('<path d="M5 5.5h14A1.5 1.5 0 0 1 20.5 7v8a1.5 1.5 0 0 1-1.5 1.5h-6.2L8.5 20v-3.5H5A1.5 1.5 0 0 1 3.5 15V7A1.5 1.5 0 0 1 5 5.5z"/>', size),
    expand: (size = 16) => svg('<path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/>', size),
    paperclip: (size = 16) => svg('<path d="M21.44 11.05 12.25 20.24a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 1 1 5.66 5.66l-9.2 9.19a2 2 0 1 1-2.83-2.83l8.49-8.48"/>', size),
    // File-type chips (drag-and-drop attachment strip): one shared document
    // outline (folded-corner page) with a type-specific mark inside, in the
    // same stroke family as the rest of this set.
    fileGeneric: (size = 16) => svg('<path d="M6 3.5h8l4 4V20a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1z"/><path d="M14 3.5v4h4"/>', size),
    fileText: (size = 16) => svg('<path d="M6 3.5h8l4 4V20a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1z"/><path d="M14 3.5v4h4"/><path d="M8 13h8M8 16h8M8 19h5"/>', size),
    fileCode: (size = 16) => svg('<path d="M6 3.5h8l4 4V20a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1z"/><path d="M14 3.5v4h4"/><path d="M9.5 13.5l-2 2 2 2M14.5 13.5l2 2-2 2"/>', size),
    fileImage: (size = 16) => svg('<path d="M6 3.5h8l4 4V20a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1z"/><path d="M14 3.5v4h4"/><circle cx="9.3" cy="13.3" r="1.1"/><path d="M7 19l3-3.4 2 2 3-3.4 3 4.8"/>', size),
    fileArchive: (size = 16) => svg('<path d="M6 3.5h8l4 4V20a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1z"/><path d="M14 3.5v4h4"/><path d="M11.5 12v1.4M11.5 15v1.4M11.5 18v1"/><rect x="10.3" y="13" width="2.4" height="2" rx=".5"/>', size),
    filePdf: (size = 16) => svg('<path d="M6 3.5h8l4 4V20a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1z"/><path d="M14 3.5v4h4"/><text x="7.3" y="17.2" font-size="6.2" font-weight="700" letter-spacing="-.3" fill="currentColor" stroke="none">PDF</text>', size),
    /**
     * The brand mark: the app-icon tile (near-black squircle, three amber bars),
     * drawn inline from the same geometry as assets/icon-1024.png. `tile:false`
     * gives just the bars in currentColor for use on a coloured surface.
     */
    mark: (size = 28, tile = true) => tile
      ? `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" viewBox="0 0 1024 1024" aria-hidden="true"><rect width="1024" height="1024" rx="232" fill="#0e0d0b"/><g fill="#d9a35c"><rect x="289" y="393" width="106" height="239" rx="22"/><rect x="459" y="273" width="107" height="479" rx="22"/><rect x="630" y="353" width="106" height="319" rx="22"/></g></svg>`
      : `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" viewBox="270 250 486 524" aria-hidden="true" fill="currentColor"><rect x="289" y="393" width="106" height="239" rx="22"/><rect x="459" y="273" width="107" height="479" rx="22"/><rect x="630" y="353" width="106" height="319" rx="22"/></svg>`,
  };
})(typeof window !== 'undefined' ? window : globalThis);
