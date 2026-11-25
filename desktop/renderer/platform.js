/* Marks the page with the platform it runs on, before anything is drawn, so a
 * stylesheet can make platform-only corrections (platform-win.css).
 * The Mac layout is the base; platform-mac exists for small optical nudges. */
(function () {
  'use strict';
  if (typeof document === 'undefined' || typeof navigator === 'undefined') return;
  var p = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || '';
  if (/win/i.test(p)) document.documentElement.classList.add('platform-win');
  else if (/mac/i.test(p)) document.documentElement.classList.add('platform-mac');
})();
