"""SQLite storage for pillar-tracker.

Velocity does not exist in any single API response - it only exists as the
difference between two snapshots. That is what this file is for.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    channel_id        TEXT PRIMARY KEY,
    title             TEXT,
    subscriber_count  INTEGER,
    video_count       INTEGER,
    uploads_playlist  TEXT,
    hidden_subs       INTEGER DEFAULT 0,
    fetched_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS videos (
    video_id      TEXT PRIMARY KEY,
    channel_id    TEXT NOT NULL,
    pillar        TEXT NOT NULL,
    title         TEXT,
    published_at  TEXT,
    duration_sec  INTEGER,
    seed          TEXT,
    first_seen    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_videos_pillar  ON videos(pillar);
CREATE INDEX IF NOT EXISTS idx_videos_channel ON videos(channel_id);

CREATE TABLE IF NOT EXISTS snapshots (
    video_id    TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    views       INTEGER,
    likes       INTEGER,
    comments    INTEGER,
    PRIMARY KEY (video_id, captured_at)
);

CREATE TABLE IF NOT EXISTS quota (
    day   TEXT PRIMARY KEY,
    units INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS runs (
    started_at  TEXT PRIMARY KEY,
    finished_at TEXT,
    units_spent INTEGER,
    note        TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, path: str | Path = "tracker.db"):
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    # --------------------------------------------------------------- quota

    def units_spent_today(self) -> int:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        row = self.db.execute(
            "SELECT units FROM quota WHERE day = ?", (day,)
        ).fetchone()
        return row["units"] if row else 0

    def record_units(self, units: int) -> None:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.db.execute(
            "INSERT INTO quota(day, units) VALUES(?, ?) "
            "ON CONFLICT(day) DO UPDATE SET units = ?",
            (day, units, units),
        )
        self.db.commit()

    # ------------------------------------------------------------ channels

    def upsert_channel(self, item: dict) -> None:
        stats = item.get("statistics", {})
        hidden = 1 if stats.get("hiddenSubscriberCount") else 0
        self.db.execute(
            """INSERT INTO channels
                 (channel_id, title, subscriber_count, video_count,
                  uploads_playlist, hidden_subs, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(channel_id) DO UPDATE SET
                 title = excluded.title,
                 subscriber_count = excluded.subscriber_count,
                 video_count = excluded.video_count,
                 uploads_playlist = excluded.uploads_playlist,
                 hidden_subs = excluded.hidden_subs,
                 fetched_at = excluded.fetched_at""",
            (
                item["id"],
                item.get("snippet", {}).get("title"),
                int(stats.get("subscriberCount", 0) or 0),
                int(stats.get("videoCount", 0) or 0),
                item.get("contentDetails", {})
                    .get("relatedPlaylists", {})
                    .get("uploads"),
                hidden,
                _now(),
            ),
        )

    def known_channels(self, max_age_days: int = 7) -> set[str]:
        """Channels whose stats are fresh enough to skip re-fetching."""
        rows = self.db.execute(
            "SELECT channel_id FROM channels "
            "WHERE julianday('now') - julianday(fetched_at) < ?",
            (max_age_days,),
        ).fetchall()
        return {r["channel_id"] for r in rows}

    def channels_under(self, sub_ceiling: int) -> set[str]:
        rows = self.db.execute(
            "SELECT channel_id FROM channels "
            "WHERE hidden_subs = 0 AND subscriber_count < ?",
            (sub_ceiling,),
        ).fetchall()
        return {r["channel_id"] for r in rows}

    def watchlist(self, sub_ceiling: int, min_videos: int = 5,
                  limit: int = 300, window_days: int = 21) -> list[sqlite3.Row]:
        """Channels worth a daily uploads check, best performers first.

        Each channel costs 1 quota unit per run, and the channel count grows
        by roughly a thousand per full poll - so without a cap the daily run
        eventually eats the whole budget. Ordering by the best view count any
        of their recent videos reached puts the quota on channels that
        actually produce hits.
        """
        return self.db.execute(
            """SELECT c.channel_id, c.title, c.uploads_playlist,
                      MAX(s.views) AS best_views
                 FROM channels c
                 JOIN videos v ON v.channel_id = c.channel_id
                 JOIN snapshots s ON s.video_id = v.video_id
                WHERE c.hidden_subs = 0
                  AND c.subscriber_count < ?
                  AND c.video_count >= ?
                  AND c.uploads_playlist IS NOT NULL
                  AND julianday('now') - julianday(v.published_at) < ?
                GROUP BY c.channel_id
                ORDER BY best_views DESC
                LIMIT ?""",
            (sub_ceiling, min_videos, window_days, limit),
        ).fetchall()

    def mark_playlist_dead(self, channel_id: str) -> None:
        """Stop paying a unit a day for an uploads playlist that 404s.

        Happens when a channel is deleted, goes private, or is terminated.
        """
        self.db.execute(
            "UPDATE channels SET uploads_playlist = NULL WHERE channel_id = ?",
            (channel_id,),
        )

    # -------------------------------------------------------------- videos

    def upsert_video(self, item: dict, pillar: str, seed: str | None,
                     duration_sec: int) -> None:
        sn = item.get("snippet", {})
        self.db.execute(
            """INSERT INTO videos
                 (video_id, channel_id, pillar, title, published_at,
                  duration_sec, seed, first_seen)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(video_id) DO UPDATE SET
                 title = excluded.title,
                 duration_sec = excluded.duration_sec""",
            (
                item["id"],
                sn.get("channelId"),
                pillar,
                sn.get("title"),
                sn.get("publishedAt"),
                duration_sec,
                seed,
                _now(),
            ),
        )

    def add_snapshot(self, video_id: str, stats: dict,
                     captured_at: str | None = None) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO snapshots"
            "(video_id, captured_at, views, likes, comments) VALUES (?,?,?,?,?)",
            (
                video_id,
                captured_at or _now(),
                int(stats.get("viewCount", 0) or 0),
                int(stats.get("likeCount", 0) or 0),
                int(stats.get("commentCount", 0) or 0),
            ),
        )

    def tracked_video_ids(self, pillar: str | None = None,
                          max_age_days: int = 21) -> list[str]:
        """Videos worth re-polling: recent enough to still be moving."""
        sql = (
            "SELECT video_id FROM videos "
            "WHERE julianday('now') - julianday(published_at) < ?"
        )
        args: list = [max_age_days]
        if pillar:
            sql += " AND pillar = ?"
            args.append(pillar)
        return [r["video_id"] for r in self.db.execute(sql, args).fetchall()]

    def commit(self) -> None:
        self.db.commit()

    # ------------------------------------------------------------- scoring

    def channel_baseline(self, channel_id: str, settle_days: int = 14,
                         min_videos: int = 3) -> float | None:
        """Median settled view count for a channel's videos we have seen.

        'Settled' means older than `settle_days`, so the number is close to
        final. This is the bar an outlier has to clear. Returns None when
        there is not enough history yet - which is normal in week one.
        """
        rows = self.db.execute(
            """SELECT MAX(s.views) AS v
                 FROM videos v0
                 JOIN snapshots s ON s.video_id = v0.video_id
                WHERE v0.channel_id = ?
                  AND julianday('now') - julianday(v0.published_at) > ?
                GROUP BY v0.video_id""",
            (channel_id, settle_days),
        ).fetchall()
        vals = sorted(r["v"] for r in rows if r["v"])
        if len(vals) < min_videos:
            return None
        mid = len(vals) // 2
        if len(vals) % 2:
            return float(vals[mid])
        return (vals[mid - 1] + vals[mid]) / 2.0

    def video_rows(self, sub_ceiling: int, max_age_days: int = 21) -> list[dict]:
        """Every tracked video on a qualifying channel, with its snapshots."""
        rows = self.db.execute(
            """SELECT v.video_id, v.pillar, v.title, v.published_at,
                      v.duration_sec, v.seed,
                      c.channel_id, c.title AS channel_title,
                      c.subscriber_count
                 FROM videos v
                 JOIN channels c ON c.channel_id = v.channel_id
                WHERE c.hidden_subs = 0
                  AND c.subscriber_count < ?
                  AND julianday('now') - julianday(v.published_at) < ?""",
            (sub_ceiling, max_age_days),
        ).fetchall()

        out = []
        for r in rows:
            snaps = self.db.execute(
                "SELECT captured_at, views FROM snapshots "
                "WHERE video_id = ? ORDER BY captured_at",
                (r["video_id"],),
            ).fetchall()
            d = dict(r)
            d["snapshots"] = [(s["captured_at"], s["views"]) for s in snaps]
            out.append(d)
        return out
