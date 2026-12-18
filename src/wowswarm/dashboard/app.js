import { WORLD, CONTINENTS, project, cluster, useClientArt } from "/map.js";
import { ZoneMap } from "/zonemap.js";

const $ = id => document.getElementById(id);
const show = value => value === null || value === undefined ? "—" : String(value);
let characters = [], selected = null, grouped = [], pendingDetail = false;
let inventorySignature = null, tooltipAnchor = null;
let inferenceSignature = null;
let viewerStatus = { configured: false, reachable: false };
let viewerPending = null, viewerError = null;
let activeTab = "character";
let scale = 1, offset = { x: 0, y: 0 }, fitted = false, dragging = null;
const zoneMap = new ZoneMap({ canvas: $("zone-map"), caption: $("zone-caption"), status: $("zone-status"), toggle: $("zone-toggle"), note: $("zone-note") });

const EQUIPMENT_LABELS = [
  "Head", "Neck", "Shoulders", "Shirt", "Chest", "Waist", "Legs", "Feet", "Wrists",
  "Hands", "Ring 1", "Ring 2", "Trinket 1", "Trinket 2", "Back", "Main hand",
  "Off hand", "Ranged", "Tabard",
];
const EQUIPMENT_COLUMNS = {
  left: [0, 1, 2, 3, 4, 5, 6, 7],
  right: [8, 9, 10, 11, 12, 13, 14, 18],
  bottom: [15, 16, 17],
};
const CLASS_COLORS = {
  warrior: "#c79c6e", paladin: "#f58cba", hunter: "#abd473", rogue: "#fff569",
  priest: "#f2f2f2", shaman: "#4b8ee8", mage: "#69ccf0", warlock: "#9482c9",
  druid: "#ff7d0a",
};
const TAB_NAMES = ["character", "bags", "location", "agent", "inference", "quests"];
const QUALITY_LABELS = {
  poor: "Poor", normal: "Common", uncommon: "Uncommon", rare: "Rare", epic: "Epic",
  legendary: "Legendary", artifact: "Artifact",
};
const ITEM_ICON_PATHS = {
  consumable: ["M9 3h6v3l-1 2v7a2 2 0 0 1-2 2h-.2a2 2 0 0 1-2-2v-7L9 6z", "M9 12h6"],
  bag: ["M7 8h10l2 5-2 6H7l-2-6z", "M9 8V6a3 3 0 0 1 6 0v2"],
  weapon: ["M4 20l1-4L16 5l3-2 2 2-2 3L9 19z", "M14 6l4 4", "M4 20l3-1"],
  armor: ["M12 2l8 3v6c0 5-3.5 8.5-8 11-4.5-2.5-8-6-8-11V5z", "M12 5v14"],
  gem: ["M7 4h10l4 5-9 11L3 9z", "M3 9h18", "M9 4l3 16 3-16"],
  recipe: ["M5 4h12a2 2 0 0 1 2 2v14H7a2 2 0 0 1-2-2z", "M5 17h14", "M9 8h6"],
  quest: ["M6 3h12v18H6z", "M9 8h6", "M9 12h6", "M9 16h4"],
  key: ["M8 12a3 3 0 1 1 0-6 3 3 0 0 1 0 6z", "M10.5 10.5L20 20", "M17 17l2-2", "M15 15l2-2"],
  trade: ["M5 19c1-8 6-13 14-14-1 8-6 13-14 14z", "M5 19l7-7"],
  misc: ["M12 3l8 4.5v9L12 21l-8-4.5v-9z", "M4 7.5l8 4.5 8-4.5", "M12 12v9"],
};

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}
function matches(character, query) {
  return [character.name, character.class, character.race, character.location?.zone,
    character.location?.subzone, character.guid].filter(Boolean).join(" ").toLowerCase().includes(query.toLowerCase());
}
function resultList(target, list, query) {
  const matchesList = list.filter(character => matches(character, query));
  const fragment = document.createDocumentFragment();
  for (const character of matchesList.slice(0, 40)) {
    const button = node("button", undefined, "character");
    button.type = "button";
    const title = node("div", undefined, "row");
    title.append(node("strong", character.name), node("span", character.stale ? "Stale" : `Lvl ${show(character.level)}`, character.stale ? "badge stale" : "badge"));
    button.append(title, node("small", `${character.race} ${character.class} · ${character.location?.zone || `Map ${show(character.map)}`}`));
    button.addEventListener("click", () => select(character));
    fragment.append(button);
  }
  if (!matchesList.length) fragment.append(node("p", "No matching characters.", "hint"));
  if (matchesList.length > 40) fragment.append(node("p", `${matchesList.length} matches · refine your search to see more`, "hint"));
  target.replaceChildren(fragment);
}
function search() {
  const query = $("search").value.trim();
  $("roster").hidden = !query && document.activeElement !== $("search");
  if (!$("roster").hidden) resultList($("roster"), characters, query);
}
function renderGroup() {
  grouped = grouped.map(c => characters.find(current => current.guid === c.guid)).filter(Boolean);
  if (!grouped.length) { $("group").hidden = true; return; }
  $("group-title").textContent = `${grouped.length} characters nearby`;
  resultList($("group-roster"), grouped, $("group-search").value);
}
function select(character) {
  selected = character.guid;
  viewerError = null;
  inventorySignature = null;
  hideItemTooltip();
  $("inspector").hidden = false;
  $("detail").replaceChildren(node("h2", character.name), node("p", "Loading observations…", "hint"));
  $("tab-character").replaceChildren();
  $("inventory-panel").replaceChildren();
  $("inventory-panel").hidden = true;
  $("inference-panel").replaceChildren();
  $("inference-panel").hidden = true;
  $("quests").replaceChildren();
  $("agent-panel").hidden = true;
  $("agent-panel").replaceChildren();
  $("tab-button-agent").hidden = true;
  $("tab-button-inference").hidden = true;
  if (activeTab === "agent" || activeTab === "inference") activeTab = "character";
  inferenceSignature = null;
  setTab(activeTab, { interactive: false });
  zoneMap.clear();
  zoneMap.show("Loading zone map…");
  $("search").value = "";
  $("roster").hidden = true;
  $("group").hidden = true;
  const point = project(character);
  requestAnimationFrame(() => {
    if (point) {
      scale = Math.max(scale, fitScale() * 2.5);
      offset = { x: $("viewport").clientWidth / 2 - point.x * scale, y: $("viewport").clientHeight / 2 - point.y * scale };
    }
    renderMap();
  });
  refreshDetail();
}
function deselect() {
  selected = null;
  inventorySignature = null;
  hideItemTooltip();
  $("inspector").hidden = true;
  $("detail").replaceChildren();
  $("tab-character").replaceChildren();
  $("inventory-panel").replaceChildren();
  $("inventory-panel").hidden = true;
  $("inference-panel").replaceChildren();
  $("inference-panel").hidden = true;
  inferenceSignature = null;
  $("quests").replaceChildren();
  $("agent-panel").replaceChildren();
  $("agent-panel").hidden = true;
  zoneMap.clear();
  renderMap();
}
function fitScale() { return Math.min($("viewport").clientWidth / WORLD.width, $("viewport").clientHeight / WORLD.height) * 0.94; }
function reset() {
  scale = fitScale();
  offset = { x: ($("viewport").clientWidth - WORLD.width * scale) / 2, y: ($("viewport").clientHeight - WORLD.height * scale) / 2 };
  fitted = true;
  renderMap();
}
function zoom(factor, x = $("viewport").clientWidth / 2, y = $("viewport").clientHeight / 2) {
  const next = Math.min(fitScale() * 8, Math.max(fitScale() * 0.7, scale * factor));
  offset = { x: x - (x - offset.x) * next / scale, y: y - (y - offset.y) * next / scale };
  scale = next;
  renderMap();
}
function renderMap() {
  $("stage").style.transform = `translate(${offset.x}px, ${offset.y}px) scale(${scale})`;
  const points = [], width = $("viewport").clientWidth, height = $("viewport").clientHeight;
  let unmapped = 0;
  for (const character of characters) {
    const point = project(character);
    if (!point) { unmapped++; continue; }
    const x = point.x * scale + offset.x, y = point.y * scale + offset.y;
    if (x >= -20 && y >= -20 && x <= width + 20 && y <= height + 20) points.push({ x, y, character });
  }
  const fragment = document.createDocumentFragment();
  for (const group of cluster(points)) {
    const multiple = group.members.length > 1;
    const chosen = group.members.some(c => c.guid === selected);
    const stale = group.members.every(c => c.stale);
    const button = node("button", multiple ? String(group.members.length) : "", `pin${multiple ? " stack" : ""}${chosen ? " selected" : ""}${stale ? " stale" : ""}`);
    button.type = "button";
    button.style.left = `${group.x}px`;
    button.style.top = `${group.y}px`;
    const label = multiple ? `${group.members.length} characters near ${group.members[0].location?.zone || group.members[0].name}` : group.members[0].name;
    button.title = label;
    button.setAttribute("aria-label", label);
    button.setAttribute("aria-pressed", String(chosen));
    button.addEventListener("click", () => {
      if (!multiple) select(group.members[0]);
      else {
        grouped = group.members;
        $("group-search").value = "";
        $("group").hidden = false;
        renderGroup();
        $("group-search").focus();
      }
    });
    fragment.append(button);
  }
  $("pins").replaceChildren(fragment);
  $("count").textContent = `${characters.filter(c => !c.stale).length} reporting · ${characters.length} observed`;
  $("unmapped").textContent = unmapped ? `· ${unmapped} off-map (use search)` : "";
  $("map-empty").hidden = characters.length > 0;
}
function drawContinents() {
  const fragment = document.createDocumentFragment();
  for (const continent of CONTINENTS) {
    const image = node("img");
    image.src = continent.image;
    image.alt = "";
    image.draggable = false;
    Object.assign(image.style, { left: `${continent.x}px`, top: `${continent.y}px`, width: `${continent.width}px`, height: `${continent.height}px` });
    fragment.append(image);
    if (WORLD.clientArt) continue; // the client's maps are already titled
    const label = node("span", continent.name, "continent-label");
    Object.assign(label.style, { left: `${continent.x}px`, top: `${continent.y - 45}px`, width: `${continent.width}px` });
    fragment.append(label);
  }
  $("stage").replaceChildren(fragment);
  Object.assign($("stage").style, { width: `${WORLD.width}px`, height: `${WORLD.height}px` });
  $("viewport").classList.toggle("client-art", WORLD.clientArt);
  if (WORLD.clientArt) {
    $("map-source").textContent = "Client maps · Pins use the game's map frames";
    $("map-credit").textContent = "Maps from your own game client · not distributed";
  }
}
async function loadMaps() {
  // Without extracted client art (or the dashboard), keep the bundled fan maps.
  try { if (useClientArt(await get("/api/continents"))) { drawContinents(); reset(); } } catch (_) {}
}

