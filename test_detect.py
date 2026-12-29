import tempfile
import unittest
from pathlib import Path
from unittest import mock

import detect

B = "https://x.test/docs"
OTHER = "https://x.test/other"


def page(body, title="T", nav="menu"):
    return (f'<body><div class="nav">{nav}</div><div class="main-content"><div>'
            f'<h1><div style="display: inline;">{title}</div></h1>{body}'
            f'<div class="linklist relatedlinks"><div><a>Related {nav}</a></div></div>'
            f'</div></div><div class="footer">{nav}</div></body>')


class Site:
    """A fake website; also the fetch function."""
    def __init__(self):
        self.pages, self.dates, self.broken, self.calls = {}, {}, set(), []

    def put(self, url, body, date="2026-01-01", **kw):
        self.pages[url], self.dates[url] = page(body, **kw), date

    def drop(self, url):
        del self.pages[url], self.dates[url]

    def __call__(self, url):
        self.calls.append(url)
        if url in self.broken:
            raise detect.FetchError("HTTP 500")
        if url == "index":
            return b'<sitemapindex xmlns="s"><sitemap><loc>child</loc></sitemap></sitemapindex>'
        if url == "child":
            return ('<urlset xmlns="s">' + "".join(
                f"<url><loc>{u}</loc><lastmod>{d}</lastmod></url>"
                for u, d in self.dates.items()) + "</urlset>").encode()
        return self.pages[url].encode()


class RunTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = detect.connect(self.dir / "d.sqlite3")
        self.addCleanup(self.db.close)
        self.cfg = {"max_hours": 1, "sitemaps": ["index"], "prefixes": [B],
                    "recheck_per_run": 0, "reports": self.dir}
        self.site = Site()
        for i in range(4):
            self.site.put(f"{B}/{i}.html", f"<p>body {i}</p>")

    def run_day(self, day, **kw):
        self.site.calls.clear()
        self.ok = detect.run(self.db, self.cfg, self.site, day, **kw)
        return [(r["kind"], r["url"]) for r in self.db.execute(
            "SELECT * FROM changes WHERE day=? ORDER BY id", (day,))]

    def test_first_snapshot_is_silent_then_quiet(self):
        self.assertEqual(self.run_day("d1"), [])
        self.assertEqual(detect.stats(self.db)["missing"], 0)
        self.assertEqual(self.run_day("d2"), [])
        self.assertEqual(self.site.calls, ["index", "child"])

    def test_new_changed_removed(self):
        self.run_day("d1")
        self.site.put(f"{B}/new.html", "<p>hi</p>", title="Brand new")
        self.site.put(f"{B}/1.html", "<p>edited</p>", "2026-01-02")
        self.site.drop(f"{B}/2.html")
        self.assertEqual(self.run_day("d2"), [
            ("removed", f"{B}/2.html"), ("new", f"{B}/new.html"), ("changed", f"{B}/1.html")])
        report = (self.dir / "d2.md").read_text()
        self.assertIn(f"[Brand new]({B}/new.html)", report)
        self.assertIn("-body 1\n+edited", report)
        self.assertEqual(self.run_day("d3"), [])

    def test_republish_without_text_change_is_not_reported(self):
        self.run_day("d1")
        self.site.put(f"{B}/1.html", "<p>body   1</p>", "2026-01-02", nav="other menu")
        self.assertEqual(self.run_day("d2"), [])
        self.assertIn(f"{B}/1.html", self.site.calls)

    def test_recheck_finds_edit_with_same_lastmod(self):
        self.run_day("d1")
        self.site.put(f"{B}/1.html", "<p>silent edit</p>")
        self.cfg["recheck_per_run"] = 4
        self.assertEqual(self.run_day("d2"), [("changed", f"{B}/1.html")])

    def test_recheck_rotates(self):
        self.run_day("d1")
        for i in range(4):
            self.db.execute("UPDATE pages SET checked_at=? WHERE url=?",
                            (f"2026-02-0{i + 1}", f"{B}/{i}.html"))
        self.cfg["recheck_per_run"] = 2
        self.run_day("d2")
        self.assertEqual(self.site.calls[2:], [f"{B}/0.html", f"{B}/1.html"])
        self.run_day("d3")
        self.assertEqual(self.site.calls[2:], [f"{B}/2.html", f"{B}/3.html"])

    def test_interrupted_snapshot_resumes(self):
        self.run_day("d1", limit=3)
        self.assertEqual(detect.stats(self.db)["missing"], 1)
        self.assertEqual(self.run_day("d2"), [])
        self.assertEqual(len(self.site.calls), 3)

    def test_failed_sitemap_never_removes(self):
        self.run_day("d1")
        self.site.broken.add("child")
        self.assertEqual(self.run_day("d2"), [])
        self.assertFalse(self.ok)
        self.assertIn("URL list not updated", (self.dir / "d2.md").read_text())

    def test_mass_removal_needs_confirmation(self):
        self.run_day("d1")
        for i in range(3):
            self.site.drop(f"{B}/{i}.html")
        self.assertEqual(self.run_day("d2"), [])
        self.assertEqual(len(self.run_day("d3", accept_removals=True)), 3)

    def test_page_failure_keeps_snapshot_and_retries(self):
        self.run_day("d1")
        url = f"{B}/1.html"
        self.site.put(url, "<p>edited</p>", "2026-01-02")
        self.site.broken.add(url)
        self.assertEqual(self.run_day("d2"), [])
        self.assertEqual(detect.stats(self.db)["failing"], 1)
        self.site.broken.clear()
        self.assertEqual(self.run_day("d3"), [("changed", url)])
        self.assertEqual(detect.stats(self.db)["failing"], 0)

    def test_stops_when_site_is_down(self):
        for i in range(20):
            self.site.put(f"{B}/m{i}.html", "x")
        self.site.broken.update(self.site.pages)
        self.run_day("d1")
        self.assertFalse(self.ok)
        self.assertEqual(len(self.site.calls), 2 + detect.MAX_FAILURES_IN_A_ROW)

    def test_scope_changes_are_silent(self):
        self.site.put(f"{OTHER}/a.html", "a")
        self.site.put("https://x.test/docs-old/a.html", "not in scope")
        self.run_day("d1")
        self.assertEqual(detect.stats(self.db)["active"], 4)
        self.cfg["prefixes"] = [B, OTHER]
        self.assertEqual(self.run_day("d2"), [])
        self.assertEqual(detect.stats(self.db)["active"], 5)
        self.cfg["prefixes"] = [OTHER]
        self.assertEqual(self.run_day("d3"), [])
        self.assertEqual(detect.stats(self.db)["active"], 1)

    def test_version_rule(self):
        rule = [f"{OTHER} >=11"]
        for path, expected in (("/a/p/11-0.html", True), ("/a/p/11-0/x/9-1.html", True),
                               ("/a/p/12-1-x/y.html", True), ("/a/p/100-0/y.html", True),
                               ("/a/p/10-4/11-0.html", False), ("/a/p/2-11.html", False),
                               ("/a/p/intro.html", False), (".html", False),
                               ("-old/p/11-0.html", False)):
            with self.subTest(path=path):
                self.assertEqual(bool(detect.match_prefix(OTHER + path, rule)), expected)
        with self.assertRaises(SystemExit):
            detect.parse_prefix(f"{OTHER} > 11")

    def test_later_version_is_reported_as_new(self):
        self.site.put(f"{OTHER}/p/10-0/a.html", "a")
        self.site.put(f"{OTHER}/p/11-0/a.html", "a")
        self.run_day("d1")
        self.cfg["prefixes"] = [B, f"{OTHER} >=11"]
        self.assertEqual(self.run_day("d2"), [])
        self.assertEqual(detect.stats(self.db)["active"], 5)
        self.site.put(f"{OTHER}/p/12-0/a.html", "a")
        self.assertEqual(self.run_day("d3"), [("new", f"{OTHER}/p/12-0/a.html")])

    def test_stop_signal_still_writes_report(self):
        def fetch(url):
            if url.startswith(B):
                raise detect.Stop
            return self.site(url)
        self.assertFalse(detect.run(self.db, self.cfg, fetch, "d1"))
        self.assertTrue((self.dir / "d1.md").exists())


class MailTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = detect.connect(self.dir / "d.sqlite3")
        self.addCleanup(self.db.close)
        self.cfg = {"reports": self.dir}

    def settings(self, text):
        (self.dir / ".env").write_text(text)
        return detect.load_mail_settings(self.dir / ".env")

    def mail(self, extra=""):
        return self.settings(f"SMTP_USER=me@x.test\nSMTP_PASSWORD='a b'\n"
                             f"MAIL_TO=you@x.test,team@x.test,\n{extra}")

    def test_settings(self):
        self.assertIsNone(detect.load_mail_settings(self.dir / "absent"))
        self.assertIsNone(self.settings("# note\nSMTP_HOST=h\nSMTP_USER=\n"))
        login = "SMTP_USER=me@x.test\nSMTP_PASSWORD=p\n"
        for text in (login, "MAIL_TO=a@x.test\n", login + "MAIL_TO=not an address\n",
                     login + "MAIL_TO=,\n"):
            with self.subTest(text=text), self.assertRaises(SystemExit):
                self.settings(text)
        m = self.mail()
        self.assertEqual((m["SMTP_PASSWORD"], m["MAIL_FROM"], m["SMTP_PORT"]),
                         ("a b", "me@x.test", "465"))

    def test_sends_report(self):
        self.db.execute("INSERT INTO changes(day,url,kind) VALUES('d1',?,'new')", (B,))
        with mock.patch("smtplib.SMTP_SSL") as ssl:
            self.assertTrue(detect.mail_reports(self.db, self.cfg, self.mail(), "d1"))
        smtp = ssl.return_value
        smtp.login.assert_called_once_with("me@x.test", "a b")
        msg = smtp.send_message.call_args[0][0]
        self.assertEqual(msg["Subject"], "TechDocs d1: 1 new, 0 changed, 0 removed")
        self.assertEqual([a.addr_spec for a in msg["To"].addresses],
                         ["you@x.test", "team@x.test"])
        self.assertIn(B, msg.get_body().get_content())
        self.assertEqual([a.get_filename() for a in msg.iter_attachments()], ["d1.md"])

    def test_other_ports_require_tls(self):
        with mock.patch("smtplib.SMTP") as plain:
            detect.mail_reports(self.db, self.cfg, self.mail("SMTP_PORT=587\n"), "d1")
        names = [c[0] for c in plain.return_value.method_calls]
        self.assertLess(names.index("starttls"), names.index("login"))

    def test_failed_mail_is_sent_next_time(self):
        with mock.patch("smtplib.SMTP_SSL", side_effect=OSError("down")):
            self.assertFalse(detect.mail_reports(self.db, self.cfg, self.mail(), "d1"))
        with mock.patch("smtplib.SMTP_SSL") as ssl:
            self.assertTrue(detect.mail_reports(self.db, self.cfg, self.mail(), "d2"))
            self.assertEqual(ssl.return_value.send_message.call_count, 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM mail_queue").fetchone()[0], 0)

    def test_long_report_is_cut_but_attached_whole(self):
        path = self.dir / "d1.md"
        path.write_text("x" * (detect.MAX_MAIL_BODY + 5000))
        msg = detect.build_mail(self.db, self.mail(), path, "d1")
        self.assertIn("full report is attached", msg.get_body().get_content())
        attached = next(msg.iter_attachments()).get_content()
        self.assertEqual(len(attached), detect.MAX_MAIL_BODY + 5000)


class ExtractTest(unittest.TestCase):
    def test_article_only(self):
        title, text = detect.extract(page(
            '<p>Use <div style="display: inline;">VCF</div> now.</p><script>x</script>'
            "<ul><li>one</li></ul><pre>a:\n  b: 1</pre><table><tr><td>k</td><td>v</td></tr></table>"))
        self.assertEqual(title, "T")
        self.assertEqual(text, "T\nUse VCF now.\n- one\na:\n  b: 1\n| k| v")

    def test_menu_path(self):
        _, text = detect.extract(page(
            'Go to <span class="ph menucascade"><div style="display: inline;">'
            '<span class="ph uicontrol">File</span><span class="ph uicontrol">Save</span>'
            '</div></span>.'))
        self.assertEqual(text, "T\nGo to File > Save.")

    def test_page_without_article_is_an_error(self):
        with self.assertRaises(detect.FetchError):
            detect.extract("<html>Just a moment...</html>")


if __name__ == "__main__":
    unittest.main()
