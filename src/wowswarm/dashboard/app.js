import { WORLD, CONTINENTS, project, cluster, useClientArt } from "/map.js";
import { ZoneMap } from "/zonemap.js";

const $ = id => document.getElementById(id);
const show = value => value === null || value === undefined ? "—" : String(value);
let characters = [], selected = null, grouped = [], pendingDetail = false;
let inventorySignature = null, gearSignature = null, tooltipAnchor = null;
let characterListSignature = null;
let viewerStatus = { configured: false, reachable: false };
let viewerPending = null, viewerError = null;
let activeTab = "agent", loopAngle = null;
let dreamTrial = null, nextDreamPoll = 0, offlineDreamSelection = null;
let llmLatest = [], llmCalls = [], llmSelected = null, llmPaused = false;
let llmHistory = false, llmBefore = null, llmHistoryRequest = 0, llmSearchTimer = null;
let skillPage = null, skillRequest = 0, skillSearchTimer = null;
let worldFacts = { guid: null, total: 0, rows: [] };
let scale = 1, offset = { x: 0, y: 0 }, fitted = false, dragging = null;
const zoneMap = new ZoneMap({ canvas: $("zone-map"), caption: $("zone-caption"), status: $("zone-status"), toggle: $("zone-toggle"), note: $("zone-note") });
const minimap = new ZoneMap({
  canvas: $("minimap-canvas"), caption: $("minimap-caption"), status: $("minimap-status"),
  cache: zoneMap.cache, span: 520,
});

