const panel = document.getElementById("live-panel");
const video = document.getElementById("live-video");
const status = document.getElementById("live-status");
const expand = document.getElementById("live-expand");
const playlist = "/live/index.m3u8";
let generation = 0;
let player;
let retry;
let library;

function loadLibrary() {
  library ||= new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = "/live/hls.min.js";
    script.onload = () => resolve(window.Hls);
    script.onerror = () => {
      script.remove();
      reject(new Error("Player unavailable"));
    };
    document.head.append(script);
  }).catch(error => {
    library = undefined;
    throw error;
  });
  return library;
}

function resetPlayback() {
  clearTimeout(retry);
  video.onerror = null;
  player?.destroy();
  player = undefined;
  video.removeAttribute("src");
  video.load();
}

async function play(session) {
  const reconnect = () => {
    if (session !== generation) return;
    resetPlayback();
    status.textContent = "Waiting for the WoW stream…";
    retry = setTimeout(() => play(session), 3000);
  };
  if (video.canPlayType("application/vnd.apple.mpegurl")) {
    video.onerror = reconnect;
    video.src = playlist;
    return;
  }
  try {
    const Hls = await loadLibrary();
    if (session !== generation) return;
    if (!Hls?.isSupported()) {
      status.textContent = "This browser does not support live playback.";
      return;
    }
    player = new Hls({ enableWorker: false });
    player.on(Hls.Events.ERROR, (_, error) => {
      if (error.fatal) reconnect();
    });
    player.loadSource(playlist);
    player.attachMedia(video);
  } catch (_) {
    reconnect();
  }
}

video.addEventListener("playing", () => { status.textContent = ""; });

function resizeLive(expanded) {
  panel.close();
  if (expanded) {
    panel.showModal();
  } else {
    panel.show();
  }
  expand.textContent = expanded ? "Minimize video" : "Expand video";
  expand.focus({ preventScroll: true });
}

expand.addEventListener("click", () => resizeLive(!panel.matches(":modal")));
panel.addEventListener("keydown", event => {
  if (event.key === "Escape" && panel.matches(":modal")) event.stopPropagation();
});
panel.addEventListener("cancel", event => {
  event.preventDefault();
  resizeLive(false);
});

export function closeLive() {
  if (panel.hidden) return;
  generation++;
  panel.close();
  panel.hidden = true;
  expand.textContent = "Expand video";
  resetPlayback();
}

export function liveButton() {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "watch-button";
  button.textContent = "Live stream";
  button.setAttribute("aria-controls", panel.id);
  button.setAttribute("aria-expanded", String(!panel.hidden));
  button.addEventListener("click", () => {
    if (panel.hidden) {
      panel.hidden = false;
      panel.show();
      status.textContent = "Connecting to the WoW stream…";
      play(++generation);
    } else {
      closeLive();
    }
    button.setAttribute("aria-expanded", String(!panel.hidden));
  });
  return button;
}
