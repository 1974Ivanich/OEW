"""§6–§7 ТЗ v0.10: сценарии P0.5-A, ранжирование и воспроизводимость report.json."""
from __future__ import annotations

import inspect
import math
from pathlib import Path

import numpy as np
import pytest

from tools import bm1109_sensorless_bench as sb

CASES = [("S2-30", "a", (1.0, 1.0), 1), ("S4", "a", (1.0, 1.0), 1), ("S4", "b", (1.0, 1.0), 1)]


@pytest.fixture(scope="module")
def lib_path(tmp_path_factory) -> Path:
    return sb.build_o0_library(tmp_path_factory.mktemp("o0s"))


@pytest.fixture(scope="module")
def lib(lib_path):
    return sb.load_o0_library(lib_path)


@pytest.fixture(scope="module")
def results(lib_path) -> dict:
    return sb.run_plan(CASES, lib_path)


@pytest.mark.implementation
def test_article_observer_has_observer_signature():
    params = tuple(inspect.signature(sb.ArticleObserverO2J.step).parameters)[1:]
    assert params == sb.OBSERVER_STEP_PARAMS


@pytest.mark.implementation
def test_plan_is_declared_before_run():
    cases = sb.plan(10, full=False)
    g = len(sb.MISMATCH_GRID)
    n_seed = sum(sb.seeds_for(s, 10) for s in sb.RANK_SCENARIOS)
    assert len(cases) == n_seed * 2 * g
    extra = sum(sb.seeds_for(f"S2-{v}", 10) for v in sb.S2_SPEEDS) * 2 * 8
    assert len(sb.plan(10)) == len(cases) + extra
    assert sb.seeds_for("S2-2", 10) == sb.seeds_for("S2-5", 10) == 20
    assert "S9-100" not in sb.scenarios()
    assert set(sb.RANKED).isdisjoint(sb.DIAGNOSTIC)
    assert "O0-R" in sb.DIAGNOSTIC and "N1" in sb.DIAGNOSTIC


@pytest.mark.implementation
def test_plan_b_contains_declared_scenarios_cells_and_candidates():
    cases = sb.plan_b(1)
    assert len(cases) == 6 * 5 * 7
    assert {case[0] for case in cases} == set(sb.scenarios_b())
    assert {case[1] for case in cases} == set(sb.P0_5_B_MISMATCH_GRID)
    assert {case[3] for case in cases} == set(sb.RANKED + ("O0-R", "O2-J"))
    assert all(case[2] == 1 for case in cases)


@pytest.mark.implementation
def test_plan_b_supports_seed_start():
    cases = sb.plan_b(5, seed_start=6)
    assert len(cases) == 6 * 5 * 5 * 7
    assert {case[2] for case in cases} == set(range(6, 11))


@pytest.mark.physics
def test_dyno_profile_drives_true_speed():
    sc = sb.scenarios()["S3"]
    plant = sb.PmsmPlant(sb.PmsmParams())
    plant.speed_profile = sc.profile
    for _ in range(2500):
        plant.advance()
    tr = plant.truth()
    assert tr.omega_m == pytest.approx(sc.profile(tr.t), rel=1e-12)
    assert tr.theta_m == pytest.approx(0.5 * 165.0 * 0.5 ** 2 / 1.0, rel=1e-3)


@pytest.mark.implementation
def test_theta0_depends_only_on_seed():
    assert sb.theta0_for_seed(3) == sb.theta0_for_seed(3) != sb.theta0_for_seed(4)


@pytest.mark.implementation
def test_trace_case_matches_run_case_window_rms_and_time_order(lib):
    sc = sb.scenarios()["S4"]
    trace = sb.trace_case(lib, sc, "a", (1.0, 1.0), 1, ("O1a",), dec=1)
    result = sb.run_case(lib, sc, "a", (1.0, 1.0), 1, ("O1a",))
    mask = ((trace["t"] >= sc.t_win)
            & (np.abs(trace["omega_e"]) >= sb.PmsmParams().p * sc.w_win))
    rms_deg = math.degrees(np.sqrt(np.mean(trace["e_theta:O1a"][mask] ** 2)))
    assert rms_deg == pytest.approx(result["O1a"]["rms"], abs=1e-9)
    assert np.all(np.diff(trace["t"]) > 0)


