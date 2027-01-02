# AGENTS_STATUS.md — доска занятости

Одна строка = одна активная работа. Завершённое здесь не хранится: история — в
`git log`, отчёты — в `docs/`. Строка нужна, только если ты держишь файл,
который может тронуть другой агент; обновлять её по завершении не обязательно.
Ссылки на «Ветка» без публикации на GitHub приёмке не подлежат.

## Держат файл (открытые PR)

| Ветка (PR) | Файлы (держит) | Кто | Что нужно |
|---|---|---|---|
| ai2/map-ref-1a-3a-acs712-5a (#22) | tools/map_scope_ingest.py, tests/test_acs712_5a_map_reference.py, tools/acs712_ingest_acceptance.py | ai2 (ПК-2) | WIP, 21 коммит вне main, 15 файлов |
| ai4/map-region-geometry-revision (#12) | src/current_map_selector.*, src/map_artifact_decoder.*, src/map_candidate.c, src/map_region_certifier.c | ai4 | 25 коммитов вне main, 13 файлов; CI только у этой ветки, красный |
| ai2/tz-ls-step-analyzer (#20) | tools/ls_step_analyze.py, tests/test_ls_step_analyze.py | ai2 (ПК-2) | 23 коммита вне main, 3 файла |
| ai2/vf-overshoot-stability (#11) | main.c, src/adc_dispatch.*, docs/WEB AI TZ/TZ_WEB_AI_vf_* | ai2 (ПК-2) | 14 коммитов вне main, 30 файлов |
| ai4/foc-first-start-pc3 (#21) | src/cli.c, tests/cli_test.c, docs/TZ_FOC_FIRST_START_PC3.md | ai4 | 14 коммитов вне main, 3 файла |
| ai/real-board-auto-characterization (#7) | src/map_real_board_profile.*, tools/map_auto_characterize.py | ai | 8 коммитов вне main, 5 файлов |

## Держат файл (PR не открыт)

| Ветка / где | Файлы (держит) | Кто | Что нужно |
|---|---|---|---|
| pc3 — влито в `main` (стенд ПК-3) | src/encoder.c/.h, src/foc.c, src/cli.c/.h, main.c, Makefile, tests/cli_test.c | агент ПК-3 (стенд) | коммит `5fb850b` **запушен в `main`** (8 файлов, +71 −11), гейт `make test` зелёный. Сверх него — НЕзакоммиченная правка окна терпимости: `src/foc_run_policy.c/.h` (ждёт гейта и решения о прошивке). ВНИМАНИЕ: правит `src/cli.c` и `tests/cli_test.c`, которые держит ai4 (`ai4/foc-first-start-pc3`, #21) — при вливании обоих ожидать конфликт в этих файлах и в golden-снапшотах |
| ai2/map-cal-sig-stable (origin) | src/map_capture_port.c, src/map_capture_profiles.c | ai2 (ПК-2) | ждёт приёмки, PR не открыт |
| ai2/60v-ingest-waiver (origin) | tools/map_scope_ingest.py, tools/boar_campaign_ingest.py | ai2 (ПК-2) | ждёт приёмки, PR не открыт |
| pc3/mock-bkf-header | tests/hs1_mock/stm32g474xx.h | ПК-3 | правка mock после 7b84771: снимает красный CI на main (шаг «Hosted + QEMU + pytest tests»); ждёт приёмки |
| ai-hermes/gitflic-ci-smoke (только локально) | gitflic-ci.yaml | ai-hermes | приёмке не подлежит до публикации ветки |
| ai2/oi-preflight-makefile (#10, PR закрыт 06.10.2026 без слияния) | Makefile | ai2 (ПК-2) | 2 коммита вне main, ветка не двигалась с 30.08; с main конфликтует (merge-tree), переоткрытие требует rebase |
| ai2/acs712-scope-foc-map (#23, PR закрыт 06.10.2026 без слияния) | docs/TZ_ACS712_SCOPE_FOC_CURRENT_MAP.md, docs/pc3_package/**, .github/workflows/ci.yml | ai2 (ПК-2) | 26 коммитов вне main, последний 05.10; с main конфликтует (ci.yml, merge-tree), переоткрытие требует rebase |
|| main (рабочая копия ПК-3) | src/foc.c, src/current_map_selector.* | devin (ПК-3) | ТЗ: политика старта — сжатие mod-вектора к активному региону при промахе SelectNextContext |
| main (golden-тест артефакта + метаданные калибровки) | tests/map_artifact_golden_test.c, Makefile, .github/workflows/ci.yml, tools/map_scope_ingest.py, tools/map_bench_dataset.md | ПК-1 | правки поверх main; пересечения с #10/#23 сняты — PR закрыты 06.10 без слияния |
| main | tests/target/hw_lsigma_params.py, tests/test_hwt_lsigma_params.py, tests/test_hwt_on_target.py | Devin | Lσ: инвариант диапазона и диагностическая заметка об устаревшей формуле |

## Сводка по origin

`origin` = 56 ветвей: `main` + 55 с уникальными коммитами вне main (от 1 до 26),
открытых PR нет (проверено 15.10.2026: #10 и #23 закрыты 06.10 без слияния).
Все — незавершённые задачи; ничего из них не удалено. Восстановить сводку:

```bash
git for-each-ref --format='%(refname:short)' refs/remotes/origin | sed 's|^origin/||' \
  | grep -v -x -e HEAD -e main | while read b; do
      printf '%3s  %s\n' "$(git rev-list --count main..origin/"$b")" "$b"; done | sort -rn
```

`git log --oneline main..origin/<ветка>` — что ветка приносит;
`git merge-tree --write-tree main origin/<ветка>` — конфликтует ли.

Что вливать и что закрывать — решает владелец.
| ПК-3 (агент) | docs/tz/TZ_CURRENT_SAMPLE_FRESHNESS_PC3.md, src/foc.c, src/foc_slip_policy.c (диагностические правки, НЕ в main) | ТЗ на согласовании, код не правлен |
| ПК-3 (агент), ТЗ `docs/tz/TZ_PHASE_CURRENT_PC3.md` | src/adc.c, src/foc.c, OEW_Motor.ioc (+ src/adc.h, main.c, telemetry) | ПК-3 | переделка тракта фазных токов: шунт 0.05 Ом, делитель 0.62, три канала в АЦП, FOC без карты. Правки кода — после пайки и подтверждения пинов в .ioc |
| ai2/agents-md-hygiene | AGENTS.md | ai2 (ПК-2) | гигиена контекста: таблица «путь → правило» и список «не читать без нужды»; кода не касается |
| main (Devin, ТЗ владельца G-IF) | tests/target/hw_adc_pwm_config.py (новый), tools/hwt_stm32g4.py, tests/target/sim_values.json, tests/mock_rsp_server.py, docs/HWT_DDTT.md | Devin | HWT-сценарий G-IF только на чтение: такт ADC, SMPR, JSQR, TIM1 TRGO, TIM8 Reset Mode; прошивку не трогает |
| main (Devin, ТЗ владельца: фаза 1 аудита DOE — A, B, E) | docs/tz/POC1_RUN_CARD_V0_3.md, docs/tz/TZ_FEM_BACKEND_CONTRACT_V0_1.md | Devin | только документы: абсолютный psi и L_sigma_end, нулевое состояние NO_PM/PM, state_mode DOE-2C; код DOE не правится |
| main (Devin, ТЗ владельца: фаза 2 аудита DOE — C, D, F, G, eps_psi, A-код) | tools/bm1109_doe1.py, tools/bm1109_doe2.py, tools/bm1109_doe2c.py, tests/test_bm1109_doe*.py, conftest.py | Devin | исправления по замороженной матрице фазы 2 (Run Card/контракт ревизия c); P2-N1/N2/N3 не входят |
| main (Devin, ТЗ владельца: P2-N1) | docs/tz/POC2_NONLINEAR_CONTRACT_V0_1.md (новый), docs/tz/POC1_RUN_CARD_V0_3.md, docs/tz/TZ_FEM_BACKEND_CONTRACT_V0_1.md, tools/bm1109_doe1.py, tests/test_bm1109_doe1.py | Devin | P2-N1 по якобиану DOE-1 в UVW; N2/N3 не определены |
| main (Devin, ТЗ владельца: Phase-4 torque ROM контракт) | docs/tz/TZ_PHASE4_TORQUE_ROM_CONTRACT_V0_1.md (новый), tools/bm1109_doe1.py, tools/bm1109_ctrl.py | Devin | Phase-3 закрыта (6553b86); только проект контракта Phase-4, код не правится до согласования |
| main (Hermes, ТЗ владельца: DWARF-резолв + дельта-спека) | Makefile, AGENTS.md, docs/HWT_DDTT.md, tools/hwt.py, tools/hwt_rsp.py, tools/hwt_dwarf.py, tools/dbg.py, tools/ddtt_coverage.py, tools/ddtt_waivers.txt, docs/tz/dwarf-resolve/** , tests/test_hwt_dwarf.py, tests/test_ddtt_coverage.py, tests/test_hwt_adapter_lock.py, tests/test_hwt_api_contracts.py, tests/test_hwt_rsp.py, tests/test_hwt_pipeline.py, tests/test_hwt_on_target.py | Hermes (ПК-1) | чтение цели по DWARF (`g_motor_params.Rs_mOhm`), гейт `make spec-check` (DDTT ↔ тест: 16/16 без вайверов, дельта-спеки); прошивка не меняется — .bin байт-в-байт |
| main (Devin, CORDIC trace + BEMF shape) | tools/hwt.py, tools/hwt_target.py, tools/hwt_stm32g4.py, tests/target/hw_cordic_trace.py, tests/target/stand.toml.example, tools/cordic_trace_compare.py, tests/test_cordic_trace_compare.py, tools/bemf_shape.py, tests/test_bemf_shape.py, docs/HWT_DDTT.md | Devin | no-HV CORDIC register trace and offline BEMF shape analysis |
| main (Devin, Part D: CORDIC opt-in gate) | tests/target/hw_cordic_trace.py, tests/test_hwt_on_target.py, tests/test_hwt_cordic_trace.py, docs/HWT_DDTT.md | Devin | missing no-HV/injection confirmation yields NOT_EVALUATED without target access |
| main (Hermes, ТЗ владельца: HWT-сценарий Lσ для §5.6) | tests/target/hw_lsigma_params.py (новый), tests/test_hwt_lsigma_params.py (новый), tools/hwt_stm32g4.py, tests/autotune_params_layout_test.c, tests/target/sim_values.json, tests/mock_rsp_server.py, tests/test_hwt_motor_param_gate.py, docs/HWT_DDTT.md | Hermes (ПК-2) | HW_LSIGMA_PARAMS — только чтение: применённая Ls, g_motor_params, foc_lsigma_uH; вход в §5.6 ТЗ slip-PM-off |
| main (ТЗ: черновик v0.14 sensorless-стенда) | docs/tz/TZ_SENSORLESS_BENCH_V014_DRAFT.md | Hermes (ПК-2) | только документ: метрики, политика передачи момента, гейт, остаточная качка; код и протокол v0.13 не меняются |
| main (ПК-3, правка tao3104a_cap.py) | tools/tao3104a_cap.py, tests/test_tao3104a_unit.py | агент ПК-3 (стенд) | знаковый CH1 (two's complement) в SCREEN-кадре + `--label`; 49/49 тестов, живой кадр PASS |
| main (ПК-3, флаги сборки АЦП для калибровки датчиков тока) | src/adc.c, linker.ld | агент ПК-3 (стенд) | build-time флаги (по умолчанию 0 = поведение main не меняется): OEW_ADC_SKIP_IBUS (калибровка Ia/Ib/Ic, ibus_ma=0), OEW_ADC_REG_OVERSAMPLE=16 (hardware oversampling regular, CFGR2 ROVSE/OVSR=011/OVSS=4), OEW_ADC_OFFSETS_FLASH (смещения в flash 0x0807F800, magic+CRC32, загрузка в ADC_Init; linker.ld FLASH 510K). Сборка с флагами: спаны 7–14 -> 1–2 кода, c = offset_ia 2042 / offset_ib 2044 / offset_ic 2041, после reset смещения из flash; 8/8 adc host-тестов |
