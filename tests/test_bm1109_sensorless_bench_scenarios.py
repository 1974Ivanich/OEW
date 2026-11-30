"""§6–§7 ТЗ v0.10: сценарии P0.5-A, ранжирование и воспроизводимость report.json."""
from __future__ import annotations

import inspect
import math
from pathlib import Path

import pytest

from tools import bm1109_sensorless_bench as sb

CASES = [("S2-30", "a", (1.0, 1.0), 1), ("S4", "a", (1.0, 1.0), 1), ("S4", "b", (1.0, 1.0), 1)]


@pytest.fixture(scope="module")
def lib_path(tmp_path_factory) -> Path:
    return sb.build_o0_library(tmp_path_factory.mktemp("o0s"))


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
    assert len(cases) == len(sb.RANK_SCENARIOS) * 2 * 9 * 10
    full = sb.plan(10)
    assert len(full) == len(cases) + len(sb.S2_SPEEDS) * 2 * 4 * 10
    assert "S9-100" not in sb.scenarios()
    assert set(sb.RANKED).isdisjoint(sb.DIAGNOSTIC)
    assert "O0-R" in sb.DIAGNOSTIC and "N1" in sb.DIAGNOSTIC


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


@pytest.mark.integration
def test_report_json_is_byte_reproducible(results, lib_path):
    again = sb.run_plan(CASES, lib_path)
    assert sb.report_json(results, 1) == sb.report_json(again, 1)
    text = sb.report_json(results, 1)
    assert str(Path.home()) not in text and "time" not in text.split('"results"')[0]


@pytest.mark.integration
def test_run_plan_independent_of_workers(results, lib_path):
    assert sb.run_plan(CASES[:1], lib_path, workers=2) == {
        sb.case_key(CASES[0]): results[sb.case_key(CASES[0])]}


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
