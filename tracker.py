#!/usr/bin/env python3
"""pillar-tracker - niche outlier detection for the 7 "Wait, why?" pillars.

There is no API endpoint for "what is trending in my niche". The API returns
cumulative view counts; velocity is the difference between two snapshots you
took yourself. So this tool polls, stores, and scores over time.

Usage:
    export YOUTUBE_API_KEY=...
    python3 tracker.py poll              # build/refresh the pools (expensive)
    python3 tracker.py poll --watchlist  # cheap: re-poll known channels only
    python3 tracker.py report            # write report.html
    python3 tracker.py status            # what's in the db, quota used

Day one produces no rankings - there are no deltas yet. Expect real signal
from day two and something trustworthy after about a week.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from store import Store
from youtube_api import QuotaExceeded, YouTube, parse_duration, parse_iso, utcnow

HERE = Path(__file__).parent
SUB_CEILING = 100_000        # the watchlist rule: channels under 100k subs
POOL_WINDOW_HOURS = 72       # how far back search.list looks for new candidates
TRACK_WINDOW_DAYS = 21       # how long a video stays in the re-poll set
DEFAULT_BUDGET = 9_500       # leave headroom under the 10,000/day free quota


# --------------------------------------------------------------- helpers

def load_config() -> dict:
    with open(HERE / "pillars.json") as f:
        return json.load(f)


def api_key() -> str:
    key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    if not key:
        sys.exit(
            "YOUTUBE_API_KEY is not set.\n"
            "Get a free key: console.cloud.google.com -> new project ->\n"
            "enable 'YouTube Data API v3' -> Credentials -> Create API key.\n"
            "Then: export YOUTUBE_API_KEY=your_key_here"
        )
    return key


# ------------------------------------------------------------------ poll

def poll(args) -> None:
    cfg = load_config()
    store = Store(args.db)
    spent_before = store.units_spent_today()
    yt = YouTube(api_key(), budget=args.budget, spent=spent_before)

    print(f"Quota already spent today: {spent_before} of {args.budget}")

    try:
        if args.watchlist:
            _poll_watchlist(yt, store, max_channels=args.max_channels,
                            discover=args.discover)
        else:
            _poll_pools(yt, store, cfg, only=args.pillar)
    except QuotaExceeded as e:
        print(f"\nStopped on quota: {e}")
        print("Partial results are saved. Re-run tomorrow or raise --budget.")
    finally:
        store.record_units(yt.spent)
        store.commit()
        store.close()
        print(f"\nQuota spent this run: {yt.spent - spent_before} units "
              f"({yt.spent} total today)")


def _poll_pools(yt: YouTube, store: Store, cfg: dict,
                only: str | None = None) -> None:
    """Expensive path: search.list per seed phrase to find new candidates."""
    region = cfg.get("region", "US")
    pillars = cfg["pillars"]
    if only:
        if only not in pillars:
            sys.exit(f"Unknown pillar '{only}'. Options: {', '.join(pillars)}")
        pillars = {only: pillars[only]}

    for pid, p in pillars.items():
        print(f"\n[{p['label']}]")
        found: dict[str, str] = {}      # video_id -> seed that found it
        for seed in p["seeds"]:
            for vid in yt.search_recent(seed, POOL_WINDOW_HOURS, region):
                found.setdefault(vid, seed)

        if not found:
            print("  no candidates in window")
            continue

        items = yt.videos(list(found))
        print(f"  fetched stats for {len(items)} videos")

        # Resolve the channels we have not seen recently, so we can apply the
        # sub-100k filter. Cached channels cost nothing.
        chan_ids = {
            it["snippet"]["channelId"]
            for it in items
            if it.get("snippet", {}).get("channelId")
        }
        unknown = sorted(chan_ids - store.known_channels())
        if unknown:
            for ch in yt.channels(unknown):
                store.upsert_channel(ch)
            store.commit()
            print(f"  resolved {len(unknown)} new channels")

        english_only = cfg.get("english_only", True)
        qualifying = store.channels_under(SUB_CEILING)
        kept = dropped_big = dropped_lang = 0
        for it in items:
            cid = it.get("snippet", {}).get("channelId")
            if cid not in qualifying:
                dropped_big += 1
                continue
            if english_only and not YouTube.looks_english(it):
                dropped_lang += 1
                continue
            dur = parse_duration(
                it.get("contentDetails", {}).get("duration")
            )
            store.upsert_video(it, pid, found.get(it["id"]), dur)
            store.add_snapshot(it["id"], it.get("statistics", {}))
            kept += 1
        store.commit()
        msg = (f"  kept {kept} · dropped {dropped_big} over "
               f"{SUB_CEILING:,} subs")
        if english_only:
            msg += f" · dropped {dropped_lang} non-English"
        print(msg)


def _poll_watchlist(yt: YouTube, store: Store, max_channels: int = 300,
                    discover: bool = False) -> None:
    """Cheap path: re-snapshot tracked videos so velocity can be computed.

    This is the run you do most days, and by default it costs about 1 unit
    per 50 tracked videos - nothing else.

    Upload discovery (--discover) is OFF by default and should stay off.
    It harvests each watchlist channel's recent uploads, but a channel that
    matched one seed phrase once is not a topic-aligned channel: a candy
    unboxing channel that matched "what's inside a" will happily fill a
    science pillar with ASMR. Seeds match videos, not channels, so the
    weekly full poll - which runs the seed searches - is what keeps the
    pool on-topic. Even with the filters below, discovery is noisy.
    """
    tracked = store.tracked_video_ids(max_age_days=TRACK_WINDOW_DAYS)
    print(f"\nRe-snapshotting {len(tracked)} tracked videos "
          f"({(len(tracked) // 50) + 1} units)")
    if tracked:
        for it in yt.videos(tracked):
            store.add_snapshot(it["id"], it.get("statistics", {}))
        store.commit()

    if not discover:
        print("Upload discovery off (--discover turns it on; the weekly "
              "full poll is what finds new videos).")
        return

    channels = store.watchlist(SUB_CEILING, limit=max_channels)
    print(f"Checking uploads for {len(channels)} channels "
          f"(top {max_channels} by best recent video, 1 unit each)")
    new_ids: dict[str, str] = {}
    dead = skipped = 0
    for ch in channels:
        try:
            for vid in yt.uploads(ch["uploads_playlist"], limit=5):
                new_ids[vid] = ch["channel_id"]
        except QuotaExceeded:
            raise
        except RuntimeError as e:
            msg = " ".join(str(e).split())
            if "(404)" in msg:
                # Channel deleted, private or terminated - never retry it.
                store.mark_playlist_dead(ch["channel_id"])
                dead += 1
            else:
                skipped += 1
                if skipped <= 5:
                    print(f"  skipped {ch['title']}: {msg[:100]}")
    if dead:
        store.commit()
        print(f"  {dead} channels gone (404) - dropped from future runs")
    if skipped > 5:
        print(f"  ...and {skipped - 5} more errors suppressed")

    fresh = [v for v in new_ids if v not in set(tracked)]
    if not fresh:
        return

    english_only = load_config().get("english_only", True)
    existing = {
        r["video_id"]: r["pillar"]
        for r in store.db.execute(
            "SELECT video_id, pillar FROM videos"
        ).fetchall()
    }
    pillar_of_channel = {
        r["channel_id"]: r["pillar"]
        for r in store.db.execute(
            "SELECT channel_id, pillar, COUNT(*) n FROM videos "
            "GROUP BY channel_id ORDER BY n DESC"
        ).fetchall()
    }

    added = no_pillar = non_english = 0
    for it in yt.videos(fresh):
        cid = it.get("snippet", {}).get("channelId")
        pillar = existing.get(it["id"]) or pillar_of_channel.get(cid)
        if not pillar:
            # Never invent an "unsorted" bucket - if we cannot say which
            # pillar this belongs to, it does not belong in the pool.
            no_pillar += 1
            continue
        if english_only and not YouTube.looks_english(it):
            non_english += 1
            continue
        dur = parse_duration(it.get("contentDetails", {}).get("duration"))
        store.upsert_video(it, pillar, "watchlist", dur)
        store.add_snapshot(it["id"], it.get("statistics", {}))
        added += 1
    store.commit()
    print(f"  added {added} uploads · dropped {non_english} non-English · "
          f"dropped {no_pillar} with no pillar")


# --------------------------------------------------------------- scoring

def score_videos(store: Store) -> list[dict]:
    """Attach velocity, acceleration and outlier ratio to every tracked video."""
    now = utcnow()
    baselines: dict[str, float | None] = {}
    scored = []

    for v in store.video_rows(SUB_CEILING, TRACK_WINDOW_DAYS):
        snaps = v["snapshots"]
        if not snaps:
            continue

        latest_views = snaps[-1][1] or 0
        published = parse_iso(v["published_at"])
        age_h = max((now - published).total_seconds() / 3600.0, 0.5)
        vph_lifetime = latest_views / age_h

        # Velocity right now = delta between the last two snapshots.
        velocity = None
        if len(snaps) >= 2:
            (t1, v1), (t2, v2) = snaps[-2], snaps[-1]
            dt = (parse_iso(t2) - parse_iso(t1)).total_seconds() / 3600.0
            if dt > 0.25:
                velocity = max((v2 - v1) / dt, 0.0)

        cid = v["channel_id"]
        if cid not in baselines:
            baselines[cid] = store.channel_baseline(cid)
        baseline = baselines[cid]
        outlier = (latest_views / baseline) if baseline else None

        # Acceleration: >1 means still climbing faster than its own average,
        # <1 means cooling off. This is the "right now" part.
        accel = (velocity / vph_lifetime) if (velocity and vph_lifetime > 0) else None

        scored.append({
            **{k: v[k] for k in (
                "video_id", "pillar", "title", "published_at",
                "duration_sec", "seed", "channel_title", "subscriber_count",
            )},
            "views": latest_views,
            "age_hours": age_h,
            "vph_lifetime": vph_lifetime,
            "velocity": velocity,
            "accel": accel,
            "baseline": baseline,
            "outlier": outlier,
            "snapshot_count": len(snaps),
            "rank_value": velocity if velocity is not None else vph_lifetime,
        })

    scored.sort(key=lambda d: d["rank_value"], reverse=True)
    return scored


# ---------------------------------------------------------------- report

CSS = """
:root{--bg:#fbfaf8;--fg:#1a1917;--muted:#6b6560;--line:#e5e0d8;--card:#fff;
--hot:#c2410c;--warm:#a16207;--cool:#3f6212;--accent:#1d4ed8}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){
--bg:#14130f;--fg:#f2efe9;--muted:#9a938a;--line:#2d2a24;--card:#1c1a16;
--hot:#fb923c;--warm:#fbbf24;--cool:#a3e635;--accent:#93c5fd}}
*{box-sizing:border-box}
body{margin:0;padding:0 16px 64px;background:var(--bg);color:var(--fg);
font:16px/1.55 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.wrap{max-width:1100px;margin:0 auto}
header{padding:40px 0 24px;border-bottom:1px solid var(--line);margin-bottom:28px}
h1{margin:0 0 6px;font-size:clamp(22px,4vw,30px);letter-spacing:-.02em}
.sub{color:var(--muted);font-size:14px}
h2{font-size:17px;margin:34px 0 10px;letter-spacing:-.01em}
.count{color:var(--muted);font-weight:400;font-size:14px}
table{width:100%;border-collapse:collapse;background:var(--card);
border:1px solid var(--line);border-radius:10px;overflow:hidden;font-size:14px}
th{text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.06em;
color:var(--muted);padding:10px 12px;border-bottom:1px solid var(--line);font-weight:600}
td{padding:11px 12px;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child td{border-bottom:0}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.ch{color:var(--muted);font-size:12.5px;display:block;margin-top:2px}
.hot{color:var(--hot);font-weight:600}
.warm{color:var(--warm);font-weight:600}
.cool{color:var(--cool)}
.empty{background:var(--card);border:1px dashed var(--line);border-radius:10px;
padding:22px;color:var(--muted)}
.note{background:var(--card);border:1px solid var(--line);border-left:3px solid var(--accent);
border-radius:8px;padding:14px 16px;margin:0 0 26px;font-size:14px}
footer{margin-top:44px;padding-top:18px;border-top:1px solid var(--line);
color:var(--muted);font-size:13px}
@media(max-width:620px){.hide-s{display:none}}
"""


def _fmt(n) -> str:
    if n is None:
        return "—"
    n = float(n)
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}k"
    return f"{n:.0f}"


def _accel_cell(a) -> str:
    if a is None:
        return '<span class="cool">—</span>'
    cls = "hot" if a >= 1.5 else ("warm" if a >= 0.9 else "cool")
    return f'<span class="{cls}">{a:.2f}x</span>'


def report(args) -> None:
    store = Store(args.db)
    cfg = load_config()
    scored = score_videos(store)
    labels = {k: v["label"] for k, v in cfg["pillars"].items()}

    by_pillar: dict[str, list[dict]] = {k: [] for k in cfg["pillars"]}
    for s in scored:
        by_pillar.setdefault(s["pillar"], []).append(s)

    multi = sum(1 for s in scored if s["snapshot_count"] >= 2)
    parts = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>Pillar Outliers</title><style>", CSS, "</style></head><body>",
        "<div class='wrap'><header><h1>Pillar outliers</h1>",
        f"<div class='sub'>Channels under {SUB_CEILING:,} subscribers · "
        f"{len(scored)} videos tracked · generated "
        f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC</div></header>",
    ]

    if multi == 0:
        parts.append(
            "<p class='note'><strong>No velocity data yet.</strong> Every video "
            "here has a single snapshot, so the ranking below falls back to "
            "lifetime views per hour. Run <code>poll --watchlist</code> again "
            "tomorrow and the Velocity and Accel columns start filling in.</p>"
        )
    elif multi < len(scored) * 0.5:
        parts.append(
            f"<p class='note'>{multi} of {len(scored)} videos have two or more "
            "snapshots. Velocity is only computed for those; the rest fall back "
            "to lifetime views per hour.</p>"
        )

    for pid, rows in by_pillar.items():
        label = labels.get(pid, pid.replace("_", " ").title())
        parts.append(f"<h2>{html.escape(label)} "
                     f"<span class='count'>{len(rows)}</span></h2>")
        if not rows:
            parts.append("<div class='empty'>Nothing tracked in this pillar "
                         "yet. Run a pool poll to populate it.</div>")
            continue

        parts.append(
            "<table><thead><tr><th>Video</th>"
            "<th class='num'>Views</th>"
            "<th class='num hide-s'>Age</th>"
            "<th class='num'>Views/hr</th>"
            "<th class='num'>Accel</th>"
            "<th class='num hide-s'>vs channel</th>"
            "</tr></thead><tbody>"
        )
        for r in rows[:args.top]:
            url = f"https://www.youtube.com/watch?v={r['video_id']}"
            outl = (f"{r['outlier']:.1f}x" if r["outlier"] else "—")
            parts.append(
                f"<tr><td><a href='{url}' target='_blank' rel='noopener'>"
                f"{html.escape(r['title'] or r['video_id'])}</a>"
                f"<span class='ch'>{html.escape(r['channel_title'] or '')} · "
                f"{_fmt(r['subscriber_count'])} subs</span></td>"
                f"<td class='num'>{_fmt(r['views'])}</td>"
                f"<td class='num hide-s'>{r['age_hours']:.0f}h</td>"
                f"<td class='num'>{_fmt(r['rank_value'])}</td>"
                f"<td class='num'>{_accel_cell(r['accel'])}</td>"
                f"<td class='num hide-s'>{outl}</td></tr>"
            )
        parts.append("</tbody></table>")

    parts.append(
        "<footer><strong>Reading this:</strong> Views/hr is current velocity "
        "where two snapshots exist, otherwise lifetime average. "
        "Accel compares current velocity to the video's lifetime average — "
        "above 1.0 means it is still climbing, below means cooling. "
        "vs channel compares views to the median of that channel's settled "
        "uploads, so 4.0x means it is doing four times that channel's normal. "
        "That last column is the real outlier signal, and it needs about three "
        "settled videos per channel before it appears.</footer></div></body></html>"
    )

    out = Path(args.out)
    out.write_text("".join(parts), encoding="utf-8")
    store.close()
    print(f"Wrote {out} — {len(scored)} videos, {multi} with velocity data")


# ---------------------------------------------------------------- status

def prune(args) -> None:
    """Remove videos that should never have entered the pool.

    Default target is anything added by watchlist upload discovery, which
    bypassed the seed phrases entirely. Deleting them also deletes their
    snapshots - that history is only worth keeping for videos the seeds
    actually matched.
    """
    store = Store(args.db)
    if args.unsorted:
        where, label = "pillar = 'unsorted'", "in the unsorted pillar"
    else:
        where, label = "seed = 'watchlist'", "added by upload discovery"

    rows = store.db.execute(
        f"SELECT video_id FROM videos WHERE {where}"
    ).fetchall()
    ids = [r["video_id"] for r in rows]
    total = store.db.execute("SELECT COUNT(*) FROM videos").fetchone()[0]

    print(f"{len(ids)} videos {label} (of {total} tracked)")
    if not ids:
        store.close()
        return

    for r in store.db.execute(
        f"SELECT pillar, COUNT(*) n FROM videos WHERE {where} "
        "GROUP BY pillar ORDER BY n DESC"
    ):
        print(f"  {r['pillar']:<30} {r['n']}")

    if not args.yes:
        print("\nNothing deleted. Re-run with --yes to remove them "
              "and their snapshots.")
        store.close()
        return

    batch = [(i,) for i in ids]
    store.db.executemany("DELETE FROM snapshots WHERE video_id = ?", batch)
    store.db.executemany("DELETE FROM videos WHERE video_id = ?", batch)
    store.commit()
    left = store.db.execute("SELECT COUNT(*) FROM videos").fetchone()[0]
    print(f"\nDeleted {len(ids)} videos. {left} remain.")
    store.close()


def seeds(args) -> None:
    """Per-seed performance, so dead phrases can be cut with evidence.

    A seed that returns plenty of videos but nothing you'd script is worse
    than useless - it costs 100 units a poll and crowds the report.
    """
    store = Store(args.db)
    rows = store.db.execute(
        """SELECT v.seed, v.pillar, COUNT(*) AS n,
                  AVG(c.subscriber_count) AS avg_subs
             FROM videos v
             JOIN channels c ON c.channel_id = v.channel_id
            WHERE v.seed IS NOT NULL AND v.seed != 'watchlist'
            GROUP BY v.seed, v.pillar
            ORDER BY v.pillar, n DESC"""
    ).fetchall()

    current = None
    for r in rows:
        if r["pillar"] != current:
            current = r["pillar"]
            print(f"\n{current}")
        print(f"  {r['seed']:<34} {r['n']:>4} videos  "
              f"avg {r['avg_subs']/1000:.1f}k subs")
        samples = store.db.execute(
            "SELECT title FROM videos WHERE seed = ? AND pillar = ? "
            "ORDER BY RANDOM() LIMIT ?",
            (r["seed"], r["pillar"], args.samples),
        ).fetchall()
        for s in samples:
            t = (s["title"] or "")[:72]
            print(f"       · {t}")
    store.close()
    print("\nCut any seed whose samples are consistently off-pillar, "
          "then re-run a poll.")


def status(args) -> None:
    store = Store(args.db)
    q = lambda s: store.db.execute(s).fetchone()[0]
    print(f"Quota spent today : {store.units_spent_today()} units")
    print(f"Channels known    : {q('SELECT COUNT(*) FROM channels')}")
    print(f"  under 100k subs : {len(store.channels_under(SUB_CEILING))}")
    print(f"Videos tracked    : {q('SELECT COUNT(*) FROM videos')}")
    print(f"Snapshots stored  : {q('SELECT COUNT(*) FROM snapshots')}")
    print(f"  with 2+ snaps   : "
          f"{q('SELECT COUNT(*) FROM (SELECT video_id FROM snapshots GROUP BY video_id HAVING COUNT(*)>1)')}")
    print("\nPer pillar:")
    for r in store.db.execute(
        "SELECT pillar, COUNT(*) n FROM videos GROUP BY pillar ORDER BY n DESC"
    ):
        print(f"  {r['pillar']:<28} {r['n']}")
    store.close()


# ------------------------------------------------------------------- cli

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(HERE / "tracker.db"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("poll", help="fetch new data")
    p.add_argument("--watchlist", action="store_true",
                   help="cheap path: re-snapshot tracked videos only")
    p.add_argument("--pillar", help="limit a pool poll to one pillar")
    p.add_argument("--discover", action="store_true",
                   help="watchlist only: also harvest recent uploads from "
                        "watchlist channels. Noisy - a channel that matched "
                        "one seed is not a topic-aligned channel. Off by "
                        "default; the weekly full poll does discovery.")
    p.add_argument("--max-channels", type=int, default=300,
                   help="with --discover: how many channels to check, best "
                        "performers first (1 unit each)")
    p.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    p.set_defaults(func=poll)

    r = sub.add_parser("report", help="write the HTML report")
    r.add_argument("--out", default=str(HERE / "report.html"))
    r.add_argument("--top", type=int, default=15)
    r.set_defaults(func=report)

    s = sub.add_parser("status", help="show what's in the database")
    s.set_defaults(func=status)

    pr = sub.add_parser("prune", help="remove off-pillar videos from the pool")
    pr.add_argument("--unsorted", action="store_true",
                    help="target the 'unsorted' pillar instead of "
                         "discovery-added videos")
    pr.add_argument("--yes", action="store_true",
                    help="actually delete (otherwise just reports)")
    pr.set_defaults(func=prune)

    sd = sub.add_parser("seeds", help="per-seed performance with samples")
    sd.add_argument("--samples", type=int, default=3,
                    help="sample titles to print per seed")
    sd.set_defaults(func=seeds)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
