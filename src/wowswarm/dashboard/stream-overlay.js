import { updateMapSearch } from "/stream-search-map.js";
import { questProgressRows } from "/quest-progress.js";

import { displayVision } from "/vision-overlay.js";

const $ = id => document.getElementById(id);
const number = new Intl.NumberFormat("en-US");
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

// Keep the live controls stationary. The details move at a constant reading
// speed, independent of how many sections the camera target has populated.
function scrollTelemetry() {
  const frame = $("telemetry-window");
  const feed = $("telemetry-feed");
  const marker = $("scroll-position");
  const speed = 18; // CSS pixels per second
  const pause = 3500;
  const fade = 350;
  let offset = 0, limit = 0, scale = 0, sections = [];
  let last = performance.now(), start = last + pause, bottom = null;
  let camera;

  function measure() {
    const height = frame.clientHeight;
    const total = feed.offsetHeight;
    const next = [...feed.children].filter(el => el.offsetHeight)
      .map(el => ({ el, top: el.offsetTop }));
    // Preserve the first visible section if a panel above it grows or disappears.
    const anchor = sections.findLast(row => row.top <= offset);
    const current = anchor && next.find(row => row.el === anchor.el);
    if (limit && current && offset > 0) offset += current.top - anchor.top;
    sections = next;
    const overflow = Math.max(0, total - height);
    if (camera !== target || !limit || !overflow) {
      camera = target;
      start = performance.now() + pause;
      offset = 0;
      bottom = null;
    }
    limit = overflow;
    offset = Math.min(limit, Math.max(0, offset));
    if (offset < limit) bottom = null;
    scale = total ? height / total : 0;
    marker.hidden = !limit;
    marker.style.height = height * scale + "px";
  }

  function tick(now) {
    const elapsed = Math.max(0, Math.min(now - last, 100));
    last = now;
    let opacity = 1;
    if (limit && now >= start) {
      offset = Math.min(limit, offset + elapsed * speed / 1000);
      if (offset === limit) {
        bottom ??= now;
        const reset = now - bottom - pause;
        if (reset > 0) opacity = Math.max(0, 1 - reset / fade);
        if (reset >= fade) {
          offset = 0;
          start = now + pause;
          bottom = null;
        }
      }
    } else if (limit) {
      opacity = Math.min(1, Math.max(0, (now - start + pause) / fade));
    }
    feed.style.opacity = opacity;
    feed.style.transform = `translateY(${-offset}px)`;
    marker.style.transform = `translateY(${offset * scale}px)`;
    requestAnimationFrame(tick);
  }

  const resize = new ResizeObserver(measure);
  resize.observe(frame);
  resize.observe(feed);
  requestAnimationFrame(tick);
  return measure;
}
const measureFeed = scrollTelemetry();

function updateMeter(id, title, value, maximum) {
  const meter = $(id);
  meter.hidden = !Number.isFinite(value) || !Number.isFinite(maximum) || maximum <= 0;
  if (meter.hidden) return;
  const progress = meter.querySelector("progress");
  progress.max = maximum;
  progress.value = value;
  meter.querySelector("span").textContent = `${title} ${number.format(value)} / ${number.format(maximum)}`;
}

function clean(text) {
  return (text || "").replace(/\s*\(target 0x[\da-f]+\)/gi, "")
    .replace(/0x[\da-f]{8,}/gi, "").trim();
}

// Only show arguments belonging to the running invocation. A planner subject
// can name an opaque target, but must never replace the other arguments.
function showArguments(args, character, choice) {
  const rows = [];
  for (const pair of (args || "").split(" · ")) {
    const separator = pair.indexOf("=");
    if (separator < 1) continue;
    const key = pair.slice(0, separator);
    const raw = pair.slice(separator + 1);
    let value = raw;
    if (key === "quest") {
      value = character?.quests?.find(q => String(q.quest_id) === raw)?.title || raw;
    } else if (key === "item") {
      value = character?.inventory?.items?.[raw]?.name || raw;
    } else if (key === "target" && /^0x/i.test(raw) && raw === choice?.target) {
      value = choice.subject || raw;
    }
    if (/^0x[\da-f]+$/i.test(value)) value = "#" + value.slice(2).slice(-6);
    const row = element("span", "", "argument");
    row.append(element("small", label(key)), element("strong", value));
    rows.push(row);
  }
  $("action-detail").replaceChildren(...rows);
}

