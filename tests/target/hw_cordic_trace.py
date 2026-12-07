"""HWT register trace for the STM32G4 CORDIC used by cordic_math.c.

This writes CORDIC argument/control registers and is restricted to an explicitly
confirmed no-HV stand. The core remains halted at UART_ReadLine throughout.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from hwt_stm32g4 import (CORDIC_CSR, CORDIC_RDATA, CORDIC_WDATA,
                         RCC_AHB1ENR, RCC_AHB1ENR_CORDICEN)
from hwt_target import TargetError, case

CHECKPOINT = "UART_ReadLine"
PRECISION = 6
NARGS_NRES = (1 << 20) | (1 << 19)
CSR_SINCOS = (PRECISION << 4) | NARGS_NRES | 1
CSR_ATAN2 = (PRECISION << 4) | NARGS_NRES | 2
MODULUS_Q31 = 0x7FFFFFFF
ANGLE_EDGES = (0, 1, -1, 0x3FFFFFFF, 0x40000000, -0x40000000,
               0x7FFFFFFF, -0x7FFFFFFF, -0x80000000)


def _signed32(word: int) -> int:
    return word if word < 0x80000000 else word - 0x100000000


def _u32(value: int) -> int:
    return value & 0xFFFFFFFF


def _q31(value: float) -> int:
    return max(-0x80000000, min(0x7FFFFFFF, int(round(value * 0x80000000))))


def _sin_cos_angles() -> list[int]:
    angles = [-0x80000000 + (i << 22) for i in range(1024)]
    return list(dict.fromkeys(angles + list(ANGLE_EDGES)))


def _atan2_pairs() -> list[tuple[int, int]]:
    pairs = []
    for radius in (0.5, 1e-3, 0.9):
        count = 256 if radius == 0.5 else 8
        for i in range(count):
            theta = 2.0 * math.pi * i / count
            pairs.append((_q31(radius * math.cos(theta)),
                          _q31(radius * math.sin(theta))))
    pairs.extend(((_q31(0.5), 0), (0, _q31(0.5)),
                  (_q31(-0.5), 0), (0, _q31(-0.5))))
    return list(dict.fromkeys(pairs))


def _run_sincos(t, angles: list[int]) -> list[dict]:
    rows = []
    for index, angle in enumerate(angles):
        t.write_u32(CORDIC_CSR, CSR_SINCOS)
        t.write_u32(CORDIC_WDATA, _u32(angle))
        t.write_u32(CORDIC_WDATA, MODULUS_Q31)
        words = [t.read_u32(CORDIC_RDATA), t.read_u32(CORDIC_RDATA)]
        rows.append({
            "index": index,
            "angle_q31": angle,
            "csr": CSR_SINCOS,
            "rdata_words": words,
            "sin_q15": _signed32(words[0]) >> 16,
            "cos_q15": _signed32(words[1]) >> 16,
        })
    return rows


def _run_atan2(t, pairs: list[tuple[int, int]]) -> list[dict]:
    rows = []
    for index, (x, y) in enumerate(pairs):
        t.write_u32(CORDIC_CSR, CSR_ATAN2)
        t.write_u32(CORDIC_WDATA, _u32(x))
        t.write_u32(CORDIC_WDATA, _u32(y))
        words = [t.read_u32(CORDIC_RDATA), t.read_u32(CORDIC_RDATA)]
        rows.append({
            "index": index,
            "x_q31": x,
            "y_q31": y,
            "csr": CSR_ATAN2,
            "rdata_words": words,
            "angle_q31": _signed32(words[0]),
            "modulus_q31": _signed32(words[1]),
        })
    return rows


@case("HW_CORDIC_TRACE", timeout_s=180, labels=("cordic", "no-hv", "injection"),
      contracts=("UART_ReadLine",),
      description="CORDIC sin/cos and phase register trace, no-HV only")
def hw_cordic_trace(t):
    if t.is_simulated:
        t.not_evaluated("CORDIC is not emulated in sim")
        return
    if not t.no_hv_confirmed:
        raise TargetError(
            "HW_CORDIC_TRACE: ERROR unless stand safety.no_hv_confirmed=true")
    if not t.allow_injections:
        raise TargetError(
            "HW_CORDIC_TRACE: ERROR unless stand safety.allow_injections=true")

    t.reach(CHECKPOINT)
    ahb1enr = t.read_u32(RCC_AHB1ENR)
    if not ahb1enr & RCC_AHB1ENR_CORDICEN:
        raise TargetError(
            f"HW_CORDIC_TRACE: CORDICEN is clear (RCC_AHB1ENR=0x{ahb1enr:08X})")
    t.check("CORDIC clock enabled", bool(ahb1enr & RCC_AHB1ENR_CORDICEN), True)
    saved_csr = t.read_u32(CORDIC_CSR)
    try:
        sincos = _run_sincos(t, _sin_cos_angles())
        atan2 = _run_atan2(t, _atan2_pairs())
    finally:
        t.write_u32(CORDIC_CSR, saved_csr)

    artifact_dir = t.artifact_dir or Path("build/hwt")
    artifact_dir.mkdir(parents=True, exist_ok=True)
    trace = {
        "schema": "stm32g4-cordic-register-trace-v1",
        "checkpoint": CHECKPOINT,
        "cordic_clock": {"rcc_ahb1enr": ahb1enr},
        "saved_csr": saved_csr,
        "sincos": {"csr": CSR_SINCOS, "func": 1, "precision": PRECISION,
                   "nargs": 2, "nres": 2, "vectors": sincos},
        "atan2": {"csr": CSR_ATAN2, "func": 2, "precision": PRECISION,
                  "nargs": 2, "nres": 2,
                  "argument_order": ["x_q31", "y_q31"], "vectors": atan2},
    }
    path = artifact_dir / "cordic_trace.json"
    path.write_text(json.dumps(trace, indent=2) + "\n", encoding="utf-8")
    t.note(f"raw CORDIC trace: {path}")
