/* 
 * Linker script for STM32G474RE
 * 512KB Flash, 128KB RAM
 */

MEMORY
{
    /* 510K: последняя страница 2 КБ (0x0807F800, банк 2, стр. 127) зарезервирована
     * под запись калибровочных смещений АЦП (OEW_ADC_OFFSETS_FLASH). */
    FLASH (rx)  : ORIGIN = 0x08000000, LENGTH = 510K
    RAM   (rwx) : ORIGIN = 0x20000000, LENGTH = 128K
}

_estack = ORIGIN(RAM) + LENGTH(RAM);

/* Ревью BSP-05: резерв под стек (растёт вниз от _estack). ASSERT ниже
 * проверяет, что data/bss/heap не пересекаются с зарезервированным
 * стеком — иначе переполнение стека тихо портит глобальные переменные. */
_Min_Stack_Size = 0x1000;

SECTIONS
{
    .isr_vector :
    {
        . = ALIGN(4);
        KEEP(*(.isr_vector))
        . = ALIGN(4);
    } > FLASH

    .text :
    {
        . = ALIGN(4);
        *(.text)
        *(.text*)
        *(.glue_7)
        *(.glue_7t)
        *(.eh_frame)

        KEEP (*(.init))
        KEEP (*(.fini))

        . = ALIGN(4);
        _etext = .;
    } > FLASH

    .rodata :
    {
        . = ALIGN(4);
        *(.rodata)
        *(.rodata*)
        . = ALIGN(4);
    } > FLASH

    _sidata = LOADADDR(.data);

    .data :
    {
        . = ALIGN(4);
        _sdata = .;
        *(.data)
        *(.data*)
        . = ALIGN(4);
        _edata = .;
    } > RAM AT > FLASH

    .bss :
    {
        . = ALIGN(4);
        _sbss = .;
        __bss_start__ = _sbss;
        *(.bss)
        *(.bss*)
        *(COMMON)
        . = ALIGN(4);
        _ebss = .;
        __bss_end__ = _ebss;
    } > RAM

    /* Define end symbol for _sbrk syscall */
    . = ALIGN(4);
    _end = .;
    __end__ = .;
    end = .;

    /* Ревью BSP-05: границы heap (_sbrk) и ASSERT пересечения с резервом
     * стека. Фактический high-water mark стека — измерить на стенде. */
    . = ALIGN(8);
    __HeapBase = _end;
    __HeapLimit = ORIGIN(RAM) + LENGTH(RAM) - _Min_Stack_Size;
    ASSERT(__HeapLimit >= __HeapBase, "RAM overflow: data/bss/heap intersects stack")

    /* Ревью BSP-04: стандартные секции конструкторов — newlib
     * __libc_init_array (вызывается из startup) использует эти границы. */
    .preinit_array :
    {
        . = ALIGN(4);
        __preinit_array_start = .;
        KEEP (*(.preinit_array*))
        __preinit_array_end = .;
    } > FLASH
    .init_array :
    {
        . = ALIGN(4);
        __init_array_start = .;
        KEEP (*(SORT(.init_array.*)))
        KEEP (*(.init_array*))
        __init_array_end = .;
    } > FLASH
    .fini_array :
    {
        . = ALIGN(4);
        __fini_array_start = .;
        KEEP (*(SORT(.fini_array.*)))
        KEEP (*(.fini_array*))
        __fini_array_end = .;
    } > FLASH

    .ARM.attributes 0 : { *(.ARM.attributes) }
}
