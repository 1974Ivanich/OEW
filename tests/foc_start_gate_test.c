#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "current_map_selector.h"
#include "autotune_math.h"   /* AT_MATH_SANE_* — фактические границы Rs/Ls */
#include "autotune.h"        /* g_motor_params, AT_VALID_TR / AT_VALID_TR_MANUAL */
#include "foc_slip_policy.h" /* FOC_SLIP_POLICY_MIN_TR_US — порог годности Tr */
#include "foc_run_policy.h"  /* FOC_RUN_POLICY_REVERSAL_ZERO_RPM — «ротор вращается» */
#include "foc.h"
#include "pwm.h"
#include "stm32g474xx.h"

TIM_TypeDef host_tim1;
TIM_TypeDef host_tim8;
GPIO_TypeDef host_gpioa;
GPIO_TypeDef host_gpiob;
GPIO_TypeDef host_gpioc;
GPIO_TypeDef host_gpiod;
RCC_TypeDef host_rcc;
uint32_t SystemCoreClock = 170000000u;
uint32_t host_primask;
void HostIrqRestoreHook(uint32_t restored_primask) { (void)restored_primask; }

extern bool test_adc_armed;
extern int32_t test_enc_speed_rpm;   /* мок ENC_GetSpeed_rpm: вращение ротора */
extern bool test_adc_admission;
extern int test_adc_start_count;
extern int test_adc_stop_count;
extern void FocStartGateMock_Reset(void);

/* Test hooks (PWM_HOST_TEST) — доказывают, что FOC_Init() не вызывался. */
extern int  FOC_TestIsInitialized(void);
extern void FOC_TestResetInitialized(void);

static void host_reset_registers(void)
{
    memset(&host_tim1, 0, sizeof(host_tim1));
    memset(&host_tim8, 0, sizeof(host_tim8));
    memset(&host_gpioa, 0, sizeof(host_gpioa));
    memset(&host_gpiob, 0, sizeof(host_gpiob));
    memset(&host_gpioc, 0, sizeof(host_gpioc));
    memset(&host_gpiod, 0, sizeof(host_gpiod));
    memset(&host_rcc, 0, sizeof(host_rcc));
}

static void host_set_sd_lines(bool sd1_high, bool sd2_high)
{
    host_gpiob.IDR = (host_gpiob.IDR & ~(1u << 12)) |
                      (sd1_high ? (1u << 12) : 0u);
    if (sd2_high) {
        host_gpiod.IDR |= (1u << 2);
    } else {
        host_gpiod.IDR &= ~(1u << 2);
    }
}

static void build_valid_map(OewCurrentMap *map, OewMapIdentity *identity)
{
    uint8_t sector;
    uint8_t window;

    memset(map, 0, sizeof(*map));
    memset(identity, 0, sizeof(*identity));
    map->magic = OEW_CURRENT_MAP_MAGIC;
    map->revision = OEW_CURRENT_MAP_REVISION;
    map->board_revision = 7u;
    map->pwm_frequency_hz = 5000u;
    map->timer_arr = 999u;
    map->adc_trigger_id = 0x01020304u;
    map->adc_clock_hz = 42500000u;
    map->adc_sample_cycles_x2 = 1281u;
    map->adc_resolution = 0u;
    map->deadtime_ticks = 0x0Fu;
    map->startup_sector = 0u;
    map->startup_window = 0u;
    map->startup_hold_cycles = 4u;
    map->startup_mu = -30000;
    map->startup_mv = 0;
    map->startup_mw = 0;

    for (sector = 0u; sector < OEW_CURRENT_MAP_SECTOR_COUNT; ++sector) {
        for (window = 0u; window < OEW_CURRENT_MAP_WINDOW_COUNT; ++window) {
            const uint8_t slot = (uint8_t)(sector * OEW_CURRENT_MAP_WINDOW_COUNT + window);
            const int16_t min = (int16_t)(-32768 + (int16_t)slot * 5000);
            OewPwmRegion *region = &map->region[sector][window];
            CurrentReconEntry *recon = &map->recon[sector][window];

            region->mu_min = min;
            region->mu_max = (int16_t)(min + 4000);
            region->mv_min = -32768;
            region->mv_max = 32767;
            region->mw_min = -32768;
            region->mw_max = 32767;
            region->min_margin_ticks = 10u;
            region->valid = 1u;

            recon->valid = true;
            recon->phase_a = 0u;
            recon->phase_b = 1u;
            recon->m00 = CURRENT_RECON_COEFF_SCALE;
            recon->m01 = 0;
            recon->m10 = 0;
            recon->m11 = CURRENT_RECON_COEFF_SCALE;
        }
    }

    map->provenance.characterization_id = 0x01020304u;
    map->provenance.dataset_crc32 = 0xA1B2C3D4u;
    map->provenance.tool_build_id = 0x10203040u;
    map->provenance.qualification_revision = 1u;
    map->provenance.solver_revision = 2u;
    map->provenance.certifier_revision = 3u;

    map->crc32 = CurrentMap_CalculateCrc32(map);
    identity->board_revision = map->board_revision;
    identity->pwm_frequency_hz = map->pwm_frequency_hz;
    identity->timer_arr = map->timer_arr;
    identity->adc_trigger_id = map->adc_trigger_id;
    identity->adc_clock_hz = map->adc_clock_hz;
    identity->adc_sample_cycles_x2 = map->adc_sample_cycles_x2;
    identity->adc_resolution = map->adc_resolution;
    identity->deadtime_ticks = map->deadtime_ticks;
}