function feedItem(event) {
  const item = node("article", undefined, "feed-item");
  const meta = node("div", undefined, "feed-meta");
  const time = new Date(event.received_at * 1000).toLocaleTimeString([], {
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  meta.append(node("strong", event.name), node("time", time), node("span", event.kind, "feed-kind"));
  item.append(meta, node("p", event.text));
  return item;
}

function reasoningItem(entry) {
  const item = node("article", undefined, "reasoning-entry");
  const meta = node("div", undefined, "reasoning-meta");
  const time = entry.t
    ? new Date(entry.t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })
    : "";
  meta.append(node("strong", `Turn ${entry.turn}`), node("time", time));
  if (entry.model_turns) meta.append(node("span", `${entry.model_turns} model calls`, "journal-tag"));
  if (entry.memory_updates) {
    meta.append(node("span", `${entry.memory_updates} ${entry.memory_updates === 1 ? "memory" : "memories"}`, "journal-tag"));
  }
  if (entry.strategy_updated) meta.append(node("span", "strategy revised", "journal-tag"));
  if (entry.duration_seconds) meta.append(node("span", `${entry.duration_seconds.toFixed(1)}s`, "journal-tag"));
  item.append(meta, node("p", entry.summary || "Long-term reasoning completed.", "reasoning-summary"));
  if (entry.diagnosis) {
    const field = node("div", undefined, "reasoning-field");
    field.append(node("small", "DIAGNOSIS"), node("p", entry.diagnosis));
    item.append(field);
  }
  if (entry.next_test) {
    const field = node("div", undefined, "reasoning-field next");
    field.append(node("small", "NEXT TEST"), node("p", entry.next_test));
    item.append(field);
  }
  return item;
}

function agentActivity(agent, history, name, stale) {
  const fragment = document.createDocumentFragment();
  const heading = node("div", undefined, "section-heading");
  heading.append(node("h3", "Agent activity"), node("span", agent.phase.replace("_", " "), "badge"));
  fragment.append(
    node("span", "AGENT DECISION", "eyebrow"),
    heading,
    node("p", agent.goal, "agent-goal"),
  );
  const reasoning = agent.reasoning || [];
  const reasoningJournal = node("section", undefined, "reasoning-journal");
  const reasoningHeading = node("div", undefined, "row");
  reasoningHeading.append(
    node("h4", "Long-term reasoning"),
    node("span", `${reasoning.length} ${reasoning.length === 1 ? "turn" : "turns"}`, "badge"),
  );
  const reasoningLog = node("div", undefined, "selected-reasoning");
  reasoningLog.id = "selected-reasoning";
  reasoningLog.setAttribute("role", "log");
  reasoningLog.setAttribute("aria-label", `${name} long-term reasoning journal`);
  for (const entry of reasoning) reasoningLog.append(reasoningItem(entry));
  if (!reasoning.length) {
    reasoningLog.append(
      node(
        "p",
        agent.phase === "long_term_reasoning"
          ? "Long-term reasoning turn in progress…"
          : "No completed long-term reasoning turns yet.",
        "hint",
      ),
    );
  } else if (agent.phase === "long_term_reasoning") {
    reasoningLog.append(node("p", "Another long-term reasoning turn is in progress…", "hint"));
  }
  reasoningJournal.append(reasoningHeading, reasoningLog);
  fragment.append(reasoningJournal);
  if (agent.policy_preview) {
    const previous = $("policy-preview");
    const preview = node("details", undefined, "policy-preview");
    preview.id = "policy-preview";
    preview.dataset.turn = agent.turn;
    const label = agent.phase === "running_policy" && !stale ? "Running policy" : "Last policy";
    preview.append(node("summary", label));
    const source = node("pre", undefined, "activity-result");
    source.append(node("code", agent.policy_preview.source));
    preview.append(source);
    if (agent.policy_preview.truncated)
      preview.append(node("p", "Source preview truncated.", "hint"));
    if (previous?.dataset.turn === preview.dataset.turn) preview.open = previous.open;
    fragment.append(preview);
  }
  if (history.length) {
    const feedHeading = node("div", undefined, "row");
    feedHeading.append(node("h4", "Agent feed"), node("span", `${history.length} events`, "badge"));
    const feed = node("div", undefined, "selected-feed");
    feed.id = "selected-agent-feed";
    feed.setAttribute("role", "log");
    feed.setAttribute("aria-label", `${name} activity history`);
    for (const event of history) feed.append(feedItem(event));
    fragment.append(feedHeading, feed);
  }
  const strategy = agent.strategy;
  if (strategy.intent || strategy.plan.length || strategy.expectation) {
    const current = node("div", undefined, "activity-block");
    current.append(node("h4", "Current plan"));
    if (strategy.intent) current.append(node("p", strategy.intent));
    if (strategy.plan.length) {
      const list = node("ol", undefined, "plan-list");
      for (const step of strategy.plan) list.append(node("li", step));
      current.append(list);
    }
    if (strategy.expectation)
      current.append(node("small", `Expecting: ${strategy.expectation}`, "hint"));
    fragment.append(current);
  }
  if (agent.decision) {
    const action = agent.decision.skill
      ? `${agent.decision.action} · ${agent.decision.skill}`
      : agent.decision.action;
    fragment.append(node("p", `Latest decision: ${action}`, "hint"));
    if (agent.decision.summary)
      fragment.append(node("p", agent.decision.summary, "activity-block"));
  }
  if (agent.last_report) {
    const report = agent.last_report;
    const block = node("div", undefined, "activity-block");
    const title = node("div", undefined, "row");
    title.append(
      node("h4", "Last policy report"),
      node("span", `${report.reason} · ${report.duration.toFixed(2)}s`, "badge"),
    );
    block.append(title);
    if (report.detail) block.append(node("p", report.detail));
    if (report.result) block.append(node("pre", report.result, "activity-result"));
    if (report.logs.length) {
      block.append(node("h4", "Policy logs"));
      for (const line of report.logs) block.append(node("pre", line, "activity-result"));
    }
    for (const failure of report.failed_actions)
      block.append(node("p", `${failure.action}: ${failure.reason}`, "error"));
    fragment.append(block);
  }
  return fragment;
}

function fallbackIcon(category) {
  const value = (category || "").toLowerCase();
  let kind = "misc";
  if (value.includes("consumable")) kind = "consumable";
  else if (value.includes("bag") || value.includes("quiver")) kind = "bag";
  else if (value.includes("weapon") || value.includes("projectile")) kind = "weapon";
  else if (value.includes("armor") || value.includes("shield")) kind = "armor";
  else if (value.includes("gem")) kind = "gem";
  else if (value.includes("recipe") || value.includes("book")) kind = "recipe";
  else if (value.includes("quest")) kind = "quest";
  else if (value.includes("key")) kind = "key";
  else if (value.includes("reagent") || value.includes("trade")) kind = "trade";
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "item-fallback");
  svg.setAttribute("aria-hidden", "true");
  for (const pathData of ITEM_ICON_PATHS[kind]) {
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", pathData);
    svg.append(path);
  }
  return svg;
}

