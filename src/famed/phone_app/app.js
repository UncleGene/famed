// famed phone viewer: read-only, decrypts bundle.json on the device (ADR-046).
import { decryptBundle, deriveKey } from "./bundle-crypto.js";

const DB_NAME = "famed-phone";
const STORE = "keys";

const view = document.getElementById("view");
const unlockForm = document.getElementById("unlock");
const passphraseInput = document.getElementById("passphrase");
const unlockError = document.getElementById("unlock-error");
const lockButton = document.getElementById("lock");
const homeLink = document.getElementById("home");
const updated = document.getElementById("updated");

let envelope = null;
let payload = null;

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
  lockButton.hidden = true;
  homeLink.hidden = true;
  updated.textContent = "";
  unlockError.textContent = message;
}

function renderRoute() {
  if (!payload) return;
  const [path, anchor] = decodeURIComponent(location.hash.replace(/^#\/?/, "")).split("~");
  const page = path ? payload.pages[path] : null;
  if (page) {
    document.title = page.title;
    view.innerHTML = page.html;
  } else {
    document.title = "famed";
    const list = document.createElement("ul");
    list.className = "persons";
    for (const person of payload.persons) {
      const link = document.createElement("a");
      link.href = `#/${person.path}`;
      link.textContent = person.name;
      const item = document.createElement("li");
      item.append(link);
      list.append(item);
    }
    const heading = document.createElement("h1");
    heading.textContent = "Household";
    view.replaceChildren(heading, list);
  }
  const target = anchor ? document.getElementById(anchor) : null;
  if (target) target.scrollIntoView();
  else window.scrollTo(0, 0);
}

function showOpened() {
  unlockForm.hidden = true;
  lockButton.hidden = false;
  homeLink.hidden = false;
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