// One bounded slot for the most relevant update. New sources such as player
// advice and consultations can take this slot without moving the action or quests.
function contextNote(life, local, thinking) {
  const goal = life.subgoal;
  if (goal?.subject) {
    const pending = goal.status === "follow-up";
    const verb = {observe: "Find", obtain: "Acquire", verify_steps: "Verify"}[goal.evidence];
    const progress = [goal.limit ? goal.attempts + "/" + goal.limit + " steps" : goal.attempts + " viewpoints", goal.yards + " yd"];
    const detail = pending ? goal.reason : "Follow-ups " + goal.followups + "/" + goal.maximum;
    return [pending ? "Follow-up queued" : "Subgoal", progress.join(" · "),
      (verb || "Check") + " " + goal.subject + " · " + detail, pending ? "warning" : ""];
  }
  const control = life.control;
  const tactic = control?.last_decision;
  const learning = life.episodes?.find(episode => LEARNING.has(episode.status));
  if (thinking) return ["Planner", "In progress", "Waiting for a response"];
  if (local?.seconds_without_progress >= 90 || local?.options === 0) {
    const duration = seconds(local.seconds_without_progress);
    const issue = local.blocker ? label(local.blocker) : "No XP or quest progress";
    return ["Progress check", duration ? duration + " without progress" : "", issue, "warning"];
  }
  if (learning) return ["Learning", label(learning.status), learning.observation || learning.skill || label(learning.kind)];
  if (!local && life.decision?.reason) {
    return ["Planner rationale", label(life.decision.action), clean(life.decision.reason)];
  }
  if (tactic?.tactic) {
    const name = label(tactic.tactic);
    const reason = clean(tactic.reason);
    return ["Last survival check", label(tactic.phase),
      reason.toLowerCase().startsWith(name + " ") ? reason : [name, reason].filter(Boolean).join(" · ")];
  }
  if (local?.blocker) return ["Open question", "", label(local.blocker)];
  const memory = life.memory;
  if (memory?.world != null) return ["Memory", "", number.format(memory.world) + " world observations"];
  return ["", "", ""];
}

function updateExchange(id, data) {
  $(id).hidden = !data?.question;
  if (!data?.question) return;
  const outgoing = data.direction === "outgoing";
  const elapsed = Math.max(0, Math.floor((data.received || Date.now() / 1000) - data.sent));
  const clock = Math.floor(elapsed / 60) + ":" + String(elapsed % 60).padStart(2, "0");
  $(id + "-peer").textContent = data.channel === "say" && !data.peer
    ? "Nearby chat" : (outgoing ? "Asked " : "From ") + data.peer;
  $(id + "-time").textContent = (data.answer ? "Reply in " : "Waiting ") + clock;
  $(id + "-question").textContent = data.question;
  if (id === "exchange") $("exchange-answer").textContent = data.answer || "";
  $(id + "-state").textContent = [data.phase, data.delay_label].filter(Boolean).join(" · ");
}

// Keep the same image through telemetry refreshes while the selection holds.
let abilityIcon;
function selectedIcon(action) {
  if (abilityIcon?.dataset.action !== action) {
    const icon = element("img");
    icon.alt = "";
    icon.dataset.action = action;
    icon.hidden = true;
    icon.onload = () => { icon.hidden = false; };
    icon.src = "/api/ability-icons/" + encodeURIComponent(action);
    abilityIcon = icon;
  }
  return abilityIcon;
}

