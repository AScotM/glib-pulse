#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""GLib Pulse — a lightweight GLib main-loop timer diagnostic."""

import argparse
import datetime
import json
import math
import os
import signal
import sys
from dataclasses import dataclass

VERSION = "1.0.0"
MAX_TIMEOUT_MS = 2 ** 32 - 1


def positive_ms(value):
    """Validate an interval accepted by GLib's unsigned timeout API."""
    try:
        milliseconds = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an integer in milliseconds") from exc
    if not 1 <= milliseconds <= MAX_TIMEOUT_MS:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_TIMEOUT_MS}")
    return milliseconds


def nonnegative_int(value):
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a nonnegative integer") from exc
    if number < 0:
        raise argparse.ArgumentTypeError("must be nonnegative")
    return number


def positive_float(value):
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a positive number") from exc
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be finite and greater than zero")
    return number


def duration_seconds(value):
    seconds = positive_float(value)
    if seconds > MAX_TIMEOUT_MS / 1000:
        raise argparse.ArgumentTypeError("duration exceeds the GLib timeout limit")
    return seconds


def build_parser():
    parser = argparse.ArgumentParser(
        prog="glib-pulse",
        description="Measure GLib main-loop timer dispatch latency and interval jitter.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--interval-ms", type=positive_ms, default=1000,
                        help="heartbeat interval in milliseconds (default: 1000)")
    parser.add_argument("--oneshot-ms", type=positive_ms, default=5000,
                        help="one-shot timer delay in milliseconds (default: 5000)")
    parser.add_argument("--no-oneshot", action="store_true", help="disable the one-shot timer")
    parser.add_argument("--count", type=nonnegative_int, default=0,
                        help="stop after N heartbeats (0: unlimited)")
    parser.add_argument("--duration", type=duration_seconds,
                        help="maximum run duration in seconds; fractions allowed")
    parser.add_argument("--warn-ms", type=positive_float, default=10.0,
                        help="flag dispatch lateness at or above this threshold (default: 10)")
    parser.add_argument("--json", action="store_true", help="emit newline-delimited JSON")
    parser.add_argument("--summary-only", action="store_true",
                        help="suppress individual events and print only the final summary")
    return parser


def timestamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


def rounded(value):
    return round(value, 3) if value is not None else None


@dataclass
class OnlineStats:
    """Fixed-memory running statistics, using Welford's algorithm."""
    count: int = 0
    mean: float = 0.0
    m2: float = 0.0
    minimum: float = math.inf
    maximum: float = -math.inf

    def add(self, value):
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        self.m2 += delta * (value - self.mean)
        self.minimum = min(self.minimum, value)
        self.maximum = max(self.maximum, value)

    def report(self):
        if not self.count:
            return dict(count=0, min=None, max=None, mean=None, stddev=None)
        return {
            "count": self.count,
            "min": rounded(self.minimum),
            "max": rounded(self.maximum),
            "mean": rounded(self.mean),
            "stddev": rounded(math.sqrt(max(0.0, self.m2 / self.count))),
        }


class TimerStats:
    """Measure dispatch timing relative to the preceding timer reference."""

    def __init__(self, interval_ms, warn_ms):
        self.interval_ms = interval_ms
        self.warn_ms = warn_ms
        self.reference_us = None
        self.error = OnlineStats()
        self.lateness = OnlineStats()
        self.max_abs_error = 0.0
        self.warning_count = 0

    def arm(self, now_us):
        self.reference_us = now_us

    def observe(self, now_us):
        if self.reference_us is None:
            raise RuntimeError("timer must be armed before observing")
        actual_ms = (now_us - self.reference_us) / 1000
        error_ms = actual_ms - self.interval_ms
        late_ms = max(0.0, error_ms)
        warning = late_ms >= self.warn_ms
        self.error.add(error_ms)
        self.lateness.add(late_ms)
        self.max_abs_error = max(self.max_abs_error, abs(error_ms))
        self.warning_count += int(warning)
        self.reference_us = now_us
        return {
            "sequence": self.error.count,
            "requested_ms": self.interval_ms,
            "actual_ms": rounded(actual_ms),
            "timer_error_ms": rounded(error_ms),
            "lateness_ms": rounded(late_ms),
            "warning": warning,
        }

    def report(self):
        return {
            "events": self.error.count,
            "requested_ms": self.interval_ms,
            "timer_error_ms": self.error.report(),
            "lateness_ms": self.lateness.report(),
            "max_absolute_error_ms": rounded(self.max_abs_error) if self.error.count else None,
            "warnings": self.warning_count,
        }


