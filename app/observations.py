"""Observed marks only. All inserts share the fill/monitor/close transaction."""

import json

SCHEMA = """
create table if not exists pnl_path(
 id {PK}, position_id bigint not null, ts {REAL} not null, price {REAL} not null,
 net {REAL} not null, equity_pct {REAL} not null);
create index if not exists pnl_path_cursor on pnl_path(position_id,id);
create index if not exists pnl_path_extreme on pnl_path(position_id,net,id);
create index if not exists events_order_cursor on events(order_id,id);
create table if not exists observed_outcomes(position_id bigint primary key, summary text not null)
"""


def observe(engine, pos, price, now):
    last = engine.s.one(
        "select ts,price from pnl_path where position_id=? order by id desc limit 1",
        (pos["id"],),
    )
    if last and (last["ts"], last["price"]) == (now, price):
        return
    net = engine.net_at(pos, price)
    engine.s.x(
        "insert into pnl_path(position_id,ts,price,net,equity_pct) values(?,?,?,?,?)",
        (pos["id"], now, price, net, 100 * net / pos["equity_at_request"]),
    )


def stats(store, pos):
    pid = pos["id"]
    saved = store.one(
        "select summary from observed_outcomes where position_id=?", (pid,)
    )
    if saved:
        return json.loads(saved["summary"])

    def extreme(direction):
        return store.one(
            f"select ts,price,net,equity_pct from pnl_path where position_id=? order by net {direction}, id {direction} limit 1",
            (pid,),
        )

    peak = extreme("desc")
    gap = store.one(
        "select 1 as n from events where order_id=? and kind='FEED_GAP' limit 1",
        (pos["order_id"],),
    )
    realized = pos.get("net_pnl")
    return dict(
        mfe=peak,
        mae=extreme("asc") if peak else None,
        gap=bool(gap),
        peak_profit=peak["net"] if peak else None,
        surrender=peak["net"] - realized
        if peak and peak["net"] > 0 and realized is not None
        else None,
        retention_pct=100 * realized / peak["net"]
        if peak and peak["net"] > 0 and realized is not None
        else None,
    )
