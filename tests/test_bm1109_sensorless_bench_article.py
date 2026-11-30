"""§1 ТЗ v0.10: регрессии выводов по наблюдателю (65) статьи — полюса, явный Euler, PBH."""
from __future__ import annotations

import numpy as np
import pytest

from tools import bm1109_sensorless_bench as sb

P = sb.PmsmParams()
A0 = sb.article_linear_a(P, 165.0)
ACL = A0 - sb.ARTICLE_J @ sb.ARTICLE_C


@pytest.mark.numerics
def test_article_poles_match_ackermann_design():
    lam = np.sort_complex(np.linalg.eigvals(ACL))
    ref = np.sort_complex(np.array([-12068.8 + 5074.7j, -12068.8 - 5074.7j,
                                    -2242.4, -1320.4, -706.8]))
    assert np.allclose(lam, ref, atol=0.5)


@pytest.mark.numerics
def test_explicit_euler_unstable_at_firmware_ts():
    rho = max(abs(np.linalg.eigvals(np.eye(5) + 200e-6 * ACL)))
    assert rho == pytest.approx(1.74, abs=0.01)


@pytest.mark.numerics
def test_explicit_euler_stability_bound_140_8_us():
    """В точке статьи (165 рад/с) граница задаётся комплексной парой: `2|Re λ|/|λ|²`."""
    def rho(ts):
        return max(abs(np.linalg.eigvals(np.eye(5) + ts * ACL)))
    assert rho(140.5e-6) < 1.0 < rho(141.0e-6)


@pytest.mark.numerics
@pytest.mark.parametrize("omega_m,unobservable", [(0.0, 2), (10.0, 0), (165.0, 0)])
def test_pbh_observability(omega_m, unobservable):
    a = sb.article_linear_a(P, omega_m)
    lost = 0
    for lam in np.linalg.eigvals(a):
        m = np.vstack([lam * np.eye(5) - a, sb.ARTICLE_C])
        lost += 5 - np.linalg.matrix_rank(m, tol=1e-9 * np.linalg.norm(m))
    assert lost == unobservable
