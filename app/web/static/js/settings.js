import { apiFetch } from "./api.js";

const banner = document.getElementById("error-banner");
const toggles = {
  operator_view_files_samba: document.getElementById("operator-view-files-samba"),
  public_upload_enabled: document.getElementById("public-upload-enabled"),
  public_share_enabled: document.getElementById("public-share-enabled"),
  public_protected_enabled: document.getElementById("public-protected-enabled"),
  public_protected_visitor_create: document.getElementById("public-protected-visitor-create"),
};

const MESSAGES = {
  operator_view_files_samba: [
    "Operators can now view the Files and Samba pages (read-only).",
    "Operators can no longer view the Files and Samba pages.",
  ],
  public_upload_enabled: [
    "Public uploads are accepted in the drop folder.",
    "Public uploads are rejected; existing files are kept.",
  ],
  public_share_enabled: [
    "The public folder is now shared at /public.",
    "The public folder is no longer shared; its files are kept.",
  ],
  public_protected_enabled: [
    "Protected folders are now offered on the public share.",
    "Protected folders are hidden; their files stay protected and are kept.",
  ],
  public_protected_visitor_create: [
    "Visitors can now create their own protected folders.",
    "Visitors can no longer create protected folders.",
  ],
};

function showError(message) {
  banner.textContent = message;
  banner.classList.remove("d-none");
  banner.classList.add("alert-danger");
}

function hideError() {
  banner.classList.add("d-none");
}

function showSuccess(message) {
  banner.textContent = message;
  banner.classList.remove("d-none");
  banner.classList.remove("alert-danger");
  banner.classList.add("alert-success");
}

async function refresh() {
  hideError();
  try {
    const settings = await apiFetch("/api/v1/settings");
    for (const [key, toggle] of Object.entries(toggles)) {
      if (toggle) {
        toggle.checked = settings[key];
      }
    }
  } catch (error) {
    showError(`Could not load settings: ${error.message}`);
  }
}

for (const [key, toggle] of Object.entries(toggles)) {
  if (!toggle) {
    continue;
  }
  toggle.addEventListener("change", async () => {
    hideError();
    const enabled = toggle.checked;
    const payload = {};
    payload[key] = enabled;
    try {
      await apiFetch("/api/v1/settings", { method: "PUT", body: payload });
      const [on, off] = MESSAGES[key];
      showSuccess(enabled ? on : off);
    } catch (error) {
      toggle.checked = !enabled;
      showError(error.message);
    }
  });
}

refresh();

// ---------------------------------------------------------------------------
// Where the public drop folder and public share live (Phase 18)
// ---------------------------------------------------------------------------

const locationBoxes = Array.from(document.querySelectorAll(".public-location"));
let locationState = null;

