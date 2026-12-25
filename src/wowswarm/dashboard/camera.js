const panel = document.getElementById("viewer-camera");
const notice = document.getElementById("camera-notice");
const buttons = panel.querySelectorAll("button[data-camera-action]");
const local = ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
let target;
let pending = false;
let orbitPaused = false;

export function setCameraTarget(viewer, selected) {
  const active = local && viewer.camera_controls && viewer.status === "attached"
    && viewer.guid === selected;
  const next = active ? { guid: viewer.guid, sequence: viewer.sequence } : null;
  if (target?.guid !== next?.guid || target?.sequence !== next?.sequence) {
    target = next;
    orbitPaused = false;
    notice.textContent = "";
  }
  panel.hidden = !active;
}

async function cameraCommand(action) {
  if (!target || pending) return;
  const requested = target;
  pending = true;
  for (const button of buttons) button.disabled = true;
  notice.textContent = "Adjusting camera…";
  try {
    const response = await fetch("/api/viewer/camera", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...requested, action }),
      signal: AbortSignal.timeout(3000),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Camera adjustment failed.");
    if (!(await cameraApplied(requested, result.id))) return;
    if (action.startsWith("orbit_")) orbitPaused = true;
    if (action === "recenter") orbitPaused = false;
    notice.textContent = orbitPaused
      ? "Heading follow paused. Recenter to return behind the agent."
      : "Camera adjusted.";
  } catch (error) {
    if (target === requested) notice.textContent = error.message;
  } finally {
    pending = false;
    for (const button of buttons) button.disabled = false;
  }
}

async function cameraApplied(requested, id) {
  const deadline = performance.now() + 4500;
  while (target === requested && performance.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, 250));
    const response = await fetch("/api/viewer", { signal: AbortSignal.timeout(2000) });
    if (!response.ok) throw new Error("Could not check the camera adjustment.");
    const viewer = await response.json();
    if (viewer.guid !== requested.guid || viewer.sequence !== requested.sequence) return false;
    const command = viewer.camera_command;
    if (command?.id === id && command.state === "applied") return true;
    if (command?.id === id && command.state === "failed") {
      throw new Error("The viewer could not apply that adjustment.");
    }
  }
  if (target !== requested) return false;
  throw new Error("The viewer did not confirm the adjustment.");
}

for (const button of buttons) {
  button.addEventListener("click", () => cameraCommand(button.dataset.cameraAction));
}
