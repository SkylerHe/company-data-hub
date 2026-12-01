"""Market-hours IBKR account listener — READ-ONLY.

Connects to an already-logged-in IB Gateway with readonly=True and never places,
modifies or cancels an order. Runs weekdays ~9:25-16:15 ET (launchd), then exits.

What it does, all event-driven (no market-data streaming):
  * execDetailsEvent  -> every fill goes into `ib_executions` (idempotent on exec_id)
  * positionEvent     -> every position change goes into `ib_position_events`,
                         and the positions book is refreshed a minute later
  * snapshots at OPEN (9:35) and CLOSE (16:05): positions + per-leg daily /
    unrealized P/L (reqPnLSingle, subscribed only for a few seconds) and account
    P/L (reqPnL) -> `ib_position_snapshots` / `ib_account_pnl` + a CSV in
    portfolio/snapshots/
  * after each snapshot / position change: rewrites portfolio/open-positions.csv
    and the expiry calendar + header of open-positions.md (hand-written strategy
    notes are kept); legs that vanished are appended to closed-positions.*
  * disconnects (sleep, Gateway restart, weekly re-login) -> retries every 30s;
    if it stays down a macOS notification asks for a Gateway login (2FA is only
    ever done by the person, in Gateway).

    python ib_listener.py               # run until 16:15 ET (what launchd calls)
    python ib_listener.py --snapshot-now  # connect, one snapshot + book refresh, exit
"""
import argparse
import csv
import os
import re
import sqlite3
import subprocess
import sys
from datetime import date, datetime, time as dtime
from zoneinfo import ZoneInfo

from ib_insync import IB

from common import IB_HOST, IB_PORT, gateway_reachable, load_env
import ib_report as rpt
from store import DB_PATH

CLIENT_ID = 11                      # scrapers use 1/2/7 — keep the listener on its own id
ET = ZoneInfo("America/New_York")
OPEN_SNAP, CLOSE_SNAP, STOP = dtime(9, 35), dtime(16, 5), dtime(16, 15)
TICK = 30                           # seconds between housekeeping checks
NOTIFY_AFTER_FAILS = 4              # ~2 min down before asking for a Gateway login
BOOK = "portfolio"
OPEN_CSV, OPEN_MD = f"{BOOK}/open-positions.csv", f"{BOOK}/open-positions.md"
CLOSED_CSV, CLOSED_MD = f"{BOOK}/closed-positions.csv", f"{BOOK}/closed-positions.md"
TYPE = {"STK": "Stock", "FUT": "Future"}


