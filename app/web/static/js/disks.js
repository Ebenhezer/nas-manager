import { apiFetch } from "./api.js";
import { formatBytes } from "./format.js";

const banner = document.getElementById("error-banner");
const helperBadge = document.getElementById("helper-badge");
const disksBody = document.getElementById("disks-body");
const volumesBody = document.getElementById("volumes-body");
const raidBody = document.getElementById("raid-body");
const canWrite = Boolean(document.getElementById("mount-modal"));

function showError(message) {
  banner.textContent = message;
  banner.classList.remove("d-none");
  banner.classList.add("alert-danger");
}

function hideError() {
  banner.classList.add("d-none");
}

function cell(text, className = "") {
  const td = document.createElement("td");
  if (className) td.className = className;
  td.textContent = text;
  return td;
}

function yesNo(value) {
  return value ? "yes" : "no";
}

function badge(text, kind) {
  const span = document.createElement("span");
  span.className = `badge text-bg-${kind}`;
  span.textContent = text;
  return span;
}

function mountpointsText(mountpoints) {
  if (!Array.isArray(mountpoints) || mountpoints.length === 0) return "–";
  return mountpoints.join(", ") || "–";
}

function renderDisks(disks) {
  disksBody.replaceChildren();
  if (disks.length === 0) {
    const row = document.createElement("tr");
    row.append(cell("No physical disks discovered.", "text-body-secondary"));
    disksBody.append(row);
    return;
  }
  for (const disk of disks) {
    const row = document.createElement("tr");
    row.append(
      cell(disk.name),
      cell(disk.model || "–"),
      cell(formatBytes(disk.size_bytes)),
      cell(disk.transport || "–"),
      cell(disk.rotational == null ? "–" : yesNo(disk.rotational)),
      cell(mountpointsText(disk.mountpoints)),
    );
    if (canWrite) {
      const actions = document.createElement("td");
      actions.className = "text-end text-nowrap";
      const mountBtn = document.createElement("button");
      mountBtn.type = "button";
      mountBtn.className = "btn btn-sm btn-outline-primary ms-1";
      mountBtn.textContent = "Mount";
      mountBtn.addEventListener("click", () => openMountModal(disk));
      const umountBtn = document.createElement("button");
      umountBtn.type = "button";
      umountBtn.className = "btn btn-sm btn-outline-warning ms-1";
      umountBtn.textContent = "Unmount";
      umountBtn.addEventListener("click", () => unmountDisk(disk));
      const smartBtn = document.createElement("button");
      smartBtn.type = "button";
      smartBtn.className = "btn btn-sm btn-outline-secondary ms-1";
      smartBtn.textContent = "SMART";
      smartBtn.addEventListener("click", () => showSmart(disk));
      actions.append(mountBtn, smartBtn, umountBtn);
      row.append(actions);
    }
    disksBody.append(row);
  }
}

function renderVolumes(volumes) {
  volumesBody.replaceChildren();
  if (volumes.length === 0) {
    const row = document.createElement("tr");
    row.append(cell("No mounted volumes.", "text-body-secondary"));
    volumesBody.append(row);
    return;
  }
  for (const volume of volumes) {
    const row = document.createElement("tr");
    row.append(
      cell(volume.target),
      cell(volume.source),
      cell(volume.fs_type || "–"),
      cell(volume.options.join(",") || "–"),
      cell(volume.used_bytes == null ? "–" : formatBytes(volume.used_bytes)),
      cell(volume.avail_bytes == null ? "–" : formatBytes(volume.avail_bytes)),
    );
    volumesBody.append(row);
  }
}

