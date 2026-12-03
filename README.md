# pillar-tracker

**A scheduled automation that finds breakout video topics before they peak, then hands them to an AI routine that turns them into content recommendations.**

Built for my own YouTube Shorts channel ("Wait, why?"), it has been running daily on a Windows PC since November 2026.

---

## The business problem

Picking topics for a short-form explainer channel took hours of scrolling every week, and the answer was still a guess. YouTube offers no "what's trending in my niche" endpoint. Its trending chart only covers music, movies and gaming, and every view count it returns is a lifetime total, so you can't tell a video that got 200k views in six hours from one that took six months.

**The question to answer:** which topics are working right now for *small* channels, where the topic got the views rather than the subscriber count?

**How success is measured:** fewer hours spent picking topics, and better-performing Shorts.

## What it does

```mermaid
flowchart LR
    A[Task Scheduler<br/>daily + weekly] --> B[tracker.py poll]
    B -->|YouTube Data API<br/>quota-budgeted| C[(SQLite<br/>snapshots)]
    C --> D[tracker.py report]
    D --> E[report.html<br/>ranked outliers]
    E --> F[Claude routine<br/>/topic-sweep]
    F --> G[Fact-checked topic<br/>recommendations]
```

1. **Polls** seven topic pillars (Animals & Nature, Food Science, Human Body, Space, History, Science & Tech, Everyday Mysteries) using seed searches in `pillars.json`.
2. **Filters** to English-language channels under 100k subscribers at poll time. Channels that hide their subscriber count are dropped rather than assumed small.
3. **Snapshots** view counts over time and stores them in SQLite. Velocity is the difference between two snapshots this tool took itself, which no API call can give you.
4. **Scores** each video on three numbers:
   - **Views/hr:** the current velocity.
   - **Accel:** whether the video is still climbing or cooling off.
   - **vs channel:** its views compared with that channel's normal upload, which is the real outlier signal.
5. **Reports** to `report.html`. A Claude skill (`/topic-sweep`) reads that report, cross-checks it against past recommendations, fact-checks the claims, and recommends what to make next.

## Reliability: keeping it working after launch day

This is the part I'm proudest of, because the automation looked fine while it was quietly failing.

| Problem I found | Fix |
| --- | --- |
| The tracker stopped adding new videos for about three weeks, and nothing flagged it | Spotted it during a review of the report: the newest video in the pool was weeks old even though the daily task said it had run |
| API **read timeouts** were not caught as `URLError`, so one slow response crashed a pillar's poll and the quota it had used was lost | `youtube_api.py` now retries timeouts and dropped connections with backoff, and the timeout went from the default to 60 s |
| A failure in one pillar killed the whole run with no record | Added `poll_rest.bat`, which polls each pillar separately and writes every result to `poll.log`, so a failure is visible and contained |
| The free API quota is 10,000 units a day | Built-in quota accounting with a 9,500 budget. A cheap daily watchlist poll costs about 50 units, compared with about 3,500 for the weekly full search |

**Result:** the next run pulled in **1,020 new videos** across the pillars, and each run's log now shows exactly what happened.

## Data and security

- The API key is read from the `YOUTUBE_API_KEY` environment variable and never stored in code or config. See [docs/SETUP.md](docs/SETUP.md).
- The snapshot database and the generated reports are kept out of git (`.gitignore`).
- It uses only the Python standard library, so there are no third-party dependencies to audit.

## Run it

```bash
export YOUTUBE_API_KEY=your_key_here   # PowerShell: $env:YOUTUBE_API_KEY = "..."
python tracker.py poll                 # weekly: find new candidates
python tracker.py poll --watchlist     # daily: re-snapshot what we track (cheap)
python tracker.py report               # writes report.html
python tracker.py status               # db size and quota used today
```

Full setup, scheduling (Task Scheduler and cron) and tuning notes are in [docs/SETUP.md](docs/SETUP.md).

## Files

| File | Role |
| --- | --- |
| `tracker.py` | CLI: poll, report, status, and the scoring maths |
| `youtube_api.py` | API client with quota accounting and retry/backoff |
| `store.py` | SQLite schema, snapshots, channel baselines |
| `pillars.json` | The seven pillars and their seed phrases |
| `daily.bat` / `weekly.bat` | Task Scheduler targets |
| `poll_rest.bat` | Per-pillar poll with logging, so one failure can't sink the run |

---

Built by **Darius Breed** with Claude: I set the problem and the approach, and Claude helped with the code. I diagnosed the issues, tested the fixes and run it daily. [webdesignza.co.za](https://webdesignza.co.za)
