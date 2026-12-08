import { apiFetch } from "./api.js";

const banner = document.getElementById("error-banner");
const toggles = {
  operator_view_files_samba: document.getElementById("operator-view-files-samba"),
  public_upload_enabled: document.getElementById("public-upload-enabled"),
  public_share_enabled: document.getElementById("public-share-enabled"),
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
