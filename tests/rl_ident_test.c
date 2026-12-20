#include "rl_ident.h"
#include <math.h>
#include <stdio.h>

#define PI_D 3.14159265358979323846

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

static int near_rel(float got, float expected, float rel_tol)
{
    float diff = fabsf(got - expected);
    float scale = fabsf(expected);
    if (scale < 1.0e-9f) return diff < rel_tol;
    return diff <= scale * rel_tol;
}

static void test_hfi_fft_salient(void)
{
    const float ld_true = 2.0e-3f;   /* 2.0 mH */
    const float lq_true = 3.5e-3f;   /* 3.5 mH */
    const float theta_d_true = 0.65f; /* rad in [0, pi) */
    const float a0_true = 0.5f * (1.0f / ld_true + 1.0f / lq_true);
    const float a2_true = 0.5f * (1.0f / ld_true - 1.0f / lq_true);

    float inv_l[RL_HFI_SAMPLES];
    float di_a[RL_HFI_SAMPLES];
    const float v_inj = 4.0f;
    const float dt_s = 50.0e-6f;

    for (uint32_t k = 0U; k < RL_HFI_SAMPLES; ++k) {
        double theta = (2.0 * PI_D * (double)k) / (double)RL_HFI_SAMPLES;
        inv_l[k] = a0_true + a2_true * (float)cos(2.0 * (theta - (double)theta_d_true));
        di_a[k] = inv_l[k] * v_inj * dt_s;
    }

    RL_HfiResult res;
    check("HFI inv_l returns valid", RL_HfiAnalyzeInvL(inv_l, &res) == 1U && res.valid == 1U);
    check("HFI recovers Ld within 0.1%", near_rel(res.ld_h, ld_true, 1.0e-3f));
    check("HFI recovers Lq within 0.1%", near_rel(res.lq_h, lq_true, 1.0e-3f));
    check("HFI recovers theta_d within 1 mrad", fabsf(res.theta_d_rad - theta_d_true) < 1.0e-3f);
    check("HFI saliency ratio Lq/Ld", near_rel(res.saliency_ratio, lq_true / ld_true, 1.0e-3f));

    RL_HfiResult res_di;
    check("HFI di wrapper valid", RL_HfiAnalyzeDi(di_a, v_inj, dt_s, &res_di) == 1U && res_di.valid == 1U);
    check("HFI di recovers Ld", near_rel(res_di.ld_h, ld_true, 1.0e-3f));
    check("HFI di recovers Lq", near_rel(res_di.lq_h, lq_true, 1.0e-3f));
}

static void test_hfi_fft_isotropic_and_invalid(void)
{
    const float l_iso = 1.25e-3f;
    float inv_l[RL_HFI_SAMPLES];
    for (uint32_t k = 0U; k < RL_HFI_SAMPLES; ++k) {
        inv_l[k] = 1.0f / l_iso;
    }

    RL_HfiResult res;
    check("HFI isotropic valid", RL_HfiAnalyzeInvL(inv_l, &res) == 1U && res.valid == 1U);
    check("HFI isotropic Ld == L", near_rel(res.ld_h, l_iso, 1.0e-3f));
    check("HFI isotropic Lq == L", near_rel(res.lq_h, l_iso, 1.0e-3f));
    check("HFI isotropic a2 near zero (< 1e-6 * a0)", res.a2_inv_h < res.a0_inv_h * 1.0e-6f);

    /* Tiny saliency (a2 = 1e-5 -> c2^2 + s2^2 = 2.5e-11) checks rl_sqrt accuracy at small x. */
    for (uint32_t k = 0U; k < RL_HFI_SAMPLES; ++k) {
        double theta = (2.0 * PI_D * (double)k) / (double)RL_HFI_SAMPLES;
        inv_l[k] = 1.0f + 1.0e-5f * (float)cos(2.0 * theta);
    }
    check("HFI weak saliency valid", RL_HfiAnalyzeInvL(inv_l, &res) == 1U && res.valid == 1U);
    check("HFI weak saliency a2 accurate at 1e-5 (within 1%)", near_rel(res.a2_inv_h, 1.0e-5f, 1.0e-2f));

    /* Non-positive sample must fail closed. */
    inv_l[7] = 0.0f;
    check("HFI rejects zero sample", RL_HfiAnalyzeInvL(inv_l, &res) == 0U && res.valid == 0U);

    /* NaN sample must fail closed. */
    inv_l[7] = 0.0f / 0.0f;
    check("HFI rejects NaN sample", RL_HfiAnalyzeInvL(inv_l, &res) == 0U && res.valid == 0U);

    /* Non-physical a2 >= a0 (large spike at cos(2*theta) == +1) must fail closed. */
    for (uint32_t k = 0U; k < RL_HFI_SAMPLES; ++k) {
        inv_l[k] = ((k % 16U) == 0U) ? 1000.0f : 1.0f;
    }
    check("HFI rejects a2 >= a0", RL_HfiAnalyzeInvL(inv_l, &res) == 0U && res.valid == 0U);
    check("HFI rejects bad v_inj", RL_HfiAnalyzeDi(inv_l, 0.0f, 50e-6f, &res) == 0U);
    check("HFI rejects bad dt", RL_HfiAnalyzeDi(inv_l, 4.0f, -1.0e-6f, &res) == 0U);
}

