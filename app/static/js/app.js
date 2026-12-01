/* HRMaster+ UI behaviours. No inline scripts: everything is wired via data-attributes (CSP friendly). */
(function () {
  'use strict';
  var store = {
    get: function (k, d) { try { var v = localStorage.getItem(k); return v === null ? d : v; } catch (e) { return d; } },
    set: function (k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
  };
  var root = document.documentElement;

  /* ---- Theme -------------------------------------------------------- */
  function applyTheme(pref) {
    var dark = !root.hasAttribute('data-force-light') &&
      (pref === 'dark' || (pref === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches));
    root.setAttribute('data-theme', dark ? 'dark' : 'light');
    root.setAttribute('data-theme-pref', pref);
    document.querySelectorAll('[data-theme-set]').forEach(function (b) {
      b.setAttribute('aria-pressed', String(b.getAttribute('data-theme-set') === pref));
    });
  }
  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-theme-set]');
    if (b) { var p = b.getAttribute('data-theme-set'); store.set('hrm-theme', p); applyTheme(p); }
    var t = e.target.closest('[data-theme-toggle]');
    if (t) { var next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark'; store.set('hrm-theme', next); applyTheme(next); }
  });
  applyTheme(store.get('hrm-theme', 'system'));
  if (window.matchMedia) {
    window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', function () {
      if (store.get('hrm-theme', 'system') === 'system') applyTheme('system');
    });
  }

  /* ---- Sidebar collapse (desktop) + drawer (mobile) ----------------- */
  var app = document.querySelector('.app');
  if (app) {
    app.setAttribute('data-sidebar', store.get('hrm-sidebar', 'expanded'));
    document.addEventListener('click', function (e) {
      if (e.target.closest('[data-sidebar-toggle]')) {
        var next = app.getAttribute('data-sidebar') === 'collapsed' ? 'expanded' : 'collapsed';
        app.setAttribute('data-sidebar', next); store.set('hrm-sidebar', next);
      }
      if (e.target.closest('[data-drawer-open]')) app.setAttribute('data-drawer', 'open');
      if (e.target.closest('[data-drawer-close]') || e.target.classList.contains('sidebar-backdrop')) app.removeAttribute('data-drawer');
    });
  }

  /* ---- Dropdown menus ---------------------------------------------- */
  function closeMenus(except) {
    document.querySelectorAll('.menu[data-open="true"]').forEach(function (m) {
      if (m !== except) { m.setAttribute('data-open', 'false'); var t = m.querySelector('.menu-trigger'); if (t) t.setAttribute('aria-expanded', 'false'); }
    });
  }
  document.addEventListener('click', function (e) {
    var trig = e.target.closest('.menu-trigger');
    if (trig) {
      var menu = trig.closest('.menu'); var open = menu.getAttribute('data-open') === 'true';
      closeMenus(menu); menu.setAttribute('data-open', String(!open)); trig.setAttribute('aria-expanded', String(!open));
      return;
    }
    if (!e.target.closest('.menu-panel')) closeMenus();
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') { closeMenus(); if (app) app.removeAttribute('data-drawer'); }
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      var s = document.querySelector('[data-global-search]'); if (s) { e.preventDefault(); s.focus(); }
    }
  });

  /* ---- Toasts ------------------------------------------------------ */
  function dismiss(t) { t.classList.add('is-leaving'); setTimeout(function () { t.remove(); }, 220); }
  document.querySelectorAll('.toast').forEach(function (t) {
    var ms = t.classList.contains('toast-danger') ? 9000 : 5000;
    setTimeout(function () { if (t.isConnected) dismiss(t); }, ms);
  });
  document.addEventListener('click', function (e) {
    var c = e.target.closest('[data-toast-close]'); if (c) dismiss(c.closest('.toast'));
  });

  /* ---- Confirmation dialogs: <form data-confirm="..."> ------------- */
  var dlg = document.getElementById('confirm-dialog');
  var pendingForm = null;
  document.addEventListener('submit', function (e) {
    var f = e.target;
    if (f.hasAttribute('data-confirm') && !f.dataset.confirmed && dlg && dlg.showModal) {
      e.preventDefault(); pendingForm = f;
      dlg.querySelector('[data-dialog-title]').textContent = f.getAttribute('data-confirm-title') || 'Are you sure?';
      dlg.querySelector('[data-dialog-text]').textContent = f.getAttribute('data-confirm');
      dlg.querySelector('[data-dialog-accept]').textContent = f.getAttribute('data-confirm-ok') || 'Confirm';
      dlg.showModal();
      return;
    }
    /* loading state on submit */
    var btn = f.querySelector('button[type="submit"]:not([data-no-loading])');
    if (btn && !f.hasAttribute('data-no-loading')) { setTimeout(function () { btn.classList.add('is-loading'); btn.setAttribute('aria-busy', 'true'); }, 0); }
  }, true);
  if (dlg) {
    dlg.addEventListener('click', function (e) {
      if (e.target.closest('[data-dialog-accept]') && pendingForm) {
        pendingForm.dataset.confirmed = '1'; dlg.close();
        if (pendingForm.requestSubmit) pendingForm.requestSubmit(); else pendingForm.submit();
      }
      if (e.target.closest('[data-dialog-cancel]') || e.target === dlg) { dlg.close(); pendingForm = null; }
    });
  }

  /* ---- Password visibility ----------------------------------------- */
  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-password-toggle]'); if (!b) return;
    var input = b.parentElement.querySelector('input');
    var show = input.type === 'password'; input.type = show ? 'text' : 'password';
    b.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
    b.setAttribute('aria-pressed', String(show));
  });

  /* ---- Copy to clipboard ------------------------------------------- */
  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-copy]'); if (!b) return;
    var el = document.querySelector(b.getAttribute('data-copy'));
    if (!el) return;
    var v = el.value || el.textContent;
    (navigator.clipboard ? navigator.clipboard.writeText(v) : Promise.reject()).then(function () {
      var old = b.innerHTML; b.textContent = 'Copied'; setTimeout(function () { b.innerHTML = old; }, 1500);
    }).catch(function () { el.select && el.select(); });
  });

  /* ---- Insert text at the caret of a field: <button data-insert="#body" data-text="..."> ---- */
  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-insert]'); if (!b) return;
    var t = document.querySelector(b.getAttribute('data-insert')); if (!t) return;
    var text = b.getAttribute('data-text') || '';
    var start = t.selectionStart != null ? t.selectionStart : t.value.length;
    var end = t.selectionEnd != null ? t.selectionEnd : t.value.length;
    t.value = t.value.slice(0, start) + text + t.value.slice(end);
    t.focus(); t.selectionStart = t.selectionEnd = start + text.length;
  });

  /* ---- Live clock in the organization's time zone: [data-live-clock data-tz] */
  document.querySelectorAll('[data-live-clock]').forEach(function (el) {
    var fmt;
    try { fmt = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', hour12: false, timeZone: el.getAttribute('data-tz') || undefined }); }
    catch (e) { fmt = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', hour12: false }); }
    var tick = function () { el.textContent = fmt.format(new Date()); };
    tick(); setInterval(tick, 10000);
  });

  /* ---- Print: <button data-print> ---------------------------------- */
  document.addEventListener('click', function (e) {
    if (e.target.closest('[data-print]')) window.print();
  });

  /* ---- Bulk selection: [data-bulk-all] / [data-bulk-item] / [data-bulk-bar] */
  var bar = document.querySelector('[data-bulk-bar]');
  if (bar) {
    var items = function () { return Array.prototype.slice.call(document.querySelectorAll('[data-bulk-item]')); };
    var all = document.querySelector('[data-bulk-all]');
    var sync = function () {
      var n = items().filter(function (c) { return c.checked; }).length;
      bar.hidden = n === 0;
      bar.querySelector('[data-bulk-count]').textContent = n;
      if (all) { all.checked = n > 0 && n === items().length; all.indeterminate = n > 0 && n < items().length; }
    };
    document.addEventListener('change', function (e) {
      if (e.target === all) items().forEach(function (c) { c.checked = all.checked; });
      if (e.target === all || e.target.matches('[data-bulk-item]')) sync();
    });
    bar.querySelector('[data-bulk-clear]').addEventListener('click', function () {
      items().forEach(function (c) { c.checked = false; }); sync();
    });
    sync();
  }

  /* ---- Filter a checkbox list: <input data-filter-list="#list"> ---- */
  document.addEventListener('input', function (e) {
    var sel = e.target.getAttribute && e.target.getAttribute('data-filter-list');
    if (!sel) return;
    var q = e.target.value.trim().toLowerCase();
    document.querySelectorAll(sel + ' > li').forEach(function (li) {
      li.hidden = q && li.textContent.toLowerCase().indexOf(q) === -1;
    });
  });
  /* ---- Auto-submit filters: <select data-autosubmit> --------------- */
  document.addEventListener('change', function (e) {
    if (e.target.matches('[data-autosubmit]')) e.target.form.submit();
  });
  /* ---- Payment method fields: <select data-pay-method> + [data-pay-field] */
  var payMethod = document.querySelector('[data-pay-method]');
  if (payMethod) {
    var syncPay = function () {
      document.querySelectorAll('[data-pay-field]').forEach(function (el) {
        el.hidden = el.getAttribute('data-pay-field') !== payMethod.value;
      });
    };
    payMethod.addEventListener('change', syncPay);
    syncPay();
  }

  /* ---- Request type fields: <select data-request-kind> + [data-kinds] */
  var kind = document.querySelector('[data-request-kind]');
  if (kind) {
    var syncKind = function () {
      document.querySelectorAll('[data-kinds]').forEach(function (el) {
        el.hidden = el.getAttribute('data-kinds').split(' ').indexOf(kind.value) === -1;
      });
      document.querySelectorAll('[data-kind-help]').forEach(function (el) {
        el.hidden = el.getAttribute('data-kind-help') !== kind.value;
      });
    };
    kind.addEventListener('change', syncKind);
    syncKind();
  }
})();

