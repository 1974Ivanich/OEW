"""Блокировка адаптера: занятый отладчик и аварийное завершение владельца.

DDTT-6.6-2 — занятый адаптер даёт ERROR без ожидания.
DDTT-6.6-3 — признак аварийного завершения сообщается, но чужие процессы не
завершаются и цель не сбрасывается.

Проверки идут без железа: блокировка — это файл, поэтому «занято живым
процессом» и «остался мёртвый владелец» воспроизводятся в tmp_path.
"""

from __future__ import annotations

import ast
import inspect
import os
from pathlib import Path

from tools.hwt import AdapterLock

DEAD_PID = 99_999_999          # заведомо отсутствующий процесс


def _write_lock(path: Path, pid: int) -> str:
    payload = f"{pid}\n2026-12-01 10:00:00\ntest-host\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    return payload


def test_busy_adapter_is_error_without_waiting(tmp_path: Path) -> None:
    """DDTT-6.6-2: владелец жив → отказ сразу, замок не перехвачен."""
    path = tmp_path / "adapter.lock"
    payload = _write_lock(path, os.getpid())

    lock = AdapterLock(path)
    message = lock.acquire()

    assert message is not None, "занятый адаптер обязан дать отказ"
    assert "занят" in message and f"pid={os.getpid()}" in message
    assert lock.held is False, "чужой замок не должен считаться своим"
    assert path.read_text(encoding="utf-8") == payload, \
        "замок живого владельца нельзя перезаписывать"


def test_stale_lock_is_taken_over_and_reported(tmp_path: Path) -> None:
    """DDTT-6.6-3: мёртвый владелец — перехват замка и запись в отчёт.

    Прежний процесс не завершается (его уже нет) и цель не сбрасывается;
    прогон обязан продолжиться, а не встать на устаревшем файле.
    """
    path = tmp_path / "adapter.lock"
    _write_lock(path, DEAD_PID)

    lock = AdapterLock(path)
    message = lock.acquire()

    assert message is None, f"устаревший замок не должен блокировать прогон: {message}"
    assert lock.held is True
    assert "аварийного завершения" in lock.note
    assert "не завершался" in lock.note and "цель не сбрасывалась" in lock.note
    assert path.read_text(encoding="utf-8").startswith(f"{os.getpid()}\n")

    lock.release()
    assert not path.exists()


def test_release_of_foreign_lock_does_nothing(tmp_path: Path) -> None:
    """Отказ в захвате не даёт права снимать чужой замок при release()."""
    path = tmp_path / "adapter.lock"
    _write_lock(path, os.getpid())
    lock = AdapterLock(path)
    assert lock.acquire() is not None
    lock.release()
    assert path.exists(), "release() без захвата не должен удалять чужой замок"


def test_runner_kills_only_a_process_it_started() -> None:
    """DDTT-6.6-3: завершение процесса применимо только к своему ребёнку.

    В раннере есть `_kill_tree(proc: subprocess.Popen)` — она убивает OpenOCD,
    которого раннер сам и запустил. Признак «только своё»: функция принимает
    объект процесса, а не pid, и это единственное место с taskkill/terminate.
    Сама блокировка процессов не завершает вовсе.
    """
    source_path = Path(__file__).resolve().parents[1] / "tools" / "hwt.py"
    source = source_path.read_text(encoding="utf-8", errors="replace")

    lock_source = inspect.getsource(AdapterLock)
    for needle in ("terminate", "kill", "taskkill", "TerminateProcess"):
        assert needle not in lock_source, f"AdapterLock вызывает {needle!r}"

    tree = ast.parse(source)
    killers = [node for node in ast.walk(tree)
               if isinstance(node, ast.FunctionDef)
               and ("taskkill" in ast.dump(node) or "terminate" in ast.dump(node)
                    or ".kill" in ast.dump(node))]
    assert killers, "ожидалась функция завершения процесса (иначе тест ничего не проверяет)"
    for func in killers:
        assert func.name == "_kill_tree", (
            f"завершение процесса вне _kill_tree: {func.name}")
        annotation = func.args.args[0].annotation
        text = ast.unparse(annotation) if annotation is not None else ""
        assert "Popen" in text, (
            f"_kill_tree принимает {text or 'без аннотации'} — по pid убивать "
            "чужой процесс нельзя")
