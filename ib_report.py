"""Account read-out + alert emails for ib_listener.py — READ-ONLY.

collect()        one pass over the account: NLV / margin (accountSummary), per-leg and
                 account P/L (reqPnL / reqPnLSingle) and, for option legs, model Greeks +
                 underlying price from DELAYED market data (the account has no real-time
                 subscriptions; IB's delayed feed still carries model Greeks). Every
                 subscription is cancelled again after a few seconds.
summary_email()  the close summary: table-first HTML.
check_triggers() daily price/risk alert rules (thresholds in ib_alerts.json), each fired at
                 most once per leg per day; state kept in portfolio/.alert_state.json.

    python ib_report.py --dry-run   # connect, build today's summary, write HTML, no email
    python ib_report.py             # same, and email it
"""
import argparse
import json
import math
import os
from datetime import date, datetime
from html import escape
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
CONFIG = "ib_alerts.json"
STATE = "portfolio/.alert_state.json"
REPORTS = "portfolio/reports"
MD_BATCH = 90                       # stay under IB's 100 market-data lines

DEFAULTS = {"near_strike_pct": 3, "summary_flag_pct": 5,
            "leg_move_usd": 5000, "cushion_min_pct": 25, "expiring_days": 7,
            "top_movers": 8, "closest_short_legs": 15, "send_close_summary": True,
            "send_intraday_alerts": True}


def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG):
        with open(CONFIG) as f:
            cfg.update({k: v for k, v in json.load(f).items() if not k.startswith("_")})
    return cfg


def num(x):
    """IB sends unset doubles as nan or 1.7976931348623157e308."""
    if x is None:
        return None
    x = float(x)
    return None if math.isnan(x) or abs(x) > 1e300 else x


# ---------------------------------------------------------------- collect

def collect(ib, account, qualified):
    """`qualified` caches conId -> qualified contract between calls."""
    summary = {v.tag: v.value for v in ib.accountSummary(account)}
    positions = [p for p in ib.positions(account) if p.position]
    acct_pnl = ib.reqPnL(account)
    pnls = {p.contract.conId: ib.reqPnLSingle(account, "", p.contract.conId) for p in positions}

    opts = [p.contract for p in positions if p.contract.secType in ("OPT", "FOP")]
    todo = [c for c in opts if c.conId not in qualified]
    for c in todo:
        c.exchange = "SMART" if c.secType == "OPT" else ""
    if todo:
        for c in ib.qualifyContracts(*todo):
            qualified[c.conId] = c
    ib.reqMarketDataType(3)                     # delayed (free) — includes model Greeks
    greeks = {}
    for i in range(0, len(opts), MD_BATCH):
        tickers = [ib.reqMktData(qualified[c.conId], "", False, False)
                   for c in opts[i:i + MD_BATCH] if c.conId in qualified]
        ib.sleep(8)
        for t in tickers:
            g = t.modelGreeks
            if g:
                greeks[t.contract.conId] = g
            ib.cancelMktData(t.contract)
    if not opts:
        ib.sleep(4)                             # let the P/L pushes arrive

    legs = []
    for p in positions:
        c, pnl = p.contract, pnls[p.contract.conId]
        mult = float(c.multiplier or 1)
        qty = p.position
        value = num(pnl.value)
        g = greeks.get(c.conId)
        price = value / (qty * mult) if value and qty else None
        if c.secType in ("OPT", "FOP"):
            und = num(g.undPrice) if g else None
            delta, theta, vega = ((num(g.delta), num(g.theta), num(g.vega)) if g
                                  else (None, None, None))
        else:                                   # stock / future: delta 1 per unit
            und, delta, theta, vega = price, 1.0, 0.0, 0.0
        e = c.lastTradeDateOrContractMonth
        expiry = date(int(e[:4]), int(e[4:6]), int(e[6:8])) if len(e or "") >= 8 else None
        leg = {
            "con_id": c.conId, "sec_type": c.secType, "symbol": c.symbol,
            "local_symbol": c.localSymbol, "expiry": expiry, "strike": c.strike,
            "right": c.right if c.secType in ("OPT", "FOP") else "",
            "multiplier": mult, "qty": qty, "avg_cost": p.avgCost, "value": value,
            "price": price, "daily_pnl": num(pnl.dailyPnL),
            "unrealized_pnl": num(pnl.unrealizedPnL), "realized_pnl": num(pnl.realizedPnL),
            "und_price": und, "delta": delta,
            "iv": num(g.impliedVol) if g else None,
        }
        units = qty * mult
        leg["delta_usd"] = delta * units * und if delta is not None and und else None
        leg["theta_usd"] = theta * units if theta is not None else None
        leg["vega_usd"] = vega * units if vega is not None else None
        leg["otm_pct"] = otm_pct(leg)
        leg["dte"] = (expiry - date.today()).days if expiry else None
        leg["name"] = leg_name(leg)
        legs.append(leg)
    ib.cancelPnL(account)
    for cid in pnls:
        ib.cancelPnLSingle(account, "", cid)

    def f(tag):
        return num(summary.get(tag))
    return {
        "time": datetime.now(ET), "account": account, "legs": legs,
        "net_liq": f("NetLiquidation"), "excess_liq": f("ExcessLiquidity"),
        "maint_margin": f("MaintMarginReq"), "init_margin": f("InitMarginReq"),
        "cushion_pct": f("Cushion") * 100 if f("Cushion") is not None else None,
        "daily_pnl": num(acct_pnl.dailyPnL), "unrealized_pnl": num(acct_pnl.unrealizedPnL),
        "realized_pnl": num(acct_pnl.realizedPnL),
        "greeks_found": len(greeks), "options": len(opts),
    }


