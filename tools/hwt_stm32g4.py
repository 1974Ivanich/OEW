"""Адреса и биты STM32G474RE для сценариев HWT.

Значения НЕ берутся по памяти: они сверены с заголовками CMSIS в репозитории
(`Drivers/CMSIS/Device/ST/STM32G4xx/Include/stm32g474xx.h`,
`Drivers/CMSIS/Include/core_cm4.h`), которые соответствуют RM0440. В каждом
блоке указано, откуда именно взято значение.

Сценарии читают регистры по абсолютному адресу (`t.read_u32(TIM1_BDTR)`):
макросы вида `TIM1->BDTR` живут в препроцессоре и в отладочной информации
образа отсутствуют, поэтому на цели они не вычисляются.
"""

from __future__ import annotations

# ── память (linker.ld: FLASH 512K @0x08000000, RAM 128K @0x20000000) ──────
FLASH_BASE = 0x08000000
FLASH_SIZE = 512 * 1024
RAM_BASE = 0x20000000
RAM_SIZE = 128 * 1024

# ── периферия (stm32g474xx.h: PERIPH_BASE=0x40000000, APB2PERIPH_BASE=+0x10000)
TIM1_BASE = 0x40012C00          # TIM1_BASE = APB2PERIPH_BASE + 0x2C00
TIM8_BASE = 0x40013400          # TIM8_BASE = APB2PERIPH_BASE + 0x3400

# Смещения TIM_TypeDef (stm32g474xx.h, структура TIM_TypeDef)
TIM_CR1 = 0x00                  # __IO uint32_t CR1;  Address offset: 0x00
TIM_SR = 0x10                   # __IO uint32_t SR;   Address offset: 0x10
TIM_CNT = 0x24                  # __IO uint32_t CNT;  Address offset: 0x24
TIM_PSC = 0x28                  # __IO uint32_t PSC;  Address offset: 0x28
TIM_ARR = 0x2C                  # __IO uint32_t ARR;  Address offset: 0x2C
TIM_CCR1 = 0x34                 # __IO uint32_t CCR1; Address offset: 0x34
TIM_BDTR = 0x44                 # __IO uint32_t BDTR; Address offset: 0x44
TIM_AF1 = 0x60                  # __IO uint32_t AF1;  Address offset: 0x60
                                # (stm32g474xx.h:886, "alternate function option
                                #  register 1"). 0x20 — это CCER, не AF1.

TIM1_CR1, TIM1_SR, TIM1_CNT = TIM1_BASE + TIM_CR1, TIM1_BASE + TIM_SR, \
    TIM1_BASE + TIM_CNT
TIM1_PSC, TIM1_ARR, TIM1_CCR1 = TIM1_BASE + TIM_PSC, TIM1_BASE + TIM_ARR, \
    TIM1_BASE + TIM_CCR1
TIM1_BDTR = TIM1_BASE + TIM_BDTR
TIM8_CR1, TIM8_SR, TIM8_CNT = TIM8_BASE + TIM_CR1, TIM8_BASE + TIM_SR, \
    TIM8_BASE + TIM_CNT
TIM8_BDTR = TIM8_BASE + TIM_BDTR
TIM1_AF1 = TIM1_BASE + TIM_AF1
TIM8_AF1 = TIM8_BASE + TIM_AF1

# Биты (stm32g474xx.h: TIM_CR1_CEN_Msk = 0x1; TIM_SR_BIF_Pos = 7;
# TIM_SR_B2IF_Pos = 8; TIM_BDTR_OSSI_Pos = 10, OSSR = 11, BKE = 12,
# BKP = 13, AOE = 14, MOE = 15, BK2E = 24, BK2P = 25)
TIM_CR1_CEN = 0x00000001
TIM_SR_BIF = 0x00000080
TIM_SR_B2IF = 0x00000100
TIM_BDTR_OSSI = 0x00000400
TIM_BDTR_OSSR = 0x00000800
TIM_BDTR_BKE = 0x00001000
TIM_BDTR_BKP = 0x00002000
TIM_BDTR_AOE = 0x00004000
TIM_BDTR_MOE = 0x00008000
TIM_BDTR_BK2E = 0x01000000
TIM_BDTR_BK2P = 0x02000000
TIM_BDTR_BKF = 0x000F0000        # stm32g474xx.h:15481-15483 (BKF_Pos 16, Msk 0x000F0000)
# AF1 заголовок имён бит не экспортирует (src/pwm.c:39-41) — литералы по RM0440:
TIM_AF1_BKINE = 0x00000001       # AF1 бит 0
TIM_AF1_BKINP = 0x00000200       # AF1 бит 9

