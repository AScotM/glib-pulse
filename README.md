# glib-pulse

A lightweight Linux CLI tool for measuring GLib main-loop timer dispatch latency and interval jitter.

Originally developed as PY-GO, a short Python demonstration of GLib heartbeat and one-shot callbacks, glib-pulse turns that concept into a configurable diagnostic tool.

## Features

- Periodic heartbeat and optional one-shot timer.
- Configurable intervals, sample count and run duration.
- Monotonic-clock timing, signed timer error, nonnegative lateness and jitter.
- Running minimum, maximum, mean, standard deviation and late-event counts.
- Configurable lateness warning threshold.
- Human-readable terminal output or newline-delimited JSON.
- Graceful SIGINT/SIGTERM handling with a final summary.
- Constant-memory online statistics, with no background threads, root privileges or network access.

## Requirements

- Python 3.9 or newer.
- PyGObject and GLib 2.0 with Unix signal support.

On Fedora:

```bash
sudo dnf install python3-gobject
```

Use the system Python interpreter if PyGObject has been installed through the distribution's package manager.

## Usage

```bash
python3 main.py
```

By default, the tool runs until interrupted, with a 1-second heartbeat, one-shot event after 5 seconds and a 10-ms lateness warning threshold.

Collect 30 samples at 100-ms intervals:

```bash
python3 main.py --interval-ms 100 --count 30
```

Collect a 10-second summary without the one-shot timer:

```bash
python3 main.py --interval-ms 50 --duration 10 --no-oneshot --summary-only
```

Export machine-readable JSON Lines:

```bash
python3 main.py --interval-ms 100 --count 20 --json > pulse.jsonl
```

Collect a single JSON summary:

```bash
python3 main.py --interval-ms 25 --duration 5 --json --summary-only
```

Use a custom late-dispatch threshold:

```bash
python3 main.py --interval-ms 100 --warn-ms 2
```

Install as a user-local command (optional):

```bash
mkdir -p ~/.local/bin
install -m 755 main.py ~/.local/bin/glib-pulse
glib-pulse --version
```

Ensure that `~/.local/bin` is on your PATH.

## Options

| Option | Meaning | Default |
| --- | --- | --- |
| `--interval-ms N` | Heartbeat interval in milliseconds | 1000 |
| `--oneshot-ms N` | One-shot timer delay in milliseconds | 5000 |
| `--no-oneshot` | Disable the one-shot timer | off |
| `--count N` | Stop after N heartbeats; 0 means unlimited | 0 |
| `--duration S` | Stop after approximately S seconds (fractional values supported) | unlimited |
| `--warn-ms N` | Mark lateness at or above N milliseconds | 10 |
| `--json` | Emit one JSON object per line | off |
| `--summary-only` | Print just the final summary | off |
| `--version` | Print the version | |
| `--help` | Show command-line help | |

When both count and duration are specified, the first observed termination condition stops the loop. The one-shot event may not fire if the run finishes first.

## Understanding the measurements

For each registered timer, the tool uses GLib's monotonic clock in microseconds at initial registration and on callback entry. All reported timing values are in milliseconds.

- **Actual**: time from registration to the first callback, or time between subsequent heartbeat callbacks.
- **Timer error**: actual interval minus the requested interval. Small negative values can arise from timer scheduling and measurement granularity.
- **Lateness**: the nonnegative part of timer error, i.e. `max(0, timer_error)`.
- **Jitter**: population standard deviation of the signed timer errors. The summary also shows maximum absolute error.
- **Warnings**: count of timer events whose nonnegative lateness is at or above the warning threshold.

The one-shot timer has independent statistics. Its one sample has a zero standard deviation; that is not evidence of stable timing across repeated trials.

The measurement is relative to each preceding callback, not an absolute periodic schedule. GLib timeout sources do not replay missed ticks. The tool measures its own actual callback dispatch intervals within its GLib process; it does not instrument other processes or measure kernel scheduling latency in isolation. Terminal printing, system load and timer scheduling can affect observations. A duration limit is itself a GLib timer and can be dispatched late.

## JSON output

With `--json`, standard output contains newline-delimited JSON. Each event includes:

- `type`, `event`, `timestamp`, `elapsed_ms`, `sequence`
- `requested_ms`, `actual_ms`, `timer_error_ms`, `lateness_ms`, `warning`

The last record has `type: "summary"` and contains the stop reason, elapsed time, warning threshold, and the heartbeat/one-shot statistics. Statistics with no samples have null numeric values. A disabled one-shot timer is represented as null.

Timestamps are in UTC for log correlation; the elapsed and interval measurements use the monotonic clock and do not depend on wall-clock changes.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Normal completion (sample count, duration or event-loop exit) |
| 1 | Dependency or runtime error |
| 2 | Invalid command-line arguments |
| 130 | Interrupted by SIGINT (Ctrl+C) |
| 141 | Standard output pipe closed |
| 143 | Stopped by SIGTERM |

A caught SIGINT/SIGTERM still produces the final summary before exiting.

## Tests

```bash
python3 -m unittest -v
```

The dependency-free unit tests check timer statistics and CLI argument validation. Integration tests exercise actual GLib timers, duration limits, JSON output and both termination signals; they are skipped if PyGObject's GLib Unix signal support is unavailable.

## License

GNU General Public License, version 3 or later (GPL-3.0-or-later). See LICENSE.