class Pulse:
    """Own and manage GLib sources for one diagnostic run."""

    def __init__(self, glib, args):
        self.glib = glib
        self.args = args
        self.loop = glib.MainLoop()
        self.source_ids = []
        self.reason = None
        self.start_us = None
        self.stop_us = None
        self.broken_pipe = False
        self.heartbeat = TimerStats(args.interval_ms, args.warn_ms)
        self.oneshot = None if args.no_oneshot else TimerStats(args.oneshot_ms, args.warn_ms)

    def now(self):
        return self.glib.get_monotonic_time()

    def elapsed_ms(self, now_us):
        return rounded((now_us - self.start_us) / 1000)

    def emit(self, record, text):
        try:
            print(json.dumps(record, allow_nan=False, separators=(",", ":"))
                  if self.args.json else text, flush=True)
        except BrokenPipeError:
            self.broken_pipe = True
            self.stop("broken_pipe")

    def stop(self, reason):
        if self.reason is None:
            self.reason = reason
            self.stop_us = self.now()
            self.loop.quit()

    def on_signal(self, reason):
        self.stop(reason)
        return self.glib.SOURCE_REMOVE

    def on_duration(self):
        self.stop("duration")
        return self.glib.SOURCE_REMOVE

    def event(self, name, timer):
        now_us = self.now()
        result = timer.observe(now_us)
        if self.args.summary_only:
            return
        record = {
            "type": "event",
            "event": name,
            "timestamp": timestamp(),
            "elapsed_ms": self.elapsed_ms(now_us),
            **result,
        }
        warning = "  LATE" if result["warning"] else ""
        self.emit(record,
                  f'{record["timestamp"]}  {name:<9} #{result["sequence"]:<6} '
                  f'actual={result["actual_ms"]:9.3f} ms  '
                  f'error={result["timer_error_ms"]:+8.3f} ms  '
                  f'late={result["lateness_ms"]:7.3f} ms{warning}')

    def on_heartbeat(self):
        self.event("heartbeat", self.heartbeat)
        if self.args.count and self.heartbeat.error.count >= self.args.count:
            self.stop("count")
        return self.reason is None

    def on_oneshot(self):
        self.event("oneshot", self.oneshot)
        return self.glib.SOURCE_REMOVE

    def register_timeout(self, interval_ms, callback, timer=None):
        if timer is not None:
            timer.arm(self.now())
        source_id = self.glib.timeout_add(interval_ms, callback)
        if not source_id:
            raise RuntimeError("GLib could not create a timer source")
        self.source_ids.append(source_id)

    def register_signal(self, signum, reason):
        source_id = self.glib.unix_signal_add(
            self.glib.PRIORITY_HIGH, signum, self.on_signal, reason
        )
        if not source_id:
            raise RuntimeError(f"GLib could not register signal {signum}")
        self.source_ids.append(source_id)

    def cleanup(self):
        context = self.loop.get_context()
        # One-shot or termination sources may already have removed themselves.
        for source_id in self.source_ids:
            source = context.find_source_by_id(source_id)
            if source is not None:
                source.destroy()
        self.source_ids.clear()

    def summary(self):
        result = {
            "type": "summary",
            "version": VERSION,
            "reason": self.reason,
            "elapsed_ms": self.elapsed_ms(self.stop_us),
            "warning_threshold_ms": self.args.warn_ms,
            "heartbeat": self.heartbeat.report(),
            "oneshot": self.oneshot.report() if self.oneshot else None,
        }
        lines = [
            "",
            "GLib Pulse summary",
            f'  Stop reason     : {self.reason}',
            f'  Elapsed         : {result["elapsed_ms"] / 1000:.3f} s',
            f'  Warning threshold: {self.args.warn_ms:g} ms',
        ]
        for label in ("heartbeat", "oneshot"):
            timer = result[label]
            if timer is None:
                lines.append(f"  {label.capitalize():<16}: disabled")
                continue
            lines.append(f'  {label.capitalize():<16}: {timer["events"]} event(s), '
                         f'{timer["warnings"]} late warning(s)')
            if timer["events"]:
                err = timer["timer_error_ms"]
                late = timer["lateness_ms"]
                lines.append(f'    Error (ms)    : min={err["min"]:+.3f}  '
                             f'mean={err["mean"]:+.3f}  max={err["max"]:+.3f}')
                lines.append(f'    Jitter (ms)   : stddev={err["stddev"]:.3f}  '
                             f'max abs={timer["max_absolute_error_ms"]:.3f}')
                lines.append(f'    Lateness (ms) : mean={late["mean"]:.3f}  max={late["max"]:.3f}')
        self.emit(result, "\n".join(lines))

    def run(self):
        self.start_us = self.now()
        try:
            self.register_signal(signal.SIGINT, "sigint")
            self.register_signal(signal.SIGTERM, "sigterm")
            self.register_timeout(self.args.interval_ms, self.on_heartbeat, self.heartbeat)
            if self.oneshot is not None:
                self.register_timeout(self.args.oneshot_ms, self.on_oneshot, self.oneshot)
            if self.args.duration is not None:
                self.register_timeout(math.ceil(self.args.duration * 1000), self.on_duration)
            if not self.args.json and not self.args.summary_only:
                one = "disabled" if self.oneshot is None else f"{self.args.oneshot_ms} ms"
                self.emit({}, f"GLib Pulse {VERSION} | heartbeat: {self.args.interval_ms} ms | "
                          f"one-shot: {one}\nPress Ctrl+C to stop.\n")
            if self.reason is None:
                self.loop.run()
        except KeyboardInterrupt:
            self.stop("sigint")
        finally:
            self.cleanup()
        if self.reason is None:
            self.stop("loop_exit")
        if not self.broken_pipe:
            self.summary()
        if self.broken_pipe:
            # Prevent a second BrokenPipeError at interpreter shutdown.
            try:
                fd = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(fd, sys.stdout.fileno())
                finally:
                    os.close(fd)
            except OSError:
                pass
            return 141
        return {"sigint": 130, "sigterm": 143}.get(self.reason, 0)


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        import gi
        gi.require_version("GLib", "2.0")
        from gi.repository import GLib
    except (ImportError, ValueError):
        print("glib-pulse: PyGObject and GLib 2.0 are required. On Fedora: "
              "sudo dnf install python3-gobject", file=sys.stderr)
        return 1
    try:
        return Pulse(GLib, args).run()
    except (RuntimeError, OSError, OverflowError) as exc:
        print(f"glib-pulse: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
