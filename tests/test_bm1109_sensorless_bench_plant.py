"""Шаг 2 §9 ТЗ v0.9: объект СДПМ (RK4/ZOH/задержка/dead-time), модели измерения, wrap."""
from __future__ import annotations

import inspect
import math

import numpy as np
import pytest

from tools import bm1109_sensorless_bench as sb

P = sb.PmsmParams()
TS = sb.DriveConfig().ts


def run(plant: sb.PmsmPlant, frames: int, v_ab=(0.0, 0.0)) -> None:
    for _ in range(frames):
        plant.command(*v_ab)
        plant.advance()


# ── wrap / метрики ────────────────────────────────────────────────────────────

@pytest.mark.numerics
def test_wrap_and_sign_of_angle_error():
    e = sb.angle_error(math.radians(0.1), math.radians(359.9))
    assert math.degrees(e) == pytest.approx(0.2, abs=1e-9)
    assert math.degrees(sb.angle_error(math.radians(359.9), math.radians(0.1))) == \
        pytest.approx(-0.2, abs=1e-9)
    assert sb.wrap_pi(math.pi) == math.pi and sb.wrap_pi(-math.pi) == math.pi
    arr = sb.wrap_pi(np.array([3 * math.pi, -3 * math.pi + 1e-9, 0.0]))
    assert np.all(arr <= math.pi) and np.all(arr > -math.pi)


@pytest.mark.numerics
def test_error_stats_use_absolute_wrapped_error():
    st = sb.error_stats_deg(np.radians([3.0, -4.0, 0.0, 0.0]))
    assert st["max"] == pytest.approx(4.0)
    assert st["rms"] == pytest.approx(math.sqrt((9 + 16) / 4))


@pytest.mark.implementation
def test_fixed_per_unit_bases():
    b = sb.Bases()
    assert b.voltage == pytest.approx(115.5)
    assert b.inductance == pytest.approx(17.5e-3)
    assert b.resistance == pytest.approx(11.55)
    assert sb.DriveConfig().u_dc / b.voltage == pytest.approx(2.597, abs=1e-3)


# ── объект ────────────────────────────────────────────────────────────────────

@pytest.mark.physics
def test_locked_rotor_step_matches_rl_response_after_delay():
    plant = sb.PmsmPlant(P, dead_time=False)
    plant.speed_locked = True
    v = 10.0
    tau = P.Ld / P.R
    d = sb.DriveConfig().t_d
    for k in range(1, 9):
        plant.command(v, 0.0)
        plant.advance()
        t_on = max(0.0, k * TS - d)
        assert plant.truth().i_d == pytest.approx(v / P.R * (1 - math.exp(-t_on / tau)),
                                                  rel=1e-6, abs=1e-12)
    assert plant.truth().i_q == pytest.approx(0.0, abs=1e-12)


@pytest.mark.physics
def test_short_circuit_at_locked_speed_reaches_analytic_steady_state():
    w_m = 165.0
    plant = sb.PmsmPlant(P, omega_m0=w_m, dead_time=False)
    plant.speed_locked = True
    run(plant, 200)  # 40 мс ≫ L/R = 0.53 мс
    w = P.p * w_m
    den = P.R ** 2 + (w * P.Ld) ** 2
    tr = plant.truth()
    assert tr.i_d == pytest.approx(-w * w * P.Ld * P.psi_f / den, rel=1e-6)
    assert tr.i_q == pytest.approx(-P.R * w * P.psi_f / den, rel=1e-6)
    assert tr.torque < 0  # торможение при вращении вперёд


@pytest.mark.numerics
def test_rk4_converges_at_fourth_order():
    def final(substeps: int) -> np.ndarray:
        plant = sb.PmsmPlant(P, sb.DriveConfig(substeps=substeps), omega_m0=165.0,
                             dead_time=False)
        run(plant, 10)
        return plant.x.copy()

    ref = final(160)
    e20 = np.abs(final(20) - ref)[:2].max()
    e40 = np.abs(final(40) - ref)[:2].max()
    assert e20 < 1e-4
    assert e20 / e40 > 10.0


