#!/usr/bin/env python3
"""Detect new, removed and changed pages on techdocs.broadcom.com.

    python3 detect.py run                 daily job (first runs build the snapshot)
    python3 detect.py status              progress and failing pages
    python3 detect.py report 2026-12-28   rewrite one day's report
    python3 detect.py email 2026-12-28    send one day's report (default: today)
"""
import argparse
import datetime as dt
import difflib
import fcntl
import functools
import gzip
import http.client
import re
import signal
import smtplib
import sqlite3
import ssl
import sys
import time
import tomllib
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path

USER_AGENT = "detect-docs-change/1.0"
MAX_DIFF_LINES = 200  # per page in the report; the database keeps the full diff
MAX_FAILURES_IN_A_ROW = 5
MAX_MAIL_BODY = 100_000  # characters; the attachment has the whole report
MAX_ATTACHMENT = 15_000_000  # bytes; Gmail rejects messages over 25 MB

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
  url TEXT PRIMARY KEY,
  lastmod TEXT NOT NULL,            -- from the latest sitemap
  fetched_lastmod TEXT,             -- lastmod when the text was stored
  title TEXT,
  text TEXT,                        -- NULL until first fetched
  checked_at TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  is_new INTEGER NOT NULL DEFAULT 0, -- appeared after the first snapshot
  fails INTEGER NOT NULL DEFAULT 0,
  error TEXT
);
CREATE TABLE IF NOT EXISTS changes (
  id INTEGER PRIMARY KEY,
  day TEXT NOT NULL,
  url TEXT NOT NULL,
  kind TEXT NOT NULL,               -- new | removed | changed
  diff TEXT
);
CREATE INDEX IF NOT EXISTS changes_day ON changes(day);
CREATE TABLE IF NOT EXISTS prefixes (prefix TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS notes (day TEXT NOT NULL, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mail_queue (day TEXT PRIMARY KEY); -- reports not sent yet
"""
PENDING = "active AND (text IS NULL OR fetched_lastmod IS NOT lastmod)"


class FetchError(Exception):
    pass


class Stop(Exception):
    """Raised on SIGTERM so that the report is still written."""


# ---------------------------------------------------------------- fetching

class Fetcher:
    def __init__(self, delay):
        self.delay = delay
        self.last = None

    def _once(self, url):
        if self.last is not None:
            time.sleep(max(0, self.last + self.delay - time.monotonic()))
        self.last = time.monotonic()
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            if r.url != url:
                raise FetchError(f"redirected to {r.url}")
            return body

    def __call__(self, url):
        for attempt in (1, 2):
            try:
                return self._once(url)
            except urllib.error.HTTPError as e:
                if attempt == 1 and (e.code == 429 or e.code >= 500):
                    wait = e.headers.get("Retry-After", "")
                    time.sleep(min(int(wait), 900) if wait.isdigit() else self.delay * 3)
                    continue
                raise FetchError(f"HTTP {e.code}") from e
            except (OSError, EOFError, http.client.HTTPException) as e:
                if attempt == 1:
                    continue
                raise FetchError(f"{type(e).__name__}: {e}") from e


def read_sitemaps(fetch, roots, prefixes):
    """Return {url: lastmod} for the URLs in scope. Any failed file raises, so that a partial list
    can never look like removed pages."""
    found, todo, seen = {}, list(roots), set()
    while todo:
        url = todo.pop(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            root = ET.fromstring(fetch(url))
        except (ET.ParseError, FetchError) as e:
            raise FetchError(f"sitemap {url}: {e}") from e
        kind = root.tag.rsplit("}", 1)[-1]
        if kind not in ("sitemapindex", "urlset"):
            raise FetchError(f"sitemap {url}: unexpected <{kind}>")
        for item in root:
            loc = (item.findtext("{*}loc") or "").strip()
            if not loc:
                continue
            if kind == "sitemapindex":
                todo.append(loc)
            elif match_prefix(loc, prefixes):
                lastmod = (item.findtext("{*}lastmod") or "").strip()
                found[loc] = max(lastmod, found.get(loc, ""))
    return found


# -------------------------------------------------------------- extraction

class Article(HTMLParser):
    """Text of <div class="main-content">, without menus or related links."""
    BLOCKS = {"div", "p", "li", "ul", "ol", "tr", "table", "section", "pre", "br",
              "dl", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6"}
    SKIP = {"script", "style"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found = False
        self.divs = []      # open <div>s inside main-content: True = inline
        self.skip_div = None  # depth of the related-links div being skipped
        self.skip_tag = None
        self.pre = 0
        self.spans = []     # open <span>s: how many menu steps, or None
        self.in_h1 = False
        self.title = ""
        self.out = []

    def _break(self):
        if self.out and self.out[-1] != "\n":
            self.out.append("\n")

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if not self.divs:
            if tag == "div" and "main-content" in classes and not self.found:
                self.found = True
                self.divs.append(False)
            return
        inline = tag == "div" and "inline" in (a.get("style") or "")
        if tag == "div":
            self.divs.append(inline)
            if "relatedlinks" in classes and self.skip_div is None:
                self.skip_div = len(self.divs)
        if tag in self.SKIP:
            self.skip_tag = tag
        if self.skip_div or self.skip_tag:
            return
        if tag == "span":
            # "File > Save" is marked up as adjacent spans without a separator
            if "uicontrol" in classes and self.spans and self.spans[-1] is not None:
                if self.spans[-1]:
                    self.out.append(" > ")
                self.spans[-1] += 1
            self.spans.append(0 if "menucascade" in classes else None)
        if tag == "h1":
            self.in_h1 = not self.title
        if tag in self.BLOCKS and not inline:
            self._break()
        if tag == "pre":
            self.pre += 1
        elif tag == "li":
            self.out.append("- ")
        elif tag in ("td", "th"):
            self.out.append("| ")
        elif tag == "img":
            self.out.append(f"[image: {a.get('alt') or ''}]")

    def handle_endtag(self, tag):
        if not self.divs:
            return
        if tag == self.skip_tag:
            self.skip_tag = None
            return
        inline = False
        if tag == "div":
            if self.skip_div == len(self.divs):
                self.skip_div = None
            inline = self.divs.pop()
        if self.skip_div or self.skip_tag:
            return
        if tag == "span" and self.spans:
            self.spans.pop()
        if tag == "h1":
            self.in_h1 = False
        if tag == "pre":
            self.pre = max(0, self.pre - 1)
        if tag in self.BLOCKS and not inline:
            self._break()

    def handle_data(self, data):
        if not self.divs or self.skip_div or self.skip_tag:
            return
        if self.in_h1:
            self.title += data
        if not self.pre:
            data = re.sub(r"\s+", " ", data)
            if not self.out or self.out[-1].endswith(("\n", " ")):
                data = data.lstrip()
        if data:
            self.out.append(data)

    def text(self):
        lines = (line.rstrip() for line in "".join(self.out).splitlines())
        return "\n".join(line for line in lines if line.strip(" -|"))


def extract(html):
    parser = Article()
    parser.feed(html)
    parser.close()
    if not parser.found:
        raise FetchError("no article found in page")
    return " ".join(parser.title.split()), parser.text()


# --------------------------------------------------------------- database

def connect(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


@functools.cache
def parse_prefix(entry):
    """Split "URL" or "URL >=11" into (URL, lowest major version or None)."""
    m = re.fullmatch(r"(https?://[^\s<>=]+?)/?(?:\s*>=\s*(\d+))?", entry.strip())
    if not m:
        sys.exit(f'bad entry in prefixes: "{entry}" (use "URL" or "URL >=11")')
    return m[1], int(m[2]) if m[2] else None


def match_prefix(url, prefixes):
    """Return the first entry that covers the URL. With ">=11", the first folder
    below the prefix that looks like a version (11-0, 12-1-x) must be 11 or higher;
    pages without a version folder do not match."""
    for entry in prefixes:
        base, lowest = parse_prefix(entry)
        if not (url == base or url.startswith((base + "/", base + ".html"))):
            continue
        if lowest is None:
            return entry
        for part in url[len(base):].removesuffix(".html").split("/"):
            version = re.fullmatch(r"(\d+)(-\w+)*", part)
            if version:
                if int(version[1]) >= lowest:
                    return entry
                break
    return None


def sync_urls(db, sitemap, prefixes, day, accept_removals=False):
    """Apply a complete sitemap to the database and record new/removed URLs."""
    current = {}
    for url, lastmod in sitemap.items():
        prefix = match_prefix(url, prefixes)
        if prefix:
            current[url] = (lastmod, prefix)
    empty = set(prefixes) - {p for _, p in current.values()}
    if empty and not accept_removals:
        raise FetchError(f"no sitemap URL matches {', '.join(sorted(empty))}")

    rows = db.execute("SELECT url, active FROM pages").fetchall()
    known = {r["url"]: r["active"] for r in rows}
    in_scope = [u for u, active in known.items() if active and match_prefix(u, prefixes)]
    gone = [u for u in in_scope if u not in current]
    if len(gone) > len(in_scope) / 2 and not accept_removals:
        raise FetchError(f"{len(gone)} of {len(in_scope)} pages vanished from the sitemap; "
                         "ignored as a likely site error (use --accept-removals if real)")

    baselined = {r["prefix"] for r in db.execute("SELECT prefix FROM prefixes")}
    with db:
        for url, active in known.items():
            if active and not match_prefix(url, prefixes):
                db.execute("UPDATE pages SET active=0 WHERE url=?", (url,))
        for url in gone:
            db.execute("UPDATE pages SET active=0 WHERE url=?", (url,))
            db.execute("INSERT INTO changes(day,url,kind) VALUES(?,?,'removed')", (day, url))
        for url, (lastmod, prefix) in current.items():
            is_new = not known.get(url) and prefix in baselined
            db.execute(
                "INSERT INTO pages(url,lastmod,is_new) VALUES(?,?,?) ON CONFLICT(url) "
                "DO UPDATE SET lastmod=excluded.lastmod, active=1", (url, lastmod, is_new))
            if is_new:
                db.execute("INSERT INTO changes(day,url,kind) VALUES(?,?,'new')", (day, url))
        db.execute("DELETE FROM prefixes")
        db.executemany("INSERT INTO prefixes VALUES(?)", [(p,) for p in prefixes])


def work_list(db, recheck):
    """New pages, then pages with a new lastmod, then the first snapshot, then
    a slice of unchanged ones. lastmod has no time of day, so pages read on
    their lastmod day are re-read first: they may have been edited again."""
    pending = db.execute(
        f"SELECT url FROM pages WHERE {PENDING} ORDER BY fails, "
        "CASE WHEN text IS NULL AND is_new THEN 0 WHEN text IS NOT NULL THEN 1 ELSE 2 END, "
        "lastmod DESC, url").fetchall()
    again = db.execute(
        f"SELECT url FROM pages WHERE active AND NOT ({PENDING}) "
        "ORDER BY lastmod >= substr(checked_at,1,10) DESC, checked_at, url LIMIT ?",
        (recheck,)).fetchall()
    return [r["url"] for r in pending + again]


def check_page(db, fetch, url, day):
    """Fetch one page, store its text and record a change if the text differs."""
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    old = db.execute("SELECT * FROM pages WHERE url=?", (url,)).fetchone()
    try:
        title, text = extract(fetch(url).decode("utf-8", "replace"))
    except FetchError as e:
        with db:
            db.execute("UPDATE pages SET fails=fails+1, error=?, checked_at=? WHERE url=?",
                       (str(e), now, url))
        return False
    with db:
        if old["text"] is not None and old["text"] != text:
            diff = "\n".join(difflib.unified_diff(
                old["text"].splitlines(), text.splitlines(), "before", "after",
                lineterm="", n=1))
            db.execute("INSERT INTO changes(day,url,kind,diff) VALUES(?,?,'changed',?)",
                       (day, url, diff))
        db.execute("UPDATE pages SET title=?, text=?, fetched_lastmod=lastmod, checked_at=?, "
                   "fails=0, error=NULL WHERE url=?", (title, text, now, url))
    return True


# ----------------------------------------------------------------- report

def write_report(db, folder, day):
    rows = db.execute("SELECT c.*, p.title, p.lastmod FROM changes c LEFT JOIN pages p "
                      "USING(url) WHERE day=? ORDER BY c.url, c.id", (day,)).fetchall()
    by_kind = {k: [r for r in rows if r["kind"] == k] for k in ("new", "changed", "removed")}
    notes = [r["note"] for r in db.execute("SELECT note FROM notes WHERE day=?", (day,))]
    s = stats(db)

    def link(r):
        name = r["title"] or r["url"].rsplit("/", 1)[-1]
        return "[" + re.sub(r"([\[\]\\])", r"\\\1", name) + f"]({r['url']})"

    out = [f"# Broadcom TechDocs changes: {day}", "",
           f"- New pages: {len(by_kind['new'])}",
           f"- Changed pages: {len(by_kind['changed'])}",
           f"- Removed pages: {len(by_kind['removed'])}",
           f"- Pages tracked: {s['active']} ({s['missing']} without a first snapshot, "
           f"{s['stale']} waiting for a re-check, {s['failing']} failing)"]
    out += [f"- **Warning:** {n}" for n in notes]
    for kind, heading in (("new", "New pages"), ("removed", "Removed pages")):
        if by_kind[kind]:
            out += ["", f"## {heading}", ""] + [f"- {link(r)}" for r in by_kind[kind]]
    if by_kind["changed"]:
        out += ["", "## Changed pages"]
        for r in by_kind["changed"]:
            lines = r["diff"].splitlines()[2:]
            fence = "`" * max(4, 1 + max(map(len, re.findall("`+", r["diff"])), default=0))
            out += ["", f"### {link(r)}", "", f"{fence}diff", *lines[:MAX_DIFF_LINES], fence]
            if len(lines) > MAX_DIFF_LINES:
                out.append(f"\n{len(lines) - MAX_DIFF_LINES} more diff lines not shown.")
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{day}.md"
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def stats(db):
    return db.execute(
        f"SELECT count(*) active, coalesce(sum(text IS NULL),0) missing, "
        f"coalesce(sum(text IS NOT NULL AND {PENDING}),0) stale, "
        f"coalesce(sum(fails>0),0) failing FROM pages WHERE active").fetchone()


# ------------------------------------------------------------------ email

def load_mail_settings(path):
    """Read .env. Returns None if email is not set up; exits if half set up."""
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                value = value.strip()
                if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                # Google's page can put non-breaking spaces in a copied password
                env[key.strip()] = value.replace("\xa0", " ")
    required = ("SMTP_USER", "SMTP_PASSWORD", "MAIL_TO")
    missing = [k for k in required if not env.get(k)]
    if len(missing) == len(required):
        return None
    if missing:
        sys.exit(f"email is only partly set up; missing in {path}: {', '.join(missing)}")
    recipients = [r.strip() for r in env["MAIL_TO"].split(",") if r.strip()]
    if not recipients or not all("@" in r for r in recipients):
        sys.exit(f"{path}: MAIL_TO must be email addresses separated by commas")
    env["MAIL_TO"] = ", ".join(recipients)
    env["SMTP_HOST"] = env.get("SMTP_HOST") or "smtp.gmail.com"
    env["SMTP_PORT"] = env.get("SMTP_PORT") or "465"
    if not env["SMTP_PORT"].isdigit():
        sys.exit(f"{path}: SMTP_PORT must be a number")
    env["MAIL_FROM"] = env.get("MAIL_FROM") or env["SMTP_USER"]
    return env


def build_mail(db, mail, report, day):
    count = dict(db.execute("SELECT kind, count(*) FROM changes WHERE day=? GROUP BY kind",
                            (day,)).fetchall())
    warnings = db.execute("SELECT count(*) FROM notes WHERE day=?", (day,)).fetchone()[0]
    subject = f"TechDocs {day}: " + ", ".join(
        f"{count.get(k, 0)} {k}" for k in ("new", "changed", "removed"))
    msg = EmailMessage()
    msg["Subject"] = subject + (" (warning)" if warnings else "")
    msg["From"], msg["To"] = mail["MAIL_FROM"], mail["MAIL_TO"]
    data = report.read_bytes()
    text = data.decode("utf-8")
    attach = len(data) <= MAX_ATTACHMENT
    if len(text) > MAX_MAIL_BODY:
        where = "attached" if attach else f"in {report}"
        text = text[:MAX_MAIL_BODY] + f"\n\n[Cut here. The full report is {where}.]\n"
    msg.set_content(text)
    if attach:
        msg.add_attachment(data, maintype="text", subtype="markdown", filename=report.name)
    return msg


def send_mail(mail, msg):
    port, tls = int(mail["SMTP_PORT"]), ssl.create_default_context()
    if port == 465:
        smtp = smtplib.SMTP_SSL(mail["SMTP_HOST"], port, timeout=60, context=tls)
    else:
        smtp = smtplib.SMTP(mail["SMTP_HOST"], port, timeout=60)
    with smtp:
        if port != 465:
            smtp.starttls(context=tls)  # raises if the server has no TLS
        smtp.login(mail["SMTP_USER"], mail["SMTP_PASSWORD"])
        smtp.send_message(msg)


def mail_reports(db, cfg, mail, day):
    """Send this day's report and any that could not be sent earlier."""
    with db:
        db.execute("INSERT OR IGNORE INTO mail_queue VALUES(?)", (day,))
    for row in db.execute("SELECT day FROM mail_queue ORDER BY day").fetchall():
        try:
            report = write_report(db, cfg["reports"], row["day"])
            send_mail(mail, build_mail(db, mail, report, row["day"]))
        except (OSError, ValueError) as e:  # SMTPException is an OSError
            print(f"warning: report {row['day']} not emailed, will retry at the next run: "
                  f"{type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return False
        with db:
            db.execute("DELETE FROM mail_queue WHERE day=?", (row["day"],))
        print(f"emailed report {row['day']}", flush=True)
    return True


# -------------------------------------------------------------------- run

def run(db, cfg, fetch, day, limit=None, accept_removals=False):
    """One daily job. Returns True if it finished without a problem."""
    deadline = time.monotonic() + cfg["max_hours"] * 3600
    ok = True

    def note(text):
        print(f"warning: {text}", file=sys.stderr, flush=True)
        with db:
            db.execute("INSERT INTO notes VALUES(?,?)", (day, text))

    try:
        print("reading sitemaps", flush=True)
        try:
            sitemap = read_sitemaps(fetch, cfg["sitemaps"], cfg["prefixes"])
            sync_urls(db, sitemap, cfg["prefixes"], day, accept_removals)
        except FetchError as e:
            note(f"URL list not updated: {e}")
            ok = False
        write_report(db, cfg["reports"], day)
        urls = work_list(db, cfg["recheck_per_run"])[:limit]
        print(f"{len(urls)} pages to check", flush=True)
        failed = 0
        for n, url in enumerate(urls, 1):
            if time.monotonic() > deadline:
                print("time limit reached; the next run continues", flush=True)
                break
            failed = 0 if check_page(db, fetch, url, day) else failed + 1
            if failed >= MAX_FAILURES_IN_A_ROW:
                note(f"stopped after {failed} failed pages in a row; the site may be "
                     "down or blocking requests")
                ok = False
                break
            if n % 50 == 0:
                write_report(db, cfg["reports"], day)
                print(f"{n}/{len(urls)}", flush=True)
    except (Stop, KeyboardInterrupt):
        print("stopped; the next run continues", flush=True)
        ok = False
    finally:
        print(f"report: {write_report(db, cfg['reports'], day)}", flush=True)
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=Path(__file__).with_name("config.toml"), type=Path)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run")
    p.add_argument("--limit", type=int, help="check at most this many pages")
    p.add_argument("--accept-removals", action="store_true",
                   help="believe a sitemap that lost most of its pages")
    sub.add_parser("status")
    sub.add_parser("report").add_argument("day", type=dt.date.fromisoformat)
    sub.add_parser("email").add_argument("day", type=dt.date.fromisoformat, nargs="?",
                                         default=dt.date.today())
    args = ap.parse_args()

    cfg = tomllib.loads(args.config.read_text(encoding="utf-8"))
    base = args.config.resolve().parent
    cfg["reports"] = base / cfg["reports"]
    cfg["prefixes"] = [base_url if lowest is None else f"{base_url} >={lowest}"
                       for base_url, lowest in map(parse_prefix, cfg["prefixes"])]
    mail = load_mail_settings(base / ".env") if args.cmd in ("run", "email") else None
    db = connect(base / cfg["database"])

    if args.cmd == "status":
        print(", ".join(f"{k}: {v}" for k, v in dict(stats(db)).items()))
        for r in db.execute("SELECT url,error,fails FROM pages WHERE active AND fails>0 "
                            "ORDER BY fails DESC LIMIT 20"):
            print(f"  {r['fails']}x {r['error']}  {r['url']}")
        return 0
    if args.cmd == "report":
        print(write_report(db, cfg["reports"], args.day.isoformat()))
        return 0
    if args.cmd == "email":
        if not mail:
            sys.exit(f"email is not set up; fill in {base / '.env'}")
        return 0 if mail_reports(db, cfg, mail, args.day.isoformat()) else 1

    lock = open(base / (cfg["database"] + ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another run is still active", file=sys.stderr)
        return 1

    def stop(*_):
        raise Stop
    signal.signal(signal.SIGTERM, stop)
    day = dt.date.today().isoformat()
    ok = run(db, cfg, Fetcher(cfg["delay_seconds"]), day, args.limit, args.accept_removals)
    if mail:
        ok = mail_reports(db, cfg, mail, day) and ok
    else:
        print("email is not set up; report not sent", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
