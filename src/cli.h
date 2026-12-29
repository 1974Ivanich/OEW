#ifndef OEW_CLI_H
#define OEW_CLI_H

#include <stddef.h>
#include <stdint.h>

#include "break_diagnostics.h"

#ifndef OEW_BENCH_APERTURE
#define OEW_BENCH_APERTURE 0
#endif

#define CLI_EXIT_LOOP (-2)
/* Compact online-logging default: 25 Hz leaves deterministic UART budget
 * for @VF, commands and terminal fault/status lines at 115200 8N1. */
#define CLI_VFLOG_DEFAULT_PERIOD_MS 40u

typedef enum {
    CLI_AT_IROT, CLI_AT_INERTIA, CLI_AT_CH, CLI_AT_CHU, CLI_AT_CHV, CLI_AT_CHW,
    CLI_AT_IV, CLI_AT_PAIRS, CLI_AT_OEW, CLI_AT_RR, CLI_AT_NOLOAD, CLI_AT_SCOPE,
    CLI_AT_LSPOS, CLI_AT_IDLE, CLI_AT_TR
} CLI_AutotuneKind;

typedef struct {
    uint32_t ia, ib, ic, ibus, vbus;
} CLI_AdcRaw;
typedef struct {
    uint32_t offset_ia, offset_ib, offset_ic, offset_ibus;
    uint32_t offset_vbus, vbus_valid;
} CLI_AdcOffsets;
typedef struct {
    uint32_t samples;
    uint32_t raw_avg;    /* среднее за окно */
    uint16_t raw_min;
    uint16_t raw_max;
    uint32_t dt_ms;
    int32_t  vbus_mv;
} CLI_CiWindow;
typedef struct {
    uint32_t cr1, ccer, bdtr, cnt;
} CLI_PwmStatus;
typedef struct {
    uint32_t psc, arr, bdtr, cr1, cr2, ccer;
} CLI_PwmDump;
typedef struct {
    uint16_t angle;
    int32_t speed;
    uint32_t period, pulse;
    uint8_t error;
    uint32_t bad;      /* счётчик плохих кадров/таймаутов (монотонный, для измерения наводки) */
} CLI_EncoderStatus;
typedef struct {
    int32_t target, measured, fe, slip, vmag, boost, rated;
} CLI_VfStatus;
typedef struct {
    uint8_t  running, mode, state, sector, phase_mask, fail_reason;
    int8_t   direction;
    uint16_t target_duty_permille, eff_duty_permille;
    int32_t  target_fe_hz, cur_fe_hz, i_limit_ma, i_peak_ma;
} CLI_Bldc6Status;
typedef struct {
    int32_t rs, ls, rr, lm, tr, ke, pairs, inertia;
    uint32_t measured_mask;
} CLI_MotorParams;