let searchOverlay = null;
const searchZone = new ZoneMap({
  canvas: $("agent-search-zone-canvas"), caption: $("agent-search-zone-caption"),
  status: $("agent-search-zone-status"), toggle: $("agent-search-zone-toggle"),
  note: $("agent-search-zone-note"), cache: zoneMap.cache, span: 650, maxArtScale: 6, playerView: true,
  overlay: (context, project) =>
    drawSearchOverlay(searchOverlay, context, project),
});
$("agent-search-map").addEventListener("toggle", () => searchZone.draw());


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
const TAB_NAMES = ["agent", "character", "bags", "location", "quests"];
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
function renderCharacterList() {
  const list = $("character-list");
  const active = characters.filter(character => !character.stale).length;
  $("characters-total").textContent = active === characters.length
    ? String(characters.length)
    : `${active}/${characters.length}`;
  const signature = JSON.stringify([
    selected,
    characters.map(character => [
      character.guid,
      character.name,
      character.level,
      character.location?.zone || character.map,
      character.stale,
      character.dreamOnly,
    ]),
  ]);
  if (signature === characterListSignature) return;
  characterListSignature = signature;
  if (!characters.length) {
    list.replaceChildren(node("p", "No reporting characters.", "hint roster-empty"));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const character of characters) {
    const chosen = character.guid === selected;
    const button = node(
      "button",
      undefined,
      `character-list-item${chosen ? " selected" : ""}${character.stale ? " stale" : ""}`,
    );
    button.type = "button";
    button.dataset.guid = character.guid;
    button.setAttribute("aria-pressed", String(chosen));
    const top = node("span", undefined, "character-list-main");
    top.append(
      node("strong", character.name),
      node("span", `Lv ${show(character.level)}`, "character-list-level"),
    );
    const place = character.location?.zone || `Map ${show(character.map)}`;
    button.append(
      top,
      node("small", character.dreamOnly ? "Offline · dream trial"
        : character.stale ? `${place} · offline` : place),
    );
    button.title = `Select ${character.name}`;
    button.addEventListener("click", () => select(character));
    fragment.append(button);
  }
  list.replaceChildren(fragment);
}
function renderGroup() {
  grouped = grouped.map(c => characters.find(current => current.guid === c.guid)).filter(Boolean);
  if (!grouped.length) { $("group").hidden = true; return; }
  $("group-title").textContent = `${grouped.length} characters nearby`;
  resultList($("group-roster"), grouped, $("group-search").value);
}
function formatClock(value) {
  const date = new Date(Number(value) * 1000);
  return Number.isNaN(date.getTime())
    ? "—"
    : date.toLocaleTimeString([], { hour12: false });
}
function replaceAgentFeed(container, signature, entries, emptyText) {
  if (container.dataset.signature === signature) return;
  const follow = !container.childElementCount
    || container.scrollHeight - container.scrollTop - container.clientHeight < 32;
  container.replaceChildren(...(entries.length ? entries : [node("p", emptyText, "hint agent-empty")]));
  container.dataset.signature = signature;
  if (follow) container.scrollTop = container.scrollHeight;
}
function parsedJSON(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}
function plannerDecision(text) {
  const output = parsedJSON(text);
  if (!output || typeof output !== "object" || Array.isArray(output)) return null;
  const action = output.action ?? output.skill?.name ?? output.skill;
  if (typeof action !== "string") return null;
  const { action: _action, skill: _skill, reason, inputs, args, reaction, ...fields } = output;
  return { action, reason, fields: { ...(inputs ?? args ?? fields), ...(reaction ? { reaction } : {}) } };
}
function printJSON(text) {
  const value = parsedJSON(text);
  return value === null ? text : JSON.stringify(value, null, 2);
}
function plannerArgument(value) {
  return typeof value === "string" && !/^\s*\d+\s*$/.test(value) ? value : JSON.stringify(value);
}
function promptGoal(text) {
  const goal = parsedJSON(text)?.goal;
  if (typeof goal === "string") return goal;
  const excerpt = text.match(/"goal"\s*:\s*("(?:[^"\\]|\\.)*")/);
  return excerpt ? parsedJSON(excerpt[1]) : null;
}
function disclosure(label, text, key, open) {
  const section = node("details", undefined, "agent-llm-block");
  section.dataset.disclosure = key;
  section.open = open;
  section.append(node("summary", label), node("pre", printJSON(text), "agent-llm-code"));
  return section;
}
function actionStatusLabel(status) {
  return status === "waiting_for_reward_selection" ? "Waiting for reward selection" : status;
}
function failedPlannerCall(call) {
  return call.status === "error"
    || ["needs_replan", "rejected", "failed", "interrupted", "blocked"].includes(call.action_result?.status);
}
function plannerCallKey(call) {
  return call ? `${call.started_at}:${call.id}` : "";
}
async function loadLlmHistory(older = false) {
  if (!llmHistory || !selected || (older && !llmBefore)) return;
  const guid = selected;
  const request = ++llmHistoryRequest;
  const status = $("agent-llm-history-status");
  const more = $("agent-llm-older");
  const params = new URLSearchParams({
    q: $("agent-llm-search").value.trim(),
    outcome: $("agent-llm-outcome").value,
  });
  if (older) params.set("before", llmBefore);
  else {
    llmBefore = null;
    llmCalls = [];
    llmSelected = null;
    renderLlmFeed();
  }
  more.disabled = true;
  status.textContent = "Loading history…";
  try {
    const response = await fetch(`/api/characters/${encodeURIComponent(guid)}/llm-history?${params}`, {
      cache: "no-store",
    });
    if (!response.ok) throw new Error("History request failed");
    const data = await response.json();
    if (request !== llmHistoryRequest || guid !== selected || !llmHistory) return;
    llmCalls = older ? [...llmCalls, ...data.calls] : data.calls;
    llmBefore = data.next_before;
    llmSelected ??= plannerCallKey(llmCalls[0]);
    status.textContent = llmCalls.length ? "" : "No calls match these filters.";
    renderLlmFeed();
  } catch {
    if (request === llmHistoryRequest) status.textContent = "Unable to load history.";
  } finally {
    if (request === llmHistoryRequest) more.disabled = false;
  }
}
function renderLlmCall(call) {
  const detail = $("agent-llm-detail");
  const signature = JSON.stringify(call ?? null);
  if (detail.dataset.signature === signature) return;
  const open = new Set([...detail.querySelectorAll("details[open]")].map(item => item.dataset.disclosure));
  const sameCall = detail.dataset.call === plannerCallKey(call);
  detail.dataset.signature = signature;
  detail.dataset.call = plannerCallKey(call);
  if (!call) {
    detail.replaceChildren(node("p", "No LLM calls reported.", "hint agent-empty"));
    return;
  }
  const content = node("article", undefined, "agent-llm-detail-card");
  content.classList.toggle("agent-llm-failed", failedPlannerCall(call));
  const output = call.text || "";
  const input = call.input || "";
  const decision = plannerDecision(output);
  const heading = node("div", undefined, "agent-llm-head");
  const responseStatus = call.status === "completed" ? "Response received" : call.status;
  heading.append(
    node("h4", decision?.action || (call.status === "streaming" ? "Generating response" : "Model response")),
    node("span", responseStatus || "Response received", `badge agent-llm-status ${call.status}`),
  );
  const facts = [`Call #${call.id}`, call.model || "LLM", formatClock(call.started_at || call.updated_at)];
  if (Number(call.duration_seconds) > 0) facts.push(`${Number(call.duration_seconds).toFixed(2)}s`);
  if (call.prompt_tokens || call.completion_tokens) {
    facts.push(`${call.prompt_tokens || 0} in / ${call.completion_tokens || 0} out`);
  }
  content.append(heading, node("p", facts.join(" · "), "agent-llm-meta"));
  if (decision) {
    if (typeof decision.reason === "string" && decision.reason) {
      content.append(node("p", decision.reason, "agent-llm-reason"));
    }
    if (decision.fields && Object.keys(decision.fields).length) {
      const args = node("dl", undefined, "agent-llm-args");
      for (const [name, value] of Object.entries(decision.fields)) {
        args.append(node("dt", name), node("dd", plannerArgument(value)));
      }
      content.append(args);
    }
  } else if (output) {
    content.append(node("pre", printJSON(output), "agent-llm-code agent-llm-output"));
  }
  if (call.action_result) {
    const {status, reason, revision, reaction} = call.action_result;
    const outcome = node("div", undefined, "agent-llm-result agent-llm-goal");
    outcome.append(node("strong", "Action result"), node("p", [actionStatusLabel(status), reason].filter(Boolean).join(" · ")));
    if (revision) outcome.append(node("small", `Executed revision · ${revision}`, "hint"));
    content.append(outcome);
    if (reaction) {
      const result = node("div", undefined, "agent-llm-result agent-llm-goal");
      result.append(node("strong", `Reaction · ${reaction.skill}`), node("p",
        [actionStatusLabel(reaction.status), reaction.reason].filter(Boolean).join(" · ")));
      content.append(result);
    }
  }
  const goal = promptGoal(input);
  if (goal) {
    const context = node("div", undefined, "agent-llm-goal");
    context.append(node("strong", "Goal"), node("p", goal));
    content.append(context);
  }
  if (input) content.append(disclosure("Prompt", input, "prompt", sameCall && open.has("prompt")));
  if (decision) content.append(disclosure("Response JSON", output, "response", sameCall && open.has("response")));
  if (call.error) content.append(node("p", call.error, "error agent-llm-error"));
  detail.replaceChildren(content);
}
function renderLlmFeed() {
  if (!llmHistory && !llmPaused) {
    llmCalls = llmLatest;
    llmSelected = plannerCallKey(llmCalls[0]);
  }
  const selectedCall = llmCalls.find(call => plannerCallKey(call) === llmSelected);
  const pause = $("agent-llm-pause");
  pause.disabled = llmHistory || !llmCalls.length;
  pause.textContent = llmPaused ? "Resume live" : "Pause feed";
  $("agent-llm-history").setAttribute("aria-pressed", String(llmHistory));
  $("agent-llm-history").textContent = llmHistory ? "Back to live" : "History";
  $("agent-llm-filters").hidden = !llmHistory;
  $("agent-llm-older").hidden = !llmHistory || !llmBefore;
  $("agent-llm-state").textContent = llmHistory ? "History" : llmPaused ? "Paused" : (selectedCall?.status || "idle");
  const list = $("agent-llm-calls");
  const rows = llmCalls.map(call => {
    const decision = plannerDecision(call.text);
    const args = Object.entries(decision?.fields || {}).map(([name, value]) => {
      const display = name === "reaction" && value?.inputs?.target
        ? value.inputs.target
        : plannerArgument(value);
      return `${name}=${display}`;
    }).join(" · ");
    const outcome = call.action_result;
    const result = outcome ? [actionStatusLabel(outcome.status), outcome.reason].filter(Boolean).join(" · ") : "";
    return [plannerCallKey(call), call.id, call.status, decision?.action, args, call.started_at, result, failedPlannerCall(call)];
  });
  const signature = JSON.stringify([llmSelected, llmPaused, rows]);
  if (list.dataset.signature !== signature) {
    list.dataset.signature = signature;
    const focused = list.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    const entries = rows.map(([key, id, status, action, args, startedAt, result, failed]) => {
      const button = node("button", undefined, "agent-llm-call");
      button.type = "button";
      button.classList.toggle("agent-llm-failed", failed);
      button.dataset.call = id;
      button.dataset.key = key;
      button.setAttribute("aria-pressed", String(key === llmSelected));
      button.append(node("strong", action || (status === "streaming" ? "Generating" : "Model response")));
      if (args) {
        const preview = node("span", args, "agent-llm-args-preview");
        preview.title = args;
        button.append(preview);
      }
      if (result) {
        const preview = node("span", result, "agent-llm-result-preview agent-llm-args-preview");
        preview.title = result;
        button.append(preview);
      }
      const responseStatus = status === "completed" ? "response received" : status;
      button.append(node("span", `#${id} · ${formatClock(startedAt)} · ${responseStatus}`));
      button.addEventListener("click", () => {
        llmSelected = key;
        if (!llmHistory) llmPaused = true;
        renderLlmFeed();
      });
      return button;
    });
    list.hidden = !entries.length;
    list.parentElement.hidden = !entries.length;
    list.replaceChildren(...entries);
    if (focused) list.querySelector(`[data-key="${focused}"]`)?.focus({ preventScroll: true });
  }
  renderLlmCall(selectedCall);
}
function lifecycleText(value) {
  return String(value || "").replaceAll("_", " ");
}

