#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "adc.h"
#include "stm32g474xx.h"

static uint16_t host_regular_ia;
static uint16_t host_regular_ib;
static uint16_t host_regular_ic;
static uint16_t host_regular_ibus;
static uint16_t host_regular_vbus;
static bool host_regular_vbus_fail;

/* Optional alternating span injection on one selected channel (0..3, -1=off). */
static int host_span_ch = -1;
static uint16_t host_span_lo;
static uint16_t host_span_hi;
static uint32_t host_span_toggle;

int ADC_HostRegularRead(ADC_TypeDef *adc, uint32_t channel, uint16_t *out)
{
    if (out == 0) return -1;
    if (adc == ADC1 && channel == ADC_CH_IA) {
        *out = (host_span_ch == 0) ? ((host_span_toggle++ & 1u) ? host_span_hi : host_span_lo)
                                   : host_regular_ia;
        return 0;
    }
    if (adc == ADC2 && channel == ADC_CH_IB) {
        *out = (host_span_ch == 1) ? ((host_span_toggle++ & 1u) ? host_span_hi : host_span_lo)
                                   : host_regular_ib;
        return 0;
    }
    if (adc == ADC3 && channel == ADC_CH_IC) {
        *out = (host_span_ch == 2) ? ((host_span_toggle++ & 1u) ? host_span_hi : host_span_lo)
                                   : host_regular_ic;
        return 0;
    }
    if (adc == ADC4 && channel == ADC_CH_IBUS) {
        *out = (host_span_ch == 3) ? ((host_span_toggle++ & 1u) ? host_span_hi : host_span_lo)
                                   : host_regular_ibus;
        return 0;
    }
    if (adc == ADC2 && channel == ADC_CH_VBUS) {
        if (host_regular_vbus_fail) return -1;
        *out = host_regular_vbus;
        return 0;
    }
    return -1;
}

static void trigger_both_pairs(uint16_t ia, uint16_t ib, uint16_t ic,
                               uint16_t ibus, uint16_t vbus, bool pair34_first)
{
    host_adc1.JDR1 = ia;
    host_adc2.JDR1 = ib;
    host_adc2.JDR2 = vbus;
    host_adc3.JDR1 = ic;
    host_adc4.JDR1 = ibus;
    host_adc1.ISR = ADC_ISR_JEOS;
    host_adc2.ISR = ADC_ISR_JEOS;
    host_adc3.ISR = ADC_ISR_JEOS;
    host_adc4.ISR = ADC_ISR_JEOS;
    if (pair34_first) {
        assert(!ADC_Pair34Irq());
        assert(ADC_InjectedIrq());
    } else {
        assert(!ADC_InjectedIrq());
        assert(ADC_Pair34Irq());
    }
}

