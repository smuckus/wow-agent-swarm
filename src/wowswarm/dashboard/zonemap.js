// Zone map drawn from terrain area cells (/api/zones), with a cursor that glides
// between one-second reports. World X points north and world Y points west; the
// frame matches the in-game zone map, so percentages read like in-game coordinates.

const FOLLOW_SPAN = 1300; // yards across the canvas while following
const GLIDE_MS = 1000; // matches the client report cadence
const TELEPORT = 150; // yards; larger jumps snap instead of gliding
const TRAIL = 120;

const hue = id => (id * 137.508) % 360;
function fillFor(area) {
  if (!area) return "#cfdcdc"; // no area data: sea or unmapped terrain
  if (!area.inside) return `hsl(${hue(area.zone_id)} 6% 86%)`;
  // The zone's own area is its unnamed countryside; named subzones get tints.
  return area.id === area.zone_id ? "#ece6d3" : `hsl(${hue(area.id)} 32% 82%)`;
}

function decode(zone) {
  const cells = new Uint16Array(zone.columns * zone.rows);
  for (let i = 0, at = 0; i < zone.cells.length; i += 2) {
    cells.fill(zone.cells[i], at, at + zone.cells[i + 1]);
    at += zone.cells[i + 1];
  }
  return cells;
}

// The label for a region sits at its cell farthest from any other region
// (a chamfer distance transform), so concave regions keep labels inside.
function labels(zone, cells) {
  const { columns: w, rows: h } = zone;
  // Int32: region keys exceed the Uint16 range of the decoded cells.
  const key = Int32Array.from(cells, v => {
    const area = zone.areas[v - 1];
    if (!area || (area.inside && area.id === zone.zone_id)) return 0;
    return area.inside ? area.id : 100000 + area.zone_id;
  });
  const dist = new Float32Array(w * h);
  for (let i = 0; i < w * h; i++) {
    const x = i % w, y = (i - x) / w, k = key[i];
    const edge = x === 0 || y === 0 || x === w - 1 || y === h - 1 ||
      key[i - 1] !== k || key[i + 1] !== k || key[i - w] !== k || key[i + w] !== k;
    dist[i] = edge ? 1 : Infinity;
  }
  const relax = (i, j, d) => { if (key[j] === key[i] && dist[j] + d < dist[i]) dist[i] = dist[j] + d; };
  for (let y = 1; y < h - 1; y++) for (let x = 1; x < w - 1; x++) {
    const i = y * w + x;
    relax(i, i - 1, 1); relax(i, i - w, 1); relax(i, i - w - 1, 1.4); relax(i, i - w + 1, 1.4);
  }
  for (let y = h - 2; y > 0; y--) for (let x = w - 2; x > 0; x--) {
    const i = y * w + x;
    relax(i, i + 1, 1); relax(i, i + w, 1); relax(i, i + w + 1, 1.4); relax(i, i + w - 1, 1.4);
  }
  const best = new Map();
  for (let i = 0; i < w * h; i++) {
    if (!key[i]) continue;
    const found = best.get(key[i]);
    if (!found || dist[i] > found.dist) best.set(key[i], { dist: dist[i], i });
  }
  const names = new Map();
  for (const area of zone.areas) {
    if (area.inside) names.set(area.id, { text: area.name, inside: true });
    else names.set(100000 + area.zone_id, { text: area.zone, inside: false });
  }
  return [...best].filter(([k, b]) => names.get(k).text && b.dist >= 1.5)
    .sort((a, b) => b[1].dist - a[1].dist)
    .map(([k, b]) => ({ ...names.get(k), u: (b.i % w + 0.5) / w, v: (Math.floor(b.i / w) + 0.5) / h }));
}

