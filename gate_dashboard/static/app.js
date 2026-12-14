"use strict";

const element = (id) => document.getElementById(id);
const watchlist = ["BTC_USDT", "ETH_USDT", "SOL_USDT", "XRP_USDT"];
const views = {
  markets: "Markets",
  research: "Backtest",
  shadow: "Shadow",
  basis: "Stablecoin basis",
  connection: "Node & testnet",
};
const state = {
  view: "markets",
  symbol: "BTC_USDT",
  interval: "15m",
  markets: new Map(),
  history: null,
  result: null,
  stream: false,
};
let historyRequest;
let nodeBusy = false;
let testNodeBusy = false;
let testAccountBusy = false;
let testAccountFinalRefresh = false;
let testHistoryBusy = false;
let shadowBusy = false;
let shadowJournal = { id: null, after: 0, busy: false };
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

function metric(label, value, foot, ticker = null) {
  const node = make(ticker ? "button" : "div", null, "metric");
  const head = make("span", null, "metric-head");
  if (ticker) {
    const coin = ticker.split("_")[0];
    head.append(
      make(
        "span",
        { BTC: "₿", ETH: "Ξ", SOL: "≋", XRP: "X" }[coin],
        `coin ${coin.toLowerCase()}`,
      ),
    );
    node.type = "button";
    node.dataset.symbol = ticker;
    node.setAttribute("aria-pressed", String(ticker === state.symbol));
  }
  head.append(make("span", label, "metric-label"));
  node.append(
    head,
    make("strong", value, "metric-value"),
    make("span", foot, "metric-foot"),
  );
  return node;
}

const cardNodes = new Map();
function renderMarkets() {
  for (const symbol of watchlist) {
    let card = cardNodes.get(symbol);
    if (!card) {
      card = metric(
        symbol.replace("_", " / "),
        "—",
        "Waiting for data",
        symbol,
      );
      card.addEventListener("click", () => selectMarket(symbol));
      cardNodes.set(symbol, card);
      element("market-cards").append(card);
    }
    const market = state.markets.get(symbol) || {};
    if (market.received_at)
      card.dataset.receivedAt = String(market.received_at);
    card.setAttribute("aria-pressed", String(symbol === state.symbol));
    card.querySelector(".metric-value").textContent = price(market.last);
    const foot = card.querySelector(".metric-foot");
    foot.className = `metric-foot ${tone(market.change)}`;
    foot.textContent =
      market.change == null
        ? "Waiting for data"
        : `${signed(market.change, "%")} 24h`;
  }
  const table = element("market-table");
  for (const market of state.markets.values()) {
    let row = document.getElementById(`row-${market.symbol}`);
    let button = row?.querySelector("button");
    if (!row) {
      row = make("tr");
      row.id = `row-${market.symbol}`;
      button = make("button", market.symbol.replace("_", " / "), "symbol-pick");
      button.addEventListener("click", () => selectMarket(market.symbol));
      table.append(row);
    }
    // Preserve the existing button and focus while updating the numeric cells.
    if (!row.cells.length)
      rowValues(row, [[button], ["—"], ["—"], ["—"], ["—"], ["—"]]);
    row.cells[1].textContent = price(market.last);
    row.cells[2].textContent = signed(market.change, "%");
    row.cells[2].className = tone(market.change);
    row.cells[3].textContent = price(market.mark);
    row.cells[4].textContent = rate(market.funding);
    const feed = make("span", null, "feed");
    feed.append(
      make("i", null, `dot ${market.stale ? "" : "online"}`),
      document.createTextNode(market.stale ? "Stale" : "Live"),
    );
    row.cells[5].replaceChildren(feed);
  }
  const market = state.markets.get(state.symbol) || {};
  element("market-title").textContent = state.symbol.replace("_", " / ");
  element("details-symbol").textContent = state.symbol;
  element("market-price").textContent = price(market.last);
  const change = element("market-change");
  change.textContent =
    market.change == null ? "" : ` · ${signed(market.change, "%")} 24h`;
  change.className = tone(market.change);
  element("chart-time").textContent = market.ticker_at
    ? `${market.stale ? "Stale · " : ""}${stamp(market.ticker_at / 1000)} UTC`
    : "Waiting for market data";
  detailRows("contract-details", [
    ["Mark price", price(market.mark)],
    ["Index price", price(market.index)],
    [
      "Best bid / ask",
      !market.quote_stale && market.bid && market.ask
        ? `${price(market.bid)} / ${price(market.ask)}`
        : "—",
    ],
    ["Current funding", rate(market.funding)],
    ["1h RSI trend", trendLabel(state.history?.trend_rsi)],
    ["24h quote volume", format(market.volume, 0)],
    [
      "Quote source",
      !market.quote_stale && market.quote_source && market.bid
        ? market.quote_source
        : "Unavailable",
    ],
  ]);
}

