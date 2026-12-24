#!/usr/bin/env python3
"""
Claude Code API cost ledger - prune-proof, accumulating.

Why this exists: ~/.claude/projects/*.jsonl transcripts get pruned over time
(large/old/sub-agent sessions vanish), so any tool that re-totals on-disk data
undercounts history. This ledger ingests each assistant request ONCE into a
SQLite table keyed on request_id. INSERT OR IGNORE makes ingestion idempotent
AND permanent: once a request's cost is recorded, deleting its transcript can
never remove it. Run daily; the all-time total only ever grows.

Sibling tool: token_analyzer.py (token-volume patterns, not dollars, not
persistent). This is the dollar source-of-truth.

Pricing: list rates from platform.claude.com/docs/en/about-claude/pricing.md
(snapshot 2026-12-24). Cache multipliers x base input: read 0.1x (0.05x for
Opus/Sonnet 5.5 and 5.6, 0.025x for Fable/Mythos 5.1 and 5.2), 5m-write 1.25x, 1h-write 2x.
Haiku 5.5 prompts over 100K input tokens, including cache tokens, use higher
rates; other current models have no long-context premium. Fast mode
(usage.speed=="fast") reprices Opus and Fable/Mythos 5.2 base. Edit PRICES below when rates change or
a new model ships - unpriced models are logged loudly, never silently dropped.

Usage:
  cc_cost_ledger.py            # scan (incremental), update DB, rewrite ledger.md, print one-liner
  cc_cost_ledger.py --full     # force a complete rescan of all transcripts
  cc_cost_ledger.py --report   # no scan; just reprint the summary from the DB
"""
import json, os, re, sys, sqlite3, glob, time
from datetime import datetime, timezone
from collections import defaultdict

PROJECTS = os.path.expanduser("~/.claude/projects")
BASE_DIR = os.path.expanduser("~/dev/infra/cost-ledger")
DB_PATH = os.path.join(BASE_DIR, "cc_cost.db")
LEDGER_MD = os.path.join(BASE_DIR, "ledger.md")

# (input, output) USD per 1,000,000 tokens - base/standard rates.
PRICES = {
    "claude-opus-5-6": (4, 20), "claude-sonnet-5-6": (2, 10),
    "claude-fable-5-2": (8, 40), "claude-mythos-5-2": (8, 40),
    "claude-opus-5-5": (4, 20), "claude-opus-5": (5, 25),
    "claude-sonnet-5-5": (2, 10), "claude-sonnet-5": (2, 10),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-fable-5-1": (10, 50), "claude-mythos-5-1": (10, 50),
    "claude-fable-5": (10, 50), "claude-mythos-5": (10, 50), "claude-mythos-preview": (10, 50),
    "claude-opus-4-8": (5, 25), "claude-opus-4-7": (5, 25), "claude-opus-4-6": (5, 25), "claude-opus-4-5": (5, 25),
    "claude-opus-4-1": (15, 75), "claude-opus-4-0": (15, 75),
    "claude-sonnet-4-6": (3, 15), "claude-sonnet-4-5": (3, 15), "claude-sonnet-4-0": (3, 15),
    "claude-haiku-4-5": (1, 5), "claude-haiku-3-5": (0.8, 4),
}
# Fast mode (usage.speed=="fast") base rates; cache multipliers stack on these.
FAST = {"claude-fable-5-2": (16, 80), "claude-mythos-5-2": (16, 80),
        "claude-opus-5-6": (8, 40), "claude-opus-5-5": (8, 40), "claude-opus-5": (10, 50),
        "claude-opus-4-8": (10, 50), "claude-opus-4-7": (30, 150), "claude-opus-4-6": (30, 150)}
CACHE_READ_MULTIPLIERS = {
    "claude-opus-5-6": 0.05, "claude-sonnet-5-6": 0.05,
    "claude-fable-5-2": 0.025, "claude-mythos-5-2": 0.025,
    "claude-opus-5-5": 0.05, "claude-sonnet-5-5": 0.05,
    "claude-fable-5-1": 0.025, "claude-mythos-5-1": 0.025,
}

# Re-ingest files modified within this window of the last successful scan, so an
# appended-to session is always re-read. Pruning never loses data (rows persist),
# so a bounded window is safe; --full overrides.
INCREMENTAL_BUFFER_S = 36 * 3600


def norm_model(m):
    if not m:
        return ""
    m = m.replace("[1m]", "").strip()
    m = re.sub(r"-\d{8}$", "", m)  # strip dated snapshot suffix (e.g. haiku-4-5-20251001)
    return m


