#!/usr/bin/env python3
"""Build SCSDI pilot RSS feeds from the source list.

For each outlet in sources.json we query Google News RSS with
    "<keyword>" site:<domain> when:<window>
in the outlet's own language locale, then merge everything into one
deduplicated, reverse-chronological feed the coding team can subscribe to.

Why Google News RSS: the coding notes show the team already fell back to
Google `site:` searches whenever an outlet's own search was broken, infinite-
scrolling, or undated. The below procedure aims to replicate this process. 

Stdlib for crawling/feed-building; the article archive lives in Postgres (db.py,
needs DATABASE_URL). Runs the same locally, in GitHub Actions, or serverless.

Usage:
    python build_feed.py                 # all sources, 7-day window
    python build_feed.py --days 14       # widen window
    python build_feed.py --limit 5       # first 5 sources (quick test)
    python build_feed.py --only scmp.com,rappler.com
"""
import argparse
import csv
import datetime as dt
import html
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import db  # Postgres-backed article archive (source of truth)

HERE = Path(__file__).resolve().parent
SOURCES = HERE / "sources.json"
OUT_DIR = HERE / "public"
ARCHIVE_DIR = HERE / "archive"
ARCHIVE_FILE = ARCHIVE_DIR / "articles.jsonl"   # historical snapshot only (archive now in Postgres)
REPORTS_DIR = HERE / "reports"                   # one JSON per crawl run

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
GNEWS = "https://news.google.com/rss/search"

# Need to revise: 
# Standardised multilingual term table. The procedure is uniform -- every site
# is queried the same way -- but each site gets the OR string in ITS language,
# because Google News gates results by locale (hl/gl): under a Japanese locale
# only the Japanese branch can match, so bundling every language into one string
# adds dead weight that (a) makes Google silently drop `site:` and (b) drags in
# noise (bare 南海 means "Nankai" in Japanese: ferry, railway, the Nankai Trough
# quake -- not the sea; Japanese must use 南シナ海). Short per-language queries
# keep `site:` honoured and precision high.

LANG_TERMS = {
    "en":    ["South China Sea", "West Philippine Sea"],
    "en-PH": ["South China Sea", "West Philippine Sea",
              "Dagat Kanlurang Pilipinas", "Dagat Timog Tsina"],
    "id":    ["Laut China Selatan", "Laut Cina Selatan", "Laut Natuna Utara"],
    "ja":    ["南シナ海"],
    "zh":    ["南海", "南中國海", "南中国海"],   # trad + simplified "South China Sea"
    "vi":    ["Biển Đông"],
}


def term_key(hl: str, country: str) -> str:
    if hl.startswith("zh"):
        return "zh"
    if hl in ("ja", "id", "vi"):
        return hl
    return "en-PH" if country == "PH" else "en"


def query_for(hl: str, country: str) -> str:
    terms = LANG_TERMS[term_key(hl, country)]
    return " OR ".join(f'"{t}"' for t in terms)


def gnews_url(domain: str, days: int, hl: str, gl: str, ceid: str, country: str) -> str:
    q = f"{query_for(hl, country)} site:{domain} when:{days}d"
    params = urllib.parse.urlencode({"q": q, "hl": hl, "gl": gl, "ceid": ceid})
    return f"{GNEWS}?{params}"


def split_days(first, last, parts):
    """Cut the days first..last into `parts` consecutive (first, last) ranges, longer ones first."""
    n = (last - first).days + 1
    out = []
    for i in range(parts):
        size = n // parts + (i < n % parts)
        out.append((first, first + dt.timedelta(days=size - 1)))
        first += dt.timedelta(days=size)
    return out


def feed_urls(s, days: int, today):
    """The searches for one outlet: normally one. An outlet with "split": 2 in sources.json (it can fill
    Google's ~100-result cap in a week) gets one search per part of the window; main() joins the results."""
    parts = s.get("split", 1)
    if parts < 2:
        return [gnews_url(s["domain"], days, s["hl"], s["gl"], s["ceid"], s["country"])]
    urls = []
    for first, last in split_days(today - dt.timedelta(days=days), today, parts):
        q = f"{query_for(s['hl'], s['country'])} site:{s['domain']} after:{first - dt.timedelta(days=1)}"
        if last < today:                      # the newest part stays open-ended
            q += f" before:{last + dt.timedelta(days=1)}"
        urls.append(f"{GNEWS}?" + urllib.parse.urlencode({"q": q, "hl": s["hl"], "gl": s["gl"], "ceid": s["ceid"]}))
    return urls


