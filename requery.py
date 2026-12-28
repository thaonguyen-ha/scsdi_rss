#!/usr/bin/env python3
"""Run the same Google News query on date x, again 2 weeks later, and again 4 weeks later.

Google returns a different number of results for the same search from one day to the next, and keeps
surfacing articles after they were published. build_feed.py only looks back 7 days, so an article that
turns up later is missed. Here x is every Monday and the query covers the full week before it (Monday to
Sunday). Its dates are fixed, so all three runs send exactly the same text, one query per outlet. Each run
adds only articles whose headline is not in the archive yet. An outlet with "split": 2 in sources.json (The
Star, which can fill Google's ~100-result cap) gets two queries, Monday-Thursday and Friday-Sunday.

    python requery.py                      # every run that is due, up to --max-queries
    python requery.py --weeks 0,2,4,8      # add a fourth run
    python requery.py --offline-archive articles.json --out-dir test_run   # test: no database

Every query is one row in archive/requery_log.csv: compare `in_week` across weeks_later to see how the
result size changes, and `new` to see whether a later run still pays off. A row with status=ok is never
repeated, so an interrupted or rate-limited run continues where it stopped; a run stays due for
--catch-up days.

Articles found by a later run carry found_by="requery" and weeks_later, and build_feed.py shows them in
the feed for a week after they are found. In CI this must share build-feed's concurrency group, because
other jobs rewrite the whole database table.
"""
import argparse
import csv
import datetime as dt
import json
import random
import sys
import time
import urllib.error
import urllib.parse
from collections import defaultdict
from pathlib import Path

import build_feed as bf

LOG_NAME = "requery_log.csv"
LOG_FIELDS = ["run_date", "weeks_later", "domain", "hl", "fetched", "in_week", "new", "new_relevant", "capped",
              "status", "queried_utc", "query"]
CAP = 100   # Google News returns at most about 100 items per query


def build_queries(src, x):
    """[(query, first day, last day)] for run date x: the 7 days before it, in one part or more.
    after:/before: edges are fuzzy, so ask for one extra day before and filter by publication date afterwards."""
    day = dt.timedelta(days=1)
    return [(f"{bf.query_for(src['hl'], src['country'])} site:{src['domain']} after:{first - day} before:{last + day}",
             first, last) for first, last in bf.split_days(x - 7 * day, x - day, src.get("split", 1))]


def fetch_items(src, query, waits):
    """-> (items, status). Waits and retries when Google rate-limits or fails."""
    url = f"{bf.GNEWS}?" + urllib.parse.urlencode({"q": query, "hl": src["hl"], "gl": src["gl"], "ceid": src["ceid"]})
    status = ""
    for wait in [0, *waits]:
        time.sleep(wait)
        try:
            raw = bf.fetch(url)
            if b"<rss" not in raw[:500]:
                status = "not_rss"; continue          # a consent or block page, not an empty result
            return list(bf.parse_items(raw, src)), "ok"
        except urllib.error.HTTPError as e:
            status = f"http_{e.code}"
            if e.code != 429 and e.code < 500: break
        except Exception as e:  # noqa: BLE001
            status = f"error: {type(e).__name__}"
    return [], status