typedef struct {
    void (*send)(const char *text);
    void (*send_telem)(const char *fmt, ...);
    void (*send_dbg)(const char *text);
    void (*send_dbg_fmt)(const char *fmt, ...);
    void (*print_help)(void);
    void (*swo_test)(uint32_t tick);
    uint32_t (*tick_ms)(void);

    int (*adc_start)(void);
    void (*adc_raw)(CLI_AdcRaw *out);
    void (*adc_offsets)(CLI_AdcOffsets *out);
    int (*adc_calibrate_256)(void);
    int (*adc_calibrate)(void);
    /* Калибровка аддитивного смещения VBUS при 0 В (команда cv). */
    int (*adc_calibrate_vbus)(void);
    /* Окно сбора калибровочных данных шунта (команда ci): только агрегация,
     * коэффициенты считаются offline; rc 0 = OK, -1 = ADC занят/не тот канал. */
    int (*adc_ci_window)(uint32_t adc_channel, CLI_CiWindow *out);
    void (*adc_irq_disable)(void);
    void (*adc_irq_enable)(void);
    /* dumpa payload: ADC2 SQR1/CFGR/SMPR1/JSQR/DIFSEL/CR/ISR/DR/JDR1..4,
     * followed by ADC1 CR and ISR for dual injected master diagnostics. */
    void (*adc_diag)(uint32_t out[14]);

    void (*adc_counts)(uint32_t out[4]);

    /* UART-здоровье для стенда: out[0]=dropped, out[1]=truncated (пакеты,
     * отброшенные целиком из-за длины/ошибки форматирования). Печатается в
     * `sysinfo`, чтобы оператор и campaign-инструмент видели потери evidence
     * на самой шине, а не догадывались по пропавшим строкам. */
    void (*uart_health)(uint32_t out[2]);

    uint32_t (*pwm_is_enabled)(void);
    void (*pwm_status)(CLI_PwmStatus *out);
    void (*pwm_set_debug)(uint16_t arr, uint16_t duty, uint32_t deadtime, uint8_t mask);
    void (*pwm_dump)(CLI_PwmDump *out);
    void (*pwm_dump8)(CLI_PwmDump *out);
    void (*pwm_full_dump)(uint32_t out[22]);
    void (*pwm_sysinfo)(uint32_t out[4]);
    void (*dbg_regs)(uint32_t out[13]);  /* ADC1/2 CR, TIM1 CR1/CR2, NVIC ISER0/1, TIM2 CCR1/CCR2/CCMR1/CCER/SMCR/CNT */
    int (*pwm_set_deadtime)(uint32_t ns);
    uint32_t (*pwm_deadtime_reg)(void);
#if OEW_BENCH_APERTURE
    int (*pwm_bench_start)(uint16_t arr, uint16_t ccr_u,
                           uint16_t ccr_v, uint16_t ccr_w);
    int (*pwm_bench_set_vector)(uint16_t ccr_u, uint16_t ccr_v,
                                uint16_t ccr_w);
    void (*pwm_bench_stop)(void);
#endif


    /* Align-check (команда al,
     * docs/TZ_ALIGN_CHECK_AND_TWO_GATE_FIRST_START_PC3.md): report-only
     * апертура — один статический дифференциальный вектор на
     * неподвижном роторе, оператор читает @ADC. Может отсутствовать у
     * интеграторов — команда `al` тогда отвечает "al unsupported". */
    int (*pwm_align_start)(uint16_t arr);
    int (*pwm_align_set_vector)(uint16_t tim1_ccr[3], uint16_t tim8_ccr[3]);
    void (*pwm_align_stop)(void);

    int (*foc_start)(void);
    void (*foc_stop)(void);
    int (*foc_is_running)(void);
    void (*foc_set_speed)(int32_t rpm);
    int32_t (*foc_get_speed)(void);
    void (*foc_set_current)(int32_t id, int32_t iq);
    int (*foc_set_pole_pairs)(int32_t pairs);
    int (*foc_set_vdc_mv)(int32_t mv);
    int (*foc_set_base_speed)(int32_t rpm);
    int (*foc_set_params)(int32_t rs, int32_t ls, int32_t vbus);
    void (*foc_get_params)(int32_t *rs, int32_t *ls, int32_t *kp, int32_t *ki);
    int32_t (*foc_sigma_l)(void);
    int (*foc_set_pi)(int32_t kp, int32_t ki);
    int (*foc_params_applied)(void);
    int32_t (*foc_vbus_mv)(void);

    int (*fault_is_active)(void);
    int (*fault_reason)(void);
    int (*fault_request_clear)(void);
    void (*em_stop_state)(uint8_t *em_stop1, uint8_t *em_stop2);
    bool (*breakdiag_get)(BreakDiagnostics *out);
    bool (*breakdiag_reset)(void);

    int (*vf_start)(int32_t rpm);
    void (*vf_stop)(void);
    int (*vf_is_running)(void);
    void (*vf_status)(CLI_VfStatus *out);
    void (*vf_set_params)(int32_t boost, int32_t rated);
    void (*trig_high)(void);
    void (*trig_low)(void);

    void (*encoder_status)(CLI_EncoderStatus *out);

    int8_t (*autotune_run)(CLI_AutotuneKind kind);
    void (*autotune_abort_set)(uint8_t value);
    void (*autotune_print_curve)(void);
    void (*autotune_print_params)(void);
    void (*autotune_print_stats)(void);
    void (*autotune_calc_pi)(int32_t hz);
    int (*autotune_last_pi)(int32_t *kp, int32_t *ki, int32_t *bw);

    void (*motor_get)(CLI_MotorParams *out);
    void (*motor_set)(const CLI_MotorParams *in);

    /* Commissioning-only operations return nonzero if they formatted output. */
    int (*mapcap_command)(const char *line);

    /* Optional 6-step BLDC control hooks (zero = unsupported). */
    int  (*bldc6_start_ol)(int32_t fe_hz, uint16_t duty_permille);
    int  (*bldc6_start_enc)(uint16_t duty_permille);
    void (*bldc6_stop)(void);
    int  (*bldc6_is_running)(void);
    int  (*bldc6_set_duty)(uint16_t duty_permille);
    int  (*bldc6_set_fe)(int32_t fe_hz);
    int  (*bldc6_set_ilim)(int32_t limit_ma);
    int  (*bldc6_set_dir)(int8_t dir);
    void (*bldc6_status)(CLI_Bldc6Status *out);
} CLI_Ops;

typedef struct {
    int32_t motor_rs;
    int32_t motor_ls;
    int32_t motor_vbus;
    uint8_t params_valid;
    uint32_t adc_stream_period_ms;
    uint32_t adc_stream_last_ms;
    uint32_t vflog_period_ms;
    uint32_t vflog_last_ms;
    char run_id[24];             /* M-OPT-0 operator run identifier, e.g. M0-R1 */
} CLI_State;

int CLI_ProcessLine(const char *line, const CLI_Ops *ops, CLI_State *state);

#endif
