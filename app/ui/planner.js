/* Draft state is local to the page. The only request from this module is a read-only preview. */
const planner = (() => {
  let count = 64,
    offset = 0,
    cursor = null,
    geom = null,
    dragging = null,
    pinned = null;
  let initialized = false,
    revision = 0,
    validatedAt = 0,
    marketKey = "",
    levels = [];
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
    return Object.entries(ids)
      .map(([k, id]) => [k, val(id)])
      .filter(([, v]) => v > 0);
  }
  function invalidate(msg = "Draft changed · validate again.") {
    revision++;
    validatedAt = 0;
    node("planMetrics").replaceChildren();
    text("previewStatus", msg);
  }
  function updateTarget() {
    const m = mode(),
      last = state?.series.at(-1),
      e = val("draftEntry"),
      s = val("draftStop"),
      f = state?.fee_rate,
      dir = sign();
    node("draftTarget").readOnly = m !== "price";
    if (m === "band") put("draftTarget", dir === 1 ? last?.upper : last?.lower);
    if (m === "ratio")
      put(
        "draftTarget",
        (e * (dir + f) + val("draftRR") * (Math.abs(e - s) + f * (e + s))) /
          (dir - f),
      );
  }
  function reset() {
    if (!state?.mark) return;
    const e = state.mark;
    put("draftEntry", e);
    put("draftStop", e * (1 - sign() * 0.04));
    put("draftTarget", e * (1 + sign() * 0.08));
    updateTarget();
    initialized = true;
    invalidate("Drag a draft line, or validate these prices.");
    charts();
  }
  function controls(s) {
    if (!initialized && s.mark) reset();
    const key = [
      s.equity,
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
    node("previewDraft").disabled = !s.fresh;
    if (validatedAt && s.as_of - validatedAt > 30)
      invalidate("Preview expired · validate again.");
    const avg = s.series.at(-1)?.avg;
    text(
      "avgRule",
      `RSI-SMA14: ${fmt(avg)}. Its reversal is scored; a separate threshold and lookback are unspecified and not scored.`,
    );
    const events = s.diary || [];
    node("diary").replaceChildren();
    if (!events.length) text("diary", "No active order or position events.");
    for (const event of events) {
      let d = {};
      try {
        d = JSON.parse(event.details);
      } catch {}
      const row = document.createElement("p");
      const value = d.price ?? d.to ?? d.risk;
      row.textContent = `${utc(event.ts)} UTC · ${event.kind.replaceAll("_", " ").toLowerCase()}${value == null ? "" : " · " + (typeof value === "number" ? fmt(value) : value)}`;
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
  function viewport(bounds) {
    if (pinned) return pinned;
    const values = draftLines().map(([, v]) => v);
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
      for (const s of visible) {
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
    const b = d[cursor?.i];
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
      localStorage.setItem("sophia:v11:eth-levels", JSON.stringify(levels));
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
    invalidate("Validating against the pilot…");
    const version = revision;
    const body = {
      side: node("draftSide").value,
      entry: val("draftEntry"),
      stop: val("draftStop"),
      mode: mode(),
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
      text(
        "previewStatus",
        `Validated ${utc(r.as_of)} UTC · snapshot only${r.blockers.length ? " · " + r.blockers.join("; ") : ""}`,
      );
      fields("planMetrics", [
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
  function bind() {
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
          zoom(e.deltaY > 0 ? 1.25 : 0.8);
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
          dragging = near[0];
          pinned = [geom.lo, geom.hi];
          el.setPointerCapture(e.pointerId);
          if (dragging === "target") node("draftMode").value = "price";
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
          put(ids[dragging], Math.max(0.000002, v));
          updateTarget();
          invalidate();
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
      invalidate();
      updateTarget();
      charts();
    };
    node("draftSide").onchange = reset;
    node("draftForm").onsubmit = validate;
    node("resetDraft").onclick = reset;
    for (const id of ["show4H", "show1D"]) node(id).onchange = charts;
    try {
      const a = JSON.parse(localStorage.getItem("sophia:v11:eth-levels"));
      if (Array.isArray(a))
        levels = a.filter((v) => Number.isFinite(v) && v > 0).slice(0, 16);
    } catch {}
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
    offline() {
      invalidate("Pilot unavailable · preview locked.");
      node("previewDraft").disabled = true;
    },
  };
})();
