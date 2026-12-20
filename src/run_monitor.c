#include "run_monitor.h"
#include <stddef.h>
#include <string.h>

static int32_t rm_abs(int32_t v) { return (v < 0) ? -v : v; }

void RunMon_Init(RunMonCtx *ctx, const RunMonCfg *cfg)
{
    if (ctx == NULL) return;
    memset(ctx, 0, sizeof(*ctx));
    if (cfg != NULL) ctx->cfg = *cfg;
    if (ctx->cfg.idle_rpm <= 0) ctx->cfg.idle_rpm = 30;
    if (ctx->cfg.iq_idle_ma <= 0) ctx->cfg.iq_idle_ma = 300;
    if (ctx->cfg.iq_stall_ma <= 0) ctx->cfg.iq_stall_ma = 1000;
    if (ctx->cfg.iq_overload_ma <= 0) ctx->cfg.iq_overload_ma = 5000;
    if (ctx->cfg.stall_ms == 0U) ctx->cfg.stall_ms = 200U;
    if (ctx->cfg.debounce_ms == 0U) ctx->cfg.debounce_ms = 50U;
    ctx->state = RUNMON_IDLE;
    ctx->cand = RUNMON_IDLE;
    ctx->inited = 1U;
}

static RunMonState rm_classify(const RunMonCfg *c, const RunMonSample *s)
{
    int32_t aq = rm_abs(s->iq_ma);
    if (rm_abs(s->spd_rpm) < c->idle_rpm) {
        return (aq >= c->iq_stall_ma) ? RUNMON_STALL : RUNMON_IDLE;
    }
    if (aq < c->iq_idle_ma) return RUNMON_IDLE;   /* вращение без момента — выбег */
    return ((s->iq_ma > 0) == (s->spd_rpm > 0)) ? RUNMON_MOTORING : RUNMON_REGEN;
}

RunMonState RunMon_Update(RunMonCtx *ctx, const RunMonSample *s)
{
    if (ctx == NULL || s == NULL || !ctx->inited) return RUNMON_IDLE;

    int32_t aq = rm_abs(s->iq_ma);
    if (ctx->state != RUNMON_IDLE) {
        ctx->run_ms++;
        ctx->i2t_ma2ms += (uint64_t)((int64_t)s->id_ma * s->id_ma + (int64_t)s->iq_ma * s->iq_ma);
    }
    if (aq >= ctx->cfg.iq_overload_ma) ctx->overload_ms++;

    RunMonState c = rm_classify(&ctx->cfg, s);
    if (c != ctx->state) {
        if (c == ctx->cand) ctx->cand_ms++;
        else { ctx->cand = c; ctx->cand_ms = 1U; }
        uint16_t need = (c == RUNMON_STALL) ? ctx->cfg.stall_ms : ctx->cfg.debounce_ms;
        if (ctx->cand_ms >= need) {
            RunMonState prev = ctx->state;
            ctx->state = c;
            ctx->cand_ms = 0U;
            if (prev == RUNMON_IDLE && c == RUNMON_MOTORING) ctx->cycles++;
        }
    } else {
        ctx->cand = c;
        ctx->cand_ms = 0U;
    }

    if (ctx->state == RUNMON_STALL) ctx->stall_ms_total++;
    return ctx->state;
}
