#ifndef EI_DIAG_H
#define EI_DIAG_H

#include <stddef.h>
#include <stdint.h>

/*
 * Advisory Edge Impulse diagnostic bridge for OEW (STM32G474RE).
 *
 * Design contract:
 *  - EI_Diag_PushSample() is O(1), lock-free SPSC (ISR producer -> main() consumer).
 *  - EI_Diag_Poll() runs ONLY in main() background loop, never in FOC/ADC ISR.
 *  - Output is strictly advisory (OK / WARN / DERATE); never overrides protect.c or BKIN.
 *  - Window buffer layout is interleaved [sample0_axis0..axisN-1, sample1_axis0..],
 *    matching Edge Impulse signal_t.get_data(offset, length, out_ptr).
 */

#define EI_DIAG_AXES        8U
#define EI_DIAG_RING_CAP    256U   /* must be power of two */
#define EI_DIAG_RING_MASK   (EI_DIAG_RING_CAP - 1U)
#define EI_DIAG_MAX_WINDOW  128U

typedef struct {
    int32_t i1_ma;
    int32_t i2_ma;
    int32_t ires_ma;
    int32_t id_ma;
    int32_t iq_ma;
    int32_t vbus_mv;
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
 * Return 0 on success, non-zero on inference error. */
typedef int (*EI_DiagBackendFn)(const float *interleaved_features,
                                size_t feature_count,
                                EI_DiagRawScore *score_out,
                                void *user_ctx);

typedef struct {
    uint16_t window_len;          /* frames per inference window (1..EI_DIAG_MAX_WINDOW) */
    uint16_t stride_len;          /* new frames between inferences (1..window_len) */
    float anomaly_warn_thresh;    /* score >= warn -> WARN candidate */
    float anomaly_derate_thresh;  /* score >= derate -> DERATE candidate */
    float fault_conf_thresh;      /* fault_confidence >= thresh -> alert candidate */
    uint8_t consec_required;      /* consecutive alert windows before raising level */
} EI_DiagConfig;

typedef struct {
    EI_DiagConfig cfg;
    EI_DiagSample ring[EI_DIAG_RING_CAP];
    volatile uint32_t head;       /* written only by producer (ISR) */
    volatile uint32_t tail;       /* written only by consumer (main) */
    volatile uint32_t dropped;    /* overrun counter */

    float window[EI_DIAG_MAX_WINDOW * EI_DIAG_AXES];
    uint16_t window_filled;
    uint16_t since_last_run;

    EI_DiagStatus status;
} EI_DiagCtx;

uint8_t EI_Diag_Init(EI_DiagCtx *ctx, const EI_DiagConfig *cfg);

/* Lock-free O(1) producer (safe from decimated ISR). Returns 1 if enqueued, 0 on overrun. */
uint8_t EI_Diag_PushSample(EI_DiagCtx *ctx, const EI_DiagSample *sample);

/* Background consumer (call from main() loop). Returns 1 if a new window was evaluated. */
uint8_t EI_Diag_Poll(EI_DiagCtx *ctx, EI_DiagBackendFn backend,
                     void *user_ctx, EI_DiagStatus *status_out);

/* Edge Impulse signal_t.get_data compatible callback over ctx->window. */
int EI_Diag_GetSignalData(const EI_DiagCtx *ctx, size_t offset,
                          size_t length, float *out_ptr);

#endif