def otm_pct(leg):
    """% the underlying can move before the strike is touched; negative = ITM."""
    und, k = leg["und_price"], leg["strike"]
    if not leg["right"] or not und or not k:
        return None
    return ((und - k) if leg["right"] == "P" else (k - und)) / und * 100


def root(symbol):
    """FUBO1 (adjusted option) -> FUBO."""
    return symbol.rstrip("0123456789") or symbol


def leg_name(leg):
    if not leg["right"]:
        return leg["local_symbol"] if leg["sec_type"] == "FUT" else leg["symbol"]
    exp = leg["expiry"].strftime("%b%d'%y") if leg["expiry"] else ""
    return f"{leg['symbol']} {exp} {leg['strike']:,g}{leg['right']}"


# ---------------------------------------------------------------- formatting

def money(x, sign=False):
    if x is None:
        return "–"
    return f"{x:+,.0f}" if sign else f"{x:,.0f}"


def pct(x, sign=False):
    return "–" if x is None else (f"{x:+.1f}%" if sign else f"{x:.1f}%")


def table(headers, rows, align=None):
    """rows: list of lists of (already formatted) strings; a row may be ('!', [...]) to flag it."""
    th = "".join(f'<th style="padding:4px 8px;border-bottom:2px solid #444;text-align:'
                 f'{"left" if i == 0 else "right"}">{escape(h)}</th>' for i, h in enumerate(headers))
    body = []
    for r in rows:
        flag = isinstance(r, tuple)
        cells = r[1] if flag else r
        style = "background:#fde2e1;" if flag else ""
        tds = "".join(f'<td style="padding:3px 8px;border-bottom:1px solid #ddd;text-align:'
                      f'{"left" if i == 0 else "right"}">{escape(str(c))}</td>'
                      for i, c in enumerate(cells))
        body.append(f'<tr style="{style}">{tds}</tr>')
    return ('<table style="border-collapse:collapse;font:13px -apple-system,Helvetica,Arial;'
            f'margin:4px 0 16px">{"<tr>" + th + "</tr>"}{"".join(body)}</table>')


def text_table(headers, rows):
    rows = [r[1] if isinstance(r, tuple) else r for r in rows]
    w = [max(len(str(x)) for x in col) for col in zip(headers, *rows)] if rows else [len(h) for h in headers]
    line = lambda r: "  ".join(str(c).ljust(w[i]) for i, c in enumerate(r))
    return "\n".join([line(headers)] + [line(r) for r in rows])


def section(title, headers, rows, note=""):
    html = f'<h3 style="font:600 15px -apple-system,Helvetica,Arial;margin:14px 0 4px">{escape(title)}</h3>'
    if note:
        html += f'<div style="font:12px -apple-system,Helvetica,Arial;color:#666">{escape(note)}</div>'
    html += table(headers, rows) if rows else '<div style="font:13px Arial;color:#666">(none)</div>'
    text = f"\n== {title} ==\n" + (text_table(headers, rows) if rows else "(none)")
    return html, text


