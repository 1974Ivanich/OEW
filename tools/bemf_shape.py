#!/usr/bin/env python3
"""Offline BEMF shape analysis for scope CSV captures (motor_params.md §6)."""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import numpy as np

HEADER = ("t_s", "volts", "code")
FRAME_RE = re.compile(r"^frame_(\d{3,})_(CH[1-4])\.csv$")
METRICS = ("emf_frequency", "omega_e", "E1_peak", "h3_pct",
           "h5_pct", "h7_pct", "emf_flat_deg", "fund_rms_frac",
           "psi_f", "half_wave_asym_pct", "residual_rms")


class InputError(ValueError):
    pass


class FrameError(ValueError):
    pass


def _load_csv(path: Path) -> tuple[np.ndarray, np.ndarray]:
    try:
        with path.open("r", encoding="utf-8", newline="") as stream:
            reader = csv.reader(stream)
            if tuple(next(reader)) != HEADER:
                raise InputError(f"{path.name}: expected header {','.join(HEADER)}")
            rows = []
            for line, row in enumerate(reader, start=2):
                if not row:
                    continue
                if len(row) != 3:
                    raise InputError(f"{path.name}:{line}: expected 3 columns")
                try:
                    t_s, volts = float(row[0]), float(row[1])
                    int(row[2])
                except ValueError as exc:
                    raise InputError(f"{path.name}:{line}: invalid CSV value") from exc
                if not math.isfinite(t_s) or not math.isfinite(volts):
                    raise InputError(f"{path.name}:{line}: non-finite time or volts")
                rows.append((t_s, volts))
    except (OSError, StopIteration, UnicodeError) as exc:
        raise InputError(f"{path.name}: cannot read CSV ({exc})") from exc
    if len(rows) < 4:
        raise InputError(f"{path.name}: fewer than 4 data samples")
    values = np.asarray(rows, dtype=float)
    if np.any(np.diff(values[:, 0]) <= 0):
        raise InputError(f"{path.name}: time must be strictly increasing")
    return values[:, 0], values[:, 1]


def _zero_crossings(t: np.ndarray, y: np.ndarray, hysteresis: float
                    ) -> list[tuple[float, str]]:
    events: list[tuple[float, str]] = []
    armed_rise = bool(y[0] <= -hysteresis)
    armed_fall = bool(y[0] >= hysteresis)
    neg_start = 0 if armed_rise else None
    pos_start = 0 if armed_fall else None
    for i in range(1, len(y)):
        if y[i] <= -hysteresis:
            armed_rise, neg_start = True, i
        if y[i] >= hysteresis:
            armed_fall, pos_start = True, i
        if armed_rise and y[i] >= hysteresis and neg_start is not None:
            j = next((j for j in range(neg_start, i)
                      if y[j] <= 0.0 < y[j + 1]), None)
            if j is not None:
                frac = -y[j] / (y[j + 1] - y[j])
                events.append((float(t[j] + frac * (t[j + 1] - t[j])), "rising"))
            armed_rise, neg_start = False, None
        if armed_fall and y[i] <= -hysteresis and pos_start is not None:
            j = next((j for j in range(pos_start, i)
                      if y[j] >= 0.0 > y[j + 1]), None)
            if j is not None:
                frac = y[j] / (y[j] - y[j + 1])
                events.append((float(t[j] + frac * (t[j + 1] - t[j])), "falling"))
            armed_fall, pos_start = False, None
    events.sort()
    return events


def _harmonic(t: np.ndarray, y: np.ndarray, frequency: float, order: int
              ) -> tuple[float, float, float]:
    phase = 2.0 * math.pi * order * frequency * (t - t[0])
    scale = 2.0 / len(y)
    cosine = float(scale * np.sum(y * np.cos(phase)))
    sine = float(scale * np.sum(y * np.sin(phase)))
    return math.hypot(cosine, sine), cosine, sine


