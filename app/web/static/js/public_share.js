// Public share page (Phase 17): anonymous browsing of the public folder.
// Folders open in place (?path= keeps deep links and the back button
// working); files and whole folders (ZIP) download.
//
// Phase 19: top-level folders marked protected open only with an access
// code. Opening one shows an unlock form; once unlocked the visitor has full
// control inside it (upload, new folder, rename, delete, change the code,
// delete the folder). The unlock lives in an HttpOnly cookie, so this page
// only ever learns whether a request was allowed.

import { getCsrfToken } from "./api.js";
import { formatBytes } from "./format.js";

const API = "/api/v1/public/share";
const PROTECTED = "/api/v1/public/protected";

const body = document.getElementById("ps-body");
const breadcrumb = document.getElementById("ps-breadcrumb");
const zipLink = document.getElementById("ps-zip");
const message = document.getElementById("ps-message");
const empty = document.getElementById("ps-empty");
const table = document.querySelector(".public-share-table").closest(".table-responsive");
const newButton = document.getElementById("ps-new");
const tools = document.getElementById("ps-tools");
const usage = document.getElementById("ps-usage");
const unlockForm = document.getElementById("ps-unlock");
const unlockTitle = document.getElementById("ps-unlock-title");
const unlockCode = document.getElementById("ps-unlock-code");
const unlockError = document.getElementById("ps-unlock-error");
const uploadInput = document.getElementById("ps-upload-input");

const state = {
  path: "",
  // Protected folders at the top of the share: lower-cased name -> { id, name }.
  protected: new Map(),
  rootLoaded: false,
  policy: null,
  // The protected folder being shown, if any: { id, name, inner }.
  folder: null,
};

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

function currentPath() {
  return (new URLSearchParams(window.location.search).get("path") || "").replace(/^\/+|\/+$/g, "");
}

function pageUrl(path) {
  return path ? `/public?${new URLSearchParams({ path })}` : "/public";
}

function node(tag, { className = "", text = "", attrs = {} } = {}, ...children) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text) element.textContent = text;
  for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, value);
  element.append(...children);
  return element;
}

function showMessage(text, kind = "warning") {
  message.textContent = text;
  message.className = `alert alert-${kind} m-3`;
}

function clearMessage() {
  message.className = "alert d-none m-3";
}

function fmtTime(value) {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString();
}

function join(...parts) {
  return parts.filter(Boolean).join("/");
}

async function request(url, { method = "GET", json, raw, headers = {} } = {}) {
  const options = { method, headers: { Accept: "application/json", ...headers } };
  if (method !== "GET") options.headers["X-CSRF-Token"] = getCsrfToken();
  if (json !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(json);
  } else if (raw !== undefined) {
    options.headers["Content-Type"] = "application/octet-stream";
    options.body = raw;
  }
  const response = await fetch(url, options);
  const text = await response.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch (_ignored) {
    data = null;
  }
  if (!response.ok) {
    const error = new Error((data && data.error && data.error.message) || `Request failed (${response.status})`);
    error.status = response.status;
    error.code = data && data.error ? data.error.code : null;
    error.retryAfter = response.headers.get("Retry-After");
    throw error;
  }
  return data;
}

function explain(error) {
  if (error.status === 429) {
    return `${error.message}${error.retryAfter ? ` (about ${Math.ceil(Number(error.retryAfter) / 60)} min)` : ""}`;
  }
  if (error.status === undefined) return "Could not reach the server. Check your connection and try again.";
  return error.message;
}

// ---------------------------------------------------------------------------
// Dialog (Bootstrap modal with fields)
// ---------------------------------------------------------------------------

const dialogEl = document.getElementById("ps-dialog");
const dialogForm = document.getElementById("ps-dialog-form");
const dialogBody = document.getElementById("ps-dialog-body");
const dialogTitle = document.getElementById("ps-dialog-title");
const dialogOk = document.getElementById("ps-dialog-ok");
let dialogSubmit = null;

