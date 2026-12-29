#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "bldc_6step.h"
#include "cli.h"
#include "pwm.h"

/* ── Minimal host mocks for bldc_6step.c ────────────────────────────── */
volatile uint8_t g_clock_fail = 0u;

static int      mock_foc_running = 0;
static int      mock_vf_running = 0;
static int      mock_fault = 0;
static int      mock_cal_rc = 0;
static int      mock_adc_arm_rc = 0;
static int      mock_pwm_enable_rc = PWM_ENABLE_OK;
static uint8_t  mock_enc_err = 0u;
static uint16_t mock_enc_angle14 = 0u;

static int      mock_adc_admitted = 0;
static int      mock_adc_injected_stopped = 0;
static int      mock_pwm_disabled_count = 0;
static int16_t  mock_last_mu = 0, mock_last_mv = 0, mock_last_mw = 0;
static uint8_t  mock_last_mask = 0u;
static uint8_t  mock_exp_sector = 0u;

int  FOC_IsRunning(void) { return mock_foc_running; }
int  VFC_IsRunning(void) { return mock_vf_running; }
int  PROTECT_IsFault(void) { return mock_fault; }
int  ADC_CalibrateOffsets(void) { return mock_cal_rc; }
int  ADC_InjectedStart(void) { return mock_adc_arm_rc; }
void ADC_InjectedStop(void) { mock_adc_injected_stopped++; }
void ADC_SetControlAdmission(bool admitted) { mock_adc_admitted = admitted ? 1 : 0; }
void ADC_SetExpectedWindow(uint8_t sector, uint8_t window, bool valid)
{
    (void)window;
    (void)valid;
    mock_exp_sector = sector;
}
int  PWM_EnableDirect(void) { return mock_pwm_enable_rc; }
void PWM_Disable(void) { mock_pwm_disabled_count++; mock_last_mask = 0u; }
void PWM_SetPhaseOutputs(int16_t mu, int16_t mv, int16_t mw, uint8_t phase_mask)
{
    mock_last_mu = mu;
    mock_last_mv = mv;
    mock_last_mw = mw;
    mock_last_mask = phase_mask;
}
uint8_t  ENC_GetError(void) { return mock_enc_err; }
uint16_t ENC_GetAngle14(void) { return mock_enc_angle14; }

static void reset_mocks(void)
{
    g_clock_fail = 0u;
    mock_foc_running = 0;
    mock_vf_running = 0;
    mock_fault = 0;
    mock_cal_rc = 0;
    mock_adc_arm_rc = 0;
    mock_pwm_enable_rc = PWM_ENABLE_OK;
    mock_enc_err = 0u;
    mock_enc_angle14 = 1000u;
    mock_adc_admitted = 0;
    mock_adc_injected_stopped = 0;
    mock_pwm_disabled_count = 0;
    mock_last_mu = mock_last_mv = mock_last_mw = 0;
    mock_last_mask = 0u;
    mock_exp_sector = 0u;
    BLDC6_Init();
}

static void test_sector_patterns(void)
{
    const uint8_t exp_mask[6] = { 0x03u, 0x05u, 0x06u, 0x03u, 0x05u, 0x06u };
    uint8_t s;
    for (s = 0u; s < 6u; ++s) {
        int16_t mu = 0, mv = 0, mw = 0;
        uint8_t mask = 0u;
        int active = 0;
        BLDC6_GetSectorPattern(s, 3000, &mu, &mv, &mw, &mask);
        assert(mask == exp_mask[s]);
        assert(mu + mv + mw == 0);
        if (mask & 0x01u) { assert(mu == 3000 || mu == -3000); active++; } else assert(mu == 0);
        if (mask & 0x02u) { assert(mv == 3000 || mv == -3000); active++; } else assert(mv == 0);
        if (mask & 0x04u) { assert(mw == 3000 || mw == -3000); active++; } else assert(mw == 0);
        assert(active == 2);
    }
}

