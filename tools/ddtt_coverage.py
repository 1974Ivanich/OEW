"""Проверка покрытия контрактов и целостности спецификаций (`make spec-check`).

Три механизма, которые обычно живут только в голове:

1. **Контракт ↔ тест.** Номер `DDTT-x.y-z`, на который ссылается код, должен
   упоминаться в тестах — иначе ссылка декоративна: контракт «есть», а
   проверить его нечем. Непокрытые номера перечисляются в
   `tools/ddtt_waivers.txt` с причиной; вайвер без ссылки в коде — тоже
   ошибка (мусор в списке разрешений).
2. **Сценарий ↔ файл.** Каждая строка таблицы сценариев в `docs/HWT_DDTT.md`
   должна указывать на существующий файл, в котором этот ID объявлен
   декоратором `@case("ID" ...)`.
3. **Спецификация ↔ задачи.** Для пакета `docs/tz/<имя>/` с `proposal.md`
   обязательны `tasks.md` и `specs/<узел>/spec.md`; каждое требование `FR-nnn`
   из спеки должно быть в задачах, и наоборот; у каждого блока
   `### Requirement` должен быть хотя бы один `#### Scenario`.

Проверка структурная, а не смысловая: она не доказывает, что требование
сформулировано верно (это делает приёмка), но не даёт требованию исчезнуть
между спекой и задачами — ровно та дыра, из-за которой `FR-003 → ???`
остаётся незамеченным.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]

DDTT_RE = re.compile(r"DDTT-\d+\.\d+-\d+")
FR_RE = re.compile(r"\bFR-\d{3}\b")
SCENARIO_ROW_RE = re.compile(r"^\|\s*`([A-Z][A-Z0-9_]+)`\s*\|\s*`?([^|`]+)`?\s*\|")
CASE_DECORATOR = '@case("{id}"'

CODE_GLOBS: Tuple[Tuple[str, str], ...] = (
    ("src", "*.c"), ("src", "*.h"), ("tools", "*.py"),
)
TEST_GLOBS: Tuple[Tuple[str, str], ...] = (
    ("tests", "*.py"), ("tests", "*.c"), ("tests", "*.h"), ("tests", "*.md"),
    ("tests", "*.example"),
)
WAIVERS = Path("tools") / "ddtt_waivers.txt"
DDTT_DOC = Path("docs") / "HWT_DDTT.md"
TZ_DIR = Path("docs") / "tz"
SKIP_DIRS = {"__pycache__", ".git", "build", "node_modules"}
# Свой собственный тест держит номера контрактов в строках-фикстурах: если его
# не исключить, гейт «покрывает» контракты собственными примерами.
SKIP_TEST_FILES = {Path("tests") / "test_ddtt_coverage.py"}
TASK_ID_RE = re.compile(r"\bT-\d{3}\b")


@dataclass
class Report:
    errors: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def error(self, text: str) -> None:
        self.errors.append(text)

    def note(self, text: str) -> None:
        self.notes.append(text)

    @property
    def ok(self) -> bool:
        return not self.errors


# ── сбор фактов ───────────────────────────────────────────────────────────
def _iter_files(root: Path, globs: Sequence[Tuple[str, str]],
                skip: Sequence[Path] = ()) -> Iterable[Path]:
    skipped = {str((root / rel).resolve()) for rel in skip}
    for rel_dir, pattern in globs:
        base = root / rel_dir
        if not base.is_dir():
            continue
        for path in sorted(base.rglob(pattern)):
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            if str(path.resolve()) in skipped:
                continue
            if path.is_file():
                yield path


def _ids_in(paths: Iterable[Path], pattern: "re.Pattern[str]",
            root: Path) -> Dict[str, List[str]]:
    found: Dict[str, List[str]] = {}
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in pattern.finditer(text):
            found.setdefault(match.group(0), []).append(
                str(path.relative_to(root)))
    return found


def _read_waivers(root: Path) -> Tuple[Dict[str, str], List[str]]:
    """`DDTT-x.y-z  # причина` → {id: причина}; строки без причины — ошибка."""
    waivers: Dict[str, str] = {}
    problems: List[str] = []
    path = root / WAIVERS
    if not path.is_file():
        return waivers, problems
    for lineno, line in enumerate(
            path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        match = DDTT_RE.match(text)
        if not match:
            problems.append(f"{WAIVERS}:{lineno}: строка не начинается с "
                            f"номера контракта: {text!r}")
            continue
        ident = match.group(0)
        reason = text[len(ident):].lstrip(" \t—-#").strip()
        if not reason:
            problems.append(f"{WAIVERS}:{lineno}: {ident} без причины — "
                            "вайвер обязан объяснять, а не глушить")
            continue
        waivers[ident] = reason
    return waivers, problems


# ── проверки ──────────────────────────────────────────────────────────────
def check_contracts(root: Path, report: Report) -> None:
    code = _ids_in(_iter_files(root, CODE_GLOBS), DDTT_RE, root)
    main_c = root / "main.c"
    if main_c.is_file():
        code.update(_ids_in([main_c], DDTT_RE, root))
    tests = _ids_in(_iter_files(root, TEST_GLOBS, SKIP_TEST_FILES), DDTT_RE, root)
    waivers, problems = _read_waivers(root)
    for problem in problems:
        report.error(problem)

    uncovered = sorted(set(code) - set(tests) - set(waivers))
    for ident in uncovered:
        where = ", ".join(sorted(set(code[ident])))
        report.error(f"{ident}: ссылка в {where}, но ни одного теста и нет "
                     f"вайвера в {WAIVERS} — контракт непроверяем")

    stale = sorted(set(waivers) - set(code))
    for ident in stale:
        report.error(f"{ident}: вайвер в {WAIVERS}, но в коде такой ссылки "
                     "нет — вайвер устарел")

    redundant = sorted(set(waivers) & set(tests))
    for ident in redundant:
        report.error(f"{ident}: вайвер в {WAIVERS}, но номер уже есть в "
                     "тестах — вайвер избыточен, удалите его")

    covered = sorted(set(code) & set(tests))
    report.note(f"контрактов в коде: {len(code)}, из них с тестом: "
                f"{len(covered)}, с вайвером: {len(set(waivers) & set(code))}")


def check_scenarios(root: Path, report: Report) -> None:
    path = root / DDTT_DOC
    if not path.is_file():
        report.error(f"{DDTT_DOC}: файл отсутствует — сценарии не сверить")
        return
    counted = 0
    for lineno, line in enumerate(
            path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        match = SCENARIO_ROW_RE.match(line.strip())
        if not match:
            continue
        ident, target = match.group(1), match.group(2).strip()
        if not target.startswith("tests/"):
            continue                       # «встроенная» и прочие пометки
        scenario = root / target
        if not scenario.is_file():
            report.error(f"{DDTT_DOC}:{lineno}: сценарий {ident} ссылается на "
                         f"несуществующий {target}")
            continue
        text = scenario.read_text(encoding="utf-8", errors="replace")
        if CASE_DECORATOR.format(id=ident) not in text:
            report.error(f"{DDTT_DOC}:{lineno}: в {target} нет объявления "
                         f"сценария {ident} ({CASE_DECORATOR.format(id=ident)}…)")
            continue
        counted += 1
    report.note(f"сценариев сверено с файлами: {counted}")


def check_spec_packages(root: Path, report: Report) -> None:
    base = root / TZ_DIR
    if not base.is_dir():
        return
    packages = 0
    for package in sorted(p for p in base.iterdir() if p.is_dir()):
        proposal = package / "proposal.md"
        if not proposal.is_file():
            continue                        # плоские ТЗ старого формата
        packages += 1
        rel = package.relative_to(root)
        tasks = package / "tasks.md"
        specs = sorted(package.glob("specs/*/spec.md"))
        if not tasks.is_file():
            report.error(f"{rel}: есть proposal.md, но нет tasks.md")
        if not specs:
            report.error(f"{rel}: нет specs/<узел>/spec.md")
        if not specs or not tasks.is_file():
            continue

        spec_text = "\n".join(p.read_text(encoding="utf-8", errors="replace")
                              for p in specs)
        task_text = tasks.read_text(encoding="utf-8", errors="replace")
        spec_ids = set(FR_RE.findall(spec_text))
        task_ids = set(FR_RE.findall(task_text))

        for ident in sorted(spec_ids - task_ids):
            report.error(f"{rel}: требование {ident} не покрыто ни одной "
                         "задачей (FR → ???)")
        for ident in sorted(task_ids - spec_ids):
            report.error(f"{rel}: задача ссылается на {ident}, которого нет "
                         "в спеке")

        # requirement без сценария — требование без критерия проверки
        for chunk in spec_text.split("### Requirement")[1:]:
            head = chunk.splitlines()[0].strip() if chunk.splitlines() else "?"
            if "#### Scenario" not in chunk:
                report.error(f"{rel}: у требования «{head}» нет ни одного "
                             "#### Scenario")

        report.note(f"{rel}: требований {len(spec_ids)}, задач "
                    f"{len(set(TASK_ID_RE.findall(task_text)))}")
    if packages:
        report.note(f"пакетов дельта-спеки: {packages}")


# ── CLI ───────────────────────────────────────────────────────────────────
def run(root: Path) -> Report:
    report = Report()
    check_contracts(root, report)
    check_scenarios(root, report)
    check_spec_packages(root, report)
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Покрытие контрактов DDTT и целостность дельта-спек")
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--verbose", action="store_true",
                        help="печатать и сводку по покрытым пунктам")
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = run(Path(args.root))
    for note in report.notes:
        if args.verbose or not report.ok:
            print(f"  {note}")
    if report.ok:
        print("--- spec-check: OK ---")
        return 0
    print("--- spec-check: ОТКАЗ ---", file=sys.stderr)
    for problem in report.errors:
        print(f"  ERROR: {problem}", file=sys.stderr)
    print(f"  всего отказов: {len(report.errors)}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
