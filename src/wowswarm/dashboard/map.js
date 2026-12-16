// Default: approximate control points on Syrio's fan maps (see maps/NOTICE.md).
// These are schematic maps; never use these projections for game navigation.
// useClientArt swaps in the user's own client maps (scripts/server zone-art),
// whose WorldMapArea frames make projection exact.
export const WORLD = { width: 1480, height: 1000, clientArt: false };
export const CONTINENTS = [
  { id: 1, name: "Kalimdor", x: 80, y: 90, width: 580, height: 819,
    image: "/maps/kalimdor.svg",
    anchors: [[10100, 2450, 145 / 482, 55 / 680], [1630, -4375, 355 / 482, 280 / 680], [-1275, 125, 233 / 482, 418 / 680]] },
  { id: 0, name: "Eastern Kingdoms", x: 900, y: 90, width: 465, height: 819,
    image: "/maps/eastern-kingdoms.svg",
    anchors: [[-8833, 626, 260 / 595, 782 / 1049], [1586, 239, 272 / 595, 363 / 1049], [-4918, -940, 314 / 595, 640 / 1049]] },
];
export function useClientArt(continents) {
  // Both continents or neither: a mixed world would place pins inconsistently.
  const art = new Map(continents.map(c => [c.map, c]));
  if (!CONTINENTS.every(c => art.has(c.id))) return false;
  const width = 740, height = width * 668 / 1002;
  Object.assign(WORLD, { width: width * 2, height, clientArt: true });
  for (const continent of CONTINENTS) {
    const { bounds, art: image } = art.get(continent.id);
    Object.assign(continent, { x: continent.id === 1 ? 0 : width, y: 0, width, height, image, frame: bounds });
  }
  return true;
}
export function project(character) {
  const continent = CONTINENTS.find(c => c.id === character.map);
  if (!continent || !character.position) return null;
  const { x, y } = character.position;
  if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
  if (continent.frame) {
    const { left, right, top, bottom } = continent.frame;
    const u = (left - y) / (left - right), v = (top - x) / (top - bottom);
    if (u < 0 || u > 1 || v < 0 || v > 1) return null;
    return { x: continent.x + u * continent.width, y: continent.y + v * continent.height };
  }
  const [a, b, c] = continent.anchors;
  const denominator = (b[1] - c[1]) * (a[0] - c[0]) + (c[0] - b[0]) * (a[1] - c[1]);
  const wa = ((b[1] - c[1]) * (x - c[0]) + (c[0] - b[0]) * (y - c[1])) / denominator;
  const wb = ((c[1] - a[1]) * (x - c[0]) + (a[0] - c[0]) * (y - c[1])) / denominator;
  const wc = 1 - wa - wb;
  const u = wa * a[2] + wb * b[2] + wc * c[2];
  const v = wa * a[3] + wb * b[3] + wc * c[3];
  if (u < 0 || u > 1 || v < 0 || v > 1) return null;
  return { x: continent.x + u * continent.width, y: continent.y + v * continent.height };
}
// Stable leaders and a spatial hash keep nearby pins apart in screen pixels.
// Each group's anchor stays fixed; moving its centroid could overlap its neighbor.
export function cluster(points, gap = 30) {
  const bins = new Map(), groups = [];
  for (const point of [...points].sort((a, b) => a.character.guid.localeCompare(b.character.guid))) {
    const bx = Math.floor(point.x / gap), by = Math.floor(point.y / gap);
    let nearby = null;
    for (let dx = -1; dx <= 1 && !nearby; dx++) {
      for (let dy = -1; dy <= 1 && !nearby; dy++) {
        for (const group of bins.get(`${bx + dx},${by + dy}`) || []) {
          if (Math.hypot(group.x - point.x, group.y - point.y) < gap) { nearby = group; break; }
        }
      }
    }
    if (nearby) nearby.members.push(point.character);
    else {
      const group = { x: point.x, y: point.y, members: [point.character] };
      groups.push(group);
      const key = `${bx},${by}`;
      if (!bins.has(key)) bins.set(key, []);
      bins.get(key).push(group);
    }
  }
  return groups;
}
