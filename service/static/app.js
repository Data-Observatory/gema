"use strict";

// The key and ORCID secret live only in their inputs (tab memory) and the request body:
// the page stores nothing in the browser and puts nothing in the URL.
// Fields, formats, flags and strings come from the server, from the data Visor also uses.
const $ = (id) => document.getElementById(id);
let options = null;
let language = "es";
let phase = "form"; // "form" | "running" | "result"
let mayStillRun = false; // the last request was lost without a definite answer
let result = null;
let agentsView = null; // {id, data, rows}
let provider = ""; // the one whose key and model the Settings inputs hold
// Per provider, in tab memory only: a key is only ever sent for the provider it was typed for.
const keys = new Map();
const chosen = new Map();
const lists = new Map();
let listing = 0; // the latest model-list request; earlier answers are dropped
let started = 0;
let timer = null;

function t(key, args = {}) {
  const template = options?.strings[language][key] ?? key;
  return template.replace(/\{(\w+)(:,)?\}/g, (match, name, grouped) => {
    if (!(name in args)) return match;
    return grouped ? Number(args[name]).toLocaleString("en-US") : String(args[name]);
  });
}

// Set a translated text that survives a language change.
function say(node, key, args = {}) {
  node.dataset.i18n = key;
  node.dataset.args = JSON.stringify(args);
  node.textContent = t(key, args);
  return node;
}

function clearText(node) {
  delete node.dataset.i18n;
  node.textContent = "";
}

function el(tag, ...children) {
  const node = document.createElement(tag);
  node.append(...children);
  return node;
}

function translatePage() {
  document.documentElement.lang = language;
  for (const node of document.querySelectorAll("[data-i18n]")) {
    node.textContent = t(node.dataset.i18n, JSON.parse(node.dataset.args || "{}"));
  }
  for (const node of document.querySelectorAll("[data-i18n-title]")) {
    node.title = t(node.dataset.i18nTitle);
  }
  $("language").setAttribute("aria-label", t("app.language.label"));
  for (const button of $("language").children) {
    button.setAttribute("aria-pressed", String(button.lang === language));
  }
  $("template").textContent = JSON.stringify(options.json_template[language], null, 2);
  if (agentsView) {
    for (const [list, agent] of agentsView.rows) {
      list.replaceChildren(...agent.rows[language].map((row) => el("li", row)));
    }
  }
}

function showProviderList() {
  $("provider").replaceChildren(...options.providers.map((entry) => new Option(
    entry.verified ? `${entry.label} (${t("service.verified_mark")})` : entry.label, entry.id)));
  $("provider").value = provider;
}

function chooseLanguage() {
  for (const wanted of navigator.languages || [navigator.language]) {
    const code = String(wanted).slice(0, 2).toLowerCase();
    if (code in options.languages) return code;
  }
  return options.default_language;
}

// Every format of the shared export registry, so that a new one is listed without a page change.
function showFormatList() {
  $("format-list").replaceChildren(...options.formats.map((f) => say(el("li"), f.label_key)));
}

// -- tabs --

const TABS = ["about", "settings", "agents", "run"];

function showTab(name) {
  for (const tab of TABS) {
    $(`tab-${tab}`).setAttribute("aria-selected", String(tab === name));
    $(`panel-${tab}`).hidden = tab !== name;
  }
  if (name === "agents") loadAgents();
  if (name === "run") showPhase();
}

// Hash and send the very same bytes (CloudFront requires the hash of a POST body).
async function post(path, payload) {
  const body = new TextEncoder().encode(JSON.stringify(payload));
  return fetch(path, {
    method: "POST",
    headers: { "content-type": "application/json", "x-amz-content-sha256": await sha256Hex(body) },
    body,
  });
}