function itemIcon(metadata) {
  const displayId = Number(metadata?.display_id) || 0;
  if (displayId > 0) {
    const image = node("img", undefined, "item-icon");
    image.alt = "";
    image.draggable = false;
    image.addEventListener("error", () => image.replaceWith(fallbackIcon(metadata.category)), { once: true });
    image.src = `/api/item-icons/${displayId}`;
    return image;
  }
  return fallbackIcon(metadata?.category);
}

function hideItemTooltip() {
  const tooltip = $("item-tooltip");
  if (tooltip.hidden) return;
  tooltip.hidden = true;
  tooltipAnchor = null;
}

function positionItemTooltip(anchor) {
  const tooltip = $("item-tooltip");
  const point = anchor.getBoundingClientRect();
  const box = tooltip.getBoundingClientRect();
  let left = point.right + 10;
  if (left + box.width > window.innerWidth - 8) left = point.left - box.width - 10;
  left = Math.max(8, Math.min(left, window.innerWidth - box.width - 8));
  let top = point.top + point.height / 2 - box.height / 2;
  top = Math.max(8, Math.min(top, window.innerHeight - box.height - 8));
  tooltip.style.left = `${left}px`;
  tooltip.style.top = `${top}px`;
}

function showItemTooltip(anchor, item, metadata, slotName) {
  const tooltip = $("item-tooltip");
  const quality = QUALITY_LABELS[metadata.quality] ? metadata.quality : "unknown";
  const name = metadata.name || `Item #${item.entry}`;
  const category = metadata.category || "";
  const subtype = metadata.subtype && metadata.subtype !== category ? metadata.subtype : "";
  const kind = [category, subtype].filter(Boolean).join(" · ") || "Item details pending";
  tooltip.className = `item-tooltip quality-${quality}`;
  tooltip.replaceChildren(node("strong", name, "tooltip-name"), node("div", kind, "tooltip-type"));
  tooltip.append(node("div", `${QUALITY_LABELS[quality] || "Unknown"} quality`, "tooltip-quality"));
  const facts = node("dl", undefined, "tooltip-facts");
  const fact = (label, value) => {
    const row = node("div", undefined, "tooltip-fact");
    row.append(node("dt", label), node("dd", value));
    facts.append(row);
  };
  fact("Slot", slotName);
  if (item.count > 1) fact("Quantity", item.count);
  if (metadata.item_level > 0) fact("Item level", metadata.item_level);
  if (metadata.required_level > 0) fact("Required level", metadata.required_level);
  fact("Item ID", item.entry);
  tooltip.append(facts);
  tooltip.hidden = false;
  tooltipAnchor = anchor;
  positionItemTooltip(anchor);
}

