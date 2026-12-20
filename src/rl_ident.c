#include "rl_ident.h"
#include <stddef.h>
#include <string.h>

#define RL_PI_F     3.14159265358979323846f
#define RL_FINITE_LIMIT 1.0e30f

/* Exact cos(pi * k / 8) and sin(pi * k / 8) for k = 0..15 (period 16).
 * For N = 32 samples at theta_k = 2*pi*k/32, the 2nd harmonic angle is
 * 2 * theta_k = pi * k / 8, so index is (k & 15U). */
static const float k_cos_pi8[16] = {
     1.0000000000f,  0.9238795325f,  0.7071067812f,  0.3826834324f,
     0.0000000000f, -0.3826834324f, -0.7071067812f, -0.9238795325f,
    -1.0000000000f, -0.9238795325f, -0.7071067812f, -0.3826834324f,
     0.0000000000f,  0.3826834324f,  0.7071067812f,  0.9238795325f
};

static const float k_sin_pi8[16] = {
     0.0000000000f,  0.3826834324f,  0.7071067812f,  0.9238795325f,
     1.0000000000f,  0.9238795325f,  0.7071067812f,  0.3826834324f,
     0.0000000000f, -0.3826834324f, -0.7071067812f, -0.9238795325f,
    -1.0000000000f, -0.9238795325f, -0.7071067812f, -0.3826834324f
};

static int rl_is_finite(float x)
{
    return (x == x) && (x <= RL_FINITE_LIMIT) && (x >= -RL_FINITE_LIMIT);
}

static float rl_fabs(float x)
{
    return (x < 0.0f) ? -x : x;
}

static float rl_clamp(float x, float lo, float hi)
{
    if (x < lo) return lo;
    if (x > hi) return hi;
    return x;
}

static float rl_sqrt(float x)
{
    if (x <= 0.0f || !rl_is_finite(x)) return 0.0f;
    /* IEEE-754 exponent-halving initial guess (strict-aliasing safe),
     * followed by 6 Newton iterations: full 24-bit accuracy across 1e-36..1e+36. */
    uint32_t u = 0U;
    memcpy(&u, &x, sizeof(u));
    u = (u >> 1) + 0x1FC00000U;
    float r = 0.0f;
    memcpy(&r, &u, sizeof(r));
    for (int i = 0; i < 6; ++i) {
        r = 0.5f * (r + x / r);
    }
    return r;
}

static float rl_atan_unit(float t)
{
    /* Minimax / Taylor polynomial on |t| <= 1, error < 2e-5 rad. */
    float t2 = t * t;
    return t * (1.0f + t2 * (-0.33333145f
               + t2 * (0.19993550f
               + t2 * (-0.14208899f
               + t2 * (0.10656264f
               + t2 * (-0.07528964f
               + t2 * (0.04290961f
               + t2 * (-0.01616574f
               + t2 * 0.00286623f))))))));
}

static float rl_atan2(float y, float x)
{
    float ax = rl_fabs(x);
    float ay = rl_fabs(y);
    float a;
    if (ax == 0.0f && ay == 0.0f) return 0.0f;
    if (ax >= ay) {
        a = rl_atan_unit(y / x);
    } else {
        a = (0.5f * RL_PI_F) - rl_atan_unit(x / y);
        if (y < 0.0f) a = -((0.5f * RL_PI_F) + rl_atan_unit(x / y));
    }
    if (x < 0.0f) {
        if (ax >= ay) {
            a = (y >= 0.0f) ? (a + RL_PI_F) : (a - RL_PI_F);
        } else {
            a = (y >= 0.0f) ? (0.5f * RL_PI_F - rl_atan_unit(x / y))
                            : (-0.5f * RL_PI_F - rl_atan_unit(x / y));
        }
    }
    return a;
}

