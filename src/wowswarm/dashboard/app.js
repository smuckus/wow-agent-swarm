"use strict";
const $ = (id) => document.getElementById(id);
let characters = [],
  selected = null;
const show = (value) =>
  value === null || value === undefined ? "—" : String(value);
function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}
function roster() {
  const fragment = document.createDocumentFragment();
  const query = $("search").value.toLowerCase();
  for (const character of characters.filter((c) =>
    c.name.toLowerCase().includes(query),
  )) {
    const button = node(
      "button",
      undefined,
      `character ${selected === character.guid ? "selected" : ""}`,
    );
    button.type = "button";
    button.setAttribute("aria-pressed", String(selected === character.guid));
    const title = node("div", undefined, "row");
    title.append(
      node("strong", character.name),
      node(
        "span",
        character.stale ? "Stale" : "Reporting",
        character.stale ? "badge stale" : "badge",
      ),
    );
    button.append(
      title,
      node(
        "small",
        `Level ${show(character.level)} · ${character.race} ${character.class}`,
      ),
    );
    button.addEventListener("click", () => {
      selected = character.guid;
      roster();
    });
    fragment.append(button);
  }
  if (!fragment.childNodes.length)
    fragment.append(
      node(
        "p",
        characters.length ? "No matches." : "Waiting for client reports…",
        "hint",
      ),
    );
  $("roster").replaceChildren(fragment);
  $("count").textContent =
    `${characters.filter((c) => !c.stale).length} reporting`;
}
function detail(character) {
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
  const location = node("article");
  location.append(
    node("h3", "Location"),
    node("p", `Map ${show(character.map)}`, "map"),
  );
  const coordinates = node("dl", undefined, "coordinates");
  for (const [key, label] of [
    ["x", "X"],
    ["y", "Y"],
    ["z", "Z"],
    ["o", "Facing (rad)"],
  ]) {
    const pair = node("div");
    pair.append(node("dt", label), node("dd", show(character.position?.[key])));
    coordinates.append(pair);
  }
  location.append(
    coordinates,
    node(
      "p",
      "Client coordinates; map names and terrain are not loaded.",
      "hint",
    ),
  );
  fragment.append(location);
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
  fragment.append(quests);
  $("detail").replaceChildren(fragment);
}
async function get(path) {
  const response = await fetch(path, { signal: AbortSignal.timeout(2000) });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}
async function poll() {
  const started = performance.now();
  try {
    if (!document.hidden) {
      characters = await get("/api/characters");
      if (!selected && characters.length) selected = characters[0].guid;
      if (selected && !characters.some((c) => c.guid === selected))
        selected = null;
      roster();
      if (selected) {
        const requested = selected;
        const data = await get(`/api/characters/${requested}`);
        if (requested === selected) detail(data);
      } else
        $("detail").replaceChildren(
          node(
            "p",
            "Waiting for client reports. Select a character when it appears.",
            "empty",
          ),
        );
      $("connection").textContent = "Dashboard connected";
      $("connection").className = "";
    }
  } catch (_) {
    $("connection").textContent = "Dashboard unavailable · retrying";
    $("connection").className = "error";
  } finally {
    setTimeout(poll, Math.max(100, 1000 - (performance.now() - started)));
  }
}
$("search").addEventListener("input", roster);
poll();