function updateRanking(character) {
  const panel = $("ranking");
  const ranking = character?.stale ? null : character?.ranking;
  panel.hidden = !ranking?.rows?.length;
  if (panel.hidden) {
    $("rank-rows").replaceChildren();
    return;
  }
  $("ranking-title").textContent = ranking.source === "combat" ? "Combat scores" : "Plan scores";
  const probe = ranking.source === "combat" && !ranking.rows[0].selected;
  $("rank-key").textContent = probe ? "◆ Exploring" : "◆ Selected";
  $("rank-rows").replaceChildren(...ranking.rows.map(choice => {
    const row = element("li");
    row.dataset.selected = String(choice.selected);
    const title = element("span", label(choice.action));
    if (ranking.source === "combat" && choice.selected && choice.action !== "approach") {
      title.prepend(selectedIcon(choice.action));
    }
    if (choice.detail) title.append(element("small", " · " + choice.detail));
    row.append(element("b", String(choice.rank)), title,
      element("strong", choice.score.toFixed(3)));
    return row;
  }));
}

function updateLoop(character, state) {
  const life = character?.lifecycle || {};
  const chat = life.correspondence;
  updateExchange("pending", !chat?.answer && chat?.expires > Date.now() / 1000 ? chat : null);
  updateExchange("exchange", life.last_conversation || (chat?.answer && chat));
  const plan = life.plan || {};
  const choice = life.local_plan?.time != null ? life.local_plan : null;
  const active = life.active_skills?.at(-1);
  const thinking = character?.llm?.active?.kind === "planner" && character.llm.active.status === "streaming";
  const pending = Boolean(active || plan.outcome_unknown);
  const action = active?.skill || (plan.outcome_unknown ? plan.skill : "");
  const last = life.timeline?.findLast(event => event.kind === "step");
  const stale = !character || Boolean(character.stale);
  $("overlay").dataset.stale = String(stale);
  $("telemetry-state").textContent = state || (stale ? "Updates delayed" : pending ? "Running" : "Observing");
  $("planner-source").textContent = choice ? "Local planner"
    : life.decision?.action || thinking ? "LLM planner" : "Current task";
  $("goal").textContent = plan.goal || life.control?.intention?.objective || "";
  $("action").textContent = label(action) || (character ? "Observing" : "Standby");

  const args = active ? active.arguments : action ? plan.arguments : "";
  const matching = choice && choice.action === action && plan.skill === action
    && (!choice.target || (args || "").split(" · ").includes("target=" + choice.target));
  const parent = active && plan.skill && plan.skill !== active.skill ? "During " + label(plan.skill) : "";
  showArguments(args, character, matching ? choice : null);
  let meta = parent;
  if (choice) {
    const proposal = choice.sequence?.includes("→") || (!matching && !parent) ? label(choice.sequence) : "";
    meta = [
      proposal ? "Plan · " + proposal : parent,
      choice.options === 0 ? "No feasible plan" : choice.options === 1 ? "1 candidate plan" : choice.options + " candidate plans",
      Number.isFinite(choice.elapsed_ms) ? choice.elapsed_ms.toFixed(1) + " ms" : "",
    ].filter(Boolean).join(" · ");
  } else if (!parent && action && plan.evidence && plan.evidence !== "ready for the selected action") {
    meta = clean(plan.evidence);
  } else if (!parent && action && plan.revision && action === plan.skill) {
    meta = "Skill revision " + plan.revision;
  }
  $("plan-detail").textContent = meta;
  const outcome = $("receipt");
  $("last-step").hidden = !last && !meta;
  $("objective").hidden = !$("goal").textContent;
  outcome.textContent = last ? ["Last " + label(last.title), clean(last.detail) || label(last.status)].filter(Boolean).join(" · ") : "";
  outcome.dataset.failed = String(Boolean(last?.status && !["done", "progress"].includes(last.status)));

  const [title, tag, body, tone] = contextNote(life, choice, thinking);
  $("context").hidden = !title;
  $("context").dataset.tone = tone || "";
  $("context-title").textContent = title;
  $("context-meta").textContent = tag || "";
  $("context-detail").textContent = body || "";
  const prediction = life.control?.prediction;
  $("model-stats").textContent = prediction?.decisions != null && prediction.changed != null
    ? `${prediction.changed} of ${prediction.decisions} choices differed from starter` : "";
  const history = life.character_history;
  $("session").hidden = !history?.counts;
  $("rewards").textContent = history?.counts?.quest_rewards ?? "–";
  $("deaths").textContent = history?.counts?.deaths ?? "–";
  $("distance").textContent = history?.distance_yards == null ? "–" : number.format(Math.round(history.distance_yards)) + " yd";
}

