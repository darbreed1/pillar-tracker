"""Thin YouTube Data API v3 client with quota accounting.

Only stdlib - no pip install needed.

Quota costs (units), per the API's published costs:
    search.list         100   <- the expensive one
    videos.list           1
    channels.list         1
    playlistItems.list    1
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = "https://www.googleapis.com/youtube/v3"

COST = {
    "search": 100,
    "videos": 1,
    "channels": 1,
    "playlistItems": 1,
}

_DURATION_RE = re.compile(
    r"P(?:(?P<days>\d+)D)?T(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+)S)?"
)


class QuotaExceeded(RuntimeError):
    """Raised when the configured daily budget would be exceeded."""


def parse_duration(iso: str | None) -> int:
    """ISO-8601 duration -> seconds. 'PT1M30S' -> 90."""
    if not iso:
        return 0
    m = _DURATION_RE.fullmatch(iso)
    if not m:
        return 0
    d = m.groupdict(default="0")
    return (
        int(d["days"]) * 86400
        + int(d["h"]) * 3600
        + int(d["m"]) * 60
        + int(d["s"])
    )


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class YouTube:
    def __init__(self, api_key: str, budget: int = 9500, spent: int = 0,
                 verbose: bool = True):
        self.api_key = api_key
        self.budget = budget
        self.spent = spent
        self.verbose = verbose

    # ---------------------------------------------------------------- core

    def _charge(self, endpoint: str) -> None:
        cost = COST[endpoint]
        if self.spent + cost > self.budget:
            raise QuotaExceeded(
                f"would spend {self.spent + cost} of {self.budget} units today; "
                f"stopping before the {endpoint}.list call"
            )
        self.spent += cost

    def _get(self, endpoint: str, **params) -> dict:
        self._charge(endpoint)
        params["key"] = self.api_key
        url = f"{BASE}/{endpoint}?" + urllib.parse.urlencode(params, doseq=True)

        for attempt in range(4):
            try:
                req = urllib.request.Request(
                    url, headers={"Accept": "application/json"}
                )
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")
                if e.code == 403 and "quota" in body.lower():
                    raise QuotaExceeded(
                        "the API itself reports the daily quota is exhausted"
                    ) from e
                if e.code in (429, 500, 503) and attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(
                    f"{endpoint}.list failed ({e.code}): {body[:400]}"
                ) from e
            except (urllib.error.URLError, TimeoutError, ConnectionError,
                    OSError):
                # Read timeouts and dropped connections surface as plain
                # TimeoutError / OSError, not URLError - retry those too.
                if attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                raise
        raise RuntimeError(f"{endpoint}.list: retries exhausted")

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(f"  {msg}", flush=True)

    # ------------------------------------------------------------- queries

    def search_recent(self, query: str, hours: int, region: str,
                      max_results: int = 50) -> list[str]:
        """Video IDs published in the last `hours` matching `query`.

        Ordered by viewCount so the pool skews toward things already moving.
        One call, 100 units.
        """
        after = iso(utcnow() - timedelta(hours=hours))
        data = self._get(
            "search",
            part="id",
            q=query,
            type="video",
            order="viewCount",
            publishedAfter=after,
            regionCode=region,
            relevanceLanguage="en",
            maxResults=min(max_results, 50),
        )
        ids = [
            it["id"]["videoId"]
            for it in data.get("items", [])
            if it.get("id", {}).get("videoId")
        ]
        self._log(f"search '{query}' -> {len(ids)} videos")
        return ids

    @staticmethod
    def looks_english(item: dict) -> bool:
        """Best-effort English filter.

        relevanceLanguage on search.list is only a ranking hint, so the pool
        comes back full of other languages. This checks the declared audio
        language where the uploader set one, and falls back to the title's
        script when they did not.
        """
        sn = item.get("snippet", {})
        declared = (
            sn.get("defaultAudioLanguage")
            or sn.get("defaultLanguage")
            or ""
        ).lower()
        if declared:
            return declared.startswith("en")

        # No declaration: judge by the title's script. Counts letters only,
        # so emoji, digits and punctuation do not sway it.
        title = sn.get("title", "")
        letters = [c for c in title if c.isalpha()]
        if not letters:
            return True
        ascii_letters = sum(1 for c in letters if c.isascii())
        return (ascii_letters / len(letters)) >= 0.7

    def videos(self, video_ids: list[str]) -> list[dict]:
        """Full records for up to any number of IDs, batched 50 per call."""
        out: list[dict] = []
        for i in range(0, len(video_ids), 50):
            batch = video_ids[i:i + 50]
            data = self._get(
                "videos",
                part="snippet,statistics,contentDetails",
                id=",".join(batch),
                maxResults=50,
            )
            out.extend(data.get("items", []))
        return out

    def channels(self, channel_ids: list[str]) -> list[dict]:
        """Channel records, batched 50 per call."""
        out: list[dict] = []
        for i in range(0, len(channel_ids), 50):
            batch = channel_ids[i:i + 50]
            data = self._get(
                "channels",
                part="snippet,statistics,contentDetails",
                id=",".join(batch),
                maxResults=50,
            )
            out.extend(data.get("items", []))
        return out

    def uploads(self, uploads_playlist: str, limit: int = 20) -> list[str]:
        """Recent video IDs from a channel's uploads playlist. 1 unit per page.

        This is the cheap route for watchlist channels: 1 unit instead of the
        100 that search.list costs.
        """
        ids: list[str] = []
        token = None
        while len(ids) < limit:
            params = {
                "part": "contentDetails",
                "playlistId": uploads_playlist,
                "maxResults": min(50, limit - len(ids)),
            }
            if token:
                params["pageToken"] = token
            data = self._get("playlistItems", **params)
            ids.extend(
                it["contentDetails"]["videoId"]
                for it in data.get("items", [])
                if it.get("contentDetails", {}).get("videoId")
            )
            token = data.get("nextPageToken")
            if not token:
                break
        return ids[:limit]