def read_log(path):
    if not path.exists(): return []
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def due(sources, weeks, catch_up, today, log):
    """(x, weeks_later, source, (query, first, last)) still to query, the ones closest to expiring first."""
    done = {(r["run_date"], int(r["weeks_later"]), r["hl"], r["query"]) for r in log if r["status"] == "ok"}
    monday = today - dt.timedelta(days=today.weekday())
    out = []
    for back in range(catch_up // 7, -1, -1):
        for later in weeks:
            x = monday - dt.timedelta(weeks=later + back)
            if (today - x).days - 7 * later <= catch_up:
                out += [(x, later, s, q) for s in sources for q in build_queries(s, x)
                        if (x.isoformat(), later, s["hl"], q[0]) not in done]
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--weeks", default="0,2,4", help="run the query on date x and this many weeks later")
    ap.add_argument("--catch-up", type=int, default=6, help="keep a missed run due for this many more days")
    ap.add_argument("--max-queries", type=int, default=150, help="stop after this many; the rest stay due")
    ap.add_argument("--delay", type=float, default=6.0, help="seconds between queries, plus 0-3 at random")
    ap.add_argument("--max-fails", type=int, default=3, help="stop after this many failed queries in a row")
    ap.add_argument("--only", default="", help="comma-separated domains")
    ap.add_argument("--offline-archive", help="read known headlines from this JSON file instead of the database, "
                                              "and write new articles to --out-dir")
    ap.add_argument("--out-dir", help="folder for the log and results in offline mode")
    a = ap.parse_args()
    if bool(a.offline_archive) != bool(a.out_dir):
        ap.error("--offline-archive and --out-dir go together")
    if hasattr(sys.stdout, "reconfigure"): sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    weeks = sorted({int(x) for x in a.weeks.split(",")})
    sources = list({(s["domain"], s["hl"]): s for s in json.loads(bf.SOURCES.read_text(encoding="utf-8"))}.values())
    if a.only:
        sources = [s for s in sources if s["domain"] in a.only.split(",")]
    out = Path(a.out_dir) if a.out_dir else bf.ARCHIVE_DIR
    out.mkdir(parents=True, exist_ok=True)
    log_path = out / LOG_NAME
    now = dt.datetime.now(dt.timezone.utc)
    todo = due(sources, weeks, a.catch_up, now.date(), read_log(log_path))
    print(f"{len(todo)} queries due (weeks later: {weeks}); running up to {a.max_queries}", flush=True)
    if not todo: return

    if a.offline_archive:
        seen = {r["key"] for r in json.loads(Path(a.offline_archive).read_text(encoding="utf-8"))["items"]}
        found_path = out / "new_articles.jsonl"
        if found_path.exists():
            seen |= {json.loads(line)["key"] for line in found_path.open(encoding="utf-8")}
    else:
        seen = set(bf.load_archive()[0])

    new, rows, fails = [], [], 0
    batch = todo[:a.max_queries]
    for n, (x, later, src, (query, first, last)) in enumerate(batch, 1):
        items, status = fetch_items(src, query, waits=[30, 90])
        in_week = found = found_rel = 0
        for it in items:
            pub = it["pub_dt"]
            if pub is None or not 1 <= (x - pub.date()).days <= 7: continue
            in_week += first <= pub.date() <= last    # so the parts of a split week add up without overlap
            key = bf.norm_key(it)
            if key in seen: continue
            seen.add(key)
            rel, tier = bf.relevance(it["title"])
            new.append({"key": key, "title": it["title"], "link": it["link"], "pubDate": it["pubDate"],
                        "outlet": it["outlet"], "source_name": it["source_name"], "country": it["country"],
                        "domain": it["domain"], "relevant": rel, "tier": tier, "first_seen": now.isoformat(),
                        "text_archived": False, **({"found_by": "requery", "weeks_later": later} if later else {})})
            found += 1; found_rel += rel
        rows.append(dict(run_date=x.isoformat(), weeks_later=later, query=query, domain=src["domain"], hl=src["hl"], fetched=len(items),
                         in_week=in_week, new=found, new_relevant=found_rel, capped=int(len(items) >= CAP),
                         status=status, queried_utc=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")))
        print(f"[{n:>3}/{len(batch)}] {x} +{later}w {src['domain']:<22} {src['hl']:<6} fetched={len(items):<3} "
              f"in_week={in_week:<3} new={found:<3} new_rel={found_rel:<3} {status}", flush=True)
        fails = 0 if status == "ok" else fails + 1
        if fails >= a.max_fails:
            print(f"Stopping: {fails} failed queries in a row, probably rate-limited. The rest stay due."); break
        if n < len(batch): time.sleep(a.delay + random.uniform(0, 3))

    # Articles first, then the log: if saving fails, those runs stay due and are repeated.
    if a.offline_archive:
        with (out / "new_articles.jsonl").open("a", encoding="utf-8") as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in new)
    elif new:
        bf.db.insert_many(new)
    is_new_file = not log_path.exists()
    with log_path.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS, lineterminator="\n")
        if is_new_file: w.writeheader()
        w.writerows(rows)

    by_run = defaultdict(list)
    for r in rows: by_run[(r["weeks_later"], r["run_date"])].append(r)
    print("\nweeks later  run date x  queries  failed  in_week  new  new_relevant")
    for (later, x), rs in sorted(by_run.items()):
        print(f"{later:>11}  {x}  {len(rs):>7}  {sum(r['status'] != 'ok' for r in rs):>6}  {sum(r['in_week'] for r in rs):>7}  "
              f"{sum(r['new'] for r in rs):>3}  {sum(r['new_relevant'] for r in rs):>12}")


if __name__ == "__main__":
    main()