function bindItemTooltip(slot, item, metadata, slotName) {
  const open = () => showItemTooltip(slot, item, metadata, slotName);
  slot.addEventListener("pointerenter", open);
  slot.addEventListener("pointerleave", hideItemTooltip);
  slot.addEventListener("focus", open);
  slot.addEventListener("blur", hideItemTooltip);
}

function emptySlot(slotName, placeholder = "") {
  const slot = node("div", undefined, "item-slot empty");
  slot.title = `${slotName} (empty)`;
  if (placeholder) {
    slot.setAttribute("role", "img");
    slot.setAttribute("aria-label", `${slotName} (empty)`);
    slot.append(node("span", placeholder, "slot-placeholder"));
  } else {
    slot.setAttribute("aria-hidden", "true");
  }
  return slot;
}

function occupiedSlot(item, metadata, slotName) {
  const quality = QUALITY_LABELS[metadata.quality] ? metadata.quality : "unknown";
  const name = metadata.name || `Item #${item.entry}`;
  const category = metadata.category || "item";
  const slot = node("button", undefined, `item-slot occupied quality-${quality}`);
  slot.type = "button";
  slot.setAttribute(
    "aria-label",
    `${name}, ${category}, ${item.count > 1 ? `quantity ${item.count}, ` : ""}${slotName}`,
  );
  slot.append(itemIcon(metadata));
  if (item.count > 1) slot.append(node("span", String(item.count), "item-count"));
  bindItemTooltip(slot, item, metadata, slotName);
  return slot;
}

function slotGrid(slots, items, names, className, placeholders = false) {
  const grid = node("div", undefined, `slot-grid ${className}`);
  slots.forEach((item, index) => {
    const name = names[index] || `Slot ${index + 1}`;
    grid.append(
      item
        ? occupiedSlot(item, items[String(item.entry)] || {}, name)
        : emptySlot(name, placeholders ? names[index] : ""),
    );
  });
  return grid;
}

function inventoryGroup(title, slots, items, names, className, placeholders = false) {
  const group = node("section", undefined, "inventory-group");
  const heading = node("div", undefined, "row inventory-group-heading");
  heading.append(
    node("h4", title),
    node("span", `${slots.filter(Boolean).length} / ${slots.length}`, "inventory-count"),
  );
  group.append(heading, slotGrid(slots, items, names, className, placeholders));
  return group;
}

function characterMetrics(character) {
  const metrics = node("div", undefined, "metrics");
  const stats = character.stats || {};
  for (const [label, value] of [
    ["Health", `${show(stats.health)} / ${show(stats.max_health)}`],
    [
      "Mana / Rage / Energy",
      `${show(stats.mana)} / ${show(stats.rage)} / ${show(stats.energy)}`,
    ],
    ["Experience", `${show(character.xp)} / ${show(character.next_level_xp)}`],
    ["Active quests", character.quests.length],
  ]) {
    const metric = node("div", undefined, "metric");
    metric.append(node("small", label), node("strong", show(value)));
    metrics.append(metric);
  }
  return metrics;
}

