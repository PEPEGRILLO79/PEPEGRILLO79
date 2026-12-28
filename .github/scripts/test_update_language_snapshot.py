#!/usr/bin/env python3
"""Retry semantics of the snapshot refresher.

These pin the observable behaviour of api_get: which failures are retried, how
long it waits, and when it gives up.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
import urllib.error
from unittest import mock
from xml.etree import ElementTree

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import update_language_snapshot as snapshot  # noqa: E402

URL = "https://api.github.com/repos/owner/name/languages"


class FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self) -> bytes:
        return self._payload


class ApiGetRetryTest(unittest.TestCase):
    def setUp(self):
        self.sleeps: list[float] = []
        sleep_patch = mock.patch.object(snapshot.time, "sleep", self.sleeps.append)
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def urlopen_with(self, outcomes):
        calls: list[str] = []

        def fake_urlopen(request, timeout=0):
            calls.append(request.full_url)
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, BaseException):
                raise outcome
            return FakeResponse(outcome)

        return calls, fake_urlopen

    def http_error(self, code: int, headers: dict | None = None) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(URL, code, "boom", headers or {}, None)

    def test_retries_transient_status_then_returns_payload(self):
        calls, urlopen = self.urlopen_with(
            [self.http_error(503), self.http_error(502), json.dumps({"Java": 7}).encode()]
        )
        with mock.patch.object(snapshot.urllib.request, "urlopen", urlopen):
            self.assertEqual(snapshot.api_get(URL, "token"), {"Java": 7})
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.sleeps, [2.0, 4.0])

    def test_does_not_retry_client_errors(self):
        calls, urlopen = self.urlopen_with([self.http_error(404), self.http_error(404)])
        with mock.patch.object(snapshot.urllib.request, "urlopen", urlopen):
            with self.assertRaises(urllib.error.HTTPError):
                snapshot.api_get(URL, "token")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])

    def test_honours_retry_after_header(self):
        calls, urlopen = self.urlopen_with(
            [self.http_error(429, {"Retry-After": "7"}), json.dumps({}).encode()]
        )
        with mock.patch.object(snapshot.urllib.request, "urlopen", urlopen):
            self.assertEqual(snapshot.api_get(URL, "token"), {})
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.sleeps, [7.0])

    def test_unparseable_retry_after_falls_back_to_backoff(self):
        # "\u00b2".isdigit() is True but float() rejects it: the header must fall
        # back to the default backoff instead of raising ValueError.
        calls, urlopen = self.urlopen_with(
            [self.http_error(503, {"Retry-After": "\u00b2"}), json.dumps({}).encode()]
        )
        with mock.patch.object(snapshot.urllib.request, "urlopen", urlopen):
            self.assertEqual(snapshot.api_get(URL, "token"), {})
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.sleeps, [2.0])

    def test_retry_after_beyond_the_run_budget_fails_fast(self):
        calls, urlopen = self.urlopen_with([self.http_error(429, {"Retry-After": "3600"})])
        with mock.patch.object(snapshot.urllib.request, "urlopen", urlopen):
            with self.assertRaises(SystemExit) as raised:
                snapshot.api_get(URL, "token")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertIn("3600", str(raised.exception))

    def test_retries_truncated_body(self):
        calls, urlopen = self.urlopen_with(
            [http.client.IncompleteRead(b"{\"Java\":"), json.dumps({"Java": 3}).encode()]
        )
        with mock.patch.object(snapshot.urllib.request, "urlopen", urlopen):
            self.assertEqual(snapshot.api_get(URL, "token"), {"Java": 3})
        self.assertEqual(len(calls), 2)

    def test_retries_remote_disconnected(self):
        calls, urlopen = self.urlopen_with(
            [http.client.RemoteDisconnected("closed"), json.dumps({"Java": 4}).encode()]
        )
        with mock.patch.object(snapshot.urllib.request, "urlopen", urlopen):
            self.assertEqual(snapshot.api_get(URL, "token"), {"Java": 4})
        self.assertEqual(len(calls), 2)

    def test_gives_up_after_max_attempts(self):
        error = urllib.error.URLError("network down")
        calls, urlopen = self.urlopen_with([error, error, error, error])
        with mock.patch.object(snapshot.urllib.request, "urlopen", urlopen):
            with self.assertRaises(SystemExit) as raised:
                snapshot.api_get(URL, "token")
        self.assertEqual(len(calls), snapshot.MAX_ATTEMPTS)
        self.assertEqual(self.sleeps, [2.0, 4.0])
        self.assertIn("attempts", str(raised.exception))


class SnapshotRenderingTest(unittest.TestCase):
    def test_percentages_are_sorted_and_rounded(self):
        totals = {"Java": 23076, "Python": 88}
        self.assertEqual(
            snapshot.percentages(totals), [("Java", 99.62), ("Python", 0.38)]
        )

    def test_percentages_cap_at_max_languages(self):
        totals = {f"Lang{i}": 10 - i for i in range(8)}
        entries = snapshot.percentages(totals)
        self.assertEqual(len(entries), snapshot.MAX_LANGUAGES)
        self.assertEqual([name for name, _ in entries[:2]], ["Lang0", "Lang1"])

    def test_percentages_reject_empty_input(self):
        with self.assertRaises(SystemExit):
            snapshot.percentages({})

    def test_alt_text_lists_every_language(self):
        entries = [("Java", 99.62), ("Python", 0.38)]
        self.assertEqual(
            snapshot.alt_text(entries),
            "Most used languages: Java 99.62%, Python 0.38%",
        )

    def test_card_svg_is_valid_xml_with_labels_and_caption(self):
        entries = [("Java", 99.62), ("Python", 0.38)]
        svg = snapshot.render_card_svg(entries, "2026-12-28")
        root = ElementTree.fromstring(svg)
        self.assertTrue(root.tag.endswith("svg"))
        self.assertIn('width="495"', svg)
        for needle in ("Java", "99.62%", "Python", "0.38%", "snapshot 2026-12-28"):
            self.assertIn(needle, svg)

    def test_card_svg_escapes_language_names(self):
        svg = snapshot.render_card_svg([("C<&>", 100.0)], "2026-12-28")
        ElementTree.fromstring(svg)
        self.assertIn("C&lt;&amp;&gt;", svg)

    def test_alt_text_is_read_back_from_the_readme_block(self):
        block = (
            snapshot.START
            + '\n<p align="center">\n  <img src="assets/top-languages.svg" '
            + 'alt="Most used languages: Java 99.62%, Python 0.38%">\n</p>\n'
            + snapshot.END
        )
        self.assertEqual(
            snapshot.alt_from_block(block),
            "Most used languages: Java 99.62%, Python 0.38%",
        )
        self.assertIsNone(snapshot.alt_from_block(snapshot.START + snapshot.END))


class MainFlowTest(unittest.TestCase):
    TOTALS = {"Java": 23076, "Python": 88}
    ALT = "Most used languages: Java 99.62%, Python 0.38%"
    TODAY = "2026-12-28"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        self.readme = root / "README.md"
        self.card = root / "assets" / "top-languages.svg"
        for patcher in (
            mock.patch.object(snapshot, "README", self.readme),
            mock.patch.object(snapshot, "CARD", self.card),
            mock.patch.dict(os.environ, {"GH_TOKEN": "token", "OWNER": "owner"}),
            mock.patch.object(snapshot, "list_public_non_fork_repos", lambda *_: []),
            mock.patch.object(snapshot, "language_bytes", lambda *_: dict(self.TOTALS)),
            # Pin the clock: two datetime.now() calls can straddle UTC midnight.
            mock.patch.object(snapshot, "today", lambda: self.TODAY),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def entries(self):
        return snapshot.percentages(self.TOTALS)

    def write_readme(self, alt):
        block = (
            f"{snapshot.START}\n"
            '<p align="center">\n'
            f'  <img src="assets/top-languages.svg" alt="{alt}">\n'
            f"</p>\n{snapshot.END}"
        )
        self.readme.write_text("intro\n\n" + block + "\n", encoding="utf-8")

    def write_card(self, text):
        self.card.parent.mkdir(parents=True, exist_ok=True)
        self.card.write_text(text, encoding="utf-8")

    def run_main(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = snapshot.main()
        return code, out.getvalue()

    def test_noop_when_alt_and_card_match(self):
        self.write_readme(self.ALT)
        self.write_card(snapshot.render_card_svg(self.entries(), "2026-12-28"))
        readme_before = self.readme.read_bytes()
        card_before = self.card.read_bytes()
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("already up to date", out)
        self.assertEqual(self.readme.read_bytes(), readme_before)
        self.assertEqual(self.card.read_bytes(), card_before)

    def test_repairs_a_tampered_card_keeping_its_date(self):
        self.write_readme(self.ALT)
        self.write_card(snapshot.render_card_svg(self.entries(), "2026-12-28") + "<!-- tampered -->\n")
        readme_before = self.readme.read_bytes()
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("card regenerated", out)
        self.assertEqual(
            self.card.read_text(encoding="utf-8"),
            snapshot.render_card_svg(self.entries(), "2026-12-28"),
        )
        self.assertEqual(self.readme.read_bytes(), readme_before)

    def test_replaces_a_card_without_a_snapshot_date(self):
        self.write_readme(self.ALT)
        self.write_card("not an svg at all")
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("card regenerated", out)
        self.assertEqual(
            self.card.read_text(encoding="utf-8"),
            snapshot.render_card_svg(self.entries(), self.TODAY),
        )

    def test_writes_the_card_when_it_is_missing(self):
        self.write_readme(self.ALT)
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("card regenerated", out)
        self.assertEqual(
            self.card.read_text(encoding="utf-8"),
            snapshot.render_card_svg(self.entries(), self.TODAY),
        )

    def test_propagates_io_errors_reading_an_existing_card(self):
        self.write_readme(self.ALT)
        self.write_card(snapshot.render_card_svg(self.entries(), self.TODAY))
        real_read_text = pathlib.Path.read_text
        card = self.card

        def flaky_read_text(path_self, *args, **kwargs):
            if path_self == card:
                raise PermissionError("cannot read the card")
            return real_read_text(path_self, *args, **kwargs)

        with mock.patch.object(pathlib.Path, "read_text", flaky_read_text):
            with self.assertRaises(OSError):
                self.run_main()

    def test_treats_a_card_that_vanishes_before_the_read_as_missing(self):
        self.write_readme(self.ALT)
        self.write_card(snapshot.render_card_svg(self.entries(), self.TODAY))
        real_read_text = pathlib.Path.read_text
        card = self.card
        state = {"first": True}

        def vanishing_read_text(path_self, *args, **kwargs):
            if path_self == card and state["first"]:
                state["first"] = False
                raise FileNotFoundError(str(card))
            return real_read_text(path_self, *args, **kwargs)

        with mock.patch.object(pathlib.Path, "read_text", vanishing_read_text):
            code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("card regenerated", out)

    def test_rebuilds_a_card_with_invalid_utf8_bytes(self):
        self.write_readme(self.ALT)
        self.card.parent.mkdir(parents=True, exist_ok=True)
        self.card.write_bytes(b"\xff\xfe\x00 not utf8")
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("card regenerated", out)
        self.assertEqual(
            self.card.read_text(encoding="utf-8"),
            snapshot.render_card_svg(self.entries(), self.TODAY),
        )

    def test_rewrites_readme_when_numbers_change(self):
        self.write_readme("Most used languages: Java 12.34%, Python 56.78%")
        self.write_card(snapshot.render_card_svg([("Java", 12.34)], "2020-01-01"))
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("snapshot updated", out)
        self.assertIn(f'alt="{self.ALT}"', self.readme.read_text(encoding="utf-8"))
        self.assertEqual(
            self.card.read_text(encoding="utf-8"),
            snapshot.render_card_svg(self.entries(), self.TODAY),
        )

    def test_escapes_the_alt_attribute_and_stays_idempotent(self):
        tricky = {'A&B': 90, 'C"q': 10}
        with mock.patch.object(snapshot, "language_bytes", lambda *_: tricky):
            self.write_readme("stale")
            code, _ = self.run_main()
            self.assertEqual(code, 0)
            readme = self.readme.read_text(encoding="utf-8")
            self.assertIn('alt="Most used languages: A&amp;B 90.00%, C&quot;q 10.00%"', readme)
            before = (self.readme.read_bytes(), self.card.read_bytes())
            code, out = self.run_main()
            self.assertEqual(code, 0)
            self.assertIn("already up to date", out)
            self.assertEqual((self.readme.read_bytes(), self.card.read_bytes()), before)


if __name__ == "__main__":
    unittest.main()
