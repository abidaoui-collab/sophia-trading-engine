"use strict";
const $ = (id) => document.getElementById(id),
  text = (id, v) => ($(id).textContent = v);
const money = (n) =>
  Number.isFinite(n)
    ? n.toLocaleString("en-US", { style: "currency", currency: "USD" })
    : "—";
const utc = (t) =>
  new Date(t * 1000).toISOString().slice(0, 16).replace("T", " ");
const riyadhFormat = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Riyadh",
  dateStyle: "short",
  timeStyle: "medium",
});
const riyadh = (ts) => riyadhFormat.format(new Date(ts * 1000));
let state = null,
  side = "LONG",
  busy = false,
  messageTimer;
function show(msg) {
  text("result", msg);
  clearTimeout(messageTimer);
  messageTimer = setTimeout(() => text("result", ""), 12000);
}
function fields(id, rows, empty) {
  const el = $(id);
  el.replaceChildren();
  if (!rows) {
    const s = document.createElement("span");
    s.className = "empty";
    s.textContent = empty;
    el.append(s);
    return;
  }
  const dl = document.createElement("dl");
  for (const [k, v] of rows) {
    const dt = document.createElement("dt"),
      dd = document.createElement("dd");
    dt.textContent = k;
    dd.textContent = v;
    dl.append(dt, dd);
  }
  el.append(dl);
}
let received = 0;
function displayBars() {
  return state?.forming
    ? [...state.series, state.forming]
    : state?.series || [];
}
function barReading(b) {
  if (!b) return "Awaiting synchronized candles";
  const f = (v) => (Number.isFinite(v) ? v.toFixed(2) : "—");
  return `${utc(b.open_ts)} UTC open\nO ${f(b.open)}  H ${f(b.high)}  L ${f(b.low)}  C ${f(b.close)}\nRSI ${f(b.rsi)}  ·  RSI-SMA ${f(b.avg)}\nBB ${[b.lower, b.middle, b.upper].map(f).join(" / ")}  ·  SMA99 ${f(b.sma)}`;
}
function countdown() {
  const b = state?.forming;
  const sec = b
    ? Math.ceil(
        b.open_ts + 14400 - state.as_of - (performance.now() - received) / 1000,
      )
    : 0;
  text(
    "barClock",
    sec > 0
      ? new Date(sec * 1000).toISOString().slice(11, 19)
      : "Awaiting close",
  );
}
setInterval(() => {
  const b = state?.forming;
  if (
    b &&
    state.as_of + (performance.now() - received) / 1000 >=
      Math.min(b.open_ts + 14400, state.valid_until ?? Infinity)
  ) {
    render({
      ...state,
      forming: null,
      provisional_gates: {},
      fresh: false,
      exchange_mark: null,
      mark: null,
      unrealized: null,
      net_live: null,
      migration: "Awaiting synchronized exchange update",
    });
  } else countdown();
}, 500);
function readiness() {
  const gates = state?.gates[side];
  text("score", gates ? Object.values(gates).filter(Boolean).length : "—");
  $("gates").replaceChildren();
  for (const [key, ok] of Object.entries(
    gates || { "Awaiting completed candles": null },
  )) {
    const li = document.createElement("li"),
      v = document.createElement("span");
    li.textContent = key;
    v.textContent = ok ? "✓ PASS" : ok === false ? "— WAIT" : "—";
    const trial = state?.provisional_gates?.[side];
    if (trial) v.textContent += ` · live ${trial[key] ? "PASS" : "WAIT"}`;
    if (ok) v.className = "good";
    li.append(v);
    $("gates").append(li);
  }
}
$("tabs").onclick = (e) => {
  if (!e.target.dataset.side) return;
  side = e.target.dataset.side;
  for (const b of $("tabs").children)
    b.setAttribute("aria-pressed", String(b === e.target));
  readiness();
};
// View-only scale; never changes the time window or the price viewport.
let rsiBounds = [0, 100];
function setRsiScale(center, span) {
  span = Math.min(100, Math.max(10, span));
  const low = Math.max(0, Math.min(100 - span, center - span / 2));
  rsiBounds = [low, low + span];
  charts();
}
function zoomRsi(factor) {
  const [lo, hi] = rsiBounds;
  setRsiScale((lo + hi) / 2, (hi - lo) * factor);
}
$("rsiIn").onclick = () => zoomRsi(0.75);
$("rsiOut").onclick = () => zoomRsi(4 / 3);
$("rsiReset").onclick = () => setRsiScale(50, 100);
$("rsiFit").onclick = () => {
  const values = planner
    .windowBars(displayBars())
    .flatMap((b) => [b.rsi, b.avg])
    .filter(Number.isFinite);
  if (!values.length) return;
  const lo = Math.min(...values),
    hi = Math.max(...values);
  setRsiScale((hi + lo) / 2, 1.15 * (hi - lo));
};
function shadeBands(c, data, x, y) {
  // Outer 1–2 standard-deviation zones of the existing BB(20,2), not new signals.
  for (const [key, color] of [
    ["upper", "rgba(157,133,239,.21)"],
    ["lower", "rgba(46,196,196,.19)"],
  ]) {
    let start = 0;
    for (let i = 0; i <= data.length; i++) {
      if (
        i < data.length &&
        Number.isFinite(data[i][key]) &&
        Number.isFinite(data[i].middle)
      )
        continue;
      if (i > start) {
        c.beginPath();
        c.moveTo(x(start), y(data[start][key]));
        for (let j = start + 1; j < i; j++) c.lineTo(x(j), y(data[j][key]));
        for (let j = i - 1; j >= start; j--)
          c.lineTo(x(j), y((data[j][key] + data[j].middle) / 2));
        c.closePath();
        c.fillStyle = color;
        c.fill();
      }
      start = i + 1;
    }
  }
}
function draw(id, data, osc = false) {
  const el = $(id),
    w = el.clientWidth,
    h = el.clientHeight,
    dpr = window.devicePixelRatio || 1;
  el.width = Math.round(w * dpr);
  el.height = Math.round(h * dpr);
  const c = el.getContext("2d");
  c.scale(dpr, dpr);
  c.font = "12px system-ui, sans-serif";
  if (!data?.length) {
    c.fillStyle = "#a1aeb8";
    c.fillText("Awaiting completed 4H candles", 10, h / 2);
    return;
  }
  const plot = w - 60,
    step = plot / data.length,
    x = (i) => (i + 0.5) * step;
  const series = osc
    ? ["rsi", "avg"]
    : ["upper", "middle", "lower", "sma", "high", "low"];
  const vals = data.flatMap((d) =>
    series.map((k) => d[k]).filter(Number.isFinite),
  );
  let lo = osc ? 0 : Math.min(...vals),
    hi = osc ? 100 : Math.max(...vals);
  if (osc) [lo, hi] = rsiBounds;
  else [lo, hi] = planner.viewport([lo, hi]);
  const y = (v) => 5 + ((hi - v) / (hi - lo || 1)) * (h - 12);
  function line(x1, y1, x2, y2, col) {
    c.strokeStyle = col;
    c.beginPath();
    c.moveTo(x1, y1);
    c.lineTo(x2, y2);
    c.stroke();
  }
  for (const f of [0, 0.25, 0.5, 0.75, 1]) {
    const v = lo + (hi - lo) * f;
    line(0, y(v), plot, y(v), "#233b56");
    c.fillStyle = "#c4d5e6";
    c.fillText(
      osc ? String(+v.toFixed(1)) : v.toFixed(2),
      plot + 5,
      Math.min(h - 2, Math.max(10, y(v) + 3)),
    );
  }
  if (osc) {
    for (const v of [30, 70])
      if (v >= lo && v <= hi) {
        c.setLineDash([4, 5]);
        line(0, y(v), plot, y(v), "#9f8767");
        c.setLineDash([]);
        c.fillStyle = "#e3c59b";
        c.fillText(String(v), 5, Math.max(11, y(v) - 3));
      }
  } else {
    shadeBands(c, data, x, y);
  }
  c.save();
  c.beginPath();
  c.rect(0, 0, plot, h);
  c.clip();
  if (data.at(-1)?.forming) {
    c.fillStyle = "rgba(53,227,199,.15)";
    c.fillRect(plot - step, 0, step, h);
  }
  if (!osc) {
    for (let i = 0; i < data.length; i++) {
      const d = data[i],
        col = d.close >= d.open ? "#2ed6ba" : "#f3677a";
      line(x(i), y(d.high), x(i), y(d.low), col);
      c.fillStyle = col;
      c.fillRect(
        x(i) - step * 0.3,
        Math.min(y(d.open), y(d.close)),
        Math.max(1, step * 0.6),
        Math.max(1, Math.abs(y(d.open) - y(d.close))),
      );
    }
  }
  for (const [k, col] of osc
    ? [
        ["rsi", "#35e3c7"],
        ["avg", "#bf93ff"],
      ]
    : [
        ["upper", "#83aefb"],
        ["middle", "#556f94"],
        ["lower", "#83aefb"],
        ["sma", "#ecb77d"],
      ]) {
    c.strokeStyle = col;
    c.lineWidth = 1.3;
    c.beginPath();
    let started = false;
    data.forEach((d, i) => {
      if (!Number.isFinite(d[k])) {
        started = false;
        return;
      }
      if (!started) c.moveTo(x(i), y(d[k]));
      else c.lineTo(x(i), y(d[k]));
      started = true;
    });
    c.stroke();
  }
  c.restore();
  planner.overlays(c, data, osc, plot, h, x, y, lo, hi);
}
function charts() {
  const d = planner.windowBars(displayBars());
  planner.readout(d);
  draw("priceChart", d);
  draw("rsiChart", d, true);
  text("rsiRange", rsiBounds.map((n) => +n.toFixed(1)).join("–"));
  const dates = $("priceDates"),
    n = $("priceChart").clientWidth > 400 ? 4 : 3;
  const ticks = d.length
    ? Array.from({ length: n }, (_, i) =>
        utc(d[Math.round(((d.length - 1) * i) / (n - 1))].open_ts).slice(5, 16),
      )
    : [];
  if (dates.dataset.window !== ticks.join("|")) {
    dates.dataset.window = ticks.join("|");
    dates.replaceChildren(
      ...ticks.map((t) => {
        const el = document.createElement("span");
        el.textContent = t;
        return el;
      }),
    );
  }
  const last = state?.series.at(-1);
  text(
    "regime",
    !Number.isFinite(last?.sma)
      ? "Regime · awaiting SMA99"
      : `Regime · close ${last.close > last.sma ? "above" : last.close < last.sma ? "below" : "at"} SMA99`,
  );
  text(
    "range",
    d.length
      ? utc(d[0].open_ts) + " — " + utc(d.at(-1).open_ts)
      : "Awaiting candles",
  );
}
new ResizeObserver(charts).observe($("priceChart"));
function availability() {
  const s = state,
    blocked = !s
      ? "Disconnected"
      : s.role !== "operator"
        ? "Viewer access · execution locked"
        : !s.fresh
          ? "Market data stale · execution locked"
          : s.position || s.pending
            ? "Book occupied · new limits locked"
            : s.cooldown_until > s.as_of
              ? "Post-close cooldown active"
              : null;
  $("fields").disabled = busy || !!blocked;
  $("close").hidden = !s?.position || s.role !== "operator";
  $("close").disabled = busy || !s?.fresh;
  text("availability", blocked || "Paper operator · strategy remains enabled");
}
function render(s) {
  state = s;
  received = performance.now();
  text("instrumentName", s.instrument || "ETH / USDT");
  text(
    "marketSource",
    [
      s.migration,
      s.instrument === "BINANCE:ETHUSDT.P"
        ? `Last contract trade ${money(s.mark)} · exchange risk mark ${money(s.exchange_mark)}`
        : "Spot trade price",
    ]
      .filter(Boolean)
      .join(" · "),
  );
  $("barPair").hidden = s.instrument !== "BINANCE:ETHUSDT.P";
  text("liveBar", barReading(s.forming));
  text("closedBar", barReading(s.series.at(-1)));
  countdown();
  const p = s.position,
    o = s.pending;
  $("livePath").hidden = !p;
  $("cancelPending").hidden = !o || s.role !== "operator";
  $("cancelPending").disabled = busy;
  text("status", s.fresh ? "Feed current" : "Feed unavailable");
  $("status").className = "status" + (s.fresh ? " good" : "");
  $("warning").hidden = s.fresh;
  text(
    "warning",
    s.fresh
      ? ""
      : "No fresh price. Trading is locked; charts show the last completed candles.",
  );
  for (const k of ["equity", "realized", "unrealized"]) {
    text(k, money(s[k]));
    $(k).className =
      k === "equity" ? "" : s[k] > 0 ? "good" : s[k] < 0 ? "bad" : "";
  }
  text("mark", money(s.mark));
  fields(
    "position",
    p
      ? [
          ["Position", `${p.side} · ${p.quantity} ETH`],
          ["Entry", money(p.entry_price)],
          ["Initial stop · locked", money(p.initial_stop)],
          ["Working stop", money(p.current_stop)],
          ["Trail stage", p.trail_stage],
        ]
      : null,
    "Flat · no open paper position",
  );
  fields(
    "pending",
    o
      ? [
          ["Order", `${o.side} · ${o.quantity} ETH`],
          ["Limit", money(o.limit_price)],
          ["Planned risk", money(o.planned_risk)],
          ["Expires (UTC)", utc(o.expires_ts)],
          [
            "Time left",
            Math.max(0, Math.ceil((o.expires_ts - s.as_of) / 60)) + " min",
          ],
        ]
      : null,
    "No pending limit",
  );
  text(
    "cooldown",
    s.cooldown_until > s.as_of
      ? "Cooldown until " + utc(s.cooldown_until) + " UTC"
      : "",
  );
  readiness();
  planner.controls(s);
  charts();
  availability();
  const j = $("journal");
  j.replaceChildren();
  if (!s.journal.length) {
    fields("journal", null, "No closed trades in the pilot journal.");
    return;
  }
  const t = document.createElement("table");
  const row = (vals, head = false) => {
    const tr = t.insertRow();
    for (const v of vals) {
      const cell = document.createElement(head ? "th" : "td");
      cell.textContent = v;
      tr.append(cell);
    }
    return tr;
  };
  row(
    [
      "Closed · Riyadh",
      "Side",
      "Entry",
      "Exit",
      "Net P&L",
      "Reason",
      "Observations",
    ],
    true,
  );
  for (const r of s.journal) {
    const tr = row([
      riyadh(r.closed_ts),
      r.side + " · " + r.instrument,
      money(r.entry_price),
      money(r.exit_price),
      money(r.net_pnl),
      r.exit_reason,
    ]);
    const b = document.createElement("button");
    b.textContent = "View path";
    b.onclick = () => tradePath(r.id);
    tr.insertCell().append(b);
  }
  j.append(t);
}
async function refresh() {
  try {
    const r = await fetch("/dashboard/state", {
      cache: "no-store",
      signal: AbortSignal.timeout(15000),
    });
    if (r.status === 401) {
      location.replace("/dashboard/login");
      return;
    }
    if (!r.ok) throw Error(`Dashboard returned HTTP ${r.status}`);
    render(await r.json());
  } catch (err) {
    // Keep the last authenticated snapshot for local drafts only; never treat it as live.
    if (state)
      state = {
        ...state,
        fresh: false,
        mark: null,
        net_live: null,
        unrealized: null,
      };
    const msg =
      err.name === "TimeoutError"
        ? "Dashboard refresh timed out"
        : err.message.startsWith("Dashboard returned HTTP")
          ? err.message
          : "Dashboard refresh failed";
    if (state) {
      state.forming = null;
      state.provisional_gates = {};
      text("liveBar", "Feed unavailable");
      text("marketSource", `${state.instrument} · stale`);
      readiness();
      charts();
    }
    planner.offline(`${msg} · review locked.`);
    $("cancelPending").disabled = true;
    text("mark", "—");
    text("unrealized", "—");
    availability();
    text("status", "Disconnected");
    $("status").className = "status";
    $("warning").hidden = false;
    text(
      "warning",
      `${msg}. Retrying automatically; local estimates use the last account snapshot. Trading is locked.`,
    );
  }
}
async function poll() {
  await refresh();
  setTimeout(poll, 5000);
}
planner.bind();
poll();
async function action(path, body) {
  busy = true;
  availability();
  try {
    const r = await fetch(path, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "x-sophia-action": "paper",
      },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(12000),
    });
    const j = await r.json();
    if (!r.ok)
      throw Error(typeof j.detail === "string" ? j.detail : "Invalid request");
    show(
      j.reason ||
        `${j.position_id ? "Position" : "Order"} ${j.position_id || j.order_id} · ${j.status}`,
    );
    return true;
  } catch (e) {
    show(e.message);
    return false;
  } finally {
    await refresh();
    busy = false;
    availability();
  }
}
$("order").onsubmit = async (e) => {
  e.preventDefault();
  if (busy || $("fields").disabled) return;
  const f = new FormData(e.target),
    terms = {
      side: f.get("side"),
      limit_price: Number(f.get("price")),
      expiry_minutes: Number(f.get("expiry")),
    },
    fingerprint = JSON.stringify(terms);
  if (
    !confirm(
      `Place legacy paper ${terms.side} limit at ${terms.limit_price}, ${terms.expiry_minutes} min expiry, fixed 4% initial stop and BB trailing without TP?`,
    )
  )
    return;
  let attempt = JSON.parse(sessionStorage.getItem("paper-limit") || "null");
  if (!attempt || attempt.fingerprint !== fingerprint)
    attempt = { fingerprint, id: crypto.randomUUID() };
  sessionStorage.setItem("paper-limit", JSON.stringify(attempt));
  if (await action("/dashboard/limit", { ...terms, request_id: attempt.id }))
    sessionStorage.removeItem("paper-limit");
};
let detailVersion = 0;
async function tradePath(id, after = 0) {
  const version = ++detailVersion,
    root = $("tradeDetail");
  root.textContent = "Loading observed marks…";
  try {
    const url = `/dashboard/journal/${id}/path`,
      res = await fetch(`${url}?after=${after}`);
    if (!res.ok) throw Error();
    const r = await res.json();
    if (version !== detailVersion) return;
    root.replaceChildren();
    const title = document.createElement("h3");
    title.textContent = `Paper position ${id} · observed marks`;
    root.append(title);
    const line = (str) => {
      const n = document.createElement("p");
      n.textContent = str;
      root.append(n);
    };
    for (const [name, point] of [
      ["MFE / peak", r.mfe],
      ["MAE", r.mae],
    ])
      line(
        point
          ? `${name}: ${money(point.net)} (${point.equity_pct.toFixed(2)}% equity) at ${point.price} · ${riyadh(point.ts)} Riyadh`
          : `${name}: not observed`,
      );
    line(
      `Surrender: ${money(r.surrender)} · retention: ${r.retention_pct == null ? "undefined" : r.retention_pct.toFixed(1) + "%"} · ${r.gap ? "Known feed gap" : "No recorded gap"}`,
    );
    if (!r.points.length)
      line("No recorded samples. Historical prices are not reconstructed.");
    else {
      const pre = document.createElement("pre");
      pre.textContent =
        "Monitor time · Riyadh | Price | Net USD | Equity %\n" +
        r.points
          .map(
            (p) =>
              `${riyadh(p.ts)} | ${p.price} | ${money(p.net)} | ${p.equity_pct.toFixed(3)}`,
          )
          .join("\n");
      root.append(pre);
    }
    if (r.diary.length) {
      const d = document.createElement("details"),
        s = document.createElement("summary"),
        pre = document.createElement("pre");
      s.textContent = "Order diary · latest 100 events";
      pre.textContent = r.diary
        .map((e) => `${riyadh(e.ts)} · ${e.kind} · ${e.details}`)
        .join("\n");
      d.append(s, pre);
      root.append(d);
    }
    const a = document.createElement("a");
    a.href = url + ".csv";
    a.textContent = "Download full path CSV";
    root.append(a);
    if (r.next_cursor) {
      const b = document.createElement("button");
      b.textContent = "Next 500 marks";
      b.onclick = () => tradePath(id, r.next_cursor);
      root.append(b);
    }
    root.scrollIntoView({ block: "nearest" });
  } catch {
    if (version === detailVersion)
      root.textContent = "Observed path unavailable.";
  }
}
$("livePath").onclick = () => {
  if (state?.position) tradePath(state.position.id);
};
$("cancelPending").onclick = () => {
  const oid = state?.pending?.id;
  if (!busy && oid && confirm(`Cancel pending paper order ${oid}?`))
    action(`/dashboard/orders/${oid}/cancel`, {});
};
$("close").onclick = () => {
  const id = state?.position?.id;
  if (
    !busy &&
    id &&
    confirm(
      `Close paper position ${id} at the fresh last trade? This records a trade and starts the cooldown.`,
    )
  )
    action(`/dashboard/positions/${id}/close`, {});
};