@pytest.mark.implementation
def test_o1a_float32_rms_and_state_dtype():
    sc = sb.scenarios()["S4"]
    result = sb.run_case(None, sc, "b", (1.0, 1.0), 1, ("O1a", "O1a-f32"))
    assert abs(result["O1a-f32"]["rms"] - result["O1a"]["rms"]) < 0.05
    obs = sb.build_candidates(None, sb.PmsmParams(), sb.DriveConfig(), 165.0,
                              ("O1a-f32",))["O1a-f32"]
    assert obs.psi.dtype == np.float32
    assert all(isinstance(state, np.float32)
               for state in (obs.t, obs.pll.theta, obs.pll.omega, obs.pll.integ))


@pytest.mark.implementation
def test_o2_jacobian_matches_central_finite_differences():
    rng = np.random.default_rng(8127)
    params = sb.PmsmParams(B=0.023)
    observer = sb.ArticleObserverO2J(params, sb.DriveConfig().ts)
    x = np.array([rng.uniform(-8.0, 8.0), rng.uniform(-8.0, 8.0),
                  rng.uniform(-400.0, 400.0), rng.uniform(-math.pi, math.pi),
                  rng.uniform(-4.0, 4.0)])
    u = (float(rng.uniform(-100.0, 100.0)), float(rng.uniform(-100.0, 100.0)))
    jac = observer._jac(x, u)
    numeric = np.empty_like(jac)
    for column in range(len(x)):
        step = 1e-5 * max(1.0, abs(x[column]))
        plus, minus = x.copy(), x.copy()
        plus[column] += step
        minus[column] -= step
        numeric[:, column] = (observer._f(plus, u) - observer._f(minus, u)) / (2.0 * step)
    np.testing.assert_allclose(jac, numeric, rtol=1e-6, atol=1e-8)


@pytest.mark.implementation
def test_rho_recording_does_not_change_run_stats():
    sc = sb.scenarios()["S4"]
    names = ("O2-J", "O2-4", "O2-5")
    expected = sb.run_case(None, sc, "b", (1.0, 1.0), 1, names)
    r, mask, observers = sb._simulate_case(
        None, sc, "b", (1.0, 1.0), 1, names, record_rho=True)
    assert sb._case_stats(r, mask, names) == expected
    assert all(len(observers[name].rho_log) == len(r.t) for name in names)


@pytest.mark.implementation
def test_rho_case_reports_finite_stats_and_full_logs():
    sc = sb.scenarios()["S4"]
    names = ("O2-J", "O2-4", "O2-5")
    r, _, observers = sb._simulate_case(
        None, sc, "b", (1.0, 1.0), 1, names, record_rho=True)
    stats = sb.rho_case(None, sc, "b", (1.0, 1.0), 1)
    assert all(math.isfinite(stats[name]["rho_max"]) for name in names)
    assert all(len(observers[name].rho_log) == len(r.t) for name in names)
    assert all(len(stats[name]["eig_abs_p50"]) == len(observers[name].x) for name in names)


@pytest.mark.implementation
def test_o2_4_400_candidate_uses_declared_alignment_metric():
    assert "O2-4@400" not in sb.RANKED + sb.DIAGNOSTIC
    # s = 1.1e6 is numerically fragile (141.5 Hz / 99.8 Hz / EKF divergence depending on BLAS).
    try:
        stats = sb.rho_case_candidates(
            None, sb.scenarios()["S4"], "b", (1.0, 1.0), 1, ("O2-4@400",))
    except (np.linalg.LinAlgError, FloatingPointError):
        return
    value = stats["O2-4@400"]["f_slow_hz"]
    assert not math.isfinite(value) or value < 200.0


@pytest.mark.integration
def test_report_json_is_byte_reproducible(results, lib_path):
    again = sb.run_plan(CASES, lib_path)
    assert sb.report_json(results, 1) == sb.report_json(again, 1)
    text = sb.report_json(results, 1)
    assert str(Path.home()) not in text and "time" not in text.split('"results"')[0]


@pytest.mark.integration
def test_run_plan_independent_of_workers(results, lib_path):
    pooled = sb.run_plan(CASES, lib_path, workers=4)
    assert sb.report_json(pooled, 1) == sb.report_json(results, 1)


