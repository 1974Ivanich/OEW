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


def _run_sensorless_test_case(name, start, observer_type=_OracleObserver,
                              record_trace=False, transition="v012"):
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
        iq_ref=scenario.iq, scenario=scenario, record_trace=record_trace,
        transition=transition, omega_m0=omega_m0)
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
def test_sensorless_oracle_v013_switches_on_s4_b():
    result, _ = _run_sensorless_test_case("S4-B", "enc", transition="v013")
    assert result["switched"]
    assert 0.1 <= result["t_switch"] <= 0.12
    assert result["n_fallbacks"] == 0
    assert result["rms_e_theta_deg"] < 0.5


@pytest.mark.implementation
def test_sensorless_oracle_s1_switches_and_reaches_speed_reference():
    result, _ = _run_sensorless_test_case("S1", "if", record_trace=True)
    assert result["switched"]
    assert result["omega_if_at_switch"] >= 99.0
    assert result["n_fallbacks"] == 0
    trace = result["trace_b"]
    window_start = trace["t"][-1] - 0.3
    omega_m = [trace["omega_e"][i] / sb.PmsmParams().p
               for i, time_s in enumerate(trace["t"]) if time_s >= window_start]
    target = 0.5 * sb.N_MAX
    assert sum(omega_m) / len(omega_m) == pytest.approx(target, rel=0.05)
    assert max(omega_m) - min(omega_m) < 0.05 * target


@pytest.mark.implementation
def test_sensorless_oracle_v013_s1_switches_and_reaches_speed_reference():
    result, _ = _run_sensorless_test_case(
        "S1", "if", record_trace=True, transition="v013")
    assert result["switched"]
    assert result["omega_if_at_switch"] >= 99.0
    assert result["n_fallbacks"] == 0
    assert result["i_ref_ab_step_at_switch_a"] < 0.5
    trace = result["trace_b"]
    window_start = trace["t"][-1] - 0.3
    omega_m = [trace["omega_e"][i] / sb.PmsmParams().p
               for i, time_s in enumerate(trace["t"]) if time_s >= window_start]
    target = 0.5 * sb.N_MAX
    assert sum(omega_m) / len(omega_m) == pytest.approx(target, rel=0.05)
    assert max(omega_m) - min(omega_m) < 0.05 * target


@pytest.mark.implementation
def test_sensorless_oracle_v011_s1_reference_step_is_large():
    result, _ = _run_sensorless_test_case("S1", "if", transition="v011")
    assert result["switched"]
    assert result["i_ref_ab_step_at_switch_a"] > 1.0


@pytest.mark.implementation
def test_v013_sl_uses_raw_omega_hat_and_filtered_speed_pi_feedback():
    result, _ = _run_sensorless_test_case(
        "S1", "if", record_trace=True, transition="v013")
    trace = result["trace_b"]
    sl_indices = [i for i, mode in enumerate(trace["mode"])
                  if mode == "sl" and math.isfinite(trace["omega_pi_feedback"][i])]
    assert sl_indices
    assert all(trace["omega_ctrl"][i] == pytest.approx(
        trace["omega_hat"][i], abs=1e-12) for i in sl_indices)
    p = sb.PmsmParams().p
    assert all(trace["omega_pi_feedback"][i] == pytest.approx(
        trace["omega_f"][i] / p, abs=1e-12) for i in sl_indices)
    assert any(abs(trace["omega_hat"][i] - trace["omega_f"][i]) > 1e-6
               for i in sl_indices)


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


@pytest.mark.implementation
@pytest.mark.parametrize(("scenario_name", "candidate", "expected"), (
    ("S1", "O2-5", {
        "switched": True,
        "t_switch": 0.43040000000028966,
        "n_fallbacks": 0,
        "e_theta_at_switch_deg": 10.73548519745212,
        "e_theta_max_50ms_deg": 10.73548519745212,
        "rms_e_theta_deg": 0.9318005177353258,
        "p95_e_theta_deg": 1.6874517340193391,
        "max_e_theta_deg": 2.5671590849218338,
        "rms_e_omega_rad_s": 26.372802692856016,
        "K_T": 0.9670873165951299,
        "voltage_clamp_fraction": 0.0,
        "success": True,
        "omega_if_at_switch": 113.62560000000353,
        "final_omega_m": 82.32998905279823,
        "final_mode": "sl",
    }),
    ("S4-B", "O1a", {
        "switched": True,
        "t_switch": 0.10999999999999005,
        "n_fallbacks": 0,
        "e_theta_at_switch_deg": 0.47701060779774507,
        "e_theta_max_50ms_deg": 0.8939761802096096,
        "rms_e_theta_deg": 0.511568839235729,
        "p95_e_theta_deg": 0.7822127234665177,
        "max_e_theta_deg": 0.8511833002116597,
        "rms_e_omega_rad_s": 2.083863341523984,
        "K_T": 0.9999462817304321,
        "voltage_clamp_fraction": 0.0,
        "success": True,
        "omega_if_at_switch": math.nan,
        "final_omega_m": 165.0,
        "final_mode": "sl",
    }),
))
def test_v011_matches_pinned_bench_b_results(scenario_name, candidate, expected):
    scenario = sb.scenarios_b()[scenario_name]
    params, drive = sb.PmsmParams(), sb.DriveConfig()
    omega_m0 = scenario.profile(0.0) if scenario.profile is not None else 0.0
    plant = sb.PmsmPlant(params, drive, omega_m0=omega_m0,
                         theta0=sb.theta0_for_seed(1), load=scenario.load)
    plant.speed_profile = scenario.profile
    obs_params = params.scaled(r=1.0, psi=1.0)
    observer = sb.build_candidates(None, obs_params, drive, omega_m0,
                                   (candidate,))[candidate]
    result = sb.run_sensorless(
        plant, sb.MeasurementModel.mismatched(), 1, observer,
        int(round(scenario.duration / drive.ts)),
        "if" if scenario_name == "S1" else "enc",
        iq_ref=scenario.iq, scenario=scenario, ctrl_params=obs_params,
        transition="v011", omega_m0=omega_m0)
    # Bit-exact v0.11 reproduction is same-machine (BLAS-dependent); cross-platform pin is 1%.
    for field, expected_value in expected.items():
        actual = result[field]
        if isinstance(expected_value, float) and math.isnan(expected_value):
            assert math.isnan(actual)
        elif isinstance(expected_value, (bool, int, str)):
            assert actual == expected_value
        else:
            # Extreme statistics are more BLAS-sensitive than RMS/means.
            rel = (5e-2 if field.startswith(("max_", "p95_")) or field == "e_theta_max_50ms_deg"
                   else 1e-2)
            assert actual == pytest.approx(expected_value, rel=rel, abs=1e-6)


