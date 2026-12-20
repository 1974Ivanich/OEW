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
} MockBackend;

static int mock_backend(const float *features, size_t count,
                        EI_DiagRawScore *out, void *user_ctx)
{
    MockBackend *m = (MockBackend *)user_ctx;
    m->calls++;
    m->last_feature_count = count;
    m->last_first_val = (count > 0U) ? features[0] : 0.0f;
    *out = m->next_score;
    return m->next_rc;
}

static EI_DiagSample make_sample(int32_t i1)
{
    EI_DiagSample s = {
        .i1_ma = i1,
        .i2_ma = -i1,
        .ires_ma = 5,
        .id_ma = 100,
        .iq_ma = 250,
        .vbus_mv = 24000,
        .vd_q15 = 1200,
        .vq_q15 = 3400
    };
    return s;
}

int main(void)
{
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
        EI_DiagSample s = make_sample(100 + i);
        check("push sample ok", EI_Diag_PushSample(&ctx, &s) == 1U);
    }
    check("poll before full window does not run backend",
          EI_Diag_Poll(&ctx, mock_backend, &mb, &st) == 0U && mb.calls == 0U);

    /* 8th sample completes first window. */
    EI_DiagSample s8 = make_sample(107);
    EI_Diag_PushSample(&ctx, &s8);
    check("poll on full window runs backend once",
          EI_Diag_Poll(&ctx, mock_backend, &mb, &st) == 1U && mb.calls == 1U);
    check("feature count equals window_len * 8", mb.last_feature_count == 64U);
    check("nominal window stays OK", st.valid == 1U && st.level == EI_DIAG_OK);

    /* Signal data helper matches Edge Impulse get_data contract. */
    float slice[EI_DIAG_AXES];
    check("get_signal_data valid slice",
          EI_Diag_GetSignalData(&ctx, 0U, EI_DIAG_AXES, slice) == 0 && slice[0] == 100.0f);
    check("get_signal_data rejects out-of-bounds",
          EI_Diag_GetSignalData(&ctx, 60U, 8U, slice) != 0);

    /* Hysteresis: single high-anomaly window does not yet raise level (consec_required = 2). */
    mb.next_score.anomaly_score = 1.8f;
    for (int i = 0; i < 4; ++i) {
        EI_DiagSample s = make_sample(200 + i);
        EI_Diag_PushSample(&ctx, &s);
    }
    EI_Diag_Poll(&ctx, mock_backend, &mb, &st);
    check("first anomaly does not trip level yet",
          st.consecutive_alerts == 1U && st.level == EI_DIAG_OK);

    /* Second consecutive anomalous window raises EI_DIAG_DERATE. */
    for (int i = 0; i < 4; ++i) {
        EI_DiagSample s = make_sample(300 + i);
        EI_Diag_PushSample(&ctx, &s);
    }
    EI_Diag_Poll(&ctx, mock_backend, &mb, &st);
    check("second consecutive anomaly raises DERATE",
          st.consecutive_alerts == 2U && st.level == EI_DIAG_DERATE);

    /* Clean window resets alert state back to OK. */
    mb.next_score.anomaly_score = 0.1f;
    for (int i = 0; i < 4; ++i) {
        EI_DiagSample s = make_sample(400 + i);
        EI_Diag_PushSample(&ctx, &s);
    }
    EI_Diag_Poll(&ctx, mock_backend, &mb, &st);
    check("nominal window clears DERATE", st.level == EI_DIAG_OK && st.consecutive_alerts == 0U);

    /* Backend NaN / error fails closed (valid = 0, backend_errors++). */
    mb.next_score.anomaly_score = 0.0f / 0.0f;
    for (int i = 0; i < 4; ++i) {
        EI_DiagSample s = make_sample(500 + i);
        EI_Diag_PushSample(&ctx, &s);
    }
    check("NaN backend output fails closed",
          EI_Diag_Poll(&ctx, mock_backend, &mb, &st) == 0U &&
          st.valid == 0U && st.backend_errors == 1U);

    /* Ring overrun increments dropped_samples without crashing. */
    EI_Diag_Init(&ctx, &cfg);
    uint32_t ok_pushes = 0U;
    for (uint32_t i = 0U; i < EI_DIAG_RING_CAP + 5U; ++i) {
        EI_DiagSample s = make_sample((int32_t)i);
        ok_pushes += EI_Diag_PushSample(&ctx, &s);
    }
    check("ring accepts exactly RING_CAP samples", ok_pushes == EI_DIAG_RING_CAP);
    check("ring records 5 dropped samples", ctx.dropped == 5U);

    printf("EI diag: %d checks, %d failures\n", checks, failures);
    return failures != 0;
}
