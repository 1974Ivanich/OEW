"""Тесты типизированного резолва по DWARF (tools/hwt_dwarf.py).

Проверка идёт против независимых источников, а не против ожиданий парсера:

* смещения и размеры — против `offsetof()`/`sizeof` того же исходника,
  собранного хост-компилятором (структура без указателей и битовых полей,
  поэтому разметка ABI-независима);
* битовые поля — против `DW_AT_data_bit_offset`, который тот же
  arm-none-eabi-gcc пишет в DWARF5. Это утверждение компилятора об
  абсолютной позиции бита, полученное независимо от DWARF4-формулы парсера
  (`DW_AT_bit_offset` считается от старшего бита единицы хранения):
  совпадение позиций и есть проверка формулы;
* декодирование битовых полей — образ памяти строится по позициям DWARF5,
  а читается парсером DWARF4: если биты извлекаются не так, значения разойдутся.

Нет тулчейнов — тест помечается skip с причиной, а не проходит молча
(ERROR ≠ PASS).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Dict

import pytest

from tools.hwt_dwarf import (ByteMemory, DwarfError, DwarfInfo,
                             bit_field_absolute)

ROOT = Path(__file__).resolve().parents[1]
FIRMWARE = ROOT / "build" / "firmware.elf"

ARM_GCC = shutil.which("arm-none-eabi-gcc")
HOST_GCC = shutil.which("gcc") or shutil.which("cc")

FIXTURE_C = r"""
typedef unsigned char u8;
typedef unsigned short u16;
typedef unsigned int u32;

enum mode_e { MODE_IDLE = 0, MODE_RUN = 3, MODE_FAULT = -7 };

struct inner { u16 a; int b; };

/* Без указателей и битовых полей: разметка одинакова на ARM и x86. */
struct probe_core {
    u8  f8;
    u16 f16;
    u32 f32;
    int s32v;
    enum mode_e mode;
    struct inner in;
    u16 arr[3];
    u8  tail;
};

/* Битовые поля: разметка зависит от ABI, поэтому сверяется не с x86,
   а с DWARF5-утверждением того же ARM-компилятора. */
struct probe_bf {
    u8  f8;
    u32 flags : 3;
    u32 flag2 : 5;
    u8  tail;
};

union uni { u32 w; u8 b[4]; };

struct node { u32 value; struct node *next; };

struct probe_core g_core;
struct probe_bf g_bf;
union uni g_uni;
u32 g_simple = 0x11223344u;
struct node g_node2;
struct node g_node1 = { 0xCAFEBABEu, &g_node2 };
struct probe_core *g_core_ptr = &g_core;