uint8_t RL_HfiAnalyzeInvL(const float inv_l[RL_HFI_SAMPLES], RL_HfiResult *out)
{
    if (out == NULL) return 0U;
    memset(out, 0, sizeof(*out));
    if (inv_l == NULL) return 0U;

    float sum0 = 0.0f;
    float sum_c2 = 0.0f;
    float sum_s2 = 0.0f;

    for (uint32_t k = 0U; k < RL_HFI_SAMPLES; ++k) {
        float y = inv_l[k];
        if (!rl_is_finite(y) || y <= 0.0f) {
            return 0U;
        }
        sum0   += y;
        sum_c2 += y * k_cos_pi8[k & 15U];
        sum_s2 += y * k_sin_pi8[k & 15U];
    }

    float inv_n = 1.0f / (float)RL_HFI_SAMPLES;
    float a0 = sum0 * inv_n;
    float c2 = sum_c2 * inv_n;
    float s2 = sum_s2 * inv_n;
    float a2 = 2.0f * rl_sqrt(c2 * c2 + s2 * s2);

    /* Physical requirement: 1/Lq = a0 - a2 > 0 and 1/Ld = a0 + a2 > 0. */
    if (!rl_is_finite(a0) || !rl_is_finite(a2) || a0 <= 0.0f || a0 <= a2) {
        return 0U;
    }

    float ld_h = 1.0f / (a0 + a2);
    float lq_h = 1.0f / (a0 - a2);
    if (!rl_is_finite(ld_h) || !rl_is_finite(lq_h) || ld_h <= 0.0f || lq_h <= 0.0f) {
        return 0U;
    }

    float theta_d = 0.5f * rl_atan2(s2, c2);
    while (theta_d < 0.0f) theta_d += RL_PI_F;
    while (theta_d >= RL_PI_F) theta_d -= RL_PI_F;

    out->ld_h = ld_h;
    out->lq_h = lq_h;
    out->l_avg_h = 0.5f * (ld_h + lq_h);
    out->lq_minus_ld_h = lq_h - ld_h;
    out->saliency_ratio = lq_h / ld_h;
    out->theta_d_rad = theta_d;
    out->a0_inv_h = a0;
    out->a2_inv_h = a2;
    out->valid = 1U;
    return 1U;
}

uint8_t RL_HfiAnalyzeDi(const float di_a[RL_HFI_SAMPLES],
                        float v_inj_v, float dt_s, RL_HfiResult *out)
{
    if (out == NULL) return 0U;
    memset(out, 0, sizeof(*out));
    if (di_a == NULL || !rl_is_finite(v_inj_v) || !rl_is_finite(dt_s) ||
        v_inj_v <= 0.0f || dt_s <= 0.0f) {
        return 0U;
    }

    float inv_vdt = 1.0f / (v_inj_v * dt_s);
    if (!rl_is_finite(inv_vdt) || inv_vdt <= 0.0f) return 0U;

    float inv_l[RL_HFI_SAMPLES];
    for (uint32_t k = 0U; k < RL_HFI_SAMPLES; ++k) {
        float di = di_a[k];
        if (!rl_is_finite(di) || di <= 0.0f) return 0U;
        inv_l[k] = di * inv_vdt;
    }
    return RL_HfiAnalyzeInvL(inv_l, out);
}

uint8_t RL_EstimateR_TwoLevel(float v_low_v, float i_low_a,
                              float v_high_v, float i_high_a,
                              float min_di_a, RL_TwoLevelRResult *out)
{
    if (out == NULL) return 0U;
    memset(out, 0, sizeof(*out));

    if (!rl_is_finite(v_low_v) || !rl_is_finite(i_low_a) ||
        !rl_is_finite(v_high_v) || !rl_is_finite(i_high_a) ||
        !rl_is_finite(min_di_a) || min_di_a <= 0.0f) {
        return 0U;
    }

    float dv = v_high_v - v_low_v;
    float di = i_high_a - i_low_a;
    if (rl_fabs(di) < min_di_a) {
        return 0U;
    }

    float r = dv / di;
    if (!rl_is_finite(r) || r <= 0.0f) {
        return 0U;
    }

    float v_off = v_low_v - r * i_low_a;
    float ratio = (rl_fabs(i_high_a) > 1.0e-9f) ? (i_low_a / i_high_a) : 0.0f;
    if (!rl_is_finite(v_off) || !rl_is_finite(ratio)) {
        return 0U;
    }

    out->r_ohm = r;
    out->v_offset_v = v_off;
    out->low_high_ratio = ratio;
    out->valid = 1U;
    return 1U;
}

