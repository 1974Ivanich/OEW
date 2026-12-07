import math

import pytest

from tools import bm1109_sensorless_bench as sb


class _OracleObserver:
    def __init__(self, plant):
        self.plant = plant

    def step(self, v_ab_applied, i_ab_meas, theta_dq, omega_dq):
        tr = self.plant.truth()
        return sb.ObserverOutput(tr.theta_e, tr.omega_e, 0.0)


class _FrozenObserver:
    def step(self, v_ab_applied, i_ab_meas, theta_dq, omega_dq):
        return sb.ObserverOutput(0.0, 0.0, 0.0)


def _run_sensorless_test_case(name, start, observer_type=_OracleObserver):
    scenario = sb.scenarios_b()[name]
    params, drive = sb.PmsmParams(), sb.DriveConfig()
    omega_m0 = scenario.profile(0.0) if scenario.profile is not None else 0.0
    plant = sb.PmsmPlant(params, drive, omega_m0=omega_m0,
                         theta0=sb.theta0_for_seed(1), load=scenario.load)
    plant.speed_profile = scenario.profile
    observer = observer_type(plant) if observer_type is _OracleObserver else observer_type()
    result = sb.run_sensorless(
        plant, sb.MeasurementModel.mismatched(), 1, observer,
        int(round(scenario.duration / drive.ts)), start,
        iq_ref=scenario.iq, scenario=scenario)
    return result, plant


@pytest.mark.implementation
def test_sensorless_oracle_switches_on_s4_b():
    result, _ = _run_sensorless_test_case("S4-B", "enc")
    assert result["switched"]
    assert 0.1 <= result["t_switch"] <= 0.12
    assert result["n_fallbacks"] == 0
    assert result["rms_e_theta_deg"] < 0.5
    assert "voltage_clamp_fraction" in result


@pytest.mark.implementation
def test_sensorless_oracle_s1_switches_and_reaches_speed_reference():
    result, _ = _run_sensorless_test_case("S1", "if")
    assert result["switched"]
    assert result["omega_if_at_switch"] >= 99.0
    assert result["n_fallbacks"] == 0
    assert result["final_omega_m"] == pytest.approx(0.5 * sb.N_MAX, rel=0.05)


@pytest.mark.implementation
@pytest.mark.parametrize(("scenario", "start"), (("S1", "if"), ("S4-B", "enc")))
def test_frozen_sensorless_observer_never_switches(scenario, start):
    result, _ = _run_sensorless_test_case(scenario, start, _FrozenObserver)
    assert result["switched"] is False
    assert math.isnan(result["t_switch"])
    assert math.isnan(result["rms_e_theta_deg"])
    assert result["success"] is False


@pytest.mark.implementation
def test_sensorless_sl_control_reads_true_angle_only_in_metric_logger(monkeypatch):
    scenario = sb.scenarios_b()["S4-B"]
    params, drive = sb.PmsmParams(), sb.DriveConfig()
    base = sb.PmsmPlant(params, drive, omega_m0=scenario.profile(0.0),
                        theta0=sb.theta0_for_seed(1), load=scenario.load)
    base.speed_profile = scenario.profile

    class Guard:
        def __init__(self):
            self.checked = False
            self.metric_access = False

    guard = Guard()

    class TruthProxy:
        def __init__(self, truth):
            self._truth = truth

        def __getattr__(self, name):
            if name == "theta_e" and guard.checked and not guard.metric_access:
                raise AssertionError("true angle read outside metric logger")
            return getattr(self._truth, name)

    class PlantProxy:
        def __getattr__(self, name):
            return getattr(base, name)

        def truth(self):
            if base.t >= 0.12:
                guard.checked = True
            return TruthProxy(base.truth())

    original_metric_theta = sb._metric_theta

    def metric_theta(tr):
        guard.metric_access = True
        try:
            return original_metric_theta(tr)
        finally:
            guard.metric_access = False

    monkeypatch.setattr(sb, "_metric_theta", metric_theta)
    proxy = PlantProxy()
    result = sb.run_sensorless(
        proxy, sb.MeasurementModel.mismatched(), 1, _OracleObserver(base),
        int(round(scenario.duration / drive.ts)), "enc",
        iq_ref=scenario.iq, scenario=scenario)
    assert result["switched"]
    assert result["n_fallbacks"] == 0