function updateEncounters(encounters) {
  const rows = [...(encounters?.recent || [])].reverse();
  $("encounters").hidden = !rows.length;
  $("encounter-count").textContent = Number.isInteger(encounters?.completed)
    ? `${encounters.completed} recorded` : "";
  $("encounter-rows").replaceChildren(...rows.map(outcome => {
    const row = element("div", "", "encounter");
    const title = outcome.returned_to_work ? "Work resumed"
      : outcome.sustained_clearance ? "Combat cleared" : label(outcome.outcome);
    const facts = [
      seconds(outcome.duration_seconds),
      outcome.deaths ? `${outcome.deaths} ${outcome.deaths === 1 ? "death" : "deaths"}` : "",
      outcome.additional_attackers ? `+${outcome.additional_attackers} ${outcome.additional_attackers === 1 ? "attacker" : "attackers"}` : "",
      ...(outcome.progress || []).slice(0, 1).map(item => item === "xp_gained" ? "XP" : label(item)),
    ].filter(Boolean);
    row.append(element("strong", title), element("p", facts.join(" · ")));
    return row;
  }));
}

function updateQuests(quests, inventory) {
  $("quest-count").textContent = quests.length ? `${quests.length} tracked` : "";
  $("quest-rows").replaceChildren(...quests.map(quest => {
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
    currentPage.pages > 1 ? `${currentPage.page + 1}/${currentPage.pages}` : "",
  ].filter(Boolean).join(" · ");
}

function render(character, state) {
  $("character-name").textContent = character?.name || "Waiting for the camera";
  $("level").textContent = character?.level ?? "–";
  $("character-details").textContent = [
    character?.level ? `${label(character.race)} ${character.class || ""}`.trim() : "",
    character?.location?.subzone || character?.location?.zone,
  ].filter(Boolean).join(" · ");
  updateMeter("health", "HP", character?.stats?.health, character?.stats?.max_health);
  const stats = character?.stats || {};
  const resource = stats.max_mana ? "mana" : character?.class === "warrior" ? "rage" : "energy";
  const scale = resource === "rage" ? 10 : 1;
  updateMeter("resource", resource, Math.floor(stats[resource] / scale), stats["max_" + resource] / scale);
  updateMeter("experience", "XP", character?.xp, character?.next_level_xp);
  updateLoop(character, state);
  updateRanking(character);
  updateMapSearch(character);
  updateEncounters(character?.lifecycle?.control?.encounters);
  updateQuests(character?.quests || [], character?.inventory);
  const money = stats.money;
  const known = Number.isInteger(money);
  $("gold").textContent = known ? Math.floor(money / 10000) + "g" : "—";
  $("silver").textContent = known ? Math.floor(money / 100) % 100 + "s" : "";
  $("copper").textContent = known ? money % 100 + "c" : "";
  const wear = stats.equipment_durability_pct;
  $("gear-wear").textContent = "Avg durability " + (Number.isInteger(wear) ? wear + "%" : "—");
  const inventory = character?.inventory;
  const gear = (inventory?.equipment || []).filter(Boolean);
  const bags = (inventory?.bags || []).flatMap(bag => bag.slots || []);
  const carried = bags.filter(Boolean);
  const items = inventory?.items || {};
  updateSlots("gear-slots", "gear-summary", gear, items, 8, inventory && gear.length <= 8 ? `${gear.length} items` : "");
  updateSlots("bag-slots", "bag-summary", carried, items, 14, inventory ? `${carried.length}/${bags.length} slots` : "");
}

function showConsultation(data) {
  const panel = $("consultation");
  panel.hidden = !data;
  if (!data) return;
  if (data.replay && panel.parentElement !== $("overlay")) $("overlay").append(panel);
  if (!data.replay && panel.parentElement !== $("telemetry-feed")) $("context").before(panel);
  panel.dataset.replay = data.replay;
  $("consult-label").textContent = data.replay ? "Recorded gameplay · Replay" : "Live consultation";
  $("consult-model").textContent = data.model;
  $("consult-name").textContent = data.name;
  $("consult-subject").textContent = data.subject;
  $("consult-meta").textContent = [
    Math.floor(data.seconds / 60) + "m " + data.seconds % 60 + "s without progress",
    "Turn " + data.turn
  ].join("  ·  ");
  $("read-count").textContent = data.reads.length + " / 5";
  const rows = data.reads.map((read, index) => {
    const row = element("li");
    row.append(element("b", String(index + 1).padStart(2, "0")),
      element("strong", read.request), element("p", read.result));
    return row;
  });
  $("consult-reads").replaceChildren(...rows);
  $("consult-phase").textContent = {
    investigating: "Investigating", summarizing: "Reviewing evidence",
    advice: "Suggested next test", failed: "Session ended"
  }[data.phase];
  $("consult-answer").textContent = data.advice || (rows.length
    ? "Reviewing the returned records…" : "Reading the stall report…");
}

// This slot belongs to the entire fleet, independent of the camera and replay panels.
let recent, lastSeen;
async function refreshSharedModel() {
  try {
    const active = await get("/api/shared-model");
    if (active) {
      recent = active;
      lastSeen = performance.now();
    }
    if (performance.now() - lastSeen > 15000) recent = null;
    const size = recent?.model?.match(/\d+(?:\.\d+)?b\b/i)?.[0].toUpperCase();
    $("shared-title").textContent = size ? `Shared ${size}` : "Shared model";
    $("shared-model").classList.toggle("busy", !!active);
    $("shared-status").textContent = active ? `In flight · ${seconds(active.seconds)}` : "Idle";
    $("shared-name").textContent = recent
      ? (active ? "" : "Last · ") + recent.name : "Waiting for a request";
    $("shared-task").textContent = recent?.task || "";
    $("shared-detail").textContent = recent?.detail || "Blockers and chat from all characters";
  } catch {
    recent = null;
    $("shared-model").classList.remove("busy");
    $("shared-status").textContent = "Unavailable";
    $("shared-name").textContent = $("shared-task").textContent = $("shared-detail").textContent = "";
  } finally {
    setTimeout(refreshSharedModel, 500);
  }
}

refreshSharedModel();

async function refresh() {
  try {
    if (displayVision(await get("/api/vision-player"))) {
      target = null;
      return;
    }
    const [viewer, sessions] = await Promise.all([
      get("/api/viewer"), get("/api/consultation").catch(() => ({}))
    ]);
    if (viewer.status !== "attached" || !viewer.viewer_connected || !viewer.guid) {
      target = null;
      showConsultation(sessions.replay);
      render(null, "Camera detached");
      return;
    }
    const session = sessions[viewer.guid];
    if (target !== viewer.guid) {
      target = viewer.guid;
      targetSince = Date.now();
    }
    const character = await get(`/api/characters/${encodeURIComponent(target)}`);
    showConsultation(character.lifecycle?.subgoal?.subject && session?.phase === "advice" ? null : session);
    if (String(character.guid) === String(target)) render(character);
    else render(null, "Awaiting telemetry");
  } catch (_) {
    displayVision(null);
    showConsultation(null);
    render(null, "Awaiting telemetry");
  } finally {
    measureFeed();
    setTimeout(refresh, $("vision").hidden ? 1200 : 300);
  }
}

refresh();
