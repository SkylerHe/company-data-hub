#!/usr/bin/env python3
"""
Redesigned dashboard focused on insights and readability.
Run with: python dashboard_v2.py
Then open: http://localhost:8000
"""

import sqlite3
import json
import re
import csv
import io
import threading
import time
import urllib.request
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

DB_PATH = "finance.db"

# ── Economy & Market panel ───────────────────────────────────────────────────
# A monitoring view, not a forecast: each indicator shows its latest reading and
# which way it has moved over 3 and 12 months, grouped the CFA way — leading
# (where the economy is heading), coincident (where it is), lagging (where it
# has been) — plus market gauges. FRED series are pulled live (free CSV, no key)
# and cached in memory; market prices come from finance.db.
#
# good: which direction is healthy ("up"/"down"), or None where a move is not
# plainly good or bad (inflation, rates, oil, gold, the dollar) — those show a
# direction but aren't scored as improving/worsening.
MACRO_INDICATORS = [
    # group, key, label, source, series, transform, unit, scale, good
    ("leading",    "PERMIT",   "Building permits",                    "fred", "PERMIT",     "level",    "k units",  1,      "up"),
    ("leading",    "ICSA",     "Initial jobless claims (4-wk avg)",   "fred", "ICSA",       "ma4",      "k",        0.001,  "down"),
    ("leading",    "T10Y3M",   "Yield curve (10-yr − 3-month)",       "fred", "T10Y3M",     "level",    "pp",       1,      "up"),
    ("leading",    "UMCSENT",  "Consumer sentiment (UMich)",          "fred", "UMCSENT",    "level",    "index",    1,      "up"),
    ("leading",    "AWHMAN",   "Avg weekly hours, manufacturing",     "fred", "AWHMAN",     "level",    "hours",    1,      "up"),
    ("coincident", "GDP",      "Real GDP growth (q/q, annualised)",   "fred", "GDPC1",      "qoq_saar", "%",        1,      "up"),
    ("coincident", "PAYEMS",   "Nonfarm payrolls (monthly change)",   "fred", "PAYEMS",     "diff",     "k jobs",   1,      "up"),
    ("coincident", "INDPRO",   "Industrial production (y/y)",         "fred", "INDPRO",     "yoy",      "%",        1,      "up"),
    ("coincident", "RSAFS",    "Retail sales (y/y, nominal)",         "fred", "RSAFS",      "yoy",      "%",        1,      "up"),
    ("lagging",    "UNRATE",   "Unemployment rate",                   "fred", "UNRATE",     "level",    "%",        1,      "down"),
    ("lagging",    "UEMPMEAN", "Avg duration of unemployment",        "fred", "UEMPMEAN",   "level",    "weeks",    1,      "down"),
    ("lagging",    "CPI",      "CPI inflation (y/y)",                 "fred", "CPIAUCSL",   "yoy",      "%",        1,      None),
    ("lagging",    "CORECPI",  "Core CPI inflation (y/y)",            "fred", "CPILFESL",   "yoy",      "%",        1,      None),
    ("lagging",    "FEDFUNDS", "Fed funds rate",                      "fred", "FEDFUNDS",   "level",    "%",        1,      None),
    ("market",     "SPYTREND", "S&P 500 vs its 200-day average",      "db",   "SPY",        "vs_ma200", "%",        1,      "up"),
    ("market",     "VIX",      "VIX (expected volatility)",           "fred", "VIXCLS",     "level",    "",         1,      "down"),
    ("market",     "DGS10",    "10-year Treasury yield",              "fred", "DGS10",      "level",    "%",        1,      None),
    ("market",     "BAA10Y",   "Credit spread (Baa − 10-yr)",         "fred", "BAA10Y",     "level",    "pp",       1,      "down"),
    ("market",     "SMALLBIG", "Small vs large caps (IWM ÷ SPY)",     "db",   "IWM/SPY",    "ratio",    "",         1,      "up"),
    ("market",     "OIL",      "Oil (WTI)",                           "fred", "DCOILWTICO", "level",    "$",        1,      None),
    ("market",     "GOLD",     "Gold (GLD)",                          "db",   "GLD",        "close",    "$",        1,      None),
    ("market",     "USD",      "US dollar (broad index)",             "fred", "DTWEXBGS",   "level",    "index",    1,      None),
]
MACRO_GROUPS = [
    ("leading",    "Leading",    "where the economy is heading"),
    ("coincident", "Coincident", "where it is now"),
    ("lagging",    "Lagging",    "where it has been"),
    ("market",     "Market",     "how investors are pricing it"),
]
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}&cosd={start}"
MACRO_CACHE_TTL = 6 * 3600          # FRED data is daily at most; re-pull a few times a day
_fred_cache = {}                    # series -> (fetched_at, [(date, value), ...])
_fred_lock = threading.Lock()


