# ТЗ: окно и размах нуля в `ADC_CalibrateOffsets` (fail-closed калибровка смещений)

## Объект

Файлы, которые пакет разрешает менять:

- `src/adc.c` — safety-модуль, поимённо: `ADC_CalibrateOffsets`, вспомогательные проверки нуля;
- `src/adc.h` — safety-модуль, поимённо: константы окна и размаха;
- `src/autotune.c` — обработка `rc != 0` во всех вызовах калибровки;
- `src/cli.c` — текст отказа команды `c`;
- `tests/adc_frame_host_test.c`, `tests/cli_test.c`;
- `docs/tz/TZ_ADC_OFFSET_CALIBRATION_WINDOW.md` (этот файл).

Вне пакета: `src/foc.c`, `src/pwm*`, `src/protect*`, `src/vf*`, `OEW_Motor.ioc`, `main.c`,
каналы `Ires`/`VBUS` в смысле смены их критериев, фазные каналы и `ADC_PHASE_UV_PER_A`
(отдельный пакет), `ENC_Calibrate` (отдельный пакет), `cap_current_calibration_signature`
(отдельный пакет).

## Проблема (подтверждено)

1. `ADC_CalibrateOffsets()` в `src/adc.c` принимает выборку через
   `adc_bipolar_sample_is_usable()` (`src/adc.c`), то есть по условию
   `1 < raw < 4094`. Проверка среднего на середину шкалы и размаха отсутствует:
   при `valid_dc >= ADC_OFFSET_SAMPLES / 2` (128 из 256) функция записывает
   `offset_idc1/offset_idc2 = sum / valid_dc` и выставляет `offsets_valid = 1`
   при любом среднем в диапазоне 2…4093, включая 57 (число 57 доложено с лога
   20.12; самого лога в репозитории нет, `logs/` вне git; путь кода подтверждён).
2. Следствие в `src/foc.c`, `FOC_Start`: калибровка вызывается только при
   `!ADC_OffsetsAreValid()`. Ложный `offsets_valid = 1` пропускает калибровку,
   и расчёт `calc_dc_shunt_ma()` берёт `offset = 57` вместо фактической середины
   2048. При реальном нуле 2048 разность 1991 код × 3300 мВ / 4095 = 1604 мВ;
   при `ADC_DC_SHUNT1_UV_PER_A = 40320` мкВ/А (`src/adc.h`) это ≈ 39.8 А
   фантомного тока по I1 и ≈ 25.5 А по I2 (`ADC_DC_SHUNT2_UV_PER_A = 63000` мкВ/А).
   Тот же флаг читают гейт `MapCapture` (`src/map_capture.c`) и ответ `mcarm`
   (`main.c`).
3. `src/autotune.c` вызывает `ADC_CalibrateOffsets()` в семи местах:
   `AT_TestBegin`, `Autotune_DetectChannel`, `Autotune_HoldVector`,
   `Autotune_ServiceVector`, `Autotune_ProbeDuty`, `Autotune_ProbePhase`,
   `AT_SafetyCheck`. Возврат игнорируется во всех семи; после отказа калибровки
   путь автозапуска продолжает включение мостов.
4. Нормальные нули стенда лежат внутри окна: 2039 и 2068
   (`docs/BENCH_SESSION_20260823.md`), разброс канала `ci 0` доступен отдельно
   (`ADC_CiCollectWindow`, `src/adc.c`). Канал `Ires` (PA6/ADC2_IN3) по
   конструкции стоит на нижнем рельсе: `raw ≈ 0` — легитимный нуль
   (`adc_ct_sample_is_usable`, комментарий в `src/adc.c`; тест
   `tests/adc_frame_host_test.c` проверяет `offset_ires = 0` и `2049`).
   Поэтому окно середины шкалы к `Ires` неприменимо.

## Требования

1. В `src/adc.h` ввести константы с именами и значениями:
   - `ADC_BIPOLAR_ZERO_MIN_RAW = 1950u`;
   - `ADC_BIPOLAR_ZERO_MAX_RAW = 2146u`;
   - `ADC_BIPOLAR_SPAN_MAX_RAW = 10u`.

   Окно 1950…2146 — это 2048 ± 98 кодов (98 × 3.3 В / 4095 = 79.0 мВ, при
   чувствительности INA240A1 60 мВ/А из `docs/ina240a1_phase_current_3v3_3mohm.svg`
   это ±1.32 А). Размах 10 кодов соответствует критерию ±5 кодов из
   `docs/tz/TZ_PHASE_CURRENT_PC3.md` §2.1. Порог 2048 = VDDA/2 = 1.65 В.