function renderRaid(arrays) {
  raidBody.replaceChildren();
  if (arrays.length === 0) {
    const row = document.createElement("tr");
    row.append(cell("No RAID arrays.", "text-body-secondary"));
    raidBody.append(row);
    return;
  }
  for (const array of arrays) {
    const row = document.createElement("tr");
    const nameCell = cell(array.name);
    if (array.degraded) {
      nameCell.append(" ", badge("degraded", "danger"));
    }
    row.append(
      nameCell,
      cell(array.level || "–"),
      cell(array.state || "–"),
      cell(array.size_bytes == null ? "–" : formatBytes(array.size_bytes)),
      cell(array.active_disks == null ? "–" : `${array.active_disks} / ${array.total_disks ?? "?"}`),
      cell(array.members.map((member) => `${member.device} (${member.state})`).join(", ") || "–"),
      cell(array.sync_action || "idle"),
    );
    if (canWrite) {
      const actions = document.createElement("td");
      actions.className = "text-end";
      const scrubBtn = document.createElement("button");
      scrubBtn.type = "button";
      scrubBtn.className = "btn btn-sm btn-outline-danger ms-1";
      scrubBtn.textContent = "Scrub";
      scrubBtn.addEventListener("click", () => scrubArray(array));
      actions.append(scrubBtn);
      row.append(actions);
    }
    raidBody.append(row);
  }
}

// --------------------------------------------------------------------------
// Confirmation dialog
// --------------------------------------------------------------------------

function confirmDialog(title, planLines, warnings, action) {
  document.getElementById("confirm-modal-title").textContent = title;
  const plan = document.getElementById("confirm-modal-plan");
  plan.replaceChildren();
  for (const line of planLines) {
    const p = document.createElement("p");
    p.className = "mb-1";
    p.textContent = line;
    plan.append(p);
  }
  const warningList = document.getElementById("confirm-modal-warnings");
  warningList.replaceChildren();
  for (const warning of warnings) {
    const li = document.createElement("li");
    li.textContent = warning;
    warningList.append(li);
  }
  const accept = document.getElementById("confirm-modal-accept");
  const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById("confirm-modal"));
  accept.onclick = async () => {
    try {
      await action();
      modal.hide();
    } catch (error) {
      showError(error.message);
      modal.hide();
    }
  };
  modal.show();
}

// --------------------------------------------------------------------------
// SMART status (read-only; shown as a detail alert)
// --------------------------------------------------------------------------

async function showSmart(disk) {
  hideError();
  try {
    const smart = await apiFetch(`/api/v1/disks/${encodeURIComponent(disk.name)}/smart`);
    const lines = [`Device: ${smart.device}`, `Health: ${smart.health ?? "unknown"}`];
    if (smart.model) lines.push(`Model: ${smart.model}`);
    if (smart.serial) lines.push(`Serial: ${smart.serial}`);
    if (smart.firmware) lines.push(`Firmware: ${smart.firmware}`);
    if (smart.temperature != null) lines.push(`Temperature: ${smart.temperature} °C`);
    if (smart.capacity_bytes != null) lines.push(`Capacity: ${formatBytes(smart.capacity_bytes)}`);
    if (smart.attributes && smart.attributes.length > 0) {
      const rows = smart.attributes
        .filter((attribute) => attribute.name)
        .slice(0, 12)
        .map((attribute) => `${attribute.name}: ${attribute.raw ?? "?"}`);
      lines.push(`Attributes: ${rows.join("; ")}`);
    }
    for (const message of smart.messages || []) lines.push(message);
    if (!smart.available) lines.push(smart.error || "SMART data is not available on this device.");
    window.alert(lines.join("\n"));
  } catch (error) {
    showError(error.message);
  }
}

// --------------------------------------------------------------------------
// Mount flow: modal → dry-run preview → explicit confirmation → execute
// --------------------------------------------------------------------------

function openMountModal(disk) {
  document.getElementById("mount-device").value = disk.name;
  document.getElementById("mount-mountpoint").value = "";
  document.getElementById("mount-error").classList.add("d-none");
  bootstrap.Modal.getOrCreateInstance(document.getElementById("mount-modal")).show();
  document.getElementById("mount-mountpoint").focus();
}

