import json
import tempfile
import unittest
from pathlib import Path

from tools.eol_qa import evaluate_eol, main


def _scope_lines(rows: list[tuple[int, int, int, int, int, int]]) -> list[str]:
    out = ["@SCOPE:CSV:sample,time_us,i1_mA,i2_mA,ires_mA,vbus_mV,duty"]
    for idx, (t_us, i1, i2, ires, vbus, duty) in enumerate(rows):
        out.append(f"@SCOPE:CSV:{idx},{t_us},{i1},{i2},{ires},{vbus},{duty}")
    return out


def _foc_line(
    t: int,
    *,
    spd: int = 1200,
    iq: int = 500,
    vq: int = 3000,
    vbus: int = 24000,
    fault: int = 0,
    stale: int = 0,
    obs: int = 1,
    state: int = 2,
) -> str:
    return (
        f"@FOC:t={t}:run_id=M0-R1:map_id=M0:map_crc32=12345678:"
        f"I1={iq}:I2={-iq}:Ires=5:Id=100:Iq={iq}:Id_ref=100:Iq_ref={iq}:"
        f"VBUS={vbus}:STATE={state}:SPD={spd}:TH=1000:sector=1:window=1:"
        f"CCR1=100:CCR2=200:CCR3=300:ADC_STATUS=1:FAULT={fault}:FAULT_R=0:"
        f"FAIL=0:RUN=1:em_stop1=0:em_stop2=0:idint=0:vd=1200:vq={vq}:"
        f"mu=0:trm=0:slip_hz=0:fe_hz=60:obs={obs}:stale={stale}"
    )


