#include "bldc_6step.h"
#include "adc.h"
#include "encoder.h"
#include "foc.h"
#include "protect.h"
#include "pwm.h"
#include "vf_control.h"

extern volatile uint8_t g_clock_fail;

static volatile uint8_t  g_running = 0u;
static volatile uint8_t  g_mode = (uint8_t)BLDC6_MODE_OPEN_LOOP;
static volatile uint8_t  g_state = (uint8_t)BLDC6_STATE_STOPPED;
static volatile uint8_t  g_sector = 0u;
static volatile uint8_t  g_phase_mask = 0u;
static volatile uint8_t  g_pole_pairs = BLDC6_DEFAULT_POLE_PAIRS;
static volatile int8_t   g_direction = 1;
static volatile uint8_t  g_fail_reason = (uint8_t)BLDC6_FAIL_NONE;

static volatile uint16_t g_max_duty_permille = BLDC6_DEFAULT_MAX_DUTY_PERMILLE;
static volatile uint16_t g_target_duty_permille = 0u;
static volatile uint16_t g_eff_duty_permille = 0u;
static volatile uint16_t g_enc_zero_angle14 = 0u;

static volatile int32_t  g_target_fe_hz = 5;
static volatile int32_t  g_cur_fe_mhz = 1000;
static volatile int32_t  g_i_limit_ma = BLDC6_DEFAULT_ILIMIT_MA;
static volatile int32_t  g_i_peak_ma = 0;

static volatile uint32_t g_phase_q32 = 0u;
static volatile uint32_t g_align_ticks = 0u;
static volatile uint32_t g_overlimit_ticks = 0u;
static volatile uint32_t g_ramp_div = 0u;

static int32_t abs_i32(int32_t v)
{
    return (v < 0) ? -v : v;
}

static int16_t permille_to_mod(uint16_t permille)
{
    uint32_t mod = ((uint32_t)permille * 32767u + 500u) / 1000u;
    if (mod > 32767u) mod = 32767u;
    return (int16_t)mod;
}

void BLDC6_GetSectorPattern(uint8_t sector, int16_t mod,
                            int16_t *mu, int16_t *mv, int16_t *mw,
                            uint8_t *phase_mask)
{
    int16_t u = 0, v = 0, w = 0;
    uint8_t mask = 0u;

    if (mod < 0) mod = (int16_t)(-mod);
    switch (sector % 6u) {
        case 0u: u =  mod; v = (int16_t)(-mod); w = 0;                mask = 0x03u; break;
        case 1u: u =  mod; v = 0;               w = (int16_t)(-mod);  mask = 0x05u; break;
        case 2u: u = 0;    v =  mod;            w = (int16_t)(-mod);  mask = 0x06u; break;
        case 3u: u = (int16_t)(-mod); v =  mod; w = 0;                mask = 0x03u; break;
        case 4u: u = (int16_t)(-mod); v = 0;    w =  mod;             mask = 0x05u; break;
        default: u = 0;    v = (int16_t)(-mod); w =  mod;             mask = 0x06u; break;
    }

    if (mu != 0) *mu = u;
    if (mv != 0) *mv = v;
    if (mw != 0) *mw = w;
    if (phase_mask != 0) *phase_mask = mask;
}

static void apply_sector(uint8_t sector, uint16_t duty_permille)
{
    int16_t mu = 0, mv = 0, mw = 0;
    uint8_t mask = 0u;
    const int16_t mod = permille_to_mod(duty_permille);

    sector %= 6u;
    BLDC6_GetSectorPattern(sector, mod, &mu, &mv, &mw, &mask);
    g_sector = sector;
    g_phase_mask = mask;
    ADC_SetExpectedWindow(sector, 0u, true);
    PWM_SetPhaseOutputs(mu, mv, mw, mask);
}

static void stop_with_reason(Bldc6FailReason reason)
{
    g_running = 0u;
    g_state = (uint8_t)BLDC6_STATE_STOPPED;
    g_eff_duty_permille = 0u;
    g_phase_mask = 0u;
    g_fail_reason = (uint8_t)reason;
    ADC_SetControlAdmission(false);
    PWM_Disable();
}

