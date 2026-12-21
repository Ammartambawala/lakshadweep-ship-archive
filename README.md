# Lakshadweep ship archive

A raw archive of Lakshadweep passenger ship and high-speed craft (HSC) announcements, collected every 30 minutes.

The [IRCTC Lakshadweep alerts page](https://lakshadweep.irctc.co.in/alert-announcements) only shows announcements that are currently active, so older schedules and booking notices disappear within a day or two. This repository keeps every version of every announcement and its linked PDF, plus the posts of the volunteer-run [@lakport](https://t.me/s/lakport) Telegram channel, which carries live departure, arrival and delay reports.

This is stage 1 of a larger tool. Later stages read this archive with an LLM to build a consolidated timetable per route and date, with history of changes and punctuality.

## What is collected

| Source | How | Stored at |
| --- | --- | --- |
| IRCTC alerts and circulars | Public JSON API used by the alerts page | `data/irctc/<YYYY-MM>/<id>/v<N>.json` |
| PDFs linked from alerts | Downloaded once per distinct URL | next to the alert, `data/irctc/<YYYY-MM>/<id>/*.pdf` |
| @lakport Telegram posts | Public web preview at `t.me/s/lakport` (no account) | `data/telegram/lakport/<YYYY-MM>.jsonl` |

`data/irctc/index.json` lists every announcement ever seen, with when it was first seen, how many versions it has, when it last changed, and when it was taken down (`removed_at`).

Telegram photos are stored as links only. Telegram keeps full history, so the images can be pulled later from a full channel export.

Times: `fetched_at`, `first_seen_at` and Telegram `posted_at` are UTC. The IRCTC fields `updatedAt` and `visibleFrom` are copied as the site sends them; they carry no time zone and appear to be IST.

## Running it

```sh
pip install -r requirements.txt
python -m fetcher.run              # both sources
python -m fetcher.run irctc        # one source
```

The GitHub Actions workflow in `.github/workflows/fetch.yml` runs this every 30 minutes and commits anything new. If a source fails, the run is marked failed and GitHub emails the repository owner.

## Credits

Telegram data comes from the [@lakport](https://t.me/lakport) channel. Official data is from IRCTC and the UT Lakshadweep Administration.