def wrap(title, parts, footer):
    html = ('<div style="max-width:860px">'
            f'<h2 style="font:600 18px -apple-system,Helvetica,Arial;margin:0 0 6px">{escape(title)}</h2>'
            + "".join(h for h, _ in parts)
            + f'<div style="font:11px Arial;color:#888;margin-top:12px">{escape(footer)}</div></div>')
    text = title + "\n" + "\n".join(t for _, t in parts) + "\n\n" + footer
    return html, text


# ---------------------------------------------------------------- sections

def account_section(d):
    rows = [["Net liquidation (NLV)", money(d["net_liq"])],
            ["Day P/L", money(d["daily_pnl"], True)],
            ["Unrealized P/L", money(d["unrealized_pnl"], True)],
            ["Excess liquidity (loss room before a margin call)", money(d["excess_liq"])],
            ["Maintenance margin", money(d["maint_margin"])],
            ["Margin cushion", pct(d["cushion_pct"])]]
    return section("Account", ["Item", "Value"], rows)


def underlying_section(d):
    groups = {}
    for leg in d["legs"]:
        groups.setdefault(root(leg["symbol"]), []).append(leg)
    nlv = d["net_liq"] or 0

    def tot(legs, k):
        vals = [l[k] for l in legs if l[k] is not None]
        return sum(vals) if vals else None
    rows = []
    for sym, legs in sorted(groups.items(), key=lambda kv: -abs(tot(kv[1], "delta_usd") or 0)):
        dl = tot(legs, "delta_usd")
        rows.append([sym, len(legs), money(dl), pct(dl / nlv * 100 if dl is not None and nlv else None, True),
                     money(tot(legs, "theta_usd"), True), money(tot(legs, "vega_usd"), True),
                     money(tot(legs, "daily_pnl"), True), money(tot(legs, "unrealized_pnl"), True)])
    dl = tot(d["legs"], "delta_usd")
    rows.append(("!", ["Total", len(d["legs"]), money(dl),
                       pct(dl / nlv * 100 if dl is not None and nlv else None, True),
                       money(tot(d["legs"], "theta_usd"), True), money(tot(d["legs"], "vega_usd"), True),
                       money(tot(d["legs"], "daily_pnl"), True), money(tot(d["legs"], "unrealized_pnl"), True)]))
    note = ("$Delta = dollar exposure, as if you held that much of the underlying (a 1% move "
            "makes ~1% of $Delta). Theta = time decay earned per day. Vega = P/L per 1-point "
            "rise in implied volatility.")
    return section("By underlying: Greeks and P/L", ["Underlying", "Legs", "$Delta", "% of NLV",
                                                   "Theta/day", "Vega/1vol", "Day P/L",
                                                   "Unrealized"], rows, note)


def short_leg_section(d, cfg):
    """One row per (underlying, strike, right): ladders of the same strike collapse."""
    groups = {}
    for l in d["legs"]:
        if l["right"] and l["qty"] < 0 and l["otm_pct"] is not None:
            groups.setdefault((root(l["symbol"]), l["strike"], l["right"]), []).append(l)
    rows_data = []
    for (sym, k, r), legs in groups.items():
        near = min(legs, key=lambda l: l["dte"] if l["dte"] is not None else 1e9)
        otm = min(l["otm_pct"] for l in legs)
        rows_data.append((otm, [f"{sym} {k:,g}{r}", len(legs), f"{sum(l['qty'] for l in legs):g}",
                                f"{near['und_price']:,.2f}", pct(otm, True), near["dte"],
                                money(sum(l["daily_pnl"] or 0 for l in legs), True)]))
    rows_data.sort(key=lambda x: x[0])
    flag = cfg["summary_flag_pct"]
    rows = []
    for otm, cells in rows_data[:cfg["closest_short_legs"]]:
        state = "ITM" if otm < 0 else (f"<{flag}%" if otm < flag else "")
        cells.insert(6, state)
        rows.append(("!", cells) if state else cells)
    note = (f"Ladders on the same strike are one row. To strike = how far the underlying can move "
            f"against you before the strike; negative = already ITM. Red = ITM or within {flag}% "
            f"(some deep-ITM legs are by design, e.g. covered calls and hedge calls).")
    return section("Short legs: distance to strike", ["Strike", "Expiries", "Total qty",
                                                    "Underlying", "To strike", "Nearest DTE",
                                                    "Status", "Day P/L"], rows, note)