def project_of(cwd):
    # Portable: home-relative, handles both / and \ (Windows) cwd values.
    if not cwd:
        return "unknown"
    if "coachsync" in cwd:
        return "coachsync"
    home = os.path.expanduser("~")
    p = cwd
    for pre in (home + "/dev/projects/", home + "\\dev\\projects\\",
                home + "/dev/", home + "\\dev\\", home + "/", home + "\\"):
        if p.startswith(pre):
            p = p[len(pre):]
            break
    return re.split(r"[\\/]", p.strip("/\\"))[0] or "root"


def cost_of(model, speed, it, ot, cr, cc1h, cc5m, ccrem):
    rates = FAST[model] if (speed == "fast" and model in FAST) else PRICES[model]
    if model == "claude-haiku-5-5" and it + cr + cc1h + cc5m + ccrem > 100_000:
        rates = (0.50, 2.50)
    bi, bo = rates[0] / 1e6, rates[1] / 1e6
    return it * bi + ot * bo + cr * bi * CACHE_READ_MULTIPLIERS.get(model, 0.1) + cc1h * bi * 2.0 + (cc5m + ccrem) * bi * 1.25


def connect():
    os.makedirs(BASE_DIR, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS requests(
            request_id TEXT PRIMARY KEY, day TEXT, model TEXT, project TEXT, cwd TEXT,
            speed TEXT, cost REAL, in_tok INT, out_tok INT, cache_read INT,
            cc_1h INT, cc_5m INT, cc_rem INT, ingested_at TEXT);
        CREATE INDEX IF NOT EXISTS idx_day ON requests(day);
        CREATE INDEX IF NOT EXISTS idx_proj ON requests(project);
        CREATE INDEX IF NOT EXISTS idx_model ON requests(model);
        CREATE TABLE IF NOT EXISTS adjustments(
            id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, label TEXT, cost REAL, note TEXT);
        CREATE TABLE IF NOT EXISTS unpriced(model TEXT PRIMARY KEY, n INT, last_seen TEXT);
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
    """)
    return db


def meta_get(db, k, default=None):
    r = db.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()
    return r[0] if r else default


def meta_set(db, k, v):
    db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, str(v)))


def scan(db, full=False):
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    known = set(r[0] for r in db.execute("SELECT request_id FROM requests"))
    last_scan = float(meta_get(db, "last_scan_epoch", 0) or 0)
    cutoff = 0 if (full or not last_scan) else (last_scan - INCREMENTAL_BUFFER_S)

    # Sub-agents log below their session: <project>/<session>/subagents/**/*.jsonl
    files = glob.glob(os.path.join(PROJECTS, "**", "*.jsonl"), recursive=True)
    rows, unpriced = [], defaultdict(int)
    files_scanned = 0
    for fp in files:
        try:
            if cutoff and os.path.getmtime(fp) < cutoff:
                continue
        except OSError:
            continue
        files_scanned += 1
        slug = os.path.relpath(fp, PROJECTS).split(os.sep)[0]
        try:
            with open(fp, errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or '"assistant"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    if d.get("type") != "assistant":
                        continue
                    m = d.get("message", {})
                    u = m.get("usage")
                    if not u:
                        continue
                    rid = d.get("requestId") or m.get("id")
                    if not rid or rid in known:
                        continue
                    model = norm_model(m.get("model"))
                    it = u.get("input_tokens", 0) or 0
                    ot = u.get("output_tokens", 0) or 0
                    cr = u.get("cache_read_input_tokens", 0) or 0
                    cc = u.get("cache_creation", {}) or {}
                    cc1h = cc.get("ephemeral_1h_input_tokens", 0) or 0
                    cc5m = cc.get("ephemeral_5m_input_tokens", 0) or 0
                    cctot = u.get("cache_creation_input_tokens", 0) or 0
                    ccrem = max(0, cctot - cc1h - cc5m)
                    if model not in PRICES:
                        # Only alert on real-looking model ids; <synthetic>/empty
                        # placeholders are transcript noise, not unpriced models.
                        if model.startswith("claude"):
                            unpriced[model] += 1
                        continue
                    speed = u.get("speed", "standard")
                    day = (d.get("timestamp", "") or "")[:10] or "unknown"
                    cwd = d.get("cwd", "") or slug
                    c = cost_of(model, speed, it, ot, cr, cc1h, cc5m, ccrem)
                    known.add(rid)
                    rows.append((rid, day, model, project_of(cwd), cwd, speed, c,
                                 it, ot, cr, cc1h, cc5m, ccrem, now_iso))
        except OSError:
            continue

    if rows:
        db.executemany(
            "INSERT OR IGNORE INTO requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    for mdl, n in unpriced.items():
        db.execute(
            "INSERT INTO unpriced(model,n,last_seen) VALUES(?,?,?) "
            "ON CONFLICT(model) DO UPDATE SET n=n+excluded.n, last_seen=excluded.last_seen",
            (mdl, n, now_iso))
    meta_set(db, "last_scan_epoch", time.time())
    meta_set(db, "last_scan_iso", now_iso)
    if not meta_get(db, "inception_iso"):
        meta_set(db, "inception_iso", now_iso)
    db.commit()
    return len(rows), files_scanned, dict(unpriced)


def fmt(x):
    return f"${x:,.2f}"


def write_ledger(db):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    month = today[:7]
    tx_total = db.execute("SELECT COALESCE(SUM(cost),0) FROM requests").fetchone()[0]
    tx_reqs = db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    adj_total = db.execute("SELECT COALESCE(SUM(cost),0) FROM adjustments").fetchone()[0]
    today_cost = db.execute("SELECT COALESCE(SUM(cost),0) FROM requests WHERE day=?", (today,)).fetchone()[0]
    mtd = db.execute("SELECT COALESCE(SUM(cost),0) FROM requests WHERE day LIKE ?", (month + "%",)).fetchone()[0]
    inception = meta_get(db, "inception_iso", "?")

    L = []
    L.append("# Claude Code API cost ledger\n")
    L.append(f"_Updated {meta_get(db,'last_scan_iso','?')} - prune-proof, accumulating since {inception}._\n")
    L.append(f"- **All-time (transcript-derived):** {fmt(tx_total)}  ({tx_reqs:,} requests)")
    if adj_total:
        L.append(f"- **Manual adjustments (documented pruned spend):** {fmt(adj_total)}")
        L.append(f"- **All-time TOTAL incl. adjustments:** {fmt(tx_total + adj_total)}")
    L.append(f"- This month ({month}): {fmt(mtd)}   |   Today ({today}): {fmt(today_cost)}\n")

    L.append("## Last 14 days\n")
    L.append("| Date | Requests | Cost |\n|---|--:|--:|")
    for day, n, c in db.execute(
            "SELECT day, COUNT(*), SUM(cost) FROM requests WHERE day!='unknown' "
            "GROUP BY day ORDER BY day DESC LIMIT 14"):
        L.append(f"| {day} | {n:,} | {fmt(c)} |")

    L.append("\n## By project (all-time, transcript-derived)\n")
    L.append("| Project | Requests | Cost |\n|---|--:|--:|")
    for proj, n, c in db.execute(
            "SELECT project, COUNT(*), SUM(cost) FROM requests GROUP BY project ORDER BY SUM(cost) DESC LIMIT 25"):
        L.append(f"| {proj} | {n:,} | {fmt(c)} |")

    L.append("\n## By model (all-time, transcript-derived)\n")
    L.append("| Model | Requests | Cost |\n|---|--:|--:|")
    for mdl, n, c in db.execute(
            "SELECT model, COUNT(*), SUM(cost) FROM requests GROUP BY model ORDER BY SUM(cost) DESC"):
        L.append(f"| {mdl} | {n:,} | {fmt(c)} |")

    adjs = db.execute("SELECT day,label,cost,note FROM adjustments ORDER BY day").fetchall()
    if adjs:
        L.append("\n## Manual adjustments\n")
        L.append("| Date | Label | Cost | Note |\n|---|---|--:|---|")
        for day, label, c, note in adjs:
            L.append(f"| {day} | {label} | {fmt(c)} | {note or ''} |")

    unp = db.execute("SELECT model,n,last_seen FROM unpriced ORDER BY n DESC").fetchall()
    unp = [row for row in unp if row[0].startswith("claude") and row[0] not in PRICES]
    if unp:
        L.append("\n## Unpriced models seen (add to PRICES in cc_cost_ledger.py!)\n")
        for mdl, n, ls in unp:
            L.append(f"- `{mdl}` x{n} (last {ls[:10]})")

    with open(LEDGER_MD, "w") as fh:
        fh.write("\n".join(L) + "\n")
    return tx_total, adj_total, tx_reqs, today_cost, mtd


def main():
    args = set(sys.argv[1:])
    db = connect()
    new_n, files_n, unpriced = 0, 0, {}
    if "--report" not in args:
        new_n, files_n, unpriced = scan(db, full=("--full" in args))
    tx_total, adj_total, tx_reqs, today_cost, mtd = write_ledger(db)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    print(f"{today} | +{new_n} new reqs ({files_n} files) | today {fmt(today_cost)} | "
          f"MTD {fmt(mtd)} | all-time {fmt(tx_total)} (+adj {fmt(tx_total + adj_total)}) | "
          f"{tx_reqs:,} reqs -> {LEDGER_MD}")
    if unpriced:
        # stderr so the daily-health-check wrapper surfaces it as an alert
        print(f"ALERT: cc_cost_ledger saw UNPRICED models {unpriced} - add them to PRICES "
              f"or the all-time total undercounts. See {LEDGER_MD}", file=sys.stderr)
    db.close()


if __name__ == "__main__":
    main()
