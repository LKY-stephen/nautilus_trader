"use strict";

const element = (id) => document.getElementById(id);
const views = {
  strategies: "Strategies",
  research: "Backtest",
  shadow: "Shadow",
  connection: "Node & testnet",
};
const state = {
  view: "strategies",
  result: null,
  stream: false,
  packages: [],
  shadowRuns: [],
};
let backtestBusy = false;
let catalogReady = false;
let nodeBusy = false;
let testNodeBusy = false;
let testAccountBusy = false;
let testAccountFinalRefresh = false;
let testHistoryBusy = false;
let shadowBusy = false;
let shadowError = "";
let shadowJournal = { id: null, points: [] };
const format = (value, digits = 2) =>
  value == null || !Number.isFinite(Number(value))
    ? "—"
    : Number(value).toLocaleString("en-US", {
        minimumFractionDigits: digits,
        maximumFractionDigits: digits,
      });
const price = (value) =>
  value == null ? "—" : format(value, Number(value) < 1 ? 4 : 2);
const rate = (value) =>
  value == null ? "—" : `${format(Number(value) * 100, 4)}%`;
const signed = (value, suffix = "", digits = 2) =>
  value == null
    ? "—"
    : `${Number(value) > 0 ? "+" : ""}${format(value, digits)}${suffix}`;
const tone = (value) =>
  Number(value) > 0 ? "up" : Number(value) < 0 ? "down" : "";
const stamp = (seconds) =>
  new Intl.DateTimeFormat("en-GB", {
    dateStyle: "medium",
    timeStyle: "short",
    timeZone: "UTC",
  }).format(new Date(seconds * 1000));

function make(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function request(path, options) {
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok)
    throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

function rowValues(row, pairs) {
  row.replaceChildren(
    ...pairs.map(([value, className]) => {
      const cell = make(
        "td",
        typeof value === "string" ? value : null,
        className,
      );
      if (typeof value !== "string") cell.append(value);
      return cell;
    }),
  );
  return row;
}

function detailRows(id, entries) {
  element(id).replaceChildren(
    ...entries.map(([key, value]) => {
      const row = make("div");
      row.append(make("dt", key), make("dd", value));
      return row;
    }),
  );
}

function metric(label, value, foot) {
  const node = make("div", null, "metric");
  node.append(
    make("span", label, "metric-label"),
    make("strong", value, "metric-value"),
    make("span", foot, "metric-foot"),
  );
  return node;
}

function renderNode() {
  const node = state.snapshot?.node || { state: "stopped", quotes: 0 };
  detailRows("node-details", [
    ["Status", node.state[0].toUpperCase() + node.state.slice(1)],
    ["Nautilus quote events", format(node.quotes, 0)],
    ["Nautilus trade events", format(node.trades ?? 0, 0)],
    [
      "Last quote",
      node.last_quote_at ? `${stamp(node.last_quote_at / 1000)} UTC` : "—",
    ],
  ]);
  element("node-start").disabled =
    nodeBusy || !["stopped", "failed"].includes(node.state);
  element("node-stop").disabled =
    nodeBusy || ["stopped", "failed", "stopping"].includes(node.state);
  const test = state.snapshot?.test_node || { state: "stopped", quotes: 0 };
  detailRows("test-node-details", [
    ["Reconciliation worker", test.state],
    ["Testnet quote events", format(test.quotes, 0)],
  ]);
  element("test-node-start").disabled =
    testNodeBusy ||
    !state.snapshot?.test_configured ||
    !["stopped", "failed"].includes(test.state);
  element("test-node-stop").disabled =
    testNodeBusy || ["stopped", "failed", "stopping"].includes(test.state);
  element("testnet-arm").disabled =
    !state.snapshot?.testnet_arm_available ||
    element("test-node-start").disabled;
  element("testnet-evidence").textContent = test.final
    ? `${test.evidence?.length ?? 0} verified lifecycle steps · ${test.final.orders} open orders · ${test.final.positions} positions`
    : test.armed && test.state === "failed"
      ? "Test ended before a flat account was verified. Check the testnet account."
      : "";
}

function renderSnapshot(data) {
  const testWasActive = testWorkerActive(state.snapshot?.test_node);
  const historyWasAvailable = state.snapshot?.testnet_history_available;
  state.snapshot = data;
  updateBacktestControls();
  const active = Object.values(data.shadows).filter(shadowActive);
  element("top-state").textContent = state.stream
    ? "Connected"
    : "Reconnecting";
  element("top-dot").classList.toggle("online", state.stream);
  element("rail-state").textContent = active.length
    ? `${active.length} running`
    : "No active tests";
  element("rail-dot").classList.toggle("online", Boolean(active.length));
  for (const link of document.querySelectorAll("[data-shadow]")) {
    link.textContent = shadowActive(data.shadows[link.dataset.shadow])
      ? "View run"
      : "Shadow";
  }
  updateUploadActions();
  if (state.view === "shadow") renderShadow();
  if (state.view === "connection") {
    renderNode();
    if (!historyWasAvailable && data.testnet_history_available)
      refreshTestHistory();
    if (testWasActive && !testWorkerActive(data.test_node))
      account({ background: true, final: true });
  }
}

function chart(id, values, field) {
  const canvas = element(id);
  const { width, height } = canvas.getBoundingClientRect();
  if (!width || !height) return;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * dpr);
  canvas.height = Math.round(height * dpr);
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  const data = values.filter(
    (item) => item[field] != null && Number.isFinite(Number(item[field])),
  );
  if (!data.length) return;
  let min = Infinity;
  let max = -Infinity;
  for (const item of data) {
    min = Math.min(min, Number(item[field]));
    max = Math.max(max, Number(item[field]));
  }
  const padding = Math.max((max - min) * 0.11, Math.abs(min) * 0.00001, 0.01);
  const low = min - padding,
    high = max + padding;
  ctx.font = "11px ui-monospace, monospace";
  const top = 12,
    left = 10,
    bottom = height - 26;
  const right =
    width -
    Math.max(
      ctx.measureText(format(low)).width,
      ctx.measureText(format(high)).width,
    ) -
    16;
  const span = data.at(-1).t - data[0].t;
  const x = (i) =>
    left + (span ? (data[i].t - data[0].t) / span : 0) * (right - left);
  const y = (value) =>
    bottom - ((Number(value) - low) * (bottom - top)) / (high - low);
  ctx.fillStyle = "#a0aca7";
  for (let i = 0; i < 5; i++) {
    const value = low + ((high - low) * i) / 4;
    ctx.strokeStyle = "#293134";
    ctx.beginPath();
    ctx.moveTo(left, y(value));
    ctx.lineTo(right, y(value));
    ctx.stroke();
    ctx.fillText(format(value), right + 8, y(value) + 4);
  }
  if (field === "pnl" && low < 0 && high > 0) {
    ctx.strokeStyle = "#71845c";
    ctx.setLineDash([4, 5]);
    ctx.beginPath();
    ctx.moveTo(left, y(0));
    ctx.lineTo(right, y(0));
    ctx.stroke();
    ctx.setLineDash([]);
  }
  ctx.beginPath();
  data.forEach((item, i) =>
    i ? ctx.lineTo(x(i), y(item[field])) : ctx.moveTo(x(i), y(item[field])),
  );
  ctx.strokeStyle = "#cbf683";
  ctx.lineWidth = 1.8;
  ctx.stroke();
  ctx.lineTo(x(data.length - 1), bottom);
  ctx.lineTo(x(0), bottom);
  ctx.closePath();
  const gradient = ctx.createLinearGradient(0, top, 0, bottom);
  gradient.addColorStop(0, "#bde98035");
  gradient.addColorStop(1, "#bde98005");
  ctx.fillStyle = gradient;
  ctx.fill();
  ctx.beginPath();
  ctx.arc(x(data.length - 1), y(data.at(-1)[field]), 3, 0, Math.PI * 2);
  ctx.fillStyle = "#cbf683";
  ctx.fill();
  ctx.fillStyle = "#a0aca7";
  const count = span
    ? Math.min(6, Math.max(2, Math.floor((right - left) / 88)))
    : 1;
  let previous;
  for (let j = 0; j < count; j++) {
    const fraction = j / Math.max(1, count - 1);
    const iso = new Date((data[0].t + span * fraction) * 1000).toISOString();
    const label = span < 86400 ? iso.slice(11, 19) : iso.slice(0, 10);
    if (label === previous) continue;
    previous = label;
    ctx.fillText(
      label,
      Math.max(left, left + (right - left) * fraction - 30),
      height - 6,
    );
  }
}