def expiring_section(d, cfg):
    legs = sorted((l for l in d["legs"] if l["right"] and l["dte"] is not None
                   and l["dte"] <= cfg["expiring_days"]), key=lambda l: l["dte"])
    rows = [[l["name"], f"{l['qty']:g}", l["dte"], pct(l["otm_pct"], True),
             "ITM" if (l["otm_pct"] or 0) < 0 else "OTM"] for l in legs]
    return section(f"Expiring within {cfg['expiring_days']} days",
                   ["Leg", "Qty", "DTE", "To strike", "Status"], rows)


def movers_section(d, cfg):
    legs = sorted((l for l in d["legs"] if l["daily_pnl"] is not None),
                  key=lambda l: -abs(l["daily_pnl"]))[:cfg["top_movers"]]
    rows = [[l["name"], f"{l['qty']:g}", money(l["daily_pnl"], True), money(l["unrealized_pnl"], True)]
            for l in legs]
    return section("Top P/L movers today", ["Leg", "Qty", "Day P/L", "Unrealized"], rows)


CHANGE_HEADERS = ["Change", "Contract", "Qty before", "Qty after", "Avg price", "Note"]
FILL_HEADERS = ["Time", "Action", "Qty", "Contract", "Price", "Notional $", "Commission",
                "Realized P/L", "Position now"]


def contract_name(symbol, sec_type, expiry="", strike=0, right="", local_symbol="",
                  trading_class=""):
    """NVDA Dec18'26 160P · ES(EW) Dec04'26 7,600P · CLZ7 · NVDA"""
    if sec_type in ("OPT", "FOP") and len(expiry or "") >= 8:
        exp = date(int(expiry[:4]), int(expiry[4:6]), int(expiry[6:8])).strftime("%b%d'%y")
        cls = f"({trading_class})" if sec_type == "FOP" and trading_class else ""
        return f"{symbol}{cls} {exp} {strike:,g}{right}"
    return local_symbol if sec_type == "FUT" else symbol


def fill_rows(fills, positions_now):
    """fills: ib_insync Fill objects. positions_now: {conId: qty} after the fills.
    Walks backwards from the current position so each fill says whether it opened or closed."""
    pos = dict(positions_now)
    rows = []
    for fl in sorted(fills, key=lambda x: x.execution.time, reverse=True):
        c, e, cr = fl.contract, fl.execution, fl.commissionReport
        signed = e.shares if e.side == "BOT" else -e.shares
        after = pos.get(c.conId, 0)
        before = after - signed
        pos[c.conId] = before
        verb = "BUY" if signed > 0 else "SELL"
        effect = ("to open" if abs(after) > abs(before) else "to close")
        if before and after and (before > 0) != (after > 0):
            effect = "flip"
        mult = float(c.multiplier or 1)
        rows.append([f"{e.time.astimezone(ET):%H:%M:%S}", f"{verb} {effect}", f"{e.shares:g}",
                     contract_name(c.symbol, c.secType, c.lastTradeDateOrContractMonth, c.strike,
                                   c.right, c.localSymbol, c.tradingClass),
                     f"{e.price:,.4g}" if e.price < 1 else f"{e.price:,.2f}",
                     money(e.shares * e.price * mult),
                     f"{num(cr.commission):,.2f}" if cr and num(cr.commission) else "–",
                     money(num(cr.realizedPNL), True) if cr and num(cr.realizedPNL) else "–",
                     f"{before:g} → {after:g}"])
    return list(reversed(rows))


def activity_section(fills, changes):
    """fills: rows from todays_fills(); changes: CHANGE_HEADERS rows."""
    html, text = section("Today's fills", ["Time", "Action", "Qty", "Contract", "Price",
                                           "Commission"], list(fills))
    if changes:
        h2, t2 = section("Position changes today", CHANGE_HEADERS, list(changes))
        html, text = html + h2, text + t2
    return html, text


