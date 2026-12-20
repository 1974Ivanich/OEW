#include "observer.h"
#include "pll.h"
#include "flux_weakening.h"
#include <stdio.h>

static int failures;
static int checks;

static void check(const char *name, int condition)
{
    ++checks;
    if (!condition) {
        ++failures;
        printf("FAIL: %s\n", name);
    } else {
        printf("ok:   %s\n", name);
    }
}

int main(void)
{
    BEMFObserver observer;
    BEMF_Init(&observer, 100, 1000, 200, 24000);
    BEMF_Update(&observer, 12000, 0, 100, 0);
    BEMF_Update(&observer, 12000, 0, 200, 20);
    check("BEMF produces nonzero estimate", BEMF_GetMagnitude(&observer) > 0);
    check("BEMF valid for clean signal", BEMF_IsValid(&observer) != 0);

    BEMF_Init(&observer, 100, 1000, 200, 24000);
    BEMF_Update(&observer, 0, 0, 0, 0);
    check("zero input first sample invalid", BEMF_IsValid(&observer) == 0);

    /* Salient observer: default disabled, isotropic fallback matches BEMF_Update. */
    {
        BEMFObserver iso, sal;
        BEMF_Init(&iso, 100, 2000, 200, 24000);
        BEMF_Init(&sal, 100, 2000, 200, 24000);
        BEMF_SetSalient(&sal, 2000, 2000);
        check("salient disabled when Ld == Lq", sal.salient_enabled == 0);
        BEMF_SetSalient(&sal, 0, 3000);
        check("salient disabled on non-positive Ld", sal.salient_enabled == 0);
        BEMF_Update(&iso, 8000, 4000, 1000, 500);
        BEMF_UpdateSalient(&sal, 8000, 4000, 1000, 500, 0x10000000);
        BEMF_Update(&iso, 8000, 4000, 1200, 600);
        BEMF_UpdateSalient(&sal, 8000, 4000, 1200, 600, 0x20000000);
        check("isotropic fallback matches emf_alpha", sal.emf_alpha == iso.emf_alpha);
        check("isotropic fallback matches emf_beta", sal.emf_beta == iso.emf_beta);
    }

    /* Salient observer i * dL/dt test: constant current (dI/dt == 0), rotating theta_e.
     * Ld = 1000 uH, Lq = 3000 uH -> L_avg = 2000 uH, L_diff = -1000 uH.
     * Step from theta_e = 0 (cos2=1, sin2=0 -> Laa=1000, Lbb=3000, Lab=0)
     * to theta_e = pi/4 (0x20000000: cos2=0, sin2=1 -> Laa=2000, Lbb=2000, Lab=-1000).
     * With constant Ia = 5000 mA, Ib = 0 mA, R = 0, Ts = 200 us, Vdc = 24000 mV:
     *   dLaa = +1000 uH, dLab = -1000 uH
     *   dL/dt * I (mV): alpha = +1000*5000/200 = +25000 mV? Wait: keep Ia = 1000 mA ->
     *   alpha = +1000*1000/200 = +5000 mV -> Q15 = 5000*32768/24000 = +6826
     *   beta  = -1000*1000/200 = -5000 mV -> Q15 = -6826
     * Applying V = E_true + (dL/dt)*I with E_true = (4000, 2000):
     *   salient observer must recover E_true, while isotropic observer has ~6826 Q15 error. */
    {
        BEMFObserver sal, iso;
        BEMF_Init(&sal, 0, 2000, 200, 24000);
        BEMF_Init(&iso, 0, 2000, 200, 24000);
        BEMF_SetSalient(&sal, 1000, 3000);
        check("salient enabled when Ld != Lq", sal.salient_enabled == 1);

        int32_t e_true_a = 4000;
        int32_t e_true_b = 2000;
        int32_t dl_a_q15 = (int32_t)(((int64_t)1000 * 1000 * 32768) / ((int64_t)200 * 24000));
        int32_t dl_b_q15 = -dl_a_q15;

        BEMF_UpdateSalient(&sal, 0, 0, 1000, 0, 0);
        BEMF_Update(&iso, 0, 0, 1000, 0);

        BEMF_UpdateSalient(&sal, e_true_a + dl_a_q15, e_true_b + dl_b_q15, 1000, 0, 0x20000000);
        BEMF_Update(&iso, e_true_a + dl_a_q15, e_true_b + dl_b_q15, 1000, 0);

        int32_t err_sal_a = sal.emf_alpha - e_true_a;
        int32_t err_sal_b = sal.emf_beta  - e_true_b;
        if (err_sal_a < 0) err_sal_a = -err_sal_a;
        if (err_sal_b < 0) err_sal_b = -err_sal_b;
        check("salient valid on clean rotating signal", BEMF_IsValid(&sal) == 1);
        check("salient cancels i*dL/dt on alpha", err_sal_a <= 5);
        check("salient cancels i*dL/dt on beta", err_sal_b <= 5);
        check("isotropic misses i*dL/dt term", (iso.emf_alpha - e_true_a) > 6000);

        /* Low Vbus still fails closed in salient mode. */
        sal.Vdc_mV = 500;
        BEMF_UpdateSalient(&sal, 1000, 1000, 1000, 0, 0x30000000);
        check("salient low Vbus invalid", BEMF_IsValid(&sal) == 0);
    }

    PLL pll;
    PLL_Init(&pll, 1000, 10);
    PLL_Preset(&pll, 0, 14317 * 1000);
    for (int i = 0; i < 20; ++i) PLL_Update(&pll, 0, 10000);
    check("PLL locks on valid EMF", PLL_IsValid(&pll) != 0);
    check("PLL speed bounded", PLL_GetSpeed(&pll) <= PLL_OMEGA_MAX_Q31);
    for (int i = 0; i <= PLL_LOST_CYCLES; ++i) PLL_Update(&pll, 0, 0);
    check("PLL unlocks after lost cycles", PLL_IsValid(&pll) == 0);
    check("PLL clears speed after loss", PLL_GetSpeed(&pll) == 0);

    FluxWeakening fw;
    FW_Init(&fw, 2000, 100);
    FW_SetVmaxQ15(&fw, 30000);
    FW_SetBaseSpeedRpm(&fw, 1000);
    FW_Update(&fw, 10000, 10000, 20000, 3000, 500);
    check("FW inactive below speed gate", !FW_IsActive(&fw));
    FW_Update(&fw, 20000, 10000, 20000, 3000, 1000);
    check("FW active at base speed under saturation", FW_IsActive(&fw));
    check("FW Id bounded by base current", FW_GetIdAdd(&fw) >= -3000);
    check("FW Iq limit bounded", FW_GetIqLimit(&fw) >= 0 && FW_GetIqLimit(&fw) <= 30000);
    FW_Update(&fw, 10000, 10000, 32767, 3000, 500);
    check("FW returns inactive below hysteresis", !FW_IsActive(&fw));

    printf("Observer/PLL/FW: %d checks, %d failures\n", checks, failures);
    return failures != 0;
}