function drawCharts() {
  if (state.view === "research" && state.result)
    chart(
      "equity-chart",
      state.result.curve,
      state.result.performance ? "pnl" : "c",
    );
  if (state.view === "shadow") {
    chart("shadow-chart", shadowJournal.points, "equity");
    element("shadow-chart-message").hidden = Boolean(
      shadowJournal.points.length,
    );
  }
}

const percent = (n) => (n == null ? "—" : format(Number(n) * 100) + "%");

function duration(seconds) {
  if (seconds == null) return "—";
  const n = Math.round(Number(seconds));
  if (n < 60) return n + "s";
  const h = Math.floor(n / 3600);
  return (h ? h + "h " : "") + Math.floor((n % 3600) / 60) + "m";
}

function renderPerformance(result) {
  const p = result.performance;
  element("performance").hidden = !p;
  if (!p) return;
  detailRows("risk-metrics", [
    ["Net return", percent(p.return)],
    ["APY", percent(p.apy)],
    ["Sharpe ratio", format(p.sharpe)],
    ["Annual volatility", percent(p.annual_vol)],
    ["Worst hour", percent(p.worst_hour)],
    ["Worst day", percent(p.worst_day)],
    ["Best day", percent(p.best_day)],
    ["Return at 15 bp per side", percent(p.stress_return)],
  ]);
  detailRows("activity-metrics", [
    ["Win rate", percent(p.win_rate)],
    ["Profit factor", format(p.profit_factor)],
    ["Average P&L · USDT", signed(p.avg_trade, "", 4)],
    ["Volume · USDT", format(p.volume)],
    ["Turnover", p.turnover == null ? "—" : format(p.turnover) + "×"],
    ["Average hold", duration(p.avg_hold_s)],
    ["Shortest hold", duration(p.min_hold_s)],
    ["Longest hold", duration(p.max_hold_s)],
  ]);
  detailRows("cost-metrics", [
    ["Starting equity · USDT", format(p.starting_usdt)],
    ["Ending equity · USDT", format(p.ending_usdt)],
    ["Trading fees · USDT", format(result.commission, 4)],
    ["Funding · USDT", signed(result.funding, "", 4)],
    ["Fee per side", rate(result.taker_rate)],
    ["Slippage per side", rate(result.slippage_rate)],
    ["Net at 15 bp · USDT", signed(result.stress_net)],
    ["Missing frames", format(result.missing_frames, 0)],
  ]);
}

