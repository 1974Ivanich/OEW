#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "adc.h"
#include "stm32g474xx.h"

/* Каналы и хост-заглушка regular-read: при ADC_HOST_TEST adc.c зовёт её вместо
 * регистрового пути (см. src/adc.c). Этот тест regular не читает — заглушка
 * нужна только для линковки, а возврат -1 делает случайное чтение заметным. */
#define CH_SHUNT1   1u
#define CH_SHUNT2   2u
#define CH_CT        3u
#define CH_VBUS      5u

int ADC_HostRegularRead(ADC_TypeDef *adc, uint32_t channel, uint16_t *out)
{
    (void)adc; (void)channel; (void)out;
    return -1;
}

static uint32_t smp_mask(uint32_t channel)
{
    return 7u << (channel * 3u);
}

int main(void)
{
    memset(&host_adc1, 0, sizeof(host_adc1));
    memset(&host_adc2, 0, sizeof(host_adc2));
    memset(&host_adc3, 0, sizeof(host_adc3));
    memset(&host_adc4, 0, sizeof(host_adc4));
    memset(&host_adc12_common, 0, sizeof(host_adc12_common));
    memset(&host_adc345_common, 0, sizeof(host_adc345_common));
    memset(&host_rcc, 0, sizeof(host_rcc));
    memset(&host_dwt, 0, sizeof(host_dwt));

    assert(ADC_Init() == 0);

    /* ADC1: Ia (IN1), ADC2: Ib (IN2) + VBUS (IN5), ADC3: Ic (IN5), ADC4: Ibus (IN4). */
    assert((host_adc1.SMPR1 & smp_mask(ADC_CH_IA))   == smp_mask(ADC_CH_IA));
    assert((host_adc2.SMPR1 & smp_mask(ADC_CH_IB))   == smp_mask(ADC_CH_IB));
    assert((host_adc2.SMPR1 & smp_mask(ADC_CH_VBUS)) == smp_mask(ADC_CH_VBUS));
    assert((host_adc3.SMPR1 & smp_mask(ADC_CH_IC))   == smp_mask(ADC_CH_IC));
    assert((host_adc4.SMPR1 & smp_mask(ADC_CH_IBUS)) == smp_mask(ADC_CH_IBUS));

    /* Channels not in use must remain at 0 (1.5 cycles). */
    assert((host_adc1.SMPR1 & smp_mask(0u)) == 0u);
    assert((host_adc2.SMPR1 & smp_mask(0u)) == 0u);
    assert((host_adc3.SMPR1 & smp_mask(0u)) == 0u);
    assert((host_adc4.SMPR1 & smp_mask(0u)) == 0u);
    assert((host_adc1.SMPR2) == 0u);
    assert((host_adc2.SMPR2) == 0u);
    assert((host_adc3.SMPR2) == 0u);
    assert((host_adc4.SMPR2) == 0u);

    puts("adc_sample_time_test: PASS");
    return 0;
}