2. В `ADC_CalibrateOffsets()` (`src/adc.c`) для каналов I1 и I2 независимо друг от
   друга накапливать по выборкам, прошедшим `adc_bipolar_sample_is_usable`:
   сумму, минимум и максимум. После цикла, до записи новых значений смещений:

   - если `valid_dc < ADC_OFFSET_SAMPLES / 2` — поведение как сейчас, возврат `-1`;
   - для каждого из I1 и I2 проверить среднее
     `mean = sum / valid_dc` (целочисленное деление, как сейчас):
     `ADC_BIPOLAR_ZERO_MIN_RAW <= mean <= ADC_BIPOLAR_ZERO_MAX_RAW`;
   - для каждого из I1 и I2 проверить `max - min <= ADC_BIPOLAR_SPAN_MAX_RAW`.

   При нарушении окна хотя бы по одному из I1/I2: `offsets_valid = 0`,
   `adc_stats.calibration_fail_count++`, `adc_publish_error(ADC_FRAME_CALIBRATION_INVALID)`,
   ни одно из `offset_idc1/offset_idc2/offset_ct` не изменяется, возврат `-2`.
   При нарушении размаха при пройденном окне: те же действия, возврат `-3`.
   Приоритет причин: сначала окно обеих каналов (`-2`), затем размах обеих
   каналов (`-3`). Сравнения границ включающие: 1950 и 2146 допустимы,
   1949 и 2147 отклоняются; размах 10 допустим, 11 отклоняется.

3. Канал `Ires` (CT) не получает ни окна, ни проверки размаха. Его путь остаётся
   прежним: `adc_ct_sample_is_usable(rct)` (только верхний рельс), порог
   `valid_ct >= ADC_OFFSET_SAMPLES / 2`. Отказ CT сохраняет наблюдаемые смещения
   I1/I2 (как сейчас в `ADC_CalibrateOffsets`), ставит `offsets_valid = 0`,
   увеличивает `calibration_fail_count`, публикует
   `ADC_FRAME_CALIBRATION_INVALID` и возвращает `-4` (прежний `-1` заменён
   кодом причины; `-1` остаётся для занятости ADC (`JADSTART`) и нехватки
   пригодных выборок `valid_dc`).

4. `ADC_CalibrateOffsets_256()` остаётся алиасом `ADC_CalibrateOffsets()`,
   `ADC_Init()` по-прежнему сбрасывает `offsets_valid = 0`,
   `adc_frame_status()` и допустимые границы выборок не меняются.
   `ADC_CalibrateVbusOffset()` не меняется.

5. Команда `c` (`src/cli.c`) при `rc != 0` печатает строку
   `@ADC:CAL:FAIL:rc=%d (0=OK -1=busy/not converged -2=zero window -3=noise span -4=Ires unqualified)\r\n> `.
   Успешный ответ `@ADC:CAL:offset_i1=…:offset_i2=…:offset_ires=…` не меняется.

6. В `src/autotune.c` ни один путь не включает мосты после `rc != 0` от
   `ADC_CalibrateOffsets()`:

   - у всех семи вызовов проверяется возврат;
   - при отказе: `PWM_Disable()`, `ADC_InjectedStop()`, `g_autotune_busy = 0`,
     телеметрия `@AT:ERROR:CAL_FAILED:rc=%d\r\n`; публичный вход автозапуска
     возвращает отрицательный код (`-7` при прямом вызове и отказе
     `AT_TestBegin`, `-5` при отказе `AT_SafetyCheck`); `PWM_Enable` и
     `both_enable()` до проверки не вызываются;
   - `AT_TestBegin` возвращает `-1` при отказе калибровки и не оставляет ADC IRQ
     выключенным, если до входа IRQ был включён.

7. В `tests/adc_frame_host_test.c` добавить проверки (значения из требований 2–3):

   - среднее 57 при I2 = 2073 и Ires = 0 → `-2`, `!ADC_OffsetsAreValid()`,
     ранее сохранённые смещения не изменились, `calibration_fail_count` вырос на 1;
   - среднее 4000 → `-2`;
   - границы: 1950 и 2146 → `0`; 1949 и 2147 → `-2`;
   - размах 11 кодов → `-3`; размах 10 кодов → `0`;
   - `Ires = 0` и `Ires = 2049` при валидных I1/I2 → `0` (существующие кейсы
     сохраняются);
   - CT на верхнем рельсе (`rct = 4094`) при валидных I1/I2 → `-4`,
     `!ADC_OffsetsAreValid()`.

   Для кейсов размаха тестовый хук регулярного чтения должен уметь выдавать
   последовательность выборок (счётчик вызовов в `tests/adc_frame_host_test.c`);
   production-код хуков не получает.

8. В `tests/cli_test.c` добавить подмену `rc` заглушки `adc_cal` и проверку
   строки отказа для `-2` (и хотя бы `-4`) в точном формате требования 5;
   существующую проверку успешного `c` и парность IRQ не менять.

