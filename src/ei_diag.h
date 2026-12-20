#ifndef EI_DIAG_H
#define EI_DIAG_H

#include <stddef.h>
#include <stdint.h>

/*
 * Advisory Edge Impulse diagnostic bridge for OEW (STM32G474RE).
 *
 * Design contract:
 *  - EI_Diag_PushSample() is O(1), lock-free SPSC (ISR producer -> main() consumer)
 *    with acquire/release memory barriers.
 *  - EI_Diag_Poll() runs ONLY in main() background loop, never in FOC/ADC ISR,
 *    uses an O(1) circular window (zero memmove) and evaluates at most one window
 *    per call to bound main() latency.
 *  - Output is strictly advisory (OK / WARN / DERATE); never overrides protect.c or BKIN.
 *  - Axis order (9 axes) matches tools/ei_telemetry_export.py FOC_SENSORS 1-to-1:
 *      [0]=I1, [1]=I2, [2]=Ires, [3]=Id, [4]=Iq, [5]=VBUS, [6]=SPD, [7]=vd, [8]=vq.
 */

#define EI_DIAG_AXES        9U
#define EI_DIAG_RING_CAP    64U    /* must be power of two */
#define EI_DIAG_RING_MASK   (EI_DIAG_RING_CAP - 1U)
#define EI_DIAG_MAX_WINDOW  64U

typedef struct {
    int32_t i1_ma;
    int32_t i2_ma;
    int32_t ires_ma;
    int32_t id_ma;
    int32_t iq_ma;
    int32_t vbus_mv;
    int32_t spd_rpm;
    int32_t vd_q15;
    int32_t vq_q15;
} EI_DiagSample;

typedef enum {
    EI_DIAG_OK = 0,
    EI_DIAG_WARN,
    EI_DIAG_DERATE
} EI_DiagLevel;

typedef struct {
    float anomaly_score;      /* Edge Impulse anomaly score (higher = more anomalous) */
    float fault_confidence;   /* max fault-class probability in [0, 1] */
    uint16_t top_class_id;    /* 0 = nominal, >0 = fault class index */
} EI_DiagRawScore;

typedef struct {
    EI_DiagLevel level;
    float last_anomaly;
    float last_fault_conf;
    uint16_t last_class_id;
    uint32_t windows_evaluated;
    uint32_t dropped_samples;
    uint32_t backend_errors;
    uint8_t consecutive_alerts;
    uint8_t valid;            /* 1 = at least one clean window evaluated */
} EI_DiagStatus;

/* Pluggable C backend wrapping Edge Impulse run_classifier() via extern "C".
 * Features are fetched via EI_Diag_GetSignalData(ctx, ...) or EI_Diag_SignalGetData(...).
 * Return 0 on success, non-zero on inference error. */
struct EI_DiagCtx;
typedef int (*EI_DiagBackendFn)(const struct EI_DiagCtx *ctx,
                                size_t feature_count,
                                EI_DiagRawScore *score_out,
                                void *user_ctx);

/* Детерминированный advisory-бэкенд: правила над окном без ML (до появления
 * обученной EON-модели). Класс в top_class_id: 0 — норма, 1 — канал тока
 * залип при активной нагрузке, 2 — пульсации VBUS выше порога,
 * 3 — доля выборок у предела датчика тока выше порога. */
typedef struct {
    float active_iq_ma;     /* окно считается активным при max|Id| или max|Iq| >= порога */
    float flat_var_ma2;     /* дисперсия канала тока ниже — «залип» (мА^2) */
    float vbus_ripple_max;  /* (max-min)/mean по VBUS */
    float sat_frac_max;     /* допустимая доля выборок у предела датчика */
    float imax_ma;          /* номинал датчика тока, мА */
} EI_DiagRuleCfg;

typedef struct {
    uint16_t window_len;          /* frames per inference window (1..EI_DIAG_MAX_WINDOW) */
    uint16_t stride_len;          /* new frames between inferences (1..window_len) */
    float anomaly_warn_thresh;    /* score >= warn -> WARN candidate */
    float anomaly_derate_thresh;  /* score >= derate -> DERATE candidate */
    float fault_conf_thresh;      /* fault_confidence >= thresh -> alert candidate */
    uint8_t consec_required;      /* consecutive alert windows before raising level */
} EI_DiagConfig;

typedef struct EI_DiagCtx {
    EI_DiagConfig cfg;
    EI_DiagSample ring[EI_DIAG_RING_CAP];
    volatile uint32_t head;       /* written only by producer (ISR) */
    volatile uint32_t tail;       /* written only by consumer (main) */
    volatile uint32_t dropped;    /* overrun counter */

    /* Circular frame buffer: O(1) append without memmove. */
    float window[EI_DIAG_MAX_WINDOW * EI_DIAG_AXES];
    uint16_t window_write_idx;    /* next frame slot [0..window_len-1] */
    uint16_t window_filled;
    uint16_t since_last_run;

    EI_DiagStatus status;
} EI_DiagCtx;

uint8_t EI_Diag_Init(EI_DiagCtx *ctx, const EI_DiagConfig *cfg);

/* Lock-free O(1) producer (safe from decimated ISR). Returns 1 if enqueued, 0 on overrun. */
uint8_t EI_Diag_PushSample(EI_DiagCtx *ctx, const EI_DiagSample *sample);

/* Background consumer (call from main() loop). Evaluates at most 1 window per call.
 * Returns 1 if a new window was evaluated cleanly. */
uint8_t EI_Diag_Poll(EI_DiagCtx *ctx, EI_DiagBackendFn backend,
                     void *user_ctx, EI_DiagStatus *status_out);

/* Reentrant chronological reader over ctx->window (oldest frame first). */
int EI_Diag_GetSignalData(const EI_DiagCtx *ctx, size_t offset,
                          size_t length, float *out_ptr);

/* Direct drop-in callback for Edge Impulse signal_t.get_data(offset, length, out_ptr). */
void EI_Diag_BindSignalCtx(const EI_DiagCtx *ctx);
int EI_Diag_SignalGetData(size_t offset, size_t length, float *out_ptr);

/* Правило-бэкенд для EI_Diag_Poll(); user_ctx — NULL или const EI_DiagRuleCfg*. */
int EI_Diag_RuleBackend(const EI_DiagCtx *ctx, size_t feature_count,
                        EI_DiagRawScore *score_out, void *user_ctx);

#endif
