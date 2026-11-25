/* Marks the page with the platform it runs on, before anything is drawn, so a
 * stylesheet can make platform-only corrections (platform-win.css).
 * Windows only for now: the Mac layout is the base and is not touched. */
(function () {
  'use strict';
  if (typeof document === 'undefined' || typeof navigator === 'undefined') return;
  var p = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || '';
  if (/win/i.test(p)) document.documentElement.classList.add('platform-win');
})();
