#include "adc.h"
#include "pwm.h"
#include "stm32g474xx.h"

/* TIM1 TRGO is JEXTSEL=0 on STM32G474 ADC1/2 and ADC3/4/5 injected groups
 * (RM0440 Table 169, stm32g4xx_ll_adc.h LL_ADC_INJ_TRIG_EXT_TIM1_TRGO). */
#define ADC_INJ_TRGO_SEL              0u
#define ADC_INJ_RISING_EDGE           1u
#define ADC_DUAL_INJ_SIMULT           (ADC_CCR_DUAL_2 | ADC_CCR_DUAL_0)

/* OEW_ADC_SKIP_IBUS=1 (build-time): канал Ibus ещё не применяется.
 * Калибровка нуля покрывает только Ia/Ib/Ic; ibus_ma принудительно 0
 * (raw_ibus в кадрах/телеметрии остаётся сырым). */
#ifndef OEW_ADC_SKIP_IBUS
#define OEW_ADC_SKIP_IBUS             0
#endif

/* OEW_ADC_REG_OVERSAMPLE (build-time, 0=off): аппаратное oversampling регулярной
 * группы. 16 -> OVSR=011 (16 выборок), сдвиг OVSS=4 -> результат снова 12-бит.
 * Инжектированная группа (токи в FOC, TIM1_TRGO) не затрагивается.
 * Время одной regular-выборки: 16 x (640.5+12.5) тактов @42.5 МГц ~ 246 мкс. */
#ifndef OEW_ADC_REG_OVERSAMPLE
#define OEW_ADC_REG_OVERSAMPLE        0
#endif

/* OEW_ADC_OFFSETS_FLASH (build-time, 0=off): сохранять смещения нуля Ia/Ib/Ic(/Ibus)
 * в последнюю страницу флеша (банк 2, стр. 127 = 0x0807F800, 2 КБ, резерв в
 * linker.ld) и восстанавливать их при ADC_Init(). Формат: magic 'OEWA', слова
 * смещений, CRC32. Конфигурация банка: DBANK=1 (dual-bank), RWW: пишем банк 2,
 * исполняемся из банк 1. */
#ifndef OEW_ADC_OFFSETS_FLASH
#define OEW_ADC_OFFSETS_FLASH         0
#endif

#define ADC_RAW_SAT_LOW               1u
#define ADC_RAW_SAT_HIGH              4094u

/* All four current channels (Ia, Ib, Ic, Ibus) are identical bipolar INA240A1
 * stages biased at VDDA/2 (raw ~ 2048); both rails indicate saturation. */
static bool adc_bipolar_sample_is_usable(uint16_t raw)
{
    return raw > ADC_RAW_SAT_LOW && raw < ADC_RAW_SAT_HIGH;
}

static bool adc_vbus_sample_is_usable(uint16_t raw)
{
    /* VBUS is a unipolar 1:125 divider on PC4. Only the high rail
     * (raw >= 4094) indicates saturation. */
    return raw < ADC_RAW_SAT_HIGH;
}

static bool adc_any_injected_active(void)
{
    return ((ADC1->CR & ADC_CR_JADSTART) != 0u) ||
           ((ADC2->CR & ADC_CR_JADSTART) != 0u) ||
           ((ADC3->CR & ADC_CR_JADSTART) != 0u) ||
           ((ADC4->CR & ADC_CR_JADSTART) != 0u);
}

/* A seqlock protects frame readers from observing a partial ISR update. */
static volatile uint32_t frame_lock;
static volatile uint32_t frame_sequence;
static volatile AdcFrame latest_frame;
static volatile AdcStats adc_stats;

static volatile uint16_t offset_ia;
static volatile uint16_t offset_ib;
static volatile uint16_t offset_ic;
static volatile uint16_t offset_ibus;
static volatile uint16_t offset_vbus;
static volatile uint8_t offsets_valid;
static volatile uint8_t vbus_offset_valid;
static volatile uint8_t control_admitted;
static volatile uint8_t expected_sector;
static volatile uint8_t expected_window;
static volatile uint8_t expected_window_valid;

/* Two-pair frame staging (ADC1+ADC2 and ADC3+ADC4, priority 0, non-preempting). */
static volatile uint8_t pair12_ready;
static volatile uint8_t pair34_ready;
static volatile uint8_t adc3_ready;
static volatile uint8_t adc4_ready;
static volatile uint16_t staged_raw_ia;
static volatile uint16_t staged_raw_ib;
static volatile uint16_t staged_raw_ic;
static volatile uint16_t staged_raw_ibus;
static volatile uint16_t staged_raw_vbus;

#if OEW_ADC_OFFSETS_FLASH && !defined(ADC_HOST_TEST)
#ifndef OEW_ADC_OFFSETS_FLASH_ADDR
#define OEW_ADC_OFFSETS_FLASH_ADDR    0x0807F800u
#endif
#define ADC_OFFS_FLASH_MAGIC          0x4F455741u  /* "OEWA" */
#define ADC_OFFS_FLASH_ERR_MASK       (FLASH_SR_OPERR | FLASH_SR_PROGERR | FLASH_SR_WRPERR | \
                                       FLASH_SR_PGAERR | FLASH_SR_SIZERR | FLASH_SR_PGSERR | \
                                       FLASH_SR_MISERR | FLASH_SR_FASTERR | FLASH_SR_RDERR | \
                                       FLASH_SR_OPTVERR)

static uint32_t adc_offs_flash_crc32(const uint32_t *w, uint32_t n)
{
    uint32_t crc = 0xFFFFFFFFu;
    for (uint32_t i = 0u; i < n; ++i) {
        uint32_t x = w[i];
        for (uint32_t b = 0u; b < 32u; ++b) {
            const uint32_t mix = (crc ^ x) & 1u;
            crc >>= 1;
            if (mix != 0u) crc ^= 0xEDB88320u;
            x >>= 1;
        }
    }
    return ~crc;
}

