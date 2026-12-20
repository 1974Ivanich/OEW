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

int EI_Diag_RuleBackend(const EI_DiagCtx *ctx, size_t feature_count,
                        EI_DiagRawScore *score_out, void *user_ctx)
{
    static const EI_DiagRuleCfg defaults = { 250.0f, 4.0f, 0.15f, 0.20f, 20000.0f };
    const EI_DiagRuleCfg *cfg = (const EI_DiagRuleCfg *)user_ctx;
    if (cfg == NULL) cfg = &defaults;
    if (ctx == NULL || score_out == NULL) return 1;
    if (feature_count < EI_DIAG_AXES || (feature_count % EI_DIAG_AXES) != 0U) return 1;

    size_t frames = feature_count / EI_DIAG_AXES;
    if (frames > EI_DIAG_MAX_WINDOW) frames = EI_DIAG_MAX_WINDOW;

    score_out->anomaly_score = 0.0f;
    score_out->fault_confidence = 0.0f;
    score_out->top_class_id = 0U;

    float mean[EI_DIAG_AXES], var[EI_DIAG_AXES], vmin[EI_DIAG_AXES], vmax[EI_DIAG_AXES];
    float frame[EI_DIAG_AXES];
    for (size_t a = 0U; a < EI_DIAG_AXES; ++a) { mean[a] = 0.0f; var[a] = 0.0f; vmin[a] = 0.0f; vmax[a] = 0.0f; }

    for (size_t f = 0U; f < frames; ++f) {
        if (EI_Diag_GetSignalData(ctx, f * EI_DIAG_AXES, EI_DIAG_AXES, frame) != 0) return 1;
        for (size_t a = 0U; a < EI_DIAG_AXES; ++a) {
            float x = frame[a];
            if (!ei_is_finite(x)) return 1;
            if (f == 0U || x < vmin[a]) vmin[a] = x;
            if (f == 0U || x > vmax[a]) vmax[a] = x;
            mean[a] += x;
        }
    }
    for (size_t a = 0U; a < EI_DIAG_AXES; ++a) mean[a] /= (float)frames;
    for (size_t f = 0U; f < frames; ++f) {
        if (EI_Diag_GetSignalData(ctx, f * EI_DIAG_AXES, EI_DIAG_AXES, frame) != 0) return 1;
        for (size_t a = 0U; a < EI_DIAG_AXES; ++a) {
            float d = frame[a] - mean[a];
            var[a] += d * d;
        }
    }
    for (size_t a = 0U; a < EI_DIAG_AXES; ++a) var[a] /= (float)frames;

    float abs_id = (vmax[3] > -vmin[3]) ? vmax[3] : -vmin[3];
    float abs_iq = (vmax[4] > -vmin[4]) ? vmax[4] : -vmin[4];
    int active = (abs_id >= cfg->active_iq_ma) || (abs_iq >= cfg->active_iq_ma);

    int flat = 0;
    if (active && cfg->flat_var_ma2 > 0.0f) {
        /* Только I1 и I2 (оси 0,1). Ires при симметричной нагрузке около
         * нуля с малой дисперсией — это норма, а не залипание датчика. */
        for (size_t a = 0U; a < 2U; ++a) {
            if (var[a] < cfg->flat_var_ma2) flat = 1;
        }
    }
    /* Порог активной шины 1 В (как в observer.c: Vbus < 1 В — невалиден):
     * иначе на обесточенной шине шум АЦП 2-5 мВ даёт (max-min)/mean > 0.15. */
    int vbus_rip = 0;
    if (mean[5] > 1000.0f && cfg->vbus_ripple_max > 0.0f) {
        vbus_rip = ((vmax[5] - vmin[5]) / mean[5]) > cfg->vbus_ripple_max;
    }
    int sat = 0;
    if (cfg->imax_ma > 0.0f && cfg->sat_frac_max >= 0.0f) {
        float lim = cfg->imax_ma * 0.95f;
        size_t near = 0U;
        for (size_t f = 0U; f < frames; ++f) {
            if (EI_Diag_GetSignalData(ctx, f * EI_DIAG_AXES, EI_DIAG_AXES, frame) != 0) return 1;
            float xd = frame[3];
            float xq = frame[4];
            float ad = (xd < 0.0f) ? -xd : xd;
            float aq = (xq < 0.0f) ? -xq : xq;
            if (ad >= lim || aq >= lim) near++;
        }
        sat = ((float)near / (float)frames) > cfg->sat_frac_max;
    }

    if (sat) { score_out->top_class_id = 3U; }
    else if (flat) { score_out->top_class_id = 1U; }
    else if (vbus_rip) { score_out->top_class_id = 2U; }

    if (score_out->top_class_id != 0U) {
        score_out->anomaly_score = 1.0f;
        score_out->fault_confidence = 1.0f;
    }
    return 0;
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