uint8_t RL_EstimateLdLq_OrthoInj(const RL_OrthoInjInput *in,
                                 RL_OrthoInjResult *out)
{
    if (out == NULL) return 0U;
    memset(out, 0, sizeof(*out));
    if (in == NULL) return 0U;

    uint32_t min_n = (in->min_samples > 0U) ? in->min_samples : 1U;
    if (in->n_d_high < min_n || in->n_d_low < min_n ||
        in->n_q_high < min_n || in->n_q_low < min_n) {
        return 0U;
    }

    if (!rl_is_finite(in->sum_id_high_a) || !rl_is_finite(in->sum_id_low_a) ||
        !rl_is_finite(in->sum_iq_high_a) || !rl_is_finite(in->sum_iq_low_a) ||
        !rl_is_finite(in->vd_inj_v) || !rl_is_finite(in->vq_inj_v) ||
        !rl_is_finite(in->dt_s) || !rl_is_finite(in->min_di_a)) {
        return 0U;
    }

    float vd = rl_fabs(in->vd_inj_v);
    float vq = rl_fabs(in->vq_inj_v);
    if (vd <= 0.0f || vq <= 0.0f || in->dt_s <= 0.0f || in->min_di_a <= 0.0f) {
        return 0U;
    }

    float mean_id_hi = in->sum_id_high_a / (float)in->n_d_high;
    float mean_id_lo = in->sum_id_low_a  / (float)in->n_d_low;
    float mean_iq_hi = in->sum_iq_high_a / (float)in->n_q_high;
    float mean_iq_lo = in->sum_iq_low_a  / (float)in->n_q_low;

    float did = mean_id_hi - mean_id_lo;
    float diq = mean_iq_hi - mean_iq_lo;
    if (rl_fabs(did) < in->min_di_a || rl_fabs(diq) < in->min_di_a) {
        return 0U;
    }

    float ld = (vd * in->dt_s) / rl_fabs(did);
    float lq = (vq * in->dt_s) / rl_fabs(diq);
    if (!rl_is_finite(ld) || !rl_is_finite(lq) || ld <= 0.0f || lq <= 0.0f) {
        return 0U;
    }

    out->ld_h = ld;
    out->lq_h = lq;
    out->l_avg_h = 0.5f * (ld + lq);
    out->saliency_ratio = lq / ld;
    out->delta_id_a = did;
    out->delta_iq_a = diq;
    out->valid = 1U;
    return 1U;
}

uint8_t RL_Measure_Init(RL_MeasureCtx *ctx, const RL_MeasureConfig *cfg)
{
    if (ctx == NULL || cfg == NULL) return 0U;
    memset(ctx, 0, sizeof(*ctx));

    if (!rl_is_finite(cfg->i_meas_a) || cfg->i_meas_a <= 0.0f ||
        !rl_is_finite(cfg->low_frac) || cfg->low_frac <= 0.0f || cfg->low_frac >= 0.9f ||
        !rl_is_finite(cfg->vd_inj_v) || cfg->vd_inj_v <= 0.0f ||
        !rl_is_finite(cfg->vq_inj_v) || cfg->vq_inj_v <= 0.0f ||
        !rl_is_finite(cfg->v_max_v)  || cfg->v_max_v <= 0.0f ||
        !rl_is_finite(cfg->kp_v_per_a)  || cfg->kp_v_per_a < 0.0f ||
        !rl_is_finite(cfg->ki_v_per_as) || cfg->ki_v_per_as < 0.0f ||
        !rl_is_finite(cfg->dt_s)     || cfg->dt_s <= 0.0f ||
        !rl_is_finite(cfg->min_di_a) || cfg->min_di_a <= 0.0f ||
        cfg->avg_steps == 0U || cfg->inj_steps < 4U) {
        ctx->state = RL_STATE_ERROR;
        return 0U;
    }

    ctx->cfg = *cfg;
    ctx->inj.vd_inj_v = cfg->vd_inj_v;
    ctx->inj.vq_inj_v = cfg->vq_inj_v;
    ctx->inj.dt_s = cfg->dt_s;
    ctx->inj.min_di_a = cfg->min_di_a;
    ctx->inj.min_samples = cfg->inj_steps / 4U;
    if (ctx->inj.min_samples == 0U) ctx->inj.min_samples = 1U;
    ctx->state = (cfg->align_steps > 0U) ? RL_STATE_ALIGN : RL_STATE_R_LOW;
    return 1U;
}

