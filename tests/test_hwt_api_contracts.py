"""Структурные контракты API цели.

DDTT-6.1-6 — у проверки есть имя, фактическое и ожидаемое значение; отчёт
форматирует их, а не вердикт-заглушку.
DDTT-6.1-3 — сценарий не знает ни про транспорт, ни про адреса точек останова:
он видит только `hwt_target` (API цели) и `hwt_stm32g4` (адреса регистров).

Проверки структурные: разбирается AST сценариев и сигнатуры `Target`, а не
поведение платы. Это ровно то, что нельзя проверить прогоном на стенде.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from tools.hwt_target import (CaseMeta, CaseResult, Check, Target, VERDICT_FAIL,
                              Backend, junit_xml)

ROOT = Path(__file__).resolve().parents[1]
TARGET_DIR = ROOT / "tests" / "target"

# Сценарию разрешено: API цели и таблица адресов регистров.
ALLOWED_IMPORTS = {"hwt_target", "hwt_stm32g4", "__future__",
                   "json", "math", "pathlib"}
# Транспорт и раннер — нет: сценарий, знающий про OpenOCD/RSP/ELF, начинает
# зависеть от способа доставки, а не от цели (DDTT-6.1-3).
FORBIDDEN_IMPORTS = {"hwt_rsp", "hwt_elf", "hwt_gdbside", "hwt_sim", "hwt",
                     "mock_rsp_server", "serial", "pyserial"}


class _StubBackend(Backend):
    """Минимальный транспорт: проверкам нужен только API, не цель."""

    def evaluate(self, expr: str):
        return 0

    def read_memory(self, addr: int, size: int) -> bytes:
        return bytes(size)


def _target() -> Target:
    return Target(_StubBackend(), CaseMeta(id="X", function="x"))


# ── DDTT-6.1-6 ────────────────────────────────────────────────────────────
def test_check_keeps_name_actual_and_expected() -> None:
    """Проверка хранит имя, факт и ожидание — иначе отчёт не объясняет отказ."""
    target = _target()
    ok = target.check("Rs, мОм", 1234, 1000)
    assert ok is False
    check = target.checks[-1]
    assert isinstance(check, Check)
    assert check.name == "Rs, мОм"
    assert check.actual == 1234
    assert check.expected == 1000
    as_dict = check.to_dict()
    assert as_dict["name"] == "Rs, мОм"


def test_junit_failure_names_actual_and_expected() -> None:
    """В JUnit попадают факт и ожидание, а не «FAIL» без подробностей."""
    result = CaseResult(id="HW_X", verdict=VERDICT_FAIL,
                        checks=[Check(name="pole_pairs", actual=6,
                                      expected=3, ok=False)])
    xml = junit_xml([result])
    assert "pole_pairs" in xml
    assert "получено 6" in xml and "ожидалось 3" in xml
    assert 'failures="1"' in xml


# ── DDTT-6.1-3 ────────────────────────────────────────────────────────────
def test_breakpoints_take_a_symbol_not_an_address() -> None:
    """Сценарий адресует точку остановки символом; адрес считает раннер.

    У `Target` (то, что видит сценарий) нет ни одного метода с "break" в
    имени: поставить точку по адресу из сценария нечем. Адресную работу
    делает backend, которого сценарию не отдают.
    """
    public = [name for name in dir(Target) if not name.startswith("_")]
    assert not [name for name in public if "break" in name], public
    params = list(inspect.signature(Target.reach).parameters)
    assert params[1] == "symbol", f"reach: {params[1:]}"


@pytest.mark.skipif(not TARGET_DIR.is_dir(), reason="нет tests/target")
def test_scenarios_do_not_import_the_transport() -> None:
    """Импорт транспорта в сценарии — отказ: ставим точку останова по адресу."""
    problems = []
    for path in sorted(TARGET_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"),
                         filename=str(path))
        for node in ast.walk(tree):
            modules = []
            if isinstance(node, ast.ImportFrom) and node.module:
                modules.append(node.module)
            elif isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            for module in modules:
                root = module.split(".")[0]
                if root in FORBIDDEN_IMPORTS:
                    problems.append(f"{path.name}:{node.lineno}: импорт {module}")
                elif root not in ALLOWED_IMPORTS:
                    problems.append(f"{path.name}:{node.lineno}: импорт {module} "
                                    "не в списке разрешённых API цели")
    assert not problems, "\n".join(problems)
