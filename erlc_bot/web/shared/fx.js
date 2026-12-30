(() => {
  const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const finePointer = window.matchMedia('(pointer: fine)').matches;

  // Pointer-tracking radial spotlight glow on glass cards
  if (!reduceMotion && finePointer) {
    const spotlightSelector = '.card, .stat-card, .bento-card, .profile-card, .feature, [data-spotlight="1"]';
    document.addEventListener('pointermove', (e) => {
      const target = e.target && e.target.closest ? e.target.closest(spotlightSelector) : null;
      if (!target) return;
      const rect = target.getBoundingClientRect();
      target.style.setProperty('--mx', `${(e.clientX - rect.left).toFixed(1)}px`);
      target.style.setProperty('--my', `${(e.clientY - rect.top).toFixed(1)}px`);
    }, { passive: true });

    // Subtle 3D tilt on hero/showcase cards opted in with data-tilt="1"
    document.querySelectorAll('[data-tilt="1"]').forEach((card) => {
      let rafId = null;
      let rx = 0;
      let ry = 0;
      card.addEventListener('pointermove', (e) => {
        const rect = card.getBoundingClientRect();
        const px = (e.clientX - rect.left) / rect.width - 0.5;
        const py = (e.clientY - rect.top) / rect.height - 0.5;
        rx = (-py * 4.5).toFixed(2);
        ry = (px * 4.5).toFixed(2);
        if (!rafId) {
          rafId = requestAnimationFrame(() => {
            card.style.transform = `perspective(1100px) rotateX(${rx}deg) rotateY(${ry}deg)`;
            rafId = null;
          });
        }
      });
      card.addEventListener('pointerleave', () => {
        card.style.transform = '';
      });
    });
  }

  // Query-param synced guild dashboard tabs
  const tabNav = document.querySelector('[data-dash-tabs="1"]');
  if (tabNav) {
    const tabs = Array.from(tabNav.querySelectorAll('[data-tab-target]'));
    const panels = Array.from(document.querySelectorAll('[data-tab-panel]'));
    const validTabs = new Set(tabs.map((el) => el.getAttribute('data-tab-target')));

    function activateTab(tabName, pushUrl) {
      if (!validTabs.has(tabName)) return;
      tabs.forEach((btn) => {
        const isMatch = btn.getAttribute('data-tab-target') === tabName;
        btn.classList.toggle('active', isMatch);
        btn.setAttribute('aria-selected', isMatch ? 'true' : 'false');
      });
      panels.forEach((panel) => {
        const isMatch = panel.getAttribute('data-tab-panel') === tabName;
        panel.hidden = !isMatch;
      });
      if (pushUrl) {
        try {
          const url = new URL(window.location.href);
          url.searchParams.set('tab', tabName);
          window.history.replaceState(null, '', url.toString());
        } catch (_) {
          // Ignore URL errors
        }
      }
    }

    tabs.forEach((btn) => {
      btn.addEventListener('click', (e) => {
        const target = btn.getAttribute('data-tab-target');
        if (!target) return;
        e.preventDefault();
        activateTab(target, true);
        const mobileDrawer = btn.closest('.dash-mobile-drawer');
        if (mobileDrawer && window.innerWidth <= 900) {
          mobileDrawer.removeAttribute('open');
        }
      });
    });

    // Keep mobile sidebar dropdown collapsed on narrow viewports by default
    const mobileDrawer = document.querySelector('.dash-mobile-drawer');
    if (mobileDrawer && window.innerWidth <= 900) {
      mobileDrawer.removeAttribute('open');
    }

    // Also allow any in-page jump button with data-open-tab="settings"
    document.querySelectorAll('[data-open-tab]').forEach((el) => {
      el.addEventListener('click', (e) => {
        const target = el.getAttribute('data-open-tab');
        if (target && validTabs.has(target)) {
          e.preventDefault();
          activateTab(target, true);
          window.scrollTo({ top: 0, behavior: reduceMotion ? 'auto' : 'smooth' });
        }
      });
    });
  }
  // Mobile topbar dropdown menu (shared across landing, dashboard, admin, and setup)
  document.querySelectorAll('[data-nav-toggle="1"]').forEach((btn) => {
    const targetId = btn.getAttribute('aria-controls');
    const drawer = targetId ? document.getElementById(targetId) : null;
    if (!drawer) return;

    function setOpen(open) {
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      btn.classList.toggle('is-open', open);
      drawer.classList.toggle('is-open', open);
    }

    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      setOpen(!drawer.classList.contains('is-open'));
    });

    document.addEventListener('click', (e) => {
      if (!drawer.classList.contains('is-open')) return;
      if (!drawer.contains(e.target) && !btn.contains(e.target)) {
        setOpen(false);
      }
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && drawer.classList.contains('is-open')) {
        setOpen(false);
      }
    });

    drawer.querySelectorAll('a').forEach((link) => {
      link.addEventListener('click', () => setOpen(false));
    });

    window.addEventListener('resize', () => {
      if (window.innerWidth > 760 && drawer.classList.contains('is-open')) {
        setOpen(false);
      }
    }, { passive: true });
  });

  // Universal viewer-local timezone formatting
  function getLocalTzShort() {
    try {
      const parts = new Intl.DateTimeFormat(undefined, { timeZoneName: 'short' }).formatToParts(new Date());
      const tzPart = parts.find((p) => p.type === 'timeZoneName');
      if (tzPart && tzPart.value) return tzPart.value;
    } catch (_) {}
    try {
      return Intl.DateTimeFormat().resolvedOptions().timeZone || 'Local';
    } catch (_) {
      return 'Local';
    }
  }

  function parseTimestamp(raw) {
    if (raw === null || raw === undefined || raw === '') return null;
    if (typeof raw === 'number' && Number.isFinite(raw)) {
      return new Date(raw > 1e12 ? raw : raw * 1000);
    }
    const str = String(raw).trim();
    if (!str) return null;
    if (/^-?\d+(?:\.\d+)?$/.test(str)) {
      const num = Number(str);
      if (!Number.isFinite(num)) return null;
      return new Date(num > 1e12 ? num : num * 1000);
    }
    const d = new Date(str);
    return Number.isNaN(d.getTime()) ? null : d;
  }

  function formatRelative(date) {
    const diffSec = Math.round((date.getTime() - Date.now()) / 1000);
    const absSec = Math.abs(diffSec);
    try {
      const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' });
      if (absSec < 60) return rtf.format(diffSec, 'second');
      if (absSec < 3600) return rtf.format(Math.round(diffSec / 60), 'minute');
      if (absSec < 86400) return rtf.format(Math.round(diffSec / 3600), 'hour');
      if (absSec < 2592000) return rtf.format(Math.round(diffSec / 86400), 'day');
      if (absSec < 31536000) return rtf.format(Math.round(diffSec / 2592000), 'month');
      return rtf.format(Math.round(diffSec / 31536000), 'year');
    } catch (_) {
      return date.toLocaleString();
    }
  }

  function vectorFormatLocalTime(raw, fmt) {
    const d = parseTimestamp(raw);
    if (!d) return '';
    const mode = fmt || 'datetime';
    try {
      if (mode === 'relative') return formatRelative(d);
      if (mode === 'date') {
        return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium' }).format(d);
      }
      if (mode === 'date-long') {
        return new Intl.DateTimeFormat(undefined, { dateStyle: 'long' }).format(d);
      }
      if (mode === 'time') {
        return new Intl.DateTimeFormat(undefined, { timeStyle: 'short' }).format(d);
      }
      if (mode === 'time-sec') {
        return new Intl.DateTimeFormat(undefined, { timeStyle: 'medium' }).format(d);
      }
      if (mode === 'short') {
        return new Intl.DateTimeFormat(undefined, {
          month: 'short',
          day: 'numeric',
          hour: 'numeric',
          minute: '2-digit',
        }).format(d);
      }
      if (mode === 'datetime-sec') {
        return new Intl.DateTimeFormat(undefined, {
          year: 'numeric',
          month: 'short',
          day: 'numeric',
          hour: 'numeric',
          minute: '2-digit',
          second: '2-digit',
          timeZoneName: 'short',
        }).format(d);
      }
      if (mode === 'full') {
        return new Intl.DateTimeFormat(undefined, {
          weekday: 'long',
          year: 'numeric',
          month: 'long',
          day: 'numeric',
          hour: 'numeric',
          minute: '2-digit',
          timeZoneName: 'short',
        }).format(d);
      }
      return new Intl.DateTimeFormat(undefined, {
        year: 'numeric',
        month: 'short',
        day: 'numeric',
        hour: 'numeric',
        minute: '2-digit',
        timeZoneName: 'short',
      }).format(d);
    } catch (_) {
      return d.toLocaleString();
    }
  }

  function vectorFormatLocalTimes(root) {
    const scope = root || document;
    const tzShort = getLocalTzShort();

    scope.querySelectorAll('[data-ts]').forEach((el) => {
      const raw = el.getAttribute('data-ts');
      const fmt = el.getAttribute('data-fmt') || 'datetime';
      const formatted = vectorFormatLocalTime(raw, fmt);
      if (!formatted) return;
      el.textContent = formatted;
      if (el.tagName && el.tagName.toLowerCase() !== 'text') {
        const full = vectorFormatLocalTime(raw, 'full');
        if (full) el.setAttribute('title', full);
      }
    });

    scope.querySelectorAll('[data-local-tz-label="1"]').forEach((el) => {
      el.textContent = `(${tzShort})`;
    });

    scope.querySelectorAll('select[data-local-utc-hours="1"]').forEach((sel) => {
      const base = new Date();
      Array.from(sel.options).forEach((opt) => {
        const hr = Number(opt.value);
        if (!Number.isInteger(hr) || hr < 0 || hr > 23) return;
        const d = new Date(Date.UTC(base.getUTCFullYear(), base.getUTCMonth(), base.getUTCDate(), hr, 0, 0));
        const localStr = new Intl.DateTimeFormat(undefined, {
          hour: 'numeric',
          minute: '2-digit',
          timeZoneName: 'short',
        }).format(d);
        opt.textContent = localStr;
      });
    });
  }

  window.vectorLocalTzName = getLocalTzShort;
  window.vectorFormatLocalTime = vectorFormatLocalTime;
  window.vectorFormatLocalTimes = vectorFormatLocalTimes;

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => vectorFormatLocalTimes(document));
  } else {
    vectorFormatLocalTimes(document);
  }

  // Progressive Web App (PWA) service worker & install prompt
  if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
    });
  }

  const installButtons = Array.from(document.querySelectorAll('[data-pwa-install="1"]'));
  if (installButtons.length) {
    const isStandalone =
      (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) ||
      window.navigator.standalone === true;
    const ua = navigator.userAgent || '';
    const isIosSafari = /iPad|iPhone|iPod/.test(ua) && /Safari/i.test(ua) && !/CriOS|FxiOS|EdgiOS/i.test(ua);
    let deferredPrompt = null;

    function showInstallButtons() {
      if (isStandalone) return;
      installButtons.forEach((btn) => { btn.hidden = false; });
    }

    function hideInstallButtons() {
      installButtons.forEach((btn) => { btn.hidden = true; });
    }

    window.addEventListener('beforeinstallprompt', (e) => {
      e.preventDefault();
      deferredPrompt = e;
      showInstallButtons();
    });

    window.addEventListener('appinstalled', () => {
      deferredPrompt = null;
      hideInstallButtons();
    });

    if (isIosSafari && !isStandalone) {
      showInstallButtons();
    }

    installButtons.forEach((btn) => {
      btn.addEventListener('click', async () => {
        if (deferredPrompt) {
          deferredPrompt.prompt();
          try {
            const choice = await deferredPrompt.userChoice;
            if (choice && choice.outcome === 'accepted') {
              hideInstallButtons();
            }
          } catch (_) {}
          deferredPrompt = null;
          return;
        }
        if (isIosSafari) {
          window.alert('To install Vector on iPhone/iPad: tap the Share button in Safari, then tap "Add to Home Screen".');
        }
      });
    });
  }

  // Searchable /commands directory filter
  const cmdSearch = document.querySelector('[data-cmd-search="1"]');
  if (cmdSearch) {
    const items = Array.from(document.querySelectorAll('[data-cmd-item]'));
    const countEl = document.getElementById('cmd-match-count');
    const pills = Array.from(document.querySelectorAll('[data-cmd-cat]'));
    let activeCat = 'all';

    function applyFilter() {
      const q = (cmdSearch.value || '').trim().toLowerCase();
      let shown = 0;
      items.forEach((el) => {
        const hay = el.getAttribute('data-cmd-hay') || '';
        const cat = el.getAttribute('data-cmd-group') || '';
        const ok = (activeCat === 'all' || cat === activeCat) && (!q || hay.includes(q));
        el.hidden = !ok;
        if (ok) shown++;
      });
      if (countEl) {
        countEl.textContent = `${shown} command${shown === 1 ? '' : 's'}`;
      }
    }

    cmdSearch.addEventListener('input', applyFilter);
    pills.forEach((p) => {
      p.addEventListener('click', () => {
        activeCat = p.getAttribute('data-cmd-cat') || 'all';
        pills.forEach((b) => b.classList.toggle('btn-primary', b === p));
        pills.forEach((b) => b.classList.toggle('btn-ghost', b !== p));
        applyFilter();
      });
    });
  }
})();
