#ifndef RL_IDENT_H
#define RL_IDENT_H

#include <stdint.h>

/*
 * Clean-room R / Ld / Lq identification primitives for OEW:
 *  1. 32-point HFI + bin-0/bin-2 DFT on 1/L(theta) (cross-check over LCR Block B).
 *  2. Two-level resistance estimation (20%/100%) canceling constant voltage offset.
 *  3. Orthogonal Vd/Vq square-wave injection while holding the d-axis.
 *
 * No libm dependency: safe for STM32G474RE bare-metal, QEMU, and hosted C99.
 */

#define RL_HFI_SAMPLES 32U

typedef struct {
    float ld_h;             /* minimum inductance (d-axis for IPM, Ld <= Lq) [H] */
    float lq_h;             /* maximum inductance (q-axis for IPM, Lq >= Ld) [H] */
    float l_avg_h;          /* 0.5 * (ld_h + lq_h) [H] */
    float lq_minus_ld_h;    /* lq_h - ld_h [H] */
    float saliency_ratio;   /* lq_h / ld_h */
    float theta_d_rad;      /* electrical d-axis angle mod pi, in [0, pi) [rad] */
    float a0_inv_h;         /* DFT bin-0 of 1/L(theta) [1/H] */
    float a2_inv_h;         /* DFT bin-2 amplitude of 1/L(theta) [1/H] */
    uint8_t valid;          /* 1 = physically valid estimate, 0 = rejected */
} RL_HfiResult;

typedef struct {
    float r_ohm;            /* differential resistance (V_high - V_low)/(I_high - I_low) */
    float v_offset_v;       /* dead-time / switch drop intercept V_low - R * I_low */
    float low_high_ratio;   /* I_low / I_high */
    uint8_t valid;          /* 1 = valid, 0 = rejected (fail-closed) */
} RL_TwoLevelRResult;

typedef struct {
    float sum_id_high_a;
    float sum_id_low_a;
    uint32_t n_d_high;
    uint32_t n_d_low;
    float vd_inj_v;         /* half-cycle voltage amplitude applied on d-axis [V] */

    float sum_iq_high_a;
    float sum_iq_low_a;
    uint32_t n_q_high;
    uint32_t n_q_low;
    float vq_inj_v;         /* half-cycle voltage amplitude applied on q-axis [V] */

    float dt_s;             /* half-cycle duration [s] */
    float min_di_a;         /* minimum |mean_high - mean_low| to accept [A] */
    uint32_t min_samples;   /* minimum samples per high/low bucket */
} RL_OrthoInjInput;

typedef struct {
    float ld_h;
    float lq_h;
    float l_avg_h;
    float saliency_ratio;   /* lq_h / ld_h */
    float delta_id_a;
    float delta_iq_a;
    uint8_t valid;
} RL_OrthoInjResult;

typedef enum {
    RL_STATE_IDLE = 0,
    RL_STATE_ALIGN,
    RL_STATE_R_LOW,
    RL_STATE_R_HIGH,
    RL_STATE_LD_INJ,
    RL_STATE_LQ_INJ,
    RL_STATE_DONE,
    RL_STATE_ERROR
} RL_MeasureState;

typedef struct {
    float i_meas_a;         /* 100% target current [A] */
    float low_frac;         /* low-level fraction (default 0.20f) */
    float vd_inj_v;         /* d-axis injection amplitude [V] */
    float vq_inj_v;         /* q-axis injection amplitude [V] */
    float v_max_v;          /* voltage clamp during R stages [V] */
    float kp_v_per_a;       /* simple proportional gain for current settling [V/A] */
    float ki_v_per_as;      /* integral gain for current settling [V/(A*s)] */
    float dt_s;             /* control / injection step period [s] */
    float min_di_a;         /* minimum current delta for R and L validity [A] */
    uint32_t align_steps;
    uint32_t settle_steps;  /* discarded settling steps before averaging */
    uint32_t avg_steps;     /* averaged steps per R level */
    uint32_t inj_steps;     /* total alternating steps for each L axis (must be >= 4) */
} RL_MeasureConfig;

typedef struct {
    RL_TwoLevelRResult r;
    RL_OrthoInjResult l;
    uint8_t valid;          /* 1 only when BOTH R and Ld/Lq passed */
} RL_MeasureResult;

typedef struct {
    RL_MeasureConfig cfg;
    RL_MeasureState state;
    uint32_t step_in_state;
    float v_int_v;
    float vd_hold_v;

    float sum_v_low;
    float sum_i_low;
    uint32_t n_low;

    float sum_v_high;
    float sum_i_high;
    uint32_t n_high;

    RL_OrthoInjInput inj;
    RL_MeasureResult result;
} RL_MeasureCtx;

/* 1. 32-point HFI + bin-0/bin-2 DFT on 1/L(theta). */
uint8_t RL_HfiAnalyzeInvL(const float inv_l[RL_HFI_SAMPLES], RL_HfiResult *out);
uint8_t RL_HfiAnalyzeDi(const float di_a[RL_HFI_SAMPLES],
                        float v_inj_v, float dt_s, RL_HfiResult *out);

/* 2. Two-level resistance (20%/100%) and orthogonal Vd/Vq injection. */
uint8_t RL_EstimateR_TwoLevel(float v_low_v, float i_low_a,
                              float v_high_v, float i_high_a,
                              float min_di_a, RL_TwoLevelRResult *out);

uint8_t RL_EstimateLdLq_OrthoInj(const RL_OrthoInjInput *in,
                                 RL_OrthoInjResult *out);

/* Stateful measurement runner: ALIGN -> R_LOW -> R_HIGH -> LD_INJ -> LQ_INJ. */
uint8_t RL_Measure_Init(RL_MeasureCtx *ctx, const RL_MeasureConfig *cfg);
RL_MeasureState RL_Measure_Step(RL_MeasureCtx *ctx,
                                float id_meas_a, float iq_meas_a,
                                float *vd_cmd_out, float *vq_cmd_out);
uint8_t RL_Measure_GetResult(const RL_MeasureCtx *ctx, RL_MeasureResult *out);

#endif