@pytest.mark.physics
def test_dead_time_reduces_effective_voltage_against_current():
    drv = sb.DriveConfig()
    plant = sb.PmsmPlant(P, drv)
    plant.speed_locked = True
    v = 20.0
    run(plant, 50, (v, 0.0))
    dv = drv.t_dead / drv.t_pwm * drv.u_dc
    assert plant.truth().i_d == pytest.approx((v - 4.0 * dv / 3.0) / P.R, rel=1e-6)


@pytest.mark.physics
def test_mechanics_follow_load_torque_without_magnet():
    load = 1.0
    plant = sb.PmsmPlant(P.scaled(psi=0.0), load=lambda t: load, dead_time=False)
    run(plant, 25)
    assert plant.truth().omega_m == pytest.approx(-load * 25 * TS / P.J, rel=1e-9)
    assert plant.truth().theta_m == pytest.approx(-0.5 * load * (25 * TS) ** 2 / P.J,
                                                  rel=1e-9)


@pytest.mark.physics
def test_voltage_command_is_clamped_to_linear_svpwm_limit():
    plant = sb.PmsmPlant(P)
    va, vb = plant.command(1000.0, 1000.0)
    assert math.hypot(va, vb) == pytest.approx(sb.DriveConfig().u_dc / math.sqrt(3))
    assert va == pytest.approx(vb)


@pytest.mark.physics
def test_truth_angle_definition():
    th0 = 0.3
    plant = sb.PmsmPlant(P, omega_m0=10.0, theta_m0=2.0, theta0=th0, dead_time=False)
    tr = plant.truth()
    assert tr.theta_e == pytest.approx(sb.wrap_2pi(P.p * 2.0 + th0))
    assert tr.omega_e == pytest.approx(P.p * 10.0)


# ── модели измерения ──────────────────────────────────────────────────────────

def _truth(i_alpha: float, i_beta: float) -> sb.Truth:
    return sb.Truth(0, 0, 0, 0, 0, 0, 0, 0, i_alpha, i_beta)


@pytest.mark.implementation
def test_ideal_measurement_without_noise_is_exact_to_quantization():
    m = sb.MeasurementModel.ideal(noise_rms=0.0)
    ia, ib = m.sample(_truth(3.0, -1.5), sb.make_rng(1))
    assert abs(ia - 3.0) <= m.lsb and abs(ib + 1.5) <= 2 * m.lsb
    phase_a = ia
    assert phase_a / m.lsb == pytest.approx(round(phase_a / m.lsb), abs=1e-9)


@pytest.mark.implementation
def test_mismatched_measurement_distorts_alpha_beta():
    m = sb.MeasurementModel.mismatched(noise_rms=0.0)
    ia, _ = m.sample(_truth(5.0, 0.0), sb.make_rng(1))
    assert ia == pytest.approx(5.0 * 1.02 + 0.05, abs=m.lsb)


@pytest.mark.implementation
def test_measurement_noise_is_seeded():
    m = sb.MeasurementModel.ideal()
    tr = _truth(1.0, 1.0)
    a = [m.sample(tr, rng) for rng in [sb.make_rng(7)] for _ in range(50)]
    b = [m.sample(tr, rng) for rng in [sb.make_rng(7)] for _ in range(50)]
    c = [m.sample(tr, rng) for rng in [sb.make_rng(8)] for _ in range(50)]
    assert a == b and a != c


# ── гейт целостности §4 ───────────────────────────────────────────────────────

@pytest.mark.implementation
def test_observer_step_signature_has_no_truth_access():
    params = list(inspect.signature(sb.Observer.step).parameters)[1:]
    assert tuple(params) == sb.OBSERVER_STEP_PARAMS
    hints = " ".join(str(a) for a in sb.Observer.step.__annotations__.values())
    assert "Truth" not in hints and "PmsmPlant" not in hints