static void assert_power_path_off(void)
{
    assert(!FOC_IsRunning());
    assert(!test_adc_armed);
    assert((host_tim1.CR1 & TIM_CR1_CEN) == 0u);
    assert((host_tim8.CR1 & TIM_CR1_CEN) == 0u);
    assert((host_tim1.BDTR & TIM_BDTR_MOE) == 0u);
    assert((host_tim8.BDTR & TIM_BDTR_MOE) == 0u);
    assert((host_gpiob.ODR & ((1u << 4) | (1u << 5) | (1u << 13))) == 0u);
}

/* Rs/Ls вне окна AT_MATH_SANE_* → -6 до FOC_Init(), power path выключен. */
static void run_params_out_of_range(int32_t rs_mohm, int32_t ls_uh)
{
    FOC_TestResetInitialized();
    assert(FOC_SetMotorParams(rs_mohm, ls_uh, 150000) == 0);
    assert(FOC_Start() == FOC_START_PARAMS_OUT_OF_RANGE);
    assert(!FOC_TestIsInitialized());   /* FOC_Init() НЕ вызван */
    assert_power_path_off();            /* PWM выключен, foc_running == 0 */
    assert(test_adc_start_count == 0);
    assert(test_adc_stop_count == 0);
    assert(!test_adc_admission);
}