static void adc_offs_flash_clear_sr(void)
{
    FLASH->SR = FLASH_SR_EOP | ADC_OFFS_FLASH_ERR_MASK;
}

static int adc_offs_flash_wait(void)
{
    uint32_t n = 20000000u;
    while ((FLASH->SR & FLASH_SR_BSY) != 0u) {
        if (n-- == 0u) return -1;
    }
    return ((FLASH->SR & ADC_OFFS_FLASH_ERR_MASK) != 0u) ? -1 : 0;
}

static int adc_offsets_flash_save(void)
{
    uint32_t rec[4];
    int rc = 0;

    rec[0] = ADC_OFFS_FLASH_MAGIC;
    rec[1] = (uint32_t)offset_ia | ((uint32_t)offset_ib << 16);
    rec[2] = (uint32_t)offset_ic | ((uint32_t)offset_ibus << 16);
    rec[3] = adc_offs_flash_crc32(rec, 3u);

    __disable_irq();
    if ((FLASH->CR & FLASH_CR_LOCK) != 0u) {
        FLASH->KEYR = 0x45670123u;
        FLASH->KEYR = 0xCDEF89ABu;
    }
    if ((FLASH->CR & FLASH_CR_LOCK) != 0u) {
        rc = -1;
    }
    if (rc == 0) {
        adc_offs_flash_clear_sr();
        FLASH->CR = FLASH_CR_PER | FLASH_CR_BKER | (127u << FLASH_CR_PNB_Pos);
        FLASH->CR |= FLASH_CR_STRT;
        if (adc_offs_flash_wait() != 0) rc = -2;
        FLASH->CR &= ~(FLASH_CR_PER | FLASH_CR_BKER | FLASH_CR_PNB_Msk);
    }
    if (rc == 0) {
        adc_offs_flash_clear_sr();
        for (uint32_t i = 0u; i < 2u; ++i) {
            FLASH->CR |= FLASH_CR_PG;
            *(volatile uint32_t *)(OEW_ADC_OFFSETS_FLASH_ADDR + i * 8u) = rec[2u * i];
            *(volatile uint32_t *)(OEW_ADC_OFFSETS_FLASH_ADDR + i * 8u + 4u) = rec[2u * i + 1u];
            __DSB();
            if (adc_offs_flash_wait() != 0) rc = -3;
            FLASH->CR &= ~FLASH_CR_PG;
            if (rc != 0) break;
        }
    }
    if (rc == 0) {
        __DSB();
        __ISB();
        for (uint32_t i = 0u; i < 4u; ++i) {
            if (*(volatile uint32_t *)(OEW_ADC_OFFSETS_FLASH_ADDR + i * 4u) != rec[i]) rc = -4;
        }
    }
    adc_offs_flash_clear_sr();
    FLASH->CR |= FLASH_CR_LOCK;
    __enable_irq();
    return rc;
}

static int adc_offsets_flash_load(void)
{
    uint32_t rec[4];
    for (uint32_t i = 0u; i < 4u; ++i)
        rec[i] = *(volatile uint32_t *)(OEW_ADC_OFFSETS_FLASH_ADDR + i * 4u);
    if (rec[0] != ADC_OFFS_FLASH_MAGIC) return -1;
    if (adc_offs_flash_crc32(rec, 3u) != rec[3]) return -1;

    const uint32_t ia = rec[1] & 0xFFFFu;
    const uint32_t ib = rec[1] >> 16;
    const uint32_t ic = rec[2] & 0xFFFFu;
    const uint32_t ibus = rec[2] >> 16;
    if (ia < ADC_BIPOLAR_ZERO_MIN_RAW || ia > ADC_BIPOLAR_ZERO_MAX_RAW) return -1;
    if (ib < ADC_BIPOLAR_ZERO_MIN_RAW || ib > ADC_BIPOLAR_ZERO_MAX_RAW) return -1;
    if (ic < ADC_BIPOLAR_ZERO_MIN_RAW || ic > ADC_BIPOLAR_ZERO_MAX_RAW) return -1;
#if !OEW_ADC_SKIP_IBUS
    if (ibus < ADC_BIPOLAR_ZERO_MIN_RAW || ibus > ADC_BIPOLAR_ZERO_MAX_RAW) return -1;
#endif
    offset_ia = (uint16_t)ia;
    offset_ib = (uint16_t)ib;
    offset_ic = (uint16_t)ic;
#if OEW_ADC_SKIP_IBUS
    offset_ibus = 0u;
    (void)ibus;
#else
    offset_ibus = (uint16_t)ibus;
#endif
    offsets_valid = 1u;
    return 0;
}
#else
#define adc_offsets_flash_load() ((void)0)
#define adc_offsets_flash_save() (0)
#endif

#ifdef ADC_HOST_TEST
extern void ADC_HostWaitHook(volatile uint32_t *reg, uint32_t mask);
#define ADC_WAIT_HOOK(reg, mask) ADC_HostWaitHook((reg), (mask))
#else
#define ADC_WAIT_HOOK(reg, mask) do { } while (0)
#endif

static int adc_wait_set(volatile uint32_t *reg, uint32_t mask)
{
    uint32_t n = ADC_WAIT_CYCLES;
    while (((*reg & mask) == 0u) && (n != 0u)) { ADC_WAIT_HOOK(reg, mask); --n; }
    return (n == 0u) ? -1 : 0;
}

static int adc_wait_clear(volatile uint32_t *reg, uint32_t mask)
{
    uint32_t n = ADC_WAIT_CYCLES;
    while (((*reg & mask) != 0u) && (n != 0u)) { ADC_WAIT_HOOK(reg, mask); --n; }
    return (n == 0u) ? -1 : 0;
}

static int32_t calc_phase_ma(uint16_t raw, uint16_t offset)
{
    const int32_t diff = (int32_t)raw - (int32_t)offset;
    return (int32_t)(((int64_t)diff * ADC_VREF_MV * 1000000LL) /
                     ((int64_t)ADC_MAX_CODE * ADC_PHASE_UV_PER_A));
}