function formatSize(bytes) {
  if (bytes === null || bytes === undefined) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value >= 10 || unit === 0 ? 0 : 1)} ${units[unit]}`;
}

function choiceValue(choice) {
  if (choice.kind === "usb") return `usb:${choice.drive_root}`;
  if (choice.kind === "nas") return `nas:${choice.root}`;
  return "internal";
}

function currentValue(status, choices) {
  if (status.kind === "nas") return `nas:${status.root}`;
  if (status.kind === "usb") {
    // The drive is matched by its marker, so find it by the resolved folder.
    const match = choices.find((c) => c.kind === "usb" && status.directory && (status.directory === c.drive_root || status.directory.startsWith(`${c.drive_root}/`)));
    return match ? choiceValue(match) : "usb:away";
  }
  return "internal";
}

function renderLocation(box) {
  const feature = box.dataset.feature;
  const status = locationState[feature];
  const select = document.getElementById(`loc-${feature}-kind`);
  const folder = document.getElementById(`loc-${feature}-folder`);
  const save = document.getElementById(`loc-${feature}-save`);
  const line = document.getElementById(`loc-${feature}-status`);
  const canWrite = box.dataset.canWrite === "true";

  select.replaceChildren();
  for (const choice of locationState.choices) {
    const free = choice.free_bytes !== undefined && choice.free_bytes !== null ? ` (${formatSize(choice.free_bytes)} free)` : "";
    select.append(new Option(`${choice.label}${free}`, choiceValue(choice)));
  }
  const value = currentValue(status, locationState.choices);
  if (value === "usb:away") {
    select.append(new Option(`${status.description} (not connected)`, "usb:away"));
  }
  select.value = value;
  folder.value = status.kind === "nas" ? status.path : status.kind === "usb" ? status.folder : "";

  const syncFolder = () => {
    const kind = select.value.split(":")[0];
    folder.disabled = !canWrite || kind === "internal";
    folder.placeholder = kind === "nas" ? `${box.dataset.defaultFolder} (required)` : kind === "usb" ? `empty = whole drive` : "";
    save.disabled = !canWrite || select.value === "usb:away";
  };
  select.disabled = !canWrite;
  select.onchange = () => {
    if (select.value.startsWith("usb:") && !folder.value) folder.value = box.dataset.defaultFolder;
    if (select.value.startsWith("nas:") && !folder.value) folder.value = box.dataset.defaultFolder;
    syncFolder();
  };
  syncFolder();

  line.className = `small mt-2 ${status.available ? "text-success" : "text-danger"}`;
  if (status.available) {
    const space = status.free_bytes !== null ? ` · ${formatSize(status.free_bytes)} free of ${formatSize(status.total_bytes)}` : "";
    line.textContent = `Connected: ${status.description}${space}`;
  } else {
    line.textContent =
      feature === "upload"
        ? `${status.description} is not connected — public uploads are paused.`
        : `${status.description} is not connected — nothing is shared.`;
  }

  save.onclick = async () => {
    hideError();
    const [kind, ...rest] = select.value.split(":");
    const target = rest.join(":");
    const body = { kind };
    if (kind === "usb") Object.assign(body, { drive_root: target, folder: folder.value.trim() });
    if (kind === "nas") Object.assign(body, { root: target, path: folder.value.trim() });
    save.disabled = true;
    try {
      locationState = await apiFetch(`/api/v1/settings/public-locations/${feature}`, { method: "PUT", body });
      locationBoxes.forEach(renderLocation);
      showSuccess(`${feature === "upload" ? "Public uploads" : "The public share"} now use: ${locationState[feature].description}.`);
    } catch (error) {
      showError(error.message);
      save.disabled = false;
    }
  };
}

async function loadLocations() {
  if (!locationBoxes.length) return;
  try {
    locationState = await apiFetch("/api/v1/settings/public-locations");
    locationBoxes.forEach(renderLocation);
  } catch (error) {
    showError(`Could not load the public folder locations: ${error.message}`);
  }
}

loadLocations();

// ---------------------------------------------------------------------------
// Protected folders (Phase 19): staff overview, needs public_share:protect
// ---------------------------------------------------------------------------

const pfBody = document.getElementById("pf-body");

function pfBytes(value) {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${unit ? size.toFixed(1) : size} ${units[unit]}`;
}

function pfCell(text, className = "") {
  const cell = document.createElement("td");
  if (className) cell.className = className;
  cell.textContent = text;
  return cell;
}

function pfButton(label, className, onClick) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = `btn btn-sm ${className}`;
  button.textContent = label;
  button.addEventListener("click", onClick);
  return button;
}

async function pfAction(run, success) {
  hideError();
  try {
    const result = await run();
    showSuccess(typeof success === "function" ? success(result) : success);
  } catch (error) {
    showError(error.message);
  }
  await loadProtected();
}

