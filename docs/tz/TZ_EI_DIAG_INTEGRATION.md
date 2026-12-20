# ТЗ: интеграция advisory-диагностики EI_Diag в main()

## Объект

| Путь | Что меняется |
|---|---|
| `src/ei_diag.h` | `EI_DiagRuleCfg`, объявление `EI_Diag_RuleBackend` (оси 9 и порядок уже приведены к `FOC_SENSORS` коммитом `3b84523`) |
| `src/ei_diag.c` | детерминированный бэкенд `EI_Diag_RuleBackend` поверх `EI_Diag_GetSignalData` |
| `main.c` | статический `EI_DiagCtx`, `EI_Diag_Init`, `EI_Diag_PushSample` в `TIM6_DAC_IRQHandler` (1 кГц), `EI_Diag_Poll` в `while(1)`, строка `@EID` при смене уровня |
| `tests/ei_diag_test.c` | тесты правила-бэкенда (норма, залип, пульсации VBUS, насыщение, отказ на мусоре) |

Не менять `src/foc*`, `src/pwm*`, `src/protect*`, `src/vf*`, `src/adc*`, `OEW_Motor.ioc`.

## Проблема (подтверждено)

`src/ei_diag.c` не вызывался из прошивки: `.bss` не менялся, поведение не менялось. Обученной EON-модели нет, поэтому на плате не было ни одного бэкенда, пригодного без облака.

## Требования

1. **Сэмплирование 1 кГц.** `EI_Diag_Init` вызывается до `TIM6_Init_1kHz` (иначе ISR успевает в `memset`). В `TIM6_DAC_IRQHandler` на каждом тике: `ADC_GetI1_mA`, `ADC_GetI2_mA`, `ADC_GetIres_mA`, `FOC_GetIdMeasured_mA`, `FOC_GetIqMeasured_mA`, `ADC_GetVbus_mV`, `ENC_GetSpeed_rpm`, `FOC_GetVdInternal`, `FOC_GetVqInternal` → `EI_Diag_PushSample`. Вызов O(1), блокировок нет.
2. **Правило-бэкенд `EI_Diag_RuleBackend`.** Читает окно через `EI_Diag_GetSignalData`, считает mean/variance/min/max по 9 осям. Классы: 1 — канал тока `I1` или `I2` залип (`var < flat_var_ma2`) при активной нагрузке (`max|Id|` или `max|Iq|` ≥ `active_iq_ma`), `Ires` не проверяется — при симметричной нагрузке он около нуля и это норма; 2 — `(max−min)/mean` VBUS выше `vbus_ripple_max` при среднем VBUS > 1000 мВ (на обесточенной шине шум АЦП не должен давать класс 2); 3 — доля выборок с `|Id|` или `|Iq|` ≥ `0.95·imax_ma` выше `sat_frac_max`. При срабатывании `anomaly_score = 1`, `fault_confidence = 1`; при нечисловых данных, неверном числе признаков, `ctx == NULL` — код возврата 1 (fail-closed). `user_ctx == NULL` — пороги по умолчанию.
3. **Опрос в main.** `EI_Diag_Poll(&ei_diag_ctx, EI_Diag_RuleBackend, NULL, &ei_diag_status)` в `while(1)`; окно 64, шаг 16, пороги 0.5 / 1.5 / 0.8, `consec_required = 2`.
4. **Только телеметрия.** Строка `@EID:lvl=…:cls=…:anom=…:fconf=…:win=…:drp=…:err=…` идёт при смене уровня; состояние FOC/V/f/PROTECT не меняется.
5. **Ресурсы.** Контекст статический; фактический `.bss` 16 276 Б против 11 564 Б (+4,7 КБ) при 128 КБ ОЗУ.

## Чек-лист обещанного

| # | Обещано | Чем проверяется | Статус |
|---|---|---|---|
| 1 | Push 1 кГц из TIM6 ISR, опрос в main, `@EID` при смене уровня | сборка + прогон на плате | — |
| 2 | Правило-бэкенд: норма, залип, пульсации, насыщение, отказ на мусоре | `tests/ei_diag_test.c` (34 проверки) | — |
| 3 | Advisory: без изменения состояния FOC/V/f/PROTECT | чтение diff | — |
| 4 | Ресурсы: `.bss` ≤ 17 КБ | `arm-none-eabi-size` | — |

## Приёмка

`make`, `make test-hosted`, `pytest tests/test_ei_telemetry_export.py` зелёные; на плате `@EID` появляется только при изменении уровня, FOC/V/f без изменений.
