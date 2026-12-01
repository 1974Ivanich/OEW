"""Тесты гейта `make spec-check` (tools/ddtt_coverage.py).

Проверяется поведение, а не текст: синтетическое дерево собирается во временном
каталоге, и каждое правило (покрытие DDTT, вайверы, таблица сценариев, дельта-
спека) должно покраснеть именно там, где нарушено. Отдельный тест гоняет гейт по
реальному репозиторию — чтобы зелёный `make test` означал, что репозиторий
действительно проходит, а не что скрипт забыли подключить.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.ddtt_coverage import run

ROOT = Path(__file__).resolve().parents[1]


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


BASE_SPEC = """# Spec
## ADDED Requirements
### Requirement FR-001: чтение
#### Scenario: чтение поля
- GIVEN образ
- WHEN читаем
- THEN значение
"""


def _base(**over) -> dict[str, str]:
    files = {
        "src/main.c": "/* DDTT-6.2-2 */\n",
        "tests/test_x.py": "# DDTT-6.2-2: отказ\n",
        "docs/HWT_DDTT.md": "| ID | Файл |\n|---|---|\n"
                            "| `HW_ALIVE` | `tests/target/x.py` | проверка |\n"
                            "| `HWT_IMAGE` | встроенная | CRC |\n",
        "tests/target/x.py": '@case("HW_ALIVE", timeout_s=5)\ndef f():\n    pass\n',
    }
    files.update(over)
    return files


def test_clean_tree_passes(tmp_path: Path) -> None:
    report = run(_tree(tmp_path, _base()))
    assert report.ok, report.errors


def test_uncovered_contract_is_error(tmp_path: Path) -> None:
    files = _base(**{"src/main.c": "/* DDTT-6.2-2 DDTT-6.4-7 */\n"})
    report = run(_tree(tmp_path, files))
    assert not report.ok
    assert any("DDTT-6.4-7" in e and "непроверяем" in e for e in report.errors)


def test_waiver_closes_the_gate_and_needs_a_reason(tmp_path: Path) -> None:
    files = _base(**{
        "src/main.c": "/* DDTT-6.2-2 DDTT-6.6-2 */\n",
        "tools/ddtt_waivers.txt": "DDTT-6.6-2  # долг: нет теста на занятый адаптер\n",
    })
    assert run(_tree(tmp_path, files)).ok

    files["tools/ddtt_waivers.txt"] = "DDTT-6.6-2\n"
    report = run(_tree(tmp_path, files))
    assert not report.ok
    assert any("без причины" in e for e in report.errors)


def test_redundant_waiver_is_error(tmp_path: Path) -> None:
    """Вайвер на номер, который уже есть в тестах, — мусор в разрешениях."""
    files = _base(**{
        "tools/ddtt_waivers.txt": "DDTT-6.2-2  # уже покрыт тестом\n",
    })
    report = run(_tree(tmp_path, files))
    assert not report.ok
    assert any("избыточен" in e for e in report.errors)


def test_gate_does_not_cover_contracts_with_its_own_fixtures(tmp_path: Path) -> None:
    """Примеры внутри tests/test_ddtt_coverage.py не считаются покрытием."""
    files = _base(**{
        "src/main.c": "/* DDTT-6.2-2 DDTT-6.4-9 */\n",
        "tests/test_ddtt_coverage.py": "# DDTT-6.4-9 в фикстуре\n",
    })
    report = run(_tree(tmp_path, files))
    assert any("DDTT-6.4-9" in e and "непроверяем" in e for e in report.errors)


def test_stale_waiver_is_error(tmp_path: Path) -> None:
    files = _base(**{
        "tools/ddtt_waivers.txt": "DDTT-6.9-9  # номер, которого нет в коде\n",
    })
    report = run(_tree(tmp_path, files))
    assert not report.ok
    assert any("устарел" in e for e in report.errors)


def test_scenario_file_must_exist_and_declare_the_id(tmp_path: Path) -> None:
    files = _base(**{"tests/target/x.py": "def f():\n    pass\n"})
    report = run(_tree(tmp_path, files))
    assert any("нет объявления сценария" in e for e in report.errors)

    files["tests/target/x.py"] = '@case("HW_ALIVE")\n'
    files["docs/HWT_DDTT.md"] += "| `HW_GONE` | `tests/target/none.py` | нет файла |\n"
    report = run(_tree(tmp_path, files))
    assert any("несуществующий" in e for e in report.errors)


def test_spec_package_requires_tasks_and_back_mapping(tmp_path: Path) -> None:
    files = _base(**{
        "docs/tz/pkg/proposal.md": "зачем\n",
        "docs/tz/pkg/specs/hwt/spec.md": BASE_SPEC,
    })
    report = run(_tree(tmp_path, files))
    assert any("нет tasks.md" in e for e in report.errors)

    files["docs/tz/pkg/tasks.md"] = "| T-001 | FR-002 | код | тест |\n"
    report = run(_tree(tmp_path, files))
    assert any("FR-001 не покрыто" in e for e in report.errors)
    assert any("FR-002" in e and "нет в спеке" in e for e in report.errors)


def test_requirement_without_scenario_is_error(tmp_path: Path) -> None:
    spec = ("# Spec\n## ADDED Requirements\n"
            "### Requirement FR-001: чтение\n"
            "Требование без сценария — критерия проверки нет.\n")
    files = _base(**{
        "docs/tz/pkg/proposal.md": "зачем\n",
        "docs/tz/pkg/tasks.md": "| T-001 | FR-001 | код | тест |\n",
        "docs/tz/pkg/specs/hwt/spec.md": spec,
    })
    report = run(_tree(tmp_path, files))
    assert any("нет ни одного" in e for e in report.errors)


def test_flat_tz_documents_are_not_treated_as_packages(tmp_path: Path) -> None:
    files = _base(**{"docs/tz/TZ_OLD.md": "старое ТЗ в одном файле\n"})
    assert run(_tree(tmp_path, files)).ok


@pytest.mark.skipif(not (ROOT / "docs/tz").is_dir(), reason="нет docs/tz")
def test_repository_passes_spec_check() -> None:
    """Реальный репозиторий проходит гейт: иначе `make test` был бы красным."""
    report = run(ROOT)
    assert report.ok, "\n".join(report.errors)
