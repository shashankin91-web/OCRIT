/* OCR IT dashboard.
   Uses only the public HTTP API (the same endpoints curl uses): POST /process, GET /jobs/..., GET /health.
   No build step, no external libraries, no network access beyond this service. */
"use strict";

const TYPES = ["pdf", "png", "jpg", "jpeg", "tif", "tiff", "bmp", "gif", "webp", "heic", "heif", "avif", "jp2",
  "docx", "pptx", "xlsx", "csv"];
const IMAGE_KINDS = new Set(["pdf", "png", "jpg", "tiff", "bmp", "gif", "webp", "heic", "avif", "jp2"]);
const STAGE_TEXT = {
  queued: "Waiting for a free slot", parse: "Reading the document (text + OCR)",
  render: "Writing md / html / txt / json", answer: "Answering from the document", done: "Done",
};
const STEP_ORDER = ["upload", "parse", "render", "answer"];

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined && text !== null) e.textContent = text;
  return e;
};

const state = {
  file: null, fmt: "md", mode: "file", b64Big: "", b64Name: "", autoType: "", job: null, result: null, doc: null, docPromise: null,
  pollTimer: null, clock: null, t0: 0, busy: false,
  shell: defaultShell(),
};

function defaultShell() {
  try {
    const saved = localStorage.getItem("ocrit.shell");
    if (["powershell", "cmd", "bash"].includes(saved)) return saved;
  } catch (_) { /* storage blocked */ }
  return /Win/i.test(navigator.platform || navigator.userAgent) ? "powershell" : "bash";
}

// ====================================================================== helpers

function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { t.hidden = true; }, 1800);
}

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = el("textarea"); ta.value = text; document.body.appendChild(ta); ta.select();
    document.execCommand("copy"); ta.remove();
  }
  toast("Copied");
}

function errorText(body, fallback) {
  if (!body) return fallback;
  const d = body.detail !== undefined ? body.detail : body;
  if (typeof d === "string") return d;
  if (d && d.error) return d.error;
  if (Array.isArray(d)) return d.map((x) => x.msg || JSON.stringify(x)).join("\n");
  return JSON.stringify(d);
}

async function getJSON(url) {
  const r = await fetch(url, { cache: "no-store" });
  let body = null;
  try { body = await r.json(); } catch { /* not JSON */ }
  return { ok: r.ok, status: r.status, body };
}