function characterFigure(character) {
  const figure = node("div", undefined, "character-figure");
  figure.style.setProperty(
    "--class-color",
    CLASS_COLORS[String(character.class || "").toLowerCase()] || "#a8d6ad",
  );
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 120 220");
  svg.setAttribute("class", "character-silhouette");
  svg.setAttribute("aria-hidden", "true");
  const body = "M43 48 Q60 39 77 48 L89 66 L86 104 L78 103 L76 77 L74 112 L86 196 L68 198 L60 146 L52 198 L34 196 L46 112 L44 77 L42 103 L34 104 L31 66 Z";
  const add = (tag, attributes) => {
    const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
    svg.append(element);
  };
  add("circle", { cx: 60, cy: 27, r: 15, class: "figure-fill" });
  add("path", { d: body, class: "figure-fill" });
  add("circle", { cx: 60, cy: 27, r: 15, class: "figure-line" });
  add("path", { d: body, class: "figure-line" });
  add("path", { d: "M46 25 Q60 11 74 25", class: "figure-line" });
  add("path", { d: "M34 62 Q47 45 60 45 Q73 45 86 62", class: "figure-line" });
  add("path", { d: "M45 116 Q60 122 75 116", class: "figure-line" });
  const copy = node("div", undefined, "character-figure-copy");
  copy.append(
    node("span", `Level ${show(character.level)}`, "character-level"),
    node("strong", String(character.class || "").replace(/^./, value => value.toUpperCase()), "character-class"),
    node("small", String(character.race || "").replace(/^./, value => value.toUpperCase()), "character-race"),
  );
  figure.append(svg, copy);
  return figure;
}

function renderCharacterPane(character) {
  const panel = $("tab-character");
  const inventory = character.inventory;
  const items = inventory?.items || {};
  const equipment = Array.from(
    { length: EQUIPMENT_LABELS.length },
    (_, index) => inventory?.equipment?.[index] || null,
  );
  const equipped = equipment.filter(Boolean).length;
  const sheet = node("article", undefined, "character-sheet");
  const heading = node("div", undefined, "row character-sheet-heading");
  heading.append(
    node("h3", "Gear"),
    node(
      "span",
      inventory ? `${equipped} / ${EQUIPMENT_LABELS.length} equipped` : "Unavailable",
      inventory ? "badge" : "badge stale",
    ),
  );
  const gearSlot = index => {
    const item = equipment[index], name = EQUIPMENT_LABELS[index];
    return item ? occupiedSlot(item, items[String(item.entry)] || {}, name) : emptySlot(name, name);
  };
  const left = node("div", undefined, "gear-column gear-left");
  for (const index of EQUIPMENT_COLUMNS.left) left.append(gearSlot(index));
  const right = node("div", undefined, "gear-column gear-right");
  for (const index of EQUIPMENT_COLUMNS.right) right.append(gearSlot(index));
  const layout = node("div", undefined, "character-layout");
  layout.append(left, characterFigure(character), right);
  const bottom = node("div", undefined, "gear-row gear-bottom");
  for (const index of EQUIPMENT_COLUMNS.bottom) bottom.append(gearSlot(index));
  sheet.append(
    heading,
    layout,
    bottom,
    node(
      "p",
      inventory
        ? "Gear comes from the client's observed equipment slots. Hover or focus an item for details."
        : "Gear appears after this client restarts and sends a new observation.",
      "hint",
    ),
  );
  panel.replaceChildren(characterMetrics(character), sheet);
}

function setTab(name, { interactive = true } = {}) {
  const requested = $(`tab-button-${name}`);
  const next = TAB_NAMES.includes(name) && requested && !requested.hidden ? name : "character";
  const changed = activeTab !== next;
  activeTab = next;
  for (const tab of TAB_NAMES) {
    const button = $(`tab-button-${tab}`), panel = $(`tab-${tab}`);
    const selected = tab === activeTab;
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
    panel.hidden = !selected;
  }
  if (interactive && changed) hideItemTooltip();
  if (activeTab === "location") requestAnimationFrame(() => zoneMap.draw());
  if (activeTab === "inference" && (interactive || changed)) {
    requestAnimationFrame(() => {
      const stream = document.getElementById("inference-stream");
      if (stream) stream.scrollTop = stream.scrollHeight;
    });
  }
}

function setupTabs() {
  const buttons = [...document.querySelectorAll(".inspector-tab")];
  for (const button of buttons) {
    button.addEventListener("click", () => setTab(button.dataset.tab));
    button.addEventListener("keydown", event => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const visible = buttons.filter(item => !item.hidden);
      const index = visible.indexOf(button);
      let next = index;
      if (event.key === "Home") next = 0;
      else if (event.key === "End") next = visible.length - 1;
      else if (event.key === "ArrowLeft") next = (index - 1 + visible.length) % visible.length;
      else if (event.key === "ArrowRight") next = (index + 1) % visible.length;
      if (!visible[next]) return;
      visible[next].focus();
      setTab(visible[next].dataset.tab);
    });
  }
}