static void test_start_guards_and_rollback(void)
{
    reset_mocks();
    assert(BLDC6_StartOpenLoop(5, 0u) == BLDC6_START_INVALID_ARG);
    assert(BLDC6_StartOpenLoop(5, 200u) == BLDC6_START_INVALID_ARG); /* > 150 default cap */
    assert(BLDC6_StartOpenLoop(0, 50u) == BLDC6_START_INVALID_ARG);
    assert(BLDC6_StartOpenLoop(61, 50u) == BLDC6_START_INVALID_ARG);

    mock_foc_running = 1;
    assert(BLDC6_StartOpenLoop(5, 50u) == BLDC6_START_BUSY_OR_FAULT);
    mock_foc_running = 0;

    mock_fault = 1;
    assert(BLDC6_StartOpenLoop(5, 50u) == BLDC6_START_BUSY_OR_FAULT);
    mock_fault = 0;

    mock_enc_err = 1u;
    assert(BLDC6_StartEncoder(50u) == BLDC6_START_ENCODER_ERROR);
    mock_enc_err = 0u;

    mock_cal_rc = -2;
    assert(BLDC6_StartOpenLoop(5, 50u) == BLDC6_START_CAL_FAILED);
    assert(mock_adc_admitted == 0);
    mock_cal_rc = 0;

    mock_adc_arm_rc = -1;
    assert(BLDC6_StartOpenLoop(5, 50u) == BLDC6_START_ADC_ARM_FAILED);
    assert(mock_adc_admitted == 0);
    mock_adc_arm_rc = 0;

    mock_pwm_enable_rc = PWM_ENABLE_INTERLOCK_OPEN;
    assert(BLDC6_StartOpenLoop(5, 50u) == BLDC6_START_PWM_ENABLE_FAILED);
    assert(mock_adc_admitted == 0);
    assert(mock_adc_injected_stopped == 1);
    assert(!BLDC6_IsRunning());
}

static void test_open_loop_forward_and_reverse(void)
{
    AdcFrame frame;
    Bldc6Status st;
    uint32_t i;
    uint8_t seen_mask = 0u;

    memset(&frame, 0, sizeof(frame));
    frame.status = ADC_FRAME_VALID;

    reset_mocks();
    assert(BLDC6_StartOpenLoop(20, 80u) == BLDC6_START_OK);
    assert(BLDC6_IsRunning() == 1);
    assert(mock_adc_admitted == 1);
    assert(mock_last_mask == 0x03u);

    /* Run 1.2 s at 5 kHz -> frequency ramps 1 -> 13 Hz, covering multiple full cycles */
    for (i = 0u; i < 6000u; ++i) {
        BLDC6_RunFrame(&frame);
        BLDC6_GetStatus(&st);
        seen_mask |= (uint8_t)(1u << st.sector);
    }
    assert(seen_mask == 0x3Fu);
    assert(st.eff_duty_permille == 80u);
    assert(st.cur_fe_hz >= 12);

    BLDC6_Stop();
    assert(!BLDC6_IsRunning());
    assert(mock_adc_admitted == 0);
    assert(mock_pwm_disabled_count >= 1);

    /* Reverse direction must step 0 -> 5 */
    assert(BLDC6_SetDirection(-1) == 0);
    assert(BLDC6_StartOpenLoop(10, 50u) == BLDC6_START_OK);
    for (i = 0u; i < 200u; ++i) {
        BLDC6_RunFrame(&frame);
    }
    BLDC6_GetStatus(&st);
    assert(st.sector == 5u);
    BLDC6_Stop();
}