int32_t ADC_VbusMvFromRaw(uint16_t raw, uint16_t offset)
{
    const int32_t diff = ((int32_t)raw - (int32_t)offset) * (int32_t)ADC_VBUS_DIVIDER;

    if (diff <= 0) return 0;
    return (int32_t)(((int64_t)diff * ADC_VREF_MV) / ADC_MAX_CODE);
}

static int32_t calc_vbus_mv(uint16_t raw)
{
    return ADC_VbusMvFromRaw(raw, vbus_offset_valid ? offset_vbus : 0u);
}

static uint32_t adc_timestamp_cycles(void)
{
    return DWT->CYCCNT;
}

static void adc_publish(const AdcFrame *frame)
{
    AdcFrame local = *frame;

    frame_lock++;             /* odd: write in progress */
    __DMB();
    local.sequence = ++frame_sequence;
    latest_frame = local;
    __DMB();
    frame_lock++;             /* even: coherent frame available */
}

static void adc_publish_error(AdcFrameStatus status)
{
    AdcFrame frame;

    frame.raw_ia = 0u;
    frame.raw_ib = 0u;
    frame.raw_ic = 0u;
    frame.raw_ibus = 0u;
    frame.raw_vbus = 0u;
    frame.ia_ma = 0;
    frame.ib_ma = 0;
    frame.ic_ma = 0;
    frame.ibus_ma = 0;
    frame.vbus_mv = 0;
    frame.timestamp_cycles = adc_timestamp_cycles();
    frame.tim1_sector = expected_sector;
    frame.sample_window = expected_window;
    frame.status = status;
    adc_stats.invalid_frames++;
    adc_publish(&frame);
}

static void adc_reset_staging(void)
{
    pair12_ready = 0u;
    pair34_ready = 0u;
    adc3_ready = 0u;
    adc4_ready = 0u;
}

static void adc_clear_injected_flags(void)
{
    const uint32_t mask = ADC_ISR_JEOS | ADC_ISR_JQOVF | ADC_ISR_OVR;
    ADC1->ISR = mask;
    ADC2->ISR = mask;
    ADC3->ISR = mask;
    ADC4->ISR = mask;
}

static int adc_disable(ADC_TypeDef *adc)
{
    if ((adc->CR & ADC_CR_ADEN) == 0u) return 0;
    if (adc->CR & (ADC_CR_ADSTART | ADC_CR_JADSTART)) return -1;
    adc->CR |= ADC_CR_ADDIS;
    return adc_wait_clear(&adc->CR, ADC_CR_ADEN);
}

static int adc_calibrate_hw(ADC_TypeDef *adc)
{
    adc->CR &= ~ADC_CR_DEEPPWD;
    adc->CR |= ADC_CR_ADVREGEN;

    /* Datasheet regulator startup delay. The loop is only used at boot. */
    for (volatile uint32_t n = ADC_WAIT_CYCLES / 10u; n != 0u; --n) { }

    adc->CR |= ADC_CR_ADCAL;
    return adc_wait_clear(&adc->CR, ADC_CR_ADCAL);
}

static int adc_enable(ADC_TypeDef *adc)
{
    adc->ISR = ADC_ISR_ADRDY;
    adc->CR |= ADC_CR_ADEN;
    return adc_wait_set(&adc->ISR, ADC_ISR_ADRDY);
}

static void adc_set_sample_time(ADC_TypeDef *adc, uint32_t channel)
{
    /* SMP = 0b111 = 640.5 ADC clock cycles (15.07 us at 42.5 MHz). */
    if (channel <= 9u) {
        const uint32_t shift = channel * 3u;
        adc->SMPR1 = (adc->SMPR1 & ~(7u << shift)) | (7u << shift);
    } else {
        const uint32_t shift = (channel - 10u) * 3u;
        adc->SMPR2 = (adc->SMPR2 & ~(7u << shift)) | (7u << shift);
    }
}

static uint32_t adc_jsqr(uint32_t jl, uint32_t q1, uint32_t q2, uint32_t q3)
{
    return (jl << ADC_JSQR_JL_Pos) |
           (ADC_INJ_TRGO_SEL << ADC_JSQR_JEXTSEL_Pos) |
           (ADC_INJ_RISING_EDGE << ADC_JSQR_JEXTEN_Pos) |
           (q1 << ADC_JSQR_JSQ1_Pos) |
           (q2 << ADC_JSQR_JSQ2_Pos) |
           (q3 << ADC_JSQR_JSQ3_Pos);
}

static int adc_regular_read(ADC_TypeDef *adc, uint32_t channel, uint16_t *out)
{
#ifdef ADC_HOST_TEST
    extern int ADC_HostRegularRead(ADC_TypeDef *adc, uint32_t channel,
                                   uint16_t *out);
    if (adc_any_injected_active()) return -1;
    return ADC_HostRegularRead(adc, channel, out);
#else
    uint32_t n;

    if (adc_any_injected_active()) return -1;
    if ((adc->CR & ADC_CR_ADSTART) != 0u) return -1;

    adc->SQR1 = channel << ADC_SQR1_SQ1_Pos;
    adc->ISR = ADC_ISR_EOC | ADC_ISR_EOS | ADC_ISR_OVR;
    adc->CR |= ADC_CR_ADSTART;

    n = ADC_WAIT_CYCLES;
    while ((adc->ISR & ADC_ISR_EOC) == 0u) {
        if (n-- == 0u) {
            adc_stats.timeout_count++;
            adc->CR |= ADC_CR_ADSTP;
            (void)adc_wait_clear(&adc->CR, ADC_CR_ADSTP);
            return -1;
        }
    }
    *out = (uint16_t)adc->DR;
    return 0;
#endif
}

static void adc_stop_regular(ADC_TypeDef *adc)
{
    if (adc->CR & ADC_CR_ADSTART) {
        adc->CR |= ADC_CR_ADSTP;
        if (adc_wait_clear(&adc->CR, ADC_CR_ADSTP) != 0) {
            adc_stats.timeout_count++;
        }
    }
}

