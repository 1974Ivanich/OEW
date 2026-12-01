"""Интерактивный разбор цели по DWARF: типизированные выражения поверх RSP.

Зачем: `make hwt-run` — сценарные прогоны, а разбор зависания требует точечных
вопросов («чему равно foc.observer.emf_alpha», «что в структуре параметров»).
GDB на этом ПК без Python, поэтому выражения разрешает `tools/hwt_dwarf.py`
по адресам из DWARF, а читает память `tools/hwt_rsp.py` по RSP.

Инструмент только читает: запись в память цели — прерогатива сценариев с
явным `allow_write` (DDTT-6.2-4). Ничего не останавливает и не прошивает.

Примеры (OpenOCD уже поднят, например `make openocd-server`):

    python tools/dbg.py eval "g_motor_params.Rs_mOhm"
    python tools/dbg.py eval "g_motor_params"          # дамп структуры
    python tools/dbg.py eval "vfc.theta_elec"
    python tools/dbg.py vars motor                      # поиск по имени
    python tools/dbg.py reg pc
    python tools/dbg.py mem 0x20000000 64
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.hwt_dwarf import DwarfError, DwarfInfo, Value  # noqa: E402
from tools.hwt_elf import ElfError  # noqa: E402
from tools.hwt_rsp import RspClient, RspError  # noqa: E402


def _fmt(value: Any, indent: int = 0) -> str:
    pad = "  " * indent
    if isinstance(value, Value):
        if value.items is not None:
            head = f"{pad}{value.type_name}[{len(value.items)}]:\n"
            body = "\n".join(_fmt(item, indent + 1) for item in value.items[:64])
            return head + body
        if value.fields is not None:
            head = f"{pad}{value.type_name} @{_addr(value.address)}:\n"
            body = "\n".join(f"{pad}  {name}: {_scalar_text(field)}"
                             for name, field in value.fields.items())
            return head + body
        return f"{pad}{value.type_name} = {value.value}"
    return f"{pad}{value}"


def _scalar_text(value: Value) -> str:
    if value.items is not None:
        return f"{value.type_name}[{len(value.items)}]"
    if value.fields is not None:
        return f"{value.type_name} {{...}}"
    if isinstance(value.value, int) and value.value > 0xFFFF:
        return f"{value.value} (0x{value.value:X})"
    return str(value.value)


def _addr(value: Any) -> str:
    return f"0x{value:08X}" if isinstance(value, int) else "?"


def _connect(args) -> tuple[RspClient, DwarfInfo]:
    info = DwarfInfo(args.elf)
    if not info.has_debug:
        raise SystemExit(f"{args.elf}: нет отладочной информации — "
                         "пересоберите прошивку (make clean && make)")
    client = RspClient(args.host, args.port, timeout_s=args.timeout)
    try:
        client.connect()
    except RspError as exc:
        raise SystemExit(f"нет связи с отладочным сервером "
                         f"{args.host}:{args.port}: {exc}\n"
                         "поднимите сервер: make openocd-server") from exc
    return client, info


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Чтение цели по DWARF поверх RSP (только чтение)")
    parser.add_argument("--elf", default=str(ROOT / "build" / "firmware.elf"),
                        help="образ с отладочной информацией")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3333)
    parser.add_argument("--timeout", type=float, default=5.0)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_eval = sub.add_parser("eval", help="значение выражения a.b[i].c")
    p_eval.add_argument("expr")

    p_vars = sub.add_parser("vars", help="список переменных из DWARF")
    p_vars.add_argument("substr", nargs="?", default="")

    p_reg = sub.add_parser("reg", help="регистр ядра")
    p_reg.add_argument("name", nargs="?", default="pc")

    p_mem = sub.add_parser("mem", help="дамп памяти")
    p_mem.add_argument("addr", type=lambda s: int(s, 0))
    p_mem.add_argument("size", type=lambda s: int(s, 0), default=32)

    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.cmd == "vars":
            info = DwarfInfo(args.elf)
            if not info.has_debug:
                raise SystemExit(f"{args.elf}: нет отладочной информации")
            names = [n for n in info.symbols() if args.substr in n]
            for name in names:
                var = info._vars[name][0]
                where = (_addr(var.address) if var.address is not None
                         else f"— ({var.reason})")
                print(f"{name:40s} {where}")
            print(f"# всего: {len(names)}")
            return 0

        client, info = _connect(args)
        try:
            if args.cmd == "eval":
                try:
                    print(_fmt(info.resolve(args.expr, client)))
                except DwarfError as exc:
                    print(f"ОТКАЗ: {exc}", file=sys.stderr)
                    return 2
                return 0
            if args.cmd == "reg":
                print(f"{args.name} = 0x{client.read_register(args.name):08X}")
                return 0
            if args.cmd == "mem":
                raw = client.read_memory(args.addr, args.size)
                for off in range(0, len(raw), 16):
                    chunk = raw[off:off + 16]
                    hexed = " ".join(f"{b:02x}" for b in chunk)
                    text = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
                    print(f"{args.addr + off:08x}  {hexed:<47s} {text}")
                return 0
        finally:
            client.close()
    except (DwarfError, ElfError) as exc:
        print(f"ОТКАЗ: {exc}", file=sys.stderr)
        return 2
    except RspError as exc:
        print(f"ОШИБКА транспорта: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