async function sha256Hex(bytes) {
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

// -- provider and model --

function providerEntry() {
  return options.providers.find((entry) => entry.id === provider);
}

function showProvider() {
  say($("provider-note"), providerEntry().verified
    ? "service.provider_verified" : "service.provider_unverified");
  $("api_key").value = keys.get(provider) ?? "";
  $("model").value = chosen.get(provider) ?? providerEntry().default_model;
  $("model-filter").value = "";
  clearText($("models-status"));
  showModels();
}

function changeProvider() {
  keys.set(provider, $("api_key").value);
  chosen.set(provider, $("model").value);
  listing += 1;
  provider = $("provider").value;
  showProvider();
}

function changeKey() {
  keys.set(provider, $("api_key").value);
  listing += 1;
  lists.delete(provider);
  clearText($("models-status"));
  showModels();
}

// Model ids come from the provider: they only ever become text, never markup.
function showModels() {
  const models = lists.get(provider) ?? [];
  const wanted = $("model-filter").value.trim().toLowerCase();
  const shown = models.filter((model) => model.toLowerCase().includes(wanted));
  $("model-picker").hidden = !models.length;
  const first = say(new Option("", ""), "service.models.pick");
  $("model-options").replaceChildren(first, ...shown.map((model) => new Option(model, model)));
  $("model-options").value = shown.includes($("model").value) ? $("model").value : "";
}

// Only from its button: a key may have been pasted before choosing its provider.
async function loadModels() {
  const request = ++listing;
  const id = provider;
  const key = $("api_key").value.trim();
  const status = $("models-status");
  if (!key) return void say(status, "service.models.need_key");
  if (!globalThis.crypto?.subtle) return void say(status, "service.https_needed");
  say(status, "service.models.loading");
  let models = null;
  let failure = "service.models.failed";
  try {
    const response = await post("/models", { provider: id, api_key: key });
    const data = await response.json();
    if (response.ok) models = data.models;
    else if (data.code === "auth_failed") failure = "service.models.auth";
  } catch {
    failure = "service.connection_lost";
  }
  if (request !== listing) return;
  if (!models) return void say(status, failure);
  lists.set(id, models);
  showModels();
  if (models.length) say(status, "service.models.loaded", { count: models.length });
  else say(status, "service.models.none");
}

// -- agents tab (read-only) --

async function loadAgents() {
  if (!options) return;
  const model = $("model").value.trim();
  const id = JSON.stringify([provider, model]);
  if (agentsView?.id === id) return;
  const view = { id, rows: [] };
  agentsView = view;
  clearText($("agents-status"));
  $("flags").replaceChildren();
  $("agents").replaceChildren();
  try {
    const response = await post("/agents", { provider, model });
    if (!response.ok) throw new Error(String(response.status));
    view.data = await response.json();
  } catch {
    if (agentsView === view) {
      agentsView = null; // try again next time the tab is opened
      say($("agents-status"), "service.connection_lost");
    }
    return;
  }
  if (agentsView === view) renderAgents(view);
}

function renderAgents(view) {
  $("flags").replaceChildren(...view.data.flags.map((flag) => {
    const box = el("input");
    box.type = "checkbox";
    box.checked = flag.value;
    box.disabled = true;
    const label = el("label", box, " ", say(el("span"), flag.label_key));
    label.dataset.i18nTitle = flag.tooltip_key;
    label.title = t(flag.tooltip_key);
    return label;
  }));
  $("agents").replaceChildren(...view.data.agents.map((agent) => {
    const rows = el("ul");
    rows.replaceChildren(...agent.rows[language].map((row) => el("li", row)));
    view.rows.push([rows, agent]);
    const prompt = el("pre", agent.prompt);
    prompt.className = "prompt";
    const card = el(
      "div",
      el("h3", agent.name),
      el("p", agent.description),
      el("p", say(el("span"), "agents.provider_label"), `: ${agent.provider}`),
      el("p", say(el("span"), "agents.model_label"), `: ${agent.model}`),
      el("p", say(el("span"), "agents.temperature_label"), `: ${agent.temperature}`),
      el(
        "details",
        say(el("summary"), "agents.advanced"),
        rows,
        say(el("p"), "agents.prompt_readonly"),
        prompt,
      ),
    );
    card.className = "card";
    return card;
  }));
}

// -- run tab: input --

function buildFields() {
  $("mode-form").replaceChildren(...options.fields.map((field) => {
    const input = el(field.multiline ? "textarea" : "input");
    input.id = `field-${field.name}`;
    input.maxLength = field.max_length;
    if (field.multiline) input.rows = 3;
    if (field.placeholder) input.placeholder = field.placeholder;
    const box = el("div", el("label", say(el("span"), field.label_key), input));
    if (field.hint_key) {
      const hint = say(el("p"), field.hint_key);
      hint.className = "note";
      box.append(hint);
    }
    return box;
  }));
}

function mode() {
  return document.querySelector("input[name=mode]:checked").value;
}

function showMode() {
  for (const name of ["form", "paste", "upload"]) $(`mode-${name}`).hidden = name !== mode();
}

// An input problem found before anything is sent.
class InputError extends Error {
  constructor(key, args) {
    super(key);
    this.key = key;
    this.args = args;
  }
}

function fromJson(text) {
  let data;
  try {
    data = JSON.parse(text);
  } catch (error) {
    throw new InputError("run.error.read_input", { error: error.message });
  }
  if (data === null || typeof data !== "object" || Array.isArray(data)) {
    throw new InputError("service.not_object");
  }
  const names = new Set(options.fields.map((field) => field.name));
  const resource = {};
  const ignored = [];
  for (const [name, value] of Object.entries(data)) {
    if (!names.has(name)) ignored.push(name);
    else if (typeof value === "string") {
      if (value.trim()) resource[name] = value;
    } else if (value !== null) throw new InputError("service.not_text", { name });
  }
  return { resource, ignored };
}

async function readInput() {
  if (mode() === "form") {
    const resource = {};
    for (const field of options.fields) {
      const value = $(`field-${field.name}`).value.trim();
      if (value) resource[field.name] = value;
    }
    return { resource, ignored: [], text: JSON.stringify(resource, null, 2) };
  }
  if (mode() === "paste") {
    const text = $("paste").value;
    if (!text.trim()) throw new InputError("run.error.paste_empty");
    return { ...fromJson(text), text };
  }
  const file = $("upload").files[0];
  if (!file) throw new InputError("run.error.upload_first");
  let text;
  try {
    text = await file.text();
  } catch (error) {
    throw new InputError("run.error.read_input", { error: error.message });
  }
  return { ...fromJson(text), text };
}

function requestBody(resource) {
  if (!options.require_one_of.some((name) => name in resource)) {
    throw new InputError("run.error.fill_one");
  }
  const model = $("model").value.trim();
  if (!model) throw new InputError("service.model_needed");
  const clientId = $("orcid_client_id").value.trim();
  const clientSecret = $("orcid_client_secret").value.trim();
  if (Boolean(clientId) !== Boolean(clientSecret)) throw new InputError("service.orcid.both");
  return {
    resource,
    provider,
    model,
    api_key: $("api_key").value.trim(),
    // Computed in the same run, so the format picker needs no second request.
    exports: options.formats.filter((f) => !f.primary).map((f) => f.id),
    classify_subject: $("classify_subject").checked,
    orcid_client_id: clientId || null,
    orcid_client_secret: clientSecret || null,
  };
}

// -- run tab: running and result --

function showPhase() {
  const hasKey = Boolean($("api_key").value.trim());
  $("gate").hidden = !(phase === "form" && !hasKey);
  $("form").hidden = !(phase === "form" && hasKey);
  $("outcome").hidden = phase === "form";
  $("running").hidden = phase !== "running";
  $("actions").hidden = phase !== "result";
}

function duration() {
  const total = Math.floor((Date.now() - started) / 1000);
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return minutes ? `${minutes}m ${String(seconds).padStart(2, "0")}s` : `${seconds}s`;
}

function logLine(key, args) {
  $("log").append(say(el("li"), key, args));
  say($("log-summary"), "run.result.show_details", { count: $("log").childElementCount });
}

function startRun(text) {
  phase = "running";
  result = null;
  for (const id of ["log", "warning-list", "model-list", "format"]) $(id).replaceChildren();
  for (const id of ["completed", "tokens", "preview", "error"]) clearText($(id));
  for (const id of ["warnings", "models", "downloads", "preview", "error"]) $(id).hidden = true;
  $("submitted").textContent = text;
  say($("outcome-title"), "run.running.title");
  say($("log-summary"), "run.result.show_details", { count: 0 });
  $("log-details").open = true;
  started = Date.now();
  const tick = () => say($("elapsed"), "run.running.elapsed", { duration: duration() });
  tick();
  timer = setInterval(tick, 1000);
  showPhase();
}

function finishRun() {
  clearInterval(timer);
  phase = "result";
  say($("completed"), "run.result.completed_in", { duration: duration() });
  showPhase();
}

function showFailure(key, args) {
  finishRun();
  say($("outcome-title"), "run.result.failure_title");
  say($("error"), key, args);
  $("error").hidden = false;
}

// A server error code with its own string, or the server's message.
function serverText(code, message) {
  if (code === "auth_failed") return ["run.result.auth_error", { raw: message }];
  const key = `service.error.${code}`;
  if (key in options.strings[language]) return [key, {}];
  return ["run.result.unknown_error", {}, message];
}

function sayServer(node, code, message) {
  const [key, args, literal] = serverText(code, message);
  if (literal) {
    clearText(node);
    node.textContent = literal;
  } else {
    say(node, key, args);
  }
}

function formatData(id) {
  return options.formats.find((f) => f.id === id).primary ? result.cdif : result.exports[id];
}

function showPreview() {
  $("preview").textContent = JSON.stringify(formatData($("format").value), null, 2);
}

function showResult(data) {
  result = data;
  finishRun();
  $("log-details").open = false;
  say($("outcome-title"), "run.result.title");
  $("format").replaceChildren(...options.formats.map((f) => {
    const option = say(new Option("", f.id), f.label_key);
    option.disabled = formatData(f.id) === undefined;
    return option;
  }));
  $("downloads").hidden = false;
  $("preview").hidden = false;
  showPreview();
  const usage = data.token_usage;
  if (usage.total_tokens) {
    say($("tokens"), "run.tokens_used", {
      prompt: usage.prompt_tokens,
      completion: usage.completion_tokens,
      total: usage.total_tokens,
    });
  }
  const models = Object.entries(data.models_used).sort();
  $("model-list").replaceChildren(...models.map(([agent, model]) => el("li", `${agent}: ${model}`)));
  $("models").hidden = !models.length;
  $("warning-list").replaceChildren(
    ...data.warnings.map((warning) => el("li", warning)),
    ...data.guardrail_events.map((e) => say(el("li"), "service.guardrail", {
      field: e.field, guardrail: e.guardrail, action: e.action,
    })),
  );
  $("warnings").hidden = !$("warning-list").childElementCount;
}

function download() {
  const format = options.formats.find((f) => f.id === $("format").value);
  const blob = new Blob([JSON.stringify(formatData(format.id), null, 2)], {
    type: format.media_type,
  });
  const link = el("a");
  link.href = URL.createObjectURL(blob);
  link.download = format.filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

// True once the event is the terminal one.
function handle(name, data) {
  if (name === "progress") {
    if (data.kind === "fetching_page") logLine("service.progress.fetching");
    if (data.kind === "wave_started") {
      logLine("service.progress.wave", {
        wave: data.wave, total: data.total_waves, agents: data.agents.join(", "),
      });
    }
    if (data.kind === "agent_finished") {
      logLine(data.ok ? "service.progress.done" : "service.progress.failed",
        { agent: data.agent_id });
    }
  } else if (name === "result") {
    showResult(data);
    return true;
  } else if (name === "error") {
    finishRun();
    say($("outcome-title"), "run.result.failure_title");
    sayServer($("error"), data.code, data.message);
    $("error").hidden = false;
    return true;
  }
  return false;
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
      if (handle(name, JSON.parse(data))) return;
    }
  }
  throw new Error("stream ended early");
}