void BLDC6_Init(void)
{
    g_running = 0u;
    g_mode = (uint8_t)BLDC6_MODE_OPEN_LOOP;
    g_state = (uint8_t)BLDC6_STATE_STOPPED;
    g_sector = 0u;
    g_phase_mask = 0u;
    g_pole_pairs = BLDC6_DEFAULT_POLE_PAIRS;
    g_direction = 1;
    g_fail_reason = (uint8_t)BLDC6_FAIL_NONE;
    g_max_duty_permille = BLDC6_DEFAULT_MAX_DUTY_PERMILLE;
    g_target_duty_permille = 0u;
    g_eff_duty_permille = 0u;
    g_enc_zero_angle14 = 0u;
    g_target_fe_hz = 5;
    g_cur_fe_mhz = 1000;
    g_i_limit_ma = BLDC6_DEFAULT_ILIMIT_MA;
    g_i_peak_ma = 0;
    g_phase_q32 = 0u;
    g_align_ticks = 0u;
    g_overlimit_ticks = 0u;
    g_ramp_div = 0u;
}

static int start_common(Bldc6Mode mode, int32_t fe_hz, uint16_t duty_permille)
{
    int rc;

    if (duty_permille == 0u || duty_permille > g_max_duty_permille) {
        return BLDC6_START_INVALID_ARG;
    }
    if (mode == BLDC6_MODE_OPEN_LOOP &&
        (fe_hz < BLDC6_MIN_FE_HZ || fe_hz > BLDC6_MAX_FE_HZ)) {
        return BLDC6_START_INVALID_ARG;
    }
    if (g_running != 0u || FOC_IsRunning() || VFC_IsRunning() ||
        PROTECT_IsFault() || g_clock_fail != 0u) {
        return BLDC6_START_BUSY_OR_FAULT;
    }
    if (mode == BLDC6_MODE_ENCODER && ENC_GetError() != 0u) {
        return BLDC6_START_ENCODER_ERROR;
    }

    if (ADC_CalibrateOffsets() != 0) {
        return BLDC6_START_CAL_FAILED;
    }

    ADC_SetExpectedWindow(0u, 0u, true);
    ADC_SetControlAdmission(true);

    if (ADC_InjectedStart() != 0) {
        ADC_SetControlAdmission(false);
        return BLDC6_START_ADC_ARM_FAILED;
    }

    rc = PWM_EnableDirect();
    if (rc != PWM_ENABLE_OK) {
        ADC_InjectedStop();
        ADC_SetControlAdmission(false);
        return BLDC6_START_PWM_ENABLE_FAILED;
    }

    g_mode = (uint8_t)mode;
    g_fail_reason = (uint8_t)BLDC6_FAIL_NONE;
    g_target_duty_permille = duty_permille;
    g_overlimit_ticks = 0u;
    g_ramp_div = 0u;
    g_i_peak_ma = 0;
    g_phase_q32 = 0u;
    g_align_ticks = 0u;

    if (mode == BLDC6_MODE_ENCODER) {
        uint16_t align_duty = (duty_permille < BLDC6_ALIGN_DUTY_PERMILLE)
                                  ? duty_permille
                                  : BLDC6_ALIGN_DUTY_PERMILLE;
        g_state = (uint8_t)BLDC6_STATE_ALIGN;
        g_eff_duty_permille = align_duty;
        g_cur_fe_mhz = 0;
        g_running = 1u;
        apply_sector(0u, align_duty);
    } else {
        uint16_t start_duty = (duty_permille < 10u) ? duty_permille : 10u;
        g_state = (uint8_t)BLDC6_STATE_RUN;
        g_target_fe_hz = fe_hz;
        g_cur_fe_mhz = BLDC6_MIN_FE_HZ * 1000;
        g_eff_duty_permille = start_duty;
        g_running = 1u;
        apply_sector(0u, start_duty);
    }
    return BLDC6_START_OK;
}