function renderBasis() {
  const { fx, as_of: asOf, basis = [] } = state.snapshot || {};
  element("fx-label").textContent =
    `USD1 / USDT ${fx && asOf - fx.at <= 15000 ? format(fx.last, 5) : "—"}`;
  element("basis-table").replaceChildren(
    ...basis.map((item) =>
      rowValues(make("tr"), [
        [item.asset],
        [signed(item.last_gap, " bp"), tone(item.last_gap)],
        [signed(item.sell_usd1, " bp"), tone(item.sell_usd1)],
        [signed(item.buy_usd1, " bp"), tone(item.buy_usd1)],
      ]),
    ),
  );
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
  element("stop-backtest").disabled = !["starting", "running"].includes(
    data.backtest_worker?.state,
  );
  state.markets = new Map(
    data.markets.map((market) => [market.symbol, market]),
  );
  const ready = state.stream && data.markets.some((market) => !market.stale);
  element("top-state").textContent = ready
    ? "Gate feed live"
    : state.stream
      ? "Gate data unavailable"
      : "Reconnecting to Gate";
  element("rail-state").textContent = ready ? "Connected" : "Waiting for data";
  for (const id of ["top-dot", "rail-dot"])
    element(id).classList.toggle("online", ready);
  renderMarkets();
  if (state.view === "basis") renderBasis();
  if (state.view === "shadow") renderShadow();
  if (state.view === "connection") {
    renderNode();
    if (!historyWasAvailable && data.testnet_history_available)
      refreshTestHistory();
    if (testWasActive && !testWorkerActive(data.test_node))
      account({ background: true, final: true });
  }
}

function selectMarket(symbol) {
  if (state.symbol === symbol) return;
  state.symbol = symbol;
  if (watchlist.includes(symbol)) element("research-symbol").value = symbol;
  renderMarkets();
  loadHistory();
}

async function loadHistory(showLoading = true) {
  historyRequest?.abort();
  const controller = new AbortController();
  historyRequest = controller;
  const message = element("chart-message");
  if (showLoading) {
    state.history = null;
    drawCharts();
    message.textContent = "Loading Gate candles…";
    message.hidden = false;
  }
  const params = new URLSearchParams({
    symbol: state.symbol,
    interval: state.interval,
  });
  try {
    const result = await request(`/api/history?${params}`, {
      signal: controller.signal,
    });
    if (controller.signal.aborted) return;
    state.history = result;
    renderMarkets();
    message.hidden = result.candles.length > 0;
    if (!message.hidden) message.textContent = "No closed candles returned.";
    element("funding-list").replaceChildren(
      ...result.funding.slice(0, 3).map((item) => {
        const line = make("div", null, "funding-line");
        line.append(
          make("span", stamp(item.t)),
          make("span", rate(item.r), tone(item.r)),
        );
        return line;
      }),
    );
    if (!result.funding.length)
      element("funding-list").textContent = "No funding records.";
    drawCharts();
  } catch (error) {
    if (error.name === "AbortError" || controller.signal.aborted) return;
    message.textContent = error.message;
    message.hidden = false;
    if (showLoading)
      element("funding-list").textContent = "Funding history unavailable.";
  }
}

function trendLabel(value) {
  if (value == null) return "—";
  const bias =
    Number(value) >= 55 ? "Long" : Number(value) <= 45 ? "Short" : "Neutral";
  return `${format(value, 1)} · ${bias}`;
}