def fetch_fred(series):
    """Return [(date, value)] for a FRED series (last ~6 years), cached in memory."""
    with _fred_lock:
        hit = _fred_cache.get(series)
        if hit and time.time() - hit[0] < MACRO_CACHE_TTL:
            return hit[1]
    start = (date.today() - timedelta(days=6 * 365)).isoformat()
    with urllib.request.urlopen(FRED_CSV.format(series=series, start=start), timeout=20) as r:
        rows = list(csv.reader(io.StringIO(r.read().decode())))
    points = [(date.fromisoformat(d), float(v)) for d, v in rows[1:] if v not in ("", ".")]
    with _fred_lock:
        _fred_cache[series] = (time.time(), points)
    return points


def fetch_db_closes(ticker, with_ma200=False):
    """Return [(date, close)] — or [(date, close, ma_200)] — for one ticker in finance.db."""
    db = get_db()
    rows = db.execute("""
        SELECT p.date, p.close, p.ma_200 FROM prices p
        JOIN instruments i ON i.id = p.instrument_id
        WHERE i.ticker = ? AND p.close IS NOT NULL ORDER BY p.date
    """, (ticker,)).fetchall()
    db.close()
    if with_ma200:
        return [(date.fromisoformat(r["date"]), r["close"], r["ma_200"]) for r in rows if r["ma_200"]]
    return [(date.fromisoformat(r["date"]), r["close"]) for r in rows]


def value_on_or_before(points, when):
    """Value of the last observation dated on or before `when` (None if none)."""
    i = bisect_right([d for d, _ in points], when)
    return points[i - 1][1] if i else None


def transform_series(points, how):
    """Turn a raw series into the number the panel displays."""
    if how in ("level", "close"):
        return points
    if how == "ma4":        # 4-observation moving average (weekly claims → 4-week average)
        return [(points[i][0], sum(v for _, v in points[i - 3:i + 1]) / 4) for i in range(3, len(points))]
    if how == "diff":       # change from the previous observation
        return [(points[i][0], points[i][1] - points[i - 1][1]) for i in range(1, len(points))]
    if how == "qoq_saar":   # quarter-on-quarter growth, annualised (the headline GDP figure)
        return [(points[i][0], ((points[i][1] / points[i - 1][1]) ** 4 - 1) * 100) for i in range(1, len(points))]
    if how == "yoy":        # % change from the same date a year earlier
        out = []
        for d, v in points:
            prior = value_on_or_before(points, d - timedelta(days=365))
            if prior:
                out.append((d, (v / prior - 1) * 100))
        return out
    raise ValueError(f"unknown transform: {how}")


def load_indicator_series(source, series, how):
    """Displayed series for one indicator, from FRED or finance.db."""
    if source == "fred":
        return transform_series(fetch_fred(series), how)
    if how == "vs_ma200":   # % above (+) or below (−) the 200-day moving average
        return [(d, (c / ma - 1) * 100) for d, c, ma in fetch_db_closes(series, with_ma200=True)]
    if how == "ratio":
        num, den = series.split("/")
        den_px = dict(fetch_db_closes(den))
        return [(d, c / den_px[d]) for d, c in fetch_db_closes(num) if den_px.get(d)]
    return transform_series(fetch_db_closes(series), how)


