#include "stm32g474xx.h"
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <stdarg.h>
#include "uart.h"
#include "cli.h"
#include "pwm.h"
#include "pwm_board_pins.h"   /* SD1/SD2 (PB12/PD2) direct readback: em_stop + @VFLOG sd fields */
#include "map_capture.h"   /* service-only capture path (OEW_MAP_CAPTURE) */
#include "map_capture_port.h"  /* hooks-порт к PWM/FOC/Vf/protect */
#include "map_capture_profiles.h"  /* compiled profile gate (fail-closed) */
#include "break_diagnostics.h"
#include "adc_dispatch.h"
#include "map_builder.h"
#include "map_candidate.h"
#include "map_commissioning.h"
#include "current_map_selector.h"
#include "map_artifact_decoder.h"
#include "telemetry_format.h"   /* FOC_TELEMETRY_FMT — общий с тестом бюджета */
#include "ei_diag.h"            /* advisory-диагностика, только советует */
#include "run_monitor.h"       /* классификация режимов и счётчик ресурса */

#ifndef OEW_MAP_CAPTURE
#define OEW_MAP_CAPTURE 0   /* commissioning only: 1 — включает команду mc= */
#endif
#ifndef OEW_MAP_L3
#define OEW_MAP_L3 0       /* board-qualified map builder/loader, default-deny */
#endif
#ifndef OEW_BENCH_APERTURE
#define OEW_BENCH_APERTURE 0
#endif
#include "adc.h"
#include "bldc_6step.h"
#include "foc.h"
#include "protect.h"
#include "autotune.h"
#include "cordic_math.h"
#include "encoder.h"
#include "vf_control.h"
#include "swo.h"
/**/
#include "pwm_board_pins.h" /* TRIG_High/Low → PWM_Trigger* (единый источник) */
/* ── SWO-дублёр отладочных сообщений ────────────────────────────────────────
 * Меню/ошибки/статусы идут И в UART (GUI), И в SWO (отладчик).
 * Телеметрия (@FOC/@ADC/@PWM/@TRIG) и промпт "> " НЕ дублируются — это
 * GUI-протокол, SWO засоряется. */
#define DBG_STR(s)      do { UART_SendStr(s); SWO_SendStr(s); } while(0)