int BLDC6_StartOpenLoop(int32_t fe_hz, uint16_t duty_permille)
{
    return start_common(BLDC6_MODE_OPEN_LOOP, fe_hz, duty_permille);
}

int BLDC6_StartEncoder(uint16_t duty_permille)
{
    return start_common(BLDC6_MODE_ENCODER, 0, duty_permille);
}

void BLDC6_Stop(void)
{
    stop_with_reason(PROTECT_IsFault() ? BLDC6_FAIL_FAULT
                                       : (Bldc6FailReason)g_fail_reason);
}

int BLDC6_IsRunning(void)
{
    return (g_running != 0u) ? 1 : 0;
}

void BLDC6_RunFrame(const AdcFrame *frame)
{
    int32_t ipk;
    uint16_t goal_duty;
    uint8_t next_sector;

    if (g_running == 0u || frame == 0) {
        return;
    }
    if (frame->status != ADC_FRAME_VALID) {
        /* Administrative/service frames (NOT_ARMED, SERVICE_BUSY, ...) are
         * not measured phase currents: do not advance commutation on them. */
        return;
    }
    if (PROTECT_IsFault()) {
        stop_with_reason(BLDC6_FAIL_FAULT);
        return;
    }

    ipk = abs_i32(frame->ia_ma);
    if (abs_i32(frame->ib_ma) > ipk) ipk = abs_i32(frame->ib_ma);
    if (abs_i32(frame->ic_ma) > ipk) ipk = abs_i32(frame->ic_ma);
    if (abs_i32(frame->ibus_ma) > ipk) ipk = abs_i32(frame->ibus_ma);
    g_i_peak_ma = ipk;

    goal_duty = g_target_duty_permille;
    if (g_mode == (uint8_t)BLDC6_MODE_ENCODER &&
        g_state == (uint8_t)BLDC6_STATE_ALIGN &&
        goal_duty > BLDC6_ALIGN_DUTY_PERMILLE) {
        goal_duty = BLDC6_ALIGN_DUTY_PERMILLE;
    }

    if (ipk > g_i_limit_ma) {
        g_overlimit_ticks++;
        if (g_overlimit_ticks >= BLDC6_OVERLIMIT_TICKS) {
            stop_with_reason(BLDC6_FAIL_CURRENT_LIMIT);
            return;
        }
        if (g_eff_duty_permille > 10u) {
            g_eff_duty_permille = (uint16_t)(g_eff_duty_permille - 10u);
        } else {
            g_eff_duty_permille = 0u;
        }
    } else {
        g_overlimit_ticks = 0u;
        g_ramp_div++;
        if (g_ramp_div >= 5u) {
            g_ramp_div = 0u;
            if (g_eff_duty_permille < goal_duty) {
                g_eff_duty_permille++;
            } else if (g_eff_duty_permille > goal_duty) {
                g_eff_duty_permille--;
            }
        }
    }

    if (g_mode == (uint8_t)BLDC6_MODE_OPEN_LOOP) {
        const int32_t target_mhz = g_target_fe_hz * 1000;
        uint32_t delta_q32;

        /* 10 Hz/s ramp -> 2 mHz per 5 kHz PWM frame */
        if (g_cur_fe_mhz < target_mhz) {
            g_cur_fe_mhz += 2;
            if (g_cur_fe_mhz > target_mhz) g_cur_fe_mhz = target_mhz;
        } else if (g_cur_fe_mhz > target_mhz) {
            g_cur_fe_mhz -= 2;
            if (g_cur_fe_mhz < target_mhz) g_cur_fe_mhz = target_mhz;
        }

        delta_q32 = (uint32_t)(((uint64_t)(uint32_t)g_cur_fe_mhz << 32) /
                               ((uint64_t)BLDC6_PWM_FREQ_HZ * 1000ULL));
        if (g_direction >= 0) {
            g_phase_q32 += delta_q32;
        } else {
            g_phase_q32 -= delta_q32;
        }
        next_sector = (uint8_t)(((uint64_t)g_phase_q32 * 6ULL) >> 32);
    } else {
        if (ENC_GetError() != 0u) {
            stop_with_reason(BLDC6_FAIL_ENCODER);
            return;
        }
        if (g_state == (uint8_t)BLDC6_STATE_ALIGN) {
            g_align_ticks++;
            if (g_align_ticks >= BLDC6_ALIGN_TICKS) {
                g_enc_zero_angle14 = (uint16_t)(ENC_GetAngle14() & 0x3FFFu);
                g_state = (uint8_t)BLDC6_STATE_RUN;
            }
            next_sector = 0u;
        } else {
            /* Sector 0 aligns rotor d-axis at 30 deg el. (1365 / 16384).
             * Add +90 deg (4096) for forward or -90 deg (12287) for reverse
             * so stator flux leads/lags rotor by 60..120 deg (avg 90 deg). */
            const uint16_t raw14 = (uint16_t)(ENC_GetAngle14() & 0x3FFFu);
            const uint16_t delta14 = (uint16_t)((raw14 - g_enc_zero_angle14) & 0x3FFFu);
            const uint16_t theta_r = (uint16_t)((1366u + (uint32_t)delta14 * g_pole_pairs) & 0x3FFFu);
            const uint16_t lead = (g_direction >= 0) ? 4096u : 12286u;
            const uint16_t theta_s = (uint16_t)((theta_r + lead) & 0x3FFFu);
            next_sector = (uint8_t)(((uint32_t)theta_s * 6u) >> 14);
        }
    }

    apply_sector(next_sector, g_eff_duty_permille);
}

