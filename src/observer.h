#ifndef OBSERVER_H
#define OBSERVER_H

#include <stdint.h>

typedef struct {
    int32_t R_mOhm;
    int32_t L_uH;
    int32_t Ts_us;
    int32_t Vdc_mV;     /* базис напряжения: 32767 (Q15) = Vdc */
    int32_t emf_alpha, emf_beta;  /* Q15, 32768 = Vdc */
    int32_t prev_ia_ma, prev_ib_ma;  /* токи в мА для высокоразрешающей производной */
    uint8_t prev_valid; /* 0 после Init — первый вызов пропускает dI/dt */
    /* Ревью OBS-01/03/06: контракт качества оценки */
    int32_t dia_f_ma, dib_f_ma;  /* dirty derivative: фильтрованная dI/dt (мА/цикл) */
    uint8_t current_glitch;      /* выброс dI/dt (sentinel/glitch) — EMF цикла невалидна */
    uint8_t emf_saturated;       /* компонента EMF достигла Q15-предела (clamp сработал) */
    uint8_t signal_valid;        /* 1 = оценка пригодна (нет glitch/saturation/Vbus<1В) */
    /* Явнополюсный режим (salient, Ld != Lq): учёт L(theta)*dI/dt + (dL/dt)*I.
     * По умолчанию выключен (salient_enabled = 0); включается только после
     * физического подтверждения Ld != Lq (блок B). */
    int32_t Ld_uH;
    int32_t Lq_uH;
    int32_t prev_laa_uh;
    int32_t prev_lbb_uh;
    int32_t prev_lab_uh;
    uint8_t prev_L_valid;
    uint8_t salient_enabled;
} BEMFObserver;

void BEMF_Init(BEMFObserver *obs, int32_t r_mohm, int32_t l_uh, int32_t ts_us, int32_t vdc_mv);
/* Включение явнополюсного наблюдателя при подтверждённых Ld, Lq > 0.
 * Если ld_uh <= 0 || lq_uh <= 0 — fail-closed (выключает salient-режим).
 * Если ld_uh == lq_uh — оставляет изотропный режим с L_uH = ld_uh. */
void BEMF_SetSalient(BEMFObserver *obs, int32_t ld_uh, int32_t lq_uh);
/* Контракт времени (OBS-05): BEMF_Update(V[k−1], I[k]) — напряжение
 * ПРЕДЫДУЩЕГО управляющего цикла (реконструированное из реальной модуляции),
 * токи — текущей injected-выборки ADC (после применения V[k−1]). */
/* ia_ma, ib_ma — токи в мА (не mA/100). Vα/Vβ — Q15 (32768 = Vdc). */
void BEMF_Update(BEMFObserver *obs, int32_t valpha, int32_t vbeta, int32_t ia_ma, int32_t ib_ma);
/* Явнополюсное обновление: E = V - R*I - L(theta_e)*dI/dt - (dL/dt)*I.
 * theta_e_q31 — электрический угол ротора в Q1.31 (2^31 = pi).
 * При salient_enabled == 0 делегирует в изотропный BEMF_Update. */
void BEMF_UpdateSalient(BEMFObserver *obs, int32_t valpha, int32_t vbeta,
                        int32_t ia_ma, int32_t ib_ma, int32_t theta_e_q31);
int32_t BEMF_GetMagnitude(BEMFObserver *obs);  /* |EMF| — для проверки качества оценки */
uint8_t BEMF_IsValid(const BEMFObserver *obs); /* 1 = оценка пригодна (OBS-06) */

#endif