u32 touch(void) { return g_simple + g_core.f32 + g_node1.value + g_bf.flags; }
"""

ORACLE_C = FIXTURE_C + r"""
#include <stdio.h>
#include <stddef.h>
int main(void) {
    printf("core size=%zu in=%zu arr=%zu tail=%zu inner=%zu\n",
           sizeof(struct probe_core), offsetof(struct probe_core, in),
           offsetof(struct probe_core, arr), offsetof(struct probe_core, tail),
           sizeof(struct inner));
    return 0;
}
"""


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True)


def _build_arm(tmp: Path, source: Path, out: Path, dwarf: int) -> Path:
    proc = _run([ARM_GCC, "-mcpu=cortex-m4", "-mthumb", "-O1",
                 f"-gdwarf-{dwarf}", "-nostdlib", "-Wl,-Ttext=0x08000000",
                 "-o", str(out), str(source)], tmp)
    assert out.exists(), f"сборка не удалась: {proc.stderr[-800:]}"
    return out


@pytest.fixture(scope="module")
def fixture(tmp_path_factory) -> Dict[str, Path]:
    """Один исходник, две сборки: DWARF4 и DWARF5."""
    if not ARM_GCC:
        pytest.skip("нет arm-none-eabi-gcc — DWARF-фикстуру не собрать")
    tmp = tmp_path_factory.mktemp("dwarf")
    src = tmp / "fx.c"
    src.write_text(FIXTURE_C, encoding="utf-8")
    return {"src": src,
            "elf4": _build_arm(tmp, src, tmp / "fx4.elf", 4),
            "elf5": _build_arm(tmp, src, tmp / "fx5.elf", 5)}


@pytest.fixture(scope="module")
def dwarf4(fixture) -> DwarfInfo:
    return DwarfInfo(fixture["elf4"])


@pytest.fixture(scope="module")
def dwarf5(fixture) -> DwarfInfo:
    return DwarfInfo(fixture["elf5"])


def _struct(info: DwarfInfo, name: str):
    tdesc = info._type_of(info.var(name).type_ref)
    while tdesc.kind == "typedef" and tdesc.target is not None:
        tdesc = tdesc.target
    assert tdesc.kind == "struct", f"{name}: {tdesc.kind}"
    return tdesc


def test_no_debug_info_is_detected(tmp_path: Path) -> None:
    """Образ без .debug_info не должен выглядеть как «переменных нет»."""
    if not ARM_GCC:
        pytest.skip("нет arm-none-eabi-gcc")
    src = tmp_path / "plain.c"
    src.write_text("int g_x; int main(void){return g_x;}\n", encoding="utf-8")
    elf = tmp_path / "plain.elf"
    proc = _run([ARM_GCC, "-mcpu=cortex-m4", "-mthumb", "-O1", "-nostdlib",
                 "-Wl,-Ttext=0x08000000", "-o", str(elf), str(src)], tmp_path)
    assert elf.exists(), proc.stderr[-400:]
    assert DwarfInfo.try_load(elf) is None


def test_versions_and_addresses(dwarf4: DwarfInfo, dwarf5: DwarfInfo) -> None:
    assert dwarf4.has_debug and dwarf5.has_debug
    assert (dwarf4.version, dwarf5.version) == (4, 5)
    assert dwarf4.address_size == 4
    for name in ("g_core", "g_bf", "g_uni", "g_simple", "g_node1", "g_core_ptr"):
        var = dwarf4.var(name)
        assert var.address is not None, f"{name}: {var.reason}"
    assert dwarf4.var("g_node1").address != dwarf4.var("g_node2").address


def test_offsets_match_compiler_oracle(dwarf4: DwarfInfo, tmp_path: Path) -> None:
    """Смещения из DWARF == offsetof() того же исходника у хост-компилятора."""
    if not HOST_GCC:
        pytest.skip("нет хост-gcc для оракула")
    src = tmp_path / "oracle.c"
    src.write_text(ORACLE_C, encoding="utf-8")
    exe = tmp_path / "oracle.exe"
    proc = _run([HOST_GCC, "-O0", "-o", str(exe), str(src)], tmp_path)
    assert exe.exists(), f"оракул не собрался: {proc.stderr[-600:]}"
    line = _run([str(exe)], tmp_path).stdout.splitlines()[0]
    oracle = {tok.split("=")[0]: int(tok.split("=")[1])
              for tok in line.split() if "=" in tok}
    assert oracle, f"оракул ничего не напечатал: {line!r}"

    core = _struct(dwarf4, "g_core")
    members = {m.name: m for m in (core.members or [])}
    assert core.byte_size == oracle["size"]
    assert members["in"].offset == oracle["in"]
    assert members["arr"].offset == oracle["arr"]
    assert members["tail"].offset == oracle["tail"]
    assert dwarf4._type_of(members["in"].type_ref).byte_size == oracle["inner"]


def test_bitfields_v4_matches_v5(dwarf4: DwarfInfo, dwarf5: DwarfInfo) -> None:
    """Формула DWARF4 обязана дать ту же абсолютную позицию, что DWARF5."""
    v4 = {m.name: m for m in (_struct(dwarf4, "g_bf").members or [])}
    v5 = {m.name: m for m in (_struct(dwarf5, "g_bf").members or [])}
    checked = 0
    for name, member in v4.items():
        if member.bit_size is None:
            continue
        absolute_v4 = bit_field_absolute(member)
        absolute_v5 = v5[name].data_bit_offset
        assert absolute_v5 is not None, f"{name}: в DWARF5 нет data_bit_offset"
        assert absolute_v4 == absolute_v5, (
            f"{name}: DWARF4 даёт бит {absolute_v4}, DWARF5 — {absolute_v5}")
        checked += 1
    assert checked == 2, "ожидались два битовых поля в probe_bf"


def test_bitfields_decode_through_dwarf4(dwarf4: DwarfInfo,
                                         dwarf5: DwarfInfo) -> None:
    """Образ строится по позициям DWARF5, читается парсером DWARF4."""
    bf4 = _struct(dwarf4, "g_bf")
    members5 = {m.name: m for m in (_struct(dwarf5, "g_bf").members or [])}
    var = dwarf4.var("g_bf")
    memory = ByteMemory()
    memory.write(var.address, bytes(32))

    image = 0
    for name, value in (("flags", 5), ("flag2", 21)):
        image |= value << members5[name].data_bit_offset
    memory.write(var.address, image.to_bytes(4, "little"))
    tail = {m.name: m for m in (bf4.members or [])}["tail"]
    memory.write(var.address + tail.offset, bytes([0x99]))

    assert dwarf4.scalar("g_bf.flags", memory) == 5
    assert dwarf4.scalar("g_bf.flag2", memory) == 21
    assert dwarf4.scalar("g_bf.tail", memory) == 0x99


def test_union_and_pointer_deref(dwarf4: DwarfInfo) -> None:
    memory = ByteMemory()
    memory.write(dwarf4.var("g_core").address, bytes(64))
    uni = dwarf4.var("g_uni")
    memory.write(uni.address, (0xDEADBEEF).to_bytes(4, "little"))
    assert dwarf4.scalar("g_uni.w", memory) == 0xDEADBEEF
    assert dwarf4.scalar("g_uni.b[0]", memory) == 0xEF

    node1 = dwarf4.var("g_node1")
    node2 = dwarf4.var("g_node2")
    memory.write(node1.address, (0xCAFEBABE).to_bytes(4, "little")
                 + node2.address.to_bytes(4, "little"))
    memory.write(node2.address, (7).to_bytes(4, "little") + bytes(4))
    assert dwarf4.scalar("g_node1.next->value", memory) == 7
    assert dwarf4.scalar("(*g_node1.next).value", memory) == 7
    assert dwarf4.scalar("(g_core).tail", memory) == 0  # так зовёт Target.fields()


def test_aggregate_and_errors(dwarf4: DwarfInfo) -> None:
    memory = ByteMemory()
    for name in ("g_core", "g_uni", "g_bf"):
        memory.write(dwarf4.var(name).address, bytes(64))

    with pytest.raises(DwarfError) as exc:
        dwarf4.scalar("g_core", memory)               # составной тип — не скаляр
    assert "составной тип" in str(exc.value)

    with pytest.raises(DwarfError) as exc:
        dwarf4.scalar("g_core.нет_такого", memory)    # отказ со списком полей
    assert "нет поля" in str(exc.value)

    with pytest.raises(DwarfError):
        dwarf4.scalar("нет_такой_переменной", memory)

    with pytest.raises(DwarfError) as exc:
        dwarf4.scalar("g_core.f32 + 1", memory)       # арифметика не поддержана
    assert "лишние символы" in str(exc.value)

    with pytest.raises(DwarfError):
        dwarf4.scalar("g_core.arr[99]", memory)       # за границей массива


def test_firmware_globals_resolve_if_built_with_debug() -> None:
    """Реальная прошивка: типы из заголовков, вложенные поля, размеры."""
    info = DwarfInfo.try_load(FIRMWARE) if FIRMWARE.exists() else None
    if info is None:
        pytest.skip("build/firmware.elf без отладочной информации "
                    "(пересоберите: make clean && make)")

    var = info.var("g_motor_params")
    assert var.address is not None and var.address >= 0x20000000
    members = {m.name for m in (_struct(info, "g_motor_params").members or [])}
    assert {"Rs_mOhm", "Ls_uH", "pole_pairs"} <= members

    memory = ByteMemory()
    memory.write(var.address, bytes(1024))
    assert info.scalar("g_motor_params.Rs_mOhm", memory) == 0
    assert info.scalar("g_motor_params.pole_pairs", memory) == 0

    vfc = info.var("vfc")
    memory.write(vfc.address, bytes(256))
    assert info.scalar("vfc.f_e_hz", memory) == 0
