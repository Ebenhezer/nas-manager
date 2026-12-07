// Public share page (Phase 17): anonymous, read-only browsing of the public
// folder. Folders open in place (?path= keeps deep links and the back
// button working); files and whole folders (ZIP) download.

import { formatBytes } from "./format.js";

const API = "/api/v1/public/share";

const body = document.getElementById("ps-body");
const breadcrumb = document.getElementById("ps-breadcrumb");
const zipLink = document.getElementById("ps-zip");
const message = document.getElementById("ps-message");
const empty = document.getElementById("ps-empty");

function currentPath() {
  return (new URLSearchParams(window.location.search).get("path") || "").replace(/^\/+|\/+$/g, "");
}

function pageUrl(path) {
  return path ? `/public?${new URLSearchParams({ path })}` : "/public";
}

function fileUrl(path) {
  return `${API}/file?${new URLSearchParams({ path })}`;
}

function zipUrl(path) {
  return `${API}/zip${path ? `?${new URLSearchParams({ path })}` : ""}`;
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

function renderBreadcrumb(path) {
  const parts = path ? path.split("/") : [];
  const items = [["Public", ""], ...parts.map((part, index) => [part, parts.slice(0, index + 1).join("/")])];
  breadcrumb.replaceChildren(
    ...items.map(([label, target], index) => {
      const last = index === items.length - 1;
      return node(
        "li",
        { className: `breadcrumb-item${last ? " active text-truncate" : ""}`, attrs: last ? { "aria-current": "page" } : {} },
        last ? label : folderLink(label, target),
      );
    }),
  );
  document.title = `${parts.length ? parts[parts.length - 1] : "Public files"} · ${document.title.split(" · ").pop()}`;
}

function fmtTime(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString();
}

function entryRow(entry) {
  const icon = node("span", { className: "public-share-icon", text: entry.is_dir ? "📁" : "📄", attrs: { "aria-hidden": "true" } });
  const name = entry.is_dir
    ? folderLink(entry.name, entry.path)
    : node("a", { text: entry.name, attrs: { href: fileUrl(entry.path), download: entry.name } });
  const action = entry.is_dir
    ? node("a", { className: "btn btn-sm btn-outline-secondary", text: "ZIP", attrs: { href: zipUrl(entry.path), download: "", title: `Download “${entry.name}” as a ZIP` } })
    : node("a", { className: "btn btn-sm btn-outline-secondary", text: "Download", attrs: { href: fileUrl(entry.path), download: entry.name } });
  return node(
    "tr",
    {},
    node("td", {}, node("span", { className: "public-share-name" }, icon, name)),
    node("td", { className: "d-none d-sm-table-cell text-body-secondary small", text: fmtTime(entry.modified) }),
    node("td", { className: "text-end text-nowrap", text: entry.is_dir ? "" : formatBytes(entry.size) }),
    node("td", { className: "text-end" }, action),
  );
}

async function load(path) {
  message.className = "alert d-none m-3";
  renderBreadcrumb(path);
  zipLink.classList.add("d-none");
  let response;
  try {
    response = await fetch(`${API}?${new URLSearchParams({ path })}`, { headers: { Accept: "application/json" } });
  } catch (_ignored) {
    body.replaceChildren();
    showMessage("Could not reach the server. Check your connection and try again.", "danger");
    return;
  }
  if (!response.ok) {
    body.replaceChildren();
    empty.classList.add("d-none");
    if (response.status === 404) {
      showMessage(path ? "This folder does not exist or is not shared." : "Nothing is shared here right now.");
    } else if (response.status === 429) {
      const wait = response.headers.get("Retry-After");
      showMessage(`Too many requests. Try again${wait ? ` in ${wait} seconds` : " shortly"}.`);
    } else {
      showMessage(`Could not load this folder (${response.status}).`, "danger");
    }
    return;
  }
  const listing = await response.json();
  body.replaceChildren(...listing.entries.map(entryRow));
  empty.classList.toggle("d-none", listing.entries.length > 0);
  if (listing.entries.length) {
    zipLink.href = zipUrl(listing.path);
    zipLink.classList.remove("d-none");
  }
}

window.addEventListener("popstate", () => load(currentPath()));
load(currentPath());
