#ifndef BLDC_6STEP_H
#define BLDC_6STEP_H

#include <stdint.h>
#include "adc.h"

/* 6-step (trapezoidal) BLDC commutation module for OEW-6T (TIM1 + TIM8).
 * Each phase is driven by its own H-bridge (TIM1_CHx vs TIM8_CHx); the
 * inactive phase in each 60-deg sector is placed in true Hi-Z (CCxE=CCxNE=0).
 * Uses direct 4-channel INA240A1 current feedback (Ia/Ib/Ic/Ibus) and the
 * central fail-closed PROTECT + hardware break interlock. */

#define BLDC6_PWM_FREQ_HZ               5000u  /* matches FOC_PWM_FREQ in src/pwm.c */
#define BLDC6_DEFAULT_POLE_PAIRS        3u
#define BLDC6_DEFAULT_MAX_DUTY_PERMILLE 150u   /* 15.0% safe default for 25 mOhm BM1109 */
#define BLDC6_ABS_MAX_DUTY_PERMILLE     500u   /* 50.0% absolute hard ceiling */
#define BLDC6_ALIGN_DUTY_PERMILLE       30u    /* 3.0% gentle d-axis alignment */
#define BLDC6_ALIGN_TICKS               1500u  /* 300 ms at 5 kHz PWM */
#define BLDC6_DEFAULT_ILIMIT_MA         5000   /* 5.0 A soft current limit */
#define BLDC6_MIN_ILIMIT_MA             500
#define BLDC6_MAX_ILIMIT_MA             20000
#define BLDC6_MIN_FE_HZ                 1
#define BLDC6_MAX_FE_HZ                 60     /* 60 Hz el. = 1200 rpm at p=3 */
#define BLDC6_OVERLIMIT_TICKS           50u    /* 10 ms sustained over-limit -> stop */

#define BLDC6_START_OK                  0
#define BLDC6_START_INVALID_ARG        -1
#define BLDC6_START_BUSY_OR_FAULT      -2
#define BLDC6_START_CAL_FAILED         -3
#define BLDC6_START_ADC_ARM_FAILED     -4
#define BLDC6_START_PWM_ENABLE_FAILED  -5
#define BLDC6_START_ENCODER_ERROR      -6

typedef enum {
    BLDC6_MODE_OPEN_LOOP = 0,
    BLDC6_MODE_ENCODER   = 1
} Bldc6Mode;

typedef enum {
    BLDC6_STATE_STOPPED = 0,
    BLDC6_STATE_ALIGN   = 1,
    BLDC6_STATE_RUN     = 2
} Bldc6State;

typedef enum {
    BLDC6_FAIL_NONE = 0,
    BLDC6_FAIL_CURRENT_LIMIT,
    BLDC6_FAIL_ENCODER,
    BLDC6_FAIL_FAULT
} Bldc6FailReason;

typedef struct {
    uint8_t  running;
    uint8_t  mode;
    uint8_t  state;
    uint8_t  sector;
    uint8_t  phase_mask;
    uint8_t  pole_pairs;
    int8_t   direction;
    uint8_t  fail_reason;
    uint16_t target_duty_permille;
    uint16_t eff_duty_permille;
    uint16_t enc_zero_angle14;
    int32_t  target_fe_hz;
    int32_t  cur_fe_hz;
    int32_t  i_limit_ma;
    int32_t  i_peak_ma;
} Bldc6Status;

void BLDC6_Init(void);
void BLDC6_GetSectorPattern(uint8_t sector, int16_t mod,
                            int16_t *mu, int16_t *mv, int16_t *mw,
                            uint8_t *phase_mask);

int  BLDC6_StartOpenLoop(int32_t fe_hz, uint16_t duty_permille);
int  BLDC6_StartEncoder(uint16_t duty_permille);
void BLDC6_Stop(void);
void BLDC6_RunFrame(const AdcFrame *frame);
int  BLDC6_IsRunning(void);

int  BLDC6_SetDutyPermille(uint16_t duty_permille);
int  BLDC6_SetOpenLoopFeHz(int32_t fe_hz);
int  BLDC6_SetCurrentLimitMa(int32_t limit_ma);
int  BLDC6_SetMaxDutyPermille(uint16_t max_duty_permille);
int  BLDC6_SetDirection(int8_t dir);
int  BLDC6_SetPolePairs(uint8_t pp);
void BLDC6_GetStatus(Bldc6Status *out);

#endif /* BLDC_6STEP_H */