def trade_alert_email(fills, changes):
    """Immediate email for fills / position changes: every fill and every change on its own row."""
    parts = []
    if fills:
        parts.append(section("Fills", FILL_HEADERS, fills,
                             "Action = buy/sell and whether it opened or closed (from the position "
                             "before → after). Notional = qty × price × multiplier."))
    if changes:
        parts.append(section("Position changes", CHANGE_HEADERS, changes,
                             "Positions that appeared, disappeared or changed size. A leg that "
                             "disappears without a fill is usually an exercise / assignment / expiry."))
    first = fills[0] if fills else None
    head = (f"{first[1]} {first[2]} {first[3]} @ {first[4]}" if first
            else f"{changes[0][0]} {changes[0][1]}")
    counts = f"{len(fills)} fill{'s' * (len(fills) != 1)}, {len(changes)} position change" \
             f"{'s' * (len(changes) != 1)}"
    subject = f"[IB alert] {head}" + (f" ({counts})" if len(fills) + len(changes) > 1 else "")
    stamp = f"{datetime.now(ET):%m/%d %H:%M}"
    html, text = wrap(f"Fills & position changes · {stamp} ET", parts,
                      f"{stamp} ET · ib_listener.py, read-only")
    return subject, html, text


def footer(d):
    return (f"{d['time']:%Y-%m-%d %H:%M} ET · account {d['account']} · ib_listener.py, read-only. "
            f"Option Greeks and underlying prices are IB 15-minute delayed data "
            f"({d['greeks_found']}/{d['options']} legs). Not investment advice.")


def summary_email(d, cfg, fills=(), changes=(), alerts=None):
    """alerts: check_triggers() rows (open → close); None = not computed (manual run)."""
    parts = ([section("Alerts today (open → close)", ["Alert", "Leg", "Detail"], alerts,
                      f"Short legs that moved into a worse zone since the open (within "
                      f"{cfg['near_strike_pct']}% of strike, or ITM), single legs with a day "
                      f"P/L over ${cfg['leg_move_usd']:,}, and margin cushion under "
                      f"{cfg['cushion_min_pct']}%.")] if alerts is not None else [])
    parts += [account_section(d), underlying_section(d), short_leg_section(d, cfg),
             expiring_section(d, cfg), activity_section(list(fills), list(changes)),
             movers_section(d, cfg)]
    flag = f"⚠ {len(alerts)} alert{'s' * (len(alerts) != 1)} · " if alerts else ""
    subject = (f"[IB close] {flag}{d['time']:%m/%d} day {money(d['daily_pnl'], True)} · "
               f"NLV {money(d['net_liq'])} · Cushion {pct(d['cushion_pct'])}")
    html, text = wrap(f"Close summary {d['time']:%Y-%m-%d}", parts, footer(d))
    return subject, html, text


# ---------------------------------------------------------------- intraday triggers

def _load_state():
    today = date.today().isoformat()
    try:
        with open(STATE) as f:
            s = json.load(f)
        if s.get("date") == today:
            return s
    except (OSError, ValueError):
        pass
    return {"date": today, "fired": [], "zone": {}}


def _save_state(s):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w") as f:
        json.dump(s, f)


def check_triggers(d, cfg):
    """Return alert rows [what, leg, detail]. A leg's strike zone (far / near / ITM) is
    remembered, so only a move INTO a worse zone alerts — legs that are deep ITM by
    design (covered calls, hedges) do not alert every check."""
    s = _load_state()
    first_check = not s["zone"]
    out = []

    def fire(key, row):
        if key not in s["fired"]:
            s["fired"].append(key)
            out.append(row)

    near = cfg["near_strike_pct"]
    for l in d["legs"]:
        if l["right"] and l["qty"] < 0 and l["otm_pct"] is not None:
            zone = 2 if l["otm_pct"] < 0 else (1 if l["otm_pct"] < near else 0)
            prev = s["zone"].get(str(l["con_id"]))
            s["zone"][str(l["con_id"])] = zone
            if not first_check and prev is not None and zone > prev:
                what = "Went ITM" if zone == 2 else f"Within {near}% of strike"
                fire(f"zone{zone}:{l['con_id']}",
                     [what, l["name"], f"underlying {l['und_price']:,.2f}, {pct(l['otm_pct'], True)} to strike"])
        if l["daily_pnl"] is not None and abs(l["daily_pnl"]) >= cfg["leg_move_usd"]:
            fire(f"move:{l['con_id']}",
                 ["Big single-leg move", l["name"], f"day P/L {money(l['daily_pnl'], True)}"])
    if d["cushion_pct"] is not None and d["cushion_pct"] < cfg["cushion_min_pct"]:
        fire("cushion", ["Margin cushion low", "Account",
                         f"cushion {pct(d['cushion_pct'])} (threshold {cfg['cushion_min_pct']}%), "
                         f"Excess liquidity {money(d['excess_liq'])}"])
    _save_state(s)
    return out


