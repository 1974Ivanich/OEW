#!/usr/bin/env python3
"""HWT — проверки прошивки на цели через отладчик (DDTT Core для OEW).

Идея (DDTT §1.2): действия, которые обычно делают руками в сеансе отладчика,
записываются сценарием в репозитории и выполняются инструментом, давая
однозначный вердикт и машиночитаемый отчёт. Тестовый код в прошивку НЕ
добавляется: сценарий останавливает цель в нужной точке, читает состояние
по отладочной информации образа и сравнивает с ожиданием.

Команды:
    list       — список сценариев и их метаданные (без платы);
    preflight  — проверки без оборудования (DDTT-6.7); используется в CI;
    run        — запуск на стенде: идентичность → сверка образа → сценарии;
    sim        — прогон конвейера на симуляторе (не проверка на цели);
    doctor     — диагностика окружения стенда без обращения к цели.

Коды выхода: 0 — все PASS или WAIVED, 1 — есть FAIL (несовпадение проверки),
2 — есть ERROR (отказ входных данных/инфраструктуры/цели).
ERROR никогда не превращается в PASS (DDTT-6.5-1).

WAIVED — проверка, снятая ЯВНОЙ записью в реестре отказов
(`tests/target/waivers.json` или `[run] waivers` в описании стенда). Снять
можно только проверку, объявленную сценарием как `waivable=True`; вердикт
остаётся WAIVED, а не PASS, и виден в result.json и junit.xml. Режим кампании
через V/f и требования к записи — docs/HWT_DDTT.md.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

try:  # запуск как модуля (`python -m tools.hwt`) и как скрипта
    from . import hwt_elf, hwt_rsp, hwt_stm32g4  # type: ignore[import-not-found]
    from .hwt_target import (  # type: ignore[import-not-found]
        CaseMeta, CaseResult, Check, ScenarioError, Target, VERDICT_ERROR,
        VERDICT_FAIL, VERDICT_NOT_EVALUATED, VERDICT_PASS, VERDICT_WAIVED,
        Waiver, WaiverRegistry,
        declared_checks, exit_code_for, iter_cases, junit_xml, load_scenario,
        load_waivers, overall_verdict, run_case, waiver_summary,
    )
except ImportError:  # pragma: no cover - зависит от способа запуска
    import hwt_elf  # type: ignore[no-redef]
    import hwt_rsp  # type: ignore[no-redef]
    import hwt_stm32g4  # type: ignore[no-redef]
    from hwt_target import (  # type: ignore[no-redef]
        CaseMeta, CaseResult, Check, ScenarioError, Target, VERDICT_ERROR,
        VERDICT_FAIL, VERDICT_NOT_EVALUATED, VERDICT_PASS, VERDICT_WAIVED,
        Waiver, WaiverRegistry,
        declared_checks, exit_code_for, iter_cases, junit_xml, load_scenario,
        load_waivers, overall_verdict, run_case, waiver_summary,
    )

DEFAULT_SCENARIOS = ROOT / "tests" / "target"
DEFAULT_ELF = ROOT / "build" / "firmware.elf"
DEFAULT_CONFIG_CANDIDATES = (
    ROOT / "tests" / "target" / "stand.local.toml",
    ROOT / "tests" / "target" / "stand.local.json",
    ROOT / "tests" / "target" / "stand.toml",
    ROOT / "tests" / "target" / "stand.json",
)

WIN_OPENOCD_DEFAULT = (r"C:\Program Files\OpenOCD-20250710-0.12.0\bin"
                       r"\openocd.exe")


def _cubeprog_fallback() -> Optional[str]:
    """STM32_Programmer_CLI из самой свежей установки STM32CubeCLT (C:/ST)."""
    base = Path("C:/ST")
    if base.is_dir():
        for cand in sorted(base.glob("STM32CubeCLT_*/STM32CubeProgrammer/bin/"
                                     "STM32_Programmer_CLI.exe"), reverse=True):
            return str(cand)
    return None


def _openocd_fallback() -> Optional[str]:
    """OpenOCD вне PATH: сначала портативный из ../toolchain, потом системный."""
    base = ROOT.parent / "toolchain" / "openocd"
    pinned = base / "xpack-openocd-0.12.0-7" / "bin" / "openocd.exe"
    if pinned.exists():
        return str(pinned)
    if base.is_dir():  # любая другая версия xpack-openocd-*
        for cand in sorted(base.glob("xpack-openocd-*/bin/openocd.exe"),
                           reverse=True):
            return str(cand)
    return WIN_OPENOCD_DEFAULT if Path(WIN_OPENOCD_DEFAULT).exists() else None


# ── конфигурация стенда (DDTT-6.3) ────────────────────────────────────────

@dataclasses.dataclass
class Config:
    openocd_cfg: str = "openocd.cfg"
    gdb_port: int = 3333
    rsp_timeout: float = 5.0
    state: str = "reset-halt"
    allow_injections: bool = False
    no_hv_confirmed: bool = False
    exclusive: bool = True
    device_id: Optional[int] = None
    flash_size_kb: Optional[int] = None
    policy: str = "deny"
    openocd: Optional[str] = None
    waivers: str = "tests/target/waivers.json"
    source: str = ""


def _load_table(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return json.loads(text)
    try:
        import tomllib
    except ImportError as exc:  # pragma: no cover - Python < 3.11
        raise ScenarioError(
            f"{path}: чтение TOML требует Python 3.11+ или конфиг в .json "
            f"({exc})") from exc
    return tomllib.loads(text)


def load_config(path: Optional[str]) -> Config:
    cfg = Config()
    candidates = [Path(path)] if path else list(DEFAULT_CONFIG_CANDIDATES)
    for cand in candidates:
        if not cand.exists():
            continue
        table = _load_table(cand)
        cfg.source = str(cand)
        probe = table.get("probe", {})
        server = table.get("server", {})
        run = table.get("run", {})
        safety = table.get("safety", {})
        cfg.device_id = probe.get("device_id")
        cfg.flash_size_kb = probe.get("flash_size_kb")
        cfg.policy = str(probe.get("policy", "deny"))
        cfg.openocd_cfg = str(server.get("openocd_cfg", cfg.openocd_cfg))
        cfg.gdb_port = int(server.get("gdb_port", cfg.gdb_port))
        cfg.rsp_timeout = float(server.get("rsp_timeout", cfg.rsp_timeout))
        cfg.exclusive = bool(server.get("exclusive", cfg.exclusive))
        cfg.state = str(run.get("state", cfg.state))
        cfg.allow_injections = bool(safety.get("allow_injections", False))
        cfg.no_hv_confirmed = bool(safety.get("no_hv_confirmed", False))
        cfg.openocd = server.get("openocd")
        cfg.waivers = str(run.get("waivers", cfg.waivers))
        break
    if path and not Path(path).exists():
        raise ScenarioError(f"описание стенда не найдено: {path}")
    if cfg.state not in ("reset-halt", "attach"):
        raise ScenarioError(f"run.state={cfg.state!r}: ожидается reset-halt "
                            "или attach")
    if cfg.allow_injections:
        print("[hwt] ВНИМАНИЕ: инъекции разрешены описанием стенда "
              "(safety.allow_injections=true)")
    return cfg


def resolve_waivers_path(cfg: Config, override: Optional[str]) -> Path:
    """Путь реестра отказов: `--waivers` важнее описания стенда.

    По умолчанию — `tests/target/waivers.json`, то есть закоммиченный файл:
    отказ должен быть рецензируемым изменением репозитория, а не локальной
    правкой на машине оператора. Фактический путь и sha256 попадают в отчёт.
    """
    path = Path(override or cfg.waivers)
    return path if path.is_absolute() else ROOT / path


def resolve_tool(explicit: Optional[str], names: Sequence[str],
                 fallback: Optional[str]) -> Optional[str]:
    if explicit:
        return explicit if Path(explicit).exists() or shutil.which(explicit) \
            else None
    if fallback and Path(fallback).exists():
        return fallback
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


# ── исключительный доступ к адаптеру (DDTT-6.6) ───────────────────────────

class AdapterLock:
    """Один отладчик — один владелец.

    Занятый адаптер даёт ERROR без ожидания (DDTT-6.6-2). Признак аварийного
    завершения прежнего владельца (pid не отвечает) снимается и перехватывается
    через тот же O_EXCL: если в гонке замок успел взять другой процесс, это
    снова ERROR. Чужие процессы не завершаются и цель не сбрасывается
    (DDTT-6.6-3) — факт перехвата пишется в `note` и попадает в отчёт.
    """

    def __init__(self, path: Path):
        self.path = path
        self.held = False
        self.note = ""

    def acquire(self) -> Optional[str]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = f"{os.getpid()}\n{time.strftime('%Y-%m-%d %H:%M:%S')}\n" \
                  f"{socket.gethostname()}\n"
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            owner = self._owner()
            pid = owner.get("pid")
            if pid and _pid_alive(pid):
                return (f"отладчик занят процессом pid={pid} "
                        f"({owner.get('host', '?')}, {owner.get('time', '?')}); "
                        f"дождитесь его завершения или удалите {self.path}")
            # Устаревший замок: снимаем и забираем. Проверка «жив ли» и захват
            # не атомарны, поэтому решает всё равно O_EXCL: проигравший гонку
            # получает тот же отказ, что и при живом владельце.
            try:
                self.path.unlink()
            except OSError:
                pass
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                return (f"отладчик занят: блокировку {self.path} перехватил "
                        "другой процесс; повторите запуск позже")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            self.held = True
            self.note = (f"найден признак аварийного завершения прежнего "
                         f"владельца (pid={pid if pid else '?'} не работает): "
                         "блокировка снята и перехвачена; прежний процесс не "
                         "завершался, цель не сбрасывалась")
            return None
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        self.held = True
        return None

    def _owner(self) -> Dict[str, Any]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return {}
        out: Dict[str, Any] = {}
        if lines:
            try:
                out["pid"] = int(lines[0].strip())
            except ValueError:
                pass
        if len(lines) > 1:
            out["time"] = lines[1].strip()
        if len(lines) > 2:
            out["host"] = lines[2].strip()
        return out

    def release(self) -> None:
        if self.held:
            try:
                self.path.unlink()
            except OSError:
                pass
            self.held = False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - проверяется на стенде
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION,
                                      False, pid)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ── процессы ──────────────────────────────────────────────────────────────

def _kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":  # pragma: no cover
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       capture_output=True)
    else:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:  # pragma: no cover
        proc.kill()


def wait_tcp(port: int, timeout_s: float = 15.0, host: str = "127.0.0.1") -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.5)
            if sock.connect_ex((host, port)) == 0:
                return True
        time.sleep(0.2)
    return False


def _wait_server(proc: subprocess.Popen, port: int, timeout_s: float
                 ) -> Optional[str]:
    """Дождаться порта GDB-сервера. None — поднялся; иначе причина отказа.

    Отдельно ловится случай «сервер упал сразу» (нет отладчика, занятый
    адаптер, не поддержан транспорт) — тогда не ждём весь таймаут.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if wait_tcp(port, timeout_s=0.5):
            return None
        rc = proc.poll()
        if rc is not None:
            return f"процесс OpenOCD завершился сразу (код {rc})"
        time.sleep(0.2)
    return f"порт {port} не открылся за {timeout_s:.0f} c"