function drawSearchOverlay(data, context, project) {
  if (!data?.view) return;
  const { view, local_map: chart } = data;
  const size = chart.cell_yards;
  context.save();
  chart.rows.forEach((row, i) => [...row].forEach((cell, j) => {
    if (!".+".includes(cell)) return;
    const x = view.north_top - i * size, y = view.west_left + j * size;
    const [left, top] = project({x: x + size / 2, y: y + size / 2});
    const [right, bottom] = project({x: x - size / 2, y: y - size / 2});
    context.fillStyle = cell === "+" ? "#52be8552" : "#36c9d755";
    context.fillRect(left, top, right - left, bottom - top);
  }));
  const mark = (point, label, color) => {
    const [x, y] = project(point);
    context.beginPath();
    context.arc(x, y, 9, 0, Math.PI * 2);
    context.fillStyle = "#151e1c";
    context.fill();
    context.lineWidth = 2;
    context.strokeStyle = color;
    context.stroke();
    context.fillStyle = color;
    context.font = "bold 10px system-ui";
    context.textAlign = "center";
    context.textBaseline = "middle";
    context.fillText(label, x, y);
  };
  mark({x: view.origin[0], y: view.origin[1]}, "G", "#c6affd");
  (data.guesses || []).forEach((guess, index) => {
    mark({x: view.origin[0] + guess.north, y: view.origin[1] + guess.west},
      String(index + 1), "#ffd079");
  });
  context.restore();
}

function renderSearchMap(data, character) {
  const panel = $("agent-search-map");
  const content = $("agent-search-map-content");
  panel.hidden = !data?.local_map?.rows?.length;
  const mapAvailable = !panel.hidden && data.view?.map === character?.map
    && data.view?.zone === character?.location?.zone_id;
  $("agent-search-art").hidden = !mapAvailable;
  searchOverlay = mapAvailable ? data : null;
  if (mapAvailable) searchZone.update(character);
  else searchZone.clear();
  if (panel.hidden) {
    content.replaceChildren();
    delete content.dataset.signature;
    return;
  }
  const signature = JSON.stringify(data);
  if (content.dataset.signature === signature) return;
  content.dataset.signature = signature;
  const states = {
    "@": "player", G: "origin", ".": "traversed", "+": "checked", "=": "road", "?": "unknown",
  };
  const guesses = data.guesses || [];
  const offset = guess => `${Math.abs(guess.north)} yd ${guess.north < 0 ? "south" : "north"} · `
    + `${Math.abs(guess.west)} yd ${guess.west < 0 ? "east" : "west"}`;
  const draw = (chart, label, markers = []) => {
    const area = node("section", undefined, "search-map-chart");
    const grid = node("div", undefined, "search-map-grid");
    grid.setAttribute("role", "img");
    grid.setAttribute("aria-label", label);
    grid.style.setProperty("--search-columns", Math.max(...chart.rows.map(row => row.length)));
    chart.rows.forEach((row, y) => [...row].forEach((symbol, x) => {
      const cell = node("span", symbol === "@" ? "●" : symbol === "G" ? "G" : "",
        `search-map-cell ${states[symbol]}`);
      const guess = markers.findLast(item => item.cell[0] === y && item.cell[1] === x);
      cell.title = states[symbol];
      if (guess) {
        cell.classList.add("guess");
        cell.title = `${guess.target} · ${offset(guess)} · ${lifecycleText(guess.status)}`;
      }
      grid.append(cell);
    }));
    area.append(node("h4", label), grid, node("p", `${chart.cell_yards} yd per cell`, "hint"));
    return area;
  };
  const charts = node("div", undefined, "search-map-charts");
  charts.append(draw(data.local_map, "Local search · North ↑ West →", guesses));
  if (data.world_map?.rows?.length) {
    charts.append(draw(data.world_map, data.world_map.zone || "World coverage"));
  }
  const children = [node("p", data.quest, "agent-skill-name"), node("p", data.clue)];
  if (mapAvailable) {
    const grids = node("details", undefined, "agent-lifecycle-fold");
    grids.append(node("summary", "Coverage grids"), charts);
    children.push(grids);
  } else children.push(charts);
  children.push(node("p", `● Player · G ${data.origin} (clue origin) · Numbered pins show waypoint order`
    + " · Cyan traveled · Green checked", "hint"));
  if (guesses.length) {
    const list = node("ol", undefined, "search-map-guesses");
    for (const [index, guess] of [...guesses.entries()].reverse()) {
      const item = node("li", `${guess.target} · ${offset(guess)} from ${data.origin}`);
      item.value = index + 1;
      item.append(node("span", guess.result || lifecycleText(guess.status), "hint"));
      list.append(item);
    }
    children.push(list);
  }
  content.replaceChildren(...children);
}