// fields: [{ name, label, type, value, help }]. onSubmit(values) may throw an
// Error whose message is shown in the dialog; resolve to close it.
function openDialog({ title, intro = "", fields = [], ok = "OK", danger = false, onSubmit }) {
  dialogTitle.textContent = title;
  const error = node("div", { className: "alert alert-danger d-none py-2 small", attrs: { role: "alert" } });
  const parts = [];
  if (intro) parts.push(node("p", { className: "mb-3", text: intro }));
  for (const field of fields) {
    const id = `ps-field-${field.name}`;
    const input = node("input", {
      className: "form-control",
      attrs: { id, name: field.name, type: field.type || "text", autocomplete: field.type === "password" ? "new-password" : "off" },
    });
    if (field.value) input.value = field.value;
    if (field.required !== false) input.required = true;
    const group = node("div", { className: "mb-3" }, node("label", { className: "form-label", text: field.label, attrs: { for: id } }), input);
    if (field.help) group.append(node("div", { className: "form-text", text: field.help }));
    parts.push(group);
  }
  parts.push(error);
  dialogBody.replaceChildren(...parts);
  dialogOk.textContent = ok;
  dialogOk.className = `btn ${danger ? "btn-danger" : "btn-primary"}`;
  const modal = bootstrap.Modal.getOrCreateInstance(dialogEl);
  dialogSubmit = async () => {
    const values = Object.fromEntries(new FormData(dialogForm).entries());
    error.classList.add("d-none");
    dialogOk.disabled = true;
    try {
      await onSubmit(values);
      modal.hide();
    } catch (exc) {
      error.textContent = explain(exc);
      error.classList.remove("d-none");
    } finally {
      dialogOk.disabled = false;
    }
  };
  dialogEl.addEventListener("shown.bs.modal", () => dialogBody.querySelector("input")?.focus(), { once: true });
  modal.show();
}

dialogForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (dialogSubmit) dialogSubmit();
});

// ---------------------------------------------------------------------------
// Navigation and rendering
// ---------------------------------------------------------------------------

function navigate(path, { push = true } = {}) {
  if (push) window.history.pushState({ path }, "", pageUrl(path));
  load(path);
}

function folderLink(label, path) {
  const link = node("a", { text: label, attrs: { href: pageUrl(path) } });
  link.addEventListener("click", (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.button !== 0) return;
    event.preventDefault();
    navigate(path);
  });
  return link;
}

function renderBreadcrumb(path, lockedName = null) {
  const parts = path ? path.split("/") : [];
  const items = [["Public", ""], ...parts.map((part, index) => [part, parts.slice(0, index + 1).join("/")])];
  breadcrumb.replaceChildren(
    ...items.map(([label, target], index) => {
      const last = index === items.length - 1;
      const text = index === 1 && lockedName ? `🔒 ${label}` : label;
      return node(
        "li",
        { className: `breadcrumb-item${last ? " active text-truncate" : ""}`, attrs: last ? { "aria-current": "page" } : {} },
        last ? text : folderLink(text, target),
      );
    }),
  );
  document.title = `${parts.length ? parts[parts.length - 1] : "Public files"} · ${document.title.split(" · ").pop()}`;
}

function setMode(mode) {
  // mode: "open" (ordinary folder), "inside" (unlocked protected), "locked", "error"
  table.classList.toggle("d-none", mode === "locked" || mode === "error");
  unlockForm.classList.toggle("d-none", mode !== "locked");
  tools.classList.toggle("d-none", mode !== "inside");
  usage.classList.toggle("d-none", mode !== "inside");
  newButton.classList.toggle("d-none", !(mode === "open" && state.path === "" && state.policy && state.policy.visitor_create));
  zipLink.classList.add("d-none");
  empty.classList.add("d-none");
}

function openRow(entry) {
  const icon = node("span", { className: "public-share-icon", text: entry.is_dir ? "📁" : "📄", attrs: { "aria-hidden": "true" } });
  const fileUrl = `${API}/file?${new URLSearchParams({ path: entry.path })}`;
  const zipUrl = `${API}/zip?${new URLSearchParams({ path: entry.path })}`;
  const name = entry.is_dir ? folderLink(entry.name, entry.path) : node("a", { text: entry.name, attrs: { href: fileUrl, download: entry.name } });
  const action = entry.is_dir
    ? node("a", { className: "btn btn-sm btn-outline-secondary", text: "ZIP", attrs: { href: zipUrl, download: "", title: `Download “${entry.name}” as a ZIP` } })
    : node("a", { className: "btn btn-sm btn-outline-secondary", text: "Download", attrs: { href: fileUrl, download: entry.name } });
  return node(
    "tr",
    {},
    node("td", {}, node("span", { className: "public-share-name" }, icon, name)),
    node("td", { className: "d-none d-sm-table-cell text-body-secondary small", text: fmtTime(entry.modified) }),
    node("td", { className: "text-end text-nowrap", text: entry.is_dir ? "" : formatBytes(entry.size) }),
    node("td", { className: "text-end" }, action),
  );
}