int ADC_Init(void)
{
    RCC->AHB2ENR |= (RCC_AHB2ENR_ADC12EN | RCC_AHB2ENR_ADC345EN);
    (void)RCC->AHB2ENR;

    if (adc_disable(ADC1) != 0 || adc_disable(ADC2) != 0 ||
        adc_disable(ADC3) != 0 || adc_disable(ADC4) != 0) {
        return -1;
    }

    RCC->AHB2RSTR |= (RCC_AHB2RSTR_ADC12RST | RCC_AHB2RSTR_ADC345RST);
    RCC->AHB2RSTR &= ~(RCC_AHB2RSTR_ADC12RST | RCC_AHB2RSTR_ADC345RST);

    /* CKMODE=11: HCLK/4 = 42.5 MHz on both ADC12 and ADC345.
     * DUAL is set only by ADC_InjectedInit while all four ADCs are disabled. */
    ADC12_COMMON->CCR = (3u << ADC_CCR_CKMODE_Pos);
    ADC345_COMMON->CCR = (3u << ADC_CCR_CKMODE_Pos);

    ADC1->CR = 0u;  ADC2->CR = 0u;  ADC3->CR = 0u;  ADC4->CR = 0u;
    ADC1->CFGR = 0u; ADC2->CFGR = 0u; ADC3->CFGR = 0u; ADC4->CFGR = 0u;
    ADC1->CFGR2 = 0u; ADC2->CFGR2 = 0u; ADC3->CFGR2 = 0u; ADC4->CFGR2 = 0u;
#if OEW_ADC_REG_OVERSAMPLE == 16
    {
        const uint32_t ovs16 = ADC_CFGR2_ROVSE |
                               (3u << ADC_CFGR2_OVSR_Pos) |   /* 011 = 16x */
                               (4u << ADC_CFGR2_OVSS_Pos);    /* >>4 -> 12 бит */
        ADC1->CFGR2 = ovs16; ADC2->CFGR2 = ovs16;
        ADC3->CFGR2 = ovs16; ADC4->CFGR2 = ovs16;
    }
#elif OEW_ADC_REG_OVERSAMPLE != 0
#error "OEW_ADC_REG_OVERSAMPLE: поддерживается только 0 или 16"
#endif
    ADC1->SMPR1 = ADC1->SMPR2 = 0u;
    ADC2->SMPR1 = ADC2->SMPR2 = 0u;
    ADC3->SMPR1 = ADC3->SMPR2 = 0u;
    ADC4->SMPR1 = ADC4->SMPR2 = 0u;

    adc_set_sample_time(ADC1, ADC_CH_IA);
    adc_set_sample_time(ADC2, ADC_CH_IB);
    adc_set_sample_time(ADC2, ADC_CH_VBUS);
    adc_set_sample_time(ADC3, ADC_CH_IC);
    adc_set_sample_time(ADC4, ADC_CH_IBUS);

    if (adc_calibrate_hw(ADC1) != 0 || adc_calibrate_hw(ADC2) != 0 ||
        adc_calibrate_hw(ADC3) != 0 || adc_calibrate_hw(ADC4) != 0) {
        return -1;
    }

    frame_lock = 0u;
    frame_sequence = 0u;
    offsets_valid = 0u;
    control_admitted = 0u;
    expected_window_valid = 0u;
    expected_sector = 0u;
    expected_window = 0u;
    adc_reset_staging();
    adc_stats.valid_frames = 0u;
    adc_stats.invalid_frames = 0u;
    adc_stats.jeos_count = 0u;
    adc_stats.ovr_count = 0u;
    adc_stats.jqovf_count = 0u;
    adc_stats.desync_count = 0u;
    adc_stats.timeout_count = 0u;
    adc_stats.calibration_fail_count = 0u;

    (void)adc_offsets_flash_load();
    adc_publish_error(ADC_FRAME_NOT_ARMED);
    return 0;
}

int ADC_InjectedInit(void)
{
    if ((ADC1->CR & ADC_CR_ADEN) != 0u || (ADC2->CR & ADC_CR_ADEN) != 0u ||
        (ADC3->CR & ADC_CR_ADEN) != 0u || (ADC4->CR & ADC_CR_ADEN) != 0u) {
        return -1;
    }

    adc_set_sample_time(ADC1, ADC_CH_IA);
    adc_set_sample_time(ADC2, ADC_CH_IB);
    adc_set_sample_time(ADC2, ADC_CH_VBUS);
    adc_set_sample_time(ADC3, ADC_CH_IC);
    adc_set_sample_time(ADC4, ADC_CH_IBUS);

    ADC1->CFGR |= ADC_CFGR_JQDIS;
    ADC2->CFGR |= ADC_CFGR_JQDIS;
    ADC3->CFGR |= ADC_CFGR_JQDIS;
    ADC4->CFGR |= ADC_CFGR_JQDIS;

    /* 2 x Dual Injected Simultaneous on TIM1_TRGO (JEXTSEL=0, rising):
     *   Pair 1 (ADC1 master + ADC2 slave): Rank1 Ia + Ib, Rank2 VBUS (ADC2).
     *   Pair 2 (ADC3 master + ADC4 slave): Rank1 Ic + Ibus. */
    ADC1->JSQR = adc_jsqr(0u, ADC_CH_IA, 0u, 0u);
    ADC2->JSQR = adc_jsqr(1u, ADC_CH_IB, ADC_CH_VBUS, 0u);
    ADC3->JSQR = adc_jsqr(0u, ADC_CH_IC, 0u, 0u);
    ADC4->JSQR = adc_jsqr(0u, ADC_CH_IBUS, 0u, 0u);

    ADC12_COMMON->CCR = (3u << ADC_CCR_CKMODE_Pos) | ADC_DUAL_INJ_SIMULT;
    ADC345_COMMON->CCR = (3u << ADC_CCR_CKMODE_Pos) | ADC_DUAL_INJ_SIMULT;

    adc_reset_staging();
    adc_clear_injected_flags();

    ADC1->IER = ADC_IER_OVRIE | ADC_IER_JQOVFIE;
    ADC2->IER = ADC_IER_JEOSIE | ADC_IER_OVRIE | ADC_IER_JQOVFIE;
    ADC3->IER = ADC_IER_JEOSIE | ADC_IER_OVRIE | ADC_IER_JQOVFIE;
    ADC4->IER = ADC_IER_JEOSIE | ADC_IER_OVRIE | ADC_IER_JQOVFIE;

    if (adc_enable(ADC1) != 0 || adc_enable(ADC2) != 0 ||
        adc_enable(ADC3) != 0 || adc_enable(ADC4) != 0) {
        return -1;
    }
    return 0;
}

