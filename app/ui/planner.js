/* Draft edits never write the ledger. Confirmation sends only the operator's preview ticket. */
const planner = (() => {
  let count = 64,
    offset = 0,
    cursor = null,
    geom = null,
    dragging = null,
    pinned = null;
  let initialized = false,
    revision = 0,
    expiryTimer,
    validatedAt = 0,
    levelKey = "",
    marketKey = "",
    levels = [];
  let approval = null,
    sending = false,
    savedLimit = null,
    suggestedEntry = null;
  const colors = { entry: "#86b3ff", stop: "#f59c99", target: "#80deb2" };
  const node = (k) => document.getElementById(k),
    val = (k) => Number(node(k).value);
  const fmt = (v) => (Number.isFinite(v) ? v.toFixed(2) : "—");
  const put = (id, v) =>
    (node(id).value = Number.isFinite(v) ? Number(v.toFixed(6)) : "");
  const ids = { entry: "draftEntry", stop: "draftStop", target: "draftTarget" };
  const mode = () => node("draftMode").value,
    sign = () => (node("draftSide").value === "LONG" ? 1 : -1);
  function draftLines() {
    if (state?.position || state?.pending) return []; // working levels are not draggable
    return Object.entries(ids)
      .map(([k, id]) => [k, val(id)])
      .filter(([, v]) => v > 0);
  }
  function invalidate(msg = "Draft changed · validate again.") {
    clearTimeout(expiryTimer);
    approval = null;
    node("confirmTrade").disabled = true;
    suggestedEntry = null;
    node("entryRecovery").hidden = true;
    delete node("previewStatus").dataset.blocked;
    revision++;
    validatedAt = 0;
    node("planMetrics").replaceChildren();
    if (!state?.fresh && msg === "Draft changed · validate again.")
      msg = "Local estimate only · fresh dashboard required for review.";
    text("previewStatus", msg);
    rail();
  }
  const summaries = [...document.querySelectorAll(".draft-summary")].map(
    (el) => {
      el.append(node("draftSummaryTemplate").content.cloneNode(true));
      return Object.fromEntries(
        [...el.querySelectorAll("[data-stat]")].map((n) => [n.dataset.stat, n]),
      );
    },
  );
  // Indicative math only. Never produces a ticket or submits an order.
  function draftEconomics() {
    const e = val("draftEntry"),
      sl = val("draftStop"),
      t = val("draftTarget"),
      d = sign(),
      lev = val("leverage"),
      eq = state?.equity,
      f = state?.fee_rate;
    const w = node("orderType").value === "MARKET" ? 0.001 : 0,
      adverse = e * (1 + d * w),
      high = e * (1 + w),
      low = e * (1 - w);
    const unitRisk = Math.abs(adverse - sl) + f * (adverse + sl),
      loss = d * (e - sl) + f * (e + sl),
      gross = d * (t - e),
      reward = gross - f * (e + t);
    const size =
      Math.floor(
        1e6 *
          Math.min(
            (((eq * val("allocation")) / 100) * lev) / high,
            (eq * 0.04) / unitRisk,
          ),
      ) / 1e6;
    const valid =
      e > 0 &&
      sl > 0 &&
      (d === 1 ? sl < low : sl > high) &&
      size > 0 &&
      Number.isFinite(size);
    const targetValid = t > 0 && (d === 1 ? t > high : t < low);
    const qty = valid ? size : NaN,
      pair = (n) =>
        Number.isFinite(n) ? `${money(n)} · ${fmt((n / eq) * 100)}%` : "—";
    const rr = (n) => (Number.isFinite(n) ? `${n.toFixed(2)}R` : "—");
    const basis =
      mode() === "band"
        ? "Opposite BB"
        : mode() === "ratio"
          ? "Desired net R:R"
          : "Custom price";
    const values = {
      source: state?.fresh
        ? "Local estimate · not approval"
        : state
          ? "Local estimate · last snapshot · review locked"
          : "Local estimate · awaiting account",
      gross: rr(valid && targetValid ? gross / (d * (e - sl)) : NaN),
      net: rr(valid && targetValid ? reward / loss : NaN),
      qty: valid ? `${qty.toFixed(6)} ETH` : "—",
      margin: money((qty * e) / lev),
      risk: pair(qty * unitRisk),
      reward: pair(targetValid ? qty * reward : NaN),
      note: `${basis} · ${node("exitMode").value === "BB_TRAIL" ? "BB trailing: reference only, no take-profit order." : "Fixed exit: target executes only after confirmation."}`,
    };
    if (!valid || !targetValid)
      values.note += " Check entry, stop and target direction.";
    for (const nodes of summaries)
      for (const [k, v] of Object.entries(values))
        if (nodes[k].textContent !== v) nodes[k].textContent = v;
    return qty;
  }
  function rail() {
    const estimate = draftEconomics();
    if (!state) return;
    const p = state.position,
      o = state.pending,
      a = state.active_plan || approval?.plan;
    const e = p?.entry_price ?? o?.limit_price ?? a?.entry ?? val("draftEntry"),
      sl = p?.current_stop ?? o?.initial_stop ?? a?.stop ?? val("draftStop");
    const dir =
      (p?.side ?? o?.side ?? a?.side ?? node("draftSide").value) === "LONG"
        ? 1
        : -1;
    const trailing =
      (a?.exit_mode ?? (p || o ? "BB_TRAIL" : node("exitMode").value)) ===
      "BB_TRAIL";
    const target =
      (p || o) && trailing
        ? dir === 1
          ? state.series.at(-1)?.upper
          : state.series.at(-1)?.lower
        : (a?.target ?? val("draftTarget"));
    const eq =
        p?.equity_at_request ??
        o?.equity_at_request ??
        a?.equity ??
        state.equity,
      fee = a?.fee ?? state.fee_rate;
    const lev = a?.leverage ?? (p || o ? 1 : val("leverage"));
    const q = p?.quantity ?? o?.quantity ?? a?.quantity ?? estimate;
    const net = (px) => q * (dir * (px - e) - fee * (px + e));
    const financial = (v) =>
      Number.isFinite(v)
        ? `${money(v)} · ${fmt((v * 100) / eq)}%`
        : "Review for size";
    const initialRisk = -net(p?.initial_stop ?? sl);
    const rows = [
      [
        p
          ? "Fill"
          : o
            ? "Resting limit"
            : a
              ? "Reviewed entry"
              : "Draft est. entry",
        fmt(e),
      ],
      [
        "Size · net R:R",
        Number.isFinite(q)
          ? `${q} ETH · ${fmt(net(target) / initialRisk)}R`
          : "Review for size",
      ],
      ["Working SL", fmt(sl)],
      ["Net at stop", financial(net(sl))],
      [
        (p || o) && trailing
          ? "BB reference"
          : trailing
            ? "Plan reference"
            : "Target",
        fmt(target),
      ],
      ["Net at target", financial(net(target))],
    ];
    if (p && state.liquidation != null)
      rows.push(["Est. liquidation", fmt(state.liquidation)]);
    if (p)
      rows.push(
        [
          "Live net",
          state.net_live == null ? "Stale mark" : financial(state.net_live),
        ],
        ["Margin / notional", `${money((q * e) / lev)} / ${money(q * e)}`],
      );
    const el = node("priceRail");
    el.replaceChildren();
    for (const [k, v] of rows) {
      const d = document.createElement("div"),
        s = document.createElement("small"),
        b = document.createElement("b");
      s.textContent = k;
      b.textContent = v;
      d.append(s, b);
      el.append(d);
    }
    text(
      "marginBadge",
      (p || o) && a?.version !== 2 ? "1× legacy" : `${lev}× isolated`,
    );
    text("allocationLabel", `${val("allocation")}%`);
  }
  function updateTarget() {
    const m = mode(),
      last = state?.series.at(-1),
      e = val("draftEntry"),
      s = val("draftStop"),
      f = state?.fee_rate,
      dir = sign(),
      adverse =
        e * (node("orderType").value === "MARKET" ? 1 + dir * 0.001 : 1);
    node("draftEntry").readOnly = node("orderType").value === "MARKET";
    node("planExpiry").disabled = node("draftEntry").readOnly;
    node("draftTarget").readOnly = m !== "price";
    if (m === "band") put("draftTarget", dir === 1 ? last?.upper : last?.lower);
    if (m === "ratio")
      put(
        "draftTarget",
        (adverse * (dir + f) +
          val("draftRR") * (Math.abs(adverse - s) + f * (adverse + s))) /
          (dir - f),
      );
  }
  function reset() {
    if (!state?.mark) return;
    const e = state.mark;
    savedLimit = null;
    node("draftEntry").value = e;
    put("draftStop", e * (1 - sign() * 0.04));
    put("draftTarget", e * (1 + sign() * 0.08));
    updateTarget();
    initialized = true;
    invalidate("Drag a draft line, or validate these prices.");
    charts();
  }
  function changeMethod(type) {
    const entry = node("draftEntry");
    if (type === "MARKET") savedLimit = entry.value;
    node("orderType").value = node("chartMethod").value = type;
    entry.value =
      type === "MARKET" ? (state?.mark ?? "") : (savedLimit ?? entry.value);
    updateTarget();
    invalidate("Order type changed · review the new paper plan.");
    charts();
  }
  function controls(s) {
    if (
      levelKey !==
      (s.instrument === "BINANCE:ETHUSDT.P"
        ? "sophia:v122:um-levels"
        : "sophia:v11:eth-levels")
    ) {
      levelKey =
        s.instrument === "BINANCE:ETHUSDT.P"
          ? "sophia:v122:um-levels"
          : "sophia:v11:eth-levels";
      levels = [];
      initialized = false;
      pinned = null;
      try {
        const a = JSON.parse(localStorage.getItem(levelKey));
        if (Array.isArray(a))
          levels = a.filter((v) => Number.isFinite(v) && v > 0).slice(0, 16);
      } catch {}
      listLevels();
    }
    if (!initialized && s.mark) reset();
    const key = [
      s.equity,
      s.instrument,
      s.series.at(-1)?.open_ts,
      s.position?.id,
      s.pending?.id,
      s.cooldown_until,
      s.fresh,
    ].join(":");
    if (marketKey !== key) {
      if (marketKey) invalidate("Pilot state changed · validate again.");
      marketKey = key;
      updateTarget();
    }
    node("chartTrade").disabled =
      !s.fresh ||
      s.role !== "operator" ||
      !!s.position ||
      !!s.pending ||
      s.as_of < s.cooldown_until ||
      sending;
    node("chartClose").hidden = !s.position || s.role !== "operator";
    node("chartClose").disabled = !s.fresh || busy;
    const p = s.position,
      a = s.active_plan;
    const stage =
      a?.version === 2 &&
      a.exit_mode === "BB_TRAIL" &&
      p?.trail_stage === "NONE"
        ? (
            p.side === "LONG"
              ? p.best_price >= p.entry_price * (1 + a.activation_pct)
              : p.best_price <= p.entry_price * (1 - a.activation_pct)
          )
          ? "1.5% active"
          : "awaiting 1% move"
        : p?.trail_stage;
    text(
      "chartPosition",
      p
        ? `${p.side} · fill ${fmt(p.entry_price)} · stop ${fmt(p.current_stop)} · ${a?.exit_mode === "FIXED" ? "fixed TP " + fmt(a.target) : "BB trail " + stage} · net at stop ${money(s.stop_net)} · protected profit ${money(Math.max(0, s.stop_net))} before gaps`
        : s.pending
          ? `Pending ${s.pending.side} limit at ${fmt(s.pending.limit_price)} · expires ${utc(s.pending.expires_ts)} UTC`
          : "Flat · no active paper trade",
    );
    node("previewDraft").disabled = !s.fresh || sending;
    if (validatedAt && s.as_of - validatedAt > 30)
      invalidate("Preview expired · validate again.");
    const avg = s.series.at(-1)?.avg;
    text(
      "avgRule",
      `RSI-SMA14: ${fmt(avg)}. Its reversal is scored; a separate threshold and lookback are unspecified and not scored.`,
    );
    rail();
    const events = s.diary || [];
    node("diary").replaceChildren();
    if (!events.length) text("diary", "No active order or position events.");
    for (const event of events) {
      let d = {};
      try {
        d = JSON.parse(event.details);
      } catch {}
      const row = document.createElement("p");
      const details = Object.entries(d)
        .map(
          ([k, v]) =>
            `${k}: ${k === "until" ? riyadh(v) : typeof v === "number" ? fmt(v) : v}`,
        )
        .join(" · ");
      row.textContent = `${riyadh(event.ts)} · #${event.order_id} · ${event.kind.replaceAll("_", " ").toLowerCase()} · ${details}`;
      node("diary").append(row);
    }
  }
  function windowBars(all) {
    const n = Math.min(count, all.length);
    offset = Math.max(0, Math.min(offset, all.length - n));
    const end = all.length - offset;
    text("bars", `${n} bars`);
    return all.slice(end - n, end);
  }
  function activeLines() {
    const p = state?.position,
      o = state?.pending,
      a = state?.active_plan;
    if (!p && !o) return [];
    const long = (p || o).side === "LONG";
    return [
      [p ? "Fill" : "Limit", p?.entry_price ?? o.limit_price, colors.entry],
      ["Initial SL", p?.initial_stop ?? o?.initial_stop, colors.stop],
      ...(p && a?.exit_mode !== "FIXED"
        ? [["Trail SL", p.current_stop, "#f6c77a"]]
        : []),
      [
        a?.exit_mode === "FIXED" ? "Fixed TP" : "BB ref",
        a?.exit_mode === "FIXED"
          ? a.target
          : long
            ? state.series.at(-1)?.upper
            : state.series.at(-1)?.lower,
        colors.target,
      ],
    ].filter(([, v]) => Number.isFinite(v));
  }
  function markers(data) {
    const rows = (state?.journal || []).filter(
        (r) => r.instrument === state.instrument,
      ),
      p = state?.position,
      first = data[0]?.open_ts,
      last = data.at(-1)?.open_ts;
    return [
      ...rows.flatMap((r) => [
        ["F", r.opened_ts, r.entry_price],
        ["X", r.closed_ts, r.exit_price],
      ]),
      ...(p ? [["F", p.opened_ts, p.entry_price]] : []),
    ].filter(
      ([, ts]) =>
        ts >= first &&
        (ts < last + 14400 ||
          (last === state?.series.at(-1)?.open_ts && ts <= state.as_of)),
    );
  }
  function viewport(bounds) {
    if (pinned) return pinned;
    const values = [
      ...draftLines().map(([, v]) => v),
      ...activeLines().map(([, v]) => v),
      ...markers(windowBars(displayBars())).map(([, t, v]) => v),
    ];
    const lo = Math.min(bounds[0], ...values),
      hi = Math.max(bounds[1], ...values),
      pad = (hi - lo || 1) * 0.05;
    return [lo - pad, hi + pad];
  }
  function overlays(c, data, osc, plot, h, x, y, lo, hi) {
    c.save();
    c.beginPath();
    c.rect(0, 0, plot, h);
    c.clip();
    function line(px, start, color, name, dash) {
      const py = y(px);
      if (py < 0 || py > h) return;
      c.strokeStyle = color;
      c.setLineDash(dash);
      c.beginPath();
      c.moveTo(start, py);
      c.lineTo(plot, py);
      c.stroke();
      c.setLineDash([]);
      if (name) {
        c.fillStyle = "#11191e";
        c.fillRect(plot - 50, py - 8, 50, 15);
        c.fillStyle = color;
        c.fillText(name, plot - 48, py + 3);
      }
    }
    if (!osc) {
      geom = { plot, h, y, lo, hi, n: data.length };
      const visible = (state?.swings || []).filter(
        (s) => node("show" + s.frame).checked,
      );
      // Keep the most recent carry-in level for each side/timeframe, plus all
      // confirmations in this viewport. Do not paint 500 bars of old levels at x=0.
      const prior = new Map(),
        inView = [];
      for (const s of visible) {
        if (s.confirmed <= data[0]?.open_ts) prior.set(s.frame + s.kind, s);
        else inView.push(s);
      }
      for (const s of [...prior.values(), ...inView]) {
        const idx = data.findIndex((d) => d.open_ts + 14400 >= s.confirmed);
        if (idx >= 0)
          line(
            s.price,
            idx === 0 ? 0 : x(idx),
            s.frame === "1D" ? "#c59760" : "#597d80",
            "",
            s.frame === "1D" ? [6, 4] : [2, 5],
          );
      }
      for (const level of levels) line(level, 0, "#bc9ce3", "Manual", [3, 4]);
      for (const [k, v] of draftLines())
        line(
          v,
          0,
          colors[k],
          k === "stop" ? "Draft SL" : k === "entry" ? "Entry" : "Target",
          [5, 3],
        );
      for (const [label, px, color] of activeLines())
        line(px, 0, color, label, []);
      for (const [label, ts, px] of markers(data)) {
        const idx = data.findLastIndex((d) => d.open_ts <= ts);
        if (idx < 0) continue;
        const mx =
          ts >= data.at(-1).open_ts + 14400
            ? plot - (label === "F" ? 20 : 9)
            : x(idx) + (label === "F" ? -3 : 3);
        const my = y(px);
        c.fillStyle = label === "F" ? "#8fc8ff" : "#f4c483";
        c.beginPath();
        c.arc(mx, my, 6, 0, 2 * Math.PI);
        c.fill();
        c.fillStyle = "#11191e";
        c.fillText(label, mx - 3, my + 3);
      }
    }
    if (cursor !== null && data[cursor.i]) {
      const px = x(cursor.i);
      c.strokeStyle = "#a9b8c4";
      c.setLineDash([3, 3]);
      c.beginPath();
      c.moveTo(px, 0);
      c.lineTo(px, h);
      if (cursor.osc === osc) {
        c.moveTo(0, cursor.py);
        c.lineTo(plot, cursor.py);
      }
      c.stroke();
    }
    c.restore();
  }
  function readout(d) {
    const b = d[cursor?.i],
      reading = b || d.at(-1);
    text("rsiValue", fmt(reading?.rsi));
    text("avgValue", fmt(reading?.avg));
    text(
      "rsiTime",
      reading
        ? `${reading.forming ? "Forming" : b ? "Crosshair" : "Confirmed"} · opens ${utc(reading.open_ts)} UTC`
        : "Awaiting candles",
    );
    text(
      "inspectBar",
      b
        ? `${utc(b.open_ts)} UTC · O ${fmt(b.open)}  H ${fmt(b.high)}  L ${fmt(b.low)}  C ${fmt(b.close)} · RSI ${fmt(b.rsi)} / MA ${fmt(b.avg)}`
        : "Crosshair: inspect price and RSI · drag colored lines to edit draft.",
    );
    const a = state?.swings || [];
    text(
      "swingList",
      ["4H", "1D"]
        .map(
          (frame) =>
            frame +
            ": " +
            ["support", "resistance"]
              .map(
                (k) =>
                  k +
                  " " +
                  fmt(
                    a.filter((v) => v.frame === frame && v.kind === k).at(-1)
                      ?.price,
                  ),
              )
              .join(" / "),
        )
        .join("  ·  "),
    );
  }
  function redraw() {
    cursor = null;
    charts();
  }
  function zoom(f) {
    count = Math.min(
      Math.max(16, Math.round(count * f)),
      Math.max(16, state?.series.length || 120),
    );
    redraw();
  }
  function saveLevels() {
    try {
      localStorage.setItem(levelKey, JSON.stringify(levels));
    } catch {}
    listLevels();
    charts();
  }
  function listLevels() {
    const el = node("manualList");
    el.replaceChildren();
    levels.forEach((v) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = `${fmt(v)} ×`;
      b.setAttribute("aria-label", `Remove manual level ${v}`);
      b.onclick = () => {
        levels = levels.filter((n) => n !== v);
        saveLevels();
      };
      el.append(b);
    });
  }
  async function validate(e) {
    e.preventDefault();
    if (sending || !state?.fresh) return;
    if (!node("draftForm").reportValidity()) return;
    invalidate("Validating against the pilot…");
    const version = revision,
      started = performance.now();
    const body = {
      side: node("draftSide").value,
      entry: val("draftEntry"),
      stop: val("draftStop"),
      mode: mode(),
      order_type: node("orderType").value,
      exit_mode: node("exitMode").value,
      expiry_minutes: val("planExpiry"),
      allocation_pct: val("allocation"),
      leverage: val("leverage"),
      desired_rr: val("draftRR"),
      target: mode() === "price" ? val("draftTarget") : null,
    };
    try {
      const res = await fetch("/dashboard/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(8000),
      });
      if (res.status === 401) {
        location.replace("/dashboard/login");
        return;
      }
      const r = await res.json();
      if (version !== revision) return;
      if (!res.ok)
        throw Error(
          typeof r.detail === "string"
            ? r.detail
            : "Check the draft prices and desired ratio.",
        );
      validatedAt = r.as_of;
      if (r.ticket) {
        const remaining =
          (r.plan.deadline - r.plan.issued) * 1000 -
          (performance.now() - started);
        if (remaining <= 0) {
          invalidate("Review expired in transit · review again.");
          return;
        }
        expiryTimer = setTimeout(
          () => invalidate("Review expired · review again."),
          remaining,
        );
        approval = r;
        node("confirmTrade").disabled = false;
      }
      if (body.order_type === "MARKET") {
        node("draftEntry").value = r.entry;
        if (mode() !== "price") put("draftTarget", r.target);
        charts();
      }
      rail();
      if (!r.ticket) {
        const long = body.side === "LONG";
        text("previewStatus", `Cannot confirm · ${r.blockers.join(" · ")}`);
        node("previewStatus").dataset.blocked = "";
        if (r.non_resting && r.blockers.length === 1) {
          // Offer the next cent strictly on the resting side. Recheck if the mark moves.
          suggestedEntry =
            (long
              ? Math.ceil(r.mark * 100) - 1
              : Math.floor(r.mark * 100) + 1) / 100;
          node("retryLimit").hidden =
            suggestedEntry <= 0 || suggestedEntry > 1e9;
          text("retryLimit", `Preview limit at ${suggestedEntry}`);
          node("entryRecovery").hidden = false;
          return;
        }
      } else {
        text(
          "previewStatus",
          `Ready to confirm ${r.plan.side} ${r.plan.order_type} · server ${state.instrument === "BINANCE:ETHUSDT.P" ? "last trade" : "mark"} ${r.mark} USDT · valid for 30 seconds. Nothing placed yet.`,
        );
      }
      fields("planMetrics", [
        [
          "Allocation / posted margin",
          `${money(r.plan.allocation)} / ${money(r.plan.margin)} · ${r.plan.leverage}×`,
        ],
        ["Est. liquidation · adverse fill", money(r.plan.liquidation)],
        [
          "Order",
          `${r.plan.side} ${r.plan.order_type} · ${r.plan.order_type === "LIMIT" ? r.plan.expiry_minutes + " min" : "fresh last trade"}`,
        ],
        [
          r.ticket ? "Approved fill window" : "Estimated fill window",
          `${fmt(r.plan.low)} – ${fmt(r.plan.high)}`,
        ],
        [
          "Stop / exit",
          `${fmt(r.stop)} · ${r.plan.exit_mode === "FIXED" ? "fixed TP" : "BB trail; no TP"}`,
        ],
        ["Maximum planned loss", money(r.plan.max_risk)],
        ["Gross / net R:R", `${fmt(r.gross_rr)} / ${fmt(r.net_rr)}`],
        ["Fee-aware size", `${r.quantity.toFixed(6)} ETH`],
        ["Notional", money(r.notional)],
        ["Risk at stop", `${money(r.risk_usd)} · ${fmt(r.risk_pct)}%`],
        ["Net reward at target", money(r.reward_usd)],
        ["Reference target", money(r.target)],
        ["Price for desired net R:R", money(r.desired_target)],
        [
          "Extra move from opposite BB",
          r.beyond_bb_pct == null ? "Unreachable" : fmt(r.beyond_bb_pct) + "%",
        ],
      ]);
    } catch (err) {
      if (revision === version) invalidate(err.message);
    }
  }
  async function confirmPlan() {
    const r = approval;
    if (!r || sending || !state?.fresh) return;
    const a = r.plan;
    if (
      !confirm(
        `Confirm PAPER ${a.side} ${a.order_type}: ${a.quantity} ETH at ${a.leverage}× isolated, ${a.allocation_pct}% allocation (estimated margin ${money(a.margin)}). Entry ${fmt(a.low)}–${fmt(a.high)}, initial SL ${fmt(a.stop)}, ${a.exit_mode === "FIXED" ? "fixed target " + fmt(a.target) : "BB trailing (no target exit)"}. Max planned loss ${money(a.max_risk)}. ${a.order_type === "LIMIT" ? "Expires in " + a.expiry_minutes + " minutes." : ""}`,
      )
    )
      return;
    sending = true;
    node("confirmTrade").disabled = true;
    try {
      const res = await fetch("/dashboard/confirm", {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "x-sophia-action": "paper",
        },
        body: JSON.stringify({ ticket: r.ticket, confirmed: true }),
        signal: AbortSignal.timeout(12000),
      });
      const out = await res.json();
      if (!res.ok) {
        invalidate(
          typeof out.detail === "string" ? out.detail : "Review again.",
        );
        return;
      }
      invalidate(
        `Paper order ${out.order_id} · ${out.status}${out.idempotent ? " · already accepted" : ""}`,
      );
      show(`Paper order ${out.order_id} · ${out.status}`);
    } catch {
      text(
        "previewStatus",
        "Response unknown. Check the book; retrying the same preview cannot duplicate it.",
      );
    } finally {
      sending = false;
      await refresh();
      node("confirmTrade").disabled = !approval;
    }
  }
  function bind() {
    node("chartTrade").onclick = async (e) => {
      await validate(e);
      node("previewStatus").scrollIntoView({ block: "center" });
      if (approval) node("confirmTrade").focus();
    };
    node("confirmTrade").onclick = confirmPlan;
    node("chartClose").onclick = () => node("close").click();
    node("orderType").onchange = node("chartMethod").onchange = (e) =>
      changeMethod(e.target.value);
    node("retryMarket").onclick = (e) => {
      changeMethod("MARKET");
      validate(e);
    };
    node("retryLimit").onclick = (e) => {
      if (suggestedEntry === null) return;
      node("draftEntry").value = suggestedEntry;
      updateTarget();
      invalidate();
      charts();
      validate(e);
    };
    node("zoomIn").onclick = () => zoom(0.7);
    node("zoomOut").onclick = () => zoom(1.5);
    node("backBars").onclick = () => {
      offset += Math.ceil(count / 3);
      redraw();
    };
    node("nextBars").onclick = () => {
      offset -= Math.ceil(count / 3);
      redraw();
    };
    node("chartReset").onclick = () => {
      offset = 0;
      count = 64;
      redraw();
    };
    for (const id of ["priceChart", "rsiChart"]) {
      const el = node(id),
        osc = id === "rsiChart";
      el.addEventListener(
        "wheel",
        (e) => {
          e.preventDefault();
          if (osc) zoomRsi(e.deltaY > 0 ? 4 / 3 : 0.75);
          else zoom(e.deltaY > 0 ? 1.25 : 0.8);
        },
        { passive: false },
      );
      function point(e) {
        const r = el.getBoundingClientRect();
        return [e.clientX - r.left, e.clientY - r.top];
      }
      el.onpointerdown = (e) => {
        if (!geom || osc) return;
        const [px, py] = point(e);
        if (px > geom.plot) return;
        const near = draftLines()
          .map(([k, v]) => [k, Math.abs(geom.y(v) - py)])
          .sort((a, b) => a[1] - b[1])[0];
        if (near && near[1] <= 10) {
          if (near[0] === "entry" && node("orderType").value === "MARKET")
            return;
          dragging = near[0];
          pinned = [geom.lo, geom.hi];
          el.setPointerCapture(e.pointerId);
          updateTarget();
          invalidate();
        }
      };
      el.onpointermove = (e) => {
        if (!geom) return;
        const [px, py] = point(e);
        cursor = {
          i: Math.max(
            0,
            Math.min(geom.n - 1, Math.floor((px / geom.plot) * geom.n)),
          ),
          osc,
          py,
        };
        if (dragging && !osc) {
          const v = geom.hi - ((py - 5) / (geom.h - 12)) * (geom.hi - geom.lo);
          if (dragging === "target") node("draftMode").value = "price";
          put(ids[dragging], Math.max(0.000002, v));
          updateTarget();
          invalidate(
            dragging === "target"
              ? "Custom price selected · exit policy unchanged. Review again."
              : undefined,
          );
        }
        charts();
      };
      el.onpointerup = el.onpointercancel = () => {
        dragging = null;
        pinned = null;
        charts();
      };
      el.onpointerleave = () => {
        if (!dragging) redraw();
      };
    }
    node("draftForm").oninput = () => {
      updateTarget();
      invalidate();
      charts();
    };
    node("draftSide").onchange = reset;
    node("draftForm").onsubmit = validate;
    node("resetDraft").onclick = reset;
    for (const id of ["show4H", "show1D"]) node(id).onchange = charts;
    listLevels();
    node("manualForm").onsubmit = (e) => {
      e.preventDefault();
      const v = val("manualPrice");
      if (!Number.isFinite(v) || v <= 0) return;
      if (levels.length >= 16) {
        show("Remove a level before adding another (16 maximum).");
        return;
      }
      if (!levels.includes(v)) levels.push(v);
      node("manualPrice").value = "";
      saveLevels();
    };
  }
  return {
    bind,
    windowBars,
    overlays,
    viewport,
    readout,
    controls,
    offline(message) {
      marketKey = "offline";
      invalidate(message);
      node("chartTrade").disabled = true;
      node("chartClose").disabled = true;
      node("previewDraft").disabled = true;
    },
  };
})();
