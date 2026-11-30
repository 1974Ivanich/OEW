"""Шаг 3 §9 ТЗ v0.9: негативный контроль N1 обязан провалиться, O1a — нет."""
from __future__ import annotations

import numpy as np
import pytest

from tools import bm1109_sensorless_bench as sb

P = sb.PmsmParams()
TS = sb.DriveConfig().ts
FRAMES = 2500            # 0.5 с
WINDOW = slice(1250, None)


def _run(meas: sb.MeasurementModel, seed: int = 1) -> sb.RunResult:
    plant = sb.PmsmPlant(P, omega_m0=165.0)
    plant.speed_locked = True     # S4, установившаяся скорость (динамометр)
    obs = {"O1a": sb.FluxObserverO1a(P, TS), "N1": sb.make_n1(P, TS)}
    return sb.run_observer_only(plant, meas, seed, obs, FRAMES, iq_ref=lambda t: 5.0)


@pytest.fixture(scope="module")
def offset_run() -> sb.RunResult:
    return _run(sb.MeasurementModel.mismatched())


@pytest.mark.integration
def test_n1_fails_angle_criterion_under_current_offset(offset_run):
    st = sb.error_stats_deg(offset_run.e_theta("N1")[WINDOW])
    assert st["rms"] > 5.0


@pytest.mark.integration
def test_o1a_passes_angle_criterion_under_same_offset(offset_run):
    st = sb.error_stats_deg(offset_run.e_theta("O1a")[WINDOW])
    assert st["rms"] <= 5.0 and st["max"] <= 10.0


@pytest.mark.integration
def test_o1a_ideal_measurement_tracks_speed():
    r = _run(sb.MeasurementModel.ideal())
    assert sb.error_stats_deg(r.e_theta("O1a")[WINDOW])["rms"] <= 2.0
    # различение: без смещения N1 проходит — провал выше вызван именно смещением
    assert sb.error_stats_deg(r.e_theta("N1")[WINDOW])["rms"] <= 5.0
    e_w = r.omega_e[WINDOW] - r.omega_hat["O1a"][WINDOW]
    assert np.sqrt(np.mean(e_w ** 2)) < 0.05 * P.p * 165.0


@pytest.mark.implementation
def test_effective_voltage_uses_nominal_delay():
    drv = sb.DriveConfig()
    log = [(float(k), 0.0) for k in range(10)]
    # t_d = 1.5·Ts: на [t_4, t_5] действуют команды 2 и 3 пополам
    assert sb.effective_voltage(log, 5, drv)[0] == pytest.approx(2.5)
