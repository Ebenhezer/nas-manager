// Photo and video viewer for the Files page: prev/next with keys and swipes,
// zoom and pan (wheel, pinch, double-click), a slideshow and full screen.
// It shows the images and videos of the open folder; the gallery has its
// own viewer because that one is tied to library items.

import { icon } from "./gallery/util.js";

const box = document.getElementById("fx-viewer");
const stage = document.getElementById("fxv-stage");
const image = document.getElementById("fxv-image");
const video = document.getElementById("fxv-video");
const statusBox = document.getElementById("fxv-status");
const slideshowButton = document.getElementById("fxv-slideshow");

// Types browsers render natively; zooming in loads the original of these.
const BROWSER_IMAGES = /\.(jpe?g|png|gif|webp|bmp)$/i;
const MAX_ZOOM = 8;

const view = { scale: 1, x: 0, y: 0 };
let items = [];
let index = -1;
let urls = null;
let onClose = null;
let returnFocus = null;
let slideshowTimer = null;
let slideshowOn = false;
let wired = false;

function current() {
  return items[index] || null;
}

export function isViewerOpen() {
  return !box.classList.contains("d-none");
}

// ---------------------------------------------------------------------------
// Zoom and pan
// ---------------------------------------------------------------------------

function applyTransform() {
  image.style.transform = `translate(${view.x}px, ${view.y}px) scale(${view.scale})`;
  image.classList.toggle("is-zoomed", view.scale > 1);
  stage.classList.toggle("is-zoomed", view.scale > 1);
}

function resetZoom() {
  view.scale = 1;
  view.x = 0;
  view.y = 0;
  applyTransform();
}

// Zoom to ``scale`` keeping the stage point (cx, cy) fixed on screen.
function zoomTo(scale, cx, cy) {
  const item = current();
  if (!item || item.kind !== "image" || image.classList.contains("d-none")) return;
  const next = Math.max(1, Math.min(MAX_ZOOM, scale));
  const rect = stage.getBoundingClientRect();
  const px = (cx ?? rect.left + rect.width / 2) - (rect.left + rect.width / 2);
  const py = (cy ?? rect.top + rect.height / 2) - (rect.top + rect.height / 2);
  view.x = px - ((px - view.x) * next) / view.scale;
  view.y = py - ((py - view.y) * next) / view.scale;
  view.scale = next;
  if (next === 1) {
    view.x = 0;
    view.y = 0;
  }
  // The 1280 px preview gets blurry when zoomed: load the original once.
  if (next > 1.5 && image.dataset.full === "false" && BROWSER_IMAGES.test(item.name)) {
    image.dataset.full = "true";
    image.src = urls.contentUrl(item);
  }
  applyTransform();
}

function wireGestures() {
  stage.addEventListener(
    "wheel",
    (event) => {
      if (!isViewerOpen() || current()?.kind !== "image") return;
      event.preventDefault();
      zoomTo(view.scale * Math.exp(-event.deltaY * 0.0015), event.clientX, event.clientY);
    },
    { passive: false },
  );
  image.addEventListener("dblclick", (event) => zoomTo(view.scale > 1 ? 1 : 2.5, event.clientX, event.clientY));

  const pointers = new Map();
  let gesture = null;
  stage.addEventListener("pointerdown", (event) => {
    if (event.target.closest("button, a, video, .mx-lb-status")) return;
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    stage.setPointerCapture(event.pointerId);
    if (pointers.size === 2) {
      const [a, b] = Array.from(pointers.values());
      gesture = { type: "pinch", distance: Math.hypot(a.x - b.x, a.y - b.y), scale: view.scale };
    } else {
      gesture = { type: view.scale > 1 ? "pan" : "swipe", startX: event.clientX, startY: event.clientY, x: view.x, y: view.y };
    }
  });
  stage.addEventListener("pointermove", (event) => {
    if (!pointers.has(event.pointerId) || !gesture) return;
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (gesture.type === "pinch" && pointers.size === 2) {
      const [a, b] = Array.from(pointers.values());
      const distance = Math.hypot(a.x - b.x, a.y - b.y);
      zoomTo((gesture.scale * distance) / gesture.distance, (a.x + b.x) / 2, (a.y + b.y) / 2);
    } else if (gesture.type === "pan") {
      view.x = gesture.x + event.clientX - gesture.startX;
      view.y = gesture.y + event.clientY - gesture.startY;
      applyTransform();
    }
  });
  const endPointer = (event) => {
    if (!pointers.has(event.pointerId)) return;
    pointers.delete(event.pointerId);
    if (gesture && gesture.type === "swipe" && pointers.size === 0) {
      const dx = event.clientX - gesture.startX;
      const dy = event.clientY - gesture.startY;
      if (Math.abs(dx) > 60 && Math.abs(dx) > Math.abs(dy) * 1.5) step(dx < 0 ? 1 : -1);
      else if (dy > 120 && Math.abs(dy) > Math.abs(dx) * 1.5) requestClose();
    }
    if (pointers.size === 0) gesture = null;
  };
  stage.addEventListener("pointerup", endPointer);
  stage.addEventListener("pointercancel", endPointer);
}