static void test_two_level_r(void)
{
    /* True R = 0.42 ohm with +0.35 V dead-time/switch drop offset. */
    const float r_true = 0.42f;
    const float v_off_true = 0.35f;
    const float i_low = 1.0f;   /* 20% of 5 A */
    const float i_high = 5.0f;  /* 100% of 5 A */
    const float v_low = v_off_true + r_true * i_low;
    const float v_high = v_off_true + r_true * i_high;

    RL_TwoLevelRResult r_res;
    check("two-level R valid",
          RL_EstimateR_TwoLevel(v_low, i_low, v_high, i_high, 0.5f, &r_res) == 1U &&
          r_res.valid == 1U);
    check("two-level R cancels voltage offset", near_rel(r_res.r_ohm, r_true, 1.0e-5f));
    check("two-level R recovers voltage offset", near_rel(r_res.v_offset_v, v_off_true, 1.0e-5f));
    check("two-level R low/high ratio = 0.20", near_rel(r_res.low_high_ratio, 0.20f, 1.0e-5f));

    /* Fail-closed cases: tiny delta-I, negative/zero R. */
    check("two-level R rejects tiny delta-I",
          RL_EstimateR_TwoLevel(v_low, 1.0f, v_low + 0.01f, 1.05f, 0.5f, &r_res) == 0U &&
          r_res.valid == 0U);
    check("two-level R rejects negative R",
          RL_EstimateR_TwoLevel(2.0f, 1.0f, 1.5f, 5.0f, 0.5f, &r_res) == 0U &&
          r_res.valid == 0U);
    check("two-level R rejects zero R",
          RL_EstimateR_TwoLevel(2.0f, 1.0f, 2.0f, 5.0f, 0.5f, &r_res) == 0U &&
          r_res.valid == 0U);
}

static void test_ortho_inj_direct(void)
{
    const float ld_true = 1.8e-3f;
    const float lq_true = 3.2e-3f;
    const float vd_inj = 3.0f;
    const float vq_inj = 3.0f;
    const float dt_s = 100.0e-6f;
    const float did_true = (vd_inj * dt_s) / ld_true;
    const float diq_true = (vq_inj * dt_s) / lq_true;

    /* Deliberately unequal bucket counts (10 vs 11) to prove mean-based formula is immune. */
    RL_OrthoInjInput in = {
        .sum_id_high_a = 10.0f * (1.0f + 0.5f * did_true),
        .sum_id_low_a  = 11.0f * (1.0f - 0.5f * did_true),
        .n_d_high = 10U,
        .n_d_low  = 11U,
        .vd_inj_v = vd_inj,
        .sum_iq_high_a = 12.0f * (0.5f * diq_true),
        .sum_iq_low_a  = 10.0f * (-0.5f * diq_true),
        .n_q_high = 12U,
        .n_q_low  = 10U,
        .vq_inj_v = vq_inj,
        .dt_s = dt_s,
        .min_di_a = 0.01f,
        .min_samples = 8U
    };

    RL_OrthoInjResult res;
    check("ortho inj valid", RL_EstimateLdLq_OrthoInj(&in, &res) == 1U && res.valid == 1U);
    check("ortho inj recovers Ld", near_rel(res.ld_h, ld_true, 1.0e-4f));
    check("ortho inj recovers Lq", near_rel(res.lq_h, lq_true, 1.0e-4f));
    check("ortho inj saliency ratio", near_rel(res.saliency_ratio, lq_true / ld_true, 1.0e-4f));

    in.n_q_low = 4U;
    check("ortho inj rejects insufficient samples",
          RL_EstimateLdLq_OrthoInj(&in, &res) == 0U && res.valid == 0U);
    in.n_q_low = 10U;
    in.min_di_a = 10.0f;
    check("ortho inj rejects small delta-I",
          RL_EstimateLdLq_OrthoInj(&in, &res) == 0U && res.valid == 0U);
}