function renderWorldFacts() {
  const panel = $("agent-world-facts");
  $("agent-world-facts-count").textContent = worldFacts.total;
  if (!panel.open) return;

  const types = $("agent-world-facts-kind");
  const kinds = [...new Set(worldFacts.rows.map(fact => fact.kind))].filter(Boolean).sort();
  if (types.dataset.signature !== kinds.join("/")) {
    const selectedKind = types.value;
    types.dataset.signature = kinds.join("/");
    const options = kinds.map(kind => {
      const option = node("option", lifecycleText(kind));
      option.value = kind;
      return option;
    });
    types.replaceChildren(new Option("All types", ""), ...options);
    types.value = kinds.includes(selectedKind) ? selectedKind : "";
  }
  const terms = $("agent-world-facts-search").value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const rows = worldFacts.rows.filter(fact => {
    const text = [fact.name, fact.detail, lifecycleText(fact.kind), fact.source]
      .filter(Boolean).join(" ").toLowerCase();
    return (!types.value || fact.kind === types.value) && terms.every(term => text.includes(term));
  });

  const status = $("agent-world-facts-status");
  status.textContent = !worldFacts.rows.length
    ? (worldFacts.total ? "No fact details reported by this agent." : "No world facts recorded.")
    : `${rows.length} ${rows.length === 1 ? "match" : "matches"} · ${worldFacts.rows.length} recent facts shown`;
  const list = $("agent-world-facts-list");
  const signature = JSON.stringify([worldFacts.guid, rows]);
  if (list.dataset.signature === signature) return;
  list.dataset.signature = signature;
  list.replaceChildren(...rows.map(fact => {
    const row = node("li");
    const heading = node("div", undefined, "row");
    heading.append(node("strong", fact.name), node("span", lifecycleText(fact.kind), "badge"));
    row.append(heading);
    if (fact.detail) row.append(node("p", fact.detail));
    const evidence = fact.sequence === undefined ? fact.source : `${fact.source || "Observation"} #${fact.sequence}`;
    const meta = [lifecycleText(fact.confidence), evidence,
      fact.time > 0 ? new Date(fact.time * 1000).toLocaleString() : ""].filter(Boolean);
    if (meta.length) row.append(node("p", meta.join(" · "), "hint"));
    return row;
  }));
}