def alert_email(title, rows, d=None, headers=("Alert", "Leg", "Detail")):
    parts = [section(title, list(headers), rows)]
    if d:
        parts.append(account_section(d))
    stamp = f"{datetime.now(ET):%m/%d %H:%M}"
    html, text = wrap(f"{title} · {stamp} ET", parts,
                      footer(d) if d else f"{stamp} ET · ib_listener.py")
    return f"[IB alert] {title}", html, text


# ---------------------------------------------------------------- delivery

def deliver(subject, html, text, dry_run=False, name="email"):
    """Email it. A dry run writes the HTML to portfolio/reports/ instead (nothing is kept
    otherwise: the raw data lives in finance.db, the email is just a view of it)."""
    if not dry_run:
        from health_check import send_email     # reuses the .env SMTP settings
        send_email(subject, text, html=html)
        return None
    os.makedirs(REPORTS, exist_ok=True)
    path = f"{REPORTS}/{datetime.now(ET):%Y-%m-%d_%H%M}_{name}.html"
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"<html><head><meta charset='utf-8'><title>{escape(subject)}</title></head>"
                f"<body>{html}</body></html>")
    print(f"(dry run) {subject} -> {path}")
    return path


def todays_fills():
    import sqlite3
    from store import DB_PATH
    with sqlite3.connect(DB_PATH) as conn:
        try:
            rows = conn.execute(
                "SELECT time, symbol, local_symbol, sec_type, expiry, strike, opt_right, side, "
                "shares, price, commission FROM ib_executions WHERE substr(time,1,10)=? "
                "ORDER BY time", (date.today().isoformat(),)).fetchall()
        except sqlite3.OperationalError:
            return []
    return [[r[0][11:19], "BUY" if r[7] == "BOT" else "SELL", f"{r[8]:g}",
             contract_name(r[1], r[3], r[4], r[5] or 0, r[6], r[2]),
             f"{r[9]:,.2f}", f"{r[10]:,.2f}" if r[10] else "–"] for r in rows]


# ---------------------------------------------------------------- monthly performance

MONTHLY_STATE = "portfolio/.monthly_state.json"
MIN_DAYS = 20                        # below this, ratios are noise — shown as n/a


def _close_series(account, end):
    """[(date, NLV)] one point per day: that day's close snapshot (or its last snapshot)."""
    import sqlite3
    from store import DB_PATH
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT substr(snap_time,1,10) d, net_liq, kind FROM ib_account_snapshots "
            "WHERE account=? AND net_liq IS NOT NULL AND substr(snap_time,1,10)<=? "
            "ORDER BY snap_time", (account, end.isoformat())).fetchall()
    by_day = {}
    for d, nlv, kind in rows:                   # a close snapshot wins over open/manual
        if kind == "close" or by_day.get(d, ("", ""))[1] != "close":
            by_day[d] = (nlv, kind)
    return [(date.fromisoformat(d), v[0]) for d, v in sorted(by_day.items())]


def _spy_closes(start, end):
    try:
        import yfinance as yf
        from datetime import timedelta
        h = yf.Ticker("SPY").history(start=(start - timedelta(days=7)).isoformat(),
                                     end=(end + timedelta(days=1)).isoformat(), auto_adjust=True)
        return {ix.date(): float(c) for ix, c in h["Close"].items()}
    except Exception:
        return {}


def _risk_free_pct(start, end):
    """Average 3-month T-bill (FRED DTB3, % per year) over the period; None if unreachable."""
    try:
        from dashboard import fetch_fred
        pts = [v for d, v in fetch_fred("DTB3") if start <= d <= end] or \
              [v for d, v in fetch_fred("DTB3")][-5:]
        return sum(pts) / len(pts) if pts else None
    except Exception:
        return None


def _drawdown(series):
    """Max peak-to-trough drop: (pct, peak_date, trough_date); pct negative."""
    peak_v, peak_d, worst = None, None, (0.0, None, None)
    for d, v in series:
        if peak_v is None or v > peak_v:
            peak_v, peak_d = v, d
        dd = v / peak_v - 1
        if dd < worst[0]:
            worst = (dd, peak_d, d)
    return worst


