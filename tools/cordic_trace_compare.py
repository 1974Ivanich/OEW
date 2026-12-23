#!/usr/bin/env python3
"""Compare a CORDIC HWT JSON trace with the hosted mock implementation."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MOCK_SOURCE = ROOT / "tests" / "mocks" / "mock_cordic.c"
INCLUDE_DIR = ROOT / "src"


class InputError(ValueError):
    pass


def _signed32(word: int) -> int:
    return word if word < 0x80000000 else word - 0x100000000


def _integer(value: Any, where: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise InputError(f"{where}: expected integer in [{low}, {high}]")
    return value


def _trace_sections(doc: Any) -> tuple[list[dict], list[dict]]:
    if not isinstance(doc, dict) or doc.get("schema") != "stm32g4-cordic-register-trace-v1":
        raise InputError("trace schema must be stm32g4-cordic-register-trace-v1")
    try:
        sincos = doc["sincos"]["vectors"]
        atan2 = doc["atan2"]["vectors"]
    except (KeyError, TypeError) as exc:
        raise InputError("trace must contain sincos and atan2 vector lists") from exc
    if not isinstance(sincos, list) or not sincos:
        raise InputError("sincos.vectors must be a non-empty list")
    if not isinstance(atan2, list) or not atan2:
        raise InputError("atan2.vectors must be a non-empty list")
    for index, row in enumerate(sincos):
        if not isinstance(row, dict):
            raise InputError(f"sincos.vectors[{index}] must be an object")
        _integer(row.get("angle_q31"), f"sincos.vectors[{index}].angle_q31",
                 -0x80000000, 0x7FFFFFFF)
        words = row.get("rdata_words")
        if (not isinstance(words, list) or len(words) != 2
                or any(isinstance(word, bool) or not isinstance(word, int)
                       or not 0 <= word <= 0xFFFFFFFF for word in words)):
            raise InputError(f"sincos.vectors[{index}].rdata_words must be two uint32s")
    for index, row in enumerate(atan2):
        if not isinstance(row, dict):
            raise InputError(f"atan2.vectors[{index}] must be an object")
        for key in ("x_q31", "y_q31"):
            _integer(row.get(key), f"atan2.vectors[{index}].{key}",
                     -0x80000000, 0x7FFFFFFF)
        words = row.get("rdata_words")
        if (not isinstance(words, list) or len(words) != 2
                or any(isinstance(word, bool) or not isinstance(word, int)
                       or not 0 <= word <= 0xFFFFFFFF for word in words)):
            raise InputError(f"atan2.vectors[{index}].rdata_words must be two uint32s")
    return sincos, atan2


def _build_mock(out_dir: Path) -> Path:
    library = out_dir / "libmock_cordic.so"
    # На Windows штатного `cc` нет: пробуем CC, затем cc, затем gcc (MinGW).
    compiler = os.environ.get("CC")
    if not compiler:
        compiler = shutil.which("cc") or shutil.which("gcc") or "cc"
    # Путь Windows-компилятора нельзя прогонять через POSIX shlex: обратные
    # слэши съедаются как escape. Полный путь ищем через which и берём как есть.
    resolved = compiler if Path(compiler).exists() else shutil.which(compiler)
    cc = [resolved] if resolved else shlex.split(compiler, posix=(os.name != "nt"))
    subprocess.run([*cc, "-std=c99", "-O2", "-fPIC", "-shared",
                    "-I", str(INCLUDE_DIR), str(MOCK_SOURCE), "-o", str(library)],
                   check=True, capture_output=True, text=True)
    return library


def compare(doc: Any, library: ctypes.CDLL) -> tuple[int, dict, int, dict]:
    sincos, atan2 = _trace_sections(doc)
    library.CORDIC_SinCos.argtypes = (
        ctypes.c_int32, ctypes.POINTER(ctypes.c_int32), ctypes.POINTER(ctypes.c_int32))
    library.CORDIC_SinCos.restype = None
    library.CORDIC_Atan2.argtypes = (ctypes.c_int32, ctypes.c_int32)
    library.CORDIC_Atan2.restype = ctypes.c_int32

    max_sc = -1
    worst_sc: dict = {}
    for row in sincos:
        angle = row["angle_q31"]
        out_sin, out_cos = ctypes.c_int32(), ctypes.c_int32()
        library.CORDIC_SinCos(angle, ctypes.byref(out_sin), ctypes.byref(out_cos))
        hardware = (_signed32(row["rdata_words"][0]) >> 16,
                    _signed32(row["rdata_words"][1]) >> 16)
        for component, actual, expected in (
                ("sin", hardware[0], out_sin.value),
                ("cos", hardware[1], out_cos.value)):
            difference = abs(actual - expected)
            if difference > max_sc:
                max_sc = difference
                worst_sc = {"index": row.get("index"), "angle_q31": angle,
                            "component": component, "hardware_q15": actual,
                            "mock_q15": expected, "diff_q15_lsb": difference}

    max_atan2 = -1
    worst_atan2: dict = {}
    for row in atan2:
        x, y = row["x_q31"], row["y_q31"]
        hardware = _signed32(row["rdata_words"][0])
        expected = int(library.CORDIC_Atan2(y, x))
        difference = abs(hardware - expected)
        if difference > max_atan2:
            max_atan2 = difference
            worst_atan2 = {
                "index": row.get("index"), "x_q31": x, "y_q31": y,
                "hardware_q31": hardware, "mock_q31": expected,
                "diff_q31": difference,
                "diff_degrees": difference * 180.0 / 0x80000000,
            }
    return max_sc, worst_sc, max_atan2, worst_atan2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path, help="HWT cordic_trace.json")
    args = parser.parse_args(argv)
    try:
        doc = json.loads(args.trace.read_text(encoding="utf-8"))
        _trace_sections(doc)
        # На Windows DLL остаётся загруженной до конца процесса: очистку
        # временного каталога не считаем ошибкой входа.
        with tempfile.TemporaryDirectory(prefix="cordic-mock-",
                                         ignore_cleanup_errors=True) as tmp:
            lib = ctypes.CDLL(str(_build_mock(Path(tmp))))
            max_sc, worst_sc, max_atan2, worst_atan2 = compare(doc, lib)
    except (OSError, json.JSONDecodeError, InputError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", None)
        print(f"input error: {detail.strip() if detail else exc}", file=sys.stderr)
        return 2

    sc_status = "PASS" if max_sc <= 1 else "FAIL"
    print(f"SinCos: {sc_status}; max |diff|={max_sc} Q15 LSB; worst={json.dumps(worst_sc)}")
    print(f"Atan2: REPORTED; max |diff|={max_atan2} q31 "
          f"({worst_atan2['diff_degrees']:.9g}°); "
          f"worst={json.dumps(worst_atan2)}")
    return 0 if sc_status == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