function paint(zone, cells) {
  const { columns: w, rows: h } = zone;
  const s = Math.max(1, Math.floor(1600 / w));
  const canvas = document.createElement("canvas");
  canvas.width = w * s; canvas.height = h * s;
  const ctx = canvas.getContext("2d");
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w;) {
      const v = cells[y * w + x];
      let end = x + 1;
      while (end < w && cells[y * w + end] === v) end++;
      ctx.fillStyle = fillFor(zone.areas[v - 1]);
      ctx.fillRect(x * s, y * s, (end - x) * s, s);
      x = end;
    }
  }
  const inside = v => !!zone.areas[v - 1]?.inside;
  const edge = (a, b) => a !== b && (inside(a) !== inside(b) ? 2 : 1);
  const line = Math.max(1, Math.round(s / 6));
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const v = cells[y * w + x];
    for (const [nx, ny] of [[x + 1, y], [x, y + 1]]) {
      if (nx >= w || ny >= h) continue;
      const kind = edge(v, cells[ny * w + nx]);
      if (!kind) continue;
      ctx.fillStyle = kind === 2 ? "#5c6657" : "#7d877455";
      const t = kind === 2 ? line * 2 : line;
      if (nx > x) ctx.fillRect(nx * s - t / 2, y * s, t, s);
      else ctx.fillRect(x * s, ny * s - t / 2, s, t);
    }
  }
  return canvas;
}

function loadImage(src) {
  return new Promise(resolve => {
    const image = new Image();
    image.onload = () => resolve(image);
    image.onerror = () => resolve(null);
    image.src = src;
  });
}

export class ZoneMap {
  constructor({ canvas, caption, status, toggle, note, cache = new Map(), span = FOLLOW_SPAN,
    overlay, focus, markerScale = 1, playerView = false, maxArtScale = 1.5 }) {
    Object.assign(this, {
      canvas, caption, status, toggle, note, cache, span, overlay, focus, markerScale, playerView, maxArtScale,
    });
    this.mode = "follow";
    this.frame = 0;
    toggle?.addEventListener("click", () => {
      this.mode = this.mode === "follow" ? "zone" : "follow";
      toggle.textContent = this.mode === "follow" ? "Whole zone" : "Follow";
      toggle.setAttribute("aria-pressed", String(this.mode === "zone"));
      this.draw();
    });
    new ResizeObserver(() => this.draw()).observe(canvas);
    this.clear();
  }

  clear() {
    this.guid = null; this.zone = null; this.key = null; this.character = null;
    this.trail = []; this.from = this.to = null;
  }

  zoneData(map, zoneId) {
    // In-flight requests are shared, so one-second polls never fetch a zone twice.
    const key = `${map}/${zoneId}`;
    if (!this.cache.has(key)) {
      if (this.cache.size >= 16) this.cache.delete(this.cache.keys().next().value);
      const request = fetch(`/api/zones/${key}`, { signal: AbortSignal.timeout(4000) }).then(async response => {
        if (response.status === 404) return null;
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const zone = await response.json();
        const art = zone.art && await loadImage(zone.art);
        // Client art is already labeled; the terrain diagram is the fallback.
        if (art) return { ...zone, image: art, labels: [] };
        const cells = decode(zone);
        return { ...zone, art: null, image: paint(zone, cells), labels: labels(zone, cells) };
      });
      request.catch(() => this.cache.delete(key));
      this.cache.set(key, request);
    }
    return this.cache.get(key);
  }