# Инвариант BDTR, который ставит PWM_Init (src/pwm.c:37 PWM_BDTR_REQUIRED /
# строка 37 включает BKF — фильтр BKIN в BDTR[19:16]; строка 38 —
# PWM_BDTR_FORBIDDEN). Сценарий только читает: сам модуль не меняется.
PWM_BDTR_REQUIRED = TIM_BDTR_BKE | TIM_BDTR_BKF | TIM_BDTR_OSSR | TIM_BDTR_OSSI
PWM_BDTR_FORBIDDEN = TIM_BDTR_BKP | TIM_BDTR_BK2E | TIM_BDTR_AOE
PWM_BREAK_STATUS_MASK = TIM_SR_BIF | TIM_SR_B2IF

# ── интерфейс ADC ↔ PWM (сценарий tests/target/hw_adc_pwm_config.py) ──────
# Только то, что читает этот сценарий. Источник — stm32g474xx.h (ST
# cmsis-device-g4): RCC_BASE = AHB1PERIPH_BASE + 0x1000; ADC1_BASE /
# ADC2_BASE / ADC12_COMMON_BASE = AHB2PERIPH_BASE + 0x08000000 / +0x08000100 /
# +0x08000300; смещения — из RCC_TypeDef, ADC_TypeDef, ADC_Common_TypeDef,
# TIM_TypeDef.
RCC_BASE = 0x40021000
RCC_CFGR = RCC_BASE + 0x08       # __IO uint32_t CFGR;    Address offset: 0x08
RCC_PLLCFGR = RCC_BASE + 0x0C    # __IO uint32_t PLLCFGR; Address offset: 0x0C
RCC_AHB1ENR = RCC_BASE + 0x48    # RCC_TypeDef.AHB1ENR, stm32g474xx.h offset 0x48
RCC_AHB1ENR_CORDICEN = 1 << 3    # RCC_AHB1ENR_CORDICEN_Pos = 3

# CORDIC_TypeDef and base from stm32g474xx.h:
# AHB1PERIPH_BASE=0x40020000, CORDIC_BASE=AHB1PERIPH_BASE+0x0C00;
# CSR/WDATA/RDATA offsets are 0x00/0x04/0x08.
CORDIC_BASE = 0x40020C00
CORDIC_CSR = CORDIC_BASE + 0x00
CORDIC_WDATA = CORDIC_BASE + 0x04
CORDIC_RDATA = CORDIC_BASE + 0x08

ADC1_BASE = 0x50000000
ADC2_BASE = 0x50000100
ADC12_COMMON_BASE = 0x50000300
ADC_SMPR1 = 0x14                 # __IO uint32_t SMPR1; Address offset: 0x14
ADC_SMPR2 = 0x18                 # __IO uint32_t SMPR2; Address offset: 0x18
ADC_JSQR = 0x4C                  # __IO uint32_t JSQR;  Address offset: 0x4C
ADC1_SMPR1, ADC1_SMPR2, ADC1_JSQR = (ADC1_BASE + ADC_SMPR1,
                                     ADC1_BASE + ADC_SMPR2, ADC1_BASE + ADC_JSQR)
ADC2_SMPR1, ADC2_SMPR2, ADC2_JSQR = (ADC2_BASE + ADC_SMPR1,
                                     ADC2_BASE + ADC_SMPR2, ADC2_BASE + ADC_JSQR)
ADC12_CCR = ADC12_COMMON_BASE + 0x08  # CCR: Address offset 0x300 + 0x08

TIM_CR2 = 0x04                   # __IO uint32_t CR2;  Address offset: 0x04
TIM_SMCR = 0x08                  # __IO uint32_t SMCR; Address offset: 0x08
TIM_RCR = 0x30                   # __IO uint32_t RCR;  Address offset: 0x30
TIM1_CR2, TIM1_RCR = TIM1_BASE + TIM_CR2, TIM1_BASE + TIM_RCR
TIM8_SMCR = TIM8_BASE + TIM_SMCR

