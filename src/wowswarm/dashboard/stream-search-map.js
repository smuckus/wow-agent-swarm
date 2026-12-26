const $ = id => document.getElementById(id);
const photo = $("submitted-map");
const grid = $("search-grid");
const pin = $("search-pin");
const colors = {
  "?": "#17221e", "=": "#6a6543", ".": "#4b877e", "+": "#4b8a60",
  "@": "#80e9f1", G: "#b39ae0",
};
let failedImage = "";

function drawCoverage(rows, point) {
  const context = grid.getContext("2d");
  const columns = Math.max(...rows.map(row => row.length));
  const width = grid.width / columns;
  const height = grid.height / rows.length;
  context.clearRect(0, 0, grid.width, grid.height);
  rows.forEach((row, y) => [...row].forEach((symbol, x) => {
    context.fillStyle = colors[symbol] || colors["?"];
    context.fillRect(x * width, y * height, width - 1, height - 1);
  }));
  if (point?.cell) {
    const [y, x] = point.cell;
    context.strokeStyle = "#ffd77b";
    context.lineWidth = 4;
    context.strokeRect(x * width + 2, y * height + 2, width - 5, height - 5);
  }
}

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

export function updateMapSearch(character) {
  const preview = character?.search_preview;
  const lookup = preview ? `${character.guid}:${preview.id}` : "";
  const submitted = Boolean(preview && lookup !== failedImage
    && Date.now() / 1000 - preview.received_at < 120);
  const coverage = character?.lifecycle?.search_map;
  const rows = coverage?.view?.map === character?.map ? coverage?.local_map?.rows : null;
  const hasMap = submitted || Boolean(rows?.length && rows.some(row => row.length));
  $("map-search").hidden = !hasMap;
  $("overlay").dataset.search = String(hasMap);
  if (!hasMap) {
    photo.hidden = true;
    photo.removeAttribute("src");
    delete photo.dataset.lookup;
    return;
  }
  const point = submitted ? preview.point : coverage.guesses?.at(-1);
  photo.hidden = !submitted;
  grid.hidden = submitted;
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
    drawCoverage(rows, point);
  }

  $("search-status").textContent = submitted ? "Submitted map" : "Reported coverage";
  $("search-target").textContent = submitted ? preview.target : point?.target || coverage.quest || "";
  $("search-waypoint").textContent = submitted
    ? point ? `Waypoint ${point.waypoint} · ${point.route}` : preview.phase === "failed" ? "No waypoint returned" : "Awaiting proposal"
    : point ? point.status === "checking" ? "Checking waypoint" : "Latest waypoint" : "";
  $("search-offset").textContent = offsets(point);
  $("search-orientation").textContent = submitted ? "N ↑   W ←" : "N ↑   W →";
}