int main(void)
{
    AdcFrame frame;
    AdcStats stats;

    memset(&host_adc1, 0, sizeof(host_adc1));
    memset(&host_adc2, 0, sizeof(host_adc2));
    memset(&host_adc3, 0, sizeof(host_adc3));
    memset(&host_adc4, 0, sizeof(host_adc4));
    memset(&host_adc12_common, 0, sizeof(host_adc12_common));
    memset(&host_adc345_common, 0, sizeof(host_adc345_common));
    memset(&host_rcc, 0, sizeof(host_rcc));
    memset(&host_dwt, 0, sizeof(host_dwt));

    /* VBUS regular read works and propagates failure. */
    host_regular_vbus = 600u;
    assert(ADC_ReadVbusRegularMv() > 60000);
    host_regular_vbus_fail = true;
    assert(ADC_ReadVbusRegularMv() == -1);
    host_regular_vbus_fail = false;

    /* 1. Two-pair synchronization: frame published once after both pairs ready. */
    ADC_SetExpectedWindow(4u, 2u, true);
    trigger_both_pairs(2048u, 2050u, 2046u, 2052u, 1000u, true);
    assert(ADC_GetLatestFrame(&frame));
    assert(frame.raw_ia == 2048u);
    assert(frame.raw_ib == 2050u);
    assert(frame.raw_ic == 2046u);
    assert(frame.raw_ibus == 2052u);
    assert(frame.raw_vbus == 1000u);
    assert(frame.tim1_sector == 4u);
    assert(frame.sample_window == 2u);
    assert(frame.status == ADC_FRAME_CALIBRATION_INVALID);
    assert(!ADC_FrameIsControlValid(&frame));

    /* Reverse ISR arrival order (pair12 first, then pair34) also publishes once. */
    trigger_both_pairs(2040u, 2041u, 2042u, 2043u, 1000u, false);
    assert(ADC_GetLatestFrame(&frame));
    assert(frame.raw_ia == 2040u && frame.raw_ib == 2041u &&
           frame.raw_ic == 2042u && frame.raw_ibus == 2043u);

    /* 2. Baseline valid 4-channel calibration. */
    host_regular_ia = 2041u;
    host_regular_ib = 2073u;
    host_regular_ic = 2048u;
    host_regular_ibus = 2055u;
    assert(ADC_CalibrateOffsets() == 0);
    assert(ADC_OffsetsAreValid());
    assert(ADC_GetOffsetIa() == 2041u);
    assert(ADC_GetOffsetIb() == 2073u);
    assert(ADC_GetOffsetIc() == 2048u);
    assert(ADC_GetOffsetIbus() == 2055u);

    /* Valid frame with control admission produces ADC_FRAME_VALID & 60 mV/A scale. */
    ADC_SetControlAdmission(true);
    trigger_both_pairs(2041u + 75u, 2073u, 2048u, 2055u, 1000u, true);
    assert(ADC_GetLatestFrame(&frame));
    assert(frame.status == ADC_FRAME_VALID);
    assert(ADC_FrameIsControlValid(&frame));
    /* 75 LSB * 3300 mV / 4095 / 0.060 V/A = 1007 mA */
    assert(frame.ia_ma > 990 && frame.ia_ma < 1020);
    assert(frame.ib_ma == 0 && frame.ic_ma == 0 && frame.ibus_ma == 0);

    /* 3. VBUS unipolar: raw=0 OK (no-HV), raw=4095 saturated. */
    trigger_both_pairs(2041u, 2073u, 2048u, 2055u, 0u, true);
    assert(ADC_GetLatestFrame(&frame));
    assert(frame.status == ADC_FRAME_VALID);

    trigger_both_pairs(2041u, 2073u, 2048u, 2055u, 4095u, true);
    assert(ADC_GetLatestFrame(&frame));
    assert(frame.status == ADC_FRAME_ADC_SATURATED);

    /* Any bipolar current channel hitting rail saturates frame. */
    trigger_both_pairs(1u, 2073u, 2048u, 2055u, 1000u, true);
    assert(ADC_GetLatestFrame(&frame));
    assert(frame.status == ADC_FRAME_ADC_SATURATED);
    trigger_both_pairs(2041u, 2073u, 4094u, 2055u, 1000u, true);
    assert(ADC_GetLatestFrame(&frame));
    assert(frame.status == ADC_FRAME_ADC_SATURATED);
    ADC_SetControlAdmission(false);

    /* 4. Calibration zero-window gates (TZ §9–12, §19).
     *    First commit known good offsets 2041/2073/2048/2055, then verify
     *    every failure preserves them untouched and clears offsets_valid. */
    assert(ADC_CalibrateOffsets() == 0);

    /* False mean 57 (disconnected STEVAL) -> rc=-2, old offsets preserved. */
    host_regular_ia = 57u;
    assert(ADC_CalibrateOffsets() == -2);
    assert(!ADC_OffsetsAreValid());
    assert(ADC_GetOffsetIa() == 2041u && ADC_GetOffsetIb() == 2073u &&
           ADC_GetOffsetIc() == 2048u && ADC_GetOffsetIbus() == 2055u);

    /* Raw 4000 -> rc=-2. */
    host_regular_ia = 4000u;
    assert(ADC_CalibrateOffsets() == -2);
    assert(!ADC_OffsetsAreValid());

    /* Boundary 1949 -> -2, 1950 -> 0, 2146 -> 0, 2147 -> -2. */
    host_regular_ia = 1949u;
    assert(ADC_CalibrateOffsets() == -2);
    assert(!ADC_OffsetsAreValid());

    host_regular_ia = 1950u;
    assert(ADC_CalibrateOffsets() == 0);
    assert(ADC_OffsetsAreValid() && ADC_GetOffsetIa() == 1950u);

    host_regular_ia = 2146u;
    assert(ADC_CalibrateOffsets() == 0);
    assert(ADC_OffsetsAreValid() && ADC_GetOffsetIa() == 2146u);

    host_regular_ia = 2147u;
    assert(ADC_CalibrateOffsets() == -2);
    assert(!ADC_OffsetsAreValid() && ADC_GetOffsetIa() == 2146u);
    host_regular_ia = 2041u;

    /* 5. Span gate: span=10 -> 0, span=11 -> -3. */
    host_span_ch = 2; /* Ic */
    host_span_lo = 2043u;
    host_span_hi = 2053u; /* span = 10 */
    assert(ADC_CalibrateOffsets() == 0);
    assert(ADC_OffsetsAreValid());

    host_span_hi = 2054u; /* span = 11 */
    assert(ADC_CalibrateOffsets() == -3);
    assert(!ADC_OffsetsAreValid());
    assert(ADC_GetOffsetIc() == 2048u);

    /* Priority: -2 (zero window) takes precedence over -3 (noise span). */
    host_span_lo = 1900u;
    host_span_hi = 1920u; /* avg=1910 (<1950) AND span=20 (>10) */
    assert(ADC_CalibrateOffsets() == -2);
    host_span_ch = -1;

    /* 6. Single-channel failure on Ib / Ic / Ibus invalidates all & preserves old offsets. */
    host_regular_ia = 2041u; host_regular_ib = 2073u;
    host_regular_ic = 2048u; host_regular_ibus = 2055u;
    assert(ADC_CalibrateOffsets() == 0);

    host_regular_ib = 1900u;
    assert(ADC_CalibrateOffsets() == -2 && !ADC_OffsetsAreValid());
    host_regular_ib = 2073u;

    host_regular_ic = 2200u;
    assert(ADC_CalibrateOffsets() == -2 && !ADC_OffsetsAreValid());
    host_regular_ic = 2048u;

    host_regular_ibus = 1u; /* rail -> insufficient usable samples -> -1 */
    assert(ADC_CalibrateOffsets() == -1 && !ADC_OffsetsAreValid());
    assert(ADC_GetOffsetIa() == 2041u && ADC_GetOffsetIb() == 2073u &&
           ADC_GetOffsetIc() == 2048u && ADC_GetOffsetIbus() == 2055u);
    host_regular_ibus = 2055u;

    /* 7. ADC3/4 OVR and ADC1/2 OVR both publish invalid frames. */
    host_adc3.ISR = ADC_ISR_OVR;
    host_adc4.ISR = 0u;
    assert(ADC_Pair34Irq());
    assert(ADC_GetLatestFrame(&frame));
    assert(frame.status == ADC_FRAME_OVERRUN);

    host_adc1.ISR = ADC_ISR_OVR;
    host_adc2.ISR = 0u;
    assert(ADC_InjectedIrq());
    assert(ADC_GetLatestFrame(&frame));
    assert(frame.status == ADC_FRAME_OVERRUN);

    /* Pair34 JQOVF -> ADC_FRAME_QUEUE_OVERRUN. */
    host_adc3.ISR = 0u;
    host_adc4.ISR = ADC_ISR_JQOVF;
    assert(ADC_Pair34Irq());
    assert(ADC_GetLatestFrame(&frame));
    assert(frame.status == ADC_FRAME_QUEUE_OVERRUN);

    ADC_GetStats(&stats);
    assert(stats.ovr_count == 2u);
    assert(stats.jqovf_count == 1u);
    assert(stats.desync_count == 0u);

    /* 8. ci window collection across channels 1..4 (Ia..Ibus). */
    {
        ADC_CiWindow w;
        assert(ADC_CiCollectWindow(1u, &w) == 0 && w.raw_avg == 2041u);
        assert(ADC_CiCollectWindow(2u, &w) == 0 && w.raw_avg == 2073u);
        assert(ADC_CiCollectWindow(3u, &w) == 0 && w.raw_avg == 2048u);
        assert(ADC_CiCollectWindow(4u, &w) == 0 && w.raw_avg == 2055u);
        assert(ADC_CiCollectWindow(5u, &w) == -1);
    }

    puts("adc_frame_host_test: PASS");
    return 0;
}
