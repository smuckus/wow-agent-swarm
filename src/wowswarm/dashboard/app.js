import { WORLD, CONTINENTS, project, cluster, useClientArt } from "/map.js";
import { ZoneMap } from "/zonemap.js";

const $ = id => document.getElementById(id);
const show = value => value === null || value === undefined ? "—" : String(value);
let characters = [], selected = null, grouped = [], pendingDetail = false;
let scale = 1, offset = { x: 0, y: 0 }, fitted = false, dragging = null;
const zoneMap = new ZoneMap({ canvas: $("zone-map"), caption: $("zone-caption"), status: $("zone-status"), toggle: $("zone-toggle"), note: $("zone-note") });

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
  $("inspector").hidden = false;
  $("detail").replaceChildren(node("h2", character.name), node("p", "Loading observations…", "hint"));
  $("quests").replaceChildren();
  $("agent-panel").hidden = true;
  $("agent-panel").replaceChildren();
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
  $("inspector").hidden = true;
  $("detail").replaceChildren();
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

function agentActivity(agent, history, name, stale) {
  const fragment = document.createDocumentFragment();
  const heading = node("div", undefined, "section-heading");
  heading.append(node("h3", "Agent activity"), node("span", agent.phase.replace("_", " "), "badge"));
  fragment.append(
    node("span", "AGENT DECISION", "eyebrow"),
    heading,
    node("p", agent.goal, "agent-goal"),
  );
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

function detail(character) {
  const oldFeed = document.getElementById("selected-agent-feed");
  const followFeed = !oldFeed || oldFeed.scrollHeight - oldFeed.scrollTop - oldFeed.clientHeight < 24;
  const oldScroll = oldFeed ? oldFeed.scrollTop : 0;
  const fragment = document.createDocumentFragment();
  const heading = node("div", undefined, "section-heading");
  const identity = node("div");
  identity.append(
    node("span", "CHARACTER OBSERVATION", "eyebrow"),
    node("h2", character.name, "character-name"),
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
  const metrics = node("div", undefined, "metrics");
  const stats = character.stats;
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
  fragment.append(metrics);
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
  $("detail").replaceChildren(fragment);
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
    card.append(
      title,
      node(
        "small",
        `#${quest.quest_id} · Slot ${quest.slot + 1} · Objective counters: ${quest.counts.join(" / ")}`,
      ),
    );
    if (quest.timer)
      card.append(node("small", `Server expiry value: ${quest.timer}`));
    quests.append(card);
  }
  quests.append(
    node(
      "p",
      "Counters come from the quest log. Item totals and objective descriptions are not inferred. Titles appear when the client has learned them.",
      "hint",
    ),
  );
  $("quests").replaceChildren(quests);
  const feed = document.getElementById("selected-agent-feed");
  if (feed) feed.scrollTop = followFeed ? feed.scrollHeight : oldScroll;
}
async function get(path) {
  const response = await fetch(path, { signal: AbortSignal.timeout(2000) });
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
    $("roster").hidden = true; $("group").hidden = true; $("search").blur();
    if (selected) deselect();
  }
});
document.addEventListener("pointerdown", event => {
  if (!event.target.closest(".search-box")) $("roster").hidden = true;
});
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
drawContinents();
loadMaps();
poll();