# ── идентификация кристалла (stm32g474xx.h: DBGMCU_BASE=0xE0042000,
# FLASHSIZE_BASE=0x1FFF75E0) ───────────────────────────────────────────────
DBGMCU_IDCODE = 0xE0042000
FLASH_SIZE_REG = 0x1FFF75E0

# ── ядро (core_cm4.h: SCS_BASE=0xE000E000, SCB_BASE=SCS_BASE+0x0D00;
# CFSR offset 0x028, HFSR offset 0x02C) ───────────────────────────────────
SCB_CFSR = 0xE000ED28
SCB_HFSR = 0xE000ED2C

# ── ожидания гейта параметров двигателя ────────────────────────────────────
# Числа ниже — не измерения с платы, а то, что обязано быть на цели. Оба сверены
# с прошивкой; расхождение ловит pytest (tests/test_hwt_motor_param_gate.py).

# Шильдик ACIM: «6 полюсов» = 3 пары. То же число в прошивке:
# src/foc.c:217 FOC_DEFAULT_POLE_PAIRS, применяется в FOC_Init (src/foc.c:336).
FOC_POLE_PAIRS_NAMEPLATE = 3

# Порог «Tr измерена» — src/foc_slip_policy.h:8 FOC_SLIP_POLICY_MIN_TR_US,
# используется в FocSlipPolicy_IsMeasuredTr (src/foc_slip_policy.c:8-10) и решает,
# пойдёт ли Foc_Start() прямым encoder-стартом или через V/f (src/foc.c:640-647).
# Сравнение включительное: `tr_us >= FOC_SLIP_POLICY_MIN_TR_US`.
FOC_SLIP_POLICY_MIN_TR_US = 1000

# ── состояние энкодера: вторая половина критерия шага 4 ─────────────────────
# «Ошибок нет»: байт `static volatile uint8_t enc_error` (src/encoder.c:50)
# возвращает ENC_GetError() (src/encoder.c:226-228), его же читает Foc_Start
# вместе с Tr (src/foc.c:643) — прямой старт возможен только при
# `ENC_GetError() == 0`. Флаги ENC_ERR_TIMEOUT (0x01) и ENC_ERR_BAD_PERIOD
# (0x02) ненулевые (src/encoder.h:31-32), поэтому ноль и есть исправный
# канал. Имя символа сценарий держит литералом: метаданные контракта обязаны
# читаться без исполнения кода (DDTT-6.1-2), а их равенство этой прошивке
# проверяет tests/test_hwt_motor_param_gate.py.
ENC_ERROR_NONE = 0

# ── MotorParams (src/autotune.h:59-92): поля структур читаются по адресу ──
# DWARF в образе нет (hwt_elf читает только .symtab), а RSP-транспорт выражения
# не вычисляет — поэтому поле адресуется как «символ + смещение», и смещение
# обязано быть верным: иначе сценарий молча прочитает соседнее поле и вынесет
# вердикт по чужим данным. Смещения запинены контрактом сборки
# tests/autotune_params_layout_test.c (_Static_assert на offsetof), а их
# равенство этому модулю проверяет pytest.
AT_MOTOR_PARAM_OFFSETS = {
    "Rs_mOhm": 0,        # int32, первое поле структуры
    "Ls_uH": 4,          # int32, применённая Ls (зеркало motor_L_uH)
    "Rr_mOhm": 8,        # int32, параметр АД: вход формулы Lσ
    "Lm_uH": 12,         # int32, параметр АД: вход формулы Lσ
    "Tr_rotor_us": 16,   # int32, после Rs(0)/Ls(4)/Rr(8)/Lm(12)
    "pole_pairs": 28,    # uint8 (3 байта выравнивания до J_kg_m2_x1e6 @32)
    "measured_mask": 36,  # uint32 (биты AT_VALID_*), после J_kg_m2_x1e6 @32
}

# Биты маски measured_mask (src/autotune.h): чем сценарий отличает ЗАМЕР от
# ввода оператором. Литералы, а не импорт: метаданные контракта обязаны
# читаться без исполнения кода (DDTT-6.1-2), а их равенство прошивке проверяет
# tests/test_hwt_motor_param_gate.py.
AT_VALID_TR = 1 << 4         # Tr получен замером (rr/noload → irot)
AT_VALID_TR_MANUAL = 1 << 10  # Tr введён оператором через mp=