@contextmanager
def openocd_session(cfg: Config, openocd: str, outdir: Path):
    cfg_path = Path(cfg.openocd_cfg)
    if not cfg_path.is_absolute():
        cfg_path = ROOT / cfg_path
    if not cfg_path.exists():
        raise ScenarioError(f"конфиг OpenOCD не найден: {cfg_path}")
    log_path = outdir / "openocd.log"
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen([openocd, "-f", str(cfg_path)],
                            stdout=log, stderr=subprocess.STDOUT,
                            cwd=str(ROOT))
    try:
        yield proc, log_path
    finally:
        _kill_tree(proc)
        log.close()


# ── транспорт: GDB Remote Serial Protocol, без GDB на хосте ───────────────
# Оба arm-none-eabi-gdb на этом ПК собраны без поддержки Python, поэтому
# сценарии исполняются на хосте, а с OpenOCD инструмент говорит по RSP
# напрямую (tools/hwt_rsp.py). Адреса символов — из ELF, не из DWARF.

def open_target(cfg: Config, connect: Optional[str] = None
                ) -> "hwt_rsp.RspClient":
    """Подключиться к отладочному серверу по RSP."""
    host, port = "127.0.0.1", cfg.gdb_port
    if connect:
        if ":" in connect:
            host, raw = connect.rsplit(":", 1)
            port = int(raw)
        else:
            port = int(connect)
    client = hwt_rsp.RspClient(host, port, timeout_s=cfg.rsp_timeout)
    client.connect()
    return client


