/* Mobile browser install affordances only. No cookies, requests or analytics. */
(function (root) {
  'use strict';
  function target() {
    const nav = root.navigator;
    if (!nav) return '';
    if (nav.standalone === true ||
        (typeof root.matchMedia === 'function' &&
         (root.matchMedia('(display-mode: standalone)').matches ||
          root.matchMedia('(display-mode: minimal-ui)').matches ||
          root.matchMedia('(display-mode: fullscreen)').matches))) return '';

    const ua = String(nav.userAgent || '');
    const platform = String(nav.platform || '');
    const dataPlatform = String(nav.userAgentData && nav.userAgentData.platform || '');
    // iPadOS can use a desktop-style Macintosh user agent.
    if (/iPhone|iPad|iPod/i.test(ua) ||
        /iPhone|iPad|iPod/i.test(platform) ||
        (/Mac/i.test(platform || ua) && Number(nav.maxTouchPoints) > 1)) return 'ios';
    if (/Android/i.test(ua) || /^Android$/i.test(dataPlatform)) return 'android';
    return '';
  }
  root.RucHiGoInstall = Object.freeze({ target });
})(globalThis);