function chart(
  id,
  values,
  { candles = false, floor, ceiling, field = "c", thresholds = [] } = {},
) {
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
  if (data.length < 2) return;
  const lows = data.map((item) => Number(candles ? item.l : item[field]));
  const highs = data.map((item) => Number(candles ? item.h : item[field]));
  const min = Math.min(...lows),
    max = Math.max(...highs);
  const padding = Math.max((max - min) * 0.11, Math.abs(min) * 0.0001, 0.00001);
  const low = floor ?? min - padding,
    high = ceiling ?? max + padding;
  const top = 10,
    left = 10,
    bottom = height - 23,
    right = width - (thresholds.length ? 27 : 59);
  const x = (i) => left + ((i + 0.5) * (right - left)) / data.length;
  const y = (value) =>
    bottom - ((Number(value) - low) * (bottom - top)) / (high - low);
  ctx.font = "10px ui-monospace, monospace";
  ctx.fillStyle = "#95a39c";
  for (let i = 0; i < 5; i++) {
    const value = low + ((high - low) * i) / 4;
    ctx.strokeStyle = "#293134";
    ctx.beginPath();
    ctx.moveTo(left, y(value));
    ctx.lineTo(right, y(value));
    ctx.stroke();
    ctx.fillText(price(value), right + 5, y(value) + 4);
  }
  for (const threshold of thresholds) {
    ctx.strokeStyle = "#71845c";
    ctx.setLineDash([4, 5]);
    ctx.beginPath();
    ctx.moveTo(left, y(threshold));
    ctx.lineTo(right, y(threshold));
    ctx.stroke();
    ctx.setLineDash([]);
  }
  if (candles) {
    const bodyWidth = Math.max(1.2, ((right - left) / data.length) * 0.62);
    data.forEach((item, i) => {
      const color = Number(item.c) >= Number(item.o) ? "#ace681" : "#ed8790";
      ctx.strokeStyle = ctx.fillStyle = color;
      ctx.beginPath();
      ctx.moveTo(x(i), y(item.h));
      ctx.lineTo(x(i), y(item.l));
      ctx.stroke();
      ctx.fillRect(
        x(i) - bodyWidth / 2,
        Math.min(y(item.o), y(item.c)),
        bodyWidth,
        Math.max(1.2, Math.abs(y(item.o) - y(item.c))),
      );
    });
  } else {
    ctx.beginPath();
    data.forEach((item, i) =>
      i ? ctx.lineTo(x(i), y(item[field])) : ctx.moveTo(x(i), y(item[field])),
    );
    ctx.strokeStyle = "#bde980";
    ctx.lineWidth = 1.7;
    ctx.stroke();
    ctx.lineTo(x(data.length - 1), bottom);
    ctx.lineTo(x(0), bottom);
    ctx.closePath();
    const gradient = ctx.createLinearGradient(0, top, 0, bottom);
    gradient.addColorStop(0, "#bde98035");
    gradient.addColorStop(1, "#bde98005");
    ctx.fillStyle = gradient;
    ctx.fill();
  }
  ctx.fillStyle = "#95a39c";
  const count = width < 420 ? 3 : 5;
  for (let j = 0; j < count; j++) {
    const i = Math.round((j * (data.length - 1)) / (count - 1));
    const date = new Date(Number(data[i].t) * 1000);
    const label = `${String(date.getUTCDate()).padStart(2, "0")}/${String(date.getUTCMonth() + 1).padStart(2, "0")} ${String(date.getUTCHours()).padStart(2, "0")}:${String(date.getUTCMinutes()).padStart(2, "0")}`;
    ctx.fillText(
      label,
      Math.min(right - 38, Math.max(left, x(i) - 30)),
      height - 6,
    );
  }
}

function drawCharts() {
  chart("market-chart", state.history?.candles || [], { candles: true });
  if (state.result) {
    chart("equity-chart", state.result.curve);
    chart("rsi-chart", state.result.curve, {
      field: "rsi",
      floor: 0,
      ceiling: 100,
      thresholds: [45, 55],
    });
  }
}

