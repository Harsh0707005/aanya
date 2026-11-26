/* aanya desktop — "office" mode.
 *
 * A 2D top-down office rendered on a <canvas>. Every background worker aanya
 * dispatches appears as an employee who walks in, sits at a desk and works
 * for the task's lifetime; aanya herself is always in the scene (at her
 * desk, napping when nothing is running, or wandering over to check on a
 * worker). Everything is driven by the SAME /ws events the Live/Tasks
 * panels already consume — this file is a second renderer of that stream,
 * not a new data source.
 *
 * Wiring (see app.js): app.js forwards every WebSocket event to
 * AanyaOffice.handleWsEvent(), forwards stream events whose requestId this
 * module owns to AanyaOffice.handleStreamEvent(), and calls setVisible()
 * when the mode toggles. Network access goes through the same preload
 * bridge (window.aanya.*) the chat uses — no new IPC.
 *
 * Deliberately dependency-free (the renderer's CSP is script-src 'self'):
 * the sprites are drawn procedurally with flat colours, no images, no
 * game library.
 */
(function () {
  'use strict';

  const DESK_COUNT = 5;            // matches the worker pool's max-parallel cap
  const WALK_SPEED = 95;           // px / s
  const BADGE_SECONDS = 2.6;       // how long done/failed/cancelled shows at the desk
  const NAP_AFTER_SECONDS = 25;    // idle with zero tasks → nap
  const ROAM_EVERY = [9, 16];      // seconds between aanya's desk visits
  const VISIT_SECONDS = 6.0;        // long enough for a three-line exchange
  const BUBBLE_SECONDS = 4.5;
  const IDLE_BUBBLE_EVERY = [18, 34];
  const MANAGER_BUSY_GRACE = 4;    // seconds a task-less activity line keeps her "working"
  const MAX_PANEL_LOG = 60;
  const CREW_SIZE = 5;             // the resident team: one per desk
  const RUSH_SPEED = 250;          // px / s — work arrived, run to the chair
  const LOUNGE_STAY = [14, 34];    // seconds at one spot before wandering to another
  const BREAK_WORDS = { couch: 'on the couch', pong: 'playing table tennis', coffee: 'getting a coffee', window: 'looking out the window' };
  const RUSH_LINES = ['on it!', 'coming!', 'got it', 'my turn', 'back to work'];
  const BREAK_LINES = {
    couch: ['five more minutes…', 'comfy', 'what a day'],
    pong: ['nice shot', 'again!', 'so close'],
    coffee: ['needed this', 'one more cup'],
    window: ['nice out there', 'hm…'],
  };

  const HUES = [206, 340, 96, 250, 28, 152, 286, 190]; // ordered so neighbours differ clearly
  let hueCursor = Math.floor(Math.random() * HUES.length);
  const nextHue = () => HUES[(hueCursor += 1) % HUES.length];

  const $ = (sel, el = document) => el.querySelector(sel);
  const esc = (s) => (window.AanyaMarkdown ? AanyaMarkdown.escapeHtml(String(s == null ? '' : s)) : String(s));
  // Developer mode shows raw status values, task ids, tool names and log
  // lines; the default view speaks the plain vocabulary from plain-words.js
  // (Working / Done / Didn't finish / Stopped, and "helpers", not workers).
  const devMode = () => !window.AanyaPlain || AanyaPlain.isDevMode();
  const plainStatus = (status) => (window.AanyaPlain ? AanyaPlain.statusWord(status) : String(status || ''));
  const plainStatusClass = (status) => (window.AanyaPlain ? AanyaPlain.statusClass(status) : String(status || ''));
  const plainStep = (line) => (window.AanyaPlain ? AanyaPlain.stepPhrase(line) : '');
  const plainError = (raw, fallback) => (window.AanyaPlain ? AanyaPlain.friendlyError(raw, fallback) : String(raw || fallback || ''));
  const now = () => performance.now() / 1000;
  // Shared with app.js (markdown.js → window.AanyaText). Strip at every
  // entry point so already-stored rows with escapes never render literally.
  const stripAnsi = (s) => (window.AanyaText && AanyaText.stripAnsi)
    ? AanyaText.stripAnsi(s)
    : String(s == null ? '' : s).replace(/\x1b\[[0-9;]*m/g, '');

  // ── State ────────────────────────────────────────────────────
  const scene = {
    canvas: null,
    ctx: null,
    w: 0,
    h: 0,
    dpr: 1,
    raf: 0,
    lastT: 0,
    visible: false,
    hover: null,          // character under the cursor
    theme: {},
    desks: [],            // [{x, y, chair:{x,y}, seat:{x,y}, visit:{x,y}, occupant:null}]
    home: null,           // aanya's desk
    door: { x: 0, y: 0 },
    waitSpots: [],
    lounge: [],           // break spots: [{x, y, kind, face, taken}]
    couch: null, pong: null,
    needsLayout: false,   // true while the host has no size yet (view hidden) — a real layout is still owed
  };

  const world = {
    employees: new Map(), // taskId -> character
    crew: [],             // the resident team while they are NOT on a task (lounging)
    aanya: null,
    tasks: new Map(),     // taskId -> {id,title,status,conversation_id,current_step,log:[],qa:[]}
    serverBusy: false,
    localBusy: false,
    lastManagerActivityAt: 0,
    idleSince: now(),
    nextRoamAt: 0,
  };

  const panel = {
    el: null,
    mode: null,           // 'aanya' | 'task'
    taskId: null,
    aanyaMsgs: [],        // [{role, text, steps:[], el}]
    streams: new Map(),   // requestId -> {kind:'aanya'|'task', taskId, msg}
    anchor: null,         // character the popover is attached to
    anchorPos: null,
  };
  const talk = { queue: [] }; // pending speech lines: [{at, who, text}]

  let bridge = { currentConversationId: () => null, createConversation: async () => null, toast: () => {} };

  // ── Characters ───────────────────────────────────────────────
  function makeCharacter(opts) {
    return Object.assign({
      id: '',
      label: '',
      x: 0, y: 0,
      tx: null, ty: null,
      face: 1,
      state: 'idle',       // idle | walk | work | nap | wait | visit | done | failed | cancelled | leaving
      goal: null,          // what to do on arrival
      t: Math.random() * 10,
      hue: nextHue(),
      desk: null,
      waitSpot: null,      // index into scene.waitSpots while queued / waiting for a desk
      visitDesk: null,     // (aanya) index of the desk she is walking to on a check-in
      badge: null,         // 'done' | 'failed' | 'cancelled'
      badgeUntil: 0,
      despawnAt: 0,
      isAanya: false,
      isCrew: false,       // lounging, no task
      pose: null,          // couch | pong | coffee | window while lounging
      spot: null,          // index into scene.lounge
      speed: 0,            // overrides WALK_SPEED while set (the rush to a desk)
      status: '',
    }, opts);
  }

  function walkTo(c, pt, goal) {
    c.tx = pt.x; c.ty = pt.y; c.goal = goal;
    if (Math.abs(c.tx - c.x) > 1 || Math.abs(c.ty - c.y) > 1) c.state = 'walk';
    else arrive(c);
  }

  function arrive(c) {
    c.tx = c.ty = null;
    const g = c.goal; c.goal = null;
    c.speed = 0;
    if (g === 'work') c.state = 'work';
    else if (g === 'wait') c.state = 'wait';
    else if (g === 'visit') { c.state = 'visit'; c.visitUntil = now() + VISIT_SECONDS; beginVisit(c); }
    else if (g === 'home') { c.state = 'idle'; }
    else if (g === 'despawn') { c.despawnAt = now(); }
    else if (g === 'lounge') {
      const sp = c.spot != null ? scene.lounge[c.spot] : null;
      c.state = 'idle'; c.pose = sp ? sp.kind : null;
      if (sp && sp.face) c.face = sp.face;
      c.moveAt = now() + rand(LOUNGE_STAY[0], LOUNGE_STAY[1]);
    }
    else c.state = 'idle';
  }

  // ── Desks / layout ───────────────────────────────────────────
  function layout() {
    const { w, h } = scene;
    if (!w || !h) return;
    const left = Math.max(120, w * 0.20);
    const oldHome = scene.home;
    scene.home = deskAt(left, h * 0.5);
    if (oldHome) scene.home.chair = oldHome.chair;
    const gridLeft = left + Math.max(120, w * 0.16);
    const gridRight = w - 90;
    const cols = 3;
    const gapX = (gridRight - gridLeft) / (cols - 1 || 1);
    const rows = [h * 0.30, h * 0.66];
    const desks = [];
    let i = 0;
    for (let r = 0; r < 2 && i < DESK_COUNT; r += 1) {
      const n = r === 0 ? 3 : 2;
      const offset = r === 0 ? 0 : gapX / 2;
      for (let c = 0; c < n && i < DESK_COUNT; c += 1, i += 1) {
        const old = scene.desks[i];
        const d = deskAt(gridLeft + offset + c * gapX, rows[r]);
        d.occupant = old ? old.occupant : null;
        if (old) d.chair = old.chair;
        desks.push(d);
      }
    }
    scene.desks = desks;
    scene.door = { x: w - 26, y: h - 64 };
    scene.waitSpots = [0, 1, 2, 3, 4].map((k) => ({ x: w - 74 - k * 36, y: h - 76 }));
    // The break area. Spots keep their index across a relayout, so whoever
    // holds one stays on it.
    const wallH = Math.max(64, h * 0.13);
    const couchX = Math.max(96, left * 0.6), couchY = wallH + 58;
    const pongX = Math.min(w - 300, Math.max(left + 150, w * 0.47)), pongY = h - 60;
    const coffeeX = Math.max(110, w * 0.12);
    scene.couch = { x: couchX, y: couchY };
    scene.pong = { x: pongX, y: pongY };
    const spots = [
      { x: couchX - 34, y: couchY + 4, kind: 'couch' },
      { x: couchX, y: couchY + 4, kind: 'couch' },
      { x: couchX + 34, y: couchY + 4, kind: 'couch' },
      { x: pongX - 50, y: pongY - 4, kind: 'pong', face: 1 },
      { x: pongX + 50, y: pongY - 4, kind: 'pong', face: -1 },
      { x: coffeeX + 46, y: h - 70, kind: 'coffee', face: -1 },
      { x: w * 0.52, y: wallH + 26, kind: 'window' },
    ];
    spots.forEach((sp, k) => { sp.taken = scene.lounge[k] ? scene.lounge[k].taken : null; });
    scene.lounge = spots;
    ensureCrew();
    reanchorCharacters();
  }

  // After the anchors (desks / home / door / wait spots) are recomputed, every
  // in-flight character must be pointed at the CURRENT anchor for what it is
  // doing — not only the seated ones. A walker's target is a copy of the old
  // anchor, so without this it arrives at a stale coordinate and starts
  // "working" in empty floor.
  function reanchorCharacters() {
    const clampSpot = (k) => scene.waitSpots[Math.max(0, Math.min(scene.waitSpots.length - 1, k))];
    for (const c of world.employees.values()) {
      if (c.desk != null) {
        const d = scene.desks[c.desk];
        if (!d) continue;
        if (c.state === 'work' || c.badge) { c.x = d.seat.x; c.y = d.seat.y; }
        else if (c.tx != null && c.goal === 'work') { c.tx = d.seat.x; c.ty = d.seat.y; }
      } else if (c.tx != null && c.goal === 'despawn') {
        c.tx = scene.door.x; c.ty = scene.door.y;
      } else if (c.waitSpot != null) {
        const spot = clampSpot(c.waitSpot);
        if (!spot) continue;
        if (c.tx != null && c.goal === 'wait') { c.tx = spot.x; c.ty = spot.y; }
        else if (c.state === 'wait') { c.x = spot.x; c.y = spot.y; }
      }
    }
    for (const c of world.crew) {
      const sp = c.spot != null ? scene.lounge[c.spot] : null;
      if (!sp) continue;
      if (c.tx != null) { c.tx = sp.x; c.ty = sp.y; } else { c.x = sp.x; c.y = sp.y; }
    }
    const a = world.aanya;
    if (!a) return;
    if (a.state === 'idle' || a.state === 'nap' || a.state === 'work') {
      a.x = scene.home.seat.x; a.y = scene.home.seat.y;
    } else if (a.state === 'walk' && a.goal === 'home') {
      a.tx = scene.home.seat.x; a.ty = scene.home.seat.y;
    } else if (a.state === 'walk' && a.goal === 'visit') {
      const d = a.visitDesk != null ? scene.desks[a.visitDesk] : null;
      if (d) { a.tx = d.visit.x; a.ty = d.visit.y; }
      else { a.goal = 'home'; a.tx = scene.home.seat.x; a.ty = scene.home.seat.y; }
    } else if (a.state === 'visit') {
      const w = a.visiting ? world.employees.get(a.visiting) : null;
      const d = w && w.desk != null ? scene.desks[w.desk] : null;
      if (d) { a.x = d.visit.x; a.y = d.visit.y; }
    }
  }

  function deskAt(x, y) {
    return {
      x, y,
      w: 78, h: 40,
      seat: { x, y: y + 46 },
      visit: { x: x + 62, y: y + 46 },
      // Swivel chair: angle 0 = turned towards the room (empty, cushion
      // showing), PI = turned to face the desk (someone sitting in it).
      chair: { angle: 0, target: 0 },
    };
  }
  const CHAIR_SPIN = Math.PI / 0.45;   // rad / s — a half turn takes ~0.45 s

  function freeDesk() {
    const idx = scene.desks.findIndex((d) => !d.occupant);
    return idx;
  }

  // ── The resident crew ────────────────────────────────────────
  // Five people who work here. With no task they hang around the break area;
  // when a task starts one of them runs to a desk and becomes that task's
  // worker; when it ends they wander back.
  function freeSpot(avoidKind, lastSpot) {
    let free = scene.lounge.map((sp, k) => k).filter((k) => !scene.lounge[k].taken);
    if (free.length > 1 && lastSpot != null) free = free.filter((k) => k !== lastSpot);   // go somewhere else
    if (!free.length) return -1;
    const other = free.filter((k) => scene.lounge[k].kind !== avoidKind);
    // Table tennis is better with two: prefer the empty side when someone is already there.
    const pong = scene.lounge.filter((sp) => sp.kind === 'pong');
    if (pong.filter((sp) => sp.taken).length === 1 && Math.random() < 0.6) {
      const k = scene.lounge.findIndex((sp, i) => sp.kind === 'pong' && !sp.taken && i !== lastSpot);
      if (k >= 0) return k;
    }
    return pick(other.length ? other : free);
  }

  function leaveSpot(c) {
    if (c.spot != null && scene.lounge[c.spot] && scene.lounge[c.spot].taken === c.crewId) scene.lounge[c.spot].taken = null;
    c.spot = null; c.pose = null;
  }

  function sendToLounge(c, instant) {
    const prevKind = c.pose, prevSpot = c.spot;
    leaveSpot(c);
    const k = freeSpot(prevKind, prevSpot);
    if (k < 0) { c.state = 'idle'; c.moveAt = now() + 5; return; }
    const sp = scene.lounge[k];
    sp.taken = c.crewId; c.spot = k;
    if (instant) { c.x = sp.x; c.y = sp.y; c.goal = 'lounge'; arrive(c); c.moveAt = now() + rand(4, LOUNGE_STAY[1]); }
    else walkTo(c, sp, 'lounge');
  }

  function ensureCrew() {
    if (world.crewMade || !scene.lounge.length) return;
    world.crewMade = true;
    for (let i = 0; i < CREW_SIZE; i += 1) {
      const c = makeCharacter({ id: 'crew-' + i, crewId: 'crew-' + i, label: '', isCrew: true });
      world.crew.push(c);
      sendToLounge(c, true);
    }
  }

  // An idle crew member takes the job: nearest to the desks first.
  function takeCrew() {
    const idle = world.crew.filter((c) => c.isCrew);
    if (!idle.length) return null;
    const c = pick(idle);
    world.crew.splice(world.crew.indexOf(c), 1);
    leaveSpot(c);
    c.isCrew = false; c.tx = c.ty = null; c.goal = null; c.state = 'idle'; c.bubble = null;
    return c;
  }

  // A worker whose task is over goes back on a break (or out of the door when
  // they were an extra hand beyond the resident five).
  function retire(c) {
    releaseDesk(c);
    world.employees.delete(c.id);
    if (!c.crewId || world.crew.length >= CREW_SIZE) return false;
    c.id = c.crewId; c.label = ''; c.isCrew = true;
    c.badge = null; c.status = ''; c.waitSpot = null; c.despawnAt = 0; c.speed = 0;
    c.nextBubbleAt = 0; c.nextIdleBubbleAt = 0; c.look = 0;
    world.crew.push(c);
    sendToLounge(c, false);
    return true;
  }

  function stepCrew(t) {
    for (const c of world.crew) {
      if (c.tx != null || c.state !== 'idle') continue;
      if (c.spot == null || t >= (c.moveAt || 0)) { sendToLounge(c, false); continue; }
      if (!c.bubble && t >= (c.nextIdleBubbleAt || 0)) {
        if (c.nextIdleBubbleAt && BREAK_LINES[c.pose] && Math.random() < 0.5) showBubble(c, pick(BREAK_LINES[c.pose]), 'thought', 2.6);
        c.nextIdleBubbleAt = t + rand(20, 50);
      }
    }
  }

  // ── Task → character lifecycle ───────────────────────────────
  const TERMINAL = new Set(['done', 'failed', 'cancelled', 'canceled', 'error', 'interrupted']);
  const isTerminal = (s) => TERMINAL.has(String(s || '').toLowerCase());
  const normId = (id) => (id == null ? '' : String(id).trim());

  function upsertTask(ev) {
    const id = normId(ev.task_id || ev.id);
    if (!id) return null;
    const prev = world.tasks.get(id) || { id, log: [], qa: [] };
    const t = {
      ...prev,
      title: ev.title || prev.title || id,
      status: ev.status || prev.status || 'running',
      conversation_id: ev.conversation_id || prev.conversation_id || null,
      current_step: ev.current_step || prev.current_step || null,
      result: ev.result !== undefined ? ev.result : prev.result,
      error: ev.error !== undefined ? ev.error : prev.error,
      elapsed_seconds: ev.elapsed_seconds !== undefined ? ev.elapsed_seconds : prev.elapsed_seconds,
    };
    if (Array.isArray(ev.recent_activity) && ev.recent_activity.length && !prev.log.length) {
      t.log = ev.recent_activity
        .map((a) => stripAnsi(typeof a === 'string' ? a : a.message || ''))
        .filter(Boolean);
    }
    world.tasks.set(id, t);
    return t;
  }

  function spawnEmployee(t, opts = {}) {
    let c = world.employees.get(t.id);
    const status = String(t.status || '').toLowerCase();
    if (!c) {
      // Someone from the break area takes it; an extra hand comes in through
      // the door only when all five are already busy.
      c = isTerminal(status) ? null : takeCrew();
      if (c) { c.id = t.id; c.rushed = false; }
      else {
        c = makeCharacter({ id: t.id, label: t.title || t.id, status });
        c.x = scene.door.x; c.y = scene.door.y;
      }
      world.employees.set(t.id, c);
    }
    c.label = t.title || t.id;
    c.status = status;
    if (isTerminal(status)) {
      finishEmployee(c, status);
      return c;
    }
    if (status === 'queued' && c.desk == null) {
      const k = Math.min(scene.waitSpots.length - 1, [...world.employees.values()].filter((e) => e.state === 'wait').length);
      const spot = scene.waitSpots[k];
      c.waitSpot = k;
      if (opts.instant) { c.x = spot.x; c.y = spot.y; c.state = 'wait'; }
      else walkTo(c, spot, 'wait');
      return c;
    }
    if (c.desk == null) {
      const idx = freeDesk();
      if (idx < 0) {
        const spot = scene.waitSpots[4];
        c.waitSpot = 4;
        if (opts.instant) { c.x = spot.x; c.y = spot.y; c.state = 'wait'; } else walkTo(c, spot, 'wait');
        return c;
      }
      c.desk = idx;
      c.waitSpot = null;
      scene.desks[idx].occupant = c.id;
      const seat = scene.desks[idx].seat;
      if (opts.instant) { c.x = seat.x; c.y = seat.y; c.state = 'work'; scene.desks[idx].chair.angle = Math.PI; }
      else rushTo(c, seat);
    } else if (c.state === 'wait') {
      c.waitSpot = null;
      rushTo(c, scene.desks[c.desk].seat);
    }
    world.idleSince = now();
    return c;
  }

  // Work arrived: run, don't walk.
  function rushTo(c, seat) {
    walkTo(c, seat, 'work');
    if (c.state !== 'walk') return;
    c.speed = RUSH_SPEED;
    if (!c.rushed) { c.rushed = true; showBubble(c, pick(RUSH_LINES), 'speech', 1.4); }
  }

  function finishEmployee(c, status) {
    const kind = status === 'done' ? 'done' : (status === 'cancelled' || status === 'canceled') ? 'cancelled' : 'failed';
    if (c.badge) return;
    c.badge = kind;
    c.state = kind;
    c.tx = c.ty = null;
    c.badgeUntil = now() + BADGE_SECONDS;
  }

  function releaseDesk(c) {
    if (c.desk != null && scene.desks[c.desk] && scene.desks[c.desk].occupant === c.id) {
      scene.desks[c.desk].occupant = null;
    }
    c.desk = null;
    // a waiting worker can take the freed desk
    for (const other of world.employees.values()) {
      if (other.state === 'wait' && other.desk == null && !isTerminal(other.status) && other.status !== 'queued') {
        spawnEmployee(world.tasks.get(other.id) || { id: other.id, title: other.label, status: other.status });
        break;
      }
    }
  }

  function reconcileSnapshot(tasks) {
    const seen = new Set();
    for (const t of tasks || []) {
      if (t && t.mine === false) continue;
      const rec = upsertTask(t);
      if (!rec) continue;
      seen.add(rec.id);
      if (isTerminal(rec.status)) {
        // finished before we connected — show only if it ended very recently
        const c = world.employees.get(rec.id);
        if (c) finishEmployee(c, rec.status);
        continue;
      }
      spawnEmployee(rec, { instant: !world.employees.has(rec.id) });
    }
    for (const [id, c] of world.employees) {
      if (!seen.has(id) && !c.badge) retire(c);
    }
    refreshPanel();
  }

  // ── Event intake (called by app.js) ──────────────────────────
  function handleWsEvent(ev) {
    if (!ev || !ev.type) return;
    // The office is the signed-in person's own floor. An admin's socket also
    // carries other people's tasks (tagged mine:false by the server); they are
    // never drawn here. Events without the tag (an older server) are kept.
    if (ev.mine === false && (ev.type === 'task' || ev.type === 'task_log' || ev.type === 'activity')) return;
    switch (ev.type) {
      case 'snapshot':
        world.serverBusy = !!ev.aanya_busy;
        reconcileSnapshot(ev.tasks || []);
        break;
      case 'aanya':
        world.serverBusy = ev.state === 'busy';
        world.idleSince = now();
        break;
      case 'activity':
        if (!ev.task_id) {
          world.lastManagerActivityAt = now();
          if (world.aanya && now() >= (world.aanya.nextBubbleAt || 0)) {
            const txt = summarizeStep(stripAnsi(ev.text || ''));
            if (txt) { showBubble(world.aanya, txt, 'thought'); world.aanya.nextBubbleAt = now() + 8; }
          }
        } else appendLog(normId(ev.task_id), stripAnsi(ev.text || ''));
        break;
      case 'task_log':
        appendLog(normId(ev.task_id), stripAnsi(ev.message || ''));
        break;
      case 'task': {
        const t = upsertTask(ev);
        if (!t) break;
        spawnEmployee(t);
        if (panel.mode === 'task' && panel.taskId === t.id) refreshPanel();
        updateHeader();
        break;
      }
      default:
        break;
    }
  }

  function appendLog(taskId, line) {
    line = stripAnsi(line);
    if (!taskId || !line) return;
    const t = world.tasks.get(taskId) || upsertTask({ task_id: taskId, status: 'running' });
    t.log.push(line);
    if (t.log.length > MAX_PANEL_LOG) t.log.splice(0, t.log.length - MAX_PANEL_LOG);
    t.current_step = line;
    const c = world.employees.get(taskId);
    if (c && !c.badge && now() >= (c.nextBubbleAt || 0)) {
      const txt = summarizeStep(line);
      if (txt) { showBubble(c, txt, 'thought'); c.nextBubbleAt = now() + 9; }
    }
    if (panel.mode === 'task' && panel.taskId === taskId) appendPanelLogLine(line);
  }

  function setLocalBusy(v) {
    world.localBusy = !!v;
    if (v) world.idleSince = now();
  }

  const managerBusy = () => world.serverBusy || world.localBusy || (now() - world.lastManagerActivityAt) < MANAGER_BUSY_GRACE;
  const activeCount = () => [...world.employees.values()].filter((c) => !c.badge && c.state !== 'leaving').length;

  // ── Simulation ───────────────────────────────────────────────
  function step(dt) {
    const t = now();
    for (const c of [...world.employees.values(), ...world.crew, world.aanya]) {
      if (!c) continue;
      c.t += dt;
      if (c.tx != null) {
        const dx = c.tx - c.x, dy = c.ty - c.y;
        const dist = Math.hypot(dx, dy);
        if (dist < 2) { c.x = c.tx; c.y = c.ty; arrive(c); }
        else {
          const s = Math.min(dist, (c.speed || WALK_SPEED) * dt);
          c.x += dx / dist * s; c.y += dy / dist * s;
          if (Math.abs(dx) > 0.5) c.face = dx < 0 ? -1 : 1;
        }
      }
    }
    // employees: badge → leave → despawn
    for (const [id, c] of world.employees) {
      if (c.badge && c.state !== 'leaving' && t >= c.badgeUntil) {
        if (retire(c)) {                        // back on a break
          if (panel.mode === 'task' && panel.taskId === id) refreshPanel();
          continue;
        }
        world.employees.set(id, c);             // an extra hand: out through the door
        c.state = 'leaving';
        walkTo(c, scene.door, 'despawn');
        c.state = 'leaving';
      }
      if (c.despawnAt && t >= c.despawnAt + 0.1) {
        world.employees.delete(id);
        if (panel.mode === 'task' && panel.taskId === id) refreshPanel();
      }
    }
    stepCrew(t);
    stepAanya(t);
    // speech lines that are due
    while (talk.queue.length && talk.queue[0].at <= t) {
      const line = talk.queue.shift();
      if (line.who && (line.who.isAanya || world.employees.get(line.who.id))) showBubble(line.who, line.text, 'speech', 2.6);
    }
    // a working character occasionally shows what it is on
    for (const c of world.employees.values()) {
      if (c.state !== 'work' || c.bubble) continue;
      if (!c.nextIdleBubbleAt) c.nextIdleBubbleAt = t + rand(6, 14);
      if (t >= c.nextIdleBubbleAt) {
        c.nextIdleBubbleAt = t + rand(IDLE_BUBBLE_EVERY[0], IDLE_BUBBLE_EVERY[1]);
        const w = describeWork(world.tasks.get(c.id));
        showBubble(c, w.musing, 'thought');
      }
    }
    if (world.aanya && world.aanya.state === 'nap' && !world.aanya.bubble && Math.random() < 0.002) showBubble(world.aanya, 'zzz…', 'thought', 3);
    if (panel.mode) positionPanel();
    for (const d of scene.desks) {
      const occ = d.occupant ? world.employees.get(d.occupant) : null;
      const seated = occ && occ.tx == null && Math.abs(occ.x - d.seat.x) < 2 && Math.abs(occ.y - d.seat.y) < 2;
      if (!seated) d.chair.target = 0;                                            // empty, turned to the room
      else if (world.aanya && world.aanya.visiting === occ.id && world.aanya.state === 'visit') {
        d.chair.target = world.aanya.look < 0 ? Math.PI * 1.5 : Math.PI * 0.5;   // swivelled to face aanya
      } else d.chair.target = occ.state === 'work' ? Math.PI : 0;                 // facing the desk, or spun round when done
    }
    for (const d of [scene.home, ...scene.desks]) {
      if (!d) continue;
      const ch = d.chair;
      if (ch.angle !== ch.target) {
        let dir = Math.sign(ch.target - ch.angle);
        if (ch.target === 0 && ch.angle > Math.PI) dir = 1;            // 3π/2 → 2π ≡ 0
        if (ch.target === 0 && ch.angle >= Math.PI * 2 - 0.001) { ch.angle = 0; continue; }
        ch.angle += dir * CHAIR_SPIN * dt;
        if (ch.target === 0 && dir > 0) { if (ch.angle >= Math.PI * 2) ch.angle = 0; }
        else if ((dir > 0 && ch.angle > ch.target) || (dir < 0 && ch.angle < ch.target)) ch.angle = ch.target;
      }
    }
  }

  function stepAanya(t) {
    const a = world.aanya;
    if (!a) return;
    const busy = managerBusy();
    const active = activeCount();
    const atHome = Math.abs(a.x - scene.home.seat.x) < 2 && Math.abs(a.y - scene.home.seat.y) < 2;
    scene.home.chair.target = atHome && a.state !== 'walk' ? (a.state === 'work' ? Math.PI : 0) : 0;

    if (busy) {
      if (a.state === 'visit' || (a.state === 'walk' && a.goal === 'visit')) { endVisit(a); walkTo(a, scene.home.seat, 'home'); }
      else if (atHome && a.state !== 'walk') a.state = 'work';
      world.idleSince = t;
      return;
    }
    if (a.state === 'work' && atHome) a.state = 'idle';
    if (a.state === 'visit' && t >= a.visitUntil) { endVisit(a); walkTo(a, scene.home.seat, 'home'); }

    if (active > 0) {
      world.idleSince = t;
      if (a.state === 'nap') a.state = 'idle';
      if (a.state === 'idle' && atHome) {
        if (!world.nextRoamAt) world.nextRoamAt = t + rand(ROAM_EVERY[0], ROAM_EVERY[1]);
        if (t >= world.nextRoamAt) {
          world.nextRoamAt = t + rand(ROAM_EVERY[0], ROAM_EVERY[1]);
          const seated = scene.desks.filter((d) => d.occupant && world.employees.get(d.occupant) && world.employees.get(d.occupant).state === 'work');
          if (seated.length) {
            const d = seated[Math.floor(Math.random() * seated.length)];
            a.visitDesk = scene.desks.indexOf(d);
            walkTo(a, d.visit, 'visit');
          }
        }
      }
      return;
    }
    // nothing running
    world.nextRoamAt = 0;
    if (a.state === 'visit') { endVisit(a); walkTo(a, scene.home.seat, 'home'); }
    if (a.state === 'idle' && atHome && t - world.idleSince > NAP_AFTER_SECONDS) a.state = 'nap';
  }

  const rand = (lo, hi) => lo + Math.random() * (hi - lo);

  // ── Rendering ────────────────────────────────────────────────
  function readTheme() {
    const cs = getComputedStyle(document.documentElement);
    const v = (n, d) => (cs.getPropertyValue(n) || d).trim() || d;
    scene.theme = {
      bg: v('--bg', '#0e0d0b'),
      floor: v('--bg-elevated', '#13120f'),
      panel: v('--panel', '#171613'),
      panel2: v('--panel-2', '#1d1b17'),
      line: v('--line', '#2a2823'),
      lineSoft: v('--line-soft', '#1d1c18'),
      text: v('--text', '#ece7dc'),
      dim: v('--text-dim', '#b7b0a4'),
      faint: v('--text-faint', '#7f796f'),
      accent: v('--accent', '#ececee'),
      success: v('--success', '#97b184'),
      danger: v('--danger', '#c45c4a'),
      warn: v('--warn', '#e08a5e'),
      light: document.documentElement.getAttribute('data-theme') === 'light',
    };
  }

  function draw() {
    const { ctx, w, h, theme: T } = scene;
    if (!ctx) return;
    ctx.save();
    ctx.setTransform(scene.dpr, 0, 0, scene.dpr, 0, 0);
    drawBackground();
    // door
    drawDoor();
    // desks (draw back row first so characters overlap correctly)
    drawDesk(scene.home, true);
    for (const d of scene.desks) drawDesk(d, false);
    // chairs: the backrest swings from "between seat and desk" (empty) to
    // "behind the sitter's back" (occupied), so it is drawn before or after
    // the character depending on where the swivel currently is.
    const allDesks = [scene.home, ...scene.desks];
    for (const d of allDesks) if (Math.cos(d.chair.angle) >= 0) drawChairBack(d);
    // characters sorted by y for overlap
    drawLounge();
    const chars = [...world.employees.values(), ...world.crew, world.aanya].filter(Boolean).sort((a, b) => a.y - b.y);
    for (const c of chars) drawCharacter(c);
    drawPongBall();
    for (const d of allDesks) if (Math.cos(d.chair.angle) < 0) drawChairBack(d);
    for (const c of chars) if (!c.isCrew) drawNameplate(c);   // people on a break carry no name
    for (const c of chars) drawBubble(c);
    ctx.restore();
  }

  function drawBackground() {
    const { ctx, w, h, theme: T } = scene;
    const L = T.light;
    // floor: warm wood planks
    ctx.fillStyle = L ? '#e9dfcf' : '#211e1b';
    ctx.fillRect(0, 0, w, h);
    const plank = 26;
    ctx.strokeStyle = L ? 'rgba(120,90,55,.16)' : 'rgba(255,240,220,.05)';
    ctx.lineWidth = 1;
    for (let y = 0, row = 0; y < h; y += plank, row += 1) {
      ctx.beginPath(); ctx.moveTo(0, y + 0.5); ctx.lineTo(w, y + 0.5); ctx.stroke();
      const off = (row % 2) * 90;
      for (let x = off; x < w; x += 180) { ctx.beginPath(); ctx.moveTo(x + 0.5, y); ctx.lineTo(x + 0.5, y + plank); ctx.stroke(); }
    }
    // wall band with windows along the top
    const wallH = Math.max(64, h * 0.13);
    ctx.fillStyle = L ? '#efe9e0' : '#1a1814';
    ctx.fillRect(0, 0, w, wallH);
    ctx.fillStyle = L ? '#d9cfc0' : '#2b2822';
    ctx.fillRect(0, wallH - 6, w, 6);                                 // skirting
    const winW = Math.min(150, w * 0.18), winH = wallH - 22;
    const wins = [w * 0.22, w * 0.52, w * 0.82];
    for (const cx of wins) {
      rounded(ctx, cx - winW / 2, 10, winW, winH, 6);
      const g = ctx.createLinearGradient(0, 10, 0, 10 + winH);
      if (L) { g.addColorStop(0, '#ecd9b8'); g.addColorStop(1, '#f8efdc'); }
      else { g.addColorStop(0, '#2a2117'); g.addColorStop(1, '#171410'); }
      ctx.fillStyle = g; ctx.fill();
      ctx.strokeStyle = L ? '#cdbfa8' : '#3d382f'; ctx.lineWidth = 2; ctx.stroke();
      ctx.beginPath(); ctx.moveTo(cx, 10); ctx.lineTo(cx, 10 + winH); ctx.moveTo(cx - winW / 2, 10 + winH / 2); ctx.lineTo(cx + winW / 2, 10 + winH / 2); ctx.stroke();
      if (!L) { ctx.fillStyle = '#e8e2c8'; ctx.beginPath(); ctx.arc(cx + winW * 0.3, 10 + winH * 0.32, 5, 0, Math.PI * 2); ctx.fill(); }
      else { ctx.fillStyle = 'rgba(255,255,255,.7)'; ctx.beginPath(); ctx.ellipse(cx - winW * 0.25, 10 + winH * 0.3, 14, 5, 0, 0, Math.PI * 2); ctx.fill(); }
    }
    // wall clock
    const clkX = w * 0.37, clkY = wallH / 2 - 3;
    ctx.beginPath(); ctx.arc(clkX, clkY, 11, 0, Math.PI * 2);
    ctx.fillStyle = L ? '#fbf8f2' : '#26231d'; ctx.fill(); ctx.strokeStyle = L ? '#b9ad9a' : '#4c463b'; ctx.lineWidth = 1.5; ctx.stroke();
    const dt = new Date();
    const ha = ((dt.getHours() % 12) + dt.getMinutes() / 60) / 12 * Math.PI * 2 - Math.PI / 2;
    const ma = dt.getMinutes() / 60 * Math.PI * 2 - Math.PI / 2;
    ctx.strokeStyle = T.text; ctx.lineWidth = 1.5;
    ctx.beginPath(); ctx.moveTo(clkX, clkY); ctx.lineTo(clkX + Math.cos(ha) * 5, clkY + Math.sin(ha) * 5); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(clkX, clkY); ctx.lineTo(clkX + Math.cos(ma) * 8, clkY + Math.sin(ma) * 8); ctx.stroke();
    // a framed print
    rounded(ctx, w * 0.66 - 22, 12, 44, wallH - 26, 3);
    ctx.fillStyle = L ? '#f7f3ea' : '#221f1a'; ctx.fill(); ctx.strokeStyle = L ? '#b9ad9a' : '#4c463b'; ctx.lineWidth = 1.5; ctx.stroke();
    ctx.fillStyle = '#e6e7ea'; ctx.beginPath(); ctx.arc(w * 0.66 - 6, 10 + (wallH - 22) * 0.45, 7, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = L ? '#7d9268' : '#4d6339'; ctx.fillRect(w * 0.66 + 2, 12 + (wallH - 26) * 0.35, 12, (wallH - 26) * 0.5);
    // team rug under the desk grid
    if (scene.desks.length) {
      const xs = scene.desks.map((d) => d.x), ys = scene.desks.map((d) => d.y);
      const x0 = Math.min(...xs) - 70, x1 = Math.max(...xs) + 70, y0 = Math.min(...ys) - 46, y1 = Math.max(...ys) + 96;
      rounded(ctx, x0, y0, x1 - x0, y1 - y0, 18);
      ctx.fillStyle = L ? 'rgba(80,92,115,.08)' : 'rgba(143,177,255,.04)'; ctx.fill();
      ctx.strokeStyle = L ? 'rgba(80,92,115,.16)' : 'rgba(143,177,255,.08)'; ctx.lineWidth = 3; ctx.stroke();
    }
    // aanya's rug
    rounded(ctx, scene.home.x - 72, scene.home.y - 46, 144, 122, 16);
    ctx.fillStyle = L ? 'rgba(47,111,234,.10)' : 'rgba(143,177,255,.07)'; ctx.fill();
    ctx.strokeStyle = L ? 'rgba(47,111,234,.22)' : 'rgba(143,177,255,.13)'; ctx.lineWidth = 3; ctx.stroke();
    // plants in the corners
    drawPlant(26, wallH + 30, 1.2);
    drawPlant(w - 40, wallH + 26, 1);
    drawPlant(36, h - 48, 1.1);
    // coffee corner, bottom-left
    const cx = Math.max(110, w * 0.12), cy = h - 58;
    ctx.beginPath(); ctx.ellipse(cx, cy, 28, 14, 0, 0, Math.PI * 2);
    ctx.fillStyle = L ? '#cdbfa8' : '#3a3530'; ctx.fill(); ctx.strokeStyle = L ? '#b3a48c' : '#4a4540'; ctx.lineWidth = 1; ctx.stroke();
    for (const [mx, my, col] of [[cx - 9, cy - 4, '#e8e2d5'], [cx + 8, cy - 2, '#8fb1ff']]) {
      rounded(ctx, mx - 4, my - 4, 8, 8, 2); ctx.fillStyle = col; ctx.fill(); ctx.strokeStyle = 'rgba(0,0,0,.25)'; ctx.stroke();
      ctx.beginPath(); ctx.arc(mx + 5, my, 2.5, -Math.PI / 2, Math.PI / 2); ctx.stroke();
    }
    ctx.font = '10px -apple-system, system-ui, sans-serif'; ctx.fillStyle = T.faint; ctx.textAlign = 'center';
    ctx.fillText('coffee', cx, cy + 28);
  }

  // The break area: a couch under the windows and a table-tennis table.
  function drawLounge() {
    const { ctx, theme: T } = scene;
    const L = T.light;
    if (scene.couch) {
      const { x, y } = scene.couch;
      rounded(ctx, x - 62, y - 22, 124, 22, 8);                       // backrest
      ctx.fillStyle = L ? '#9aa9bd' : '#3a4352'; ctx.fill();
      rounded(ctx, x - 58, y - 4, 116, 26, 7);                        // seat
      ctx.fillStyle = L ? '#b3c0d0' : '#465062'; ctx.fill();
      ctx.strokeStyle = L ? 'rgba(60,70,90,.25)' : 'rgba(0,0,0,.35)'; ctx.lineWidth = 1;
      for (const dx of [-19, 19]) { ctx.beginPath(); ctx.moveTo(x + dx, y - 2); ctx.lineTo(x + dx, y + 20); ctx.stroke(); }
      for (const dx of [-66, 56]) { rounded(ctx, x + dx, y - 14, 10, 38, 5); ctx.fillStyle = L ? '#8c9bb0' : '#323a48'; ctx.fill(); }
    }
    if (scene.pong) {
      const { x, y } = scene.pong;
      ctx.fillStyle = T.line; ctx.fillRect(x - 26, y + 6, 3, 14); ctx.fillRect(x + 23, y + 6, 3, 14);
      rounded(ctx, x - 34, y - 8, 68, 16, 3);
      ctx.fillStyle = L ? '#5f8f7a' : '#2f5c4c'; ctx.fill();
      ctx.strokeStyle = L ? 'rgba(255,255,255,.75)' : 'rgba(255,255,255,.35)'; ctx.lineWidth = 1; ctx.stroke();
      ctx.fillStyle = L ? '#f4f1ea' : '#cfd3d8'; ctx.fillRect(x - 0.75, y - 14, 1.5, 22);   // net
    }
  }

  const atSpot = (c) => c && c.tx == null && c.state === 'idle';
  function pongPlayers() {
    return world.crew.filter((c) => c.pose === 'pong' && atSpot(c)).sort((a, b) => a.x - b.x);
  }

  function drawPongBall() {
    if (!scene.pong) return;
    const { ctx } = scene;
    const pl = pongPlayers();
    if (!pl.length) return;
    const t = now();
    let bx, by;
    if (pl.length >= 2) {
      const ph = (t * 1.25) % 2;                       // 0→1 left to right, 1→2 back
      const u = ph < 1 ? ph : 2 - ph;
      bx = scene.pong.x - 34 + u * 68;
      by = scene.pong.y - 12 - Math.sin(u * Math.PI) * 14;
    } else {                                           // alone: bouncing it on the bat
      const u = (t * 1.6) % 1;
      bx = pl[0].x + pl[0].face * 15;
      by = pl[0].y - 6 - Math.sin(u * Math.PI) * 16;
    }
    ctx.beginPath(); ctx.arc(bx, by, 2.2, 0, Math.PI * 2);
    ctx.fillStyle = '#f6f3ea'; ctx.fill();
    ctx.strokeStyle = 'rgba(0,0,0,.35)'; ctx.lineWidth = 0.75; ctx.stroke();
  }

  function drawPlant(x, y, k) {
    const { ctx, theme: T } = scene;
    ctx.fillStyle = T.light ? '#b98a63' : '#5a4636';
    rounded(ctx, x - 9 * k, y - 4 * k, 18 * k, 14 * k, 3); ctx.fill();
    ctx.fillStyle = T.light ? '#7fa984' : '#4e7c55';
    for (const [dx, dy, r] of [[0, -14, 8], [-9, -8, 6.5], [9, -9, 6.5], [-3, -20, 5], [5, -19, 5]]) {
      ctx.beginPath(); ctx.arc(x + dx * k, y + dy * k, r * k, 0, Math.PI * 2); ctx.fill();
    }
  }

  function rounded(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  function drawDoor() {
    const { ctx, theme: T } = scene;
    const d = scene.door;
    ctx.fillStyle = T.panel2;
    rounded(ctx, d.x - 14, d.y - 34, 28, 54, 5); ctx.fill();
    ctx.strokeStyle = T.line; ctx.stroke();
    ctx.fillStyle = T.faint;
    ctx.beginPath(); ctx.arc(d.x - 7, d.y - 6, 2, 0, Math.PI * 2); ctx.fill();
    ctx.font = '10px -apple-system, system-ui, sans-serif';
    ctx.fillStyle = T.faint; ctx.textAlign = 'center';
    ctx.fillText('door', d.x, d.y + 34);
  }

  function drawDesk(d, isHome) {
    const { ctx, theme: T } = scene;
    const occupied = isHome ? true : !!d.occupant;
    const worker = !isHome && d.occupant ? world.employees.get(d.occupant) : null;
    const working = isHome ? (world.aanya && world.aanya.state === 'work') : !!(worker && worker.state === 'work');
    // desk top
    rounded(ctx, d.x - d.w / 2, d.y - d.h / 2, d.w, d.h, 7);
    ctx.fillStyle = T.panel2; ctx.fill();
    ctx.strokeStyle = T.line; ctx.lineWidth = 1; ctx.stroke();
    // monitor
    rounded(ctx, d.x - 14, d.y - 16, 28, 18, 3);
    ctx.fillStyle = working ? (T.light ? '#ecdcbf' : '#3a2f1f') : T.panel; ctx.fill();
    ctx.strokeStyle = T.line; ctx.stroke();
    if (working) {
      ctx.fillStyle = T.light ? 'rgba(47,111,234,.32)' : 'rgba(143,177,255,.45)';
      const k = Math.floor(now() * 3) % 3;
      for (let i = 0; i < 3; i += 1) {
        ctx.fillRect(d.x - 10, d.y - 12 + i * 4, 8 + ((i + k) % 3) * 4, 2);
      }
    }
    ctx.fillStyle = T.line; ctx.fillRect(d.x - 3, d.y + 2, 6, 3);
    // keyboard
    rounded(ctx, d.x - 12, d.y + 8, 24, 6, 2);
    ctx.fillStyle = T.panel; ctx.fill();
    drawChairSeat(d);
    if (isHome) {
      // small plant
      ctx.fillStyle = T.light ? '#97b184' : '#5b7346';
      ctx.beginPath(); ctx.arc(d.x + 30, d.y - 12, 6, 0, Math.PI * 2); ctx.fill();
      ctx.beginPath(); ctx.arc(d.x + 35, d.y - 8, 5, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = T.faint; ctx.fillRect(d.x + 28, d.y - 4, 8, 6);
    } else if (!occupied) {
      ctx.font = '10px -apple-system, system-ui, sans-serif';
      ctx.fillStyle = T.faint; ctx.textAlign = 'center';
      ctx.fillText('free', d.x, d.y + 74);
    }
  }

  function drawChairSeat(d) {
    const { ctx, theme: T } = scene;
    const sx = d.seat.x, sy = d.seat.y + 6;
    // five-star base + column
    ctx.strokeStyle = T.line; ctx.lineWidth = 2;
    for (let i = 0; i < 5; i += 1) {
      const a = -Math.PI / 2 + i * (Math.PI * 2 / 5);
      ctx.beginPath(); ctx.moveTo(sx, sy + 12); ctx.lineTo(sx + Math.cos(a) * 11, sy + 12 + Math.sin(a) * 4); ctx.stroke();
    }
    ctx.fillStyle = T.line; ctx.fillRect(sx - 1.5, sy + 4, 3, 8);
    // cushion
    rounded(ctx, sx - 13, sy - 8, 26, 16, 6);
    ctx.fillStyle = T.light ? '#dcd5c6' : '#2b2822'; ctx.fill();
    ctx.strokeStyle = T.line; ctx.lineWidth = 1; ctx.stroke();
  }

  function drawChairBack(d) {
    const { ctx, theme: T } = scene;
    const a = d.chair.angle;
    // backrest orbits the cushion: top (towards the desk) when empty,
    // bottom (towards the viewer, behind the sitter) when occupied. The
    // x-offset while mid-turn is what makes it read as a swivel.
    const cx = d.seat.x + Math.sin(a) * 9;
    const cy = d.seat.y - 4 - Math.cos(a) * 6;          // empty: above the cushion; occupied: behind the torso
    const wobble = Math.abs(Math.sin(a));
    const sat = (1 - Math.cos(a)) / 2;                    // 0 empty → 1 occupied
    const bw = 26 - wobble * 14, bh = 9 + wobble * 4 + sat * 6;
    rounded(ctx, cx - bw / 2, cy - bh / 2, bw, bh, 4);
    ctx.fillStyle = T.light ? '#c4bcab' : '#3d382f'; ctx.fill();
    ctx.strokeStyle = T.line; ctx.lineWidth = 1; ctx.stroke();
  }

  function palette(c) {
    const T = scene.theme;
    if (c.isAanya) {
      return { body: '#5f78a8', bodyDark: '#435a86', hair: '#1f1c1b', skin: '#f3cdaa', accent: '#2b3550' };
    }
    const light = T.light;
    // muted shirts across the wheel, no golds (slate, teal-grey, sage, rust, plum-grey, stone)
    const wh = [215, 190, 140, 14, 300, 30][c.hue % 6];
    return {
      body: `hsl(${wh} ${light ? 38 : 34}% ${light ? 52 : 46}%)`,
      bodyDark: `hsl(${wh} ${light ? 38 : 34}% ${light ? 40 : 34}%)`,
      hair: light ? '#3b3430' : '#1d1a18',
      skin: ['#f0c9a8', '#d9a57f', '#b57b57', '#8d5a3c'][c.hue % 4],
    };
  }

  function drawCharacter(c) {
    const { ctx, theme: T } = scene;
    const P = palette(c);
    const walking = c.state === 'walk' || c.state === 'leaving';
    const working = c.state === 'work';
    const napping = c.state === 'nap';
    const look = c.look || 0;                         // ±1 when turned to face someone
    const pose = (c.isCrew && c.state === 'idle' && c.tx == null) ? c.pose : null;
    const sitting = pose === 'couch';
    const facingAway = (working && !look) || pose === 'window';   // at the keyboard / looking out, back to the room
    const bob = walking ? Math.sin(c.t * 12) * 1.6 : (working ? 0 : Math.sin(c.t * 2) * 0.6);
    const x = c.x, y = c.y + bob;
    const A = c.isAanya;
    // aanya is a head taller with longer legs — an adult, not a kid
    const torsoTop = A ? -12 : -8, torsoH = A ? 21 : 18, legTop = A ? 8 : 6, legLen = A ? 12 : (sitting ? 5 : 10);
    const hr = A ? 9.5 : 10;
    const headY = y + torsoTop - hr + 1;
    const hovered = scene.hover === c;
    ctx.beginPath(); ctx.ellipse(x, c.y + 18, hovered ? 20 : 13, hovered ? 7 : 4, 0, 0, Math.PI * 2);
    ctx.fillStyle = hovered ? (T.light ? 'rgba(27,24,18,.14)' : 'rgba(236,231,220,.14)') : (T.light ? 'rgba(0,0,0,.10)' : 'rgba(0,0,0,.35)');
    ctx.fill();
    // aanya's long hair sits behind the body
    if (A) {
      ctx.fillStyle = P.hair;
      rounded(ctx, x - 12, headY - 3, 24, 30, 9); ctx.fill();
    }
    // legs
    const swing = walking ? Math.sin(c.t * (c.speed ? 20 : 12)) * 5 : 0;
    ctx.fillStyle = A ? '#2c261f' : P.bodyDark;                      // aanya: dark trousers
    ctx.fillRect(x - 6, y + legTop + swing, 4, legLen - swing);
    ctx.fillRect(x + 2, y + legTop - swing, 4, legLen + swing);
    // body
    rounded(ctx, x - 9, y + torsoTop, 18, torsoH, 6);
    ctx.fillStyle = P.body; ctx.fill();
    if (A) {
      // blazer lapels + a thin belt: tailored, not a tee
      ctx.fillStyle = P.accent;
      ctx.beginPath(); ctx.moveTo(x - 9, y + torsoTop + 2); ctx.lineTo(x - 1, y + torsoTop + 2); ctx.lineTo(x - 7, y + torsoTop + 13); ctx.closePath(); ctx.fill();
      ctx.beginPath(); ctx.moveTo(x + 9, y + torsoTop + 2); ctx.lineTo(x + 1, y + torsoTop + 2); ctx.lineTo(x + 7, y + torsoTop + 13); ctx.closePath(); ctx.fill();
      ctx.fillStyle = 'rgba(0,0,0,.28)'; ctx.fillRect(x - 9, y + torsoTop + torsoH - 6, 18, 2);
    }
    // arms
    ctx.fillStyle = P.body;
    const armTop = y + torsoTop + 2;
    if (working) {
      const k = Math.sin(c.t * 9) * 1.5;
      ctx.fillRect(x - 13, armTop + k, 5, 8);
      ctx.fillRect(x + 8, armTop - k, 5, 8);
    } else if (napping) {
      ctx.fillRect(x - 13, armTop + 6, 5, 8);
      ctx.fillRect(x + 8, armTop + 6, 5, 8);
    } else if (pose === 'pong') {
      // bat arm swings towards the table, the other hangs
      const f = c.face || 1;
      const k = Math.sin(c.t * 7.85) * 3;
      ctx.fillRect(f > 0 ? x - 13 : x + 8, armTop + 2, 5, 11);
      ctx.fillRect(f > 0 ? x + 8 : x - 13, armTop - 2 + k, 5, 9);
      ctx.beginPath(); ctx.arc(x + f * 15, armTop + 2 + k, 4, 0, Math.PI * 2);
      ctx.fillStyle = '#b8535e'; ctx.fill();
    } else if (pose === 'coffee') {
      // lifts the cup now and then
      const f = c.face || 1;
      const sip = Math.max(0, Math.sin(c.t * 0.9)) > 0.75 ? 6 : 0;
      ctx.fillRect(f > 0 ? x - 13 : x + 8, armTop + 2, 5, 11);
      ctx.fillRect(f > 0 ? x + 8 : x - 13, armTop + 2 - sip, 5, 9);
      rounded(ctx, x + f * 11 - 3, armTop + 7 - sip, 6, 6, 1.5);
      ctx.fillStyle = '#e8e2d5'; ctx.fill();
    } else if (sitting) {
      // hands in the lap
      ctx.fillRect(x - 12, armTop + 4, 5, 9);
      ctx.fillRect(x + 7, armTop + 4, 5, 9);
    } else {
      const k = walking ? Math.sin(c.t * 12) * 3 : 0;
      ctx.fillRect(x - 13, armTop + 2 + k, 5, 11);
      ctx.fillRect(x + 8, armTop + 2 - k, 5, 11);
    }
    // head
    ctx.beginPath(); ctx.arc(x, headY, hr, 0, Math.PI * 2);
    ctx.fillStyle = P.skin; ctx.fill();
    ctx.fillStyle = P.hair;
    if (facingAway) {
      ctx.beginPath(); ctx.arc(x, headY, hr, 0, Math.PI * 2); ctx.fill();
      if (A) { rounded(ctx, x - 11, headY - 1, 22, 24, 8); ctx.fill(); }
    } else {
      // hair cap; when turned sideways the far side of the face is hidden by hair
      ctx.beginPath(); ctx.arc(x, headY - 2, hr, Math.PI, Math.PI * 2); ctx.fill();
      if (look) {
        ctx.beginPath(); ctx.arc(x, headY, hr, look > 0 ? Math.PI * 0.5 : Math.PI * 1.5, look > 0 ? Math.PI * 1.5 : Math.PI * 2.5); ctx.fill();
      }
      if (A) {
        // side-swept fringe
        ctx.beginPath(); ctx.moveTo(x - hr, headY - 2); ctx.quadraticCurveTo(x - 2, headY + 3, x + 3, headY - 3);
        ctx.quadraticCurveTo(x + 7, headY - 1, x + hr, headY - 2); ctx.lineTo(x + hr, headY - 6); ctx.lineTo(x - hr, headY - 6); ctx.closePath(); ctx.fill();
      }
      const ex = look ? look * 3.5 : c.face * 0.6;        // eyes slide to the side they face
      const eyeY = headY;
      ctx.fillStyle = '#1d1a18';
      if (napping) {
        ctx.fillRect(x - 5 + ex, eyeY + 1, 4, 1.4); ctx.fillRect(x + 1 + ex, eyeY + 1, 4, 1.4);
      } else if (A) {
        // almond eyes with liner, brows, earrings, a soft mouth
        if (!look || look < 0) { ctx.fillRect(x - 5 + ex, eyeY - 1, 3, 2.6); ctx.fillRect(x - 5.5 + ex, eyeY - 1.6, 3.5, 1); }
        if (!look || look > 0) { ctx.fillRect(x + 2 + ex, eyeY - 1, 3, 2.6); ctx.fillRect(x + 2 + ex, eyeY - 1.6, 3.5, 1); }
        ctx.fillRect(x - 5.5 + ex, eyeY - 4, 4, 1); ctx.fillRect(x + 1.5 + ex, eyeY - 4, 4, 1);
        ctx.fillStyle = '#b8535e';
        ctx.beginPath(); ctx.ellipse(x + ex * 0.6, eyeY + 4.2, 2.6, 1.1, 0, 0, Math.PI * 2); ctx.fill();
        ctx.fillStyle = '#e8c96a';
        if (!look || look < 0) { ctx.beginPath(); ctx.arc(x - hr + 0.5, eyeY + 2, 1.3, 0, Math.PI * 2); ctx.fill(); }
        if (!look || look > 0) { ctx.beginPath(); ctx.arc(x + hr - 0.5, eyeY + 2, 1.3, 0, Math.PI * 2); ctx.fill(); }
      } else {
        if (!look || look < 0) ctx.fillRect(x - 4 + ex, eyeY, 2, 2.4);
        if (!look || look > 0) ctx.fillRect(x + 2 + ex, eyeY, 2, 2.4);
        if (look) { ctx.fillStyle = 'rgba(0,0,0,.25)'; ctx.fillRect(x + look * 6, eyeY + 2, 1.5, 2); }   // nose on the facing side
      }
    }
    if (napping) {
      ctx.font = '11px -apple-system, system-ui, sans-serif';
      ctx.fillStyle = T.dim; ctx.textAlign = 'left';
      for (let i = 0; i < 3; i += 1) {
        const ph = (c.t * 0.8 + i * 0.33) % 1;
        ctx.globalAlpha = 1 - ph;
        ctx.fillText('z', x + 10 + ph * 12 + i * 3, headY - 8 - ph * 22);
      }
      ctx.globalAlpha = 1;
    }
    if (A && working) {
      const k = Math.floor(now() * 3) % 3;
      ctx.fillStyle = T.dim;
      for (let i = 0; i < 3; i += 1) {
        ctx.globalAlpha = i === k ? 1 : 0.35;
        ctx.beginPath(); ctx.arc(x + 17 + i * 6, headY - 10, 2, 0, Math.PI * 2); ctx.fill();
      }
      ctx.globalAlpha = 1;
    }
    if (c.badge) {
      const col = c.badge === 'done' ? T.success : c.badge === 'failed' ? T.danger : T.faint;
      const bx = x + 12, by = headY - 11;
      ctx.beginPath(); ctx.arc(bx, by, 8, 0, Math.PI * 2);
      ctx.fillStyle = col; ctx.fill();
      ctx.strokeStyle = T.light ? '#fff' : '#0e0d0b'; ctx.lineWidth = 2;
      ctx.beginPath();
      if (c.badge === 'done') { ctx.moveTo(bx - 4, by); ctx.lineTo(bx - 1, by + 3); ctx.lineTo(bx + 4, by - 3); }
      else if (c.badge === 'failed') { ctx.moveTo(bx, by - 4); ctx.lineTo(bx, by + 1); ctx.moveTo(bx, by + 3); ctx.lineTo(bx, by + 4); }
      else { ctx.moveTo(bx - 4, by); ctx.lineTo(bx + 4, by); }
      ctx.stroke();
    }
  }

  function drawNameplate(c) {
    const { ctx, theme: T } = scene;
    const label = c.isAanya ? 'aanya' : trunc(c.label, 22);
    ctx.font = `${c.isAanya ? '600 ' : ''}11px -apple-system, system-ui, sans-serif`;
    const tw = ctx.measureText(label).width;
    const pw = tw + 22, ph = 18;
    const px = Math.max(4, Math.min(scene.w - pw - 4, c.x - pw / 2)), py = c.y + (c.isAanya && c.state === 'visit' ? 42 : 22); // below the feet, never over a monitor
    rounded(ctx, px, py, pw, ph, 9);
    ctx.fillStyle = T.light ? 'rgba(251,249,244,.94)' : 'rgba(23,22,19,.94)'; ctx.fill();
    ctx.strokeStyle = T.line; ctx.lineWidth = 1; ctx.stroke();
    // status dot
    const dot = c.isAanya
      ? (c.state === 'work' ? T.warn : c.state === 'nap' ? T.faint : T.success)
      : c.badge === 'done' ? T.success : c.badge === 'failed' ? T.danger : c.badge ? T.faint
        : c.state === 'wait' ? T.warn : c.state === 'work' ? T.success : T.dim;
    ctx.beginPath(); ctx.arc(px + 9, py + ph / 2, 3, 0, Math.PI * 2);
    ctx.fillStyle = dot; ctx.fill();
    ctx.fillStyle = T.text; ctx.textAlign = 'left'; ctx.textBaseline = 'middle';
    ctx.fillText(label, px + 16, py + ph / 2 + 0.5);
    ctx.textBaseline = 'alphabetic';
    // sub-label for waiting workers
    if (!c.isAanya && c.state === 'wait') {
      ctx.font = '10px -apple-system, system-ui, sans-serif';
      ctx.fillStyle = T.faint; ctx.textAlign = 'center';
      ctx.fillText(c.status === 'queued' ? 'queued' : 'waiting for a desk', px + pw / 2, py + ph + 12);
    }
  }

  const trunc = (s, n) => { s = String(s || ''); return s.length > n ? s.slice(0, n - 1) + '…' : s; };
  const pick = (arr) => arr[Math.floor(Math.random() * arr.length)];

  // ── Bubbles ──────────────────────────────────────────────────
  function showBubble(c, text, kind, secs) {
    if (!c || !text) return;
    c.bubble = { text: trunc(String(text).replace(/\s+/g, ' ').trim(), 84), kind: kind || 'thought', until: now() + (secs || BUBBLE_SECONDS), born: now() };
  }

  function wrapText(ctx, text, maxW) {
    const words = text.split(' ');
    const lines = [];
    let cur = '';
    for (const w of words) {
      const test = cur ? cur + ' ' + w : w;
      if (ctx.measureText(test).width > maxW && cur) { lines.push(cur); cur = w; }
      else cur = test;
      if (lines.length === 3) break;
    }
    if (cur && lines.length < 3) lines.push(cur);
    return lines;
  }

  function drawBubble(c) {
    const b = c.bubble;
    if (!b) return;
    const t = now();
    if (t >= b.until) { c.bubble = null; return; }
    const { ctx, theme: T } = scene;
    const fade = Math.min(1, (t - b.born) * 5, (b.until - t) * 3);
    ctx.save();
    ctx.globalAlpha = Math.max(0, fade);
    ctx.font = `${b.kind === 'speech' ? '500 ' : ''}11px -apple-system, system-ui, sans-serif`;
    const lines = wrapText(ctx, b.text, 150);
    const lw = Math.max(...lines.map((l) => ctx.measureText(l).width));
    const pw = lw + 20, ph = lines.length * 14 + 12;
    const headY = c.y - (c.isAanya ? 21 : 17);
    let px = c.x + 14, py = headY - 26 - ph;
    if (px + pw > scene.w - 6) px = c.x - 14 - pw;
    if (py < 6) py = 6;
    rounded(ctx, px, py, pw, ph, b.kind === 'speech' ? 8 : 12);
    ctx.fillStyle = T.light ? '#fbf9f4' : '#23211c';
    ctx.strokeStyle = T.line; ctx.lineWidth = 1;
    ctx.fill(); ctx.stroke();
    const towardsRight = px > c.x;
    if (b.kind === 'speech') {
      const tx = towardsRight ? px + 10 : px + pw - 10;
      ctx.beginPath();
      ctx.moveTo(tx - 5, py + ph - 1); ctx.lineTo(tx + 5, py + ph - 1); ctx.lineTo(c.x + (towardsRight ? 4 : -4), headY - 12);
      ctx.closePath(); ctx.fill();
      ctx.beginPath(); ctx.moveTo(tx - 5, py + ph); ctx.lineTo(c.x + (towardsRight ? 4 : -4), headY - 12); ctx.lineTo(tx + 5, py + ph); ctx.stroke();
    } else {
      // thought: two little circles trailing to the head
      const bx = towardsRight ? px + 6 : px + pw - 6;
      for (const [r, k] of [[4, 0.35], [2.5, 0.7]]) {
        const cx = bx + (c.x + (towardsRight ? 8 : -8) - bx) * k;
        const cy = py + ph + (headY - 14 - (py + ph)) * k;
        ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
      }
    }
    ctx.fillStyle = T.text; ctx.textAlign = 'left'; ctx.textBaseline = 'alphabetic';
    lines.forEach((l, i) => ctx.fillText(l, px + 10, py + 17 + i * 14));
    ctx.restore();
  }

  // ── Turning raw progress lines into something a character would say ──
  const TOOL_WORDS = {
    run_shell: 'running a command', terminal: 'working in the terminal', read_file: 'reading a file',
    web_search: 'searching the web', web_fetch: 'fetching a page', browser_navigate: 'opening a page',
    browser_snapshot: 'reading the page', browser_click: 'clicking through the page', browser_type: 'typing into a form',
    browser_fill_form: 'filling in a form', browser_evaluate: 'poking at the page', browser_wait_for: 'waiting for the page',
    cursor_agent: 'writing code with Cursor', claude_code: 'writing code with Claude Code', create_tool: 'building a new tool',
    consult: 'asking the other models', remember: 'saving a note to memory', search_memory: 'checking memory',
    task_progress: 'posting an update', send_file: 'sending a file', wait_for: 'waiting for something to finish',
    aws_integration: 'talking to AWS', screen_capture: 'looking at the screen',
    composio_search_tools: 'looking up the right app action', composio_get_tool_schemas: 'checking what the app needs',
    composio_manage_connections: 'connecting an app', composio_multi_execute_tool: 'working in your apps',
    composio_remote_bash_tool: 'working through the results', composio_remote_workbench: 'working through the results',
    start_task: 'delegating a task', list_tasks: 'checking on the team', task_status: 'checking a task',
  };
  const humanTool = (name) => TOOL_WORDS[name] || ('using ' + String(name || '').replace(/_/g, ' '));
  const KEY_ARGS = ['command', 'url', 'query', 'path', 'prompt', 'text', 'update', 'name', 'action'];

  function parseStep(line) {
    const s = stripAnsi(String(line || ''));
    let m = /using tool:\s*([\w.]+)\((.*)\)\s*$/s.exec(s) || /using tool:\s*([\w.]+)/.exec(s);
    if (m) {
      const tool = m[1];
      let arg = '';
      const args = m[2] || '';
      for (const k of KEY_ARGS) {
        const am = new RegExp(`(?:^|,\\s*)${k}=([^,]{1,80})`).exec(args);
        if (am) { arg = am[1].trim(); break; }
      }
      if (tool === 'browser_navigate' && /^https?:\/\//.test(arg)) { try { arg = new URL(arg).hostname.replace(/^www\./, ''); } catch { /* keep */ } }
      return { kind: 'tool', tool, arg };
    }
    m = /✗\s*tool\s+([\w.]+)\s+failed/.exec(s);
    if (m) return { kind: 'fail', tool: m[1] };
    if (/\berror\b|refused|timed out|exceeded|traceback/i.test(s)) return { kind: 'fail', tool: '' };
    m = /tool\s+([\w.]+)\s+done/.exec(s);
    if (m) return { kind: 'done', tool: m[1] };
    if (/thinking/i.test(s)) return { kind: 'think' };
    if (/delivered your thought/i.test(s)) return { kind: 'note' };
    if (/running \d+ tool calls in parallel/i.test(s)) return { kind: 'parallel' };
    return { kind: 'other', text: s };
  }

  function summarizeStep(line) {
    const p = parseStep(line);
    switch (p.kind) {
      case 'tool': {
        if (p.tool === 'run_shell' && p.arg && devMode()) return 'running ' + trunc(p.arg, 40);
        if (p.tool === 'web_search' && p.arg) return 'searching “' + trunc(p.arg, 34) + '”';
        if (p.tool === 'browser_navigate' && p.arg) return 'opening ' + trunc(p.arg, 34);
        if (p.tool === 'read_file' && p.arg) return 'reading ' + trunc(p.arg.split('/').pop(), 30);
        return humanTool(p.tool) + '…';
      }
      case 'fail': return pick(['hmm, that didn’t work', 'that failed — trying another way', 'not quite… retrying']) + (p.tool && devMode() ? ` (${p.tool.replace(/_/g, ' ')})` : '');
      case 'done': return pick(['okay, that worked', 'got it', 'next step…']);
      case 'think': return pick(['thinking…', 'let me think…', 'hmm…']);
      case 'note': return 'got a note from you';
      case 'parallel': return 'doing a few things at once';
      default: return p.text ? trunc(p.text, 60) : '';
    }
  }

  // What is this worker actually up to? Derived from its live log, never canned.
  function describeWork(t) {
    const log = (t && t.log) || [];
    const recent = log.slice(-6);
    const fails = recent.filter((l) => parseStep(l).kind === 'fail').length;
    const steps = log.length;
    const last = [...log].reverse().map(parseStep).find((p) => p.kind === 'tool') || null;
    const doing = last ? summarizeStep('using tool: ' + last.tool + '(' + (last.arg ? (KEY_ARGS[0] + '=' + last.arg) : '') + ')') : '';
    const toolName = last && devMode() ? last.tool.replace(/_/g, ' ') : '';
    const title = trunc((t && t.title) || 'this', 40);
    let mood = 'starting';
    if (fails >= 2) mood = 'stuck';
    else if (fails === 1) mood = 'bumpy';
    else if (steps >= 8) mood = 'deep';
    else if (steps >= 2) mood = 'rolling';
    let musing;
    if (mood === 'stuck') musing = pick([`ugh, ${toolName || 'this'} keeps failing…`, 'there has to be another way in…', `still wrestling with ${toolName || 'this'}`]);
    else if (mood === 'bumpy') musing = pick(['okay, one hiccup, moving on', `${doing || 'trying again'}…`, 'let me try that differently']);
    else if (mood === 'deep') musing = pick([`${steps} steps in… ${doing || 'keep going'}`, doing || 'almost there', 'nearly done with this bit']);
    else if (mood === 'rolling') musing = doing || pick(['making progress', 'on it']);
    else musing = pick(['let me see what we have…', 'okay, where do I start', doing || 'getting set up']);
    return { mood, doing, toolName, title, steps, fails, musing };
  }

  function visitedDesk(a) {
    return scene.desks.find((d) => Math.hypot(d.visit.x - a.x, d.visit.y - a.y) < 4) || null;
  }

  function beginVisit(a) {
    const desk = visitedDesk(a);
    const w = desk && desk.occupant ? world.employees.get(desk.occupant) : null;
    if (!w) return;
    // face to face: aanya stands to the worker's right, so she looks left and
    // the worker turns to look right — and the chair swivels round with them.
    a.look = a.x > w.x ? -1 : 1;
    w.look = -a.look;
    a.visiting = w.id;
    startVisitTalk(a, w);
  }

  function endVisit(a) {
    const desk = visitedDesk(a);
    const w = a.visiting ? world.employees.get(a.visiting) : null;
    if (w) { w.look = 0; }
    a.look = 0; a.visiting = null;
  }

  function startVisitTalk(a, w) {
    if (!w) return;
    const info = describeWork(world.tasks.get(w.id));
    let q, r, close;
    if (info.mood === 'stuck') {
      q = pick([`How's ${info.title} going?`, 'You look stuck — what’s up?', `Still fighting ${info.toolName || 'it'}?`]);
      r = pick([`${info.toolName || 'It'} keeps failing, trying another route.`, `Hit an error ${info.doing ? 'while ' + info.doing : 'again'}, working around it.`, 'Struggling a bit — nearly have it though.']);
      close = pick(['Shout if you need me.', 'Take your time, get it right.', 'Want me to send another model in?']);
    } else if (info.mood === 'bumpy') {
      q = pick([`Everything okay with ${info.title}?`, 'Saw a hiccup — all good?']);
      r = pick([`One thing failed, ${info.doing || 'trying a different way'} now.`, 'Small bump, already past it.']);
      close = pick(['Good, keep at it.', 'Nice recovery.']);
    } else if (info.mood === 'deep') {
      q = pick([`How far along is ${info.title}?`, 'Anything I should know?']);
      r = pick([`${info.steps} steps in — ${info.doing || 'almost there'}.`, `Deep in it: ${info.doing || 'wrapping up'}.`]);
      close = pick(['Great, I’ll check back later.', 'Sounds good.']);
    } else if (info.mood === 'rolling') {
      q = pick([`How's ${info.title} coming along?`, 'What are you on right now?']);
      r = pick([`Going well — ${info.doing || 'making progress'}.`, `${info.doing ? info.doing.charAt(0).toUpperCase() + info.doing.slice(1) : 'On it'}, no surprises so far.`]);
      close = pick(['Nice, keep going.', 'Perfect.']);
    } else {
      q = pick([`Just getting started on ${info.title}?`, 'Settled in?']);
      r = pick([`Yep, ${info.doing || 'getting set up'}.`, 'Just started, give me a minute.']);
      close = pick(['Okay, no rush.', 'Great.']);
    }
    const t0 = now() + 0.3;
    talk.queue.push({ at: t0, who: a, text: q }, { at: t0 + 2.0, who: w, text: r }, { at: t0 + 4.2, who: a, text: close });
  }

  // ── Hover mini-card ──────────────────────────────────────────
  function renderHover(c) {
    const el = $('#office-hover');
    if (!c || (panel.mode && panel.anchor === c)) { el.hidden = true; return; }
    let html;
    if (c.isAanya) {
      const st = c.state === 'nap' ? 'napping — nothing running' : c.state === 'work' ? 'working on a reply' : c.state === 'visit' ? 'checking in on a helper' : c.state === 'walk' ? 'walking' : 'free';
      html = `<div class="oh-name">aanya</div><div class="oh-state">${esc(st)}</div>`;
      if (activeCount()) html += `<div class="oh-lines"><div>${activeCount()} helper${activeCount() === 1 ? '' : 's'} working</div></div>`;
    } else if (c.isCrew) {
      const what = c.tx != null ? 'taking a walk' : (BREAK_WORDS[c.pose] || 'on a break');
      html = `<div class="oh-state">${esc('Free · ' + what)}</div>`;
    } else {
      const t = world.tasks.get(c.id) || {};
      const status = String(t.status || c.status || '').toLowerCase();
      const info = describeWork(t);
      if (devMode()) {
        html = `<div class="oh-name"><span class="status-pill ${esc(status)}">${esc(status || '?')}</span>${esc(t.title || c.id)}</div>` +
          `<div class="oh-state">${esc(info.doing ? info.doing : status === 'queued' ? 'waiting for a free desk' : 'no progress yet')}${info.fails ? ' · ' + info.fails + ' recent error' + (info.fails > 1 ? 's' : '') : ''}</div>`;
        const lines = (t.log || []).slice(-3);
        if (lines.length) html += `<div class="oh-lines">${lines.map((l) => `<div>${esc(stripAnsi(l))}</div>`).join('')}</div>`;
      } else {
        const lastLine = (t.log || [])[(t.log || []).length - 1] || t.current_step || '';
        const word = plainStatus(status);
        const doing = word === 'Working' ? (plainStep(lastLine) || 'Working on it…') : '';
        html = `<div class="oh-name"><span class="status-pill ${esc(plainStatusClass(status))}">${esc(word)}</span>${esc(t.title || 'A helper')}</div>` +
          (doing ? `<div class="oh-state">${esc(doing)}</div>` : '');
      }
    }
    el.innerHTML = html;
    el.hidden = false;
    const pw = el.offsetWidth || 240, ph = el.offsetHeight || 60;
    const z = scene.scale || 1;
    let left = c.x * z + 22, top = c.y * z - ph / 2;
    if (left + pw > scene.w * z - 6) left = c.x * z - 22 - pw;
    top = Math.max(6, Math.min(scene.h * z - ph - 6, top));
    el.style.left = left + 'px'; el.style.top = top + 'px';
  }

  // ── Popover placement (follows the character each frame) ─────
  function positionPanel() {
    const el = panel.el;
    if (!el || el.hidden) return;
    const c = panel.anchor && (panel.anchor.isAanya || world.employees.get(panel.anchor.id)) ? panel.anchor : null;
    const z = scene.scale || 1;
    const raw = c ? { x: c.x, y: c.y } : panel.anchorRaw;
    if (!raw) return;
    panel.anchorRaw = raw;
    const pos = { x: raw.x * z, y: raw.y * z };   // on screen
    panel.anchorPos = pos;
    const pw = el.offsetWidth || 330, ph = el.offsetHeight || 300;
    let left = pos.x + 28;
    let flip = false;
    if (left + pw > scene.w * z - 8) { left = pos.x - 28 - pw; flip = true; }
    if (left < 8) { left = 8; }
    let top = pos.y - 70;
    top = Math.max(8, Math.min(scene.h * z - ph - 8, top));
    el.classList.toggle('pop-left', flip);
    el.style.left = Math.round(left) + 'px';
    el.style.top = Math.round(top) + 'px';
    el.style.setProperty('--pop-arrow-y', Math.round(Math.max(14, Math.min(ph - 22, pos.y - 20 - top))) + 'px');
  }

  // ── Loop / canvas ────────────────────────────────────────────
  function frame() {
    if (!scene.visible) { scene.raf = 0; return; }
    const t = now();
    const dt = Math.min(0.05, scene.lastT ? t - scene.lastT : 0.016);
    scene.lastT = t;
    step(dt);
    draw();
    scene.raf = requestAnimationFrame(frame);
  }

  // Size used only when the canvas has NEVER been laid out and the host is
  // still hidden (#office is display:none until Office mode opens), so that
  // scene.home / desks / door are non-null. The real size lands on the first
  // resize with a measurable host (setVisible(true) or the ResizeObserver).
  const PROVISIONAL_SIZE = { w: 960, h: 720 };
  const ROOM_MIN = { w: 860, h: 620 };

  function applyCanvasSize() {
    // The room is drawn at scene.w x scene.h and shown at `scale` of that, so a
    // small window shows the whole room smaller instead of a cramped one.
    const z = scene.scale || 1;
    scene.dpr = (window.devicePixelRatio || 1) * z;
    scene.canvas.width = Math.floor(scene.w * scene.dpr);
    scene.canvas.height = Math.floor(scene.h * scene.dpr);
    scene.canvas.style.width = Math.round(scene.w * z) + 'px';
    scene.canvas.style.height = Math.round(scene.h * z) + 'px';
  }

  function resize() {
    const host = scene.canvas.parentElement;
    const r = host.getBoundingClientRect();
    if (!(r.width > 0) || !(r.height > 0)) {
      // Hidden (0x0). Keep the last real layout — clobbering it here is what
      // baked desk/door coordinates for a 320x240 canvas into every worker
      // that arrived while the view was closed.
      scene.needsLayout = true;
      if (scene.w) return;
      scene.w = PROVISIONAL_SIZE.w;
      scene.h = PROVISIONAL_SIZE.h;
      applyCanvasSize();
      layout();
      return;
    }
    // Below this size the desks, the break area and the people no longer fit
    // without overlapping, so the room keeps this size and is scaled down.
    const z = Math.min(1, r.width / ROOM_MIN.w, r.height / ROOM_MIN.h);
    scene.scale = z;
    scene.w = Math.max(320, Math.floor(r.width / z));
    scene.h = Math.max(240, Math.floor(r.height / z));
    applyCanvasSize();
    scene.needsLayout = false;
    layout();
    if (!scene.visible) draw();
  }

  // Re-measure on the next frame(s) until the host has a size — covers the
  // moment setVisible(true) runs before the browser has laid #office out.
  function relayoutSoon(tries) {
    requestAnimationFrame(() => {
      if (!scene.visible || !scene.needsLayout) return;
      resize();
      if (scene.needsLayout && tries > 1) relayoutSoon(tries - 1);
    });
  }

  // Moving the window between a Retina and a non-Retina display changes
  // devicePixelRatio without changing the element's CSS size, so the
  // ResizeObserver never fires. A resolution media query does; it is one-shot
  // per value, so it re-registers itself (removing the old listener first).
  let dprQuery = null;
  function watchDpr() {
    if (typeof window.matchMedia !== 'function') return;
    if (dprQuery) dprQuery.removeEventListener('change', onDprChange);
    dprQuery = window.matchMedia(`(resolution: ${window.devicePixelRatio || 1}dppx)`);
    dprQuery.addEventListener('change', onDprChange);
  }
  function onDprChange() {
    resize();
    watchDpr();
  }

  function hitTest(px, py) {
    let best = null, bestD = 30;
    for (const c of [world.aanya, ...world.employees.values(), ...world.crew]) {
      if (!c) continue;
      const d = Math.hypot(px - c.x, (py - (c.y - 4)) * 0.8);
      if (d < bestD) { best = c; bestD = d; }
    }
    return best;
  }

  function canvasPoint(e) {
    const r = scene.canvas.getBoundingClientRect();
    const z = scene.scale || 1;
    return { x: (e.clientX - r.left) / z, y: (e.clientY - r.top) / z };
  }

  // ── Side panel ───────────────────────────────────────────────
  function openPanelFor(c) {
    if (!c || c.isCrew) { closePanel(); return; }   // someone on a break has no task to show
    if (c.isAanya) { panel.mode = 'aanya'; panel.taskId = null; }
    else { panel.mode = 'task'; panel.taskId = c.id; }
    panel.anchor = c; panel.anchorRaw = { x: c.x, y: c.y };
    $('#office-hover').hidden = true;
    panel.el.hidden = false;
    refreshPanel();
    positionPanel();
    setTimeout(() => { const ta = $('#office-input'); if (ta) ta.focus(); }, 0);
  }

  function closePanel() {
    panel.mode = null; panel.taskId = null; panel.anchor = null;
    panel.el.hidden = true;
  }

  function refreshPanel() {
    if (!panel.mode) return;
    const head = $('#office-panel-title');
    const sub = $('#office-panel-sub');
    const body = $('#office-panel-body');
    const tellBtn = $('#office-tell');
    const cancelBtn = $('#office-cancel');
    if (panel.mode === 'aanya') {
      head.textContent = 'aanya';
      sub.textContent = managerBusy() ? 'working on something' : activeCount() ? 'keeping an eye on the team' : 'free — ask her anything';
      tellBtn.hidden = true; cancelBtn.hidden = true;
      $('#office-input').placeholder = 'Message aanya…';
      body.innerHTML = '';
      const list = document.createElement('div'); list.className = 'office-msgs'; body.appendChild(list);
      if (!panel.aanyaMsgs.length) {
        list.innerHTML = '<div class="office-hint">Same chat as the main window, in a side panel. Ask her to start something and watch it walk in.</div>';
      }
      for (const m of panel.aanyaMsgs) list.appendChild(m.el);
      list.scrollTop = list.scrollHeight;
      return;
    }
    const t = world.tasks.get(panel.taskId);
    const c = world.employees.get(panel.taskId);
    const dev = devMode();
    if (!t) {
      head.textContent = dev ? panel.taskId : 'Helper';
      sub.textContent = dev ? 'gone' : '';
      body.innerHTML = '<div class="office-hint">This helper has left.</div>';
      return;
    }
    const status = String(t.status || '').toLowerCase();
    head.textContent = t.title || (dev ? t.id : 'Helper');
    sub.innerHTML = (dev
      ? `<span class="status-pill ${esc(status)}">${esc(status)}</span> <span class="office-id">${esc(t.id)}</span>`
      : `<span class="status-pill ${esc(plainStatusClass(status))}">${esc(plainStatus(status))}</span>`) +
      (t.elapsed_seconds ? ` <span class="office-elapsed">${fmtElapsed(t.elapsed_seconds)}</span>` : '') +
      (t.conversation_id && window.AanyaChat && AanyaChat.goToTaskChat ? ' <button type="button" class="office-goto" id="office-goto">Go to chat</button>' : '');
    const gotoBtn = $('#office-goto');
    if (gotoBtn) gotoBtn.addEventListener('click', () => { const id = t.id; closePanel(); AanyaChat.goToTaskChat(id); });
    tellBtn.hidden = isTerminal(status);
    cancelBtn.hidden = isTerminal(status);
    $('#office-input').placeholder = isTerminal(status) ? 'Ask aanya about this task…' : 'Ask what it is doing, or direct it…';
    body.innerHTML = '';
    const stepText = dev ? (t.current_step ? stripAnsi(t.current_step) : '')
      : (isTerminal(status) ? '' : (plainStep(t.current_step || (t.log || [])[t.log.length - 1]) || 'Working on it…'));
    if (stepText) {
      const step = document.createElement('div'); step.className = 'office-step';
      step.innerHTML = `<span class="spin"></span>${esc(stepText)}`;
      if (isTerminal(status)) step.querySelector('.spin').remove();
      body.appendChild(step);
    }
    if (isTerminal(status) && (t.result || t.error)) {
      const out = document.createElement('div'); out.className = 'office-outcome ' + (t.error ? 'is-error' : '');
      out.innerHTML = t.error
        ? esc(dev ? t.error : 'This didn’t finish. You can ask aanya to try it again.')
        : (window.AanyaMarkdown ? AanyaMarkdown.renderMarkdownLite(String(t.result)) : esc(t.result));
      body.appendChild(out);
    }
    if (dev) {
    const logWrap = document.createElement('details'); logWrap.className = 'office-log'; logWrap.open = !isTerminal(status);
    logWrap.innerHTML = `<summary>Live progress <span class="office-count">${t.log.length}</span></summary><div class="office-log-lines"></div>`;
    const lines = logWrap.querySelector('.office-log-lines');
    for (const line of t.log.slice(-MAX_PANEL_LOG)) {
      const d = document.createElement('div');
      d.className = 'log-line';
      d.textContent = stripAnsi(line);
      lines.appendChild(d);
    }
    body.appendChild(logWrap);
    }
    const qa = document.createElement('div'); qa.className = 'office-msgs office-qa';
    for (const m of t.qa) qa.appendChild(m.el);
    body.appendChild(qa);
    body.scrollTop = body.scrollHeight;
    void c;
  }

  function appendPanelLogLine(line) {
    line = stripAnsi(line);
    if (!devMode()) {
      // The default view has no log, just the one "what it's doing" line.
      const phrase = plainStep(line);
      const step = $('#office-panel-body .office-step');
      if (phrase && step) step.innerHTML = `<span class="spin"></span>${esc(phrase)}`;
      return;
    }
    const lines = $('#office-panel-body .office-log-lines');
    if (!lines) return;
    const d = document.createElement('div'); d.className = 'log-line'; d.textContent = line;
    lines.appendChild(d);
    while (lines.children.length > MAX_PANEL_LOG) lines.removeChild(lines.firstChild);
    const cnt = $('#office-panel-body .office-count'); if (cnt) cnt.textContent = String(lines.children.length);
    const step = $('#office-panel-body .office-step');
    if (step) step.innerHTML = `<span class="spin"></span>${esc(line)}`;
    lines.scrollTop = lines.scrollHeight;
  }

  function fmtElapsed(s) {
    s = Math.round(Number(s) || 0);
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
    return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  }

  // ── Chat from the panel ──────────────────────────────────────
  function makeMsgPair(userText) {
    const el = document.createElement('div');
    el.className = 'office-pair';
    el.innerHTML =
      `<div class="msg msg-user"><div class="bubble"></div></div>` +
      `<div class="msg msg-assistant"><div class="office-steps"></div><div class="answer"><span class="office-typing"><span></span><span></span><span></span></span></div></div>`;
    el.querySelector('.bubble').textContent = userText;
    return { el, steps: el.querySelector('.office-steps'), answer: el.querySelector('.answer'), answered: false };
  }

  async function send(kind) {
    const ta = $('#office-input');
    const text = (ta.value || '').trim();
    if (!text) return;
    if (panel.mode === 'task' && kind === 'tell') {
      const id = panel.taskId;
      ta.value = '';
      try {
        const res = await window.aanya.apiRequest({ method: 'POST', path: `/tasks/${encodeURIComponent(id)}/thought`, body: { text } });
        const t = world.tasks.get(id);
        const note = document.createElement('div'); note.className = 'office-note';
        note.textContent = res && res.terminal ? 'That had already finished, so your note wasn’t delivered.' : 'Sent — it will read this before its next step.';
        if (t) { t.qa.push({ el: note }); }
        refreshPanel();
      } catch (err) {
        bridge.toast((err && err.message) || 'Couldn’t send that — please try again.');
      }
      return;
    }
    // Ask aanya (general, or about a specific task)
    let conversationId = null;
    let prompt = text;
    const taskId = panel.mode === 'task' ? panel.taskId : null;
    const t = taskId ? world.tasks.get(taskId) : null;
    if (t) {
      conversationId = t.conversation_id || null;
      prompt = `About your background task ${t.id} ("${t.title || t.id}", currently ${t.status || 'running'}): ${text}\n` +
        `Answer from that task's live status and progress (task_status); do not start new work unless I ask for it.`;
    }
    if (!conversationId) conversationId = bridge.currentConversationId();
    try {
      if (!conversationId) conversationId = await bridge.createConversation(t ? `Office · ${t.title || t.id}` : 'Office chat');
    } catch (err) {
      bridge.toast((err && err.message) || 'Could not open a conversation');
      return;
    }
    if (!conversationId) { bridge.toast('No conversation available'); return; }
    ta.value = '';
    const pair = makeMsgPair(text);
    if (t) t.qa.push(pair); else panel.aanyaMsgs.push(pair);
    refreshPanel();
    const requestId = 'office-' + Date.now() + Math.random().toString(36).slice(2, 7);
    panel.streams.set(requestId, { kind: t ? 'task' : 'aanya', taskId, pair });
    world.localBusy = true; world.idleSince = now();
    try {
      await window.aanya.streamStart({ requestId, conversationId, text: prompt });
    } catch (err) {
      panel.streams.delete(requestId);
      pair.answer.innerHTML = `<div class="error-bubble">${esc(devMode() ? ((err && err.message) || 'Stream failed') : plainError(err && err.message, 'aanya couldn’t send that — please try again.'))}</div>`;
      world.localBusy = false;
    }
  }

  function ownsRequest(requestId) { return panel.streams.has(requestId); }

  function handleStreamEvent({ requestId, event }) {
    const s = panel.streams.get(requestId);
    if (!s || !event) return;
    const { pair } = s;
    if (event.type === 'activity') {
      if (event.task_id) return; // the scene shows worker activity; keep the panel to aanya's own steps
      const text = devMode() ? (event.text || '') : plainStep(event.text);
      if (!text) return;
      if (!devMode() && pair.steps.lastChild && pair.steps.lastChild.textContent === text) return;
      const d = document.createElement('div'); d.className = 'office-step-line'; d.textContent = text;
      pair.steps.appendChild(d);
      while (pair.steps.children.length > 12) pair.steps.removeChild(pair.steps.firstChild);
      return;
    }
    if (event.type === 'task') { handleWsEvent(event); return; }
    if (event.type === 'answer') {
      pair.answered = true;
      pair.answer.innerHTML = window.AanyaMarkdown ? AanyaMarkdown.renderMarkdownLite(event.answer || '') : esc(event.answer || '');
      pair.steps.classList.add('collapsed');
      world.localBusy = false;
      scrollPanel();
      return;
    }
    if (event.type === 'error') {
      if (!pair.answered) pair.answer.innerHTML = `<div class="error-bubble">${esc(devMode() ? (event.error || 'Error') : plainError(event.error))}</div>`;
      world.localBusy = false;
      return;
    }
    if (event.type === 'done' || event.type === 'closed') {
      if (!pair.answered && event.type === 'closed' && event.reason !== 'abort') {
        pair.answer.innerHTML = `<div class="error-bubble">${esc(devMode() ? (event.message || 'Connection closed') : plainError(event.message, 'The reply was cut off — please try again.'))}</div>`;
      }
      panel.streams.delete(requestId);
      world.localBusy = false;
    }
  }

  function scrollPanel() {
    const body = $('#office-panel-body');
    if (body) body.scrollTop = body.scrollHeight;
  }

  // ── Header line ──────────────────────────────────────────────
  function updateHeader() {
    const el = $('#office-status');
    if (!el) return;
    const n = activeCount();
    const a = world.aanya ? world.aanya.state : 'idle';
    const aanyaText = a === 'nap' ? 'aanya is napping' : a === 'work' ? 'aanya is working' : a === 'visit' || (a === 'walk') ? 'aanya is checking in' : 'aanya is free';
    el.textContent = n === 0 ? aanyaText : `${n === 1 ? '1 helper' : `${n} helpers`} working · ${aanyaText}`;
  }

  // ── Public API ───────────────────────────────────────────────
  function init(opts) {
    bridge = { ...bridge, ...(opts || {}) };
    scene.canvas = $('#office-canvas');
    scene.ctx = scene.canvas.getContext('2d');
    panel.el = $('#office-panel');
    world.aanya = makeCharacter({ id: 'aanya', label: 'aanya', isAanya: true, face: 1 });
    readTheme();
    resize();
    world.aanya.x = scene.home.seat.x; world.aanya.y = scene.home.seat.y;
    new ResizeObserver(() => resize()).observe(scene.canvas.parentElement);
    watchDpr();
    new MutationObserver(() => { readTheme(); if (!scene.visible) draw(); })
      .observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });

    scene.canvas.addEventListener('mousemove', (e) => {
      const p = canvasPoint(e);
      scene.hover = hitTest(p.x, p.y);
      scene.canvas.style.cursor = scene.hover ? 'pointer' : 'default';
      renderHover(scene.hover);
    });
    scene.canvas.addEventListener('mouseleave', () => { scene.hover = null; $('#office-hover').hidden = true; });
    scene.canvas.addEventListener('click', (e) => {
      const p = canvasPoint(e);
      const c = hitTest(p.x, p.y);
      if (c) openPanelFor(c); else closePanel();
    });
    $('#office-panel-close').addEventListener('click', closePanel);
    $('#office-send').addEventListener('click', () => send('ask'));
    $('#office-tell').addEventListener('click', () => send('tell'));
    $('#office-cancel').addEventListener('click', async () => {
      if (panel.mode !== 'task') return;
      try {
        await window.aanya.apiRequest({ method: 'POST', path: `/tasks/${encodeURIComponent(panel.taskId)}/cancel` });
        bridge.toast('Stopping…');
      } catch (err) { bridge.toast((err && err.message) || 'Couldn’t stop it — please try again.'); }
    });
    const ta = $('#office-input');
    ta.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send('ask'); }
    });
    window.aanya.onStreamEvent((payload) => { if (payload && ownsRequest(payload.requestId)) handleStreamEvent(payload); });
    setInterval(updateHeader, 1000);
  }

  function setVisible(v) {
    scene.visible = !!v;
    if (scene.visible) {
      readTheme();
      resize();
      if (scene.needsLayout) relayoutSoon(10);
      scene.lastT = 0;
      if (!scene.raf) scene.raf = requestAnimationFrame(frame);
      updateHeader();
    } else if (scene.raf) {
      cancelAnimationFrame(scene.raf); scene.raf = 0;
    }
  }

  // Developer mode flipped: re-word the open panel and the header line.
  function refresh() {
    if (panel.mode) refreshPanel();
    updateHeader();
  }

  window.AanyaOffice = { init, setVisible, handleWsEvent, handleStreamEvent, ownsRequest, setLocalBusy, closePanel, refresh,
    _debug: { world, scene, talk, now } };   // test/inspection hook only
})();
