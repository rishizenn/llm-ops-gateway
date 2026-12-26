"use strict";

const byId = (id) => document.getElementById(id);
const number = new Intl.NumberFormat();
const money = new Intl.NumberFormat(undefined, {
  style: "currency", currency: "USD", maximumFractionDigits: 8,
});
const displayMoney = (value) => value == null ? "—" : money.format(Number(value));
const humanize = (value) => value.replaceAll("_", " ");
let gatewayKey = "";
let adminToken = "";
let demoKey = null;
let requestRunning = false;
let connectVersion = 0;
let usageVersion = 0;

async function fetchJSON(path, { token, body, method = "GET" } = {}) {
  const headers = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method, headers, body: body ? JSON.stringify(body) : undefined,
  });
  const data = response.status === 204 ? null : await response.json();
  if (!response.ok) {
    const error = new Error(humanize(data?.error || data?.detail || `HTTP ${response.status}`));
    error.data = data;
    error.retryAfter = response.headers.get("Retry-After");
    throw error;
  }
  return data;
}

function status(element, message, error = false) {
  byId(element).textContent = message;
  byId(element).dataset.error = error;
}

function tableMessage(message) {
  const cell = document.createElement("td");
  cell.colSpan = 7;
  cell.className = "empty";
  cell.textContent = message;
  const row = document.createElement("tr");
  row.append(cell);
  byId("rows").replaceChildren(row);
}

function renderUsage(report) {
  byId("requests").textContent = number.format(report.requests);
  byId("success").textContent = report.requests
    ? `${(100 * report.successful / report.requests).toFixed(1)}% successful` : "No requests yet";
  byId("tokens").textContent = number.format(report.provider_tokens);
  byId("cache-hits").textContent = `${number.format(report.cache_hits)} cache hits`;
  byId("cost").textContent = displayMoney(report.estimated_cost_usd);
  byId("pricing").textContent = report.unpriced_requests
    ? `${number.format(report.unpriced_requests)} successful requests without estimates` : "USD";
  byId("latency").textContent = report.requests ? `${report.average_latency_ms} ms` : "—";
  byId("fallbacks").textContent = `${number.format(report.fallbacks)} fallbacks`;
  if (!report.recent.length) {
    tableMessage("No requests in this period.");
    return;
  }
  const rows = report.recent.map((entry) => {
    const row = document.createElement("tr");
    const values = [
      new Date(entry.created_at).toLocaleString(), entry.requested_model, entry.served_model ?? "—",
      entry.cached ? "Cache hit" : entry.fallback ? "Fallback" : humanize(entry.status),
      entry.total_tokens == null ? "—" : number.format(entry.total_tokens),
      displayMoney(entry.cost_usd), `${entry.latency_ms} ms`,
    ];
    for (const value of values) {
      const cell = document.createElement("td");
      cell.textContent = value;
      row.append(cell);
    }
    return row;
  });
  byId("rows").replaceChildren(...rows);
}

async function refreshUsage() {
  if (!gatewayKey) return;
  const version = ++usageVersion;
  try {
    const query = new URLSearchParams({ hours: byId("period").value });
    const report = await fetchJSON(`/v1/usage?${query}`, { token: gatewayKey });
    if (version === usageVersion) renderUsage(report);
  } catch (error) {
    if (version === usageVersion) status("connection", error.message, true);
  }
}

function updateControls() {
  byId("send").disabled = !gatewayKey || requestRunning;
  const cacheAvailable = Boolean(gatewayKey && gatewayKey !== demoKey && !byId("simulate").value);
  byId("cache").disabled = !cacheAvailable;
  if (!cacheAvailable) byId("cache").checked = false;
  byId("cache-help").textContent = cacheAvailable
    ? "Identical requests using this key can reuse the response."
    : byId("simulate").value ? "Caching is disabled during failure simulations." : "Caching requires a private gateway key.";
}

async function connect(key) {
  const version = ++connectVersion;
  ++usageVersion;
  gatewayKey = "";
  for (const id of ["requests", "tokens", "cost", "latency", "success", "cache-hits", "pricing", "fallbacks"]) {
    byId(id).textContent = "—";
  }
  tableMessage("Loading activity…");
  byId("result").textContent = "Run a request to see the response and routing trace.";
  byId("details").hidden = true;
  status("response-status", "Ready");
  updateControls();
  status("connection", "Connecting…");
  try {
    const data = await fetchJSON("/v1/models", { token: key });
    if (version !== connectVersion) return;
    gatewayKey = key;
    byId("model").replaceChildren(...data.models.map((model) =>
      new Option(`${model.id} · ${model.upstream_model}`, model.id)));
    status("connection", key === demoKey ? "Connected with the public mock key." : "Private gateway key connected.");
    await refreshUsage();
  } catch (error) {
    if (version === connectVersion) {
      tableMessage("Connect a gateway key to load activity.");
      status("connection", error.message, true);
    }
  } finally {
    updateControls();
  }
}

