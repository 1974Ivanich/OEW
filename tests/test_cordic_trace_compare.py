from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPARATOR = ROOT / "tools" / "cordic_trace_compare.py"
S32_MAX = 0x7FFFFFFF
S32_MIN = -0x80000000


def _q31(value: float) -> int:
    return max(S32_MIN, min(S32_MAX, int(round(value * 0x80000000))))


def _word(value: int) -> int:
    return value & 0xFFFFFFFF


def _ideal_trace() -> dict:
    angles = (-0x80000000, -0x60000000, -0x40000000, -0x20000000,
              0, 0x20000000, 0x40000000, 0x60000000, 0x7FFFFFFF)
    sincos = []
    for index, angle in enumerate(angles):
        radians = angle * math.pi / 0x80000000
        sincos.append({
            "index": index,
            "angle_q31": angle,
            "csr": 0x00180061,
            "rdata_words": [_word(_q31(math.sin(radians))),
                            _word(_q31(math.cos(radians)))],
        })
    pairs = ((0x40000000, 0), (0, 0x40000000), (-0x40000000, 0),
             (0, -0x40000000), (_q31(0.5 / math.sqrt(2)),
                                _q31(0.5 / math.sqrt(2))))
    atan2 = []
    for index, (x, y) in enumerate(pairs):
        angle = _q31(math.atan2(y / 0x80000000, x / 0x80000000) / math.pi)
        magnitude = _q31(math.hypot(x / 0x80000000, y / 0x80000000))
        atan2.append({
            "index": index, "x_q31": x, "y_q31": y,
            "csr": 0x00180062,
            "rdata_words": [_word(angle), _word(magnitude)],
        })
    return {
        "schema": "stm32g4-cordic-register-trace-v1",
        "sincos": {"vectors": sincos},
        "atan2": {"vectors": atan2},
    }


def _run(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(COMPARATOR), str(path)],
                          cwd=ROOT, capture_output=True, text=True, check=False)


def test_ideal_trace_passes_sincos_and_reports_atan2(tmp_path):
    trace = tmp_path / "trace.json"
    trace.write_text(json.dumps(_ideal_trace()), encoding="utf-8")
    result = _run(trace)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "SinCos: PASS" in result.stdout
    assert "Atan2: REPORTED" in result.stdout


def test_sincos_error_over_one_lsb_fails_and_names_vector(tmp_path):
    doc = _ideal_trace()
    row = doc["sincos"]["vectors"][4]
    row["rdata_words"][0] += 3 << 16
    trace = tmp_path / "trace.json"
    trace.write_text(json.dumps(doc), encoding="utf-8")
    result = _run(trace)
    assert result.returncode == 1
    assert "SinCos: FAIL" in result.stdout
    assert '"index": 4' in result.stdout
    assert '"diff_q15_lsb": 3' in result.stdout


def test_malformed_json_returns_input_error(tmp_path):
    trace = tmp_path / "bad.json"
    trace.write_text("{", encoding="utf-8")
    result = _run(trace)
    assert result.returncode == 2
    assert "input error:" in result.stderr
