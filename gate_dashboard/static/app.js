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
let comparisons = [];
let displayedBatch = null;
let backtestCount = 0;
let comparisonParameters;
const sharedRunKeys = new Set([
  "decision_interval",
  "max_drawdown_pct",
  "trading_fee_bp",
  "slippage_bp",
  "switch_cost_bp",
]);
let historyVersion = 0;
let historyTimer;
let selectedReport = null;
let tradeOffset = 0;
const comparing = () => element("research-strategy").value === "*";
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
  if (!response.ok) {
    const error = new Error(data.error || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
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
    ["Last instrument", node.instrument || "—"],
    ["Bid / ask", node.bid && node.ask ? `${node.bid} / ${node.ask}` : "—"],
    ["Nautilus quote events", format(node.quotes, 0)],
    ["Nautilus trade events", format(node.trades ?? 0, 0)],
    [
      "Last quote",
      node.last_quote_at ? `${stamp(node.last_quote_at / 1000)} UTC` : "—",
    ],
  ]);
  const active = !["stopped", "failed"].includes(node.state);
  if (active && node.product && !nodeBusy) {
    const symbol = node.symbols?.length === 1 ? node.symbols[0] : "";
    if (element("node-product").value !== node.product) {
      element("node-product").value = node.product;
      selectMarket();
    }
    element("node-symbol").value = symbol;
    if (symbol && node.product === "options")
      element("node-underlying").value = symbol.split("-")[0];
    if (symbol && node.product === "stock_options")
      element("node-underlying").value = symbol.slice(0, -15);
  }
  const locked = nodeBusy || active;
  for (const control of element("node-market").elements) {
    control.disabled = locked;
  }
  element("node-start").disabled = locked;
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
  const lastBatch = state.snapshot?.backtest_worker?.batch_id;
  state.snapshot = data;
  const worker = data.backtest_worker;
  if (
    worker?.batch_id &&
    worker.batch_id !== lastBatch &&
    comparing() &&
    !backtestBusy &&
    catalogReady
  ) {
    element("research-scenario").value = worker.scenario;
    updateScenario();
    if (state.view === "research") refreshBacktests(worker.batch_id);
  }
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
  const daily = p.worst_day == null ? "Daily data incomplete" : "Needs two days";
  const noTrades = "No closed trades";
  const stress = result.stress_slippage_rate
    ? format(Number(result.stress_slippage_rate) * 10000) + " bp spread per side plus fees"
    : "15 bp per side";
  function metrics(id, rows) {
    detailRows(
      id,
      rows.map(([name, value, missing = "Not reported"]) => [
        name,
        value === "—" ? missing : value,
      ]),
    );
  }
  metrics("risk-metrics", [
    ["Net return", percent(p.return)],
    [
      "APY",
      percent(p.apy),
      result.end - result.start < 86400 ? "Needs 24 hours" : "Undefined",
    ],
    [
      "Sharpe ratio",
      format(p.sharpe),
      p.annual_vol == null ? daily : "Zero volatility",
    ],
    ["Annual volatility", percent(p.annual_vol), daily],
    ["Worst hour", percent(p.worst_hour), "No hourly returns"],
    ["Worst day", percent(p.worst_day), daily],
    ["Best day", percent(p.best_day), daily],
    ["Return at " + stress, percent(p.stress_return), "No stress run"],
  ]);
  metrics("activity-metrics", [
    ["Win rate", percent(p.win_rate), noTrades],
    [
      "Profit factor",
      format(p.profit_factor),
      result.trade_count ? "No losing trades" : noTrades,
    ],
    ["Average P&L · USDT", signed(p.avg_trade, "", 4), noTrades],
    ["Volume · USDT", format(p.volume)],
    [
      "Turnover",
      p.turnover == null ? "—" : format(p.turnover) + "×",
      "No volume data",
    ],
    ["Average hold", duration(p.avg_hold_s), noTrades],
    ["Shortest hold", duration(p.min_hold_s), noTrades],
    ["Longest hold", duration(p.max_hold_s), noTrades],
  ]);
  const costs = [];
  const switchCost = result.options?.switch_cost_bp;
  if (switchCost != null)
    costs.push(["One-way switch cost", switchCost + " bp"]);
  const fees = new Set(Object.values(result.taker_rates || {}));
  if (fees.size > 1) {
    for (const [symbol, fee] of Object.entries(result.taker_rates))
      costs.push(["Fee per side · " + symbol, rate(fee)]);
  } else if (fees.size || result.taker_rate != null || switchCost == null) {
    costs.push([
      "Trading fee per side",
      rate(result.taker_rate ?? [...fees][0]),
    ]);
  }
  if (result.slippage_rate != null || switchCost == null)
    costs.push([
      result.report_version === 2 || result.options?.slippage_bp != null
        ? "Half-spread"
        : "Slippage per side",
      rate(result.slippage_rate),
    ]);
  if (result.funding_observations != null)
    costs.push(
      ["Funding rates with marks", format(result.funding_observations, 0)],
      ["Position settlements", format(result.funding_postings, 0)],
      ["Funding paid · USDT", format(result.funding_paid, 4)],
      ["Funding received · USDT", format(result.funding_received, 4)],
    );
  metrics("cost-metrics", [
    ["Starting equity · USDT", format(p.starting_usdt)],
    ["Ending equity · USDT", format(p.ending_usdt)],
    ["Trading fees · USDT", format(result.commission, 4)],
    ["Net funding · USDT", signed(result.funding, "", 4)],
    ...costs,
    ["Net at " + stress + " · USDT", signed(result.stress_net), "No stress run"],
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
  if (result.engine) status.textContent += " · " + result.engine;
  if (result.engine_version) status.textContent += " " + result.engine_version;
  if (result.fill_model) status.textContent += " · " + result.fill_model;
  const partial = result.performance?.partial_window;
  status.classList.toggle(
    "warning",
    Boolean(partial || result.depleted_at || result.drawdown_stop_at),
  );
  if (partial)
    status.textContent += " · Partial window. " + partial.adjustments.join(" ");
  if (result.drawdown_stop_at)
    status.textContent +=
      " · Drawdown stop triggered " + stamp(result.drawdown_stop_at) + " UTC.";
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
    metric(
      "Max drawdown",
      percent(result.drawdown),
      drawdownSetting(result.options) || "Marked equity",
    ),
    metric(
      "Funding",
      signed(result.funding, " USDT"),
      "Positive received · negative paid",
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
  const accounting = element("trade-accounting");
  accounting.hidden = !result.accounting;
  accounting.textContent = result.accounting || "";
  tradeOffset = 0;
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

function positionsAt(result, t) {
  const snapshot = result.position_snapshots?.find?.((row) => row.t === t);
  if (snapshot)
    return { rows: snapshot.positions, source: "Reported positions" };
  const allocation = result.allocations?.find?.((row) => row.t === t);
  if (allocation) {
    const rows = Object.entries(allocation)
      .filter(([key]) => key !== "t")
      .map(([symbol, weight]) => ({ symbol, weight }));
    return { rows, source: "Allocation weights", allocation: true };
  }
  if (t === result.end) return { rows: [], source: "End of window" };
  if (result.position_snapshots || result.allocations) return null;
  // Group simultaneous fills at the UTC second used by the historical ledger.
  const legs = result.trades.filter((leg) => leg.opened <= t && t < leg.closed);
  if (legs.some((leg) => !/^(long|short)$/i.test(leg.side))) return null;
  return {
    source: "Reconstructed from trade times · simultaneous fills grouped",
    rows: legs.map((leg) => ({
      symbol: leg.symbol || result.symbol,
      side: leg.side,
      quantity: leg.quantity,
      price: leg.entry,
    })),
  };
}

function positionPanel(title, result, time) {
  const section = make("section", null, "position-panel");
  const header = make("h3", title);
  section.append(header, make("p", stamp(time) + " UTC"));
  const book = positionsAt(result, time);
  if (!book) {
    section.append(
      make(
        "p",
        "This run did not record a position breakdown at this time.",
        "position-note",
      ),
    );
    return section;
  }
  if (!book.rows.length) {
    section.append(make("strong", "No open positions", "position-note"));
    return section;
  }
  const list = make("div", null, "position-list");
  let longs = 0,
    shorts = 0;
  for (const row of book.rows) {
    const item = make("div", null, "holding");
    const size = Number(row.quantity ?? row.weight);
    const direction =
      row.side || (size < 0 ? "Short" : size > 0 ? "Long" : "Flat");
    const color = direction.toLowerCase() === "short" ? "down" : "up";
    const name = make("strong", row.symbol);
    item.append(name);
    if (!book.allocation) {
      if (direction.toLowerCase() === "short") shorts++;
      if (direction.toLowerCase() === "long") longs++;
      name.append(make("span", direction, color));
    }
    if (row.weight != null) {
      const weight = make(
        "span",
        percent(row.weight),
        book.allocation ? "" : color,
      );
      weight.title = String(row.weight) + " of equity";
      item.append(weight);
      const track = make("div", null, "weight-track");
      const bar = make("div", null, color);
      bar.style.width = Math.min(100, Math.abs(Number(row.weight)) * 100) + "%";
      track.append(bar);
      item.append(track);
    }
    if (!book.allocation) {
      const amount =
        row.quantity == null
          ? "Quantity unavailable"
          : "Qty " + String(row.quantity).replace(/^-/, "");
      item.append(
        make("small", amount + (row.price == null ? "" : " @ " + row.price)),
      );
    }
    list.append(item);
  }
  if (!book.allocation)
    header.append(make("span", longs + " long · " + shorts + " short"));
  section.append(list, make("p", book.source, "position-note"));
  return section;
}

function tradeDetails(trade, result) {
  const box = make("div", null, "trade-inspector");
  const summary = make("dl", null, "trade-facts");
  for (const [label, value] of [
    ["Held", duration(trade.closed - trade.opened)],
    ["Group", trade.group],
    ["Quantity", trade.quantity],
    ["Entry", trade.entry],
    ["Exit", trade.exit],
    ["Volume · USDT", trade.volume],
    ["Gross · USDT", trade.gross],
    ["Fees · USDT", trade.fee],
    ["Funding · USDT", trade.funding],
    ["Net · USDT", trade.net],
  ]) {
    if (value == null) continue;
    const fact = make("div");
    fact.append(make("dt", label), make("dd", String(value)));
    summary.append(fact);
  }
  const positions = make("div", null, "position-panels");
  positions.append(
    positionPanel("After entry", result, trade.opened),
    positionPanel(
      trade.reason === "Rebalance" ? "After rebalance" : "After exit",
      result,
      trade.closed,
    ),
  );
  box.append(summary);
  if (Array.isArray(trade.funding_postings) && trade.funding_postings.length) {
    const details = make("details", null, "funding-details");
    const list = make("div", null, "table-scroll");
    const table = make("table");
    const header = table.createTHead().insertRow();
    for (const name of [
      "Settlement · UTC",
      "Rate (fraction)",
      "Mark",
      "Cash · USDT",
    ])
      header.append(make("th", name));
    const rows = table.createTBody();
    for (const posting of trade.funding_postings) {
      rowValues(rows.insertRow(), [
        [stamp(posting.t)],
        [String(posting.rate ?? "—")],
        [String(posting.mark ?? "—")],
        [String(posting.amount), tone(posting.amount)],
      ]);
    }
    list.append(table);
    details.append(
      make("summary", "Funding settlements · " + trade.funding_postings.length),
      list,
    );
    box.append(details);
  }
  box.append(positions);
  return box;
}

function showMoreTrades() {
  const result = state.result;
  const table = element("trade-table");
  const count = result.trades.length;
  const offset = tradeOffset;
  const trades = result.trades.slice(
    Math.max(0, count - offset - 100),
    count - offset,
  );
  for (const trade of trades.reverse()) {
    const row = table.insertRow();
    row.classList.add("clickable");
    const toggle = make("button", stamp(trade.closed), "trade-toggle");
    toggle.type = "button";
    toggle.setAttribute("aria-expanded", "false");
    toggle.setAttribute(
      "aria-label",
      "Positions for " +
        (trade.symbol || result.symbol) +
        " · " +
        stamp(trade.closed) +
        " UTC",
    );
    let details;
    row.addEventListener("click", () => {
      if (details) {
        details.remove();
        details = null;
      } else {
        details = make("tr", null, "trade-details");
        const cell = details.insertCell();
        cell.colSpan = 7;
        cell.append(tradeDetails(trade, result));
        row.after(details);
      }
      toggle.setAttribute("aria-expanded", String(Boolean(details)));
      row.classList.toggle("selected", Boolean(details));
    });
    rowValues(row, [
      [toggle],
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
  tradeOffset += trades.length;
  element("trade-count").textContent =
    offset +
    trades.length +
    " of " +
    format(count, 0) +
    " trades · newest first · USDT";
  element("more-trades").hidden = offset + trades.length >= count;
}

function clearReport(message) {
  selectedReport = null;
  state.result = null;
  element("research-results").hidden = true;
  const status = element("research-status");
  status.classList.remove("error", "warning");
  status.textContent = message;
}

async function loadReport(id) {
  if (!id || id === selectedReport) return;
  clearReport("Loading the selected strategy…");
  selectedReport = id;
  try {
    const data = await request("/api/backtest/" + encodeURIComponent(id));
    if (selectedReport === id) renderBacktest(data);
  } catch (error) {
    if (selectedReport !== id) return;
    clearReport(error.message);
    element("research-status").classList.add("error");
  }
}

function chooseResult(id) {
  element("comparison-strategy").value = id;
  for (const button of element("comparison-table").querySelectorAll("button")) {
    const selected = button.value === id;
    button.setAttribute("aria-pressed", String(selected));
    button.closest("tr").classList.toggle("selected", selected);
  }
  loadReport(id);
}

function comparisonSummary(batch) {
  const done = batch.items.filter((row) => row.state === "completed").length;
  const partial = batch.items.filter(
    (row) => row.performance?.partial_window,
  ).length;
  const failed = batch.items.filter((row) => row.state === "failed").length;
  const running = batch.items.filter((row) => row.state === "running");
  return [
    done + " of " + batch.items.length + " completed",
    partial ? partial + " with partial history" : "",
    failed ? failed + " failed" : "",
    running.length === 1 ? "Running " + running[0].symbol : "",
    running.length > 1 ? running.length + " running" : "",
    batch.state === "stopped" ? "Stopped" : "",
    batch.error,
  ]
    .filter(Boolean)
    .join(" · ");
}

function drawdownSetting(options) {
  const limit = options?.max_drawdown_pct;
  if (limit == null) return "";
  return Number(limit) === 0 ? "Stop disabled" : limit + "% stop";
}

function runSettings(options) {
  const fee = options?.trading_fee_bp;
  return [
    options?.decision_interval,
    drawdownSetting(options),
    fee != null ? fee + " bp fee" : "",
    options?.slippage_bp != null ? options.slippage_bp + " bp half-spread" : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

function showComparison(batch) {
  const same = batch.id === displayedBatch?.id;
  if (same && JSON.stringify(batch) === JSON.stringify(displayedBatch)) return;
  displayedBatch = batch;
  element("comparison").hidden = false;
  element("comparison-progress").textContent = comparisonSummary(batch);
  const table = element("comparison-table");
  const options = element("comparison-strategy");
  const focused = table.contains(document.activeElement)
    ? document.activeElement.value
    : null;
  const completed = batch.items.filter((row) => row.state === "completed");
  const selected =
    same && completed.some((row) => row.id === selectedReport)
      ? selectedReport
      : completed[0]?.id;
  options.replaceChildren(
    ...completed.map((row) => new Option(row.symbol, row.id)),
  );
  element("comparison-choice").hidden = !completed.length;
  table.replaceChildren();
  for (const row of batch.items) {
    const tr = table.insertRow();
    const ready = row.state === "completed";
    const label = ready
      ? make("button", row.symbol, "result-link")
      : make("span", row.symbol);
    if (ready) {
      label.type = "button";
      label.value = row.id;
      tr.classList.add("clickable");
      tr.addEventListener("click", () => chooseResult(row.id));
    }
    const p = row.performance;
    const partial = p?.partial_window;
    const status = partial
      ? make("span", "Partial window", "run-state partial")
      : make("span", row.state, "run-state " + row.state);
    if (partial) {
      status.append(
        make("small", stamp(partial.start) + " – " + stamp(partial.end) + " UTC"),
        make("small", partial.adjustments.join(" ")),
      );
    }
    if (row.error) status.append(make("small", row.error));
    if (row.drawdown_stop_at)
      status.append(make("small", "Drawdown stop", "stop-triggered"));
    rowValues(tr, [
      [label],
      [status],
      [signed(row.net), tone(row.net)],
      [format(p?.commission, 4)],
      [signed(p?.funding, "", 4), tone(p?.funding)],
      [percent(row.return), tone(row.return)],
      [format(p?.sharpe)],
      [percent(p?.annual_vol)],
      [percent(row.drawdown)],
      [percent(p?.worst_day)],
      [percent(p?.best_day)],
      [percent(p?.apy)],
      [percent(p?.win_rate)],
      [format(p?.profit_factor)],
      [format(row.trade_count, 0)],
    ]);
    const settings = runSettings(row.options);
    if (settings)
      tr.cells[0].append(make("small", settings, "comparison-settings"));
    if (ready && row.id === focused) label.focus({ preventScroll: true });
  }
  if (selected) chooseResult(selected);
  else
    clearReport(
      batch.state === "running"
        ? "Results will appear as each strategy finishes."
        : "This comparison has no completed runs.",
    );
}

function showStoredBacktest() {
  const id = element("backtest-history").value;
  if (comparing()) {
    const batch = comparisons.find((item) => item.id === id);
    if (batch) showComparison(batch);
  } else if (id) loadReport(id);
  else clearReport("Select a saved run or start a new backtest.");
}

async function refreshBacktests(preferred) {
  if (!catalogReady) return;
  clearTimeout(historyTimer);
  const version = ++historyVersion;
  const all = comparing();
  const params = new URLSearchParams({
    scenario: element("research-scenario").value,
  });
  if (!all) params.set("strategy", element("research-strategy").value);
  try {
    const rows = await request(
      (all ? "/api/backtest/all?" : "/api/backtest?") + params,
    );
    if (version !== historyVersion) return;
    const select = element("backtest-history");
    const selected = preferred || select.value;
    const options = rows.map((row) => {
      const created =
        stamp(row.created ? row.created / 1000 : row.end) + " UTC";
      const label = all
        ? [created, comparisonSummary(row)]
        : [
            row.symbol,
            created,
            signed(row.net, " USDT"),
            describeOptions(row.options),
          ];
      return new Option(label.filter(Boolean).join(" · "), row.id);
    });
    if (!all || !rows.length)
      options.unshift(
        new Option(
          all ? "No comparisons for this scenario" : "Select a completed run",
          "",
        ),
      );
    select.replaceChildren(...options);
    if (rows.some((row) => row.id === selected)) select.value = selected;
    select.disabled = !rows.length;
    if (all) {
      comparisons = rows;
      if (rows.length) showStoredBacktest();
      updateBacktestControls();
    }
  } catch (error) {
    if (version === historyVersion)
      element("research-status").textContent = error.message;
  } finally {
    if (
      version === historyVersion &&
      all &&
      comparisons[0]?.state === "running"
    )
      historyTimer = setTimeout(refreshBacktests, 1200);
  }
}

async function runBacktest(event) {
  event.preventDefault();
  const all = comparing();
  const params = new URLSearchParams({
    scenario: element("research-scenario").value,
  });
  const requestOptions = { method: "POST" };
  if (all) {
    requestOptions.headers = { "Content-Type": "application/json" };
    requestOptions.body = JSON.stringify(comparisonParameters.values());
  } else {
    params.set("strategy", element("research-strategy").value);
    for (const [name, value] of new FormData(element("backtest-form")))
      if (name.startsWith("option.") && value !== "") params.append(name, value);
  }
  backtestBusy = true;
  ++historyVersion;
  clearTimeout(historyTimer);
  updateBacktestControls();
  clearReport("Loading local history and replaying the scenario…");
  element("backtest-history").disabled = true;
  try {
    const result = await request(
      (all ? "/api/backtest/all?" : "/api/backtest?") + params,
      requestOptions,
    );
    if (all) {
      comparisons.unshift(result);
      showComparison(result);
    } else {
      selectedReport = result.id;
      renderBacktest(result);
    }
    await refreshBacktests(result.id);
  } catch (error) {
    clearReport(error.message);
    element("research-status").classList.add("error");
  } finally {
    backtestBusy = false;
    updateBacktestControls();
    const history = element("backtest-history");
    history.disabled = !Array.from(history.options).some(
      (option) => option.value,
    );
  }
}

function selectMarket() {
  const product = element("node-product").value;
  const underlying = { options: "BTC_USDT", stock_options: "AAPL" }[product];
  element("node-underlying-label").hidden = !underlying;
  element("node-underlying").value = underlying || "";
  element("node-symbol").placeholder =
    product === "futures"
      ? "All configured perpetuals"
      : "Enter or find a symbol";
  element("node-symbol").value = "";
  element("node-symbols").replaceChildren();
  element("node-message").textContent = "";
}

async function findSymbols(event) {
  event.preventDefault();
  const params = new URLSearchParams({
    product: element("node-product").value,
  });
  const underlying = element("node-underlying").value.trim();
  if (underlying) params.set("underlying", underlying);
  const message = element("node-message");
  const input = element("node-symbol");
  nodeBusy = true;
  renderNode();
  message.textContent = "Loading Gate instruments…";
  element("node-symbols").replaceChildren();
  try {
    const { symbols } = await request(`/api/instruments?${params}`);
    element("node-symbols").replaceChildren(
      ...symbols.map((symbol) => new Option(symbol, symbol)),
    );
    input.value = "";
    message.textContent = symbols.length
      ? `${symbols.length} ${symbols.length === 1 ? "symbol" : "symbols"} found. Type or choose a Gate symbol.`
      : "No matching instruments.";
  } catch (error) {
    message.textContent = error.message;
  } finally {
    nodeBusy = false;
    renderNode();
    input.focus();
  }
}

async function controlNode(action) {
  nodeBusy = true;
  renderNode();
  const message = element("node-message");
  try {
    const params = new URLSearchParams();
    if (action === "start") {
      params.set("product", element("node-product").value);
      const symbol = element("node-symbol").value.trim();
      if (symbol) params.set("symbol", symbol);
    }
    const node = await request(`/api/node/${action}?${params}`, {
      method: "POST",
    });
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
  if (kind === "configuration" || kind === "resumed")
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
  if (kind === "spot_bar" && Array.isArray(payload.fills)) {
    const lines = [];
    for (const book of ["hedge", "spread"]) {
      for (const [asset, quantity] of Object.entries(payload[book] || {})) {
        if (Number(quantity))
          lines.push(`${asset} · ${book} target ${quantity}`);
      }
    }
    for (const fill of payload.fills)
      lines.push(
        `${shadowEventSummary("fill", fill)} · fee ${fill.fee} USDT`,
      );
    for (const item of payload.settlements || [])
      lines.push(
        `${stamp(item.t)} UTC · ${item.symbol} · funding ${item.cash} USDT`,
      );
    if (!lines.length) return payload.reason;
    const details = make("details");
    details.append(make("summary", payload.reason));
    for (const line of lines) details.append(make("div", line));
    return details;
  }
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

function renderPairFeed(strategy) {
  const panel = element("pair-feed");
  const funding = strategy === "btc_eth_funding_differential";
  panel.hidden =
    !funding &&
    strategy !== "btc_eth_option_curvature" &&
    strategy !== "btc_eth_option_depth";
  if (panel.hidden) return;
  const feed = state.snapshot?.pair_feed;
  if (!feed?.last) {
    panel.classList.remove("error");
    panel.textContent = "BTC/ETH feed status unavailable. Check the publisher and TESTSTRATEGY_BTC_ETH_FEED.";
    return;
  }
  const signal = funding ? "funding" : "options";
  const errors = [feed.errors.reference, feed.errors[signal], feed.errors.settlement];
  if (!funding) errors.push(feed.errors.capture, feed.errors.cleanup);
  const last = feed.last[signal];
  const noDelta = strategy === "btc_eth_option_curvature" && feed.depth_only;
  if (noDelta) errors.push("Signed delta unavailable for curvature");
  const parts = [
    `BTC/ETH publisher ${feed.state}`,
    last
      ? `${noDelta ? "Depth only" : "Last signal"} ${stamp(last)} UTC`
      : "No signal published yet",
    `Next settlement ${stamp(feed.next_settlement)} UTC`,
  ];
  if (!funding) {
    parts.push(
      `${feed.rejected} contracts excluded`,
      feed.greek_clock === "ticker_publication"
        ? "Greeks timed by Gate publication"
        : "Native Greek event times",
    );
  }
  panel.classList.toggle("error", feed.state !== "running" || errors.some(Boolean));
  panel.textContent = [...parts, ...errors.filter(Boolean)].join(" · ");
}

function renderShadow() {
  const strategy = element("shadow-strategy");
  renderPairFeed(strategy.value);
  const chosen = element("shadow-runs").value;
  const runs = state.snapshot?.shadows;
  const live = runs?.[strategy.value];
  const active = shadowActive(live);
  const resume =
    !active &&
    chosen &&
    state.shadowRuns[0]?.id === chosen &&
    state.shadowRuns[0].state === "interrupted";
  const locked = shadowBusy || Boolean(active);
  const fields = element("shadow-parameters");
  fields.hidden = Boolean(active || resume) || !fields.elements.length;
  element("shadow-start").hidden = Boolean(active || resume);
  element("shadow-resume").hidden = !resume;
  element("shadow-resume").disabled = locked || !catalogReady;
  element("shadow-runs").disabled = shadowBusy;
  element("shadow-stop").hidden = !active;
  element("shadow-stop").textContent = active ? "Stop shadow" : "Stop";
  strategy.disabled = shadowBusy;
  element("shadow-start").disabled = locked || !strategy.value || !catalogReady;
  element("shadow-stop").disabled =
    shadowBusy || !active || Boolean(chosen && chosen !== live?.id);
  fields.disabled = locked || Boolean(resume);
  if (active && live.options) {
    for (const input of fields.elements) {
      const key = input.name.slice("option.".length);
      // Keep the next run's starting equity independent of the active account
      if (key === "capital_usdt" || sharedRunKeys.has(key)) continue;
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
  const spot = Object.entries(run?.spot_market || {});
  element("shadow-spot").hidden = !spot.length;
  if (spot.length) {
    element("shadow-spot-time").textContent =
      `4h candles ending ${stamp(run.close_t)} UTC · ${spot.length} pairs`;
    element("shadow-spot-rows").replaceChildren(
      ...spot.map(([symbol, bar]) =>
        rowValues(make("tr"), [
          [symbol],
          [String(bar.spot)],
          [String(bar.perpetual)],
          [format(bar.turnover)],
        ]),
      ),
    );
  }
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
      ...(spot.length && active && run === live
        ? [
            ["Next hedge reset", `${stamp(run.next_hedge)} UTC`],
            ["Next spread reset", `${stamp(run.next_spread)} UTC`],
          ]
        : []),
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
  if (action === "resume") params.set("run_id", element("shadow-runs").value);
  if (action === "start") {
    for (const [name, value] of new FormData(element("shadow-form"))) {
      if (name.startsWith("option.") && value !== "") params.append(name, value);
    }
  }
  shadowError = "";
  shadowBusy = true;
  renderShadow();
  const status = element("shadow-status");
  status.textContent = {
    start: "Starting shadow…",
    resume: "Restoring the recorded account and settings…",
    stop: "Stopping shadow…",
  }[action];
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
    if (comparing()) await refreshBacktests();
    else if (result.state === "stopped")
      element("research-status").textContent = "Backtest stopped.";
  } catch (error) {
    element("research-status").textContent = error.message;
  }
});
element("backtest-history").addEventListener("change", showStoredBacktest);
element("comparison-strategy").addEventListener("change", (event) =>
  chooseResult(event.target.value),
);
element("shadow-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!element("shadow-start").hidden) controlShadow("start");
});
element("shadow-resume").addEventListener("click", () => controlShadow("resume"));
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
  const strategy = element("research-strategy");
  const scenarios = element("research-scenario");
  const native = comparing()
    ? !strategy.querySelector('option[data-version="1"]:enabled')
    : strategy.selectedOptions[0]?.dataset.version === "2";
  for (const option of scenarios.querySelectorAll("[data-native-only]")) {
    option.hidden = option.disabled = !native;
  }
  if (!scenarios.selectedOptions.length || scenarios.selectedOptions[0].disabled)
    scenarios.value = scenarios.querySelector("option:enabled").value;
  const choice = scenarios.selectedOptions[0];
  element("research-window").textContent =
    stamp(choice.dataset.start) +
    " – " +
    stamp(choice.dataset.end) +
    " UTC · End exclusive";
}
function updateBacktestControls() {
  const strategy = element("research-strategy");
  const worker = state.snapshot?.backtest_worker;
  const runningBatch = comparisons[0]?.state === "running";
  const active =
    ["starting", "running", "stopping"].includes(worker?.state) || runningBatch;
  const locked = backtestBusy || runningBatch || Boolean(worker?.batch_id);
  strategy.disabled = locked || !backtestCount;
  element("research-scenario").disabled = locked;
  element("research-parameters").disabled = locked;
  const run = element("run-backtest");
  run.disabled =
    !backtestCount ||
    strategy.selectedOptions[0]?.disabled ||
    !catalogReady ||
    backtestBusy ||
    active;
  run.textContent = comparing()
    ? backtestCount
      ? "Run all " + backtestCount
      : "Run all"
    : "Run backtest";
  element("stop-backtest").disabled =
    !active ||
    worker?.state === "stopping" ||
    (!runningBatch && !worker?.batch_id && worker?.strategy !== strategy.value);
}

function resetBacktests() {
  displayedBatch = null;
  comparisons = [];
  element("comparison").hidden = true;
  element("backtest-history").replaceChildren();
  const all = comparing();
  element("history-title").textContent = all
    ? "Strategy comparison"
    : "Completed runs";
  element("history-label").textContent = all
    ? "Saved comparisons"
    : "Saved backtests";
  element("comparison-progress").textContent = all
    ? "Shared settings apply to compatible strategies. Individual settings take priority."
    : "Results for this strategy and scenario.";
  clearReport(
    !backtestCount
      ? "Import or validate a strategy with backtest support in Strategies."
      : all
        ? "Run all strategies to compare results, then select one for details."
        : "Choose the settings and scenario for this backtest.",
  );
  updateBacktestControls();
  if (state.view === "research") refreshBacktests();
}
element("research-strategy").addEventListener("change", () => {
  updateScenario();
  buildParameters("research");
  resetBacktests();
});
element("research-scenario").addEventListener("change", () => {
  updateScenario();
  resetBacktests();
});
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
element("node-product").addEventListener("change", selectMarket);
element("node-underlying").addEventListener("input", () => {
  element("node-symbol").value = "";
  element("node-symbols").replaceChildren();
});
element("node-market").addEventListener("submit", findSymbols);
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

function parameterField(parent, name, spec, optional = false) {
  const label = make("label", spec.label);
  const choices = spec.kind === "boolean" ? ["true", "false"] : spec.choices;
  const input = make(choices.length ? "select" : "input");
  if (choices.length) {
    if (optional) input.add(new Option("Strategy default", ""));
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
  input.name = name;
  input.required = !optional && spec.default != null;
  if (!optional) input.value = spec.default ?? "";
  if (spec.default == null) input.placeholder = "Contract rate";
  label.append(input);
  parent.append(label);
  return input;
}

function parameterFallback(input, text) {
  if (input.options) input.options[0].text = text;
  else input.placeholder = text;
}

function strategyParameters(pkg, id, backtest) {
  const specs = (backtest && pkg?.backtest_parameters) || pkg?.parameters || {};
  const defaults = pkg?.variant_defaults?.[id];
  if (!defaults) return specs;
  const fields = { ...specs };
  for (const [key, value] of Object.entries(defaults)) {
    if (Object.hasOwn(specs, key)) fields[key] = { ...specs[key], default: value };
  }
  return fields;
}

function defaultSummary(specs) {
  const values = Object.entries(specs).map(([key, spec]) => {
    const value = spec.default;
    if (key === "decision_interval") return "Decision interval " + value;
    if (key === "max_drawdown_pct")
      return Number(value) === 0 ? "Drawdown stop off" : value + "% drawdown stop";
    if (key === "trading_fee_bp")
      return value == null ? "Contract taker fee" : value + " bp fee per side";
    if (key === "slippage_bp") return value + " bp half-spread";
    if (key === "capital_usdt") return value + " USDT";
    if (key === "backtest_window")
      return value === "all" ? "Full backtest window" : "Backtest window " + value;
    return spec.label + " " + (value ?? "(optional)");
  });
  return values.length ? "Defaults · " + values.join(" · ") : "";
}

function buildComparisonParameters() {
  const container = make("div", null, "comparison-parameters");
  const main = make("div", null, "parameter-grid");
  const more = make("details");
  const extra = make("div", null, "parameter-grid");
  more.append(make("summary", "More shared settings"), extra);
  const individual = make("details");
  const summary = make("summary");
  individual.append(
    summary,
    make("p", "Blank fields use the shared value or the strategy’s default."),
  );
  const hint = make("p");
  hint.setAttribute("role", "status");
  const primary = [
    "max_drawdown_pct",
    "decision_interval",
    "capital_usdt",
    "trading_fee_bp",
    "slippage_bp",
    "switch_cost_bp",
  ];
  const groups = new Map();
  const variants = [];

  for (const pkg of state.packages) {
    if (!pkg.loaded || !pkg.validated || !pkg.backtest) continue;
    for (const [id, name] of Object.entries(pkg.variants)) {
      const specs = strategyParameters(pkg, id, true);
      const row = make("details", null, "variant-parameters");
      const heading = make("summary", name);
      const note = make("span");
      const inputs = make("div", null, "parameter-grid");
      heading.append(note);
      row.append(heading, make("p", defaultSummary(specs)), inputs);
      const controls = [];
      for (const [key, spec] of Object.entries(specs)) {
        // A budget per strategy and a weight per contract can use the same key.
        // Share only equivalent fields, retaining each variant's valid interval list.
        const label =
          key === "switch_cost_bp" ? "One-way cost (bp)" : spec.label;
        const groupKey = JSON.stringify([
          key,
          label,
          spec.kind,
          spec.minimum,
          spec.maximum,
          spec.step,
          key === "decision_interval" ? null : spec.choices,
        ]);
        if (!groups.has(groupKey))
          groups.set(groupKey, { key, spec: { ...spec, label }, members: [] });
        const group = groups.get(groupKey);
        const input = parameterField(
          inputs,
          "override." + id + "." + key,
          spec,
          true,
        );
        controls.push({ key, spec, group, input, fields: {} });
        group.members.push(spec);
      }
      if (controls.length) individual.append(row);
      variants.push({ id, controls, note });
    }
  }

  const ordered = [...groups.values()].sort(
    (a, b) =>
      (primary.includes(a.key) ? primary.indexOf(a.key) : primary.length) -
      (primary.includes(b.key) ? primary.indexOf(b.key) : primary.length),
  );
  for (const group of ordered) {
    const { key, spec, members } = group;
    const common = primary.includes(key);
    if (!common && members.length === 1 && variants.length > 1) continue;
    if (members.length < variants.length)
      spec.label += " · " + members.length + "/" + variants.length;
    if (key === "decision_interval")
      spec.choices = [...new Set(members.flatMap((m) => m.choices))];
    const input = parameterField(
      common ? main : extra,
      "option." + key,
      spec,
      true,
    );
    group.input = input;
    const defaults = new Set(members.map((m) => m.default));
    parameterFallback(
      input,
      defaults.size > 1
        ? "Strategy defaults"
        : "Default · " + (spec.default ?? "contract rate"),
    );
    if (key === "decision_interval" && input.options) {
      for (const option of input.options) {
        if (!option.value) continue;
        const count = members.filter((m) =>
          m.choices.includes(option.value),
        ).length;
        option.text = option.value + " · " + count + "/" + variants.length;
      }
    }
  }

  function values() {
    const options = Object.create(null);
    let custom = 0,
      unsupported = 0;
    for (const { id, controls, note } of variants) {
      const resolved = Object.create(null);
      let edited = false;
      for (const control of controls) {
        const { key, spec, group, input } = control;
        let shared = group.input?.value;
        if (shared && spec.choices.length && !spec.choices.includes(shared)) {
          if (!input.value) unsupported++;
          shared = "";
        }
        const inherited = shared || spec.default;
        parameterFallback(input, "Use " + (inherited ?? "contract rate"));
        const value = input.value || inherited;
        if (value != null) resolved[key] = value;
        control.value = value ?? "";
        for (const field of Object.values(control.fields)) {
          if (field.isConnected && field.value !== control.value)
            field.value = control.value;
        }
        if (input.value) edited = true;
      }
      options[id] = resolved;
      if (edited) custom++;
      note.textContent = [runSettings(resolved), edited ? "Customized" : ""]
        .filter(Boolean)
        .join(" · ");
    }
    summary.textContent =
      "Individual strategy settings" +
      (custom ? " · " + custom + " customized" : "");
    hint.textContent = unsupported
      ? unsupported +
        (unsupported === 1 ? " strategy keeps its" : " strategies keep their") +
        " default interval. Review individual settings below."
      : "Leave fields blank to keep each strategy’s defaults.";
    return options;
  }
  const reset = actionButton("Reset settings", () => {
    for (const input of container.querySelectorAll("input,select"))
      input.value = "";
    values();
  });
  const footer = make("div", null, "parameter-footer");
  footer.append(hint, reset);
  if (groups.size) {
    container.append(main, footer);
    if (extra.childElementCount) container.append(more);
    container.append(individual);
    container.addEventListener("input", values);
    container.addEventListener(
      "invalid",
      (event) => {
        for (
          let parent = event.target.parentNode;
          parent !== container;
          parent = parent.parentNode
        )
          if (parent.tagName === "DETAILS") parent.open = true;
      },
      true,
    );
    values();
  }
  // Use the comparison override as the single draft for this strategy ID.
  // Switching views never reads settings back from an active account.
  function bind(view, id, key, field) {
    if (!sharedRunKeys.has(key)) return;
    const variant = variants.find((row) => row.id === id);
    const control = variant?.controls.find((entry) => entry.key === key);
    if (!control) return;
    control.fields[view] = field;
    field.value = control.value;
    field.addEventListener("input", () => {
      if (!field.validity.valid) return;
      control.input.value = field.value;
      values();
    });
  }
  return { container, values, bind };
}

function buildParameters(view) {
  const strategy = element(view + "-strategy").value;
  const fields = element(view + "-parameters");
  const all = view === "research" && comparing();
  fields.replaceChildren(
    make("legend", all ? "Shared settings" : "Parameters"),
  );
  if (catalogReady) comparisonParameters ??= buildComparisonParameters();
  if (all) {
    if (comparisonParameters) fields.append(comparisonParameters.container);
  } else {
    const owner = state.packages.find(
      (p) => p.loaded && Object.hasOwn(p.variants, strategy),
    );
    const specs = strategyParameters(owner, strategy, view === "research");
    for (const [key, spec] of Object.entries(specs)) {
      const field = parameterField(fields, "option." + key, spec);
      comparisonParameters?.bind(view, strategy, key, field);
    }
    if (Object.keys(specs).length)
      fields.append(make("p", defaultSummary(specs), "cost-note"));
  }
  if (
    view === "research" &&
    fields.querySelector('[name="option.trading_fee_bp"]')
  ) {
    const note = make("p", null, "cost-note");
    note.textContent =
      "1 bp = 0.01%. Fees default to each contract’s taker rate. Enter 0 for no commission. " +
      "The half-spread raises buy prices and lowers sell prices, rounded outward to a tick. " +
      "Funding applies only to positions held at settlement.";
    if (fields.querySelector('[name$=".backtest_window"]'))
      note.textContent +=
        " Shorter active windows keep earlier days in cash and include them in annualized results.";
    fields.append(note);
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
            state.snapshot?.backtest_worker?.strategy === key ||
            state.snapshot?.backtest_worker?.running?.includes(key) ||
            state.snapshot?.backtest_worker?.queued?.includes(key)),
      );
    entry.querySelector(".upload-busy").hidden = !busy;
    for (const button of entry.querySelectorAll(".edit-upload"))
      button.disabled = managingPackage || busy;
  }
}

function strategyModes(item) {
  if (!item.shadow) return "Backtest only";
  return item.backtest ? "Backtest · Shadow" : "Shadow only";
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
      const summary = defaultSummary(strategyParameters(item, key, item.backtest));
      if (summary) name.append(make("small", summary));
      row.append(name);
      if (item.loaded) {
        const links = make("div", null, "actions");
        if (item.backtest)
          links.append(
            actionButton("Backtest", () => openVariant("research", key)),
          );
        if (item.shadow) {
          const shadow = actionButton(
            shadowActive(state.snapshot?.shadows?.[key]) ? "View run" : "Shadow",
            () => openVariant("shadow", key),
            true,
          );
          shadow.dataset.shadow = key;
          links.append(shadow);
        }
        row.append(links);
      } else {
        row.append(make("span", strategyModes(item), "tag"));
      }
      entry.append(row);
    }
    list.append(entry);
  }
  updateUploadActions();
}

let managingPackage = false;
let uploadTarget = null;

function scriptError(file) {
  if (!/^[A-Za-z][A-Za-z0-9_-]{0,63}\.py$/.test(file.name))
    return "Choose a .py file starting with a letter. Use up to 64 letters, digits, underscores or hyphens before the extension.";
  if (!file.size || file.size > 1024 * 1024)
    return "Choose a nonempty script up to 1 MiB.";
  return "";
}

function prepareBatch(files) {
  // Match upload_name() so neither spelling of a duplicate wins by file order.
  const ids = files.map(({ name }) =>
    name.endsWith(".py") ? name.slice(0, -3).toLowerCase().replaceAll("-", "_") : null,
  );
  const counts = new Map();
  for (const id of ids) counts.set(id, (counts.get(id) || 0) + 1);
  const saved = new Set(state.packages.map((item) => item.id));
  const list = element("upload-files");
  list.replaceChildren();
  const ready = [];
  files.forEach((file, index) => {
    const id = ids[index];
    let error = scriptError(file);
    if (!error && counts.get(id) > 1) error = "Duplicate name in selection";
    if (!error && saved.has(id)) error = "Already in the library";
    const row = make("li");
    const result = make("span", error || "Ready", error ? "down" : "");
    row.append(make("code", file.name), result);
    list.append(row);
    if (!error) ready.push({ file, result });
  });
  list.scrollTop = 0;
  return ready;
}

function postPackage(id, action, file, replace = false) {
  const path =
    action === "upload"
      ? "/api/strategies/upload"
      : "/api/strategies/" + encodeURIComponent(id) + "/" + action;
  const headers = {};
  const params = new URLSearchParams();
  if (file || action === "delete")
    headers["X-Strategy-Upload-Code"] = element("upload-code").value.trim();
  if (action === "replace" || action === "delete")
    headers["If-Match"] = '"' + uploadTarget.revision + '"';
  if (file) {
    headers["Content-Type"] = "application/octet-stream";
    params.set("filename", file.name);
    if (action === "upload" && replace) {
      const saved = state.packages.find((p) => p.source === file.name);
      if (saved.revision) headers["If-Match"] = '"' + saved.revision + '"';
      params.set("replace", "true");
    }
  }
  return request(file ? path + "?" + params : path, {
    method: "POST",
    headers,
    body: file,
  });
}

async function uploadBatch(files, status) {
  const ready = prepareBatch(files);
  let imported = 0;
  let denied = false;
  for (const [index, { file, result }] of ready.entries()) {
    if (denied) {
      result.textContent = "Not attempted";
      continue;
    }
    status.textContent = `Checking ${index + 1} of ${ready.length} · ${file.name}`;
    result.textContent = "Checking…";
    try {
      state.packages = await postPackage(null, "upload", file);
      result.textContent = "Imported";
      result.className = "up";
      imported++;
    } catch (error) {
      result.textContent = error.message;
      result.className = "down";
      denied = error.status === 403;
    }
  }
  const summary = `Imported ${imported} of ${files.length} scripts.`;
  status.textContent = summary;
  status.classList.toggle("down", imported !== files.length);
  if (!imported) return;
  element("upload-code").value = "";
  if (imported === files.length) {
    sessionStorage.setItem("strategy-message", summary);
    location.reload();
    return;
  }
  // Keep individual failures visible until the operator closes the dialog.
  element("import-title").textContent = "Import results";
  element("upload-warning").hidden = true;
  element("strategy-upload-form").hidden = true;
  element("strategy-import-form").hidden = true;
  element("finish-upload").hidden = false;
}

async function managePackage(id, action, files = []) {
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
    if (action === "upload" && files.length > 1) {
      await uploadBatch(files, status);
      return;
    }
    state.packages = await postPackage(
      id,
      action,
      files[0],
      element("confirm-replace").checked,
    );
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
    status.textContent = item.name + " passed validation. " + strategyModes(item) + ".";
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
    if (!element("finish-upload").hidden) element("finish-upload").focus();
  }
}

function openImport(item = null, action = "upload") {
  uploadTarget = item;
  const remove = action === "delete";
  const replace = action === "replace";
  const form = element("strategy-upload-form");
  form.reset();
  form.hidden = false;
  form.dataset.action = action;
  element("finish-upload").hidden = true;
  element("upload-files").hidden = true;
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
  element("strategy-file").multiple = !item;
  element("script-label").textContent = replace
    ? "Python strategy file"
    : "Select one or more Python strategy files";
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
  element("import-status").classList.remove("down");
  element("strategy-imports").showModal();
}
for (const id of ["first-upload", "open-import"])
  element(id).addEventListener("click", () => openImport());
for (const id of ["cancel-upload", "close-import", "finish-upload"])
  element(id).addEventListener("click", () =>
    element("strategy-imports").close(),
  );
element("strategy-imports").addEventListener("cancel", (event) => {
  if (managingPackage) event.preventDefault();
});
element("strategy-imports").addEventListener("close", () => {
  element("strategy-upload-form").reset();
  uploadTarget = null;
  if (!element("finish-upload").hidden) location.reload();
});
element("strategy-file").addEventListener("change", (event) => {
  const files = Array.from(event.target.files);
  const [file] = files;
  const batch = files.length > 1;
  const existing =
    !uploadTarget &&
    !batch &&
    state.packages.find((p) => p.source === file?.name);
  const replace = Boolean(
    uploadTarget || (existing?.uploaded && !existing.loaded),
  );
  element("confirm-replace").checked = false;
  element("confirm-replace").required = replace;
  element("replace-upload").hidden = !replace;
  const submit = element("strategy-upload");
  const status = element("import-status");
  element("upload-files").hidden = !batch;
  if (batch) {
    const count = prepareBatch(files).length;
    status.textContent = `${count} of ${files.length} scripts ready to import.`;
    status.classList.toggle("down", !count);
    submit.disabled = !count;
    submit.textContent = count
      ? `Validate and import ${count}`
      : "Validate and import";
    return;
  }
  let error = file ? scriptError(file) : "";
  if (!error && existing && !existing.uploaded)
    error = "That file belongs to a repository. Choose a different name.";
  else if (!error && existing?.loaded)
    error = "Choose Replace on this strategy in the library.";
  submit.textContent = uploadTarget
    ? "Validate and replace"
    : "Validate and import";
  submit.disabled = Boolean(error);
  status.classList.toggle("down", Boolean(error));
  status.textContent = error;
});
element("strategy-upload-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const files = Array.from(element("strategy-file").files);
  const action = event.currentTarget.dataset.action;
  if (action === "delete" || files.length)
    managePackage(uploadTarget?.id ?? files[0].name, action, files);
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
    const strategy = element("research-strategy");
    let count = 0;
    for (const option of strategy.querySelectorAll("option[data-package]")) {
      const item = state.packages.find((p) => p.id === option.dataset.package);
      option.disabled = !item?.loaded || !item.validated || !item.backtest;
      if (!option.disabled) count++;
    }
    backtestCount = count;
    strategy.options[0].text = "All strategies (" + count + ")";
    const worker = state.snapshot?.backtest_worker;
    if (worker?.batch_id) {
      element("research-scenario").value = worker.scenario;
      updateScenario();
    }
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