def reading(change, latest, good):
    """Label a 3-month move: improving / worsening / flat, or rising / falling when neutral."""
    if change is None:
        return "n/a"
    if abs(change) <= max(abs(latest) * 0.005, 1e-9):   # under 0.5% of the level ⇒ flat
        return "flat"
    if good is None:
        return "rising" if change > 0 else "falling"
    return "improving" if (change > 0) == (good == "up") else "worsening"


def build_indicator(spec):
    group, key, label, source, series, how, unit, scale, good = spec
    row = {"group": group, "key": key, "label": label, "unit": unit, "good": good,
           "source": "FRED " + series if source == "fred" else "finance.db " + series}
    try:
        pts = [(d, v * scale) for d, v in load_indicator_series(source, series, how)]
        if not pts:
            raise ValueError("no data")
        last_date, latest = pts[-1]
        v3 = value_on_or_before(pts, last_date - timedelta(days=91))
        v12 = value_on_or_before(pts, last_date - timedelta(days=365))
        chg3 = None if v3 is None else latest - v3
        chg12 = None if v12 is None else latest - v12
        row.update(latest=latest, as_of=last_date.isoformat(), chg3=chg3, chg12=chg12,
                   reading=reading(chg3, latest, good))
    except Exception as e:   # one bad series shouldn't blank the whole panel
        row.update(latest=None, as_of=None, chg3=None, chg12=None, reading="unavailable", error=str(e))
    return row


def build_macro_panel():
    """All indicators plus a per-group count of improving / worsening readings."""
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(build_indicator, MACRO_INDICATORS))
    groups = []
    for gkey, name, meaning in MACRO_GROUPS:
        items = [r for r in rows if r["group"] == gkey]
        groups.append({
            "key": gkey, "name": name, "meaning": meaning, "indicators": items,
            "improving": sum(r["reading"] == "improving" for r in items),
            "worsening": sum(r["reading"] == "worsening" for r in items),
            "scored": sum(r["good"] is not None and r["reading"] != "unavailable" for r in items),
        })
    return {"generated": date.today().isoformat(), "groups": groups}


def get_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    return db