async function previewMount() {
  const mountError = document.getElementById("mount-error");
  mountError.classList.add("d-none");
  const name = document.getElementById("mount-device").value;
  const payload = {
    mountpoint: document.getElementById("mount-mountpoint").value.trim(),
    fstype: document.getElementById("mount-fstype").value,
    options: document.getElementById("mount-options").value.trim() || "defaults",
  };
  if (!payload.mountpoint) {
    mountError.textContent = "Enter an absolute mount point.";
    mountError.classList.remove("d-none");
    return;
  }
  try {
    const preview = await apiFetch(`/api/v1/disks/${encodeURIComponent(name)}/mount/preview`, {
      method: "POST",
      body: payload,
    });
    bootstrap.Modal.getOrCreateInstance(document.getElementById("mount-modal")).hide();
    const lines = [
      `Mount: ${preview.device} at ${preview.mountpoint}`,
      `Filesystem: ${preview.fstype}`,
      `Options: ${preview.options}`,
    ];
    confirmDialog("Confirm mount", lines, preview.warnings, async () => {
      await apiFetch(`/api/v1/disks/${encodeURIComponent(name)}/mount`, {
        method: "POST",
        body: { ...payload, confirm: true, intent: preview.intent },
      });
      await refresh();
    });
  } catch (error) {
    mountError.textContent = error.message;
    mountError.classList.remove("d-none");
  }
}

// --------------------------------------------------------------------------
// Unmount flow
// --------------------------------------------------------------------------

async function unmountDisk(disk) {
  try {
    const preview = await apiFetch(`/api/v1/disks/${encodeURIComponent(disk.name)}/unmount/preview`, {
      method: "POST",
      body: { mountpoint: null },
    });
    const lines = [`Unmount: ${preview.device} from ${preview.mountpoint}`];
    confirmDialog("Confirm unmount", lines, preview.warnings, async () => {
      await apiFetch(`/api/v1/disks/${encodeURIComponent(disk.name)}/unmount`, {
        method: "POST",
        body: { mountpoint: preview.mountpoint, confirm: true, intent: preview.intent },
      });
      await refresh();
    });
  } catch (error) {
    showError(error.message);
  }
}

// --------------------------------------------------------------------------
// RAID scrub flow
// --------------------------------------------------------------------------

async function scrubArray(array) {
  try {
    const preview = await apiFetch(`/api/v1/storage/raid/${encodeURIComponent(array.name)}/scrub/preview`, {
      method: "POST",
      body: {},
    });
    const lines = [
      `Scrub: ${preview.name} (action: ${preview.sync_action})`,
      "Checks every block and reports mismatches; it does not write or rebuild.",
    ];
    confirmDialog("Confirm scrub", lines, preview.warnings, async () => {
      await apiFetch(`/api/v1/storage/raid/${encodeURIComponent(array.name)}/scrub`, {
        method: "POST",
        body: { confirm: true, intent: preview.intent },
      });
      await refresh();
    });
  } catch (error) {
    showError(error.message);
  }
}

function renderHelperBadge(status) {
  helperBadge.replaceChildren();
  if (status.available) {
    helperBadge.append(badge("helper online", "success"), " ", document.createTextNode(status.socket));
  } else {
    helperBadge.append(
      badge("helper offline", "danger"),
      " ",
      document.createTextNode(status.error || status.socket),
    );
  }
}

const USB_STATES = {
  mounted: ["ready", "success"],
  pending: ["mounting…", "info"],
  failed: ["could not mount", "danger"],
  unsupported: ["not supported", "warning"],
  ignored: ["left alone", "secondary"],
};

function renderUsb(status, removable) {
  const automount = document.getElementById("usb-automount");
  automount.replaceChildren();
  if (!status.available) {
    automount.append(badge("helper offline: no automatic mounting", "danger"));
  } else if (status.removable_automount === false) {
    automount.append(badge("automatic mounting is off", "secondary"));
  } else if (status.removable_automount) {
    automount.append(badge("automatic", "success"), " ", document.createTextNode(`mounted under ${status.removable_mount_dir}`));
  } else {
    automount.append(badge("helper too old: re-run the installer and restart nas-manager-helper", "warning"));
  }
  const list = document.getElementById("usb-list");
  list.replaceChildren();
  const disks = groupUsbDisks(removable ? removable.devices : []);
  setTabCount("usb", removable ? disks.size : null);
  if (!disks.size) list.append(emptyItem(removable ? "No USB drive is plugged in." : "USB drive details are not available."));
  for (const [diskName, parts] of disks) {
    const item = document.createElement("li");
    item.className = "mb-3 usb-disk";
    if (diskKnown(parts) && disks.size > 1) item.append(diskTitle(diskName));
    for (const device of parts) item.append(usbVolume(device));
    list.append(item);
  }
  renderFormatList(removable, disks);
  const retry = document.getElementById("usb-retry");
  if (retry) retry.classList.toggle("d-none", !(status.available && status.removable_automount));
}

