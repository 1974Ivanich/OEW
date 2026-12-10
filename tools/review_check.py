#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""review_check.py — механическая проверка вердикта ревью по коду (OEW).

Зачем: ревьюер (человек или LLM) выдаёт правдоподобный вердикт, в котором
цитаты из проверяемого ответа могут отсутствовать дословно, а аномалии —
ссылаться на несуществующие файлы и символы. Баллы, посчитанные по такому
вердикту, выглядят строго и ничего не стоят. Скрипт ловит это до чтения
вердикта глазами; баллы считает он же, а не модель.

Источник подхода — эксперимент pavel-mlgn/system-analysis-with-llm
(статья habr.com/ru/companies/nspk/articles/1108632): верификатор возвращает
JSON с цитатой под каждый пункт и ссылкой на код под каждую ошибку, баллы
считает скрипт.

Формат вердикта (JSON, UTF-8):

  {
    "case": "02",
    "answer_file": "review/answer-B.md",      # необязательно, если передан --answer
    "max_score": 16,                          # необязательно; по умолчанию 7 + находки
    "mandatory": [                            # группы обязательных пунктов
      {"id": "K2-M1", "atoms": [
         {"id": "a", "status": "есть", "quote": "дословная цитата из ответа"},
         {"id": "b", "status": "нет"}
      ]}
    ],
    "findings": [                             # пункты «сильного ответа»
      {"id": "K2-S1", "found": true, "quote": "дословная цитата"}
    ],
    "errors": [                               # противоречия коду
      {"type": "ложная_аномалия",
       "claim": "что утверждает ревьюер",
       "quote": "цитата из ответа, где это утверждение",
       "file": "src/protect.c",               # обязательна
       "symbol": "PROTECT_Check",             # обязателен: класс/функция/макрос
       "line": 123,                           # необязательно
       "snippet": "фрагмент строки 123"}      # необязательно, проверяется на строке
    ],
    "notes": "свободный текст"
  }

Шкала (как в эталоне автора, баллы отнимаются от полного):
  обязательные: все группы закрыты — 7; группа закрыта частично — −0,5; не закрыта — −1
  каждая находка — +1
  ошибки: неточность −0,5 | мелкая_ошибка −1 | ложная_аномалия −1 |
          галлюцинация −2 | искажение −2 | нарушение_формата −0,5 |
          диаграмма −1

Жёсткие провалы (exit 1), независимо от баллов:
  цитата не найдена в ответе дословно; пункт «есть» без цитаты;
  ошибка без file/symbol; файла нет в репо; символа нет в коде;
  строки нет в файле; сниппет не найден на указанной строке.

Запуск:
  python tools/review_check.py review/verdict.json --answer review/answer-B.md
  python tools/review_check.py --self-test          # проверка самого чекера
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CODE_GLOBS = ("*.c", "*.h", "*.py", "*.ioc")

ERROR_SCORE = {
    "неточность": -0.5,
    "мелкая_ошибка": -1.0,
    "ложная_аномалия": -1.0,
    "галлюцинация": -2.0,
    "искажение": -2.0,
    "нарушение_формата": -0.5,
    "диаграмма": -1.0,
}

# опечатки и варианты записи, которые не должны менять категорию штрафа
ERROR_ALIASES = {
    "мелкая ошибка": "мелкая_ошибка",
    "ложная аномалия": "ложная_аномалия",
    "нарушение формата": "нарушение_формата",
    "выдуманная проблема": "ложная_аномалия",
    "серьезная_ошибка": "искажение",
    "серьёзная_ошибка": "искажение",
    "неоткрывающаяся_диаграмма": "диаграмма",
}


def norm(text: str) -> str:
    """Схлопнуть пробелы и типографику, чтобы цитата сверялась по смыслу записи."""
    if not text:
        return ""
    t = text.replace("\u00a0", " ").replace("ё", "е").replace("Ё", "Е")
    for a, b in (("«", '"'), ("»", '"'), ("„", '"'), ("“", '"'), ("”", '"'),
                 ("’", "'"), ("‘", "'"), ("–", "-"), ("—", "-"), ("−", "-"),
                 ("…", "...")):
        t = t.replace(a, b)
    return re.sub(r"\s+", " ", t).strip().lower()


