# Lakshadweep ship archive

A raw archive of Lakshadweep passenger ship and high-speed craft (HSC) announcements, collected every 30 minutes.

The [IRCTC Lakshadweep alerts page](https://lakshadweep.irctc.co.in/alert-announcements) only shows announcements that are currently active, so older schedules and booking notices disappear within a day or two. This repository keeps every version of every announcement and its linked PDF, plus the posts of the volunteer-run [@lakport](https://t.me/s/lakport) Telegram channel, which carries live departure, arrival and delay reports.

Stage 1 (below) collects the raw data. Stage 2 reads it with Claude and builds a consolidated timetable per route and date, with the history of changes, booking-open times and actual departure and arrival times. See [The schedule database](#the-schedule-database).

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

## The schedule database

Download the latest `lakshadweep.sqlite` from the [database release](../../releases/tag/database). It is rebuilt after every run that finds something new. Open it with any SQLite tool, for example [DB Browser for SQLite](https://sqlitebrowser.org/) or `sqlite3`.

The main table is `od_connection`: one row per origin, destination, date and vessel.

```sql
SELECT service_date, origin, destination, vessel, dep_at, arr_at, status,
       first_published_at, last_changed_at, n_updates, booking_opens_at,
       actual_dep_at, dep_delay_min
FROM od_connection
WHERE origin = 'KOCHI' AND destination = 'AND'
ORDER BY service_date;
```

All times are IST. Port codes are in the `port` table and vessel codes in `vessel`.

| Column | Meaning |
| --- | --- |
| `dep_at`, `arr_at` | Scheduled departure from the origin and arrival at the destination, as currently published |
| `status` | `scheduled`, `additional`, `cancelled`, `postponed`, `delayed`, `dropped` (no longer in the newest full schedule) or `partly_cancelled` |
| `first_published_at` | When the sailing first appeared in any source (the site's own timestamp for IRCTC alerts, the post time for Telegram) |
| `last_changed_at`, `n_updates` | When the times, ports or status last changed, and how many announcements changed them (the first release counts as one; a repeat that changes nothing does not) |
| `booking_opens_at`, `booking_notice_at` | When general booking opens, and when that was first announced |
| `actual_dep_at`, `actual_arr_at`, `*_delay_min` | From @lakport movement reports, where one matches |

Other tables: `trip` and `trip_call` (each voyage with all its stops), `vessel_day` (what each vessel does on each date, including standby and lay-up), `change_log` (every change with old and new value and the announcement that made it), `booking`, `movement`, and the raw `source_item` and `extraction` rows. The `needs_review` view lists anything the pipeline could not resolve on its own.

### How it is built

1. **Extract** (`python -m extractor.extract`). Each new alert version and each relevant Telegram post is sent to Claude once, with a fixed JSON schema. Text alerts and Telegram posts go to Claude Haiku 5.5 (Telegram posts in batches of 25, after a keyword filter drops cargo, helicopter and other posts). Schedule PDFs go to Claude Sonnet 5.5 as the PDF itself plus its `pdftotext -layout` text. The output is checked in code (known ports and vessels, valid times and dates, dates inside the schedule's range); if names or values cannot be read, the item is retried once with a stronger model, and whatever is still wrong is kept for review. Results are committed under `data/extracted/`, so nothing is paid for twice. Each run stops after spending $1 (`EXTRACT_MAX_COST`).
2. **Consolidate** (`python -m extractor.build_db`). Plain code, no LLM, rebuilt from scratch each time:
   - Each statement about a vessel on a date is applied in publication order, and the newest wins. A schedule that lists ports without times keeps the times already known.
   - A new full schedule replaces what it covers: a sailing of the same kind of vessel (ship or HSC) inside its date range that it no longer lists becomes `dropped`.
   - Cancellations and delays change the status and keep the last known times. A postponement marks the old date and copies the sailing to the new one.
   - Some PDFs lose a column header (the HSC schedule of 21 Dec prints "50" instead of the vessel name). The column is named when another announcement gives that vessel the same route on the same date, and only one vessel fits.
   - HSC sailings are day trips. Ship calls are chained into voyages that end at a mainland port or after a stay of more than 8 hours. Every pair of ports along a trip becomes an `od_connection` row.
   - Booking notices attach to the trip with the same vessel and date. Telegram movement reports attach to the nearest scheduled call within 18 hours.

### Checking accuracy

`tests/gold/irctc/` holds hand-checked answers for 13 of the first 14 announcements (the 3-page November ship schedule is not done yet). `python -m extractor.eval` runs models against them and writes a score table to `eval/report.md`; the **Extraction eval** workflow does the same on GitHub using the repository secret. `python -m pytest tests` checks the consolidation rules on the same answers without calling the API.

### Setup

Add an Anthropic API key as the repository secret `ANTHROPIC_API_KEY` (Settings, then Secrets and variables, then Actions). Until it exists the extract step is skipped and fetching carries on as before.

## Credits

Telegram data comes from the [@lakport](https://t.me/lakport) channel. Official data is from IRCTC and the UT Lakshadweep Administration.