/* ---- Stage 19: installable app, offline clocking, push ------------------------------------------ */
(function () {
  'use strict';
  var meta = function (n) { var m = document.querySelector('meta[name="' + n + '"]'); return m ? m.content : ''; };
  var QKEY = 'hrm-offline-punches', UKEY = 'hrm-offline-user';
  var store = {
    get: function (k, d) { try { var v = localStorage.getItem(k); return v ? JSON.parse(v) : d; } catch (e) { return d; } },
    set: function (k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* private mode */ } }
  };

  if ('serviceWorker' in navigator && location.protocol !== 'file:') {
    navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(function () { /* unsupported */ });
  }

  /* Install button (Chrome/Edge/Samsung); iOS users get instructions from the help text. */
  var deferred = null;
  window.addEventListener('beforeinstallprompt', function (e) {
    e.preventDefault(); deferred = e;
    document.querySelectorAll('[data-install-app]').forEach(function (b) { b.hidden = false; });
  });
  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-install-app]');
    if (!b || !deferred) return;
    deferred.prompt();
    deferred.userChoice.finally(function () { deferred = null; b.hidden = true; });
  });
  window.addEventListener('appinstalled', function () {
    document.querySelectorAll('[data-install-app]').forEach(function (b) { b.hidden = true; });
  });

  /* Remember who may clock offline on this phone (an opaque tag, no name). */
  var me = meta('hrm-user');
  if (me) store.set(UKEY, me);

  function uuid() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
      var r = Math.random() * 16 | 0; return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
    });
  }
  var LABEL = { in: 'Clock in', out: 'Clock out', break_start: 'Start break', break_end: 'End break' };
  function queue() { return store.get(QKEY, []); }
  function addPunch(action) {
    var user = store.get(UKEY, '');
    if (!user) return null;
    var p = { id: uuid(), action: action, at: new Date().toISOString(), user: user };
    var q = queue(); q.push(p); store.set(QKEY, q);
    return p;
  }
  function banner(text, kind) {
    var main = document.getElementById('main');
    if (!main) return;
    var d = document.createElement('div');
    d.className = 'alert alert-' + (kind || 'info') + ' offline-banner';
    d.setAttribute('role', 'status');
    var p = document.createElement('p'); p.textContent = text; d.appendChild(p);
    main.insertBefore(d, main.firstChild);
  }

  /* Clock forms: when offline, keep the punch on the phone instead of failing. */
  document.querySelectorAll('form[data-offline-clock]').forEach(function (form) {
    form.addEventListener('submit', function (e) {
      if (navigator.onLine) return;
      e.preventDefault();
      var btn = e.submitter || form.querySelector('button[name=action]');
      var p = btn && addPunch(btn.value);
      if (p) banner(LABEL[p.action] + ' saved on this phone at ' + new Date(p.at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) + '. It will be sent when you are back online.', 'warning');
    });
  });

  /* Offline page: show the clock buttons for the person last signed in here. */
  var panel = document.querySelector('[data-offline-clock-panel]');
  function renderQueue() {
    var list = document.querySelector('[data-offline-queue]');
    if (!list) return;
    list.textContent = '';
    queue().forEach(function (p) {
      var li = document.createElement('li');
      li.textContent = LABEL[p.action] + ' · ' + new Date(p.at).toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' }) + ' · waiting to sync';
      list.appendChild(li);
    });
  }
  if (panel) {
    var hasUser = !!store.get(UKEY, '');
    panel.hidden = !hasUser;
    var hint = document.querySelector('[data-offline-no-user]');
    if (hint) hint.hidden = hasUser;
    renderQueue();
    document.querySelectorAll('[data-offline-punch]').forEach(function (b) {
      b.addEventListener('click', function () { if (addPunch(b.getAttribute('data-offline-punch'))) renderQueue(); });
    });
  }
  document.querySelectorAll('[data-reload]').forEach(function (b) { b.addEventListener('click', function () { location.reload(); }); });

  /* Sync queued punches for the signed-in user. */
  var syncing = false;
  function sync() {
    if (syncing || !navigator.onLine || !me) return;
    var mine = queue().filter(function (p) { return p.user === me; });
    if (!mine.length) return;
    syncing = true;
    fetch('/app/attendance/me/clock/sync', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': meta('csrf-token') },
      body: JSON.stringify({ user: me, punches: mine.map(function (p) { return { id: p.id, action: p.action, at: p.at }; }) })
    }).then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
      syncing = false;
      if (!data || !data.results) return;
      var done = {}; var applied = 0; var problems = [];
      data.results.forEach(function (r) { done[r.id] = true; if (r.status === 'applied') applied++; else problems.push(r.message); });
      store.set(QKEY, queue().filter(function (p) { return !done[p.id]; }));
      if (applied) banner(applied + ' clock action' + (applied === 1 ? '' : 's') + ' recorded offline ' + (applied === 1 ? 'was' : 'were') + ' sent.', 'success');
      if (problems.length) banner('Some offline clock actions could not be used: ' + problems.join(' ') + ' Ask for a correction if needed.', 'warning');
      if (applied && document.querySelector('form[data-offline-clock]')) setTimeout(function () { location.reload(); }, 1500);
    }).catch(function () { syncing = false; });
  }
  window.addEventListener('online', sync);
  sync();

  /* Push notifications on this device (Notification settings page). */
  var pushBox = document.querySelector('[data-push-box]');
  var vapid = meta('hrm-vapid');
  function b64ToBytes(s) {
    var pad = '='.repeat((4 - s.length % 4) % 4); var raw = atob((s + pad).replace(/-/g, '+').replace(/_/g, '/'));
    var out = new Uint8Array(raw.length); for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i); return out;
  }
  function post(url, body) {
    return fetch(url, { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': meta('csrf-token') }, body: JSON.stringify(body || {}) })
      .then(function (r) { return r.json(); });
  }
  function setState(state, text) {
    if (!pushBox) return;
    pushBox.setAttribute('data-state', state);
    var s = pushBox.querySelector('[data-push-status]'); if (s) s.textContent = text;
  }
  if (pushBox) {
    if (!vapid || !('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) {
      setState('unsupported', 'This browser cannot receive push notifications. On iPhone, add HRMaster+ to your Home Screen first (Share → Add to Home Screen), then open it from there.');
    } else {
      navigator.serviceWorker.ready.then(function (reg) { return reg.pushManager.getSubscription(); }).then(function (sub) {
        if (Notification.permission === 'denied') setState('blocked', 'Notifications are blocked for this site in your browser settings.');
        else setState(sub ? 'on' : 'off', sub ? 'Push notifications are on for this device.' : 'Push notifications are off for this device.');
      });
      pushBox.addEventListener('click', function (e) {
        var b = e.target.closest('[data-push-action]'); if (!b) return;
        var act = b.getAttribute('data-push-action');
        navigator.serviceWorker.ready.then(function (reg) {
          if (act === 'enable') {
            return Notification.requestPermission().then(function (perm) {
              if (perm !== 'granted') { setState('blocked', 'Permission was not given, so push stays off.'); return null; }
              return reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToBytes(vapid) })
                .then(function (sub) { return post('/app/push/subscribe', sub.toJSON()); })
                .then(function () { setState('on', 'Push notifications are on for this device.'); location.reload(); });
            });
          }
          if (act === 'disable') {
            return reg.pushManager.getSubscription().then(function (sub) {
              if (!sub) return null;
              var ep = sub.endpoint;
              return sub.unsubscribe().then(function () { return post('/app/push/unsubscribe', { endpoint: ep }); });
            }).then(function () { setState('off', 'Push notifications are off for this device.'); location.reload(); });
          }
          if (act === 'test') {
            return post('/app/push/test').then(function (r) { setState('on', r.sent ? 'Test sent — it should appear in a moment.' : 'No device received the test. Try turning push off and on again.'); });
          }
          return null;
        }).catch(function (err) { setState('error', 'Could not change push notifications: ' + err.message); });
      });
    }
  }
})();
