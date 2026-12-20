#include "ei_diag.h"
#include <stdio.h>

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

typedef struct {
    EI_DiagRawScore next_score;
    int next_rc;
    uint32_t calls;
    size_t last_feature_count;
    float last_first_val;
    float last_spd_val;
} MockBackend;

static int mock_backend(const EI_DiagCtx *ctx, size_t count,
                        EI_DiagRawScore *out, void *user_ctx)
{
    MockBackend *m = (MockBackend *)user_ctx;
    m->calls++;
    m->last_feature_count = count;
    float first_frame[EI_DIAG_AXES];
    if (EI_Diag_GetSignalData(ctx, 0U, EI_DIAG_AXES, first_frame) == 0) {
        m->last_first_val = first_frame[0];
        m->last_spd_val = first_frame[6];
    }
    *out = m->next_score;
    return m->next_rc;
}

static EI_DiagSample make_sample(int32_t i1, int32_t spd)
{
    EI_DiagSample s = {
        .i1_ma = i1,
        .i2_ma = -i1,
        .ires_ma = 5,
        .id_ma = 100,
        .iq_ma = 250,
        .vbus_mv = 24000,
        .spd_rpm = spd,
        .vd_q15 = 1200,
        .vq_q15 = 3400
    };
    return s;
}

int main(void)
{
    /* Verify compact static RAM footprint (< 5 KB). */
    check("sizeof(EI_DiagCtx) fits under 5 KB", sizeof(EI_DiagCtx) < 5120U);
    check("EI_DIAG_AXES == 9 (matches FOC_SENSORS)", EI_DIAG_AXES == 9U);

    EI_DiagConfig cfg = {
        .window_len = 8U,
        .stride_len = 4U,
        .anomaly_warn_thresh = 0.5f,
        .anomaly_derate_thresh = 1.5f,
        .fault_conf_thresh = 0.8f,
        .consec_required = 2U
    };

    EI_DiagCtx ctx;
    check("init accepts valid config", EI_Diag_Init(&ctx, &cfg) == 1U);

    EI_DiagConfig bad_cfg = cfg;
    bad_cfg.window_len = 0U;
    check("init rejects zero window", EI_Diag_Init(&ctx, &bad_cfg) == 0U);
    bad_cfg = cfg;
    bad_cfg.anomaly_derate_thresh = 0.2f;
    check("init rejects derate < warn", EI_Diag_Init(&ctx, &bad_cfg) == 0U);

    EI_Diag_Init(&ctx, &cfg);
    MockBackend mb = { .next_score = { 0.1f, 0.05f, 0U }, .next_rc = 0 };
    EI_DiagStatus st;

    /* Push 7 samples (< window_len=8): no evaluation yet. */
    for (int i = 0; i < 7; ++i) {
        EI_DiagSample s = make_sample(100 + i, 1000 + i);
        check("push sample ok", EI_Diag_PushSample(&ctx, &s) == 1U);
    }
    check("poll before full window does not run backend",
          EI_Diag_Poll(&ctx, mock_backend, &mb, &st) == 0U && mb.calls == 0U);

    /* 8th sample completes first window. */
    EI_DiagSample s8 = make_sample(107, 1007);
    EI_Diag_PushSample(&ctx, &s8);
    check("poll on full window runs backend once",
          EI_Diag_Poll(&ctx, mock_backend, &mb, &st) == 1U && mb.calls == 1U);
    check("feature count equals window_len * 9", mb.last_feature_count == 72U);
    check("axis 6 carries SPD", mb.last_spd_val == 1000.0f);
    check("nominal window stays OK", st.valid == 1U && st.level == EI_DIAG_OK);

    /* Direct Edge Impulse signal_t.get_data signature compatibility. */
    int (*ei_cb)(size_t, size_t, float *) = EI_Diag_SignalGetData;
    EI_Diag_BindSignalCtx(&ctx);
    float slice[EI_DIAG_AXES];
    check("bound SignalGetData reads oldest frame",
          ei_cb(0U, EI_DIAG_AXES, slice) == 0 && slice[0] == 100.0f && slice[6] == 1000.0f && slice[7] == 1200.0f);
    check("bound SignalGetData rejects out-of-bounds",
          ei_cb(68U, 8U, slice) != 0);

    /* Wrap-around chronological ordering test (O(1) circular window, zero memmove):
     * push 4 more samples (200..203) -> oldest frame must now be 104, newest 203. */
    mb.next_score.anomaly_score = 1.8f;
    for (int i = 0; i < 4; ++i) {
        EI_DiagSample s = make_sample(200 + i, 2000 + i);
        EI_Diag_PushSample(&ctx, &s);
    }
    EI_Diag_Poll(&ctx, mock_backend, &mb, &st);
    check("circular window oldest frame advances chronologically", mb.last_first_val == 104.0f);
    float full_win[8U * EI_DIAG_AXES];
    check("circular window spans wrap boundary intact",
          EI_Diag_GetSignalData(&ctx, 0U, 8U * EI_DIAG_AXES, full_win) == 0 &&
          full_win[0] == 104.0f && full_win[7U * EI_DIAG_AXES] == 203.0f);
    check("first anomaly does not trip level yet",
          st.consecutive_alerts == 1U && st.level == EI_DIAG_OK);

    /* Second consecutive anomalous window raises EI_DIAG_DERATE. */
    for (int i = 0; i < 4; ++i) {
        EI_DiagSample s = make_sample(300 + i, 3000 + i);
        EI_Diag_PushSample(&ctx, &s);
    }
    EI_Diag_Poll(&ctx, mock_backend, &mb, &st);
    check("second consecutive anomaly raises DERATE",
          st.consecutive_alerts == 2U && st.level == EI_DIAG_DERATE);

    /* Clean window resets alert state back to OK. */
    mb.next_score.anomaly_score = 0.1f;
    for (int i = 0; i < 4; ++i) {
        EI_DiagSample s = make_sample(400 + i, 4000 + i);
        EI_Diag_PushSample(&ctx, &s);
    }
    EI_Diag_Poll(&ctx, mock_backend, &mb, &st);
    check("nominal window clears DERATE", st.level == EI_DIAG_OK && st.consecutive_alerts == 0U);

    /* Backend NaN / error fails closed (valid = 0, backend_errors++). */
    mb.next_score.anomaly_score = 0.0f / 0.0f;
    for (int i = 0; i < 4; ++i) {
        EI_DiagSample s = make_sample(500 + i, 5000 + i);
        EI_Diag_PushSample(&ctx, &s);
    }
    check("NaN backend output fails closed",
          EI_Diag_Poll(&ctx, mock_backend, &mb, &st) == 0U &&
          st.valid == 0U && st.backend_errors == 1U);

    /* Bounded latency: pushing 16 samples (>= 2 strides) runs at most 1 inference per Poll. */
    EI_Diag_Init(&ctx, &cfg);
    mb.calls = 0U;
    mb.next_score.anomaly_score = 0.1f;
    for (int i = 0; i < 16; ++i) {
        EI_DiagSample s = make_sample(600 + i, 6000 + i);
        EI_Diag_PushSample(&ctx, &s);
    }
    EI_Diag_Poll(&ctx, mock_backend, &mb, &st);
    check("poll evaluates at most 1 window per call", mb.calls == 1U);

    /* Ring overrun increments dropped_samples without crashing. */
    EI_Diag_Init(&ctx, &cfg);
    uint32_t ok_pushes = 0U;
    for (uint32_t i = 0U; i < EI_DIAG_RING_CAP + 5U; ++i) {
        EI_DiagSample s = make_sample((int32_t)i, 0);
        ok_pushes += EI_Diag_PushSample(&ctx, &s);
    }
    check("ring accepts exactly RING_CAP samples", ok_pushes == EI_DIAG_RING_CAP);
    check("ring records 5 dropped samples", ctx.dropped == 5U);

    printf("EI diag: %d checks, %d failures\n", checks, failures);
    return failures != 0;
}
