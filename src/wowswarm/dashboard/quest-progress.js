export function questProgressRows(quest, inventory) {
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