function renderBacktest(result) {
  const status = element("research-status");
  status.classList.remove("error");
  const portfolio = Boolean(result.strategy);
  state.result = result;
  element("research-results").hidden = false;
  status.textContent = `${result.symbol} · ${stamp(result.start)} to ${stamp(result.end)} UTC · Simulated fills`;
  const pnl = metric(
    "Net P&L",
    signed(result.net, " USDT"),
    `${format(result.commission)} USDT in fees`,
  );
  pnl
    .querySelector(".metric-value")
    .classList.add(tone(result.net) || "result-empty");
  element("result-cards").replaceChildren(
    pnl,
    metric(
      "Closed trades",
      format(result.trade_count, 0),
      `${result.wins} profitable`,
    ),
    metric(
      "Max drawdown",
      `${format(Number(result.drawdown) * 100)}%`,
      "Marked equity",
    ),
    metric(
      "Funding",
      signed(result.funding, " USDT"),
      portfolio
        ? `${result.missing_frames} missing market frames`
        : `${result.shock_blocks} entries blocked by shock filter`,
    ),
  );
  const trend = Number(result.trend_rsi);
  const details = element("trend-details");
  element("rsi-chart").parentElement.hidden = portfolio;
  element("research-detail-title").textContent = portfolio
    ? "Portfolio attribution"
    : "Trend protection";
  element("research-detail-subtitle").textContent = portfolio
    ? "Net P&L by contract · USDT"
    : "Closed one-hour candles";
  if (portfolio) {
    details.replaceChildren(
      ...Object.entries(result.instruments).map(([symbol, costs]) =>
        make("p", `${symbol} · ${signed(costs.net, " USDT")}`, tone(costs.net)),
      ),
    );
    details.append(
      make("p", `Higher slippage case · ${signed(result.stress_net, " USDT")}`),
    );
    if (result.holdout)
      details.append(
        make("p", `Last 30 days · ${signed(result.holdout.net, " USDT")}`),
      );
    details.append(
      make(
        "p",
        "Next-bar taker fills with fixed slippage. Published fee schedule and settled funding.",
      ),
    );
  } else
    details.replaceChildren(
      make("strong", format(result.trend_rsi, 1)),
      make(
        "p",
        trend >= 55
          ? "Long bias"
          : trend <= 45
            ? "Short bias"
            : "Neutral · no new entries",
      ),
    );
  const trades = result.trades
    .slice()
    .reverse()
    .map((trade) =>
      rowValues(make("tr"), [
        [stamp(trade.closed)],
        [trade.symbol || result.symbol],
        [trade.side, trade.side === "Long" ? "up" : "down"],
        [trade.reason],
        [format(trade.fee)],
        [signed(trade.funding)],
        [signed(trade.net), tone(trade.net)],
      ]),
    );
  if (!trades.length) {
    const empty = make(
      "td",
      "No qualifying trades in the selected window.",
      "result-empty",
    );
    empty.colSpan = 7;
    const row = make("tr");
    row.append(empty);
    trades.push(row);
  }
  element("trade-table").replaceChildren(...trades);
  drawCharts();
}

async function refreshBacktests() {
  try {
    const rows = await request("/api/backtest");
    const select = element("backtest-history");
    const selected = select.value;
    const placeholder = make("option", "Select a completed run");
    placeholder.value = "";
    select.replaceChildren(
      placeholder,
      ...rows.map((row) => {
        const option = make(
          "option",
          `${row.symbol} · ${stamp(row.end)} UTC · ${signed(row.net, " USDT")}`,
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
    if (select.value === id) renderBacktest(data);
  } catch (error) {
    element("research-status").textContent = error.message;
  }
}

async function runBacktest(event) {
  event.preventDefault();
  const button = element("run-backtest");
  const status = element("research-status");
  button.disabled = true;
  status.classList.remove("error");
  status.textContent = "Loading Gate candles and running the simulation…";
  const params = new URLSearchParams({
    strategy: element("research-strategy").value,
    symbol: element("research-symbol").value,
    days: element("research-days").value,
  });
  try {
    const result = await request(`/api/backtest?${params}`, { method: "POST" });
    renderBacktest(result);
    await refreshBacktests();
    element("backtest-history").value = result.id;
  } catch (error) {
    status.textContent = error.message;
    status.classList.add("error");
    element("research-results").hidden = true;
  } finally {
    button.disabled = false;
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
    if (!status.hidden) status.textContent = "No testnet orders have been reconciled yet.";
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
  try {
    state.shadowRuns = await request("/api/shadow");
    const select = element("shadow-runs");
    const previous = select.value;
    const options = state.shadowRuns.map((run) => {
      const option = make(
        "option",
        `${run.strategy} · ${stamp(run.started / 1000)} UTC`,
      );
      option.value = run.id;
      return option;
    });
    const current = make("option", "Current run");
    current.value = "";
    select.replaceChildren(current, ...options);
    if (options.some((option) => option.value === previous))
      select.value = previous;
    renderShadow();
  } catch (error) {
    element("shadow-status").textContent = error.message;
  }
}

async function refreshShadowJournal(id) {
  if (shadowJournal.id !== id) {
    shadowJournal = { id, after: 0, busy: false };
    element("shadow-journal").replaceChildren();
  }
  const cursor = shadowJournal;
  if (!id || cursor.busy) return;
  cursor.busy = true;
  try {
    const rows = await request(
      `/api/shadow/${encodeURIComponent(id)}/events?after=${cursor.after}`,
    );
    if (shadowJournal !== cursor) return;
    const table = element("shadow-journal");
    for (const { seq, at, kind, payload } of rows) {
      const summary =
        kind === "fill"
          ? `${payload.symbol} · ${payload.side} · ${payload.quantity} @ ${payload.price}`
          : kind === "funding"
            ? `${payload.symbol} · ${signed(payload.cash, " USDT")}`
            : payload.reason ||
              (payload.error
                ? `${payload.symbol} · ${payload.error}`
                : payload.symbol || "—");
      table.prepend(
        rowValues(make("tr"), [
          [stamp(at / 1000)],
          [kind.replaceAll("_", " ")],
          [summary],
        ]),
      );
      cursor.after = seq;
    }
    while (table.children.length > 40) table.lastElementChild.remove();
  } catch (error) {
    if (shadowJournal === cursor)
      element("shadow-status").textContent = error.message;
  } finally {
    cursor.busy = false;
  }
}

function renderShadow() {
  const selected = element("shadow-strategy").value;
  const live = state.snapshot?.shadows?.[selected];
  const active =
    live && !["stopped", "interrupted", "failed"].includes(live.state);
  element("shadow-start").disabled = shadowBusy || Boolean(active);
  element("shadow-stop").disabled = shadowBusy || !active;
  const chosen = element("shadow-runs").value;
  const run = chosen
    ? Object.values(state.snapshot?.shadows || {}).find(
        (item) => item.id === chosen,
      ) || state.shadowRuns?.find((item) => item.id === chosen)
    : live;
  if (run && !shadowBusy)
    element("shadow-status").textContent =
      `${run.state} · ${run.reason}${run.capture?.error ? ` · Tape: ${run.capture.error}` : run.capture?.dropped ? ` · ${run.capture.dropped} capture events dropped` : ""}`;
  if (run) {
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
        const direction = quantity > 0 ? "Long" : quantity < 0 ? "Short" : "Flat";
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
          [fundingDue.includes(symbol) ? "Settlement pending" : signed(row.funding)],
          [signed(row.net), tone(row.net)],
        ]);
      }),
    );
  } else {
    element("shadow-metrics").replaceChildren();
    element("shadow-positions").replaceChildren();
    if (!shadowBusy)
      element("shadow-status").textContent =
        "Start this strategy or select a recorded run.";
  }
  refreshShadowJournal(run?.id ?? null);
}

