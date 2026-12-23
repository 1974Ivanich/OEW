# ТЗ: 4 токовых канала Ia/Ib/Ic/Iобщ, единая калибровка нуля и удаление I1/I2/Ires

## Объект

Этап 1 (пины и `.ioc`), safety-файл поимённо:

- `OEW_Motor.ioc` — только после согласования таблицы пинов;
- `pinout.md` — таблица каналов, ограничения, `JP8` и тайминги;
- `scripts/cubemx_check.py` — эталон `EXPECTED_PINS` и проверка injected-каналов
  всех задействованных АЦП (ADC1/2/3/4); логику сверки не ослаблять;
- проверка: `python scripts/cubemx_check.py` → PASS.

Этап 2 (прошивка), safety-модули поимённо:

- `src/adc.c`, `src/adc.h` — канальный слой, калибровка, геттеры;
- `src/protect.c` — overcurrent по четырём каналам;
- `src/autotune.c` — переход на новые геттеры и проверка `rc` калибровки;
- `src/cli.c`, `src/cli.h` — команды `a`, `a?`, `c`, `ci`;
- `src/map_capture_port.c`, `src/map_capture.c`, `src/map_capture.h`,
  `src/map_capture_profiles.c`, `src/map_measurement_solver.c` — поля `AdcFrame`
  и подпись калибровки; логика карты не перепроектируется;
- `src/current_reconstruct.c`, `src/current_reconstruct.h` — только имена полей
  `AdcFrame`/`PhaseCurrents`, логика реконструкции не меняется;
- `main.c` — телеметрия, CLI-обёртки, инициализация АЦП;
- `tests/**` — хостовые и Python-тесты, затронутые полями и токенами;
- `tools/*.py` — только парсеры телеметрии `@ADC`/`@CI`/`@FOC`;
- этот файл `docs/tz/TZ_CURRENT_CHANNELS_4_ADC.md`.

Вне пакета: `src/foc.c` (переход FOC на фазные токи и снятие карты — отдельное
ТЗ); `src/pwm*`, `src/vf*`, `src/protect*` кроме `protect.c`;
`OEW_Motor.ioc` до этапа 1; флаги default-deny `OEW_MAP_CAPTURE`/`OEW_MAP_L3`;
`ENC_Calibrate`.

## Проблема (подтверждено)

1. Прошивка `main` работает на старой топологии: `AdcFrame` содержит
   `raw_idc1/raw_idc2/raw_ct`, `idc1_ma/idc2_ma/ict_ma` (`src/adc.h`),
   `src/adc.c` конвертирует их через `ADC_DC_SHUNT_UV_PER_A`,
   `ADC_DC_SHUNT1_UV_PER_A`, `ADC_DC_SHUNT2_UV_PER_A`, `ADC_CT_UV_PER_A`.
   В `OEW_Motor.ioc` заведены только `PA0/ADC2_IN1`, `PA1/ADC2_IN2`,
   `PA6/ADC2_IN3`, `PC4/ADC2_IN5`.
2. `ADC_CalibrateOffsets()` принимает выборку по `adc_bipolar_sample_is_usable()`
   (`1 < raw < 4094`), не проверяет среднее и размах и выставляет
   `offsets_valid = 1` при любом среднем в 2…4093. При `FOC_Start` калибровка
   вызывается только при `!ADC_OffsetsAreValid()`, поэтому ложный `valid=1`
   пропускает калибровку (`src/foc.c`, `FOC_Start`). Для старых каналов это
   давало фантомный ток ≈ 40 А по I1 при среднем 57 и реальном нуле 2048
   (`src/adc.h`, `ADC_DC_SHUNT1_UV_PER_A = 40320` мкВ/А).
3. Канал `Ires` допускает нижний рельс (`adc_ct_sample_is_usable`, `raw ≈ 0`),
   поэтому единого окна вокруг середины шкалы для него быть не может; в новой
   топологии `Ires` отсутствует.