function renderInventory(character) {
  const panel = $("inventory-panel");
  const inventory = character.inventory;
  if (!inventory) {
    if (inventorySignature !== "missing") {
      hideItemTooltip();
      const fragment = document.createDocumentFragment();
      const heading = node("div", undefined, "row");
      heading.append(node("h3", "Bags"), node("span", "Unavailable", "badge stale"));
      fragment.append(
        heading,
        node("p", "Inventory slots appear after this client restarts and sends a new observation.", "hint"),
      );
      panel.replaceChildren(fragment);
      inventorySignature = "missing";
    }
    panel.hidden = false;
    return;
  }
  const signature = JSON.stringify(inventory);
  if (signature === inventorySignature) return;
  hideItemTooltip();
  inventorySignature = signature;

  const items = inventory.items || {};
  const bags = Array.isArray(inventory.bags) ? inventory.bags : [];
  const bagSlots = bags.flatMap(bag => bag.slots || []);
  const used = bagSlots.filter(Boolean).length;
  const fragment = document.createDocumentFragment();
  const heading = node("div", undefined, "row");
  heading.append(
    node("h3", "Bags"),
    node("span", `${used} / ${bagSlots.length} bag slots`, "badge"),
  );
  fragment.append(heading);
  for (const bag of bags) {
    const slots = Array.isArray(bag.slots) ? bag.slots : [];
    const names = slots.map((_, index) => `${bag.name} · slot ${index + 1}`);
    const group = inventoryGroup(bag.name, slots, items, names, "bag-grid");
    const bagEntry = Number(bag.bag_entry) || 0;
    if (bagEntry && items[String(bagEntry)]) {
      const title = group.querySelector("h4");
      const icon = node("span", undefined, "bag-icon");
      icon.append(itemIcon(items[String(bagEntry)]));
      icon.setAttribute("aria-hidden", "true");
      title.prepend(icon);
    }
    fragment.append(group);
  }
  fragment.append(
    node(
      "p",
      "Shows only slots and item metadata observed by this client. Hover or focus a slot for details.",
      "hint",
    ),
  );
  panel.replaceChildren(fragment);
  panel.hidden = false;
}

function questText(value, character) {
  const titleCase = text => String(text || "").replace(/^./, letter => letter.toUpperCase());
  return String(value || "")
    .replace(/\$[Nn]/g, character.name || "")
    .replace(/\$[Cc]/g, titleCase(character.class))
    .replace(/\$[Rr]/g, titleCase(character.race))
    .replace(/\$[Bb]/g, "\n");
}

function questProgressRows(quest) {
  const objectives = Array.isArray(quest.objectives) ? quest.objectives : [];
  const counts = Array.isArray(quest.counts) ? quest.counts : [];
  const lines = Array.isArray(quest.objective_lines) ? quest.objective_lines : [];
  const rows = [];
  objectives.forEach((objective, index) => {
    if (!objective || typeof objective !== "object") return;
    const required = Math.max(
      Number(objective.kill_count) || 0,
      Number(objective.required_item_count) || 0,
    );
    if (!required) return;
    const current = Math.max(0, Number(counts[index]) || 0);
    const explicit = typeof lines[index] === "string" ? lines[index].trim() : "";
    const name = typeof objective.label === "string" ? objective.label.trim() : "";
    let label = explicit;
    if (!label) {
      if (objective.creature_id)
        label = name ? `Defeat ${name}` : `Defeat creature #${objective.creature_id}`;
      else if (objective.required_item_id)
        label = name ? `Collect ${name}` : `Collect item #${objective.required_item_id}`;
      else label = `Objective ${index + 1}`;
    }
    rows.push({ label, current, required, complete: current >= required });
  });
  return rows;
}

function inferenceKindLabel(kind) {
  if (kind === "decision") return "Decision";
  if (kind === "long_term_reasoning") return "Long-term reasoning";
  return "Inference";
}

function inferenceDuration(seconds) {
  return `${Math.max(0, Number(seconds) || 0).toFixed(2)}s`;
}

function renderInference(character) {
  const panel = $("inference-panel");
  const data = character.inference;
  if (!data) {
    panel.replaceChildren();
    panel.hidden = true;
    inferenceSignature = null;
    return;
  }
  const signature = JSON.stringify(data);
  if (signature === inferenceSignature) return;
  const oldStream = document.getElementById("inference-stream");
  const followStream = !oldStream || oldStream.scrollHeight - oldStream.scrollTop - oldStream.clientHeight < 24;
  const oldScroll = oldStream ? oldStream.scrollTop : 0;
  inferenceSignature = signature;

  const active = data.active && typeof data.active === "object" ? data.active : null;
  const recent = Array.isArray(data.recent) ? [...data.recent].reverse() : [];
  const fragment = document.createDocumentFragment();
  const heading = node("div", undefined, "row");
  heading.append(
    node("h3", "Inference stream"),
    node("span", active ? "LIVE" : "IDLE", `badge${active ? " inference-live" : ""}`),
  );
  fragment.append(heading);

  if (active) {
    const card = node("div", undefined, "inference-active");
    const meta = node("div", undefined, "inference-meta");
    meta.append(
      node("strong", inferenceKindLabel(active.kind), "inference-kind"),
      node("span", active.model || "Unknown model"),
      node("span", inferenceDuration(active.duration_seconds)),
    );
    const stream = node("pre", active.text || "Waiting for the first token…", "inference-stream");
    if (!active.text) stream.classList.add("waiting");
    stream.id = "inference-stream";
    card.append(meta, stream);
    fragment.append(card);
  } else {
    fragment.append(node("p", "No inference call active. The next model turn will stream here.", "hint"));
  }

  if (recent.length) {
    const history = node("section", undefined, "inference-history");
    const historyHeading = node("div", undefined, "row");
    historyHeading.append(node("h4", "Recent generations"), node("span", `${recent.length} calls`, "badge"));
    history.append(historyHeading);
    for (const entry of recent) {
      const details = node("details", undefined, "inference-history-item");
      const summary = node("summary");
      const summaryMeta = node("div", undefined, "inference-summary-meta");
      summaryMeta.append(
        node("strong", inferenceKindLabel(entry.kind), "inference-kind"),
        node("span", entry.model || "Unknown model"),
        node("span", inferenceDuration(entry.duration_seconds)),
      );
      if (entry.completion_tokens) {
        let tokens = `${entry.completion_tokens} out`;
        if (entry.prompt_tokens) tokens += ` · ${entry.prompt_tokens} in`;
        summaryMeta.append(node("span", tokens));
      }
      summaryMeta.append(
        node(
          "span",
          entry.status === "error" ? "ERROR" : "DONE",
          `inference-state ${entry.status === "error" ? "error" : "done"}`,
        ),
      );
      summary.append(summaryMeta);
      details.append(
        summary,
        node(
          "pre",
          entry.error ? `Error: ${entry.error}` : entry.text || "(empty response)",
          `inference-history-text${entry.error ? " error" : ""}`,
        ),
      );
      history.append(details);
    }
    fragment.append(history);
  }
  panel.replaceChildren(fragment);
  panel.hidden = false;
  const stream = document.getElementById("inference-stream");
  if (stream) stream.scrollTop = followStream ? stream.scrollHeight : oldScroll;
}