def rsp_probe(client: "hwt_rsp.RspClient") -> Dict[str, Any]:
    """Идентичность цели: DEV_ID и размер Flash (DBGMCU/FLASHSIZE)."""
    idcode = int.from_bytes(client.read_memory(hwt_stm32g4.DBGMCU_IDCODE, 2),
                            "little")
    flash_kb = int.from_bytes(client.read_memory(hwt_stm32g4.FLASH_SIZE_REG, 2),
                              "little")
    return {"transport": "rsp", "device_id": idcode & 0x0FFF,
            "revision_id": (idcode >> 16) & 0xFFFF, "flash_size_kb": flash_kb,
            "server": f"{client.host}:{client.port}"}


def rsp_image(client: "hwt_rsp.RspClient", image: hwt_elf.ElfImage
              ) -> CaseResult:
    """Сверить содержимое Flash цели с образом (DDTT-6.4-4)."""
    res = CaseResult(id="HWT_IMAGE", verdict=VERDICT_PASS)
    _crc, _total, per = image.image_crc32()
    for name, addr, size, expected_crc in per:
        try:
            data = client.read_memory(addr, size)
        except Exception as exc:  # noqa: BLE001 - транспортный отказ
            res.checks.append(Check(f"секция {name} прочитана с цели", False,
                                    True, ok=False, detail=str(exc)))
            continue
        actual = _crc32(data)
        res.checks.append(Check(
            f"секция {name} совпадает с образом", f"0x{actual:08X}",
            f"0x{expected_crc:08X}", ok=(len(data) == size and
                                         actual == expected_crc),
            detail=f"{size} Б @0x{addr:08X}"))
    if not res.checks:
        res.verdict = VERDICT_ERROR
        res.error = "нечего сверять: в образе нет загружаемых секций Flash"
    elif not all(c.ok for c in res.checks):
        res.verdict = VERDICT_FAIL
        res.notes.append("ВНИМАНИЕ: содержимое Flash на цели не совпадает с "
                         "образом, по которому написан сценарий (DDTT-6.4-4). "
                         "Вероятно, на плате старая прошивка: make && make flash")
    return res


def rsp_recover(cfg: Config, connect: Optional[str]) -> Tuple[bool, str]:
    """Вернуть цель в работу (DDTT-6.4-8). Результат обязан быть в отчёте."""
    try:
        client = open_target(cfg, connect)
    except Exception as exc:  # noqa: BLE001
        return False, f"откат невозможен: нет связи с сервером ({exc})"
    try:
        client.monitor("reset run")
        return True, "monitor reset run (RSP)"
    except Exception as exc:  # noqa: BLE001
        return False, f"откат не удался: {exc}"
    finally:
        client.close()


def run_scenarios(client: "hwt_rsp.RspClient", image: hwt_elf.ElfImage,
                  cfg: Config, scenarios: Sequence[Tuple[Path, CaseMeta]],
                  outdir: Path,
                  waivers: Sequence[Waiver] = ()) -> List[CaseResult]:
    """Выполнить сценарии на хосте, общаясь с целью по RSP.

    Один сценарий — одна последовательность остановок и чтений; перед каждым
    цель приводится в определённое состояние (`reset halt` или `halt`),
    после — точки останова снимаются (DDTT-6.2-5).
    """
    results: List[CaseResult] = []
    for path, meta in scenarios:
        try:
            cases = load_scenario(path)
        except Exception as exc:  # noqa: BLE001 - дефект сценария = ERROR
            results.append(CaseResult(id=meta.id, verdict=VERDICT_ERROR,
                                      error=f"сценарий не загружается: {exc}"))
            continue
        if meta.id not in cases:
            results.append(CaseResult(id=meta.id, verdict=VERDICT_ERROR,
                                      error=f"сценарий {meta.id} не найден в "
                                            f"{path}"))
            continue
        loaded_meta, func = cases[meta.id]
        backend = hwt_rsp.RspBackend(client, image, cfg.state,
                                     timeout_s=meta.timeout_s)
        caselog: List[str] = []
        target = Target(backend, loaded_meta, image=image,
                        allow_injections=cfg.allow_injections,
                        deadline=time.monotonic() + meta.timeout_s,
                        log=caselog.append,
                        no_hv_confirmed=cfg.no_hv_confirmed,
                        artifact_dir=outdir)
        try:
            results.append(run_case(loaded_meta, func, target,
                                    waivers=waivers))
        finally:
            backend.clear_breakpoints()
            (outdir / f"case_{meta.id}.log").write_text(
                "\n".join(caselog) + "\n", encoding="utf-8")
    return results