int ADC_InjectedStart(void)
{
    if (!offsets_valid) return -1;
    if ((ADC1->CR & ADC_CR_ADEN) == 0u || (ADC2->CR & ADC_CR_ADEN) == 0u ||
        (ADC3->CR & ADC_CR_ADEN) == 0u || (ADC4->CR & ADC_CR_ADEN) == 0u) {
        return -1;
    }

    adc_stop_regular(ADC1);
    adc_stop_regular(ADC2);
    adc_stop_regular(ADC3);
    adc_stop_regular(ADC4);

    adc_reset_staging();
    adc_clear_injected_flags();

    /* Arm only the two dual-mode masters (ADC1 and ADC3); slaves ADC2/ADC4
     * are armed automatically by hardware in DualJ simultaneous mode. */
    ADC1->CR |= ADC_CR_JADSTART;
    ADC3->CR |= ADC_CR_JADSTART;
    return 0;
}

bool ADC_InjectedIsArmed(void)
{
    return ((ADC1->CR & ADC_CR_JADSTART) != 0u) &&
           ((ADC3->CR & ADC_CR_JADSTART) != 0u);
}

void ADC_InjectedStop(void)
{
    if ((ADC1->CR & ADC_CR_JADSTART) != 0u) {
        ADC1->CR |= ADC_CR_JADSTP;
        if (adc_wait_clear(&ADC1->CR, ADC_CR_JADSTP) != 0) adc_stats.timeout_count++;
    }
    if ((ADC3->CR & ADC_CR_JADSTART) != 0u) {
        ADC3->CR |= ADC_CR_JADSTP;
        if (adc_wait_clear(&ADC3->CR, ADC_CR_JADSTP) != 0) adc_stats.timeout_count++;
    }
    adc_reset_staging();
    adc_clear_injected_flags();
    adc_publish_error(ADC_FRAME_NOT_ARMED);
}

void ADC_SetExpectedWindow(uint8_t tim1_sector, uint8_t sample_window,
                           bool window_valid)
{
    expected_sector = tim1_sector;
    expected_window = sample_window;
    expected_window_valid = window_valid ? 1u : 0u;
}

void ADC_SetControlAdmission(bool admitted)
{
    control_admitted = admitted ? 1u : 0u;
}

bool ADC_ControlAdmission(void)
{
    return control_admitted != 0u;
}

int ADC_CalibrateOffsets_256(void)
{
    return ADC_CalibrateOffsets();
}

bool ADC_OffsetsAreValid(void)
{
    return offsets_valid != 0u;
}

static AdcFrameStatus adc_frame_status(uint16_t raw_ia, uint16_t raw_ib,
                                       uint16_t raw_ic, uint16_t raw_ibus,
                                       uint16_t raw_vbus)
{
    if (!adc_bipolar_sample_is_usable(raw_ia) ||
        !adc_bipolar_sample_is_usable(raw_ib) ||
        !adc_bipolar_sample_is_usable(raw_ic) ||
#if !OEW_ADC_SKIP_IBUS
        !adc_bipolar_sample_is_usable(raw_ibus) ||
#endif
        !adc_vbus_sample_is_usable(raw_vbus)) {
        return ADC_FRAME_ADC_SATURATED;
    }
    if (!offsets_valid) return ADC_FRAME_CALIBRATION_INVALID;
    if (!expected_window_valid) return ADC_FRAME_WINDOW_INVALID;
    if (!control_admitted) return ADC_FRAME_MAPPING_UNVERIFIED;
    return ADC_FRAME_VALID;
}

static void adc_commit_frame_raw(uint16_t raw_ia, uint16_t raw_ib,
                                 uint16_t raw_ic, uint16_t raw_ibus,
                                 uint16_t raw_vbus)
{
    AdcFrame frame;

    frame.raw_ia = raw_ia;
    frame.raw_ib = raw_ib;
    frame.raw_ic = raw_ic;
    frame.raw_ibus = raw_ibus;
    frame.raw_vbus = raw_vbus;
    frame.ia_ma = calc_phase_ma(raw_ia, offset_ia);
    frame.ib_ma = calc_phase_ma(raw_ib, offset_ib);
    frame.ic_ma = calc_phase_ma(raw_ic, offset_ic);
#if OEW_ADC_SKIP_IBUS
    frame.ibus_ma = 0;
#else
    frame.ibus_ma = calc_phase_ma(raw_ibus, offset_ibus);
#endif
    frame.vbus_mv = calc_vbus_mv(raw_vbus);
    frame.timestamp_cycles = adc_timestamp_cycles();
    frame.tim1_sector = expected_sector;
    frame.sample_window = expected_window;
    frame.status = adc_frame_status(raw_ia, raw_ib, raw_ic, raw_ibus, raw_vbus);

    adc_stats.jeos_count++;
    if (frame.status == ADC_FRAME_VALID) adc_stats.valid_frames++;
    else adc_stats.invalid_frames++;
    adc_publish(&frame);
}