4. `src/autotune.c` вызывает `ADC_CalibrateOffsets()` в семи местах и не
   проверяет возврат: `AT_TestBegin`, `Autotune_DetectChannel`,
   `Autotune_HoldVector`, `Autotune_ServiceVector`, `Autotune_ProbeDuty`,
   `Autotune_ProbePhase`, `AT_SafetyCheck`.
5. `cap_current_calibration_signature()` в `src/map_capture_port.c` хеширует
   `ADC_DC_SHUNT_UV_PER_A`, `ADC_CT_UV_PER_A`, `ADC_VBUS_DIVIDER`,
   `ADC_OFFSET_SAMPLES` и флаг `offsets_valid`; константы нового тракта
   `ADC_PHASE_UV_PER_A` в подписи нет. Объявленные в `src/adc.h`
   `ADC_GetConfigSignature`/`ADC_GetCurrentCalibrationSignature` нигде не
   определены.

Целевая конфигурация (источник: `docs/ina240a1_phase_current_3v3_3mohm.svg`,
SBOS662 Rev C): 4 идентичных биполярных канала `Ia`, `Ib`, `Ic`, `Iобщ`;
`INA240A1` 20 В/В, `VS = +3.3 В`, `REF1 = AGND`, `REF2 = +3.3 В`,
`Vref = 1.65 В` (середина шкалы 2048), шунт 3 мОм Kelvin, `33 Ом + 1 нФ`,
чувствительность 60 мВ/А (13.43 мА/LSB), диапазон ±24.2 А гарантированно
(±26.7 А типово). `VBUS` без изменений: PC4, делитель 1:125, команда `cv`,
порог `ADC_VBUS_OFFSET_MAX_RAW = 40`. Нулевая последовательность отдельным
каналом не измеряется: в будущем FOC считает `I0 = (Ia + Ib + Ic) / 3`.

## Требования

### Этап 1. Пины и `.ioc`

1. Принятая конфигурация: на STM32G474RE аппаратного Triple ADC нет, поэтому
   используются две пары Dual ADC (`ADC1+ADC2` и `ADC3+ADC4`), обе запускаются
   одним фронтом `TIM1_TRGO` (`JEXTSEL = 0`, rising edge) с синхронным тактом
   `HCLK/4 = 42.5 МГц` (`CKMODE = 0b11`). Таблица каналов:

   | Сигнал | Пин | ADC | Канал | Ранг | Пара |
   |---|---|---|---|---|---|
   | `Ia` | `PA0` | ADC1 (master) | `ADC1_IN1` | 1 | ADC1+ADC2 |
   | `Ib` | `PA1` | ADC2 (slave) | `ADC2_IN2` | 1 | ADC1+ADC2 |
   | `Ic` | `PB13` | ADC3 (master) | `ADC3_IN5` | 1 | ADC3+ADC4 |
   | `Iобщ` | `PB14` | ADC4 (slave) | `ADC4_IN4` | 1 | ADC3+ADC4 |
   | `VBUS` | `PC4` | ADC2 (slave) | `ADC2_IN5` | 2 | ADC1+ADC2 |

   `Ia+Ib` и `Ic+Iобщ` выбираются каждая пара одновременно; межпарный перекос
   проверяется осциллографом (ожидание ≤ 1 такт АЦП ≈ 23.5 нс при окне
   15.07 мкс). Старый `PA6/ADC2_IN3` освобождается. Учесть занятые пины
   `pinout.md` §1–§6 и перемычки MB1367: для `PA0` проверить `SB21 = OFF`
   (кнопка USER не должна сидеть на `PA0`); `SB25/SB26` относятся к HSE и к
   `PA0/PA1` отношения не имеют. Для `.ioc` заменить текущее ошибочное
   `PA0 = ADC2_IN1` на `PA0 = ADC1_IN1` (прошивка уже использует ADC1_IN1).