# ── сценарии и предварительные проверки (DDTT-6.7) ────────────────────────

def collect_scenarios(paths: Sequence[str]) -> List[Tuple[Path, CaseMeta]]:
    out: List[Tuple[Path, CaseMeta]] = []
    for raw in paths:
        p = Path(raw)
        if not p.is_absolute():
            p = ROOT / p
        if p.is_dir():
            files = sorted(x for x in p.glob("hw_*.py"))
        else:
            files = [p]
        for f in files:
            for meta in iter_cases(f):
                out.append((f, meta))
    return out


def preflight(elf: Path, scenarios: Sequence[Tuple[Path, CaseMeta]],
              registry: Optional[WaiverRegistry] = None,
              waiver_cases: Optional[Sequence[Tuple[Path, CaseMeta]]] = None
              ) -> Tuple[List[str], List[str], Dict[str, Any]]:
    """Проверки, не требующие цели (DDTT-6.7-1/6.7-2).

    `waiver_cases` — полный набор собранных сценариев для сверки с реестром
    отказов: при `--case` проверяются только выбранные, а реестр может (и
    должен) описывать весь штатный набор.
    """
    errors: List[str] = []
    warnings: List[str] = []
    info: Dict[str, Any] = {}
    if not elf.exists():
        errors.append(f"образ не найден: {elf} (соберите: make)")
        return errors, warnings, info
    try:
        image = hwt_elf.ElfImage(elf)
    except hwt_elf.ElfError as exc:
        errors.append(str(exc))
        return errors, warnings, info

    crc, total, per = image.image_crc32()
    info["elf"] = str(elf.relative_to(ROOT)) if str(elf).startswith(str(ROOT)) \
        else str(elf)
    info["elf_sha256"] = hashlib.sha256(elf.read_bytes()).hexdigest()
    info["image_crc32"] = f"{crc:08X}"
    info["image_bytes"] = total
    info["image_sections"] = [{"section": n, "addr": f"0x{a:08X}", "size": s,
                               "crc32": f"{c:08X}"} for n, a, s, c in per]
    if not per:
        errors.append("в образе не найдено ни одной загружаемой секции Flash — "
                      "сверка образа невозможна")
    info["cases"] = []
    for path, meta in scenarios:
        entry = meta.to_dict()
        entry["path"] = str(path.relative_to(ROOT)) \
            if str(path).startswith(str(ROOT)) else str(path)
        missing = [c for c in meta.contracts if not image.has_symbol(c)]
        entry["missing_contracts"] = missing
        if missing:
            errors.append(f"{meta.id}: контракт не выполнен — нет символов "
                          f"{missing} в образе (DDTT-6.7-2)")
        if "injection" in meta.labels:
            warnings.append(f"{meta.id}: сценарий объявлен с инъекциями — "
                            "проверьте допустимость на стенде (DDTT §8)")
        info["cases"].append(entry)
    _preflight_waivers(registry, waiver_cases or scenarios, warnings,
                       {m.id for _p, m in scenarios})
    return errors, warnings, info


def _preflight_waivers(registry: Optional[WaiverRegistry],
                       waiver_cases: Sequence[Tuple[Path, CaseMeta]],
                       warnings: List[str],
                       selected: Optional[Set[str]] = None) -> None:
    """Реестр отказов против сценариев — без платы и без исполнения кода.

    «Сценария нет в прогоне» — предупреждение, а не ошибка: реестр описывает
    штатный набор сценариев стенда, а прогон с другим набором (`--scenarios`)
    не обязан его содержать. Расхождение с именем проверки — тоже
    предупреждение: имена собираются из литералов, а решает всё равно прогон;
    неприменённые записи он в любом случае перечисляет в отчёте.
    """
    if registry is None or not registry.exists:
        return
    by_case = {m.id: (p, m) for p, m in waiver_cases}
    literal: Dict[Path, Dict[str, List[Tuple[str, bool]]]] = {}
    for waiver in registry.entries:
        found = by_case.get(waiver.case)
        if found is None:
            warnings.append(f"отказ {waiver.id}: сценария {waiver.case} нет в "
                            "этом прогоне — запись не будет применена")
            continue
        if selected is not None and waiver.case not in selected:
            continue  # сценарий не выбран в этот прогон: оценивать нечего
        path, meta = found
        names = [name for name, _w in
                 literal.setdefault(path, declared_checks(path))
                 .get(meta.function, [])]
        if names and waiver.check not in names:
            warnings.append(
                f"отказ {waiver.id}: в {meta.id} нет проверки "
                f"«{waiver.check}» — если имя изменилось, отказ не будет "
                "применён")


# ── встроенные проверки: идентичность и сверка образа ─────────────────────