def summarize_text(text, max_paragraphs=2):
    """Extract first 1-2 paragraphs as insightful summary (where, why, how, who, what)."""
    if not text:
        return "No content available"

    # Clean up text
    text = text.strip()

    # Try to split by paragraphs first
    paragraphs = re.split(r'\n\s*\n', text)

    # If no clear paragraphs, fall back to sentences
    if len(paragraphs) == 1:
        sentences = re.split(r'[.!?]+\s+', text)
        # Take 5-8 sentences for a meaningful summary
        summary_sentences = sentences[:8]
        summary = '. '.join(s for s in summary_sentences if s.strip())
        if summary and not summary.endswith('.'):
            summary += '.'
    else:
        # Take first 1-2 paragraphs
        summary = '\n\n'.join(paragraphs[:max_paragraphs])

    # Limit to reasonable length (1500 chars for 1-2 paragraphs)
    if len(summary) > 1500:
        summary = summary[:1500] + "..."

    return summary


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        parsed = urlparse(self.path)

        if parsed.path == '/':
            self.serve_html()
        elif parsed.path == '/macro':
            self.serve_macro_html()
        elif parsed.path == '/api/macro':
            try:
                self.send_json(build_macro_panel())
            except Exception as e:
                self.send_error(502, f"macro panel failed: {e}")
        elif parsed.path == '/api/industries':
            self.serve_industries()
        elif parsed.path == '/api/content':
            self.serve_content(parsed.query)
        else:
            self.send_error(404)

    def serve_html(self):
        html = """<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>Research</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }

        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background: #fafafa;
            color: #1a1a1a;
            line-height: 1.6;
        }

        .container {
            max-width: 1400px;
            margin: 0 auto;
            padding: 20px;
        }

        /* Sidebar */
        .sidebar {
            position: fixed;
            left: 0;
            top: 0;
            width: 240px;
            height: 100vh;
            background: white;
            border-right: 1px solid #e0e0e0;
            overflow-y: auto;
            padding: 20px;
        }

        .sidebar h3 {
            font-size: 13px;
            color: #666;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            margin-bottom: 15px;
            font-weight: 600;
        }

        .industry-list {
            list-style: none;
        }

        .nav-link {
            display: block;
            padding: 10px 12px;
            margin-bottom: 20px;
            border-radius: 6px;
            background: #f0f6ff;
            color: #0066cc;
            font-size: 14px;
            font-weight: 600;
            text-decoration: none;
        }

        .nav-link:hover {
            background: #e0edff;
        }

        .industry-item {
            padding: 10px 12px;
            margin-bottom: 4px;
            border-radius: 6px;
            cursor: pointer;
            font-size: 14px;
            transition: all 0.2s;
            color: #333;
        }

        .industry-item:hover {
            background: #f5f5f5;
        }

        .industry-item.active {
            background: #0066cc;
            color: white;
        }

        .industry-count {
            font-size: 12px;
            opacity: 0.6;
            margin-left: 4px;
        }

        /* Main content */
        .main {
            margin-left: 260px;
            padding: 20px;
        }

        .breadcrumb {
            font-size: 13px;
            color: #666;
            margin-bottom: 20px;
        }

        .breadcrumb span {
            color: #333;
            font-weight: 500;
        }

        /* Content cards */
        .content-list {
            display: grid;
            gap: 20px;
        }

        .content-card {
            background: white;
            border-radius: 8px;
            padding: 24px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.05);
            border-left: 3px solid #0066cc;
            margin-bottom: 20px;
        }

        .content-meta {
            display: flex;
            align-items: center;
            gap: 12px;
            margin-bottom: 12px;
            font-size: 13px;
            color: #666;
        }

        .badge {
            background: #0066cc;
            color: white;
            padding: 3px 8px;
            border-radius: 4px;
            font-size: 11px;
            font-weight: 600;
            text-transform: uppercase;
        }

        .badge.news { background: #0066cc; }
        .badge.filing-10k { background: #d14343; }
        .badge.filing-10q { background: #f59e0b; }
        .badge.filing-8k { background: #10b981; }

        .company-tag {
            background: #f0f0f0;
            color: #555;
            padding: 3px 10px;
            border-radius: 4px;
            font-size: 12px;
            font-weight: 500;
        }

        .content-title {
            font-size: 18px;
            font-weight: 600;
            margin-bottom: 12px;
            line-height: 1.4;
        }

        .content-title a {
            color: #0066cc;
            text-decoration: none;
            transition: color 0.2s;
        }

        .content-title a:hover {
            color: #0052a3;
            text-decoration: underline;
        }

        .content-summary {
            color: #333;
            font-size: 15px;
            line-height: 1.7;
            margin-bottom: 0;
            white-space: pre-wrap;
        }

        .loading {
            text-align: center;
            padding: 60px 20px;
            color: #999;
        }

        .empty-state {
            text-align: center;
            padding: 60px 20px;
            color: #999;
        }

        .empty-state-icon {
            font-size: 48px;
            margin-bottom: 16px;
        }

        @media (max-width: 768px) {
            .sidebar {
                position: static;
                width: 100%;
                height: auto;
                border-right: none;
                border-bottom: 1px solid #e0e0e0;
            }
            .main {
                margin-left: 0;
            }
        }
    </style>
</head>
<body>
    <div class="sidebar">
        <a class="nav-link" href="/macro">📈 Economy &amp; Market →</a>
        <h3>Industries</h3>
        <ul class="industry-list" id="industries">
            <li class="loading">Loading...</li>
        </ul>
    </div>

    <div class="main">
        <div class="breadcrumb">
            <span id="current-industry">Select an industry</span>
        </div>

        <div class="content-list" id="content">
            <div class="empty-state">
                <div class="empty-state-icon">📊</div>
                <div>Select an industry to view research content</div>
            </div>
        </div>
    </div>

    <script>
        let currentData = [];

        async function loadIndustries() {
            const res = await fetch('/api/industries');
            const industries = await res.json();

            document.getElementById('industries').innerHTML = industries.map(ind => `
                <li class="industry-item" onclick="selectIndustry('${ind.name}', event)">
                    ${ind.name}
                    <span class="industry-count">(${ind.total_items})</span>
                </li>
            `).join('');
        }

        async function selectIndustry(industry, event) {
            // Update active state
            document.querySelectorAll('.industry-item').forEach(el => el.classList.remove('active'));
            event.target.classList.add('active');

            // Update breadcrumb
            document.getElementById('current-industry').textContent = industry;

            // Load content
            document.getElementById('content').innerHTML = '<div class="loading">Loading content...</div>';

            const res = await fetch(`/api/content?industry=${encodeURIComponent(industry)}`);
            const data = await res.json();
            currentData = data;

            if (data.length === 0) {
                document.getElementById('content').innerHTML = `
                    <div class="empty-state">
                        <div class="empty-state-icon">📭</div>
                        <div>No content available for this industry yet</div>
                    </div>
                `;
                return;
            }

            document.getElementById('content').innerHTML = data.map((item, idx) => {
                const badgeClass = item.type === 'news' ? 'news' :
                                  item.filing_type === '10-K' ? 'filing-10k' :
                                  item.filing_type === '10-Q' ? 'filing-10q' : 'filing-8k';

                const badgeText = item.type === 'news' ? 'News' : item.filing_type;

                return `
                    <div class="content-card">
                        <div class="content-meta">
                            <span class="badge ${badgeClass}">${badgeText}</span>
                            <span class="company-tag">${item.company}</span>
                            <span>${item.date}</span>
                            ${item.source ? `<span>•</span><span>${item.source}</span>` : ''}
                        </div>
                        <div class="content-title">
                            <a href="${item.url}" target="_blank">${item.title}</a>
                        </div>
                        <div class="content-summary">${item.summary}</div>
                    </div>
                `;
            }).join('');
        }

        loadIndustries();
    </script>
</body>
</html>"""

        self.send_response(200)
        self.send_header('Content-type', 'text/html')
        self.end_headers()
        self.wfile.write(html.encode())

    def serve_macro_html(self):
        html = """<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>Economy & Market</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
               background: #fafafa; color: #1a1a1a; line-height: 1.5; }
        .wrap { max-width: 1100px; margin: 0 auto; padding: 24px 20px 60px; }
        .back { color: #0066cc; text-decoration: none; font-size: 14px; }
        h1 { font-size: 24px; margin: 12px 0 4px; }
        .sub { color: #666; font-size: 14px; margin-bottom: 20px; }
        .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; margin-bottom: 28px; }
        .card { background: white; border-radius: 8px; padding: 14px 16px; box-shadow: 0 1px 3px rgba(0,0,0,0.06); }
        .card .name { font-size: 12px; text-transform: uppercase; letter-spacing: 0.5px; color: #666; font-weight: 600; }
        .card .meaning { font-size: 12px; color: #999; margin-bottom: 6px; }
        .card .score { font-size: 15px; }
        .group { background: white; border-radius: 8px; padding: 18px 20px; margin-bottom: 20px;
                 box-shadow: 0 1px 3px rgba(0,0,0,0.06); overflow-x: auto; }
        .group h2 { font-size: 17px; margin-bottom: 2px; }
        .group .meaning { font-size: 13px; color: #888; margin-bottom: 12px; }
        table { width: 100%; border-collapse: collapse; font-size: 14px; min-width: 640px; }
        th { text-align: left; font-size: 12px; color: #888; font-weight: 600; padding: 6px 8px; border-bottom: 1px solid #eee; }
        td { padding: 8px; border-bottom: 1px solid #f3f3f3; vertical-align: top; }
        td.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
        .src { font-size: 11px; color: #aaa; }
        .pill { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 12px; font-weight: 600; }
        .improving { background: #e6f4ea; color: #1e7b34; }
        .worsening { background: #fce8e6; color: #b3261e; }
        .rising, .falling, .flat, .n\\/a, .unavailable { background: #f1f1f1; color: #666; }
        .good { color: #1e7b34; } .bad { color: #b3261e; } .neutral { color: #666; }
        .legend { font-size: 13px; color: #666; background: white; border-radius: 8px; padding: 14px 18px;
                  box-shadow: 0 1px 3px rgba(0,0,0,0.06); }
        .legend li { margin-left: 18px; margin-bottom: 4px; }
        .loading { text-align: center; padding: 60px; color: #999; }
    </style>
</head>
<body>
<div class="wrap">
    <a class="back" href="/">← Research</a>
    <h1>Economy &amp; Market</h1>
    <div class="sub" id="sub">A monitoring panel, not a forecast — read leading indicators for direction, lagging ones to confirm.</div>
    <div class="cards" id="cards"></div>
    <div id="groups"><div class="loading">Loading live data from FRED…</div></div>
    <div class="legend">
        <b>How to read this</b>
        <ul>
            <li><b>Leading</b> indicators say where the economy is heading, <b>coincident</b> where it is,
                <b>lagging</b> where it has been — so bad lagging data next to improving leading data usually means a trough, not a contradiction.</li>
            <li><b>vs 3m / vs 12m</b> is the change in the displayed number over that period.</li>
            <li><span class="pill improving">improving</span> / <span class="pill worsening">worsening</span> are scored only where the
                healthy direction is clear. Inflation, rates, oil, gold and the dollar show <span class="pill rising">rising</span> /
                <span class="pill falling">falling</span> instead.</li>
            <li><b>As of</b> is the period the figure covers. Monthly and quarterly data are published weeks later, so GDP in particular trails.</li>
        </ul>
    </div>
</div>
<script>
    function decimals(r) {
        if (['k units', 'k jobs', 'k'].includes(r.unit)) return 0;
        if (r.unit === '' && Math.abs(r.latest) < 5) return 3;
        return 2;
    }
    function fmt(v, r, signed) {
        if (v === null || v === undefined) return '–';
        const s = v.toLocaleString(undefined, {minimumFractionDigits: decimals(r), maximumFractionDigits: decimals(r)});
        return signed && v > 0 ? '+' + s : s;
    }
    function changeCell(chg, r) {
        if (chg === null || chg === undefined) return '<td class="num">–</td>';
        let cls = 'neutral';
        if (r.good && chg !== 0) cls = ((chg > 0) === (r.good === 'up')) ? 'good' : 'bad';
        const arrow = chg > 0 ? '▲' : (chg < 0 ? '▼' : '•');
        return `<td class="num ${cls}">${arrow} ${fmt(chg, r, true)}</td>`;
    }
    async function load() {
        const res = await fetch('/api/macro');
        if (!res.ok) {
            document.getElementById('groups').innerHTML = '<div class="loading">Could not load the panel (FRED unreachable?).</div>';
            return;
        }
        const data = await res.json();
        document.getElementById('cards').innerHTML = data.groups.map(g => `
            <div class="card">
                <div class="name">${g.name}</div>
                <div class="meaning">${g.meaning}</div>
                <div class="score"><span class="good">${g.improving} improving</span> · <span class="bad">${g.worsening} worsening</span>
                    <span class="src">of ${g.scored} scored</span></div>
            </div>`).join('');
        document.getElementById('groups').innerHTML = data.groups.map(g => `
            <div class="group">
                <h2>${g.name}</h2>
                <div class="meaning">${g.meaning}</div>
                <table>
                    <tr><th>Indicator</th><th style="text-align:right">Latest</th><th>As of</th>
                        <th style="text-align:right">vs 3m</th><th style="text-align:right">vs 12m</th><th>3-month reading</th></tr>
                    ${g.indicators.map(r => `
                    <tr>
                        <td>${r.label}<div class="src">${r.source}${r.error ? ' — ' + r.error : ''}</div></td>
                        <td class="num">${fmt(r.latest, r)} <span class="src">${r.unit}</span></td>
                        <td class="src">${r.as_of || '–'}</td>
                        ${changeCell(r.chg3, r)}
                        ${changeCell(r.chg12, r)}
                        <td><span class="pill ${r.reading}">${r.reading}</span></td>
                    </tr>`).join('')}
                </table>
            </div>`).join('');
    }
    load();
</script>
</body>
</html>"""

        self.send_response(200)
        self.send_header('Content-type', 'text/html; charset=utf-8')
        self.end_headers()
        self.wfile.write(html.encode())

    def serve_industries(self):
        db = get_db()
        rows = db.execute("""
            SELECT
                i.name,
                COUNT(DISTINCT ci.company_id) as company_count,
                (SELECT COUNT(*) FROM news n
                 JOIN company_industries ci2 ON n.company_id = ci2.company_id
                 WHERE ci2.industry_id = i.id) +
                (SELECT COUNT(*) FROM filings f
                 JOIN company_industries ci3 ON f.company_id = ci3.company_id
                 WHERE ci3.industry_id = i.id) as total_items
            FROM industries i
            LEFT JOIN company_industries ci ON i.id = ci.industry_id
            GROUP BY i.id
            ORDER BY i.name
        """).fetchall()

        industries = [dict(row) for row in rows]
        self.send_json(industries)

    def serve_content(self, query):
        params = parse_qs(query)
        industry = params.get('industry', [''])[0]

        db = get_db()

        # Get news
        news = db.execute("""
            SELECT
                'news' as type,
                c.name as company,
                n.title,
                n.source,
                n.published_at as date,
                n.url,
                n.content,
                NULL as filing_type
            FROM news n
            JOIN companies c ON n.company_id = c.id
            JOIN company_industries ci ON c.id = ci.company_id
            JOIN industries i ON ci.industry_id = i.id
            WHERE i.name = ?
            ORDER BY n.published_at DESC
            LIMIT 30
        """, (industry,)).fetchall()

        # Get filings
        filings = db.execute("""
            SELECT
                'filing' as type,
                c.name as company,
                f.title,
                NULL as source,
                f.date,
                f.url,
                f.content,
                f.type as filing_type
            FROM filings f
            JOIN companies c ON f.company_id = c.id
            JOIN company_industries ci ON c.id = ci.company_id
            JOIN industries i ON ci.industry_id = i.id
            WHERE i.name = ?
            ORDER BY f.date DESC
            LIMIT 30
        """, (industry,)).fetchall()

        # Combine and sort
        all_content = []

        for row in news:
            item = dict(row)
            item['summary'] = summarize_text(item.get('content', ''))
            all_content.append(item)

        for row in filings:
            item = dict(row)
            item['summary'] = summarize_text(item.get('content', ''))
            all_content.append(item)

        # Sort by date
        all_content.sort(key=lambda x: x['date'] or '', reverse=True)

        self.send_json(all_content)

    def send_json(self, data):
        self.send_response(200)
        self.send_header('Content-type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())


def main():
    PORT = 8000
    server = HTTPServer(('localhost', PORT), DashboardHandler)
    print(f"""
╔═══════════════════════════════════════════╗
║  Research Dashboard                       ║
║  http://localhost:{PORT}                     ║
║  Press Ctrl+C to stop                     ║
╚═══════════════════════════════════════════╝
    """)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n✓ Stopped")
        server.shutdown()


if __name__ == '__main__':
    main()