@pytest.mark.implementation
def test_speed_filter_30_hz_time_constant():
    ts = sb.DriveConfig().ts
    filt = sb.SpeedFilter(0.0, ts)
    tau = 1.0 / (2.0 * math.pi * 30.0)
    frames = round(tau / ts)
    for _ in range(frames):
        value = filt.update(1.0)
    assert value == pytest.approx(1.0 - math.exp(-1.0), abs=filt.alpha)


@pytest.mark.implementation
def test_v012_speed_pi_uses_declared_8_hz_crossover():
    params = sb.PmsmParams()
    omega_c = 2.0 * math.pi * 8.0
    kt = 1.5 * params.p * params.psi_f
    pi = sb._sensorless_speed_pi(params, sb.DriveConfig().ts, 0.0)
    assert pi.kp == pytest.approx(omega_c * params.J / kt)
    assert pi.ki == pytest.approx(pi.kp * omega_c / 5.0)


@pytest.mark.implementation
def test_current_controller_ff_and_integrators_rotate_without_alpha_beta_step():
    ctrl = sb.DqCurrentController(sb.PmsmParams(), sb.DriveConfig().ts)
    ctrl.int_d, ctrl.int_q = 3.25, -7.5
    theta_old, theta_new = 1.23, -0.47
    omega_old, omega_new = 101.0, 83.0
    i_ab = (2.5, -1.75)
    ff_old = ctrl.feedforward(sb.park(*i_ab, theta_old), omega_old)
    before = sb.inv_park(ctrl.int_d + ff_old[0], ctrl.int_q + ff_old[1], theta_old)
    sb._preserve_current_controller_output(
        ctrl, i_ab, theta_old, omega_old, theta_new, omega_new)
    ff_new = ctrl.feedforward(sb.park(*i_ab, theta_new), omega_new)
    after = sb.inv_park(ctrl.int_d + ff_new[0], ctrl.int_q + ff_new[1], theta_new)
    assert after == pytest.approx(before, abs=1e-9)


@pytest.mark.implementation
def test_v012_oracle_s1_handoff_is_bumpless_and_ramps_id_reference():
    result, _ = _run_sensorless_test_case("S1", "if", record_trace=True)
    assert result["iq_step_at_switch_a"] < 0.5
    snapshot = result["switch_snapshot"]
    columns = result["switch_snapshot_columns"]
    id0 = snapshot[5][columns.index("id_ctrl")]
    trace = result["trace_b"]
    target = result["t_switch"] + 0.025
    idx_25ms = min(range(len(trace["t"])), key=lambda i: abs(trace["t"][i] - target))
    assert trace["id_ref"][idx_25ms] == pytest.approx(id0 / 2.0, rel=0.05, abs=1e-3)
    idx_55ms = min(range(len(trace["t"])),
                   key=lambda i: abs(trace["t"][i] - (result["t_switch"] + 0.055)))
    assert trace["id_ref"][idx_55ms] == 0.0
    k_sw = next(i for i, mode in enumerate(trace["mode"]) if mode == "sl")
    last = min(len(trace["t"]), k_sw + round(0.010 / sb.DriveConfig().ts) + 1)
    id0_true, iq0_true = trace["id_true"][k_sw], trace["iq_true"][k_sw]
    excursion = max(math.hypot(trace["id_true"][i] - id0_true,
                               trace["iq_true"][i] - iq0_true)
                    for i in range(k_sw, last))
    assert result["i_dq_true_excursion_10ms_a"] == pytest.approx(excursion)
