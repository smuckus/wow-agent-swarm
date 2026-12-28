import { updateMapSearch } from "/stream-search-map.js";
import { questProgressRows } from "/quest-progress.js";

import { displayVision } from "/vision-overlay.js";

const $ = id => document.getElementById(id);
const number = new Intl.NumberFormat("en-US");
const phases = [...$("phases").children];
const PAGE_SECONDS = 12;
const LEARNING = new Set(["reflecting", "authoring", "validating", "publishing"]);
let target;
let targetSince = 0;

const label = value => (value || "").replaceAll("_", " ");
const seconds = value => Number.isFinite(value) ? `${Math.round(value)}s` : "";

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function get(path) {
  const response = await fetch(path, { signal: AbortSignal.timeout(2500) });
  if (!response.ok) throw new Error("Telemetry unavailable");
  return response.json();
}

function pageOf(values, size) {
  const pages = Math.max(1, Math.ceil(values.length / size));
  const page = Math.floor((Date.now() - targetSince) / (PAGE_SECONDS * 1000)) % pages;
  return { values: values.slice(page * size, (page + 1) * size), page, pages };
}

function updateMeter(id, title, value, maximum) {
  const meter = $(id);
  meter.hidden = !Number.isFinite(value) || !Number.isFinite(maximum) || maximum <= 0;
  if (meter.hidden) return;
  const progress = meter.querySelector("progress");
  progress.max = maximum;
  progress.value = value;
  meter.querySelector("span").textContent = `${title} ${number.format(value)} / ${number.format(maximum)}`;
}

function updateLoop(character, state) {
  const lifecycle = character?.lifecycle;
  const skills = lifecycle?.active_skills || [];
  const plan = lifecycle?.plan || {};
  const control = lifecycle?.control;
  const intention = control?.intention;
  const llm = character?.llm?.active;
  const thinking = llm?.status === "streaming" && llm.kind === "planner";
  const acting = Boolean(skills.length || plan.outcome_unknown);
  const learning = lifecycle?.episodes?.find(episode => LEARNING.has(episode.status));
  const active = new Set();
  if (character && !character.stale) {
    if (!(thinking || acting)) active.add("observe");
    if (thinking) active.add("plan");
    if (acting) active.add("act");
    if (learning) active.add("learn");
  }
  for (const phase of phases) phase.classList.toggle("active", active.has(phase.dataset.phase));
  $("telemetry-state").textContent = state || (character.stale ? "Updates delayed" : "Live");
  $("overlay").dataset.stale = String(!character || Boolean(character.stale));

  const skill = label(skills.at(-1)?.skill || plan.skill);
  $("plan-step").textContent = plan.step || intention?.objective || skill || (character ? "Observing the world" : "");
  $("plan-meta").textContent = [
    skill && skill !== $("plan-step").textContent ? skill : "",
    thinking ? "Planner running" : label(plan.status),
    label(learning?.status),
  ].filter(Boolean).join(" · ");

  const decision = lifecycle?.decision;
  const response = control?.last_decision;
  $("decision-action").textContent = label(decision?.action || response?.tactic)
    || (character ? "Waiting for a decision" : "");
  const reason = decision?.reason || response?.reason || "";
  $("decision-reason").textContent = reason.replace(/\s*\(target 0x[\da-f]+\)/gi, "");
  const result = character?.llm?.recent?.at(-1)?.action_result;
  $("decision-outcome").textContent = result?.status
    ? `Latest outcome · ${label(result.status)}${result.reason ? ` · ${result.reason}` : ""}` : "";
}

function updateEncounters(encounters) {
  const rows = (encounters?.recent || []).slice(-2).reverse();
  $("encounter-count").textContent = Number.isInteger(encounters?.completed)
    ? `${encounters.completed} recorded` : "";
  $("encounter-rows").replaceChildren(...rows.map(outcome => {
    const row = element("div", "", "encounter");
    const title = outcome.returned_to_work ? "Work resumed"
      : outcome.sustained_clearance ? "Combat cleared" : label(outcome.outcome);
    const facts = [
      seconds(outcome.duration_seconds),
      outcome.deaths ? `${outcome.deaths} ${outcome.deaths === 1 ? "death" : "deaths"}` : "",
      outcome.additional_attackers ? `+${outcome.additional_attackers} attackers` : "",
      ...(outcome.progress || []).slice(0, 1).map(label),
    ].filter(Boolean);
    row.append(element("strong", title), element("p", facts.join(" · "), "truncate"));
    return row;
  }));
  if (!rows.length) $("encounter-rows").append(element("p", "No encounters recorded", "muted"));
}