int BLDC6_SetDutyPermille(uint16_t duty_permille)
{
    if (duty_permille > g_max_duty_permille) {
        return -1;
    }
    g_target_duty_permille = duty_permille;
    return 0;
}

int BLDC6_SetOpenLoopFeHz(int32_t fe_hz)
{
    if (fe_hz < BLDC6_MIN_FE_HZ || fe_hz > BLDC6_MAX_FE_HZ) {
        return -1;
    }
    g_target_fe_hz = fe_hz;
    return 0;
}

int BLDC6_SetCurrentLimitMa(int32_t limit_ma)
{
    if (limit_ma < BLDC6_MIN_ILIMIT_MA || limit_ma > BLDC6_MAX_ILIMIT_MA) {
        return -1;
    }
    g_i_limit_ma = limit_ma;
    return 0;
}

int BLDC6_SetMaxDutyPermille(uint16_t max_duty_permille)
{
    if (g_running != 0u || max_duty_permille == 0u ||
        max_duty_permille > BLDC6_ABS_MAX_DUTY_PERMILLE) {
        return -1;
    }
    g_max_duty_permille = max_duty_permille;
    return 0;
}

int BLDC6_SetDirection(int8_t dir)
{
    if (g_running != 0u || (dir != 1 && dir != -1)) {
        return -1;
    }
    g_direction = dir;
    return 0;
}

int BLDC6_SetPolePairs(uint8_t pp)
{
    if (g_running != 0u || pp < 1u || pp > 24u) {
        return -1;
    }
    g_pole_pairs = pp;
    return 0;
}

void BLDC6_GetStatus(Bldc6Status *out)
{
    if (out == 0) return;
    out->running = g_running;
    out->mode = g_mode;
    out->state = g_state;
    out->sector = g_sector;
    out->phase_mask = g_phase_mask;
    out->pole_pairs = g_pole_pairs;
    out->direction = g_direction;
    out->fail_reason = g_fail_reason;
    out->target_duty_permille = g_target_duty_permille;
    out->eff_duty_permille = g_eff_duty_permille;
    out->enc_zero_angle14 = g_enc_zero_angle14;
    out->target_fe_hz = g_target_fe_hz;
    out->cur_fe_hz = g_cur_fe_mhz / 1000;
    out->i_limit_ma = g_i_limit_ma;
    out->i_peak_ma = g_i_peak_ma;
}