def log(msg):
    print(f"{datetime.now(ET):%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def notify(title, msg):
    """macOS banner; silently skipped elsewhere."""
    script = f'display notification "{msg}" with title "{title}" sound name "Glass"'
    try:
        subprocess.run(["osascript", "-e", script], timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


# ---------------------------------------------------------------- storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS ib_executions (
  exec_id TEXT PRIMARY KEY, time TEXT, account TEXT, con_id INTEGER, sec_type TEXT,
  symbol TEXT, local_symbol TEXT, expiry TEXT, strike REAL, opt_right TEXT,
  multiplier TEXT, side TEXT, shares REAL, price REAL, order_id INTEGER,
  commission REAL);
CREATE TABLE IF NOT EXISTS ib_position_events (
  time TEXT, account TEXT, con_id INTEGER, sec_type TEXT, symbol TEXT,
  local_symbol TEXT, expiry TEXT, strike REAL, opt_right TEXT, position REAL,
  avg_cost REAL);
CREATE TABLE IF NOT EXISTS ib_position_snapshots (
  snap_time TEXT, kind TEXT, account TEXT, con_id INTEGER, sec_type TEXT,
  symbol TEXT, local_symbol TEXT, expiry TEXT, strike REAL, opt_right TEXT,
  multiplier REAL, position REAL, avg_cost REAL, value REAL, daily_pnl REAL,
  unrealized_pnl REAL, realized_pnl REAL, und_price REAL, delta REAL, iv REAL,
  delta_usd REAL, theta_usd REAL, vega_usd REAL, otm_pct REAL);
CREATE TABLE IF NOT EXISTS ib_account_snapshots (
  snap_time TEXT, kind TEXT, account TEXT, net_liq REAL, excess_liq REAL,
  maint_margin REAL, init_margin REAL, cushion_pct REAL, daily_pnl REAL,
  unrealized_pnl REAL, realized_pnl REAL);
"""


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    return conn


def save_fill(fill):
    c, e = fill.contract, fill.execution
    cr = fill.commissionReport
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO ib_executions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (e.execId, e.time.astimezone(ET).isoformat(), e.acctNumber, c.conId, c.secType,
             c.symbol, c.localSymbol, c.lastTradeDateOrContractMonth, c.strike, c.right,
             c.multiplier, e.side, e.shares, e.price, e.orderId,
             rpt.num(cr.commission) if cr and cr.commission else None))


# ---------------------------------------------------------------- snapshots

LEG_COLS = ["con_id", "sec_type", "symbol", "local_symbol", "expiry", "strike", "right",
            "multiplier", "qty", "avg_cost", "value", "daily_pnl", "unrealized_pnl",
            "realized_pnl", "und_price", "delta", "iv", "delta_usd", "theta_usd", "vega_usd",
            "otm_pct"]
ACCT_COLS = ["net_liq", "excess_liq", "maint_margin", "init_margin", "cushion_pct",
             "daily_pnl", "unrealized_pnl", "realized_pnl"]


def snapshot(d, kind):
    """Store one ib_report.collect() result (positions + P/L + Greeks + margin)."""
    now = d["time"].isoformat(timespec="seconds")
    rows = [[now, kind, d["account"]] + [l[c] for c in LEG_COLS] for l in d["legs"]]
    with db() as conn:
        conn.executemany(f"INSERT INTO ib_position_snapshots VALUES ({','.join('?' * 24)})",
                         [[x.isoformat() if isinstance(x, date) else x for x in r] for r in rows])
        conn.execute(f"INSERT INTO ib_account_snapshots VALUES ({','.join('?' * 11)})",
                     [now, kind, d["account"]] + [d[c] for c in ACCT_COLS])
    log(f"{kind} snapshot: {len(rows)} positions, NLV {d['net_liq']:,.0f}, "
        f"day P/L {d['daily_pnl'] or 0:,.0f}")


def taken_today(kind):
    with db() as conn:
        return conn.execute("SELECT 1 FROM ib_account_snapshots WHERE kind=? AND "
                            "substr(snap_time,1,10)=?", (kind, date.today().isoformat())
                            ).fetchone() is not None


# ---------------------------------------------------------------- positions book

def fmt(x, nd=2):
    """Plain decimal, no exponent, trailing zeros dropped (1542487, 102.97, 0.0148)."""
    return f"{x:.{nd}f}".rstrip("0").rstrip(".") if "." in f"{x:.{nd}f}" else f"{x:.{nd}f}"


def leg_key(root, typ, strike, expiry):
    return (root, typ, float(strike) if typ in ("Put", "Call") else None,
            expiry if typ != "Stock" else "")


def live_rows(ib, old, account):
    """Build open-positions.csv rows from live positions, keeping the hand-written
    columns (strategy, underlying label, underlying future) of legs already known."""
    today = date.today()
    roots_strategy = {k[0]: r["strategy"] for k, r in old.items()}
    out = []
    for p in ib.positions():
        if not p.position or (account and p.account != account):
            continue
        c = p.contract
        typ = TYPE.get(c.secType) or ("Put" if c.right == "P" else "Call")
        root = rpt.root(c.symbol)
        e = c.lastTradeDateOrContractMonth
        expiry = f"{e[:4]}-{e[4:6]}-{e[6:8]}" if e and typ != "Stock" else ""
        key = leg_key(root, typ, c.strike, expiry)
        prev = old.get(key, {})
        mult = float(c.multiplier or 1)
        avg = p.avgCost / mult
        qty = p.position
        opt = typ in ("Put", "Call")
        label = c.symbol if c.secType in ("OPT", "STK") else (
            f"{c.symbol} ({c.tradingClass})" if c.secType == "FOP" else c.localSymbol)
        out.append({
            "underlying_root": root,
            "strategy": prev.get("strategy") or roots_strategy.get(root, "新仓（待归类）"),
            "underlying": prev.get("underlying") or label,
            "type": typ, "strike": fmt(c.strike, 4) if opt else "", "expiry": expiry,
            "underlying_future": prev.get("underlying_future", ""),
            "qty": fmt(qty), "side": "Short" if qty < 0 else "Long",
            "avg_price": fmt(avg, 2 if abs(avg) >= 0.05 else 4),
            "multiplier": fmt(mult),
            "premium_usd": fmt(-qty * avg * mult) if opt else "",
            "cost_basis_usd": fmt(qty * avg * mult),
            "breakeven": (fmt(c.strike - avg if typ == "Put" else c.strike + avg,
                              2 if abs(avg) >= 0.05 else 4) if opt else ""),
            "put_assignment_notional_usd": (fmt(c.strike * mult * -qty)
                                            if typ == "Put" and qty < 0 else ""),
            "status": "今天到期" if expiry == today.isoformat() else f"持有（{today:%m/%d} API）",
            "last_seen": f"{today:%m/%d}", "how_closed": "", "why": "",
            "_key": key, "_order": prev.get("_order", 10_000), "_con_id": c.conId,
        })
    # new legs sit right after the last known leg of the same underlying
    last = {}
    for r in out:
        if r["_order"] < 10_000:
            last[r["underlying_root"]] = max(last.get(r["underlying_root"], -1), r["_order"])
    for r in out:
        if r["_order"] == 10_000:
            r["_order"] = last.get(r["underlying_root"], 9_000) + 0.5
    return sorted(out, key=lambda r: (r["_order"], r["expiry"], r["strike"]))


def read_old_book():
    if not os.path.exists(OPEN_CSV):
        return [], {}
    with open(OPEN_CSV, encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields = [h for h in reader.fieldnames or [] if not h.startswith("_")]
        rows = list(reader)
    old = {}
    for i, r in enumerate(rows):
        r["_order"] = i
        old[leg_key(r["underlying_root"], r["type"], r["strike"] or 0, r["expiry"])] = r
    return fields, old


def calendar_md(rows):
    today = date.today()
    by_day = {}
    for r in rows:
        if r["type"] in ("Put", "Call"):
            strike = f"{float(r['strike']):,g}"
            qty = f"{float(r['qty']):+g}"
            by_day.setdefault(r["expiry"], []).append(f"{r['underlying']} {strike} {r['type']} {qty}")
    lines = ["| 到期日 | 还剩几天 | 到期的腿 |", "|---|---|---|"]
    for d in sorted(by_day):
        dd = date.fromisoformat(d)
        lines.append(f"| {dd:%b %d '%y} | {(dd - today).days} | {'; '.join(by_day[d])} |")
    return "\n".join(lines)


CLOSED_EN = {"到期": "expired", "平仓（有成交）": "closed by a fill",
             "不在了（待确认）": "gone without a fill - check exercise/assignment"}


def closed_reason(r, fills_today):
    if r["_key"][3] and r["_key"][3] <= date.today().isoformat():
        return "到期", "到期日已到，持仓消失（作废、行权或指派，看对应股票/期货有没有变）"
    if r["_key"] in fills_today:
        return "平仓（有成交）", "今天有这条腿的成交记录，见 finance.db 的 ib_executions"
    return "不在了（待确认）", "持仓消失但没收到成交，可能是行权/指派，去 Client Portal 核对"


def refresh_book(ib, account, reason):
    """Rewrite open-positions.csv + calendar/header of open-positions.md; append vanished
    legs to closed-positions.*. The per-underlying strategy notes in the .md stay as written.
    Returns the changes as rows (rpt.CHANGE_HEADERS) for the alert / summary emails."""
    os.makedirs(BOOK, exist_ok=True)
    fields, old = read_old_book()
    new = live_rows(ib, old, account)
    if not new:
        log("book: no positions returned, leaving the book untouched")
        return []
    fields = fields or [k for k in new[0] if not k.startswith("_")]
    new_keys = {r["_key"] for r in new}
    gone = [r for k, r in old.items() if k not in new_keys]
    added = [r for r in new if r["_key"] not in old]
    changed = [r for r in new if r["_key"] in old and
               float(old[r["_key"]]["qty"]) != float(r["qty"])]

    with open(OPEN_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(new)

    if gone:
        fills_today = set()
        for fl in ib.fills():
            c = fl.contract
            typ = TYPE.get(c.secType) or ("Put" if c.right == "P" else "Call")
            e = c.lastTradeDateOrContractMonth
            fills_today.add(leg_key(rpt.root(c.symbol), typ, c.strike,
                                    f"{e[:4]}-{e[4:6]}-{e[6:8]}" if e and typ != "Stock" else ""))
        for r in gone:
            r["_key"] = leg_key(r["underlying_root"], r["type"], r["strike"] or 0, r["expiry"])
            r["how_closed"], r["why"] = closed_reason(r, fills_today)
            r["status"] = "已平仓"
        _append_closed(gone)

    def leg(r):
        return f"{r['underlying']} {r['strike']} {r['type']}".replace("  ", " ")
    changes_zh = (
        [f"新开：{leg(r)} {r['qty']}（{r['expiry'] or '股票'}）" for r in added]
        + [f"平掉：{leg(r)} {r['qty']}（{r['how_closed']}）" for r in gone]
        + [f"数量变了：{leg(r)} {old[r['_key']]['qty']} → {r['qty']}" for r in changed])
    def name(r):
        exp = f" {r['expiry']}" if r["expiry"] and r["type"] != "Stock" else ""
        return f"{r['underlying']}{exp} {r['strike']} {r['type']}".replace("  ", " ")
    changes = (                                  # English rows (rpt.CHANGE_HEADERS) for emails
        [["Opened", name(r), "0", r["qty"], r["avg_price"], ""] for r in added]
        + [["Closed", name(r), r["qty"], "0", r["avg_price"],
            CLOSED_EN.get(r["how_closed"], r["how_closed"])] for r in gone]
        + [["Resized", name(r), old[r["_key"]]["qty"], r["qty"], r["avg_price"],
            f"avg price was {old[r['_key']]['avg_price']}"] for r in changed])
    if os.path.exists(OPEN_MD):
        _rewrite_md(new, changes_zh, reason)
    log(f"book refreshed ({reason}): {len(new)} open, +{len(added)} new, "
        f"-{len(gone)} closed, {len(changed)} qty changes")
    return changes


def _append_closed(gone):
    today = f"{date.today():%m/%d}"
    if os.path.exists(CLOSED_CSV):
        with open(CLOSED_CSV, encoding="utf-8") as f:
            header = next(csv.reader(f))
        with open(CLOSED_CSV, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            for r in gone:
                r["last_seen"] = today
                w.writerow([r.get(h, "") for h in header])  # header repeats how_closed/why
    if os.path.exists(CLOSED_MD):
        with open(CLOSED_MD, "a", encoding="utf-8") as f:
            f.write(f"\n### {date.today():%Y-%m-%d} 监听程序自动记录\n\n"
                    "| 标的 | 腿 | 到期 | qty | 平仓方式 | 说明 |\n|---|---|---|---|---|---|\n")
            for r in gone:
                leg = f"{r['strike']} {r['type']}" if r["strike"] else r["type"]
                f.write(f"| {r['underlying']} | {leg} | {r['expiry']} | {r['qty']} | "
                        f"{r['how_closed']} | {r['why']} |\n")


def _rewrite_md(new, changes, reason):
    with open(OPEN_MD, encoding="utf-8") as f:
        md = f.read()
    opts = sum(r["type"] in ("Put", "Call") for r in new)
    futs = sum(r["type"] == "Future" for r in new)
    stks = sum(r["type"] == "Stock" for r in new)
    now = datetime.now(ET)
    header = (f"**快照日期：{now:%Y-%m-%d %H:%M} ET**（{reason}）。由 `ib_listener.py` 用 IB API "
              "只读连接自动更新：下面的到期日历和 open-positions.csv 每次都按实时持仓重写；"
              "第 2 部分每个标的的策略说明是手写的，新仓会先标成“新仓（待归类）”。"
              "只记录数量、avg price、strike、到期日和策略，每日 P/L 在 finance.db 的快照表里。")
    counts = (f"现在开着：**{opts} 条期权腿**、{futs} 个期货、{stks} 个股票/ETF。"
              "已经平掉的在 closed-positions.md。")
    auto = "<!-- auto:start -->\n" + header + "\n\n" + counts + "\n\n"
    if changes:
        auto += "**这次的变化：**\n\n" + "\n".join(f"- {c}" for c in changes) + "\n\n"
    auto += "<!-- auto:end -->"

    if "<!-- auto:start -->" in md:
        md = re.sub(r"<!-- auto:start -->.*?<!-- auto:end -->", lambda _: auto, md, flags=re.S)
    else:   # first run: replace the hand-written date/count paragraphs (lines 3-5)
        lines = md.split("\n")
        body_start = next(i for i, l in enumerate(lines) if l.startswith("> 读法"))
        md = "\n".join(lines[:2] + [auto, ""] + lines[body_start:])
    md = re.sub(r"(## 1\. 到期日历（从近到远）\n\n).*?(\n\n## 2\.)",
                lambda m: m.group(1) + calendar_md(new) + m.group(2), md, flags=re.S)
    with open(OPEN_MD, "w", encoding="utf-8") as f:
        f.write(md)


# ---------------------------------------------------------------- connection

def connect(ib):
    """(Re)connect the listener's own IB instance (its event handlers stay attached)."""
    ok, why = gateway_reachable()
    if not ok:
        log(f"Gateway {why}")
        return False
    try:
        ib.connect(IB_HOST, IB_PORT, clientId=CLIENT_ID, timeout=20, readonly=True)
    except Exception as e:                      # refused, handshake timeout, not logged in
        log(f"connect failed: {type(e).__name__} {e}")
        ib.disconnect()
        return False
    for fl in ib.fills():                       # today's fills from before we connected
        save_fill(fl)
    log(f"connected (clientId {CLIENT_ID}, read-only), accounts {ib.managedAccounts()}, "
        f"{len(ib.positions())} positions")
    return True


def book_account(ib):
    """The ONE account tracked (IB_BOOK_ACCOUNT in .env); other accounts on the login are ignored."""
    acct = os.environ.get("IB_BOOK_ACCOUNT")
    if not acct:
        sys.exit("IB_BOOK_ACCOUNT is not set in .env")
    if acct not in ib.managedAccounts():
        raise RuntimeError(f"IB_BOOK_ACCOUNT {acct} is not on this Gateway login "
                           f"({ib.managedAccounts()})")
    return acct


def email(subject_html_text, dry_run, name):
    try:
        rpt.deliver(*subject_html_text, dry_run=dry_run, name=name)
    except Exception as e:                      # an email failure must never stop the listener
        log(f"email failed: {type(e).__name__} {e}")


def run(snapshot_now=False, dry_run=False):
    ib = IB()
    state = {"refresh_at": None, "known": {}, "seen_fills": set(), "new_fills": [],
             "live": False}             # False while connect() replays positions/fills
    qualified = {}                              # conId -> qualified contract, for market data

    def on_position(p):
        c = p.contract
        if not state["live"] or state["known"].get(c.conId) == p.position:
            state["known"][c.conId] = p.position
            return                              # (re)connect replays every position
        with db() as conn:
            conn.execute("INSERT INTO ib_position_events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (datetime.now(ET).isoformat(timespec="seconds"), p.account, c.conId,
                          c.secType, c.symbol, c.localSymbol, c.lastTradeDateOrContractMonth,
                          c.strike, c.right, p.position, p.avgCost))
        log(f"position change: {c.localSymbol or c.symbol} -> {p.position:g}")
        state["refresh_at"] = state["refresh_at"] or datetime.now(ET).timestamp() + 60

    def on_fill(trade, fill):
        save_fill(fill)
        c, e = fill.contract, fill.execution
        if state["live"] and e.execId not in state["seen_fills"]:
            state["seen_fills"].add(e.execId)
            state["new_fills"].append(fill)     # commission report arrives shortly after
            state["refresh_at"] = state["refresh_at"] or datetime.now(ET).timestamp() + 60
        log(f"fill: {e.side} {e.shares:g} {c.localSymbol or c.symbol} @ {e.price}")

    def on_connected():
        state["known"] = {p.contract.conId: p.position for p in ib.positions()}
        state["seen_fills"] |= {f.execution.execId for f in ib.fills()}
        state["live"] = True

    ib.disconnectedEvent += lambda: state.update(live=False)

    ib.positionEvent += on_position
    ib.execDetailsEvent += on_fill
    ib.commissionReportEvent += lambda trade, fill, report: save_fill(fill)

    if snapshot_now:
        if not connect(ib):
            sys.exit("Gateway not reachable / not logged in")
        account = book_account(ib)
        d = rpt.collect(ib, account, qualified)
        snapshot(d, "manual")
        changes = refresh_book(ib, account, "手动快照")
        email(rpt.summary_email(d, rpt.load_config(), rpt.todays_fills(), changes),
              dry_run, "summary")
        ib.disconnect()
        return

    # keep the Mac awake (incl. on AC with the display off) for as long as we run
    subprocess.Popen(["caffeinate", "-is", "-w", str(os.getpid())])
    fails, down_since, alerted = 0, None, False
    day_changes = []
    while True:
        now = datetime.now(ET)
        if now.time() >= STOP or now.weekday() >= 5:
            log("outside market hours, exiting")
            break
        cfg = rpt.load_config()
        if not ib.isConnected():
            if connect(ib):
                on_connected()
                if alerted:
                    notify("IB listener", "Reconnected to IB Gateway")
                    email(rpt.alert_email("Reconnected to IB Gateway", [["Recovered", "Gateway",
                          f"down {down_since:%H:%M} → {now:%H:%M} ET"]]), dry_run, "alert")
                fails, down_since, alerted = 0, None, False
            else:
                fails += 1
                down_since = down_since or now
                if fails >= NOTIFY_AFTER_FAILS and not alerted:
                    notify("IB listener can't connect", "Open IB Gateway and log in (2FA)")
                    email(rpt.alert_email("IB Gateway down - please log in (2FA)", [[
                        "Disconnected", f"port {IB_PORT}",
                        f"Unreachable since {down_since:%H:%M} ET. Open IB Gateway and log in "
                        "again if asked; the listener reconnects by itself."]]), dry_run, "alert")
                    alerted = True
                ib.sleep(TICK)
                continue
        account = book_account(ib)
        t = now.time()
        try:
            if state["refresh_at"] and now.timestamp() >= state["refresh_at"]:
                state["refresh_at"] = None
                changes = refresh_book(ib, account, "持仓变化")
                day_changes += changes
                fills, state["new_fills"] = state["new_fills"], []
                if cfg["send_intraday_alerts"] and (changes or fills):
                    now_pos = {p.contract.conId: p.position for p in ib.positions(account)}
                    email(rpt.trade_alert_email(rpt.fill_rows(fills, now_pos), changes),
                          dry_run, "alert")
            if OPEN_SNAP <= t < CLOSE_SNAP and not taken_today("open"):
                d = rpt.collect(ib, account, qualified)
                snapshot(d, "open")
                day_changes += refresh_book(ib, account, "开盘快照")
                rpt.check_triggers(d, cfg)      # records the open's strike zones
            if t >= CLOSE_SNAP and not taken_today("close"):
                d = rpt.collect(ib, account, qualified)
                alerts = rpt.check_triggers(d, cfg)  # price/risk checks run once a day
                snapshot(d, "close")
                day_changes += refresh_book(ib, account, "收盘快照")
                state["refresh_at"] = None
                if cfg["send_close_summary"]:
                    email(rpt.summary_email(d, cfg, rpt.todays_fills(), day_changes, alerts),
                          dry_run, "summary")
                due = rpt.monthly_due(date.today())   # first close of a new month
                if due and cfg.get("send_monthly", True):
                    out = rpt.monthly_email(account, *due)
                    if out:
                        email(out, dry_run, "monthly")
                    rpt.mark_monthly_sent(*due)
        except Exception as e:                  # keep listening; next tick retries
            log(f"error: {type(e).__name__} {e}")
        ib.sleep(TICK)
    ib.disconnect()


if __name__ == "__main__":
    load_env()                                  # SMTP settings + IB_BOOK_ACCOUNT
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--snapshot-now", action="store_true",
                    help="connect, take one snapshot, refresh the book, build the summary, exit")
    ap.add_argument("--dry-run", action="store_true",
                    help="write emails to portfolio/reports/ instead of sending them")
    args = ap.parse_args()
    run(snapshot_now=args.snapshot_now, dry_run=args.dry_run)