function updateQuests(quests, inventory) {
  const currentPage = pageOf(quests, 2);
  $("quest-count").textContent = quests.length ? `${quests.length} tracked` : "";
  $("quest-rows").replaceChildren(...currentPage.values.map(quest => {
    const row = element("li", "", "quest");
    const objectives = questProgressRows(quest, inventory);
    const next = objectives.find(objective => !objective.complete);
    const progress = next || objectives[0];
    const title = quest.title || `Quest #${quest.quest_id}`;
    const status = quest.failed ? "Failed" : quest.complete ? "Ready to turn in"
      : progress ? `${progress.current}/${progress.required} · ${progress.label}`
        : quest.objective_lines?.[0] || "Accepted";
    row.append(element("strong", title), element("span", status));
    if (progress && !quest.failed && !quest.complete) {
      const bar = element("progress");
      bar.max = progress.required;
      bar.value = progress.current;
      bar.setAttribute("aria-label", progress.label);
      row.append(bar);
    }
    return row;
  }));
  if (!quests.length) $("quest-rows").append(element("li", "No quests reported", "muted"));
}

function itemTile(slot, item) {
  const title = item?.name || `Item #${slot.entry}`;
  const tile = element("div", "", "item");
  tile.title = title;
  tile.dataset.quality = item?.quality || "";
  const initials = title.split(/\s+/).map(word => word[0]).slice(0, 3).join("").toUpperCase();
  tile.append(element("small", initials));
  if (Number.isSafeInteger(item?.display_id) && item.display_id > 0) {
    const icon = element("img");
    icon.alt = "";
    icon.addEventListener("error", () => icon.remove(), { once: true });
    icon.src = `/api/item-icons/${item.display_id}`;
    tile.append(icon);
  }
  if (slot.count > 1) tile.append(element("b", String(slot.count)));
  return tile;
}

function updateSlots(id, summary, slots, items, size, counts) {
  const currentPage = pageOf(slots, size);
  const rows = currentPage.values.map(slot => [slot, items[slot.entry]]);
  const container = $(id);
  const signature = JSON.stringify(rows);
  if (container.dataset.signature !== signature) {
    container.replaceChildren(...rows.map(([slot, item]) => itemTile(slot, item)));
    container.dataset.signature = signature;
  }
  $(summary).textContent = [
    counts,
    rows[0]?.[1]?.name,
    currentPage.pages > 1 ? `${currentPage.page + 1}/${currentPage.pages}` : "",
  ].filter(Boolean).join(" · ");
}

function render(character, state) {
  $("character-name").textContent = character?.name || "Waiting for the camera";
  $("character-details").textContent = [
    character?.level ? `Lvl ${character.level} ${character.race || ""} ${character.class || ""}`.trim() : "",
    character?.location?.subzone || character?.location?.zone,
  ].filter(Boolean).join(" · ");
  updateMeter("health", "HP", character?.stats?.health, character?.stats?.max_health);
  updateMeter("experience", "XP", character?.xp, character?.next_level_xp);
  updateLoop(character, state);
  updateMapSearch(character);
  updateEncounters(character?.lifecycle?.control?.encounters);
  updateQuests(character?.quests || [], character?.inventory);
  const inventory = character?.inventory;
  const gear = (inventory?.equipment || []).filter(Boolean);
  const bags = (inventory?.bags || []).flatMap(bag => bag.slots || []);
  const carried = bags.filter(Boolean);
  const items = inventory?.items || {};
  updateSlots("gear-slots", "gear-summary", gear, items, 8, inventory ? `${gear.length} equipped` : "");
  updateSlots("bag-slots", "bag-summary", carried, items, 14, inventory ? `${carried.length}/${bags.length} slots` : "");
}

async function refresh() {
  try {
    if (displayVision(await get("/api/vision-player"))) {
      target = null;
      return;
    }
    const viewer = await get("/api/viewer");
    if (viewer.status !== "attached" || !viewer.viewer_connected || !viewer.guid) {
      target = null;
      render(null, "Camera detached");
      return;
    }
    if (target !== viewer.guid) {
      target = viewer.guid;
      targetSince = Date.now();
    }
    const character = await get(`/api/characters/${encodeURIComponent(target)}`);
    if (String(character.guid) === String(target)) render(character);
    else render(null, "Awaiting telemetry");
  } catch (_) {
    displayVision(null);
    render(null, "Awaiting telemetry");
  } finally {
    setTimeout(refresh, $("vision").hidden ? 1200 : 300);
  }
}

refresh();