async function controlShadow(action) {
  shadowBusy = true;
  renderShadow();
  const status = element("shadow-status");
  status.textContent =
    action === "start" ? "Starting shadow…" : "Stopping shadow…";
  try {
    const strategy = element("shadow-strategy").value;
    const run = await request(
      `/api/shadow/control/${action}?${new URLSearchParams({ strategy })}`,
      { method: "POST" },
    );
    if (state.snapshot?.shadows) state.snapshot.shadows[strategy] = run;
    element("shadow-runs").value = "";
    await loadShadowRuns();
  } catch (error) {
    status.textContent = error.message;
  } finally {
    shadowBusy = false;
    renderShadow();
  }
}

function navigate() {
  const name = location.hash.slice(1);
  state.view = Object.hasOwn(views, name) ? name : "markets";
  for (const [id] of Object.entries(views)) {
    element(id).hidden = id !== state.view;
    const link = document.querySelector(`[data-view="${id}"]`);
    if (id === state.view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  element("breadcrumb").textContent = views[state.view];
  if (state.view === "basis") renderBasis();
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

element("periods").addEventListener("click", (event) => {
  const button = event.target.closest("[data-period]");
  if (!button || button.dataset.period === state.interval) return;
  state.interval = button.dataset.period;
  for (const item of element("periods").querySelectorAll("button")) {
    item.classList.toggle("active", item === button);
    item.setAttribute("aria-pressed", String(item === button));
  }
  loadHistory();
});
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
element("shadow-runs").addEventListener("change", renderShadow);
element("shadow-strategy").addEventListener("change", () => {
  element("shadow-runs").value = "";
  renderShadow();
});
element("research-strategy").addEventListener("change", () => {
  const scalp = element("research-strategy").value === "scalp";
  const contract = element("research-symbol");
  const days = element("research-days");
  contract.disabled = !scalp;
  days.querySelector('[value="90"]').hidden = scalp;
  if (scalp && days.value === "90") days.value = "14";
  element("scalp-model").hidden = !scalp;
});
element("download-backtest").addEventListener("click", () => {
  if (!state.result) return;
  const url = URL.createObjectURL(
    new Blob([JSON.stringify(state.result, null, 2)], {
      type: "application/json",
    }),
  );
  const link = make("a");
  link.href = url;
  link.download = `gate-${state.result.strategy || "scalp"}-${state.result.end}.json`;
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
renderMarkets();
navigate();
loadHistory();
setInterval(() => {
  if (state.view === "markets") loadHistory(false);
}, 30000);
setInterval(() => {
  if (
    state.view === "connection" &&
    !document.hidden &&
    state.stream &&
    testWorkerActive(state.snapshot?.test_node)
  )
    account({ background: true });
}, 4000);