def _window_stats(pts, spy_on, rf_d, min_days):
    """Stats over a run of daily closes pts=[(date, NLV)] (first point = the base)."""
    rets = [(pts[i][0], pts[i][1] / pts[i - 1][1] - 1, pts[i][1] - pts[i - 1][1])
            for i in range(1, len(pts))]
    n = len(rets)
    if n == 0:
        return None
    spy_rets = []
    for i in range(1, len(pts)):
        a, b = spy_on(pts[i - 1][0]), spy_on(pts[i][0])
        spy_rets.append(b / a - 1 if a and b else None)
    mean = sum(r for _, r, _ in rets) / n
    vol = math.sqrt(sum((r - mean) ** 2 for _, r, _ in rets) / (n - 1)) if n > 1 else None
    dd_dev = math.sqrt(sum(min(0.0, r - rf_d) ** 2 for _, r, _ in rets) / n)
    enough = n >= min_days
    pairs = [(r, x) for (_, r, _), x in zip(rets, spy_rets) if x is not None]
    beta = None
    if enough and len(pairs) >= min_days:
        mr = sum(p[0] for p in pairs) / len(pairs)
        ms = sum(p[1] for p in pairs) / len(pairs)
        vs = sum((p[1] - ms) ** 2 for p in pairs)
        beta = sum((p[0] - mr) * (p[1] - ms) for p in pairs) / vs if vs else None
    s0, s1 = spy_on(pts[0][0]), spy_on(pts[-1][0])
    return {
        "n": n, "start": pts[0][0], "end": pts[-1][0], "nlv0": pts[0][1], "nlv1": pts[-1][1],
        "ret": pts[-1][1] / pts[0][1] - 1,
        "spy": s1 / s0 - 1 if s0 and s1 else None,
        "dd": _drawdown(pts),
        "worst": min(rets, key=lambda x: x[1]), "best": max(rets, key=lambda x: x[1]),
        "vol": vol * math.sqrt(252) if vol else None,
        "sharpe": (mean - rf_d) / vol * math.sqrt(252) if enough and vol else None,
        "sortino": (mean - rf_d) / dd_dev * math.sqrt(252) if enough and dd_dev else None,
        "beta": beta, "enough": enough, "rets": rets, "spy_rets": spy_rets,
    }


