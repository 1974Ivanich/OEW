"""Host-стенд sensorless-наблюдателей BM1109 (TZ_SENSORLESS_OBSERVER_BENCH_V0_7).

Шаг 1 §9: O0 — текущий C (`src/observer.c`, `src/pll.c`, mock CORDIC) через
ctypes, порядок вызовов как в ``FOC_RunFrame``; golden-трасса от независимого
C-генератора ``tests/o0_golden_gen.c`` и её побитная сверка.

Перегенерация трассы (только с причиной; новый sha256 — в тест в том же коммите)::

    python3 -m tools.bm1109_sensorless_bench golden-write --reason "..."
    python3 -m tools.bm1109_sensorless_bench golden-check
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import shutil
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

ROOT = Path(__file__).resolve().parents[1]
GOLDEN_TRACE = ROOT / "tests" / "data" / "o0_golden_trace.bin"
GENERATOR_SRC = ROOT / "tests" / "o0_golden_gen.c"
O0_SOURCES = (ROOT / "src" / "observer.c", ROOT / "src" / "pll.c",
              ROOT / "tests" / "mocks" / "mock_cordic.c")
CFLAGS = ("-std=c99", "-Wall", "-Wextra", "-Werror", "-O2", "-ffp-contract=off",
          f"-I{ROOT / 'src'}", f"-I{ROOT / 'tests' / 'mocks'}")

TRACE_MAGIC = b"O0GT"
TRACE_VERSION = 1
INPUT_COLUMNS = ("valpha", "vbeta", "ia_ma", "ib_ma", "vdc_mv")
OUTPUT_COLUMNS = ("emf_alpha", "emf_beta", "signal_valid", "emf_saturated",
                  "current_glitch", "emf_magnitude", "pll_theta", "pll_omega",
                  "pll_integrator", "pll_valid", "pll_lost_cycles")
COLUMNS = INPUT_COLUMNS + OUTPUT_COLUMNS


class BEMFObserver(ctypes.Structure):
    _fields_ = [("R_mOhm", ctypes.c_int32), ("L_uH", ctypes.c_int32),
                ("Ts_us", ctypes.c_int32), ("Vdc_mV", ctypes.c_int32),
                ("emf_alpha", ctypes.c_int32), ("emf_beta", ctypes.c_int32),
                ("prev_ia_ma", ctypes.c_int32), ("prev_ib_ma", ctypes.c_int32),
                ("prev_valid", ctypes.c_uint8),
                ("dia_f_ma", ctypes.c_int32), ("dib_f_ma", ctypes.c_int32),
                ("current_glitch", ctypes.c_uint8), ("emf_saturated", ctypes.c_uint8),
                ("signal_valid", ctypes.c_uint8)]


class PLL(ctypes.Structure):
    _fields_ = [("kp", ctypes.c_int32), ("ki", ctypes.c_int32),
                ("theta_u32", ctypes.c_uint32), ("omega_q31", ctypes.c_int32),
                ("integrator", ctypes.c_int32), ("valid", ctypes.c_uint8),
                ("lost_cycles", ctypes.c_uint16)]


_LAYOUT_PROBE = r"""
#include "observer.h"
#include "pll.h"
#include <stddef.h>
#include <stdint.h>
#define F(T, m) (int32_t)offsetof(T, m)
static const int32_t layout[] = {
    (int32_t)sizeof(BEMFObserver),
    F(BEMFObserver, R_mOhm), F(BEMFObserver, L_uH), F(BEMFObserver, Ts_us),
    F(BEMFObserver, Vdc_mV), F(BEMFObserver, emf_alpha), F(BEMFObserver, emf_beta),
    F(BEMFObserver, prev_ia_ma), F(BEMFObserver, prev_ib_ma),
    F(BEMFObserver, prev_valid), F(BEMFObserver, dia_f_ma), F(BEMFObserver, dib_f_ma),
    F(BEMFObserver, current_glitch), F(BEMFObserver, emf_saturated),
    F(BEMFObserver, signal_valid),
    (int32_t)sizeof(PLL),
    F(PLL, kp), F(PLL, ki), F(PLL, theta_u32), F(PLL, omega_q31),
    F(PLL, integrator), F(PLL, valid), F(PLL, lost_cycles),
};
int32_t o0_layout(int32_t *out, int32_t cap)
{
    int32_t n = (int32_t)(sizeof layout / sizeof layout[0]);
    for (int32_t i = 0; i < n && i < cap; ++i) out[i] = layout[i];
    return n;
}
"""


def _gcc() -> str:
    gcc = shutil.which("gcc")
    if gcc is None:
        raise RuntimeError("gcc не найден: O0 host-сборка невозможна")
    return gcc


def build_o0_library(out_dir: Path) -> Path:
    """Собрать src/observer.c + src/pll.c + mock CORDIC в .so (+ layout-проба)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    probe = out_dir / "o0_layout_probe.c"
    probe.write_text(_LAYOUT_PROBE, encoding="utf-8")
    lib = out_dir / "libo0.so"
    subprocess.run([_gcc(), *CFLAGS, "-fPIC", "-shared", *map(str, O0_SOURCES),
                    str(probe), "-o", str(lib)], check=True)
    return lib