class TestEolQa(unittest.TestCase):
    def test_healthy_idle_nohv_scope_passes_without_vbus_false_trip(self) -> None:
        # Low no-HV VBUS noise (2..6 mV) must NOT trip VBUS ripple check.
        lines = _scope_lines([
            (0, 10, -8, 0, 2, 0),
            (500, 12, -10, 0, 6, 0),
            (1000, 8, -12, 0, 3, 0),
            (1500, 11, -9, 0, 5, 0),
        ])
        rep = evaluate_eol(scope_lines=lines)
        self.assertEqual(rep.verdict, "PASS")

    def test_scope_detects_zero_drift_and_stuck_channel(self) -> None:
        # Excessive idle offset (+400 mA) fails zero_drift.
        drift_lines = _scope_lines([
            (0, 400, -10, 0, 24000, 0),
            (500, 405, -12, 0, 24000, 0),
            (1000, 398, -9, 0, 24000, 0),
        ])
        rep_drift = evaluate_eol(scope_lines=drift_lines)
        self.assertEqual(rep_drift.verdict, "FAIL")
        self.assertTrue(any(c.name == "scope.i1_zero_drift" and not c.passed for c in rep_drift.checks))

        # Active load where I1 varies cleanly, Ires == 0 (balanced -> OK!), but I2 is stuck flat.
        stuck_lines = _scope_lines([
            (0, 1000, 500, 0, 24000, 200),
            (500, 1200, 500, 0, 24000, 200),
            (1000, 800, 500, 0, 24000, 200),
            (1500, 1100, 500, 0, 24000, 200),
        ])
        rep_stuck = evaluate_eol(scope_lines=stuck_lines)
        self.assertEqual(rep_stuck.verdict, "FAIL")
        self.assertTrue(any(c.name == "scope.i2_not_stuck" and not c.passed for c in rep_stuck.checks))
        self.assertTrue(any(c.name == "scope.i1_not_stuck" and c.passed for c in rep_stuck.checks))

    def test_scope_detects_ires_imbalance_saturation_and_active_vbus_ripple(self) -> None:
        bad_lines = _scope_lines([
            (0, 19500, -19500, 900, 20000, 200),
            (500, 19600, -19400, 950, 28000, 200),
            (1000, 19400, -19600, 920, 20000, 200),
            (1500, 19550, -19450, 910, 28000, 200),
        ])
        rep = evaluate_eol(scope_lines=bad_lines)
        self.assertEqual(rep.verdict, "FAIL")
        failed = {c.name for c in rep.checks if not c.passed}
        self.assertIn("scope.ires_imbalance", failed)
        self.assertIn("scope.current_saturation", failed)
        self.assertIn("scope.vbus_ripple", failed)

    def test_foc_detects_encoder_jump_and_observer_invalid(self) -> None:
        bad_foc = [
            _foc_line(0, spd=1000, obs=0),
            _foc_line(100, spd=3000, obs=0),
            _foc_line(200, spd=1000, obs=0),
            _foc_line(300, spd=1000, obs=1),
        ]
        rep = evaluate_eol(foc_lines=bad_foc)
        self.assertEqual(rep.verdict, "FAIL")
        failed = {c.name for c in rep.checks if not c.passed}
        self.assertIn("foc.encoder_jump", failed)
        self.assertIn("foc.observer_valid", failed)

    def test_foc_detects_fault_and_encoder_stall(self) -> None:
        healthy = [_foc_line(i * 100, spd=1200 + i * 5) for i in range(6)]
        self.assertEqual(evaluate_eol(foc_lines=healthy).verdict, "PASS")

        faulted = [_foc_line(i * 100, fault=(1 if i == 3 else 0)) for i in range(6)]
        rep_fault = evaluate_eol(foc_lines=faulted)
        self.assertEqual(rep_fault.verdict, "FAIL")
        self.assertTrue(any(c.name == "foc.zero_faults" and not c.passed for c in rep_fault.checks))

        stalled = [_foc_line(i * 100, spd=0, iq=1000, vq=4000) for i in range(6)]
        rep_stall = evaluate_eol(foc_lines=stalled)
        self.assertEqual(rep_stall.verdict, "FAIL")
        self.assertTrue(any(c.name == "foc.encoder_responds" and not c.passed for c in rep_stall.checks))

    def test_error_never_equals_pass(self) -> None:
        self.assertEqual(evaluate_eol().verdict, "ERROR")
        bad_ts = [_foc_line(200), _foc_line(100)]
        self.assertEqual(evaluate_eol(foc_lines=bad_ts).verdict, "ERROR")

    def test_cli_baseline_roundtrip_and_regression(self) -> None:
        healthy_foc = [_foc_line(i * 100, spd=1200, iq=500, vbus=24000) for i in range(6)]
        drifted_foc = [_foc_line(i * 100, spd=600, iq=500, vbus=24000) for i in range(6)]

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            ref_log = p / "ref.log"
            cand_log = p / "cand.log"
            base_json = p / "baseline.json"
            rep_json = p / "report.json"

            ref_log.write_text("\n".join(healthy_foc) + "\n", encoding="utf-8")
            cand_log.write_text("\n".join(drifted_foc) + "\n", encoding="utf-8")

            rc_ref = main(["--foc", str(ref_log), "--write-baseline", str(base_json)])
            self.assertEqual(rc_ref, 0)
            self.assertTrue(base_json.exists())

            rc_ok = main(["--foc", str(ref_log), "--baseline", str(base_json), "--json-out", str(rep_json)])
            self.assertEqual(rc_ok, 0)
            self.assertEqual(json.loads(rep_json.read_text(encoding="utf-8"))["verdict"], "PASS")

            rc_fail = main(["--foc", str(cand_log), "--baseline", str(base_json), "--json-out", str(rep_json)])
            self.assertEqual(rc_fail, 1)
            rep_data = json.loads(rep_json.read_text(encoding="utf-8"))
            self.assertEqual(rep_data["verdict"], "FAIL")
            self.assertTrue(any(c["name"] == "baseline.foc.spd_mean_rpm" and not c["passed"] for c in rep_data["checks"]))


if __name__ == "__main__":
    unittest.main()
