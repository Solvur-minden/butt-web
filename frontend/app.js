/* =====================================================================
   BUTT Studio Control – Frontend
   Vanilla JS, keine Abhängigkeiten. Struktur:
     1. Hilfsfunktionen & API
     2. Toasts
     3. Hold-to-confirm / Press-Feedback
     4. VU-Meter (Canvas, 60 fps, Peak-Hold, Clip)
     5. Live-Verbindung (WebSocket mit Reconnect & Watchdog)
     6. Rendering des Zustands
     7. Aktionen & Event-Bindings
   ===================================================================== */
'use strict';

(() => {
  const $ = (id) => document.getElementById(id);
  const app = $('app');

  // ===================================================================
  // 1. Hilfsfunktionen & API
  // ===================================================================
  const storage = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch { /* Kiosk ohne Storage */ } },
  };

  const params = new URLSearchParams(location.search);
  let token = params.get('token') || storage.get('buttWebToken') || '';
  if (params.get('token')) {
    storage.set('buttWebToken', token);
    params.delete('token');
    const q = params.toString();
    history.replaceState(null, '', location.pathname + (q ? `?${q}` : ''));
  }
  if (params.get('kiosk') === '1') document.body.classList.add('kiosk');

  // Große Bildschirme (z. B. PC mit 1920×1080): die Oberfläche wächst im Ganzen mit,
  // damit sie aussieht wie am Pi-Display (1024×600) statt sich in die Breite zu ziehen.
  // Schmale Bildschirme (Handy) bekommen stattdessen ihr eigenes, scrollbares Layout.
  let uiZoom = 1;
  function applyZoom() {
    const w = window.innerWidth;
    const h = window.innerHeight;
    const z = w > 900 ? Math.max(1, Math.min(w / 1024, h / 600)) : 1;
    const rounded = Math.round(z * 100) / 100;
    if (rounded === uiZoom) return false;
    uiZoom = rounded;
    const root = document.documentElement;
    root.style.zoom = uiZoom === 1 ? '' : String(uiZoom);
    root.style.setProperty('--zoom', String(uiZoom));
    return true;
  }
  applyZoom();


  const nf0 = new Intl.NumberFormat('de-DE', { maximumFractionDigits: 0 });
  const nf1 = new Intl.NumberFormat('de-DE', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
  const nf2 = new Intl.NumberFormat('de-DE', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const pad2 = (n) => String(n).padStart(2, '0');

  const fmtDuration = (sec) => {
    const s = Math.max(0, Math.floor(sec));
    return `${pad2(Math.floor(s / 3600))}:${pad2(Math.floor((s % 3600) / 60))}:${pad2(s % 60)}`;
  };
  const fmtBytes = (kb) => {
    if (kb == null) return '—';
    if (kb < 1024) return `${nf0.format(kb)} kB`;
    if (kb < 1024 * 1024) return `${nf1.format(kb / 1024)} MB`;
    return `${nf2.format(kb / 1048576)} GB`;
  };
  const fmtDb = (db) => (db <= -89.5 ? '−∞' : `${db < -0.05 ? '−' : db > 0.05 ? '+' : ''}${nf1.format(Math.abs(db))}`);
  // Verstärkung mit Vorzeichen wie in BUTT ("+6,0"), 0 ohne Vorzeichen
  const fmtGain = (db) => (db == null ? '—' : db <= -99 ? '−∞'
    : `${db < -0.05 ? '−' : db > 0.05 ? '+' : ''}${nf1.format(Math.abs(Math.round(db * 10) / 10))}`);
  // PipeWire-Lautstärke ist kubisch: dB = 60 · log10(Prozent / 100)
  const pctToDb = (v) => (v <= 0 ? -120 : 60 * Math.log10(v / 100));

  function setText(el, text) {
    const t = text == null ? '' : String(text);
    if (el._t !== t) { el._t = t; el.textContent = t; }
  }
  function setData(el, key, value) {
    const v = String(value);
    if (el.dataset[key] !== v) el.dataset[key] = v;
  }
  function setIcon(el, id) {
    const use = el.querySelector('.btn-inner use');
    if (use && use.getAttribute('href') !== `#${id}`) use.setAttribute('href', `#${id}`);
  }
  function h(tag, attrs = {}, ...children) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v == null || v === false) continue;
      if (k === 'class') el.className = v;
      else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? '' : v);
    }
    for (const c of children.flat()) {
      if (c == null) continue;
      el.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return el;
  }
  function icon(id, cls = 'ico') {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', cls);
    const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    use.setAttribute('href', `#${id}`);
    svg.append(use);
    return svg;
  }
  const vibrate = (ms) => {
    // Chrome blockiert vibrate() vor der ersten Nutzerinteraktion (und loggt einen Fehler)
    if (navigator.userActivation && !navigator.userActivation.hasBeenActive) return;
    try { navigator.vibrate?.(ms); } catch { /* egal */ }
  };

  async function api(path, body) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 10000);
    let res;
    try {
      res = await fetch(path, {
        method: body === undefined ? 'GET' : 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(token ? { 'X-Token': token } : {}),
        },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: ctrl.signal,
        cache: 'no-store',
      });
    } catch (err) {
      throw new Error(err.name === 'AbortError' ? 'Zeitüberschreitung – Backend antwortet nicht' : 'Backend nicht erreichbar');
    } finally {
      clearTimeout(timer);
    }
    let data = null;
    try { data = await res.json(); } catch { /* kein JSON */ }
    if (!res.ok) {
      const d = data && data.detail;
      throw new Error(typeof d === 'string' ? d : res.status === 422 ? 'Ungültige Eingabe' : `Fehler ${res.status}`);
    }
    return data;
  }

  // ===================================================================
  // 2. Toasts
  // ===================================================================
  const Toasts = (() => {
    const root = $('toasts');
    const items = new Map();
    const ICONS = { success: 'i-check', warning: 'i-alert', error: 'i-alert', info: 'i-info' };
    const DUR = { success: 3800, info: 3800, warning: 6000, error: 8000 };

    function dismiss(key) {
      const it = items.get(key);
      if (!it) return;
      items.delete(key);
      clearTimeout(it.timer);
      it.node.classList.add('is-leaving');
      it.node.addEventListener('animationend', () => it.node.remove(), { once: true });
      setTimeout(() => it.node.remove(), 400);
    }

    function show(level, message, { duration } = {}) {
      if (!message) return;
      const lvl = ICONS[level] ? level : 'info';
      const key = `${lvl}|${message}`;
      const ms = duration ?? DUR[lvl];
      const existing = items.get(key);
      if (existing) {
        existing.count += 1;
        existing.countEl.hidden = false;
        existing.countEl.textContent = `×${existing.count}`;
        clearTimeout(existing.timer);
        existing.timer = setTimeout(() => dismiss(key), ms);
        return;
      }
      if (items.size >= 4) dismiss(items.keys().next().value);
      const countEl = h('span', { class: 'count', hidden: true });
      const node = h('div', {
        class: 'toast', 'data-level': lvl, role: lvl === 'error' ? 'alert' : 'status',
        onclick: () => dismiss(key),
      }, icon(ICONS[lvl]), h('div', { class: 'msg' }, message), countEl);
      root.append(node);
      items.set(key, { node, countEl, count: 1, timer: setTimeout(() => dismiss(key), ms) });
      if (lvl === 'error') vibrate([30, 60, 30]);
    }

    return { show };
  })();

  // ===================================================================
  // 3. Press-Feedback & Hold-to-confirm
  // ===================================================================
  const PRESSABLE = '.btn, .target-btn, .server-item, .segmented button, .mute-btn, .addr';
  document.addEventListener('pointerdown', (e) => {
    const el = e.target.closest(PRESSABLE);
    if (el && !el.disabled) el.classList.add('is-pressed');
  }, { passive: true });
  const release = () => document.querySelectorAll('.is-pressed').forEach((el) => el.classList.remove('is-pressed'));
  ['pointerup', 'pointercancel', 'dragstart', 'blur'].forEach((ev) => window.addEventListener(ev, release, { passive: true }));

  let lastHoldHint = 0;
  function holdHint() {
    const now = performance.now();
    if (now - lastHoldHint < 2500) return;
    lastHoldHint = now;
    Toasts.show('info', 'Zum Bestätigen gedrückt halten', { duration: 2000 });
  }

  /**
   * Ein Button mit zwei Modi (data-mode):
   *   tap  – normaler Klick → onTap()
   *   hold – Füllbalken; erst nach `duration` ms → onHold()
   */
  function bindAction(el, { duration = 900, onTap, onHold }) {
    let timer = null;
    let pointerId = null;
    // Wer zum Halten gedrückt hat, darf beim Loslassen nichts antippen – auch wenn
    // der Knopf inzwischen umgeschaltet hat (z. B. "Beenden" → "Live gehen").
    let pressWasHold = false;
    let blockTapUntil = 0;
    const isHold = () => el.dataset.mode === 'hold';

    const start = () => {
      el.style.setProperty('--hold-ms', `${duration}ms`);
      el.classList.remove('is-holding', 'is-confirmed');
      void el.offsetWidth; // Transition sicher bei 0 beginnen
      el.classList.add('is-holding');
      vibrate(8);
      timer = setTimeout(() => {
        timer = null;
        el.classList.remove('is-holding');
        el.classList.add('is-confirmed');
        setTimeout(() => el.classList.remove('is-confirmed'), 450);
        vibrate(35);
        blockTapUntil = performance.now() + 1500;
        onHold?.();
      }, duration);
    };
    const cancel = (hint) => {
      if (!timer) return;
      clearTimeout(timer);
      timer = null;
      el.classList.remove('is-holding');
      if (hint) holdHint();
    };

    el.addEventListener('pointerdown', (e) => {
      pressWasHold = isHold();
      if (el.disabled || !isHold() || (e.pointerType === 'mouse' && e.button !== 0)) return;
      pointerId = e.pointerId;
      try { el.setPointerCapture(e.pointerId); } catch { /* egal */ }
      start();
    });
    el.addEventListener('pointerup', (e) => {
      if (e.pointerId !== pointerId) return;
      pointerId = null;
      cancel(true);
    });
    el.addEventListener('pointercancel', () => { pointerId = null; cancel(false); });
    el.addEventListener('lostpointercapture', () => { pointerId = null; cancel(false); });
    el.addEventListener('click', (e) => {
      const wasHold = pressWasHold;
      pressWasHold = false;
      if (isHold() || wasHold || performance.now() < blockTapUntil) { e.preventDefault(); return; }
      if (!el.disabled) onTap?.();
    });
    el.addEventListener('keydown', (e) => {
      if (!isHold() || (e.key !== ' ' && e.key !== 'Enter')) return;
      e.preventDefault();
      if (!e.repeat && !timer && !el.disabled) start();
    });
    el.addEventListener('keyup', (e) => {
      if (!isHold() || (e.key !== ' ' && e.key !== 'Enter')) return;
      e.preventDefault();
      cancel(true);
    });
    el.addEventListener('contextmenu', (e) => e.preventDefault());
  }

  // ===================================================================
  // 4. VU-Meter
  // ===================================================================
  const FLOOR = -90;
  // Nichtlineare Skala: mehr Auflösung im Arbeitsbereich (−24…0 dBFS)
  const SCALE = [[-60, 0], [-50, 0.07], [-40, 0.16], [-30, 0.28], [-24, 0.37], [-18, 0.48],
    [-12, 0.62], [-9, 0.7], [-6, 0.79], [-3, 0.89], [0, 1]];
  const ZONE_AMBER = -12;
  const ZONE_RED = -3;

  function dbToPos(db) {
    if (db <= SCALE[0][0]) return 0;
    if (db >= 0) return 1;
    for (let i = 1; i < SCALE.length; i++) {
      const [d1, p1] = SCALE[i];
      if (db <= d1) {
        const [d0, p0] = SCALE[i - 1];
        return p0 + ((db - d0) / (d1 - d0)) * (p1 - p0);
      }
    }
    return 1;
  }
  function posToDb(pos) {
    if (pos <= 0) return SCALE[0][0];
    for (let i = 1; i < SCALE.length; i++) {
      const [d1, p1] = SCALE[i];
      if (pos <= p1) {
        const [d0, p0] = SCALE[i - 1];
        return d0 + ((pos - p0) / (p1 - p0)) * (d1 - d0);
      }
    }
    return 0;
  }
  const zoneOf = (db) => (db >= ZONE_RED ? 'red' : db >= ZONE_AMBER ? 'amber' : 'green');

  class VUMeter {
    constructor(canvas, wrap, readouts, clipLeds) {
      this.canvas = canvas;
      this.wrap = wrap;
      this.ctx = canvas.getContext('2d');
      this.readouts = readouts;
      this.clipLeds = clipLeds;
      this.ch = [0, 1].map(() => ({
        pending: -Infinity, target: FLOOR, peak: FLOOR,
        rmsTarget: FLOOR, rms: FLOOR, hold: FLOOR, holdAt: 0, clipAt: -1e9,
      }));
      this.lastFrameAt = -1e9;
      this.staleMs = 400;
      this.lastTs = performance.now();
      this.lastDrawKey = '';
      this.lastReadoutAt = 0;
      this.geo = null;
      this.ro = new ResizeObserver(() => this.layout());
      this.ro.observe(wrap);
      this.layout();
      wrap.addEventListener('click', () => this.reset());
      clipLeds.forEach((led) => led.addEventListener('click', () => this.reset()));
      this.loop = this.loop.bind(this);
      requestAnimationFrame(this.loop);
    }

    reset() {
      for (const c of this.ch) { c.hold = c.peak; c.clipAt = -1e9; }
      this.lastDrawKey = '';
    }

    push(frame) {
      const now = performance.now();
      for (let i = 0; i < 2; i++) {
        const c = this.ch[i];
        c.pending = Math.max(c.pending, frame.p[i]);
        c.rmsTarget = frame.r[i];
        if (frame.c && frame.c[i]) c.clipAt = now;
      }
      this.lastFrameAt = now;
      this.staleMs = frame.s === 'butt' ? 2600 : 450;
    }

    layout() {
      // Layout-Pixel messen; bei vergrößerter Oberfläche (CSS-Zoom) die Auflösung
      // entsprechend erhöhen, damit Balken und Skala scharf bleiben.
      const cw = Math.max(60, this.wrap.offsetWidth);
      const chh = Math.max(40, this.wrap.offsetHeight);
      const rect = this.wrap.getBoundingClientRect();
      const zoomed = rect.width > 0 ? rect.width / cw : 1;
      const z = zoomed > 1.01 ? zoomed : 1;
      const dpr = Math.min((window.devicePixelRatio || 1) * z, 4);
      this.canvas.width = Math.round(cw * dpr);
      this.canvas.height = Math.round(chh * dpr);

      // Zwei waagerechte Balken (passen zu L/R und den Werten daneben), Skala darunter
      const W = this.canvas.width;
      const H = this.canvas.height;
      const barH = Math.round(12 * dpr);
      const yL = Math.round(2 * dpr);
      const yR = yL + barH + Math.round(10 * dpr);
      const usedW = W;
      const radius = Math.round(barH / 2);
      this.geo = { dpr, W, H, barH, yL, yR, usedW, nSeg: usedW, radius };

      const cs = getComputedStyle(document.documentElement);
      const cssv = (name, fb) => cs.getPropertyValue(name).trim() || fb;

      // --- Hintergrund: Spuren + Skala --------------------------------------
      const bg = document.createElement('canvas');
      bg.width = W; bg.height = H;
      const b = bg.getContext('2d');
      b.fillStyle = cssv('--vu-track', '#272d36');
      for (const y of [yL, yR]) {
        b.beginPath();
        b.roundRect(0, y, usedW, barH, radius);
        b.fill();
      }
      const marks = usedW / dpr < 420 ? [-60, -30, -20, -12, -6, 0] : [-60, -45, -30, -20, -12, -6, -3, 0];
      b.font = `400 ${Math.round(11 * dpr)}px ${cssv('--font-num', 'system-ui, sans-serif')}`;
      b.textBaseline = 'alphabetic';
      b.fillStyle = cssv('--text-faint', '#59616c');
      const ty = yR + barH + Math.round(15 * dpr);
      for (const m of marks) {
        const x = dbToPos(m) * usedW;
        b.textAlign = m === -60 ? 'left' : m === 0 ? 'right' : 'center';
        b.fillText(m === 0 ? '0' : `−${Math.abs(m)}`, x, ty);
      }
      // feine Striche an den Zonengrenzen
      b.fillStyle = 'rgba(255,255,255,0.10)';
      for (const m of [ZONE_AMBER, ZONE_RED]) {
        const x = Math.round(dbToPos(m) * usedW);
        b.fillRect(x, yR + barH + Math.round(3 * dpr), Math.max(1, Math.round(dpr)), Math.round(3 * dpr));
      }

      // --- Füllung: klare Zonen wie am Pult ---------------------------------
      const lit = document.createElement('canvas');
      lit.width = usedW; lit.height = barH;
      const l = lit.getContext('2d');
      const grad = l.createLinearGradient(0, 0, usedW, 0);
      const at = (db) => Math.min(1, Math.max(0, dbToPos(db)));
      const cG = cssv('--vu-mid', '#2bb3a1');
      const cA = cssv('--vu-warm', '#e2a23b');
      const cR = cssv('--vu-hot', '#e5483e');
      grad.addColorStop(0, cG);
      grad.addColorStop(at(ZONE_AMBER), cG);
      grad.addColorStop(at(ZONE_AMBER), cA);
      grad.addColorStop(at(ZONE_RED), cA);
      grad.addColorStop(at(ZONE_RED), cR);
      grad.addColorStop(1, cR);
      l.fillStyle = grad;
      l.beginPath();
      l.roundRect(0, 0, usedW, barH, radius);
      l.fill();

      this.holdColor = cssv('--vu-hold', '#eef1f4');
      this.bg = bg;
      this.lit = lit;
      this.lastDrawKey = '';
    }

    segCount(db) { return Math.round(dbToPos(db) * this.geo.nSeg); }

    loop(ts) {
      const dt = Math.min(0.1, Math.max(0, (ts - this.lastTs) / 1000));
      this.lastTs = ts;
      const stale = ts - this.lastFrameAt > this.staleMs;

      for (const c of this.ch) {
        if (c.pending > -Infinity) { c.target = c.pending; c.pending = -Infinity; }
        if (stale) { c.target = FLOOR; c.rmsTarget = FLOOR; }
        // Peak: sofortiger Anstieg, lineares Abfallen (≈ 20 dB/s)
        c.peak = c.target >= c.peak ? c.target : Math.max(c.target, c.peak - 20 * dt);
        // RMS: exponentiell (Attack 60 ms / Release 300 ms)
        const tau = c.rmsTarget > c.rms ? 0.06 : 0.3;
        c.rms += (c.rmsTarget - c.rms) * (1 - Math.exp(-dt / tau));
        c.rms = Math.min(c.rms, c.peak);
        // Peak-Hold: 1,5 s halten, dann 24 dB/s fallen
        if (c.peak >= c.hold) { c.hold = c.peak; c.holdAt = ts; }
        else if (ts - c.holdAt > 1500) c.hold = Math.max(c.peak, c.hold - 24 * dt);
      }

      this.draw();

      // Clip-LEDs (2,5 s gelatcht)
      for (let i = 0; i < 2; i++) {
        const on = ts - this.ch[i].clipAt < 2500;
        if (this.clipLeds[i]._on !== on) { this.clipLeds[i]._on = on; this.clipLeds[i].classList.toggle('is-on', on); }
      }
      // Ziffernanzeige mit ~8 Hz (DOM schonen)
      if (ts - this.lastReadoutAt > 120) {
        this.lastReadoutAt = ts;
        for (let i = 0; i < 2; i++) {
          const v = this.ch[i].hold;
          setText(this.readouts[i], fmtDb(v));
          setData(this.readouts[i], 'zone', v <= -89.5 ? 'none' : zoneOf(v));
        }
      }
      requestAnimationFrame(this.loop);
    }

    draw() {
      const g = this.geo;
      if (!g) return;
      const n = this.ch.map((c) => [this.segCount(c.peak), this.segCount(c.rms), this.segCount(c.hold)]);
      const key = n.flat().join(',');
      if (key === this.lastDrawKey) return; // nichts verändert → kein Repaint
      this.lastDrawKey = key;

      const ctx = this.ctx;
      ctx.globalAlpha = 1;
      ctx.clearRect(0, 0, g.W, g.H);
      ctx.drawImage(this.bg, 0, 0);
      const ys = [g.yL, g.yR];
      const lineW = Math.max(2, Math.round(2 * g.dpr));
      ctx.fillStyle = this.holdColor;
      for (let i = 0; i < 2; i++) {
        const [nPeak, nRms, nHold] = n[i];
        const y = ys[i];
        // RMS: volle Helligkeit
        if (nRms > 0) this.blit(y, 0, nRms, 1);
        // Spitze oberhalb RMS: gedimmt
        if (nPeak > nRms) this.blit(y, nRms, nPeak, 0.4);
        // gehaltene Spitze: feiner heller Strich
        if (nHold > 2) ctx.fillRect(Math.min(g.usedW - lineW, nHold - lineW), y, lineW, g.barH);
      }
    }

    blit(y, fromSeg, toSeg, alpha) {
      const g = this.geo;
      const w = toSeg - fromSeg;
      if (w <= 0) return;
      this.ctx.globalAlpha = alpha;
      this.ctx.drawImage(this.lit, fromSeg, 0, w, g.barH, fromSeg, y, w, g.barH);
      this.ctx.globalAlpha = 1;
    }
  }

  const meter = new VUMeter($('meter'), $('meterWrap'), [$('peakL'), $('peakR')], [$('clipL'), $('clipR')]);
  window.addEventListener('resize', () => { if (applyZoom()) meter.layout(); });
  // Skala neu zeichnen, sobald die eingebettete Schrift geladen ist
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => meter.layout()).catch(() => {});

  // ===================================================================
  // 5. Live-Verbindung
  // ===================================================================
  let S = null; // letzter Zustand vom Backend
  let wsUp = false;
  let bannerTimer = null;
  const busy = new Set();

  function setWs(up, code) {
    wsUp = up;
    setData(app, 'ws', up ? 'up' : 'down');
    clearTimeout(bannerTimer);
    if (up) {
      $('connBanner').hidden = true;
    } else {
      bannerTimer = setTimeout(() => { if (!wsUp) $('connBanner').hidden = false; }, 1200);
      if (code === 4401) Toasts.show('error', 'Zugriff verweigert – UI mit ?token=… öffnen');
    }
    render();
  }

  const Live = {
    ws: null,
    backoff: 400,
    lastMsg: 0,
    retryTimer: null,

    connect() {
      clearTimeout(this.retryTimer);
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      const url = `${proto}://${location.host}/ws${token ? `?token=${encodeURIComponent(token)}` : ''}`;
      let ws;
      try { ws = new WebSocket(url); } catch { this.retry(); return; }
      this.ws = ws;
      ws.onopen = () => {
        this.backoff = 400;
        this.lastMsg = performance.now();
        setWs(true);
      };
      ws.onmessage = (ev) => {
        this.lastMsg = performance.now();
        let msg;
        try { msg = JSON.parse(ev.data); } catch { return; }
        handleMessage(msg);
      };
      ws.onclose = (ev) => {
        if (this.ws !== ws) return;
        this.ws = null;
        setWs(false, ev.code);
        this.retry(ev.code === 4401 ? 8000 : null);
      };
      ws.onerror = () => { /* onclose folgt */ };
    },

    retry(ms) {
      clearTimeout(this.retryTimer);
      const delay = ms ?? this.backoff;
      this.backoff = Math.min(this.backoff * 1.7, 5000);
      this.retryTimer = setTimeout(() => this.connect(), delay);
    },

    watchdog() {
      const ws = this.ws;
      if (!ws || ws.readyState !== WebSocket.OPEN) return;
      if (performance.now() - this.lastMsg > 5000) {
        ws.close(); // hängende Verbindung → onclose → Reconnect
        return;
      }
      try { ws.send('ping'); } catch { /* egal */ }
    },
  };

  let uiBuild = null; // Stand der geladenen Oberfläche

  function handleMessage(msg) {
    switch (msg.type) {
      case 'hello':
        // Nach einem Update liefert der Server neue Dateien → einmal neu laden
        if (uiBuild && msg.build && msg.build !== uiBuild) {
          location.reload();
          return;
        }
        uiBuild = uiBuild || msg.build || null;
        break;
      case 'm':
        meter.push(msg);
        break;
      case 'state':
        S = msg.data;
        render();
        break;
      case 'toast':
        Toasts.show(msg.level, msg.message);
        break;
      default:
        break;
    }
  }

  // ===================================================================
  // 6. Rendering
  // ===================================================================
  const el = {
    enginePill: $('enginePill'), enginePillText: $('enginePillText'),
    serverPicker: $('serverPicker'), serverName: $('serverName'), serverDetail: $('serverDetail'),
    serverPicker2: $('serverPicker2'), serverName2: $('serverName2'), serverDetail2: $('serverDetail2'),
    streamPanel: $('streamPanel'), streamStateText: $('streamStateText'), silenceBadge: $('silenceBadge'),
    streamTimer: $('streamTimer'), streamBtn: $('streamBtn'), streamBtnLabel: $('streamBtnLabel'),
    streamBtnHint: $('streamBtnHint'), offlineCover: $('offlineCover'), offlineTitle: $('offlineTitle'),
    offlineDetail: $('offlineDetail'), restartInline: $('restartInline'),
    monitorPanel: $('monitorPanel'), monitorModes: $('monitorModes'),
    muteBtn: $('muteBtn'), volSlider: $('volSlider'), volVal: $('volVal'),
    monitorStatus: $('monitorStatus'), monitorStatusText: $('monitorStatusText'),
    urlBtn: $('urlBtn'), urlBtnText: $('urlBtnText'),
    sysEngine: $('sysEngine'), sysEngineText: $('sysEngineText'), sysService: $('sysService'),
    sysServiceText: $('sysServiceText'), sysAudio: $('sysAudio'), sysAudioText: $('sysAudioText'),
    sysWs: $('sysWs'), sysWsText: $('sysWsText'), restartBtn: $('restartBtn'),
    meterOverlay: $('meterOverlay'), meterOverlayText: $('meterOverlayText'), meterSource: $('meterSource'),
    gainRow: $('gainRow'), gainVal: $('gainVal'), gainSlider: $('gainSlider'), gainSub: $('gainSub'),
  };

  // Timer laufen lokal weiter und werden mit jedem Zustand resynchronisiert
  const timers = {
    stream: { el: el.streamTimer, base: 0, at: 0, run: false, shown: -1 },
  };
  function syncTimer(t, seconds, running) {
    t.base = seconds || 0;
    t.at = performance.now();
    t.run = running;
  }
  function tickTimers() {
    const now = performance.now();
    for (const t of Object.values(timers)) {
      let s = Math.floor(t.run ? t.base + (now - t.at) / 1000 : t.base);
      if (t.run && s < t.shown && t.shown - s <= 2) s = t.shown; // nie rückwärts zucken
      if (s !== t.shown) {
        t.shown = s;
        t.el.innerHTML = fmtDuration(s).replace(/:/g, '<span class="sep">:</span>');
      }
    }
  }

  const STREAM_TEXT = {
    live: 'Auf Sendung', connecting: 'Verbinde mit dem Server …', disconnecting: 'Sendung wird beendet …',
    disconnected: 'Bereit zum Senden', offline: 'BUTT ist nicht erreichbar', restarting: 'BUTT startet neu …',
  };

  function serverDetail(s) {
    if (!s) return '';
    return s.address ? `${s.address}${s.port ? `:${s.port}` : ''}` : (s.type || '');
  }


  // Gesamtzustand: live, sobald einer der beiden Server sendet
  function secondSlot() {
    return S && S.second && S.second.enabled ? S.second : null;
  }
  function combinedState() {
    const sec = secondSlot();
    const states = [S.stream.state];
    if (sec && sec.selected) states.push(sec.stream.state);
    for (const s of ['live', 'connecting', 'disconnecting']) if (states.includes(s)) return s;
    return S.stream.state;
  }

  function renderTarget(slot, btn, nameEl, detailEl, name, stream, engine) {
    const servers = S.servers || { items: [] };
    const state = !name && slot === 2 ? 'none' : stream.state;
    const srv = servers.items.find((x) => x.name === name);
    let detail = srv ? serverDetail(srv) : '';
    let dot = 'idle';
    if (state === 'none') { detail = 'Tippen zum Wählen'; dot = 'none'; }
    else if (state === 'live') {
      dot = 'live';
      detail = stream.listeners != null ? `${nf0.format(stream.listeners)} Hörer` : 'Live';
    } else if (state === 'connecting') { dot = 'connecting'; detail = 'Verbinde …'; }
    else if (state === 'disconnecting') { dot = 'connecting'; detail = 'Wird beendet …'; }
    else if (state === 'restarting') { dot = 'connecting'; detail = 'Startet neu …'; }
    else if (state === 'offline' || (engine && engine.known && !engine.reachable)) {
      dot = 'offline'; detail = slot === 2 ? 'Zweite Instanz antwortet nicht' : 'BUTT antwortet nicht';
    }
    setText(nameEl, name || (slot === 2 ? 'Zweiter Server' : (servers.items.length ? 'Server wählen' : 'Keine Server angelegt')));
    setText(detailEl, detail || servers.error || '');
    setData(btn, 'state', dot);
    const locked = ['live', 'connecting', 'disconnecting'].includes(state);
    setData(btn, 'locked', locked ? 1 : 0);
    btn.title = locked ? 'Wechseln geht nur, wenn nicht gesendet wird' : `Server ${slot} wählen`;
  }

  function render() {
    renderWsStatus();
    if (!S) return;
    const e = S.engine;
    const st = S.stream;
    const m = S.meter || {};
    const engineOk = e.reachable && !e.restarting;
    const canAct = wsUp && engineOk;
    const sec = secondSlot();
    const streamState = combinedState();

    setData(app, 'live', streamState === 'live' ? 1 : 0);
    if (S.station) setText($('brandName'), S.station);

    // --- Kopfzeile -----------------------------------------------------
    if (e.restarting) { setData(el.enginePill, 'tone', 'warn'); setText(el.enginePillText, 'Neustart …'); }
    else if (!e.known) { setData(el.enginePill, 'tone', 'muted'); setText(el.enginePillText, 'Prüfe Engine …'); }
    else if (e.reachable) {
      const live = streamState === 'live';
      setData(el.enginePill, 'tone', live ? 'live' : 'ok');
      setText(el.enginePillText, live ? 'On Air' : 'Engine bereit');
    } else { setData(el.enginePill, 'tone', 'error'); setText(el.enginePillText, 'Engine offline'); }

    const servers = S.servers || { items: [] };
    const active1 = ['live', 'connecting', 'disconnecting'].includes(st.state);
    renderTarget(1, el.serverPicker, el.serverName, el.serverDetail,
      (active1 && st.server) || servers.selected, st, e);
    el.serverPicker2.hidden = !sec;
    if (sec) {
      const active2 = ['live', 'connecting', 'disconnecting'].includes(sec.stream.state);
      renderTarget(2, el.serverPicker2, el.serverName2, el.serverDetail2,
        (active2 && sec.stream.server) || sec.selected, sec.stream, sec.engine);
    }

    // --- Stream ----------------------------------------------------------
    const panelState = ['offline', 'restarting'].includes(streamState) ? 'offline' : streamState;
    setData(el.streamPanel, 'state', panelState);
    setText(el.streamStateText, STREAM_TEXT[streamState] || streamState);
    let since = '';
    if (streamState === 'live' && st.seconds != null) {
      const start = new Date(Date.now() - st.seconds * 1000);
      since = `seit ${pad2(start.getHours())}:${pad2(start.getMinutes())}`;
    }
    setText($('streamSince'), since);
    el.silenceBadge.hidden = !(streamState === 'live' && st.signal_present === false && st.signal_absent);
    const timerSecs = st.state === 'live' || !sec || sec.stream.state !== 'live' ? st.seconds : sec.stream.seconds;
    syncTimer(timers.stream, timerSecs, streamState === 'live');

    const sb = el.streamBtn;
    const targetNames = [S.servers?.selected, sec ? sec.selected : null].filter(Boolean);
    let variant = 'start'; let mode = 'tap'; let label = 'Live gehen';
    const targets = targetNames.join(' und ');
    let hint = targets ? `Stream zu ${targets} starten` : 'Stream starten'; let ico = 'i-broadcast'; let disabled = !canAct;
    if (streamState === 'connecting') {
      variant = 'cancel'; label = 'Abbrechen'; hint = targets ? `Verbinde mit ${targets} …` : 'Verbinde …'; ico = 'i-stop';
    } else if (streamState === 'live') {
      variant = 'stop'; mode = 'hold'; label = 'Sendung beenden'; hint = 'Zum Beenden gedrückt halten'; ico = 'i-stop';
    } else if (streamState === 'disconnecting') {
      variant = 'stop'; label = 'Wird beendet …'; hint = ''; ico = 'i-stop'; disabled = true;
    } else if (!canAct && e.known && !e.reachable) {
      hint = 'BUTT antwortet nicht';
    }
    sb.setAttribute('aria-label', streamState === 'live' ? 'Sendung beenden – gedrückt halten' : label);
    if (busy.has('stream')) disabled = true;
    setData(sb, 'variant', variant);
    setData(sb, 'mode', mode);
    setText(el.streamBtnLabel, label);
    setText(el.streamBtnHint, hint);
    setIcon(sb, ico);
    if (sb.disabled !== disabled) sb.disabled = disabled;

    const showOffline = (e.known && !e.reachable) || e.restarting;
    el.offlineCover.hidden = !showOffline;
    if (showOffline) {
      setText(el.offlineTitle, e.restarting ? 'BUTT startet neu …' : 'BUTT ist nicht erreichbar');
      setText(el.offlineDetail, e.restarting
        ? 'Das dauert ein paar Sekunden. Die Anzeige aktualisiert sich von selbst.'
        : `${(e.error || 'BUTT antwortet nicht auf Befehle').replace(/\.?$/, '.')}${e.restart_available ? ' Halte den Knopf, um BUTT neu zu starten.' : ''}`);
      el.restartInline.hidden = !e.restart_available;
      el.restartInline.disabled = !wsUp || e.restarting || busy.has('restart');
    }

    // --- Abhören ---------------------------------------------------------
    renderMonitor(S.monitor);

    // --- Systemleiste ----------------------------------------------------
    setData(el.sysEngine, 'tone', e.restarting ? 'warn' : !e.known ? 'muted' : e.reachable ? 'ok' : 'error');
    setText(el.sysEngineText, `${e.host}:${e.port}${e.known && !e.reachable && !e.restarting ? ' · keine Antwort' : ''}`);
    el.sysEngine.title = e.error || e.binary || '';

    const svc = e.service || {};
    const SVC = {
      active: ['ok', 'aktiv'], activating: ['warn', 'startet'], deactivating: ['warn', 'stoppt'],
      reloading: ['warn', 'lädt neu'], failed: ['error', 'fehlgeschlagen'], inactive: ['error', 'gestoppt'],
      disabled: ['muted', 'nicht verwaltet'], unknown: ['muted', 'unbekannt'], 'not-found': ['warn', 'Unit fehlt'],
    };
    const [svcTone, svcText] = SVC[svc.active] || ['muted', svc.active || '—'];
    setData(el.sysService, 'tone', svcTone);
    setText(el.sysServiceText, svcText);
    el.sysService.title = svc.name ? `${svc.name}${svc.sub ? ` (${svc.sub})` : ''}` : 'Kein systemd-Dienst konfiguriert';

    let aTone = 'muted'; let aText = '—';
    const rate = m.samplerate ? `${nf1.format(m.samplerate / 1000).replace(',0', '')} kHz` : null;
    if (m.source === 'demo') { aTone = 'info'; aText = 'Demo-Signal'; }
    else if (m.state === 'running') { aTone = 'ok'; aText = [m.device, rate, m.channels ? `${m.channels} ch` : null].filter(Boolean).join(' · '); }
    else if (m.state === 'opening' || m.state === 'starting') { aTone = 'warn'; aText = 'öffne Interface …'; }
    else if (m.fallback === 'butt') { aTone = 'warn'; aText = 'Interface fehlt · BUTT-Pegel'; }
    else if (m.state === 'unavailable') { aTone = 'error'; aText = 'PortAudio fehlt'; }
    else { aTone = 'error'; aText = 'kein Eingang'; }
    setData(el.sysAudio, 'tone', aTone);
    setText(el.sysAudioText, aText);
    el.sysAudio.title = m.error || (m.xruns ? `${m.xruns} Overruns` : '');

    const onAir = e.reachable && ['live', 'connecting', 'disconnecting'].includes(streamState);
    const restartDisabled = !wsUp || !e.restart_available || e.restarting || onAir || busy.has('restart');
    if (el.restartBtn.disabled !== restartDisabled) el.restartBtn.disabled = restartDisabled;
    el.restartBtn.title = !e.restart_available ? 'Kein Neustart-Befehl konfiguriert'
      : onAir ? 'Während der Sendung gesperrt'
        : 'Gedrückt halten, um den BUTT-Dienst neu zu starten';

    // --- Meter-Quelle ----------------------------------------------------
    const meterLive = m.state === 'running' || m.source === 'demo';
    el.meterOverlay.hidden = meterLive || m.fallback === 'butt';
    if (!el.meterOverlay.hidden) setText(el.meterOverlayText, m.error ? `Kein Audio-Eingang\n${m.error}` : 'Kein Audio-Eingang');
    const lv = S.level || {};
    const streamLevel = meterLive && m.source !== 'demo' && lv.meter_is_stream;
    setText(el.meterSource, m.source === 'demo' ? 'Demo-Signal'
      : streamLevel ? 'Sendepegel'
        : meterLive ? 'Eingangspegel'
          : m.fallback === 'butt' ? 'Pegel von BUTT' : 'Kein Signal');
    el.meterSource.title = streamLevel
      ? `Zeigt, was gesendet wird: Eingang plus BUTT-Gain (${fmtGain(lv.meter_gain_db)} dB)`
      : meterLive ? 'Zeigt den Eingang (ohne BUTTs eigene Verstärkung)' : '';

    tickTimers();
  }

  // --- Abhören --------------------------------------------------------
  const MON_TONE = { off: 'muted', starting: 'warn', waiting: 'warn', running: 'ok', error: 'error' };
  let volHoldUntil = 0; // während des Ziehens eingehende Werte ignorieren
  let pendingMode = null; // optimistische Auswahl bis zur Bestätigung

  // Kopfhörer wie am Handy: stufenloser Regler 0–100, aber mit der Lautstärkekurve
  // von Androids Medien-Lautstärke (Reglerstellung → dB). Dadurch klingt jeder
  // Zentimeter Regelweg etwa gleich viel lauter. PipeWire-Prozent sind kubisch:
  // % = 100 · 10^(dB/60).
  const VOL_CURVE = [[1, -58], [20, -40], [60, -17], [100, 0]];
  function volPosToDb(pos) {
    if (pos <= 0) return -Infinity;
    const x = Math.max(1, Math.min(100, pos));
    for (let k = 1; k < VOL_CURVE.length; k++) {
      const [x1, d1] = VOL_CURVE[k];
      if (x <= x1) {
        const [x0, d0] = VOL_CURVE[k - 1];
        return d0 + ((x - x0) / (x1 - x0)) * (d1 - d0);
      }
    }
    return 0;
  }
  const posToPct = (pos) => (pos <= 0 ? 0 : Math.round(100 * 10 ** (volPosToDb(pos) / 60)));
  function pctToPos(pct) {
    if (!(pct > 0)) return 0;
    const db = 60 * Math.log10(Math.min(100, pct) / 100);
    if (db <= VOL_CURVE[0][1]) return 1;
    for (let k = 1; k < VOL_CURVE.length; k++) {
      const [x1, d1] = VOL_CURVE[k];
      if (db <= d1) {
        const [x0, d0] = VOL_CURVE[k - 1];
        return Math.round(x0 + ((db - d0) / (d1 - d0)) * (x1 - x0));
      }
    }
    return 100;
  }
  let volSent = null; // {pos, pct} – zuletzt gesendet, damit der Regler nicht um 1 springt
  const volPosFor = (pct) => (volSent && volSent.pct === pct ? volSent.pos : pctToPos(pct));

  function setVolumeUI(pos) {
    const v = Math.max(0, Math.min(100, Math.round(Number(pos) || 0)));
    el.volSlider.style.setProperty('--pct', `${v}%`);
    if (el.volVal._v !== v) { el.volVal._v = v; el.volVal.innerHTML = `${v}<span class="unit">%</span>`; }
    el.volVal.title = v ? `${fmtGain(volPosToDb(v))} dB (PipeWire ${posToPct(v)} %)` : 'Aus';
    return v;
  }

  function volumeIcon(muted, pos) {
    if (muted || pos === 0) return 'i-mute';
    return pos <= 33 ? 'i-volume-low' : 'i-volume';
  }

  // --- Eingangspegel ----------------------------------------------------
  let gainHoldUntil = 0; // während des Ziehens eingehende Werte ignorieren

  // Anzeige: Gesamtverstärkung in dB = Eingang (PipeWire, 100 % = 0 dB) + BUTTs eigener Gain.
  // Steht der Regler auf der 100-%-Marke, zeigt sie also genau den Wert aus BUTT.
  function buttGain() {
    const b = S?.level?.butt;
    return b && typeof b.total_db === 'number' ? b : null;
  }

  function showGain(v, db) {
    const b = buttGain();
    if (v == null) {
      setText(el.gainVal, '—');
      setData(el.gainRow, 'boost', 0);
      el.gainVal._key = null;
      return;
    }
    const inDb = db != null ? db : pctToDb(v);
    const total = inDb <= -99 ? -120 : inDb + (b ? b.total_db : 0);
    const key = fmtGain(total);
    if (el.gainVal._key !== key) {
      el.gainVal._key = key;
      el.gainVal.innerHTML = `${key}<span class="unit">dB</span>`;
    }
    el.gainSlider.style.setProperty('--pct', `${(Math.min(150, v) / 150) * 100}%`);
    setData(el.gainRow, 'boost', v > 100 ? 1 : 0);
    const parts = [`Eingang ${v} % (${fmtGain(inDb)} dB)`];
    if (b) parts.push(`BUTT ${fmtGain(b.total_db)} dB`);
    if (v > 100) parts.push('Eingang digital verstärkt');
    el.gainRow.title = parts.join(' · ');
    el.gainSlider.setAttribute('aria-valuetext', `${v} Prozent, gesamt ${key} dB`);
  }

  function renderButtGain() {
    const b = buttGain();
    let text = ''; let tone = 'muted'; let title = '';
    if (b) {
      if (b.muted) { text = 'BUTT: Eingang stumm'; tone = 'error'; }
      else { text = `davon in BUTT ${fmtGain(b.total_db)} dB${b.compressor ? ', Kompressor an' : ''}`; tone = b.total_db > 12 ? 'warn' : 'muted'; }
      const det = [`Gain-Regler ${fmtGain(b.master_db)} dB`];
      if (Math.abs(b.mixer_db) >= 0.05) det.push(`Mixer ${fmtGain(b.mixer_db)} dB`);
      if (b.compressor) det.push('Kompressor an');
      if (b.equalizer) det.push('Equalizer an');
      title = `Davon in BUTT: ${det.join(' · ')} – ändern unter „BUTT-Einstellungen“`;
    }
    el.gainSub.hidden = !b;
    setText(el.gainSub, text);
    setData(el.gainSub, 'tone', tone);
    el.gainSub.title = title;
  }

  function renderGain(mon) {
    renderButtGain();
    const v = mon ? mon.input_volume : null;
    const disabled = !wsUp || v == null;
    if (el.gainSlider.disabled !== disabled) el.gainSlider.disabled = disabled;
    if (performance.now() > gainHoldUntil) {
      if (v != null && el.gainSlider.value !== String(v)) el.gainSlider.value = String(v);
      showGain(v, mon ? mon.input_db : null);
    }
  }

  function renderMonitor(mon) {
    renderGain(mon);
    if (!mon) return;
    const mode = pendingMode ?? mon.mode;
    setData(el.monitorPanel, 'mode', mode);
    setData(el.monitorPanel, 'state', mon.state);
    setData(el.monitorPanel, 'muted', mon.muted ? 1 : 0);

    const modeDisabled = !wsUp || busy.has('monitor');
    for (const b of el.monitorModes.querySelectorAll('button')) {
      const on = String(b.dataset.mode === mode);
      if (b.getAttribute('aria-checked') !== on) b.setAttribute('aria-checked', on);
      if (b.disabled !== modeDisabled) b.disabled = modeDisabled;
    }

    const url = mon.stream_url;
    setText(el.urlBtnText, url ? url.replace(/^https?:\/\//, '') : 'Live-Adresse festlegen');
    el.urlBtn.title = url ? `Live-Adresse (${mon.stream_url_source}): ${url}` : 'Live-Stream-Adresse festlegen';

    const hasSink = mon.volume != null;
    const volDisabled = !wsUp || !hasSink;
    if (el.volSlider.disabled !== volDisabled) el.volSlider.disabled = volDisabled;
    if (el.muteBtn.disabled !== volDisabled) el.muteBtn.disabled = volDisabled;
    if (!hasSink) {
      setText(el.volVal, '—');
      el.volVal._v = null;
    } else if (performance.now() > volHoldUntil) {
      const pos = volPosFor(mon.volume);
      if (el.volSlider.value !== String(pos)) el.volSlider.value = String(pos);
      setVolumeUI(pos);
    }
    const muted = !!mon.muted;
    if (el.muteBtn.getAttribute('aria-pressed') !== String(muted)) el.muteBtn.setAttribute('aria-pressed', String(muted));
    el.muteBtn.setAttribute('aria-label', muted ? 'Stummschaltung aufheben' : 'Kopfhörer stumm schalten');
    setIcon(el.muteBtn, volumeIcon(muted, Number(el.volSlider.value)));

    let text = mon.detail || (mode === 'off' ? 'Abhören aus' : 'Wird gestartet …');
    let tone = MON_TONE[mon.state] || 'muted';
    if (pendingMode && pendingMode !== mon.mode) { text = 'Wird umgeschaltet …'; tone = 'warn'; }
    else if (mon.state === 'running' && muted) { text += ' · stumm'; tone = 'muted'; }
    setText(el.monitorStatusText, text);
    setData(el.monitorStatus, 'tone', tone);
    el.monitorStatus.title = [mon.input ? `Eingang: ${mon.input}` : null, mon.output ? `Ausgang: ${mon.output}` : 'Kopfhörerbuchse nicht gefunden']
      .filter(Boolean).join(' · ');
  }

  function renderWsStatus() {
    setData(el.sysWs, 'tone', wsUp ? 'ok' : 'error');
    setText(el.sysWsText, wsUp ? 'verbunden' : 'getrennt');
  }

  // ===================================================================
  // 7. Aktionen & Bindings
  // ===================================================================
  async function run(key, fn) {
    if (busy.has(key)) return;
    busy.add(key);
    render();
    try {
      await fn();
    } catch (err) {
      Toasts.show('error', err.message || 'Unbekannter Fehler');
    } finally {
      busy.delete(key);
      render();
    }
  }

  bindAction(el.streamBtn, {
    duration: 900,
    onTap: () => {
      if (!S) return;
      const state = combinedState();
      if (state === 'connecting') {
        run('stream', () => api('/api/stream/stop', {}));
      } else if (state === 'disconnected') {
        run('stream', () => api('/api/stream/start', { server: S.servers?.selected || null }));
      }
    },
    onHold: () => run('stream', () => api('/api/stream/stop', {})),
  });

  // --- Abhören --------------------------------------------------------
  el.monitorModes.addEventListener('click', (ev) => {
    const b = ev.target.closest('button[data-mode]');
    if (!b || b.disabled || !S?.monitor) return;
    const mode = b.dataset.mode;
    if (mode === (pendingMode ?? S.monitor.mode)) return;
    pendingMode = mode;
    render();
    run('monitor', async () => {
      try {
        await api('/api/monitor/mode', { mode });
        S.monitor.mode = mode;
      } finally {
        pendingMode = null;
      }
    });
  });

  let volTimer = null;
  let volQueued = null;
  let volInflight = false;
  async function flushVolume() {
    volTimer = null;
    if (volQueued == null || volInflight) return;
    const v = volQueued;
    volQueued = null;
    volInflight = true;
    try {
      await api('/api/monitor/volume', { volume: v });
      if (S?.monitor) S.monitor.volume = v;
    } catch (err) {
      Toasts.show('error', err.message);
    } finally {
      volInflight = false;
      if (volQueued != null) flushVolume();
    }
  }
  el.volSlider.addEventListener('input', () => {
    volHoldUntil = performance.now() + 1500;
    const pos = setVolumeUI(el.volSlider.value);
    const muted = !!S?.monitor?.muted;
    setIcon(el.muteBtn, volumeIcon(muted && pos === 0, pos));
    // wie am Handy: lauter stellen hebt die Stummschaltung auf
    if (muted && pos > 0 && !busy.has('mute')) {
      run('mute', async () => {
        await api('/api/monitor/mute', { muted: false });
        if (S?.monitor) S.monitor.muted = false;
      });
    }
    const pct = posToPct(pos);
    volSent = { pos, pct };
    if (pct === volQueued || (volQueued == null && pct === S?.monitor?.volume && !volInflight)) return;
    volQueued = pct;
    if (!volTimer && !volInflight) volTimer = setTimeout(flushVolume, 80); // ~12 Updates/s beim Ziehen
  });
  el.volSlider.addEventListener('change', () => { volHoldUntil = performance.now() + 1200; });

  // Eingangspegel-Regler (wie die Kopfhörer-Lautstärke: gebündelt ~12 Updates/s)
  let gainTimer = null;
  let gainQueued = null;
  let gainInflight = false;
  async function flushGain() {
    gainTimer = null;
    if (gainQueued == null || gainInflight) return;
    const v = gainQueued;
    gainQueued = null;
    gainInflight = true;
    try {
      await api('/api/input/volume', { volume: v });
      if (S?.monitor) S.monitor.input_volume = v;
    } catch (err) {
      Toasts.show('error', err.message);
      gainHoldUntil = 0;
    } finally {
      gainInflight = false;
      if (gainQueued != null) flushGain();
    }
  }
  el.gainSlider.addEventListener('input', () => {
    gainHoldUntil = performance.now() + 1500;
    const v = Number(el.gainSlider.value);
    showGain(v, null);
    gainQueued = v;
    if (!gainTimer && !gainInflight) gainTimer = setTimeout(flushGain, 80);
  });
  el.gainSlider.addEventListener('change', () => { gainHoldUntil = performance.now() + 1200; });

  el.muteBtn.addEventListener('click', () => {
    if (!S?.monitor) return;
    const next = !S.monitor.muted;
    run('mute', async () => {
      await api('/api/monitor/mute', { muted: next });
      S.monitor.muted = next;
    });
  });

  const restartAction = () => run('restart', () => api('/api/engine/restart', {}));
  bindAction(el.restartBtn, { duration: 1300, onHold: restartAction });
  bindAction(el.restartInline, { duration: 1300, onHold: restartAction });

  // --- Server-Auswahl -------------------------------------------------
  const sheet = $('serverSheet');
  const backdrop = $('sheetBackdrop');

  let sheetSlot = 1;

  function serverItem({ name, meta, selected, tags = [], disabled = false, ico = 'i-server', onPick }) {
    return h('li', {},
      h('button', {
        class: 'server-item', type: 'button', role: 'option', 'aria-selected': String(selected),
        disabled, onclick: onPick,
      },
      h('span', { class: 'srv-ico' }, icon(ico)),
      h('span', { class: 'srv-main' },
        h('span', { class: 'srv-name' }, name),
        meta ? h('span', { class: 'srv-meta' }, meta) : null),
      h('span', { class: 'srv-tags' }, ...tags, icon('i-check', 'ico check'))));
  }

  function renderServerList() {
    const servers = S?.servers || { items: [] };
    const sec = secondSlot();
    const selected = sheetSlot === 1 ? servers.selected : (sec ? sec.selected : null);
    const other = sheetSlot === 1 ? (sec ? sec.selected : null) : servers.selected;
    const items = [];
    if (sheetSlot === 2) {
      items.push(serverItem({
        name: 'Kein zweiter Server', meta: 'Nur auf Server 1 senden', selected: !selected,
        ico: 'i-x', onPick: () => selectServer(null),
      }));
    }
    for (const s of servers.items) {
      const meta = [
        s.address ? `${s.address}${s.port ? `:${s.port}` : ''}${s.mount || ''}` : 'Adresse fehlt',
        s.user ? `Benutzer ${s.user}` : null,
      ].filter(Boolean).join(' · ');
      const tags = [h('span', { class: 'tag' }, s.type)];
      if (s.tls) tags.push(h('span', { class: 'tag tag-tls' }, 'TLS'));
      if (s.name === other) tags.unshift(h('span', { class: 'tag tag-other' }, sheetSlot === 1 ? 'Server 2' : 'Server 1'));
      items.push(serverItem({
        name: s.name, meta, selected: s.name === selected, tags,
        disabled: sheetSlot === 2 && s.name === other,
        onPick: () => selectServer(s.name),
      }));
    }
    $('serverList').replaceChildren(...items);
    setText($('sheetTitle'), sec ? `Server ${sheetSlot} wählen` : 'Server-Profil wählen');
    const note = $('sheetNote');
    note.hidden = !servers.error;
    note.textContent = servers.error || '';
    setText($('sheetFoot'), servers.path ? `Quelle: ${servers.path}` : '');
  }

  function pickerFor(slot) { return slot === 2 ? el.serverPicker2 : el.serverPicker; }

  function openSheet(slot) {
    if (!S) return;
    if (pickerFor(slot).dataset.locked === '1') {
      Toasts.show('info', 'Server-Wechsel ist nur bei getrenntem Stream möglich', { duration: 2600 });
      return;
    }
    sheetSlot = slot;
    renderServerList();
    backdrop.hidden = false;
    sheet.hidden = false;
    pickerFor(slot).setAttribute('aria-expanded', 'true');
    const sel = sheet.querySelector('[aria-selected="true"]') || sheet.querySelector('.server-item');
    sel?.focus({ preventScroll: true });
  }
  function closeSheet() {
    sheet.hidden = true;
    urlSheet.hidden = true;
    backdrop.hidden = true;
    el.serverPicker.setAttribute('aria-expanded', 'false');
    el.serverPicker2.setAttribute('aria-expanded', 'false');
  }
  function selectServer(name) {
    const slot = sheetSlot;
    const sec = secondSlot();
    const current = slot === 1 ? S?.servers?.selected : (sec ? sec.selected : null);
    if (name === current) { closeSheet(); return; }
    run('server', async () => {
      await api('/api/servers/select', { name, slot });
      // sofortiges Feedback, WebSocket bestätigt
      if (slot === 1) {
        S.servers.selected = name;
        if (sec && sec.selected === name) sec.selected = null;
      } else if (sec) {
        sec.selected = name;
      }
      render();
      closeSheet();
      Toasts.show('success', sec ? `Server ${slot}: ${name || 'kein zweiter Server'}` : `Server-Profil: ${name}`, { duration: 2400 });
    });
  }

  // --- Live-Stream-Adresse ----------------------------------------------
  const urlSheet = $('urlSheet');
  const urlInput = $('urlInput');
  function openUrlSheet() {
    if (!S) return;
    const mon = S.monitor || {};
    urlInput.value = mon.stream_url_source === 'manuell' ? (mon.stream_url || '') : '';
    setText($('urlCurrent'), mon.stream_url
      ? `Aktuell (${mon.stream_url_source}): ${mon.stream_url}`
      : 'Noch keine Adresse – bitte eintragen');
    backdrop.hidden = false;
    urlSheet.hidden = false;
    urlInput.focus({ preventScroll: true });
  }
  function saveUrl(url) {
    run('url', async () => {
      const res = await api('/api/monitor/url', { url });
      if (S?.monitor) { S.monitor.stream_url = res.url; S.monitor.stream_url_source = res.source; }
      urlInput.blur();
      closeSheet();
      render();
      Toasts.show('success', url ? `Live-Adresse gespeichert: ${res.url}` : 'Live-Adresse: automatisch aus dem Server-Profil', { duration: 3200 });
    });
  }
  el.urlBtn.addEventListener('click', openUrlSheet);
  $('urlClose').addEventListener('click', closeSheet);
  $('urlAuto').addEventListener('click', () => saveUrl(null));
  $('urlForm').addEventListener('submit', (ev) => {
    ev.preventDefault();
    const value = urlInput.value.trim();
    if (!value) {
      urlInput.classList.remove('shake');
      void urlInput.offsetWidth;
      urlInput.classList.add('shake');
      return;
    }
    saveUrl(value);
  });

  el.serverPicker.addEventListener('click', () => openSheet(1));
  el.serverPicker2.addEventListener('click', () => openSheet(2));
  backdrop.addEventListener('click', closeSheet);
  $('sheetClose').addEventListener('click', closeSheet);
  $('reloadServers').addEventListener('click', () => run('reload', async () => {
    const res = await api('/api/servers/reload', {});
    if (S && res?.servers) S.servers = res.servers;
    renderServerList();
    render();
    Toasts.show('info', `${res?.servers?.items?.length ?? 0} Server-Profile geladen`, { duration: 2400 });
  }));
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape' && (!sheet.hidden || !urlSheet.hidden)) closeSheet();
  });

  // --- Uhr, Timer, Watchdog -------------------------------------------
  const clock = $('clock');
  let lastClock = '';
  setInterval(() => {
    tickTimers();
    const now = new Date();
    const t = `${pad2(now.getHours())}:${pad2(now.getMinutes())}:${pad2(now.getSeconds())}`;
    if (t !== lastClock) {
      lastClock = t;
      clock.innerHTML = `${t.slice(0, 5)}<span>${t.slice(5)}</span>`;
      clock.dateTime = now.toISOString();
    }
  }, 200);

  setInterval(() => Live.watchdog(), 2000);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && !Live.ws) Live.connect();
  });
  window.addEventListener('online', () => { if (!Live.ws) Live.connect(); });

  // Erstzustand per REST (falls WS-Handshake etwas dauert), dann Live-Daten
  api('/api/state').then((data) => { if (!S) { S = data; render(); } }).catch(() => { /* WS übernimmt */ });
  Live.connect();
})();