function viewerMatches(character) {
  return Boolean(
    viewerStatus.reachable
    && viewerStatus.agent
    && viewerStatus.agent.toLowerCase() === character.name.toLowerCase(),
  );
}

function watchButton(character) {
  const matching = viewerMatches(character);
  const pending = viewerPending === character.guid;
  const busy = matching
    && ["queued", "attaching", "waiting_for_viewer"].includes(viewerStatus.status);
  const attached = matching && viewerStatus.status === "attached";
  const unavailable = !viewerStatus.reachable;
  let label = "Watch in WoW";
  if (character.stale) label = "Agent offline";
  else if (pending) label = "Requesting…";
  else if (attached) label = "Watching";
  else if (busy) label = viewerStatus.status === "waiting_for_viewer" ? "Waiting for WoW" : "Attaching…";
  else if (unavailable) label = "Viewer offline";
  const button = node("button", label, `watch-button${attached ? " active" : ""}`);
  button.type = "button";
  button.disabled = Boolean(character.stale) || pending || busy || unavailable;
  button.title = character.stale
    ? "The character is not currently reporting"
    : unavailable
      ? "The viewer bridge is not reachable"
      : attached
        ? "The graphical viewer is attached to this character"
        : "Attach the graphical GM viewer to this character";
  button.addEventListener("click", () => requestWatch(character));
  return button;
}

async function refreshViewerStatus() {
  try {
    viewerStatus = await get("/api/viewer", 3000);
  } catch (_) {
    viewerStatus = { configured: false, reachable: false };
  }
}

async function requestWatch(character) {
  viewerPending = character.guid;
  viewerError = null;
  if (selected === character.guid) refreshDetail();
  try {
    const response = await fetch("/api/viewer/attach", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ guid: character.guid }),
      signal: AbortSignal.timeout(3000),
    });
    if (!response.ok) {
      let detail = `HTTP ${response.status}`;
      try {
        const payload = await response.json();
        if (payload.error) detail = payload.error;
      } catch (_) {}
      throw new Error(detail);
    }
    await refreshViewerStatus();
  } catch (error) {
    viewerError = error.message || "Could not contact the viewer.";
  } finally {
    viewerPending = null;
    if (selected === character.guid) refreshDetail();
  }
}

function detail(character) {
  const oldFeed = document.getElementById("selected-agent-feed");
  const followFeed = !oldFeed || oldFeed.scrollHeight - oldFeed.scrollTop - oldFeed.clientHeight < 24;
  const oldScroll = oldFeed ? oldFeed.scrollTop : 0;
  const oldReasoning = document.getElementById("selected-reasoning");
  const followReasoning = !oldReasoning || oldReasoning.scrollHeight - oldReasoning.scrollTop - oldReasoning.clientHeight < 24;
  const oldReasoningScroll = oldReasoning ? oldReasoning.scrollTop : 0;
  const fragment = document.createDocumentFragment();
  const heading = node("div", undefined, "section-heading");
  const identity = node("div");
  const titleRow = node("div", undefined, "row character-title-row");
  titleRow.append(node("h2", character.name, "character-name"));
  if (viewerStatus.configured) titleRow.append(watchButton(character));
  identity.append(
    node("span", "CHARACTER OBSERVATION", "eyebrow"),
    titleRow,
  );
  heading.append(
    identity,
    node(
      "span",
      `${character.stale ? "Stale · " : ""}${character.age_seconds.toFixed(1)}s since receipt`,
      character.stale ? "badge stale" : "badge",
    ),
  );
  fragment.append(
    heading,
    node(
      "p",
      `Level ${show(character.level)} · ${character.race} ${character.class} · ${character.gender} · GUID ${character.guid}`,
      "subtitle",
    ),
  );
  if (viewerError) fragment.append(node("p", viewerError, "viewer-error"));
  const agentPanel = $("agent-panel");
  const policyScroll = $("policy-preview")?.querySelector("pre").scrollTop || 0;
  if (character.agent) {
    agentPanel.replaceChildren(
      agentActivity(character.agent, character.activity_history || [], character.name, character.stale),
    );
    const policySource = $("policy-preview")?.querySelector("pre");
    if (policySource) policySource.scrollTop = policyScroll;
    agentPanel.hidden = false;
  } else {
    agentPanel.replaceChildren();
    agentPanel.hidden = true;
  }
  const hasAgent = Boolean(character.agent);
  $("tab-button-agent").hidden = !hasAgent;
  if (!hasAgent && activeTab === "agent") activeTab = "character";
  const hasInference = Boolean(character.inference);
  $("tab-button-inference").hidden = !hasInference;
  if (!hasInference && activeTab === "inference") activeTab = "character";
  $("detail").replaceChildren(fragment);
  renderCharacterPane(character);
  renderInventory(character);
  renderInference(character);
  zoneMap.update(character);
  const quests = node("article");
  quests.append(node("h3", "Quest log"));
  if (!character.quests.length)
    quests.append(node("p", "No active quests observed.", "hint"));
  for (const quest of character.quests) {
    const card = node("div", undefined, "quest");
    const title = node("div", undefined, "row");
    title.append(
      node("strong", quest.title || `Quest #${quest.quest_id}`),
      node(
        "span",
        quest.failed ? "Failed" : quest.complete ? "Complete" : "In progress",
        quest.failed ? "badge stale" : "badge",
      ),
    );
    card.append(title, node("small", `#${quest.quest_id} · Slot ${quest.slot + 1}`, "quest-meta"));
    const objectiveText = questText(quest.objective_text, character).trim();
    if (objectiveText) card.append(node("p", objectiveText, "quest-objective-text"));
    const rows = questProgressRows(quest);
    if (rows.length) {
      const list = node("div", undefined, "quest-objectives");
      for (const row of rows) {
        const line = node("div", undefined, `quest-objective${row.complete ? " complete" : ""}`);
        line.append(
          node("span", row.label, "quest-objective-label"),
          node("span", `${row.current} / ${row.required}`, "quest-progress"),
        );
        list.append(line);
      }
      card.append(list);
    } else if (!objectiveText) {
      const counts = Array.isArray(quest.counts) ? quest.counts : [];
      card.append(
        counts.some(value => Number(value) > 0)
          ? node("small", `Observed progress counters: ${counts.join(" / ")}`)
          : node("small", "Objective details not received yet."),
      );
    }
    if (quest.timer)
      card.append(node("small", `Server expiry value: ${quest.timer}`));
    quests.append(card);
  }
  quests.append(
    node(
      "p",
      "Objective text and targets come from this client's received quest data. Progress reflects quest log updates and observed inventory.",
      "hint",
    ),
  );
  $("quests").replaceChildren(quests);
  setTab(activeTab, { interactive: false });
  const feed = document.getElementById("selected-agent-feed");
  if (feed) feed.scrollTop = followFeed ? feed.scrollHeight : oldScroll;
  const reasoning = document.getElementById("selected-reasoning");
  if (reasoning) {
    reasoning.scrollTop = followReasoning ? reasoning.scrollHeight : oldReasoningScroll;
  }
}
async function get(path, timeout = 2000) {
  const response = await fetch(path, { signal: AbortSignal.timeout(timeout) });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}