async function send(resource, text) {
  const payload = requestBody(resource);
  startRun(text);
  try {
    const response = await post("/generate", payload);
    if (!response.ok) {
      const problem = await response.json().catch(() => ({}));
      // The service's own refusals carry a code and come before any work. A bare 5xx is
      // from the proxy in front of it, and the run may have started.
      mayStillRun = !problem.code && response.status >= 500;
      clearInterval(timer);
      phase = "form";
      showPhase();
      if (problem.message) sayServer($("status"), problem.code, problem.message);
      else say($("status"), "service.server_status", { status: response.status });
      return;
    }
    await readEvents(response);
  } catch {
    mayStillRun = true;
    showFailure("service.connection_lost");
  }
}

async function generate(event) {
  event.preventDefault();
  if (mayStillRun && !confirm(t("service.retry_confirm"))) return;
  $("submit").disabled = true;
  clearText($("status"));
  clearText($("notice"));
  try {
    if (!globalThis.crypto?.subtle) throw new InputError("service.https_needed");
    const input = await readInput();
    if (input.ignored.length) {
      say($("notice"), "service.ignored_keys", { keys: input.ignored.join(", ") });
    }
    mayStillRun = false;
    await send(input.resource, input.text);
  } catch (error) {
    if (error instanceof InputError) say($("status"), error.key, error.args);
    else $("status").textContent = error.message;
  } finally {
    $("submit").disabled = false;
  }
}

