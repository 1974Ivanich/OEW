/* Генератор golden-трассы O0 (TZ_SENSORLESS_OBSERVER_BENCH §9.2).
 *
 * Прямые вызовы текущего C (BEMF_Init/BEMF_Update/PLL_Init/PLL_Update) в порядке
 * FOC_RunFrame: BEMF_Update(prev_v, i) → PLL_Update(emf) → observer.Vdc_mV = vbus
 * в конце кадра. Python-обёртка O0 (tools/bm1109_sensorless_bench.py) сверяется с
 * трассой побитно — этот файл с ней не делит кода, кроме самих src/observer.c,
 * src/pll.c и tests/mocks/mock_cordic.c (на цели CORDIC аппаратный: bit-exact —
 * относительно host-сборки с mock CORDIC).
 *
 * Профиль (5 кГц): нули → разгон 0→+50 Гц → полка (glitch, Vdc<1 В) → насыщение
 * EMF → торможение → стоянка 0 Гц без тока и шума (PLL unlock) → разгон до −50 Гц → полка, шаг
 * Vdc 48→60 В. Перегенерация — только с записанной причиной и новым sha256
 * в том же коммите.
 *
 * Использование: o0_golden_gen <out.bin> */
#include "observer.h"
#include "pll.h"
#include "cordic_math.h"
#include <stdint.h>
#include <stdio.h>

#define GT_FRAMES     10000
#define GT_COLS       18
#define GT_VERSION    2
#define GT_FS_HZ      5000.0
#define GT_TS_US      200
#define GT_R_MOHM     15000
#define GT_L_UH       19000
#define GT_VDC0_MV    48000
#define GT_PLL_KP     500000
#define GT_PLL_KI     5000
#define GT_PSI_WB     0.076
#define GT_I_AMP_A    1.0

static uint32_t lcg_state = 12345u;

static int32_t lcg_noise(int32_t amp)
{
    lcg_state = lcg_state * 1664525u + 1013904223u;
    return (int32_t)((lcg_state >> 8) % (uint32_t)(2 * amp + 1)) - amp;
}

static double fe_hz(int k)
{
    if (k < 200)  return 0.0;
    if (k < 2000) return 50.0 * (k - 200) / 1800.0;
    if (k < 4200) return 50.0;
    if (k < 6000) return 50.0 * (6000 - k) / 1800.0;
    if (k < 6200) return 0.0;
    if (k < 8000) return -50.0 * (k - 6200) / 1800.0;
    return -50.0;
}

static int32_t vdc_mv(int k)
{
    if (k >= 3500 && k < 3650) return 500;
    if (k >= 9000) return 60000;
    return GT_VDC0_MV;
}

static int32_t to_q15(double v_mv, int32_t vdc)
{
    double q = v_mv * 32768.0 / (double)vdc;
    if (q > 32767.0) q = 32767.0;
    if (q < -32768.0) q = -32768.0;
    return (int32_t)q;
}

static int32_t to_q15_clamp(int32_t q)
{
    return q > 32767 ? 32767 : (q < -32768 ? -32768 : q);
}

static void put_i32(FILE *f, int32_t v)
{
    uint32_t u = (uint32_t)v;
    unsigned char b[4] = { (unsigned char)u, (unsigned char)(u >> 8),
                           (unsigned char)(u >> 16), (unsigned char)(u >> 24) };
    fwrite(b, 1, 4, f);
}

int main(int argc, char **argv)
{
    if (argc != 2) {
        fprintf(stderr, "usage: %s <out.bin>\n", argv[0]);
        return 2;
    }
    FILE *f = fopen(argv[1], "wb");
    if (!f) {
        perror(argv[1]);
        return 2;
    }
    fwrite("O0GT", 1, 4, f);
    const int32_t header[] = { GT_VERSION, GT_FRAMES, GT_COLS, GT_R_MOHM, GT_L_UH,
                               GT_TS_US, GT_VDC0_MV, GT_PLL_KP, GT_PLL_KI };
    for (unsigned n = 0; n < sizeof header / sizeof header[0]; ++n) put_i32(f, header[n]);

    BEMFObserver obs;
    PLL pll;
    BEMF_Init(&obs, GT_R_MOHM, GT_L_UH, GT_TS_US, GT_VDC0_MV);
    PLL_Init(&pll, GT_PLL_KP, GT_PLL_KI);

    uint32_t theta = 0u;
    double ia_prev = 0.0, ib_prev = 0.0;
    const double ts = 1.0 / GT_FS_HZ;
    for (int k = 0; k < GT_FRAMES; ++k) {
        double fe = fe_hz(k);
        theta += (uint32_t)(int32_t)(fe * ts * 4294967296.0);
        int32_t s_q15, c_q15, si_q15, ci_q15;
        CORDIC_SinCos((int32_t)theta, &s_q15, &c_q15);
        CORDIC_SinCos((int32_t)(theta + 0x40000000u), &si_q15, &ci_q15);
        int powered = (k >= 200) && !(k >= 6000 && k < 6200);
        double amp = powered ? GT_I_AMP_A : 0.0;
        double ia = amp * ci_q15 / 32768.0, ib = amp * si_q15 / 32768.0;
        double we = 2.0 * 3.14159265358979 * fe;
        double ea = -GT_PSI_WB * we * s_q15 / 32768.0;
        double eb =  GT_PSI_WB * we * c_q15 / 32768.0;
        double va = GT_R_MOHM * 1e-3 * ia + GT_L_UH * 1e-6 * (ia - ia_prev) / ts + ea;
        double vb = GT_R_MOHM * 1e-3 * ib + GT_L_UH * 1e-6 * (ib - ib_prev) / ts + eb;
        ia_prev = ia;
        ib_prev = ib;

        int32_t vdc = vdc_mv(k);
        int32_t ia_ma = (int32_t)(ia * 1000.0), ib_ma = (int32_t)(ib * 1000.0);
        int32_t valpha = to_q15(va * 1000.0, vdc), vbeta = to_q15(vb * 1000.0, vdc);
        if (powered) {
            ia_ma += lcg_noise(20);
            ib_ma += lcg_noise(20);
            valpha = to_q15_clamp(valpha + lcg_noise(30));
            vbeta = to_q15_clamp(vbeta + lcg_noise(30));
        }
        if (k == 3000) ia_ma += 3000;
        if (k >= 4000 && k < 4200) {
            valpha = 32767;
            ia_ma = -5000;
        }

        BEMF_Update(&obs, valpha, vbeta, ia_ma, ib_ma);
        PLL_Update(&pll, obs.emf_alpha, obs.emf_beta);

        const int32_t row[GT_COLS] = {
            valpha, vbeta, ia_ma, ib_ma, vdc,
            obs.emf_alpha, obs.emf_beta, obs.signal_valid, obs.emf_saturated,
            obs.current_glitch, BEMF_GetMagnitude(&obs),
            PLL_GetTheta(&pll), PLL_GetSpeed(&pll), pll.integrator,
            PLL_IsValid(&pll), pll.lost_cycles, obs.dia_f_ma, obs.dib_f_ma
        };
        for (int c = 0; c < GT_COLS; ++c) put_i32(f, row[c]);

        obs.Vdc_mV = vdc;
    }
    return fclose(f) == 0 ? 0 : 1;
}
