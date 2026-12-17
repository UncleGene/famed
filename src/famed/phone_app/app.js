// famed phone viewer: read-only, decrypts bundle.json on the device (ADR-046).
import { decryptBundle, deriveKey } from "./bundle-crypto.js";

const DB_NAME = "famed-phone";
const STORE = "keys";

const view = document.getElementById("view");
const unlockForm = document.getElementById("unlock");
const passphraseInput = document.getElementById("passphrase");
const unlockError = document.getElementById("unlock-error");
const lockButton = document.getElementById("lock");
const updated = document.getElementById("updated");
const bar = document.getElementById("bar");
const personSelect = document.getElementById("person");
const sections = document.getElementById("sections");
const tabs = document.getElementById("tabs");
const householdFooter = document.getElementById("household-footer");

// The reports behind each tab, by file name; the first present one opens.
// Everything else a person has is listed under More.
const TAB_REPORTS = {
  labs: [
    ["flagged-for-discussion", "To discuss"],
    ["lab-results", "All results"],
    ["lab-conflicts", "Conflicts"],
  ],
  meds: [
    ["current-medications", "Current"],
    ["medication-safety-alerts", "Safety"],
    ["medication-conflicts", "Conflicts"],
  ],
  history: [
    ["medical-history-summary", "History"],
    ["immunizations", "Vaccines"],
  ],
};
const MORE = "more";

let envelope = null;
let payload = null;
let shownPath = "";
let followedLink = false;
const scrollPositions = new Map();

// The derived key is stored non-extractable: the page can use it but never read it back.
function keyStore(mode, action) {
  return new Promise((resolve, reject) => {
    const open = indexedDB.open(DB_NAME, 1);
    open.onupgradeneeded = () => open.result.createObjectStore(STORE);
    open.onerror = () => reject(open.error);
    open.onsuccess = () => {
      const request = action(open.result.transaction(STORE, mode).objectStore(STORE));
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    };
  });
}

const loadKey = (salt) => keyStore("readonly", (store) => store.get(salt));
const saveKey = (salt, key) => keyStore("readwrite", (store) => store.put(key, salt));
const forgetKeys = () => keyStore("readwrite", (store) => store.clear());

function showLocked(message = "") {
  payload = null;
  view.replaceChildren();
  unlockForm.hidden = false;
  for (const part of [bar, sections, tabs, householdFooter]) part.hidden = true;
  // Nothing about the household stays readable in a locked page.
  document.title = "famed";
  personSelect.replaceChildren();
  sections.replaceChildren();
  for (const anchor of tabs.children) anchor.removeAttribute("href");
  updated.textContent = "";
  scrollPositions.clear();
  unlockError.textContent = message;
}

function link(href, text, current = false) {
  const anchor = document.createElement("a");
  anchor.href = href;
  anchor.textContent = text;
  if (current) anchor.setAttribute("aria-current", "page");
  return anchor;
}

function linkList(title, entries) {
  const heading = document.createElement("h1");
  heading.textContent = title;
  const list = document.createElement("ul");
  list.className = "links";
  for (const [path, text] of entries) {
    const item = document.createElement("li");
    item.append(link(`#/${path}`, text));
    list.append(item);
  }
  document.title = title;
  view.replaceChildren(heading, list);
}

const personOf = (path) => path.split("/", 1)[0];
const overviewOf = (person) => `${person}/${person}`;

function presentReports(person, tab) {
  return TAB_REPORTS[tab]
    .map(([stem, label]) => [`${person}/${stem}`, label])
    .filter(([path]) => payload.pages[path]);
}

// Every page no tab leads to, newest visit packet first.
function otherReports(person) {
  const tabbed = new Set([overviewOf(person)]);
  for (const tab of Object.keys(TAB_REPORTS)) {
    for (const [path] of presentReports(person, tab)) tabbed.add(path);
  }
  const paths = Object.keys(payload.pages).filter(
    (path) => path.startsWith(`${person}/`) && !tabbed.has(path),
  );
  const isPacket = (path) => path.includes("/doctor-visit-packets/");
  const packetDate = (path) =>
    path.split("/").pop().replace(/^(\d{4})(\d{2})(\d{2}).*$/, "$1-$2-$3");
  return [
    ...paths.filter((path) => !isPacket(path)).map((path) => [path, payload.pages[path].title]),
    ...paths
      .filter(isPacket)
      .sort()
      .reverse()
      .map((path) => [path, `Visit packet ${packetDate(path)}`]),
  ];
}

