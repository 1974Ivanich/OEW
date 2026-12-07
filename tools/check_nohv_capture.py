#!/usr/bin/env python3
"""Structural pre-gate for a no-HV bench-aperture capture.

Expected files per frame: frame_NNN_CH1.csv .. frame_NNN_CH4.csv (>= 3 digits)
Expected header: t_s,volts,code
Expected report: capture_report.json with finite frame_dt_s > 0 and one entry
per frame — `sampling_qual.py analyze` takes both the time step and the frame
list from it, so a capture without a matching report is not analysable.

Values must be finite; `code` is the raw 12-bit ADC code (0..4095, RM0440).
Every consecutive time step must equal frame_dt_s: analyze rebuilds the time
axis from that single number, so one uneven interval distorts the whole frame.
Row counts are compared over the data rows as written, so a rejected row is
reported once, by its own line, and never fakes a length mismatch.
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
                  steps: dict[tuple[str, str], tuple[float, float]],
                  dirty: set[tuple[str, str]],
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
    indices: set[int] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("index"), int):
            fail(errors, f"capture_report.json: frame entry without integer "
                         f"index ({entry!r})")
            continue
        indices.add(entry["index"])

    # Тег каталога — десятичное значение, а не текст: frame_0001 == index 1.
    on_disk = {int(frame) for frame in frames}
    for frame in sorted(frames):
        if entries and int(frame) not in indices:
            fail(errors, f"frame_{frame}: not listed in capture_report.json")
    for index in sorted(indices):
        if index not in on_disk:
            fail(errors, f"capture_report.json: frame {index} has no CSV files")

    if dt is None:
        return
    low, high = dt * (1.0 - DT_REL_TOL), dt * (1.0 + DT_REL_TOL)
    for (frame, channel), (step_min, step_max) in sorted(steps.items()):
        if (frame, channel) in dirty:
            # У канала уже есть отбракованная строка: она и объясняет разрыв
            # ряда, второй (шумовой) ошибки на шаг не добавляем.
            continue
        if step_min < low or step_max > high:
            fail(errors, f"frame_{frame}_{channel}: time steps "
                         f"{step_min:.6g}..{step_max:.6g} s do not match "
                         f"capture_report frame_dt_s {dt:.6g} s")


def check_capture(root: Path) -> int:
    errors: list[str] = []
    files = sorted(root.glob("frame_*_CH[1-4].csv"))
    if not files:
        fail(errors, "no frame_NNN_CH[1-4].csv files found")

    frames: dict[str, dict[str, int]] = {}
    steps: dict[tuple[str, str], tuple[float, float]] = {}
    dirty: set[tuple[str, str]] = set()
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
                data_rows = 0          # строки данных как записаны (сверка длин)
                valid_rows = 0         # строки, прошедшие проверки
                row_errors = 0         # отбракованные строки этого канала
                previous_t = None
                for line_no, row in enumerate(reader, start=2):
                    if not row:        # пустая строка — не строка данных
                        continue
                    data_rows += 1
                    if len(row) != 3:
                        fail(errors, f"{path.name}:{line_no}: expected 3 columns")
                        row_errors += 1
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
                        row_errors += 1
                        continue
                    if volts is None:
                        fail(errors, f"{path.name}:{line_no}: volts is not a "
                                     f"finite number ({row[1]!r})")
                        row_errors += 1
                        continue
                    if code is None:
                        fail(errors, f"{path.name}:{line_no}: code is not an "
                                     f"integer ({row[2]!r})")
                        row_errors += 1
                        continue
                    if not CODE_MIN <= code <= CODE_MAX:
                        fail(errors, f"{path.name}:{line_no}: code {code} outside "
                                     f"12-bit range {CODE_MIN}..{CODE_MAX}")
                        row_errors += 1
                        continue
                    if previous_t is not None:
                        step = t_s - previous_t
                        if step <= 0.0:
                            fail(errors, f"{path.name}:{line_no}: time is not "
                                         f"strictly increasing")
                        else:
                            key = (frame, channel)
                            low, high = steps.get(key, (step, step))
                            steps[key] = (min(low, step), max(high, step))
                    previous_t = t_s
                    valid_rows += 1
                if valid_rows == 0:
                    # Строки были, но ни одна не принята — причина уже в errors.
                    if not any(message.startswith(path.name) for message in errors):
                        fail(errors, f"{path.name}: no data rows")
                if row_errors:
                    dirty.add((frame, channel))
                rows[channel] = data_rows
        except (OSError, StopIteration, UnicodeError) as exc:
            fail(errors, f"{path.name}: cannot read CSV ({exc})")

    by_index: dict[int, list[str]] = {}
    for frame in frames:
        by_index.setdefault(int(frame), []).append(frame)
    for index, tags in sorted(by_index.items()):
        if len(tags) > 1:
            joined = ", ".join("frame_" + tag for tag in sorted(tags))
            fail(errors, f"{joined} collapse to one index {index}: "
                         f"duplicate frame tags")

    for frame in sorted(frames):
        counts = frames[frame]
        missing = sorted(set(CHANNELS) - set(counts))
        if missing:
            fail(errors, f"frame_{frame}: missing channels {','.join(missing)}")
        if len(set(counts.values())) > 1:
            fail(errors, f"frame_{frame}: channel row counts differ: {counts}")

    _check_report(root, frames, steps, dirty, errors)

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
