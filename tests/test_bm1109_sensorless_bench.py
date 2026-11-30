"""Шаг 1 §9 TZ_SENSORLESS_OBSERVER_BENCH_V0_7: golden-трасса O0 и побитная сверка."""
from __future__ import annotations

import ctypes
from pathlib import Path

import pytest

from tools import bm1109_sensorless_bench as sb

pytestmark = pytest.mark.implementation

# Перегенерация — только с записанной причиной и новым хешем в том же коммите.
GOLDEN_SHA256 = "4fdd4f58c1900e754ce59cdee907a3adc0341f3b23a89510fa63bd778e7eebcd"


@pytest.fixture(scope="module")
def trace() -> sb.GoldenTrace:
    return sb.read_golden_trace()


@pytest.fixture(scope="module")
def lib(tmp_path_factory) -> ctypes.CDLL:
    return sb.load_o0_library(sb.build_o0_library(tmp_path_factory.mktemp("o0")))


def test_golden_trace_hash_is_pinned():
    assert sb.sha256_file(sb.GOLDEN_TRACE) == GOLDEN_SHA256


def test_generator_reproduces_trace_from_current_sources(tmp_path: Path):
    out = tmp_path / "trace.bin"
    assert sb.generate_golden(out) == GOLDEN_SHA256


def test_ctypes_layout_matches_c_headers(lib):
    assert sb.ctypes_layout() == sb.c_layout(lib)


def test_o0_wrapper_is_bit_exact(trace, lib):
    o0 = sb.O0Observer(lib, trace.config)
    assert sb.replay_mismatches(trace, o0.step) == []


def test_trace_covers_non_happy_paths(trace):
    assert len(trace.rows) >= 10_000
    assert trace.column("signal_valid")[0] == 0 and trace.column("emf_alpha")[0] == 0
    assert sum(trace.column("current_glitch")) > 0
    assert sum(trace.column("emf_saturated")) > 0
    assert any(v < 1000 for v in trace.column("vdc_mv"))
    assert len(set(trace.column("vdc_mv"))) >= 3
    valid = trace.column("pll_valid")
    assert any(a == 1 and b == 0 for a, b in zip(valid, valid[1:]))
    assert max(trace.column("pll_lost_cycles")) > 100
    # Реверс трасса v1 не покрывает: PLL со штатными kp/ki (f_n ≈ 2 Гц) за весь прогон
    # догоняет ≤ 4 Гц, ω < 0 встречается только выбросами на положительной рампе.
    assert max(trace.column("pll_omega")) > 0


def test_replay_detects_wrong_vdc_update_order(trace, lib):
    """Vdc в начале кадра вместо конца (foc.c шаг 13) обязан дать расхождение."""
    o0 = sb.O0Observer(lib, trace.config)

    def vdc_first(valpha, vbeta, ia_ma, ib_ma, vdc_mv):
        o0.obs.Vdc_mV = vdc_mv
        return o0.step(valpha, vbeta, ia_ma, ib_ma, vdc_mv)

    assert sb.replay_mismatches(trace, vdc_first)


def test_replay_detects_wrong_init_parameters(trace, lib):
    cfg = trace.config
    wrong = sb.O0Config(cfg.r_mohm, cfg.l_uh, cfg.ts_us, cfg.vdc0_mv, cfg.pll_kp,
                        cfg.pll_ki + 1)
    assert sb.replay_mismatches(trace, sb.O0Observer(lib, wrong).step)