bool ADC_Pair34Irq(void)
{
    const uint32_t isr3 = ADC3->ISR;
    const uint32_t isr4 = ADC4->ISR;
    const uint32_t err3 = isr3 & (ADC_ISR_OVR | ADC_ISR_JQOVF);
    const uint32_t err4 = isr4 & (ADC_ISR_OVR | ADC_ISR_JQOVF);
    const uint32_t jeos3 = isr3 & ADC_ISR_JEOS;
    const uint32_t jeos4 = isr4 & ADC_ISR_JEOS;

    if ((err3 | err4 | jeos3 | jeos4) == 0u) return false;

    if ((err3 | err4) != 0u) {
        if ((err3 | err4) & ADC_ISR_OVR) adc_stats.ovr_count++;
        if ((err3 | err4) & ADC_ISR_JQOVF) adc_stats.jqovf_count++;
        ADC3->ISR = err3 | jeos3;
        ADC4->ISR = err4 | jeos4;
        adc_reset_staging();
        adc_publish_error(((err3 | err4) & ADC_ISR_JQOVF) ?
                          ADC_FRAME_QUEUE_OVERRUN : ADC_FRAME_OVERRUN);
        return true;
    }

    if (pair34_ready != 0u ||
        (jeos3 != 0u && adc3_ready != 0u) ||
        (jeos4 != 0u && adc4_ready != 0u)) {
        /* Pair 2 completed a new trigger before the previous pair finished
         * (or a single ADC fired JEOS twice without its partner). */
        ADC3->ISR = jeos3;
        ADC4->ISR = jeos4;
        adc_reset_staging();
        adc_stats.desync_count++;
        adc_publish_error(ADC_FRAME_DESYNCHRONIZED);
        return true;
    }

    if (jeos3 != 0u) {
        staged_raw_ic = (uint16_t)ADC3->JDR1;
        ADC3->ISR = ADC_ISR_JEOS;
        adc3_ready = 1u;
    }
    if (jeos4 != 0u) {
        staged_raw_ibus = (uint16_t)ADC4->JDR1;
        ADC4->ISR = ADC_ISR_JEOS;
        adc4_ready = 1u;
    }

    if (adc3_ready != 0u && adc4_ready != 0u) {
        adc3_ready = 0u;
        adc4_ready = 0u;
        pair34_ready = 1u;
        if (pair12_ready != 0u) {
            pair12_ready = 0u;
            pair34_ready = 0u;
            adc_commit_frame_raw(staged_raw_ia, staged_raw_ib,
                                 staged_raw_ic, staged_raw_ibus,
                                 staged_raw_vbus);
            return true;
        }
    }
    return false;
}

bool ADC_InjectedIrq(void)
{
    const uint32_t isr1 = ADC1->ISR;
    const uint32_t isr2 = ADC2->ISR;
    const uint32_t err1 = isr1 & (ADC_ISR_OVR | ADC_ISR_JQOVF);
    const uint32_t err2 = isr2 & (ADC_ISR_OVR | ADC_ISR_JQOVF);

    if ((err1 | err2 | (isr2 & ADC_ISR_JEOS)) == 0u) return false;

    if ((err1 | err2) != 0u) {
        if ((err1 | err2) & ADC_ISR_OVR) adc_stats.ovr_count++;
        if ((err1 | err2) & ADC_ISR_JQOVF) adc_stats.jqovf_count++;
        ADC1->ISR = err1 | (isr1 & ADC_ISR_JEOS);
        ADC2->ISR = err2 | (isr2 & ADC_ISR_JEOS);
        adc_reset_staging();
        adc_publish_error(((err1 | err2) & ADC_ISR_JQOVF) ?
                          ADC_FRAME_QUEUE_OVERRUN : ADC_FRAME_OVERRUN);
        return true;
    }

    if ((isr1 & ADC_ISR_JEOS) == 0u || pair12_ready != 0u) {
        ADC1->ISR = (isr1 & ADC_ISR_JEOS);
        ADC2->ISR = ADC_ISR_JEOS;
        adc_reset_staging();
        adc_stats.desync_count++;
        adc_publish_error(ADC_FRAME_DESYNCHRONIZED);
        return true;
    }

    staged_raw_ia = (uint16_t)ADC1->JDR1;
    staged_raw_ib = (uint16_t)ADC2->JDR1;
    staged_raw_vbus = (uint16_t)ADC2->JDR2;
    ADC1->ISR = ADC_ISR_JEOS;
    ADC2->ISR = ADC_ISR_JEOS;
    pair12_ready = 1u;

    if (pair34_ready != 0u) {
        pair12_ready = 0u;
        pair34_ready = 0u;
        adc_commit_frame_raw(staged_raw_ia, staged_raw_ib,
                             staged_raw_ic, staged_raw_ibus,
                             staged_raw_vbus);
        return true;
    }
    return false;
}

bool ADC_GetLatestFrame(AdcFrame *out)
{
    if (out == 0) return false;

    for (uint32_t attempt = 0u; attempt < 3u; ++attempt) {
        const uint32_t before = frame_lock;
        if (before & 1u) continue;
        __DMB();
        *out = latest_frame;
        __DMB();
        if (before == frame_lock && (frame_lock & 1u) == 0u) return true;
    }
    return false;
}

bool ADC_FrameIsControlValid(const AdcFrame *frame)
{
    return (frame != 0) && (frame->status == ADC_FRAME_VALID) &&
           (frame->sequence != 0u);
}

void ADC_GetStats(AdcStats *out)
{
    if (out == 0) return;
    *out = adc_stats;
}

