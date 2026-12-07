"""Host-стенд sensorless-наблюдателей BM1109 (TZ_SENSORLESS_OBSERVER_BENCH_V0_7).

Методический PMSM-стенд по параметрам статьи Habr 1113984 (§2 ТЗ v0.9); к BM1109 (ACIM)
не относится, имя модуля историческое.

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
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

# report.json побайтно воспроизводим только при однопоточном BLAS (порядок суммирования).
for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[_var] = "1"

import numpy as np  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
GOLDEN_TRACE = ROOT / "tests" / "data" / "o0_golden_trace.bin"
GENERATOR_SRC = ROOT / "tests" / "o0_golden_gen.c"
O0_SOURCES = (ROOT / "src" / "observer.c", ROOT / "src" / "pll.c",
              ROOT / "tests" / "mocks" / "mock_cordic.c")
CFLAGS = ("-std=c99", "-Wall", "-Wextra", "-Werror", "-O2", "-ffp-contract=off",
          f"-I{ROOT / 'src'}", f"-I{ROOT / 'tests' / 'mocks'}")

TRACE_MAGIC = b"O0GT"
TRACE_VERSION = 2
INPUT_COLUMNS = ("valpha", "vbeta", "ia_ma", "ib_ma", "vdc_mv")
OUTPUT_COLUMNS = ("emf_alpha", "emf_beta", "signal_valid", "emf_saturated",
                  "current_glitch", "emf_magnitude", "pll_theta", "pll_omega",
                  "pll_integrator", "pll_valid", "pll_lost_cycles",
                  "dia_f_ma", "dib_f_ma")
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
            ("PLL_GetFluxTheta", (pll_p,), i32),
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
               self.pll.integrator, lib.PLL_IsValid(pll), self.pll.lost_cycles,
               self.obs.dia_f_ma, self.obs.dib_f_ma)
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
        raise ValueError(f"{path}: формат v2 ожидает версию {TRACE_VERSION} и "
                         f"{len(COLUMNS)} колонок; получено версия {version}, колонок {ncols}")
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



# ── Шаг 2 §9: объект СДПМ, модели измерения, метрики ──────────────────────────

TWO_PI = 2.0 * math.pi
SQRT3 = math.sqrt(3.0)


def wrap_pi(x):
    """wrap в (−π, π]; работает и для скаляров, и для массивов."""
    y = np.mod(np.asarray(x, dtype=float) + math.pi, TWO_PI) - math.pi
    y = np.where(y == -math.pi, math.pi, y)
    return float(y) if np.ndim(y) == 0 else y


def wrap_2pi(x):
    y = np.mod(np.asarray(x, dtype=float), TWO_PI)
    return float(y) if np.ndim(y) == 0 else y


def angle_error(theta_e, theta_hat):
    """e_θ = wrap_(−π,π](θ_e − θ̂_e) — до любых метрик (§3)."""
    return wrap_pi(np.asarray(theta_e, dtype=float) - np.asarray(theta_hat, dtype=float))


def error_stats_deg(e_theta) -> dict[str, float]:
    e = np.degrees(np.abs(np.asarray(e_theta, dtype=float)))
    return {"rms": float(np.sqrt(np.mean(e * e))), "max": float(np.max(e)),
            "p95": float(np.percentile(e, 95))}


@dataclass(frozen=True)
class PmsmParams:
    """Параметры статьи (§2 ТЗ v0.9)."""
    R: float = 2.875
    Ld: float = 1.0 / 653.6
    Lq: float = 1.0 / 653.6
    psi_f: float = 0.175
    p: int = 4
    J: float = 1.0 / 1250.0
    B: float = 0.0

    def scaled(self, r: float = 1.0, l: float = 1.0, psi: float = 1.0) -> "PmsmParams":
        """Рассогласование: множители к R, L (обе оси), ψf."""
        return PmsmParams(self.R * r, self.Ld * l, self.Lq * l, self.psi_f * psi,
                          self.p, self.J, self.B)

    @property
    def k_t(self) -> float:
        return 1.5 * self.p * self.psi_f


@dataclass(frozen=True)
class DriveConfig:
    """Силовая часть и тайминг (§2, допущения)."""
    u_dc: float = 300.0
    ts: float = 200e-6
    t_d: float = 300e-6           # t_V,eff − t_ADC = 1.5·Ts
    t_pwm: float = 100e-6
    t_dead: float = 1e-6
    substeps: int = 20            # RK4: h = Ts/20

    @property
    def v_max(self) -> float:
        return self.u_dc / SQRT3  # линейная зона SVPWM, звезда


@dataclass(frozen=True)
class Bases:
    """Фиксированные базы о.е. (§2): от прогона не зависят."""
    omega: float = 660.0
    psi: float = 0.175
    current: float = 10.0

    @property
    def voltage(self) -> float:
        return self.psi * self.omega

    @property
    def inductance(self) -> float:
        return self.psi / self.current

    @property
    def resistance(self) -> float:
        return self.voltage / self.current


@dataclass(frozen=True)
class Truth:
    """Истинные координаты — только для объекта, эталона и телеметрии (§4, гейт)."""
    t: float
    i_d: float
    i_q: float
    omega_m: float
    theta_m: float
    theta_e: float
    omega_e: float
    torque: float
    i_alpha: float
    i_beta: float


class PmsmPlant:
    """Истинный объект: dq-модель СДПМ + механика, RK4 с подшагом Ts/substeps.

    Напряжение: ZOH; команда кадра k вступает в силу в t_k + t_d; dead-time —
    средняя модель по знаку фазного тока; насыщение по |v_αβ| ≤ U_DC/√3.
    """

    def __init__(self, params: PmsmParams, drive: DriveConfig = DriveConfig(),
                 omega_m0: float = 0.0, theta_m0: float = 0.0, theta0: float = 0.0,
                 load: Callable[[float], float] | None = None,
                 dead_time: bool = True):
        self.params, self.drive = params, drive
        self.theta0 = theta0
        self.load = load or (lambda t: 0.0)
        self.dead_time = dead_time
        self.t = 0.0
        self.x = np.array([0.0, 0.0, omega_m0, theta_m0])
        self._queue: list[tuple[float, float, float]] = []
        self._v_now = (0.0, 0.0)
        self.speed_locked = False
        self.speed_profile: Callable[[float], float] | None = None

    # напряжение
    def command(self, v_alpha: float, v_beta: float) -> tuple[float, float]:
        """Команда в момент self.t (t_ADC кадра); возвращает v_αβ после насыщения —
        то, что знает алгоритм (`v_αβ,applied` §4)."""
        mag = math.hypot(v_alpha, v_beta)
        if mag > self.drive.v_max:
            k = self.drive.v_max / mag
            v_alpha, v_beta = v_alpha * k, v_beta * k
        self._queue.append((self.t + self.drive.t_d, v_alpha, v_beta))
        return v_alpha, v_beta

    def _voltage_at(self, t: float) -> tuple[float, float]:
        while self._queue and self._queue[0][0] <= t + 1e-12:
            _, va, vb = self._queue.pop(0)
            self._v_now = (va, vb)
        return self._v_now

    def _dead_time_ab(self, i_alpha: float, i_beta: float) -> tuple[float, float]:
        if not self.dead_time:
            return 0.0, 0.0
        dv = self.drive.t_dead / self.drive.t_pwm * self.drive.u_dc
        ia = i_alpha
        ib = -0.5 * i_alpha + 0.5 * SQRT3 * i_beta
        ic = -ia - ib
        da, db, dc = (-dv * float(np.sign(i)) for i in (ia, ib, ic))
        m = (da + db + dc) / 3.0              # изолированная нейтраль
        da, db, dc = da - m, db - m, dc - m
        return (2.0 * da - db - dc) / 3.0, (db - dc) / SQRT3

    # динамика
    def _deriv(self, x: np.ndarray, v_ab: tuple[float, float], t: float) -> np.ndarray:
        P = self.params
        i_d, i_q, w_m, th_m = x
        th_e = P.p * th_m + self.theta0
        c, s = math.cos(th_e), math.sin(th_e)
        v_d = c * v_ab[0] + s * v_ab[1]
        v_q = -s * v_ab[0] + c * v_ab[1]
        if self.speed_profile is not None:
            w_m = self.speed_profile(t)
        w_e = P.p * w_m
        did = (v_d - P.R * i_d + w_e * P.Lq * i_q) / P.Ld
        diq = (v_q - P.R * i_q - w_e * (P.Ld * i_d + P.psi_f)) / P.Lq
        te = 1.5 * P.p * (P.psi_f * i_q + (P.Ld - P.Lq) * i_d * i_q)
        dw = 0.0 if self.speed_locked or self.speed_profile is not None else \
            (te - self.load(t) - P.B * w_m) / P.J
        return np.array([did, diq, dw, w_m])

    def _i_ab(self, x: np.ndarray) -> tuple[float, float]:
        th_e = self.params.p * x[3] + self.theta0
        c, s = math.cos(th_e), math.sin(th_e)
        return c * x[0] - s * x[1], s * x[0] + c * x[1]

    def advance(self, duration: float | None = None) -> None:
        """Интегрировать на `duration` (по умолчанию Ts) подшагами RK4."""
        duration = self.drive.ts if duration is None else duration
        n = max(1, round(duration / self.drive.ts * self.drive.substeps))
        h = duration / n
        for _ in range(n):
            v = self._voltage_at(self.t)
            dt_a, dt_b = self._dead_time_ab(*self._i_ab(self.x))
            v_ab = (v[0] + dt_a, v[1] + dt_b)
            x, t = self.x, self.t
            k1 = self._deriv(x, v_ab, t)
            k2 = self._deriv(x + 0.5 * h * k1, v_ab, t + 0.5 * h)
            k3 = self._deriv(x + 0.5 * h * k2, v_ab, t + 0.5 * h)
            k4 = self._deriv(x + h * k3, v_ab, t + h)
            self.x = x + (h / 6.0) * (k1 + 2.0 * k2 + 2.0 * k3 + k4)
            self.t = t + h
            if self.speed_profile is not None:
                self.x[2] = self.speed_profile(self.t)

    def truth(self) -> Truth:
        P = self.params
        i_d, i_q, w_m, th_m = (float(v) for v in self.x)
        ia, ib = self._i_ab(self.x)
        te = 1.5 * P.p * (P.psi_f * i_q + (P.Ld - P.Lq) * i_d * i_q)
        return Truth(self.t, i_d, i_q, w_m, th_m,
                     wrap_2pi(P.p * th_m + self.theta0), P.p * w_m, te, ia, ib)


@dataclass(frozen=True)
class MeasurementModel:
    """Канал тока (§4.3): два фазных тока, третий −a−b, Clarke.

    (а) ``ideal()`` — единичные усиления; (б) ``mismatched()`` — разброс усиления ±2 %
    и смещения. Шум и квантование — общие; seed задаётся прогоном.
    """
    name: str
    gain_a: float = 1.0
    gain_b: float = 1.0
    offset_a: float = 0.0
    offset_b: float = 0.0
    noise_rms: float = 0.02
    full_scale: float = 20.0
    adc_bits: int = 12

    @staticmethod
    def ideal(**kw) -> "MeasurementModel":
        return MeasurementModel("a_ideal_gain", **kw)

    @staticmethod
    def mismatched(**kw) -> "MeasurementModel":
        kw.setdefault("gain_a", 1.02)
        kw.setdefault("gain_b", 0.98)
        kw.setdefault("offset_a", 0.05)
        kw.setdefault("offset_b", -0.03)
        return MeasurementModel("b_gain_offset", **kw)

    @property
    def lsb(self) -> float:
        return 2.0 * self.full_scale / (1 << self.adc_bits)

    def _adc(self, i: float) -> float:
        code = round(i / self.lsb)
        lim = 1 << (self.adc_bits - 1)
        return min(max(code, -lim), lim - 1) * self.lsb

    def sample(self, truth: Truth, rng: np.random.Generator) -> tuple[float, float]:
        ia = truth.i_alpha
        ib = -0.5 * truth.i_alpha + 0.5 * SQRT3 * truth.i_beta
        na, nb = rng.normal(0.0, self.noise_rms, 2) if self.noise_rms > 0 else (0.0, 0.0)
        ma = self._adc(self.gain_a * ia + self.offset_a + na)
        mb = self._adc(self.gain_b * ib + self.offset_b + nb)
        mc = -ma - mb
        return (2.0 * ma - mb - mc) / 3.0, (mb - mc) / SQRT3


def make_rng(seed: int) -> np.random.Generator:
    return np.random.Generator(np.random.PCG64(seed))


@dataclass(frozen=True)
class ObserverOutput:
    theta_e: float
    omega_e: float
    residual: float = 0.0


class Observer(Protocol):
    """Гейт целостности §4: шаг видит только измеримое, истинных координат нет."""

    def step(self, v_ab_applied: tuple[float, float], i_ab_meas: tuple[float, float],
             theta_dq: float, omega_dq: float) -> ObserverOutput: ...


OBSERVER_STEP_PARAMS = ("v_ab_applied", "i_ab_meas", "theta_dq", "omega_dq")


class AnglePll:
    """PLL 2-го порядка по углу (float): вход — измеренный угол, выход θ̂, ω̂."""

    def __init__(self, ts: float, wn: float, zeta: float = 0.7,
                 dtype: np.dtype | type = np.float64):
        self.dtype = np.dtype(dtype)
        self._cast = self.dtype.type
        if self.dtype == np.dtype(np.float32):
            ts, wn, zeta = self._cast(ts), self._cast(wn), self._cast(zeta)
            self.ts = ts
            self.kp = self._cast(self._cast(2.0) * zeta * wn)
            self.ki = self._cast(wn * wn)
            self.theta = self.omega = self.integ = self._cast(0.0)
        else:
            self.ts, self.kp, self.ki = ts, 2.0 * zeta * wn, wn * wn
            self.theta, self.omega, self.integ = 0.0, 0.0, 0.0

    def _wrap_f32(self, value: np.float32, positive: bool = False) -> np.float32:
        d = self._cast
        two_pi = d(2.0 * math.pi)
        if positive:
            return d(np.remainder(value, two_pi))
        pi = d(math.pi)
        wrapped = d(np.remainder(d(value + pi), two_pi) - pi)
        return pi if wrapped == -pi else wrapped

    def update(self, theta_meas: float) -> tuple[float, float]:
        if self.dtype == np.dtype(np.float32):
            d = self._cast
            theta_meas = d(theta_meas)
            err = self._wrap_f32(d(theta_meas - self.theta))
            self.integ = d(self.integ + d(self.ki * err * self.ts))
            self.omega = d(self.kp * err + self.integ)
            theta_now = self._wrap_f32(d(self.theta + d(self.kp * err * self.ts)), True)
            self.theta = self._wrap_f32(d(self.theta + d(self.omega * self.ts)), True)
            return float(theta_now), float(self.omega)
        err = wrap_pi(theta_meas - self.theta)  # self.theta — прогноз на этот отсчёт
        self.integ += self.ki * err * self.ts
        self.omega = self.kp * err + self.integ
        theta_now = wrap_2pi(self.theta + self.kp * err * self.ts)
        self.theta = wrap_2pi(self.theta + self.omega * self.ts)
        return theta_now, self.omega


class FluxObserverO1a:
    """O1a: поток по модели напряжения ψ_s = ∫(v − R·i)dt, ψ_r = ψ_s − L·i,
    подавление DC-смещения LPF-интегратором `1/(s + ω_c)`, `ω_c = max(κ·|ω̂_e|, ω_c,min)`, с коррекцией фазы
    `atan(ω_c/ω̂_e)`, угол — atan2 + PLL.

    ``dc_release`` = (t_on, t_ramp): после t_on подавление линейно снимается до нуля за
    t_ramp — так строится N1: начальный DC потока успевает погаснуть, дальше остаётся
    чистый интегратор, и провал вызывает только смещение тока, а не начальное условие."""

    def __init__(self, params: PmsmParams, ts: float, kappa: float = 0.2,
                 omega_c_min: float = 1.0, pll_wn: float = TWO_PI * 50.0,
                 dc_release: tuple[float, float] | None = None,
                 dtype: np.dtype | type = np.float64):
        self.dtype = np.dtype(dtype)
        self._cast = self.dtype.type
        if self.dtype == np.dtype(np.float32):
            d = self._cast
            self.p, self.ts = params, d(ts)
            self.kappa, self.omega_c_min = d(kappa), d(omega_c_min)
            self.dc_release = tuple(map(d, dc_release)) if dc_release is not None else None
            self.t = d(0.0)
            self.psi = np.zeros(2, dtype=self.dtype)
            self.pll = AnglePll(ts, pll_wn, dtype=self.dtype)
        else:
            self.p, self.ts, self.kappa, self.omega_c_min = params, ts, kappa, omega_c_min
            self.dc_release = dc_release
            self.t = 0.0
            self.psi = [0.0, 0.0]
            self.pll = AnglePll(ts, pll_wn)

    @property
    def omega_c(self) -> float:
        """Правило ТЗ v0.10 §5.6: `ω_c = max(κ·|ω̂_e|, ω_c,min)`, объявлено до прогона."""
        if self.dtype == np.dtype(np.float32):
            d = self._cast
            wc = d(max(d(self.kappa * abs(self.pll.omega)), self.omega_c_min))
            if self.dc_release is not None:
                t_on, t_ramp = self.dc_release
                scale = d(1.0 - d((self.t - t_on) / t_ramp))
                scale = d(min(d(1.0), max(d(0.0), scale)))
                wc = d(wc * scale)
            return wc
        wc = max(self.kappa * abs(self.pll.omega), self.omega_c_min)
        if self.dc_release is None:
            return wc
        t_on, t_ramp = self.dc_release
        return wc * min(1.0, max(0.0, 1.0 - (self.t - t_on) / t_ramp))

    def step(self, v_ab_applied: tuple[float, float], i_ab_meas: tuple[float, float],
             theta_dq: float, omega_dq: float) -> ObserverOutput:
        if self.dtype == np.dtype(np.float32):
            d = self._cast
            v_ab_applied = np.asarray(v_ab_applied, dtype=self.dtype)
            i_ab_meas = np.asarray(i_ab_meas, dtype=self.dtype)
            theta_dq, omega_dq = d(theta_dq), d(omega_dq)
            R, L, h, wc = d(self.p.R), d(self.p.Ld), self.ts, self.omega_c
            for k in (0, 1):
                e = d(v_ab_applied[k] - d(R * i_ab_meas[k]))
                self.psi[k] = d(self.psi[k] + d(h * d(e - d(wc * self.psi[k]))))
            pr_a = d(self.psi[0] - d(L * i_ab_meas[0]))
            pr_b = d(self.psi[1] - d(L * i_ab_meas[1]))
            theta = d(np.arctan2(pr_b, pr_a))
            w = d(self.pll.omega)
            if wc > 0.0 and abs(w) > 1e-6:
                theta = d(theta - d(np.arctan(d(wc / w))))
            th, om = self.pll.update(theta)
            self.t = d(self.t + h)
            resid = d(np.hypot(pr_a, pr_b) - d(self.p.psi_f))
            return ObserverOutput(float(th), float(om), float(resid))
        R, L, h, wc = self.p.R, self.p.Ld, self.ts, self.omega_c
        for k in (0, 1):
            e = v_ab_applied[k] - R * i_ab_meas[k]
            self.psi[k] += h * (e - wc * self.psi[k])
        pr_a = self.psi[0] - L * i_ab_meas[0]
        pr_b = self.psi[1] - L * i_ab_meas[1]
        theta = math.atan2(pr_b, pr_a)
        w = self.pll.omega
        if wc > 0.0 and abs(w) > 1e-6:
            theta -= math.atan(wc / w)
        th, om = self.pll.update(theta)
        self.t += h
        return ObserverOutput(th, om, math.hypot(pr_a, pr_b) - self.p.psi_f)


class FluxObserverO1b:
    """O1b: нелинейный наблюдатель потока класса VESC (Ortega):
    `dx/dt = v − R·i + (γ/2)·(ψf² − |x − L·i|²)·(x − L·i)`, ψ_r = x − L·i, угол — atan2 + PLL.
    `γ = ω_obs/ψf²` — радиальная полоса `ω_obs`. Ошибку `R` компенсирует медленная
    адаптация `R̂` по знаку радиальной невязки при `|ω̂_e|` выше порога."""

    def __init__(self, params: PmsmParams, ts: float, omega_obs: float = TWO_PI * 400.0,
                 pll_wn: float = TWO_PI * 50.0, r_adapt: float = 0.0):
        self.p, self.ts = params, ts
        self.gamma = omega_obs / params.psi_f ** 2
        self.r_hat, self.r_adapt = params.R, r_adapt
        self.x = [params.psi_f, 0.0]
        self.pll = AnglePll(ts, pll_wn)

    def step(self, v_ab_applied: tuple[float, float], i_ab_meas: tuple[float, float],
             theta_dq: float, omega_dq: float) -> ObserverOutput:
        L, h, psi = self.p.Ld, self.ts, self.p.psi_f
        eta = [self.x[k] - L * i_ab_meas[k] for k in (0, 1)]
        err = psi * psi - (eta[0] ** 2 + eta[1] ** 2)
        for k in (0, 1):
            self.x[k] += h * (v_ab_applied[k] - self.r_hat * i_ab_meas[k]
                              + 0.5 * self.gamma * err * eta[k])
        if self.r_adapt and abs(self.pll.omega) > 0.1 * abs(self.p.p * 165.0):
            self.r_hat = max(0.0, self.r_hat - self.r_adapt * err * h)
        eta = [self.x[k] - L * i_ab_meas[k] for k in (0, 1)]
        th, om = self.pll.update(math.atan2(eta[1], eta[0]))
        return ObserverOutput(th, om, err)


def _expm(a: np.ndarray) -> np.ndarray:
    """exp(A) масштабированием и возведением в квадрат (без scipy)."""
    n = max(0, int(math.ceil(math.log2(max(np.abs(a).sum(axis=1).max(), 1e-12)))) + 1)
    b = a / (1 << n)
    out, term = np.eye(a.shape[0]), np.eye(a.shape[0])
    for k in range(1, 12):
        term = term @ b / k
        out = out + term
    for _ in range(n):
        out = out @ out
    return out


class LuenbergerO2:
    """O2-4 / O2-5: нелинейный наблюдатель в форме дискретного EKF (дискретный LQE,
    пересчитываемый вдоль траектории, §5.2), синтез под фактический `Ts`.

    Состояние ведётся в αβ: `[iα, iβ, ω_e, θ_e]` (+ `T_m` для O2-5). При `Ld = Lq` это
    взаимно-однозначно `[Id, Iq, ω, θ_err]` §5 через `θ_err = θ_e − θ_dq`; выход
    `θ̂_e = θ_dq + θ̂_err`. O2-4: `dω/dt = 0` (случайное блуждание), без `J` и `T_m`.
    O2-5: `dω_m/dt = (T_e − T_m)/J`, `dT_m/dt = 0`. Переход — `exp(A·Ts)` якобиана,
    прогноз — RK4 нелинейной модели по `Ts`."""

    def __init__(self, params: PmsmParams, ts: float, with_load: bool = False,
                 omega0: float = 0.0, q_i: float = 1e-2, q_w: float | None = None,
                 q_t: float = 10.0, r_meas: float = 0.02 ** 2):
        # O2-4: ω — случайное блуждание; O2-5: ω по механике, шум только в T_m
        # (q_w = 4e6 в O2-5 при объекте-динамометре расходится, S4/модель (б)).
        if q_w is None:
            q_w = 0.0 if with_load else 4e6
        self.p, self.ts, self.with_load = params, ts, with_load
        n = 5 if with_load else 4
        self.x = np.zeros(n)
        self.x[2] = omega0
        self.P = np.diag([1.0, 1.0, (abs(omega0) + 100.0) ** 2, math.pi ** 2]
                         + ([10.0] if with_load else []))
        q = [q_i, q_i, q_w, 0.0] + ([q_t] if with_load else [])
        self.Q = np.diag(q) * ts
        self.Rm = np.eye(2) * r_meas
        self.H = np.zeros((2, n))
        self.H[0, 0] = self.H[1, 1] = 1.0
        self.rho_log: list[float] | None = None
        self.rho_eig_log: list[list[float]] | None = None

    def _f(self, x: np.ndarray, v: tuple[float, float]) -> np.ndarray:
        P = self.p
        ia, ib, w, th = x[0], x[1], x[2], x[3]
        s, c = math.sin(th), math.cos(th)
        dx = np.zeros_like(x)
        dx[0] = (v[0] - P.R * ia + w * P.psi_f * s) / P.Ld
        dx[1] = (v[1] - P.R * ib - w * P.psi_f * c) / P.Ld
        dx[3] = w
        if self.with_load:
            iq = -ia * s + ib * c
            dx[2] = P.p * (1.5 * P.p * P.psi_f * iq - x[4]) / P.J
        return dx

    def _jac(self, x: np.ndarray) -> np.ndarray:
        P = self.p
        ia, ib, w, th = x[0], x[1], x[2], x[3]
        s, c = math.sin(th), math.cos(th)
        n = len(x)
        a = np.zeros((n, n))
        a[0, 0] = a[1, 1] = -P.R / P.Ld
        a[0, 2], a[0, 3] = P.psi_f * s / P.Ld, w * P.psi_f * c / P.Ld
        a[1, 2], a[1, 3] = -P.psi_f * c / P.Ld, w * P.psi_f * s / P.Ld
        a[3, 2] = 1.0
        if self.with_load:
            k = P.p * 1.5 * P.p * P.psi_f / P.J
            a[2, 0], a[2, 1] = -k * s, k * c
            a[2, 3] = k * (-ia * c - ib * s)
            a[2, 4] = -P.p / P.J
        return a

    def step(self, v_ab_applied: tuple[float, float], i_ab_meas: tuple[float, float],
             theta_dq: float, omega_dq: float) -> ObserverOutput:
        h, x = self.ts, self.x
        k1 = self._f(x, v_ab_applied)
        k2 = self._f(x + 0.5 * h * k1, v_ab_applied)
        k3 = self._f(x + 0.5 * h * k2, v_ab_applied)
        k4 = self._f(x + h * k3, v_ab_applied)
        F = _expm(self._jac(x) * h)
        x = x + h / 6.0 * (k1 + 2 * k2 + 2 * k3 + k4)
        Pm = F @ self.P @ F.T + self.Q
        y = np.asarray(i_ab_meas) - x[:2]
        S = Pm[:2, :2] + self.Rm
        det = S[0, 0] * S[1, 1] - S[0, 1] * S[1, 0]
        s_inv = np.array([[S[1, 1], -S[0, 1]], [-S[1, 0], S[0, 0]]]) / det
        K = Pm[:, :2] @ s_inv
        if self.rho_log is not None:
            F_error = (np.eye(len(x)) - K @ self.H) @ F
            eig_abs = np.sort(np.abs(np.linalg.eigvals(F_error)))[::-1]
            self.rho_log.append(float(eig_abs[0]))
            if self.rho_eig_log is not None:
                self.rho_eig_log.append(eig_abs.tolist())
        x = x + K @ y
        self.P = (np.eye(len(x)) - K @ self.H) @ Pm
        x[3] = wrap_2pi(x[3])
        self.x = x
        theta_err = wrap_pi(x[3] - theta_dq)
        return ObserverOutput(wrap_2pi(theta_dq + theta_err), float(x[2]), float(y @ y))


# Матрица обратной связи наблюдателя (65) статьи, рис. 7, 8, 10–12 (Аккерман, SimInTech).
ARTICLE_J = np.array([[11029.5, -23990.4], [199.867, 13619.5], [-4613.59, -64708.1],
                      [377.255, 478.522], [1837.58, 24356.1]])


def article_linear_a(P: PmsmParams, omega_m: float, iq: float = 0.0, F: float = 0.0
                     ) -> np.ndarray:
    """Матрица A (61) статьи в точке `x_o = [0, iq, ω_m, 0, T_m]`, состояние
    `[I_d, I_q, ω_m, θ_error, T_m]`."""
    p, psi = P.p, P.psi_f
    a = np.zeros((5, 5))
    a[0] = [-P.R / P.Ld, p * P.Lq / P.Ld * omega_m, p * P.Lq / P.Ld * iq,
            p / P.Ld * omega_m * psi, 0.0]
    a[1] = [-p * P.Ld / P.Lq * omega_m, -P.R / P.Lq, -p / P.Lq * psi, 0.0, 0.0]
    a[2] = [1.5 * p / P.J * iq * (P.Ld - P.Lq), 1.5 * p / P.J * psi, -F / P.J,
            0.0, -1.0 / P.J]
    return a


ARTICLE_C = np.hstack([np.eye(2), np.zeros((2, 3))])


O0_KP_STD, O0_KI_STD = 500_000, 5_000            # FOC_DEFAULT_PLL_KP/KI (foc.c)
O0R_KP, O0R_KI = 30_064_771, 674_652             # O0-R: f_n = 25 Гц, ζ = 0.7 (§5)
_Q32 = float(1 << 32)


class O0Adapter:
    """O0/O0-R на объекте статьи: C-код `BEMF_Update`+`PLL_Update` как есть, параметры
    BEMF — модели алгоритма. Напряжение в Q15 от `U_DC` (32768 = U_DC, как `prev_valpha`
    в `foc.c`), ток в мА; угол — `PLL_GetFluxTheta`, скорость — `omega_q31` за цикл."""

    def __init__(self, lib: ctypes.CDLL, params: PmsmParams, drive: DriveConfig,
                 kp: int = O0_KP_STD, ki: int = O0_KI_STD):
        self.lib, self.drive = lib, drive
        self.obs, self.pll = BEMFObserver(), PLL()
        self.vdc_mv = int(round(drive.u_dc * 1000))
        lib.BEMF_Init(ctypes.byref(self.obs), int(round(params.R * 1000)),
                      int(round(params.Ld * 1e6)), int(round(drive.ts * 1e6)), self.vdc_mv)
        lib.PLL_Init(ctypes.byref(self.pll), kp, ki)

    def _q15(self, v: float) -> int:
        return max(-32768, min(32767, int(round(v / self.drive.u_dc * 32768.0))))

    def step(self, v_ab_applied: tuple[float, float], i_ab_meas: tuple[float, float],
             theta_dq: float, omega_dq: float) -> ObserverOutput:
        lib, obs, pll = self.lib, ctypes.byref(self.obs), ctypes.byref(self.pll)
        lib.BEMF_Update(obs, self._q15(v_ab_applied[0]), self._q15(v_ab_applied[1]),
                        int(round(i_ab_meas[0] * 1000)), int(round(i_ab_meas[1] * 1000)))
        lib.PLL_Update(pll, self.obs.emf_alpha, self.obs.emf_beta)
        theta = (lib.PLL_GetFluxTheta(pll) & 0xFFFFFFFF) * TWO_PI / _Q32
        omega = lib.PLL_GetSpeed(pll) * TWO_PI / _Q32 / self.drive.ts
        return ObserverOutput(theta, omega, float(lib.BEMF_GetMagnitude(obs)))


def make_n1(params: PmsmParams, ts: float) -> FluxObserverO1a:
    """N1 (§5): O1a без подавления DC-смещения — негативный контроль; подавление
    снимается за 50–150 мс, после этого — чистый интегратор."""
    return FluxObserverO1a(params, ts, dc_release=(0.05, 0.1))


class DqCurrentController:
    """ПИ токов в dq с развязкой; полоса `omega_cc`, параметры — модели алгоритма."""

    def __init__(self, params: PmsmParams, ts: float, omega_cc: float = TWO_PI * 100.0):
        self.p, self.ts = params, ts
        self.kp_d, self.ki_d = params.Ld * omega_cc, params.R * omega_cc
        self.kp_q, self.ki_q = params.Lq * omega_cc, params.R * omega_cc
        self.int_d = self.int_q = 0.0

    def feedforward(self, i_dq: tuple[float, float],
                    omega_e: float) -> tuple[float, float]:
        i_d, i_q = i_dq
        return (-omega_e * self.p.Lq * i_q,
                omega_e * (self.p.Ld * i_d + self.p.psi_f))

    def update(self, i_dq: tuple[float, float], ref_dq: tuple[float, float],
               omega_e: float) -> tuple[float, float]:
        ed, eq = ref_dq[0] - i_dq[0], ref_dq[1] - i_dq[1]
        self.int_d += self.ki_d * ed * self.ts
        self.int_q += self.ki_q * eq * self.ts
        ff_d, ff_q = self.feedforward(i_dq, omega_e)
        vd = self.kp_d * ed + self.int_d + ff_d
        vq = self.kp_q * eq + self.int_q + ff_q
        return vd, vq


def park(a: float, b: float, th: float) -> tuple[float, float]:
    c, s = math.cos(th), math.sin(th)
    return c * a + s * b, -s * a + c * b


def inv_park(d: float, q: float, th: float) -> tuple[float, float]:
    c, s = math.cos(th), math.sin(th)
    return c * d - s * q, s * d + c * q


def effective_voltage(log: list[tuple[float, float]], k: int, drive: DriveConfig
                      ) -> tuple[float, float]:
    """Среднее напряжение на интервале [t_{k−1}, t_k] по журналу команд и номинальной
    `t_d` — то, что известно алгоритму (не истина объекта)."""
    ts, td = drive.ts, drive.t_d
    acc_a = acc_b = 0.0
    n = 8
    for j in range(n):
        t = (k - 1 + (j + 0.5) / n) * ts
        idx = math.floor((t - td) / ts + 1e-12)
        if 0 <= idx < len(log):
            acc_a += log[idx][0]
            acc_b += log[idx][1]
    return acc_a / n, acc_b / n


@dataclass
class RunResult:
    t: np.ndarray
    theta_e: np.ndarray
    omega_e: np.ndarray
    theta_hat: dict[str, np.ndarray]
    omega_hat: dict[str, np.ndarray]

    def e_theta(self, name: str) -> np.ndarray:
        return angle_error(self.theta_e, self.theta_hat[name])


def _frame_inputs(plant: PmsmPlant, meas: MeasurementModel, rng: np.random.Generator,
                  log: list[tuple[float, float]], k: int
                  ) -> tuple[Truth, tuple[float, float], tuple[float, float]]:
    tr = plant.truth()
    i_ab = meas.sample(tr, rng)
    return tr, i_ab, effective_voltage(log, k, plant.drive)


def _controller_frame(plant: PmsmPlant, ctrl: DqCurrentController,
                      log: list[tuple[float, float]], i_ab: tuple[float, float],
                      theta_ctrl: float, omega_ctrl: float,
                      ref_dq: tuple[float, float]) -> tuple[tuple[float, float], bool]:
    drive = plant.drive
    i_dq = park(*i_ab, theta_ctrl)
    v_dq = ctrl.update(i_dq, ref_dq, omega_ctrl)
    v_ab = inv_park(*v_dq, theta_ctrl + omega_ctrl * (drive.t_d + 0.5 * drive.ts))
    clamped = math.hypot(*v_ab) > drive.v_max
    log.append(plant.command(*v_ab))
    plant.advance()
    return i_dq, clamped


def _metric_theta(tr: Truth) -> float:
    return tr.theta_e


TRACE_B_COLUMNS = (
    "t", "mode", "theta_e", "omega_e", "theta_hat", "omega_hat", "omega_f",
    "id_true", "iq_true", "id_ctrl", "iq_ctrl", "id_ref", "iq_ref",
    "spd_integ", "spd_out", "e_theta_deg", "omega_ctrl", "omega_pi_feedback",
)


class SpeedFilter:
    def __init__(self, omega0: float, ts: float, cutoff_hz: float = 30.0):
        self.alpha = 1.0 - math.exp(-2.0 * math.pi * cutoff_hz * ts)
        self.value = float(omega0)

    def update(self, omega: float) -> float:
        self.value += self.alpha * (omega - self.value)
        return self.value


def _preserve_current_controller_output(
        ctrl: DqCurrentController, i_ab: tuple[float, float],
        theta_old: float, omega_old: float,
        theta_new: float, omega_new: float) -> None:
    ff_old = ctrl.feedforward(park(*i_ab, theta_old), omega_old)
    ff_new = ctrl.feedforward(park(*i_ab, theta_new), omega_new)
    u_d, u_q = ctrl.int_d + ff_old[0], ctrl.int_q + ff_old[1]
    angle = theta_old - theta_new
    c, s = math.cos(angle), math.sin(angle)
    ctrl.int_d = c * u_d - s * u_q - ff_new[0]
    ctrl.int_q = s * u_d + c * u_q - ff_new[1]


def run_observer_only(plant: PmsmPlant, meas: MeasurementModel, seed: int,
                      observers: dict[str, Observer], frames: int,
                      iq_ref: Callable[[float], float] = lambda t: 0.0,
                      ctrl_params: PmsmParams | None = None,
                      iq_cmd: Callable[[Truth], float] | None = None) -> RunResult:
    """P0.5-A: FOC по истинному углу, кандидаты параллельно (§6). θ_dq/ω_dq, которые
    получает наблюдатель, — его собственная предыдущая оценка, не угол FOC."""
    drive, rng = plant.drive, make_rng(seed)
    ctrl = DqCurrentController(ctrl_params or plant.params, drive.ts)
    log: list[tuple[float, float]] = []
    own = {n: (0.0, 0.0) for n in observers}
    th_hat = {n: np.empty(frames) for n in observers}
    om_hat = {n: np.empty(frames) for n in observers}
    t_arr, th_arr, om_arr = np.empty(frames), np.empty(frames), np.empty(frames)
    for k in range(frames):
        tr, i_ab, v_eff = _frame_inputs(plant, meas, rng, log, k)
        for name, obs in observers.items():
            out = obs.step(v_eff, i_ab, *own[name])
            own[name] = (out.theta_e, out.omega_e)
            th_hat[name][k], om_hat[name][k] = out.theta_e, out.omega_e
        t_arr[k], th_arr[k], om_arr[k] = tr.t, tr.theta_e, tr.omega_e
        iq = iq_cmd(tr) if iq_cmd is not None else iq_ref(tr.t)
        _controller_frame(plant, ctrl, log, i_ab, tr.theta_e, tr.omega_e, (0.0, iq))
    return RunResult(t_arr, th_arr, om_arr, th_hat, om_hat)


def run_sensorless(plant: PmsmPlant, meas: MeasurementModel, seed: int,
                   observer: Observer, frames: int, start: str,
                   iq_ref: Callable[[float], float] | None = None,
                   speed_ref: float | Callable[[float], float] | None = None,
                   scenario: Scenario | None = None,
                   ctrl_params: PmsmParams | None = None,
                   transition: str = "v012", record_trace: bool = False,
                   omega_m0: float | None = None) -> dict[str, Any]:
    """P0.5-B: the TZ residual gate is omitted because residuals are not comparable.
    v0.13 routes raw ω̂ to gates/SL FOC and keeps filtered speed-PI feedback.
    `iq_step_at_switch_a` is 0 by construction for IF→SL in v0.12/v0.13."""
    if start not in ("if", "enc"):
        raise ValueError("start must be 'if' or 'enc'")
    if transition not in ("v011", "v012", "v013"):
        raise ValueError("transition must be 'v011', 'v012', or 'v013'")
    raw_omega_routing = transition in ("v011", "v013")
    v012_handoff = transition in ("v012", "v013")
    drive = plant.drive
    rng = make_rng(seed)
    ctrl = DqCurrentController(ctrl_params or plant.params, drive.ts)
    log: list[tuple[float, float]] = []
    own = (0.0, 0.0)
    speed_pi: SpeedPi | None = None
    speed_target = 0.5 * N_MAX if speed_ref is None else speed_ref
    mode = start
    gate_count = fallback_count = n_fallbacks = 0
    t_switch = math.nan
    e_theta_at_switch = math.nan
    omega_if_at_switch = math.nan
    first_switch_t = math.nan
    speed_switch_t = math.nan
    speed_reference_start = math.nan
    id0_switch = 0.0
    iq_step_at_switch = math.nan
    i_ref_ab_step_at_switch = math.nan
    switch_iq0 = math.nan
    switch_i_true_d = switch_i_true_q = math.nan
    first_switch_k: int | None = None
    last_ref_ab: tuple[float, float] | None = None
    omega_if = 0.0
    theta_if = wrap_2pi(plant.theta0)
    commanded_omega_m0 = omega_m0
    if commanded_omega_m0 is None:
        commanded_omega_m0 = (scenario.profile(0.0)
                              if scenario is not None and scenario.profile is not None
                              else 0.0)
    omega_filter = SpeedFilter(plant.params.p * commanded_omega_m0, drive.ts)
    t_arr = np.empty(frames)
    theta_true_arr, omega_true_arr = np.empty(frames), np.empty(frames)
    theta_hat_arr, omega_hat_arr = np.empty(frames), np.empty(frames)
    omega_f_arr = np.empty(frames)
    omega_m_arr = np.empty(frames)
    id_true_arr = np.empty(frames)
    iq_true_arr, iq_ctrl_arr = np.empty(frames), np.empty(frames)
    clamp_arr = np.zeros(frames, dtype=bool)
    fallback_t: list[float] = []
    fallback_omega_e: list[float] = []
    trace_rows: list[list[float | str]] | None = [] if record_trace else None
    snapshot_history: list[list[float | str]] = []
    switch_snapshot: list[list[float | str]] = []

    for k in range(frames):
        tr, i_ab, v_eff = _frame_inputs(plant, meas, rng, log, k)
        theta_true = _metric_theta(tr)
        out = observer.step(v_eff, i_ab, *own)
        own = (out.theta_e, out.omega_e)
        omega_f = omega_filter.update(out.omega_e)
        omega_f_arr[k] = omega_f
        mode_before = mode
        if mode_before == "if":
            theta_ctrl_old = theta_if
            omega_ctrl_old = omega_if
        elif mode_before == "enc":
            theta_ctrl_old = theta_true
            omega_ctrl_old = tr.omega_e
        else:
            theta_ctrl_old = out.theta_e
            omega_ctrl_old = out.omega_e if raw_omega_routing else omega_f

        switched_now = False
        if mode == "if":
            theta_ctrl, omega_ctrl = theta_if, omega_if
            gate_omega = out.omega_e if raw_omega_routing else omega_f
            if (omega_if >= 0.75 * 132.0
                    and abs(gate_omega - omega_if) < 0.1 * omega_if):
                gate_count += 1
            else:
                gate_count = 0
            if gate_count >= 50:
                mode = "sl"
                switched_now = True
        elif mode == "enc":
            theta_ctrl, omega_ctrl = theta_true, tr.omega_e
            gate_omega = out.omega_e if raw_omega_routing else omega_f
            if (tr.t >= 0.1
                    and abs(wrap_pi(theta_true - out.theta_e)) < math.radians(10.0)
                    and abs(gate_omega - tr.omega_e) < 0.05 * abs(tr.omega_e) + 5.0):
                gate_count += 1
            else:
                gate_count = 0
            if gate_count >= 50:
                mode = "sl"
                switched_now = True

        if switched_now:
            first_switch = math.isnan(t_switch)
            switch_idq0 = park(*i_ab, out.theta_e)
            if first_switch:
                t_switch = first_switch_t = tr.t
                e_theta_at_switch = abs(math.degrees(wrap_pi(theta_true - out.theta_e)))
                switch_iq0 = switch_idq0[1]
                switch_i_true_d, switch_i_true_q = tr.i_d, tr.i_q
            if start == "if":
                omega_if_at_switch = omega_if
                if transition == "v011":
                    speed_pi = SpeedPi(omega_if / plant.params.p, drive.ts)
                    speed_pi.integ = 5.0
                else:
                    speed_reference_start = omega_f / plant.params.p
                    speed_switch_t = tr.t
                    id0_switch = switch_idq0[0]
                    speed_pi = _sensorless_speed_pi(
                        ctrl_params or plant.params, drive.ts, speed_reference_start)
                    e_omega = speed_reference_start - omega_f / plant.params.p
                    speed_pi.integ = min(
                        speed_pi.iq_max,
                        max(-speed_pi.iq_max, switch_idq0[1] - speed_pi.kp * e_omega),
                    )
            gate_count = 0

        if mode == "sl" and not switched_now:
            if start == "if":
                fallback_speed = out.omega_e if raw_omega_routing else omega_f
                if fallback_speed < 0.6 * 132.0:
                    fallback_count += 1
                else:
                    fallback_count = 0
                if fallback_count >= 10:
                    mode = "if"
                    n_fallbacks += 1
                    fallback_t.append(tr.t)
                    fallback_omega_e.append(tr.omega_e)
                    theta_if = wrap_2pi(out.theta_e)
                    omega_if = max(fallback_speed, 0.0)
                    fallback_count = gate_count = 0
                    theta_ctrl, omega_ctrl = theta_if, omega_if
                else:
                    theta_ctrl = out.theta_e
                    omega_ctrl = out.omega_e if raw_omega_routing else omega_f
            else:
                if abs(wrap_pi(theta_true - out.theta_e)) > math.radians(30.0):
                    fallback_count += 1
                else:
                    fallback_count = 0
                if fallback_count >= 10:
                    mode = "enc"
                    n_fallbacks += 1
                    fallback_count = gate_count = 0
                    theta_ctrl, omega_ctrl = theta_true, tr.omega_e
                else:
                    theta_ctrl = out.theta_e
                    omega_ctrl = out.omega_e if raw_omega_routing else omega_f
        elif mode == "sl":
            theta_ctrl = out.theta_e
            omega_ctrl = out.omega_e if raw_omega_routing else omega_f
        elif mode == "enc":
            theta_ctrl, omega_ctrl = theta_true, tr.omega_e
        else:
            theta_ctrl, omega_ctrl = theta_if, omega_if

        if v012_handoff and mode != mode_before:
            _preserve_current_controller_output(
                ctrl, i_ab, theta_ctrl_old, omega_ctrl_old, theta_ctrl, omega_ctrl)

        id_ref = 0.0
        spd_out = math.nan
        omega_pi_feedback = math.nan
        if mode == "if":
            ref_dq = (0.0, 5.0)
        elif start == "if" and speed_pi is not None:
            if transition == "v011":
                target = speed_target(tr.t) if callable(speed_target) else speed_target
                elapsed = max(0.0, tr.t - first_switch_t)
                reference = omega_if_at_switch / plant.params.p + (
                    target - omega_if_at_switch / plant.params.p) * min(1.0, elapsed / 0.5)
                omega_pi_feedback = omega_ctrl / plant.params.p
                iq = speed_pi.update_speed(omega_pi_feedback, reference)
            else:
                target = speed_target(tr.t) if callable(speed_target) else speed_target
                elapsed = max(0.0, tr.t - speed_switch_t)
                reference = speed_reference_start + (
                    target - speed_reference_start) * min(1.0, elapsed / 0.5)
                omega_pi_feedback = omega_f / plant.params.p
                iq = speed_pi.update_speed(omega_pi_feedback, reference)
                id_ref = id0_switch * max(0.0, 1.0 - elapsed / 0.05)
            spd_out = iq
            ref_dq = (id_ref, iq)
        else:
            ref_dq = (0.0, (iq_ref or (lambda _t: IQ_RUN))(tr.t))

        if switched_now and first_switch:
            iq_step_at_switch = abs(ref_dq[1] - switch_iq0)
            if last_ref_ab is not None:
                ref_ab = inv_park(*ref_dq, theta_ctrl)
                i_ref_ab_step_at_switch = math.hypot(
                    ref_ab[0] - last_ref_ab[0], ref_ab[1] - last_ref_ab[1])
        i_dq, clamp_arr[k] = _controller_frame(
            plant, ctrl, log, i_ab, theta_ctrl, omega_ctrl, ref_dq)
        t_arr[k] = tr.t
        theta_true_arr[k], omega_true_arr[k] = theta_true, tr.omega_e
        theta_hat_arr[k], omega_hat_arr[k] = out.theta_e, out.omega_e
        omega_m_arr[k] = tr.omega_m
        id_true_arr[k] = tr.i_d
        iq_true_arr[k], iq_ctrl_arr[k] = tr.i_q, i_dq[1]

        trace_row: list[float | str] = [
            tr.t, mode, theta_true, tr.omega_e, out.theta_e, out.omega_e, omega_f,
            tr.i_d, tr.i_q, i_dq[0], i_dq[1], ref_dq[0], ref_dq[1],
            speed_pi.integ if speed_pi is not None else math.nan, spd_out,
            math.degrees(wrap_pi(theta_true - out.theta_e)),
            omega_ctrl, omega_pi_feedback,
        ]
        if trace_rows is not None:
            trace_rows.append(trace_row)
        if first_switch_k is None:
            if switched_now:
                first_switch_k = k
                switch_snapshot = snapshot_history + [trace_row]
            else:
                snapshot_history.append(trace_row)
                if len(snapshot_history) > 5:
                    del snapshot_history[0]
        elif k <= first_switch_k + 25:
            switch_snapshot.append(trace_row)

        last_ref_ab = inv_park(*ref_dq, theta_ctrl)

        if start == "if" and mode == "if":
            theta_if = wrap_2pi(theta_if + omega_if * drive.ts)
            omega_if = min(132.0, omega_if + 132.0 / 0.5 * drive.ts)

    switched = not math.isnan(t_switch)
    nan = math.nan
    if switched:
        e_theta = angle_error(theta_true_arr, theta_hat_arr)
        if start == "if":
            window = t_arr >= t_switch + 0.2
        else:
            window = t_arr >= t_switch + 0.1
            if scenario is not None:
                window &= t_arr >= scenario.t_win
                window &= np.abs(omega_true_arr) >= plant.params.p * scenario.w_win
        rms = float(np.degrees(np.sqrt(np.mean(e_theta[window] ** 2)))) if np.any(window) else nan
        p95 = float(np.degrees(np.percentile(np.abs(e_theta[window]), 95))) if np.any(window) else nan
        max_error = float(np.degrees(np.max(np.abs(e_theta[window])))) if np.any(window) else nan
        omega_error = omega_hat_arr[window] - omega_true_arr[window]
        rms_omega = float(np.sqrt(np.mean(omega_error ** 2))) if np.any(window) else nan
        sigma_omega_hat = float(np.std(omega_error)) if np.any(window) else nan
        sigma_omega_f = (float(np.std(omega_f_arr[window] - omega_true_arr[window]))
                         if np.any(window) else nan)
        mean_iq_ctrl = float(np.mean(iq_ctrl_arr[window])) if np.any(window) else 0.0
        kt = (float(np.mean(iq_true_arr[window])) / mean_iq_ctrl
              if np.any(window) and abs(mean_iq_ctrl) > 1e-12 else nan)
        clamp_fraction = float(np.mean(clamp_arr[window])) if np.any(window) else nan
        post_switch = (t_arr >= t_switch) & (t_arr < t_switch + 0.05)
        max_50ms = (float(np.degrees(np.max(np.abs(e_theta[post_switch])))
                          if np.any(post_switch) else nan))
        success = n_fallbacks == 0 and math.isfinite(rms) and rms <= 10.0
        final_omega_m = float(plant.truth().omega_m)
    else:
        rms = p95 = max_error = rms_omega = kt = clamp_fraction = max_50ms = nan
        sigma_omega_hat = sigma_omega_f = nan
        success = False
        final_omega_m = nan

    omega_m_window = t_arr >= t_arr[-1] - 0.3 if frames else np.zeros(0, dtype=bool)
    omega_m_p2p = float(np.ptp(omega_m_arr[omega_m_window])) if np.any(omega_m_window) else nan
    if first_switch_k is not None:
        excursion_end = min(frames, first_switch_k + round(0.010 / drive.ts) + 1)
        di = id_true_arr[first_switch_k:excursion_end] - switch_i_true_d
        dq = iq_true_arr[first_switch_k:excursion_end] - switch_i_true_q
        iq_true_excursion = float(np.max(np.hypot(di, dq)))
    else:
        iq_true_excursion = nan
    result: dict[str, Any] = {
        "switched": switched,
        "t_switch": t_switch,
        "n_fallbacks": n_fallbacks,
        "e_theta_at_switch_deg": e_theta_at_switch,
        "e_theta_max_50ms_deg": max_50ms,
        "rms_e_theta_deg": rms,
        "p95_e_theta_deg": p95,
        "max_e_theta_deg": max_error,
        "rms_e_omega_rad_s": rms_omega,
        "K_T": kt,
        "voltage_clamp_fraction": clamp_fraction,
        "success": success,
        "omega_if_at_switch": omega_if_at_switch,
        "final_omega_m": final_omega_m,
        "final_mode": mode,
        "iq_step_at_switch_a": iq_step_at_switch,
        "i_ref_ab_step_at_switch_a": i_ref_ab_step_at_switch,
        "sigma_omega_hat": sigma_omega_hat,
        "sigma_omega_f": sigma_omega_f,
        "omega_m_p2p_last_0_3s": omega_m_p2p,
        "i_dq_true_excursion_10ms_a": iq_true_excursion,
        "fallback_t": fallback_t,
        "fallback_omega_e": fallback_omega_e,
        "switch_snapshot_columns": list(TRACE_B_COLUMNS),
        "switch_snapshot": switch_snapshot,
    }
    if trace_rows is not None:
        result["trace_b"] = {
            column: np.asarray([row[i] for row in trace_rows],
                               dtype=str if column == "mode" else float)
            for i, column in enumerate(TRACE_B_COLUMNS)
        }
    return result


class ArticleObserverO2J:
    """O2-J (контрольный вариант S9, вне ранжирования): наблюдатель (65) статьи с её
    постоянной `J` (рис. 7–12). Явный `f` + неявная инжекция
    `(I + Ts·J·C)·x⁺ = x⁻ + Ts·J·y` (§5.2: только контроль, не результат).
    Своя система dq с углом `φ`; после шага `θ̂_err` переносится в `φ`
    (поворот `Î_d, Î_q`), так что `θ̂_e = φ`."""

    def __init__(self, params: PmsmParams, ts: float, omega_m0: float = 0.0,
                 j: np.ndarray = ARTICLE_J):
        self.p, self.ts = params, ts
        self.J = j
        self.x = np.array([0.0, 0.0, omega_m0, 0.0, 0.0])
        self.phi = 0.0
        self.m_inv = np.linalg.inv(np.eye(5) + ts * j @ ARTICLE_C)
        self.rho_log: list[float] | None = None
        self.rho_eig_log: list[list[float]] | None = None

    def _f(self, x: np.ndarray, u: tuple[float, float]) -> np.ndarray:
        P = self.p
        i_d, i_q, w, th, tm = x
        s, c = math.sin(th), math.cos(th)
        te = 1.5 * P.p * (i_d * i_q * (P.Ld - P.Lq) + P.psi_f * (i_q * c - i_d * s))
        return np.array([
            (-P.R * i_d + P.p * P.Lq * w * i_q + P.p * w * P.psi_f * s + u[0]) / P.Ld,
            (-P.R * i_q - P.p * P.Ld * w * i_d - P.p * w * P.psi_f * c + u[1]) / P.Lq,
            (te - P.B * w - tm) / P.J, 0.0, 0.0])

    def _jac(self, x: np.ndarray, u: tuple[float, float]) -> np.ndarray:
        P = self.p
        i_d, i_q, w, th, _tm = x
        s, c = math.sin(th), math.cos(th)
        p = P.p
        a = np.zeros((5, 5))
        a[0] = (-P.R / P.Ld, p * P.Lq * w / P.Ld,
                p * (P.Lq * i_q + P.psi_f * s) / P.Ld,
                p * w * P.psi_f * c / P.Ld, 0.0)
        a[1] = (-p * P.Ld * w / P.Lq, -P.R / P.Lq,
                -p * (P.Ld * i_d + P.psi_f * c) / P.Lq,
                p * w * P.psi_f * s / P.Lq, 0.0)
        a[2] = (1.5 * p * i_q * (P.Ld - P.Lq) - 1.5 * p * P.psi_f * s,
                1.5 * p * i_d * (P.Ld - P.Lq) + 1.5 * p * P.psi_f * c,
                -P.B, -1.5 * p * P.psi_f * (i_q * s + i_d * c),
                -1.0)
        a[2] *= 1.0 / P.J
        return a

    def step(self, v_ab_applied: tuple[float, float], i_ab_meas: tuple[float, float],
             theta_dq: float, omega_dq: float) -> ObserverOutput:
        h = self.ts
        y = np.array(park(*i_ab_meas, self.phi))
        u = park(*v_ab_applied, self.phi)
        if self.rho_log is not None:
            F_error = self.m_inv @ (np.eye(5) + h * self._jac(self.x, u))
            eig_abs = np.sort(np.abs(np.linalg.eigvals(F_error)))[::-1]
            self.rho_log.append(float(eig_abs[0]))
            if self.rho_eig_log is not None:
                self.rho_eig_log.append(eig_abs.tolist())
        x = self.m_inv @ (self.x + h * self._f(self.x, u) + h * self.J @ y)
        resid = float(np.sum((y - x[:2]) ** 2))
        c, s = math.cos(x[3]), math.sin(x[3])
        x[0], x[1] = c * x[0] + s * x[1], -s * x[0] + c * x[1]
        theta = wrap_2pi(self.phi + x[3])
        x[3] = 0.0
        self.x = x
        w_e = self.p.p * float(x[2])
        self.phi = wrap_2pi(theta + w_e * h)
        return ObserverOutput(theta, w_e, resid)


# --- сценарии §6 (P0.5-A), объявлены до прогона ------------------------------------

N_MAX = 165.0                       # ω_m точки статьи = n_max стенда (§2)
IQ_RUN = 5.0
RANKED = ("O0", "O1a", "O1b", "O2-4", "O2-5")
DIAGNOSTIC = ("O0-R", "N1", "O2-J")
MISMATCH_GRID = tuple((r, psi) for r in (0.7, 1.0, 1.3) for psi in (0.7, 1.0, 1.3))
# Declared 400 Hz f_slow alignment: scale only q_w for O2-4 and q_t for O2-5.
O2_4_400_SCALE = 1.1e6
O2_4_400_REACHABLE = False
# Highest sample on one machine; at s = 1.1e6 f_slow is platform-dependent (≈99.8 Hz elsewhere).
O2_4_400_MAX_F_SLOW_HZ = 141.53685700955032
O2_5_400_SCALE = 1.0e8
O2_5_400_REACHABLE = False
O2_5_400_MAX_F_SLOW_HZ = 92.58751386657742
O2_ALIGN_CANDIDATES = ("O2-4", "O2-4@400", "O2-5", "O2-5@400")
S2_SPEEDS = (2, 5, 10, 15, 20, 30)          # % n_max
RANK_SCENARIOS = tuple(f"S2-{k}" for k in S2_SPEEDS) + (
    "S3", "S4", "S5", "S6", "S7", "S9-50", "S9-150")
GRID_20 = tuple((r, psi) for r in (0.8, 1.0, 1.2) for psi in (0.8, 1.0, 1.2))
BELOW_OBSERVABILITY = ("S2-2",)            # отдельная строка, в минимум не входит
DOUBLE_SEEDS = ("S2-2", "S2-5")            # 2× seed: 1 seed из 10 = 10 % метрики


def seeds_for(scen: str, seeds: int) -> int:
    return 2 * seeds if scen in DOUBLE_SEEDS else seeds


def window_info(sc: "Scenario") -> dict:
    """Тип окна: `steady` — установившийся режим, `traj` — RMS по траектории (рампа)."""
    if sc.profile is None or sc.w_win == 0.0 and sc.profile(0.0) == sc.profile(sc.duration):
        w = abs(sc.profile(0.0)) if sc.profile is not None else N_MAX
        revs = (sc.duration - sc.t_win) * PmsmParams().p * w / TWO_PI
        return {"type": "steady", "el_revs": round(revs, 3)}
    return {"type": "traj", "w_win_rad_s": sc.w_win}
LOCK_DEG = 10.0
MEAS_MODELS = ("a", "b")


@dataclass(frozen=True)
class Scenario:
    """Сценарий P0.5-A. `profile` — скорость вала от динамометра (None — вал свободен,
    скорость держит ПИ по истинной скорости); окно метрик — `t ≥ t_win` и
    `|ω_m| ≥ w_win`."""
    name: str
    duration: float
    t_win: float
    profile: Callable[[float], float] | None
    iq: Callable[[float], float] = lambda t: IQ_RUN
    load: Callable[[float], float] | None = None
    w_win: float = 0.0


def _ramp(t0: float, t1: float, w0: float, w1: float) -> Callable[[float], float]:
    return lambda t: w0 + (w1 - w0) * min(1.0, max(0.0, (t - t0) / (t1 - t0)))


def _const(w: float) -> Callable[[float], float]:
    return lambda t: w


def scenarios() -> dict[str, Scenario]:
    tl = 1.5 * PmsmParams().p * PmsmParams().psi_f * 10.0     # K_T·I_base = 10.5 Н·м
    out = {}
    for k in S2_SPEEDS:                 # окно ≥ 10 эл. оборотов после 1 с установления
        w = N_MAX * k / 100.0
        win = max(0.5, 10.0 * TWO_PI / (PmsmParams().p * w))
        out[f"S2-{k}"] = Scenario(f"S2-{k}", 1.0 + win, 1.0, _const(w))
    out["S3"] = Scenario("S3", 1.2, 0.0, _ramp(0.0, 1.0, 0.0, N_MAX), w_win=0.1 * N_MAX)
    out["S4"] = Scenario("S4", 0.5, 0.25, _const(N_MAX))
    out["S5"] = Scenario("S5", 0.9, 0.2, None,
                         load=lambda t: tl if 0.3 <= t < 0.6 else 0.0)
    out["S6"] = Scenario("S6", 0.8, 0.0, _ramp(0.2, 0.7, N_MAX, 0.0),
                         iq=_const(-IQ_RUN), w_win=0.1 * N_MAX)
    out["S7"] = Scenario("S7", 1.4, 0.0, _ramp(0.2, 1.2, N_MAX, -N_MAX), w_win=0.1 * N_MAX)
    for k in (50, 150):                 # S9-100 ≡ S4
        out[f"S9-{k}"] = Scenario(f"S9-{k}", 0.5, 0.25, _const(N_MAX * k / 100.0))
    return out


P0_5_B_MISMATCH_GRID = ((1.0, 1.0), (0.7, 0.7), (0.7, 1.3),
                        (1.3, 0.7), (1.3, 1.3))


def scenarios_b() -> dict[str, Scenario]:
    base = scenarios()
    out = {"S1": Scenario("S1", 2.0, 0.0, None, iq=_const(5.0))}
    for name in ("S4", "S6", "S7", "S2-15", "S2-30"):
        scenario = base[name]
        out[f"{name}-B"] = Scenario(f"{name}-B", scenario.duration, scenario.t_win,
                                    scenario.profile, scenario.iq, scenario.load,
                                    scenario.w_win)
    return out


class SpeedPi:
    """ПИ скорости для S5 (вал свободен), по истинной скорости — P0.5-A."""

    def __init__(self, ref: float, ts: float, kp: float = 0.5, ki: float = 20.0,
                 iq_max: float = 15.0):
        self.ref, self.ts, self.kp, self.ki, self.iq_max = ref, ts, kp, ki, iq_max
        self.integ = IQ_RUN * 0.0

    def __call__(self, tr: "Truth") -> float:
        e = self.ref - tr.omega_m
        self.integ = min(self.iq_max, max(-self.iq_max, self.integ + self.ki * e * self.ts))
        return min(self.iq_max, max(-self.iq_max, self.kp * e + self.integ))

    def update_speed(self, omega_m: float, ref: float | None = None) -> float:
        if ref is not None:
            self.ref = ref
        e = self.ref - omega_m
        self.integ = min(self.iq_max, max(-self.iq_max, self.integ + self.ki * e * self.ts))
        return min(self.iq_max, max(-self.iq_max, self.kp * e + self.integ))


def _sensorless_speed_pi(params: PmsmParams, ts: float, ref: float) -> SpeedPi:
    """P0.5-B v0.12 uses an 8 Hz speed-loop crossover and a PI zero at ωc/5."""
    omega_c = 2.0 * math.pi * 8.0
    kt = 1.5 * params.p * params.psi_f
    kp = omega_c * params.J / kt
    ki = kp * omega_c / 5.0
    return SpeedPi(ref, ts, kp=kp, ki=ki)


def theta0_for_seed(seed: int) -> float:
    """Начальный электрический угол объекта — от seed, неизвестен наблюдателям."""
    return float(np.random.default_rng([seed, 0x7E7A]).uniform(0.0, TWO_PI))


def build_candidates(lib: ctypes.CDLL | None, obs_params: PmsmParams, drive: DriveConfig,
                     omega_m0: float, names: Sequence[str],
                     record_rho: bool = False) -> dict[str, Observer]:
    """`omega_m0` — заданная скорость в момент пуска (известна алгоритму из задания)."""
    w_e0 = obs_params.p * omega_m0
    make: dict[str, Callable[[], Observer]] = {
        "O0": lambda: O0Adapter(lib, obs_params, drive),
        "O0-R": lambda: O0Adapter(lib, obs_params, drive, O0R_KP, O0R_KI),
        "O1a": lambda: FluxObserverO1a(obs_params, drive.ts),
        "O1a-f32": lambda: FluxObserverO1a(obs_params, drive.ts, dtype=np.float32),
        "N1": lambda: make_n1(obs_params, drive.ts),
        "O1b": lambda: FluxObserverO1b(obs_params, drive.ts),
        "O2-4": lambda: LuenbergerO2(obs_params, drive.ts, omega0=w_e0),
        "O2-4@400": lambda: LuenbergerO2(
            obs_params, drive.ts, omega0=w_e0, q_w=4e6 * O2_4_400_SCALE),
        "O2-5": lambda: LuenbergerO2(obs_params, drive.ts, with_load=True, omega0=w_e0),
        "O2-5@400": lambda: LuenbergerO2(
            obs_params, drive.ts, with_load=True, omega0=w_e0,
            q_t=10.0 * O2_5_400_SCALE),
        "O2-J": lambda: ArticleObserverO2J(obs_params, drive.ts, omega_m0=omega_m0),
    }
    candidates = {n: make[n]() for n in names}
    if record_rho:
        for n in ("O2-J", "O2-4", "O2-5", "O2-4@400", "O2-5@400"):
            if n in candidates:
                candidates[n].rho_log = []
                candidates[n].rho_eig_log = []
    return candidates


def _stats(e: np.ndarray) -> dict[str, float]:
    a = np.abs(e)
    return {"rms": float(np.sqrt(np.mean(e * e))), "max": float(np.max(a)),
            "p95": float(np.percentile(a, 95))}


def _simulate_case(lib: ctypes.CDLL | None, scen: Scenario, meas: str,
                   mismatch: tuple[float, float], seed: int, names: Sequence[str],
                   drive: DriveConfig = DriveConfig(),
                   record_rho: bool = False
                   ) -> tuple[RunResult, np.ndarray, dict[str, Observer]]:
    P = PmsmParams()
    w0 = scen.profile(0.0) if scen.profile is not None else N_MAX
    plant = PmsmPlant(P, drive, omega_m0=w0, theta0=theta0_for_seed(seed), load=scen.load)
    plant.speed_profile = scen.profile
    mm = MeasurementModel.ideal() if meas == "a" else MeasurementModel.mismatched()
    obs = build_candidates(lib, P.scaled(r=mismatch[0], psi=mismatch[1]), drive, w0, names,
                           record_rho=record_rho)
    frames = int(round(scen.duration / drive.ts))
    iq_cmd = SpeedPi(N_MAX, drive.ts) if scen.profile is None else None
    r = run_observer_only(plant, mm, seed, obs, frames, iq_ref=scen.iq, iq_cmd=iq_cmd)
    mask = (r.t >= scen.t_win) & (np.abs(r.omega_e) >= P.p * scen.w_win)
    if record_rho:
        for observer in obs.values():
            rho_log = getattr(observer, "rho_log", None)
            eig_log = getattr(observer, "rho_eig_log", None)
            if rho_log is not None:
                assert len(rho_log) == len(r.t)
                assert eig_log is not None and len(eig_log) == len(r.t)
    return r, mask, obs


def _case_stats(r: RunResult, mask: np.ndarray,
                names: Sequence[str]) -> dict[str, dict[str, float]]:
    out = {}
    for n in names:
        e = r.e_theta(n)
        finite = bool(np.all(np.isfinite(e)) and np.all(np.isfinite(r.omega_hat[n])))
        e = np.nan_to_num(e, nan=math.pi)
        bad = np.nonzero(np.abs(e) >= math.radians(15.0))[0]
        conv = float(r.t[bad[-1] + 1]) if len(bad) and bad[-1] + 1 < len(e) else (
            0.0 if not len(bad) else float("inf"))
        st = {k: math.degrees(v) for k, v in _stats(e[mask]).items()}
        st["mean"] = math.degrees(float(np.mean(e[mask])))
        st["locked"] = bool(st["rms"] <= LOCK_DEG)
        ew = np.nan_to_num(r.omega_hat[n] - r.omega_e, nan=1e9)[mask]
        st.update({"w_rms": float(np.sqrt(np.mean(ew * ew))), "w_max": float(np.max(np.abs(ew))),
                   "t_conv": conv, "finite": finite})
        out[n] = st
    return out


def run_case(lib: ctypes.CDLL | None, scen: Scenario, meas: str, mismatch: tuple[float, float],
             seed: int, names: Sequence[str], drive: DriveConfig = DriveConfig()
             ) -> dict[str, dict[str, float]]:
    """Один прогон: объект статьи, наблюдатели с параметрами `R·r`, `ψf·psi`."""
    r, mask, _ = _simulate_case(lib, scen, meas, mismatch, seed, names, drive)
    return _case_stats(r, mask, names)


def trace_case(lib: ctypes.CDLL | None, scen: Scenario, meas: str,
               mismatch: tuple[float, float], seed: int, names: Sequence[str],
               dec: int = 10, drive: DriveConfig = DriveConfig()) -> dict[str, np.ndarray]:
    """Прогон как `run_case`; вернуть прореженные трассы в радианах."""
    if dec < 1:
        raise ValueError("dec must be >= 1")
    r, _, _ = _simulate_case(lib, scen, meas, mismatch, seed, names, drive)
    sl = slice(None, None, dec)
    trace = {"t": r.t[sl], "theta_e": r.theta_e[sl], "omega_e": r.omega_e[sl]}
    for n in names:
        trace[f"theta_hat:{n}"] = r.theta_hat[n][sl]
        trace[f"omega_hat:{n}"] = r.omega_hat[n][sl]
        trace[f"e_theta:{n}"] = r.e_theta(n)[sl]
    return trace


def rho_case(lib: ctypes.CDLL | None, scen: Scenario, meas: str,
             mismatch: tuple[float, float], seed: int) -> dict[str, dict]:
    names = ("O2-J", "O2-4", "O2-5")
    r, mask, observers = _simulate_case(lib, scen, meas, mismatch, seed, names,
                                        record_rho=True)
    out = {}
    for name in names:
        observer = observers[name]
        log = observer.rho_log
        eig_log = observer.rho_eig_log
        assert log is not None and len(log) == len(r.t)
        assert eig_log is not None and len(eig_log) == len(r.t)
        values = np.asarray(log, dtype=float)[mask]
        rho_p50 = float(np.percentile(values, 50))
        median_index = int(np.argmin(np.abs(values - rho_p50)))
        window_indices = np.flatnonzero(mask)
        eig_abs_p50 = eig_log[int(window_indices[median_index])]
        out[name] = {
            "rho_max": float(np.max(values)),
            "rho_p50": rho_p50,
            "rho_p95": float(np.percentile(values, 95)),
            "frac_ge_1": float(np.mean(values >= 1.0)),
            "f_slow_hz": (math.nan if rho_p50 >= 1.0 else
                          -math.log(rho_p50) / (2.0 * math.pi * DriveConfig().ts)),
            "eig_abs_p50": eig_abs_p50,
        }
    return out


def rho_case_candidates(lib: ctypes.CDLL | None, scen: Scenario, meas: str,
                        mismatch: tuple[float, float], seed: int,
                        names: Sequence[str],
                        drive: DriveConfig = DriveConfig()) -> dict[str, dict]:
    r, mask, observers = _simulate_case(lib, scen, meas, mismatch, seed, names, drive,
                                        record_rho=True)
    out = {}
    for name in names:
        observer = observers[name]
        log = observer.rho_log
        eig_log = observer.rho_eig_log
        assert log is not None and len(log) == len(r.t)
        assert eig_log is not None and len(eig_log) == len(r.t)
        values = np.asarray(log, dtype=float)[mask]
        rho_p50 = float(np.percentile(values, 50))
        window_indices = np.flatnonzero(mask)
        median_index = int(np.argmin(np.abs(values - rho_p50)))
        out[name] = {
            "rho_max": float(np.max(values)),
            "rho_p50": rho_p50,
            "rho_p95": float(np.percentile(values, 95)),
            "frac_ge_1": float(np.mean(values >= 1.0)),
            "f_slow_hz": (math.nan if rho_p50 >= 1.0 else
                          -math.log(rho_p50) / (2.0 * math.pi * drive.ts)),
            "eig_abs_p50": eig_log[int(window_indices[median_index])],
        }
    return out


def _o2_align_worker(task):
    scen_name, mismatch, seed = task
    stats = {}
    for candidate in O2_ALIGN_CANDIDATES:
        try:
            stats[candidate] = run_case(None, scenarios()[scen_name], "b", mismatch,
                                        seed, (candidate,))[candidate]
        except (ArithmeticError, ValueError, np.linalg.LinAlgError) as exc:
            stats[candidate] = {"rms": math.nan, "error": f"{type(exc).__name__}: {exc}"}
    return task, stats


def plan(seeds: int, full: bool = True) -> list[tuple[str, str, tuple[float, float], int]]:
    """План v0.11, объявлен до прогона: все сценарии × сетка ±30 % × (а)/(б) × seed
    (S2-2/S2-5 — 2× seed); `full` добавляет 8 клеток ±20 % для S2 (минимальная скорость)."""
    cases = [(s, m, mm, k) for s in RANK_SCENARIOS for m in MEAS_MODELS
             for mm in MISMATCH_GRID for k in range(1, seeds_for(s, seeds) + 1)]
    if full:
        cases += [(f"S2-{v}", m, mm, k) for v in S2_SPEEDS for m in MEAS_MODELS
                  for mm in GRID_20 if mm not in MISMATCH_GRID
                  for k in range(1, seeds_for(f"S2-{v}", seeds) + 1)]
    return cases


def plan_b(seeds: int, seed_start: int = 1
           ) -> list[tuple[str, tuple[float, float], int, str]]:
    """P0.5-B: declared scenarios × five cells × model b × seeds × candidates."""
    if seeds < 1 or seed_start < 1:
        raise ValueError("seeds and seed_start must be >= 1")
    candidates = RANKED + ("O0-R", "O2-J")
    return [(scenario, mismatch, seed, candidate)
            for scenario in scenarios_b()
            for mismatch in P0_5_B_MISMATCH_GRID
            for seed in range(seed_start, seed_start + seeds)
            for candidate in candidates]


_WORKER_LIB: ctypes.CDLL | None = None
_WORKER_TRANSITION = "v012"


def _worker_init(lib_path: str, transition: str = "v012") -> None:
    global _WORKER_LIB, _WORKER_TRANSITION
    _WORKER_LIB = load_o0_library(Path(lib_path))
    _WORKER_TRANSITION = transition


def _worker_run(case: tuple[str, str, tuple[float, float], int]):
    scen, meas, mm, seed = case
    return case, run_case(_WORKER_LIB, scenarios()[scen], meas, mm, seed, RANKED + DIAGNOSTIC)


def _worker_run_b(case: tuple[str, tuple[float, float], int, str]):
    scen_name, mismatch, seed, candidate = case
    scenario = scenarios_b()[scen_name]
    params, drive = PmsmParams(), DriveConfig()
    omega_m0 = scenario.profile(0.0) if scenario.profile is not None else 0.0
    plant = PmsmPlant(params, drive, omega_m0=omega_m0, theta0=theta0_for_seed(seed),
                      load=scenario.load)
    plant.speed_profile = scenario.profile
    obs_params = params.scaled(r=mismatch[0], psi=mismatch[1])
    observer = build_candidates(_WORKER_LIB, obs_params, drive, omega_m0,
                                (candidate,))[candidate]
    meas = MeasurementModel.mismatched()
    result = run_sensorless(plant, meas, seed, observer,
                            int(round(scenario.duration / drive.ts)),
                            "if" if scen_name == "S1" else "enc",
                            iq_ref=scenario.iq, scenario=scenario,
                            ctrl_params=obs_params, transition=_WORKER_TRANSITION,
                            omega_m0=omega_m0)
    return case, result


def run_plan(cases, lib_path: Path, workers: int = 1) -> dict:
    """Прогон плана; результат не зависит от числа процессов (сортировка по ключу)."""
    if workers <= 1:
        _worker_init(str(lib_path))
        res = [_worker_run(c) for c in cases]
    else:
        from concurrent.futures import ProcessPoolExecutor
        with ProcessPoolExecutor(workers, initializer=_worker_init,
                                 initargs=(str(lib_path),)) as ex:
            res = list(ex.map(_worker_run, cases, chunksize=1))
    return {case_key(c): r for c, r in res}


def case_key_b(case: tuple[str, tuple[float, float], int, str]) -> str:
    scenario, (r, psi), seed, candidate = case
    return f"{scenario}|b|R{r:.1f}|psi{psi:.1f}|seed{seed:02d}|{candidate}"


def run_plan_b(cases, lib_path: Path, workers: int = 1,
               transition: str = "v012") -> dict:
    if workers <= 1:
        _worker_init(str(lib_path), transition)
        results = [_worker_run_b(case) for case in cases]
    else:
        from concurrent.futures import ProcessPoolExecutor
        with ProcessPoolExecutor(workers, initializer=_worker_init,
                                 initargs=(str(lib_path), transition)) as pool:
            results = list(pool.map(_worker_run_b, cases, chunksize=1))
    return {case_key_b(case): result for case, result in results}


def case_key(c) -> str:
    s, m, (r, psi), k = c
    return f"{s}|{m}|R{r:.1f}|psi{psi:.1f}|seed{k:02d}"


REPORT_VERSION = "v0.11"
PLAN_REV = 3

# Односторонний квантиль t (95 %) по числу степеней свободы. Таблица, а не scipy:
# прогон не должен зависеть от стороннего пакета. При seeds = 10 t = 1.833.
_T95 = {1: 6.314, 2: 2.920, 3: 2.353, 4: 2.132, 5: 2.015, 6: 1.943, 7: 1.895,
        8: 1.860, 9: 1.833, 10: 1.812, 11: 1.796, 12: 1.782, 13: 1.771, 14: 1.761,
        15: 1.753, 16: 1.746, 17: 1.740, 18: 1.734, 19: 1.729, 20: 1.725, 21: 1.721,
        22: 1.717, 23: 1.714, 24: 1.711, 25: 1.708, 26: 1.706, 27: 1.703, 28: 1.701,
        29: 1.699, 30: 1.697, 40: 1.684, 60: 1.671, 120: 1.658}


def t_crit_for(df: int) -> float:
    """Квантиль t (односторонний 95 %) для df = seeds − 1. Зашитая 1.833 верна только
    для df = 9: при другом числе seed'ов гейт неинфериорности менял бы уровень ошибки."""
    if df < 1:
        raise ValueError(f"df = {df}: нужно ≥ 1")
    if df in _T95:
        return _T95[df]
    keys = sorted(_T95)
    if df > keys[-1]:
        hi = keys[-1]
        return 1.645 + (_T95[hi] - 1.645) * (hi / df) ** 2
    lo = max(k for k in keys if k < df)
    hi = min(k for k in keys if k > df)
    return _T95[lo] + (_T95[hi] - _T95[lo]) * (df - lo) / (hi - lo)