// One entry per physical disk, listing its partitions (volumes).
function groupUsbDisks(devices) {
  const disks = new Map();
  for (const device of devices) {
    const key = device.disk || device.name;
    if (!disks.has(key)) disks.set(key, []);
    disks.get(key).push(device);
  }
  return disks;
}

function emptyItem(text) {
  const item = document.createElement("li");
  item.className = "text-body-secondary small";
  item.textContent = text;
  return item;
}

function diskTitle(diskName) {
  const title = document.createElement("div");
  title.className = "text-body-secondary small mb-1";
  title.textContent = `Disk ${diskName}`;
  return title;
}

// The "Format drives" (danger zone) tab: only rendered with disks:format.
function renderFormatList(removable, disks) {
  const list = document.getElementById("format-list");
  if (!list) return;
  list.replaceChildren();
  if (!disks.size) {
    list.append(emptyItem(removable ? "No USB drive is plugged in." : "USB drive details are not available."));
    return;
  }
  for (const [diskName, parts] of disks) {
    const item = document.createElement("li");
    item.className = "usb-disk format-disk";
    const head = document.createElement("div");
    head.className = "d-flex flex-wrap gap-2 align-items-center mb-1";
    const title = document.createElement("strong");
    title.textContent = `Disk ${diskName}`;
    head.append(title);
    if (diskKnown(parts)) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "btn btn-sm btn-outline-danger ms-auto";
      button.textContent = "Format…";
      button.addEventListener("click", () => openFormat(diskName, parts));
      head.append(button);
    } else {
      const wait = document.createElement("span");
      wait.className = "small text-body-secondary ms-auto";
      wait.textContent = "Details not available — try again shortly";
      head.append(wait);
    }
    item.append(head);
    for (const device of parts) item.append(usbVolume(device));
    list.append(item);
  }
}

function setTabCount(key, count) {
  const el = document.getElementById(`count-${key}`);
  if (el) el.textContent = count === null || count === undefined ? "" : String(count);
}

function diskKnown(parts) {
  return parts.every((device) => Boolean(device.disk));
}

function usbVolume(device) {
  const row = document.createElement("div");
  row.className = "mb-1";
  const head = document.createElement("div");
  head.className = "d-flex flex-wrap gap-2 align-items-center";
  const name = document.createElement("strong");
  name.textContent = device.label || device.name;
  const [label, kind] = USB_STATES[device.state] || [device.state, "secondary"];
  head.append(
    name,
    document.createTextNode(`${formatBytes(device.size_bytes)} · ${device.fstype || "unknown file system"} · ${device.device}`),
    badge(label, kind),
  );
  row.append(head);
  const detail = document.createElement("div");
  detail.className = "small text-body-secondary text-break";
  if (device.state === "mounted" && device.mountpoint) detail.textContent = `Open it on the Files page (${device.mountpoint}).`;
  else if (device.reason) detail.textContent = device.reason;
  if (detail.textContent) row.append(detail);
  return row;
}

// --------------------------------------------------------------------------
// Format a USB disk: preview → typed confirmation → erase (disks:format)
// --------------------------------------------------------------------------

const LABEL_RE = /^[A-Za-z0-9][A-Za-z0-9 _-]{0,10}$/;
const formatState = { name: "", preview: null, busy: false };

function formatEl(id) {
  return document.getElementById(id);
}