function renderBacktest(result) {
  const status = element("research-status");
  status.classList.remove("error");
  state.result = result;
  element("research-results").hidden = false;
  const scenario = result.scenario_label ? " · " + result.scenario_label : "";
  status.textContent =
    result.symbol +
    scenario +
    " · " +
    stamp(result.start) +
    " to " +
    stamp(result.end) +
    " UTC · Simulated fills";
  status.classList.toggle("warning", Boolean(result.depleted_at));
  if (result.depleted_at)
    status.textContent +=
      " · Capital exhausted " +
      stamp(result.depleted_at) +
      " UTC. Trading stopped.";
  const pnl = metric(
    "Net P&L",
    signed(result.net, " USDT"),
    format(result.commission) + " USDT in fees",
  );
  pnl
    .querySelector(".metric-value")
    .classList.add(tone(result.net) || "result-empty");
  element("result-cards").replaceChildren(
    pnl,
    metric(
      "Closed trades",
      format(result.trade_count, 0),
      result.wins + " profitable",
    ),
    metric("Max drawdown", percent(result.drawdown), "Marked equity"),
    metric(
      "Funding",
      signed(result.funding, " USDT"),
      "Cumulative · signed USDT",
    ),
  );
  renderPerformance(result);
  const title = result.performance ? "Cumulative net P&L" : "Equity curve";
  element("curve-title").textContent = title + " · USDT";
  element("equity-chart").setAttribute("aria-label", title + " in USDT");
  element("research-detail-title").textContent = "Run configuration";
  element("research-detail-subtitle").textContent = result.symbol;
  element("trend-details").replaceChildren(
    ...Object.entries(result.options || {}).map(([k, v]) =>
      make("p", k + " · " + v),
    ),
    ...(result.history
      ? [
          make("p", format(result.history.inserted, 0) + " new local records"),
          make(
            "p",
            format(result.history.requests, 0) + " public data requests",
          ),
        ]
      : []),
  );
  const table = element("trade-table");
  table.replaceChildren();
  if (!result.trades.length) {
    const empty = make(
      "td",
      "No qualifying trades in the selected window.",
      "result-empty",
    );
    empty.colSpan = 7;
    const row = make("tr");
    row.append(empty);
    table.append(row);
  }
  showMoreTrades();
  drawCharts();
}

function showMoreTrades() {
  const result = state.result;
  const table = element("trade-table");
  const count = result.trades.length;
  const offset = count ? table.rows.length : 0;
  const trades = result.trades.slice(
    Math.max(0, count - offset - 100),
    count - offset,
  );
  for (const trade of trades.reverse()) {
    rowValues(table.insertRow(), [
      [stamp(trade.closed)],
      [trade.symbol || result.symbol],
      [
        trade.side,
        trade.side === "Long" ? "up" : trade.side === "Short" ? "down" : "",
      ],
      [trade.reason],
      [format(trade.fee, 4)],
      [signed(trade.funding, "", 4)],
      [signed(trade.net, "", 4), tone(trade.net)],
    ]);
  }
  element("trade-count").textContent =
    offset +
    trades.length +
    " of " +
    format(count, 0) +
    " trades · newest first · USDT";
  element("more-trades").hidden = offset + trades.length >= count;
}

async function refreshBacktests() {
  try {
    const strategy = element("research-strategy").value;
    const rows = strategy
      ? await request("/api/backtest?" + new URLSearchParams({ strategy }))
      : [];
    if (strategy !== element("research-strategy").value) return;
    const select = element("backtest-history");
    const selected = select.value;
    const scenarios = new Map(
      Array.from(element("research-scenario").options, (o) => [
        o.value,
        o.text,
      ]),
    );
    const placeholder = make("option", "Select a completed run");
    placeholder.value = "";
    select.replaceChildren(
      placeholder,
      ...rows.map((row) => {
        const option = make(
          "option",
          [
            row.symbol,
            scenarios.get(row.scenario),
            stamp(row.created ? row.created / 1000 : row.end) + " UTC",
            signed(row.net, " USDT"),
            describeOptions(row.options),
          ]
            .filter(Boolean)
            .join(" · "),
        );
        option.value = row.id;
        return option;
      }),
    );
    if (rows.some((row) => row.id === selected)) select.value = selected;
  } catch (error) {
    element("research-status").textContent = error.message;
  }
}

async function showStoredBacktest() {
  const select = element("backtest-history");
  const id = select.value;
  if (!id) return;
  try {
    const data = await request(`/api/backtest/${encodeURIComponent(id)}`);
    if (
      select.value === id &&
      data.strategy === element("research-strategy").value
    )
      renderBacktest(data);
  } catch (error) {
    element("research-status").textContent = error.message;
  }
}

async function runBacktest(event) {
  event.preventDefault();
  const status = element("research-status");
  backtestBusy = true;
  status.classList.remove("error");
  status.classList.remove("warning");
  status.textContent = "Loading local history and replaying the scenario…";
  element("research-results").hidden = true;
  element("backtest-history").disabled = true;
  const params = new URLSearchParams({
    strategy: element("research-strategy").value,
    scenario: element("research-scenario").value,
  });
  try {
    for (const [name, value] of new FormData(element("backtest-form")))
      if (name.startsWith("option.")) params.append(name, value);
    updateBacktestControls();
    const result = await request(`/api/backtest?${params}`, { method: "POST" });
    renderBacktest(result);
    await refreshBacktests();
    element("backtest-history").value = result.id;
  } catch (error) {
    status.textContent = error.message;
    status.classList.add("error");
    element("research-results").hidden = true;
  } finally {
    backtestBusy = false;
    updateBacktestControls();
    element("backtest-history").disabled = false;
  }
}

async function controlNode(action) {
  nodeBusy = true;
  renderNode();
  const message = element("node-message");
  try {
    const node = await request(`/api/node/${action}`, { method: "POST" });
    message.textContent =
      action === "start"
        ? "Starting the market-data worker."
        : "The worker has stopped.";
    if (state.snapshot) state.snapshot.node = node;
  } catch (error) {
    message.textContent = error.message;
  } finally {
    nodeBusy = false;
    renderNode();
  }
}

async function controlTestNode(action) {
  testNodeBusy = true;
  renderNode();
  const message = element("test-node-message");
  try {
    const node = await request(`/api/test-node/${action}`, { method: "POST" });
    message.textContent =
      action === "start"
        ? "Starting the testnet reconciliation worker."
        : "Testnet worker stopped.";
    if (state.snapshot) state.snapshot.test_node = node;
    if (action === "stop") account({ background: true, final: true });
  } catch (error) {
    message.textContent = error.message;
  } finally {
    testNodeBusy = false;
    renderNode();
  }
}

