"""Проверки read-only сценария `HW_LSIGMA_PARAMS` (§5.6 slip-PM-off).

Сценарий проверяет только диапазон Lσ, гарантированный `src/foc.c`; согласие
формулы с текущими параметрами — диагностика, так как Rr/Lm/Tr могут измениться
без пересчёта Lσ. Формула и смещения полей закреплены тестами относительно
прошивки.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCENARIO_PATH = ROOT / "tests" / "target" / "hw_lsigma_params.py"


def _scenario_source() -> str:
    return SCENARIO_PATH.read_text(encoding="utf-8")


def _scenario_function():
    """Загрузить сценарий так же, как раннер: с алиасами `tools.*` в sys.modules.

    Без этих импортов `load_scenario` не подставит `hwt_stm32g4` и модуль
    сценария упадёт на своём `from hwt_stm32g4 import ...` — так же, как это
    было бы у раннера без `tools/` в sys.path.
    """
    import tools.hwt_elf  # noqa: F401  — регистрирует `tools.hwt_elf`
    import tools.hwt_stm32g4  # noqa: F401  — регистрирует `tools.hwt_stm32g4`
    from tools.hwt_target import load_scenario

    return load_scenario(SCENARIO_PATH)["HW_LSIGMA_PARAMS"][1]


def _mock_values():
    """Значения «исправной цели» из мока — по пути, а не `import tests.*`.

    В окружении ПК-2 пакет `tests` из site-packages (ultralytics) перекрывает
    каталог репозитория, и импорт по имени уходит в чужой модуль.
    """
    import importlib.util

    path = ROOT / "tests" / "mock_rsp_server.py"
    spec = importlib.util.spec_from_file_location("oew_mock_rsp_server", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.static_scenario_values(), module.static_motor_param_fields()


def test_formula_mirrors_the_firmware_lines():
    """`Lσ = Ls − Lm²/Lr` и clamp «не менее 10 % Ls» — те же строки, что в foc.c.

    Формула нужна сценарию только для диагностической заметки: вызвать
    `FOC_GetSigmaL_uH()` на остановленном ядре нельзя.
    """
    source = (ROOT / "src" / "foc.c").read_text(encoding="utf-8")
    assert ("int64_t lr_uH = (int64_t)g_motor_params.Tr_rotor_us * "
            "g_motor_params.Rr_mOhm / 1000;") in source, (
        "Lr в прошивке считается иначе: Lσs-сценарий повторяет устаревшую формулу")
    assert "(int64_t)l_uh - (lm_uH * lm_uH) / lr_uH" in source, (
        "формула Lσ в src/foc.c изменилась — поправить expected_sigma_uH")
    assert "lsigma >= l_uh / 10" in source, (
        "clamp «не менее 10 % Ls» в src/foc.c изменился — поправить expected_sigma_uH")


def test_formula_is_diagnostic_not_a_scenario_gate():
    """Устаревшая Lσ не должна становиться FAIL из-за текущих Rr/Lm/Tr."""
    source = _scenario_source()
    assert "Lσ observer/развязки посчитана по формуле АД от текущих параметров" \
        not in source
    assert 't.check("Lσ — допустимый результат FOC_SetMotorParams при применённой Ls "' \
        in source
    assert '"(Ls/10 ≤ Lσ ≤ Ls)"' in source
    assert "t.note(\"Lσ согласуется с формулой АД по текущим Rr/Lm/Tr " in source
    assert "Lσ={sigma} не совпадает с формулой по текущим Rr/Lm/Tr " in source


def test_formula_values_from_the_bench_parameters():
    """BM1109 из `autotune_params.json` → 30 205 мкГн; дефолт Ls → Lσ = Ls."""
    scenario = _scenario_function()
    expected = scenario.__globals__["expected_sigma_uH"]

    # Значения BM1109: Ls 49 200, Lm 32 936 мкГн, Tr 60 мкс, Rr 951 796 мОм.
    assert expected(49200, 32936, 951796, 60) == 30205
    # Дефолт FOC_DEFAULT_L_UH: формула уходит в минус, работает clamp → Ls.
    assert expected(100, 32936, 951796, 60) == 100
    # Параметров АД нет вовсе: Lσ = Ls.
    assert expected(49200, 0, 0, 0) == 49200
    # Clamp по нижней границе: Lm²/Lr больше 90 % Ls → берётся Ls целиком.
    assert expected(49200, 32936, 400000, 60) == 49200


def test_offsets_come_from_the_pinned_module_not_from_numbers():
    """Поля адресуются только через `AT_MOTOR_PARAM_OFFSETS` — без чисел по месту."""
    from tools.hwt_stm32g4 import AT_MOTOR_PARAM_OFFSETS

    source = _scenario_source()
    for field in ("Ls_uH", "Rr_mOhm", "Lm_uH", "Tr_rotor_us", "measured_mask"):
        assert f'AT_MOTOR_PARAM_OFFSETS["{field}"]' in source, (
            f"сценарий обязан брать смещение {field} из сверенного модуля")
        assert field in AT_MOTOR_PARAM_OFFSETS
    assert not re.search(r"read_u32\(0x[0-9A-Fa-f]", source), (
        "в сценарии не должно быть адресов чисел: адреса приходят из ELF")


def test_scenario_is_read_only_and_declares_its_symbols():
    """Только чтение: ни записей, ни инъекций; контракт перечисляет статики.

    `mp=`/`mpapply` этот сценарий не выполняет — иначе чтение меняло бы то,
    что читает, и приёмка требования 6 измеряла бы собственное вмешательство.
    """
    from tools.hwt_target import iter_cases

    cases = {meta.id: meta for meta in iter_cases(SCENARIO_PATH)}
    meta = cases["HW_LSIGMA_PARAMS"]
    for symbol in ("g_motor_params", "motor_L_uH", "motor_R_mOhm",
                   "foc_lsigma_uH"):
        assert symbol in meta.contracts, (
            f"символ {symbol!r} обязан быть в контракте: preflight проверяет "
            "его наличие в образе до платы")
    assert "no-hv" in meta.labels

    source = _scenario_source()
    for forbidden in (".write_u32(", ".write_memory(", "inject",
                      "write_at_symbol", "allow_injections"):
        assert forbidden not in source, (
            f"сценарий чтения не имеет права использовать {forbidden}")


def test_sim_and_mock_declare_the_same_not_applied_state():
    """Фикстура и мок описывают одно и то же: параметры АД не загружены.

    Иначе `hwt-sim` и моc-тесты проверяли бы другую ветку вердикта, чем стенд
    на свежей плате: дефолтная Ls, Lσ = Ls, требование 6 — no-op.
    """
    static_scenario_values, static_motor_param_fields = _mock_values()
    scenario = _scenario_function()
    expected = scenario.__globals__["expected_sigma_uH"]
    default_ls = scenario.__globals__["DEFAULT_LS_UH"]
    fixture = json.loads((ROOT / "tests" / "target" /
                          "sim_values.json").read_text(encoding="utf-8"))
    sources = (fixture["sym"], static_scenario_values)
    for source in sources:
        assert source["motor_L_uH"] == default_ls
        assert source["foc_lsigma_uH"] == source["motor_L_uH"], (
            "в состоянии «параметров нет» Lσ обязана равняться Ls")
        assert source["motor_R_mOhm"] > 0

    fields = (fixture["field"], static_motor_param_fields)
    for source in fields:
        assert source["g_motor_params.Ls_uH"] == 0
        assert source["g_motor_params.Rs_mOhm"] == 0
        assert source["g_motor_params.Rr_mOhm"] == 0
        assert source["g_motor_params.Lm_uH"] == 0

    assert expected(
        fixture["sym"]["motor_L_uH"], fixture["field"]["g_motor_params.Lm_uH"],
        fixture["field"]["g_motor_params.Rr_mOhm"],
        fixture["field"]["g_motor_params.Tr_rotor_us"]
    ) == fixture["sym"]["foc_lsigma_uH"], (
        "в состоянии без применённых параметров диагностическая формула должна "
        "согласоваться с Lσ из фикстуры")


def test_defaults_match_the_firmware_and_the_noop_note_keeps_its_caveat():
    """Дефолты Ls/Rs — из `src/foc.c`, а «Lσ = Ls» не выдаётся за отключение slip.

    Дефолты нужны сценарию, чтобы отличать «параметры не загружались» от
    «загружались, но до зеркала не дошли». А оговорка в ноте — потому что из
    «Lσ = Ls» следует только отсутствие влияния на поведение: структурное
    отключение slip-модели и остальные АД-допущения FOC-тракта этим не
    закрываются, и отчёт стенда не должен читаться как «требование 6 закрыто».
    """
    from tools.hwt_target import load_scenario  # noqa: F401  (через _scenario_function)

    scenario = _scenario_function()
    source = (ROOT / "src" / "foc.c").read_text(encoding="utf-8")
    for name in ("FOC_DEFAULT_L_UH", "FOC_DEFAULT_R_MOHM"):
        assert f"#define {name}" in source
    assert int(re.search(r"#define\s+FOC_DEFAULT_L_UH\s+(\d+)", source).group(1)) \
        == scenario.__globals__["DEFAULT_LS_UH"]
    assert int(re.search(r"#define\s+FOC_DEFAULT_R_MOHM\s+(\d+)", source).group(1)) \
        == scenario.__globals__["DEFAULT_RS_MOHM"]

    code = _scenario_source()
    assert "структурное отключение" in code and "НЕ следует" in code, (
        "нота «Lσ = Ls» обязана прямо говорить, что структурное отключение "
        "slip-модели из неё не следует")


class _StubTarget:
    """Двойник `Target` для веток сценария: читает только словарь значений.

    Ветвление по зеркалу/применённым значениям — это логика сценария, и без
    такого двойника её проверял бы только стенд: `hwt-sim` идёт одной веткой, а
    остальные три остались бы непокрытыми до выезда на плату.
    """

    def __init__(self, values: dict):
        self.values = values
        self.checks: list[tuple[str, bool]] = []
        self.notes: list[str] = []
        self.not_evaluated_reason: str | None = None

    def reach(self, symbol: str, occurrence: int = 1, reset: bool = True) -> None:
        self.values.setdefault(("reached", 0), 1)

    def word_at_symbol(self, name: str, offset: int = 0) -> int:
        return self.values[(name, offset)]

    def check(self, name: str, actual, expected, detail: str = "",
              tol=None, waivable: bool = False) -> bool:
        ok = actual == expected
        self.checks.append((name, ok))
        return ok

    def note(self, text: str) -> None:
        self.notes.append(str(text))

    def not_evaluated(self, reason: str) -> None:
        self.not_evaluated_reason = str(reason)


def _run_case(*, applied_ls: int, applied_rs: int, mirror_ls: int,
              mirror_rs: int, rr: int = 0, lm: int = 0, tr: int = 0,
              mask: int = 0, sigma: int) -> _StubTarget:
    from tools.hwt_stm32g4 import AT_MOTOR_PARAM_OFFSETS as offs

    target = _StubTarget({
        ("motor_L_uH", 0): applied_ls,
        ("motor_R_mOhm", 0): applied_rs,
        ("g_motor_params", offs["Ls_uH"]): mirror_ls,
        ("g_motor_params", offs["Rs_mOhm"]): mirror_rs,
        ("g_motor_params", offs["Rr_mOhm"]): rr,
        ("g_motor_params", offs["Lm_uH"]): lm,
        ("g_motor_params", offs["Tr_rotor_us"]): tr,
        ("g_motor_params", offs["measured_mask"]): mask,
        ("foc_lsigma_uH", 0): sigma,
    })
    _scenario_function()(target)
    return target


def test_mirror_ahead_of_foc_is_awaiting_mpapply_not_a_fail():
    """Состояние после автонастройки: зеркало обновлено, FOC ещё на старом.

    На стенде это штатный шаг «замер есть, mpapply не выполнен». Отказом он
    быть не может: иначе исправная плата даёт красный прогон и приёмка учится
    игнорировать FAIL.
    """
    target = _run_case(applied_ls=100, applied_rs=13000, mirror_ls=49200,
                       mirror_rs=950000, sigma=100)
    assert all(ok for _, ok in target.checks), target.checks
    text = "\n".join(target.notes)
    assert "опережает FOC" in text
    assert "не отказ" in text
    assert "mpapply" in text
    assert "согласованы" not in text


def test_mirror_cleared_by_autotune_is_not_blamed_on_mp():
    """Пустое зеркало при применённой не-дефолтной Ls: обнулила автонастройка.

    `mp=` всегда пишет Ls/Rs в зеркало (`src/cli.c:403–417`), поэтому
    объяснять это состояние через `mp=` и `a7` неверно: `a7` — только пары
    полюсов.
    """
    target = _run_case(applied_ls=49200, applied_rs=13000, mirror_ls=0,
                       mirror_rs=13000, rr=951796, lm=32936, tr=60,
                       sigma=30205)
    assert all(ok for _, ok in target.checks), target.checks
    text = "\n".join(target.notes)
    assert "обнулили позже" in text and "src/autotune.c" in text
    assert "a7" not in _scenario_source()


def test_lsigma_outside_clamp_range_is_the_only_failing_check():
    """Инвариант `Ls/10 ≤ Lσ ≤ Ls` — единственный вердикт сценария."""
    target = _run_case(applied_ls=49200, applied_rs=13000, mirror_ls=49200,
                       mirror_rs=13000, sigma=60000)
    failed = [name for name, ok in target.checks if not ok]
    assert len(failed) == 1
    assert "допустимый результат FOC_SetMotorParams" in failed[0]
    assert not any("зеркало" in name for name, _ in target.checks), (
        "расхождение зеркала и применённых значений не должно быть проверкой")
