// Uploads into the caller's personal library: into the folder being browsed
// when that folder is writable, into Albums/<name> (and the album) while an
// album is open, otherwise into the default YYYY/MM folders.
//
// Files go through one queue, one at a time; the panel (#mx-uploads) shows
// each file's state, the overall progress, speed and time left, and lets the
// user cancel. Uploads started while others run are added to the queue.

import { getCsrfToken } from "../api.js";
import { formatBytes } from "../format.js";
import { album, hooks, locationIsWritable, page, state } from "./state.js";
import { API, el, plural, showError, showInfo } from "./util.js";

const status = document.getElementById("mx-upload-status");
const panel = document.getElementById("mx-uploads");
const titleEl = document.getElementById("mx-uploads-title");
const destEl = document.getElementById("mx-uploads-dest");
const summaryEl = document.getElementById("mx-uploads-summary");
const barEl = document.getElementById("mx-uploads-bar");
const fillEl = document.getElementById("mx-uploads-fill");
const listEl = document.getElementById("mx-uploads-list");
const cancelBtn = document.getElementById("mx-uploads-cancel");
const hideBtn = document.getElementById("mx-uploads-hide");
const closeBtn = document.getElementById("mx-uploads-close");

const SPEED_WINDOW_MS = 5000;
const STATE_TEXT = {
  queued: "Waiting",
  uploading: "",
  processing: "Processing…",
  done: "✓ Done",
  failed: "✗ Failed",
  cancelled: "Cancelled",
};

const queue = []; // { file, target, state, sent, error, row, rowBar, rowState }
let running = false;
let current = null; // the entry being sent
let currentRequest = null;
let cancelling = false;
let samples = []; // [{ t, bytes }] of total bytes sent, for the speed
let hidden = false;

// ---------------------------------------------------------------------------
// Where uploads land
// ---------------------------------------------------------------------------

// { folder, albumId, label }: folder is null for the server's default
// (dated folders, or the album's folder when albumId is set).
export function uploadTarget() {
  const loc = state.location;
  if (loc.type === "album" && loc.albumId) {
    const entry = album(loc.albumId);
    return { folder: null, albumId: loc.albumId, label: `album “${entry ? entry.name : "album"}”` };
  }
  if (locationIsWritable()) {
    const folder = loc.folder;
    return { folder, albumId: null, label: folder ? `“${folder.split("/").pop()}”` : "the top folder of your library" };
  }
  return { folder: null, albumId: null, label: "your library (dated folders)" };
}

export function uploadTargetLabel() {
  return uploadTarget().label;
}

// ---------------------------------------------------------------------------
// One request
// ---------------------------------------------------------------------------

function uploadOne(entry, onProgress, onSent) {
  return new Promise((resolve, reject) => {
    const { file, target } = entry;
    const form = new FormData();
    form.append("file", file, file.name);
    if (file.lastModified) form.append("taken_at", new Date(file.lastModified).toISOString());
    if (target.albumId) {
      form.append("album_id", String(target.albumId));
    } else if (target.folder !== null) {
      // "/" is the library's top folder; leaving it out means YYYY/MM.
      form.append("path", target.folder || "/");
    }
    const request = new XMLHttpRequest();
    currentRequest = request;
    request.open("POST", `${API}/upload`);
    request.setRequestHeader("X-CSRF-Token", getCsrfToken());
    request.upload.addEventListener("progress", (event) => {
      if (event.lengthComputable) onProgress(Math.min(event.loaded, event.total) / event.total);
    });
    // Every byte is out; the server now indexes the file and makes thumbnails.
    request.upload.addEventListener("load", onSent);
    request.addEventListener("load", () => {
      if (request.status >= 200 && request.status < 300) {
        resolve();
        return;
      }
      let message = `HTTP ${request.status}`;
      try {
        message = JSON.parse(request.responseText).error.message;
      } catch (_ignored) {
        // keep the status code
      }
      reject(new Error(message));
    });
    request.addEventListener("error", () => reject(new Error("Network error")));
    request.addEventListener("abort", () => reject(new Error("cancelled")));
    request.send(form);
  });
}

// ---------------------------------------------------------------------------
// Panel
// ---------------------------------------------------------------------------