def plan_digest(seeds: int) -> str:
    """sha256 объявленного плана: версия, сетки, сценарии с окнами и числом seed'ов,
    полный список случаев. Прогон, посчитанный по другому коду или другому плану,
    к переиспользованию не годится — хеш это ловит."""
    sc = scenarios()
    doc = {
        "version": REPORT_VERSION, "rev": PLAN_REV, "seeds": seeds,
        "grid": [list(g) for g in MISMATCH_GRID],
        "grid_20": [list(g) for g in GRID_20],
        "scenarios": {k: [round(v.duration, 9), round(v.t_win, 9), seeds_for(k, seeds),
                          round(v.w_win, 9)] for k, v in sorted(sc.items())},
        "cases": sorted(case_key(c) for c in plan(seeds)),
    }
    blob = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def load_reuse(paths, seeds: int, allow_mismatch: bool = False) -> tuple[dict, list[str]]:
    """Записи из чужих report.json. Отчёт без полей схемы v0.11 (`mean`, `locked`)
    отбрасывается построчно: такие числа посчитаны другим окном и другой метрикой.
    Отчёт с чужим `plan_hash` не принимается вовсе (`allow_mismatch` — только осознанно)."""
    want = plan_digest(seeds)
    merged: dict = {}
    notes: list[str] = []
    for path in paths:
        path = Path(path)
        doc = json.loads(path.read_text(encoding="utf-8"))
        rules = (doc.get("summary") or {}).get("rules") or {}
        have = rules.get("plan_hash")
        if have is not None and have != want:
            msg = f"{path.name}: plan_hash {have[:12]} ≠ текущего {want[:12]} — план/код другой"
            if not allow_mismatch:
                raise ValueError(msg + "; переиспользование запрещено (--reuse-anyway отменяет)")
            notes.append(msg + " — принято по --reuse-anyway")
        elif have is None:
            notes.append(f"{path.name}: без plan_hash (отчёт до rev3) — фильтр по схеме записи")
        kept = dropped = 0
        for key, rec in (doc.get("results") or {}).items():
            if all(isinstance(x, dict) and "mean" in x and "locked" in x for x in rec.values()):
                merged[key] = rec
                kept += 1
            else:
                dropped += 1
        notes.append(f"{path.name}: принято {kept}, отброшено {dropped}")
        if dropped:
            notes.append(f"{path.name}: у {dropped} записей нет mean/locked — посчитаны v0.11pre")
    return merged, notes