async function runTestnetSmoke(event) {
  event.preventDefault();
  const cap = element("testnet-cap").value;
  if (
    !window.confirm(
      `Send capped BTC and ETH orders to the dedicated Gate testnet account? Limit: ${cap} USDT per order.`,
    )
  )
    return;
  testNodeBusy = true;
  renderNode();
  const message = element("test-node-message");
  try {
    const params = new URLSearchParams({ max_notional: cap });
    const node = await request(`/api/test-node/smoke?${params}`, {
      method: "POST",
      headers: { "X-Arm-Testnet": "confirm-testnet" },
    });
    message.textContent = "Starting the testnet order lifecycle.";
    if (state.snapshot) state.snapshot.test_node = node;
  } catch (error) {
    message.textContent = error.message;
  } finally {
    testNodeBusy = false;
    renderNode();
  }
}

function testWorkerActive(worker) {
  return ["starting", "connecting", "running", "degraded", "stopping"].includes(
    worker?.state,
  );
}

async function account({ background = false, final = false } = {}) {
  if (testAccountBusy) {
    testAccountFinalRefresh ||= final;
    return;
  }
  testAccountBusy = true;
  refreshTestHistory();
  const display = element("account-details");
  if (!background) display.textContent = "Checking account…";
  element("account-refresh").disabled = true;
  try {
    const result = await request("/api/test-account");
    if (!result.configured) {
      display.textContent =
        "Testnet credentials are required to show balances, orders, and positions.";
      return;
    }
    display.replaceChildren(
      make(
        "strong",
        `${format(result.account.available)} ${result.account.currency || "USDT"} available`,
      ),
      make(
        "p",
        `${result.positions.length} open positions · ${result.orders.length} working orders`,
      ),
    );
    for (const position of result.positions)
      display.append(
        make(
          "p",
          `${position.contract} · ${position.size} contracts · Mark ${price(position.mark_price)}`,
        ),
      );
    for (const order of result.orders)
      display.append(
        make(
          "p",
          `${order.contract} · ${order.size} contracts at ${price(order.price)}`,
        ),
      );
  } catch (error) {
    display.textContent = error.message;
  } finally {
    testAccountBusy = false;
    element("account-refresh").disabled = false;
    if (testAccountFinalRefresh) {
      testAccountFinalRefresh = false;
      account({ background: true });
    }
  }
}

async function refreshTestHistory() {
  if (!state.snapshot?.testnet_history_available || testHistoryBusy) return;
  testHistoryBusy = true;
  element("testnet-history").hidden = false;
  const status = element("testnet-history-status");
  try {
    const { orders, fills } = await request("/api/test-history");
    status.hidden = Boolean(orders.length || fills.length);
    if (!status.hidden)
      status.textContent = "No testnet orders have been reconciled yet.";
    element("testnet-orders").replaceChildren(
      ...orders.map((entry) =>
        rowValues(make("tr"), [
          [stamp(entry.at / 1000)],
          [entry.symbol],
          [entry.side],
          [`${entry.filled} / ${entry.size}`],
          [price(entry.price)],
          [entry.status.replaceAll("_", " ").toLowerCase()],
          [entry.id],
        ]),
      ),
    );
    element("testnet-fills").replaceChildren(
      ...fills.map((entry) =>
        rowValues(make("tr"), [
          [stamp(entry.at / 1000)],
          [entry.symbol],
          [entry.side],
          [entry.size],
          [price(entry.price)],
          [format(entry.fee, 8)],
          [entry.liquidity.toLowerCase()],
          [entry.order_id],
        ]),
      ),
    );
  } catch (error) {
    status.hidden = false;
    status.textContent = error.message;
  } finally {
    testHistoryBusy = false;
  }
}

async function loadShadowRuns() {
  const strategy = element("shadow-strategy").value;
  if (!strategy) return;
  try {
    const runs = await request(
      "/api/shadow?" + new URLSearchParams({ strategy }),
    );
    if (strategy !== element("shadow-strategy").value) return;
    state.shadowRuns = runs;
    const select = element("shadow-runs");
    const previous = select.value;
    const active = state.snapshot?.shadows?.[strategy];
    const options = runs
      .filter((run) => run.id !== active?.id)
      .map(
        (run) =>
          new Option(
            [
              stamp(run.started / 1000) + " UTC",
              run.state,
              signed(run.net, " USDT"),
              describeOptions(run.options),
            ]
              .filter(Boolean)
              .join(" · "),
            run.id,
          ),
      );
    select.replaceChildren(
      new Option(active ? "Latest run" : "Select a recorded run", ""),
      ...options,
    );
    if (options.some((r) => r.value === previous)) select.value = previous;
    element("shadow-history").hidden = !options.length;
    renderShadow();
  } catch (error) {
    if (strategy !== element("shadow-strategy").value) return;
    shadowError = error.message;
    renderShadow();
  }
}

function shadowEventSummary(kind, payload, samples) {
  if (kind === "configuration")
    return describeOptions(payload.options) || "Default settings";
  if (kind === "equity") {
    if (payload.equity == null) return "Equity unavailable";
    const count =
      samples > 1 ? ` · ${format(samples, 0)} unchanged samples` : "";
    return `${format(payload.equity)} USDT${count}`;
  }
  if (kind === "fill")
    return `${payload.symbol} · ${payload.side} · ${payload.quantity} @ ${payload.price}`;
  if (kind === "funding")
    return `${payload.symbol} · ${signed(payload.cash, " USDT")}`;
  if (payload.reason) return payload.reason;
  if (payload.error) return `${payload.symbol} · ${payload.error}`;
  return payload.symbol || "—";
}

