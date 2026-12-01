"""Типизированный резолв символов цели по DWARF поверх RSP-транспорта.

Зачем: RSP умеет читать память по адресу, но не умеет `p foc.observer.emf_alpha`.
GDB на этом ПК собран без Python, поэтому разбор отладочной информации делается
на хосте: модуль читает `.debug_info`/`.debug_abbrev`/`.debug_str` из ELF и
разрешает путь `символ.поле[индекс]` в адрес + тип, а значение декодирует из
памяти цели.

Область поддержки (сознательно узкая, чтобы отказ был явным, а не тихим):

* DWARF 2/3/4 и 5 (для 5 — `strx*`/`addrx*` через `.debug_str_offsets`/
  `.debug_addr`); DWARF64 не поддержан;
* глобальные переменные и статические переменные с `DW_OP_addr` (в т.ч.
  `static` внутри функций);
* типы: base, typedef, const/volatile/restrict, pointer, struct, union, array,
  enum; битовые поля — только при наличии `DW_AT_bit_offset`/`DW_AT_bit_size`
  (DWARF4 gcc) или `DW_AT_data_bit_offset` (DWARF5);
* НЕ поддержано (и обязано отказать, а не угадать): локальные переменные без
  адреса (`DW_OP_fbreg` — нужен кадр стека), составное размещение
  (`DW_OP_piece`), арифметика в выражении, приведение типов, разыменование
  произвольного адреса.

Адреса символов — только из DWARF `DW_OP_addr`, а не из таблицы символов:
у `static`/`const` символов таблица может не содержать нужного имени или
содержать несколько экземпляров с одним именем.
"""

from __future__ import annotations

import dataclasses
import struct
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:  # и как пакет (tools.*), и как отдельный модуль — без двойных копий
    from .hwt_elf import ElfImage, ElfError
except ImportError:  # pragma: no cover
    from hwt_elf import ElfImage, ElfError  # type: ignore[no-redef]


class DwarfError(RuntimeError):
    """Отладочная информация не читается или выражение не поддержано.

    Это отказ API цели, а не «нет данных»: вызывающий обязан отличить его от
    нулевого значения (DDTT-6.2-2, ERROR ≠ PASS).
    """


# ── константы DWARF ───────────────────────────────────────────────────────
DW_TAG_array_type = 0x01
DW_TAG_class_type = 0x02
DW_TAG_enumeration_type = 0x04
DW_TAG_subroutine_type = 0x15
DW_TAG_member = 0x0D
DW_TAG_pointer_type = 0x0F
DW_TAG_compile_unit = 0x11
DW_TAG_structure_type = 0x13
DW_TAG_typedef = 0x16
DW_TAG_union_type = 0x17
DW_TAG_subrange_type = 0x21
DW_TAG_base_type = 0x24
DW_TAG_const_type = 0x26
DW_TAG_enumerator = 0x28
DW_TAG_variable = 0x34
DW_TAG_volatile_type = 0x35
DW_TAG_restrict_type = 0x37
DW_TAG_unspecified_type = 0x3B
DW_TAG_rvalue_reference_type = 0x42
DW_TAG_reference_type = 0x10

DW_AT_location = 0x02
DW_AT_name = 0x03
DW_AT_const_value = 0x1C
DW_AT_abstract_origin = 0x31
DW_AT_byte_size = 0x0B
DW_AT_bit_offset = 0x0C
DW_AT_bit_size = 0x0D
DW_AT_upper_bound = 0x2F
DW_AT_count = 0x37
DW_AT_data_member_location = 0x38
DW_AT_declaration = 0x3C
DW_AT_encoding = 0x3E
DW_AT_specification = 0x47
DW_AT_type = 0x49
DW_AT_data_bit_offset = 0x6B
DW_AT_str_offsets_base = 0x72
DW_AT_addr_base = 0x73

DW_ATE_address = 0x01
DW_ATE_boolean = 0x02
DW_ATE_float = 0x04
DW_ATE_signed = 0x05
DW_ATE_signed_char = 0x06
DW_ATE_unsigned = 0x07
DW_ATE_unsigned_char = 0x08
DW_ATE_signed_fixed = 0x0D
DW_ATE_unsigned_fixed = 0x0E
DW_ATE_UTF = 0x10

DW_OP_addr = 0x03
DW_OP_plus_uconst = 0x23
DW_OP_addrx = 0xA1
DW_OP_fbreg = 0x91
DW_OP_piece = 0x93
DW_OP_bit_piece = 0x95

_FORM_ADDR = 0x01
_FORM_BLOCK2 = 0x03
_FORM_BLOCK4 = 0x04
_FORM_DATA2 = 0x05
_FORM_DATA4 = 0x06
_FORM_DATA8 = 0x07
_FORM_STRING = 0x08
_FORM_BLOCK = 0x09
_FORM_BLOCK1 = 0x0A
_FORM_DATA1 = 0x0B
_FORM_FLAG = 0x0C
_FORM_SDATA = 0x0D
_FORM_STRP = 0x0E
_FORM_UDATA = 0x0F
_FORM_REF_ADDR = 0x10
_FORM_REF1 = 0x11
_FORM_REF2 = 0x12
_FORM_REF4 = 0x13
_FORM_REF8 = 0x14
_FORM_REF_UDATA = 0x15
_FORM_INDIRECT = 0x16
_FORM_SEC_OFFSET = 0x17
_FORM_EXPRLOC = 0x18
_FORM_FLAG_PRESENT = 0x19
_FORM_STRX = 0x1A
_FORM_ADDRX = 0x1B
_FORM_DATA16 = 0x1E
_FORM_LINE_STRP = 0x1F
_FORM_STRX1 = 0x25
_FORM_STRX2 = 0x26
_FORM_STRX3 = 0x27
_FORM_STRX4 = 0x28
_FORM_ADDRX1 = 0x29
_FORM_ADDRX2 = 0x2A
_FORM_ADDRX3 = 0x2B
_FORM_ADDRX4 = 0x2C

