#!/usr/bin/env python3
"""Structural pre-gate for a no-HV bench-aperture capture.

Expected files per frame: frame_NNN_CH1.csv .. frame_NNN_CH4.csv (>= 3 digits)
Expected header: t_s,volts,code
Expected report: capture_report.json with finite frame_dt_s > 0 and one entry
per frame — `sampling_qual.py analyze` takes both the time step and the frame
list from it, so a capture without a matching report is not analysable.

Values must be finite; `code` is the raw 12-bit ADC code (0..4095, RM0440).
This checks the files, their format and numeric integrity only; it does not
qualify hardware.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from pathlib import Path

CHANNELS = ("CH1", "CH2", "CH3", "CH4")
HEADER = ("t_s", "volts", "code")
FRAME_RE = re.compile(r"^frame_(\d{3,})_(CH[1-4])\.csv$")
CODE_MIN, CODE_MAX = 0, 4095          # 12-bit ADC data register
DT_REL_TOL = 1e-3                     # CSV time step vs capture_report frame_dt_s


def fail(errors: list[str], message: str) -> None:
    errors.append(message)


def _finite(value: str) -> float | None:
    """float() with a finiteness gate: NaN/inf are not data."""
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _check_report(root: Path, frames: dict[str, dict[str, int]],
                  steps: dict[tuple[str, str], float],
                  errors: list[str]) -> None:
    """capture_report.json: frame_dt_s and the frame list are analyze inputs."""
    path = root / "capture_report.json"
    if not path.exists():
        fail(errors, "capture_report.json missing: analyze needs frame_dt_s "
                     "and the frame list from it")
        return
    try:
        with path.open("r", encoding="utf-8") as stream:
            report = json.load(stream)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        fail(errors, f"capture_report.json: cannot parse ({exc})")
        return
    if not isinstance(report, dict):
        fail(errors, "capture_report.json: top level is not an object")
        return

    dt = report.get("frame_dt_s")
    if not isinstance(dt, (int, float)) or isinstance(dt, bool):
        fail(errors, f"capture_report.json: frame_dt_s missing or not a number "
                     f"({dt!r})")
        dt = None
    elif not math.isfinite(dt) or dt <= 0.0:
        fail(errors, f"capture_report.json: frame_dt_s={dt!r} is not finite > 0")
        dt = None

    entries = report.get("frames")
    if not isinstance(entries, list) or not entries:
        fail(errors, "capture_report.json: 'frames' missing or empty")
        entries = []
    index_tag: dict[int, str] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("index"), int):
            fail(errors, f"capture_report.json: frame entry without integer "
                         f"index ({entry!r})")
            continue
        index_tag[entry["index"]] = f"{entry['index']:03d}"

    for frame in sorted(frames):
        if entries and int(frame) not in index_tag:
            fail(errors, f"frame_{frame}: not listed in capture_report.json")
    for index, tag in sorted(index_tag.items()):
        if tag not in frames:
            fail(errors, f"capture_report.json: frame {index} has no CSV files")

    if dt is None:
        return
    for (frame, channel), step in sorted(steps.items()):
        if abs(step - dt) > DT_REL_TOL * dt:
            fail(errors, f"frame_{frame}_{channel}: time step {step:.6g} s "
                         f"differs from capture_report frame_dt_s {dt:.6g} s")


def check_capture(root: Path) -> int:
    errors: list[str] = []
    files = sorted(root.glob("frame_*_CH[1-4].csv"))
    if not files:
        fail(errors, "no frame_NNN_CH[1-4].csv files found")

    frames: dict[str, dict[str, int]] = {}
    steps: dict[tuple[str, str], float] = {}
    for path in files:
        match = FRAME_RE.match(path.name)
        if not match:
            fail(errors, f"invalid filename: {path.name}")
            continue
        frame, channel = match.groups()
        rows = frames.setdefault(frame, {})

        try:
            with path.open("r", encoding="utf-8", newline="") as stream:
                reader = csv.reader(stream)
                header = tuple(next(reader))
                if header != HEADER:
                    fail(errors, f"{path.name}: header {header!r}, "
                                 f"expected {HEADER!r}")
                    continue
                count = 0
                previous_t = None
                for line_no, row in enumerate(reader, start=2):
                    if len(row) != 3:
                        fail(errors, f"{path.name}:{line_no}: expected 3 columns")
                        continue
                    t_s = _finite(row[0])
                    volts = _finite(row[1])
                    try:
                        code = int(row[2])
                    except ValueError:
                        code = None
                    if t_s is None:
                        fail(errors, f"{path.name}:{line_no}: time is not a "
                                     f"finite number ({row[0]!r})")
                        continue
                    if volts is None:
                        fail(errors, f"{path.name}:{line_no}: volts is not a "
                                     f"finite number ({row[1]!r})")
                        continue
                    if code is None:
                        fail(errors, f"{path.name}:{line_no}: code is not an "
                                     f"integer ({row[2]!r})")
                        continue
                    if not CODE_MIN <= code <= CODE_MAX:
                        fail(errors, f"{path.name}:{line_no}: code {code} outside "
                                     f"12-bit range {CODE_MIN}..{CODE_MAX}")
                        continue
                    if previous_t is not None and t_s <= previous_t:
                        fail(errors, f"{path.name}:{line_no}: time is not strictly "
                                     f"increasing")
                    if count == 1:
                        steps[(frame, channel)] = t_s - previous_t
                    previous_t = t_s
                    count += 1
                if count == 0:
                    # Строки были, но ни одна не принята — причина уже в errors.
                    if not any(message.startswith(path.name) for message in errors):
                        fail(errors, f"{path.name}: no data rows")
                rows[channel] = count
        except (OSError, StopIteration, UnicodeError) as exc:
            fail(errors, f"{path.name}: cannot read CSV ({exc})")

    for frame in sorted(frames):
        counts = frames[frame]
        missing = sorted(set(CHANNELS) - set(counts))
        if missing:
            fail(errors, f"frame_{frame}: missing channels {','.join(missing)}")
        if len(set(counts.values())) > 1:
            fail(errors, f"frame_{frame}: channel row counts differ: {counts}")

    _check_report(root, frames, steps, errors)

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
