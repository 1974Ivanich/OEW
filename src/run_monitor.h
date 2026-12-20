#ifndef RUN_MONITOR_H
#define RUN_MONITOR_H

#include <stdint.h>

/*
 * Бортовая классификация режимов и счётчик ресурса (advisory, без ML).
 *
 * Тик 1 мс. Состояние меняется после подтверждения (гистерезис):
 *   IDLE     — |spd| < idle_rpm и |Iq| < iq_stall_ma;
 *   MOTORING — |spd| >= idle_rpm, знак Iq совпадает со знаком spd;
 *   REGEN    — |spd| >= idle_rpm, знак Iq противоположен знаку spd;
 *   STALL    — |spd| < idle_rpm, |Iq| >= iq_stall_ma дольше stall_ms (упор/застревание).
 *
 * Счётчики (RAM, сбрасываются при перезагрузке):
 *   cycles        — переходы IDLE -> MOTORING;
 *   run_ms        — время вне IDLE;
 *   stall_ms_total, overload_ms — накопленные мс;
 *   i2t_ma2ms     — интеграл (Id^2 + Iq^2) dt, мА^2*мс, только вне IDLE.
 */

typedef enum {
    RUNMON_IDLE = 0,
    RUNMON_MOTORING,
    RUNMON_REGEN,
    RUNMON_STALL
} RunMonState;

typedef struct {
    int32_t spd_rpm;
    int32_t iq_ma;
    int32_t id_ma;
} RunMonSample;

typedef struct {
    int32_t idle_rpm;        /* |spd| < idle_rpm — вращения нет */
    int32_t iq_idle_ma;      /* |Iq| < iq_idle_ma — момента нет (выбег) */
    int32_t iq_stall_ma;     /* |Iq| >= iq_stall_ma при невращении — упор */
    int32_t iq_overload_ma;  /* |Iq| >= iq_overload_ma — перегрузка */
    uint16_t stall_ms;       /* подтверждение STALL */
    uint16_t debounce_ms;    /* подтверждение остальных переходов */
} RunMonCfg;

typedef struct {
    RunMonCfg cfg;
    RunMonState state;
    RunMonState cand;
    uint16_t cand_ms;
    uint32_t cycles;
    uint32_t run_ms;
    uint32_t stall_ms_total;
    uint32_t overload_ms;
    uint64_t i2t_ma2ms;
    uint8_t inited;
} RunMonCtx;

/* Согласованный снимок для чтения из main() при работающем ISR-писателе:
 * 32-битные поля читаются атомарно, 64-битное i2t_ma2ms — с повтором hi/lo,
 * пока значение не перестанет меняться между двумя чтениями. */
typedef struct {
    RunMonState state;
    uint32_t cycles;
    uint32_t run_ms;
    uint32_t stall_ms_total;
    uint32_t overload_ms;
    uint64_t i2t_ma2ms;
} RunMonSnapshot;

/* Нулевые поля cfg заменяются значениями по умолчанию. */
void RunMon_Init(RunMonCtx *ctx, const RunMonCfg *cfg);
/* Один вызов = 1 мс. Возвращает текущее подтверждённое состояние. */
RunMonState RunMon_Update(RunMonCtx *ctx, const RunMonSample *s);
void RunMon_Snapshot(const RunMonCtx *ctx, RunMonSnapshot *out);

#endif