// ---------------------------------------------------------------------------
// Showing an item
// ---------------------------------------------------------------------------

function showMessage(message, item) {
  statusBox.classList.remove("d-none");
  document.getElementById("fxv-message").textContent = message;
  document.getElementById("fxv-status-download").href = urls.downloadUrl(item);
}

function stopMedia() {
  video.pause();
  video.removeAttribute("src");
  video.removeAttribute("poster");
  video.load();
  video.classList.add("d-none");
  image.classList.add("d-none");
  image.removeAttribute("src");
  statusBox.classList.add("d-none");
}

function renderMedia(item) {
  stopMedia();
  resetZoom();
  if (item.kind === "image") {
    image.alt = item.name;
    image.dataset.full = "false";
    image.onerror = () => {
      // No preview could be made: show the original if the browser can.
      if (image.dataset.full === "false" && BROWSER_IMAGES.test(item.name)) {
        image.dataset.full = "true";
        image.src = urls.contentUrl(item);
        return;
      }
      image.classList.add("d-none");
      showMessage("This picture can't be shown in the browser. Use Download instead.", item);
    };
    image.src = urls.thumbUrl(item, "large");
    image.classList.remove("d-none");
  } else {
    video.onerror = () => {
      if (current() !== item) return;
      video.classList.add("d-none");
      showMessage("This video can't play in the browser. Use Download instead.", item);
    };
    video.poster = urls.thumbUrl(item, "large");
    video.src = urls.contentUrl(item);
    video.classList.remove("d-none");
    if (slideshowOn) video.play().catch(() => {});
  }
  for (const id of ["fxv-zoom-in", "fxv-zoom-out"]) document.getElementById(id).disabled = item.kind !== "image";
}

function show(next) {
  const item = items[next];
  if (!item) return;
  index = next;
  document.getElementById("fxv-title").textContent = item.name;
  const when = item.modified ? new Date(item.modified) : null;
  const date = when && !Number.isNaN(when.getTime()) ? ` · ${when.toLocaleString()}` : "";
  document.getElementById("fxv-counter").textContent = `${next + 1} of ${items.length}${date}`;
  document.getElementById("fxv-download").href = urls.downloadUrl(item);
  document.getElementById("fxv-prev").disabled = next <= 0;
  document.getElementById("fxv-next").disabled = next >= items.length - 1;
  renderMedia(item);
  // Preload the neighbours' previews.
  for (const near of [items[next + 1], items[next - 1]]) {
    if (near && near.kind === "image") new Image().src = urls.thumbUrl(near, "large");
  }
  scheduleSlide();
}

function step(delta) {
  const next = index + delta;
  if (next >= 0 && next < items.length) show(next);
  else if (slideshowOn) toggleSlideshow(false);
}

// ---------------------------------------------------------------------------
// Slideshow
// ---------------------------------------------------------------------------

function scheduleSlide() {
  window.clearTimeout(slideshowTimer);
  if (!slideshowOn) return;
  if (current()?.kind === "video" && !video.classList.contains("d-none")) return; // advances on "ended"
  const seconds = Number(document.getElementById("fxv-interval").value) || 5;
  slideshowTimer = window.setTimeout(() => step(1), seconds * 1000);
}