def rank(results: dict, seeds: int) -> dict:
    """§7 v0.11. Клетка — (сценарий, модель измерения, рассогласование). По клетке:
    доля захватов (seed с RMS e_θ ≤ 10°), медиана и среднее RMS. Ранжирование RANKED:
    max доли захватов в худшей клетке, затем min `J∞` по медиане; диагностика (O0-R, N1,
    O2-J) — те же метрики, вне порядка. Неинфериорность в S4 — по (а) и (б)."""
    t_crit, delta = t_crit_for(max(seeds - 1, 1)), 0.5

    def vals(s, m, mm, n, f="rms"):
        return np.array([results[case_key((s, m, mm, k))][n][f]
                         for k in range(1, seeds_for(s, seeds) + 1)])

    def present(s, m, mm):
        return all(case_key((s, m, mm, k)) in results
                   for k in range(1, seeds_for(s, seeds) + 1))

    def cell_name(c):
        return f"{c[0]}|{c[1]}|R{c[2][0]:.1f}|psi{c[2][1]:.1f}"

    rep = {}
    for n in RANKED + DIAGNOSTIC:
        cells = [(s, m, mm) for s in RANK_SCENARIOS if s not in BELOW_OBSERVABILITY
                 for m in MEAS_MODELS for mm in MISMATCH_GRID if present(s, m, mm)]
        below = [(s, m, mm) for s in BELOW_OBSERVABILITY for m in MEAS_MODELS
                 for mm in MISMATCH_GRID if present(s, m, mm)]
        cap = {c: float(np.mean(vals(*c, n) <= LOCK_DEG)) for c in cells}
        med = {c: float(np.median(vals(*c, n))) for c in cells}
        mean = {c: float(np.mean(vals(*c, n))) for c in cells}
        r = {"diverged_runs": sum(1 for v in results.values() if n in v and not v[n]["finite"])}
        if cells:
            c_cap = min(cells, key=lambda c: (cap[c], -med[c]))
            c_med = max(cells, key=lambda c: med[c])
            c_mean = max(cells, key=lambda c: mean[c])
            r.update({"full_capture_cells": sum(1 for c in cells if cap[c] == 1.0),
                      "cells": len(cells), "capture_mean": float(np.mean(list(cap.values()))),
                      "capture_min": cap[c_cap], "capture_worst_cell": cell_name(c_cap),
                      "J_inf_median_deg": med[c_med], "J_inf_median_cell": cell_name(c_med),
                      "J_inf_mean_deg": mean[c_mean], "J_inf_mean_cell": cell_name(c_mean)})
        if below:
            r["below_observability"] = {
                cell_name(c): {"capture": float(np.mean(vals(*c, n) <= LOCK_DEG)),
                               "median_deg": float(np.median(vals(*c, n)))} for c in below}
        legacy = [(s, m, mm) for s in ("S2-2", "S2-5", "S2-10", "S3") for m in MEAS_MODELS
                  for mm in MISMATCH_GRID if present(s, m, mm)]
        if legacy:
            r["J_inf_v0_10_deg"] = max(float(np.mean(vals(*c, n)[:seeds])) for c in legacy)
        # главный результат: минимальная скорость S2, начиная с которой во всех клетках
        # ±20 % и обеих моделях медиана RMS ≤ 10°. Рядом — компаньоны, чтобы «None» не
        # оставался единственным ответом: номинальная клетка, вектор по скоростям и клетка,
        # которая критерий ломает.
        def _vmin(cell_list) -> tuple[int | None, list[dict]]:
            passed: list[bool | None] = []
            rows: list[dict] = []
            for v in S2_SPEEDS:
                cs = [(f"S2-{v}", m, mm) for m in MEAS_MODELS for mm in cell_list]
                missing = [c for c in cs if not present(*c)]
                if missing:
                    passed.append(None)
                    rows.append({"speed": v, "ok": None, "missing_cells": len(missing),
                                 "missing_example": cell_name(missing[0])})
                    continue
                med = {c: float(np.median(vals(*c, n))) for c in cs}
                c_w = max(cs, key=lambda c: med[c])
                passed.append(all(x <= LOCK_DEG for x in med.values()))
                rows.append({"speed": v, "ok": passed[-1], "worst_cell": cell_name(c_w),
                             "worst_median_deg": med[c_w]})
            vmin = None
            for i, v in enumerate(S2_SPEEDS):
                if any(x is not False for x in passed[:i]):
                    continue          # ниже не измерено или прошло: утверждать нельзя
                if all(x is True for x in passed[i:]):
                    vmin = v
                    break
            return vmin, rows

        vmin20, rows20 = _vmin(GRID_20)
        vmin_nom, _ = _vmin(((1.0, 1.0),))
        r["min_speed_pct_20"] = vmin20
        r["min_speed_20_breakdown"] = rows20
        r["min_speed_break_cell"] = next((b.get("worst_cell") for b in rows20
                                         if b["ok"] is False), None)
        r["min_speed_pct_20_nominal"] = vmin_nom
        rep[n] = r
    if present("S4", "a", (1.0, 1.0)) and present("S4", "b", (1.0, 1.0)):
        for m in MEAS_MODELS:
            base = vals("S4", m, (1.0, 1.0), "O0")
            for n in RANKED + DIAGNOSTIC:
                d = vals("S4", m, (1.0, 1.0), n) - base
                ub = float(np.mean(d) + t_crit * np.std(d, ddof=1) / math.sqrt(len(d))) \
                    if len(d) > 1 else float(np.mean(d))
                rep[n][f"S4_{m}_non_inferior_vs_O0"] = {
                    "mean_d_deg": float(np.mean(d)), "upper_deg": ub,
                    "non_inferior": ub <= delta}
        rep["N1"]["fails_S4_b"] = bool(np.mean(vals("S4", "b", (1.0, 1.0), "N1")) > 5.0)
        rep["N1"]["passes_S4_a"] = bool(np.mean(vals("S4", "a", (1.0, 1.0), "N1")) <= 5.0)

    def eligible(n):
        r = rep[n]
        return (r["diverged_runs"] == 0 and "capture_min" in r and
                all(r.get(f"S4_{m}_non_inferior_vs_O0", {}).get("non_inferior", True)
                    for m in MEAS_MODELS))

    order = sorted((n for n in RANKED if eligible(n)),
                   key=lambda n: (-rep[n]["full_capture_cells"], -rep[n]["capture_mean"],
                                  rep[n]["J_inf_median_deg"], n))
    return {"candidates": rep, "ranking": order, "winner": order[0] if order else None,
            "rules": {"version": REPORT_VERSION, "rev": PLAN_REV, "t": t_crit,
                      "t_rule": "односторонний 95 %, df = seeds − 1", "delta_deg": delta,
                      "seeds": seeds, "seeds_by_scenario": {sc: seeds_for(sc, seeds)
                                                            for sc in RANK_SCENARIOS},
                      "lock_deg": LOCK_DEG,
                      "metric": "по клетке: доля seed с RMS e_θ ≤ lock_deg, медиана и среднее "
                                "RMS; главная цифра — медиана, не среднее",
                      "grid": [list(g) for g in MISMATCH_GRID],
                      "grid_20": [list(g) for g in GRID_20],
                      "ranking_grid": "±30 % (grid), 9 клеток × 2 модели; клетки ±20 % в "
                                      "ранжирование не входят",
                      "vmin_grid": "±20 % (grid_20), 9 клеток × 2 модели, медиана RMS",
                      "vmin_note": "монотонно: скорость засчитывается, только если проходят "
                                   "все более высокие; компаньоны min_speed_20_breakdown / "
                                   "min_speed_break_cell / min_speed_pct_20_nominal поясняют "
                                   "отказ",
                      "legacy_slice": "J_inf_v0_10_deg — первые `seeds` seed'ов, сравнимо с v0.10",
                      "scenarios": list(RANK_SCENARIOS),
                      "below_observability": list(BELOW_OBSERVABILITY),
                      "windows": {k: window_info(v) for k, v in scenarios().items()},
                      "order": ["full_capture_cells desc", "capture_mean desc",
                                "J_inf_median_deg asc", "name"],
                      "plan_hash": plan_digest(seeds),
                      "o0_arithmetic": "fixed-point C (src/observer.c, src/pll.c); "
                                       "others float64"}}