/* IWDG-рефреш (см. IWDG_Init ниже): 1 кГц из TIM6 ISR. */
#define IWDG_REFRESH() do { IWDG->KR = 0xAAAAU; } while(0)
#define DBG_FMT(fmt, ...) do { UART_SendTelemetry(fmt, ##__VA_ARGS__); \
                                SWO_Printf(fmt, ##__VA_ARGS__); } while(0)


volatile uint32_t sys_tick_ms = 0;   /* внешняя линковка — используется encoder.c (ENC_Calibrate) */
void SysTick_Handler(void) { sys_tick_ms++; }

/* Ревью pinmux: GPIO-инициализация силовой части (TIM1/TIM8 AF-пины,
 * EN1/EN2, TRIG PB6, ADC-analog) вынесена в единый источник —
 * PWM_BoardPins_Init() (src/pwm_board_pins.c), вызывается из PWM_Init().
 * EN1/EN2 остаются LOW до PWM_Enable(); TRIG — LOW. USART2 (PA2/PA3) —
 * в uart.c, TIM2 encoder (PA15) — в encoder.c. */
static inline void TRIG_High(void) { PWM_TriggerHigh(); }
static inline void TRIG_Low(void)  { PWM_TriggerLow(); }

#if OEW_BENCH_APERTURE
/* PA4/PA5 are bench-only logic markers; neither is a PWM, SD, EN, TRIG nor
 * analog-sense pin in the declared board pinout. They show ISR-visible events:
 * TIM1 update/TRGO source and ADC2 JEOS completion, not a power-stage output. */
#define BENCH_TRGO_MARKER_PIN 4u
#define BENCH_ADC_MARKER_PIN  5u

static void BenchApertureMarkers_Init(void)
{
    RCC->AHB2ENR |= RCC_AHB2ENR_GPIOAEN;
    (void)RCC->AHB2ENR;
    GPIOA->MODER = (GPIOA->MODER & ~((3u << (BENCH_TRGO_MARKER_PIN * 2u)) |
                                     (3u << (BENCH_ADC_MARKER_PIN * 2u)))) |
                   (1u << (BENCH_TRGO_MARKER_PIN * 2u)) |
                   (1u << (BENCH_ADC_MARKER_PIN * 2u));
    GPIOA->OTYPER &= ~((1u << BENCH_TRGO_MARKER_PIN) | (1u << BENCH_ADC_MARKER_PIN));
    GPIOA->PUPDR &= ~((3u << (BENCH_TRGO_MARKER_PIN * 2u)) |
                      (3u << (BENCH_ADC_MARKER_PIN * 2u)));
    GPIOA->ODR &= ~((1u << BENCH_TRGO_MARKER_PIN) | (1u << BENCH_ADC_MARKER_PIN));
}

static inline void BenchApertureToggleTrgo(void)
{
    GPIOA->ODR ^= (1u << BENCH_TRGO_MARKER_PIN);
}

static inline void BenchApertureToggleAdcJeos(void)
{
    GPIOA->ODR ^= (1u << BENCH_ADC_MARKER_PIN);
}
#endif

/* ── Ревью ADC-2S-01..04 (топология «2 DC-link shunt + CT»): ADC-решения —
 * на AdcFrame (adc.c): ADC1/ADC2 dual injected simultaneous (I1/I2 в одном
 * апертуре), CT/Vbus следом; фрейм публикуется ISR с status. FOC_Run
 * допускается ТОЛЬКО на ADC_FRAME_VALID (control admission + валидное окно
 * выборки — по умолчанию оба выключены, FOC заблокирован до валидации
 * датчиков и карты секторов). Невалидный фрейм при работающем FOC — стоп.
 * Ошибки ADC (OVR/JQOVF/desync) обрабатываются в ADC_InjectedIrq. */
/* Bounded service burst: UIF (1×/период, RCR=1) → timeout watchdog
 * capture-сессии. No-op вне RUNNING; UIE выключен вне capture. */
void TIM1_UP_TIM16_IRQHandler(void) {
    if(TIM1->SR & TIM_SR_UIF) {
            TIM1->SR &= ~TIM_SR_UIF;
#if OEW_BENCH_APERTURE
        BenchApertureToggleTrgo();
#endif
        MapCapturePort_OnPwmPeriod();
    }
}

static void break_diagnostics_record(BreakDiagSource source)
{
    BreakDiagnostics snapshot = {0};
    MapCaptureBreakContext capture = {0};

    MapCapture_GetBreakContext(&capture);
    snapshot.timestamp_cycles = DWT->CYCCNT;
    snapshot.tim1_sr = TIM1->SR;
    snapshot.tim8_sr = TIM8->SR;
    snapshot.tim1_bdtr = TIM1->BDTR;
    snapshot.tim8_bdtr = TIM8->BDTR;
    snapshot.tim1_ccer = TIM1->CCER;
    snapshot.tim8_ccer = TIM8->CCER;
    snapshot.tim1_cnt = (uint16_t)TIM1->CNT;
    snapshot.tim8_cnt = (uint16_t)TIM8->CNT;
    snapshot.capture_id = capture.capture_id;
    snapshot.capture_frames = capture.accepted_frames;
    snapshot.capture_state = capture.state;
    snapshot.sd1_high = PWM_EmStop1IsHigh() ? 1u : 0u;
    snapshot.sd2_high = PWM_EmStop2IsHigh() ? 1u : 0u;
    BreakDiagnostics_RecordFromIsr(source, &snapshot);
}

/* Direct SD1/SD2 → TIM1/TIM8 break. Latch причины, центральный
 * terminal stop, БЕЗ авто-реарма (MOE/CEN/ADC не поднимаем). */
void TIM1_BRK_TIM15_IRQHandler(void) {
    const uint32_t flags = TIM1->SR & (TIM_SR_BIF | TIM_SR_B2IF);
    if(flags != 0u) {
        break_diagnostics_record(BREAK_DIAG_SOURCE_TIM1);
        TIM1->SR &= ~flags;
        PROTECT_LatchFault(PROTECT_FAULT_HARDWARE_BREAK);
        PWM_Disable();
        /* Keep software control and commissioning capture state terminally
         * consistent with the already asynchronous hardware MOE shutdown. */
        FOC_Stop();
        BLDC6_Stop();
        MapCapturePort_OnProtectionLatched();
    }
}

void TIM8_BRK_IRQHandler(void) {
    const uint32_t flags = TIM8->SR & (TIM_SR_BIF | TIM_SR_B2IF);
    if(flags != 0u) {
        break_diagnostics_record(BREAK_DIAG_SOURCE_TIM8);
        TIM8->SR &= ~flags;
        PROTECT_LatchFault(PROTECT_FAULT_HARDWARE_BREAK);
        PWM_Disable();
        /* Keep software control and commissioning capture state terminally
         * consistent with the already asynchronous hardware MOE shutdown. */
        FOC_Stop();
        BLDC6_Stop();
        MapCapturePort_OnProtectionLatched();
    }
}

static bool adc_dispatch_capture_active(void) { return MapCapture_IsActive(); }
static bool adc_dispatch_get_frame(AdcFrame *frame) { return ADC_GetLatestFrame(frame); }
static void adc_dispatch_capture_frame(const AdcFrame *frame) { MapCapture_OnAdcFrame(frame); }
static void adc_dispatch_capture_missing(void) { MapCapture_OnAdcFrame(0); }
static bool adc_dispatch_foc_running(void) { return FOC_IsRunning() || BLDC6_IsRunning(); }
static bool adc_dispatch_timer_enabled(void) { return (TIM1->CR1 & TIM_CR1_CEN) != 0u; }
static void adc_dispatch_latch_copy_failure(void) { PROTECT_LatchFrameCopyFailure(); }
static void adc_dispatch_protect_frame(const AdcFrame *frame) { PROTECT_CheckFrame(frame); }
static bool adc_dispatch_fault(void) { return PROTECT_IsFault(); }
static void adc_dispatch_stop(void) { FOC_Stop(); BLDC6_Stop(); }
static void adc_dispatch_run(const AdcFrame *frame) {
    if (BLDC6_IsRunning()) {
        BLDC6_RunFrame(frame);
    } else {
        FOC_RunFrame(frame);
    }
}

static void adc_dispatch_common(bool injected_event) {
    const AdcDispatchOps ops = {
        adc_dispatch_capture_active,
        adc_dispatch_get_frame,
        adc_dispatch_capture_frame,
        adc_dispatch_capture_missing,
        adc_dispatch_foc_running,
        adc_dispatch_timer_enabled,
        adc_dispatch_latch_copy_failure,
        adc_dispatch_protect_frame,
        adc_dispatch_fault,
        adc_dispatch_stop,
        adc_dispatch_run
    };
    AdcDispatch_Handle(injected_event, &ops);
}

void ADC1_2_IRQHandler(void) {
#if OEW_BENCH_APERTURE
    const bool adc2_jeos = (ADC2->ISR & ADC_ISR_JEOS) != 0u;
#endif
    const bool injected_event = ADC_InjectedIrq();
    adc_dispatch_common(injected_event);
#if OEW_BENCH_APERTURE
    if (adc2_jeos) BenchApertureToggleAdcJeos();
#endif
}

void ADC3_IRQHandler(void) {
    adc_dispatch_common(ADC_Pair34Irq());
}

void ADC4_IRQHandler(void) {
    adc_dispatch_common(ADC_Pair34Irq());
}

/* TIM6 1 kHz ISR — encoder read + V/f control loop.
 * Priority 2: ниже ADC(0) и TIM2(1) (encoder capture, Bolt P2); равен USART2. */
static void TIM6_Init_1kHz(void) {
    RCC->APB1ENR1 |= RCC_APB1ENR1_TIM6EN;
    (void)RCC->APB1ENR1;  /* sync after clock enable */
    TIM6->PSC = 169;   /* 170 MHz / 170 = 1 MHz */
    TIM6->ARR = 999;   /* 1 MHz / 1000 = 1 kHz */
    TIM6->SR  = 0;     /* clear UIF before enable — prevent spurious IRQ */
    TIM6->CR1 |= TIM_CR1_ARPE;  /* preload ARR (RM0440 recommendation) */
    TIM6->DIER |= TIM_DIER_UIE;
    TIM6->CR1 |= TIM_CR1_CEN;
    NVIC_SetPriority(TIM6_DAC_IRQn, 2);  /* ниже TIM2 (encoder capture, ревью Bolt P2) */
    NVIC_EnableIRQ(TIM6_DAC_IRQn);
}

/* vflog: единый телеметрический пакет V/f-сессии (ТЗ docs/tz/TZ_VF_DATA_LOGGING.md).
 * Публикуется из TIM6_DAC_IRQHandler (приоритет 2) — ОБЯЗАТЕЛЬНО через
 * UART_TrySendTelemetry() (неблокирующий), а не UART_SendTelemetry(), иначе
 * при заполнении UART TX-буфера возможен priority-inversion deadlock
 * (TIM6_DAC_IRQn=2 — равен USART2_IRQn=2, вытеснения между ними нет). */
static volatile uint32_t vflog_period_ms = 0;
static volatile uint32_t vflog_last_ms = 0;
/* Advisory EI-диагностика: сэмпл 1 кГц -> окно 64 -> правило-бэкенд в main(). */
static EI_DiagCtx ei_diag_ctx;
static EI_DiagStatus ei_diag_status;
static uint8_t ei_diag_last_level = 0xFFu;
static const EI_DiagConfig ei_diag_cfg = {
    .window_len = 64U, .stride_len = 16U,
    .anomaly_warn_thresh = 0.5f, .anomaly_derate_thresh = 1.5f,
    .fault_conf_thresh = 0.8f, .consec_required = 2U
};
/* Классификация режимов и счётчик ресурса (advisory, RAM). */
static RunMonCtx runmon_ctx;
static RunMonState runmon_last_state = RUNMON_IDLE;
#if OEW_MAP_CAPTURE && OEW_MAP_L3
static MapBuilderQualification mapcap_qualification;
static uint32_t mapcap_builder_profile_id = 0u;
static uint8_t mapcap_builder_active = 0u;
#endif

void TIM6_DAC_IRQHandler(void) {
    IWDG_REFRESH();   /* 1 кГц — watchdog жив, пока работает хотя бы TIM6 */
    if(TIM6->SR & TIM_SR_UIF) {
        TIM6->SR &= ~TIM_SR_UIF;  /* &= — не записывать 1 в прочие биты (ревью п.12) */
        ENC_Update();
        if(VFC_IsRunning()) {
            ADC_StartConversion();  /* regular group — refresh adc_data for PROTECT_Check */
            VFC_Update();
            PROTECT_Check();
            if(PROTECT_IsFault()) {
                VFC_Stop(); vflog_period_ms = 0; TRIG_Low();
                /* Ревью GUI-14: уведомление GUI о принудительной остановке
                 * V/f — GUI закрывает CSV-сессию с reason (иначе файл и
                 * session остаются активными после fault). */
                UART_TrySendTelemetry("@VF:STOPPED:REASON=FAULT\r\n");
            }
            else if(vflog_period_ms > 0 && (sys_tick_ms - vflog_last_ms) >= vflog_period_ms) {
                vflog_last_ms = sys_tick_ms;
                UART_TrySendTelemetry(
                    "@VFLOG:t=%lu:target=%ld:meas=%ld:fe=%ld:fslip=%ld:vmag=%ld:theta=%lu:"
                    "du=%ld:dv=%ld:dw=%ld:ia=%u:ib=%u:ic=%u:ibus=%u:vbus=%u:"
                    "eangle=%u:espeed=%ld:eerr=%u:fault=%d:drp=%lu:sd1=%d:sd2=%d\r\n",
                    (unsigned long)sys_tick_ms,
                    (long)vfc.target_rpm, (long)vfc.measured_rpm, (long)vfc.f_e_hz,
                    (long)vfc.f_slip_hz, (long)vfc.voltage_mag, (unsigned long)vfc.theta_elec,
                    (long)vfc.duty_u, (long)vfc.duty_v, (long)vfc.duty_w,
                    (unsigned)ADC_GetRawIa(), (unsigned)ADC_GetRawIb(),
                    (unsigned)ADC_GetRawIc(), (unsigned)ADC_GetRawIbus(),
                    (unsigned)ADC_GetRawVbus(),
                    (unsigned)ENC_GetAngle14(), (long)ENC_GetSpeed_rpm(),
                    (unsigned)ENC_GetError(), (int)PROTECT_GetFaultReason(),
                    (unsigned long)UART_GetDroppedCount(),
                    PWM_EmStop1IsHigh() ? 1 : 0, PWM_EmStop2IsHigh() ? 1 : 0);
            }
        }
        {
            /* Advisory EI-диагностика: сэмпл 1 кГц, O(1), push безопасен в ISR. */
            EI_DiagSample diag_s;
            diag_s.i1_ma = ADC_GetIa_mA();
            diag_s.i2_ma = ADC_GetIb_mA();
            diag_s.ires_ma = ADC_GetIc_mA();
            diag_s.id_ma = FOC_GetIdMeasured_mA();
            diag_s.iq_ma = FOC_GetIqMeasured_mA();
            diag_s.vbus_mv = ADC_GetVbus_mV();
            diag_s.spd_rpm = ENC_GetSpeed_rpm();
            diag_s.vd_q15 = FOC_GetVdInternal();
            diag_s.vq_q15 = FOC_GetVqInternal();
            (void)EI_Diag_PushSample(&ei_diag_ctx, &diag_s);
            {
                RunMonSample rm_s;
                rm_s.spd_rpm = diag_s.spd_rpm;
                rm_s.iq_ma = diag_s.iq_ma;
                rm_s.id_ma = diag_s.id_ma;
                (void)RunMon_Update(&runmon_ctx, &rm_s);
            }
        }
    }
}

static void print_help(void) {
    DBG_STR("1=start 0=stop s=500=spd i=id,iq f=clear m=menu\r\n"
                 "cv=cal VBUS offset (0 V input, PWM off)\r\n"
                 "ci 0|1|2=shunt cal data window (avg/min/max raw, vbus)\r\n"
                 "idle  curve  irot  inertia  params\r\n"
                 "ch       - detect current channel\r\n"
                 "iv       - multi-point Rs (I-V)\r\n"
                 "pairs    - measure A/B/C\r\n"
                 "abort    - abort running autotune\r\n"
                 "stats    - print Rs/Ls/Isat statistics\r\n"
                 "oew      - Ls via both inverters (OEW)\r\n"
                 "rr       - Rr test (5 Hz, locked rotor)\r\n"
                 "noload   - Lm/Lr test (V/f, free rotor)\r\n"
                 "scope    - current oscilloscope (100 pts)\r\n"
                 "pi=N     - calc PI gains (N=bandwidth Hz) + apply\r\n"
                 "piapply  - apply last calculated Kp/Ki to FOC\r\n"
                 "mp=R,L,Rr,Lm,Tr,Ke,p,J - apply motor params to FOC\r\n"
                 "mpapply  - apply g_motor_params to FOC (no args)\r\n"
                 "lspos    - Ls vs rotor position (6 pts)\r\n"
                 "breakdiag / breakdiag reset - first hardware-break snapshot\r\n"
#if OEW_MAP_CAPTURE && OEW_MAP_L3
                 "mapcap build=<profile> - build/load measured map (commissioning)\r\n"
#endif
                 "DBG: p=arr,duty,dt[,mask] a a=N c p? dump dump8 pdump\r\n");
}

#if OEW_MAP_CAPTURE && OEW_MAP_L3
static bool map_identity_equal(const OewMapIdentity *a, const OewMapIdentity *b)
{
    return a != 0 && b != 0 &&
           a->board_revision == b->board_revision &&
           a->pwm_frequency_hz == b->pwm_frequency_hz &&
           a->timer_arr == b->timer_arr &&
           a->adc_trigger_id == b->adc_trigger_id &&
           a->adc_clock_hz == b->adc_clock_hz &&
           a->adc_sample_cycles_x2 == b->adc_sample_cycles_x2 &&
           a->adc_resolution == b->adc_resolution &&
           a->deadtime_ticks == b->deadtime_ticks;
}

/* MapCommissioningOps ожидает bool(*)(void); часть production-геттеров
 * возвращает int/uint32_t — обёртки приводят типы (как в adc_dispatch). */
static bool mapcap_foc_running(void) { return FOC_IsRunning() != 0; }
static bool mapcap_vfc_running(void) { return VFC_IsRunning() != 0; }
static bool mapcap_autotune_active(void) { return Autotune_IsActive() != 0; }
static bool mapcap_pwm_enabled(void) { return PWM_IsEnabled() != 0; }
static bool mapcap_protect_fault(void) { return PROTECT_IsFault() != 0; }

static void mapcap_build_and_load(uint32_t profile_id)
{
    MapCaptureStats capture_stats;
    MapBuilderStats builder_stats;
    MapCaptureRecord record;
    OewCurrentMap map;
    MapCandidateQualification candidate_qualification;
    OewMapIdentity live_identity;
    uint32_t records = 0u;

    if (MapCapture_IsActive() || FOC_IsRunning() || VFC_IsRunning() ||
        Autotune_IsActive() || PWM_IsEnabled() || ADC_InjectedIsArmed()) {
        UART_SendStr("@MAP:BUILD:BLOCKED:CONTROL_ACTIVE\r\n> ");
        return;
    }
    if (PROTECT_IsFault()) {
        UART_SendStr("@MAP:BUILD:BLOCKED:FAULT\r\n> ");
        return;
    }
    MapCapture_GetStats(&capture_stats);
    if (capture_stats.state != MAP_CAPTURE_COMPLETE ||
        capture_stats.terminal_status != MAP_CAPTURE_OK ||
        capture_stats.records_available == 0u) {
        UART_SendTelemetry("@MAP:BUILD:BLOCKED:CAPTURE_STATE=%d:TERM=%d:AVAILABLE=%u\r\n> ",
                           (int)capture_stats.state, (int)capture_stats.terminal_status,
                           (unsigned)capture_stats.records_available);
        return;
    }
    if (!mapcap_builder_active) {
        if (!MapCaptureProfile_BuildQualification(profile_id, &mapcap_qualification)) {
            UART_SendStr("@MAP:BUILD:BLOCKED:PROFILE\r\n> ");
            return;
        }
        if (!MapCapturePort_GetMapIdentity(&live_identity) ||
            !map_identity_equal(&mapcap_qualification.identity, &live_identity)) {
            UART_SendStr("@MAP:BUILD:BLOCKED:IDENTITY\r\n> ");
            return;
        }
        if (!MapBuilder_Begin(&mapcap_qualification)) {
            UART_SendStr("@MAP:BUILD:ERROR:QUALIFICATION\r\n> ");
            return;
        }
        mapcap_builder_profile_id = profile_id;
        mapcap_builder_active = 1u;
    } else if (profile_id != mapcap_builder_profile_id) {
        UART_SendStr("@MAP:BUILD:BLOCKED:PROFILE_SESSION_MISMATCH\r\n> ");
        return;
    }
    if (!MapCapturePort_GetMapIdentity(&live_identity) ||
        !map_identity_equal(&mapcap_qualification.identity, &live_identity)) {
        UART_SendStr("@MAP:BUILD:BLOCKED:IDENTITY_CHANGED\r\n> ");
        MapBuilder_Reset();
        mapcap_builder_active = 0u;
        return;
    }
    while (MapCapture_ConsumeRecord(&record)) {
        ++records;
        if (!MapBuilder_AddRecord(&record)) {
            MapBuilder_GetStats(&builder_stats);
            UART_SendTelemetry("@MAP:BUILD:ERROR:RECORD=%lu:SECTOR=%u:WINDOW=%u\r\n> ",
                               (unsigned long)records,
                               (unsigned)record.frame.tim1_sector,
                               (unsigned)record.frame.sample_window);
            MapBuilder_Reset();
            mapcap_builder_active = 0u;
            return;
        }
    }
    if (!MapBuilder_Finalize(&map, &builder_stats)) {
        UART_SendTelemetry("@MAP:BUILD:PARTIAL:SESSION_RECORDS=%lu:TOTAL_RECORDS=%lu\r\n> ",
                           (unsigned long)records,
                           (unsigned long)builder_stats.records_seen);
        return;
    }
    memset(&candidate_qualification, 0, sizeof(candidate_qualification));
    candidate_qualification.identity = mapcap_qualification.identity;
    candidate_qualification.manifest = mapcap_qualification.manifest;
    candidate_qualification.startup_sector = mapcap_qualification.startup_sector;
    candidate_qualification.startup_window = mapcap_qualification.startup_window;
    candidate_qualification.startup_hold_cycles = mapcap_qualification.startup_hold_cycles;
    candidate_qualification.startup_mu = mapcap_qualification.startup_mu;
    candidate_qualification.startup_mv = mapcap_qualification.startup_mv;
    candidate_qualification.startup_mw = mapcap_qualification.startup_mw;
    if (MapCandidate_Build(&candidate_qualification,
                           mapcap_qualification.recon,
                           mapcap_qualification.region,
                           &map) != MAP_CANDIDATE_OK) {
        UART_SendStr("@MAP:BUILD:ERROR:CANDIDATE_REJECTED\r\n> ");
        MapBuilder_Reset();
        mapcap_builder_active = 0u;
        return;
    }
    {
        const MapCommissioningOps commissioning_ops = {
            MapCapture_IsActive,
            mapcap_foc_running,
            mapcap_vfc_running,
            mapcap_autotune_active,
            mapcap_pwm_enabled,
            ADC_InjectedIsArmed,
            mapcap_protect_fault,
            MapCapturePort_GetMapIdentity,
            CurrentMap_LoadMeasured,
            CurrentMap_IsReady
        };
        if (!MapCommissioning_LoadMeasured(&map, &mapcap_qualification.manifest,
                                           &commissioning_ops)) {
            UART_SendStr("@MAP:LOAD:ERROR:VALIDATION\r\n> ");
            MapBuilder_Reset();
            mapcap_builder_active = 0u;
            return;
        }
    }
    if (!CurrentMap_IsReady()) {
        UART_SendStr("@MAP:LOAD:ERROR:NOT_READY\r\n> ");
        MapBuilder_Reset();
        mapcap_builder_active = 0u;
        return;
    }
    UART_SendTelemetry("@MAP:READY:records=%lu:rows=%u\r\n> ",
                       (unsigned long)builder_stats.records_seen,
                       (unsigned)(OEW_CURRENT_MAP_SECTOR_COUNT *
                                  OEW_CURRENT_MAP_WINDOW_COUNT));
    MapBuilder_Reset();
    mapcap_builder_active = 0u;
}
#endif

/* ── Ревью «План блокеров»: bounded clock bring-up + fallback на HSI16.
 * Бесконечные while(PLLRDY) при неисправном PLL вешали boot. Таймаут →
 * остаёмся на HSI16 (16 МГц), g_clock_fail=1 → PWM_Enable() запрещён. */
#define CLOCK_TIMEOUT_CYCLES 1000000UL
volatile uint8_t g_clock_fail = 0;   /* 1 = PLL не поднялся — силовая часть запрещена */

static int clock_wait_set(volatile uint32_t *reg, uint32_t mask) {
    uint32_t n = CLOCK_TIMEOUT_CYCLES;
    while(((*reg & mask) == 0U) && (n-- != 0U)) { }
    return (n == 0U) ? -1 : 0;
}
static int clock_wait_clear(volatile uint32_t *reg, uint32_t mask) {
    uint32_t n = CLOCK_TIMEOUT_CYCLES;
    while(((*reg & mask) != 0U) && (n-- != 0U)) { }
    return (n == 0U) ? -1 : 0;
}

/* ── IWDG: аппаратный сторожевой таймер (дельта OEW, раздел 1) ──────────
 * Частично закрывает hazard «зависание MCU»: при lockup/hard fault MCU
 * сбрасывается через ~1 с, boot держит EN1/EN2 LOW (PWM_BoardPins_Init).
 * Рефреш — из TIM6 ISR (1 кГц): работает даже при занятом autotune-тестами
 * main loop. Freeze при halt в отладчике (DBGMCU). НЕ заменяет hardware
 * FAULT_N — это лишь supplementary measure (как и требует addendum). */
static void IWDG_Init(void) {
    DBGMCU->APB1FZR1 |= DBGMCU_APB1FZR1_DBG_IWDG_STOP;  /* не сбрасываться при debug halt */
    IWDG->KR = 0x5555U;   /* разблокировка записи */
    IWDG->PR  = 6U;       /* /256: 32 кГц LSI / 256 = 125 Гц */
    IWDG->RLR = 125U;     /* 125 тиков = 1.0 с */
    IWDG->KR  = 0xCCCCU;  /* запуск (остановить нельзя) */
}

static void cli_send_dbg(const char *text) { DBG_STR(text); }
static void cli_send_dbg_fmt(const char *fmt, ...)
{
    char text[256];
    va_list ap;
    va_start(ap, fmt);
    (void)vsnprintf(text, sizeof(text), fmt, ap);
    va_end(ap);
    DBG_STR(text);
}
static uint32_t cli_tick_ms(void) { return sys_tick_ms; }
static void cli_adc_raw(CLI_AdcRaw *out) { out->ia=ADC_GetRawIa(); out->ib=ADC_GetRawIb(); out->ic=ADC_GetRawIc(); out->ibus=ADC_GetRawIbus(); out->vbus=ADC_GetRawVbus(); }
static void cli_adc_offsets(CLI_AdcOffsets *out) { out->offset_ia=ADC_GetOffsetIa(); out->offset_ib=ADC_GetOffsetIb(); out->offset_ic=ADC_GetOffsetIc(); out->offset_ibus=ADC_GetOffsetIbus(); out->offset_vbus=ADC_GetOffsetVbus(); out->vbus_valid=ADC_VbusOffsetIsValid() ? 1u : 0u; }
static int cli_adc_ci_window(uint32_t adc_channel, CLI_CiWindow *out)
{
    ADC_CiWindow w;
    int rc = ADC_CiCollectWindow(adc_channel, &w);
    if (rc == 0) {
        out->samples = w.samples;
        out->raw_avg = w.raw_avg;
        out->raw_min = w.raw_min;
        out->raw_max = w.raw_max;
        out->dt_ms = w.dt_ms;
        out->vbus_mv = w.vbus_mv;
    }
    return rc;
}
static void cli_adc_irq_disable(void) { NVIC_DisableIRQ(ADC1_2_IRQn); NVIC_DisableIRQ(ADC3_IRQn); NVIC_DisableIRQ(ADC4_IRQn); }
static void cli_adc_irq_enable(void) { NVIC_EnableIRQ(ADC1_2_IRQn); NVIC_EnableIRQ(ADC3_IRQn); NVIC_EnableIRQ(ADC4_IRQn); }
static void cli_adc_diag(uint32_t out[14]) { out[0]=ADC2->SQR1; out[1]=ADC2->CFGR; out[2]=ADC2->SMPR1; out[3]=ADC2->JSQR; out[4]=ADC2->DIFSEL; out[5]=ADC2->CR; out[6]=ADC2->ISR; out[7]=ADC2->DR; out[8]=ADC2->JDR1; out[9]=ADC2->JDR2; out[10]=ADC2->JDR3; out[11]=ADC2->JDR4; out[12]=ADC1->CR; out[13]=ADC1->ISR; }

static void cli_adc_counts(uint32_t out[4]) { out[0]=ADC_GetOvrCount(); out[1]=ADC_GetJeosCount(); out[2]=ADC_GetTimeoutCount(); out[3]=ADC_GetJqovfCount(); }
static void cli_pwm_status(CLI_PwmStatus *out) { PWM_GetStatus(&out->cr1,&out->ccer,&out->bdtr,&out->cnt); }
static void cli_pwm_dump(CLI_PwmDump *out) { PWM_DumpRegs(&out->psc,&out->arr,&out->bdtr,&out->cr1,&out->cr2,&out->ccer); }
static void cli_pwm_dump8(CLI_PwmDump *out) { PWM_DumpRegs8(&out->psc,&out->arr,&out->bdtr,&out->cr1,&out->cr2,&out->ccer); }
static void cli_pwm_full(uint32_t out[22]) {
    out[0]=SystemCoreClock; out[1]=RCC->CFGR;
    out[2]=TIM1->PSC; out[3]=TIM1->ARR; out[4]=TIM1->CCR1; out[5]=TIM1->CCR2; out[6]=TIM1->CCR3; out[7]=TIM1->BDTR; out[8]=TIM1->CCER; out[9]=TIM1->CR1; out[10]=TIM1->CNT;
    out[11]=TIM8->PSC; out[12]=TIM8->ARR; out[13]=TIM8->CCR1; out[14]=TIM8->CCR2; out[15]=TIM8->CCR3; out[16]=TIM8->BDTR; out[17]=TIM8->CCER; out[18]=TIM8->CR1; out[19]=TIM8->CNT;
}
static void cli_uart_health(uint32_t out[2]) { out[0] = UART_GetDroppedCount(); out[1] = UART_GetTruncatedCount(); }
static void cli_pwm_sysinfo(uint32_t out[4]) { uint32_t psc,tclk; PWM_GetSysInfo(&psc,&tclk); out[0]=SystemCoreClock; out[1]=psc; out[2]=tclk; out[3]=RCC->PLLCFGR; }
static void cli_dbg_regs(uint32_t out[13]) { out[0]=ADC1->CR; out[1]=ADC2->CR; out[2]=TIM1->CR1; out[3]=TIM1->CR2; out[4]=NVIC->ISER[0]; out[5]=NVIC->ISER[1]; out[6]=TIM2->CCR1; out[7]=TIM2->CCR2; out[8]=TIM1->ARR; out[9]=TIM1->BDTR; /* было T2_CCMR1/T2_CCER — нужно для сверки identity */ out[10]=TIM2->SMCR; out[11]=TIM2->CNT; out[12]=CurrentRecon_ValidityMask(); /* было TIM1->CNT: маска покрытия карты 6x2 */ }
static uint32_t cli_pwm_deadtime_reg(void) { return TIM1->BDTR & 0xFFu; }
static void cli_foc_current(int32_t id, int32_t iq) { FOC_SetIdRef(id); FOC_SetIqRef(iq); }
static void cli_vf_status(CLI_VfStatus *out) { out->target=VFC_GetTarget(); out->measured=VFC_GetSpeed(); out->fe=vfc.f_e_hz; out->slip=vfc.f_slip_hz; out->vmag=vfc.voltage_mag; out->boost=vfc.v_boost_pct; out->rated=vfc.rated_freq_hz; }
static void cli_bldc6_status(CLI_Bldc6Status *out) {
    Bldc6Status s;
    BLDC6_GetStatus(&s);
    out->running = s.running; out->mode = s.mode; out->state = s.state;
    out->sector = s.sector; out->phase_mask = s.phase_mask; out->fail_reason = s.fail_reason;
    out->direction = s.direction;
    out->target_duty_permille = s.target_duty_permille;
    out->eff_duty_permille = s.eff_duty_permille;
    out->target_fe_hz = s.target_fe_hz; out->cur_fe_hz = s.cur_fe_hz;
    out->i_limit_ma = s.i_limit_ma; out->i_peak_ma = s.i_peak_ma;
}
static void cli_encoder_status(CLI_EncoderStatus *out) { out->angle=ENC_GetAngle14(); out->speed=ENC_GetSpeed_rpm(); out->period=ENC_GetPeriod_us(); out->pulse=ENC_GetPulseWidth_us(); out->error=ENC_GetError(); out->bad=ENC_GetBadCount(); }
static int8_t cli_autotune_run(CLI_AutotuneKind kind) {
    switch(kind) {
        case CLI_AT_IROT: return Autotune_Irot(); case CLI_AT_INERTIA: return Autotune_Inertia(); case CLI_AT_CH: return Autotune_DetectChannel(); case CLI_AT_CHU: return Autotune_ProbePhase(0u); case CLI_AT_CHV: return Autotune_ProbePhase(1u); case CLI_AT_CHW: return Autotune_ProbePhase(2u); case CLI_AT_IV: return Autotune_MeasureRs_IV(); case CLI_AT_PAIRS: return Autotune_MeasureAllPairs(); case CLI_AT_OEW: return Autotune_MeasureLs_OEW(); case CLI_AT_RR: return Autotune_MeasureRr(); case CLI_AT_NOLOAD: return Autotune_MeasureNoLoad(); case CLI_AT_SCOPE: return Autotune_Scope(); case CLI_AT_LSPOS: return Autotune_MeasureLs_Position(); case CLI_AT_TR: return Autotune_MeasureTr_Step(); default: return Autotune_Idle();
    }
}
static void cli_autotune_abort(uint8_t value) { g_autotune_abort=value; }
static void cli_motor_get(CLI_MotorParams *out) { out->rs=g_motor_params.Rs_mOhm; out->ls=g_motor_params.Ls_uH; out->rr=g_motor_params.Rr_mOhm; out->lm=g_motor_params.Lm_uH; out->tr=g_motor_params.Tr_rotor_us; out->ke=g_motor_params.Ke_mV_per_rpm; out->pairs=g_motor_params.pole_pairs; out->inertia=g_motor_params.J_kg_m2_x1e6; out->measured_mask=g_motor_params.measured_mask; }
static void cli_motor_set(const CLI_MotorParams *in) { g_motor_params.Rs_mOhm=in->rs; g_motor_params.Ls_uH=in->ls; g_motor_params.Rr_mOhm=in->rr; g_motor_params.Lm_uH=in->lm; g_motor_params.Tr_rotor_us=in->tr; g_motor_params.Ke_mV_per_rpm=in->ke; g_motor_params.pole_pairs=(uint8_t)in->pairs; g_motor_params.J_kg_m2_x1e6=in->inertia; g_motor_params.measured_mask=in->measured_mask; }
static void cli_swo_test(uint32_t tick) { SWO_Printf("@SWO:test:tick=%lu\r\n", (unsigned long)tick); }
static void cli_em_stop_state(uint8_t *em_stop1, uint8_t *em_stop2)
{
    *em_stop1 = PWM_EmStop1IsHigh() ? 1u : 0u;
    *em_stop2 = PWM_EmStop2IsHigh() ? 1u : 0u;
}
static bool cli_breakdiag_reset(void)
{
    return BreakDiagnostics_Reset(PWM_IsEnabled() != 0u);
}

static int cli_mapcap_command(const char *line)
{
#if OEW_MAP_CAPTURE
    static uint32_t mapcap_next_id;
    if (strncmp(line,"mcarm=",6)==0) { unsigned int id; if(sscanf(line+6,"%u",&id)!=1) UART_SendStr("err: mcarm=<profile_id>\r\n> "); else { MapCaptureRequest r; if(!MapCaptureProfile_BuildRequest(id,++mapcap_next_id,&r)) UART_SendStr("@MC:ARM:BLOCKED:PROFILE\r\n> "); else { const uint32_t offsets_valid = ADC_OffsetsAreValid() ? 1u : 0u; const MapCaptureStatus arm_rc = MapCapture_Arm(&r); const char *inj_start_rc = (arm_rc == MAP_CAPTURE_OK) ? "0" : ((arm_rc == MAP_CAPTURE_ADC_ARM_FAILED) ? "-1" : "NA"); UART_SendTelemetry("@MC:ARM:cap=%lu:rc=%d:offsets_valid=%lu:inj_start_rc=%s\r\n> ",(unsigned long)r.capture_id,(int)arm_rc,(unsigned long)offsets_valid,inj_start_rc); } } return 1; }

    if (strcmp(line,"mapcap run")==0) { UART_SendTelemetry("@MC:RUN:rc=%d\r\n> ",(int)MapCapture_Run()); return 1; }
    if (strcmp(line,"mapcap drain")==0) { MapCaptureRecord r; unsigned int n=0; while(MapCapture_ConsumeRecord(&r)) { UART_SendTelemetry("@MC:REC:cap=%lu:seq=%lu:raw_ia=%u:raw_ib=%u:raw_ic=%u:raw_ibus=%u:raw_vbus=%u:ia=%ld:ib=%ld:ic=%ld:ibus=%ld:vbus=%ld:ccr1=%u,%u,%u:ccr8=%u,%u,%u:arr=%u:trig=%lu:status=%d:fault=%d\r\n",(unsigned long)r.capture_id,(unsigned long)r.frame.sequence,(unsigned)r.frame.raw_ia,(unsigned)r.frame.raw_ib,(unsigned)r.frame.raw_ic,(unsigned)r.frame.raw_ibus,(unsigned)r.frame.raw_vbus,(long)r.frame.ia_ma,(long)r.frame.ib_ma,(long)r.frame.ic_ma,(long)r.frame.ibus_ma,(long)r.frame.vbus_mv,(unsigned)r.pwm.tim1_ccr[0],(unsigned)r.pwm.tim1_ccr[1],(unsigned)r.pwm.tim1_ccr[2],(unsigned)r.pwm.tim8_ccr[0],(unsigned)r.pwm.tim8_ccr[1],(unsigned)r.pwm.tim8_ccr[2],(unsigned)r.pwm.tim1_arr,(unsigned long)r.pwm.trigger_revision,(int)r.frame.status,(int)r.fault_reason); ++n; } UART_SendTelemetry("@MC:DRAIN:records=%u\r\n> ",n); return 1; }
#if OEW_MAP_L3
    if (strcmp(line,"mapcap identity")==0) {
        /* Диагностика identity-контракта (map_upload FAIL:COMMISSION):
         * печатает ЖИВУЮ identity платы (регистры+оффсеты), чтобы ПК-2 мог
         * перегенерировать oew_map_v2.bin под неё или сверить контракт. */
        OewMapIdentity id;
        if (!MapCapturePort_GetMapIdentity(&id)) {
            UART_SendStr("@MAP:IDENTITY:FAIL\r\n> ");
            return 1;
        }
        UART_SendTelemetry("@MAP:IDENTITY:board=%u:pwm=%lu:arr=%lu:trig=0x%08lX:off=%u:dt=%u:adc_clk=%lu:sample_x2=%u:res=%u:acs=0x%08lX:ccs=0x%08lX\r\n> ",
            (unsigned)id.board_revision,
            (unsigned long)id.pwm_frequency_hz,
            (unsigned long)id.timer_arr,
            (unsigned long)id.adc_trigger_id,
            (unsigned)id.trigger_offset_ticks,
            (unsigned)id.deadtime_ticks,
            (unsigned long)id.adc_clock_hz,
            (unsigned)id.adc_sample_cycles_x2,
            (unsigned)id.adc_resolution,
            (unsigned long)id.adc_config_signature,
            (unsigned long)id.current_calibration_signature);
        return 1;
    }
    if (strncmp(line,"mapcap build=",13)==0) { unsigned int id; if(sscanf(line+13,"%u",&id)!=1) UART_SendStr("err: mapcap build=<profile>\r\n> "); else mapcap_build_and_load(id); return 1; }
    if (strncmp(line,"mapload ",8)==0) {
        /* TZ_MAP_UPLOAD_AND_ADMISSION §2.2: hex upload → decode → commissioning.
         * MUST use the same MapCommissioningOps as mapcap_build_and_load.
         * MUST NOT call CurrentMap_LoadMeasured directly. */
        const char *hex = line + 8;
        size_t hex_len = strlen(hex);
        uint8_t wire[OEW_CURRENT_MAP_WIRE_SIZE];
        OewCurrentMap candidate;
        size_t i;
        int bad_hex = 0;

        /* Reject trailing tokens: exactly 994 hex chars, nothing after. */
        if (hex_len != OEW_CURRENT_MAP_WIRE_SIZE * 2u) {
            UART_SendStr("@MAP:LOAD:FAIL:DECODE\r\n> ");
            return 1;
        }
        /* Parse hex → wire buffer */
        for (i = 0u; i < OEW_CURRENT_MAP_WIRE_SIZE; ++i) {
            unsigned int byte;
            char h = hex[i * 2u];
            char l = hex[i * 2u + 1u];
            /* Validate hex characters */
            if (!((h >= '0' && h <= '9') || (h >= 'a' && h <= 'f') || (h >= 'A' && h <= 'F')) ||
                !((l >= '0' && l <= '9') || (l >= 'a' && l <= 'f') || (l >= 'A' && l <= 'F'))) {
                bad_hex = 1;
                break;
            }
            if (sscanf(hex + i * 2u, "%2x", &byte) != 1) { bad_hex = 1; break; }
            wire[i] = (uint8_t)byte;
        }
        if (bad_hex || !MapArtifact_DecodeBinary(wire, OEW_CURRENT_MAP_WIRE_SIZE, &candidate)) {
            UART_SendStr("@MAP:LOAD:FAIL:DECODE\r\n> ");
            return 1;
        }
        {
            /* Reuse the SAME commissioning ops and callbacks as mapcap_build_and_load. */
            const MapCommissioningOps commissioning_ops = {
                MapCapture_IsActive,
                mapcap_foc_running,
                mapcap_vfc_running,
                mapcap_autotune_active,
                mapcap_pwm_enabled,
                ADC_InjectedIsArmed,
                mapcap_protect_fault,
                MapCapturePort_GetMapIdentity,
                CurrentMap_LoadMeasured,
                CurrentMap_IsReady
            };
            OewMapIdentity upload_identity;
            MapReferenceManifest manifest;
            if (!MapCapturePort_GetMapIdentity(&upload_identity) ||
                !MapCaptureProfile_BuildUploadManifest(&upload_identity, &manifest)) {
                UART_SendStr("@MAP:LOAD:FAIL:COMMISSION\r\n> ");
                return 1;
            }
            if (!MapCommissioning_LoadMeasured(&candidate, &manifest, &commissioning_ops)) {
                UART_SendStr("@MAP:LOAD:FAIL:COMMISSION\r\n> ");
                return 1;
            }
        }
        UART_SendTelemetry("@MAP:LOAD:OK:crc=0x%08lX:cid=0x%08lX\r\n> ",
                           (unsigned long)candidate.crc32,
                           (unsigned long)candidate.provenance.characterization_id);
        return 1;
    }
#endif
    if (strcmp(line,"mapcap abort")==0) { UART_SendTelemetry("@MC:ABORT:rc=%d\r\n> ",(int)MapCapture_Abort()); return 1; }
        if (strcmp(line,"mapcap status")==0) { MapCaptureStats st; MapCapture_GetStats(&st); UART_SendTelemetry("@MC:STATUS:state=%d:term=%d:cap=%lu:frames=%u:dropped=%u:periods=%u:avail=%u:detail=%d:raw_vbus=%u:vbus_mv=%ld:ia_ma=%ld:ib_ma=%ld:ic_ma=%ld:ibus_ma=%ld:adc_status=%d:sector=%u:window=%u\r\n> ",(int)st.state,(int)st.terminal_status,(unsigned long)st.capture_id,(unsigned)st.accepted_frames,(unsigned)st.dropped_records,(unsigned)st.periods_elapsed,(unsigned)st.records_available,(int)st.fault_detail,(unsigned)st.terminal_raw_vbus,(long)st.terminal_vbus_mv,(long)st.terminal_ia_ma,(long)st.terminal_ib_ma,(long)st.terminal_ic_ma,(long)st.terminal_ibus_ma,(int)st.terminal_adc_status,(unsigned)st.terminal_tim1_sector,(unsigned)st.terminal_sample_window); return 1; }

#else
    (void)line;
#endif
    return 0;
}

int main(void) {
    SystemCoreClockUpdate();
    FLASH->ACR = (FLASH->ACR & ~FLASH_ACR_LATENCY) | FLASH_ACR_LATENCY_4WS;
    /* HSI16 включаем и подтверждаем ДО конфигурации PLL. */
    RCC->CR |= RCC_CR_HSION;
    if(clock_wait_set(&RCC->CR, RCC_CR_HSIRDY) != 0) g_clock_fail = 1;
    RCC->CR &= ~RCC_CR_PLLON;
    (void)clock_wait_clear(&RCC->CR, RCC_CR_PLLRDY);   /* PLL выключен до смены параметров */
    RCC->PLLCFGR = (3U  << RCC_PLLCFGR_PLLM_Pos)   /* M=4 */
                 | (85U << RCC_PLLCFGR_PLLN_Pos)   /* N=85 */
                 | (0U  << RCC_PLLCFGR_PLLR_Pos)   /* R=div2 */
                 | RCC_PLLCFGR_PLLREN
                 | (2U  << RCC_PLLCFGR_PLLSRC_Pos); /* PLLSRC=10 = HSI16 (16 МГц):
                       16/4·85/2 = 170 МГц. RM0440 §7.4.4: 00/01 = no clock sent
                       to PLL, 10 = HSI16, 11 = HSE. */
    RCC->CR |= RCC_CR_PLLON;
    if(clock_wait_set(&RCC->CR, RCC_CR_PLLRDY) != 0) {
        g_clock_fail = 1;
        RCC->CR &= ~RCC_CR_PLLON;   /* остаёмся на HSI16 */
    } else {
        RCC->CFGR = (RCC->CFGR & ~RCC_CFGR_SW) | RCC_CFGR_SW_PLL;
        if(clock_wait_set(&RCC->CFGR, RCC_CFGR_SWS_PLL) != 0) {
            g_clock_fail = 1;
            RCC->CR &= ~RCC_CR_PLLON;
        }
    }
    SystemCoreClockUpdate();

    UART_Init();
    UART_SendTelemetry("OEW FOC v0.2 @%luMHz\r\n> ", (unsigned long)(SystemCoreClock / 1000000));
    if(g_clock_fail) {
        UART_SendStr("CLOCK FAIL: PLL not locked, running on HSI16 (16 MHz), power stage disabled\r\n> ");
    }
    SWO_Init();
    /* НЕ выводим в SWO при инициализации: ITM FIFO забивается ДО подключения
     * отладчика → ITM_TCR_BUSY навсегда (OpenOCD не может прочитать TCR).
     * SWO-вывод — только по команде 's', когда TPI уже настроен отладчиком. */
    /* Ревью P1: ошибки инициализации ADC — latched (g_clock_fail), PWM_Enable
     * впоследствии запрещён; не печатать success вслепую. */
    if(ADC_Init() != 0 || ADC_InjectedInit() != 0) {
        g_clock_fail = 1;
        UART_SendStr("ADC INIT FAIL: power stage locked\r\n");
    } else {
        UART_SendStr("ADC OK, injected OK\r\n");
    }
    PWM_Init(); UART_SendStr("PWM OK\r\n");
#if OEW_BENCH_APERTURE
    BenchApertureMarkers_Init();
    UART_SendStr("Bench aperture markers PA4/PA5 ready (no-output)\r\n");
#endif
    CORDIC_Init(); UART_SendStr("CORDIC OK\r\n");
    PROTECT_Init(); UART_SendTelemetry("PROTECT OK:IMAX_MA=%lu\r\n", (unsigned long)PROTECT_GetIMaxMa());
    FOC_Init(); UART_SendStr("FOC init OK\r\n");
    Autotune_Init();
    /* Autotune_Init() очищает MotorParams; FOC остаётся источником истины
     * для default pole_pairs и сразу восстанавливает зеркало. */
    (void)FOC_SetPolePairs(FOC_GetPolePairs());
    UART_SendStr("Autotune OK\r\n");
    ENC_Init();      UART_SendStr("Encoder OK\r\n");
    VFC_Init();      UART_SendStr("V/f Ctrl OK\r\n");
    BLDC6_Init();    UART_SendStr("BLDC 6-step OK\r\n");
    if(MapCapturePort_Init()) UART_SendStr("MapCapture port OK\r\n");
    else UART_SendStr("MapCapture port FAIL\r\n");
    /* Direct-SD break IRQ terminal stop outranks TIM6/foreground. */
    NVIC_SetPriority(TIM1_BRK_TIM15_IRQn, 0);
    NVIC_SetPriority(TIM8_BRK_IRQn, 0);
    NVIC_EnableIRQ(TIM1_BRK_TIM15_IRQn);
    NVIC_EnableIRQ(TIM8_BRK_IRQn);
    NVIC_SetPriority(TIM1_UP_TIM16_IRQn, 2);

    NVIC_EnableIRQ(TIM1_UP_TIM16_IRQn);   /* UIF → MapCapture_OnPeriod */
    /* SysTick ДО TIM6 (ревью main.c, п.4): TIM6 ISR использует sys_tick_ms —
     * иначе первые миллисекунды после старта TIM6 читают sys_tick_ms=0. */
    /* EI_Diag_Init ДО TIM6: иначе ISR 1 кГц успевает позвать PushSample,
     * пока EI_Diag_Init ещё делает memset контекста. */
    (void)EI_Diag_Init(&ei_diag_ctx, &ei_diag_cfg);
    RunMon_Init(&runmon_ctx, NULL);
    SysTick_Config(SystemCoreClock / 1000U);
    NVIC_SetPriority(SysTick_IRQn, 3);  /* ниже ADC(0)/TIM2(1)/TIM6(2) — п.17 */
    TIM6_Init_1kHz();
    IWDG_Init();      /* дельта OEW: watchdog от зависания MCU */
    NVIC_SetPriority(ADC1_2_IRQn, 0);
    NVIC_EnableIRQ(ADC1_2_IRQn);
    NVIC_SetPriority(ADC3_IRQn, 0);
    NVIC_EnableIRQ(ADC3_IRQn);
    NVIC_SetPriority(ADC4_IRQn, 0);
    NVIC_EnableIRQ(ADC4_IRQn);
    print_help();
    UART_SendStr("> ");
    uint32_t last_telem_ms = 0;
    CLI_State cli_state = {0};
    memcpy(cli_state.run_id, "UNSET", sizeof("UNSET"));
    const CLI_Ops cli_ops = {
        .send = UART_SendStr,
        .send_telem = UART_SendTelemetry,
        .send_dbg = cli_send_dbg,
        .send_dbg_fmt = cli_send_dbg_fmt,
        .print_help = print_help,
        .swo_test = cli_swo_test,
        .tick_ms = cli_tick_ms,
        .adc_start = ADC_StartConversion,
        .adc_raw = cli_adc_raw,
        .adc_offsets = cli_adc_offsets,
        .adc_calibrate_256 = ADC_CalibrateOffsets_256,
        .adc_calibrate_vbus = ADC_CalibrateVbusOffset,
        .adc_ci_window = cli_adc_ci_window,
        .adc_calibrate = ADC_CalibrateOffsets,
        .adc_irq_disable = cli_adc_irq_disable,
        .adc_irq_enable = cli_adc_irq_enable,
        .adc_diag = cli_adc_diag,
        .adc_counts = cli_adc_counts,
        .uart_health = cli_uart_health,
        .pwm_is_enabled = PWM_IsEnabled,
        .pwm_status = cli_pwm_status,
        .pwm_set_debug = PWM_DebugSetModulation,
        .pwm_dump = cli_pwm_dump,
        .pwm_dump8 = cli_pwm_dump8,
        .pwm_full_dump = cli_pwm_full,
        .pwm_sysinfo = cli_pwm_sysinfo,
        .dbg_regs = cli_dbg_regs,
        .pwm_set_deadtime = PWM_SetDeadTime_ns,
        .pwm_deadtime_reg = cli_pwm_deadtime_reg,
        .pwm_align_start = PWM_AlignApertureStart,
        .pwm_align_set_vector = PWM_AlignApertureSetVector,
        .pwm_align_stop = PWM_AlignApertureStop,
#if OEW_BENCH_APERTURE
        .pwm_bench_start = PWM_BenchApertureStart,
        .pwm_bench_set_vector = PWM_BenchApertureSetVector,
        .pwm_bench_stop = PWM_BenchApertureStop,
#endif
        .foc_start = FOC_Start,
        .foc_stop = FOC_Stop,
        .foc_is_running = FOC_IsRunning,
        .foc_set_speed = FOC_SetSpeed,
        .foc_get_speed = FOC_GetSpeed,
        .foc_set_current = cli_foc_current,
        .foc_set_pole_pairs = FOC_SetPolePairs,
        .foc_set_vdc_mv = FOC_SetVdcMv,
        .foc_set_base_speed = FOC_SetBaseSpeed,
        .foc_set_params = FOC_SetMotorParams,
        .foc_get_params = FOC_GetMotorParams,
        .foc_sigma_l = FOC_GetSigmaL_uH,
        .foc_set_pi = FOC_SetPIGains,
        .foc_params_applied = FOC_IsParamsApplied,
        .foc_vbus_mv = ADC_GetVbus_mV,
        .fault_is_active = PROTECT_IsFault,
        .fault_reason = PROTECT_GetFaultReason,
        .fault_request_clear = (int (*)(void))PROTECT_RequestClear,
        .em_stop_state = cli_em_stop_state,
        .breakdiag_get = BreakDiagnostics_Get,
        .breakdiag_reset = cli_breakdiag_reset,
        .vf_start = VFC_Start,
        .vf_stop = VFC_Stop,
        .vf_is_running = VFC_IsRunning,
        .vf_status = cli_vf_status,
        .vf_set_params = VFC_SetVfParams,
        .trig_high = TRIG_High,
        .trig_low = TRIG_Low,
        .encoder_status = cli_encoder_status,
        .autotune_run = cli_autotune_run,
        .autotune_abort_set = cli_autotune_abort,
        .autotune_print_curve = Autotune_PrintCurve,
        .autotune_print_params = Autotune_PrintParams,
        .autotune_print_stats = Autotune_PrintStats,
        .autotune_calc_pi = Autotune_CalcPI,
        .autotune_last_pi = Autotune_GetLastPI,
        .motor_get = cli_motor_get,
        .motor_set = cli_motor_set,
        .mapcap_command = cli_mapcap_command,
        .bldc6_start_ol = BLDC6_StartOpenLoop,
        .bldc6_start_enc = BLDC6_StartEncoder,
        .bldc6_stop = BLDC6_Stop,
        .bldc6_is_running = BLDC6_IsRunning,
        .bldc6_set_duty = BLDC6_SetDutyPermille,
        .bldc6_set_fe = BLDC6_SetOpenLoopFeHz,
        .bldc6_set_ilim = BLDC6_SetCurrentLimitMa,
        .bldc6_set_dir = BLDC6_SetDirection,
        .bldc6_status = cli_bldc6_status
    };
    while(1) {
        {
            RunMonSnapshot rms;
            RunMon_Snapshot(&runmon_ctx, &rms);
            if (rms.state != runmon_last_state) {
                runmon_last_state = rms.state;
                UART_SendTelemetry("@RS:st=%u:cyc=%lu:run=%lu:stall=%lu:ovl=%lu:i2t=%lu\r\n",
                    (unsigned)rms.state, (unsigned long)rms.cycles, (unsigned long)rms.run_ms,
                    (unsigned long)rms.stall_ms_total, (unsigned long)rms.overload_ms,
                    (unsigned long)(rms.i2t_ma2ms / 1000000000ULL));
            }
        }
        if (EI_Diag_Poll(&ei_diag_ctx, EI_Diag_RuleBackend, NULL, &ei_diag_status) &&
            ei_diag_status.level != ei_diag_last_level) {
            ei_diag_last_level = ei_diag_status.level;
            UART_SendTelemetry("@EID:lvl=%u:cls=%u:anom=%ld:fconf=%ld:win=%lu:drp=%lu:err=%lu\r\n",
                (unsigned)ei_diag_status.level, (unsigned)ei_diag_status.last_class_id,
                (long)(ei_diag_status.last_anomaly * 1000.0f), (long)(ei_diag_status.last_fault_conf * 1000.0f),
                (unsigned long)ei_diag_status.windows_evaluated,
                (unsigned long)ei_diag_status.dropped_samples,
                (unsigned long)ei_diag_status.backend_errors);
        }
#if OEW_MAP_CAPTURE && OEW_MAP_L3
        char linebuf[1024];   /* mapload: 8 + 994 hex + NUL */
#else
        char linebuf[64];
#endif
        int rc = UART_ReadLine(linebuf, sizeof(linebuf));
                if(rc > 0) {
            cli_state.vflog_period_ms = vflog_period_ms;
            cli_state.vflog_last_ms = vflog_last_ms;
            int cli_rc = CLI_ProcessLine(linebuf, &cli_ops, &cli_state);

            vflog_period_ms = cli_state.vflog_period_ms;
            vflog_last_ms = cli_state.vflog_last_ms;
            if(cli_rc == CLI_EXIT_LOOP) break;
        } else if(rc < 0) UART_SendStr("line overflow\r\n> ");

        if(cli_state.adc_stream_period_ms > 0 && (sys_tick_ms - cli_state.adc_stream_last_ms) >= cli_state.adc_stream_period_ms) {
            cli_state.adc_stream_last_ms = sys_tick_ms; ADC_StartConversion();
            UART_SendTelemetry("@ADC:IA=%u:IB=%u:IC=%u:IBUS=%u:VBUS=%u\r\n", ADC_GetRawIa(), ADC_GetRawIb(), ADC_GetRawIc(), ADC_GetRawIbus(), ADC_GetRawVbus());
        }
        if(cli_state.adc_stream_period_ms == 0 && (sys_tick_ms - last_telem_ms) >= 100) {
            last_telem_ms = sys_tick_ms;
            if(VFC_IsRunning()) {
                UART_SendTelemetry("@VF:target=%ld:meas=%ld:fe=%ld:fslip=%ld:vmag=%ld:em_stop1=%u:em_stop2=%u\r\n",
                    (long)VFC_GetTarget(), (long)VFC_GetSpeed(),
                    (long)vfc.f_e_hz, (long)vfc.f_slip_hz, (long)vfc.voltage_mag,
                    (unsigned)(PWM_EmStop1IsHigh() ? 1u : 0u),
                    (unsigned)(PWM_EmStop2IsHigh() ? 1u : 0u));
            } else if(BLDC6_IsRunning()) {
                Bldc6Status b6s;
                BLDC6_GetStatus(&b6s);
                UART_SendTelemetry("@BLDC6:SEC=%u:MASK=%u:DUTY=%u/%u:FE=%ld:IA=%ld:IB=%ld:IC=%ld:IBUS=%ld:VBUS=%ld:RPM=%ld\r\n",
                    (unsigned)b6s.sector, (unsigned)b6s.phase_mask,
                    (unsigned)b6s.eff_duty_permille, (unsigned)b6s.target_duty_permille,
                    (long)b6s.cur_fe_hz,
                    (long)ADC_GetIa_mA(), (long)ADC_GetIb_mA(), (long)ADC_GetIc_mA(),
                    (long)ADC_GetIbus_mA(), (long)ADC_GetVbus_mV(),
                    (long)ENC_GetSpeed_rpm());
            } else {
                AdcFrame telem_frame = {0};
                (void)ADC_GetLatestFrame(&telem_frame);
                /* Короткий пакет: mu ДО сжатия vs фактические CCR (после сжатия). */
                UART_SendTelemetry("@MU:mu=%ld:ccr=%u,%u,%u:vbus=%ld\r\n",
                                   (long)FOC_GetModUInternal(),
                                   (unsigned)TIM1->CCR1, (unsigned)TIM1->CCR2,
                                   (unsigned)TIM1->CCR3, (long)ADC_GetVbus_mV());
                /* Contract-строка baseline: только checked-sender — при
                 * длине > UART_TELEMETRY_BUF_SIZE пакет отбрасывается целиком
                 * (счётчик uart_trunc виден в `sysinfo`). Формат — общий с
                 * тестом бюджета (src/telemetry_format.h). */
                UART_SendTelemetryChecked(
                    FOC_TELEMETRY_FMT,
                    (unsigned long)sys_tick_ms, cli_state.run_id,
                    (unsigned long)CurrentMap_GetCrc32(), ADC_GetIa_mA(), ADC_GetIb_mA(), ADC_GetIc_mA(), ADC_GetIbus_mA(),
                    FOC_GetIdMeasured_mA(), FOC_GetIqMeasured_mA(),
                    FOC_GetIdRef_mA(), FOC_GetIqRef_mA(), ADC_GetVbus_mV(),
                    (unsigned)FOC_GetState(), (long)FOC_GetMeasSpeedRPM(),
                    (long)FOC_GetThetaMilliRad(),
                    (unsigned)telem_frame.tim1_sector,
                    (unsigned)telem_frame.sample_window,
                    (unsigned)TIM1->CCR1, (unsigned)TIM1->CCR2, (unsigned)TIM1->CCR3,
                    (unsigned)telem_frame.status,
                    PROTECT_IsFault(), PROTECT_GetFaultReason(),
                    FOC_GetStartupFailReason(), FOC_IsRunning(),
                    (unsigned)(PWM_EmStop1IsHigh() ? 1u : 0u),
                    (unsigned)(PWM_EmStop2IsHigh() ? 1u : 0u),
                    (long)FOC_GetIdInternal(),
                    (long)FOC_GetVdInternal(), (long)FOC_GetVqInternal(),
                    (long)FOC_GetModUInternal(),
                    (int)AT_TrIsFromMeasurement(g_motor_params.measured_mask),
                    (long)FOC_GetSlipHz(), (long)FOC_GetFeHz(),
                    (int)FOC_GetObserverValid(),
                    (unsigned long)FOC_GetStaleCycles());
                /* Диагностика скольжения: видно, что именно обнуляет slip. */
                UART_SendTelemetry("@SLIP:tr_meas=%d:mask=0x%lX:id_ma=%ld\r\n",
                                   (int)AT_TrIsFromMeasurement(g_motor_params.measured_mask),
                                   (unsigned long)g_motor_params.measured_mask,
                                   (long)FOC_GetIdMeasured_mA());
            }
        }
    }
}