function pfRow(folder) {
  const row = document.createElement("tr");
  const name = pfCell(folder.name);
  if (!folder.exists) {
    const note = document.createElement("span");
    note.className = "badge text-bg-warning ms-2";
    note.textContent = "missing";
    note.title = "The folder is not in the share right now (another drive?). It stays protected if it comes back.";
    name.append(note);
  }
  if (folder.locked_until && new Date(folder.locked_until) > new Date()) {
    const note = document.createElement("span");
    note.className = "badge text-bg-danger ms-2";
    note.textContent = "locked out";
    note.title = "Too many wrong codes; unlocking is paused for a while.";
    name.append(note);
  }
  const by = folder.created_by_visitor ? `Visitor${folder.created_ip ? ` (${folder.created_ip})` : ""}` : folder.created_by || "Staff";
  const expiry = folder.expires_at ? ` · removed after ${new Date(folder.expires_at).toLocaleDateString()}` : "";
  const actions = document.createElement("td");
  actions.className = "text-end text-nowrap";
  actions.append(
    pfButton("New code", "btn-outline-secondary me-1", () => {
      const code = window.prompt(`New access code for “${folder.name}”. Everyone who opened it will need the new code.`);
      if (!code) return;
      pfAction(() => apiFetch(`/api/v1/protected-folders/${encodeURIComponent(folder.id)}/code`, { method: "POST", body: { code } }), `“${folder.name}” has a new access code.`);
    }),
    pfButton("Quota", "btn-outline-secondary me-1", () => {
      const answer = window.prompt(`Quota for “${folder.name}” in MiB`, String(Math.round(folder.quota_bytes / 1048576)));
      if (!answer) return;
      const mib = Number(answer);
      if (!Number.isFinite(mib) || mib < 1) {
        showError("Enter a number of MiB (at least 1).");
        return;
      }
      pfAction(() => apiFetch(`/api/v1/protected-folders/${encodeURIComponent(folder.id)}`, { method: "PATCH", body: { quota_bytes: Math.round(mib * 1048576) } }), `Quota of “${folder.name}” changed.`);
    }),
    pfButton("Unprotect", "btn-outline-warning me-1", () => {
      if (!window.confirm(`Remove the access code from “${folder.name}”? Its files stay, and anyone can then browse and download them at /public.`)) return;
      pfAction(() => apiFetch(`/api/v1/protected-folders/${encodeURIComponent(folder.id)}`, { method: "DELETE" }), `“${folder.name}” is no longer protected.`);
    }),
    pfButton("Delete", "btn-outline-danger", () => {
      if (!window.confirm(`Delete “${folder.name}” and every file in it? This cannot be undone.`)) return;
      pfAction(() => apiFetch(`/api/v1/protected-folders/${encodeURIComponent(folder.id)}?delete_files=true`, { method: "DELETE" }), `“${folder.name}” was deleted.`);
    }),
  );
  row.append(
    name,
    pfCell(by, "small"),
    pfCell(`${pfBytes(folder.used_bytes)} / ${pfBytes(folder.quota_bytes)}`, "text-end text-nowrap small"),
    pfCell(`${new Date(folder.last_access_at).toLocaleString()}${expiry}`, "small"),
    actions,
  );
  return row;
}

async function loadProtected() {
  if (!pfBody) return;
  const summary = document.getElementById("pf-summary");
  try {
    const data = await apiFetch("/api/v1/protected-folders");
    pfBody.replaceChildren(...data.folders.map(pfRow));
    const parts = [`${data.folders.length} protected folder${data.folders.length === 1 ? "" : "s"}`, `${pfBytes(data.total_used_bytes)} of ${pfBytes(data.total_bytes)} used in total`];
    if (!data.share_available) parts.push("the public share folder is not available right now");
    summary.textContent = `${parts.join(" · ")}.`;
  } catch (error) {
    summary.textContent = `Could not load protected folders: ${error.message}`;
  }
}

if (pfBody) {
  document.getElementById("pf-create").addEventListener("submit", (event) => {
    event.preventDefault();
    const name = document.getElementById("pf-name");
    const code = document.getElementById("pf-code");
    const existing = document.getElementById("pf-existing").checked;
    pfAction(async () => {
      await apiFetch("/api/v1/protected-folders", { method: "POST", body: { name: name.value, code: code.value, existing } });
      name.value = "";
      code.value = "";
    }, existing ? "The folder is now protected." : "The protected folder was created.");
  });
  document.getElementById("pf-sweep").addEventListener("click", () => {
    pfAction(
      () => apiFetch("/api/v1/protected-folders/sweep", { method: "POST" }),
      (result) => (result.removed_idle ? `Clean-up finished: removed ${result.removed_idle} unused visitor folder(s).` : "Clean-up finished: nothing to remove."),
    );
  });
  loadProtected();
}
