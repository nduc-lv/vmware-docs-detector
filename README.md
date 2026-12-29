# vmware-docs-detector

Checks techdocs.broadcom.com every day and reports new, removed and changed
pages. By default it tracks these English docs, about 19,300 pages in total:

- VMware Cloud Foundation 9
- All VMware Tanzu products, version 11 and later

## Requirements

- Linux or macOS
- Python 3.11 or newer; no other packages
- About 150 MB of RAM and 100 MB of free disk for the default scope
- Internet access to techdocs.broadcom.com

## Setup

1. Clone the project and open it:

   ```bash
   git clone https://github.com/nduc-lv/vmware-docs-detector.git
   cd vmware-docs-detector
   ```

2. Check the Python version. It must be 3.11 or newer:

   ```bash
   python3 --version
   ```

3. Run the tests. They use a fake site and take about a second:

   ```bash
   python3 -m unittest
   ```

4. Create the database. This also creates the `data/` folder:

   ```bash
   python3 detect.py status
   ```

5. Optional: set up email (see [Email](#email)).

6. Optional: change what is tracked in `config.toml` (see [Configuration](#configuration)).

## Try it

```bash
python3 detect.py run --limit 3
```

This takes about 8 minutes, because it reads all the sitemap files first, at one
request every 10 seconds. The pages it reads count towards the first snapshot.

## Build the first snapshot

The default scope takes about 54 hours. Each run stops after 20 hours and the
next one continues, so you can skip this section and let the daily job do it.

To start now in the background:

```bash
nohup python3 detect.py run >> data/run.log 2>&1 &
```

Follow the progress:

```bash
python3 detect.py status    # "missing" = pages without a snapshot yet
tail -f data/run.log
```

To stop it, use `kill <pid>`. It still writes its report, and the next run
continues where it stopped. Pages in the first snapshot are not reported as new.

## Run it every day

1. Find the full path of Python, because cron may use a different version:

   ```bash
   command -v python3
   ```

2. Run `crontab -e` and add this line with your own paths. It runs at 01:00:

   ```
   0 1 * * * /full/path/to/python3 /path/to/vmware-docs-detector/detect.py run >> /path/to/vmware-docs-detector/data/run.log 2>&1
   ```

The `data/` folder must exist (setup step 4), or cron cannot write the log and the
job will not start. The machine must be on at that time. If the previous run is
still active, the new one exits without doing anything.

## Read the reports

Each run writes `reports/YYYY-MM-DD.md`, named after the day the run started. It
lists new pages, removed pages, and a text diff for each changed page. Warnings,
such as a sitemap that could not be read, are at the top.

## Email

Each run can email its report when it ends, including on days without changes, so
a missing email means that something is wrong.

1. Create your settings file. Git ignores it:

   ```bash
   cp .env.example .env
   chmod 600 .env
   ```

2. In `.env`, fill in `SMTP_USER` and `SMTP_PASSWORD`. For Gmail, turn on 2-Step
   Verification and create an
   [app password](https://myaccount.google.com/apppasswords); your normal password
   does not work. For another provider, also change `SMTP_HOST` and `SMTP_PORT`.

3. In the same file, list who gets the report, separated by commas. Everyone on the
   list sees the other addresses:

   ```
   MAIL_TO=first@example.com,second@example.com
   ```

4. Send a test:

   ```bash
   python3 detect.py email
   ```

If an email cannot be sent, the next run sends it again. If these
settings are empty, the tool only writes the report files.

## Commands

| Command | What it does |
|---|---|
| `python3 detect.py run` | Runs the daily job |
| `python3 detect.py run --limit N` | Checks at most N pages |
| `python3 detect.py run --accept-removals` | Accepts a sitemap that lost most of its pages |
| `python3 detect.py status` | Shows progress and failing pages |
| `python3 detect.py report 2026-12-28` | Writes that day's report again |
| `python3 detect.py email [2026-12-28]` | Emails that day's report, or today's |

To use another config file, put `--config FILE` before the command. The database,
reports and `.env` are then found relative to that file.

## Configuration

Settings in `config.toml`:

| Setting | Default | Meaning |
|---|---|---|
| `prefixes` | VCF 9, Tanzu 11+ | URLs to track, including everything below them; leave out `.html` |
| `sitemaps` | both site sitemaps | Where the URL list comes from |
| `delay_seconds` | 10 | Time between requests, as asked for in the site's `robots.txt` |
| `max_hours` | 20 | When a run stops |
| `recheck_per_run` | 1000 | Unchanged pages to read again, in case an edit did not update the date |
| `database` | `data/docs.sqlite3` | Snapshots and change history |
| `reports` | `reports` | Report folder |

To track more docs, add a prefix:

```toml
prefixes = [
  "https://techdocs.broadcom.com/us/en/vmware-cis/vcf/vcf-9-0-and-later",
  "https://techdocs.broadcom.com/us/en/vmware-cis/nsx",
]
```

To track only some versions, add `>=` and the lowest major version. Versions
published later are picked up and reported as new:

```toml
  "https://techdocs.broadcom.com/us/en/vmware-tanzu >=11",
```

Each product uses its own version numbers, so this also includes, for example,
Tanzu for Postgres 12 to 19. For a smaller scope, use a longer URL, such as
`.../us/en/vmware-tanzu/platform >=11`. Pages that are not in a version folder are
left out.

The new pages get a first snapshot without being reported as new. Allow about 2.8
hours for every 1,000 pages.

## Troubleshooting

| Message | What to do |
|---|---|
| `No module named 'tomllib'` | Python is older than 3.11. Use the full path of a newer one |
| `not emailed ... SMTPAuthenticationError` | Check `SMTP_USER` and `SMTP_PASSWORD`; Gmail needs an app password |
| `another run is still active` | Wait for it to finish, or stop it with `kill <pid>` |
| `URL list not updated: sitemap ...` | A sitemap could not be read. The old list is kept and the next run tries again |
| `no sitemap URL matches ...` | Check the spelling of that prefix in `config.toml` |
| `... pages vanished from the sitemap` | Look at the site. If the pages are really gone, run with `--accept-removals` |
| `stopped after 5 failed pages in a row` | The site may be down or blocking requests. Check it in a browser; the next run tries again |

## How it works

1. Reads the sitemaps and compares the URLs with the stored list.
2. Reads new pages, then pages whose date changed, then pages without a snapshot,
   then some unchanged pages.
3. Compares the article text only. Menus and related links are ignored, so pages
   that were republished without a text change are not reported.

## Limits

- A replaced image or a changed link target is not detected if the text is the same.
- Only the latest text of each page is kept. Earlier changes are kept as diffs.
- Old diffs and reports are never deleted automatically.
- Changing the text extraction in `detect.py` can make unchanged pages look changed.

## Backup

Everything is in `data/` and `reports/`. Copy both while no run is active. Without
`data/`, the first snapshot has to be built again.