  async update(character) {
    if (character.guid !== this.guid) { this.clear(); this.guid = character.guid; }
    this.character = character;
    const location = character.location, position = character.position;
    if (!location?.zone_id || !position) {
      this.zone = null; this.key = null;
      this.show(location ? "No position reported." : "No zone map here: instance, sea, or unmapped terrain.");
      return;
    }
    const flags = character.explored_area_flags;
    if (this.playerView && !Array.isArray(flags)) {
      this.zone = this.key = null;
      this.show("Waiting for character exploration data.");
      return;
    }
    const zoneKey = `${character.map}/${location.zone_id}`;
    const key = this.playerView ? `${zoneKey}/${flags.join(",")}` : zoneKey;
    if (key !== this.key) {
      try {
        const zoneData = this.zoneData(character.map, location.zone_id);
        const playerArt = this.playerView
          ? loadImage(`/api/characters/${encodeURIComponent(character.guid)}/player-map`) : null;
        const [base, art] = await Promise.all([zoneData, playerArt]);
        const zone = this.playerView
          ? (base && art && { ...base, image: art, art: true, labels: [] }) : base;
        if (character !== this.character) return;
        this.zone = zone; this.key = key; this.trail = []; this.from = this.to = null;
      } catch (_) {
        if (character === this.character) this.show("Zone map unavailable; retrying…");
        return;
      }
    }
    if (!this.zone) {
      this.show(this.playerView ? "Player-view map art unavailable." : `No zone map for ${location.zone}.`);
      return;
    }
    this.move(position);
    this.show(null);
  }

  move(position) {
    const now = performance.now();
    const next = { x: position.x, y: position.y, o: position.o };
    const current = this.position(now);
    const jump = current ? Math.hypot(next.x - current.x, next.y - current.y) : Infinity;
    this.from = jump > TELEPORT ? next : current;
    this.to = next;
    this.start = now;
    if (jump > TELEPORT) this.trail = [];
    const last = this.trail.at(-1);
    if (!last || Math.hypot(last.x - next.x, last.y - next.y) > 1) this.trail.push(next);
    if (this.trail.length > TRAIL) this.trail.shift();
    this.draw();
  }

  position(now) {
    if (!this.to) return null;
    const t = Math.min(1, (now - this.start) / GLIDE_MS);
    const turn = Math.atan2(Math.sin(this.to.o - this.from.o), Math.cos(this.to.o - this.from.o));
    return {
      x: this.from.x + (this.to.x - this.from.x) * t,
      y: this.from.y + (this.to.y - this.from.y) * t,
      o: this.from.o + turn * t,
      done: t === 1,
    };
  }

  show(message) {
    this.status.hidden = !message;
    this.status.textContent = message || "";
    this.canvas.hidden = Boolean(message);
    if (this.toggle) this.toggle.hidden = Boolean(message);
    if (message) {
      this.caption.textContent = "";
      if (this.note) this.note.textContent = "";
    } else {
      if (this.note) {
        this.note.textContent = this.playerView
          ? "In-game map with the character’s discovered areas. Coordinates are zone percentages."
          : this.zone.art ? "Zone map art from your client. Coordinates are zone percentages."
          : "Zone map drawn from terrain area cells; buildings and caves may differ. Run scripts/server zone-art for the client's map art. Coordinates are zone percentages.";
      }
      this.draw();
    }
  }

  draw() {
    if (!this.frame) this.frame = requestAnimationFrame(() => { this.frame = 0; this.render(); });
  }

