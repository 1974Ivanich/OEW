#include "ei_diag.h"
#include <string.h>

#define EI_FINITE_LIMIT 1.0e30f

static const EI_DiagCtx *g_bound_signal_ctx = NULL;

static int ei_is_finite(float x)
{
    return (x == x) && (x <= EI_FINITE_LIMIT) && (x >= -EI_FINITE_LIMIT);
}

static void ei_pack_sample(float *dst, const EI_DiagSample *s)
{
    dst[0] = (float)s->i1_ma;
    dst[1] = (float)s->i2_ma;
    dst[2] = (float)s->ires_ma;
    dst[3] = (float)s->id_ma;
    dst[4] = (float)s->iq_ma;
    dst[5] = (float)s->vbus_mv;
    dst[6] = (float)s->spd_rpm;
    dst[7] = (float)s->vd_q15;
    dst[8] = (float)s->vq_q15;
}

uint8_t EI_Diag_Init(EI_DiagCtx *ctx, const EI_DiagConfig *cfg)
{
    if (ctx == NULL || cfg == NULL) return 0U;
    memset(ctx, 0, sizeof(*ctx));

    if (cfg->window_len == 0U || cfg->window_len > EI_DIAG_MAX_WINDOW ||
        cfg->stride_len == 0U || cfg->stride_len > cfg->window_len ||
        !ei_is_finite(cfg->anomaly_warn_thresh) ||
        !ei_is_finite(cfg->anomaly_derate_thresh) ||
        !ei_is_finite(cfg->fault_conf_thresh) ||
        cfg->anomaly_warn_thresh < 0.0f ||
        cfg->anomaly_derate_thresh < cfg->anomaly_warn_thresh ||
        cfg->fault_conf_thresh <= 0.0f || cfg->fault_conf_thresh > 1.0f ||
        cfg->consec_required == 0U) {
        return 0U;
    }

    ctx->cfg = *cfg;
    ctx->status.level = EI_DIAG_OK;
    return 1U;
}

uint8_t EI_Diag_PushSample(EI_DiagCtx *ctx, const EI_DiagSample *sample)
{
    if (ctx == NULL || sample == NULL) return 0U;

    uint32_t head = ctx->head;
    uint32_t tail = ctx->tail;
    __atomic_thread_fence(__ATOMIC_ACQUIRE);

    if ((head - tail) >= EI_DIAG_RING_CAP) {
        ctx->dropped++;
        return 0U;
    }

    ctx->ring[head & EI_DIAG_RING_MASK] = *sample;
    /* Publish sample payload before advancing head (SPSC release barrier). */
    __atomic_thread_fence(__ATOMIC_RELEASE);
    ctx->head = head + 1U;
    return 1U;
}

static void ei_append_to_window(EI_DiagCtx *ctx, const EI_DiagSample *s)
{
    uint16_t win_len = ctx->cfg.window_len;
    ei_pack_sample(&ctx->window[(size_t)ctx->window_write_idx * EI_DIAG_AXES], s);
    ctx->window_write_idx++;
    if (ctx->window_write_idx >= win_len) {
        ctx->window_write_idx = 0U;
    }
    if (ctx->window_filled < win_len) {
        ctx->window_filled++;
    }
    ctx->since_last_run++;
}

