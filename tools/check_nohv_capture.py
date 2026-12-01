#!/usr/bin/env python3
"""Validate the existing CSV layout for a no-HV bench-aperture capture.

Expected files per frame: frame_NNN_CH1.csv .. frame_NNN_CH4.csv
Expected header: t_s,volts,code
This checks structure and numeric integrity only; it does not qualify hardware.
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path

CHANNELS = ("CH1", "CH2", "CH3", "CH4")
HEADER = ("t_s", "volts", "code")
FRAME_RE = re.compile(r"^frame_(\d{3})_(CH[1-4])\.csv$")


def fail(errors: list[str], message: str) -> None:
    errors.append(message)


def check_capture(root: Path) -> int:
    errors: list[str] = []
    files = sorted(root.glob("frame_*_CH[1-4].csv"))
    if not files:
        fail(errors, "no frame_NNN_CH[1-4].csv files found")

    frames: dict[str, set[str]] = {}
    for path in files:
        match = FRAME_RE.match(path.name)
        if not match:
            fail(errors, f"invalid filename: {path.name}")
            continue
        frame, channel = match.groups()
        frames.setdefault(frame, set()).add(channel)

        try:
            with path.open("r", encoding="utf-8", newline="") as stream:
                reader = csv.reader(stream)
                header = tuple(next(reader))
                if header != HEADER:
                    fail(errors, f"{path.name}: header {header!r}, expected {HEADER!r}")
                    continue
                count = 0
                previous_t = None
                for line_no, row in enumerate(reader, start=2):
                    if len(row) != 3:
                        fail(errors, f"{path.name}:{line_no}: expected 3 columns")
                        continue
                    try:
                        t_s = float(row[0])
                        float(row[1])
                        int(row[2])
                    except ValueError:
                        fail(errors, f"{path.name}:{line_no}: non-numeric value")
                        continue
                    if previous_t is not None and t_s <= previous_t:
                        fail(errors, f"{path.name}:{line_no}: time is not strictly increasing")
                    previous_t = t_s
                    count += 1
                if count == 0:
                    fail(errors, f"{path.name}: no data rows")
        except (OSError, StopIteration, UnicodeError) as exc:
            fail(errors, f"{path.name}: cannot read CSV ({exc})")

    for frame, channels in sorted(frames.items()):
        missing = sorted(set(CHANNELS) - channels)
        if missing:
            fail(errors, f"frame_{frame}: missing channels {','.join(missing)}")
        counts = {}
        for channel in CHANNELS:
            path = root / f"frame_{frame}_{channel}.csv"
            if path.exists():
                try:
                    with path.open("r", encoding="utf-8", newline="") as stream:
                        counts[channel] = max(0, sum(1 for _ in csv.reader(stream)) - 1)
                except OSError:
                    pass
        if len(set(counts.values())) > 1:
            fail(errors, f"frame_{frame}: channel row counts differ: {counts}")

    if errors:
        print(f"ERROR: {root}")
        for error in errors:
            print(f"- {error}")
        return 1

    print(f"OK: {root} ({len(frames)} frame(s), {len(files)} channel file(s))")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_dir", type=Path, nargs="+")
    args = parser.parse_args(argv)
    results = [check_capture(path) for path in args.capture_dir]
    return 0 if all(result == 0 for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