def report_json(results: dict, seeds: int) -> str:
    """Побайтно воспроизводимый отчёт: сортировка ключей, float через repr, без времени,
    путей и PID."""
    doc = {"version": REPORT_VERSION, "results": results, "summary": rank(results, seeds)}
    return json.dumps(doc, sort_keys=True, ensure_ascii=False, indent=1,
                      allow_nan=True) + "\n"


def summarize_plan_b(results: dict, cases) -> dict:
    summary = {}
    for scenario in scenarios_b():
        summary[scenario] = {}
        for candidate in RANKED + ("O0-R", "O2-J"):
            selected = [(case, results[case_key_b(case)]) for case in cases
                        if case[0] == scenario and case[3] == candidate]
            rms_values = [result["rms_e_theta_deg"] for _, result in selected
                          if math.isfinite(result["rms_e_theta_deg"])]
            by_cell: dict[str, list[float]] = {}
            for case, result in selected:
                cell = f"R{case[1][0]:.1f}|psi{case[1][1]:.1f}"
                by_cell.setdefault(cell, []).append(result["rms_e_theta_deg"])
            cell_medians = {
                cell: float(np.median([v for v in values if math.isfinite(v)]))
                if any(math.isfinite(v) for v in values) else math.nan
                for cell, values in by_cell.items()
            }
            finite_cells = {cell: value for cell, value in cell_medians.items()
                            if math.isfinite(value)}
            worst_cell = max(finite_cells, key=finite_cells.get) if finite_cells else None
            switches = [result["t_switch"] for case, result in selected
                        if scenario == "S1" and math.isfinite(result["t_switch"])]
            iq_steps = [result["iq_step_at_switch_a"] for _, result in selected
                        if math.isfinite(result["iq_step_at_switch_a"])]
            i_ref_ab_steps = [result["i_ref_ab_step_at_switch_a"]
                              for _, result in selected
                              if math.isfinite(result["i_ref_ab_step_at_switch_a"])]
            sigma_hat = [result["sigma_omega_hat"] for _, result in selected
                         if math.isfinite(result["sigma_omega_hat"])]
            sigma_f = [result["sigma_omega_f"] for _, result in selected
                       if math.isfinite(result["sigma_omega_f"])]
            fallbacks = [result["n_fallbacks"] for _, result in selected]
            omega_m_p2p = [result["omega_m_p2p_last_0_3s"] for _, result in selected
                           if math.isfinite(result["omega_m_p2p_last_0_3s"])]
            dq_excursion = [result["i_dq_true_excursion_10ms_a"] for _, result in selected
                            if math.isfinite(result["i_dq_true_excursion_10ms_a"])]
            summary[scenario][candidate] = {
                "success_count": sum(bool(result["success"]) for _, result in selected),
                "total": len(selected),
                "median_rms_e_theta_deg": float(np.median(rms_values))
                if rms_values else math.nan,
                "worst_cell": worst_cell,
                "worst_cell_median_rms_e_theta_deg": (
                    finite_cells[worst_cell] if worst_cell is not None else math.nan),
                "median_t_switch_s": float(np.median(switches))
                if switches else math.nan,
                "median_iq_step_at_switch_a": float(np.median(iq_steps))
                if iq_steps else math.nan,
                "median_i_ref_ab_step_at_switch_a": float(np.median(i_ref_ab_steps))
                if i_ref_ab_steps else math.nan,
                "median_sigma_omega_hat": float(np.median(sigma_hat))
                if sigma_hat else math.nan,
                "median_sigma_omega_f": float(np.median(sigma_f))
                if sigma_f else math.nan,
                "median_n_fallbacks": float(np.median(fallbacks))
                if fallbacks else math.nan,
                "median_omega_m_p2p_last_0_3s": float(np.median(omega_m_p2p))
                if omega_m_p2p else math.nan,
                "median_i_dq_true_excursion_10ms_a": float(np.median(dq_excursion))
                if dq_excursion else math.nan,
            }
    return summary