function listItems(target, lines) {
  target.replaceChildren();
  for (const line of lines) {
    const li = document.createElement("li");
    li.textContent = line;
    target.append(li);
  }
}

function suggestLabel(parts) {
  const label = parts.map((part) => part.label).find((value) => value && LABEL_RE.test(value));
  return label || "USB";
}

function factRow(term, value) {
  const dt = document.createElement("dt");
  dt.className = "col-4 fw-normal text-body-secondary";
  dt.textContent = term;
  const dd = document.createElement("dd");
  dd.className = "col-8 mb-1 text-break";
  dd.textContent = value;
  return [dt, dd];
}

function renderFormatPreview(preview) {
  formatState.preview = preview;
  const facts = formatEl("format-facts");
  facts.replaceChildren(
    ...factRow("Disk", `${preview.model || "USB disk"} · ${preview.device}`),
    ...factRow("Size", formatBytes(preview.size_bytes)),
    ...(preview.serial ? factRow("Serial", preview.serial) : []),
    ...factRow("New format", `exFAT, one volume (${preview.partition_table === "gpt" ? "GPT" : "MBR"})`),
  );
  const erase = formatEl("format-erase");
  erase.replaceChildren();
  if (preview.partitions.length) {
    const heading = document.createElement("div");
    heading.className = "small fw-semibold";
    heading.textContent = "Will be erased:";
    const ul = document.createElement("ul");
    ul.className = "small mb-0";
    for (const part of preview.partitions) {
      const li = document.createElement("li");
      const bits = [part.label || part.name, formatBytes(part.size_bytes), part.fstype || "no file system"];
      if (part.used_bytes != null) bits.push(`${formatBytes(part.used_bytes)} in use`);
      li.textContent = `${bits.join(" · ")} (${part.device})`;
      ul.append(li);
    }
    erase.append(heading, ul);
  }
  listItems(formatEl("format-blockers"), preview.blockers);
  listItems(formatEl("format-warnings"), preview.warnings);
  formatEl("format-confirm-group").classList.toggle("d-none", preview.blockers.length > 0);
  updateFormatButton();
}

function updateFormatButton() {
  const preview = formatState.preview;
  const label = formatEl("format-label").value.trim();
  const ready = Boolean(preview)
    && !formatState.busy
    && preview.blockers.length === 0
    && (label === "" || LABEL_RE.test(label))
    && formatEl("format-confirm").value.trim() === formatState.name;
  formatEl("format-submit").disabled = !ready;
  formatEl("format-label").classList.toggle("is-invalid", label !== "" && !LABEL_RE.test(label));
}

function setFormatError(message) {
  const box = formatEl("format-error");
  box.textContent = message || "";
  box.classList.toggle("d-none", !message);
}

function setFormatBusy(busy) {
  formatState.busy = busy;
  formatEl("format-busy").classList.toggle("d-none", !busy);
  for (const id of ["format-label", "format-confirm", "format-cancel", "format-close"]) {
    formatEl(id).disabled = busy;
  }
  updateFormatButton();
}

async function fetchFormatPreview() {
  return apiFetch(`/api/v1/disks/removable/${encodeURIComponent(formatState.name)}/format/preview`, {
    method: "POST",
    body: { label: formatEl("format-label").value.trim(), fstype: "exfat" },
  });
}

async function openFormat(diskName, parts) {
  formatState.name = diskName;
  formatState.preview = null;
  formatEl("format-modal-title").textContent = `Format USB drive ${diskName}`;
  formatEl("format-confirm-name").textContent = diskName;
  formatEl("format-label").value = suggestLabel(parts);
  formatEl("format-confirm").value = "";
  formatEl("format-facts").replaceChildren();
  formatEl("format-erase").replaceChildren();
  listItems(formatEl("format-blockers"), []);
  listItems(formatEl("format-warnings"), []);
  setFormatError("");
  setFormatBusy(false);
  bootstrap.Modal.getOrCreateInstance(formatEl("format-modal")).show();
  try {
    renderFormatPreview(await fetchFormatPreview());
  } catch (error) {
    setFormatError(error.message);
  }
}