static float rl_pi_current(RL_MeasureCtx *ctx, float i_ref_a, float i_meas_a)
{
    float err = i_ref_a - i_meas_a;
    ctx->v_int_v = rl_clamp(ctx->v_int_v + ctx->cfg.ki_v_per_as * ctx->cfg.dt_s * err,
                            -ctx->cfg.v_max_v, ctx->cfg.v_max_v);
    return rl_clamp(ctx->v_int_v + ctx->cfg.kp_v_per_a * err,
                    -ctx->cfg.v_max_v, ctx->cfg.v_max_v);
}

RL_MeasureState RL_Measure_Step(RL_MeasureCtx *ctx,
                                float id_meas_a, float iq_meas_a,
                                float *vd_cmd_out, float *vq_cmd_out)
{
    if (vd_cmd_out != NULL) *vd_cmd_out = 0.0f;
    if (vq_cmd_out != NULL) *vq_cmd_out = 0.0f;
    if (ctx == NULL) return RL_STATE_ERROR;

    if (!rl_is_finite(id_meas_a) || !rl_is_finite(iq_meas_a)) {
        ctx->state = RL_STATE_ERROR;
        ctx->result.valid = 0U;
        return ctx->state;
    }

    float vd = 0.0f;
    float vq = 0.0f;

    switch (ctx->state) {
    case RL_STATE_ALIGN:
        vd = rl_pi_current(ctx, ctx->cfg.i_meas_a * ctx->cfg.low_frac, id_meas_a);
        ctx->step_in_state++;
        if (ctx->step_in_state >= ctx->cfg.align_steps) {
            ctx->state = RL_STATE_R_LOW;
            ctx->step_in_state = 0U;
        }
        break;

    case RL_STATE_R_LOW: {
        float i_ref = ctx->cfg.i_meas_a * ctx->cfg.low_frac;
        vd = rl_pi_current(ctx, i_ref, id_meas_a);
        if (ctx->step_in_state >= ctx->cfg.settle_steps) {
            ctx->sum_v_low += vd;
            ctx->sum_i_low += id_meas_a;
            ctx->n_low++;
        }
        ctx->step_in_state++;
        if (ctx->n_low >= ctx->cfg.avg_steps) {
            ctx->state = RL_STATE_R_HIGH;
            ctx->step_in_state = 0U;
        }
        break;
    }

    case RL_STATE_R_HIGH: {
        float i_ref = ctx->cfg.i_meas_a;
        vd = rl_pi_current(ctx, i_ref, id_meas_a);
        if (ctx->step_in_state >= ctx->cfg.settle_steps) {
            ctx->sum_v_high += vd;
            ctx->sum_i_high += id_meas_a;
            ctx->n_high++;
        }
        ctx->step_in_state++;
        if (ctx->n_high >= ctx->cfg.avg_steps) {
            float v_lo = ctx->sum_v_low  / (float)ctx->n_low;
            float i_lo = ctx->sum_i_low  / (float)ctx->n_low;
            float v_hi = ctx->sum_v_high / (float)ctx->n_high;
            float i_hi = ctx->sum_i_high / (float)ctx->n_high;
            if (!RL_EstimateR_TwoLevel(v_lo, i_lo, v_hi, i_hi,
                                       ctx->cfg.min_di_a, &ctx->result.r)) {
                ctx->state = RL_STATE_ERROR;
                ctx->result.valid = 0U;
                break;
            }
            ctx->vd_hold_v = v_lo;
            ctx->state = RL_STATE_LD_INJ;
            ctx->step_in_state = 0U;
        }
        break;
    }

    case RL_STATE_LD_INJ: {
        /* Wait settle_steps at vd_hold_v so id decays cleanly from R_HIGH (100%)
         * to the low-current hold level before square-wave injection begins. */
        if (ctx->step_in_state < ctx->cfg.settle_steps) {
            vd = ctx->vd_hold_v;
            ctx->step_in_state++;
            break;
        }
        uint32_t inj_idx = ctx->step_in_state - ctx->cfg.settle_steps;
        /* Step k measures response to command applied on step k - 1. */
        if (inj_idx >= 2U) {
            uint32_t prev_phase = (inj_idx - 1U) & 1U;
            if (prev_phase == 0U) {
                ctx->inj.sum_id_high_a += id_meas_a;
                ctx->inj.n_d_high++;
            } else {
                ctx->inj.sum_id_low_a += id_meas_a;
                ctx->inj.n_d_low++;
            }
        }
        if (inj_idx >= ctx->cfg.inj_steps) {
            ctx->state = RL_STATE_LQ_INJ;
            ctx->step_in_state = 0U;
            vd = ctx->vd_hold_v;
        } else {
            float sign = ((inj_idx & 1U) == 0U) ? 1.0f : -1.0f;
            vd = rl_clamp(ctx->vd_hold_v + sign * ctx->cfg.vd_inj_v,
                          -ctx->cfg.v_max_v, ctx->cfg.v_max_v);
            ctx->step_in_state++;
        }
        break;
    }

    case RL_STATE_LQ_INJ: {
        if (ctx->step_in_state >= 2U) {
            uint32_t prev_phase = (ctx->step_in_state - 1U) & 1U;
            if (prev_phase == 0U) {
                ctx->inj.sum_iq_high_a += iq_meas_a;
                ctx->inj.n_q_high++;
            } else {
                ctx->inj.sum_iq_low_a += iq_meas_a;
                ctx->inj.n_q_low++;
            }
        }
        if (ctx->step_in_state >= ctx->cfg.inj_steps) {
            if (!RL_EstimateLdLq_OrthoInj(&ctx->inj, &ctx->result.l)) {
                ctx->state = RL_STATE_ERROR;
                ctx->result.valid = 0U;
            } else {
                ctx->result.valid = 1U;
                ctx->state = RL_STATE_DONE;
            }
            vd = 0.0f;
            vq = 0.0f;
        } else {
            float sign = ((ctx->step_in_state & 1U) == 0U) ? 1.0f : -1.0f;
            vd = ctx->vd_hold_v;
            vq = rl_clamp(sign * ctx->cfg.vq_inj_v,
                          -ctx->cfg.v_max_v, ctx->cfg.v_max_v);
            ctx->step_in_state++;
        }
        break;
    }

    case RL_STATE_IDLE:
    case RL_STATE_DONE:
    case RL_STATE_ERROR:
    default:
        vd = 0.0f;
        vq = 0.0f;
        break;
    }

    if (vd_cmd_out != NULL) *vd_cmd_out = vd;
    if (vq_cmd_out != NULL) *vq_cmd_out = vq;
    return ctx->state;
}

uint8_t RL_Measure_GetResult(const RL_MeasureCtx *ctx, RL_MeasureResult *out)
{
    if (out == NULL) return 0U;
    memset(out, 0, sizeof(*out));
    if (ctx == NULL || ctx->state != RL_STATE_DONE || !ctx->result.valid) {
        return 0U;
    }
    *out = ctx->result;
    return 1U;
}