_KEEP_TAGS = {
    DW_TAG_array_type, DW_TAG_class_type, DW_TAG_enumeration_type,
    DW_TAG_member, DW_TAG_pointer_type, DW_TAG_structure_type, DW_TAG_typedef,
    DW_TAG_union_type, DW_TAG_subrange_type, DW_TAG_base_type,
    DW_TAG_const_type, DW_TAG_enumerator, DW_TAG_variable, DW_TAG_volatile_type,
    DW_TAG_restrict_type, DW_TAG_unspecified_type, DW_TAG_reference_type,
    DW_TAG_rvalue_reference_type, DW_TAG_subroutine_type,
}

_TYPE_TAGS = {
    DW_TAG_array_type, DW_TAG_class_type, DW_TAG_enumeration_type,
    DW_TAG_pointer_type, DW_TAG_structure_type, DW_TAG_typedef,
    DW_TAG_union_type, DW_TAG_base_type, DW_TAG_const_type,
    DW_TAG_volatile_type, DW_TAG_restrict_type, DW_TAG_unspecified_type,
    DW_TAG_reference_type, DW_TAG_rvalue_reference_type, DW_TAG_subroutine_type,
}

_QUALIFIER_TAGS = {DW_TAG_typedef, DW_TAG_const_type, DW_TAG_volatile_type,
                   DW_TAG_restrict_type}

_TAG_NAMES = {
    DW_TAG_array_type: "array", DW_TAG_class_type: "class",
    DW_TAG_enumeration_type: "enum", DW_TAG_subroutine_type: "func",
    DW_TAG_member: "member", DW_TAG_pointer_type: "pointer",
    DW_TAG_structure_type: "struct", DW_TAG_typedef: "typedef",
    DW_TAG_union_type: "union", DW_TAG_subrange_type: "subrange",
    DW_TAG_base_type: "base", DW_TAG_const_type: "const",
    DW_TAG_enumerator: "enumerator", DW_TAG_variable: "variable",
    DW_TAG_volatile_type: "volatile", DW_TAG_restrict_type: "restrict",
    DW_TAG_unspecified_type: "void", DW_TAG_reference_type: "reference",
    DW_TAG_rvalue_reference_type: "rvalue_reference",
}


# ── модель данных ─────────────────────────────────────────────────────────
@dataclasses.dataclass(frozen=True)
class Ref:
    """Ссылка на DIE: offset уже приведён к абсолютному."""

    offset: int


@dataclasses.dataclass
class _Die:
    offset: int
    tag: int
    attrs: Dict[int, Any]
    children: List["_Die"] = dataclasses.field(default_factory=list)

    @property
    def name(self) -> str:
        value = self.attrs.get(DW_AT_name)
        return value if isinstance(value, str) else ""


@dataclasses.dataclass
class Member:
    name: str
    type_ref: Optional[Ref]
    offset: int                       # байт от начала структуры
    bit_size: Optional[int] = None
    bit_offset: Optional[int] = None  # DWARF4: от MSB единицы хранения
    data_bit_offset: Optional[int] = None  # DWARF5: от начала структуры
    unit_byte_size: Optional[int] = None


@dataclasses.dataclass
class Var:
    name: str
    type_ref: Optional[Ref]
    address: Optional[int]      # None — адреса нет (кадр стека / оптимизировано)
    const_value: Optional[int]  # переменная-константа без памяти
    reason: str = ""            # почему адреса нет


@dataclasses.dataclass
class Value:
    """Значение, прочитанное из цели (или константа из DWARF)."""

    type_name: str
    address: Optional[int]
    size: int
    value: Any                       # int/float для скаляров
    fields: Optional[Mapping[str, "Value"]] = None
    items: Optional[Sequence["Value"]] = None  # массив
    pointer_target: Optional["TypeDesc"] = None  # для разыменования

    def as_int(self) -> int:
        if not isinstance(self.value, int):
            raise DwarfError(f"значение типа {self.type_name} не целое")
        return self.value

    def flat(self) -> Any:
        """Плоское представление: скаляр, список/словарь вложенных значений."""
        if self.items is not None:
            return [v.flat() for v in self.items]
        if self.fields is not None:
            return {k: v.flat() for k, v in self.fields.items()}
        return self.value

    def __int__(self) -> int:
        return self.as_int()

    def __float__(self) -> float:
        return float(self.value)

    def __repr__(self) -> str:
        if self.items is not None:
            return f"<{self.type_name}[{len(self.items)}]>"
        if self.fields is not None:
            return f"<{self.type_name} {{{', '.join(self.fields)}}}>"
        return f"<{self.type_name} {self.value!r}>"


class Memory:
    """Что-то, умеющее читать память цели: RspClient/RspBackend/словарь байт."""

    def read_memory(self, addr: int, size: int) -> bytes:  # pragma: no cover
        raise NotImplementedError


class ByteMemory(Memory):
    """Память из словаря «адрес → байт»: для тестов без железа."""

    def __init__(self, data: Optional[Dict[int, int]] = None):
        self.data: Dict[int, int] = dict(data or {})

    def write(self, addr: int, raw: bytes) -> None:
        for i, byte in enumerate(raw):
            self.data[addr + i] = byte

    def read_memory(self, addr: int, size: int) -> bytes:
        try:
            return bytes(self.data[addr + i] for i in range(size))
        except KeyError as exc:
            raise DwarfError(f"память цели не содержит адрес {exc.args[0]:#x}") from exc


