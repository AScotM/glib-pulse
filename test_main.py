# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests and live GLib integration tests for glib-pulse."""

import json
import math
import pathlib
import select
import signal
import subprocess
import sys
import unittest

from main import OnlineStats, TimerStats, build_parser, MAX_TIMEOUT_MS

SCRIPT = pathlib.Path(__file__).with_name("main.py")
try:
    import gi
    gi.require_version("GLib", "2.0")
    from gi.repository import GLib
    HAVE_GLIB = hasattr(GLib, "unix_signal_add")
except (ImportError, ValueError):
    HAVE_GLIB = False


class StatsTests(unittest.TestCase):
    def test_empty_stats(self):
        self.assertEqual(OnlineStats().report(),
                         dict(count=0, min=None, max=None, mean=None, stddev=None))

    def test_online_statistics(self):
        stats = OnlineStats()
        for value in (1, 2, 3, 4):
            stats.add(value)
        self.assertEqual(stats.report(), {
            "count": 4, "min": 1, "max": 4, "mean": 2.5,
            "stddev": round(math.sqrt(1.25), 3),
        })

    def test_timer_early_late_and_warning(self):
        timer = TimerStats(100, 10)
        timer.arm(1_000_000)
        early = timer.observe(1_099_000)
        late = timer.observe(1_214_000)
        self.assertEqual(early["timer_error_ms"], -1)
        self.assertEqual(early["lateness_ms"], 0)
        self.assertFalse(early["warning"])
        self.assertEqual(late["timer_error_ms"], 15)
        self.assertTrue(late["warning"])
        self.assertEqual(timer.report()["warnings"], 1)
        self.assertEqual(timer.report()["max_absolute_error_ms"], 15)

    def test_timer_arm_required(self):
        with self.assertRaises(RuntimeError):
            TimerStats(10, 2).observe(1000)

    def test_empty_timer_report(self):
        report = TimerStats(10, 2).report()
        self.assertEqual(report["events"], 0)
        self.assertIsNone(report["max_absolute_error_ms"])
        self.assertIsNone(report["timer_error_ms"]["mean"])


class ParserTests(unittest.TestCase):
    def test_defaults(self):
        args = build_parser().parse_args([])
        self.assertEqual(args.interval_ms, 1000)
        self.assertEqual(args.oneshot_ms, 5000)
        self.assertEqual(args.count, 0)
        self.assertFalse(args.json)

    def test_custom_values(self):
        args = build_parser().parse_args(
            ["--interval-ms", "23", "--count", "4", "--duration", "1.25",
             "--warn-ms", "0.5", "--no-oneshot", "--json", "--summary-only"]
        )
        self.assertEqual(args.interval_ms, 23)
        self.assertEqual(args.count, 4)
        self.assertEqual(args.duration, 1.25)
        self.assertEqual(args.warn_ms, .5)
        self.assertTrue(args.no_oneshot and args.json and args.summary_only)

    def test_invalid_args(self):
        import contextlib
        import io
        for flag, value in (("--interval-ms", "0"), ("--interval-ms", str(MAX_TIMEOUT_MS + 1)),
                            ("--oneshot-ms", "-3"), ("--count", "-1"), ("--duration", "nan"),
                            ("--duration", "inf"), ("--warn-ms", "0")):
            with self.subTest(flag=flag, value=value), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exc:
                    build_parser().parse_args([flag, value])
                self.assertEqual(exc.exception.code, 2)


@unittest.skipUnless(HAVE_GLIB, "PyGObject/GLib Unix signal support is unavailable")
class IntegrationTests(unittest.TestCase):
    def run_json(self, *args):
        process = subprocess.run([sys.executable, str(SCRIPT), "--json", *args],
                                 capture_output=True, text=True, timeout=10)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(process.stderr, "")
        records = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual(records[-1]["type"], "summary")
        return records

    def test_heartbeat_and_oneshot(self):
        records = self.run_json("--interval-ms", "40", "--oneshot-ms", "20", "--count", "4")
        events = records[:-1]
        summary = records[-1]
        self.assertEqual(sum(event["event"] == "heartbeat" for event in events), 4)
        self.assertEqual(sum(event["event"] == "oneshot" for event in events), 1)
        self.assertEqual(summary["reason"], "count")
        self.assertEqual(summary["heartbeat"]["events"], 4)
        self.assertEqual(summary["oneshot"]["events"], 1)
        self.assertTrue(all(event["lateness_ms"] >= 0 for event in events))

    def test_duration_and_summary_only(self):
        records = self.run_json("--interval-ms", "20", "--duration", "0.2",
                                "--no-oneshot", "--summary-only")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["reason"], "duration")
        self.assertGreater(records[0]["heartbeat"]["events"], 0)
        self.assertIsNone(records[0]["oneshot"])

    def test_duration_before_first_event(self):
        records = self.run_json("--interval-ms", "1000", "--duration", "0.06",
                                "--oneshot-ms", "2000")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["heartbeat"]["events"], 0)
        self.assertEqual(records[0]["oneshot"]["events"], 0)
        self.assertIsNone(records[0]["heartbeat"]["timer_error_ms"]["mean"])

    def test_graceful_signals(self):
        for sig, reason, code in ((signal.SIGINT, "sigint", 130),
                                  (signal.SIGTERM, "sigterm", 143)):
            with self.subTest(signal=sig):
                process = subprocess.Popen(
                    [sys.executable, str(SCRIPT), "--json", "--interval-ms", "30",
                     "--no-oneshot"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
                )
                try:
                    ready, _, _ = select.select([process.stdout], [], [], 5)
                    self.assertTrue(ready, "timeout waiting for first timer event")
                    first = json.loads(process.stdout.readline())
                    self.assertEqual(first["event"], "heartbeat")
                    process.send_signal(sig)
                    out, err = process.communicate(timeout=5)
                    self.assertEqual(process.returncode, code, err)
                    self.assertEqual(err, "")
                    summary = json.loads(out.splitlines()[-1])
                    self.assertEqual(summary["reason"], reason)
                    self.assertGreaterEqual(summary["heartbeat"]["events"], 1)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate()


if __name__ == "__main__":
    unittest.main()