uint8_t EI_Diag_Poll(EI_DiagCtx *ctx, EI_DiagBackendFn backend,
                     void *user_ctx, EI_DiagStatus *status_out)
{
    if (ctx == NULL) return 0U;

    uint8_t evaluated = 0U;
    uint32_t drained = 0U;

    /* Drain at most one ring capacity AND run at most one inference per Poll call
     * so main() background latency remains strictly bounded. */
    while (drained < EI_DIAG_RING_CAP) {
        uint32_t head = ctx->head;
        uint32_t tail = ctx->tail;
        if (tail == head) break;

        __atomic_thread_fence(__ATOMIC_ACQUIRE);
        EI_DiagSample s = ctx->ring[tail & EI_DIAG_RING_MASK];
        __atomic_thread_fence(__ATOMIC_RELEASE);
        ctx->tail = tail + 1U;
        drained++;

        ei_append_to_window(ctx, &s);

        if (ctx->window_filled >= ctx->cfg.window_len &&
            ctx->since_last_run >= ctx->cfg.stride_len) {
            ctx->since_last_run = 0U;
            ctx->status.dropped_samples = ctx->dropped;

            if (backend == NULL) {
                ctx->status.backend_errors++;
                ctx->status.valid = 0U;
                break;
            }

            EI_DiagRawScore raw;
            memset(&raw, 0, sizeof(raw));
            size_t n_feat = (size_t)ctx->cfg.window_len * EI_DIAG_AXES;
            int rc = backend(ctx, n_feat, &raw, user_ctx);
            if (rc != 0 ||
                !ei_is_finite(raw.anomaly_score) ||
                !ei_is_finite(raw.fault_confidence) ||
                raw.fault_confidence < 0.0f || raw.fault_confidence > 1.0f) {
                ctx->status.backend_errors++;
                ctx->status.valid = 0U;
                break;
            }

            ctx->status.windows_evaluated++;
            ctx->status.last_anomaly = raw.anomaly_score;
            ctx->status.last_fault_conf = raw.fault_confidence;
            ctx->status.last_class_id = raw.top_class_id;
            ctx->status.valid = 1U;
            evaluated = 1U;

            int fault_hit = (raw.top_class_id != 0U &&
                             raw.fault_confidence >= ctx->cfg.fault_conf_thresh);
            int derate_hit = (raw.anomaly_score >= ctx->cfg.anomaly_derate_thresh) || fault_hit;
            int warn_hit = (raw.anomaly_score >= ctx->cfg.anomaly_warn_thresh) || derate_hit;

            if (warn_hit) {
                if (ctx->status.consecutive_alerts < 255U) {
                    ctx->status.consecutive_alerts++;
                }
                if (ctx->status.consecutive_alerts >= ctx->cfg.consec_required) {
                    ctx->status.level = derate_hit ? EI_DIAG_DERATE : EI_DIAG_WARN;
                }
            } else {
                ctx->status.consecutive_alerts = 0U;
                ctx->status.level = EI_DIAG_OK;
            }
            break;
        }
    }

    ctx->status.dropped_samples = ctx->dropped;
    if (status_out != NULL) {
        *status_out = ctx->status;
    }
    return evaluated;
}

int EI_Diag_GetSignalData(const EI_DiagCtx *ctx, size_t offset,
                          size_t length, float *out_ptr)
{
    if (ctx == NULL || out_ptr == NULL) return -1;
    size_t total = (size_t)ctx->cfg.window_len * EI_DIAG_AXES;
    if (total == 0U || offset > total || length > (total - offset)) return -1;
    if (length == 0U) return 0;

    /* Oldest frame starts at window_write_idx once window is full, or 0 while filling. */
    size_t start_frame = (ctx->window_filled >= ctx->cfg.window_len)
                         ? (size_t)ctx->window_write_idx : 0U;
    size_t start_float = (start_frame * EI_DIAG_AXES + offset) % total;
    size_t first_chunk = total - start_float;
    if (first_chunk >= length) {
        memcpy(out_ptr, &ctx->window[start_float], length * sizeof(float));
    } else {
        memcpy(out_ptr, &ctx->window[start_float], first_chunk * sizeof(float));
        memcpy(&out_ptr[first_chunk], ctx->window, (length - first_chunk) * sizeof(float));
    }
    return 0;
}

void EI_Diag_BindSignalCtx(const EI_DiagCtx *ctx)
{
    g_bound_signal_ctx = ctx;
}

int EI_Diag_SignalGetData(size_t offset, size_t length, float *out_ptr)
{
    return EI_Diag_GetSignalData(g_bound_signal_ctx, offset, length, out_ptr);
}
