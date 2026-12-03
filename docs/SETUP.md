# pillar-tracker

Niche outlier detection for the seven "Wait, why?" content pillars.

There is no API endpoint for "what's trending in my niche." YouTube's own
`chart=mostPopular` has returned only Trending Music, Movies and Gaming since
21 July 2025, so it is useless for explainer content. And every API response
gives *cumulative* view counts — a video on 200k views might have earned them
in six hours or six months, and one call cannot tell you which.

So velocity is something you manufacture: it is the difference between two
snapshots you took yourself. That is what this tool does.

## Setup

1. **Python 3.9+** must be installed. Check in PowerShell:

   ```powershell
   python --version
   ```

   If that opens the Microsoft Store or errors, install from python.org and
   tick **"Add python.exe to PATH"** during setup. Nothing else to
   install — this uses only the standard library.

2. Get a free API key — console.cloud.google.com → new project → APIs &
   Services → Library → enable **YouTube Data API v3** → Credentials →
   Create API key. About two minutes, no card needed. Restrict the key to
   that one API.

3. Set the key. In **PowerShell**, for the current window only:

   ```powershell
   $env:YOUTUBE_API_KEY = "your_key_here"
   ```

   To make it permanent (survives reboots, needed for Task Scheduler):

   ```powershell
   setx YOUTUBE_API_KEY "your_key_here"
   ```

   Then close and reopen PowerShell. In old-style `cmd.exe` it is
   `set YOUTUBE_API_KEY=your_key_here` instead.

   On macOS or Linux: `export YOUTUBE_API_KEY=your_key_here`

## Daily use

Run these from inside the `pillar-tracker` folder (`cd` there first).

```powershell
python tracker.py poll              # expensive: find new candidates (~3,400 units)
python tracker.py poll --watchlist  # cheap: re-snapshot what we track (~50 units)
python tracker.py report            # write report.html
python tracker.py status            # what's in the db, quota used today
```

On macOS or Linux use `python3` instead of `python`.

A sensible rhythm on the 10,000 unit/day free quota:

| When | Command | Cost |
| --- | --- | --- |
| Once a week | `poll` | ~3,500 units |
| Every other day | `poll --pillar <one>` | ~500 units |
| Daily | `poll --watchlist` | ~50 units |

The watchlist poll is the one that matters most. It is what creates the
deltas, and it is almost free because it uses `playlistItems.list` on each
channel's uploads playlist (1 unit) instead of `search.list` (100 units).

**Day one produces no rankings.** There are no deltas yet, so the report falls
back to lifetime views-per-hour and says so. Real signal starts on day two.
The `vs channel` column needs about three settled videos per channel before it
appears, so give it a week.

## What the report columns mean

- **Views/hr** — current velocity between the last two snapshots, or lifetime
  average where only one snapshot exists.
- **Accel** — current velocity ÷ lifetime average. Above 1.0 means still
  climbing; below means cooling off. This is the "right now" signal.
- **vs channel** — views ÷ the median of that channel's settled uploads. 4.0x
  means the video is doing four times that channel's normal. **This is the real
  outlier signal** — it tells you the topic carried the video, not the
  subscriber base.

A video with a high `vs channel` and an `Accel` above 1.0 is a topic worth
scripting this week.

## The sub-100k rule

Only channels under 100,000 subscribers are kept. Channels that hide their
subscriber count are excluded rather than assumed small. The filter is applied
at poll time, so big channels never enter the database.

The reasoning: a Veritasium video doing 2M views tells you Veritasium has 17M
subscribers. A 40k-sub channel doing 300k views tells you the *topic* worked,
which is the only thing you can reuse.

To change the ceiling, edit `SUB_CEILING` in `tracker.py`.

## Tuning the pillars

`pillars.json` holds the seed phrases. Each phrase costs 100 units per pool
poll, so keep the total under ~40 if you poll daily.

Watch which seeds actually produce outliers over the first fortnight and cut
the dead ones — `status` shows the per-pillar counts and the `seed` column is
stored on every video, so you can check which phrase found what:

```sql
SELECT seed, COUNT(*) FROM videos GROUP BY seed ORDER BY 2 DESC;
```

Set `"region"` in `pillars.json` to `ZA` if you want South African results
rather than US. US is the bigger pool and generally the better leading
indicator for English explainer content.

## Automating it (Windows Task Scheduler)

Set the key with `setx` first (see Setup) so the scheduled task can see it.

Save this next to `tracker.py` as `daily.bat`:

```bat
@echo off
cd /d "%~dp0"
python tracker.py poll --watchlist
python tracker.py report
```

Then: Task Scheduler → Create Basic Task → Daily at 06:00 → Start a
program → browse to `daily.bat`. Tick **"Run whether user is logged on or
not"** in the task's properties if you want it to run on a locked machine.

For the weekly full poll, a second task pointing at a `weekly.bat` that
runs `python tracker.py poll` instead.

On macOS or Linux, cron equivalents:

```cron
0 6 * * * cd /path/to/pillar-tracker && YOUTUBE_API_KEY=xxx /usr/bin/python3 tracker.py poll --watchlist && /usr/bin/python3 tracker.py report
0 5 * * 1 cd /path/to/pillar-tracker && YOUTUBE_API_KEY=xxx /usr/bin/python3 tracker.py poll
```

## Files

| File | What it is |
| --- | --- |
| `tracker.py` | CLI: poll, report, status, plus the scoring maths |
| `youtube_api.py` | API client with quota accounting and retry/backoff |
| `store.py` | SQLite schema, snapshots, channel baselines |
| `pillars.json` | The seven pillars and their seed phrases |
| `daily.bat` | Windows Task Scheduler target — watchlist poll + report |
| `weekly.bat` | Windows Task Scheduler target — full pool poll |
| `tracker.db` | Created on first run — your snapshot history |
| `report.html` | Created by `report` — open in any browser |

The database is the asset here. Every poll makes it more useful, and it cannot
be rebuilt retroactively — nothing in the API will tell you what a video's view
count was last Tuesday. Back it up.
