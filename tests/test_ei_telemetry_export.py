import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path

from tools.ei_telemetry_export import (
    FOC_SENSORS,
    build_ei_json,
    main,
    parse_foc_lines,
    parse_scope_csv_lines,
    slice_dataset,
    write_ei_csv,
)


def _foc_line(t: int, i1: int, fault: int = 0, stale: int = 0) -> str:
    return (
        f"@FOC:t={t}:run_id=M0-R1:map_id=M0:map_crc32=12345678:"
        f"I1={i1}:I2={-i1}:Ires=5:Id=100:Iq=250:Id_ref=100:Iq_ref=250:"
        f"VBUS=24000:STATE=2:SPD=1200:TH=1000:sector=1:window=1:"
        f"CCR1=100:CCR2=200:CCR3=300:ADC_STATUS=1:FAULT={fault}:FAULT_R=0:"
        f"FAIL=0:RUN=1:em_stop1=0:em_stop2=0:idint=0:vd=1200:vq=3400:"
        f"mu=0:trm=0:slip_hz=0:fe_hz=60:obs=1:stale={stale}"
    )


class TestEiTelemetryExport(unittest.TestCase):
    def test_parse_foc_and_filter_fault_stale(self) -> None:
        lines = [
            "noise banner",
            _foc_line(10, 100),
            _foc_line(15, 999, fault=1),
            _foc_line(18, 888, stale=1),
            _foc_line(20, 110),
            _foc_line(30, 120),
        ]
        ds = parse_foc_lines(lines)
        self.assertEqual(len(ds.values), 3)
        self.assertAlmostEqual(ds.interval_ms, 10.0)
        self.assertEqual(ds.sensors, FOC_SENSORS)
        self.assertEqual(ds.values[1][0], 110.0)

    def test_parse_foc_rejects_non_monotonic_timestamps(self) -> None:
        lines = [_foc_line(20, 100), _foc_line(10, 110)]
        with self.assertRaises(ValueError):
            parse_foc_lines(lines)

    def test_parse_scope_csv(self) -> None:
        lines = [
            "@SCOPE:CSV:sample,time_us,i1_mA,i2_mA,ires_mA,vbus_mV,duty",
            "@SCOPE:CSV:0,0,100,-100,2,24000,500",
            "@SCOPE:CSV:1,500,120,-120,3,23990,510",
            "@SCOPE:CSV:2,1000,140,-140,4,23980,520",
        ]
        ds = parse_scope_csv_lines(lines)
        self.assertEqual(len(ds.values), 3)
        self.assertAlmostEqual(ds.interval_ms, 0.5)
        self.assertEqual(ds.values[2][0], 140.0)

    def test_build_ei_json_unsigned_and_hmac(self) -> None:
        ds = parse_foc_lines([_foc_line(0, 10), _foc_line(10, 20), _foc_line(20, 30)])
        unsigned = build_ei_json(ds)
        self.assertEqual(unsigned["protected"]["ver"], "v1")
        self.assertEqual(unsigned["protected"]["alg"], "none")
        self.assertEqual(unsigned["payload"]["interval_ms"], 10.0)
        self.assertEqual(len(unsigned["payload"]["values"]), 3)

        key = "test-hmac-key"
        signed = build_ei_json(ds, hmac_key=key)
        self.assertEqual(signed["protected"]["alg"], "HS256")
        self.assertEqual(len(signed["signature"]), 64)
        verify_doc = dict(signed)
        verify_doc["signature"] = "0" * 64
        expected = hmac.new(
            key.encode("utf-8"),
            json.dumps(verify_doc, separators=(",", ":")).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(signed["signature"], expected)

    def test_slice_and_cli_window_export(self) -> None:
        lines = [_foc_line(i * 10, 100 + i) for i in range(6)]
        ds = parse_foc_lines(lines)
        windows = slice_dataset(ds, window_samples=4, stride_samples=2)
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0].values[0][0], 100.0)
        self.assertEqual(windows[1].values[0][0], 102.0)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inp = tmp_path / "log.txt"
            inp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            out_dir = tmp_path / "windows"
            key = "cli-secret-key"
            rc = main([
                str(inp), "-o", str(out_dir),
                "--window-samples", "4", "--stride-samples", "2",
                "--label", "healthy", "--hmac-key", key,
            ])
            self.assertEqual(rc, 0)
            w0 = out_dir / "healthy.0000.json"
            self.assertTrue(w0.exists())
            self.assertTrue((out_dir / "healthy.0001.json").exists())

            # Verify HMAC directly against the exact serialized file bytes on disk.
            raw_text = w0.read_text(encoding="utf-8").strip()
            parsed = json.loads(raw_text)
            sig = parsed["signature"]
            unsigned_text = raw_text.replace(f'"signature":"{sig}"', f'"signature":"{"0" * 64}"', 1)
            expected_sig = hmac.new(
                key.encode("utf-8"),
                unsigned_text.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            self.assertEqual(sig, expected_sig)

            csv_path = tmp_path / "single.csv"
            write_ei_csv(ds, csv_path)
            csv_lines = csv_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(csv_lines), 7)
            self.assertTrue(csv_lines[0].startswith("timestamp,I1,I2,"))

    def test_axis_parity_with_c_header(self) -> None:
        header = (Path(__file__).resolve().parent.parent / "src" / "ei_diag.h").read_text(encoding="utf-8")
        self.assertIn(f"#define EI_DIAG_AXES        {len(FOC_SENSORS)}U", header)
        for idx, (name, _) in enumerate(FOC_SENSORS):
            self.assertIn(f"[{idx}]={name}", header)


if __name__ == "__main__":
    unittest.main()
