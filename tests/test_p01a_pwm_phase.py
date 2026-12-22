import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from tools.p01a_pwm_phase import P01aConfig, analyze_pwm_signals, main


def _synth_center_aligned_pwm(
    *,
    fs_hz: int = 8_000_000,
    arr: int = 999,
    f_cnt_hz: int = 10_000_000,
    ccr: tuple[int, int, int] = (470, 515, 515),
    periods: int = 7,
    deadtime_ns: float = 1500.0,
    shoot_through: bool = False,
) -> dict[str, list[int]]:
    """Synthesize STM32G4 center-aligned PWM mode 1 (HIN=1 when CNT < CCR)."""
    ts_s = (2.0 * arr) / f_cnt_hz  # 199.8 us for ARR=999, 10 MHz
    n_total = int(round(periods * ts_s * fs_hz))
    dt_ticks = int(round((deadtime_ns * 1e-9) * f_cnt_hz))

    out: dict[str, list[int]] = {
        k: [] for k in ("HIN_U", "HIN_V", "HIN_W", "LIN_U", "LIN_V", "LIN_W")
    }
    for i in range(n_total):
        t = i / fs_hz
        phase = (t % ts_s) / ts_s  # [0, 1)
        # Triangle wave: 0 -> ARR -> 0
        cnt = (2.0 * arr * phase) if phase < 0.5 else (2.0 * arr * (1.0 - phase))
        for ph, ccr_val in zip(("U", "V", "W"), ccr):
            # Apply dead-time symmetrically to turn-on edge.
            h = 1 if cnt < (ccr_val - dt_ticks / 2.0) else 0
            l = 1 if cnt > (ccr_val + dt_ticks / 2.0) else 0
            if shoot_through and ph == "U" and abs(cnt - ccr_val) < 20.0:
                h = 1
                l = 1
            out[f"HIN_{ph}"].append(h)
            out[f"LIN_{ph}"].append(l)
    return out


def _write_sr(path: Path, fs_hz: int, channels: dict[str, list[int]], order: list[str]) -> None:
    n = len(next(iter(channels.values())))
    raw = bytearray(n)
    for i in range(n):
        b = 0
        for bit, name in enumerate(order):
            if channels[name][i]:
                b |= 1 << bit
        raw[i] = b
    meta = [
        "[global]",
        "sigrok version=0.5.2",
        "[device 1]",
        "capturefile=logic-1",
        f"total probes={len(order)}",
        f"samplerate={fs_hz // 1_000_000} MHz",
        "unitsize=1",
    ]
    for idx, name in enumerate(order, start=1):
        meta.append(f"probe{idx}=D{idx - 1}")
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("metadata", "\n".join(meta) + "\n")
        zf.writestr("logic-1-1", bytes(raw))


class TestP01aPwmPhase(unittest.TestCase):
    def test_runcard_section3_geometry_is_consistent(self) -> None:
        # §3 example: ARR=999, 10 MHz -> T=199.8 us, CCR=(470,515,515) -> window '111' ~ 94 us.
        sig = _synth_center_aligned_pwm(ccr=(470, 515, 515), deadtime_ns=0.0)
        cfg = P01aConfig(arr=999, ccr_u=470, ccr_v=515, ccr_w=515)
        rep = analyze_pwm_signals(8_000_000.0, sig, cfg)
        self.assertEqual(rep.verdict, "CONSISTENT")
        self.assertAlmostEqual(rep.metrics["period_mean_us"], 199.8, delta=0.15)
        self.assertAlmostEqual(rep.metrics["win111_mean_us"], 94.0, delta=0.5)

    def test_shoot_through_is_falsified(self) -> None:
        sig = _synth_center_aligned_pwm(ccr=(470, 515, 515), shoot_through=True)
        rep = analyze_pwm_signals(8_000_000.0, sig, P01aConfig())
        self.assertEqual(rep.verdict, "FALSIFIED")
        self.assertTrue(
            any(c.name == "safety.no_shoot_through_u" and c.status == "FALSIFIED" for c in rep.checks)
        )

    def test_wrong_period_is_inconclusive(self) -> None:
        # ARR=1010 -> T=202.0 us (outside 199.8 +/- 0.2 us) -> INCONCLUSIVE (§7).
        sig = _synth_center_aligned_pwm(arr=1010, ccr=(470, 515, 515), deadtime_ns=0.0)
        rep = analyze_pwm_signals(8_000_000.0, sig, P01aConfig())
        self.assertEqual(rep.verdict, "INCONCLUSIVE")
        self.assertTrue(
            any(c.name == "pwm.period_us" and c.status == "INCONCLUSIVE" for c in rep.checks)
        )

    def test_missing_hin_u_is_inconclusive(self) -> None:
        sig = _synth_center_aligned_pwm(deadtime_ns=0.0)
        del sig["HIN_U"]
        rep = analyze_pwm_signals(8_000_000.0, sig, P01aConfig())
        self.assertEqual(rep.verdict, "INCONCLUSIVE")

    def test_mismatched_ccr_window_is_inconclusive(self) -> None:
        # Actual CCR=(470,515,515) -> 94 us, but claimed CCR=(300,515,515) -> 60 us:
        # §7 table: states not matching any CCR set -> INCONCLUSIVE.
        sig = _synth_center_aligned_pwm(ccr=(470, 515, 515), deadtime_ns=0.0)
        cfg = P01aConfig(arr=999, ccr_u=300, ccr_v=515, ccr_w=515)
        rep = analyze_pwm_signals(8_000_000.0, sig, cfg)
        self.assertEqual(rep.verdict, "INCONCLUSIVE")
        self.assertTrue(
            any(c.name == "win111.duration_vs_ccr" and c.status == "INCONCLUSIVE" for c in rep.checks)
        )
        self.assertAlmostEqual(rep.metrics["la_step_us"], 0.125, delta=1e-9)

    def test_cli_sr_roundtrip_and_deadtime_measurement(self) -> None:
        sig = _synth_center_aligned_pwm(ccr=(470, 515, 515), deadtime_ns=1500.0)
        order = ["HIN_U", "HIN_V", "HIN_W", "LIN_U", "LIN_V", "LIN_W"]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            sr_path = p / "p01a.sr"
            out_json = p / "card.json"
            _write_sr(sr_path, 8_000_000, sig, order)

            rc = main([str(sr_path), "--json-out", str(out_json)])
            self.assertEqual(rc, 0)
            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(data["verdict"], "CONSISTENT")
            self.assertAlmostEqual(data["metrics"]["deadtime_u_mean_ns"], 1500.0, delta=250.0)
            self.assertEqual(data["metrics"]["shoot_through_u_samples"], 0.0)


if __name__ == "__main__":
    unittest.main()
