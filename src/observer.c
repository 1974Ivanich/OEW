#include "observer.h"
#include "cordic_math.h"
#include <stdint.h>

static inline int32_t clamp_q15(int64_t x) {
    if(x > 32767) return 32767;
    if(x < -32768) return -32768;
    return (int32_t)x;
}

void BEMF_Init(BEMFObserver *obs, int32_t r_mohm, int32_t l_uh, int32_t ts_us, int32_t vdc_mv) {
    /* Санитизация параметров (ревью observer): R/L < 0 физически
     * невозможны; Ts_us <= 0 дал бы деление на ноль в BEMF_Update (l_dia). */
    if(r_mohm < 0) r_mohm = 0;
    if(l_uh < 0) l_uh = 0;
    if(ts_us <= 0) ts_us = 1;
    obs->R_mOhm = r_mohm;
    obs->L_uH = l_uh;
    obs->Ts_us = ts_us;
    obs->Vdc_mV = vdc_mv;
    obs->emf_alpha = 0;
    obs->emf_beta = 0;
    obs->prev_ia_ma = 0;
    obs->prev_ib_ma = 0;
    obs->prev_valid = 0;
    obs->dia_f_ma = 0;
    obs->dib_f_ma = 0;
    obs->current_glitch = 0;
    obs->emf_saturated = 0;
    obs->signal_valid = 0;
    obs->Ld_uH = l_uh;
    obs->Lq_uH = l_uh;
    obs->prev_laa_uh = l_uh;
    obs->prev_lbb_uh = l_uh;
    obs->prev_lab_uh = 0;
    obs->prev_L_valid = 0;
    obs->salient_enabled = 0;
}

void BEMF_SetSalient(BEMFObserver *obs, int32_t ld_uh, int32_t lq_uh) {
    obs->prev_L_valid = 0;
    if(ld_uh <= 0 || lq_uh <= 0) {
        obs->salient_enabled = 0;
        obs->Ld_uH = obs->L_uH;
        obs->Lq_uH = obs->L_uH;
        return;
    }
    obs->Ld_uH = ld_uh;
    obs->Lq_uH = lq_uh;
    obs->L_uH = (int32_t)(((int64_t)ld_uh + (int64_t)lq_uh) / 2);
    obs->salient_enabled = (ld_uh != lq_uh) ? 1U : 0U;
}

static void salient_inductance_ab(int32_t ld_uh, int32_t lq_uh, int32_t theta_e_q31,
                                  int32_t *laa_uh, int32_t *lbb_uh, int32_t *lab_uh) {
    /* L_ab(theta) = L_avg * I + L_diff * [[cos(2*theta), sin(2*theta)],
     *                                     [sin(2*theta), -cos(2*theta)]]
     * where L_avg = (Ld + Lq)/2, L_diff = (Ld - Lq)/2.
     * In Q1.31 (2^32 = 2*pi), modular 2*theta is (uint32_t)theta_e_q31 << 1. */
    int32_t two_theta_q31 = (int32_t)((uint32_t)theta_e_q31 << 1);
    int32_t sin2_q15 = 0;
    int32_t cos2_q15 = 0;
    CORDIC_SinCos(two_theta_q31, &sin2_q15, &cos2_q15);

    int64_t l_sum  = (int64_t)ld_uh + (int64_t)lq_uh;
    int64_t l_diff = (int64_t)ld_uh - (int64_t)lq_uh;

    *laa_uh = (int32_t)((l_sum * 32768 + l_diff * cos2_q15) / 65536);
    *lbb_uh = (int32_t)((l_sum * 32768 - l_diff * cos2_q15) / 65536);
    *lab_uh = (int32_t)((l_diff * sin2_q15) / 65536);
}