def _parse_trace_cell(cell: str) -> tuple[str, str, tuple[float, float]]:
    parts = cell.split("|")
    if (len(parts) != 4 or not parts[2].startswith("R")
            or not parts[3].startswith("psi")):
        raise ValueError(f"invalid trace cell: {cell}")
    scen, meas = parts[:2]
    if scen not in scenarios() or meas not in MEAS_MODELS:
        raise ValueError(f"invalid scenario or measurement model in trace cell: {cell}")
    try:
        mismatch = float(parts[2][1:]), float(parts[3][3:])
    except ValueError as exc:
        raise ValueError(f"invalid mismatch in trace cell: {cell}") from exc
    return scen, meas, mismatch


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("golden-write", help="перегенерировать golden-трассу O0")
    w.add_argument("--reason", required=True, help="причина перегенерации (в коммит)")
    sub.add_parser("golden-check", help="сверить обёртку O0 с golden-трассой")
    t = sub.add_parser("traces", help="сохранить прореженные трассы наблюдателей")
    t.add_argument("--cell", action="append", required=True,
                   help="ячейка вида S2-2|a|R1.0|psi1.0; повторить для нескольких")
    t.add_argument("--seed", type=int, required=True)
    t.add_argument("--dec", type=int, default=10)
    t.add_argument("--out", type=Path, required=True)
    f = sub.add_parser("f32-check", help="сравнить O1a и O1a-f32 на номинальных клетках")
    f.add_argument("--seeds", type=int, default=3)
    rho = sub.add_parser("rho-check", help="спектральный радиус перехода ошибки O2")
    rho.add_argument("--out", type=Path, required=True)
    align = sub.add_parser("o2-align-check", help="сверить варианты O2 после настройки полосы")
    align.add_argument("--seeds", type=int, default=3)
    align.add_argument("--workers", type=int, default=1)
    align.add_argument("--out", type=Path, required=True)
    b = sub.add_parser("bench", help="прогон плана §6–§7 и report.json")
    b.add_argument("--seeds", type=int, default=10)
    b.add_argument("--workers", type=int, default=1)
    b.add_argument("--rank-only", action="store_true", help="только ранжирующая сетка")
    b.add_argument("--out", type=Path, required=True)
    b.add_argument("--reuse", type=Path, action="append", default=[],
                   help="report.json с уже посчитанными прогонами (тот же план: сверяется plan_hash)")
    b.add_argument("--reuse-anyway", action="store_true",
                   help="принять чужие записи даже при несовпадении plan_hash (осознанно)")
    bb = sub.add_parser("bench-b", help="прогон плана P0.5-B")
    bb.add_argument("--seeds", type=int, default=5)
    bb.add_argument("--seed-start", type=int, default=1)
    bb.add_argument("--workers", type=int, default=1)
    bb.add_argument("--transition", choices=("v011", "v012", "v013"), default="v012")
    bb.add_argument("--out", type=Path, required=True)
    tb = sub.add_parser("trace-b", help="сохранить полную трассу P0.5-B")
    tb.add_argument("--scenario", required=True)
    tb.add_argument("--cell", required=True, help="ячейка R1.0|psi1.0")
    tb.add_argument("--seed", type=int, required=True)
    tb.add_argument("--candidates", required=True)
    tb.add_argument("--transition", choices=("v011", "v012", "v013"), default="v012")
    tb.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)

    if args.cmd == "bench":
        cases = plan(args.seeds, full=not args.rank_only)
        try:
            old, notes = load_reuse(args.reuse, args.seeds, allow_mismatch=args.reuse_anyway)
        except ValueError as exc:
            print(f"reuse: {exc}", file=sys.stderr)
            return 2
        for line in notes:
            print(f"reuse: {line}")
        todo = [c for c in cases if case_key(c) not in old]
        print(f"прогонов: {len(cases)}, переиспользовано: {len(cases) - len(todo)}, "
              f"досчитать: {len(todo)}")
        with tempfile.TemporaryDirectory() as tmp:
            res = run_plan(todo, build_o0_library(Path(tmp)), args.workers)
        res.update({case_key(c): old[case_key(c)] for c in cases if case_key(c) in old})
        args.out.write_text(report_json(res, args.seeds), encoding="utf-8")
        summ = rank(res, args.seeds)
        for n, v in sorted(summ["candidates"].items()):
            if "capture_min" not in v:
                print(f"{n:5s} нет полных клеток в этом прогоне")
                continue
            print(f"{n:5s} захват 10/10 {v['full_capture_cells']}/{v['cells']}, "
                  f"доля {v['capture_mean']:.2f}, медиана {v['J_inf_median_deg']:.1f}°, "
                  f"худшая {v['capture_worst_cell']}, v_min ±20 % = {v['min_speed_pct_20']}")
        print("ranking:", " > ".join(summ["ranking"]))
        return 0

    if args.cmd == "bench-b":
        if args.seeds < 1 or args.seed_start < 1 or args.workers < 1:
            print("seeds, seed-start, and workers must be >= 1", file=sys.stderr)
            return 2
        cases = plan_b(args.seeds, args.seed_start)
        with tempfile.TemporaryDirectory() as tmp:
            lib_path = build_o0_library(Path(tmp))
            results = run_plan_b(cases, lib_path, args.workers, args.transition)
        summary = summarize_plan_b(results, cases)
        document = {
            "version": "P0.5-B",
            "transition": args.transition,
            "seeds": args.seeds,
            "seed_start": args.seed_start,
            "plan_count": len(cases),
            "results": results,
            "summary": summary,
        }
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(document, sort_keys=True, indent=2,
                                       allow_nan=True) + "\n", encoding="utf-8")
        print("candidate scenario successes/total median_rms_deg worst_cell "
              "worst_cell_median_rms_deg median_t_switch_s median_iq_step_at_switch_a "
              "median_i_ref_ab_step_at_switch_a "
              "median_sigma_omega_hat median_sigma_omega_f median_n_fallbacks "
              "median_omega_m_p2p_last_0_3s median_i_dq_true_excursion_10ms_a")
        for candidate in RANKED + ("O0-R", "O2-J"):
            for scenario in scenarios_b():
                row = summary[scenario][candidate]
                switch = (f"{row['median_t_switch_s']:.6f}"
                          if math.isfinite(row["median_t_switch_s"]) else "-")
                worst = row["worst_cell"] or "-"
                print(f"{candidate:10s} {scenario:8s} "
                      f"{row['success_count']}/{row['total']} "
                      f"{row['median_rms_e_theta_deg']:.6f} {worst:16s} "
                      f"{row['worst_cell_median_rms_e_theta_deg']:.6f} {switch} "
                      f"{row['median_iq_step_at_switch_a']:.6f} "
                      f"{row['median_i_ref_ab_step_at_switch_a']:.6f} "
                      f"{row['median_sigma_omega_hat']:.6f} "
                      f"{row['median_sigma_omega_f']:.6f} "
                      f"{row['median_n_fallbacks']:.6f} "
                      f"{row['median_omega_m_p2p_last_0_3s']:.6f} "
                      f"{row['median_i_dq_true_excursion_10ms_a']:.6f}")
        return 0

    if args.cmd == "trace-b":
        scenario_map = scenarios_b()
        if args.scenario not in scenario_map or args.seed < 1:
            print("invalid scenario or seed", file=sys.stderr)
            return 2
        try:
            cell_parts = args.cell.split("|")
            if (len(cell_parts) != 2 or not cell_parts[0].startswith("R")
                    or not cell_parts[1].startswith("psi")):
                raise ValueError
            mismatch = float(cell_parts[0][1:]), float(cell_parts[1][3:])
        except ValueError:
            print("cell must be R<r>|psi<psi>", file=sys.stderr)
            return 2
        if mismatch not in P0_5_B_MISMATCH_GRID:
            print("cell is not in the P0.5-B mismatch grid", file=sys.stderr)
            return 2
        candidates = tuple(name.strip() for name in args.candidates.split(",") if name.strip())
        allowed = RANKED + ("O0-R", "O2-J")
        if not candidates or any(name not in allowed for name in candidates):
            print("invalid P0.5-B candidate", file=sys.stderr)
            return 2
        scenario = scenario_map[args.scenario]
        params, drive = PmsmParams(), DriveConfig()
        omega_m0 = scenario.profile(0.0) if scenario.profile is not None else 0.0
        obs_params = params.scaled(r=mismatch[0], psi=mismatch[1])
        args.out.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            lib = load_o0_library(build_o0_library(Path(tmp)))
            for candidate in candidates:
                plant = PmsmPlant(
                    params, drive, omega_m0=omega_m0, theta0=theta0_for_seed(args.seed),
                    load=scenario.load)
                plant.speed_profile = scenario.profile
                observer = build_candidates(lib, obs_params, drive, omega_m0,
                                            (candidate,))[candidate]
                result = run_sensorless(
                    plant, MeasurementModel.mismatched(), args.seed, observer,
                    int(round(scenario.duration / drive.ts)),
                    "if" if args.scenario == "S1" else "enc",
                    iq_ref=scenario.iq, scenario=scenario, ctrl_params=obs_params,
                    transition=args.transition, record_trace=True, omega_m0=omega_m0)
                path = (args.out /
                        f"{args.scenario}_{args.cell.replace('|', '_')}_seed{args.seed}_{candidate}.npz")
                np.savez_compressed(path, **result["trace_b"])
                print(path)
        return 0

    if args.cmd == "traces":
        if args.dec < 1:
            print("dec must be >= 1", file=sys.stderr)
            return 2
        try:
            cells = [(cell, *_parse_trace_cell(cell)) for cell in args.cell]
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        args.out.mkdir(parents=True, exist_ok=True)
        names = RANKED + DIAGNOSTIC
        with tempfile.TemporaryDirectory() as tmp:
            lib = load_o0_library(build_o0_library(Path(tmp)))
            for cell, scen_name, meas, mismatch in cells:
                values = trace_case(lib, scenarios()[scen_name], meas, mismatch,
                                    args.seed, names, args.dec)
                path = args.out / f"{cell.replace('|', '_')}_seed{args.seed}.npz"
                np.savez_compressed(path, candidates=np.asarray(names), **values)
                print(path)
        return 0

    if args.cmd == "f32-check":
        if args.seeds < 1:
            print("seeds must be >= 1", file=sys.stderr)
            return 2
        names = ("O1a", "O1a-f32")
        print("scenario model seeds O1a_rms_deg O1a-f32_rms_deg diff_deg")
        for scen_name in ("S4", "S2-15", "S7"):
            for meas in MEAS_MODELS:
                rms = {name: [] for name in names}
                for seed in range(1, args.seeds + 1):
                    result = run_case(None, scenarios()[scen_name], meas, (1.0, 1.0),
                                      seed, names)
                    for name in names:
                        rms[name].append(result[name]["rms"])
                mean_o1a = float(np.mean(rms["O1a"]))
                mean_f32 = float(np.mean(rms["O1a-f32"]))
                print(f"{scen_name:6s} {meas:5s} {args.seeds:5d} "
                      f"{mean_o1a:12.6f} {mean_f32:17.6f} "
                      f"{mean_f32 - mean_o1a:9.6f}")
        return 0

    if args.cmd == "rho-check":
        scenarios_to_check = ("S2-5", "S2-10", "S2-15", "S2-20", "S2-30",
                              "S4", "S9-50", "S9-150")
        names = ("O2-J", "O2-4", "O2-5")
        results = {}
        for scen_name in scenarios_to_check:
            scenario_results = {}
            for resistance, psi in MISMATCH_GRID:
                cell = f"R{resistance:.1f}|psi{psi:.1f}"
                scenario_results[cell] = rho_case(
                    None, scenarios()[scen_name], "b", (resistance, psi), 1)
            results[scen_name] = scenario_results
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(results, sort_keys=True, indent=2,
                                       allow_nan=True) + "\n", encoding="utf-8")
        print("scenario name rho_max_max frac_ge_1_max f_slow_hz_min f_slow_hz_max")
        for scen_name in scenarios_to_check:
            for name in names:
                stats = [cell[name] for cell in results[scen_name].values()]
                f_slow = [v["f_slow_hz"] for v in stats if math.isfinite(v["f_slow_hz"])]
                lo = min(f_slow) if f_slow else math.nan
                hi = max(f_slow) if f_slow else math.nan
                print(f"{scen_name:6s} {name:5s} "
                      f"{max(v['rho_max'] for v in stats):.6f} "
                      f"{max(v['frac_ge_1'] for v in stats):.6f} "
                      f"{lo:.6f} {hi:.6f}")
        print("S4 nominal eig_abs_p50:")
        for name in names:
            print(f"  {name}: {json.dumps(results['S4']['R1.0|psi1.0'][name]['eig_abs_p50'])}")
        return 0

    if args.cmd == "o2-align-check":
        if args.seeds < 1 or args.workers < 1:
            print("seeds and workers must be >= 1", file=sys.stderr)
            return 2
        scenarios_to_check = ("S2-10", "S2-15", "S2-30", "S4", "S6", "S7")
        tasks = [(scen, mismatch, seed)
                 for scen in scenarios_to_check
                 for mismatch in MISMATCH_GRID
                 for seed in range(1, args.seeds + 1)]
        if args.workers == 1:
            runs = [_o2_align_worker(task) for task in tasks]
        else:
            from concurrent.futures import ProcessPoolExecutor
            with ProcessPoolExecutor(args.workers) as pool:
                runs = list(pool.map(_o2_align_worker, tasks, chunksize=1))
        run_results = {task: stats for task, stats in runs}
        scenario_results = {}
        print("scenario candidate median_valid_cell_rms_deg worst_valid_cell "
              "worst_valid_cell_median_rms_deg cells_all_seeds_le_10 valid_cells failed_runs")
        for scen_name in scenarios_to_check:
            candidate_results = {}
            for candidate in O2_ALIGN_CANDIDATES:
                cell_results = {}
                cell_medians = {}
                for mismatch in MISMATCH_GRID:
                    cell = f"R{mismatch[0]:.1f}|psi{mismatch[1]:.1f}"
                    seed_results = [run_results[(scen_name, mismatch, seed)][candidate]
                                    for seed in range(1, args.seeds + 1)]
                    seed_rms = [float(result["rms"]) for result in seed_results]
                    finite_rms = [value for value in seed_rms if math.isfinite(value)]
                    median_rms = (float(np.median(seed_rms))
                                  if len(finite_rms) == args.seeds else math.nan)
                    cell_medians[cell] = median_rms
                    cell_results[cell] = {
                        "rms_e_theta_deg_by_seed": seed_rms,
                        "median_rms_e_theta_deg": median_rms,
                        "errors_by_seed": [result.get("error") for result in seed_results],
                        "all_seeds_le_10_deg": (len(finite_rms) == args.seeds
                                                and all(value <= 10.0 for value in seed_rms)),
                    }
                worst_cell = max(cell_medians, key=lambda cell: (
                    cell_medians[cell] if math.isfinite(cell_medians[cell]) else -math.inf))
                cells_passed = sum(item["all_seeds_le_10_deg"]
                                   for item in cell_results.values())
                valid_cells = sum(math.isfinite(value) for value in cell_medians.values())
                failed_seed_runs = sum(
                    error is not None
                    for item in cell_results.values()
                    for error in item["errors_by_seed"])
                summary = {
                    "median_valid_cell_median_rms_e_theta_deg": float(
                        np.median([v for v in cell_medians.values() if math.isfinite(v)])
                        if valid_cells else math.nan),
                    "worst_valid_cell": worst_cell if valid_cells else None,
                    "worst_cell_median_rms_e_theta_deg": cell_medians[worst_cell],
                    "cells_all_seeds_le_10_deg": int(cells_passed),
                    "valid_cells": int(valid_cells),
                    "failed_seed_runs": int(failed_seed_runs),
                }
                candidate_results[candidate] = {"cells": cell_results, **summary}
                print(f"{scen_name:6s} {candidate:10s} "
                      f"{summary['median_valid_cell_median_rms_e_theta_deg']:.6f} "
                      f"{(summary['worst_valid_cell'] or '-'):16s} "
                      f"{summary['worst_cell_median_rms_e_theta_deg']:.6f} "
                      f"{cells_passed}/{len(MISMATCH_GRID)} "
                      f"{valid_cells}/{len(MISMATCH_GRID)} {failed_seed_runs}")
            scenario_results[scen_name] = candidate_results

        rho_results = {}
        rho_names = ("O2-4@400", "O2-5@400")
        for scen_name in ("S2-10", "S4"):
            rho_results[scen_name] = {}
            for mismatch in MISMATCH_GRID:
                cell = f"R{mismatch[0]:.1f}|psi{mismatch[1]:.1f}"
                try:
                    stats = rho_case_candidates(None, scenarios()[scen_name], "b", mismatch,
                                                1, rho_names)
                    for candidate in rho_names:
                        rho_results[scen_name].setdefault(candidate, {})[cell] = {
                            "rho_max": stats[candidate]["rho_max"],
                            "frac_ge_1": stats[candidate]["frac_ge_1"],
                        }
                except (ArithmeticError, ValueError, np.linalg.LinAlgError) as exc:
                    for candidate in rho_names:
                        rho_results[scen_name].setdefault(candidate, {})[cell] = {
                            "error": f"{type(exc).__name__}: {exc}",
                        }
        print("rho scenario candidate rho_max_max frac_ge_1_max valid_cells")
        for scen_name, candidates in rho_results.items():
            for candidate, cells in candidates.items():
                stats = [item for item in cells.values() if "rho_max" in item]
                rho_max = max((item["rho_max"] for item in stats), default=math.nan)
                frac_ge_1 = max((item["frac_ge_1"] for item in stats), default=math.nan)
                print(f"{scen_name:6s} {candidate:10s} {rho_max:.6f} {frac_ge_1:.6f} "
                      f"{len(stats)}/{len(MISMATCH_GRID)}")

        document = {
            "target_f_slow_hz": 400.0,
            "scales": {
                "O2-4@400": {
                    "factor": O2_4_400_SCALE,
                    "reachable": O2_4_400_REACHABLE,
                    "max_f_slow_hz": O2_4_400_MAX_F_SLOW_HZ,
                    "calibration_note": "highest finite observed sample; high q_w samples "
                    "were non-monotonic and sometimes raised LinAlgError",
                },
                "O2-5@400": {
                    "factor": O2_5_400_SCALE,
                    "reachable": O2_5_400_REACHABLE,
                    "max_f_slow_hz": O2_5_400_MAX_F_SLOW_HZ,
                    "calibration_note": "highest finite observed sample in the declared "
                    "log10(s) sweep",
                },
            },
            "scenarios": scenario_results,
            "rho": rho_results,
        }
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(document, sort_keys=True, indent=2,
                                       allow_nan=True) + "\n", encoding="utf-8")
        return 0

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