function lockedRow(entry) {
  const icon = node("span", { className: "public-share-icon", text: "🔒", attrs: { "aria-hidden": "true" } });
  const link = folderLink(entry.name, entry.path);
  link.setAttribute("title", "Protected: opens with its access code");
  const open = node("button", { className: "btn btn-sm btn-outline-primary", text: "Unlock", attrs: { type: "button" } });
  open.addEventListener("click", () => navigate(entry.path));
  return node(
    "tr",
    { className: "ps-locked" },
    node("td", {}, node("span", { className: "public-share-name" }, icon, link, node("span", { className: "visually-hidden", text: " (protected)" }))),
    node("td", { className: "d-none d-sm-table-cell text-body-secondary small", text: "Protected" }),
    node("td", { className: "text-end" }),
    node("td", { className: "text-end" }, open),
  );
}

function insideRow(entry) {
  const folder = state.folder;
  const sharePath = join(folder.name, entry.path);
  const icon = node("span", { className: "public-share-icon", text: entry.is_dir ? "📁" : "📄", attrs: { "aria-hidden": "true" } });
  const fileUrl = `${PROTECTED}/${encodeURIComponent(folder.id)}/file?${new URLSearchParams({ path: entry.path })}`;
  const zipUrl = `${PROTECTED}/${encodeURIComponent(folder.id)}/zip?${new URLSearchParams({ path: entry.path })}`;
  const name = entry.is_dir ? folderLink(entry.name, sharePath) : node("a", { text: entry.name, attrs: { href: fileUrl, download: entry.name } });
  const download = entry.is_dir
    ? node("a", { className: "btn btn-sm btn-outline-secondary", text: "ZIP", attrs: { href: zipUrl, download: "" } })
    : node("a", { className: "btn btn-sm btn-outline-secondary", text: "Download", attrs: { href: fileUrl, download: entry.name } });
  const rename = node("button", { className: "btn btn-sm btn-outline-secondary", text: "Rename", attrs: { type: "button" } });
  rename.addEventListener("click", () => renameEntry(entry));
  const remove = node("button", { className: "btn btn-sm btn-outline-danger", text: "Delete", attrs: { type: "button" } });
  remove.addEventListener("click", () => deleteEntry(entry));
  return node(
    "tr",
    {},
    node("td", {}, node("span", { className: "public-share-name" }, icon, name)),
    node("td", { className: "d-none d-sm-table-cell text-body-secondary small", text: fmtTime(entry.modified) }),
    node("td", { className: "text-end text-nowrap", text: entry.is_dir ? "" : formatBytes(entry.size) }),
    node("td", { className: "text-end" }, node("span", { className: "ps-row-actions" }, download, rename, remove)),
  );
}

function renderUsage(summary) {
  const parts = [`Using ${formatBytes(summary.used_bytes)} of ${formatBytes(summary.quota_bytes)}.`];
  if (summary.expires_at) {
    parts.push(`Removed if unused until ${new Date(summary.expires_at).toLocaleDateString()}.`);
  }
  usage.textContent = parts.join(" ");
}

// ---------------------------------------------------------------------------
// Loading
// ---------------------------------------------------------------------------

async function loadPolicy() {
  try {
    state.policy = await request(`${PROTECTED}/policy`);
  } catch (_ignored) {
    state.policy = null; // feature off
  }
}

function rememberProtected(entries) {
  state.protected.clear();
  for (const entry of entries) {
    if (entry.protected) state.protected.set(entry.name.toLowerCase(), { id: entry.protected_id, name: entry.name });
  }
  state.rootLoaded = true;
}

async function loadRootIndex() {
  try {
    const listing = await request(API);
    rememberProtected(listing.entries);
  } catch (_ignored) {
    state.rootLoaded = true;
  }
}