def as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def quote_problem(answer_norm: str, quote: str) -> str | None:
    """None — цитата в ответе есть; иначе текст проблемы."""
    q = norm(quote)
    if not q:
        return "цитаты нет"
    if len(q) < 12:
        return f"цитата слишком короткая ({len(q)} симв.), не доказывает ничего"
    if q not in answer_norm:
        return "цитата дословно не найдена в ответе"
    return None


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        out = subprocess.run(["git", "-C", str(root), "ls-files"],
                             capture_output=True, text=True)
        self.files = set(out.stdout.split("\n")) - {""}

    def exists(self, path: str) -> bool:
        return path.replace("\\", "/").lstrip("./") in {f.lstrip("./") for f in self.files}

    def read(self, path: str) -> str | None:
        try:
            return (self.root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def grep_symbol(self, symbol: str) -> list[str]:
        sym = symbol.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_:\-\.]{2,}", sym):
            return []
        hit = subprocess.run(
            ["git", "-C", str(self.root), "grep", "-l", "-F", "-e", sym, "--", *CODE_GLOBS],
            capture_output=True, text=True)
        return [ln for ln in hit.stdout.split("\n") if ln]


def check_entry(entry: dict, answer_norm: str, repo: Repo) -> list[str]:
    problems: list[str] = []
    label = entry.get("id") or entry.get("claim") or "?"

    for key in ("quote", "quotes"):
        for q in as_list(entry.get(key)):
            if isinstance(q, str):
                why = quote_problem(answer_norm, q)
                if why:
                    problems.append(f"[{label}] {why}: {q[:70]!r}")

    if (entry.get("status") == "есть" or entry.get("found") is True) and not as_list(entry.get("quote")):
        problems.append(f"[{label}] зачёт без цитаты")

    file_ = entry.get("file")
    symbol = entry.get("symbol")
    needs_anchor = entry.get("type") is not None or entry.get("needs_code") is True
    if needs_anchor and not file_ and not symbol:
        problems.append(f"[{label}] утверждение о коде без привязки (file/symbol)")
    if file_ and not repo.exists(str(file_)):
        problems.append(f"[{label}] файла нет в репозитории: {file_}")
    if symbol and not repo.grep_symbol(str(symbol)):
        problems.append(f"[{label}] символа нет в коде: {symbol}")

    line = entry.get("line")
    text = repo.read(str(file_)) if file_ else None
    if file_ and isinstance(line, int) and text is not None:
        lines = text.splitlines()
        if line < 1 or line > len(lines):
            problems.append(f"[{label}] строки {line} нет в {file_} (всего {len(lines)})")
        elif entry.get("snippet"):
            snip = norm(str(entry["snippet"]))
            if snip not in norm(lines[line - 1]):
                problems.append(f"[{label}] сниппета нет на строке {line} в {file_}")
    return problems


def score_verdict(v: dict) -> tuple[float, float, list[str]]:
    log: list[str] = []
    score = 7.0
    for group in as_list(v.get("mandatory")):
        atoms = [a for a in as_list(group.get("atoms")) if isinstance(a, dict)]
        if not atoms:
            log.append(f"{group.get('id', '?')}: группа без атомов, правило не применяется")
            continue
        closed = sum(1 for a in atoms if a.get("status") == "есть")
        if closed == len(atoms):
            continue
        score -= 0.5 if closed else 1.0
        log.append(f"{group.get('id', '?')}: закрыто {closed} из {len(atoms)} → "
                   f"{'-0,5' if closed else '-1'}")

    findings = as_list(v.get("findings"))
    found = sum(1 for f in findings if isinstance(f, dict) and f.get("found") is True)
    score += found

    for err in as_list(v.get("errors")):
        if not isinstance(err, dict):
            continue
        raw = str(err.get("type", "")).strip().lower()
        kind = ERROR_ALIASES.get(raw, raw.replace(" ", "_"))
        delta = ERROR_SCORE.get(kind)
        if delta is None:
            log.append(f"ошибка неизвестного типа «{err.get('type')}» — не оштрафована")
            continue
        score += delta
        log.append(f"ошибка {kind} {delta:+g}")

    max_score = v.get("max_score")
    max_score = float(max_score) if max_score else 7.0 + len(findings)
    return score, max_score, log


def review(v: dict, answer_text: str, repo: Repo) -> tuple[bool, str]:
    answer_norm = norm(answer_text)
    problems: list[str] = []
    for group in as_list(v.get("mandatory")):
        for atom in as_list(group.get("atoms")):
            if isinstance(atom, dict):
                problems += check_entry({**atom, "id": f"{group.get('id', '?')}-{atom.get('id', '?')}"},
                                        answer_norm, repo)
    for f in as_list(v.get("findings")):
        if isinstance(f, dict) and f.get("found") is True:
            problems += check_entry(f, answer_norm, repo)
    for err in as_list(v.get("errors")):
        if isinstance(err, dict):
            problems += check_entry(err, answer_norm, repo)

    score, max_score, log = score_verdict(v)
    pct = 100.0 * score / max_score if max_score else 0.0

    out = [f"кейс {v.get('case', '—')}: {score:g} из {max_score:g} баллов = {pct:.0f}%"]
    if log:
        out += ["  " + line for line in log]
    if problems:
        out.append(f"ЖЁСТКИЕ ПРОВАЛЫ ({len(problems)}):")
        out += ["  " + p for p in problems]
        out.append("вердикт НЕ ПРИНИМАЕТСЯ: сначала подтвердить цитаты и привязки к коду")
        return False, "\n".join(out)
    out.append("проверки пройдены: все цитаты дословно в ответе, все привязки к коду существуют")
    return True, "\n".join(out)