static void test_state_machine_plant(void)
{
    /* Synthetic locked-rotor salient RL plant with constant dead-time voltage offset:
     *   L_d * d(id)/dt = vd - v_off - R * id
     *   L_q * d(iq)/dt = vq - R * iq  (symmetrically around iq = 0) */
    const float r_true = 0.50f;
    const float v_off_true = 0.25f;
    const float ld_true = 2.5e-3f;
    const float lq_true = 4.0e-3f;
    const float dt_s = 100.0e-6f;

    RL_MeasureConfig cfg = {
        .i_meas_a = 5.0f,
        .low_frac = 0.20f,
        .vd_inj_v = 4.0f,
        .vq_inj_v = 4.0f,
        .v_max_v = 12.0f,
        .kp_v_per_a = 2.0f,
        .ki_v_per_as = 400.0f,
        .dt_s = dt_s,
        .min_di_a = 0.02f,
        .align_steps = 100U,
        .settle_steps = 300U,
        .avg_steps = 100U,
        .inj_steps = 60U
    };

    RL_MeasureCtx ctx;
    check("state machine init ok", RL_Measure_Init(&ctx, &cfg) == 1U);

    float id = 0.0f;
    float iq = 0.0f;
    float vd_cmd = 0.0f;
    float vq_cmd = 0.0f;
    RL_MeasureState st = ctx.state;

    for (uint32_t step = 0U; step < 3000U && st != RL_STATE_DONE && st != RL_STATE_ERROR; ++step) {
        st = RL_Measure_Step(&ctx, id, iq, &vd_cmd, &vq_cmd);
        /* Advance plant over dt_s (Euler step, dt << L/R = 5 ms). */
        float vd_eff = vd_cmd - v_off_true;
        id += ((vd_eff - r_true * id) / ld_true) * dt_s;
        iq += ((vq_cmd - r_true * iq) / lq_true) * dt_s;
    }

    RL_MeasureResult res;
    check("state machine reaches DONE", st == RL_STATE_DONE);
    check("state machine result valid", RL_Measure_GetResult(&ctx, &res) == 1U && res.valid == 1U);
    check("state machine recovers R within 2%", near_rel(res.r.r_ohm, r_true, 0.02f));
    check("state machine recovers V_offset within 5%", near_rel(res.r.v_offset_v, v_off_true, 0.05f));
    check("state machine recovers Ld within 3%", near_rel(res.l.ld_h, ld_true, 0.03f));
    check("state machine recovers Lq within 3%", near_rel(res.l.lq_h, lq_true, 0.03f));

    /* Open-circuit fault (id == 0 always) must fail closed into RL_STATE_ERROR, not DONE. */
    RL_MeasureCtx err_ctx;
    RL_Measure_Init(&err_ctx, &cfg);
    st = err_ctx.state;
    for (uint32_t step = 0U; step < 3000U && st != RL_STATE_DONE && st != RL_STATE_ERROR; ++step) {
        st = RL_Measure_Step(&err_ctx, 0.0f, 0.0f, &vd_cmd, &vq_cmd);
    }
    check("open-circuit fault ends in RL_STATE_ERROR", st == RL_STATE_ERROR);
    check("open-circuit fault refuses result commit",
          RL_Measure_GetResult(&err_ctx, &res) == 0U && res.valid == 0U);
}

int main(void)
{
    test_hfi_fft_salient();
    test_hfi_fft_isotropic_and_invalid();
    test_two_level_r();
    test_ortho_inj_direct();
    test_state_machine_plant();

    printf("RL ident: %d checks, %d failures\n", checks, failures);
    return failures != 0;
}