function appendShadowEvents(cursor, rows) {
  const table = element("shadow-journal");
  for (const { seq, at, kind, payload, equity: mark } of rows) {
    const value = mark ?? (kind === "equity" ? payload.equity : null);
    if (value != null) cursor.points.push({ t: at / 1000, equity: value });
    if (kind === "signal") {
      cursor.signals++;
      cursor.lastSignal = { at, payload };
    }

    // Group consecutive identical marks without hiding intervening signals or fills
    const equity = kind === "equity" ? payload.equity : null;
    if (equity != null) cursor.samples++;
    if (equity != null && equity === cursor.equity) {
      cursor.unchanged++;
      table.firstElementChild.remove();
    } else {
      cursor.unchanged = 1;
    }
    cursor.equity = equity;
    table.prepend(
      rowValues(make("tr"), [
        [stamp(at / 1000)],
        [kind.replaceAll("_", " ")],
        [shadowEventSummary(kind, payload, cursor.unchanged)],
      ]),
    );
    cursor.after = seq;
  }
  while (table.children.length > 40) table.lastElementChild.remove();
}

async function refreshShadowJournal(id) {
  if (shadowJournal.id !== id) {
    shadowJournal = {
      id,
      after: 0,
      busy: false,
      signals: 0,
      samples: 0,
      points: [],
    };
    drawCharts();
    element("shadow-journal").replaceChildren();
  }
  const cursor = shadowJournal;
  if (!id || cursor.busy) return;
  cursor.busy = true;
  try {
    // Drain complete pages before drawing the time series
    const initial = cursor.points.length;
    const pageSize = 500; // ShadowStore.events
    let rows;
    do {
      rows = await request(
        `/api/shadow/${encodeURIComponent(id)}/events?after=${cursor.after}`,
      );
      if (shadowJournal !== cursor) return;
      appendShadowEvents(cursor, rows);
    } while (rows.length === pageSize);
    if (cursor.points.length !== initial) drawCharts();
    return cursor;
  } catch (error) {
    if (shadowJournal === cursor)
      element("shadow-status").textContent = error.message;
  } finally {
    cursor.busy = false;
  }
}

function shadowActive(run) {
  return run && !["stopped", "interrupted", "failed"].includes(run.state);
}

function renderShadow() {
  const strategy = element("shadow-strategy");
  const chosen = element("shadow-runs").value;
  const runs = state.snapshot?.shadows;
  const live = runs?.[strategy.value];
  const active = shadowActive(live);
  const locked = shadowBusy || Boolean(active);
  const fields = element("shadow-parameters");
  fields.hidden = Boolean(active) || !fields.elements.length;
  element("shadow-start").hidden = Boolean(active);
  element("shadow-stop").hidden = !active;
  element("shadow-stop").textContent = active ? "Stop shadow" : "Stop";
  strategy.disabled = shadowBusy;
  element("shadow-start").disabled = locked || !strategy.value || !catalogReady;
  element("shadow-stop").disabled =
    shadowBusy || !active || Boolean(chosen && chosen !== live?.id);
  fields.disabled = locked;
  if (active && live.options) {
    for (const input of fields.elements) {
      const key = input.name.slice("option.".length);
      if (Object.hasOwn(live.options, key)) input.value = live.options[key];
    }
  }
  const run =
    chosen && chosen !== live?.id
      ? state.shadowRuns.find(
          (item) => item.id === chosen && item.strategy === strategy.value,
        )
      : live;
  const status = element("shadow-status");
  element("shadow-results").hidden = !run;
  if (!shadowBusy) {
    status.classList.toggle(
      "error",
      Boolean(shadowError) || run?.state === "failed",
    );
    status.textContent =
      shadowError ||
      (run
        ? `${run.state} · ${run.reason}`
        : strategy.value
          ? "Start a shadow test or choose a recorded run."
          : strategy.options.length > 1
            ? "Choose a strategy to configure a shadow test."
            : "Import a strategy in Strategies to start a shadow test.");
  }
  if (run) {
    element("shadow-period").textContent =
      `Started ${stamp(run.started / 1000)} UTC · Journal and minute samples`;
    detailRows("shadow-settings", [
      ["Strategy", strategy.selectedOptions[0].text],
      ["State", run.state],
      ...Object.entries(run.options || {}).map(([name, value]) => [
        fields.elements.namedItem("option." + name)?.labels?.[0].firstChild
          .textContent || name,
        value,
      ]),
    ]);
    const fundingDue = run.funding_due || [];
    element("shadow-metrics").replaceChildren(
      metric("Net P&L", signed(run.net, " USDT"), "Simulated"),
      metric(
        "Commissions",
        signed(run.commission, " USDT"),
        `${run.fills} fills`,
      ),
      metric(
        "Funding",
        signed(run.funding, " USDT"),
        fundingDue.length
          ? `Awaiting ${fundingDue.join(", ")}`
          : `${run.funding_postings} settlements`,
      ),
      metric(
        "Equity",
        format(run.equity),
        run.pending_hedge
          ? "Exposure unresolved"
          : fundingDue.length
            ? "Funding pending"
            : run.resting
              ? "Working maker order"
              : "Marked to market",
      ),
    );
    const positions = Object.fromEntries(
      run.positions.map((row) => [row.symbol, row]),
    );
    element("shadow-positions").replaceChildren(
      ...run.symbols.map((symbol) => {
        const row = positions[symbol] || {};
        const quantity = Number(row.quantity ?? 0);
        const direction =
          quantity > 0 ? "Long" : quantity < 0 ? "Short" : "Flat";
        const fee = run.fees[symbol];
        return rowValues(make("tr"), [
          [symbol],
          [direction, tone(quantity)],
          [signed(quantity, "", 4)],
          [
            fee
              ? `${rate(fee.maker)} / ${rate(fee.taker)}${fee.stale ? " · stale" : ""}`
              : "Awaiting API rates",
          ],
          [signed(row.commission)],
          [
            fundingDue.includes(symbol)
              ? "Settlement pending"
              : signed(row.funding),
          ],
          [signed(row.net), tone(row.net)],
        ]);
      }),
    );
    if (!run.symbols.length) {
      const cell = element("shadow-positions").insertRow().insertCell();
      cell.colSpan = 7;
      cell.textContent = "No open positions";
    }
  } else {
    element("shadow-metrics").replaceChildren();
    element("shadow-positions").replaceChildren();
  }
  return refreshShadowJournal(run?.id ?? null);
}