void BEMF_Update(BEMFObserver *obs, int32_t valpha, int32_t vbeta, int32_t ia_ma, int32_t ib_ma) {
    /* Eα = Vα - R*Iα - L*dIα/dt — все слагаемые в едином базисе Q15,
     * где 32768 = Vdc_mV.
     *
     * Единицы тока: ia_ma в мА (не mA/100) — разрешение производной 100× выше.
     *
     * R*I:  U_мВ = R_мОм · I_А = R_mOhm · ia_ma / 1000
     *       Q15:  r_ia = R_mOhm · ia_ma · 32768 / (1000 · Vdc_mV)
     *       Пример: R=50мОм, ia=26000мА (26А), Vdc=24В → 1774 (1.3В в Q15). ✓
     *
     * L*dI/dt: U_мВ = L_мкГн · dI_А / Ts_мкс · 1000 = L_uH · dia_ma / Ts_us
     *       Q15:  l_dia = L_uH · dia_ma · 32768 / (Ts_us · Vdc_mV)
     *       Пример: L=100мкГн, dia=100мА (0.1А), Ts=200мкс → 50мВ → 68 в Q15. ✓
     *       Раньше dia=1 (mA/100) → теперь dia=100 (mA) — 100× точнее. */

    /* Первый вызов после Init: prev=0 → dia=ia_ma даёт огромный импульс.
     * Пропускаем, запоминаем ток. */
    if(!obs->prev_valid) {
        obs->prev_ia_ma = ia_ma;
        obs->prev_ib_ma = ib_ma;
        obs->emf_alpha = 0;
        obs->emf_beta = 0;
        obs->prev_valid = 1;
        return;
    }

    int32_t dia_ma = ia_ma - obs->prev_ia_ma;
    int32_t dib_ma = ib_ma - obs->prev_ib_ma;

    /* Ревью OBS-01: outlier gate — физически невозможный скачок тока за Ts
     * (порог 2·Vdc·Ts/L — запас ×2 над максимальным dI/dt обмотки) означает
     * выброс current sensing (sentinel/glitch): EMF этого цикла невалидна,
     * фильтр производной сбрасывается. */
    {
        int32_t di_phys = (obs->L_uH > 0)
            ? (int32_t)(((int64_t)obs->Vdc_mV * obs->Ts_us) / obs->L_uH) : 0;
        int32_t di_glitch = (di_phys > 0) ? (di_phys * 2) : 5000;
        if (dia_ma > di_glitch || dia_ma < -di_glitch ||
            dib_ma > di_glitch || dib_ma < -di_glitch) {
            obs->current_glitch = 1;
            obs->signal_valid = 0;
            obs->emf_alpha = 0;
            obs->emf_beta = 0;
            obs->prev_ia_ma = ia_ma;
            obs->prev_ib_ma = ib_ma;
            obs->dia_f_ma = 0;
            obs->dib_f_ma = 0;
            return;
        }
    }
    /* Ревью OBS-01: dirty derivative — LPF 1/4 для dI/dt: дифференцирование
     * усиливает шум ADC/PWM-ripple, который иначе выглядел бы как EMF. */
    obs->dia_f_ma += (dia_ma - obs->dia_f_ma) >> 2;
    obs->dib_f_ma += (dib_ma - obs->dib_f_ma) >> 2;

    /* Защита от деления на ноль при обрыве питания (ревью foc.c п.10):
     * при невалидном Vbus НЕЛЬЗЯ просто return — prev-ток не обновится,
     * и после восстановления Vbus dia посчитается от старого значения →
     * ложный импульс L·dI/dt. Обновляем prev и обнуляем EMF. */
    if(obs->Vdc_mV < 1000) {
        obs->prev_ia_ma = ia_ma;
        obs->prev_ib_ma = ib_ma;
        obs->emf_alpha = 0;
        obs->emf_beta = 0;
        return;
    }

    int32_t r_ia = (int32_t)(((int64_t)obs->R_mOhm * ia_ma * 32768) / (1000 * (int64_t)obs->Vdc_mV));
    int32_t r_ib = (int32_t)(((int64_t)obs->R_mOhm * ib_ma * 32768) / (1000 * (int64_t)obs->Vdc_mV));

    int32_t l_dia = (int32_t)(((int64_t)obs->L_uH * obs->dia_f_ma * 32768) / ((int64_t)obs->Ts_us * obs->Vdc_mV));
    int32_t l_dib = (int32_t)(((int64_t)obs->L_uH * obs->dib_f_ma * 32768) / ((int64_t)obs->Ts_us * obs->Vdc_mV));

    /* Ревью OBS-03: насыщение — явное состояние, а не молчаливый clamp:
     * ограниченный вектор НЕ должен выглядеть как валидная большая EMF. */
    int64_t e_alpha = (int64_t)valpha - r_ia - l_dia;
    int64_t e_beta  = (int64_t)vbeta  - r_ib - l_dib;
    obs->emf_saturated = (e_alpha > 32767 || e_alpha < -32768 ||
                          e_beta  > 32767 || e_beta  < -32768) ? 1U : 0U;
    obs->emf_alpha = clamp_q15(e_alpha);
    obs->emf_beta  = clamp_q15(e_beta);
    obs->current_glitch = 0U;  /* per-cycle флаг: glitch-ветка ставит 1 и делает
                                early return; нормальный путь обязан сбрасывать,
                                иначе один выброс навсегда инвалидирует EMF. */
    obs->signal_valid = (obs->emf_saturated || obs->current_glitch) ? 0U : 1U;

    obs->prev_ia_ma = ia_ma;
    obs->prev_ib_ma = ib_ma;
}

