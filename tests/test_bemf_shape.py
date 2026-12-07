from __future__ import annotations

import csv
import math
from pathlib import Path

import numpy as np
import pytest

from tools import bemf_shape

SAMPLES_PER_PERIOD = 2000


def _write_frame(path: Path, signal, periods: int = 12, frequency: float = 50.0) -> None:
    count = periods * SAMPLES_PER_PERIOD
    t = np.arange(count, dtype=float) / (SAMPLES_PER_PERIOD * frequency)
    volts = np.asarray(signal(t), dtype=float)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("t_s", "volts", "code"))
        writer.writerows((f"{ti:.12g}", f"{vi:.12g}", 2048)
                         for ti, vi in zip(t, volts))


def _trapezoid(t: np.ndarray, frequency: float = 50.0) -> np.ndarray:
    alpha = math.pi / 6.0
    phase = np.remainder(2.0 * math.pi * frequency * t, 2.0 * math.pi)
    half = np.remainder(phase, math.pi)
    value = np.where(half < alpha, half / alpha,
                     np.where(half <= math.pi - alpha, 1.0,
                              (math.pi - half) / alpha))
    return np.where(phase < math.pi, value, -value)


def test_pure_sine_shape_and_harmonics(tmp_path):
    path = tmp_path / "frame_000_CH1.csv"
    _write_frame(path, lambda t: 2.5 + 1.2 * np.sin(2 * math.pi * 50 * t))
    t, volts = bemf_shape._load_csv(path)
    result = bemf_shape.analyze_frame(t, volts)
    assert result["verdict"] == "SINUSOID_PMSM"
    assert result["emf_flat_deg"] == pytest.approx(
        math.degrees(2 * math.acos(0.95)), abs=2.0)
    assert result["h5_pct"] < 0.5


def test_120_degree_trapezoid_harmonics_match_closed_form(tmp_path):
    path = tmp_path / "frame_000_CH1.csv"
    _write_frame(path, lambda t: 3.0 * _trapezoid(t))
    t, volts = bemf_shape._load_csv(path)
    result = bemf_shape.analyze_frame(t, volts)
    alpha = math.pi / 6.0
    b1 = 24.0 * math.sin(alpha) / math.pi**2
    b5 = 24.0 * math.sin(5 * alpha) / (math.pi**2 * 5**2)
    b7 = 24.0 * math.sin(7 * alpha) / (math.pi**2 * 7**2)
    assert result["verdict"] == "TRAPEZOID_BLDC"
    assert result["emf_flat_deg"] == pytest.approx(120.0, abs=3.0)
    assert result["h5_pct"] == pytest.approx(abs(b5 / b1) * 100.0, abs=0.3)
    assert result["h7_pct"] == pytest.approx(abs(b7 / b1) * 100.0, abs=0.3)


def test_sine_plus_thirty_percent_third_harmonic_uses_card_rule(tmp_path):
    path = tmp_path / "frame_000_CH1.csv"
    _write_frame(path, lambda t: np.sin(2 * math.pi * 50 * t)
                 + 0.3 * np.sin(2 * math.pi * 150 * t))
    t, volts = bemf_shape._load_csv(path)
    result = bemf_shape.analyze_frame(t, volts)
    assert result["h3_pct"] == pytest.approx(30.0, abs=0.5)
    assert result["fund_rms_frac"] == pytest.approx(1 / math.sqrt(1 + 0.3**2),
                                                    abs=0.005)
    assert result["emf_flat_deg"] < 100.0
    assert result["verdict"] == "SINUSOID_PMSM"


def test_noise_only_is_no_emf(tmp_path):
    path = tmp_path / "frame_000_CH1.csv"
    rng = np.random.default_rng(7301)
    _write_frame(path, lambda t: rng.normal(0.0, 0.01, len(t)))
    t, volts = bemf_shape._load_csv(path)
    result = bemf_shape.analyze_frame(t, volts)
    assert result["verdict"] == "NO_EMF"


def test_eight_periods_is_a_frame_error(tmp_path):
    path = tmp_path / "frame_000_CH1.csv"
    _write_frame(path, lambda t: np.sin(2 * math.pi * 50 * t), periods=8)
    t, volts = bemf_shape._load_csv(path)
    with pytest.raises(bemf_shape.FrameError, match="fewer than 10 periods"):
        bemf_shape.analyze_frame(t, volts)


def test_flux_linkage_recovery_from_known_frequency(tmp_path):
    frequency, psi = 37.0, 0.125
    amplitude = psi * 2.0 * math.pi * frequency
    path = tmp_path / "frame_000_CH1.csv"
    _write_frame(path, lambda t: amplitude * np.sin(2 * math.pi * frequency * t),
                 frequency=frequency)
    t, volts = bemf_shape._load_csv(path)
    result = bemf_shape.analyze_frame(t, volts)
    assert result["psi_f"] == pytest.approx(psi, rel=0.005)


def test_aggregate_verdict_is_inconsistent_when_frames_disagree(tmp_path):
    _write_frame(tmp_path / "frame_000_CH1.csv",
                 lambda t: np.sin(2 * math.pi * 50 * t))
    _write_frame(tmp_path / "frame_001_CH1.csv",
                 lambda t: _trapezoid(t))
    result = bemf_shape.analyze_capture(tmp_path, "CH1")
    assert result["verdict"] == "INCONSISTENT"
    assert result["aggregate"]["verdict"] == "INCONSISTENT"
