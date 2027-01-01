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

Download the latest `lakshadweep.sqlite` from the [database release](../../releases/tag/database). It is rebuilt once a week, after the Monday evening extraction. Open it with any SQLite tool, for example [DB Browser for SQLite](https://sqlitebrowser.org/) or `sqlite3`.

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

1. **Extract, once a week (Monday evening, IST).** A scheduled Claude task (run under the owner's Claude plan, so there is no API key and no per-call bill) does the reading:
   - `python -m extractor.work prepare` writes `work/` with every alert version not yet extracted and up to 400 relevant Telegram posts from 1 Jan 2025 on, newest first, in batches of 25 (older posts stay in the raw archive but are not extracted). A keyword filter first drops cargo, helicopter and other posts. Schedule PDFs come with their `pdftotext -layout` text.
   - Claude follows `work/INSTRUCTIONS.md` (the rules in `extractor/prompts.py` plus a fixed JSON schema) and writes one answer per task to `work/out/`.
   - `python -m extractor.work ingest` checks every answer in code (known ports and vessels, valid times and dates, dates inside the schedule's range), drops records that cannot be read, keeps the problems for review, and saves the results under `data/extracted/`.
   - The task commits `data/extracted/` and pushes. That triggers the **Build database** workflow, which runs step 2 and uploads the database.
2. **Consolidate** (`python -m extractor.build_db`). Plain code, no LLM, rebuilt from scratch each time:
   - Each statement about a vessel on a date is applied in publication order, and the newest wins. A schedule that lists ports without times keeps the times already known.
   - A new full schedule replaces what it covers: a sailing of the same kind of vessel (ship or HSC) inside its date range that it no longer lists becomes `dropped`.
   - Cancellations and delays change the status and keep the last known times. A postponement marks the old date and copies the sailing to the new one.
   - Some PDFs lose a column header (the HSC schedule of 21 Dec prints "50" instead of the vessel name). Each sailing in such an HSC column is matched on its own: it gets a vessel when another announcement gives exactly one vessel the same route on the same date. Otherwise it stays in the tables with a placeholder vessel such as `UNCONFIRMED_HSC_COL5` (the number is the vessel column in the PDF) and is listed in `needs_review`. A nameless ship column is matched as a whole.
   - HSC sailings are day trips. Ship calls are chained into voyages that end at a mainland port or after a stay of more than 8 hours. Every pair of ports along a trip becomes an `od_connection` row.
   - Booking notices attach to the trip with the same vessel and date. Telegram movement reports attach to the nearest scheduled call within 18 hours.

### Checking accuracy

`tests/gold/irctc/` holds hand-checked answers for 13 of the first 14 announcements (the 3-page November ship schedule is not done yet). `python -m extractor.eval` scores the saved extractions against them and writes `eval/report.md`. `python -m pytest tests` checks the consolidation rules on the same answers.

### Changing to the API later

If the database needs to be fresher than weekly, the same prompt and schema can be sent to the Anthropic API from the 30-minute workflow. That needs an API key as a repository secret and costs roughly $2 a month at the current volume (see the design doc).

## Credits

Telegram data comes from the [@lakport](https://t.me/lakport) channel. Official data is from IRCTC and the UT Lakshadweep Administration.