static void test_encoder_align_and_commutation(void)
{
    AdcFrame frame;
    Bldc6Status st;
    uint32_t i;
    uint8_t seen = 0u;

    memset(&frame, 0, sizeof(frame));
    frame.status = ADC_FRAME_VALID;

    reset_mocks();
    mock_enc_angle14 = 2000u;
    assert(BLDC6_StartEncoder(100u) == BLDC6_START_OK);

    /* During align: sector 0, duty clamped to BLDC6_ALIGN_DUTY_PERMILLE (30) */
    for (i = 0u; i < BLDC6_ALIGN_TICKS - 1u; ++i) {
        BLDC6_RunFrame(&frame);
        BLDC6_GetStatus(&st);
        assert(st.state == BLDC6_STATE_ALIGN);
        assert(st.sector == 0u);
        assert(st.eff_duty_permille <= BLDC6_ALIGN_DUTY_PERMILLE);
    }
    /* Final align tick captures enc_zero_angle14 and transitions to RUN */
    BLDC6_RunFrame(&frame);
    BLDC6_GetStatus(&st);
    assert(st.state == BLDC6_STATE_RUN);
    assert(st.enc_zero_angle14 == 2000u);

    /* First RUN tick at delta=0, dir=+1 -> sector 2 (+120 deg torque lead) */
    BLDC6_RunFrame(&frame);
    BLDC6_GetStatus(&st);
    assert(st.sector == 2u);

    /* Rotate rotor by 120 deg mech (= 1 full el. rev at p=3 -> 5461 counts) */
    for (i = 0u; i < 5462u; i += 200u) {
        mock_enc_angle14 = (uint16_t)((2000u + i) & 0x3FFFu);
        BLDC6_RunFrame(&frame);
        BLDC6_GetStatus(&st);
        seen |= (uint8_t)(1u << st.sector);
    }
    assert(seen == 0x3Fu);

    /* Encoder error mid-run -> fail-closed stop */
    mock_enc_err = 0x01u;
    BLDC6_RunFrame(&frame);
    BLDC6_GetStatus(&st);
    assert(!st.running);
    assert(st.fail_reason == BLDC6_FAIL_ENCODER);
}

static void test_current_limit_throttle_and_trip(void)
{
    AdcFrame frame;
    Bldc6Status st;
    uint32_t i;

    memset(&frame, 0, sizeof(frame));
    frame.status = ADC_FRAME_VALID;

    reset_mocks();
    assert(BLDC6_SetCurrentLimitMa(3000) == 0);
    assert(BLDC6_StartOpenLoop(10, 100u) == BLDC6_START_OK);

    /* Ramp duty up */
    for (i = 0u; i < 600u; ++i) BLDC6_RunFrame(&frame);
    BLDC6_GetStatus(&st);
    assert(st.eff_duty_permille == 100u);

    /* Brief over-limit on Ic throttles duty without tripping */
    frame.ic_ma = -3500;
    BLDC6_RunFrame(&frame);
    BLDC6_GetStatus(&st);
    assert(st.running == 1u);
    assert(st.eff_duty_permille == 90u);
    assert(st.i_peak_ma == 3500);

    /* Sustained over-limit on Ibus trips fail-closed */
    frame.ic_ma = 0;
    frame.ibus_ma = 4000;
    for (i = 0u; i < BLDC6_OVERLIMIT_TICKS; ++i) {
        BLDC6_RunFrame(&frame);
    }
    BLDC6_GetStatus(&st);
    assert(st.running == 0u);
    assert(st.fail_reason == BLDC6_FAIL_CURRENT_LIMIT);
}

static void test_admin_frames_do_not_advance_and_fault_reason_on_stop(void)
{
    AdcFrame frame;
    Bldc6Status st;
    uint32_t i;

    memset(&frame, 0, sizeof(frame));
    frame.status = ADC_FRAME_VALID;

    reset_mocks();
    assert(BLDC6_StartOpenLoop(5, 50u) == BLDC6_START_OK);
    BLDC6_GetStatus(&st);
    assert(st.cur_fe_hz == 1);

    /* Administrative frames must not advance the open-loop ramp/sector. */
    frame.status = ADC_FRAME_NOT_ARMED;
    for (i = 0u; i < 600u; ++i) BLDC6_RunFrame(&frame);
    BLDC6_GetStatus(&st);
    assert(st.cur_fe_hz == 1);
    assert(st.running == 1u);
    frame.status = ADC_FRAME_SERVICE_BUSY;
    BLDC6_RunFrame(&frame);
    assert(BLDC6_IsRunning() == 1);

    BLDC6_Stop();
    assert(!BLDC6_IsRunning());

    /* Stop under an active PROTECT fault reports FAIL_FAULT, not FAIL_NONE. */
    mock_fault = 1;
    BLDC6_Stop();
    BLDC6_GetStatus(&st);
    assert(st.running == 0u);
    assert(st.fail_reason == BLDC6_FAIL_FAULT);
    mock_fault = 0;
}

int main(void)
{
    test_sector_patterns();
    test_start_guards_and_rollback();
    test_open_loop_forward_and_reverse();
    test_encoder_align_and_commutation();
    test_current_limit_throttle_and_trip();
    test_admin_frames_do_not_advance_and_fault_reason_on_stop();
    printf("bldc_6step_test: ALL PASS\n");
    return 0;
}