function fmtBytes(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1048576) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / 1048576).toFixed(1)} MB`;
}

function lineRange(c) {
  return c.line_end !== c.line_start ? `${c.line_start}–${c.line_end}` : `${c.line_start}`;
}

// ====================================================================== form

function buildForm() {
  const sel = $("doc_type");
  sel.appendChild(new Option("auto (detect from content)", "auto"));
  TYPES.forEach((t) => sel.appendChild(new Option(t, t)));
  sel.value = "auto";

  const drop = $("drop"), input = $("file");
  drop.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); } });
  input.addEventListener("change", () => input.files[0] && setFile(input.files[0]));
  input.addEventListener("click", () => { input.value = ""; });
  ["dragenter", "dragover"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("over"); }));
  ["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove("over"); }));
  drop.addEventListener("drop", (e) => { const f = e.dataTransfer.files[0]; if (f) setFile(f); });
  // a file dropped anywhere on the page also works
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("drop", (e) => {
    e.preventDefault();
    const f = e.dataTransfer && e.dataTransfer.files[0];
    if (f) (state.mode === "base64" ? loadB64File(f) : setFile(f));
  });

  $("fmt").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    state.fmt = b.dataset.v;
    $("fmt").querySelectorAll("button").forEach((x) => x.setAttribute("aria-checked", String(x === b)));
    updateCurl();
  });
  $("examples").addEventListener("click", (e) => {
    const b = e.target.closest(".chip"); if (!b) return;
    $("prompt").value = b.textContent; $("prompt").focus(); updateCurl();
  });
  $("prompt").addEventListener("input", updateCurl);
  $("prompt").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) run(); });
  sel.addEventListener("change", updateCurl);
  $("run").addEventListener("click", run);
  $("copy-curl").addEventListener("click", () => copy($("curl-cmd").textContent));
  $("shell").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    state.shell = b.dataset.v;
    try { localStorage.setItem("ocrit.shell", state.shell); } catch (_) { /* storage blocked */ }
    updateCurl();
  });
  $("mode").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    state.mode = b.dataset.v;
    $("mode").querySelectorAll("button").forEach((x) => x.setAttribute("aria-checked", String(x === b)));
    applyMode();
  });
  $("b64-text").addEventListener("input", () => { state.b64Big = ""; state.b64Name = ""; b64Changed(); });
  $("b64-load").addEventListener("click", () => { $("b64-file").value = ""; $("b64-file").click(); });
  $("b64-file").addEventListener("change", (e) => e.target.files[0] && loadB64File(e.target.files[0]));
  $("b64-clear").addEventListener("click", () => {
    state.b64Big = ""; state.b64Name = "";
    const t = $("b64-text"); t.value = ""; t.readOnly = false; t.focus();
    b64Changed();
  });
  sel.addEventListener("change", () => { state.autoType = ""; });
  $("dl-body").addEventListener("click", () => downloadBody(false).catch((e) => formError(String(e))));
  $("copy-body").addEventListener("click", () => downloadBody(true).catch((e) => formError(String(e))));
  $("dl-postman").addEventListener("click", () => downloadPostman(false).catch((e) => formError(String(e))));
  $("copy-postman").addEventListener("click", () => downloadPostman(true).catch((e) => formError(String(e))));
  $("refresh-jobs").addEventListener("click", loadJobs);
  applyMode();
}

// ---------------------------------------------------------------------- Base64 mode

const B64_PREFIX = [  // first characters of the Base64 of each file type
  ["JVBERi0", "pdf", "PDF"], ["iVBORw0KGgo", "png", "PNG image"], ["/9j/", "jpg", "JPEG image"],
  ["R0lGOD", "gif", "GIF image"], ["SUkqA", "tiff", "TIFF image"], ["TU0AK", "tiff", "TIFF image"],
  ["Qk", "bmp", "BMP image"], ["UklGR", "webp", "WEBP image"],
  ["UEsDB", "", "DOCX / PPTX / XLSX (ZIP)"], ["0M8R4KGx", "", "old Office file (.doc/.ppt/.xls, not supported)"],
];
const SHOW_LIMIT = 5 * 1024 * 1024;  // bigger loaded text is kept in memory, not shown in the box

function b64Raw() {
  return state.b64Big || $("b64-text").value;
}

function b64Clean(text) {
  return text.trim().replace(/^data:[^,]*,/i, "").replace(/\s+/g, "");
}

function b64Inspect(text) {
  const c = b64Clean(text);
  if (!c) return null;
  const valid = /^[A-Za-z0-9+/_-]*={0,2}$/.test(c) && c.length % 4 !== 1;
  const hit = B64_PREFIX.find(([p]) => c.startsWith(p));
  return { chars: c.length, bytes: Math.floor(c.length * 3 / 4) - (c.match(/=+$/) || [""])[0].length,
    valid, type: hit ? hit[1] : "", label: hit ? hit[2] : "unknown type" };
}

function applyMode() {
  const b64 = state.mode === "base64";
  $("drop").hidden = b64;
  $("b64-panel").hidden = !b64;
  if (b64) b64Changed(); else {
    if (state.file) setFile(state.file); else updateCurl();
  }
}

function b64Changed() {
  const info = $("b64-info");
  const r = b64Inspect(b64Raw());
  info.classList.remove("b64-info-ok", "b64-info-bad");
  if (!r) {
    info.innerHTML = "Paste Base64 text or load a .txt file. It is sent exactly as given, in the JSON field <code>data</code>.";
  } else if (!r.valid) {
    info.classList.add("b64-info-bad");
    info.textContent = `${r.chars.toLocaleString()} characters, but this is not valid Base64 (other characters, or cut off). `
      + "You can still send it to see the service's error.";
  } else {
    info.classList.add("b64-info-ok");
    info.textContent = `${r.label} · about ${fmtBytes(r.bytes)} once decoded · ${r.chars.toLocaleString()} characters`
      + (state.b64Name ? ` · from ${state.b64Name}` : "");
    const sel = $("doc_type");
    if (r.type && (sel.value === "auto" || sel.value === state.autoType)) { sel.value = r.type; state.autoType = r.type; }
  }
  $("form-error").hidden = true;
  updateCurl();
}

function loadB64File(f) {
  const reader = new FileReader();
  reader.onload = () => {
    const text = String(reader.result);
    const box = $("b64-text");
    state.b64Name = f.name;
    if (text.length > SHOW_LIMIT) {
      state.b64Big = text;
      box.value = `(${f.name}: ${fmtBytes(text.length)} of Base64 loaded; too large to show here. Press Clear to paste instead.)`;
      box.readOnly = true;
    } else {
      state.b64Big = "";
      box.value = text;
      box.readOnly = false;
    }
    b64Changed();
  };
  reader.onerror = () => formError(`Could not read ${f.name}`);
  reader.readAsText(f);
}

function b64FileName() {
  // "Report_base64.txt" -> "Report.pdf"; nothing loaded -> let the service name it
  const r = b64Inspect(b64Raw());
  const ext = r && r.type ? `.${r.type}` : "";
  if (!state.b64Name) return ext ? `document${ext}` : "";
  const stem = state.b64Name.replace(/\.(txt|b64|base64)$/i, "").replace(/[_\-. ]?base64$/i, "") || "document";
  return /\.[a-z0-9]{2,5}$/i.test(stem) ? stem : stem + ext;
}

function setFile(f) {
  state.file = f;
  $("drop").classList.add("has");
  $("drop-main").textContent = f.name;
  $("drop-hint").textContent = `${fmtBytes(f.size)} · click to change`;
  const ext = (f.name.includes(".") ? f.name.split(".").pop() : "").toLowerCase();
  $("doc_type").value = TYPES.includes(ext) ? ext : "auto";
  $("form-error").hidden = true;
  updateCurl();
}

// The curl command is written for the shell picked above it; each shell quotes and continues lines its
// own way, and in Windows PowerShell plain "curl" is Invoke-WebRequest, not curl.
const SHELLS = {
  // single quotes: nothing inside is expanded ($, `, !, \ stay as typed)
  bash: { curl: "curl", cont: " \\\n", q: (s) => `'${s.replace(/'/g, `'\\''`)}'` },
  // single quotes ('' = '); Windows PowerShell 5.1 drops a bare " when passing it to curl.exe, so \"
  powershell: { curl: "curl.exe", cont: " `\n", q: (s) => `'${s.replace(/'/g, "''").replace(/"/g, '\\"')}'` },
  // double quotes; curl.exe reads \" as a quote inside one
  cmd: { curl: "curl.exe", cont: " ^\n", q: (s) => `"${s.replace(/"/g, '\\"')}"` },
};