function formatDuration(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 60) return `${Math.max(1, Math.round(seconds))} s`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

function addRow(entry) {
  const name = el("div", { className: "mx-uploads-name text-truncate", text: entry.file.name, title: entry.file.name });
  const size = el("span", { className: "text-body-secondary", text: formatBytes(entry.file.size) });
  entry.rowState = el("span", { className: "mx-uploads-state ms-auto text-nowrap", text: STATE_TEXT.queued });
  const fill = el("div", { className: "progress-bar" });
  entry.rowBar = el("div", { className: "progress mx-uploads-rowbar d-none", attrs: { "aria-hidden": "true" } }, fill);
  entry.rowFill = fill;
  entry.rowError = el("div", { className: "small text-danger text-break d-none" });
  entry.row = el(
    "li",
    { className: "mx-uploads-row" },
    el("div", { className: "d-flex align-items-baseline gap-2" }, name, size, entry.rowState),
    entry.rowBar,
    entry.rowError,
  );
  listEl.append(entry.row);
}

function setEntryState(entry, value, error = "") {
  entry.state = value;
  entry.error = error;
  let text = STATE_TEXT[value];
  if (value === "uploading") text = `${Math.round((entry.sent / Math.max(entry.file.size, 1)) * 100)}%`;
  entry.rowState.textContent = text;
  entry.rowState.className = `mx-uploads-state ms-auto text-nowrap${value === "failed" ? " text-danger" : value === "done" ? " text-success" : ""}`;
  entry.rowBar.classList.toggle("d-none", value !== "uploading" && value !== "processing");
  entry.rowFill.style.width = `${value === "processing" ? 100 : Math.round((entry.sent / Math.max(entry.file.size, 1)) * 100)}%`;
  entry.rowError.textContent = error;
  entry.rowError.classList.toggle("d-none", !error);
}

function totals() {
  let total = 0;
  let sent = 0;
  const counts = { done: 0, failed: 0, cancelled: 0, finished: 0 };
  for (const entry of queue) {
    total += entry.file.size;
    if (entry.state === "done" || entry.state === "failed" || entry.state === "cancelled") {
      counts[entry.state] += 1;
      counts.finished += 1;
      sent += entry.file.size;
    } else {
      sent += entry.sent;
    }
  }
  return { total, sent, ...counts };
}

function speed() {
  if (samples.length < 2) return 0;
  const first = samples[0];
  const last = samples[samples.length - 1];
  const seconds = (last.t - first.t) / 1000;
  return seconds > 0.25 ? (last.bytes - first.bytes) / seconds : 0;
}

function recordSample(bytes) {
  const now = performance.now();
  samples.push({ t: now, bytes });
  while (samples.length > 2 && now - samples[0].t > SPEED_WINDOW_MS) samples.shift();
}

function renderSummary() {
  const t = totals();
  const percent = t.total ? Math.round((t.sent / t.total) * 100) : 100;
  fillEl.style.width = `${percent}%`;
  barEl.setAttribute("aria-valuenow", String(percent));
  if (running) {
    const position = Math.min(t.finished + 1, queue.length);
    titleEl.textContent = `Uploading ${position} of ${queue.length}`;
    destEl.textContent = current ? `To ${current.target.label}` : "";
    const parts = [`${formatBytes(t.sent)} of ${formatBytes(t.total)}`];
    const rate = speed();
    if (current && current.state === "processing") parts.push("processing on the NAS…");
    else if (rate > 0) {
      parts.push(`${formatBytes(rate)}/s`);
      const left = formatDuration((t.total - t.sent) / rate);
      if (left) parts.push(`about ${left} left`);
    }
    summaryEl.textContent = parts.join(" · ");
    setStatusLine(`Uploading ${position} of ${queue.length} · ${percent}%`);
  } else {
    const parts = [`Uploaded ${plural(t.done, "file")}`];
    if (t.failed) parts.push(`${t.failed} failed`);
    if (t.cancelled) parts.push(`${t.cancelled} cancelled`);
    titleEl.textContent = parts.join(", ");
    destEl.textContent = "";
    summaryEl.textContent = `${formatBytes(queue.filter((e) => e.state === "done").reduce((sum, e) => sum + e.file.size, 0))} uploaded`;
    setStatusLine(hidden && queue.length ? titleEl.textContent : "");
  }
  cancelBtn.classList.toggle("d-none", !running);
  hideBtn.classList.toggle("d-none", !running);
  closeBtn.classList.toggle("d-none", running);
}