2. Обновить `pinout.md`: таблицу измерительных каналов, режим
   `2 × Dual Shared Injected Simultaneous`, ранги, тайминг последовательности
   (`30.7 мкс` против `46.1 мкс`: ADC2 — `Ib`, затем `VBUS`; ADC3/4 — один
   ранг), условие по `JP8`; `VBUS` остаётся `PC4/ADC2_IN5` с делителем 1:125.
3. **`JP8`:** перед работой с `INA240A1` переставить на `[2–3]`
   (`VREF+ = VDD = 3.3 В`) и подтвердить мультиметром. Заводское `[1–2]` даёт
   `3.25 В` (или `2.5 В` при `SB14 = ON`), при котором `ADC_VREF_MV = 3300` и
   ратиометричность `REF2 = VDDA` нарушены. Зафиксировать в `pinout.md` и в
   чек-листе стенда; без проверки `VREF+` энергизированные прогоны не начинать.
4. Обновить `scripts/cubemx_check.py`: `EXPECTED_PINS` под новую таблицу
   (`PA0 ADC1_IN1`, `PA1 ADC2_IN2`, `PB13 ADC3_IN5`, `PB14 ADC4_IN4`,
   `PC4 ADC2_IN5`, без `PA6`), проверку injected-каналов вести раздельно для
   ADC1 (`{1}`), ADC2 (`{2,5}`), ADC3 (`{5}`), ADC4 (`{4}`) и проверять
   ранги/JSQR каждого АЦП, а не только ADC2. Значения каналов в `src/adc.h`
   (`ADC_CH_IA`, `ADC_CH_IB`, `ADC_CH_IC`, `ADC_CH_IBUS`, `ADC_CH_VBUS` и
   инстансы) обязаны совпадать с таблицей и `.ioc`. `python scripts/cubemx_check.py`
   должен дать PASS на новом `.ioc`; без утверждённой таблицы, `JP8` и PASS
   этап 2 не начинать.

### Этап 2. Канальный слой АЦП

5. Ввести один масштаб `ADC_PHASE_UV_PER_A = 60000L` для всех четырёх токовых
   каналов (`src/adc.h`). Удалить `ADC_DC_SHUNT_UV_PER_A`,
   `ADC_DC_SHUNT1_UV_PER_A`, `ADC_DC_SHUNT2_UV_PER_A`, `ADC_CT_UV_PER_A` и
   конвертер `calc_ct_ma`/`calc_dc_shunt_ma` в старом виде; все четыре канала
   считать по одной формуле `(raw - offset) * ADC_VREF_MV * 1e6 / (ADC_MAX_CODE * ADC_PHASE_UV_PER_A)`.
6. `AdcFrame` (`src/adc.h`) содержит поля `raw_ia`, `raw_ib`, `raw_ic`,
   `raw_ibus`, `raw_vbus`, `ia_ma`, `ib_ma`, `ic_ma`, `ibus_ma`, `vbus_mv`,
   `sequence`, `timestamp_cycles`, `tim1_sector`, `sample_window`, `status`.
   Поля и геттеры `idc1/idc2/ict`, `ADC_GetRawI1/I2/Ires`,
   `ADC_GetI1_mA/I2_mA/Ires_mA`, `ADC_GetOffsetI1/I2/Ires` удаляются; вместо них
   `ADC_GetRawIa/Ib/Ic/Ibus`, `ADC_GetIa_mA/Ib_mA/Ic_mA/Ibus_mA`,
   `ADC_GetOffsetIa/Ib/Ic/Ibus`. `ADC_GetRawVbus`, `ADC_GetVbus_mV`,
   `ADC_GetOffsetVbus` сохраняются.