int main(void)
{
    OewCurrentMap map;
    OewMapIdentity identity;

    host_reset_registers();
    FocStartGateMock_Reset();
    CurrentMap_Reset();
    PWM_Init();

    /* ── Контракт приоритета admission (TZ-01 rev2) ──────────────────────
     * Состояние | Rs/Ls          | Карта  | Ожидание
     *   A       | invalid        | absent | -6  (sanity-gate раньше карты)
     *   B       | valid          | absent | -2  (карта)
     *   C       | invalid        | ready  | -6
     *   D       | valid          | ready  | проходит дальше по цепочке
     *   E       | гранично valid | ready  | не -6
     * A и B вместе доказывают, что параметрный гейт имеет БОЛЕЕ ВЫСОКИЙ
     * admission-приоритет, чем готовность карты, — это намеренный контракт,
     * а не побочный эффект порядка строк. */

    /* A0: параметры по умолчанию НАМЕРЕННО невалидны — инвариант TZ-01
     * (FOC_DEFAULT_L_UH=100 < AT_MATH_SANE_LS_MIN_UH=500; compile-time typedef
     * в src/foc.c). Поэтому на «чистой» плате отказ -6, а не -2: запуск
     * возможен только после измерения параметров (autotune → mp=/mpapply). */
    assert(FOC_Start() == FOC_START_PARAMS_OUT_OF_RANGE);
    assert(!CurrentMap_IsReady());
    assert_power_path_off();

    /* B: валидные параметры + отсутствующая карта → -2 до ADC/PWM. */
    assert(FOC_SetMotorParams(13000, 1000, 150000) == 0);
    assert(FOC_Start() == FOC_START_MAP_UNVERIFIED);
    assert(test_adc_start_count == 0);
    assert(test_adc_stop_count == 0);
    assert(!test_adc_admission);
    assert_power_path_off();

    /* A: невалидные Rs/Ls отклоняются ПЕРВЫМИ — при этом карта отсутствует,
     * то есть -6 не зависит от готовности карты. Границы берутся из
     * AT_MATH_SANE_*, а не из литералов. */
    run_params_out_of_range(AT_MATH_SANE_RS_MIN_MOHM - 1, 1000);   /* Rs < min */
    run_params_out_of_range(AT_MATH_SANE_RS_MAX_MOHM + 1, 1000);   /* Rs > max */
    run_params_out_of_range(13000, AT_MATH_SANE_LS_MIN_UH - 1);    /* Ls < min */
    run_params_out_of_range(13000, AT_MATH_SANE_LS_MAX_UH + 1);    /* Ls > max */
    run_params_out_of_range(AT_MATH_SANE_RS_MIN_MOHM - 1,
                            AT_MATH_SANE_LS_MIN_UH - 1);           /* оба < min */
    assert(!CurrentMap_IsReady());   /* карта так и не загружалась: A — без карты */

    /* C: те же невалидные значения при ГОТОВОЙ карте — тот же -6. */
    build_valid_map(&map, &identity);
    assert(CurrentMap_LoadMeasured(&map, &identity));
    assert(CurrentMap_IsReady());

    run_params_out_of_range(AT_MATH_SANE_RS_MIN_MOHM - 1, 1000);   /* Rs < min */
    run_params_out_of_range(AT_MATH_SANE_RS_MAX_MOHM + 1, 1000);   /* Rs > max */
    run_params_out_of_range(13000, AT_MATH_SANE_LS_MIN_UH - 1);    /* Ls < min */
    run_params_out_of_range(13000, AT_MATH_SANE_LS_MAX_UH + 1);    /* Ls > max */
    run_params_out_of_range(AT_MATH_SANE_RS_MIN_MOHM - 1,
                            AT_MATH_SANE_LS_MIN_UH - 1);           /* оба < min */

    /* D/E: Boundary and in-range values must NOT be rejected by the range gate. */
    FocStartGateMock_Reset();
    PWM_Init();
    host_set_sd_lines(true, true);
    assert(PWM_HardwareInterlockHealthy());

    assert(FOC_SetMotorParams(AT_MATH_SANE_RS_MIN_MOHM,
                              AT_MATH_SANE_LS_MIN_UH, 150000) == 0);  /* ==min */
    assert(FOC_Start() == FOC_START_OK);
    FOC_Stop();

    assert(FOC_SetMotorParams(AT_MATH_SANE_RS_MAX_MOHM,
                              AT_MATH_SANE_LS_MAX_UH, 150000) == 0);  /* ==max */
    assert(FOC_Start() == FOC_START_OK);
    FOC_Stop();

    assert(FOC_SetMotorParams(13000, 1000, 150000) == 0);   /* внутри диапазона */
    assert(FOC_Start() == FOC_START_OK);
    FOC_Stop();

    /* Repair after failure: invalid → -6, then valid → start succeeds. */
    assert(FOC_SetMotorParams(5, 100, 150000) == 0);
    assert(FOC_Start() == FOC_START_PARAMS_OUT_OF_RANGE);
    assert(!FOC_IsRunning());
    assert(FOC_SetMotorParams(13000, 1000, 150000) == 0);
    assert(FOC_Start() == FOC_START_OK);
    FOC_Stop();

    /* Reset for the pre-existing gates below. */
    CurrentMap_Reset();
    host_reset_registers();
    FocStartGateMock_Reset();
    PWM_Init();

    /* Gate 2: even a genuine map cannot defeat physical default-deny. FOC arms
     * injected ADC before PWM_Enable by design; failed enable must unwind it. */
    build_valid_map(&map, &identity);
    assert(CurrentMap_LoadMeasured(&map, &identity));
    assert(CurrentMap_IsReady());
    assert(!PWM_HardwareInterlockHealthy());
    assert(FOC_Start() == FOC_START_PWM_ENABLE_FAILED);
    assert(test_adc_start_count == 1);
    assert(test_adc_stop_count == 1);
    assert(!test_adc_admission);
    assert_power_path_off();

    /* Success path: the same real measured map plus a healthy physical input
     * must produce the complete admission → ADC-arm → PWM-enable state. */
    FocStartGateMock_Reset();
    PWM_Init();
    host_set_sd_lines(true, true);
    assert(PWM_HardwareInterlockHealthy());
    assert(FOC_Start() == FOC_START_OK);
    assert(FOC_IsRunning());
    assert(test_adc_admission);
    assert(test_adc_armed);
    assert(test_adc_start_count == 1);
    assert((host_tim1.CR1 & TIM_CR1_CEN) != 0u);
    assert((host_tim8.CR1 & TIM_CR1_CEN) != 0u);
    assert((host_tim1.BDTR & TIM_BDTR_MOE) != 0u);
    assert((host_tim8.BDTR & TIM_BDTR_MOE) != 0u);
    assert((host_gpiob.ODR & ((1u << 4) | (1u << 5) | (1u << 13))) == 0u);

    FOC_Stop();
    assert_power_path_off();
    CurrentMap_Reset();

    /* Путь старта: три признака — здоровый энкодер, ИЗМЕРЕННЫЙ Tr (не введённый
     * оператором) и уже вращающийся ротор. Измерено на ПК-3 15.10.2026: на
     * стоящем валу прямой старт момента не создаёт, поэтому одного Tr >= порога
     * для RUN мало; а число, введённое через mp=, угол поля не задаёт вовсе
     * (docs/tz — происхождение Tr), поэтому RUN оно не открывает даже при
     * вращающемся роторе. */
    FocStartGateMock_Reset();
    PWM_Init();
    host_set_sd_lines(true, true);
    assert(PWM_HardwareInterlockHealthy());
    assert(FOC_SetMotorParams(13000, 1000, 150000) == 0);
    build_valid_map(&map, &identity);
    assert(CurrentMap_LoadMeasured(&map, &identity));

    g_motor_params.Tr_rotor_us = 50000;      /* выше порога осмысленности */
    g_motor_params.measured_mask = AT_VALID_TR;

    test_enc_speed_rpm = 0;                  /* ротор стоит → V/f разгон */
    assert(FOC_Start() == FOC_START_OK);
    assert(FOC_GetState() == 0u);
    FOC_Stop();

    test_enc_speed_rpm = FOC_RUN_POLICY_REVERSAL_ZERO_RPM;   /* уже вращается → RUN */
    assert(FOC_Start() == FOC_START_OK);
    assert(FOC_GetState() == 1u);
    FOC_Stop();

    g_motor_params.measured_mask = AT_VALID_TR | AT_VALID_TR_MANUAL;  /* введён оператором */
    assert(FOC_Start() == FOC_START_OK);
    assert(FOC_GetState() == 0u);
    FOC_Stop();

    g_motor_params.measured_mask = AT_VALID_TR;              /* замер, но ниже порога */
    g_motor_params.Tr_rotor_us = FOC_SLIP_POLICY_MIN_TR_US - 1;
    assert(FOC_Start() == FOC_START_OK);
    assert(FOC_GetState() == 0u);
    FOC_Stop();

    g_motor_params.Tr_rotor_us = 0;
    g_motor_params.measured_mask = 0u;
    test_enc_speed_rpm = 0;
    CurrentMap_Reset();

    /* ── TZ-3.2 (docs/tz/TZ_CURRENT_SAMPLE_FRESHNESS_PC3.md): валидный кадр с
     * нулевыми токами («без выборки») не должен обнулять dq. Фикс держит
     * последний валидный вектор; на ПК-3 это сняло класс Id=Iq=0 с 17% до 0%.
     * Регрессия: обнуление вернуло бы slip=0 (страж |Id|<MIN_ID) и раскачку
     * токового PI на нулевой обратной связи. */
    FocStartGateMock_Reset();
    PWM_Init();
    host_set_sd_lines(true, true);
    assert(PWM_HardwareInterlockHealthy());
    assert(FOC_SetMotorParams(13000, 1000, 150000) == 0);
    build_valid_map(&map, &identity);
    assert(CurrentMap_LoadMeasured(&map, &identity));
    test_enc_speed_rpm = 0;                 /* стоящий ротор → STARTUP (V/f) */
    assert(FOC_Start() == FOC_START_OK);
    assert(FOC_IsRunning());

    {
        AdcFrame f;
        memset(&f, 0, sizeof(f));
        f.status = ADC_FRAME_VALID;
        f.sequence = 1u;
        f.tim1_sector = 0u;
        f.sample_window = 0u;
        f.vbus_mv = 24000;

        /* Валидный кадр с ненулевым током → dq должен стать ненулевым. */
        f.ia_ma = 1000; f.ib_ma = 0; f.ic_ma = 0; f.ibus_ma = 0;
        FOC_RunFrame(&f);
        assert(FOC_GetIdMeasured_mA() != 0);

        /* Кадр без выборки (нулевые токи, валидный статус) — фикс удерживает
         * последний валидный вектор, а не обнуляет dq. */
        f.sequence = 2u;
        f.ia_ma = 0; f.ib_ma = 0; f.ic_ma = 0; f.ibus_ma = 0;
        FOC_RunFrame(&f);
        assert(FOC_GetIdMeasured_mA() != 0);
    }

    FOC_Stop();
    assert_power_path_off();

    puts("foc_start_gate_test: PASS");
    return 0;
}
