"""Offline End-of-Line (EOL) bench QA tool for OEW on PC-3.

Evaluates:
  - High-rate sensor health (ACS712 / shunt zero-drift, noise RMS, stuck channel,
    saturation, Ires imbalance, VBUS ripple) from @SCOPE:CSV logs.
  - Regime, encoder, observer, and fault/stale health from @FOC: logs.
  - Optional comparison against a golden reference baseline JSON.

Exit codes (strict ERROR != PASS):
  0 = PASS
  1 = FAIL
  2 = ERROR (invalid/empty/unparseable input)

Pure Python standard library only.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.ei_telemetry_export import (
    TelemetryDataset,
    _parse_foc_line,
    parse_scope_csv_lines,
)


@dataclass(frozen=True)
class EolThresholds:
    # Scope (@SCOPE:CSV) sensor health
    idle_duty_max: float = 5.0
    max_zero_drift_ma: float = 150.0
    max_noise_rms_ma: float = 250.0
    active_i_ma: float = 250.0
    min_active_std_ma: float = 2.0
    max_ires_rms_ma: float = 400.0
    imax_ma: float = 20000.0
    max_sat_frac: float = 0.20
    min_active_vbus_mv: float = 1000.0
    max_vbus_ripple: float = 0.15

    # FOC (@FOC:) regime & encoder health
    max_stale_frac: float = 0.05
    active_iq_ma: float = 250.0
    active_vq_q15: float = 1500.0
    min_active_spd_rpm: float = 20.0
    max_spd_jump_rpm: float = 1500.0
    min_obs_spd_rpm: float = 100.0
    min_obs_valid_frac: float = 0.80

    # Baseline comparison tolerances
    baseline_rel_tol: float = 0.15
    baseline_vbus_rel_tol: float = 0.05
    baseline_abs_floor: float = 25.0


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    measured: float
    limit: str
    detail: str


@dataclass(frozen=True)
class EolReport:
    verdict: str  # "PASS", "FAIL", "ERROR"
    checks: tuple[CheckResult, ...]
    scope_metrics: dict[str, float]
    foc_metrics: dict[str, float]

    def to_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "checks": [asdict(c) for c in self.checks],
            "scope_metrics": self.scope_metrics,
            "foc_metrics": self.foc_metrics,
        }


def _rms(values: Sequence[float]) -> float:
    return math.sqrt(sum(v * v for v in values) / len(values))


def _pstdev(values: Sequence[float]) -> float:
    return float(statistics.pstdev(values)) if len(values) > 1 else 0.0


def extract_scope_metrics(ds: TelemetryDataset) -> dict[str, float]:
    if ds.source_kind != "scope":
        raise ValueError("expected scope dataset")
    i1 = [row[0] for row in ds.values]
    i2 = [row[1] for row in ds.values]
    ires = [row[2] for row in ds.values]
    vbus = [row[3] for row in ds.values]
    duty = [row[4] for row in ds.values]

    vbus_mean = float(statistics.mean(vbus))
    vbus_ripple = ((max(vbus) - min(vbus)) / vbus_mean) if vbus_mean > 0.0 else 0.0

    return {
        "samples": float(len(ds.values)),
        "interval_ms": ds.interval_ms,
        "i1_mean_ma": float(statistics.mean(i1)),
        "i2_mean_ma": float(statistics.mean(i2)),
        "i1_std_ma": _pstdev(i1),
        "i2_std_ma": _pstdev(i2),
        "i1_rms_ma": _rms(i1),
        "i2_rms_ma": _rms(i2),
        "i1_max_abs_ma": max(abs(v) for v in i1),
        "i2_max_abs_ma": max(abs(v) for v in i2),
        "ires_rms_ma": _rms(ires),
        "vbus_mean_mv": vbus_mean,
        "vbus_ripple_rel": vbus_ripple,
        "duty_mean_abs": float(statistics.mean(abs(v) for v in duty)),
    }


def parse_foc_raw_records(lines: Iterable[str]) -> list[dict[str, float]]:
    records: list[dict[str, float]] = []
    req_keys = ("t", "I1", "I2", "Ires", "Id", "Iq", "VBUS", "STATE", "SPD", "FAULT", "vd", "vq", "obs", "stale")
    for line in lines:
        fields = _parse_foc_line(line)
        if fields is None:
            continue
        rec: dict[str, float] = {}
        for k in req_keys:
            if k not in fields:
                raise ValueError(f"missing @FOC field: {k}")
            val = float(fields[k])
            if not math.isfinite(val):
                raise ValueError(f"non-finite @FOC field: {k}")
            rec[k] = val
        records.append(rec)
    if len(records) < 2:
        raise ValueError("fewer than 2 @FOC frames parsed")
    for i in range(len(records) - 1):
        if records[i + 1]["t"] <= records[i]["t"]:
            raise ValueError("@FOC timestamps must be strictly increasing")
    return records


def extract_foc_metrics(records: Sequence[dict[str, float]]) -> dict[str, float]:
    n = len(records)
    diffs_t = [records[i + 1]["t"] - records[i]["t"] for i in range(n - 1)]
    fault_cnt = sum(1 for r in records if int(r["FAULT"]) != 0)
    stale_cnt = sum(1 for r in records if int(r["stale"]) != 0)

    spd = [r["SPD"] for r in records]
    spd_jumps = [abs(spd[i + 1] - spd[i]) for i in range(n - 1)]
    vbus = [r["VBUS"] for r in records]
    vbus_mean = float(statistics.mean(vbus))
    vbus_ripple = ((max(vbus) - min(vbus)) / vbus_mean) if vbus_mean > 0.0 else 0.0
    iq = [r["Iq"] for r in records]
    id_vals = [r["Id"] for r in records]
    vq = [r["vq"] for r in records]

    obs_candidates = [
        r for r in records if int(r["STATE"]) >= 2 and abs(r["SPD"]) >= 100.0
    ]
    obs_valid_frac = (
        sum(1 for r in obs_candidates if int(r["obs"]) != 0) / len(obs_candidates)
        if obs_candidates
        else 1.0
    )

    return {
        "frames": float(n),
        "interval_ms": float(statistics.median(diffs_t)),
        "fault_frames": float(fault_cnt),
        "stale_frac": stale_cnt / n,
        "vbus_mean_mv": vbus_mean,
        "vbus_ripple_rel": vbus_ripple,
        "spd_mean_rpm": float(statistics.mean(spd)),
        "spd_max_abs_rpm": max(abs(v) for v in spd),
        "spd_max_jump_rpm": max(spd_jumps) if spd_jumps else 0.0,
        "id_mean_ma": float(statistics.mean(id_vals)),
        "iq_mean_ma": float(statistics.mean(iq)),
        "iq_max_abs_ma": max(abs(v) for v in iq),
        "vq_mean_abs_q15": float(statistics.mean(abs(v) for v in vq)),
        "obs_checked_frames": float(len(obs_candidates)),
        "obs_valid_frac": obs_valid_frac,
    }


def _check_scope(
    ds: TelemetryDataset,
    metrics: dict[str, float],
    th: EolThresholds,
) -> list[CheckResult]:
    checks: list[CheckResult] = []

    # 1. Idle zero-offset drift (ACS712 / shunt) when PWM duty is near zero.
    if metrics["duty_mean_abs"] <= th.idle_duty_max:
        for ch in ("i1", "i2"):
            off = abs(metrics[f"{ch}_mean_ma"])
            checks.append(CheckResult(
                name=f"scope.{ch}_zero_drift",
                passed=off <= th.max_zero_drift_ma,
                measured=off,
                limit=f"<= {th.max_zero_drift_ma:.1f} mA",
                detail="idle zero-current offset",
            ))
            noise = metrics[f"{ch}_std_ma"]
            checks.append(CheckResult(
                name=f"scope.{ch}_noise_rms",
                passed=noise <= th.max_noise_rms_ma,
                measured=noise,
                limit=f"<= {th.max_noise_rms_ma:.1f} mA",
                detail="idle channel noise RMS",
            ))

    # 2. Active stuck-channel check on I1/I2 only (never on Ires, which is ~0 when balanced).
    active = max(metrics["i1_max_abs_ma"], metrics["i2_max_abs_ma"]) >= th.active_i_ma
    if active:
        for ch in ("i1", "i2"):
            std_v = metrics[f"{ch}_std_ma"]
            checks.append(CheckResult(
                name=f"scope.{ch}_not_stuck",
                passed=std_v >= th.min_active_std_ma,
                measured=std_v,
                limit=f">= {th.min_active_std_ma:.1f} mA",
                detail="active phase channel variance",
            ))

    # 3. Residual / zero-sequence current imbalance check.
    checks.append(CheckResult(
        name="scope.ires_imbalance",
        passed=metrics["ires_rms_ma"] <= th.max_ires_rms_ma,
        measured=metrics["ires_rms_ma"],
        limit=f"<= {th.max_ires_rms_ma:.1f} mA",
        detail="residual current RMS",
    ))

    # 4. Current sensor saturation check.
    sat_lim = th.imax_ma * 0.95
    sat_cnt = sum(
        1 for row in ds.values if abs(row[0]) >= sat_lim or abs(row[1]) >= sat_lim
    )
    sat_frac = sat_cnt / len(ds.values)
    checks.append(CheckResult(
        name="scope.current_saturation",
        passed=sat_frac <= th.max_sat_frac,
        measured=sat_frac,
        limit=f"<= {th.max_sat_frac:.2f}",
        detail=f"fraction >= 0.95*{th.imax_ma:.0f} mA",
    ))

    # 5. VBUS ripple check — strictly gated on active bus (>= 1000 mV) to avoid no-HV false trips.
    if metrics["vbus_mean_mv"] >= th.min_active_vbus_mv:
        checks.append(CheckResult(
            name="scope.vbus_ripple",
            passed=metrics["vbus_ripple_rel"] <= th.max_vbus_ripple,
            measured=metrics["vbus_ripple_rel"],
            limit=f"<= {th.max_vbus_ripple:.2f}",
            detail="(max-min)/mean on active VBUS",
        ))

    return checks


def _check_foc(metrics: dict[str, float], th: EolThresholds) -> list[CheckResult]:
    checks: list[CheckResult] = [
        CheckResult(
            name="foc.zero_faults",
            passed=metrics["fault_frames"] == 0.0,
            measured=metrics["fault_frames"],
            limit="== 0",
            detail="FAULT != 0 frames",
        ),
        CheckResult(
            name="foc.stale_ratio",
            passed=metrics["stale_frac"] <= th.max_stale_frac,
            measured=metrics["stale_frac"],
            limit=f"<= {th.max_stale_frac:.2f}",
            detail="stale != 0 frame fraction",
        ),
        CheckResult(
            name="foc.encoder_jump",
            passed=metrics["spd_max_jump_rpm"] <= th.max_spd_jump_rpm,
            measured=metrics["spd_max_jump_rpm"],
            limit=f"<= {th.max_spd_jump_rpm:.1f} rpm",
            detail="max frame-to-frame |dSPD|",
        ),
    ]

    commanded = (
        metrics["vq_mean_abs_q15"] >= th.active_vq_q15
        or metrics["iq_max_abs_ma"] >= th.active_iq_ma
    )
    if commanded:
        checks.append(CheckResult(
            name="foc.encoder_responds",
            passed=metrics["spd_max_abs_rpm"] >= th.min_active_spd_rpm,
            measured=metrics["spd_max_abs_rpm"],
            limit=f">= {th.min_active_spd_rpm:.1f} rpm",
            detail="encoder speed under active command",
        ))

    if metrics["obs_checked_frames"] > 0.0:
        checks.append(CheckResult(
            name="foc.observer_valid",
            passed=metrics["obs_valid_frac"] >= th.min_obs_valid_frac,
            measured=metrics["obs_valid_frac"],
            limit=f">= {th.min_obs_valid_frac:.2f}",
            detail="observer valid fraction while running",
        ))

    if metrics["vbus_mean_mv"] >= th.min_active_vbus_mv:
        checks.append(CheckResult(
            name="foc.vbus_ripple",
            passed=metrics["vbus_ripple_rel"] <= th.max_vbus_ripple,
            measured=metrics["vbus_ripple_rel"],
            limit=f"<= {th.max_vbus_ripple:.2f}",
            detail="(max-min)/mean on active VBUS",
        ))

    return checks


def _check_baseline(
    scope_metrics: dict[str, float],
    foc_metrics: dict[str, float],
    baseline: dict,
    th: EolThresholds,
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    comparisons = [
        ("scope", scope_metrics, "i1_rms_ma", th.baseline_rel_tol),
        ("scope", scope_metrics, "i2_rms_ma", th.baseline_rel_tol),
        ("scope", scope_metrics, "vbus_mean_mv", th.baseline_vbus_rel_tol),
        ("foc", foc_metrics, "spd_mean_rpm", th.baseline_rel_tol),
        ("foc", foc_metrics, "iq_mean_ma", th.baseline_rel_tol),
        ("foc", foc_metrics, "vbus_mean_mv", th.baseline_vbus_rel_tol),
    ]
    for section, cur, key, rel_tol in comparisons:
        ref_sec = baseline.get(f"{section}_metrics", {})
        if key not in cur or key not in ref_sec:
            continue
        ref_val = float(ref_sec[key])
        got_val = float(cur[key])
        tol = max(abs(ref_val) * rel_tol, th.baseline_abs_floor)
        diff = abs(got_val - ref_val)
        checks.append(CheckResult(
            name=f"baseline.{section}.{key}",
            passed=diff <= tol,
            measured=got_val,
            limit=f"{ref_val:.2f} +/- {tol:.2f}",
            detail=f"delta={diff:.2f}",
        ))
    return checks


def evaluate_eol(
    *,
    scope_lines: Sequence[str] | None = None,
    foc_lines: Sequence[str] | None = None,
    baseline: dict | None = None,
    thresholds: EolThresholds | None = None,
) -> EolReport:
    th = thresholds or EolThresholds()
    if scope_lines is None and foc_lines is None:
        return EolReport(
            verdict="ERROR",
            checks=(CheckResult("input.present", False, 0.0, ">= 1 log", "no --scope or --foc provided"),),
            scope_metrics={},
            foc_metrics={},
        )

    scope_metrics: dict[str, float] = {}
    foc_metrics: dict[str, float] = {}
    checks: list[CheckResult] = []

    try:
        if scope_lines is not None:
            scope_ds = parse_scope_csv_lines(scope_lines)
            scope_metrics = extract_scope_metrics(scope_ds)
            checks.extend(_check_scope(scope_ds, scope_metrics, th))
        if foc_lines is not None:
            foc_recs = parse_foc_raw_records(foc_lines)
            foc_metrics = extract_foc_metrics(foc_recs)
            checks.extend(_check_foc(foc_metrics, th))
        if baseline is not None:
            checks.extend(_check_baseline(scope_metrics, foc_metrics, baseline, th))
    except (ValueError, KeyError) as exc:
        return EolReport(
            verdict="ERROR",
            checks=(CheckResult("input.parse", False, 0.0, "valid log", str(exc)),),
            scope_metrics=scope_metrics,
            foc_metrics=foc_metrics,
        )

    verdict = "PASS" if checks and all(c.passed for c in checks) else "FAIL"
    return EolReport(
        verdict=verdict,
        checks=tuple(checks),
        scope_metrics=scope_metrics,
        foc_metrics=foc_metrics,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline EOL QA (PASS/FAIL/ERROR) for OEW @SCOPE:CSV and @FOC logs."
    )
    parser.add_argument("--scope", type=Path, default=None, help="Path to @SCOPE:CSV capture")
    parser.add_argument("--foc", type=Path, default=None, help="Path to @FOC: UART log")
    parser.add_argument("--baseline", type=Path, default=None, help="Golden reference baseline JSON")
    parser.add_argument("--write-baseline", type=Path, default=None, help="Save current metrics as baseline JSON (only if PASS)")
    parser.add_argument("--json-out", type=Path, default=None, help="Write full QA report JSON")
    args = parser.parse_args(argv)

    try:
        scope_lines = args.scope.read_text(encoding="utf-8", errors="replace").splitlines() if args.scope else None
        foc_lines = args.foc.read_text(encoding="utf-8", errors="replace").splitlines() if args.foc else None
        baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    report = evaluate_eol(scope_lines=scope_lines, foc_lines=foc_lines, baseline=baseline)

    for c in report.checks:
        tag = "PASS" if c.passed else "FAIL"
        print(f"[{tag}] {c.name}: measured={c.measured:.3f} limit=({c.limit}) -- {c.detail}")
    print(f"VERDICT: {report.verdict}")

    if args.json_out is not None:
        args.json_out.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")

    if args.write_baseline is not None:
        if report.verdict != "PASS":
            print("Refusing to write baseline because verdict != PASS", file=sys.stderr)
            return 1 if report.verdict == "FAIL" else 2
        payload = {
            "scope_metrics": report.scope_metrics,
            "foc_metrics": report.foc_metrics,
        }
        args.write_baseline.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    if report.verdict == "PASS":
        return 0
    if report.verdict == "FAIL":
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