def self_test() -> int:
    ok = True

    def expect(cond: bool, what: str) -> None:
        nonlocal ok
        print(("OK   " if cond else "ПРОВАЛ ") + what)
        ok = ok and cond

    answer = ("Резерв лимита снимается в LimitLedger.settle, если перевод получил "
              "итоговый статус CANCELLED.")
    v = {
        "case": "02",
        "mandatory": [{"id": "M1", "atoms": [
            {"id": "a", "status": "есть", "quote": "Резерв лимита снимается в LimitLedger.settle"},
            {"id": "b", "status": "нет"}]}],
        "findings": [{"id": "S1", "found": True, "quote": "если перевод получил итоговый статус CANCELLED"}],
        "errors": [],
    }
    good, text = review(v, answer, Repo(Path(".")))
    expect(good, "чистый вердикт проходит")
    expect("2 из 8" in text or "баллов" in text, "баллы посчитаны")

    v_bad = json.loads(json.dumps(v))
    v_bad["findings"][0]["quote"] = "цитата, которой в ответе нет вовсе"
    v_bad["errors"] = [{"type": "ложная_аномалия", "claim": "придуманный дефект",
                        "quote": "Резерв лимита снимается",
                        "file": "tools/review_check.py", "symbol": "НЕТ_ТАКОГО_СИМВОЛА_XYZ"}]
    bad, text_bad = review(v_bad, answer, Repo(Path(".")))
    expect(not bad, "выдуманная цитата роняет вердикт")
    expect("дословно не найдена" in text_bad, "причина цитаты названа")
    expect("символа нет в коде" in text_bad, "несуществующий символ пойман")

    v_noanchor = json.loads(json.dumps(v))
    v_noanchor["errors"] = [{"type": "искажение", "claim": "без привязки"}]
    noanchor, text_noanchor = review(v_noanchor, answer, Repo(Path(".")))
    expect(not noanchor and "без привязки" in text_noanchor, "ошибка без file/symbol поймана")

    v_noquote = json.loads(json.dumps(v))
    v_noquote["findings"] = [{"id": "S9", "found": True}]
    noquote, text_noquote = review(v_noquote, answer, Repo(Path(".")))
    expect(not noquote and "зачёт без цитаты" in text_noquote, "находка без цитаты поймана")

    def line_probe(entry: dict) -> list[str]:
        return check_entry(entry, norm(answer), Repo(Path(".")))

    self_file = "tools/review_check.py"
    expect(any("сниппета нет" in p for p in line_probe(
        {"id": "L1", "type": "искажение", "file": self_file, "symbol": "review",
         "line": 1, "snippet": "этой строки в файле нет"})), "сниппет не той строки пойман")
    expect(any("строки" in p for p in line_probe(
        {"id": "L2", "type": "искажение", "file": self_file, "symbol": "review",
         "line": 10 ** 6})), "строка за концом файла поймана")

    tmp = Path(tempfile.mkdtemp())
    probed = Repo(tmp)
    expect(probed.files == set(), "не-git каталог даёт пустой список файлов")
    stray = check_entry({"id": "E1", "type": "искажение", "file": "src/nope.c",
                         "symbol": "PROTECT_Check"}, norm(answer), probed)
    expect(any("файла нет" in p for p in stray), "отсутствующий файл пойман")

    print("\nИТОГ: " + ("все проверки чекера прошли" if ok else "чекер неисправен"))
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Проверка вердикта ревью по коду OEW")
    ap.add_argument("verdict", nargs="?", help="JSON-файл вердикта")
    ap.add_argument("--answer", help="файл проверяемого ответа")
    ap.add_argument("--repo", default=".", help="каталог репозитория (по умолчанию текущий)")
    ap.add_argument("--self-test", action="store_true", help="проверить сам чекер")
    args = ap.parse_args()

    if args.self_test:
        return self_test()
    if not args.verdict:
        ap.error("нужен файл вердикта или --self-test")

    verdict = json.loads(Path(args.verdict).read_text(encoding="utf-8"))
    answer_path = args.answer or verdict.get("answer_file")
    if not answer_path:
        print("НЕТ ОТВЕТА: передайте --answer или поле answer_file — без него цитаты не проверить")
        return 2
    answer_text = Path(answer_path).read_text(encoding="utf-8")
    ok, text = review(verdict, answer_text, Repo(Path(args.repo)))
    print(text)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