# ── разбор ────────────────────────────────────────────────────────────────
class _Cursor:
    """Чтение из секции с явными проверками границ."""

    __slots__ = ("data", "pos", "limit", "what")

    def __init__(self, data: bytes, pos: int = 0, limit: Optional[int] = None,
                 what: str = "секция"):
        self.data = data
        self.pos = pos
        self.limit = len(data) if limit is None else min(limit, len(data))
        self.what = what

    def take(self, size: int) -> bytes:
        if size < 0 or self.pos + size > self.limit:
            raise DwarfError(f"{self.what}: чтение {size} байт за пределом "
                             f"(pos={self.pos:#x}, limit={self.limit:#x})")
        chunk = self.data[self.pos:self.pos + size]
        self.pos += size
        return chunk

    def u8(self) -> int:
        return self.take(1)[0]

    def u16(self) -> int:
        return struct.unpack("<H", self.take(2))[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def u64(self) -> int:
        return struct.unpack("<Q", self.take(8))[0]

    def uint(self, size: int) -> int:
        return int.from_bytes(self.take(size), "little")

    def uleb(self) -> int:
        result = 0
        shift = 0
        while True:
            byte = self.u8()
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7
            if shift > 70:
                raise DwarfError(f"{self.what}: слишком длинный ULEB128")

    def sleb(self) -> int:
        result = 0
        shift = 0
        while True:
            byte = self.u8()
            result |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                if byte & 0x40:
                    result -= 1 << shift
                return result
            if shift > 70:
                raise DwarfError(f"{self.what}: слишком длинный SLEB128")


@dataclasses.dataclass
class _Abbrev:
    tag: int
    has_children: bool
    attrs: List[Tuple[int, int, Optional[int]]]  # (attr, form, implicit_const)


class DwarfInfo:
    """Отладочная информация ELF: типы, глобальные переменные, декодирование."""

    def __init__(self, source: "ElfImage | str | Path"):
        self.elf = source if isinstance(source, ElfImage) else ElfImage(source)
        self.path = self.elf.path
        self._sections: Dict[str, bytes] = {}
        for name in (".debug_info", ".debug_abbrev", ".debug_str",
                     ".debug_str_offsets", ".debug_addr"):
            self._sections[name] = self._read_section(name)
        self.has_debug = bool(self._sections[".debug_info"])
        self.version: Optional[int] = None
        self.address_size = 4
        self._dies: Dict[int, _Die] = {}
        self._vars: Dict[str, List[Var]] = {}
        self._var_dies: Dict[int, str] = {}
        self._var_attr: Dict[int, Dict[int, Any]] = {}
        self._pending_vars: List[Tuple["_Die", "_CuContext"]] = []
        self._type_cache: Dict[int, "TypeDesc"] = {}
        if self.has_debug:
            self._parse()

    # ── публичный API ─────────────────────────────────────────────────────
    @classmethod
    def try_load(cls, source: "ElfImage | str | Path") -> Optional["DwarfInfo"]:
        """Загрузить отладочную информацию, если она есть; иначе None."""
        try:
            info = cls(source)
        except (DwarfError, ElfError, OSError, struct.error, IndexError):
            # Битый или неполный .debug_* не должен валить весь HWT-прогон:
            # без DWARF транспорт работает как раньше, но evaluate честно
            # откажет (см. RspBackend.evaluate).
            return None
        return info if info.has_debug else None

    def symbols(self) -> List[str]:
        return sorted(self._vars)

    def var(self, name: str) -> Var:
        found = self._vars.get(name)
        if not found:
            raise DwarfError(f"в DWARF нет переменной {name!r} "
                             f"(всего переменных: {len(self._vars)})")
        addresses = {v.address for v in found if v.address is not None}
        if len(found) > 1 and len(addresses) > 1:
            where = ", ".join(f"{v.name}@{v.address:#x}" for v in found
                              if v.address is not None)
            raise DwarfError(f"несколько переменных {name!r} с разными "
                             f"адресами ({where}) — уточните выражение")
        return found[0]

    def resolve(self, expr: str, memory: Memory) -> Value:
        """Разобрать `имя.поле[2].поле` и прочитать значение из памяти."""
        return self._resolve_steps(_parse_path(expr), memory, expr)

    def _resolve_steps(self, steps: List[Tuple[str, Any]], memory: Memory,
                       expr: str) -> Value:
        if not steps or steps[0][0] != "sym":
            raise DwarfError(f"{expr!r}: выражение должно начинаться с имени")
        var = self.var(steps[0][1])
        tdesc = self._type_of(var.type_ref)
        if var.const_value is not None and var.address is None:
            value = _const_value(tdesc, var.const_value, var.name)
        elif var.address is None:
            raise DwarfError(f"{var.name!r}: адрес недоступен "
                             f"({var.reason or 'нет DW_AT_location'})")
        else:
            value = _decode(memory, var.address, tdesc, self)
        for step in steps[1:]:
            value = self._apply(value, step, expr, memory)
        return value

    def scalar(self, expr: str, memory: Memory) -> Any:
        """Скалярное значение выражения (int/float) — для API цели."""
        value = self.resolve(expr, memory)
        if value.items is not None or value.fields is not None:
            raise DwarfError(f"{expr!r} — составной тип {value.type_name}; "
                             "укажите поле (например, a.b)")
        return value.value

    # ── внутреннее: секции и разбор ───────────────────────────────────────
    def _read_section(self, name: str) -> bytes:
        for sec in self.elf.sections:
            if sec.name == name and sec.size:
                return self.elf.section_bytes(sec)
        return b""

    def _parse(self) -> None:
        info = self._sections[".debug_info"]
        cursor = _Cursor(info, 0, what=".debug_info")
        while cursor.pos < len(info):
            cu_start = cursor.pos
            length = cursor.u32()
            if length == 0:
                continue                     # padding
            if length == 0xFFFFFFFF:
                raise DwarfError("ELF собран с DWARF64 — не поддержано; "
                                 "пересоберите с -gdwarf-4")
            cu_end = cursor.pos + length
            version = cursor.u16()
            if self.version is None:
                self.version = version
            if version not in (2, 3, 4, 5):
                raise DwarfError(f"DWARF версии {version} не поддержан "
                                 "(поддержаны 2–5)")
            str_offsets_base = 8      # DWARF5: заголовок .debug_str_offsets
            addr_base = 8             # DWARF5: заголовок .debug_addr
            if version >= 5:
                unit_type = cursor.u8()
                self.address_size = cursor.u8()
                abbrev_off = cursor.u32()
                if unit_type in (0x02, 0x06):      # type/split_type
                    cursor.u64()
                    cursor.u32()
                elif unit_type in (0x04, 0x05):    # skeleton/split_compile
                    cursor.u64()
                if unit_type in (0x03, 0x04, 0x05, 0x06):
                    cursor.pos = cu_end            # неполные/скелетные CU
                    continue
            else:
                abbrev_off = cursor.u32()
                self.address_size = cursor.u8()
            cu = _CuContext(cursor=cursor, end=cu_end, version=version,
                            abbrev_off=abbrev_off, str_offsets_base=str_offsets_base,
                            addr_base=addr_base, cu_start=cu_start,
                            address_size=self.address_size)
            self._parse_dies(cu)
            cursor.pos = cu_end
        self._finalize_vars()

    def _parse_dies(self, cu: "_CuContext") -> None:
        abbrevs = self._abbrevs(cu.abbrev_off)
        cursor = cu.cursor
        stack: List[_Die] = []

        def next_abbrev() -> Optional[_Abbrev]:
            code = cursor.uleb()
            if code == 0:
                return None
            try:
                return abbrevs[code]
            except KeyError as exc:
                raise DwarfError(f"abbrev {code} не найдена "
                                 f"(offset {cu.abbrev_off:#x})") from exc

        while cursor.pos < cu.end:
            die_offset = cursor.pos
            abbr = next_abbrev()
            if abbr is None:
                if stack:
                    stack.pop()
                    continue
                break
            attrs: Dict[int, Any] = {}
            for at, form, implicit in abbr.attrs:
                attrs[at] = self._read_form(cu, cursor, form, implicit)
            # DWARF5: базы строк/адресов задаются в корневом DIE
            if DW_AT_str_offsets_base in attrs:
                cu.str_offsets_base = int(attrs[DW_AT_str_offsets_base])
            if DW_AT_addr_base in attrs:
                cu.addr_base = int(attrs[DW_AT_addr_base])
            die = _Die(offset=die_offset, tag=abbr.tag, attrs=attrs)
            if abbr.tag in _KEEP_TAGS:
                if stack:
                    stack[-1].children.append(die)
                if abbr.tag == DW_TAG_variable:
                    self._collect_var(die, cu)
                elif abbr.tag in _TYPE_TAGS:
                    self._dies[die_offset] = die
            if abbr.has_children:
                stack.append(die)
        # Внутри CU базы уже прочитаны; ссылки разрешаются при обращении.

    def _abbrevs(self, offset: int) -> Dict[int, _Abbrev]:
        cached = getattr(self, "_abbrev_cache", None)
        if cached is None:
            cached = self._abbrev_cache = {}
        if offset in cached:
            return cached[offset]
        cursor = _Cursor(self._sections[".debug_abbrev"], offset,
                         what=".debug_abbrev")
        table: Dict[int, _Abbrev] = {}
        while True:
            code = cursor.uleb()
            if code == 0:
                break
            tag = cursor.uleb()
            has_children = cursor.u8() != 0
            attrs: List[Tuple[int, int, Optional[int]]] = []
            while True:
                at = cursor.uleb()
                form = cursor.uleb()
                if at == 0 and form == 0:
                    break
                implicit = cursor.sleb() if form == 0x21 else None
                attrs.append((at, form, implicit))
            table[code] = _Abbrev(tag=tag, has_children=has_children, attrs=attrs)
        cached[offset] = table
        return table

    def _read_form(self, cu: "_CuContext", cursor: _Cursor, form: int,
                   implicit: Optional[int]) -> Any:
        if form == _FORM_INDIRECT:
            return self._read_form(cu, cursor, cursor.uleb(), None)
        if form == _FORM_ADDR:
            return cursor.uint(cu.address_size)
        if form in (_FORM_DATA1, _FORM_FLAG):
            return cursor.u8()
        if form == _FORM_DATA2:
            return cursor.u16()
        if form == _FORM_DATA4:
            return cursor.u32()
        if form == _FORM_DATA8:
            return cursor.u64()
        if form == _FORM_DATA16:
            return cursor.take(16)
        if form == _FORM_SDATA:
            return cursor.sleb()
        if form in (_FORM_UDATA, _FORM_STRX, _FORM_ADDRX):
            value = cursor.uleb()
            if form == _FORM_STRX:
                return self._strx(cu, value)
            if form == _FORM_ADDRX:
                return self._addrx(cu, value)
            return value
        if form in (_FORM_STRX1, _FORM_STRX2, _FORM_STRX3, _FORM_STRX4):
            size = {_FORM_STRX1: 1, _FORM_STRX2: 2, _FORM_STRX3: 3,
                    _FORM_STRX4: 4}[form]
            return self._strx(cu, cursor.uint(size))
        if form in (_FORM_ADDRX1, _FORM_ADDRX2, _FORM_ADDRX3, _FORM_ADDRX4):
            size = {_FORM_ADDRX1: 1, _FORM_ADDRX2: 2, _FORM_ADDRX3: 3,
                    _FORM_ADDRX4: 4}[form]
            return self._addrx(cu, cursor.uint(size))
        if form == _FORM_STRING:
            end = cursor.data.find(b"\x00", cursor.pos)
            if end < 0:
                raise DwarfError(".debug_info: строка без нуля")
            raw = cursor.data[cursor.pos:end]
            cursor.pos = end + 1
            return raw.decode("utf-8", "replace")
        if form in (_FORM_STRP, _FORM_LINE_STRP):
            table = (self._sections[".debug_str"] if form == _FORM_STRP
                     else self._sections[".debug_str"])
            return _cstr(table, cursor.u32())
        if form in (_FORM_REF1, _FORM_REF2, _FORM_REF4, _FORM_REF8,
                    _FORM_REF_UDATA):
            size = {_FORM_REF1: 1, _FORM_REF2: 2, _FORM_REF4: 4,
                    _FORM_REF8: 8}.get(form)
            ref = cursor.uint(size) if size else cursor.uleb()
            return Ref(cu.cu_start + ref)
        if form == _FORM_REF_ADDR:
            return Ref(cursor.uint(cu.address_size))
        if form == _FORM_SEC_OFFSET:
            return cursor.u32()
        if form == _FORM_FLAG_PRESENT:
            return True
        if form == _FORM_EXPRLOC:
            return cursor.take(cursor.uleb())
        if form in (_FORM_BLOCK, _FORM_BLOCK1, _FORM_BLOCK2, _FORM_BLOCK4):
            size = {_FORM_BLOCK1: 1, _FORM_BLOCK2: 2, _FORM_BLOCK4: 4}.get(form)
            length = cursor.uint(size) if size else cursor.uleb()
            return cursor.take(length)
        if form == 0x21:                      # DW_FORM_implicit_const
            return implicit
        raise DwarfError(f"форма DWARF {form:#x} не поддержана")

    def _strx(self, cu: "_CuContext", index: int) -> str:
        table = self._sections[".debug_str_offsets"]
        if not table:
            raise DwarfError(".debug_str_offsets отсутствует (DWARF5)")
        pos = cu.str_offsets_base + index * 4
        if pos + 4 > len(table):
            raise DwarfError(f".debug_str_offsets: индекс {index} за пределом")
        return _cstr(self._sections[".debug_str"],
                     struct.unpack_from("<I", table, pos)[0])

    def _addrx(self, cu: "_CuContext", index: int) -> int:
        table = self._sections[".debug_addr"]
        if not table:
            raise DwarfError(".debug_addr отсутствует (DWARF5)")
        size = cu.address_size
        pos = cu.addr_base + index * size
        if pos + size > len(table):
            raise DwarfError(f".debug_addr: индекс {index} за пределом")
        return int.from_bytes(table[pos:pos + size], "little")

    def _collect_var(self, die: _Die, cu: "_CuContext") -> None:
        """Первый проход: запомнить атрибуты любого DW_TAG_variable.

        Определение переменной в отдельной CU часто не несёт имени/типа —
        они берутся через DW_AT_specification из DIE-объявления. Поэтому
        объявления индексируются, а разбор откладывается до конца.
        """
        self._var_attr[die.offset] = die.attrs
        self._pending_vars.append((die, cu))

    def _finalize_vars(self) -> None:
        """Второй проход: имена/типы через specification, адреса, регистрация."""
        for die, cu in self._pending_vars:
            attrs = self._resolved_attrs(die.attrs)
            name = attrs.get(DW_AT_name)
            if not isinstance(name, str) or not name:
                continue
            if die.attrs.get(DW_AT_declaration):
                continue                    # объявление: адреса не имеет
            loc = die.attrs.get(DW_AT_location)
            address: Optional[int] = None
            reason = ""
            if isinstance(loc, (bytes, bytearray)):
                address, reason = _location_address(bytes(loc), cu, self)
            elif loc is None:
                reason = "нет DW_AT_location (оптимизировано?)"
            else:
                reason = f"размещение формы {type(loc).__name__} не поддержано"
            const = die.attrs.get(DW_AT_const_value)
            self._var_dies[die.offset] = name
            self._vars.setdefault(name, []).append(Var(
                name=name, type_ref=_ref(attrs.get(DW_AT_type)),
                address=address,
                const_value=const if isinstance(const, int) else None,
                reason=reason))

    def _resolved_attrs(self, attrs: Dict[int, Any]) -> Dict[int, Any]:
        """Дополнить атрибуты недостающими name/type из specification/origin."""
        merged = dict(attrs)
        seen = set()
        while DW_AT_name not in merged or DW_AT_type not in merged:
            ref = merged.get(DW_AT_specification) or merged.get(DW_AT_abstract_origin)
            if not isinstance(ref, Ref) or ref.offset in seen:
                break
            seen.add(ref.offset)
            parent = self._var_attr.get(ref.offset)
            if not parent:
                break
            for key in (DW_AT_name, DW_AT_type, DW_AT_byte_size, DW_AT_encoding):
                if key not in merged and key in parent:
                    merged[key] = parent[key]
        return merged

    # ── типы и декодирование ──────────────────────────────────────────────
    def die(self, ref: Optional[Ref]) -> Optional[_Die]:
        if ref is None:
            return None
        die = self._dies.get(ref.offset)
        if die is None:
            raise DwarfError(f"тип по ссылке {ref.offset:#x} не найден")
        return die

    def _type_of(self, ref: Optional[Ref]) -> "TypeDesc":
        die = self.die(ref)
        if die is None:
            return TypeDesc(kind="void", name="void", byte_size=None, die=None)
        cached = self._type_cache.get(die.offset)
        if cached is not None:
            return cached
        tdesc = self._build_type(die)
        self._type_cache[die.offset] = tdesc
        return tdesc

    def _build_type(self, die: _Die) -> "TypeDesc":
        tag = die.tag
        byte_size = _int_attr(die, DW_AT_byte_size)
        ref = _ref(die.attrs.get(DW_AT_type))
        if tag in _QUALIFIER_TAGS:
            inner = self._type_of(ref)
            name = die.name or inner.name
            if tag == DW_TAG_typedef and die.name:
                return TypeDesc(kind="typedef", name=die.name,
                                byte_size=inner.byte_size, target=inner, die=die)
            # const/volatile/restrict: тип тот же, но состав (поля, размеры
            # массива, перечислители) надо унаследовать — иначе `const struct`
            # декодировался бы как пустая структура.
            return TypeDesc(kind=inner.kind, name=name,
                            byte_size=byte_size or inner.byte_size,
                            encoding=inner.encoding, target=inner,
                            members=inner.members, counts=inner.counts,
                            enumerators=inner.enumerators, die=die)
        if tag == DW_TAG_base_type:
            return TypeDesc(kind="base", name=die.name or "?",
                            byte_size=byte_size, encoding=_int_attr(die, DW_AT_encoding),
                            die=die)
        if tag in (DW_TAG_pointer_type, DW_TAG_reference_type,
                   DW_TAG_rvalue_reference_type):
            inner = self._type_of(ref) if ref else None
            return TypeDesc(kind="pointer", name=f"{inner.name if inner else 'void'} *",
                            byte_size=byte_size or self.address_size,
                            target=inner, die=die)
        if tag == DW_TAG_unspecified_type:
            return TypeDesc(kind="void", name=die.name or "void",
                            byte_size=None, die=die)
        if tag == DW_TAG_structure_type or tag == DW_TAG_class_type \
                or tag == DW_TAG_union_type:
            kind = "union" if tag == DW_TAG_union_type else "struct"
            members = []
            for child in die.children:
                if child.tag != DW_TAG_member:
                    continue
                offset, _ok = _member_offset(child)
                # DWARF5 для битовых полей не пишет data_member_location:
                # позиция берётся из DW_AT_data_bit_offset, поэтому offset=0
                # здесь не ошибка — битовое поле декодируется отдельной ветвью.
                members.append(Member(
                    name=child.name,
                    type_ref=_ref(child.attrs.get(DW_AT_type)),
                    offset=offset,
                    bit_size=_int_attr(child, DW_AT_bit_size),
                    bit_offset=_int_attr(child, DW_AT_bit_offset),
                    data_bit_offset=_int_attr(child, DW_AT_data_bit_offset),
                    unit_byte_size=_int_attr(child, DW_AT_byte_size)))
            return TypeDesc(kind=kind, name=die.name or f"<anonymous {kind}>",
                            byte_size=byte_size, members=members, die=die)
        if tag == DW_TAG_enumeration_type:
            enumerators: Dict[str, int] = {}
            for child in die.children:
                if child.tag == DW_TAG_enumerator:
                    value = child.attrs.get(DW_AT_const_value)
                    if isinstance(value, int):
                        enumerators[child.name] = value
            return TypeDesc(kind="enum", name=die.name or "<enum>",
                            byte_size=byte_size or 4,
                            encoding=_int_attr(die, DW_AT_encoding),
                            enumerators=enumerators, target=self._type_of(ref)
                            if ref else None, die=die)
        if tag == DW_TAG_array_type:
            counts: List[Optional[int]] = []
            for child in die.children:
                if child.tag != DW_TAG_subrange_type:
                    continue
                count = _int_attr(child, DW_AT_count)
                upper = _int_attr(child, DW_AT_upper_bound)
                if count is not None:
                    counts.append(count)
                elif upper is not None:
                    counts.append(upper + 1)
                else:
                    counts.append(None)
            inner = self._type_of(ref)
            total = inner.byte_size
            if total is not None and all(c is not None for c in counts):
                for c in counts:
                    total *= int(c)
            return TypeDesc(kind="array", name=f"{inner.name}[{']['.join(str(c) for c in counts)}]"
                            if counts else f"{inner.name}[]",
                            byte_size=total, target=inner, counts=counts, die=die)
        if tag == DW_TAG_subroutine_type:
            return TypeDesc(kind="func", name="function", byte_size=None, die=die)
        return TypeDesc(kind="unknown", name=_TAG_NAMES.get(tag, f"tag{tag:#x}"),
                        byte_size=byte_size, die=die)

    def _apply(self, value: Value, step: Tuple[str, Any], expr: str,
               memory: Memory) -> Value:
        kind = step[0]
        if kind == "deref":
            if value.pointer_target is None:
                raise DwarfError(f"{expr!r}: разыменование неприменимо к "
                                 f"{value.type_name}")
            if not value.value:
                raise DwarfError(f"{expr!r}: нулевой указатель")
            return _decode(memory, int(value.value), value.pointer_target, self)
        if kind == "index":
            if value.items is None:
                raise DwarfError(f"{expr!r}: индексирование неприменимо к "
                                 f"{value.type_name}")
            index = int(step[1])
            if index < 0 or index >= len(value.items):
                raise DwarfError(f"{expr!r}: индекс {index} вне [0:{len(value.items)})")
            return value.items[index]
        if kind == "attr":
            if value.fields is None:
                raise DwarfError(f"{expr!r}: поле {step[1]!r} у скаляра "
                                 f"{value.type_name}")
            if step[1] not in value.fields:
                keys = ", ".join(value.fields) or "—"
                raise DwarfError(f"{expr!r}: у {value.type_name} нет поля "
                                 f"{step[1]!r} (есть: {keys})")
            return value.fields[step[1]]
        raise DwarfError(f"{expr!r}: шаг {kind!r} не поддержан")


@dataclasses.dataclass
class TypeDesc:
    kind: str
    name: str
    byte_size: Optional[int]
    encoding: Optional[int] = None
    target: Optional["TypeDesc"] = None
    members: Optional[List[Member]] = None
    enumerators: Optional[Dict[str, int]] = None
    counts: Optional[List[Optional[int]]] = None
    die: Optional[_Die] = None


@dataclasses.dataclass
class _CuContext:
    cursor: _Cursor
    end: int
    version: int
    abbrev_off: int
    str_offsets_base: int
    addr_base: int
    cu_start: int
    address_size: int = 4


# ── служебные функции ─────────────────────────────────────────────────────
def _cstr(table: bytes, offset: int) -> str:
    if offset >= len(table):
        return ""
    end = table.find(b"\x00", offset)
    if end < 0:
        end = len(table)
    return table[offset:end].decode("utf-8", "replace")


def _ref(value: Any) -> Optional[Ref]:
    return value if isinstance(value, Ref) else None


def _int_attr(die: _Die, attr: int) -> Optional[int]:
    value = die.attrs.get(attr)
    return value if isinstance(value, int) else None


def _member_offset(die: _Die) -> Tuple[int, bool]:
    """Байтовое смещение поля: константа или DW_OP_plus_uconst."""
    value = die.attrs.get(DW_AT_data_member_location)
    if isinstance(value, int):
        return value, True
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if raw[:1] == bytes([DW_OP_plus_uconst]):
            cursor = _Cursor(raw, 1, what="data_member_location")
            return cursor.uleb(), True
        return 0, False
    return 0, False


def _location_address(raw: bytes, cu: _CuContext,
                      info: DwarfInfo) -> Tuple[Optional[int], str]:
    """Адрес из DWARF-выражения; поддерживаются DW_OP_addr/plus_uconst/addrx."""
    cursor = _Cursor(raw, 0, what="DW_AT_location")
    address: Optional[int] = None
    while cursor.pos < len(raw):
        op = cursor.u8()
        if op == DW_OP_addr:
            address = cursor.uint(cu.address_size)
            continue
        if op == DW_OP_addrx:
            address = info._addrx(cu, cursor.uleb())
            continue
        if op == DW_OP_plus_uconst:
            add = cursor.uleb()
            if address is None:
                return None, "DW_OP_plus_uconst без базового адреса"
            address += add
            continue
        if op in (DW_OP_piece, DW_OP_bit_piece):
            return None, "составное размещение (DW_OP_piece) не поддержано"
        if op == DW_OP_fbreg:
            return None, "переменная в кадре функции (DW_OP_fbreg): " \
                         "стек не читается по RSP"
        return None, f"операция DW_OP {op:#x} в размещении не поддержана"
    return address, "" if address is not None else "пустое выражение размещения"


def _decode(memory: Memory, address: int, tdesc: TypeDesc,
            info: DwarfInfo) -> Value:
    kind = tdesc.kind
    if kind == "typedef":
        inner = _decode(memory, address, tdesc.target or tdesc, info)
        return Value(type_name=tdesc.name, address=address,
                     size=inner.size, value=inner.value,
                     fields=inner.fields, items=inner.items,
                     pointer_target=inner.pointer_target)
    if kind == "base":
        size = tdesc.byte_size or 4
        raw = memory.read_memory(address, size)
        return Value(type_name=tdesc.name, address=address, size=size,
                     value=_decode_scalar(raw, tdesc.encoding))
    if kind == "enum":
        size = tdesc.byte_size or 4
        raw = memory.read_memory(address, size)
        encoding = tdesc.encoding or DW_ATE_signed
        number = _decode_scalar(raw, encoding)
        value = Value(type_name=tdesc.name, address=address, size=size,
                      value=number)
        return value
    if kind == "pointer":
        size = tdesc.byte_size or info.address_size
        raw = memory.read_memory(address, size)
        target = tdesc.target.name if tdesc.target else "void"
        return Value(type_name=f"{target} *", address=address, size=size,
                     value=int.from_bytes(raw, "little"),
                     pointer_target=tdesc.target)
    if kind == "void":
        raise DwarfError("тип void не имеет значения в памяти")
    if kind == "array":
        counts = tdesc.counts or [None]
        return _decode_array(memory, address, tdesc, counts, info)
    if kind in ("struct", "union"):
        fields: Dict[str, Value] = {}
        for member in tdesc.members or []:
            mtdesc = info._type_of(member.type_ref)
            base = address + (0 if kind == "union" else member.offset)
            if member.bit_size is not None:
                fields[member.name] = _decode_bitfield(memory, address, member,
                                                       mtdesc)
                continue
            try:
                fields[member.name] = _decode(memory, base, mtdesc, info)
            except DwarfError as exc:
                # Недоступное поле не превращается в None: отказ с контекстом,
                # иначе сценарий проверит «ноль» вместо ошибки чтения.
                raise DwarfError(f"{tdesc.name}.{member.name} "
                                 f"(@0x{base:08x}): {exc}") from exc
        return Value(type_name=tdesc.name, address=address,
                     size=tdesc.byte_size or 0, value=None, fields=fields)
    raise DwarfError(f"декодирование типа {tdesc.name!r} ({kind}) не поддержано")


def _decode_array(memory: Memory, address: int, tdesc: TypeDesc,
                  counts: List[Optional[int]], info: DwarfInfo) -> Value:
    count = counts[0]
    inner = tdesc.target
    if inner is None:
        raise DwarfError("массив без типа элемента")
    if count is None:
        raise DwarfError(f"размер массива {tdesc.name!r} не задан в DWARF")
    stride = inner.byte_size or 0
    if counts[1:]:
        rest = TypeDesc(kind="array", name=f"{inner.name}[]",
                        byte_size=inner.byte_size, target=inner,
                        counts=counts[1:])
        items = [_decode(memory, address + i * stride, rest, info)
                 for i in range(count)]
    else:
        items = [_decode(memory, address + i * stride, inner, info)
                 for i in range(count)]
    return Value(type_name=tdesc.name, address=address,
                 size=tdesc.byte_size or (stride * count), value=None,
                 items=items)


def _decode_bitfield(memory: Memory, address: int, member: Member,
                     tdesc: TypeDesc) -> Value:
    """Извлечь поле по абсолютной позиции бита от начала структуры.

    Единый путь для DWARF4 и DWARF5: положение поля не зависит от того, как
    компилятор его записал (bit_offset от старшего бита единицы или
    data_bit_offset от начала структуры).
    """
    size = member.bit_size or 0
    absolute = bit_field_absolute(member)
    start_byte = absolute // 8
    lsb = absolute % 8
    need = max(1, min(4, (lsb + size + 7) // 8))
    raw = memory.read_memory(address + start_byte, need)
    bits = int.from_bytes(raw, "little")
    mask = (1 << size) - 1 if size else 0
    value = (bits >> lsb) & mask
    if tdesc.encoding in (DW_ATE_signed, DW_ATE_signed_char) and size and \
            value & (1 << (size - 1)):
        value -= 1 << size
    return Value(type_name=f"{tdesc.name}:{size} бит", address=address,
                 size=0, value=value)


def bit_field_absolute(member: Member) -> int:
    """Абсолютная позиция младшего бита поля от начала структуры (в битах).

    DWARF5 даёт DW_AT_data_bit_offset напрямую. DWARF4 (и старше) даёт
    DW_AT_bit_offset — число бит от СТАРШЕГО бита единицы хранения до старшего
    бита поля; для little-endian отсюда lsb = unit_bits - bit_offset - bit_size
    относительно начала единицы (data_member_location). Обе ветки обязаны
    давать одно и то же для одного компилятора — это проверяет тест
    test_bitfields_v4_matches_v5.
    """
    size = member.bit_size or 0
    if member.data_bit_offset is not None:
        return member.data_bit_offset
    if member.bit_offset is None:
        raise DwarfError(f"битовое поле {member.name!r}: нет смещения в DWARF")
    unit = member.unit_byte_size or 4
    return member.offset * 8 + unit * 8 - member.bit_offset - size


def _decode_scalar(raw: bytes, encoding: Optional[int]) -> Any:
    if encoding == DW_ATE_float:
        if len(raw) == 4:
            return struct.unpack("<f", raw)[0]
        if len(raw) == 8:
            return struct.unpack("<d", raw)[0]
        raise DwarfError(f"float размером {len(raw)} не поддержан")
    if encoding in (DW_ATE_signed, DW_ATE_signed_char, DW_ATE_signed_fixed):
        return int.from_bytes(raw, "little", signed=True)
    return int.from_bytes(raw, "little", signed=False)


def _const_value(tdesc: TypeDesc, raw: int, name: str) -> Value:
    kind = tdesc.kind
    if kind == "enum":
        size = tdesc.byte_size or 4
    elif kind in ("base", "typedef"):
        size = tdesc.byte_size or 4
    else:
        size = 4
    return Value(type_name=tdesc.name if name is None else name,
                 address=None, size=size, value=raw)


# ── разбор пути выражения ─────────────────────────────────────────────────
def _parse_path(expr: str) -> List[Tuple[str, Any]]:
    """`a.b[2]->c`, `(*p).x` → шаги для разрешения по DWARF.

    Поддержаны: имя, `.поле`, `->поле`, `[индекс]`, префиксное `*`,
    скобки для группировки. Арифметика и приведение типов — отказ.
    """
    parser = _PathParser(expr)
    steps = parser.expr()
    parser.skip_ws()
    if parser.pos != len(parser.text):
        raise DwarfError(f"{expr!r}: лишние символы с позиции {parser.pos} "
                         "(поддержаны a.b, a->b, a[i], (*p).b)")
    if not any(step[0] == "sym" for step in steps):
        raise DwarfError(f"{expr!r}: в выражении нет имени символа")
    return steps


class _PathParser:
    def __init__(self, text: str):
        self.text = text
        self.pos = 0

    def skip_ws(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos].isspace():
            self.pos += 1

    def _peek(self) -> str:
        return self.text[self.pos] if self.pos < len(self.text) else ""

    def expr(self) -> List[Tuple[str, Any]]:
        """unary := '*' unary | primary postfix* — как в C.

        `*p.x` — это *(p.x): deref ставится ПОСЛЕ шагов операнда.
        `(*p.x).y` — скобки ограничивают операнд, затем применяется `.y`.
        """
        self.skip_ws()
        if not self._peek():
            raise DwarfError(f"пустое выражение: {self.text!r}")
        if self._peek() == "*":
            self.pos += 1
            return self.expr() + [("deref", None)]
        if self._peek() == "(":
            self.pos += 1
            steps = self.expr()
            self.skip_ws()
            if self._peek() != ")":
                raise DwarfError(f"{self.text!r}: нет закрывающей ')'")
            self.pos += 1
        else:
            steps = [("sym", self.ident())]
        return steps + self.postfix()

    def postfix(self) -> List[Tuple[str, Any]]:
        steps: List[Tuple[str, Any]] = []
        while True:
            self.skip_ws()
            if self.text.startswith("->", self.pos):
                self.pos += 2
                steps.append(("deref", None))
                steps.append(("attr", self.ident()))
                continue
            if self._peek() == ".":
                self.pos += 1
                steps.append(("attr", self.ident()))
                continue
            if self._peek() == "[":
                end = self.text.find("]", self.pos)
                if end < 0:
                    raise DwarfError(f"{self.text!r}: нет закрывающей ']'")
                inner = self.text[self.pos + 1:end].strip()
                try:
                    index = int(inner, 0)
                except ValueError as exc:
                    raise DwarfError(f"{self.text!r}: индекс {inner!r} не "
                                     "целое число") from exc
                steps.append(("index", index))
                self.pos = end + 1
                continue
            return steps

    def ident(self) -> str:
        start = self.pos
        while self.pos < len(self.text) and (
                self.text[self.pos].isalnum() or self.text[self.pos] in "_$"):
            self.pos += 1
        if self.pos == start:
            ch = self._peek() or "конец выражения"
            raise DwarfError(f"{self.text!r}: ожидался идентификатор в позиции "
                             f"{start}, получено {ch!r}")
        return self.text[start:self.pos]
