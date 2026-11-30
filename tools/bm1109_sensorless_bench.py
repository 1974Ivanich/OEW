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
import math
import shutil
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol, Sequence

import numpy as np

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
        w_e = P.p * w_m
        did = (v_d - P.R * i_d + w_e * P.Lq * i_q) / P.Ld
        diq = (v_q - P.R * i_q - w_e * (P.Ld * i_d + P.psi_f)) / P.Lq
        te = 1.5 * P.p * (P.psi_f * i_q + (P.Ld - P.Lq) * i_d * i_q)
        dw = 0.0 if self.speed_locked else (te - self.load(t) - P.B * w_m) / P.J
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

    def __init__(self, ts: float, wn: float, zeta: float = 0.7):
        self.ts, self.kp, self.ki = ts, 2.0 * zeta * wn, wn * wn
        self.theta, self.omega, self.integ = 0.0, 0.0, 0.0

    def update(self, theta_meas: float) -> tuple[float, float]:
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
                 dc_release: tuple[float, float] | None = None):
        self.p, self.ts, self.kappa, self.omega_c_min = params, ts, kappa, omega_c_min
        self.dc_release = dc_release
        self.t = 0.0
        self.psi = [0.0, 0.0]
        self.pll = AnglePll(ts, pll_wn)

    @property
    def omega_c(self) -> float:
        """Правило ТЗ v0.10 §5.6: `ω_c = max(κ·|ω̂_e|, ω_c,min)`, объявлено до прогона."""
        wc = max(self.kappa * abs(self.pll.omega), self.omega_c_min)
        if self.dc_release is None:
            return wc
        t_on, t_ramp = self.dc_release
        return wc * min(1.0, max(0.0, 1.0 - (self.t - t_on) / t_ramp))

    def step(self, v_ab_applied: tuple[float, float], i_ab_meas: tuple[float, float],
             theta_dq: float, omega_dq: float) -> ObserverOutput:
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

    def update(self, i_dq: tuple[float, float], ref_dq: tuple[float, float],
               omega_e: float) -> tuple[float, float]:
        ed, eq = ref_dq[0] - i_dq[0], ref_dq[1] - i_dq[1]
        self.int_d += self.ki_d * ed * self.ts
        self.int_q += self.ki_q * eq * self.ts
        vd = self.kp_d * ed + self.int_d - omega_e * self.p.Lq * i_dq[1]
        vq = self.kp_q * eq + self.int_q + omega_e * (self.p.Ld * i_dq[0] + self.p.psi_f)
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


def run_observer_only(plant: PmsmPlant, meas: MeasurementModel, seed: int,
                      observers: dict[str, Observer], frames: int,
                      iq_ref: Callable[[float], float] = lambda t: 0.0,
                      ctrl_params: PmsmParams | None = None) -> RunResult:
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
        tr = plant.truth()
        i_ab = meas.sample(tr, rng)
        v_eff = effective_voltage(log, k, drive)
        for name, obs in observers.items():
            out = obs.step(v_eff, i_ab, *own[name])
            own[name] = (out.theta_e, out.omega_e)
            th_hat[name][k], om_hat[name][k] = out.theta_e, out.omega_e
        t_arr[k], th_arr[k], om_arr[k] = tr.t, tr.theta_e, tr.omega_e
        i_dq = park(*i_ab, tr.theta_e)
        v_dq = ctrl.update(i_dq, (0.0, iq_ref(tr.t)), tr.omega_e)
        v_ab = inv_park(*v_dq, tr.theta_e + tr.omega_e * (drive.t_d + 0.5 * drive.ts))
        log.append(plant.command(*v_ab))
        plant.advance()
    return RunResult(t_arr, th_arr, om_arr, th_hat, om_hat)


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