def build_generator(out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    exe = out_dir / "o0_golden_gen"
    subprocess.run([_gcc(), *CFLAGS, *map(str, O0_SOURCES), str(GENERATOR_SRC),
                    "-o", str(exe)], check=True)
    return exe


def load_o0_library(path: Path) -> ctypes.CDLL:
    lib = ctypes.CDLL(str(path))
    i32, u8 = ctypes.c_int32, ctypes.c_uint8
    obs_p, pll_p = ctypes.POINTER(BEMFObserver), ctypes.POINTER(PLL)
    for name, args, res in (
            ("BEMF_Init", (obs_p, i32, i32, i32, i32), None),
            ("BEMF_Update", (obs_p, i32, i32, i32, i32), None),
            ("BEMF_GetMagnitude", (obs_p,), i32),
            ("BEMF_IsValid", (obs_p,), u8),
            ("PLL_Init", (pll_p, i32, i32), None),
            ("PLL_Update", (pll_p, i32, i32), None),
            ("PLL_GetTheta", (pll_p,), i32),
            ("PLL_GetSpeed", (pll_p,), i32),
            ("PLL_IsValid", (pll_p,), u8),
            ("o0_layout", (ctypes.POINTER(i32), i32), i32)):
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = args, res
    return lib


def c_layout(lib: ctypes.CDLL) -> list[int]:
    buf = (ctypes.c_int32 * 64)()
    n = lib.o0_layout(buf, 64)
    return list(buf[:n])


def ctypes_layout() -> list[int]:
    out = [ctypes.sizeof(BEMFObserver)]
    out += [getattr(BEMFObserver, f).offset for f, _ in BEMFObserver._fields_]
    out.append(ctypes.sizeof(PLL))
    out += [getattr(PLL, f).offset for f, _ in PLL._fields_]
    return out


@dataclass(frozen=True)
class O0Config:
    r_mohm: int
    l_uh: int
    ts_us: int
    vdc0_mv: int
    pll_kp: int
    pll_ki: int


class O0Observer:
    """O0 = BEMF + PLL прошивки; один ``step`` = один FOC_RunFrame."""

    def __init__(self, lib: ctypes.CDLL, cfg: O0Config):
        self.lib, self.cfg = lib, cfg
        self.obs, self.pll = BEMFObserver(), PLL()
        lib.BEMF_Init(ctypes.byref(self.obs), cfg.r_mohm, cfg.l_uh, cfg.ts_us, cfg.vdc0_mv)
        lib.PLL_Init(ctypes.byref(self.pll), cfg.pll_kp, cfg.pll_ki)

    def step(self, valpha: int, vbeta: int, ia_ma: int, ib_ma: int,
             vdc_mv: int) -> tuple[int, ...]:
        lib, obs, pll = self.lib, ctypes.byref(self.obs), ctypes.byref(self.pll)
        lib.BEMF_Update(obs, valpha, vbeta, ia_ma, ib_ma)
        lib.PLL_Update(pll, self.obs.emf_alpha, self.obs.emf_beta)
        out = (self.obs.emf_alpha, self.obs.emf_beta, self.obs.signal_valid,
               self.obs.emf_saturated, self.obs.current_glitch,
               lib.BEMF_GetMagnitude(obs), lib.PLL_GetTheta(pll), lib.PLL_GetSpeed(pll),
               self.pll.integrator, lib.PLL_IsValid(pll), self.pll.lost_cycles)
        self.obs.Vdc_mV = vdc_mv  # foc.c шаг 13: Vdc обновляется в конце кадра
        return out


@dataclass(frozen=True)
class GoldenTrace:
    config: O0Config
    rows: tuple[tuple[int, ...], ...]

    def column(self, name: str) -> tuple[int, ...]:
        idx = COLUMNS.index(name)
        return tuple(r[idx] for r in self.rows)


def read_golden_trace(path: Path = GOLDEN_TRACE) -> GoldenTrace:
    data = path.read_bytes()
    if data[:4] != TRACE_MAGIC:
        raise ValueError(f"{path}: не golden-трасса O0")
    version, frames, ncols, r, l, ts, vdc0, kp, ki = struct.unpack_from("<9i", data, 4)
    if version != TRACE_VERSION or ncols != len(COLUMNS):
        raise ValueError(f"{path}: версия {version}, колонок {ncols}")
    offset, row = 40, struct.Struct(f"<{ncols}i")
    if len(data) != offset + frames * row.size:
        raise ValueError(f"{path}: длина не соответствует {frames} кадрам")
    rows = tuple(row.unpack_from(data, offset + k * row.size) for k in range(frames))
    return GoldenTrace(O0Config(r, l, ts, vdc0, kp, ki), rows)


StepFn = Callable[[int, int, int, int, int], Sequence[int]]


def replay_mismatches(trace: GoldenTrace, step: StepFn) -> list[tuple[int, str, int, int]]:
    """(кадр, колонка, трасса, обёртка) для каждого несовпадения."""
    bad = []
    n_in = len(INPUT_COLUMNS)
    for k, row in enumerate(trace.rows):
        got = tuple(step(*row[:n_in]))
        for name, want, have in zip(OUTPUT_COLUMNS, row[n_in:], got):
            if want != have:
                bad.append((k, name, want, have))
    return bad


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def generate_golden(out_path: Path) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        exe = build_generator(Path(tmp))
        subprocess.run([str(exe), str(out_path)], check=True)
    return sha256_file(out_path)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("golden-write", help="перегенерировать golden-трассу O0")
    w.add_argument("--reason", required=True, help="причина перегенерации (в коммит)")
    sub.add_parser("golden-check", help="сверить обёртку O0 с golden-трассой")
    args = ap.parse_args(argv)

    if args.cmd == "golden-write":
        GOLDEN_TRACE.parent.mkdir(parents=True, exist_ok=True)
        digest = generate_golden(GOLDEN_TRACE)
        print(f"{GOLDEN_TRACE.relative_to(ROOT)} sha256={digest}")
        print(f"причина: {args.reason}")
        print("обновите GOLDEN_SHA256 в tests/test_bm1109_sensorless_bench.py в том же коммите")
        return 0

    trace = read_golden_trace()
    with tempfile.TemporaryDirectory() as tmp:
        o0 = O0Observer(load_o0_library(build_o0_library(Path(tmp))), trace.config)
        bad = replay_mismatches(trace, o0.step)
    print(f"sha256={sha256_file(GOLDEN_TRACE)} кадров={len(trace.rows)} "
          f"несовпадений={len(bad)}")
    for k, name, want, have in bad[:10]:
        print(f"  кадр {k}: {name} трасса={want} обёртка={have}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