def fetch(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_items(xml_bytes: bytes, source):
    """Yield normalised items from a Google News RSS payload."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return
    for it in root.iter("item"):
        def t(tag):
            el = it.find(tag)
            return el.text.strip() if el is not None and el.text else ""
        title = t("title")
        link = t("link")
        if not title or not link:
            continue
        pub = t("pubDate")
        # Google appends " - Outlet" to titles; keep as-is, it names the outlet.
        src_el = it.find("source")
        outlet = src_el.text.strip() if src_el is not None and src_el.text else source["name"]
        yield {
            "title": title,
            "link": link,
            "pubDate": pub,
            "pub_dt": parse_date(pub),
            "outlet": outlet,
            "source_name": source["name"],
            "country": source["country"],
            "domain": source["domain"],
            "keyword": source["keyword"],
        }


def parse_date(s: str):
    for fmt in ("%a, %d %b %Y %H:%M:%S %Z", "%a, %d %b %Y %H:%M:%S %z"):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def norm_key(item):
    """Dedup key: normalised title (strip trailing ' - Outlet')."""
    t = re.sub(r"\s+-\s+[^-]+$", "", item["title"]).lower()
    return re.sub(r"\W+", " ", t).strip()


def esc(s: str) -> str:
    return html.escape(s or "", quote=False)


# ---- Relevance (rule-based v1) -------------------------------------------
# Google News does not strictly enforce the exact phrase, so broad outlets
# (e.g. Military Times) return off-topic items. An item is "relevant" if its
# title contains a South China Sea sea-name, a named feature/shoal, or a
# maritime-actor term, in any of the tracked languages.
#
# The term dictionary lives in term_dictionary.csv (NOT in this file), so the
# list can be reviewed and edited without touching code:
#   term    lower-case string to look for in the headline
#   tier    sea | feature | actor | exclude | exclude_url
#           (tier priority: sea > feature > actor). `exclude` = index-page
#           markers tested on the HEADLINE (tag / topic / author / archive pages,
#           never an article); `exclude_url` = markers tested on the resolved
#           publisher URL path (e.g. /tag/), for index pages whose headline gives
#           no sign. Index pages are tagged relevant=False, tier="index".
#   language  language the term is written in: ISO 639-1 code (en, tl, id, ms, vi,
#           zh, ja, ...), several joined with `|` (e.g. id|ms), or `any` for a
#           proper name written the same in every language (blank = any).
#           Descriptive/label only: it does NOT restrict which headlines a term
#           is tested against (every active term is tested on every headline).
#   match   substring (default) | word | prefix | regex
#           `word` requires non-letter/digit characters on both sides; use it
#           for short terms (e.g. PCG, BRP) that would otherwise match inside
#           longer words. `prefix` = headline starts with the term. `regex` = a
#           Python regex on the lower-cased headline (exclude rows only; use
#           sparingly, e.g. `^#\s`). Terms are trimmed, so never rely on a
#           leading/trailing space.
#   active  1 (default) | 0              -- 0 switches a term off without deleting it
#   note    free text (why a term is in/out)
# Keep CODEBOOK.md in lockstep with this file.

DICTIONARY = HERE / "term_dictionary.csv"
_TIERS = ("sea", "feature", "actor", "exclude", "exclude_url")
_MATCHES = ("substring", "word", "prefix", "regex")
_FALSY = {"0", "false", "no", "off"}
_LANG_CODE = re.compile(r"^[a-z]{2,3}(-[a-z0-9]+)?$")


def _parse_langs(raw, where):
    """'id|ms' -> ('id', 'ms'); blank or 'any' -> ('any',). Rejects typos/mixes."""
    codes = tuple(c.strip().lower() for c in (raw or "any").split("|") if c.strip()) or ("any",)
    if "any" in codes and len(codes) > 1:
        raise SystemExit(f"{where}: 'any' cannot be combined with other languages ({raw!r})")
    for c in codes:
        if c != "any" and not _LANG_CODE.match(c):
            raise SystemExit(f"{where}: bad language code {c!r} (use ISO 639-1 like en, vi, zh; "
                             f"join several with '|'; or 'any')")
    return codes


def load_dictionary(path=DICTIONARY):
    """Read term_dictionary.csv -> {tier: [(term, match, langs), ...]} (active rows only).

    Fails loudly: a missing/empty dictionary would otherwise silently mark every
    article as not relevant."""
    if not path.exists():
        raise SystemExit(f"term dictionary not found: {path}")
    out = {t: [] for t in _TIERS}
    with path.open(encoding="utf-8-sig", newline="") as f:
        for n, row in enumerate(csv.DictReader(f), start=2):
            term = (row.get("term") or "").strip().lower()
            if not term:
                continue
            if (row.get("active") or "1").strip().lower() in _FALSY:
                continue
            tier = (row.get("tier") or "").strip().lower()
            match = (row.get("match") or "substring").strip().lower()
            if tier not in _TIERS:
                raise SystemExit(f"{path.name} line {n}: bad tier {tier!r} (use {'/'.join(_TIERS)})")
            if match not in _MATCHES:
                raise SystemExit(f"{path.name} line {n}: bad match {match!r} (use {'/'.join(_MATCHES)})")
            if match in ("prefix", "regex") and tier != "exclude":
                raise SystemExit(f"{path.name} line {n}: match {match!r} is only for exclude rows")
            if match == "regex":
                try:
                    re.compile(term)
                except re.error as e:
                    raise SystemExit(f"{path.name} line {n}: bad regex {term!r}: {e}")
            langs = _parse_langs(row.get("language"), f"{path.name} line {n}")
            out[tier].append((term, match, langs))
    for t in ("sea", "feature", "actor"):
        if not out[t]:
            raise SystemExit(f"{path.name}: no active terms for tier {t!r}")
    return out


def _compile(entries):
    """One compiled regex per tier; `substring` terms match anywhere (same as the
    old `term in title.lower()`), `word` terms need non-word characters around."""
    parts = []
    for term, match, _langs in entries:
        pat = re.escape(term)
        parts.append(rf"(?<!\w){pat}(?!\w)" if match == "word" else pat)
    return re.compile("|".join(parts)) if parts else None


_DICT = load_dictionary()

# Plain term lists (active rows), kept under the old names because archive_text.py
# imports them for the body-level text check.
REL_SEA = [e[0] for e in _DICT["sea"]]
REL_FEATURE = [e[0] for e in _DICT["feature"]]
REL_ACTOR = [e[0] for e in _DICT["actor"]]

# Google News mixes non-article index pages into results: tag / topic /
# author / section-archive pages and reporter article lists. They are never
# codeable events, and their "text" is a list of other headlines, so they are
# excluded before relevance (and skipped by the text/Wayback archiver).


def make_index_check(entries):
    """`is_index(title) -> bool` from the `exclude` rows (headline markers)."""
    subs, prefixes, regexes = [], [], []
    for term, match, _langs in entries:
        if match == "prefix":
            prefixes.append(term)
        elif match == "regex":
            regexes.append(re.compile(term))
        else:
            subs.append(term)

    def is_index(title):
        low = (title or "").strip().lower()
        return (low.startswith(tuple(prefixes)) if prefixes else False) \
            or any(s in low for s in subs) or any(r.search(low) for r in regexes)
    return is_index


def make_index_url_check(entries):
    """`is_index_url(url) -> bool` from the `exclude_url` rows (URL path markers)."""
    marks = [e[0] for e in entries]

    def is_index_url(url):
        if not url:
            return False
        path = urllib.parse.urlparse(url.lower()).path
        return any(m in path for m in marks)
    return is_index_url


is_index_title = make_index_check(_DICT["exclude"])
is_index_url = make_index_url_check(_DICT["exclude_url"])


def make_relevance(dictionary):
    """Build a `relevance(title) -> (is_relevant, tier)` function from a loaded
    dictionary (see load_dictionary). The live filter below is made from
    term_dictionary.csv; compare_filters.py calls this with other dictionaries to
    test them through the exact same matching code. Index pages return
    (False, "index")."""
    matchers = {t: _compile(dictionary[t]) for t in ("sea", "feature", "actor")}
    is_index = make_index_check(dictionary["exclude"])

    def relevance(title: str):
        t = (title or "").strip()
        if is_index(t):   # index pages, not articles
            return False, "index"
        # Term lists are lower-case; Unicode .lower() covers Vietnamese diacritics and
        # is a no-op for CJK, so one case-folded check works for every language.
        low = t.lower()
        for tier in ("sea", "feature", "actor"):   # first matching tier wins
            if matchers[tier].search(low):
                return True, tier
        return False, "none"

    return relevance


relevance = make_relevance(_DICT)   # the live filter


def is_nonarticle(title: str, url: str = "") -> bool:
    """True for an index page, judged by headline and (if known) resolved URL."""
    return is_index_title(title) or is_index_url(url)


def classify(rec):
    """(relevant, tier) for an archived record: headline relevance, then the
    resolved-URL index check once resolve_links.py / archive_text.py has
    decoded the Google News link."""
    rel, tier = relevance(rec.get("title"))
    if tier != "index" and is_index_url(rec.get("resolved_url")):
        return False, "index"
    return rel, tier


def load_archive():
    """Return (records_by_key, ordered_list) from the Postgres archive."""
    return db.load_archive()


def build_rss(items, title, desc, self_url=""):
    now = dt.datetime.now(dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
        "<channel>",
        f"<title>{esc(title)}</title>",
        "<link>https://github.com/</link>",
        f"<description>{esc(desc)}</description>",
        f"<lastBuildDate>{now}</lastBuildDate>",
        "<language>en</language>",
    ]
    if self_url:
        parts.append(f'<atom:link href="{esc(self_url)}" rel="self" type="application/rss+xml"/>')
    for it in items:
        cat = f'{it["country"]} / {esc(it["source_name"])}'
        tier = it.get("tier", "")
        desc_txt = f'[{it["country"]} · {esc(it["source_name"])}] match: {esc(tier)}'
        if it.get("found_by") == "requery":
            desc_txt += " · late find"
        parts += [
            "<item>",
            f"<title>{esc(it['title'])}</title>",
            f"<link>{esc(it['link'])}</link>",
            f"<guid isPermaLink=\"false\">{esc(it.get('key') or norm_key(it))}</guid>",
            f"<category>{cat}</category>",
            f"<description>{desc_txt}</description>",
        ]
        if it.get("pubDate"):
            parts.append(f"<pubDate>{esc(it['pubDate'])}</pubDate>")
        parts.append("</item>")
    parts += ["</channel>", "</rss>"]
    return "\n".join(parts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7,
                    help="Google fetch depth (when:Nd); kept at 7 to respect the "
                         "~100-article/query cap (see codebook)")
    ap.add_argument("--window-days", type=int, default=7,
                    help="dashboard/feed display window in days, built from the "
                         "accumulated archive; matches --days by default")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", default="")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between requests")
    ap.add_argument("--no-crawl", action="store_true",
                    help="skip fetching; re-tag relevance on the archive and rebuild outputs")
    ap.add_argument("--dedup", action="store_true",
                    help="re-enable deduplication (default: OFF, per codebook Stage 3 -- "
                         "every fetched item is recorded so duplicates stay visible)")
    args = ap.parse_args()

    sources = json.loads(SOURCES.read_text(encoding="utf-8"))
    if args.only:
        want = {d.strip() for d in args.only.split(",")}
        sources = [s for s in sources if s["domain"] in want]
    if args.limit:
        sources = sources[: args.limit]

    for d in (OUT_DIR, ARCHIVE_DIR, REPORTS_DIR):
        d.mkdir(exist_ok=True)
    db.init_schema()

    # Persistent state: `ordered` is the full append-only list (keeps duplicates);
    # `by_key` collapses by normalized title. Dedup is OFF by default (codebook
    # Stage 3), so we record every fetched item and build outputs from the full
    # list; --dedup restores title-keyed skipping.
    by_key, ordered = load_archive()
    seen = set(by_key) if args.dedup else set()
    now = dt.datetime.now(dt.timezone.utc)
    now_iso = now.isoformat()
    now_naive = now.replace(tzinfo=None)

    new_records, per_source = [], []

    if args.no_crawl:
        # Maintenance mode: recompute relevance for the whole archive (e.g. after
        # the filter changed) and rewrite it; don't fetch or touch status/reports.
        sources = []
        for rec in ordered:
            rec["relevant"], rec["tier"] = classify(rec)
        db.replace_all(ordered)
        print(f"Re-tagged {len(ordered)} archived records.")

    for i, s in enumerate(sources, 1):
        found, status = {}, "ok"               # by link: the parts of a split search overlap a little
        for n, url in enumerate(feed_urls(s, args.days, now.date())):
            if n:
                time.sleep(args.delay)
            try:
                for it in parse_items(fetch(url), s):
                    found.setdefault(it["link"], it)
            except Exception as e:  # noqa: BLE001
                status = f"ERROR: {e}"         # keep what the other part returned
        items = list(found.values())
        n_new = n_new_rel = 0
        for it in items:
            k = norm_key(it)
            if args.dedup and k in seen:   # seen in a prior run/source -> skip
                continue
            if args.dedup:
                seen.add(k)
            rel, tier = relevance(it["title"])
            rec = {
                "key": k, "title": it["title"], "link": it["link"],
                "pubDate": it["pubDate"], "outlet": it["outlet"],
                "source_name": it["source_name"], "country": it["country"],
                "domain": it["domain"], "relevant": rel, "tier": tier,
                "first_seen": now_iso, "text_archived": False,
            }
            new_records.append(rec)
            if args.dedup:
                by_key[k] = rec
            n_new += 1
            n_new_rel += int(rel)
        per_source.append({
            "domain": s["domain"], "country": s["country"], "hl": s["hl"],
            "fetched": len(items), "new": n_new, "new_relevant": n_new_rel,
            "status": status,
        })
        print(f"[{i:>2}/{len(sources)}] {s['domain']:<28} {s['hl']:<6} "
              f"fetched={len(items):<3} new={n_new:<3} new_rel={n_new_rel:<3} {status}",
              flush=True)
        if i < len(sources):
            time.sleep(args.delay)

    # Append new records to the permanent archive (Postgres).
    if new_records:
        db.insert_many(new_records)

    # Rolling outputs are built from the FULL archive within the time window.
    cutoff = now_naive - dt.timedelta(days=args.window_days)

    def rec_dt(rec):
        d = parse_date(rec.get("pubDate") or "")
        if d is None:
            try:
                d = dt.datetime.fromisoformat(rec["first_seen"])
            except (ValueError, KeyError):
                return dt.datetime.min
        return d.astimezone(dt.timezone.utc).replace(tzinfo=None) if d.tzinfo else d

    # Build outputs from the full record list so duplicates stay visible when dedup
    # is off; with --dedup, by_key holds one record per normalized title.
    all_records = list(by_key.values()) if args.dedup else (ordered + new_records)
    archive_total = len(all_records)
    # Late finds from requery.py are older than the window by publication date, so
    # show them for a window's length after they were FOUND instead.
    late_cutoff = (now - dt.timedelta(days=args.window_days)).isoformat()

    def in_window(r):
        return rec_dt(r) >= cutoff or (r.get("found_by") == "requery" and r["first_seen"] >= late_cutoff)

    window = sorted((r for r in all_records if in_window(r)),
                    key=rec_dt, reverse=True)
    relevant = [r for r in window if r["relevant"]]

    # feed.xml: the high-signal coder feed -> relevant items only.
    (OUT_DIR / "feed.xml").write_text(build_rss(
        relevant,
        title="SCSDI — South China Sea news watch (pilot)",
        desc=f"Relevance-filtered SCS articles from {len(sources)} tracked outlets, "
             f"last {args.window_days} days. Auto-generated.",
    ), encoding="utf-8")

    # feed.json / feed-data.js: ALL windowed items with a relevance flag, so the
    # dashboard can show everything and let a coder audit the filter.
    payload = {
        "generated": now_iso,
        "window_days": args.window_days,
        "n_sources": len(sources),
        "n_items": len(window),
        "n_relevant": len(relevant),
        "new_this_run": len(new_records),
        "archive_total": archive_total,
        "items": window,
    }
    (OUT_DIR / "feed.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT_DIR / "feed-data.js").write_text(
        "window.FEED_DATA=" + json.dumps(payload, ensure_ascii=False) + ";",
        encoding="utf-8")

    # Per-run report: how many NEW, non-duplicate articles each source produced.
    report = {
        "generated": now_iso,
        "window_days": args.window_days,
        "new_this_run": len(new_records),
        "new_relevant_this_run": sum(1 for r in new_records if r["relevant"]),
        "archive_total": archive_total,
        "per_source": sorted(per_source, key=lambda r: r["new"], reverse=True),
    }
    # In --no-crawl rebuilds, keep the last real run's status/report intact.
    if not args.no_crawl:
        report_json = json.dumps(report, ensure_ascii=False, indent=2)
        (OUT_DIR / "status.json").write_text(report_json, encoding="utf-8")
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        (REPORTS_DIR / f"run-{stamp}.json").write_text(report_json, encoding="utf-8")

    ok = sum(1 for r in per_source if r["status"] == "ok")
    print(f"\nSources ok: {ok}/{len(sources)}  |  new this run: {len(new_records)} "
          f"({report['new_relevant_this_run']} relevant)  |  archive total: {archive_total}")
    print(f"Window: {len(window)} items ({len(relevant)} relevant) -> feed.xml")
    print("Wrote feed.xml, feed.json, feed-data.js"
          + ("" if args.no_crawl else ", status.json, reports/run-*.json"))


if __name__ == "__main__":
    main()