void BEMF_UpdateSalient(BEMFObserver *obs, int32_t valpha, int32_t vbeta,
                        int32_t ia_ma, int32_t ib_ma, int32_t theta_e_q31) {
    if(!obs->salient_enabled) {
        BEMF_Update(obs, valpha, vbeta, ia_ma, ib_ma);
        return;
    }

    int32_t laa_uh, lbb_uh, lab_uh;
    salient_inductance_ab(obs->Ld_uH, obs->Lq_uH, theta_e_q31,
                          &laa_uh, &lbb_uh, &lab_uh);

    if(!obs->prev_valid) {
        obs->prev_ia_ma = ia_ma;
        obs->prev_ib_ma = ib_ma;
        obs->prev_laa_uh = laa_uh;
        obs->prev_lbb_uh = lbb_uh;
        obs->prev_lab_uh = lab_uh;
        obs->prev_L_valid = 1;
        obs->emf_alpha = 0;
        obs->emf_beta = 0;
        obs->prev_valid = 1;
        return;
    }

    int32_t dia_ma = ia_ma - obs->prev_ia_ma;
    int32_t dib_ma = ib_ma - obs->prev_ib_ma;

    /* Outlier gate использует min(Ld, Lq), чтобы не отбрасывать валидный dI/dt по оси d. */
    {
        int32_t l_min = (obs->Ld_uH < obs->Lq_uH) ? obs->Ld_uH : obs->Lq_uH;
        int32_t di_phys = (l_min > 0)
            ? (int32_t)(((int64_t)obs->Vdc_mV * obs->Ts_us) / l_min) : 0;
        int32_t di_glitch = (di_phys > 0) ? (di_phys * 2) : 5000;
        if(dia_ma > di_glitch || dia_ma < -di_glitch ||
           dib_ma > di_glitch || dib_ma < -di_glitch) {
            obs->current_glitch = 1;
            obs->signal_valid = 0;
            obs->emf_alpha = 0;
            obs->emf_beta = 0;
            obs->prev_ia_ma = ia_ma;
            obs->prev_ib_ma = ib_ma;
            obs->prev_laa_uh = laa_uh;
            obs->prev_lbb_uh = lbb_uh;
            obs->prev_lab_uh = lab_uh;
            obs->prev_L_valid = 1;
            obs->dia_f_ma = 0;
            obs->dib_f_ma = 0;
            return;
        }
    }

    obs->dia_f_ma += (dia_ma - obs->dia_f_ma) >> 2;
    obs->dib_f_ma += (dib_ma - obs->dib_f_ma) >> 2;

    if(obs->Vdc_mV < 1000) {
        obs->prev_ia_ma = ia_ma;
        obs->prev_ib_ma = ib_ma;
        obs->prev_laa_uh = laa_uh;
        obs->prev_lbb_uh = lbb_uh;
        obs->prev_lab_uh = lab_uh;
        obs->prev_L_valid = 1;
        obs->emf_alpha = 0;
        obs->emf_beta = 0;
        obs->signal_valid = 0;
        return;
    }

    int32_t dlaa_uh = obs->prev_L_valid ? (laa_uh - obs->prev_laa_uh) : 0;
    int32_t dlbb_uh = obs->prev_L_valid ? (lbb_uh - obs->prev_lbb_uh) : 0;
    int32_t dlab_uh = obs->prev_L_valid ? (lab_uh - obs->prev_lab_uh) : 0;

    int64_t denom_r = 1000 * (int64_t)obs->Vdc_mV;
    int64_t denom_l = (int64_t)obs->Ts_us * (int64_t)obs->Vdc_mV;

    int64_t r_ia = ((int64_t)obs->R_mOhm * ia_ma * 32768) / denom_r;
    int64_t r_ib = ((int64_t)obs->R_mOhm * ib_ma * 32768) / denom_r;

    /* Полная производная d(L(theta)*I)/dt = L(theta)*dI/dt + (dL/dt)*I. */
    int64_t l_di_a = (((int64_t)laa_uh * obs->dia_f_ma + (int64_t)lab_uh * obs->dib_f_ma) * 32768) / denom_l;
    int64_t l_di_b = (((int64_t)lab_uh * obs->dia_f_ma + (int64_t)lbb_uh * obs->dib_f_ma) * 32768) / denom_l;

    int64_t dl_i_a = (((int64_t)dlaa_uh * ia_ma + (int64_t)dlab_uh * ib_ma) * 32768) / denom_l;
    int64_t dl_i_b = (((int64_t)dlab_uh * ia_ma + (int64_t)dlbb_uh * ib_ma) * 32768) / denom_l;

    int64_t e_alpha = (int64_t)valpha - r_ia - l_di_a - dl_i_a;
    int64_t e_beta  = (int64_t)vbeta  - r_ib - l_di_b - dl_i_b;

    obs->emf_saturated = (e_alpha > 32767 || e_alpha < -32768 ||
                          e_beta  > 32767 || e_beta  < -32768) ? 1U : 0U;
    obs->emf_alpha = clamp_q15(e_alpha);
    obs->emf_beta  = clamp_q15(e_beta);
    obs->current_glitch = 0U;
    obs->signal_valid = (obs->emf_saturated || obs->current_glitch) ? 0U : 1U;

    obs->prev_ia_ma = ia_ma;
    obs->prev_ib_ma = ib_ma;
    obs->prev_laa_uh = laa_uh;
    obs->prev_lbb_uh = lbb_uh;
    obs->prev_lab_uh = lab_uh;
    obs->prev_L_valid = 1;
}

uint8_t BEMF_IsValid(const BEMFObserver *obs) {
    return obs->signal_valid;
}

int32_t BEMF_GetMagnitude(BEMFObserver *obs) {
    /* Целочисленный sqrt из |EMF|² — без CORDIC, без UB, без насыщения.
     * emf_alpha/beta в Q15 (32768 = Vdc).
     * magnitude = sqrt(α² + β²) — результат в Q15.
     * 32767² + 32767² ≈ 2.147e9 — помещается в uint64_t с огромным запасом. */
    int64_t a = obs->emf_alpha;
    int64_t b = obs->emf_beta;
    uint64_t sum = (uint64_t)(a * a) + (uint64_t)(b * b);
    if(sum == 0) return 0;

    /* Алгоритм целочисленного sqrt (bit-by-bit) */
    uint64_t x = sum;
    uint64_t r = 0;
    uint64_t bit = 1ULL << 62;
    while(bit > x) bit >>= 2;
    while(bit != 0) {
        if(x >= r + bit) {
            x -= r + bit;
            r = (r >> 1) + bit;
        } else {
            r >>= 1;
        }
        bit >>= 2;
    }
    if(r > INT32_MAX) return INT32_MAX;
    return (int32_t)r;
}