function renderAgentLifecycle(character) {
  const panel = $("agent-lifecycle");
  const data = character?.lifecycle;
  panel.hidden = !data;
  const guid = data ? character.guid : null;
  if (worldFacts.guid !== guid) {
    $("agent-world-facts-search").value = "";
    $("agent-world-facts-kind").value = "";
    $("agent-world-facts").open = false;
    $("agent-world-facts-list").scrollTop = 0;
  }
  const questItems = new Map((character?.quests || []).flatMap(quest =>
    (quest.objectives || []).filter(row => row.required_item_id && row.label)
      .map(row => [String(row.required_item_id), row.label])
  ));
  const factRows = (data?.world_facts || []).map(fact => {
    const id = fact.kind === "loot_source" && fact.name?.match(/^Item #(\d+)$/)?.[1];
    const label = id && (character?.inventory?.items?.[id]?.name || questItems.get(id));
    return label ? { ...fact, name: label } : fact;
  });
  worldFacts = { guid, total: data?.memory?.world || 0, rows: factRows };
  renderWorldFacts();
  renderSearchMap(data?.search_map, character);
  if (!data) {
    loopAngle = null;
    for (const id of ["agent-lifecycle-main", "agent-lifecycle-events", "agent-lifecycle-learning"]) {
      $(id).replaceChildren();
      delete $(id).dataset.signature;
    }
    return;
  }
  const plan = data.plan || {};
  const decision = data.decision || {};
  const skills = data.active_skills || [];
  const episodes = data.episodes || [];
  const inFlight = episodes.find(item =>
    ["reflecting", "authoring", "validating", "publishing"].includes(item.status)
  );
  const pending = episodes.find(item => item.status === "pending");
  const waiting = episodes.find(item => item.status === "captured" || item.status === "deferred");
  const planning = character.llm?.active?.status === "streaming";
  const acting = Boolean(skills.length || plan.outcome_unknown);
  const active = new Set();
  if (!character.stale) {
    if (planning) active.add("Plan");
    if (acting) active.add("Act");
    if (inFlight) active.add("Learn");
    if (pending) active.add("Trial");
    if (!active.size) active.add("Observe");
  }
  $("agent-lifecycle-state").textContent = character.stale
    ? "Last reported" : [...active].join(" · ");
  const stages = ["Plan", "Act", "Observe", "Learn", "Trial"];
  for (const stage of $("agent-phase-list").children) {
    const running = active.has(stage.dataset.phase);
    stage.classList.toggle("active", running);
    stage.setAttribute("aria-label", `${stage.dataset.phase}${running ? " active" : ""}`);
  }
  const foreground = ["Act", "Plan", "Learn", "Trial", "Observe"].find(stage => active.has(stage));
  const graph = $("agent-loop-graph");
  graph.classList.toggle("has-active", Boolean(foreground));
  $("agent-loop-center").textContent = foreground || "Last reported";
  if (foreground) {
    const target = stages.indexOf(foreground) * 72;
    loopAngle = loopAngle === null ? target
      : target + Math.round((loopAngle - target) / 360) * 360;
    $("agent-loop-pointer").style.transform = `rotate(${loopAngle}deg)`;
  }
  const main = $("agent-lifecycle-main");
  const mainSignature = JSON.stringify([plan, decision, skills]);
  if (main.dataset.signature !== mainSignature) {
    main.dataset.signature = mainSignature;
    const panels = node("div", undefined, "agent-loop-main");
    const current = node("section", undefined, "agent-loop-panel");
    current.append(node("h4", "Current work"));
    if (plan.goal) current.append(node("p", plan.goal));
    if (skills.length) {
      const stack = skills.map(skill => skill.skill).join(" → ");
      current.append(node("p", stack, "agent-skill-name"));
    } else if (plan.skill) {
      current.append(node("p", plan.skill, "agent-skill-name"));
    }
    if (plan.arguments) {
      current.append(node("p", plan.arguments, "agent-loop-arguments"));
    }
    const active = skills.at(-1);
    if (active?.arguments && (active.parent || active.skill !== plan.skill || !plan.arguments)) {
      current.append(node("p", `${active.skill} · ${active.arguments}`, "agent-loop-arguments"));
    }
    if (plan.version) {
      current.append(node("p", [
        `Plan ${plan.version}`, lifecycleText(plan.status),
        plan.attempts ? `Attempt ${plan.attempts}` : "",
        plan.outcome_unknown ? "Awaiting outcome" : "",
      ].filter(Boolean).join(" · "), "hint"));
    }
    if (plan.reason || plan.evidence) current.append(node("p", plan.reason || plan.evidence));
    if (!plan.goal && !skills.length) current.append(node("p", "Waiting for work state.", "hint"));
    panels.append(current);
    if (decision.action || decision.reason) {
      const rationale = node("section", undefined, "agent-loop-panel");
      rationale.append(node("h4", "Latest decision"));
      if (decision.action) rationale.append(node("p", decision.action, "agent-skill-name"));
      if (decision.arguments) {
        rationale.append(node("p", decision.arguments, "agent-loop-arguments"));
      }
      if (decision.reason) rationale.append(node("p", decision.reason));
      panels.append(rationale);
    }
    main.replaceChildren(panels);
  }
  const events = $("agent-lifecycle-events");
  const timeline = data.timeline || [];
  const timelineSignature = JSON.stringify(timeline);
  if (events.dataset.signature !== timelineSignature) {
    events.dataset.signature = timelineSignature;
    const list = node("ul", undefined, "agent-loop-events");
    for (const row of [...timeline].reverse()) {
      const item = node("li");
      item.append(
        node("time", formatClock(row.time), "agent-loop-time"),
        node("strong", row.title || lifecycleText(row.kind)),
      );
      if (row.detail) item.append(document.createTextNode(` · ${row.detail}`));
      list.append(item);
    }
    events.replaceChildren(timeline.length ? list : node("p", "Waiting for activity.", "hint"));
  }

  const learning = $("agent-lifecycle-learning");
  const summary = inFlight ? lifecycleText(inFlight.status) : pending ? "trial pending"
    : waiting ? "episode queued" : episodes.length ? `${episodes.length} recent` : "";
  $("agent-lifecycle-learning-label").textContent = ["Learning and memory", summary]
    .filter(Boolean).join(" · ");
  const memory = data.memory || {};
  const learningSignature = JSON.stringify([memory, episodes]);
  if (learning.dataset.signature === learningSignature) return;
  learning.dataset.signature = learningSignature;
  const openEpisodes = new Set([...learning.querySelectorAll("details[open]")]
    .map(item => item.dataset.episode));
  const rows = [];
  if (Object.keys(memory).length) {
    rows.push(node("p", [
      `${memory.world || 0} world facts`, `${memory.episode || 0} episodes`,
      `${memory.social || 0} social records`,
    ].join(" · "), "hint"));
  }
  if (episodes.length === 0) rows.push(node("p", "No learning episodes recorded.", "hint"));
  for (const episode of episodes) {
    const entry = node("details", undefined, "agent-episode");
    entry.dataset.episode = episode.id;
    entry.open = openEpisodes.has(episode.id);
    const heading = node("summary");
    heading.append(
      document.createTextNode([lifecycleText(episode.kind), episode.place].filter(Boolean).join(" · ")),
      node("span", lifecycleText(episode.status), "badge"),
    );
    entry.append(heading);
    for (const [label, value] of [
      ["Observed", episode.observation], ["Learned strategy", episode.strategy],
      ["Action", episode.action], ["Candidate", [episode.skill, episode.revision].filter(Boolean).join(" · ")],
      ["Evidence", episode.evidence?.length ? episode.evidence.map(seq => `#${seq}`).join(", ") : ""],
      ["Result", episode.error],
    ]) {
      if (!value) continue;
      const item = node("p");
      item.append(node("strong", label), document.createTextNode(` · ${value}`));
      entry.append(item);
    }
    if (episode.time) entry.append(node("p", formatClock(episode.time), "hint"));
    rows.push(entry);
  }
  learning.replaceChildren(...rows);
}

function renderLearningTrial(trial) {
  const panel = $("agent-learning");
  const detail = $("agent-learning-detail");
  panel.hidden = !trial;
  const signature = JSON.stringify(trial ?? null);
  if (detail.dataset.signature === signature) return;
  detail.dataset.signature = signature;
  if (!trial) {
    detail.replaceChildren();
    return;
  }
  const roles = { training: "Training", fresh: "Fresh", experienced: "Experienced" };
  const statuses = { running: "Running", rewarded: "Reward verified", incomplete: "Incomplete" };
  $("agent-learning-status").textContent = statuses[trial.status];
  const content = [node("p", `${roles[trial.role]} · ${trial.quest}`, "agent-learning-meta")];
  if (trial.lesson) {
    const lesson = trial.lesson;
    const evidence = node("details", undefined, "agent-llm-block");
    const steps = node("ul");
    for (const step of lesson.evidence) {
      steps.append(node("li", `Step ${step.step} · ${step.summary}`));
    }
    evidence.append(node("summary", `Evidence from ${lesson.source}`), steps);
    content.push(
      node("p", lesson.when, "agent-learning-meta"),
      node("p", lesson.strategy, "agent-learning-strategy"),
      evidence,
    );
  } else if (trial.role === "fresh") {
    content.push(node("p", "No prior lesson supplied.", "hint"));
  }
  detail.replaceChildren(...content);
}

function skillCard(card) {
  const item = node("details", undefined, "agent-skill");
  const heading = node("summary");
  heading.append(
    node("strong", card.name, "agent-skill-name"),
    node("small", card.revision, "agent-skill-revision"),
  );
  if (card.tags.includes("authored")) {
    heading.append(node("small", "Authored", "agent-skill-type"));
  }
  if (card.trial_status) {
    const status = {
      pending: "Trial", accepted: "Verified progress", rejected: "Rejected",
      expired_untested: "Expired untested", expired_inconclusive: "Expired inconclusive",
      superseded_untested: "Replaced before trial",
    };
    heading.append(node("small", status[card.trial_status], "agent-skill-type"));
  }
  const detail = node("div", undefined, "agent-skill-details");
  if (card.description) detail.append(node("p", card.description));
  if (card.active_revision) {
    const active = card.active_revision === card.starter_revision ? "Starter" : "Current";
    const label = card.active_revision !== card.revision ? "Fallback" : active;
    detail.append(node("p", `${label} for name-only calls · ${card.active_revision}`, "hint"));
    if (card.active_revision !== card.revision) {
      heading.append(node("small", `Fallback · ${card.active_revision}`, "agent-skill-type"));
    }
  }
  for (const [key, label] of [
    ["episode_observation", "Episode"], ["when_to_use", "When to use"], ["how_to_use", "How to use"],
  ]) {
    const value = card.guidance?.[key];
    if (!value) continue;
    const row = node("p");
    row.append(node("strong", label), document.createTextNode(` · ${value}`));
    detail.append(row);
  }
  if (card.hypothesis) {
    const {claim, metric, minimum_improvement} = card.hypothesis;
    const labels = {
      completion: "completion", elapsed_seconds: "elapsed seconds",
      displacement_yards: "displacement in yards", health_lost: "health lost",
    };
    const label = labels[metric] || metric;
    detail.append(node("p", `Hypothesis · ${claim}`));
    detail.append(node("p", `Minimum improvement · ${minimum_improvement} · ${label}`, "hint"));
    if (card.comparison) {
      const {starter_value, candidate_value, verdict} = card.comparison;
      const display = value => value ?? "unmeasured";
      detail.append(node("p",
        `Starter ${display(starter_value)} · Candidate ${display(candidate_value)} · ${verdict.replaceAll("_", " ")}`,
        "hint"));
    }
  }
  if (card.inputs.length) detail.append(node("p", `Inputs · ${card.inputs.join(", ")}`, "hint"));
  const stats = card.metrics;
  detail.append(node("p", [
    `${stats.successes} succeeded`, `${stats.failures} failed`,
    `${stats.interruptions} interrupted`, `${stats.progress} made progress`,
  ].join(" · "), "hint"));
  item.append(heading, detail);
  return item;
}

async function loadSkills(offset = 0) {
  if (!selected || !$("agent-skills").open) return;
  const guid = selected, request = ++skillRequest;
  const params = new URLSearchParams({
    q: $("agent-skills-search").value.trim(), kind: $("agent-skills-kind").value, offset,
  });
  const status = $("agent-skills-status");
  const list = $("agent-skills-list");
  const prev = $("agent-skills-prev"), next = $("agent-skills-next");
  status.textContent = "Loading skills…";
  prev.disabled = next.disabled = true;
  try {
    const page = await get(`/api/characters/${guid}/skills?${params}`);
    if (request !== skillRequest || guid !== selected) return;
    skillPage = page;
    list.replaceChildren(...page.cards.map(skillCard));
    list.scrollTop = 0;
    const end = page.offset + page.cards.length;
    const range = page.matches ? `${page.offset + 1}–${end} of ${page.matches}` : "No matching skills";
    status.textContent = page.reported < page.total
      ? `${range} · ${page.reported} of ${page.total} skills reported` : range;
    prev.disabled = page.offset === 0;
    next.disabled = end >= page.matches;
  } catch (_) {
    if (request === skillRequest && guid === selected) status.textContent = "Skill library unavailable";
  }
}

function renderSkillCatalog(count) {
  const catalog = $("agent-skills");
  catalog.hidden = !Number.isInteger(count);
  $("agent-skills-count").textContent = catalog.hidden ? "" : String(count);
}

function clearAgentPane() {
  renderAgentDreaming(null);
  renderAgentLifecycle(null);
  renderLearningTrial(null);
  renderSkillCatalog(null);
  $("agent-skills").open = false;
  $("agent-skills-search").value = "";
  $("agent-skills-kind").value = "all";
  $("agent-skills-list").replaceChildren();
  $("agent-skills-status").textContent = "";
  skillPage = null;
  skillRequest += 1;
  clearTimeout(skillSearchTimer);
  $("agent-journal-count").textContent = "0";
  $("agent-journal").replaceChildren();
  $("agent-journal").dataset.signature = "";
  llmLatest = [];
  llmCalls = [];
  llmSelected = null;
  llmPaused = false;
  llmHistory = false;
  llmBefore = null;
  llmHistoryRequest += 1;
  clearTimeout(llmSearchTimer);
  $("agent-llm-search").value = "";
  $("agent-llm-outcome").value = "all";
  $("agent-llm-history-status").textContent = "";
  renderLlmFeed();
}
const DREAM_PHASES = {
  baseline_play: "Baseline", logout_warning: "Logout warning", dream_review: "Reviewing",
  post_dream_play: "After waking", final_post_dream_play: "Follow-up",
  complete: "Complete", failed: "Interrupted",
};
function dreamPhase() {
  if (dreamTrial?.phase === "logout_warning" && dreamTrial.deadline) {
    const remaining = Math.max(0, Math.ceil(dreamTrial.deadline - Date.now() / 1000));
    if (remaining) return `Logout in ${Math.floor(remaining / 60)}:${String(remaining % 60).padStart(2, "0")}`;
    return "Logging out";
  }
  return DREAM_PHASES[dreamTrial?.phase] || "Running";
}
function renderFleetDreaming() {
  $("fleet-dreaming").hidden = !dreamTrial;
  if (!dreamTrial) return;
  $("fleet-dreaming-phase").textContent = dreamPhase();
  const box = $("fleet-dreaming-metrics");
  const byArm = dreamTrial.groups || {};
  const stop = dreamTrial.logout_counts || {};
  replaceAgentFeed(box, JSON.stringify([byArm, stop, dreamTrial.cycle]), [
    node("p", `Play window ${dreamTrial.cycle || 1}`, "hint"),
    ...[["dream", "Advice"], ["control", "Control"]].map(([key, name]) => {
      const value = byArm[key] || {};
      const line = node("p", undefined, "dream-metrics-row");
      line.append(node("strong", name),
        node("span", `${value.quest_rewards ?? 0} rewards · ${value.xp ?? 0} XP`));
      return line;
    }),
    ...(stop.recorded ? [node("p",
      `${stop.safe} of ${stop.recorded} safe · ${stop.acknowledged} acknowledged`, "hint")] : []),
  ], "");
}
function renderAgentDreaming(character) {
  const box = $("agent-dreaming");
  const data = dreamTrial?.agents?.[character?.guid];
  box.hidden = !data;
  if (!data) return;
  $("agent-dream-status").textContent = dreamPhase();
  const arm = data.arm === "dream" ? "Receives advice" : "Control · advice withheld";
  const states = [arm];
  if (data.review_status === "running") states.push("27B review running");
  if (data.warning_prompts) states.push(`${data.warning_prompts} warning prompts`);
  if (data.logout) states.push(data.logout.acknowledged ? "Server acknowledged logout"
    : data.logout.safe ? "Logout confirmation missing" : "Disconnected while unsafe");
  if (data.dream_prompts) states.push(`${data.dream_prompts} prompts included advice`);
  $("agent-dream-summary").textContent = states.join(" · ");
  const proposals = data.proposals || [];
  $("agent-dream-proposals").hidden = !proposals.length && !data.review_status && !data.maps?.length;
  const items = proposals.map(proposal => {
    const entry = node("article", undefined, "agent-event");
    entry.append(node("strong", lifecycleText(proposal.kind)),
      node("p", proposal.change));
    if (proposal.when) entry.append(node("p", proposal.when, "hint"));
    if (proposal.waypoint) {
      const p = proposal.waypoint;
      entry.append(node("p", `Map ${p.map_id} · X ${p.x} · Y ${p.y}`, "hint"));
    }
    if (proposal.verify) entry.append(node("p", `Check · ${proposal.verify}`, "hint"));
    return entry;
  });
  if (data.maps?.length) {
    const views = node("div", undefined, "row dream-views");
    for (const map of data.maps) {
      if (!/^\d+-\d+-(zone|local)\.png$/.test(map)) continue;
      const link = node("a", map.endsWith("-zone.png") ? "Zone map" : "Route close-up");
      link.href = `/api/dreaming/maps/${map}`;
      link.target = "_blank";
      link.rel = "noopener";
      views.append(link);
    }
    items.unshift(views);
  }
  replaceAgentFeed($("agent-dream-review"), JSON.stringify([data.review_status, proposals, data.maps]), items,
    data.review_status === "running" ? "Review in progress." : "No proposals available.");
}
async function refreshDreaming() {
  if (Date.now() >= nextDreamPoll) {
    nextDreamPoll = Date.now() + 5000;
    try { dreamTrial = await get("/api/dreaming"); } catch (_) { /* keep last snapshot */ }
  }
  renderFleetDreaming();
}

function renderAgentPane(character) {
  renderAgentDreaming(character);
  renderAgentLifecycle(character);
  renderLearningTrial(character.learning);
  renderSkillCatalog(character.skill_count);
  const journal = Array.isArray(character.journal) ? character.journal : [];
  $("agent-journal-count").textContent = String(journal.length);
  const journalSignature = JSON.stringify(journal);
  const journalEntries = journal.map(event => {
    const item = node("article", undefined, "agent-event");
    const head = node("div", undefined, "agent-event-head");
    head.append(
      node("time", formatClock(event.t), "agent-time"),
      node("span", String(event.kind || "event").replaceAll("_", " "), "agent-kind"),
    );
    item.append(head, node("p", event.text || event.kind || "", "agent-event-text"));
    return item;
  });
  replaceAgentFeed($("agent-journal"), journalSignature, journalEntries, "No journal events reported.");

  const feed = character.llm || {};
  const recent = Array.isArray(feed.recent) ? feed.recent : [];
  llmLatest = [...(feed.active ? [feed.active] : []), ...[...recent].reverse()];
  renderLlmFeed();
}
function select(character) {
  offlineDreamSelection = null;
  selected = character.guid;
  viewerError = null;
  inventorySignature = null;
  gearSignature = null;
  hideItemTooltip();
  $("inspector").hidden = false;
  $("detail").replaceChildren(node("h2", character.name), node("p", "Loading observations…", "hint"));
  $("tab-character").replaceChildren();
  $("inventory-panel").replaceChildren();
  $("inventory-panel").hidden = true;
  $("quests").replaceChildren();
  clearAgentPane();
  setTab(character.dreamOnly ? "agent" : activeTab, { interactive: false });
  renderCharacterList();
  zoneMap.clear();
  zoneMap.show("Loading zone map…");
  minimap.clear();
  minimap.show("Loading minimap…");
  $("search").value = "";
  $("roster").hidden = true;
  $("group").hidden = true;
  refreshDetail();
}
function deselect() {
  selected = null;
  inventorySignature = null;
  gearSignature = null;
  hideItemTooltip();
  $("inspector").hidden = true;
  $("detail").replaceChildren();
  $("tab-character").replaceChildren();
  $("inventory-panel").replaceChildren();
  $("inventory-panel").hidden = true;
  $("quests").replaceChildren();
  clearAgentPane();
  renderCharacterList();
  zoneMap.clear();
  minimap.clear();
  updateInspectorLayout();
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
  const metrics = characterMetrics(character);
  const signature = JSON.stringify([
    character.guid, character.level, character.class, character.race, Boolean(inventory),
    equipment.map(item => item && [item, items[String(item.entry)]]),
  ]);
  if (gearSignature === signature) {
    panel.firstElementChild.replaceWith(metrics);
    return;
  }
  gearSignature = signature;
  if (tooltipAnchor && panel.contains(tooltipAnchor)) hideItemTooltip();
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
  panel.replaceChildren(metrics, sheet);
}

function updateInspectorLayout() {
  $("viewport").hidden = Boolean(selected);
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
  updateInspectorLayout();
  if (interactive && changed) hideItemTooltip();
  if (activeTab === "location") requestAnimationFrame(() => zoneMap.draw());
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

function questProgressRows(quest, inventory) {
  const carried = Array.isArray(inventory?.bags)
    ? [...(inventory.equipment || []), ...inventory.bags.flatMap(bag => bag.slots || [])]
    : null;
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
    const item = Number(objective.required_item_id);
    const current = item && !objective.kill_count && carried
      ? carried.reduce((total, slot) =>
        total + (slot?.entry === item ? Number(slot.count) || 0 : 0), 0)
      : Math.max(0, Number(counts[index]) || 0);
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
  offlineDreamSelection = null;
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
  $("detail").replaceChildren(fragment);
  renderAgentPane(character);
  renderCharacterPane(character);
  renderInventory(character);
  zoneMap.update(character);
  minimap.update(character);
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
    const rows = questProgressRows(quest, character.inventory);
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
}
async function get(path, timeout = 2000) {
  const response = await fetch(path, { signal: AbortSignal.timeout(timeout) });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}
function renderOfflineDream(character) {
  $("detail").replaceChildren(
    node("h2", character.name, "character-name"),
    node("p", "Offline · latest dream trial record", "subtitle"),
  );
  renderAgentDreaming(character);
  if (offlineDreamSelection !== character.guid) {
    offlineDreamSelection = character.guid;
    zoneMap.clear();
    minimap.clear();
    zoneMap.show("Live observations resume after wake-up.");
    minimap.show("Character offline");
    for (const id of ["tab-character", "quests"]) {
      $(id).replaceChildren(node("p", "Live observations resume after wake-up.", "hint"));
    }
    $("inventory-panel").hidden = true;
  }
}

async function refreshDetail() {
  if (!selected || pendingDetail) return;
  const requested = selected;
  const fallback = characters.find(character => character.guid === requested && character.dreamOnly);
  if (fallback) {
    renderOfflineDream(fallback);
    return;
  }
  pendingDetail = true;
  try {
    const data = await get(`/api/characters/${requested}`);
    if (requested === selected) detail(data);
  } catch (_) {
    if (requested === selected) {
      $("detail").replaceChildren(node("p", "Observation unavailable; retrying…", "hint"));
      zoneMap.show("Observation unavailable; retrying…");
      minimap.show("Observation unavailable");
    }
  } finally { pendingDetail = false; }
}
async function poll() {
  const started = performance.now();
  try {
    if (!document.hidden) {
      characters = await get("/api/characters");
      await Promise.all([refreshViewerStatus(), refreshDreaming()]);
      const reporting = new Set(characters.map(character => character.guid));
      for (const [guid, report] of Object.entries(dreamTrial?.agents || {})) {
        if (!reporting.has(guid) && typeof report?.name === "string") {
          characters.push({guid, name: report.name, stale: true, dreamOnly: true});
        }
      }
      if (selected && !llmHistory && !characters.some(c => c.guid === selected)) deselect();
      renderCharacterList();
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
    renderCharacterList();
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
$("open-location-map").addEventListener("click", () => setTab("location"));
$("agent-world-facts").addEventListener("toggle", renderWorldFacts);
$("agent-world-facts-search").addEventListener("input", renderWorldFacts);
$("agent-world-facts-kind").addEventListener("change", renderWorldFacts);
$("agent-skills").addEventListener("toggle", () => {
  if ($("agent-skills").open) loadSkills();
});
$("agent-skills-search").addEventListener("input", () => {
  skillRequest += 1;
  clearTimeout(skillSearchTimer);
  skillSearchTimer = setTimeout(() => loadSkills(), 170);
});
$("agent-skills-kind").addEventListener("change", () => loadSkills());
$("agent-skills-refresh").addEventListener("click", () => loadSkills(skillPage?.offset || 0));
$("agent-skills-prev").addEventListener("click", () => loadSkills(skillPage.offset - skillPage.page_size));
$("agent-skills-next").addEventListener("click", () => loadSkills(skillPage.offset + skillPage.page_size));
$("agent-llm-pause").addEventListener("click", () => {
  llmPaused = !llmPaused;
  renderLlmFeed();
});
$("agent-llm-history").addEventListener("click", () => {
  llmHistory = !llmHistory;
  llmPaused = false;
  llmHistoryRequest += 1;
  if (llmHistory) {
    loadLlmHistory();
    $("agent-llm-search").focus();
  } else if (!characters.some(character => character.guid === selected)) {
    deselect();
  } else {
    renderLlmFeed();
  }
});
$("agent-llm-search").addEventListener("input", () => {
  clearTimeout(llmSearchTimer);
  llmSearchTimer = setTimeout(() => loadLlmHistory(), 180);
});
$("agent-llm-outcome").addEventListener("change", () => {
  clearTimeout(llmSearchTimer);
  loadLlmHistory();
});
$("agent-llm-older").addEventListener("click", () => loadLlmHistory(true));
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
new ResizeObserver(() => {
  if ($("viewport").hidden) return;
  if (!fitted) reset();
  else renderMap();
}).observe($("viewport"));
setupTabs();
drawContinents();
loadMaps();
poll();
