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
function draw(id, data, osc = false) {
  const el = $(id),
    w = el.clientWidth,
    h = el.clientHeight,
    dpr = window.devicePixelRatio || 1;
  el.width = Math.round(w * dpr);
  el.height = Math.round(h * dpr);
  const c = el.getContext("2d");
  c.scale(dpr, dpr);
  c.font = "10px monospace";
  if (!data?.length) {
    c.fillStyle = "#a1aeb8";
    c.fillText("Awaiting completed 4H candles", 10, h / 2);
    return;
  }
  const plot = w - 46,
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
  if (!osc) [lo, hi] = planner.viewport([lo, hi]);
  const y = (v) => 5 + ((hi - v) / (hi - lo || 1)) * (h - 12);
  function line(x1, y1, x2, y2, col) {
    c.strokeStyle = col;
    c.beginPath();
    c.moveTo(x1, y1);
    c.lineTo(x2, y2);
    c.stroke();
  }
  for (const v of osc
    ? [30, 70]
    : [0, 0.25, 0.5, 0.75, 1].map((k) => lo + (hi - lo) * k)) {
    line(0, y(v), plot, y(v), "#29333a");
    c.fillStyle = "#9cabb5";
    c.fillText(v.toFixed(0), plot + 5, Math.max(10, y(v) + 3));
  }
  if (!osc) {
    for (let i = 0; i < data.length; i++) {
      const d = data[i],
        col = d.close >= d.open ? "#7bd5b1" : "#df8b8f";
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
        ["rsi", "#b9a3f4"],
        ["avg", "#ecb77d"],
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
  planner.overlays(c, data, osc, plot, h, x, y, lo, hi);
}
function charts() {
  const d = planner.windowBars(state?.series || []);
  planner.readout(d);
  draw("priceChart", d);
  draw("rsiChart", d, true);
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
      : "No fresh pilot mark. Trading is locked; charts show the last completed candles.",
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
      r.side,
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
      `Close paper position ${id} at the fresh pilot mark? This records a trade and starts the cooldown.`,
    )
  )
    action(`/dashboard/positions/${id}/close`, {});
};