int ADC_CalibrateOffsets(void)
{
    ADC_TypeDef *const adcs[4] = { ADC1, ADC2, ADC3, ADC4 };
    const uint32_t chs[4] = { ADC_CH_IA, ADC_CH_IB, ADC_CH_IC, ADC_CH_IBUS };
    uint32_t sum[4] = { 0u, 0u, 0u, 0u };
    uint32_t valid[4] = { 0u, 0u, 0u, 0u };
    uint16_t mn[4] = { 0xFFFFu, 0xFFFFu, 0xFFFFu, 0xFFFFu };
    uint16_t mx[4] = { 0u, 0u, 0u, 0u };
    uint16_t avg[4] = { 0u, 0u, 0u, 0u };
    int fail_rc = 0;
    const uint32_t ncal = OEW_ADC_SKIP_IBUS ? 3u : 4u;

    if (PWM_IsEnabled() != 0u || adc_any_injected_active()) {
        return -1;
    }

    for (uint32_t i = 0u; i < ADC_OFFSET_SAMPLES; ++i) {
        for (uint32_t k = 0u; k < ncal; ++k) {
            uint16_t r;
            if (adc_regular_read(adcs[k], chs[k], &r) != 0) continue;
            if (!adc_bipolar_sample_is_usable(r)) continue;
            sum[k] += r;
            if (r < mn[k]) mn[k] = r;
            if (r > mx[k]) mx[k] = r;
            valid[k]++;
        }
    }

    for (uint32_t k = 0u; k < ncal; ++k) {
        if (valid[k] < (ADC_OFFSET_SAMPLES / 2u)) {
            fail_rc = -1;
            break;
        }
        avg[k] = (uint16_t)(sum[k] / valid[k]);
    }

    /* Priority: -1 (insufficient samples) > -2 (zero window) > -3 (noise span). */
    if (fail_rc == 0) {
        for (uint32_t k = 0u; k < ncal; ++k) {
            if (avg[k] < ADC_BIPOLAR_ZERO_MIN_RAW ||
                avg[k] > ADC_BIPOLAR_ZERO_MAX_RAW) {
                fail_rc = -2;
                break;
            }
        }
    }
    if (fail_rc == 0) {
        for (uint32_t k = 0u; k < ncal; ++k) {
            if ((uint32_t)(mx[k] - mn[k]) > ADC_BIPOLAR_SPAN_MAX_RAW) {
                fail_rc = -3;
                break;
            }
        }
    }

    if (fail_rc != 0) {
        offsets_valid = 0u;
        adc_stats.calibration_fail_count++;
        adc_publish_error(ADC_FRAME_CALIBRATION_INVALID);
        return fail_rc;
    }

    offset_ia = avg[0];
    offset_ib = avg[1];
    offset_ic = avg[2];
#if OEW_ADC_SKIP_IBUS
    offset_ibus = 0u;
#else
    offset_ibus = avg[3];
#endif
    offsets_valid = 1u;
    (void)adc_offsets_flash_save();
    return 0;
}

int ADC_CalibrateVbusOffset(void)
{
    uint32_t sum = 0u, valid = 0u, maxraw = 0u;

    if (adc_any_injected_active()) {
        return -1;
    }

    for (uint32_t i = 0u; i < ADC_OFFSET_SAMPLES; ++i) {
        uint16_t raw;
        if (adc_regular_read(ADC2, ADC_CH_VBUS, &raw) != 0) continue;
        if (!adc_vbus_sample_is_usable(raw)) continue;
        if (raw > maxraw) maxraw = raw;
        sum += raw;
        valid++;
    }

    if (valid < (ADC_OFFSET_SAMPLES / 2u)) return -1;
    if (maxraw > ADC_VBUS_OFFSET_MAX_RAW) {
        return -2;
    }

    offset_vbus = (uint16_t)(sum / valid);
    vbus_offset_valid = 1u;
    return 0;
}

bool ADC_VbusOffsetIsValid(void) { return vbus_offset_valid != 0u; }
uint16_t ADC_GetOffsetVbus(void) { return offset_vbus; }

extern volatile uint32_t sys_tick_ms;

#ifdef ADC_HOST_TEST
extern int ADC_HostTickMs(void);
#define ci_tick_ms() ADC_HostTickMs()
#else
#define ci_tick_ms() ((uint32_t)sys_tick_ms)
#endif

int ADC_CiCollectWindow(uint32_t channel_idx, ADC_CiWindow *out)
{
    static uint8_t ci_busy;
    ADC_TypeDef *adc;
    uint32_t adc_ch;
    uint32_t i, sum = 0u, t0;
    uint16_t raw, mn = 0xFFFFu, mx = 0u;

    if (out == 0) return -1;
    if (ci_busy != 0u) return -1;
    if (channel_idx == 1u) { adc = ADC1; adc_ch = ADC_CH_IA; }
    else if (channel_idx == 2u) { adc = ADC2; adc_ch = ADC_CH_IB; }
    else if (channel_idx == 3u) { adc = ADC3; adc_ch = ADC_CH_IC; }
    else if (channel_idx == 4u) { adc = ADC4; adc_ch = ADC_CH_IBUS; }
    else return -1;
    if (adc_any_injected_active()) return -1;

    ci_busy = 1u;
    t0 = ci_tick_ms();
    for (i = 0u; i < ADC_CI_WINDOW_SAMPLES; ++i) {
        if (adc_regular_read(adc, adc_ch, &raw) != 0) {
            ci_busy = 0u;
            return -1;
        }
        sum += raw;
        if (raw < mn) mn = raw;
        if (raw > mx) mx = raw;
    }

    out->samples = ADC_CI_WINDOW_SAMPLES;
    out->raw_avg = (sum + (ADC_CI_WINDOW_SAMPLES / 2u)) / ADC_CI_WINDOW_SAMPLES;
    out->raw_min = mn;
    out->raw_max = mx;
    out->dt_ms = ci_tick_ms() - t0;
    {
        uint16_t rv;
        out->vbus_mv = (adc_regular_read(ADC2, ADC_CH_VBUS, &rv) == 0)
                       ? calc_vbus_mv(rv) : -1;
    }
    ci_busy = 0u;
    return 0;
}