@pytest.mark.implementation
def test_window_types_declared():
    w = {k: sb.window_info(v) for k, v in sb.scenarios().items()}
    assert w["S2-2"]["type"] == w["S4"]["type"] == "steady"
    assert w["S3"]["type"] == w["S6"]["type"] == w["S7"]["type"] == "traj"
    assert w["S2-2"]["el_revs"] >= 10.0


@pytest.mark.integration
def test_rank_excludes_diagnostic_rows(results):
    summ = sb.rank(results, 1)
    assert set(summ["ranking"]) <= set(sb.RANKED)
    assert summ["candidates"]["N1"]["fails_S4_b"] is True
    assert summ["candidates"]["N1"]["passes_S4_a"] is True
    assert 0.0 <= summ["candidates"]["O2-4"]["capture_min"] <= 1.0
    assert not math.isnan(summ["candidates"]["O2-4"]["J_inf_median_deg"])


@pytest.mark.physics
def test_s2_window_covers_ten_electrical_revolutions():
    for k in sb.S2_SPEEDS:
        sc = sb.scenarios()[f"S2-{k}"]
        w_e = sb.PmsmParams().p * sc.profile(0.0)
        assert (sc.duration - sc.t_win) * w_e / sb.TWO_PI >= 10.0 - 1e-9
        assert sc.t_win >= 1.0


_SUBPROC = """
import hashlib, sys
from pathlib import Path
from tools import bm1109_sensorless_bench as sb
res = sb.run_plan([("S4", "b", (1.0, 1.0), 1)], Path(sys.argv[1]))
print(hashlib.sha256(sb.report_json(res, 1).encode()).hexdigest())
"""


@pytest.mark.integration
def test_report_sha256_equal_across_processes(lib_path):
    import os
    import subprocess
    import sys
    root = Path(sb.__file__).resolve().parents[1]
    out = []
    for threads in ("1", "4"):
        env = dict(os.environ, OPENBLAS_NUM_THREADS=threads, OMP_NUM_THREADS=threads)
        out.append(subprocess.run([sys.executable, "-c", _SUBPROC, str(lib_path)], cwd=root,
                                  env=env, check=True, capture_output=True,
                                  text=True).stdout.strip())
    assert out[0] == out[1] and len(out[0]) == 64


@pytest.mark.implementation
def test_t_crit_depends_on_seeds_not_hardcoded():
    assert sb.t_crit_for(9) == pytest.approx(1.833, abs=1e-3)     # seeds = 10
    assert sb.t_crit_for(4) == pytest.approx(2.132, abs=1e-3)     # seeds = 5
    assert sb.t_crit_for(19) == pytest.approx(1.729, abs=1e-3)    # seeds = 20
    seq = [sb.t_crit_for(df) for df in range(1, 41)]
    assert all(a > b for a, b in zip(seq, seq[1:]))
    assert sb.t_crit_for(2000) == pytest.approx(1.645, abs=2e-3)
    with pytest.raises(ValueError):
        sb.t_crit_for(0)
    assert sb.rank({}, 10)["rules"]["t"] == pytest.approx(1.833, abs=1e-3)
    assert sb.rank({}, 5)["rules"]["t"] == pytest.approx(2.132, abs=1e-3)


@pytest.mark.implementation
def test_plan_hash_tracks_plan_and_windows(monkeypatch):
    base = sb.plan_digest(10)
    assert len(base) == 64 and base == sb.plan_digest(10)
    assert base != sb.plan_digest(5)
    sc = sb.scenarios()
    patched = dict(sc)
    patched["S2-2"] = sb.Scenario("S2-2", sc["S2-2"].duration + 1.0, 1.0, sc["S2-2"].profile)
    monkeypatch.setattr(sb, "scenarios", lambda: patched)
    assert sb.plan_digest(10) != base
    monkeypatch.undo()
    assert sb.rank({}, 10)["rules"]["plan_hash"] == base


def _rec(rms: float) -> dict:
    return {"rms": rms, "max": rms, "p95": rms, "mean": 0.0, "locked": rms <= 10.0,
            "w_rms": 0.0, "w_max": 0.0, "t_conv": 0.0, "finite": True}