def monthly_email(account, year, month):
    """Monthly email: every metric for THIS MONTH and the LAST 3 MONTHS (~63 trading days,
    where ratios are far less noisy), plus max drawdown since tracking began."""
    from datetime import timedelta
    start = date(year, month, 1)
    end = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    full = _close_series(account, end)
    prior = [p for p in full if p[0] < start]
    m_pts = ([prior[-1]] if prior else []) + [p for p in full if p[0] >= start]
    if len(m_pts) < 2:
        return None
    q_start = date(start.year - (start.month <= 2), (start.month - 3) % 12 + 1, 1)
    q_prior = [p for p in full if p[0] < q_start]
    q_pts = ([q_prior[-1]] if q_prior else []) + [p for p in full if p[0] >= q_start]
    label = start.strftime("%B %Y")

    spy = _spy_closes(q_pts[0][0], end)
    spy_days = sorted(spy)

    def spy_on(d):
        prev = [x for x in spy_days if x <= d]
        return spy[prev[-1]] if prev else None
    rf_pct = _risk_free_pct(q_start, end)
    rf_d = (rf_pct or 0) / 100 / 252
    M = _window_stats(m_pts, spy_on, rf_d, MIN_DAYS)
    Q = _window_stats(q_pts, spy_on, rf_d, 55)     # ~3 months; n/a until there's that much
    dd_all = _drawdown(full)

    def na(st, need):
        return f"n/a ({st['n']}/{need} days)"

    def ratio(st, k, need):
        return f"{st[k]:.2f}" if st[k] is not None else na(st, need)

    def dd_txt(x):
        return f"{x[0] * 100:.1f}% ({x[1]:%b %d} → {x[2]:%b %d})" if x[1] else "0.0%"

    def day_txt(x):
        return f"{x[0]:%b %d}: {pct(x[1] * 100, True)} ({money(x[2], True)})"

    def pair(fn):
        return [fn(M, MIN_DAYS), fn(Q, 55)]
    rows = [
        ["Period"] + pair(lambda st, _: f"{st['start']:%b %d} → {st['end']:%b %d} ({st['n']} days)"),
        ["NLV start → end"] + pair(lambda st, _: f"{money(st['nlv0'])} → {money(st['nlv1'])}"),
        ["Return"] + pair(lambda st, _: pct(st["ret"] * 100, True)),
        ["SPY return"] + pair(lambda st, _: pct(st["spy"] * 100, True) if st["spy"] is not None else "–"),
        ["Excess vs SPY"] + pair(lambda st, _: pct((st["ret"] - st["spy"]) * 100, True)
                                  if st["spy"] is not None else "–"),
        ["Max drawdown"] + pair(lambda st, _: dd_txt(st["dd"])),
        ["Worst day"] + pair(lambda st, _: day_txt(st["worst"])),
        ["Best day"] + pair(lambda st, _: day_txt(st["best"])),
        ["Volatility (annualized)"] + pair(lambda st, _: pct(st["vol"] * 100) if st["vol"] else "–"),
        ["Sortino (annualized)"] + pair(lambda st, need: ratio(st, "sortino", need)),
        ["Sharpe (annualized)"] + pair(lambda st, need: ratio(st, "sharpe", need)),
        ["Beta to SPY"] + pair(lambda st, need: ratio(st, "beta", need)),
        ("!", ["Max drawdown since tracking began", dd_txt(dd_all), ""]),
    ]
    note = ("Last 3 months ≈ 63 trading days: use it for Sortino / Sharpe / beta, since one month "
            "is too short and one bad day swings them. Max drawdown and worst day matter most for "
            "a short-option book (steady small gains, a few big losing days, which Sharpe "
            "under-states). Risk-free = " + (f"{rf_pct:.2f}%/yr, 3-month T-bill (FRED DTB3)."
                                              if rf_pct is not None else "0% (FRED unreachable)."))
    daily, peak = [], None
    for (d, r, _), sr in zip(M["rets"], M["spy_rets"]):
        v = dict(m_pts)[d]
        peak = max(peak or m_pts[0][1], v)
        daily.append([f"{d:%a %b %d}", money(v), pct(r * 100, True),
                      pct(sr * 100, True) if sr is not None else "–", pct((v / peak - 1) * 100)])
    parts = [section(f"Performance · {label}", ["Metric", "This month", "Last 3 months"], rows, note),
             section("Daily closes this month", ["Date", "NLV", "Day %", "SPY %", "From peak"], daily)]
    q_sortino = f"{Q['sortino']:.2f}" if Q["sortino"] is not None else "n/a"
    subject = (f"[IB monthly] {label}: {pct(M['ret'] * 100, True)} · "
               f"max DD {M['dd'][0] * 100:.1f}% · Sortino(3m) {q_sortino}")
    footer_txt = (f"Account {account} · from ib_listener.py daily close snapshots (read-only). "
                  "Returns are NLV changes: a deposit or withdrawal shows up as a gain or loss "
                  "on that day. Not investment advice.")
    html, text = wrap(f"Monthly performance · {label}", parts, footer_txt)
    return subject, html, text


def monthly_due(today):
    """(year, month) of last month if its report hasn't been sent yet, else None."""
    y, m = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
    key = f"{y}-{m:02d}"
    try:
        with open(MONTHLY_STATE) as f:
            if json.load(f).get("last_sent", "") >= key:
                return None
    except (OSError, ValueError):
        pass
    return y, m


def mark_monthly_sent(y, m):
    os.makedirs(os.path.dirname(MONTHLY_STATE), exist_ok=True)
    with open(MONTHLY_STATE, "w") as f:
        json.dump({"last_sent": f"{y}-{m:02d}"}, f)


if __name__ == "__main__":
    import sys
    from common import connect_ib, load_env
    load_env()
    ap = argparse.ArgumentParser(description="Build today's close summary now")
    ap.add_argument("--dry-run", action="store_true", help="write the HTML, don't email")
    ap.add_argument("--account", default=os.environ.get("IB_BOOK_ACCOUNT"))
    ap.add_argument("--monthly", metavar="YYYY-MM",
                    help="build that month's performance email from stored snapshots (no Gateway)")
    args = ap.parse_args()
    if args.monthly:
        y, m = map(int, args.monthly.split("-"))
        out = monthly_email(args.account, y, m)
        if not out:
            sys.exit("fewer than 2 daily closes stored for that month")
        deliver(*out, dry_run=args.dry_run, name="monthly")
        sys.exit(0)
    ib = connect_ib(12, timeout=30, readonly=True)
    acct = args.account
    if not acct:
        sys.exit("set IB_BOOK_ACCOUNT in .env (or pass --account)")
    data = collect(ib, acct, {})
    ib.disconnect()
    deliver(*summary_email(data, load_config(), todays_fills()), dry_run=args.dry_run,
            name="summary")
