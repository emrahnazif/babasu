// Drop zone: drag files or folders onto it, or click it to choose files.
// - In the desktop window (window.pywebview.api): collects real paths as hidden form fields named
//   by data-name, and asks data-preview for server-side thumbnails.
// - In a standard browser (including LAN / `babasu serve`): collects File objects via HTML5 drop
//   (walking dropped folders recursively via webkitGetAsEntry) or a file picker, previews them
//   locally, and attaches them as <input type="file" name="files"> + hidden file_names fields so
//   both standard multipart form submits and data-background-form upload them cleanly.
const desktop = () => Boolean(window.pywebview?.api);
const VIDEO_SUFFIXES = new Set([".mp4", ".m4v", ".mov", ".avi", ".mkv", ".webm", ".mpg", ".mpeg", ".wmv", ".flv", ".ts"]);
const SHOWN = 12;

function suffixOf(name) {
  const dot = name.lastIndexOf(".");
  return dot >= 0 ? name.slice(dot).toLowerCase() : "";
}

function plural(n, word) {
  return `${n.toLocaleString()} ${n === 1 ? word : word + "s"}`;
}

async function readEntry(entry, prefix = "") {
  if (entry.name.startsWith(".")) return [];
  if (entry.isFile) {
    const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
    return [{ file, relName: prefix ? `${prefix}/${entry.name}` : entry.name }];
  }
  if (entry.isDirectory) {
    const reader = entry.createReader();
    const entries = [];
    while (true) {
      const batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
      if (!batch.length) break;
      entries.push(...batch);
    }
    const nextPrefix = prefix ? `${prefix}/${entry.name}` : entry.name;
    const found = [];
    for (const child of entries) found.push(...(await readEntry(child, nextPrefix)));
    return found;
  }
  return [];
}

async function filesFromDrop(dataTransfer) {
  const items = [...(dataTransfer.items || [])];
  const entries = items.map((item) => item.webkitGetAsEntry?.()).filter(Boolean);
  if (entries.length) {
    const out = [];
    for (const entry of entries) out.push(...(await readEntry(entry)));
    return out;
  }
  return [...(dataTransfer.files || [])].map((file) => ({ file, relName: file.webkitRelativePath || file.name }));
}