def analyze_frame(t: np.ndarray, volts: np.ndarray, no_emf_floor_v: float = 0.05
                  ) -> dict[str, Any]:
    if len(t) != len(volts) or len(t) < 4:
        raise FrameError("fewer than 4 data samples")
    y = volts - float(np.mean(volts))
    peak = float(np.max(np.abs(y)))
    if not math.isfinite(peak) or peak <= 0.0:
        raise FrameError("no measurable signal")
    events = _zero_crossings(t, y, 0.1 * peak)
    rises = np.asarray([at for at, kind in events if kind == "rising"])
    if len(rises) < 11:
        raise FrameError("fewer than 10 periods")
    start, end = float(rises[0]), float(rises[-1])
    n_periods = len(rises) - 1
    window = (t >= start) & (t <= end)
    tw, yw = t[window], y[window]
    if len(tw) < 4 or end <= start:
        raise FrameError("fewer than 10 periods")
    frequency = n_periods / (end - start)
    omega = 2.0 * math.pi * frequency

    coefficients = [_harmonic(tw, yw, frequency, k) for k in range(1, 8)]
    e1 = coefficients[0][0]
    rms = float(np.sqrt(np.mean(yw * yw)))
    reconstruction = np.zeros_like(yw)
    for k, (_magnitude, cosine, sine) in enumerate(coefficients, start=1):
        phase = 2.0 * math.pi * k * frequency * (tw - tw[0])
        reconstruction += cosine * np.cos(phase) + sine * np.sin(phase)
    residual_rms = float(np.sqrt(np.mean((yw - reconstruction) ** 2)))

    half_flat = []
    zero_times = [at for at, _kind in events if start <= at <= end]
    for left, right in zip(zero_times, zero_times[1:]):
        inside = (t > left) & (t < right)
        points = np.concatenate(([left], t[inside], [right]))
        segment = np.interp(points, t, y)
        if len(segment) < 3:
            continue
        half_peak = float(np.max(np.abs(segment)))
        if half_peak <= 0.0:
            continue
        threshold = 0.95 * half_peak
        above_s = 0.0
        for ta, tb, va, vb in zip(points, points[1:], segment, segment[1:]):
            dt = float(tb - ta)
            aa, ab = abs(float(va)), abs(float(vb))
            if aa >= threshold and ab >= threshold:
                above_s += dt
            elif aa >= threshold > ab:
                above_s += dt * (aa - threshold) / (aa - ab)
            elif ab >= threshold > aa:
                above_s += dt * (ab - threshold) / (ab - aa)
        half_flat.append(180.0 * above_s / (right - left))
    if not half_flat:
        raise FrameError("could not measure half-period flatness")
    flat_deg = float(round(float(np.median(half_flat)), 10))
    positive_peaks, negative_peaks = [], []
    for left, right in zip(zero_times, zero_times[1:]):
        half = (tw >= left) & (tw <= right)
        segment = yw[half]
        if len(segment) == 0:
            continue
        if float(np.mean(segment)) >= 0.0:
            positive_peaks.append(float(np.max(segment)))
        else:
            negative_peaks.append(float(abs(np.min(segment))))
    p_peak = float(np.mean(positive_peaks)) if positive_peaks else math.nan
    n_peak = float(np.mean(negative_peaks)) if negative_peaks else math.nan
    mean_peak = (p_peak + n_peak) / 2.0
    asym = (abs(p_peak - n_peak) / mean_peak * 100.0
            if mean_peak > 0.0 else math.nan)
    fund_rms_frac = (e1 / math.sqrt(2.0) / rms) if rms > 0.0 else math.nan

    if e1 < 5.0 * residual_rms or e1 < no_emf_floor_v:
        verdict = "NO_EMF"
    elif flat_deg >= 100.0:
        verdict = "TRAPEZOID_BLDC"
    elif fund_rms_frac >= 0.95 and flat_deg < 100.0:
        verdict = "SINUSOID_PMSM"
    else:
        verdict = "INTERMEDIATE"
    return {
        "n_periods": int(n_periods),
        "emf_frequency": float(frequency),
        "omega_e": float(omega),
        "E1_peak": float(e1),
        "h3_pct": float(coefficients[2][0] / e1 * 100.0) if e1 else math.nan,
        "h5_pct": float(coefficients[4][0] / e1 * 100.0) if e1 else math.nan,
        "h7_pct": float(coefficients[6][0] / e1 * 100.0) if e1 else math.nan,
        "emf_flat_deg": flat_deg,
        "fund_rms_frac": float(fund_rms_frac),
        "psi_f": float(e1 / omega),
        "half_wave_asym_pct": float(asym),
        "residual_rms": residual_rms,
        "verdict": verdict,
    }