7. Вторая пара АЦП (`ADC3+ADC4`) и сборка кадра из двух пар:

   - включить `RCC_AHB2ENR_ADC345EN`, сброс `RCC_AHB2RSTR_ADC345RST`;
     `ADC345_COMMON->CCR`: `CKMODE = 0b11` (HCLK/4 = 42.5 МГц),
     `DUAL = 0b00101` (`DualJ`, injected simultaneous only); `ADC5` не включать;
   - `JSQR`: ADC1 — rank1 `ADC1_IN1` (`Ia`); ADC2 — rank1 `ADC2_IN2` (`Ib`),
     rank2 `ADC2_IN5` (`VBUS`); ADC3 — rank1 `ADC3_IN5` (`Ic`); ADC4 — rank1
     `ADC4_IN4` (`Iобщ`); на обеих парах `JEXTSEL = 0` (`TIM1_TRGO`), передний
     фронт, `JQDIS = 1`;
   - все четыре АЦП инициализируются одинаково (disable, сброс, `ADCAL`,
     enable); `ADC3` — master пары ADC3+ADC4, `ADC4` — slave; `JADSTART`
     пишется только мастерам (`ADC1`, `ADC3`); `ADC_InjectedStart`,
     `ADC_InjectedStop`, `ADC_InjectedIsArmed` и защита «АЦП занят» в
     регулярном чтении учитывают обе пары;
   - прерывания: у G474 отдельные векторы `ADC3_IRQn` и `ADC4_IRQn` (общего
     `ADC3_4_IRQn` нет) в дополнение к `ADC1_2_IRQn`, приоритет 0; обработчики
     обслуживают `JEOS`, `OVR`, `JQOVF` всех четырёх АЦП; кадр публикуется
     один раз только после завершения обеих пар (ADC2 `JEOS` и готовность пары
     ADC3/4), порядок прихода пар не важен; ошибка, переполнение или
     десинхронизация любой пары помечает кадр невалидным;
   - регулярное чтение для `c`, `ci`, `cv` умеет читать каналы на ADC1/ADC2/
     ADC3/ADC4 и проверяет `JADSTART` на всех четырёх; `ADC_CalibrateOffsets` и
     `ADC_CiCollectWindow` читают `Ia/Ib/Ic/Iобщ` с их АЦП;
   - ожидаемая длительность последовательности 30.7 мкс (ADC2: `Ib` + `VBUS` =
     2 × 15.36 мкс; ADC3/4 — один ранг 15.36 мкс); фактический межпарный
     перекос (ожидание ≤ 1 такт АЦП ≈ 23.5 нс) и длительность проверить на
     стенде осциллографом, результат — в `pinout.md`/отчёте;
   - `ADC_CalibrateVbusOffset()` и команда `cv` не меняются.
8. `adc_bipolar_sample_is_usable()` применяется ко всем четырём токовым
   каналам (нижний и верхний рельс — насыщение), для `VBUS` остаётся
   `adc_vbus_sample_is_usable()` (только верхний рельс). Время выборки
   `SMP = 640.5` такта сохраняется для всех задействованных каналов на всех
   четырёх АЦП.

### Калибровка нуля `c`

9. Предусловие: `PWM_IsEnabled() == false`, injected остановлен
   (`JADSTART == 0`), ток во всех четырёх каналах 0 А. При нарушении —
   отказ без изменения смещений и без `offsets_valid = 1`.
10. Сбор: `ADC_OFFSET_SAMPLES = 256` сэмплов на каждый из четырёх каналов;
    для каждого канала считать `avg = sum / valid`, `min`, `max` по выборкам,
    прошедшим `adc_bipolar_sample_is_usable`. Порог пригодных выборок —
    `valid >= ADC_OFFSET_SAMPLES / 2` на канал; иначе отказ `-1`.
11. Гейты приёмки для каждого из четырёх каналов одинаковы:
    - окно нуля: `1950 <= raw_avg <= 2146` (2048 ± 98 кодов = ±79.0 мВ);
    - размах: `max - min <= 10` кодов.
    Границы включающие: 1950, 2146 и размах 10 допустимы; 1949, 2147 и
    размах 11 отклоняются. Константы называются `ADC_BIPOLAR_ZERO_MIN_RAW`,
    `ADC_BIPOLAR_ZERO_MAX_RAW`, `ADC_BIPOLAR_SPAN_MAX_RAW`.
