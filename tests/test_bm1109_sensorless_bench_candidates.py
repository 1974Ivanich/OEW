"""Шаг 4 §9 ТЗ v0.10: O1b, O2-4, O2-5 в S4 (P0.5-A)."""
from __future__ import annotations

import inspect

import numpy as np
import pytest

from tools import bm1109_sensorless_bench as sb

P, D = sb.PmsmParams(), sb.DriveConfig()
TS, W_E = D.ts, P.p * 165.0
WINDOW = slice(1250, None)


def _s4(meas: sb.MeasurementModel, dead_time: bool) -> sb.RunResult:
    plant = sb.PmsmPlant(P, omega_m0=165.0, dead_time=dead_time)
    plant.speed_locked = True
    obs = {"O1b": sb.FluxObserverO1b(P, TS),
           "O2-4": sb.LuenbergerO2(P, TS, omega0=W_E),
           "O2-5": sb.LuenbergerO2(P, TS, with_load=True, omega0=W_E)}
    return sb.run_observer_only(plant, meas, 1, obs, 2500, iq_ref=lambda t: 5.0)


@pytest.fixture(scope="module")
def clean():
    return _s4(sb.MeasurementModel.ideal(noise_rms=0.0), dead_time=False)


@pytest.fixture(scope="module")
def dirty():
    return _s4(sb.MeasurementModel.mismatched(), dead_time=True)


@pytest.mark.implementation
@pytest.mark.parametrize("cls", [sb.FluxObserverO1b, sb.LuenbergerO2])
def test_candidate_step_signature(cls):
    assert tuple(inspect.signature(cls.step).parameters)[1:] == sb.OBSERVER_STEP_PARAMS


@pytest.mark.integration
@pytest.mark.parametrize("name,rms_max", [("O1b", 2.0), ("O2-4", 0.5), ("O2-5", 0.5)])
def test_converges_in_s4_without_mismatch_and_noise(clean, name, rms_max):
    assert sb.error_stats_deg(clean.e_theta(name)[WINDOW])["rms"] <= rms_max
    assert np.mean(clean.omega_hat[name][WINDOW]) == pytest.approx(W_E, rel=0.01)


@pytest.mark.integration
@pytest.mark.parametrize("name", ["O1b", "O2-4", "O2-5"])
def test_stays_bounded_with_dead_time_and_measurement_b(dirty, name):
    assert np.all(np.isfinite(dirty.theta_hat[name]))
    assert sb.error_stats_deg(dirty.e_theta(name)[WINDOW])["max"] <= 10.0


@pytest.mark.numerics
def test_expm_matches_rotation():
    a = np.array([[0.0, -1.0], [1.0, 0.0]]) * 2.0
    c, s = np.cos(2.0), np.sin(2.0)
    assert np.allclose(sb._expm(a), [[c, -s], [s, c]], atol=1e-12)
