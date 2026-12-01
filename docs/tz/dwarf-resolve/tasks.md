# Tasks: dwarf-resolve

Задачи привязаны к требованиям `specs/hwt/spec.md`. Столбец «чем проверено» —
не обещание, а имя теста или команды, которую можно запустить.

| T | Требования | Что сделано | Чем проверено |
|---|---|---|---|
| T-001 | FR-001, FR-003 | `tools/hwt_dwarf.py`: разбор CU/DIE, типы, адреса через `DW_OP_addr`, имена через `DW_AT_specification` | `tests/test_hwt_dwarf.py::test_globals_have_addresses`, `::test_firmware_globals_resolve_if_built_with_debug` |
| T-002 | FR-002 | `RspBackend.evaluate_value` (дерево) и отказ `evaluate` на составном типе | `tests/test_hwt_rsp.py::test_backend_reads_typed_field_by_dwarf` |
| T-003 | FR-004 | разбор путей `a.b`, `a->b`, `a[i]`, `(*p).y`; отказ на арифметику | `tests/test_hwt_dwarf.py::test_union_and_pointer_deref`, `::test_aggregate_and_errors` |
| T-004 | FR-005 | битовые поля: абсолютная позиция из `bit_offset` (DWARF4) и `data_bit_offset` (DWARF5) | `tests/test_hwt_dwarf.py::test_bitfields_v4_matches_v5`, `::test_bitfields_decode_through_dwarf4` |
| T-005 | FR-006 | отказы: нет DWARF, `DW_OP_fbreg`, неизвестное поле, неизвестное имя | `tests/test_hwt_dwarf.py::test_aggregate_and_errors`, `::test_no_debug_info_is_detected` |
| T-006 | FR-007 | `-g -gdwarf-4` в `Makefile` | ручная сверка: `objcopy -O binary` до и после `--strip-debug` → один и тот же `.bin` (78816 Б); в `make test` не входит, потому что требует сборки образа |
| T-007 | FR-008 | `set_value` по DWARF-адресу только с `allow_write` | `tests/test_hwt_rsp.py::test_backend_reads_typed_field_by_dwarf` |
| T-008 | FR-009 | `tools/dbg.py` (`eval`/`vars`/`reg`/`mem`), только чтение | `tests/test_hwt_rsp.py::test_dbg_cli_reads_field_and_refuses_bad_field` |
| T-009 | FR-010 | `DwarfInfo.try_load` глотает битый DWARF, `evaluate` отказывает | `tests/test_hwt_dwarf.py::test_no_debug_info_is_detected` |
| T-010 | — | `docs/HWT_DDTT.md`: снято утверждение «только символ + смещение»; строка в `docs/AGENTS_STATUS.md` | ревью текста; расхождение с кодом ловит `make spec-check` только структурно |
| T-011 | — | гейт покрытия: `tools/ddtt_coverage.py`, `tools/ddtt_waivers.txt`, `make spec-check` | `tests/test_ddtt_coverage.py`, сам `make spec-check` |
| T-012 | — | `DDTT-6.6-2`/`6.6-3`: тесты блокировки адаптера. По ходу найден дефект — устаревший замок сообщал «перехвачена», но не перехватывался: прогон навсегда вставал в ERROR. Теперь снимается и забирается через тот же `O_EXCL` (проигравший гонку получает отказ), факт перехвата идёт в отчёт | `tests/test_hwt_adapter_lock.py` (4 теста) |
| T-013 | — | `DDTT-6.1-3`: сценарий не импортирует транспорт (`hwt_rsp`/`hwt_elf`/`hwt_gdbside`/`hwt_sim`) — проверка по AST `tests/target/*.py`; у `Target` нет методов с `break` в имени, `reach` принимает символ | `tests/test_hwt_api_contracts.py::test_scenarios_do_not_import_the_transport`, `::test_breakpoints_take_a_symbol_not_an_address` |
| T-014 | — | `DDTT-6.1-6`: у проверки есть имя, факт и ожидание; JUnit печатает «получено X, ожидалось Y» | `tests/test_hwt_api_contracts.py::test_check_keeps_name_actual_and_expected`, `::test_junit_failure_names_actual_and_expected` |

## Покрытие требований

```
FR-001 → T-001
FR-002 → T-002
FR-003 → T-001
FR-004 → T-003
FR-005 → T-004
FR-006 → T-005
FR-007 → T-006
FR-008 → T-007
FR-009 → T-008
FR-010 → T-009
```

## Как проверить целиком

```bash
make                      # сборка с -g -gdwarf-4
make test                 # hosted + QEMU + pytest + HWT; включает spec-check
python tools/ddtt_coverage.py --verbose   # только гейт контрактов и спек
make openocd-server       # терминал 1: сервер
python tools/dbg.py eval "g_motor_params.Rs_mOhm"   # терминал 2: живое чтение
```

## Что осталось за рамками (сознательно)

* Локальные переменные в кадре (`DW_OP_fbreg`): нужен разбор кадра стека —
  отдельная задача, без неё выражение обязано отказывать.
* Запись в память из `hwt.py`: `allow_write` не включается, пока нет сценария,
  которому это нужно (инъекции в силовых схемах — только no-HV, DDTT §8).

Список вайверов `tools/ddtt_waivers.txt` пуст: все 16 номеров контрактов,
на которые ссылается код, привязаны к тестам (`make spec-check`: 16 из 16).