async function controlShadow(action) {
  const strategy = element("shadow-strategy").value;
  const params = new URLSearchParams({ strategy });
  if (action === "start") {
    for (const [name, value] of new FormData(element("shadow-form"))) {
      if (name.startsWith("option.")) params.append(name, value);
    }
  }
  shadowError = "";
  shadowBusy = true;
  renderShadow();
  const status = element("shadow-status");
  status.textContent =
    action === "start" ? "Starting shadow…" : "Stopping shadow…";
  try {
    const run = await request(`/api/shadow/control/${action}?${params}`, {
      method: "POST",
    });
    state.snapshot ??= { shadows: {} };
    state.snapshot.shadows[strategy] = run;
    element("shadow-runs").value = "";
    await loadShadowRuns();
  } catch (error) {
    shadowError = error.message;
  } finally {
    shadowBusy = false;
    renderShadow();
  }
}

function navigate() {
  const name = location.hash.slice(1);
  state.view = Object.hasOwn(views, name) ? name : "strategies";
  for (const [id] of Object.entries(views)) {
    element(id).hidden = id !== state.view;
    const link = document.querySelector(`[data-view="${id}"]`);
    if (id === state.view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  element("breadcrumb").textContent = views[state.view];
  if (state.view === "research") refreshBacktests();
  if (state.view === "shadow") {
    loadShadowRuns();
    renderShadow();
  }
  if (state.view === "connection") {
    renderNode();
    account();
  }
  drawCharts();
}

element("backtest-form").addEventListener("submit", runBacktest);
element("stop-backtest").addEventListener("click", async () => {
  element("stop-backtest").disabled = true;
  try {
    const result = await request("/api/backtest/stop", { method: "POST" });
    if (result.state === "stopped")
      element("research-status").textContent = "Backtest stopped.";
  } catch (error) {
    element("research-status").textContent = error.message;
  }
});
element("backtest-history").addEventListener("change", showStoredBacktest);
element("shadow-form").addEventListener("submit", (event) => {
  event.preventDefault();
  controlShadow("start");
});
element("shadow-stop").addEventListener("click", () => controlShadow("stop"));
element("shadow-runs").addEventListener("change", () => {
  shadowError = "";
  renderShadow();
});
element("shadow-strategy").addEventListener("change", () => {
  shadowError = "";
  state.shadowRuns = [];
  element("shadow-runs").value = "";
  element("shadow-history").hidden = true;
  buildParameters("shadow");
  renderShadow();
  loadShadowRuns();
});
function updateScenario() {
  const choice = element("research-scenario").selectedOptions[0];
  element("research-window").textContent =
    stamp(choice.dataset.start) +
    " – " +
    stamp(choice.dataset.end) +
    " UTC · End exclusive";
}
function updateBacktestControls() {
  const strategy = element("research-strategy");
  const worker = state.snapshot?.backtest_worker;
  const active = ["starting", "running", "stopping"].includes(worker?.state);
  strategy.disabled = backtestBusy;
  element("research-scenario").disabled = backtestBusy;
  element("research-parameters").disabled = backtestBusy;
  element("run-backtest").disabled =
    !strategy.value || !catalogReady || backtestBusy || active;
  element("stop-backtest").disabled =
    !active ||
    worker.strategy !== strategy.value ||
    worker.state === "stopping";
}
element("research-strategy").addEventListener("change", () => {
  state.result = null;
  element("research-results").hidden = true;
  element("backtest-history").value = "";
  const strategy = element("research-strategy");
  const status = element("research-status");
  status.classList.remove("error", "warning");
  status.textContent =
    strategy.options.length === 1
      ? "Import a strategy with backtest support in Strategies."
      : strategy.value
        ? "Choose the settings and scenario for this backtest."
        : "Choose a strategy to configure a backtest.";
  buildParameters("research");
  updateBacktestControls();
  refreshBacktests();
});
element("research-scenario").addEventListener("change", updateScenario);
element("more-trades").addEventListener("click", showMoreTrades);
updateScenario();
element("download-backtest").addEventListener("click", () => {
  if (!state.result) return;
  const url = URL.createObjectURL(
    new Blob([JSON.stringify(state.result, null, 2)], {
      type: "application/json",
    }),
  );
  const link = make("a");
  link.href = url;
  const name = state.result.strategy || state.result.symbol;
  link.download = `gate-${name}-${state.result.scenario || state.result.end}-${state.result.id}.json`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
element("node-start").addEventListener("click", () => controlNode("start"));
element("node-stop").addEventListener("click", () => controlNode("stop"));
element("test-node-start").addEventListener("click", () =>
  controlTestNode("start"),
);
element("test-node-stop").addEventListener("click", () =>
  controlTestNode("stop"),
);
element("account-refresh").addEventListener("click", () => account());
element("testnet-smoke").addEventListener("submit", runTestnetSmoke);
window.addEventListener("hashchange", navigate);
window.addEventListener("resize", drawCharts);
const stream = new EventSource("/api/events");
stream.onmessage = (event) => {
  state.stream = true;
  renderSnapshot(JSON.parse(event.data));
};
stream.onerror = () => {
  state.stream = false;
  if (state.snapshot) renderSnapshot(state.snapshot);
};
setInterval(() => {
  if (
    state.view === "connection" &&
    !document.hidden &&
    state.stream &&
    testWorkerActive(state.snapshot?.test_node)
  )
    account({ background: true });
}, 4000);

function describeOptions(options) {
  return Object.entries(options || {})
    .map(([key, value]) => key + " = " + value)
    .join(", ");
}

function buildParameters(view) {
  const strategy = element(view + "-strategy").value;
  const owner = state.packages.find(
    (p) => p.loaded && Object.hasOwn(p.variants, strategy),
  );
  const fields = element(view + "-parameters");
  fields.replaceChildren(make("legend", "Parameters"));
  for (const [key, spec] of Object.entries(owner?.parameters || {})) {
    const label = make("label", spec.label);
    const choices = spec.kind === "boolean" ? ["true", "false"] : spec.choices;
    const input = make(choices.length ? "select" : "input");
    if (choices.length) {
      for (const choice of choices) input.add(new Option(choice, choice));
    } else if (spec.kind === "integer" || spec.kind === "decimal") {
      input.type = "number";
      input.step = spec.step ?? (spec.kind === "integer" ? "1" : "any");
      if (spec.minimum != null) input.min = spec.minimum;
      if (spec.maximum != null) input.max = spec.maximum;
      const domain = [
        spec.minimum == null ? "" : "Min " + spec.minimum,
        spec.maximum == null ? "" : "Max " + spec.maximum,
        spec.step == null ? "" : "Step " + spec.step,
      ].filter(Boolean);
      if (domain.length) label.append(make("small", domain.join(" · ")));
    } else input.maxLength = 256;
    input.name = "option." + key;
    input.value = spec.default;
    input.required = true;
    label.append(input);
    fields.append(label);
  }
  fields.hidden = !fields.elements.length;
}

function actionButton(label, action, primary = false) {
  const button = make(
    "button",
    label,
    "button " + (primary ? "primary" : "secondary"),
  );
  button.type = "button";
  button.addEventListener("click", action);
  return button;
}

function openVariant(view, key) {
  const select = element(view + "-strategy");
  if (!select.disabled && select.value !== key) {
    select.value = key;
    select.dispatchEvent(new Event("change"));
  }
  location.hash = view;
}

function updateUploadActions() {
  for (const entry of document.querySelectorAll("[data-upload-variants]")) {
    const busy = entry.dataset.uploadVariants
      .split(" ")
      .some(
        (key) =>
          key &&
          (shadowActive(state.snapshot?.shadows?.[key]) ||
            state.snapshot?.backtest_worker?.strategy === key),
      );
    entry.querySelector(".upload-busy").hidden = !busy;
    for (const button of entry.querySelectorAll(".edit-upload"))
      button.disabled = managingPackage || busy;
  }
}

function renderLibrary() {
  const list = element("strategy-list");
  const loaded = state.packages.filter((p) => p.loaded);
  const available = state.packages.filter((p) => !p.loaded);
  element("strategy-count").textContent =
    loaded.length + " of " + state.packages.length + " imported";
  element("empty-library").hidden = Boolean(state.packages.length);
  element("strategy-import-form").hidden = !available.length;
  element("strategy-package").replaceChildren(
    ...available.map((p) => new Option(p.source, p.id)),
  );
  list.replaceChildren();
  // A running Python process can serve newer static files before it is restarted.
  if (state.packages.some((item) => item.uploaded && !item.revision)) {
    const notice = make(
      "p",
      "This server needs an update for Replace and Delete. Stop active tests, restart the dashboard server, then refresh this page.",
      "callout error",
    );
    notice.setAttribute("role", "alert");
    list.append(notice);
  }
  for (const item of [...loaded, ...available]) {
    const entry = make("section", null, "package");
    const head = make("header");
    const title = make("div", null, "package-title");
    const status = item.error
      ? "Validation failed"
      : item.loaded
        ? "Imported"
        : item.validated
          ? "Validated"
          : "Available";
    title.append(
      make("h3", item.name),
      make(
        "span",
        status,
        "tag" + (item.error ? " down" : item.validated ? " up" : ""),
      ),
      make("code", item.uploaded ? "Uploaded · " + item.source : item.source),
    );
    const actions = make("div", null, "actions");
    actions.append(
      actionButton(item.validated ? "Revalidate" : "Validate", () =>
        managePackage(item.id, "validate"),
      ),
      item.loaded
        ? actionButton("Unload", () => managePackage(item.id, "unload"))
        : actionButton("Import", () => managePackage(item.id, "import"), true),
    );
    head.append(title, actions);
    entry.append(head);
    if (item.uploaded && item.revision) {
      entry.dataset.uploadVariants = item.loaded
        ? Object.keys(item.variants).join(" ")
        : "";
      const replace = actionButton("Replace", () =>
        openImport(item, "replace"),
      );
      const remove = actionButton("Delete", () => openImport(item, "delete"));
      replace.classList.add("edit-upload");
      remove.classList.add("edit-upload", "remove-upload");
      actions.append(replace, remove);
      entry.append(
        make(
          "p",
          "Stop active tests to replace or delete this script.",
          "upload-busy",
        ),
      );
    }
    if (item.error) entry.append(make("p", item.error, "down"));
    for (const [key, label] of Object.entries(item.variants)) {
      const row = make("div", null, "variant");
      const name = make("div");
      name.append(make("strong", label));
      const parameters = Object.values(item.parameters);
      if (parameters.length)
        name.append(make("small", parameters.map((p) => p.label).join(" · ")));
      row.append(name);
      if (item.loaded) {
        const links = make("div", null, "actions");
        if (item.backtest)
          links.append(
            actionButton("Backtest", () => openVariant("research", key)),
          );
        const shadow = actionButton(
          shadowActive(state.snapshot?.shadows?.[key]) ? "View run" : "Shadow",
          () => openVariant("shadow", key),
          true,
        );
        shadow.dataset.shadow = key;
        links.append(shadow);
        row.append(links);
      } else {
        row.append(
          make(
            "span",
            item.backtest ? "Backtest · Shadow" : "Shadow only",
            "tag",
          ),
        );
      }
      entry.append(row);
    }
    list.append(entry);
  }
  updateUploadActions();
}

let managingPackage = false;
let uploadTarget = null;
async function managePackage(id, action, file = null) {
  if (managingPackage) return;
  managingPackage = true;
  const modal = element("strategy-imports");
  const status = element(modal.open ? "import-status" : "strategy-validation");
  const controls = document.querySelectorAll(
    "#strategy-list button:enabled, #strategy-imports :is(button, input, select):enabled, #open-import, #first-upload",
  );
  for (const control of controls) control.disabled = true;
  status.classList.remove("down");
  status.textContent =
    action === "delete"
      ? "Deleting saved script…"
      : action === "unload"
        ? "Unloading…"
        : "Checking interfaces, settings and paper journal…";
  try {
    const path =
      action === "upload"
        ? "/api/strategies/upload"
        : "/api/strategies/" + encodeURIComponent(id) + "/" + action;
    const headers = {};
    let query = "";
    if (file || action === "delete")
      headers["X-Strategy-Upload-Code"] = element("upload-code").value.trim();
    if (action === "replace" || action === "delete")
      headers["If-Match"] = '"' + uploadTarget.revision + '"';
    if (file) {
      headers["Content-Type"] = "application/octet-stream";
      const params = new URLSearchParams({ filename: file.name });
      if (action === "upload" && element("confirm-replace").checked) {
        const saved = state.packages.find((p) => p.source === file.name);
        if (saved.revision) headers["If-Match"] = '"' + saved.revision + '"';
        params.set("replace", "true");
      }
      query = "?" + params;
    }
    state.packages = await request(path + query, {
      method: "POST",
      headers,
      body: file,
    });
    if (action !== "validate") {
      // Load or remove the package's optional script and server-rendered variant choices
      const result = {
        unload: "unloaded",
        replace: "replaced",
        delete: "deleted",
      };
      sessionStorage.setItem(
        "strategy-message",
        (uploadTarget?.source ?? id) +
          " " +
          (result[action] ?? "imported") +
          ".",
      );
      location.reload();
      return;
    }
    renderLibrary();
    const item = state.packages.find((p) => p.id === id);
    status.textContent =
      item.name +
      " passed validation. " +
      (item.backtest ? "Backtest and shadow supported." : "Shadow only.");
  } catch (error) {
    status.classList.add("down");
    status.textContent = error.message;
    if (action === "validate" || action === "import") {
      const item = state.packages.find((p) => p.id === id);
      item.error = error.message;
      renderLibrary();
      element("strategy-package").value = id;
    }
  } finally {
    for (const control of controls) control.disabled = false;
    managingPackage = false;
    updateUploadActions();
  }
}

function openImport(item = null, action = "upload") {
  uploadTarget = item;
  const remove = action === "delete";
  const replace = action === "replace";
  const form = element("strategy-upload-form");
  form.reset();
  form.dataset.action = action;
  element("import-title").textContent = remove
    ? "Delete strategy?"
    : replace
      ? "Replace strategy"
      : "Import strategy";
  element("upload-target").hidden = !item;
  element("upload-target").textContent = remove
    ? `Permanently delete ${item.source} from the dashboard? Saved runs and market data will be kept.`
    : replace
      ? `The new script will be saved as ${item.source}. If validation fails, the current script stays in place.`
      : "";
  element("upload-warning").hidden = remove;
  element("script-picker").hidden = remove;
  element("strategy-file").disabled = remove;
  element("cancel-upload").hidden = !item;
  element("strategy-import-form").hidden =
    Boolean(item) || !state.packages.some((p) => !p.loaded);
  element("replace-upload").hidden = !replace;
  element("confirm-replace").required = replace;
  const submit = element("strategy-upload");
  submit.classList.toggle("danger", remove);
  submit.classList.toggle("primary", !remove);
  submit.textContent = remove
    ? "Delete permanently"
    : replace
      ? "Validate and replace"
      : "Validate and import";
  submit.disabled = false;
  element("import-status").textContent = "";
  element("strategy-imports").showModal();
}
for (const id of ["first-upload", "open-import"])
  element(id).addEventListener("click", () => openImport());
for (const id of ["cancel-upload", "close-import"])
  element(id).addEventListener("click", () =>
    element("strategy-imports").close(),
  );
element("strategy-imports").addEventListener("cancel", (event) => {
  if (managingPackage) event.preventDefault();
});
element("strategy-imports").addEventListener("close", () => {
  element("strategy-upload-form").reset();
  uploadTarget = null;
});
element("strategy-file").addEventListener("change", (event) => {
  const file = event.target.files[0];
  const existing =
    !uploadTarget && state.packages.find((p) => p.source === file?.name);
  const replace = Boolean(
    uploadTarget || (existing?.uploaded && !existing.loaded),
  );
  element("confirm-replace").checked = false;
  element("confirm-replace").required = replace;
  element("replace-upload").hidden = !replace;
  let error = "";
  if (file) {
    if (
      !/^[a-z][a-z0-9_-]{0,63}[.]py$/i.test(file.name) ||
      !file.name.endsWith(".py")
    )
      error =
        "Choose a .py file starting with a letter. Use up to 64 letters, digits, underscores or hyphens before the extension.";
    else if (!file.size || file.size > 1024 * 1024)
      error = "Choose a nonempty script up to 1 MiB.";
    else if (existing && !existing.uploaded)
      error = "That file belongs to a repository. Choose a different name.";
    else if (existing?.loaded)
      error = "Choose Replace on this strategy in the library.";
  }
  element("strategy-upload").disabled = Boolean(error);
  element("import-status").classList.toggle("down", Boolean(error));
  element("import-status").textContent = error;
});
element("strategy-upload-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const file = element("strategy-file").files[0];
  const action = event.currentTarget.dataset.action;
  if (action === "delete" || file)
    managePackage(uploadTarget?.id ?? file.name, action, file);
});
element("strategy-import-form").addEventListener("submit", (event) => {
  event.preventDefault();
  managePackage(element("strategy-package").value, "import");
});

async function listStrategyPackages() {
  const status = element("strategy-validation");
  try {
    state.packages = await request("/api/strategies");
    catalogReady = true;
    renderLibrary();
    status.textContent = sessionStorage.getItem("strategy-message") || "";
    sessionStorage.removeItem("strategy-message");
    for (const id of ["research-strategy", "shadow-strategy"])
      element(id).dispatchEvent(new Event("change"));
  } catch (error) {
    status.classList.add("down");
    status.textContent = error.message;
  }
}
navigate();
listStrategyPackages();