function toggleSlideshow(on = !slideshowOn) {
  slideshowOn = on;
  box.classList.toggle("is-slideshow", on);
  slideshowButton.replaceChildren(icon(on ? "pause" : "play", { size: 20 }));
  slideshowButton.setAttribute("aria-label", on ? "Pause slideshow" : "Start slideshow");
  if (on && current()?.kind === "video" && video.src) video.play().catch(() => {});
  scheduleSlide();
}

// ---------------------------------------------------------------------------
// Open / close
// ---------------------------------------------------------------------------

// The open viewer has its own history entry, so Back closes it (phones).
function requestClose() {
  if (window.history.state && window.history.state.fxViewer) window.history.back();
  else closeViewer();
}

export function closeViewer() {
  if (!isViewerOpen()) return;
  toggleSlideshow(false);
  stopMedia();
  box.classList.add("d-none");
  document.body.classList.remove("mx-lightbox-open");
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  const shown = current();
  index = -1;
  const target = (onClose && shown && onClose(shown)) || returnFocus;
  if (target && document.contains(target)) target.focus({ preventScroll: false });
}

function wire() {
  wired = true;
  wireGestures();
  document.getElementById("fxv-close").addEventListener("click", requestClose);
  document.getElementById("fxv-prev").addEventListener("click", () => step(-1));
  document.getElementById("fxv-next").addEventListener("click", () => step(1));
  document.getElementById("fxv-zoom-in").addEventListener("click", () => zoomTo(view.scale * 1.5));
  document.getElementById("fxv-zoom-out").addEventListener("click", () => zoomTo(view.scale / 1.5));
  slideshowButton.addEventListener("click", () => toggleSlideshow());
  document.getElementById("fxv-interval").addEventListener("change", scheduleSlide);
  document.getElementById("fxv-fullscreen").addEventListener("click", () => {
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    else if (box.requestFullscreen) box.requestFullscreen().catch(() => {});
  });
  video.addEventListener("ended", () => {
    if (slideshowOn) step(1);
  });
  window.addEventListener("popstate", () => {
    if (isViewerOpen() && !(window.history.state && window.history.state.fxViewer)) closeViewer();
  });
  box.addEventListener("keydown", (event) => {
    if (event.target.closest("select")) return;
    const keys = {
      ArrowLeft: () => step(-1),
      ArrowRight: () => step(1),
      Escape: () => requestClose(),
      " ": () => toggleSlideshow(),
      "+": () => zoomTo(view.scale * 1.5),
      "=": () => zoomTo(view.scale * 1.5),
      "-": () => zoomTo(view.scale / 1.5),
      0: () => resetZoom(),
      f: () => document.getElementById("fxv-fullscreen").click(),
      Home: () => show(0),
      End: () => show(items.length - 1),
    };
    if (event.target === video && (event.key === " " || event.key.startsWith("Arrow"))) return;
    const action = keys[event.key];
    if (!action || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.key === "Escape" && document.fullscreenElement) return; // the browser leaves full screen first
    event.preventDefault();
    event.stopPropagation();
    action();
  });
  // Keep Tab inside the dialog.
  box.addEventListener("keydown", (event) => {
    if (event.key !== "Tab") return;
    const focusable = Array.from(box.querySelectorAll("button:not([disabled]), a[href], select, video[controls]")).filter((node) => node.offsetParent !== null);
    if (!focusable.length) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });
}

// ``list`` holds file entries with ``kind`` "image" or "video"; ``options``
// gives their URLs: thumbUrl(entry, size), contentUrl(entry) (shown inline),
// downloadUrl(entry). ``onClose(entry)`` returns the element to focus.
export function openViewer(list, start, options) {
  if (!list[start]) return;
  if (!wired) wire();
  items = list;
  urls = options;
  onClose = options.onClose || null;
  if (!isViewerOpen()) {
    window.history.pushState({ fxViewer: true }, "", window.location.href);
    returnFocus = document.activeElement;
    box.classList.remove("d-none");
    document.body.classList.add("mx-lightbox-open");
  }
  show(start);
  box.focus();
}