12. Fail-closed: отказ любого канала (окно, размах или нехватка выборок) —
    `offsets_valid = 0`, `adc_stats.calibration_fail_count++`,
    `adc_publish_error(ADC_FRAME_CALIBRATION_INVALID)`, ни одно из смещений
    `offset_ia/ib/ic/ibus` не изменяется (частичного коммита нет). Коды:
    `-1` занятость АЦП/нехватка выборок, `-2` окно, `-3` размах; приоритет
    `-2` перед `-3`. Успех: все четыре смещения записаны, `offsets_valid = 1`,
    возврат `0`.
13. `ADC_CalibrateOffsets_256()` остаётся алиасом `ADC_CalibrateOffsets()`.
    `ADC_Init()` по-прежнему сбрасывает `offsets_valid = 0`.
14. Команда `c` (`src/cli.c`):
    - успех: `@ADC:CAL:offset_ia=%u:offset_ib=%u:offset_ic=%u:offset_ibus=%u\r\n> `;
    - отказ: `@ADC:CAL:FAIL:rc=%d (0=OK -1=busy/not converged -2=zero window -3=noise span)\r\n> `;
    - при `PWM_IsEnabled()` — прежний текст `err: PWM running — stop FOC/Vf first`.
15. Команды `a`, `a?`, `ci` перевести на новые имена:
    - `a`: `@ADC:IA=%u:IB=%u:IC=%u:IBUS=%u:VBUS=%u\r\n> `;
    - `a?`: `@ADC:STATUS:offset_ia=%u:offset_ib=%u:offset_ic=%u:offset_ibus=%u:offset_vbus=%u:vbus_valid=%u:stream=%lu\r\n> `;
    - `ci 0` собирает окна всех четырёх каналов, `ci 1|2|3|4` — Ia/Ib/Ic/Iобщ;
      токены `@CI` используют `raw_ia/raw_ib/raw_ic/raw_ibus` (avg/min/max),
      `dt_ms`, `vbus_mv`. Окно `CI` не коммитит смещения.

### Защита, телеметрия, автозапуск, подпись

16. `PROTECT_CheckFrame()` и `PROTECT_Check()` (`src/protect.c`) проверяют
    overcurrent по всем четырём каналам:
    `|Ia| > PROTECT_I_MAX_MA || |Ib| > PROTECT_I_MAX_MA ||
    |Ic| > PROTECT_I_MAX_MA || |Iобщ| > PROTECT_I_MAX_MA`; `VBUS` — как раньше.
    `PROTECT_RequestClear()` проверяет все четыре канала против
    `PROTECT_I_MAX_MA / 2`. Старые `idc1/idc2` из проверки исключены.
17. Телеметрия `main.c` (`@ADC`, `@FOC`, `@MC`) и парсеры `tools/*.py`,
    `tests/test_*.py` переводятся на токены `IA/IB/IC/IBUS` (для `@MC` —
    `ia/ib/ic/ibus`); старые токены `I1/I2/Ires` в прошивке, тестах и
    инструментах отсутствуют. `@FOC` при заблокированном FOC печатает
    текущие значения каналов без изменения бюджета строки
    (`tests/telemetry_budget_test.c` обновляется при необходимости).
18. `src/autotune.c`: все обращения перевести на новые геттеры и поля; во всех
    семи вызовах `ADC_CalibrateOffsets()` проверять `rc`: при `rc != 0` не
    включать мосты (`PWM_Disable()`, `ADC_InjectedStop()`,
    `g_autotune_busy = 0`), печатать `@AT:ERROR:CAL_FAILED:rc=%d\r\n`,
    возвращать отрицательный код; `AT_TestBegin` при отказе восстанавливает
    прежнее состояние ADC IRQ. Функциональная переработка `ch`/`chu`/`chv`/`chw`
    под фазные каналы в этот пакет не входит — только компиляция и fail-closed
    на калибровке.