async function load(path) {
  state.path = path;
  state.folder = null;
  clearMessage();
  const first = path.split("/")[0];
  if (path && !state.rootLoaded) await loadRootIndex();
  const locked = path ? state.protected.get(first.toLowerCase()) : null;
  if (locked) {
    state.folder = { id: locked.id, name: locked.name, inner: path.split("/").slice(1).join("/") };
    await loadProtected();
    return;
  }
  renderBreadcrumb(path);
  setMode("open");
  let listing;
  try {
    listing = await request(`${API}?${new URLSearchParams({ path })}`);
  } catch (error) {
    body.replaceChildren();
    setMode("error");
    if (error.status === 404) {
      showMessage(path ? "This folder does not exist or is not shared." : "Nothing is shared here right now.");
    } else if (error.code === "locked") {
      // A protected folder we did not know about yet: refresh the index.
      state.rootLoaded = false;
      await loadRootIndex();
      if (state.protected.get(first.toLowerCase())) return load(path);
      showMessage("This folder is protected.");
    } else {
      showMessage(explain(error), error.status === 429 ? "warning" : "danger");
    }
    return;
  }
  if (!path) rememberProtected(listing.entries);
  body.replaceChildren(...listing.entries.map((entry) => (entry.protected ? lockedRow(entry) : openRow(entry))));
  empty.classList.toggle("d-none", listing.entries.length > 0);
  if (listing.entries.some((entry) => !entry.protected)) {
    zipLink.href = `${API}/zip${listing.path ? `?${new URLSearchParams({ path: listing.path })}` : ""}`;
    zipLink.textContent = "Download folder (ZIP)";
    zipLink.classList.remove("d-none");
  }
}

async function loadProtected() {
  const folder = state.folder;
  renderBreadcrumb(state.path, folder.name);
  let listing;
  try {
    listing = await request(`${PROTECTED}/${encodeURIComponent(folder.id)}?${new URLSearchParams({ path: folder.inner })}`);
  } catch (error) {
    body.replaceChildren();
    if (error.code === "locked") {
      showUnlock();
      return;
    }
    setMode("error");
    showMessage(error.status === 404 ? "This folder does not exist." : explain(error), error.status === 404 ? "warning" : "danger");
    return;
  }
  setMode("inside");
  renderUsage(listing.folder);
  body.replaceChildren(...listing.entries.map(insideRow));
  empty.classList.toggle("d-none", listing.entries.length > 0);
  if (listing.entries.length) {
    zipLink.href = `${PROTECTED}/${encodeURIComponent(folder.id)}/zip${folder.inner ? `?${new URLSearchParams({ path: folder.inner })}` : ""}`;
    zipLink.classList.remove("d-none");
  }
}

function showUnlock() {
  setMode("locked");
  unlockTitle.textContent = `“${state.folder.name}” is protected`;
  unlockError.textContent = "";
  unlockCode.value = "";
  unlockCode.focus();
}

unlockForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = document.getElementById("ps-unlock-submit");
  submit.disabled = true;
  unlockError.textContent = "";
  try {
    await request(`${PROTECTED}/${encodeURIComponent(state.folder.id)}/unlock`, { method: "POST", json: { code: unlockCode.value } });
    unlockCode.value = "";
    await loadProtected();
  } catch (error) {
    unlockError.textContent = error.status === 401 ? "That code is not right." : explain(error);
    unlockCode.select();
  } finally {
    submit.disabled = false;
  }
});

// ---------------------------------------------------------------------------
// Actions inside an unlocked folder
// ---------------------------------------------------------------------------

function folderApi(suffix = "") {
  return `${PROTECTED}/${encodeURIComponent(state.folder.id)}${suffix}`;
}

document.getElementById("ps-upload").addEventListener("click", () => uploadInput.click());

uploadInput.addEventListener("change", async () => {
  const files = [...uploadInput.files];
  uploadInput.value = "";
  if (!files.length || !state.folder) return;
  const failed = [];
  for (const [index, file] of files.entries()) {
    showMessage(`Uploading ${index + 1} of ${files.length}: ${file.name}…`, "info");
    try {
      await request(`${folderApi("/upload")}?${new URLSearchParams({ name: file.name, path: state.folder.inner })}`, { method: "POST", raw: file });
    } catch (error) {
      failed.push(`${file.name}: ${explain(error)}`);
      if (error.code === "locked") break;
    }
  }
  await loadProtected();
  if (failed.length) showMessage(`Some files were not uploaded. ${failed.join(" · ")}`, "danger");
  else showMessage(`${files.length === 1 ? "File" : `${files.length} files`} uploaded.`, "success");
});

