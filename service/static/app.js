"use strict";

// The key and ORCID secret live only in their inputs (tab memory) and the request body:
// no localStorage, cookies or URL.
const $ = (id) => document.getElementById(id);
let menu = [];
let lastFailed = false;

async function loadOptions() {
  const data = await (await fetch("/options")).json();
  menu = data.menu;
  $("menu").replaceChildren(...menu.map((entry, i) =>
    new Option(`${entry.label}: ${entry.model}`, String(i))));
  $("source").href = data.source_url;
}

async function sha256Hex(bytes) {
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

function requestBody() {
  const resource = {};
  for (const name of ["url", "title", "description", "doi", "context_hints"]) {
    const value = $(name).value.trim();
    if (value) resource[name] = value;
  }
  const entry = menu[Number($("menu").value)];
  const clientId = $("orcid_client_id").value.trim();
  const clientSecret = $("orcid_client_secret").value.trim();
  if (Boolean(clientId) !== Boolean(clientSecret)) {
    throw new Error("Give both the ORCID client ID and secret, or neither.");
  }
  return {
    resource,
    provider: entry.provider,
    model: entry.model,
    api_key: $("api_key").value.trim(),
    exports: Array.from(document.querySelectorAll("input[name=exports]:checked"), (b) => b.value),
    orcid_client_id: clientId || null,
    orcid_client_secret: clientSecret || null,
  };
}

function addItem(list, text) {
  const item = document.createElement("li");
  item.textContent = text;
  $(list).append(item);
}

function download(label, filename, data) {
  const link = document.createElement("a");
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
  link.href = URL.createObjectURL(blob);
  link.download = filename;
  link.textContent = label;
  $("downloads").append(link);
}

function showResult(data) {
  download("Download CDIF", "cdif.jsonld", data.cdif);
  for (const [name, content] of Object.entries(data.exports)) {
    download(`Download ${name}`, `${name}.json`, content);
  }
  data.warnings.forEach((w) => addItem("warnings", w));
  data.guardrail_events.forEach((e) =>
    addItem("warnings", `Check ${e.field}: ${e.guardrail} ${e.action}`));
  $("cdif").textContent = JSON.stringify(data.cdif, null, 2);
  $("result").hidden = false;
}

function handle(name, data) {
  if (name === "heartbeat") {
    $("status").textContent = `Working (${data.elapsed} s)...`;
  } else if (name === "progress") {
    if (data.kind === "fetching_page") addItem("progress", "Reading the page");
    if (data.kind === "wave_started") {
      addItem("progress", `Step ${data.wave} of ${data.total_waves}: ${data.agents.join(", ")}`);
    }
    if (data.kind === "agent_finished") {
      addItem("progress", `${data.agent_id}: ${data.ok ? "done" : "failed"}`);
    }
  } else if (name === "result") {
    $("status").textContent = "Done.";
    showResult(data);
  } else if (name === "error") {
    throw new Error(data.message);
  }
}

async function readEvents(response) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += value;
    let end;
    while ((end = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, end);
      buffer = buffer.slice(end + 2);
      const name = /^event: (.*)$/m.exec(block)?.[1];
      const data = /^data: (.*)$/m.exec(block)?.[1];
      if (!name || !data) continue;
      handle(name, JSON.parse(data));
      if (name === "result") return;
    }
  }
  throw new Error("The connection was lost before a result arrived.");
}

async function generate(event) {
  event.preventDefault();
  if (lastFailed && !confirm(
    "A request that lost its connection may still finish and charge your key. Retry?")) {
    return;
  }
  lastFailed = false;
  $("submit").disabled = true;
  $("result").hidden = true;
  for (const id of ["progress", "warnings", "downloads"]) $(id).replaceChildren();
  $("status").textContent = "Working...";
  let sent = false;
  try {
    if (!globalThis.crypto?.subtle) throw new Error("This page needs HTTPS (or localhost).");
    // Hash and send the very same bytes.
    const body = new TextEncoder().encode(JSON.stringify(requestBody()));
    const hash = await sha256Hex(body);
    sent = true;
    const response = await fetch("/generate", {
      method: "POST",
      headers: { "content-type": "application/json", "x-amz-content-sha256": hash },
      body,
    });
    if (!response.ok) {
      sent = false;
      const problem = await response.json().catch(() => ({}));
      throw new Error(problem.message || `The server answered ${response.status}.`);
    }
    await readEvents(response);
  } catch (error) {
    lastFailed = sent;
    $("status").textContent = `Error: ${error.message}`;
  } finally {
    $("submit").disabled = false;
  }
}

$("form").addEventListener("submit", generate);
loadOptions().catch(() => { $("status").textContent = "Could not load the model menu."; });