19. `cap_current_calibration_signature()` (`src/map_capture_port.c`) хеширует:
    `ADC_PHASE_UV_PER_A`, `ADC_VBUS_DIVIDER`, `ADC_OFFSET_SAMPLES`,
    `ADC_OffsetsAreValid() ? 1u : 0u`. Старые `ADC_DC_SHUNT_UV_PER_A` и
    `ADC_CT_UV_PER_A` из подписи удаляются. Фиксированные подписи профилей
    (`MAP_CAPTURE_BOARD_CAL_SIG` в `src/map_capture_profiles.c`) и тесты,
    сравнивающие CRC/подписи, обновляются; старые map-артефакты считаются
    несовместимыми.
20. FOC в этом пакете не переводится на фазные токи. `FOC_Start` без
    загруженной карты по-прежнему возвращает `FOC_START_MAP_UNVERIFIED` (`-2`),
    `Current_Reconstruct()` и `CurrentMap_*` продолжают компилироваться на новых
    полях механически; старые карты отклоняются по новой подписи. Default-deny
    `OEW_MAP_CAPTURE`/`OEW_MAP_L3` не меняется.
21. `mcarm`/`MapCapture_Arm` при `offsets_valid = 0` отклоняет arm по
    существующему гейту; `@MC:ARM` печатает `offsets_valid=0`.

## Чек-лист обещанного

| # | Обещано | Чем проверяется | Статус |
|---|---|---|---|
| 1 | Таблица пинов 4 каналов + `2 × Dual Simultaneous` от `TIM1_TRGO` | `pinout.md`, `OEW_Motor.ioc`, `python scripts/cubemx_check.py` PASS | — |
| 1a | `JP8 = [2–3]`, `VREF+ = VDD = 3.3 В` проверен мультиметром | `pinout.md`, чек-лист стенда, замер | — |
| 1b | `scripts/cubemx_check.py` обновлён под ADC1/2/3/4 и новые пины, не ослаблен | diff скрипта; PASS на новом `.ioc` | — |
| 1c | ADC3/4: тактирование, `DualJ`, JSQR, отдельные `ADC3_IRQn`/`ADC4_IRQn`, сборка кадра из двух пар | `src/adc.c`; хостовые тесты; ревью diff | — |
| 2 | `ADC_PHASE_UV_PER_A = 60000L`; старые DC/CT константы удалены | `grep` по `src/adc.h`, `src/adc.c`; `make` | — |
| 3 | Поля и геттеры Ia/Ib/Ic/Ibus; I1/I2/Ires удалены из кода | `grep -R "idc1\|idc2\|raw_ct\|ict_ma\|GetI1_mA\|GetI2_mA\|GetIres_mA\|GetRawI1\|GetRawI2\|GetRawIres\|offset_i1\|offset_i2\|offset_ires" src main.c tests tools` — пусто; `make test` | — |
| 4 | Калибровка 256 сэмплов на канал, avg/min/max | `tests/adc_frame_host_test.exe`; `src/adc.c` | — |
| 5 | Окно 1950…2146 и размах ≤10 на каждый из 4 каналов | `tests/adc_frame_host_test.exe`: 57, 4000, 1949/1950/2146/2147, размах 10/11 | — |
| 6 | Отказ любого канала: `offsets_valid=0`, смещения не изменены | `tests/adc_frame_host_test.exe` (проверка сохранения старых смещений) | — |
| 7 | Тексты `c`, `a`, `a?`, `ci` | `tests/cli_test.exe` точное сравнение; `make test` | — |
| 8 | Защита по всем 4 каналам и `/2` при сбросе | `tests/protect_frame_host_test.c`, новые кейсы по Ib/Ic/Ibus | — |
| 9 | Автозапуск проверяет `rc` во всех 7 вызовах | `grep -n ADC_CalibrateOffsets src/autotune.c` — у каждого проверка; ревью diff | — |
| 10 | Подпись калибровки с `ADC_PHASE_UV_PER_A` | `src/map_capture_port.c`; `tests/map_capture_port_test.exe` | — |
| 11 | FOC без карты → `-2`; default-deny флаги не тронуты | `tests/foc_start_gate_test.exe`; diff `main.c` | — |
| 12 | `VBUS`/`cv` без изменений | diff `src/adc.c`, `src/cli.c`; `tests/adc_vbus_scale_test.exe` | — |
| 13 | `make` и `make test` зелёные | прогон, лог в отчёте | — |
| 14 | FOC на фазные токи, снятие карты, `ENC_Calibrate` не тронуты | `git diff --stat` | — |

