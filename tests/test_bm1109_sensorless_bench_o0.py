"""Шаг 4 §9 ТЗ v0.10: O0 (как есть) и O0-R (диагностика) на объекте статьи, P0.5-A, S4."""
from __future__ import annotations

import ctypes
import inspect

import numpy as np
import pytest

from tools import bm1109_sensorless_bench as sb

P, D = sb.PmsmParams(), sb.DriveConfig()
FRAMES = 2500
WINDOW = slice(1250, None)
W_E = P.p * 165.0


@pytest.fixture(scope="module")
def lib(tmp_path_factory) -> ctypes.CDLL:
    return sb.load_o0_library(sb.build_o0_library(tmp_path_factory.mktemp("o0a")))


@pytest.fixture(scope="module")
def s4(lib) -> sb.RunResult:
    plant = sb.PmsmPlant(P, omega_m0=165.0)
    plant.speed_locked = True
    obs = {"O0": sb.O0Adapter(lib, P, D),
           "O0-R": sb.O0Adapter(lib, P, D, sb.O0R_KP, sb.O0R_KI)}
    return sb.run_observer_only(plant, sb.MeasurementModel.mismatched(), 1, obs, FRAMES,
                                iq_ref=lambda t: 5.0)


@pytest.mark.implementation
def test_o0_adapter_has_observer_signature():
    params = tuple(inspect.signature(sb.O0Adapter.step).parameters)[1:]
    assert params == sb.OBSERVER_STEP_PARAMS


@pytest.mark.diagnostic
def test_o0_standard_gains_do_not_lock_from_cold_start_in_s4(s4):
    # f_n ≈ 2.15 Гц: за 0.5 с PLL не догоняет 105 Гц — честный baseline «как есть»
    assert abs(s4.omega_hat["O0"][-1]) < 0.1 * W_E
    assert sb.error_stats_deg(s4.e_theta("O0")[WINDOW])["rms"] > 25.0


@pytest.mark.diagnostic
def test_o0r_locks_in_s4_with_half_frame_lead(s4):
    assert abs(s4.omega_hat["O0-R"][-1] - W_E) < 0.01 * W_E
    e = np.degrees(s4.e_theta("O0-R")[WINDOW])
    assert sb.error_stats_deg(np.radians(e))["rms"] <= 5.0
    # V[k−1]/ΔI[k] относятся к t_k − Ts/2, PLL выдаёт θ после шага +ω·Ts → опережение ≈ ω_e·Ts/2
    assert np.mean(e) == pytest.approx(-np.degrees(W_E * D.ts / 2), abs=0.6)