document.getElementById("ps-mkdir").addEventListener("click", () => {
  openDialog({
    title: "New folder",
    fields: [{ name: "name", label: "Folder name" }],
    ok: "Create",
    onSubmit: async ({ name }) => {
      await request(folderApi("/mkdir"), { method: "POST", json: { path: state.folder.inner, name } });
      await loadProtected();
    },
  });
});

function renameEntry(entry) {
  openDialog({
    title: `Rename “${entry.name}”`,
    fields: [{ name: "new_name", label: "New name", value: entry.name }],
    ok: "Rename",
    onSubmit: async ({ new_name: newName }) => {
      await request(folderApi("/rename"), { method: "POST", json: { path: entry.path, new_name: newName } });
      await loadProtected();
    },
  });
}

function deleteEntry(entry) {
  openDialog({
    title: `Delete “${entry.name}”?`,
    intro: entry.is_dir ? "The folder and everything in it will be deleted. This cannot be undone." : "The file will be deleted. This cannot be undone.",
    ok: "Delete",
    danger: true,
    onSubmit: async () => {
      await request(`${folderApi("/entry")}?${new URLSearchParams({ path: entry.path })}`, { method: "DELETE" });
      await loadProtected();
    },
  });
}

document.getElementById("ps-lock").addEventListener("click", async () => {
  try {
    await request(folderApi("/lock"), { method: "POST" });
  } catch (_ignored) {
    // Locking is best effort; the view below shows the result either way.
  }
  await loadProtected();
});

function minLength() {
  return state.policy ? state.policy.code_min_length : 6;
}

function checkCodes(code, confirm) {
  if (code.length < minLength()) throw new Error(`The access code must be at least ${minLength()} characters long.`);
  if (code !== confirm) throw new Error("The two codes do not match.");
}

document.getElementById("ps-change-code").addEventListener("click", () => {
  openDialog({
    title: "Change access code",
    intro: "Everyone else who opened this folder will need the new code.",
    fields: [
      { name: "current", label: "Current code", type: "password" },
      { name: "code", label: "New code", type: "password", help: `At least ${minLength()} characters.` },
      { name: "confirm", label: "New code again", type: "password" },
    ],
    ok: "Change code",
    onSubmit: async ({ current, code, confirm }) => {
      checkCodes(code, confirm);
      await request(folderApi("/code"), { method: "POST", json: { current_code: current, new_code: code } });
      showMessage("The access code was changed.", "success");
    },
  });
});

document.getElementById("ps-delete-folder").addEventListener("click", () => {
  const folder = state.folder;
  openDialog({
    title: `Delete “${folder.name}”?`,
    intro: "The protected folder and every file in it will be deleted for everyone. This cannot be undone.",
    fields: [{ name: "code", label: "Access code", type: "password" }],
    ok: "Delete folder",
    danger: true,
    onSubmit: async ({ code }) => {
      await request(folderApi("/delete"), { method: "POST", json: { code } });
      state.rootLoaded = false;
      navigate("");
    },
  });
});

newButton.addEventListener("click", () => {
  const idle = state.policy && state.policy.idle_days;
  openDialog({
    title: "New protected folder",
    intro: `Only people with the access code can open it. Up to ${formatBytes(state.policy.quota_bytes)}.${idle ? ` It is removed after ${idle} days without use.` : ""}`,
    fields: [
      { name: "name", label: "Folder name" },
      { name: "code", label: "Access code", type: "password", help: `At least ${minLength()} characters. Share it only with people who should get in.` },
      { name: "confirm", label: "Access code again", type: "password" },
    ],
    ok: "Create",
    onSubmit: async ({ name, code, confirm }) => {
      checkCodes(code, confirm);
      const folder = await request(PROTECTED, { method: "POST", json: { name, code } });
      state.protected.set(folder.name.toLowerCase(), { id: folder.id, name: folder.name });
      navigate(folder.name);
    },
  });
});

window.addEventListener("popstate", () => load(currentPath()));

(async () => {
  await loadPolicy();
  await load(currentPath());
})();