## Чек-лист обещанного

| # | Обещано | Чем проверяется | Статус |
|---|---|---|---|
| 1 | Константы окна 1950/2146 и размаха 10 в `src/adc.h` | `grep` по `ADC_BIPOLAR_ZERO_MIN_RAW`/`ADC_BIPOLAR_ZERO_MAX_RAW`/`ADC_BIPOLAR_SPAN_MAX_RAW`; `make` | — |
| 2 | Среднее вне окна → `-2`, `offsets_valid = 0`, смещения не записаны | `tests/adc_frame_host_test.exe`: среднее 57, 1949, 2147, 4000 | — |
| 3 | Размах > 10 → `-3` | `tests/adc_frame_host_test.exe`: размах 11 против 10 | — |
| 4 | Границы 1950/2146 и размах 10 принимаются | `tests/adc_frame_host_test.exe` | — |
| 5 | `Ires` на нижнем рельсе не сломан; CT-отказ → `-4` | существующие и новый кейсы `tests/adc_frame_host_test.exe` | — |
| 6 | Текст отказа `c` с кодами `-1…-4` | `tests/cli_test.exe`, точное сравнение строки | — |
| 7 | Автозапуск не возбуждает мосты при отказе калибровки | `grep` по семи вызовам `ADC_CalibrateOffsets` в `src/autotune.c` — у каждого проверка; ревью diff | — |
| 8 | `ADC_CalibrateVbusOffset`, `adc_frame_status`, `Ires`/`VBUS` критерии не изменены | diff `src/adc.c`; `tests/adc_vbus_scale_test.exe`, `tests/adc_frame_host_test.exe` | — |
| 9 | `make` и `make test` зелёные | прогон, лог в отчёте | — |
| 10 | Фазные каналы, `ADC_PHASE_UV_PER_A`, `ENC_Calibrate`, `cap_current_calibration_signature` не тронуты | `git diff --stat` | — |

Отложено в отдельные пакеты: фазные каналы и `ADC_PHASE_UV_PER_A`; правило
`current_calibration_signature`; CLI-команда для `ENC_Calibrate`. Снято:
изменение `FOC_Start` (гейт уже fail-closed и менять его не требуется); окно/размах
для `Ires` и `VBUS`.

## Формат отчёта исполнителя

Отчёт — пять полей, в этом порядке, без вступлений и пересказа ТЗ:

1. **Сделано** — номера пунктов чек-листа, пути файлов, SHA коммитов.
2. **Не сделано или упрощено** — номер пункта и причина.
3. **Отклонения от ТЗ** — что сделано вместо или сверх требований и почему.
4. **Сомнения** — что не проверено, что получено одним прогоном, какие числа — оценка.
5. **Нужно от владельца** — решения, доступы, железо; одним списком.

## Перед сдачей текста

Проверить новый/изменённый `.md` поиском по левой колонке
`docs/GLOSSARY_TERMS.md`, орфографией и чтением неспециалиста. Термины не
подменять: «коэффициент заполнения» вместо «скважность» там, где речь о PWM;
«смещение» для offset.

## Приёмка

- `make` — PASS.
- `make test` — PASS (hosted + QEMU + pytest + hwt-sim + spec-check), включая
  новые кейсы `adc_frame_host_test` и `cli_test`.
- `git diff --check` — чисто; изменённые файлы только из раздела «Объект».
- Негативный тест: среднее 57 (как на отключённом STEVAL/INA240 без питания) и
  среднее 4000 дают `@ADC:CAL:FAIL:rc=-2` и `offsets_valid = 0`; при этом
  `FOC_Start` при повторной попытке получает от калибровки `-2` и возвращает
  `FOC_START_CALIBRATION_FAILED` (`-3`), старта нет.
- Критерий провала: любой путь, где при среднем вне 1950…2146 или размахе > 10
  выставляется `offsets_valid = 1` либо обновляется хотя бы одно смещение;
  либо `autotune` после `rc != 0` вызывает `PWM_Enable`/`both_enable` или
  оставляет `g_autotune_busy = 1`.

Что пакет доказывает: ложный нуль (среднее 57) и шумный размах больше не проходят
в `offsets_valid`, смещения при отказе не подменяются, автозапуск не продолжает
работу после отказа калибровки, `Ires` на нижнем рельсе сохранён.

Что пакет не доказывает: реальный шум и реальные смещения платы INA240A1 (их
проверяет стенд по `docs/tz/TZ_PHASE_CURRENT_PC3.md` §5); корректность фазных
каналов и их масштаба; работу `ENC_Calibrate`; поведение при отказе `ADC` на
частотах выше стендовых.
