const node = id => document.getElementById(id);

export function displayVision(data) {
  const panel = node("vision");
  panel.hidden = !data;
  node("overlay").hidden = !!data;
  if (!data) {
    delete panel.dataset.last;
    return false;
  }
  node("pilot").textContent = data.name;
  node("pilot-model").textContent = data.model;
  const reading = data.phase === "reading";
  node("pilot-phase").textContent = reading ? "Reading frame " + data.turn : "Watching game";
  panel.dataset.reading = reading;
  const last = data.history[0];
  const signature = JSON.stringify(data.history);
  if (panel.dataset.last === signature) return true;
  panel.dataset.last = signature;
  node("turn").textContent = last ? "Move " + last.turn : "";
  node("key").textContent = last?.key || "…";
  node("key-action").textContent = last?.action || "First look";
  node("timing").textContent = last
    ? (last.key === "—" ? "No key sent" : "Key sent") + "   ·   " + (last.ms / 1000).toFixed(2) + " s inference"
    : "Waiting for the first decision";
  node("sighting").textContent = data.observation;
  node("intent").textContent = data.reason;
  node("key-history").replaceChildren(...[...data.history].reverse().map(item => {
    const li = document.createElement("li");
    const kbd = document.createElement("kbd");
    kbd.textContent = item.key;
    const span = document.createElement("span");
    span.textContent = item.action;
    li.append(kbd, span);
    return li;
  }));
  return true;
}
