import { ZoneMap } from "/zonemap.js";

const $ = id => document.getElementById(id);
const photo = $("submitted-map");
const canvas = $("search-player-map");
const status = $("search-map-status");
const pin = $("search-pin");
let failedImage = "";
let destination = null;

const map = new ZoneMap({
  canvas,
  caption: $("search-map-caption"),
  status,
  playerView: true,
  markerScale: 0.55,
  span: 500,
  maxArtScale: 3,
  focus(at) {
    if (!destination) return at;
    return {
      x: (at.x + destination.x) / 2,
      y: (at.y + destination.y) / 2,
      span: Math.max(450, 1.4 * Math.max(Math.abs(at.x - destination.x), Math.abs(at.y - destination.y))),
    };
  },
  overlay(context, project) {
    if (!destination) return;
    const [x, y] = project(destination);
    context.save();
    context.beginPath();
    context.arc(x, y, 7, 0, 2 * Math.PI);
    context.lineWidth = 4;
    context.strokeStyle = "#111a16";
    context.stroke();
    context.lineWidth = 2;
    context.strokeStyle = "#ffd77b";
    context.stroke();
    context.restore();
  },
});

function placePin(point, bounds) {
  if (!point) {
    pin.hidden = true;
    return;
  }
  const { west_left_yards: left, west_right_yards: right, north_top_yards: top, north_bottom_yards: bottom } = bounds;
  const x = (left - point.west) / (left - right);
  const y = (top - point.north) / (top - bottom);
  pin.hidden = !(x >= 0 && x <= 1 && y >= 0 && y <= 1);
  pin.style.left = `${x * 100}%`;
  pin.style.top = `${y * 100}%`;
}

function offsets(point) {
  return point ? `${Math.abs(point.north)} yd ${point.north < 0 ? "S" : "N"} · `
    + `${Math.abs(point.west)} yd ${point.west < 0 ? "E" : "W"}` : "";
}

function localStatus(point) {
  if (!point) return "No viewpoint yet";
  if (point.target_seen) return "Target spotted";
  if (point.status === "checking") return "Checking viewpoint";
  if (point.waypoint_reached) return "Viewpoint checked";
  if (["interrupted", "needs_replan"].includes(point.status)) return "Search interrupted";
  return "Latest viewpoint";
}

export function updateMapSearch(character) {
  const coverage = character?.lifecycle?.search_map;
  const latest = coverage?.guesses?.at(-1);
  const local = coverage?.source === "local" || latest?.source === "local";
  const preview = character?.search_preview;
  const lookup = preview ? `${character.guid}:${preview.id}` : "";
  const submitted = Boolean(!local && preview && lookup !== failedImage
    && Date.now() / 1000 - preview.received_at < 120);
  const view = coverage?.view;
  const hasPlayerMap = Boolean(view?.origin && view.map === character?.map
    && view.zone === character.location?.zone_id && character.position);
  const hasMap = submitted || hasPlayerMap;
  $("map-search").hidden = !hasMap;
  $("overlay").dataset.search = String(hasMap);
  photo.hidden = !submitted;
  if (submitted || !hasMap) {
    map.clear();
    canvas.hidden = true;
    status.hidden = true;
  }
  if (!hasMap) {
    photo.removeAttribute("src");
    delete photo.dataset.lookup;
    pin.hidden = true;
    return;
  }

  const point = submitted ? preview.point : latest;
  if (submitted) {
    if (photo.dataset.lookup !== lookup) {
      photo.dataset.lookup = lookup;
      photo.onerror = () => {
        failedImage = lookup;
        updateMapSearch(character);
      };
      photo.src = `/api/characters/${encodeURIComponent(character.guid)}/submitted-map?id=${preview.id}`;
    }
    placePin(point, preview.bounds);
  } else {
    pin.hidden = true;
    destination = point ? { x: view.origin[0] + point.north, y: view.origin[1] + point.west } : null;
    map.update(character);
  }

  const plan = character.lifecycle?.plan;
  const searching = submitted || (plan?.skill === "explore_for" && plan.outcome_unknown)
    || character.lifecycle?.active_skills?.some(skill => skill.skill === "explore_for");
  $("search-heading").textContent = !searching ? "Last search" : local ? "Local search" : "Map search";
  $("search-status").textContent = submitted ? "Submitted map" : "Player map";
  $("search-target").textContent = submitted ? preview.target : point?.target || coverage.quest || "";
  $("search-waypoint").textContent = submitted
    ? point ? `Waypoint ${point.waypoint} · ${point.route}` : preview.phase === "failed" ? "No waypoint returned" : "Awaiting proposal"
    : local ? localStatus(point)
      : point ? point.status === "checking" ? "Checking waypoint" : "Latest waypoint" : "";
  $("search-offset").textContent = offsets(point);
  $("search-result").textContent = local ? point?.result || "" : "";
  $("search-orientation").textContent = "N ↑   W ←";
}