function renderNavigation(path) {
  const person = personOf(path);
  bar.hidden = tabs.hidden = !person;
  householdFooter.hidden = Boolean(person);
  sections.hidden = true;
  if (!person) return;
  personSelect.value = person;
  let active = path === overviewOf(person) ? "overview" : MORE;
  for (const tab of Object.keys(TAB_REPORTS)) {
    const reports = presentReports(person, tab);
    if (reports.some(([report]) => report === path)) {
      active = tab;
      sections.hidden = reports.length < 2;
      sections.replaceChildren(
        ...reports.map(([report, label]) => link(`#/${report}`, label, report === path)),
      );
    }
  }
  for (const anchor of tabs.children) {
    const tab = anchor.dataset.tab;
    const first = tab === "overview" ? overviewOf(person) : `${person}/${MORE}`;
    const target = TAB_REPORTS[tab] ? presentReports(person, tab)[0]?.[0] : first;
    anchor.hidden = !target;
    anchor.href = `#/${target}`;
    if (tab === active) anchor.setAttribute("aria-current", "page");
    else anchor.removeAttribute("aria-current");
  }
}

function renderRoute() {
  if (!payload) return;
  let [path, anchor] = decodeURIComponent(location.hash.replace(/^#\/?/, "")).split("~");
  const page = Object.hasOwn(payload.pages, path) ? payload.pages[path] : null;
  const isMore = payload.persons.some((person) => path === `${personOf(person.path)}/${MORE}`);
  if (page) {
    document.title = page.title;
    view.innerHTML = page.html;
  } else if (isMore) {
    linkList("More", otherReports(personOf(path)));
  } else {
    path = "";
    linkList("Household", payload.persons.map((person) => [person.path, person.name]));
  }
  shownPath = path;
  renderNavigation(path);
  const target = anchor ? document.getElementById(anchor) : null;
  if (target) {
    for (let node = target; node; node = node.parentElement) {
      if (node.tagName === "DETAILS") node.open = true;
    }
    target.scrollIntoView();
  } else {
    // Back returns to where the reader was; a followed link starts at the top.
    window.scrollTo(0, followedLink ? 0 : (scrollPositions.get(path) ?? 0));
  }
  followedLink = false;
}

function showOpened() {
  unlockForm.hidden = true;
  personSelect.replaceChildren(
    ...payload.persons.map((person) => new Option(person.name, personOf(person.path))),
  );
  updated.textContent = `Updated ${new Date(payload.built_at).toLocaleString()}`;
  renderRoute();
}

unlockForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  unlockError.textContent = "Unlocking…";
  let key;
  try {
    key = await deriveKey(passphraseInput.value, envelope);
    payload = await decryptBundle(key, envelope);
  } catch {
    showLocked("Wrong passphrase, or the bundle is damaged.");
    return;
  }
  passphraseInput.value = "";
  unlockError.textContent = "";
  showOpened();
  // Private browsing may refuse storage; the app then asks again next time.
  await saveKey(envelope.kdf.salt, key).catch(() => {});
});

lockButton.addEventListener("click", async () => {
  await forgetKeys();
  showLocked();
});

document.addEventListener("click", (event) => {
  const anchor = event.target.closest("a");
  if (anchor && anchor.hash !== location.hash) followedLink = true;
});

// Switching person keeps the open report when the other person has it too.
personSelect.addEventListener("change", () => {
  const person = personSelect.value;
  const same = shownPath.replace(/^[^/]+/, person);
  followedLink = true;
  location.hash = `#/${payload.pages[same] || same === `${person}/${MORE}` ? same : overviewOf(person)}`;
});

window.addEventListener("scroll", () => scrollPositions.set(shownPath, window.scrollY), {
  passive: true,
});
window.addEventListener("hashchange", renderRoute);

async function start() {
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("./sw.js");
  try {
    envelope = await (await fetch("./bundle.json", { cache: "no-cache" })).json();
  } catch {
    showLocked("Could not load the bundle. Open the app online once.");
    unlockForm.hidden = true;
    return;
  }
  const remembered = await loadKey(envelope.kdf.salt).catch(() => null);
  if (remembered) {
    try {
      payload = await decryptBundle(remembered, envelope);
    } catch {
      await forgetKeys();
    }
  }
  if (payload) showOpened();
  else showLocked();
}

start();