  render() {
    const zone = this.zone, at = this.position(performance.now());
    if (!zone || !at || this.canvas.hidden) return;
    const dpr = window.devicePixelRatio || 1;
    const cw = this.canvas.clientWidth, ch = this.canvas.clientHeight;
    if (!cw || !ch) return;
    if (this.canvas.width !== Math.round(cw * dpr)) this.canvas.width = Math.round(cw * dpr);
    if (this.canvas.height !== Math.round(ch * dpr)) this.canvas.height = Math.round(ch * dpr);
    const { left, right, top, bottom } = zone.bounds;
    const yards = left - right;
    // Screen pixels per map unit (u, v in 0..1 across the zone frame).
    const fit = Math.min(cw, ch * (left - right) / (top - bottom));
    const sharp = zone.art ? this.maxArtScale * zone.image.naturalWidth : Infinity;
    const focus = this.focus?.(at) || at;
    const span = focus.span ?? this.span;
    const across = this.mode === "follow" ? Math.max(fit, Math.min(sharp, cw * yards / span)) : fit;
    const ku = across, kv = across * (top - bottom) / yards;
    const u = (left - at.y) / yards, v = (top - at.x) / (top - bottom);
    let ox, oy;
    if (this.mode === "follow") {
      const focusU = (left - focus.y) / yards, focusV = (top - focus.x) / (top - bottom);
      ox = Math.min(0, Math.max(cw - ku, cw / 2 - focusU * ku));
      oy = Math.min(0, Math.max(ch - kv, ch / 2 - focusV * kv));
    } else { ox = (cw - ku) / 2; oy = (ch - kv) / 2; }
    const screen = p => [ox + (left - p.y) / yards * ku, oy + (top - p.x) / (top - bottom) * kv];

    const ctx = this.canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = "#cfdcdc";
    ctx.fillRect(0, 0, cw, ch);
    ctx.imageSmoothingEnabled = true;
    ctx.drawImage(zone.image, ox, oy, ku, kv);

    ctx.textAlign = "center"; ctx.textBaseline = "middle"; ctx.lineJoin = "round";
    const placed = [];
    const [cx, cy] = screen(at);
    placed.push([cx - 16, cy - 16, cx + 16, cy + 16]);
    for (const label of zone.labels) {
      ctx.font = label.inside ? "600 11px system-ui, sans-serif" : "italic 11px Georgia, serif";
      const lx = ox + label.u * ku, ly = oy + label.v * kv, half = ctx.measureText(label.text).width / 2 + 3;
      const box = [lx - half, ly - 8, lx + half, ly + 8];
      if (box[0] < 0 || box[2] > cw || box[1] < 0 || box[3] > ch) continue; // never clip a label
      if (placed.some(b => box[0] < b[2] && box[2] > b[0] && box[1] < b[3] && box[3] > b[1])) continue;
      placed.push(box);
      ctx.lineWidth = 3; ctx.strokeStyle = "#f7f5efd0"; ctx.strokeText(label.text, lx, ly);
      ctx.fillStyle = label.inside ? "#3d4a3c" : "#737a6c"; ctx.fillText(label.text, lx, ly);
    }
    this.overlay?.(ctx, screen, cw, ch);

    if (this.trail.length) {
      ctx.beginPath();
      for (const [i, p] of [...this.trail, at].entries()) ctx[i ? "lineTo" : "moveTo"](...screen(p));
      ctx.setLineDash([3, 4]); ctx.lineWidth = 2; ctx.strokeStyle = "#8a6a1fa0"; ctx.stroke(); ctx.setLineDash([]);
    }

    const stale = this.character?.stale;
    ctx.save();
    ctx.translate(cx, cy);
    ctx.scale(this.markerScale, this.markerScale);
    ctx.beginPath(); ctx.arc(0, 0, 15, 0, Math.PI * 2);
    ctx.lineWidth = 2; ctx.strokeStyle = "#ffffffb0"; ctx.stroke();
    ctx.rotate(-at.o); // facing 0 is north; angles grow toward west (counterclockwise)
    ctx.beginPath(); ctx.moveTo(0, -11); ctx.lineTo(7.5, 8); ctx.lineTo(0, 3.5); ctx.lineTo(-7.5, 8); ctx.closePath();
    ctx.shadowColor = "#000c"; ctx.shadowBlur = 5;
    ctx.fillStyle = stale ? "#a19e90" : "#ffd65c"; ctx.fill();
    ctx.shadowColor = "transparent";
    ctx.lineWidth = 2; ctx.strokeStyle = "#1d1608"; ctx.stroke();
    ctx.restore();

    const area = this.character.location;
    const percent = n => (Math.round(n * 1000) / 10).toFixed(1);
    this.caption.textContent = `${[area.zone, area.subzone].filter(Boolean).join(" · ")} · ${percent(u)}, ${percent(v)}`;
    const pos = this.character.position;
    this.canvas.title = `World ${pos.x.toFixed(1)}, ${pos.y.toFixed(1)}, ${pos.z.toFixed(1)} · map ${this.character.map}`;
    this.canvas.setAttribute("aria-label", `${this.character.name} in ${this.caption.textContent}`);
    if (!at.done) this.draw();
  }
}