async function start() {
  const response = await fetch("/options");
  if (!response.ok) throw new Error(String(response.status));
  options = await response.json();
  language = chooseLanguage();
  $("language").replaceChildren(...Object.entries(options.languages).map(([code, name]) => {
    const button = el("button", code.toUpperCase());
    button.type = "button";
    button.lang = code;
    button.title = name;
    button.addEventListener("click", () => {
      language = code;
      translatePage();
      showProviderList();
    });
    return button;
  }));
  provider = options.providers[0].id;
  $("source").href = options.source_url;
  buildFields();
  showFormatList();
  showProviderList();
  showProvider();
  translatePage();

  for (const tab of TABS) $(`tab-${tab}`).addEventListener("click", () => showTab(tab));
  $("provider").addEventListener("change", changeProvider);
  $("api_key").addEventListener("change", changeKey);
  $("load-models").addEventListener("click", loadModels);
  $("model-filter").addEventListener("input", showModels);
  $("model-options").addEventListener("change", () => {
    if ($("model-options").value) $("model").value = $("model-options").value;
  });
  $("gate-button").addEventListener("click", () => showTab("settings"));
  $("settings").addEventListener("submit", (event) => event.preventDefault());
  for (const radio of document.querySelectorAll("input[name=mode]")) {
    radio.addEventListener("change", showMode);
  }
  $("upload").addEventListener("change", () => {
    const file = $("upload").files[0];
    if (file) say($("uploaded"), "run.upload.loaded", { filename: file.name });
    else clearText($("uploaded"));
  });
  $("form").addEventListener("submit", generate);
  $("again").addEventListener("click", () => {
    phase = "form";
    clearText($("status"));
    clearText($("notice"));
    showPhase();
  });
  $("download").addEventListener("click", download);
  $("format").addEventListener("change", showPreview);
  showMode();
  showPhase();
}

start().catch(() => {
  $("status").textContent = "Could not load the page. / No se pudo cargar la página.";
});