function curlFileValue(name) {
  // curl -F splits its value at ; and , : such a file name goes inside double quotes
  return /[;,"]/.test(name) ? `file=@"${name.replace(/"/g, '\\"')}"` : `file=@${name}`;
}

function requestFields() {
  return {
    name: state.mode === "base64" ? b64FileName() : (state.file ? state.file.name : "your-file.pdf"),
    doc_type: $("doc_type").value,
    output_format: state.fmt,
    prompt: $("prompt").value.trim() || "OCR this",
  };
}

function updateCurl() {
  const f = requestFields();
  const b64 = state.mode === "base64";
  const sh = SHELLS[state.shell] || SHELLS.bash;
  const url = `${sh.curl} -X POST ${sh.q(`${location.origin}/process?wait=true`)}`;
  // --form-string: the prompt is sent as typed (with -F a leading @ or < would read a file, ; would split it)
  $("curl-cmd").textContent = (b64
    ? [url, `  -H ${sh.q("Content-Type: application/json")}`, `  --data-binary ${sh.q("@ocr-request.json")}`]
    : [
      url,
      `  -F ${sh.q(curlFileValue(f.name))}`,
      `  -F ${sh.q("doc_type=" + f.doc_type)}`,
      `  -F ${sh.q("output_format=" + f.output_format)}`,
      `  --form-string ${sh.q("prompt=" + f.prompt)}`,
    ]).join(sh.cont);
  $("shell").querySelectorAll("button").forEach((x) => x.setAttribute("aria-checked", String(x.dataset.v === state.shell)));
  $("b64-body").hidden = !b64;
  if (b64) {
    const c = b64Clean(b64Raw());
    $("b64-preview").textContent = JSON.stringify({
      data: c ? `${c.slice(0, 24)}… (${c.length.toLocaleString()} characters)` : "<your Base64 text>",
      ...(f.name ? { file_name: f.name } : {}),
      doc_type: f.doc_type, output_format: f.output_format, prompt: f.prompt,
    }, null, 2);
    $("dl-body").disabled = !c;
    $("copy-body").disabled = !c;
    $("dl-body").title = c ? "" : "Paste Base64 first";
  }
  $("mode-hint").innerHTML = b64
    ? "Send Base64 text you already have (pasted, or from a .txt file) inside a JSON body, the way other systems call the API."
    : "Multipart upload, like <code>curl -F file=@…</code>.";
}

function saveJSON(name, obj) {
  const blob = new Blob([JSON.stringify(obj, null, 2)], { type: "application/json" });
  const a = el("a");
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}

function requestBody() {
  const f = requestFields();
  return {
    data: b64Raw().trim(),  // exactly as given
    ...(f.name ? { file_name: f.name } : {}),
    doc_type: f.doc_type, output_format: f.output_format, prompt: f.prompt,
  };
}

async function downloadBody(asCopy) {
  if (!b64Raw().trim()) { formError("Paste Base64 text or load a .txt file first."); return; }
  const body = await requestBody();
  if (asCopy) await copy(JSON.stringify(body, null, 2));
  else { saveJSON("ocr-request.json", body); toast("Saved ocr-request.json to your Downloads folder"); }
}

// Postman collection (format v2.1) for every endpoint. {{baseUrl}} is this server; {{jobId}} is filled in
// automatically by the "Process" requests, so status / result / downloads work right after one of them.
const POSTMAN_EMBED_LIMIT = 10 * 1024 * 1024;

async function downloadPostman(asCopy) {
  const f = requestFields();
  const pasted = b64Raw().trim();
  const b64 = pasted && pasted.length <= POSTMAN_EMBED_LIMIT ? pasted : "PASTE_THE_BASE64_OF_YOUR_FILE_HERE";
  const url = (path, query) => ({
    raw: `{{baseUrl}}/${path}${query ? "?" + query.map((q) => `${q.key}=${q.value}`).join("&") : ""}`,
    host: ["{{baseUrl}}"], path: path.split("/"), ...(query ? { query } : {}),
  });
  const saveJob = [{
    listen: "test",
    script: { type: "text/javascript", exec: [
      "const b = pm.response.json();",
      "if (b.job_id) pm.collectionVariables.set('jobId', b.job_id);",
    ] },
  }];
  const formdata = [
    { key: "file", type: "file", src: [], description: "Pick the document (PDF, image, DOCX, PPTX, XLSX, CSV)" },
    { key: "doc_type", value: f.doc_type, type: "text", description: "pdf | png | jpg | tiff | docx | pptx | xlsx | csv | … | auto" },
    { key: "output_format", value: f.output_format, type: "text", description: "md | html | txt | json" },
    { key: "prompt", value: f.prompt, type: "text", description: "OCR this, or OCR plus questions" },
  ];
  const get = (name, path, query, description) => ({
    name, request: { method: "GET", header: [], url: url(path, query), description },
  });
  const collection = {
    info: {
      name: "OCR IT",
      description: "OCR IT API: OCR / parse a document and answer questions from it with page and line citations. "
        + "Set baseUrl to the server address. jobId is filled in by the Process requests.",
      schema: "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
    },
    variable: [
      { key: "baseUrl", value: location.origin },
      { key: "jobId", value: "" },
    ],
    item: [
      {
        name: "Process - file upload (waits for the result)",
        event: saveJob,
        request: {
          method: "POST", header: [], url: url("process", [{ key: "wait", value: "true" }]),
          body: { mode: "formdata", formdata },
          description: "Multipart upload. Pick your file in the 'file' field before sending.",
        },
      },
      {
        name: "Process - Base64 JSON (waits for the result)",
        event: saveJob,
        request: {
          method: "POST", header: [{ key: "Content-Type", value: "application/json" }],
          url: url("process", [{ key: "wait", value: "true" }]),
          body: {
            mode: "raw",
            raw: JSON.stringify({ data: b64, ...(state.mode === "base64" && f.name ? { file_name: f.name } : {}),
              doc_type: state.mode === "base64" ? f.doc_type : "pdf",
              output_format: f.output_format, prompt: f.prompt }, null, 2),
            options: { raw: { language: "json" } },
          },
          description: "Base64 text of a document in the 'data' field (or 'file_base64'). A data URL "
            + "(data:application/pdf;base64,...) also works. Set doc_type to the original file's type.",
        },
      },
      {
        name: "Process - file upload (returns job_id at once)",
        event: saveJob,
        request: {
          method: "POST", header: [], url: url("process"), body: { mode: "formdata", formdata },
          description: "Returns 202 with job_id; then poll 'Job status' and fetch 'Job result'.",
        },
      },
      get("Job status", "jobs/{{jobId}}", null, "queued | running | completed | completed_with_warnings | failed, with stage and progress."),
      get("Job result", "jobs/{{jobId}}/result", null, "202 while running; 200 with answers and the document; 400 bad file; 500 server error."),
      get("Download document (md)", "jobs/{{jobId}}/document.md"),
      get("Download document (html)", "jobs/{{jobId}}/document.html"),
      get("Download document (txt)", "jobs/{{jobId}}/document.txt"),
      get("Download document (json)", "jobs/{{jobId}}/document.json"),
      get("Page image with cited lines highlighted", "jobs/{{jobId}}/pages/1/image",
        [{ key: "lines", value: "1-3" }], "PDF and image inputs. lines: e.g. 4 or 4-6 or 3-5,12."),
      get("Recent jobs", "jobs", [{ key: "limit", value: "20" }]),
      get("Health", "health", null, "Configured models and whether they are reachable."),
    ],
  };
  if (asCopy) {
    await copy(JSON.stringify(collection, null, 2));
  } else {
    saveJSON("OCR-IT.postman_collection.json", collection);
  }
  if (pasted.length > POSTMAN_EMBED_LIMIT) {
    toast("Base64 over 10 MB: paste it into the Base64 request's data field yourself");
  } else if (!asCopy) {
    toast("Saved OCR-IT.postman_collection.json to your Downloads folder");
  }
}

function formError(msg) {
  const e = $("form-error");
  e.textContent = msg;
  e.hidden = !msg;
}

// ====================================================================== run + progress

function show(which) {
  $("empty").hidden = which !== "empty";
  $("progress").hidden = which !== "progress";
  $("failed").hidden = which !== "failed";
  $("out").hidden = which !== "out";
}

function setSteps(stage, frac, msg) {
  const idx = STEP_ORDER.indexOf(stage === "queued" ? "parse" : stage);
  $("steps").querySelectorAll("li").forEach((li, i) => {
    li.classList.toggle("done", idx > i || stage === "done");
    li.classList.toggle("now", idx === i && stage !== "done");
  });
  $("bar").style.width = `${Math.round(Math.max(0, Math.min(1, frac)) * 100)}%`;
  $("prog-msg").textContent = msg || "";
}

function startClock() {
  state.t0 = Date.now();
  clearInterval(state.clock);
  const tick = () => { $("elapsed").textContent = `${Math.round((Date.now() - state.t0) / 1000)} s`; };
  tick();
  state.clock = setInterval(tick, 500);
}

function stopWork() {
  clearInterval(state.clock);
  clearTimeout(state.pollTimer);
  state.busy = false;
  $("run").disabled = false;
  $("run").textContent = "Run";
}

async function run() {
  if (state.busy) return;
  const asBase64 = state.mode === "base64";
  if (asBase64 && !b64Raw().trim()) { formError("Paste Base64 text or load a .txt file."); $("b64-text").focus(); return; }
  if (!asBase64 && !state.file) { formError("Please attach a file."); return; }
  const prompt = $("prompt").value.trim();
  if (!prompt) { formError("Please enter a prompt (for example: OCR this)."); $("prompt").focus(); return; }
  formError("");
  state.busy = true;
  $("run").disabled = true;
  $("run").textContent = "Working…";
  resetResult();
  show("progress");
  $("prog-title").textContent = "Uploading…";
  startClock();
  let payload;
  if (asBase64) {
    // The Base64 text exactly as pasted / loaded, in the JSON field "data" (what other systems send)
    const body = requestBody();
    body.prompt = prompt;
    payload = JSON.stringify(body);
    setSteps("upload", 0, `Base64 text · ${fmtBytes(body.data.length)}`);
  } else {
    setSteps("upload", 0, `${state.file.name} · ${fmtBytes(state.file.size)}`);
    payload = new FormData();
    payload.append("file", state.file, state.file.name);
    payload.append("doc_type", $("doc_type").value);
    payload.append("output_format", state.fmt);
    payload.append("prompt", prompt);
  }

  // XMLHttpRequest (not fetch) so a large upload shows its progress
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/process");
  if (asBase64) xhr.setRequestHeader("Content-Type", "application/json");
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable) setSteps("upload", 0.15 * e.loaded / e.total,
      `Uploading${asBase64 ? " (Base64 JSON)" : ""} ${fmtBytes(e.loaded)} of ${fmtBytes(e.total)}`);
  };
  xhr.onerror = () => { stopWork(); fail("The service could not be reached. Is it running?"); };
  xhr.onload = () => {
    let body = null;
    try { body = JSON.parse(xhr.responseText); } catch { /* not JSON */ }
    if (xhr.status >= 400 || !body || !body.job_id) {
      stopWork();
      show("empty");
      formError(errorText(body, `HTTP ${xhr.status}: ${xhr.responseText.slice(0, 300)}`));
      return;
    }
    openJob(body.job_id, true);
  };
  xhr.send(payload);
}

function openJob(jobId, fresh) {
  state.job = jobId;
  if (location.hash !== `#job=${jobId}`) history.replaceState(null, "", `#job=${jobId}`);
  markActiveJob();
  if (!fresh) { resetResult(); show("progress"); startClock(); }
  $("prog-title").textContent = "Working…";
  poll();
}

async function poll() {
  const jobId = state.job;
  let r;
  try { r = await getJSON(`/jobs/${jobId}`); } catch { r = { ok: false, status: 0 }; }
  if (jobId !== state.job) return; // another job was opened meanwhile
  if (!r.ok) {
    if (r.status === 404) { stopWork(); fail(`Job ${jobId} not found (it may have expired).`); return; }
    state.pollTimer = setTimeout(poll, 2000);
    return;
  }
  const j = r.body;
  const stage = j.stage || j.status;
  const prog = j.progress || "";
  let frac = 0.18, detail = "";
  const m = /^(\d+)\s*\/\s*(\d+)/.exec(prog);
  if (stage === "parse" && m) {
    frac = 0.18 + 0.67 * (+m[1] / Math.max(1, +m[2]));
    detail = ` · ${m[1]} of ${m[2]}`;
  } else if (stage === "render") frac = 0.88;
  else if (stage === "answer") frac = 0.94;
  else if (prog) detail = ` · ${prog}`;
  setSteps(stage, frac, (STAGE_TEXT[stage] || stage) + detail);

  if (j.status === "queued" || j.status === "running") {
    state.pollTimer = setTimeout(poll, 800);
    return;
  }
  stopWork();
  if (j.status === "failed") { fail(j.error || "The job failed."); loadJobs(); return; }
  setSteps("done", 1, "Done");
  await loadResult(jobId);
  loadJobs();
}

function fail(msg) {
  show("failed");
  const f = $("failed");
  f.replaceChildren(el("b", null, "The document could not be processed"), document.createTextNode(msg));
}

// ====================================================================== result

function resetResult() {
  state.result = null; state.doc = null; state.docPromise = null;
  $("answers").replaceChildren();
  $("preview").replaceChildren();
  $("raw").textContent = "";
  $("hits").hidden = true;
  $("search").value = "";
}

function loadDoc() {
  if (!state.docPromise) {
    const jobId = state.job;
    state.docPromise = fetch(`/jobs/${jobId}/document.json?download=false`, { cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (jobId !== state.job || !d) return null;
        state.doc = d;
        state.doc.byNum = new Map(d.pages.map((p) => [p.number, p]));
        return state.doc;
      })
      .catch(() => null);
  }
  return state.docPromise;
}

async function loadResult(jobId) {
  const r = await getJSON(`/jobs/${jobId}/result`);
  if (jobId !== state.job) return;
  if (r.status === 202) { openJob(jobId, false); return; }
  if (!r.ok) { fail(errorText(r.body, `HTTP ${r.status}`)); return; }
  const res = r.body;
  state.result = res;
  loadDoc();
  show("out");
  renderSummary(res);
  renderAnswers(res);
  renderDocument(res);
  renderPages(res);
}

function renderSummary(res) {
  const s = res.stats || {};
  const box = $("summary");
  const meta = el("div", "meta");
  const item = (label, value) => {
    const span = el("span");
    span.append(document.createTextNode(label + " "), el("b", null, value));
    meta.appendChild(span);
  };
  item("Type", res.doc_type.toUpperCase());
  item("Pages", String(res.page_count));
  if (s.pages_ocr !== undefined) item("Read by OCR", String(s.pages_ocr));
  if (s.total_seconds !== undefined) item("Time", `${s.total_seconds} s`);
  item("Mode", res.mode === "ocr_only" ? "OCR only" : "OCR + answers");
  const id = el("button", "ghost small", `Job ${res.job_id}`);
  id.title = "Copy job id";
  id.addEventListener("click", () => copy(res.job_id));
  box.replaceChildren(el("div", "fname", res.file_name), meta, id);

  const w = res.warnings || [];
  $("warnings").hidden = !w.length;
  $("warn-title").textContent = `${w.length} warning${w.length === 1 ? "" : "s"}`;
  $("warn-list").replaceChildren(...w.slice(0, 200).map((x) => el("li", null, x)));
  $("warnings").open = w.length > 0 && w.length <= 3;
}

function renderAnswers(res) {
  const answers = res.answers || [];
  $("answers-wrap").hidden = !answers.length;
  const box = $("answers");
  box.replaceChildren();
  let opened = false;
  answers.forEach((a) => {
    const kind = !a.found ? "missing" : a.verified ? "found" : "partial";
    const card = el("article", `answer ${kind}`);
    const q = el("div", "q");
    q.appendChild(el("span", null, a.question));
    q.appendChild(el("span", `badge ${kind === "found" ? "ok" : kind === "partial" ? "warn" : "no"}`,
      kind === "found" ? "Verified in document" : kind === "partial" ? "Check citation" : "Not found"));
    card.append(q, el("div", "a", a.answer));
    if (a.note) card.appendChild(el("div", "note", a.note));
    if (a.citations && a.citations.length) {
      const cites = el("div", "cites");
      const viewer = el("div", "viewer");
      viewer.hidden = true;
      a.citations.forEach((c) => {
        const b = el("button", "cite", `Page ${c.page} · line ${lineRange(c)}`);
        b.type = "button";
        b.title = c.quote || "";
        b.setAttribute("aria-expanded", "false");
        b.addEventListener("click", () => {
          const open = b.getAttribute("aria-expanded") === "true";
          cites.querySelectorAll(".cite").forEach((x) => x.setAttribute("aria-expanded", "false"));
          if (open) { viewer.hidden = true; return; }
          b.setAttribute("aria-expanded", "true");
          showCitation(viewer, c);
        });
        cites.appendChild(b);
      });
      card.append(cites, viewer);
      if (!opened && a.found) {
        opened = true;
        queueMicrotask(() => cites.querySelector(".cite").click());
      }
    }
    box.appendChild(card);
  });
}

async function showCitation(viewer, c) {
  const res = state.result;
  const hasImage = IMAGE_KINDS.has(res.doc_type);
  viewer.hidden = false;
  viewer.className = hasImage ? "viewer" : "viewer noimg";
  viewer.replaceChildren();

  if (hasImage) {
    const shot = el("div", "shot");
    shot.appendChild(el("div", "loading", "Loading page…"));
    const img = new Image();
    img.alt = `Page ${c.page} with the cited lines highlighted`;
    img.onload = () => {
      shot.replaceChildren(img, el("div", "cap", c.bbox && c.bbox.length
        ? `Page ${c.page} · highlighted where the answer was found`
        : `Page ${c.page} · this page was read by OCR, so the exact position is not known; see the lines`));
    };
    img.onerror = () => shot.replaceChildren(el("div", "loading", "Page image not available"));
    img.addEventListener("click", () => zoom(img.src));
    img.src = `/jobs/${state.job}/pages/${c.page}/image?lines=${c.line_start}-${c.line_end}`;
    viewer.appendChild(shot);
  }

  const side = el("div");
  if (c.quote) side.appendChild(el("p", "quote", `“${c.quote}”`));
  const lines = el("div", "lines");
  lines.appendChild(el("div", null, "Loading lines…"));
  side.appendChild(lines);
  const open = el("button", "ghost small", "Open in Lines tab");
  open.style.marginTop = "8px";
  open.addEventListener("click", () => { selectTab("lines"); showPage(c.page, c.line_start, c.line_end); });
  side.appendChild(open);
  viewer.appendChild(side);

  const doc = await loadDoc();
  const page = doc && doc.byNum.get(c.page);
  if (!page) { lines.replaceChildren(el("div", null, "Lines not available")); return; }
  const rows = page.lines.filter((l) => l.n >= c.line_start - 3 && l.n <= c.line_end + 3);
  lines.replaceChildren(...rows.map((l) => lineRow(l, l.n >= c.line_start && l.n <= c.line_end)));
  const first = lines.querySelector(".hl");
  if (first) lines.scrollTop = first.offsetTop - lines.offsetTop - 30;
}

function lineRow(l, hl, needle) {
  const row = el("div", hl ? "hl" : null);
  row.dataset.n = l.n;
  row.appendChild(el("span", "n", `L${l.n}`));
  const t = el("span");
  if (needle) {
    const lower = l.text.toLowerCase();
    let i = 0, k;
    while ((k = lower.indexOf(needle, i)) >= 0) {
      t.append(document.createTextNode(l.text.slice(i, k)), el("mark", null, l.text.slice(k, k + needle.length)));
      i = k + needle.length;
    }
    t.append(document.createTextNode(l.text.slice(i)));
  } else {
    t.textContent = l.text;
  }
  row.appendChild(t);
  return row;
}

function zoom(src) {
  const z = el("div", "zoom");
  const img = new Image();
  img.src = src;
  z.appendChild(img);
  z.addEventListener("click", () => z.remove());
  document.addEventListener("keydown", function esc(e) { if (e.key === "Escape") { z.remove(); document.removeEventListener("keydown", esc); } });
  document.body.appendChild(z);
}

// ---------------------------------------------------------------------- document tabs

function renderDocument(res) {
  const stem = res.file_name.replace(/\.[^.]+$/, "") || "document";
  const dl = $("downloads");
  dl.replaceChildren(...["md", "html", "txt", "json"].map((f) => {
    const a = el("a", `dl${f === res.output_format ? " main" : ""}`, `.${f}`);
    a.href = `/jobs/${res.job_id}/document.${f}`;
    a.download = `${stem}.${f}`;
    a.title = `Download as ${f.toUpperCase()}`;
    return a;
  }));
  loadPreview(res.job_id);
  $("raw-tab").textContent = `Output (.${res.document.format})`;
  const content = res.document.content || "";
  const LIMIT = 400000;
  $("raw").textContent = content.length > LIMIT ? content.slice(0, LIMIT) : content;
  $("raw-note").textContent = content.length > LIMIT
    ? `Showing the first ${LIMIT.toLocaleString()} of ${content.length.toLocaleString()} characters; download for all of it.`
    : `${content.length.toLocaleString()} characters`;
  selectTab("preview");
}

// The service's HTML output, shown inside the page (no iframe): parsed with DOMParser (which runs
// nothing), scripts and inline handlers removed, styles scoped inside a shadow root.
async function loadPreview(jobId) {
  const host = $("preview");
  const root = host.shadowRoot || host.attachShadow({ mode: "open" });
  root.replaceChildren(el("div", "loading", "Loading preview…"));
  root.appendChild(Object.assign(document.createElement("style"), { textContent: ".loading{padding:40px;text-align:center;color:#57606a;font:14px system-ui}" }));
  let text;
  try {
    const r = await fetch(`/jobs/${jobId}/document.html?download=false`, { cache: "no-store" });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    text = await r.text();
  } catch (e) {
    root.replaceChildren(el("div", "loading", `Preview not available (${e.message})`));
    return;
  }
  if (jobId !== state.job) return;
  const MAX = 6_000_000;
  $("preview-note").textContent = text.length > MAX ? "Large document: preview shows the start only; download for all of it." : "";
  const parsed = new DOMParser().parseFromString(text.length > MAX ? text.slice(0, MAX) : text, "text/html");
  parsed.querySelectorAll("script, iframe, object, embed, link, meta, base, #toggle").forEach((n) => n.remove());
  parsed.querySelectorAll("*").forEach((n) => {
    for (const a of [...n.attributes]) {
      if (/^on/i.test(a.name) || /^\s*javascript:/i.test(a.value)) n.removeAttribute(a.name);
    }
  });
  const css = [...parsed.querySelectorAll("style")].map((st) => st.textContent).join("\n")
    .replace(/\bbody\b/g, ".doc-body");
  const wrap = document.createElement("div");
  wrap.className = "doc-body";
  wrap.append(...parsed.body.childNodes);
  const style = document.createElement("style");
  style.textContent = css + "\n:host{display:block}.doc-body{margin:0 auto!important}";
  root.replaceChildren(style, wrap);
  wrap.classList.toggle("show-ln", $("show-ln").checked);
}

function selectTab(name) {
  document.querySelectorAll(".tabs button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.tab === name)));
  document.querySelectorAll(".tabpanel").forEach((p) => { p.hidden = p.dataset.panel !== name; });
  if (name === "lines") initLines();
}

async function initLines() {
  const doc = await loadDoc();
  if (!doc) { $("page-lines").replaceChildren(el("div", null, "Lines not available")); return; }
  const pick = $("page-pick");
  if (pick.dataset.job !== state.job) {
    pick.dataset.job = state.job;
    pick.replaceChildren(...doc.pages.map((p) => new Option(`${p.label || "Page " + p.number} · ${p.lines.length} lines`, p.number)));
    showPage(doc.pages.length ? doc.pages[0].number : 1);
  }
}

async function showPage(num, a, b, needle) {
  const doc = await loadDoc();
  const page = doc && doc.byNum.get(+num);
  const box = $("page-lines");
  if (!page) { box.replaceChildren(el("div", null, "No lines on this page")); return; }
  $("page-pick").value = String(page.number);
  if (!page.lines.length) { box.replaceChildren(el("div", null, page.note || "No text on this page")); return; }
  box.replaceChildren(...page.lines.map((l) => lineRow(l, a !== undefined && l.n >= a && l.n <= (b || a), needle)));
  const hl = box.querySelector(".hl");
  box.scrollTop = hl ? hl.offsetTop - box.offsetTop - 60 : 0;
}

let searchTimer = null;
function search() {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(async () => {
    const needle = $("search").value.trim().toLowerCase();
    const hits = $("hits");
    if (needle.length < 2) { hits.hidden = true; return; }
    const doc = await loadDoc();
    if (!doc) return;
    const found = [];
    let total = 0;
    for (const p of doc.pages) {
      for (const l of p.lines) {
        if (l.text.toLowerCase().includes(needle)) {
          total += 1;
          if (found.length < 200) found.push([p, l]);
        }
      }
    }
    const items = found.map(([p, l]) => {
      const li = el("li");
      li.append(el("span", "where", `p${p.number} L${l.n}`), document.createTextNode(l.text.slice(0, 160)));
      li.addEventListener("click", () => showPage(p.number, l.n, l.n, needle));
      return li;
    });
    const head = el("li", "count", total ? `${total} match${total === 1 ? "" : "es"}${total > 200 ? " (first 200 shown)" : ""}` : "No matches");
    hits.replaceChildren(head, ...items);
    hits.hidden = false;
  }, 200);
}

function renderPages(res) {
  $("pages-body").replaceChildren(...(res.pages || []).map((p) => {
    const tr = el("tr");
    tr.appendChild(el("td", null, p.label || `Page ${p.page}`));
    const st = el("td");
    st.appendChild(el("span", `st ${p.status}`, p.status));
    tr.appendChild(st);
    tr.appendChild(el("td", null, p.source));
    tr.appendChild(el("td", null, String(p.lines)));
    tr.appendChild(el("td", null, p.note || ""));
    return tr;
  }));
}

// ====================================================================== recent jobs + health

async function loadJobs() {
  const ul = $("jobs");
  let r;
  try { r = await getJSON("/jobs?limit=15"); } catch { return; }
  if (!r.ok || !Array.isArray(r.body)) return;
  if (!r.body.length) { ul.replaceChildren(el("li", "none", "No jobs yet")); return; }
  ul.replaceChildren(...r.body.map((j) => {
    const li = el("li");
    li.dataset.id = j.job_id;
    li.title = `${j.prompt}\n${new Date(j.created_at * 1000).toLocaleString()}`;
    li.append(el("span", "jn", j.file_name),
      el("span", `js ${j.status}`, j.status === "completed_with_warnings" ? "done ⚠" : j.status === "completed" ? "done" : j.status));
    li.addEventListener("click", () => { if (!state.busy || j.job_id === state.job) { stopWork(); openJob(j.job_id, false); } });
    return li;
  }));
  markActiveJob();
}

function markActiveJob() {
  $("jobs").querySelectorAll("li[data-id]").forEach((li) => li.classList.toggle("active", li.dataset.id === state.job));
}

async function loadHealth() {
  try {
    const r = await getJSON("/health");
    if (!r.ok) return;
    const h = r.body;
    const set = (id, up, model) => {
      const d = $(id);
      d.classList.toggle("up", !!up);
      d.classList.toggle("down", !up);
      d.title = `${model || "not configured"} · ${up ? "reachable" : "not reachable"}`;
    };
    set("h-ocr", h.ocr_reachable, h.ocr_model);
    set("h-qa", h.qa_reachable, h.qa_model);
    if (h.limits) {
      $("lim-mb").textContent = h.limits.max_upload_mb;
      $("lim-pg").textContent = h.limits.max_pages;
    }
  } catch { /* service unreachable: dots stay grey */ }
}

// ====================================================================== start

function init() {
  buildForm();
  document.querySelector(".tabs").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-tab]");
    if (b) selectTab(b.dataset.tab);
  });
  $("page-pick").addEventListener("change", (e) => showPage(e.target.value));
  $("search").addEventListener("input", search);
  $("show-ln").addEventListener("change", (e) => {
    const w = $("preview").shadowRoot && $("preview").shadowRoot.querySelector(".doc-body");
    if (w) w.classList.toggle("show-ln", e.target.checked);
  });
  $("copy-raw").addEventListener("click", () => state.result && copy(state.result.document.content));
  loadHealth();
  loadJobs();
  const m = /#job=([A-Za-z0-9]+)/.exec(location.hash);
  if (m) openJob(m[1], false);
  else show("empty");
  // a pasted / shared job link opened while the page is already open
  window.addEventListener("hashchange", () => {
    const h = /#job=([A-Za-z0-9]+)/.exec(location.hash);
    if (h && h[1] !== state.job && !state.busy) { openJob(h[1], false); loadJobs(); }
  });
}

init();