int ADC_StartConversion(void)
{
    uint16_t ra, rb, rc, ribus, rvbus;
    AdcFrame frame;

    if (adc_any_injected_active()) {
        return -1;
    }
    if (adc_regular_read(ADC1, ADC_CH_IA, &ra) != 0 ||
        adc_regular_read(ADC2, ADC_CH_IB, &rb) != 0 ||
        adc_regular_read(ADC3, ADC_CH_IC, &rc) != 0 ||
        adc_regular_read(ADC4, ADC_CH_IBUS, &ribus) != 0 ||
        adc_regular_read(ADC2, ADC_CH_VBUS, &rvbus) != 0) {
        adc_publish_error(ADC_FRAME_SERVICE_BUSY);
        return -1;
    }
    adc_stop_regular(ADC1);
    adc_stop_regular(ADC2);
    adc_stop_regular(ADC3);
    adc_stop_regular(ADC4);

    frame.raw_ia = ra;
    frame.raw_ib = rb;
    frame.raw_ic = rc;
    frame.raw_ibus = ribus;
    frame.raw_vbus = rvbus;
    frame.ia_ma = calc_phase_ma(ra, offset_ia);
    frame.ib_ma = calc_phase_ma(rb, offset_ib);
    frame.ic_ma = calc_phase_ma(rc, offset_ic);
#if OEW_ADC_SKIP_IBUS
    frame.ibus_ma = 0;
#else
    frame.ibus_ma = calc_phase_ma(ribus, offset_ibus);
#endif
    frame.vbus_mv = calc_vbus_mv(rvbus);
    frame.timestamp_cycles = adc_timestamp_cycles();
    frame.tim1_sector = expected_sector;
    frame.sample_window = expected_window;
    frame.status = ADC_FRAME_SERVICE_BUSY;
    adc_stats.invalid_frames++;
    adc_publish(&frame);
    return 0;
}

int32_t ADC_ReadVbusRegularMv(void)
{
    uint16_t raw;

    if (adc_any_injected_active()) return -1;
    if (adc_regular_read(ADC2, ADC_CH_VBUS, &raw) != 0) return -1;
    return calc_vbus_mv(raw);
}

int ADC_ServiceReadVbus(void)
{
    uint16_t raw;
    if (adc_any_injected_active()) return -1;
    if (adc_regular_read(ADC2, ADC_CH_VBUS, &raw) != 0) return -1;

    AdcFrame frame;
    if (!ADC_GetLatestFrame(&frame)) return -1;
    frame.raw_vbus = raw;
    frame.vbus_mv = calc_vbus_mv(raw);
    frame.timestamp_cycles = adc_timestamp_cycles();
    frame.status = ADC_FRAME_SERVICE_BUSY;
    adc_stats.invalid_frames++;
    adc_publish(&frame);
    return 0;
}

void ADC_ReadInjected(void)
{
    if ((ADC1->ISR & ADC_ISR_JEOS) && (ADC2->ISR & ADC_ISR_JEOS) &&
        (ADC3->ISR & ADC_ISR_JEOS) && (ADC4->ISR & ADC_ISR_JEOS)) {
        const uint16_t ra = (uint16_t)ADC1->JDR1;
        const uint16_t rb = (uint16_t)ADC2->JDR1;
        const uint16_t rv = (uint16_t)ADC2->JDR2;
        const uint16_t rc = (uint16_t)ADC3->JDR1;
        const uint16_t rib = (uint16_t)ADC4->JDR1;
        ADC1->ISR = ADC_ISR_JEOS;
        ADC2->ISR = ADC_ISR_JEOS;
        ADC3->ISR = ADC_ISR_JEOS;
        ADC4->ISR = ADC_ISR_JEOS;
        adc_reset_staging();
        adc_commit_frame_raw(ra, rb, rc, rib, rv);
    } else {
        adc_stats.desync_count++;
        adc_publish_error(ADC_FRAME_DESYNCHRONIZED);
    }
}

uint16_t ADC_GetRawIa(void)   { AdcFrame f; return ADC_GetLatestFrame(&f) ? f.raw_ia : 0u; }
uint16_t ADC_GetRawIb(void)   { AdcFrame f; return ADC_GetLatestFrame(&f) ? f.raw_ib : 0u; }
uint16_t ADC_GetRawIc(void)   { AdcFrame f; return ADC_GetLatestFrame(&f) ? f.raw_ic : 0u; }
uint16_t ADC_GetRawIbus(void) { AdcFrame f; return ADC_GetLatestFrame(&f) ? f.raw_ibus : 0u; }
uint16_t ADC_GetRawVbus(void) { AdcFrame f; return ADC_GetLatestFrame(&f) ? f.raw_vbus : 0u; }
uint16_t ADC_GetOffsetIa(void)   { return offset_ia; }
uint16_t ADC_GetOffsetIb(void)   { return offset_ib; }
uint16_t ADC_GetOffsetIc(void)   { return offset_ic; }
uint16_t ADC_GetOffsetIbus(void) { return offset_ibus; }
int32_t ADC_GetIa_mA(void)   { AdcFrame f; return ADC_GetLatestFrame(&f) ? f.ia_ma : 0; }
int32_t ADC_GetIb_mA(void)   { AdcFrame f; return ADC_GetLatestFrame(&f) ? f.ib_ma : 0; }
int32_t ADC_GetIc_mA(void)   { AdcFrame f; return ADC_GetLatestFrame(&f) ? f.ic_ma : 0; }
int32_t ADC_GetIbus_mA(void) { AdcFrame f; return ADC_GetLatestFrame(&f) ? f.ibus_ma : 0; }
int32_t ADC_GetVbus_mV(void)
{
    AdcFrame f;

    if (!ADC_GetLatestFrame(&f)) return 0;
    if (PWM_IsEnabled() != 0u) {
        return f.vbus_mv;
    }
    {
        const int32_t measured = ADC_ReadVbusRegularMv();
        return (measured >= 0) ? measured : f.vbus_mv;
    }
}
uint32_t ADC_GetOvrCount(void) { return adc_stats.ovr_count; }
uint32_t ADC_GetJeosCount(void) { return adc_stats.jeos_count; }
uint32_t ADC_GetJqovfCount(void) { return adc_stats.jqovf_count; }
uint32_t ADC_GetTimeoutCount(void) { return adc_stats.timeout_count; }
void ADC_WaitForEOC(void) { }