def analyze_capture(capture_dir: Path, channel: str, frames: str = "all",
                    no_emf_floor_v: float = 0.05) -> dict[str, Any]:
    if channel not in {"CH1", "CH2", "CH3", "CH4"}:
        raise InputError(f"invalid channel: {channel}")
    if not math.isfinite(no_emf_floor_v) or no_emf_floor_v < 0.0:
        raise InputError("--no-emf-floor-v must be finite and non-negative")
    if not capture_dir.is_dir():
        raise InputError(f"capture directory does not exist: {capture_dir}")
    paths = {}
    for path in capture_dir.glob(f"frame_*_{channel}.csv"):
        match = FRAME_RE.match(path.name)
        if match:
            paths[int(match.group(1))] = path
    if not paths:
        raise InputError(f"no frame_NNN_{channel}.csv files in {capture_dir}")
    if frames == "all":
        selected = sorted(paths)
    else:
        try:
            selected = [int(item) for item in frames.split(",")]
        except ValueError as exc:
            raise InputError("--frames must be 'all' or comma-separated indexes") from exc
        if not selected or len(set(selected)) != len(selected):
            raise InputError("--frames list must be non-empty and unique")
        missing = sorted(set(selected) - paths.keys())
        if missing:
            raise InputError(f"requested frame indexes missing: {missing}")

    rows = []
    for index in selected:
        t, volts = _load_csv(paths[index])
        try:
            stats = analyze_frame(t, volts, no_emf_floor_v)
            rows.append({"frame": index, **stats})
        except FrameError as exc:
            rows.append({"frame": index, "error": str(exc)})
    valid = [row for row in rows if "error" not in row]
    if not valid:
        raise InputError("no valid frames (all frames failed analysis)")
    aggregate = {key: float(np.median([row[key] for row in valid]))
                 for key in METRICS}
    verdicts = {row["verdict"] for row in valid}
    verdict = next(iter(verdicts)) if len(verdicts) == 1 else "INCONSISTENT"
    aggregate["verdict"] = verdict
    return {"channel": channel, "frames": rows,
            "valid_frames": len(valid), "aggregate": aggregate,
            "verdict": verdict}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    analyze = sub.add_parser("analyze", help="analyze BEMF scope CSV frames")
    analyze.add_argument("capture_dir", type=Path)
    analyze.add_argument("--channel", required=True)
    analyze.add_argument("--frames", default="all")
    analyze.add_argument("--out", type=Path)
    analyze.add_argument("--no-emf-floor-v", type=float, default=0.05)
    args = parser.parse_args(argv)
    try:
        result = analyze_capture(args.capture_dir, args.channel, args.frames,
                                 args.no_emf_floor_v)
    except (InputError, OSError) as exc:
        print(f"input error: {exc}", file=sys.stderr)
        return 2
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=2, allow_nan=True) + "\n",
                            encoding="utf-8")
    print("channel frame verdict E1_peak_V flat_deg h5_pct h7_pct psi_f_Wb")
    for frame in result["frames"]:
        if "error" in frame:
            print(f"{args.channel} {frame['frame']} FRAME_ERROR {frame['error']}")
            continue
        print(f"{args.channel} {frame['frame']} {frame['verdict']} "
              f"{frame['E1_peak']:.6g} {frame['emf_flat_deg']:.3f} "
              f"{frame['h5_pct']:.4f} {frame['h7_pct']:.4f} "
              f"{frame['psi_f']:.6g}")
    aggregate = result["aggregate"]
    print(f"aggregate {aggregate['verdict']} E1_peak={aggregate['E1_peak']:.6g} V "
          f"flat={aggregate['emf_flat_deg']:.3f}° "
          f"h5={aggregate['h5_pct']:.4f}% h7={aggregate['h7_pct']:.4f}% "
          f"psi_f={aggregate['psi_f']:.6g} Wb")
    return 0


if __name__ == "__main__":
    sys.exit(main())