function setUp(zone) {
  const output = zone.querySelector("output");
  const acceptSet = zone.dataset.accept ? new Set(zone.dataset.accept.split(",").map((s) => s.trim().toLowerCase()).filter(Boolean)) : null;
  const paths = new Set();
  const uploads = []; // [{file, relName, key}]
  const uploadKeys = new Set();
  const objectUrls = [];
  let asked = 0;

  function targetForm() {
    return zone.dataset.form ? document.getElementById(zone.dataset.form) : zone.closest("form");
  }

  // Hidden file input submitted with the form in browser mode.
  const submitFiles = Object.assign(document.createElement("input"), {
    type: "file",
    name: "files",
    multiple: true,
    hidden: true,
  });
  if (zone.dataset.form) submitFiles.setAttribute("form", zone.dataset.form);
  zone.append(submitFiles);

  // Separate picker input so choosing more files appends instead of replacing.
  const picker = Object.assign(document.createElement("input"), {
    type: "file",
    multiple: true,
    hidden: true,
  });
  if (zone.dataset.accept) picker.accept = zone.dataset.accept;
  zone.append(picker);

  function syncUploadInputs() {
    const dt = new DataTransfer();
    for (const old of zone.querySelectorAll("input[data-upload-name]")) old.remove();
    for (const item of uploads) {
      dt.items.add(item.file);
      const hidden = Object.assign(document.createElement("input"), {
        type: "hidden",
        name: "file_names",
        value: item.relName,
      });
      hidden.dataset.uploadName = "1";
      if (zone.dataset.form) hidden.setAttribute("form", zone.dataset.form);
      zone.append(hidden);
    }
    submitFiles.files = dt.files;
    const form = targetForm();
    if (form && uploads.length) form.enctype = "multipart/form-data";
  }

  function revokePreviews() {
    while (objectUrls.length) URL.revokeObjectURL(objectUrls.pop());
  }

  function renderUploadPreview(rejected = []) {
    revokePreviews();
    output.replaceChildren();
    if (!uploads.length && !rejected.length) return;

    const videos = uploads.filter(({ relName }) => VIDEO_SUFFIXES.has(suffixOf(relName))).length;
    const images = uploads.length - videos;
    const parts = [];
    if (images || !videos) parts.push(plural(images, "image"));
    if (videos) parts.push(plural(videos, "video"));

    const summary = document.createElement("p");
    summary.textContent = parts.join(" and ");
    output.append(summary);

    if (rejected.length) {
      const err = document.createElement("p");
      err.className = "error";
      err.textContent = `Skipped unsupported: ${rejected.slice(0, 6).join(", ")}${rejected.length > 6 ? ` and ${rejected.length - 6} more` : ""}`;
      output.append(err);
    }

    if (uploads.length) {
      const gallery = document.createElement("div");
      gallery.className = "gallery";
      gallery.style.setProperty("--columns", "6");
      gallery.style.setProperty("--min", "4rem");
      for (const { file, relName } of uploads.slice(0, SHOWN)) {
        const fig = document.createElement("figure");
        if (VIDEO_SUFFIXES.has(suffixOf(relName))) {
          const cap = document.createElement("figcaption");
          cap.textContent = relName;
          fig.append(cap);
        } else {
          const url = URL.createObjectURL(file);
          objectUrls.push(url);
          const img = Object.assign(document.createElement("img"), { src: url, alt: relName });
          fig.append(img);
        }
        gallery.append(fig);
      }
      output.append(gallery);
    }
  }

  function addFiles(items) {
    const rejected = [];
    let added = 0;
    for (const { file, relName } of items) {
      const name = relName || file.name;
      if (acceptSet && !acceptSet.has(suffixOf(name))) {
        rejected.push(name);
        continue;
      }
      const key = `${name}:${file.size}:${file.lastModified}`;
      if (uploadKeys.has(key)) continue;
      uploadKeys.add(key);
      uploads.push({ file, relName: name, key });
      added++;
    }
    if (added || rejected.length) {
      syncUploadInputs();
      renderUploadPreview(rejected);
    }
  }

  async function showPaths() {
    const mine = ++asked;
    output.textContent = "Looking at them…";
    const body = new URLSearchParams([...paths].map((path) => ["paths", path]));
    const response = await fetch(zone.dataset.preview, { method: "POST", body });
    if (mine === asked) output.innerHTML = response.ok ? await response.text() : "Couldn't look at them.";
  }

  function addPaths(newPaths) {
    const fresh = newPaths.filter((path) => !paths.has(path));
    for (const path of fresh) {
      paths.add(path);
      const input = Object.assign(document.createElement("input"), { type: "hidden", name: zone.dataset.name, value: path });
      if (zone.dataset.form) input.setAttribute("form", zone.dataset.form);
      zone.append(input);
    }
    if (fresh.length && zone.dataset.preview) showPaths();
  }

  function clear() {
    paths.clear();
    uploads.length = 0;
    uploadKeys.clear();
    asked++;
    revokePreviews();
    output.replaceChildren();
    submitFiles.value = "";
    for (const input of zone.querySelectorAll("input[type=hidden]")) input.remove();
  }

  for (const type of ["dragenter", "dragover"]) {
    zone.addEventListener(type, (event) => {
      event.preventDefault();
      zone.classList.add("over");
    });
  }
  zone.addEventListener("dragleave", () => zone.classList.remove("over"));
  zone.addEventListener("drop", async (event) => {
    event.preventDefault();
    zone.classList.remove("over");
    if (!desktop()) {
      const items = await filesFromDrop(event.dataTransfer);
      addFiles(items);
    }
  });
  zone.addEventListener("paths", (event) => addPaths(event.detail));

  picker.addEventListener("change", () => {
    const chosen = [...(picker.files || [])].map((file) => ({ file, relName: file.webkitRelativePath || file.name }));
    picker.value = "";
    addFiles(chosen);
  });

  async function choose() {
    if (desktop()) {
      const accept = zone.dataset.accept ? zone.dataset.accept.split(",") : [];
      addPaths(await window.pywebview.api.choose_files(accept));
    } else {
      picker.click();
    }
  }

  zone.addEventListener("click", (event) => {
    if (event.target.closest("[data-clear]")) clear();
    else if (!event.target.closest("output, .actions")) choose();
  });
  targetForm()?.addEventListener("reset", clear);
}

for (const zone of document.querySelectorAll("[data-drop-paths]")) setUp(zone);
