#include "run_monitor.h"
#include <stdio.h>

static int failures;
static int checks;

static void check(const char *name, int condition)
{
    ++checks;
    if (!condition) { ++failures; printf("FAIL: %s\n", name); }
    else printf("ok:   %s\n", name);
}

static void feed(RunMonCtx *c, int n, int32_t spd, int32_t iq)
{
    for (int i = 0; i < n; ++i) (void)RunMon_Update(c, &(RunMonSample){ .spd_rpm = spd, .iq_ma = iq, .id_ma = 100 });
}

int main(void)
{
    RunMonCtx c;
    RunMon_Init(&c, NULL);
    check("init sets defaults and IDLE", c.state == RUNMON_IDLE && c.cfg.stall_ms == 200U && c.cfg.idle_rpm == 30);

    feed(&c, 500, 0, 0);
    check("idle stays idle, no counters", c.state == RUNMON_IDLE && c.run_ms == 0U && c.cycles == 0U && c.i2t_ma2ms == 0U);

    /* Один тик момента не переключает состояние (debounce 50 мс). */
    feed(&c, 1, 600, 1500);
    check("single motoring tick does not flip state yet", c.state == RUNMON_IDLE);

    feed(&c, 49, 600, 1500);
    check("motoring confirmed after debounce", c.state == RUNMON_MOTORING);
    check("cycle counted on IDLE->MOTORING", c.cycles == 1U);
    feed(&c, 20, 600, 1500);
    check("run_ms and i2t grow while motoring", c.run_ms >= 20U && c.i2t_ma2ms > 0U);

    feed(&c, 100, 600, -1500);
    check("regen detected by torque sign", c.state == RUNMON_REGEN);

    feed(&c, 60, 600, 0);
    check("coast (no torque) classifies as IDLE", c.state == RUNMON_IDLE);

    /* Упор: скорость 0, момент выше iq_stall_ma, подтверждение 200 мс. */
    feed(&c, 199, 0, 1500);
    check("stall not confirmed before stall_ms", c.state != RUNMON_STALL);
    feed(&c, 5, 0, 1500);
    check("stall confirmed after stall_ms", c.state == RUNMON_STALL);
    check("stall_ms_total grows in STALL", c.stall_ms_total > 0U);

    feed(&c, 200, 0, 0);
    check("returns to IDLE after release", c.state == RUNMON_IDLE);

    feed(&c, 300, 500, 7000);
    check("overload_ms counts |Iq| >= iq_overload_ma", c.overload_ms > 0U);

    {
        RunMonSnapshot snap;
        RunMon_Snapshot(&c, &snap);
        check("snapshot copies state and counters", snap.state == c.state && snap.cycles == c.cycles && snap.run_ms == c.run_ms && snap.i2t_ma2ms == c.i2t_ma2ms);
    }

    /* Ветка после перезагрузки: Init сбрасывает накопленное. */
    RunMon_Init(&c, NULL);
    check("re-init clears counters", c.cycles == 0U && c.run_ms == 0U && c.stall_ms_total == 0U && c.overload_ms == 0U && c.i2t_ma2ms == 0U);

    printf("Run monitor: %d checks, %d failures\n", checks, failures);
    return failures != 0;
}