async function submitFormat(event) {
  event.preventDefault();
  if (formatEl("format-submit").disabled) return;
  setFormatError("");
  setFormatBusy(true);
  try {
    // Preview again so the confirmation is bound to the drive as it is now
    // and to the name typed above.
    const preview = await fetchFormatPreview();
    renderFormatPreview(preview);
    if (preview.blockers.length) {
      setFormatBusy(false);
      return;
    }
    const result = await apiFetch(`/api/v1/disks/removable/${encodeURIComponent(formatState.name)}/format`, {
      method: "POST",
      body: {
        label: preview.label,
        fstype: preview.fstype,
        confirm: true,
        confirm_name: formatEl("format-confirm").value.trim(),
        intent: preview.intent,
      },
    });
    setFormatBusy(false);
    bootstrap.Modal.getOrCreateInstance(formatEl("format-modal")).hide();
    const notice = document.getElementById("format-notice");
    notice.textContent = result.message;
    notice.classList.remove("d-none");
    await refresh();
  } catch (error) {
    setFormatBusy(false);
    setFormatError(error.message);
  }
}

async function retryUsb() {
  const button = document.getElementById("usb-retry");
  button.disabled = true;
  try {
    await apiFetch("/api/v1/disks/removable/rescan", { method: "POST" });
    await refresh();
  } catch (error) {
    showError(error.message);
  } finally {
    button.disabled = false;
  }
}

async function refresh() {
  hideError();
  try {
    // The status never fails, so the USB card can say "helper offline" even
    // when everything else below does.
    const status = await apiFetch("/api/v1/disks/status");
    let removable = null;
    if (status.available) {
      try {
        removable = await apiFetch("/api/v1/disks/removable");
      } catch (_ignored) {
        removable = null; // an older helper without removable.devices
      }
    }
    renderUsb(status, removable);
  } catch (_ignored) {
    // reported below
  }
  try {
    const [status, disks, volumes, raid] = await Promise.all([
      apiFetch("/api/v1/disks/status"),
      apiFetch("/api/v1/disks"),
      apiFetch("/api/v1/storage/volumes"),
      apiFetch("/api/v1/storage/raid"),
    ]);
    renderHelperBadge(status);
    renderDisks(disks);
    renderVolumes(volumes);
    renderRaid(raid.arrays);
    setTabCount("disks", disks.length);
    setTabCount("volumes", volumes.length);
    setTabCount("raid", raid.arrays.length);
  } catch (error) {
    showError(`Could not load storage data: ${error.message}`);
  }
}

// --------------------------------------------------------------------------
// Tabs: the selected tab lives in the URL hash (#usb, #disks, #volumes,
// #raid, #format), so reloads, polling and deep links keep it.
// --------------------------------------------------------------------------

function tabFor(hash) {
  const key = (hash || "").replace(/^#/, "");
  const button = key ? document.querySelector(`#disks-tabs [data-hash="${CSS.escape(key)}"]`) : null;
  return button || document.getElementById("tab-usb");
}

function showTab(hash) {
  bootstrap.Tab.getOrCreateInstance(tabFor(hash)).show();
}

for (const button of document.querySelectorAll("#disks-tabs [data-bs-toggle='tab']")) {
  button.addEventListener("shown.bs.tab", () => {
    history.replaceState(null, "", `#${button.dataset.hash}`);
  });
}
window.addEventListener("hashchange", () => showTab(window.location.hash));
showTab(window.location.hash);

document.getElementById("mount-preview-btn")?.addEventListener("click", previewMount);
document.getElementById("usb-retry")?.addEventListener("click", retryUsb);
if (document.getElementById("format-modal")) {
  formatEl("format-form").addEventListener("submit", submitFormat);
  formatEl("format-confirm").addEventListener("input", updateFormatButton);
  formatEl("format-label").addEventListener("input", updateFormatButton);
}
refresh();
// USB drives come and go: refresh while the page is visible and no dialog is open.
window.setInterval(() => {
  if (!document.hidden && !document.querySelector(".modal.show")) refresh();
}, 10000);
