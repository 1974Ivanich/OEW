#!/usr/bin/env python3
"""Offline P0.1a PWM period & '111' window analyzer (docs/RUNCARD_PWM_PHASE_P0_1A.md).

Measures from a Logic Analyzer .sr (srzip) capture or digital CSV:
  - Actual PWM period on HIN_U/V/W (expected 199.8 +/- 0.2 us for ARR=999, f_cnt=10 MHz).
  - Duration and normalized in-period center of the '111' window (HIN_U=HIN_V=HIN_W=1).
  - Period-to-period reproducibility spread (us).
  - Optional dead-time (ns) and zero shoot-through check when LIN_U/V/W are present.
  - Optional §11.3 timer-basis check |t_+/Ts - CCR/ARR| <= eps_d (eps_d = 2 samples / Ts).

Does NOT claim TRGO phase (HIN_U is not a CNT/UEV marker, §2 & §9.3).
Does NOT modify firmware (§9.7).

Exit codes (strict ERROR != CONSISTENT):
  0 = CONSISTENT
  1 = FALSIFIED
  2 = INCONCLUSIVE
  3 = ERROR (unparseable/missing input)

Pure Python standard library only.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.sigrok_lib import SigrokError, SigrokSession


@dataclass(frozen=True)
class P01aConfig:
    expected_period_us: float = 199.8
    period_tol_us: float = 0.2
    min_periods: int = 5
    arr: int = 999
    f_cnt_hz: float = 10_000_000.0
    ccr_u: Optional[int] = None
    ccr_v: Optional[int] = None
    ccr_w: Optional[int] = None
    window_tol_us: float = 1.0
    center_tol_frac: float = 0.02
    max_spread_us: float = 1.0


@dataclass(frozen=True)
class CheckItem:
    name: str
    status: str  # "PASS", "FALSIFIED", "INCONCLUSIVE"
    measured: float
    limit: str
    detail: str


@dataclass(frozen=True)
class P01aReport:
    verdict: str  # "CONSISTENT", "FALSIFIED", "INCONCLUSIVE", "ERROR"
    checks: Tuple[CheckItem, ...]
    metrics: Dict[str, float]
    notes: Tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "checks": [asdict(c) for c in self.checks],
            "metrics": self.metrics,
            "notes": list(self.notes),
        }


def _load_digital_csv(path: Path) -> Tuple[float, Dict[str, List[int]]]:
    """Load digital CSV with header: time_s,<ch1>,<ch2>,... (0/1 values)."""
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        try:
            header = [h.strip() for h in next(reader)]
        except StopIteration as exc:
            raise ValueError("empty CSV") from exc
        if len(header) < 2 or header[0] not in ("t_s", "time_s", "time_us"):
            raise ValueError("CSV first column must be t_s, time_s, or time_us")
        t_scale = 1e-6 if header[0] == "time_us" else 1.0
        ch_names = header[1:]
        cols: Dict[str, List[int]] = {c: [] for c in ch_names}
        times: List[float] = []
        for row in reader:
            if not row:
                continue
            if len(row) != len(header):
                raise ValueError("inconsistent CSV column count")
            t = float(row[0]) * t_scale
            if not math.isfinite(t):
                raise ValueError("non-finite timestamp")
            times.append(t)
            for idx, name in enumerate(ch_names, start=1):
                v = int(row[idx])
                if v not in (0, 1):
                    raise ValueError(f"non-binary sample {v} in column {name}")
                cols[name].append(v)
    if len(times) < 4:
        raise ValueError("fewer than 4 samples in CSV")
    dts = [times[i + 1] - times[i] for i in range(len(times) - 1)]
    if any(dt <= 0.0 for dt in dts):
        raise ValueError("timestamps must be strictly increasing")
    dt_med = statistics.median(dts)
    return 1.0 / dt_med, cols


def _load_sr_channels(path: Path, channel_map: Dict[str, str]) -> Tuple[float, Dict[str, List[int]]]:
    sess = SigrokSession.load(path)
    raw_samples = sess.samples()
    if len(raw_samples) < 4:
        raise ValueError("fewer than 4 samples in .sr capture")
    cols: Dict[str, List[int]] = {}
    for logical, probe in channel_map.items():
        if probe not in sess.channel_to_bit:
            continue
        bit = sess.channel_to_bit[probe]
        cols[logical] = [(s >> bit) & 1 for s in raw_samples]
    return float(sess.samplerate), cols


def _rising_edges(sig: Sequence[int]) -> List[int]:
    return [i for i in range(1, len(sig)) if sig[i - 1] == 0 and sig[i] == 1]


def _falling_edges(sig: Sequence[int]) -> List[int]:
    return [i for i in range(1, len(sig)) if sig[i - 1] == 1 and sig[i] == 0]


def _high_runs_in_slice(sig: Sequence[int], start: int, end: int) -> List[Tuple[int, int]]:
    """Return (run_start, run_end) sample indices of contiguous 1-runs in [start, end)."""
    runs: List[Tuple[int, int]] = []
    i = start
    while i < end:
        if sig[i] == 1:
            j = i + 1
            while j < end and sig[j] == 1:
                j += 1
            runs.append((i, j))
            i = j
        else:
            i += 1
    return runs


def _measure_deadtime_ns(
    hin: Sequence[int], lin: Sequence[int], fs_hz: float
) -> Tuple[int, Optional[float], Optional[float]]:
    """Return (shoot_through_samples, min_dt_ns, mean_dt_ns)."""
    n = min(len(hin), len(lin))
    overlap = sum(1 for i in range(n) if hin[i] == 1 and lin[i] == 1)
    gaps_samples: List[int] = []

    # Measure HIN falling -> LIN rising and LIN falling -> HIN rising gaps.
    for a, b in ((hin, lin), (lin, hin)):
        f_edges = _falling_edges(a)
        r_edges = _rising_edges(b)
        r_idx = 0
        for fe in f_edges:
            while r_idx < len(r_edges) and r_edges[r_idx] < fe:
                r_idx += 1
            if r_idx < len(r_edges):
                gap = r_edges[r_idx] - fe
                # Only count realistic dead-time (< 20 us), not full half-periods.
                if 0 <= gap <= int(20e-6 * fs_hz):
                    gaps_samples.append(gap)

    if not gaps_samples:
        return overlap, None, None
    ns_per_sample = 1e9 / fs_hz
    return (
        overlap,
        min(gaps_samples) * ns_per_sample,
        statistics.mean(gaps_samples) * ns_per_sample,
    )


def analyze_pwm_signals(
    fs_hz: float,
    channels: Dict[str, Sequence[int]],
    cfg: Optional[P01aConfig] = None,
) -> P01aReport:
    c = cfg or P01aConfig()
    if not math.isfinite(fs_hz) or fs_hz <= 0.0:
        return P01aReport("ERROR", (), {}, ("invalid sample rate",))

    # §7: Capture without HIN_U is strictly INCONCLUSIVE.
    if "HIN_U" not in channels:
        return P01aReport(
            "INCONCLUSIVE",
            (CheckItem("hin_u.present", "INCONCLUSIVE", 0.0, "present", "HIN_U missing (§7)"),),
            {},
            ("Запись без HIN_U не засчитывается (RUNCARD §7).",),
        )

    hin_u = channels["HIN_U"]
    hin_v = channels.get("HIN_V")
    hin_w = channels.get("HIN_W")
    if hin_v is None or hin_w is None:
        return P01aReport(
            "INCONCLUSIVE",
            (CheckItem("hin_uvw.present", "INCONCLUSIVE", 0.0, "HIN_U/V/W", "missing HIN_V or HIN_W"),),
            {},
            ("Для карты окна 111 нужны все три канала HIN_U, HIN_V, HIN_W.",),
        )

    n = min(len(hin_u), len(hin_v), len(hin_w))
    r_u = _rising_edges(hin_u[:n])
    if len(r_u) - 1 < c.min_periods:
        return P01aReport(
            "INCONCLUSIVE",
            (CheckItem(
                "periods.count",
                "INCONCLUSIVE",
                float(max(0, len(r_u) - 1)),
                f">= {c.min_periods}",
                "fewer than required complete periods (§6)",
            ),),
            {"complete_periods": float(max(0, len(r_u) - 1))},
            ("Недостаточно полных периодов для проверки воспроизводимости.",),
        )

    us_per_sample = 1e6 / fs_hz
    periods_us = [(r_u[i + 1] - r_u[i]) * us_per_sample for i in range(len(r_u) - 1)]
    period_mean = statistics.mean(periods_us)
    period_spread = max(periods_us) - min(periods_us)

    # Combined '111' signal: all three upper switches ON simultaneously.
    sig_111 = [1 if (hin_u[i] and hin_v[i] and hin_w[i]) else 0 for i in range(n)]

    win111_us: List[float] = []
    win111_center_offset_frac: List[float] = []
    duty_u_list: List[float] = []
    duty_v_list: List[float] = []
    duty_w_list: List[float] = []

    for i in range(len(r_u) - 1):
        s0, s1 = r_u[i], r_u[i + 1]
        plen = s1 - s0
        if plen <= 0:
            continue
        duty_u_list.append(sum(hin_u[s0:s1]) / plen)
        duty_v_list.append(sum(hin_v[s0:s1]) / plen)
        duty_w_list.append(sum(hin_w[s0:s1]) / plen)

        # Find HIN_U high-pulse center inside [s0, s1) (valley CNT=0 in center-aligned mode 1).
        u_runs = _high_runs_in_slice(hin_u, s0, s1)
        w_runs = _high_runs_in_slice(sig_111, s0, s1)
        if not u_runs or not w_runs:
            win111_us.append(0.0)
            win111_center_offset_frac.append(0.5)
            continue
        u_start, u_end = max(u_runs, key=lambda r: r[1] - r[0])
        w_start, w_end = max(w_runs, key=lambda r: r[1] - r[0])
        u_center = 0.5 * (u_start + u_end)
        w_center = 0.5 * (w_start + w_end)
        win111_us.append((w_end - w_start) * us_per_sample)
        win111_center_offset_frac.append(abs(w_center - u_center) / plen)

    win111_mean = statistics.mean(win111_us)
    win111_spread = max(win111_us) - min(win111_us)
    center_offset_max = max(win111_center_offset_frac)

    metrics: Dict[str, float] = {
        "samplerate_hz": fs_hz,
        "la_step_us": us_per_sample,
        "complete_periods": float(len(periods_us)),
        "period_mean_us": period_mean,
        "period_spread_us": period_spread,
        "freq_hz": 1e6 / period_mean if period_mean > 0.0 else 0.0,
        "win111_mean_us": win111_mean,
        "win111_spread_us": win111_spread,
        "win111_center_offset_max_frac": center_offset_max,
        "duty_u_mean": statistics.mean(duty_u_list),
        "duty_v_mean": statistics.mean(duty_v_list),
        "duty_w_mean": statistics.mean(duty_w_list),
    }

    checks: List[CheckItem] = []

    # 1. Period check (§7.1: 199.8 +/- 0.2 us).
    p_ok = abs(period_mean - c.expected_period_us) <= c.period_tol_us
    checks.append(CheckItem(
        "pwm.period_us",
        "PASS" if p_ok else "INCONCLUSIVE",
        period_mean,
        f"{c.expected_period_us:.2f} +/- {c.period_tol_us:.2f} us",
        "measured HIN_U period (§7.1)",
    ))

    # 2. Reproducibility spread (§7.5).
    sp_ok = win111_spread <= c.max_spread_us
    checks.append(CheckItem(
        "win111.spread_us",
        "PASS" if sp_ok else "FALSIFIED",
        win111_spread,
        f"<= {c.max_spread_us:.2f} us",
        "period-to-period window 111 spread (§7.5)",
    ))

    # 3. Window 111 centering on the HIN_U high pulse. Does NOT prove CNT=0/valley (§9.3).
    ctr_ok = center_offset_max <= c.center_tol_frac
    checks.append(CheckItem(
        "win111.centered_on_hin_u",
        "PASS" if ctr_ok else "FALSIFIED",
        center_offset_max,
        f"<= {c.center_tol_frac:.3f} Ts",
        "offset between '111' center and HIN_U high-pulse center (§7.3); valley CNT=0 not proven (§9.3)",
    ))

    # 4. Optional CCR/ARR geometry checks (§3 & §11.3).
    if c.ccr_u is not None and c.ccr_v is not None and c.ccr_w is not None:
        exp_111_us = (2.0 * min(c.ccr_u, c.ccr_v, c.ccr_w) / c.f_cnt_hz) * 1e6
        metrics["win111_expected_us"] = exp_111_us
        w_ok = abs(win111_mean - exp_111_us) <= c.window_tol_us
        checks.append(CheckItem(
            "win111.duration_vs_ccr",
            "PASS" if w_ok else "INCONCLUSIVE",
            win111_mean,
            f"{exp_111_us:.2f} +/- {c.window_tol_us:.2f} us",
            "2*min(CCR)/f_cnt (§3)",
        ))

        # §11.3: abs(t_+/Ts - CCR/ARR) <= eps_d, where eps_d = 2 samples / Ts.
        ts_s = period_mean * 1e-6
        eps_d = 2.0 / (fs_hz * ts_s) if ts_s > 0.0 else 0.01
        metrics["eps_d"] = eps_d
        for ph, duty_m, ccr_val in (
            ("u", metrics["duty_u_mean"], c.ccr_u),
            ("v", metrics["duty_v_mean"], c.ccr_v),
            ("w", metrics["duty_w_mean"], c.ccr_w),
        ):
            exp_d = ccr_val / float(c.arr)
            err = abs(duty_m - exp_d)
            checks.append(CheckItem(
                f"duty.{ph}_vs_ccr_arr",
                "PASS" if err <= eps_d else "INCONCLUSIVE",
                err,
                f"<= {eps_d:.5f}",
                f"|t_+/Ts ({duty_m:.5f}) - CCR/ARR ({exp_d:.5f})| (§11.3)",
            ))

    # 5. Optional LIN dead-time & shoot-through check (§7.4).
    for ph in ("U", "V", "W"):
        h_key, l_key = f"HIN_{ph}", f"LIN_{ph}"
        if h_key in channels and l_key in channels:
            overlap, min_dt_ns, mean_dt_ns = _measure_deadtime_ns(
                channels[h_key], channels[l_key], fs_hz
            )
            metrics[f"shoot_through_{ph.lower()}_samples"] = float(overlap)
            checks.append(CheckItem(
                f"safety.no_shoot_through_{ph.lower()}",
                "PASS" if overlap == 0 else "FALSIFIED",
                float(overlap),
                "== 0 samples",
                f"{h_key} & {l_key} simultaneous high (§7.4)",
            ))
            if min_dt_ns is not None and mean_dt_ns is not None:
                metrics[f"deadtime_{ph.lower()}_min_ns"] = min_dt_ns
                metrics[f"deadtime_{ph.lower()}_mean_ns"] = mean_dt_ns

    # Aggregate verdict per §7 precedence: FALSIFIED > INCONCLUSIVE > CONSISTENT.
    statuses = {ck.status for ck in checks}
    if "FALSIFIED" in statuses:
        verdict = "FALSIFIED"
    elif "INCONCLUSIVE" in statuses:
        verdict = "INCONCLUSIVE"
    else:
        verdict = "CONSISTENT"

    notes = (
        "HIN_U=HIN_V=HIN_W=1 не доказывает фазу TRGO/CNT=0 (RUNCARD §2, §9.3).",
    )
    return P01aReport(verdict=verdict, checks=tuple(checks), metrics=metrics, notes=notes)


def _parse_ccr_triple(text: str) -> Tuple[int, int, int]:
    parts = [int(p.strip()) for p in text.split(",")]
    if len(parts) != 3 or any(p < 0 for p in parts):
        raise ValueError("--ccr must be three non-negative integers: u,v,w")
    return parts[0], parts[1], parts[2]


def _parse_channel_map(text: str) -> Dict[str, str]:
    """Parse 'HIN_U=D0,HIN_V=D1,HIN_W=D2,LIN_U=D3,...'."""
    out: Dict[str, str] = {}
    for item in text.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError(f"invalid --map entry {item!r}, expected LOGICAL=PROBE")
        k, _, v = item.partition("=")
        out[k.strip()] = v.strip()
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline P0.1a PWM period & '111' window analyzer (RUNCARD_PWM_PHASE_P0_1A.md)."
    )
    parser.add_argument("capture", type=Path, help="Path to .sr (sigrok) or digital .csv capture")
    parser.add_argument(
        "--map",
        default="HIN_U=D0,HIN_V=D1,HIN_W=D2,LIN_U=D3,LIN_V=D4,LIN_W=D5",
        help="Channel mapping for .sr captures (default: HIN_U=D0,...,LIN_W=D5)",
    )
    parser.add_argument("--ccr", default=None, help="Fixed CCR triple u,v,w (e.g. 470,515,515)")
    parser.add_argument("--arr", type=int, default=999, help="TIM1 ARR (default: 999)")
    parser.add_argument("--json-out", type=Path, default=None, help="Write JSON session card report")
    args = parser.parse_args(argv)

    try:
        ccr_u = ccr_v = ccr_w = None
        if args.ccr is not None:
            ccr_u, ccr_v, ccr_w = _parse_ccr_triple(args.ccr)
        if args.capture.suffix.lower() == ".sr":
            ch_map = _parse_channel_map(args.map)
            fs_hz, channels = _load_sr_channels(args.capture, ch_map)
        else:
            fs_hz, channels = _load_digital_csv(args.capture)
    except (OSError, ValueError, SigrokError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 3

    cfg = P01aConfig(arr=args.arr, ccr_u=ccr_u, ccr_v=ccr_v, ccr_w=ccr_w)
    report = analyze_pwm_signals(fs_hz, channels, cfg)

    for ck in report.checks:
        print(f"[{ck.status}] {ck.name}: measured={ck.measured:.4f} limit=({ck.limit}) -- {ck.detail}")
    print(f"VERDICT: {report.verdict}")

    if args.json_out is not None:
        args.json_out.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")

    return {"CONSISTENT": 0, "FALSIFIED": 1, "INCONCLUSIVE": 2}.get(report.verdict, 3)


if __name__ == "__main__":
    sys.exit(main())