async function refreshDetail() {
  if (!selected || pendingDetail) return;
  const requested = selected;
  pendingDetail = true;
  try {
    const data = await get(`/api/characters/${requested}`);
    if (requested === selected) detail(data);
  } catch (_) {
    if (requested === selected) {
      $("detail").replaceChildren(node("p", "Observation unavailable; retrying…", "hint"));
      zoneMap.show("Observation unavailable; retrying…");
    }
  } finally { pendingDetail = false; }
}
async function poll() {
  const started = performance.now();
  try {
    if (!document.hidden) {
      characters = await get("/api/characters");
      await refreshViewerStatus();
      if (selected && !characters.some(c => c.guid === selected)) deselect();
      search();
      if (!$("group").hidden) renderGroup();
      renderMap();
      await refreshDetail();
      $("connection").textContent = "Dashboard connected";
      $("connection").className = "";
    }
  } catch (_) {
    $("connection").textContent = "Disconnected · retrying";
    $("connection").className = "error";
    characters = characters.map(c => ({ ...c, stale: true }));
    renderMap();
  } finally { setTimeout(poll, Math.max(100, 1000 - (performance.now() - started))); }
}
$("search").addEventListener("input", search);
$("search").addEventListener("focus", search);
$("search").addEventListener("keydown", event => {
  if (event.key === "ArrowDown") { event.preventDefault(); $("roster").querySelector("button")?.focus(); }
  if (event.key === "Enter") $("roster").querySelector("button")?.click();
});
$("group-search").addEventListener("input", renderGroup);
$("close-group").addEventListener("click", () => { $("group").hidden = true; });
$("close-detail").addEventListener("click", deselect);
$("zoom-in").addEventListener("click", () => zoom(1.4));
$("zoom-out").addEventListener("click", () => zoom(1 / 1.4));
$("reset").addEventListener("click", reset);
document.addEventListener("keydown", event => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "f") {
    event.preventDefault(); $("search").focus(); $("search").select();
  }
  if (event.key === "Escape") {
    if (!$("item-tooltip").hidden) { hideItemTooltip(); return; }
    $("roster").hidden = true; $("group").hidden = true; $("search").blur();
    if (selected) deselect();
  }
});
document.addEventListener("pointerdown", event => {
  if (!event.target.closest(".search-box")) $("roster").hidden = true;
  if (!event.target.closest(".item-slot")) hideItemTooltip();
});
document.addEventListener("scroll", event => {
  if (!tooltipAnchor) return;
  if (event.target === document || event.target.contains?.(tooltipAnchor)) hideItemTooltip();
}, true);
window.addEventListener("resize", hideItemTooltip);
$("viewport").addEventListener("wheel", event => {
  if (event.target.closest(".group-panel")) return;
  event.preventDefault();
  const rect = $("viewport").getBoundingClientRect();
  zoom(Math.exp(-Math.max(-100, Math.min(100, event.deltaY)) * 0.002), event.clientX - rect.left, event.clientY - rect.top);
}, { passive: false });
$("viewport").addEventListener("pointerdown", event => {
  if (event.button !== 0 || event.target.closest("button,input,.group-panel")) return;
  dragging = { x: event.clientX, y: event.clientY, offset: { ...offset } };
  $("viewport").setPointerCapture(event.pointerId);
  $("viewport").classList.add("dragging");
});
$("viewport").addEventListener("pointermove", event => {
  if (!dragging) return;
  offset = { x: dragging.offset.x + event.clientX - dragging.x, y: dragging.offset.y + event.clientY - dragging.y };
  renderMap();
});
for (const event of ["pointerup", "pointercancel"]) $("viewport").addEventListener(event, () => {
  dragging = null; $("viewport").classList.remove("dragging");
});
new ResizeObserver(() => { if (!fitted) reset(); else renderMap(); }).observe($("viewport"));
setupTabs();
drawContinents();
loadMaps();
poll();