Отложено в отдельные пакеты: переход FOC на Ia/Ib/Ic и снятие карты
реконструкции/`CurrentMap_*`; `ENC_Calibrate` в CLI; функциональная переделка
`ch*`/`rr`/`noload` автозапуска под фазные каналы. Снято: канал `Ires` и нижний
рельс в калибровке; отдельные константы DC-шунтов.

## Формат отчёта исполнителя

Отчёт — пять полей, в этом порядке, без вступлений и пересказа ТЗ:

1. **Сделано** — номера пунктов чек-листа, пути файлов, SHA коммитов.
2. **Не сделано или упрощено** — номер пункта и причина.
3. **Отклонения от ТЗ** — что сделано вместо или сверх требований и почему.
4. **Сомнения** — что не проверено, что получено одним прогоном, какие числа — оценка.
5. **Нужно от владельца** — решения, доступы, железо; одним списком.

## Перед сдачей текста

Проверить новый/изменённый `.md` поиском по левой колонке
`docs/GLOSSARY_TERMS.md`, орфографией и чтением неспециалиста.

## Приёмка

- `make` — PASS; `make test` — PASS (hosted + QEMU + pytest + hwt-sim +
  spec-check).
- `python scripts/cubemx_check.py` — PASS после правки `.ioc` и эталона пинов.
- `git diff --check` — чисто; изменённые файлы только из раздела «Объект».
- Перед включением HV: `JP8 = [2–3]`, мультиметром `VREF+ = 3.3 В` (на стенде);
  без этого прогон не считается принятым.
- Негативный тест: среднее 57 и 4000 по любому из четырёх каналов дают
  `@ADC:CAL:FAIL:rc=-2`, `offsets_valid = 0`, старые смещения на месте;
  размах 11 даёт `rc=-3`; `FOC_Start` при отсутствии карты — `-2`;
  `autotune` после `rc != 0` не включает мосты.
- `grep` по старым именам каналов в `src/`, `main.c`, `tests/`, `tools/` —
  пусто (кроме исторических `docs/archive/` и пояснительных комментариев).
- Критерий провала: любой путь, где при среднем вне 1950…2146 или размахе > 10
  выставляется `offsets_valid = 1` либо обновляется хотя бы одно смещение;
  либо старый канал `I1/I2/Ires` остался в активном коде/телеметрии; либо
  FOC стартует без карты.

Что пакет доказывает: четыре унифицированных биполярных канала читаются и
калибруются по единому правилу; ложный нуль и шумный размах не проходят в
`offsets_valid`; защита проверяет все четыре канала; подпись калибровки
отражает новый тракт; FOC остаётся заблокированным до отдельного ТЗ.

Что пакет не доказывает: реальные смещения и шум платы INA240A1 (проверяет
стенд по `docs/tz/TZ_PHASE_CURRENT_PC3.md` §5); правильность выбора пинов и
одновременность выборки (подтверждается этапом 1 и осциллографом); работу FOC
на фазных токах; пригодность старых карт.
