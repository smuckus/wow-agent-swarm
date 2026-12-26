const overlay = document.getElementById("overlay");
const name = document.getElementById("character-name");
const characterClass = document.getElementById("character-class");
const location = document.getElementById("location");
const activity = document.getElementById("activity");
const health = document.getElementById("health");
const experience = document.getElementById("experience");
const number = new Intl.NumberFormat("en-US");

async function get(path) {
  const response = await fetch(path, { signal: AbortSignal.timeout(2500) });
  if (!response.ok) throw new Error("Telemetry unavailable");
  return response.json();
}

function meter(row, title, value, maximum) {
  row.hidden = !Number.isFinite(value) || !Number.isFinite(maximum) || maximum <= 0;
  if (row.hidden) return;
  const progress = row.querySelector("progress");
  progress.max = maximum;
  progress.value = value;
  row.querySelector("span").textContent = `${title} ${number.format(value)} / ${number.format(maximum)}`;
}

async function refresh() {
  try {
    const viewer = await get("/api/viewer");
    if (viewer.status !== "attached" || !viewer.viewer_connected || !viewer.guid) {
      overlay.hidden = true;
      return;
    }

    const character = await get(`/api/characters/${encodeURIComponent(viewer.guid)}`);
    if (String(character.guid) !== String(viewer.guid)) {
      overlay.hidden = true;
      return;
    }

    name.textContent = character.name;
    characterClass.textContent = [
      character.level ? `Lvl ${character.level}` : "",
      character.race,
      character.class,
    ].filter(Boolean).join(" ");
    location.textContent = character.location?.subzone || character.location?.zone || "";
    const skill = character.lifecycle?.active_skills?.at(-1)?.skill;
    activity.textContent = character.stale ? "Updates delayed" : (skill || "").replaceAll("_", " ");
    overlay.dataset.stale = String(Boolean(character.stale));
    meter(health, "HP", character.stats?.health, character.stats?.max_health);
    meter(experience, "XP", character.xp, character.next_level_xp);
    overlay.hidden = false;
  } catch (_) {
    overlay.hidden = true;
  } finally {
    setTimeout(refresh, 1200);
  }
}

refresh();