function renderCompletion(data, error) {
  const label = error ? error.message : data.cached ? "Cache hit" : data.fallback ? "Fallback used" : "Completed";
  status("response-status", label, Boolean(error));
  byId("result").textContent = error
    ? error.retryAfter ? `Try again in ${error.retryAfter} seconds.` : error.message
    : data.choices[0].message.content || "The provider returned an empty response.";
  byId("details").hidden = !data?.id;
  if (!data?.id) return;
  const entries = [
    ["Request ID", data.id],
    ["Served model", data.model ?? "—"],
    ["Latency", `${data.latency_ms} ms`],
    ["Provider tokens", data.usage?.total_tokens ?? "—"],
    ["Estimated cost", displayMoney(data.estimated_cost_usd)],
  ];
  byId("metadata").replaceChildren(...entries.flatMap(([key, value]) => {
    const term = document.createElement("dt");
    term.textContent = key;
    const description = document.createElement("dd");
    description.textContent = value;
    return [term, description];
  }));
  const attempts = data.attempts.map((attempt) =>
    `${attempt.model} · ${humanize(attempt.status)} · ${attempt.latency_ms} ms`);
  if (!attempts.length) attempts.push("No provider calls.");
  byId("attempts").replaceChildren(...attempts.map((attempt) => {
    const item = document.createElement("li");
    item.textContent = attempt;
    return item;
  }));
}

async function loadKeys(token) {
  const data = await fetchJSON("/v1/keys", { token });
  adminToken = token;
  byId("key-form").hidden = false;
  byId("key-list").replaceChildren(...data.keys.map((key) => {
    const item = document.createElement("li");
    const label = document.createElement("span");
    label.textContent = `${key.name} · ${key.prefix}… · ${key.revoked_at ? "Revoked" : "Active"}`;
    item.append(label);
    if (!key.revoked_at) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary";
      button.textContent = "Revoke";
      button.addEventListener("click", async () => {
        if (!window.confirm(`Revoke the key “${key.name}”?`)) return;
        button.disabled = true;
        try {
          await fetchJSON(`/v1/keys/${key.id}`, { token: adminToken, method: "DELETE" });
          await loadKeys(adminToken);
          status("key-status", "Gateway key revoked.");
        } catch (error) {
          status("key-status", error.message, true);
          button.disabled = false;
        }
      });
      item.append(button);
    }
    return item;
  }));
}

byId("connect").addEventListener("submit", (event) => {
  event.preventDefault();
  connect(byId("api-key").value.trim());
});
byId("period").addEventListener("change", refreshUsage);
byId("refresh").addEventListener("click", refreshUsage);
byId("simulate").addEventListener("change", updateControls);

byId("playground-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!gatewayKey || requestRunning) return;
  const version = connectVersion;
  requestRunning = true;
  updateControls();
  status("response-status", "Running…");
  byId("result").textContent = "";
  byId("details").hidden = true;
  try {
    const data = await fetchJSON("/v1/chat/completions", {
      token: gatewayKey, method: "POST",
      body: {
        model: byId("model").value,
        messages: [{ role: "user", content: byId("message").value }],
        allow_fallback: byId("fallback").checked,
        cache: byId("cache").checked,
        simulate: byId("simulate").value || null,
      },
    });
    if (version === connectVersion) renderCompletion(data);
  } catch (error) {
    if (version === connectVersion) renderCompletion(error.data, error);
  } finally {
    requestRunning = false;
    updateControls();
    if (version === connectVersion) await refreshUsage();
  }
});

byId("admin-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  adminToken = "";
  byId("key-form").hidden = true;
  byId("key-list").replaceChildren();
  try {
    await loadKeys(byId("admin-token").value.trim());
    status("key-status", "Admin connected.");
  } catch (error) {
    status("key-status", error.message, true);
  }
});

byId("key-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  try {
    const key = await fetchJSON("/v1/keys", {
      token: adminToken, method: "POST", body: { name: byId("key-name").value },
    });
    byId("new-key").value = key.api_key;
    byId("new-key-box").hidden = false;
    byId("key-name").value = "";
    await loadKeys(adminToken);
    status("key-status", "Gateway key created.");
  } catch (error) {
    status("key-status", error.message, true);
  } finally {
    button.disabled = false;
  }
});

byId("use-key").addEventListener("click", () => {
  byId("api-key").value = byId("new-key").value;
  connect(byId("new-key").value);
});

(async function initialize() {
  try {
    const data = await fetchJSON("/dashboard/config");
    demoKey = data.demo_key;
    byId("mode").textContent = data.mode === "mock" ? "Mock mode" : "Live mode";
    byId("simulation-field").hidden = data.mode !== "mock";
    byId("key-panel").hidden = !data.key_management;
    if (demoKey) {
      byId("api-key").value = demoKey;
      await connect(demoKey);
    } else {
      status("connection", "Enter a gateway key or create one below.");
    }
  } catch (error) {
    byId("mode").textContent = "Unavailable";
    status("connection", error.message, true);
  }
  updateControls();
})();