def case_identity(probe: Dict[str, Any], cfg: Config) -> CaseResult:
    res = CaseResult(id="HWT_TARGET_IDENTITY", verdict=VERDICT_PASS,
                     target={"probe": probe, "config": cfg.source})
    expected_id = cfg.device_id or 0
    expected_kb = cfg.flash_size_kb or 0
    actual_id = probe.get("device_id")
    actual_kb = probe.get("flash_size_kb")
    res.checks.append(Check("DEV_ID совпадает с ожиданием",
                            actual_id, expected_id,
                            ok=(actual_id == expected_id) if expected_id
                            else True,
                            detail="DBGMCU_IDCODE (RM0440 §46.4.2)"))
    res.checks.append(Check("размер Flash совпадает с ожиданием",
                            actual_kb, expected_kb,
                            ok=(actual_kb == expected_kb) if expected_kb
                            else True,
                            detail="FLASHSIZE @0x1FFF75E0 (RM0440)"))
    if not expected_id or not expected_kb:
        res.notes.append("ожидания probe не заданы в описании стенда — "
                         "идентичность только записана, не сверена")
    if not all(c.ok for c in res.checks):
        if cfg.policy == "warn":
            res.verdict = VERDICT_PASS
            res.notes.append("policy=warn: несовпадение идентичности не "
                             "блокирует запуск (DDTT-6.4-3)")
        else:
            res.verdict = VERDICT_FAIL
    return res


def _crc32(data: bytes) -> int:
    import zlib
    return zlib.crc32(data)


def _record_waivers(meta: Dict[str, Any], results: Sequence[CaseResult],
                    registry: WaiverRegistry,
                    selected_cases: Optional[Set[str]] = None) -> None:
    """Записать в отчёт, что отказ снял, а что нет, и сказать это вслух.

    Сверка идёт по факту: даже запись, которая ничего не сняла (проверка
    прошла, имя не совпало, сценарий в ERROR), обязана быть видна — тихого
    «отказ есть, а эффекта нет» здесь не бывает.
    """
    summary = waiver_summary(results, registry, selected_cases)
    meta["waivers"] = summary
    for item in summary["applied"]:
        print(f"  [отказ] {item['id']}: снята проверка «{item['check']}» в "
              f"{item['case']} (получено {item['actual']!r}, ожидалось "
              f"{item['expected']!r}) — вердикт WAIVED, не PASS")
    for item in summary["not_applied"]:
        print(f"  [отказ не применён] {item['id']} ({item['case']}: "
              f"«{item['check']}»): {item['why']}")


# ── отчёты (DDTT-6.5) ────────────────────────────────────────────────────

def write_reports(outdir: Path, meta: Dict[str, Any],
                  results: Sequence[CaseResult]) -> int:
    code = exit_code_for(results)
    report = dict(meta)
    # Слово вердикта считается по вердиктам, а не по коду: WAIVED и PASS дают
    # код 0, но «всё проверено» и «часть снята отказом» — разные вещи.
    report["verdict"] = overall_verdict(results)
    report["exit_code"] = code
    report["cases"] = [r.to_dict() for r in results]
    report["injections"] = [
        {"case": r.id, **c.to_dict()["injection"]}
        for r in results for c in r.checks if c.injected]
    (outdir / "result.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (outdir / "junit.xml").write_text(
        junit_xml(results, name=meta.get("junit_name", "hwt")),
        encoding="utf-8")
    return code


def _print_results(results: Sequence[CaseResult], simulated: bool) -> None:
    for r in results:
        mark = {"PASS": "PASS", "FAIL": "FAIL", "ERROR": "ERROR",
                "WAIVED": "WAIVED",
                VERDICT_NOT_EVALUATED: VERDICT_NOT_EVALUATED}[r.verdict]
        print(f"  [{mark}] {r.id} ({r.duration_s:.2f} c)")
        for c in r.checks:
            if c.ok:
                continue
            if c.waiver is not None:
                print(f"        ~ {c.name}: снято отказом {c.waiver.id} "
                      f"(получено {c.actual!r}, ожидалось {c.expected!r})" +
                      (f" — {c.detail}" if c.detail else ""))
                continue
            print(f"        ✗ {c.name}: получено {c.actual!r}, "
                  f"ожидалось {c.expected!r}" +
                  (f" — {c.detail}" if c.detail else ""))
        if r.error:
            print(f"        ! {r.error}")
        for n in r.notes:
            print(f"        · {n}")
    if simulated:
        print("  СИМУЛЯЦИЯ: это не проверка на железе (DDTT-6.7 — "
              "предварительная проверка конвейера)")


# ── команды ──────────────────────────────────────────────────────────────

def cmd_list(args: argparse.Namespace) -> int:
    scenarios = collect_scenarios(args.scenarios)
    declared: Dict[Path, Dict[str, List[Tuple[str, bool]]]] = {}
    for path, meta in scenarios:
        print(f"{meta.id:22s} {path.relative_to(ROOT)}:{meta.line}\n"
              f"    timeout={meta.timeout_s:.0f}c labels={list(meta.labels)} "
              f"contracts={list(meta.contracts)}\n"
              f"    {meta.description}")
        waivable = [name for name, flag in
                    declared.setdefault(path, declared_checks(path))
                    .get(meta.function, []) if flag]
        if waivable:
            print(f"    снимаемые проверки (waiver): {waivable}")
    print(f"всего сценариев: {len(scenarios)}")
    return 0