function setStatusLine(text) {
  status.replaceChildren();
  if (!text) return;
  status.append(
    el("button", {
      className: "btn btn-link btn-sm p-0 mx-upload-link",
      text,
      title: "Show upload details",
      on: { click: () => showPanel() },
    }),
  );
}

function showPanel() {
  hidden = false;
  panel.classList.remove("d-none");
  renderSummary();
}

function hidePanel() {
  hidden = true;
  panel.classList.add("d-none");
  renderSummary();
}

function closePanel() {
  if (running) return;
  queue.length = 0;
  listEl.replaceChildren();
  hidden = false;
  panel.classList.add("d-none");
  setStatusLine("");
}

function warnBeforeLeaving(event) {
  event.preventDefault();
  event.returnValue = "";
}

// ---------------------------------------------------------------------------
// Queue
// ---------------------------------------------------------------------------

async function drain() {
  running = true;
  cancelling = false;
  samples = [];
  window.addEventListener("beforeunload", warnBeforeLeaving);
  const albumsTouched = new Set();
  let next;
  while ((next = queue.find((entry) => entry.state === "queued"))) {
    current = next;
    const base = totals().sent;
    recordSample(base);
    setEntryState(next, "uploading");
    renderSummary();
    try {
      await uploadOne(
        next,
        (fraction) => {
          next.sent = Math.round(fraction * next.file.size);
          recordSample(base + next.sent);
          setEntryState(next, "uploading");
          renderSummary();
        },
        () => {
          next.sent = next.file.size;
          setEntryState(next, "processing");
          renderSummary();
        },
      );
      setEntryState(next, "done");
      if (next.target.albumId) albumsTouched.add(next.target.albumId);
    } catch (error) {
      if (cancelling) setEntryState(next, "cancelled");
      else setEntryState(next, "failed", error.message);
    }
    next.sent = 0;
    if (cancelling) {
      for (const entry of queue) if (entry.state === "queued") setEntryState(entry, "cancelled");
    }
  }
  current = null;
  currentRequest = null;
  running = false;
  window.removeEventListener("beforeunload", warnBeforeLeaving);
  renderSummary();
  const t = totals();
  if (t.done) showInfo(`Uploaded ${plural(t.done, "file")}.`);
  if (t.failed) showError(`${plural(t.failed, "file")} could not be uploaded; see the upload panel for the reasons.`);
  await Promise.all([hooks.reloadLibraries(), hooks.reload(), albumsTouched.size ? hooks.reloadAlbums() : null]);
}

function cancelAll() {
  if (!running) return;
  cancelling = true;
  for (const entry of queue) if (entry.state === "queued") setEntryState(entry, "cancelled");
  if (currentRequest) currentRequest.abort();
  renderSummary();
}

export function uploadFiles(fileList) {
  if (!page.canWrite) return;
  const files = Array.from(fileList);
  if (!files.length) return;
  // A new batch once the previous one has finished.
  if (!running && queue.length) {
    queue.length = 0;
    listEl.replaceChildren();
  }
  const target = uploadTarget();
  for (const file of files) {
    const entry = { file, target, state: "queued", sent: 0, error: "" };
    queue.push(entry);
    addRow(entry);
  }
  if (!hidden) panel.classList.remove("d-none");
  renderSummary();
  if (!running) drain().catch((error) => showError(error.message));
}

export function wireUploads() {
  if (!page.canWrite) return;
  const input = document.getElementById("mx-upload-input");
  document.getElementById("mx-upload").addEventListener("click", () => input.click());
  input.addEventListener("change", () => {
    if (input.files && input.files.length) uploadFiles(input.files);
    input.value = "";
  });
  cancelBtn.addEventListener("click", cancelAll);
  hideBtn.addEventListener("click", hidePanel);
  closeBtn.addEventListener("click", closePanel);
}
