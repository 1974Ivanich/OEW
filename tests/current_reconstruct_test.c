#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "current_reconstruct.h"

int main(void)
{
    CurrentReconEntry map[CURRENT_RECON_MAX_SECTORS][CURRENT_RECON_MAX_WINDOWS];
    AdcFrame frame;
    PhaseCurrents currents;

    memset(map, 0, sizeof(map));
    for (uint8_t sector = 0u; sector < CURRENT_RECON_MAX_SECTORS; ++sector) {
        for (uint8_t window = 0u; window < CURRENT_RECON_MAX_WINDOWS; ++window) {
            map[sector][window].valid = true;
            map[sector][window].phase_a = 0u; /* U */
            map[sector][window].phase_b = 1u; /* V */
            map[sector][window].m00 = CURRENT_RECON_COEFF_SCALE;
            map[sector][window].m01 = 0;
            map[sector][window].m10 = 0;
            map[sector][window].m11 = CURRENT_RECON_COEFF_SCALE;
        }
    }

    CurrentRecon_Reset();
    assert(!CurrentRecon_IsReady());
    assert(CurrentRecon_LoadMap(map));
    assert(CurrentRecon_IsReady());

    memset(&frame, 0, sizeof(frame));
    frame.idc1_ma = 1000;
    frame.idc2_ma = -2000;
    frame.ict_ma = 777;
    frame.sequence = 42u;
    frame.tim1_sector = 4u;
    frame.sample_window = 1u;
    frame.status = ADC_FRAME_VALID;

    assert(Current_Reconstruct(&frame, &currents));
    assert(currents.iu_ma == 1000);
    assert(currents.iv_ma == -2000);
    assert(currents.iw_ma == 1000);
    assert(currents.iu_ma + currents.iv_ma + currents.iw_ma == 0);
    assert(currents.ict_ma == 777);

    frame.status = ADC_FRAME_WINDOW_INVALID;
    assert(!Current_Reconstruct(&frame, &currents));

    /* Свойства реконструкции по всем 6 секторам — основание варианта «в»
     * (docs/tz/TZ_SAMPLE_TIMING_TWO_POINT_PC3.md): фаза, чей шунт дал ноль,
     * восстанавливается как -(a+b); ошибки смещений двух каналов складываются. */
    {
        static const int32_t vals[6][2] = {
            { 1500, -2500}, {-3000, 1000}, { 9000, 4000},
            {-9000, -4000}, { 12000, -7000}, {-15000, 2000}
        };
        const int32_t eps = 50;

        for (uint8_t sector = 0u; sector < CURRENT_RECON_MAX_SECTORS; ++sector) {
            for (uint8_t window = 0u; window < CURRENT_RECON_MAX_WINDOWS; ++window) {
                memset(&frame, 0, sizeof(frame));
                frame.status = ADC_FRAME_VALID;
                frame.sequence = (uint32_t)(sector * 2u + window + 1u);
                frame.tim1_sector = sector;
                frame.sample_window = window;
                frame.idc1_ma = vals[sector][0];
                frame.idc2_ma = vals[sector][1];

                assert(Current_Reconstruct(&frame, &currents));
                assert(currents.iu_ma == frame.idc1_ma);
                assert(currents.iv_ma == frame.idc2_ma);
                assert(currents.iw_ma == -(frame.idc1_ma + frame.idc2_ma));
                assert(currents.iu_ma + currents.iv_ma + currents.iw_ma == 0);

                /* смещение обоих каналов +eps даёт в восстановленной фазе -2·eps */
                int32_t iw_before = currents.iw_ma;
                frame.idc1_ma += eps;
                frame.idc2_ma += eps;
                assert(Current_Reconstruct(&frame, &currents));
                assert(currents.iw_ma == iw_before - 2 * eps);
            }
        }
    }

    /* Матричная ветка карты: пара «фаза с максимальным duty исключена» задаётся
     * отдельной строкой, а не ветвлением в рантайме. Проверяем, что смена пары
     * работает без правки кода реконструкции. */
    {
        CurrentReconEntry swap[CURRENT_RECON_MAX_SECTORS][CURRENT_RECON_MAX_WINDOWS];

        memset(swap, 0, sizeof(swap));
        for (uint8_t sector = 0u; sector < CURRENT_RECON_MAX_SECTORS; ++sector) {
            for (uint8_t window = 0u; window < CURRENT_RECON_MAX_WINDOWS; ++window) {
                swap[sector][window].valid = true;
                swap[sector][window].phase_a = 1u; /* V из idc1 */
                swap[sector][window].phase_b = 2u; /* W из idc2, U = -(V+W) */
                swap[sector][window].m00 = CURRENT_RECON_COEFF_SCALE;
                swap[sector][window].m10 = 0;
                swap[sector][window].m01 = 0;
                swap[sector][window].m11 = CURRENT_RECON_COEFF_SCALE;
            }
        }
        assert(CurrentRecon_LoadMap(swap));

        memset(&frame, 0, sizeof(frame));
        frame.status = ADC_FRAME_VALID;
        frame.sequence = 7u;
        frame.tim1_sector = 2u;
        frame.sample_window = 0u;
        frame.idc1_ma = 700;
        frame.idc2_ma = -1200;
        assert(Current_Reconstruct(&frame, &currents));
        assert(currents.iv_ma == 700);
        assert(currents.iw_ma == -1200);
        assert(currents.iu_ma == 500);
    }

    map[0][0].phase_b = 0u; /* invalid: duplicate phase */
    CurrentRecon_Reset();
    assert(!CurrentRecon_LoadMap(map));
    assert(!CurrentRecon_IsReady());

    puts("current_reconstruct_test: PASS");
    return 0;
}