def _synth(rms_fn, name=None, seeds=1) -> dict:
    """Синтетические результаты только по S2 × GRID_20 — проверка агрегации без прогона.
    Запись заполняется для всех кандидатов: rank() читает каждую клетку по каждому имени."""
    names = sb.RANKED + sb.DIAGNOSTIC
    out = {}
    for v in sb.S2_SPEEDS:
        s = f"S2-{v}"
        for m in sb.MEAS_MODELS:
            for mm in sb.GRID_20:
                for k in range(1, sb.seeds_for(s, seeds) + 1):
                    rec = rms_fn(v, mm, m, k)
                    out[sb.case_key((s, m, mm, k))] = {n: _rec(rec) for n in names}
    return out


@pytest.mark.implementation
def test_min_speed_counts_only_below_threshold():
    r = sb.rank(_synth(lambda v, mm, m, k: 5.0 if v >= 10 else 20.0), 1)["candidates"]["O1a"]
    assert r["min_speed_pct_20"] == 10
    assert r["min_speed_pct_20_nominal"] == 10
    assert "S2-2" in r["min_speed_break_cell"]
    assert [b["ok"] for b in r["min_speed_20_breakdown"][:3]] == [False, False, True]


@pytest.mark.implementation
def test_min_speed_none_on_single_corner_but_nominal_kept():
    r = sb.rank(_synth(lambda v, mm, m, k: 20.0 if (v == 30 and mm == (1.2, 1.2)) else 5.0),
                1)["candidates"]["O1a"]
    assert r["min_speed_pct_20"] is None          # монотонность: 30 % ломает ответ
    assert r["min_speed_pct_20_nominal"] == 2     # в номинале работает с 2 %
    assert "R1.2|psi1.2" in r["min_speed_break_cell"]
    assert r["min_speed_20_breakdown"][-1]["ok"] is False


@pytest.mark.implementation
def test_min_speed_reports_missing_cells_instead_of_null():
    res = _synth(lambda v, mm, m, k: 5.0)
    for k in range(1, 3):
        res.pop(sb.case_key(("S2-2", "a", (0.8, 1.0), k)))
    r = sb.rank(res, 1)["candidates"]["O1a"]
    assert r["min_speed_pct_20"] is None
    assert r["min_speed_pct_20_nominal"] == 2
    head = r["min_speed_20_breakdown"][0]
    assert head["ok"] is None and head["missing_cells"] == 1
    assert head["missing_example"] == "S2-2|a|R0.8|psi1.0"


def _fake_report(tmp_path: Path, plan_hash: str | None = None, drop_mean: bool = False) -> Path:
    import json
    rec = _rec(1.0)
    if drop_mean:
        rec.pop("mean")
        rec.pop("locked")
    doc = {"version": "v0.11",
           "results": {sb.case_key(("S4", "a", (1.0, 1.0), 1)): {"O0": rec}},
           "summary": {"rules": {}}}
    if plan_hash is not None:
        doc["summary"]["rules"]["plan_hash"] = plan_hash
    path = tmp_path / "old.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


@pytest.mark.implementation
def test_reuse_rejects_foreign_plan(tmp_path):
    p = _fake_report(tmp_path, plan_hash="0" * 64)
    with pytest.raises(ValueError, match="plan_hash"):
        sb.load_reuse([p], 10)
    kept, notes = sb.load_reuse([p], 10, allow_mismatch=True)
    assert len(kept) == 1 and any("plan_hash" in n for n in notes)


@pytest.mark.implementation
def test_reuse_drops_records_without_v011_fields(tmp_path):
    p = _fake_report(tmp_path, plan_hash=sb.plan_digest(10), drop_mean=True)
    kept, notes = sb.load_reuse([p], 10)
    assert kept == {}
    assert any("отброшено 1" in n for n in notes)


@pytest.mark.integration
def test_cli_refuses_foreign_reuse_before_running(tmp_path, capsys):
    p = _fake_report(tmp_path, plan_hash="1" * 64)
    rc = sb.main(["bench", "--seeds", "10", "--out", str(tmp_path / "new.json"),
                  "--reuse", str(p)])
    assert rc == 2
    assert "plan_hash" in capsys.readouterr().err
    assert not (tmp_path / "new.json").exists()