def cmd_preflight(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    scenarios = collect_scenarios(args.scenarios)
    try:
        registry = load_waivers(resolve_waivers_path(cfg, args.waivers))
    except ScenarioError as exc:
        print(f"  [ошибка] реестр отказов: {exc}")
        return 2
    errors, warnings, info = preflight(Path(args.elf), scenarios, registry)
    print(f"preflight: сценариев {len(scenarios)}, образ "
          f"{info.get('elf', args.elf)}")
    if info:
        print(f"  CRC образа: {info.get('image_crc32')} "
              f"({info.get('image_bytes')} Б, секций "
              f"{len(info.get('image_sections', []))})")
        print(f"  sha256: {info.get('elf_sha256')}")
    for w in warnings:
        print(f"  [предупреждение] {w}")
    for e in errors:
        print(f"  [ошибка] {e}")
    print(f"  отказы   : {len(registry.entries)} записей" +
          (f", sha256 {registry.sha256[:12]}" if registry.exists else
           " (файла нет — обычный режим: отказов нет)"))
    openocd = resolve_tool(cfg.openocd, ["openocd"], _openocd_fallback())
    print(f"  openocd  : {openocd or 'НЕ НАЙДЕН'}")
    print("  транспорт: GDB RSP напрямую (GDB на хосте не требуется)")
    print("  preflight: " + ("ОШИБКИ (exit 2)" if errors else "OK"))
    return 2 if errors else 0


def cmd_doctor(args: argparse.Namespace) -> int:
    print("HWT doctor — окружение стенда (без обращения к цели)")
    print(f"  python   : {sys.version.split()[0]} ({sys.executable})")
    try:
        cfg = load_config(args.config)
        print(f"  стенд    : {cfg.source or 'описание не найдено, взяты значения по умолчанию'}")
    except ScenarioError as exc:
        print(f"  стенд    : ОШИБКА {exc}")
        cfg = Config()
    print(f"  состояние: {cfg.state}, порт RSP {cfg.gdb_port}, инъекции "
          f"{'РАЗРЕШЕНЫ' if cfg.allow_injections else 'запрещены'}")
    openocd = resolve_tool(cfg.openocd, ["openocd"], _openocd_fallback())
    print(f"  openocd  : {openocd or 'НЕ НАЙДЕН'}")
    print("  транспорт: GDB RSP напрямую — GDB/Python на хосте не нужен")
    if wait_tcp(cfg.gdb_port, timeout_s=0.5):
        print(f"  сервер   : порт {cfg.gdb_port} ОТКРЫТ (сервер уже запущен)")
    else:
        print(f"  сервер   : порт {cfg.gdb_port} закрыт (сервер не запущен)")
    elf = Path(args.elf)
    print(f"  образ    : {elf if elf.exists() else str(elf) + ' — НЕТ (make)'}")
    scenarios = collect_scenarios(args.scenarios)
    print(f"  сценарии : {len(scenarios)} (" +
          ", ".join(m.id for _p, m in scenarios) + ")")
    if os.name == "nt":  # pragma: no cover
        programmer = resolve_tool(None, ["STM32_Programmer_CLI"],
                                  _cubeprog_fallback())
        if programmer:
            res = subprocess.run([programmer, "--list"], capture_output=True,
                                 text=True, errors="replace", timeout=90)
            for line in res.stdout.splitlines():
                if "ST-Link" in line or "STLink" in line:
                    print(f"  отладчик : {line.strip()}")
    lock = AdapterLock(Path(os.environ.get("TEMP", str(ROOT))) /
                       "hwt_stlink.lock")
    owner = lock._owner() if lock.path.exists() else {}
    print(f"  блокировка: {lock.path} " +
          (f"(владелец pid={owner.get('pid')})" if owner else "(свободна)"))
    missing = [n for n, v in (("openocd", openocd),) if not v]
    print("doctor: " + ("НЕ ГОТОВ к запуску на стенде" if missing else "OK"))
    return 2 if missing else 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    cfg.state = args.state or cfg.state
    if args.allow_injections:
        cfg.allow_injections = True
    elf = Path(args.elf)
    scenarios = collect_scenarios(args.scenarios)
    all_scenarios = list(scenarios)
    if args.case:
        scenarios = [s for s in scenarios if s[1].id in set(args.case)]
        if not scenarios:
            print(f"[hwt] сценарии не найдены: {args.case}")
            return 2
    simulated = bool(args.sim)
    run_id = time.strftime("%Y%m%d_%H%M%S") + ("_sim" if simulated else "")
    base_dir = Path(args.out) if args.out else ROOT / "build" / "hwt"
    outdir = base_dir / run_id
    suffix = 1
    while outdir.exists():  # прогоны одной секунды не должны перетирать отчёты
        suffix += 1
        outdir = base_dir / f"{run_id}_{suffix}"
    outdir.mkdir(parents=True, exist_ok=True)

    meta: Dict[str, Any] = {
        "tool": "hwt", "run_id": run_id, "started": time.strftime(
            "%Y-%m-%d %H:%M:%S"),
        "simulated": simulated, "stand": cfg.source, "state": cfg.state,
        "junit_name": "hwt-sim" if simulated else "hwt-target",
        "injections_allowed": cfg.allow_injections,
        "no_hv_confirmed": cfg.no_hv_confirmed,
    }

    try:
        registry = load_waivers(resolve_waivers_path(cfg, args.waivers))
    except ScenarioError as exc:
        # Разбор реестра отказов — тоже входные данные: битая запись даёт
        # отчёт с ERROR до обращения к плате, а не «отказов нет».
        meta["error"] = f"реестр отказов: {exc}"
        return write_reports(outdir, meta, [CaseResult(
            id="HWT_WAIVERS", verdict=VERDICT_ERROR, error=meta["error"])])
    meta["waiver_registry"] = registry.to_dict()
    selected_cases = {m.id for _p, m in scenarios}

    errors, warnings, info = preflight(elf, scenarios, registry,
                                       waiver_cases=all_scenarios)
    meta.update(info)
    for w in warnings:
        print(f"  [предупреждение] {w}")
    if errors:
        for e in errors:
            print(f"  [ошибка] {e}")
        meta["error"] = "; ".join(errors)
        reasons = [CaseResult(id="HWT_PREFLIGHT", verdict=VERDICT_ERROR,
                              error="; ".join(errors))]
        return write_reports(outdir, meta, reasons)

    image = hwt_elf.ElfImage(elf)
    print(f"hwt: сценариев {len(scenarios)}, образ {info['elf']}, "
          f"CRC {info['image_crc32']}")
    print(f"hwt: отчёт в {outdir}")

    if simulated:
        return _run_simulated(args, cfg, image, scenarios, outdir, meta,
                              registry, selected_cases)

    openocd = resolve_tool(cfg.openocd, ["openocd"], _openocd_fallback())
    if not args.connect and not openocd:
        meta["error"] = ("openocd не найден — запуск на стенде невозможен "
                         "(см. hwt doctor); либо укажите --connect host:port")
        return write_reports(outdir, meta, [CaseResult(
            id="HWT_ENV", verdict=VERDICT_ERROR, error=meta["error"])])

    lock = AdapterLock(Path(os.environ.get("TEMP", str(ROOT))) /
                       "hwt_stlink.lock")
    if cfg.exclusive and not args.connect:
        problem = lock.acquire()
        if problem:
            meta["error"] = problem
            return write_reports(outdir, meta, [CaseResult(
                id="HWT_ADAPTER_LOCK", verdict=VERDICT_ERROR, error=problem)])
        meta["adapter_lock"] = str(lock.path)
        if lock.note:
            meta["adapter_lock_note"] = lock.note
            print(f"  блокировка: {lock.note}")

    results: List[CaseResult] = []
    aborted = False
    client: Optional["hwt_rsp.RspClient"] = None

    def finish(finished: List[CaseResult]) -> int:
        """Возврат цели в работу + отчёт + печать вердикта (DDTT-6.4-8/6.5)."""
        _record_waivers(meta, finished, registry, selected_cases)
        ok, how = rsp_recover(cfg, args.connect) if not aborted_server else \
            (False, "откат не выполнялся: сервер не поднялся")
        meta["recovery"] = {"ok": ok, "how": how}
        code = write_reports(outdir, meta, finished)
        _print_results(finished, simulated=False)
        print(f"hwt: вердикт {overall_verdict(finished)} (exit {code}); отчёт "
              f"{outdir / 'result.json'}")
        return code

    aborted_server = False
    server_ctx = (nullcontext(None) if args.connect
                  else openocd_session(cfg, openocd, outdir))
    with server_ctx as server:
        if server is not None:
            proc, log_path = server
            meta["openocd_log"] = str(log_path.name)
            reason = _wait_server(proc, cfg.gdb_port, args.server_timeout)
            if reason:
                _kill_tree(proc)
                meta["error"] = (f"отладочный сервер не поднялся ({reason}) — "
                                 f"отладочный адаптер подключён и исправен? "
                                 f"см. {log_path}")
                results.append(CaseResult(id="HWT_OPENOCD",
                                          verdict=VERDICT_ERROR,
                                          error=meta["error"]))
                aborted = aborted_server = True

        if not aborted:
            # 0. соединение по RSP (DDTT: транспорт без GDB на хосте)
            try:
                client = open_target(cfg, args.connect)
            except Exception as exc:  # noqa: BLE001
                meta["error"] = f"нет RSP-соединения с сервером: {exc}"
                results.append(CaseResult(id="HWT_RSP", verdict=VERDICT_ERROR,
                                          error=meta["error"]))
                aborted = aborted_server = True

        if not aborted and client is not None:
            # 1. идентичность цели (DDTT-6.4-3)
            try:
                meta["target"] = rsp_probe(client)
                results.append(case_identity(meta["target"], cfg))
                if results[-1].verdict != VERDICT_PASS and cfg.policy != "warn":
                    meta["error"] = ("идентичность цели не совпала с описанием "
                                     "стенда — дальше не идём (DDTT-6.4-3)")
                    aborted = True
            except Exception as exc:  # noqa: BLE001
                results.append(CaseResult(
                    id="HWT_TARGET_IDENTITY", verdict=VERDICT_ERROR,
                    error=f"цель не отвечает на probe: {exc}"))
                meta["target"] = {}
                aborted = True

        if not aborted and client is not None:
            # 2. сверка содержимого Flash с образом (DDTT-6.4-4)
            try:
                results.append(rsp_image(client, image))
            except Exception as exc:  # noqa: BLE001
                results.append(CaseResult(id="HWT_IMAGE",
                                          verdict=VERDICT_ERROR,
                                          error=f"Flash цели не читается: {exc}"))
            if results[-1].verdict == VERDICT_FAIL:
                meta["error"] = ("образ на цели не совпадает с ELF — "
                                 "сценарии не запускались")
                aborted = True

        # 3. сценарии: исполняются на хосте, цель — через RSP
        if not aborted and client is not None:
            client.monitor("reset halt") if cfg.state == "reset-halt" else None
            results.extend(run_scenarios(client, image, cfg, scenarios, outdir,
                                         registry.entries))

        if client is not None:
            client.close()

    if cfg.exclusive and not args.connect:
        lock.release()
    return finish(results)


def _run_simulated(args: argparse.Namespace, cfg: Config, image: hwt_elf.ElfImage,
                   scenarios: Sequence[Tuple[Path, CaseMeta]], outdir: Path,
                   meta: Dict[str, Any], registry: WaiverRegistry,
                   selected_cases: Optional[Set[str]] = None) -> int:
    from hwt_sim import SimBackend, load_fixture
    from hwt_target import Target, run_case

    fixture_path = Path(args.sim_values)
    values: Dict[str, Any] = {}
    if fixture_path.exists():
        values = load_fixture(fixture_path)
    meta["sim_values"] = str(fixture_path) if fixture_path.exists() else "нет"
    meta["target"] = {"simulated": True}

    results: List[CaseResult] = []
    # сверка образа: тот же код, что на стенде, но «прочитанное» берётся из ELF
    import zlib
    corrupt = args.sim_corrupt
    checks: List[Check] = []
    for sec in image.flash_sections():
        expected = image.section_bytes(sec)
        actual = bytearray(expected)
        if corrupt == sec.name and actual:
            actual[0] ^= 0xFF
        checks.append(Check(f"секция {sec.name} совпадает с образом",
                            f"0x{zlib.crc32(bytes(actual)):08X}",
                            f"0x{zlib.crc32(expected):08X}",
                            ok=zlib.crc32(bytes(actual)) ==
                            zlib.crc32(expected),
                            detail=f"{sec.size} Б @0x{sec.addr:08X}"))
    image_res = CaseResult(id="HWT_IMAGE", checks=checks,
                           verdict=VERDICT_PASS if all(c.ok for c in checks)
                           else VERDICT_FAIL)
    if image_res.verdict == VERDICT_FAIL:
        image_res.notes.append("симуляция: расхождение задано флагом "
                               "--sim-corrupt (проверка механизма сверки)")
    results.append(image_res)

    for path, case_meta in scenarios:
        backend = SimBackend(str(image.path), values=values,
                             hung_symbols=args.sim_hang)
        target = Target(backend, case_meta, allow_injections=False,
                        image=image, no_hv_confirmed=cfg.no_hv_confirmed,
                        artifact_dir=outdir)
        results.append(run_case(case_meta, _load_case_func(path, case_meta),
                                target, waivers=registry.entries))

    _record_waivers(meta, results, registry, selected_cases)
    code = write_reports(outdir, meta, results)
    _print_results(results, simulated=True)
    print(f"hwt: СИМУЛЯЦИЯ, вердикт {overall_verdict(results)} (exit {code}); "
          f"отчёт {outdir / 'result.json'}")
    return code


def _load_case_func(path: Path, meta: CaseMeta):
    from hwt_target import load_scenario
    cases = load_scenario(path)
    return cases[meta.id][1]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hwt", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--elf", default=str(DEFAULT_ELF), help="ELF с отладкой")
    p.add_argument("--scenarios", action="append", default=None,
                   help="файл или каталог сценариев (по умолчанию tests/target)")
    p.add_argument("--config", default=None, help="описание стенда (toml/json)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="список сценариев и метаданных")
    pre = sub.add_parser("preflight", help="проверки без оборудования (CI)")
    pre.add_argument("--waivers", default=None,
                     help="реестр записанных отказов (по умолчанию "
                          "tests/target/waivers.json или [run] waivers в "
                          "описании стенда)")
    sub.add_parser("doctor", help="диагностика окружения стенда")

    run = sub.add_parser("run", help="запуск на стенде")
    run.add_argument("--case", action="append", default=None,
                     help="выполнить только эти сценарии (id)")
    run.add_argument("--out", default=None, help="каталог отчётов")
    run.add_argument("--connect", default=None,
                     help="подключиться к уже запущенному GDB-серверу "
                          "(host:port или port) вместо запуска OpenOCD")
    run.add_argument("--state", choices=["reset-halt", "attach"], default=None,
                     help="состояние цели перед сценарием (DDTT-6.2-5)")
    run.add_argument("--allow-injections", action="store_true",
                     help="разрешить инъекции (опасно, DDTT §8)")
    run.add_argument("--server-timeout", type=float, default=20.0)
    run.add_argument("--timeout-slack", type=float, default=10.0,
                     help="запас к пределу времени сценария")
    run.add_argument("--sim", action="store_true",
                     help="прогон конвейера без железа (не проверка на цели)")
    run.add_argument("--sim-values", default=str(DEFAULT_SCENARIOS /
                                                 "sim_values.json"))
    run.add_argument("--sim-corrupt", default=None,
                     help="симуляция расхождения секции образа")
    run.add_argument("--sim-hang", action="append", default=None,
                     help="симуляция незакрытой точки останова (символ)")
    run.add_argument("--waivers", default=None,
                     help="реестр записанных отказов (по умолчанию "
                          "tests/target/waivers.json или [run] waivers в "
                          "описании стенда)")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    # Сценарии печатают ✓/✗, консоль оператора — cp1251, где их нет: падение
    # на печати убивало прогон после того, как сценарий уже ударил по плате.
    # Кодировку не меняем, только политику ошибок.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, OSError):
            pass
    args = build_parser().parse_args(argv)
    if args.scenarios is None:
        args.scenarios = [str(DEFAULT_SCENARIOS)]
    try:
        if args.command == "list":
            return cmd_list(args)
        if args.command == "preflight":
            return cmd_preflight(args)
        if args.command == "doctor":
            return cmd_doctor(args)
        return cmd_run(args)
    except ScenarioError as exc:
        print(f"[hwt] ошибка: {exc}")
        return 2
    except FileNotFoundError as exc:  # pragma: no cover
        print(f"[hwt] нет файла: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
