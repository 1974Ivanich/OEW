# Makefile for STM32G474RE OEW Motor FOC
TOOLCHAIN = arm-none-eabi-
CC = $(TOOLCHAIN)gcc
AS = $(TOOLCHAIN)gcc -x assembler-with-cpp
OBJCOPY = $(TOOLCHAIN)objcopy
SIZE = $(TOOLCHAIN)size

CMSIS_DIR = Drivers/CMSIS
CMSIS_DEVICE_DIR = $(CMSIS_DIR)/Device/ST/STM32G4xx
CMSIS_CORE_DIR = $(CMSIS_DIR)/Include

# STM32CubeCLT: берём самую свежую установленную версию (1.22.0, 1.23.0, ...),
# чтобы обновление CLT не требовало правки Makefile. Переопределение:
#   make CUBECLT_DIR=C:/ST/STM32CubeCLT_1.22.0
CUBECLT_ROOT ?= C:/ST
# sort лексикографический: версии CLT нумеруются 1.1x/1.2x (двузначный минор),
# поэтому порядок строк совпадает с числовым. При 1.9.0/1.10.0-подобном миноре —
# указать CUBECLT_DIR явно.
CUBECLT_DIR := $(lastword $(sort $(wildcard $(CUBECLT_ROOT)/STM32CubeCLT_*)))
ifeq ($(CUBECLT_DIR),)
CUBECLT_DIR := $(CUBECLT_ROOT)/STM32CubeCLT_1.22.0
endif
TOOLCHAIN_PATH = $(CUBECLT_DIR)/GNU-tools-for-STM32/bin
MAKE_PATH = $(CUBECLT_DIR)/Make/bin
export PATH := $(TOOLCHAIN_PATH);$(MAKE_PATH);$(PATH)

TARGET = firmware
BUILD_DIR = build

# Source files
SRC_DIR = src
C_SOURCES = \
main.c \
system_stm32g4xx.c \
$(SRC_DIR)/pwm.c \
$(SRC_DIR)/adc.c \
$(SRC_DIR)/uart.c \
$(SRC_DIR)/cordic_math.c \
$(SRC_DIR)/foc.c \
$(SRC_DIR)/observer.c \
$(SRC_DIR)/pll.c \
$(SRC_DIR)/flux_weakening.c \
$(SRC_DIR)/voltage_manager.c \
$(SRC_DIR)/vf_start.c \
$(SRC_DIR)/protect.c \
$(SRC_DIR)/autotune.c \
$(SRC_DIR)/autotune_math.c \
$(SRC_DIR)/rl_ident.c \
$(SRC_DIR)/ei_diag.c \
$(SRC_DIR)/run_monitor.c \
$(SRC_DIR)/encoder.c \
$(SRC_DIR)/vf_control.c \
$(SRC_DIR)/bldc_6step.c \
$(SRC_DIR)/swo.c \
$(SRC_DIR)/control_isr.c \
$(SRC_DIR)/current_reconstruct.c \
$(SRC_DIR)/current_map_selector.c \
$(SRC_DIR)/map_builder.c \
$(SRC_DIR)/map_measurement_reference.c \
$(SRC_DIR)/map_candidate.c \
$(SRC_DIR)/map_commissioning.c \
$(SRC_DIR)/map_capture.c \
$(SRC_DIR)/map_capture_port.c \
$(SRC_DIR)/map_capture_profiles.c \
$(SRC_DIR)/break_diagnostics.c \
$(SRC_DIR)/adc_dispatch.c \
$(SRC_DIR)/cli.c \
$(SRC_DIR)/foc_handoff_gate.c \
$(SRC_DIR)/foc_run_policy.c \
$(SRC_DIR)/foc_slip_policy.c \
$(SRC_DIR)/pwm_board_pins.c \
$(SRC_DIR)/map_artifact_decoder.c

ASM_SOURCES = startup_stm32g474xx.s

# Includes
INCLUDES = \
-I. \
-I$(SRC_DIR) \
-I$(CMSIS_DEVICE_DIR)/Include \
-I$(CMSIS_CORE_DIR)

CPU_FLAGS = -mcpu=cortex-m4 -mthumb -mfpu=fpv4-sp-d16 -mfloat-abi=hard
OPT = -Os
CFLAGS = $(CPU_FLAGS) $(OPT) $(INCLUDES) -Wall -Wextra -Wno-unused-parameter
CFLAGS += -DSTM32G474xx
CFLAGS += -ffunction-sections -fdata-sections -std=c99
CFLAGS += -Werror=misleading-indentation -Werror=implicit-function-declaration
CFLAGS += -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u
# Отладочная информация для tools/hwt_dwarf.py (типизированный резолв символов
# поверх RSP: `tools/dbg.py eval "g_motor_params.Rs_mOhm"`). В .bin не попадает —
# debug-секции не ALLOC, образ прошивки не меняется. Версия DWARF закреплена:
# парсер поддержан для 2–5, но 4 — то, на чём он проверен (тесты tests/test_hwt_dwarf.py).
CFLAGS += -g -gdwarf-4
# Стенд OEW (ПК-3): направление счёта энкодера инвертировано — сборка энкодера
# даёт обратный счёт, из-за чего критерий 4 перехода V/f→RUN в foc.c не
# выполнялся. Обоснование и физика — в src/encoder.c (ENC_INVERT_DIR).
CFLAGS += -DENC_INVERT_DIR=1
EXTRA_CFLAGS ?=
CFLAGS += $(EXTRA_CFLAGS)
LDFLAGS = $(CPU_FLAGS) -Tlinker.ld -Wl,-Map=$(BUILD_DIR)/$(TARGET).map
LDFLAGS += -Wl,--gc-sections -Wl,--start-group -lc -lm -Wl,--end-group
LDFLAGS += -specs=nano.specs -specs=nosys.specs -u _printf_float

C_OBJECTS = $(addprefix $(BUILD_DIR)/, $(C_SOURCES:.c=.o))
ASM_OBJECTS = $(addprefix $(BUILD_DIR)/, $(ASM_SOURCES:.s=.o))
OBJECTS = $(C_OBJECTS) $(ASM_OBJECTS)

VPATH = $(SRC_DIR)

# Пересборка при смене флагов. make не отслеживает EXTRA_CFLAGS: смена флагов
# без clean оставляла старые объекты, и на стенд уходил образ с прежними
# значениями (напр. PROTECT_I_MAX_MA=12000 вместо 8000). Штамп перезаписывается
# только если содержимое флагов изменилось, иначе лишней пересборки не будет.
FLAGS_STAMP := $(BUILD_DIR)/.flags
# Без этого первым правилом становится $(OBJECTS) и make собирает один .o
.DEFAULT_GOAL := all
$(shell mkdir -p $(BUILD_DIR) && printf '%s\n' '$(CFLAGS)' | cmp -s - $(FLAGS_STAMP) 2>/dev/null || printf '%s\n' '$(CFLAGS)' > $(FLAGS_STAMP))
$(OBJECTS): $(FLAGS_STAMP)

all: $(BUILD_DIR)/$(TARGET).elf $(BUILD_DIR)/$(TARGET).bin
	@echo "Build complete!"
	$(SIZE) $(BUILD_DIR)/$(TARGET).elf

$(BUILD_DIR)/$(TARGET).elf: $(OBJECTS) linker.ld
	@mkdir -p $(BUILD_DIR)
	$(CC) $(OBJECTS) $(LDFLAGS) -o $@

$(BUILD_DIR)/%.o: %.c
	@mkdir -p $(dir $@)
	$(CC) $(CFLAGS) -c $< -o $@

$(BUILD_DIR)/%.o: %.s
	@mkdir -p $(BUILD_DIR)
	$(AS) $(ASFLAGS) -c $< -o $@

$(BUILD_DIR)/$(TARGET).bin: $(BUILD_DIR)/$(TARGET).elf
	$(OBJCOPY) -O binary $< $@

clean:
	rm -rf $(BUILD_DIR)

flash: flash-openocd

# ── Прошивка и отладка через OpenOCD + ST-Link ─────────────────────────────
# Требуется openocd в PATH. Портативная установка — ../toolchain/env.sh
# (toolchain/openocd/...). Конфиг — openocd.cfg в корне (interface/stlink.cfg
# + target/stm32g4x.cfg, transport swd, DAP-стек; hla_swd не используется).
OPENOCD ?= openocd
FLASH_BASE = 0x08000000

# Прошивка: записать build/firmware.bin во Flash, проверить, сбросить, выйти.
flash-openocd: $(BUILD_DIR)/$(TARGET).bin
	$(OPENOCD) -c "program $(BUILD_DIR)/$(TARGET).bin verify $(FLASH_BASE) exit"

# То же из ELF (addr снимается с секций; отдельный .bin не нужен).
flash-openocd-elf: $(BUILD_DIR)/$(TARGET).elf
	$(OPENOCD) -c "program $(BUILD_DIR)/$(TARGET).elf verify exit"

# Сервер для отладки: OpenOCD слушает GDB RSP (localhost:$(OEW_GDB_PORT))
# и telnet (4444). Оставляет OpenOCD работать; останавливать вручную
# (Ctrl+C или telnet localhost 4444 → shutdown).
OEW_GDB_PORT ?= 3333
openocd-server: $(BUILD_DIR)/$(TARGET).elf
	$(OPENOCD) -c "gdb_port $(OEW_GDB_PORT)" -f openocd.cfg

# Отладка в GDB: поднимает сервер и открывает arm-none-eabi-gdb с .gdbinit
# (load, break main, continue). G — отсоединиться и дать цели работать,
# q — выйти (цель продолжает работать). Другой адрес: OEW_GDB_TARGET=host:port
# Отладка в GDB: поднимает OpenOCD в фоне и открывает arm-none-eabi-gdb
# с .gdbinit (load, break main, continue). G — отсоединиться и дать цели
# работать, q — выйти (цель продолжает работать). Другой адрес:
# OEW_GDB_TARGET=host:port. По выходе OpenOCD останавливается.
OEW_GDB_TARGET ?= localhost:$(OEW_GDB_PORT)
debug: $(BUILD_DIR)/$(TARGET).elf
	$(OPENOCD) -c "gdb_port $(OEW_GDB_PORT)" -f openocd.cfg & srv=$$!; \
	sleep 2; \
	arm-none-eabi-gdb -q -ex "target remote $(OEW_GDB_TARGET)" -x .gdbinit $(BUILD_DIR)/$(TARGET).elf; \
	rc=$$?; kill $$srv 2>/dev/null; exit $$rc

# Прошивка через STM32CubeProgrammer CLI (альтернатива, если установлен).
flash-cubeprog: $(BUILD_DIR)/$(TARGET).bin
	STM32_Programmer_CLI.exe -c port=SWD mode=UR -w $(BUILD_DIR)/$(TARGET).bin $(FLASH_BASE) -v -rst

# --- Статический анализ и покрытие (ВНЕ make test) ---
lint:
	$(CPPCHECK) $(CPPCHECK_FLAGS) $(CPPCHECK_INC) $(C_SOURCES)
	@echo "lint: OK (cppcheck $(shell $(CPPCHECK) --version 2>/dev/null))"

# Пересобирает hosted-тесты с --coverage, прогоняет и строит отчёт по src/.
cov:
	$(MAKE) -B test-hosted HOSTED_GCC="$(HOSTED_GCC) --coverage"
	@mkdir -p $(COV_DIR)
	$(PYTHON) -m gcovr --root . --filter "src/" --exclude "tests/" \
	    --merge-mode-functions=merge-use-line-min \
	    --html-details $(COV_DIR)/index.html --txt $(COV_DIR)/summary.txt

# --- Санитайзеры (ВНЕ make test) ---
# ASan требует рантайм libasan, которого в WinLibs-MinGW нет; тогда цель
# пересобирает hosted с UBSan в режиме ловушки (-fsanitize-undefined-trap-on-error):
# рантайм не нужен, любое срабатывание — падение процесса и красный прогон.
# Где libasan есть (раннер CI, Linux) — ASan добавляется автоматически.
# Проверка поддержки — фактом (путь к libasan.a), а не версией компилятора.
SAN_ASAN_LIB := $(shell $(HOSTED_GCC) -print-file-name=libasan.a 2>/dev/null)
SAN_HAS_ASAN := $(shell [ -f "$(SAN_ASAN_LIB)" ] && echo 1 || echo 0)
SAN_MODE := $(if $(filter 1,$(SAN_HAS_ASAN)),ASan+UBSan,только UBSan (ловушка: libasan нет))
SAN_FLAGS = -fsanitize=undefined -fno-sanitize-recover=all -fno-omit-frame-pointer -g
ifeq ($(SAN_HAS_ASAN),1)
SAN_FLAGS += -fsanitize=address
else
SAN_FLAGS += -fsanitize-undefined-trap-on-error
endif

sanitize:
	@echo "sanitize: режим $(SAN_MODE), компилятор $(HOSTED_GCC)"
	$(MAKE) -B test-hosted HOSTED_GCC="$(HOSTED_GCC) $(SAN_FLAGS)"
	@echo "sanitize: OK — hosted-проверки прошли без срабатывания санитайзера"

# ── HWT: проверки прошивки на цели через отладчик (DDTT) ──────────────────
# Сценарии в tests/target/*.py останавливают цель в точке, читают состояние
# по отладочной информации образа и дают вердикт PASS/FAIL/ERROR + отчёт
# build/hwt/<run>/result.json + junit.xml. Прошивка не записывается.
# Коды: 0 = PASS, 1 = FAIL (несовпадение), 2 = ERROR (окружение/цель/данные).
hwt-list:
	$(PYTHON) tools/hwt.py list

hwt-preflight:
	$(PYTHON) tools/hwt.py preflight

hwt-doctor:
	$(PYTHON) tools/hwt.py doctor

hwt-run:
	$(PYTHON) tools/hwt.py run

# Прогон конвейера без железа. Это НЕ проверка на цели: отчёт помечен
# simulated=true, а вердикт говорит лишь о работоспособности конвейера.
hwt-sim:
	$(PYTHON) tools/hwt.py run --sim

test-hwt:
	@echo "--- HWT: сценарии + конвейер (без железа) ---"
	@$(PYTHON) tools/hwt.py preflight
	@$(PYTHON) tools/hwt.py run --sim >/dev/null
	@echo "--- HWT: сверка ловит устаревшую прошивку ---"
	@$(PYTHON) tools/hwt.py run --sim --sim-corrupt .text >/dev/null 2>&1; \
	rc=$$?; if [ $$rc -ne 1 ]; then echo "ОЖИДАЛСЯ FAIL(1), получено $$rc" >&2; exit 1; fi
	@echo "--- HWT: незакрытая точка = ERROR, не PASS ---"
	@$(PYTHON) tools/hwt.py run --sim --sim-hang UART_ReadLine --case HW_ALIVE >/dev/null 2>&1; \
	rc=$$?; if [ $$rc -ne 2 ]; then echo "ОЖИДАЛСЯ ERROR(2), получено $$rc" >&2; exit 1; fi
	@echo "--- HWT: реестр отказов и весь путь на стенде против мока RSP (без платы) ---"
	@$(PYTHON) -m pytest tests/test_hwt_rsp.py tests/test_hwt_on_target.py tests/test_hwt_waivers.py -q
	@echo "--- HWT OK (без железа; на стенде: make hwt-run) ---"

# ── Backup перед экспериментом: дамп Flash + Intel HEX + SHA-256 ──────────
# Читает то, что реально лежит в МК (не то, что на диске). Только чтение.
backup:
	$(PYTHON) tools/hwt_backup.py

backup-verify:
	$(PYTHON) tools/hwt_backup.py --verify $(FILE)

.PHONY: all clean flash test test-hosted test-qemu test-py py-test lint cov sanitize pwm_hs1_default_deny pwm_break_contract \
        hwt-list hwt-preflight hwt-doctor hwt-run hwt-sim test-hwt backup backup-verify \
        flash-openocd flash-openocd-elf openocd-server debug flash-cubeprog \
        flash-openocd flash-openocd-elf openocd-server debug flash-cubeprog

# ── Тесты FOC/Vf математики (hosted + QEMU, без железа) ────────────────────
HOSTED_GCC = gcc
ARM_GCC = arm-none-eabi-gcc
QEMU ?= qemu-system-arm
# Отсутствие qemu-system-arm — не расхождение результата, а невыполнимая
# проверка, поэтому она сообщается как ПРОПУСК(0), а не как FAIL(1): иначе
# `make test` падает на инфраструктуре и маскирует результат остальных групп.
# Где прогон обязателен (CI), задайте QEMU_REQUIRED=1 — тогда отсутствие
# инструмента даёт ОШИБКУ(2), то есть ERROR, а не PASS (конвенция 0/1/2).
# Проверка непустоты обязательна: при пустом QEMU `command -v` без аргумента
# завершается успехом, и гейт молча пропускал бы ровно тот случай, ради
# которого он написан (CI: QEMU=$(command -v qemu-system-arm) ничего не нашёл).
QEMU_REQUIRED ?= 0
QEMU_FOUND := $(shell test -n "$(firstword $(QEMU))" && command -v $(firstword $(QEMU)) >/dev/null 2>&1 && echo 1 || echo 0)
MOCK_INC = -I tests/mocks

# --- Статический анализ (цель lint) ---
CPPCHECK ?= cppcheck
# Подавления — только ложные срабатывания (CMSIS и структура-источник); новая находка валит цель.
CPPCHECK_FLAGS = --std=c99 -D__GNUC__ --enable=warning,performance,portability \
                 --inline-suppr --suppress=missingIncludeSystem \
                 --suppress=syntaxError:main.c \
                 --suppress=comparePointers:Drivers/CMSIS/Include/cmsis_gcc.h \
                 --suppress=uninitvar:src/adc.c \
                 --suppress=uninitvar:src/autotune_math.c \
                 --error-exitcode=1 --quiet
CPPCHECK_INC = -DSTM32G474xx -I. -I$(SRC_DIR) -I$(CMSIS_DEVICE_DIR)/Include -I$(CMSIS_CORE_DIR)

# --- Покрытие hosted-тестов (цель cov) ---
# Требует gcovr в том же Python: py -3 -m pip install gcovr
COV_DIR = build/cov
TEST_COMMON = tests/mocks/mock_cordic.c tests/mocks/foc_stubs.c src/foc.c src/foc_handoff_gate.c src/foc_run_policy.c src/foc_slip_policy.c src/current_reconstruct.c src/current_map_selector.c

test: test-hosted test-qemu test-py test-hwt spec-check
	@echo "=== TESTS OK ==="

# Контракт ↔ тест и целостность дельта-спек (tools/ddtt_coverage.py).
# Непокрытый номер DDTT из кода без вайвера — отказ 2, а не предупреждение.
spec-check:
	@$(PYTHON) tools/ddtt_coverage.py || exit 2

.PHONY: spec-check

test-hosted: tests/map_wire_protocol_test.exe

test-hosted: tests/autotune_params_layout_test.exe tests/autotune_math_test.exe tests/rl_ident_test.exe tests/ei_diag_test.exe tests/run_monitor_test.exe tests/vf_start_test.exe tests/observer_pll_fw_test.exe tests/uart_test.exe tests/telemetry_budget_test.exe tests/encoder_test.exe tests/cli_test.exe tests/foc_test_hosted.exe tests/vf_test_hosted.exe tests/cordic_mod_test.exe tests/vm_test_hosted.exe tests/control_isr_test.exe tests/foc_handoff_gate_test.exe tests/foc_run_policy_test.exe tests/foc_slip_policy_test.exe tests/adc_frame_host_test.exe tests/adc_sample_time_test.exe tests/adc_vbus_scale_test.exe tests/adc_ci_window_test.exe tests/current_reconstruct_test.exe tests/pwm_hs1_test.exe tests/pwm_sd_monitor_test.exe tests/bench_aperture_test.exe tests/pwm_align_test.exe tests/pwm_break_init_test.exe tests/foc_start_gate_test.exe tests/protect_frame_host_test.exe tests/current_map_selector_test.exe tests/map_capture_test.exe tests/map_capture_port_test.exe tests/m_opt_0_nohv_test.exe tests/map_capture_board_profile_test.exe tests/break_diagnostics_test.exe tests/sd_interlock_test.exe tests/sd_latch_test.exe tests/sd_no_self_rearm_test.exe tests/map_builder_test.exe tests/map_measurement_accumulator_test.exe tests/map_solver_certifier_test.exe tests/adc_isr_flow_test.exe tests/map_candidate_commissioning_test.exe tests/map_artifact_decode_test.exe tests/map_artifact_golden_test.exe tests/adc_regular_injected_guard_test.exe tests/adc_sequence_monotonic_test.exe tests/adc_wait_timeout_test.exe tests/bldc_6step_test.exe

	@echo "--- Auto-Tune math (hosted) ---"; ./tests/autotune_math_test.exe
	@echo "--- RL ident (hosted) ---"; ./tests/rl_ident_test.exe
	@echo "--- Edge Impulse diag bridge (hosted) ---"; ./tests/ei_diag_test.exe
	@echo "--- Run monitor (hosted) ---"; ./tests/run_monitor_test.exe
	@echo "--- MotorParams layout contract (hosted) ---"; ./tests/autotune_params_layout_test.exe
	@echo "--- V/f start (hosted) ---"; ./tests/vf_start_test.exe
	@echo "--- Observer/PLL/FW (hosted) ---"; ./tests/observer_pll_fw_test.exe
	@echo "--- UART (hosted) ---"; ./tests/uart_test.exe
	@echo "--- Telemetry budget (hosted) ---"; ./tests/telemetry_budget_test.exe
	@echo "--- Encoder (hosted) ---"; ./tests/encoder_test.exe
	@echo "--- CLI (hosted) ---"; ./tests/cli_test.exe
	@echo "--- FOC math (hosted) ---"; ./tests/foc_test_hosted.exe
	@echo "--- V/f control (hosted) ---"; ./tests/vf_test_hosted.exe
	@echo "--- CORDIC Modulus (hosted) ---"; ./tests/cordic_mod_test.exe
	@echo "--- Voltage Manager (hosted) ---"; ./tests/vm_test_hosted.exe
	@echo "--- ADC ISR decisions (hosted) ---"; ./tests/control_isr_test.exe
	@echo "--- FOC handoff gate (hosted) ---"; ./tests/foc_handoff_gate_test.exe
	@echo "--- ADC frame dual (hosted) ---"; ./tests/adc_frame_host_test.exe
	@echo "--- ADC sample time (hosted) ---"; ./tests/adc_sample_time_test.exe
	@echo "--- VBUS scale (hosted) ---"; ./tests/adc_vbus_scale_test.exe
	@echo "--- CI window (hosted) ---"; ./tests/adc_ci_window_test.exe
	@echo "--- Current reconstruct (hosted) ---"; ./tests/current_reconstruct_test.exe
	@echo "--- PWM HS-1 replacement (hosted) ---"; ./tests/pwm_hs1_test.exe
	@echo "--- PWM SD monitor-only (hosted) ---"; ./tests/pwm_sd_monitor_test.exe
	@echo "--- PWM no-output bench aperture (hosted) ---"; ./tests/bench_aperture_test.exe
	@echo "--- PWM align-check aperture (hosted) ---"; ./tests/pwm_align_test.exe
	@echo "--- PWM break init regression (hosted) ---"; ./tests/pwm_break_init_test.exe
	@echo "--- FOC start fail-closed / success gates (hosted) ---"; ./tests/foc_start_gate_test.exe
	@echo "--- PWM HS-1 default-deny compile ---"; $(MAKE) -s pwm_hs1_default_deny

	@echo "--- Frame-aware protection (hosted) ---"; ./tests/protect_frame_host_test.exe
	@echo "--- Measured map selector (hosted) ---"; ./tests/current_map_selector_test.exe
	@echo "--- Map capture service path (hosted) ---"; ./tests/map_capture_test.exe
	@echo "--- Map capture port boundary (hosted) ---"; ./tests/map_capture_port_test.exe
	@echo "--- M-OPT-0 no-HV fail-closed logic (hosted) ---"; ./tests/m_opt_0_nohv_test.exe
	@echo "--- Map capture board profile (hosted) ---"; ./tests/map_capture_board_profile_test.exe
	@echo "--- First-break diagnostics (hosted) ---"; ./tests/break_diagnostics_test.exe
	@echo "--- SD direct interlock (hosted) ---"; ./tests/sd_interlock_test.exe
	@echo "--- SD direct latch/clear (hosted) ---"; ./tests/sd_latch_test.exe
	@echo "--- SD direct no-self-rearm (hosted) ---"; ./tests/sd_no_self_rearm_test.exe
	@echo "--- Map builder (hosted) ---"; ./tests/map_builder_test.exe
	@echo "--- Map measurement accumulator (hosted) ---"; ./tests/map_measurement_accumulator_test.exe
	@echo "--- Map solver/certifier (hosted) ---"; ./tests/map_solver_certifier_test.exe
	@echo "--- ADC production dispatch (hosted) ---"; ./tests/adc_isr_flow_test.exe
	@echo "--- Map candidate/commissioning (hosted) ---"; ./tests/map_candidate_commissioning_test.exe
	@echo "--- Map artifact decode/admission (hosted) ---"; ./tests/map_artifact_decode_test.exe
	@echo "--- Map artifact golden 20261014_pc3 (hosted) ---"; ./tests/map_artifact_golden_test.exe
	@echo "--- ADC regular/injected guard (hosted) ---"; ./tests/adc_regular_injected_guard_test.exe
	@echo "--- ADC sequence monotonic (hosted) ---"; ./tests/adc_sequence_monotonic_test.exe
	@echo "--- ADC ожидания: таймаут, а не «успех» (hosted) ---"; ./tests/adc_wait_timeout_test.exe
	@echo "--- MapWire protocol (hosted) ---"; ./tests/map_wire_protocol_test.exe
	@echo "--- BLDC 6-step (hosted) ---"; ./tests/bldc_6step_test.exe

# test-py: python3 может быть Windows App-Execution-Alias (Microsoft Store),
# который падает с '-m' при запуске из make-контекста -> предпочитаем
# Python Launcher (py -3), fallback — python3 (Linux/обычные установки).
PYTHON ?= $(shell command -v py >/dev/null 2>&1 && echo "py -3" || echo python3)

test-py py-test:
	$(PYTHON) -m pytest tests -q


test-qemu: tests/foc_test_qemu.elf tests/vf_test_qemu.elf
	@set -eu; \
	if [ "$(QEMU_FOUND)" != "1" ]; then \
	  if [ "$(QEMU_REQUIRED)" = "1" ]; then \
	    echo "--- QEMU --- ОШИБКА(2): $(QEMU) не найден в PATH, а задан QEMU_REQUIRED=1" >&2; \
	    exit 2; \
	  fi; \
	  echo "--- QEMU --- ПРОПУСК: $(QEMU) не найден в PATH; FOC/Vf без железа не проверены"; \
	  exit 0; \
	fi; \
	log=$$(mktemp); \
	trap 'rm -f "$$log"' EXIT INT TERM; \
	echo "--- FOC math (QEMU) ---"; \
	$(QEMU) -M olimex-stm32-h405 -nographic -semihosting-config enable=on,target=native -kernel tests/foc_test_qemu.elf >"$$log" 2>&1 || { cat "$$log"; echo "QEMU FOC test failed" >&2; exit 1; }; \
	cat "$$log"; \
	grep -q 'ALL PASS' "$$log" || { echo "QEMU FOC test did not report ALL PASS" >&2; exit 1; }; \
	echo "--- V/f control (QEMU) ---"; \
	$(QEMU) -M olimex-stm32-h405 -nographic -semihosting-config enable=on,target=native -kernel tests/vf_test_qemu.elf >"$$log" 2>&1 || { cat "$$log"; echo "QEMU V/f test failed" >&2; exit 1; }; \
	cat "$$log"; \
	grep -q 'ALL PASS' "$$log" || { echo "QEMU V/f test did not report ALL PASS" >&2; exit 1; }

tests/foc_test_hosted.exe: tests/foc_math_test.c
	$(HOSTED_GCC) $(MOCK_INC) -I src tests/foc_math_test.c $(TEST_COMMON) tests/mocks/vfc_stub.c -lm -o $@

tests/bldc_6step_test.exe: tests/bldc_6step_test.c src/bldc_6step.c src/bldc_6step.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -I src tests/bldc_6step_test.c src/bldc_6step.c -o $@

tests/vf_test_hosted.exe: tests/vf_control_test.c
	$(HOSTED_GCC) $(MOCK_INC) -I src tests/vf_control_test.c tests/mocks/mock_cordic.c tests/mocks/foc_stubs.c src/foc.c src/foc_handoff_gate.c src/foc_run_policy.c src/foc_slip_policy.c src/current_reconstruct.c src/current_map_selector.c src/vf_control.c -o $@

tests/cordic_mod_test.exe: tests/cordic_mod_test.c
	$(HOSTED_GCC) $(MOCK_INC) -I src tests/cordic_mod_test.c -o $@

tests/vm_test_hosted.exe: tests/vm_test.c tests/mocks/mock_cordic.c src/voltage_manager.c src/voltage_manager.h
	$(HOSTED_GCC) -I src $(MOCK_INC) tests/vm_test.c tests/mocks/mock_cordic.c src/voltage_manager.c -o $@

# Ревью TEST-03: portabled ISR-решения и handoff-gate (не требуют STM32)
tests/control_isr_test.exe: tests/control_isr_test.c src/control_isr.c src/control_isr.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/control_isr.c tests/control_isr_test.c -o $@

tests/foc_handoff_gate_test.exe: tests/foc_handoff_gate_test.c src/foc_handoff_gate.c src/foc_handoff_gate.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/foc_handoff_gate.c tests/foc_handoff_gate_test.c -o $@

tests/foc_run_policy_test.exe: tests/foc_run_policy_test.c src/foc_run_policy.c src/foc_run_policy.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/foc_run_policy.c tests/foc_run_policy_test.c -o $@

tests/foc_slip_policy_test.exe: tests/foc_slip_policy_test.c src/foc_slip_policy.c src/foc_slip_policy.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/foc_slip_policy.c tests/foc_slip_policy_test.c -o $@

# Ревью ADC-2S: dual injected simultaneous AdcFrame (мок регистров в mocks_adc)
tests/adc_frame_host_test.exe: tests/adc_frame_host_test.c src/adc.c src/adc.h tests/mocks_adc/stm32g474xx.h tests/mocks_adc/registers.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DADC_HOST_TEST -Isrc -Itests/mocks_adc src/adc.c tests/adc_frame_host_test.c tests/mocks_adc/registers.c -o $@

tests/adc_sample_time_test.exe: tests/adc_sample_time_test.c src/adc.c src/adc.h tests/mocks_adc/stm32g474xx.h tests/mocks_adc/registers.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DADC_HOST_TEST -Isrc -Itests/mocks_adc src/adc.c tests/adc_sample_time_test.c tests/mocks_adc/registers.c -o $@

tests/adc_vbus_scale_test.exe: tests/adc_vbus_scale_test.c src/adc.c src/adc.h tests/mocks_adc/stm32g474xx.h tests/mocks_adc/registers.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DADC_HOST_TEST -Isrc -Itests/mocks_adc src/adc.c tests/adc_vbus_scale_test.c tests/mocks_adc/registers.c -o $@

tests/adc_ci_window_test.exe: tests/adc_ci_window_test.c src/adc.c src/adc.h tests/mocks_adc/stm32g474xx.h tests/mocks_adc/registers.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DADC_HOST_TEST -Isrc -Itests/mocks_adc src/adc.c tests/adc_ci_window_test.c tests/mocks_adc/registers.c -o $@

tests/pwm_hs1_test.exe: tests/pwm_hs1_test.c src/pwm.c src/pwm.h src/pwm_board_pins.c src/pwm_board_pins.h tests/hs1_mock/stm32g474xx.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_HOST_TEST -DOEW_HS1_COMMISSIONING_RELEASE=1 -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -Itests/hs1_mock -Isrc src/pwm.c src/pwm_board_pins.c tests/pwm_hs1_test.c -o $@

tests/pwm_sd_monitor_test.exe: tests/pwm_sd_monitor_test.c src/pwm.c src/pwm.h src/pwm_board_pins.c src/pwm_board_pins.h tests/hs1_mock/stm32g474xx.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_HOST_TEST -DOEW_HS1_COMMISSIONING_RELEASE=1 -DOEW_SD_MONITOR_ONLY=1 -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -Itests/hs1_mock -Isrc src/pwm.c src/pwm_board_pins.c tests/pwm_sd_monitor_test.c -o $@

tests/pwm_align_test.exe: tests/pwm_align_test.c src/pwm.c src/pwm.h src/pwm_board_pins.c src/pwm_board_pins.h tests/hs1_mock/stm32g474xx.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_HOST_TEST -DOEW_HS1_COMMISSIONING_RELEASE=1 -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -Itests/hs1_mock -Isrc src/pwm.c src/pwm_board_pins.c tests/pwm_align_test.c -o $@

tests/bench_aperture_test.exe: tests/bench_aperture_test.c src/pwm.c src/pwm.h src/pwm_board_pins.c src/pwm_board_pins.h tests/hs1_mock/stm32g474xx.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_HOST_TEST -DOEW_BENCH_APERTURE=1 -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -Itests/hs1_mock -Isrc src/pwm.c src/pwm_board_pins.c tests/bench_aperture_test.c -o $@


tests/pwm_break_init_test.exe: tests/pwm_break_init_test.c src/pwm.c src/pwm.h src/pwm_board_pins.c src/pwm_board_pins.h tests/hs1_mock/stm32g474xx.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_HOST_TEST -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -Itests/hs1_mock -Isrc src/pwm.c src/pwm_board_pins.c tests/pwm_break_init_test.c -o $@

# Контракт регистров BKIN: фильтр BKIN живёт только в BDTR[19:16], биты 12..15
# TIMx_AF1 (BKCMP3P | BKCMP4P | ETRSEL[1:0]) настройка break не пишет.
# Проверяет 7b84771 (перенос BKF из AF1 в BDTR) — в этом дереве обязан PASS.
tests/pwm_break_reg_contract_test.exe: tests/pwm_break_reg_contract_test.c src/pwm.c src/pwm.h src/pwm_board_pins.c src/pwm_board_pins.h tests/hs1_mock/stm32g474xx.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_HOST_TEST -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -Itests/hs1_mock -Isrc src/pwm.c src/pwm_board_pins.c tests/pwm_break_reg_contract_test.c -o $@

# Явный прогон контракта BKIN (в агрегат test-hosted не включён).
pwm_break_contract: tests/pwm_break_reg_contract_test.exe
	@echo "--- Контракт регистров BKIN ---"
	@./tests/pwm_break_reg_contract_test.exe

tests/foc_start_gate_test.exe: tests/foc_start_gate_test.c tests/foc_start_gate_mocks.c src/foc.c src/foc_handoff_gate.c src/foc_run_policy.c src/foc_slip_policy.c src/current_map_selector.c src/current_reconstruct.c src/pwm.c src/pwm_board_pins.c tests/hs1_mock/stm32g474xx.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_HOST_TEST -DOEW_HS1_COMMISSIONING_RELEASE=1 -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -Itests/hs1_mock -Isrc src/foc.c src/foc_handoff_gate.c src/foc_run_policy.c src/foc_slip_policy.c src/current_map_selector.c src/current_reconstruct.c src/pwm.c src/pwm_board_pins.c tests/mocks/mock_cordic.c tests/foc_start_gate_mocks.c tests/foc_start_gate_test.c -o $@



# OEW-HS-1 default-deny: без OEW_HS1_COMMISSIONING_RELEASE=1 компиляция обязана
# проходить, а PWM_HardwareInterlockHealthy() — возвращать false.
pwm_hs1_default_deny: src/pwm.c src/pwm.h tests/hs1_mock/stm32g474xx.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_HOST_TEST -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -Itests/hs1_mock -Isrc -c src/pwm.c -o $@.o
	rm -f $@.o

tests/protect_frame_host_test.exe: tests/protect_frame_host_test.c src/protect.c src/protect.h tests/hs1_mock/stm32g474xx.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_HOST_TEST -Itests/hs1_mock -Isrc src/protect.c tests/protect_frame_host_test.c -o $@

tests/current_map_selector_test.exe: tests/current_map_selector_test.c src/current_map_selector.c src/current_map_selector.h src/current_reconstruct.c src/current_reconstruct.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/current_map_selector.c src/current_reconstruct.c tests/current_map_selector_test.c -o $@

tests/map_capture_test.exe: tests/map_capture_test.c src/map_capture.c src/map_capture.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/map_capture.c tests/map_capture_test.c -o $@

tests/map_capture_port_test.exe: tests/map_capture_port_test.c src/map_capture.c src/map_capture.h src/map_capture_port.c src/map_capture_port.h tests/mapcap_mock/adc.h tests/hs1_mock/stm32g474xx.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -DPWM_OEW_BOARD_REVISION=7u -Itests/mapcap_mock -Itests/hs1_mock -Isrc src/map_capture.c src/map_capture_port.c tests/map_capture_port_test.c -o $@

# M-OPT-0 no-HV baseline: hosted fail-closed logic (5 independent cycles).
# NOT the physical M0-R1..M0-R5 baseline — that is tools/mopt0_capture.py on ПК-3.
tests/m_opt_0_nohv_test.exe: tests/m_opt_0_nohv_test.c src/map_capture.c src/map_capture.h src/map_capture_port.c src/map_capture_port.h tests/mapcap_mock/adc.h tests/hs1_mock/stm32g474xx.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -DPWM_OEW_BOARD_REVISION=7u -Itests/mapcap_mock -Itests/hs1_mock -Isrc src/map_capture.c src/map_capture_port.c tests/m_opt_0_nohv_test.c -o $@

tests/map_capture_board_profile_test.exe: tests/map_capture_board_profile_test.c src/map_capture_profiles.c src/map_capture_profiles.h src/map_measurement_reference.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -DPWM_OEW_BOARD_REVISION=7u -DOEW_MAP_CAPTURE=1 -DOEW_MAP_L3=1 -DOEW_HS1_COMMISSIONING_RELEASE=1 -Isrc src/map_capture_profiles.c src/map_measurement_reference.c tests/map_capture_board_profile_test.c -o $@

tests/break_diagnostics_test.exe: tests/break_diagnostics_test.c src/break_diagnostics.c src/break_diagnostics.h tests/hs1_mock/stm32g474xx.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Itests/hs1_mock -Isrc src/break_diagnostics.c tests/break_diagnostics_test.c -o $@


tests/sd_interlock_test.exe: tests/sd_interlock_test.c src/pwm.c src/pwm_board_pins.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_HOST_TEST -DOEW_HS1_COMMISSIONING_RELEASE=1 -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -Itests/hs1_mock -Isrc src/pwm.c src/pwm_board_pins.c tests/sd_interlock_test.c -o $@

tests/sd_latch_test.exe: tests/sd_latch_test.c src/pwm.c src/pwm_board_pins.c src/protect.c src/break_diagnostics.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_HOST_TEST -DOEW_HS1_COMMISSIONING_RELEASE=1 -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -Itests/hs1_mock -Isrc src/pwm.c src/pwm_board_pins.c src/protect.c src/break_diagnostics.c tests/sd_latch_test.c -o $@

tests/sd_no_self_rearm_test.exe: tests/sd_no_self_rearm_test.c src/pwm.c src/pwm_board_pins.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DPWM_HOST_TEST -DOEW_HS1_COMMISSIONING_RELEASE=1 -DPWM_OEW_ADC_TRIGGER_REVISION=0x4F455731u -Itests/hs1_mock -Isrc src/pwm.c src/pwm_board_pins.c tests/sd_no_self_rearm_test.c -o $@

tests/map_builder_test.exe: tests/map_builder_test.c src/map_builder.c src/map_builder.h src/current_map_selector.c src/current_reconstruct.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/map_builder.c src/current_map_selector.c src/current_reconstruct.c tests/map_builder_test.c -o $@

tests/map_measurement_accumulator_test.exe: tests/map_measurement_accumulator_test.c src/map_measurement_accumulator.c src/map_measurement_reference.c src/map_measurement_accumulator.h src/map_measurement_reference.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/map_measurement_accumulator.c src/map_measurement_reference.c tests/map_measurement_accumulator_test.c -o $@


tests/map_solver_certifier_test.exe: tests/map_solver_certifier_test.c src/map_measurement_solver.c src/map_measurement_solver.h src/map_region_certifier.c src/map_region_certifier.h src/map_measurement_accumulator.c src/map_measurement_reference.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/map_measurement_solver.c src/map_region_certifier.c src/map_measurement_accumulator.c src/map_measurement_reference.c tests/map_solver_certifier_test.c -o $@

tests/adc_isr_flow_test.exe: tests/adc_dispatch_test.c src/adc_dispatch.c src/adc_dispatch.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/adc_dispatch.c tests/adc_dispatch_test.c -o $@

tests/map_candidate_commissioning_test.exe: tests/map_candidate_commissioning_test.c src/map_candidate.c src/map_candidate.h src/map_commissioning.c src/map_commissioning.h src/map_measurement_reference.c src/current_map_selector.c src/current_reconstruct.c tests/adc_frame_stub.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/map_candidate.c src/map_commissioning.c src/map_measurement_reference.c src/current_map_selector.c src/current_reconstruct.c tests/adc_frame_stub.c tests/map_candidate_commissioning_test.c -o $@

tests/map_artifact_decode_test.exe: tests/map_artifact_decode_test.c src/map_artifact_decoder.c src/map_artifact_decoder.h tools/map_artifact_writer.c tools/map_artifact_writer.h src/map_candidate.c src/map_commissioning.c src/map_measurement_reference.c src/current_map_selector.c src/current_reconstruct.c tests/adc_frame_stub.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc -Itools src/map_artifact_decoder.c tools/map_artifact_writer.c src/map_candidate.c src/map_commissioning.c src/map_measurement_reference.c src/current_map_selector.c src/current_reconstruct.c tests/adc_frame_stub.c tests/map_artifact_decode_test.c -o $@

# Golden-фикстура кампании (docs/map_artifacts/20261014_pc3/oew_map_v2.bin):
# закоммиченный файл — тоже зависимость правила, его правка пересобирает тест.
tests/map_artifact_golden_test.exe: tests/map_artifact_golden_test.c src/map_artifact_decoder.c src/map_artifact_decoder.h src/current_map_selector.c src/current_map_selector.h src/current_reconstruct.c src/current_reconstruct.h tests/adc_frame_stub.c docs/map_artifacts/20261014_pc3/oew_map_v2.bin
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/map_artifact_decoder.c src/current_map_selector.c src/current_reconstruct.c tests/adc_frame_stub.c tests/map_artifact_golden_test.c -o $@

tests/adc_regular_injected_guard_test.exe: tests/adc_regular_injected_guard_test.c src/adc.c src/adc.h tests/mocks_adc/stm32g474xx.h tests/mocks_adc/registers.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DADC_HOST_TEST -Isrc -Itests/mocks_adc src/adc.c tests/adc_regular_injected_guard_test.c tests/mocks_adc/registers.c -o $@

tests/adc_sequence_monotonic_test.exe: tests/adc_sequence_monotonic_test.c src/adc.c src/adc.h tests/mocks_adc/stm32g474xx.h tests/mocks_adc/registers.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DADC_HOST_TEST -Isrc -Itests/mocks_adc src/adc.c tests/adc_sequence_monotonic_test.c tests/mocks_adc/registers.c -o $@

tests/adc_wait_timeout_test.exe: tests/adc_wait_timeout_test.c src/adc.c src/adc.h tests/mocks_adc/stm32g474xx.h tests/mocks_adc/registers.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -DADC_HOST_TEST -Isrc -Itests/mocks_adc src/adc.c tests/adc_wait_timeout_test.c tests/mocks_adc/registers.c -o $@

tests/map_wire_protocol_test.exe: tests/map_wire_protocol_test.c src/map_wire_protocol.c src/map_wire_protocol.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/map_wire_protocol.c tests/map_wire_protocol_test.c -o $@

tests/foc_test_qemu.elf: tests/foc_math_test.c tests/qemu_startup.s tests/qemu_test.ld
	$(ARM_GCC) -mcpu=cortex-m4 -mthumb -mfloat-abi=soft $(MOCK_INC) -I src -ffunction-sections -fdata-sections tests/qemu_startup.s tests/foc_math_test.c $(TEST_COMMON) tests/mocks/vfc_stub.c -Wl,--gc-sections -T tests/qemu_test.ld -nostdlib -lgcc -o $@

tests/vf_test_qemu.elf: tests/vf_control_test.c tests/qemu_startup.s tests/qemu_test.ld
	$(ARM_GCC) -mcpu=cortex-m4 -mthumb -mfloat-abi=soft $(MOCK_INC) -I src -ffunction-sections -fdata-sections tests/qemu_startup.s tests/vf_control_test.c tests/mocks/mock_cordic.c tests/mocks/foc_stubs.c src/foc.c src/foc_handoff_gate.c src/foc_run_policy.c src/foc_slip_policy.c src/current_reconstruct.c src/current_map_selector.c src/vf_control.c -Wl,--gc-sections -T tests/qemu_test.ld -nostdlib -lgcc -o $@

tests/current_reconstruct_test.exe: tests/current_reconstruct_test.c src/current_reconstruct.c src/current_reconstruct.h src/adc.h tests/adc_frame_stub.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/current_reconstruct.c tests/current_reconstruct_test.c tests/adc_frame_stub.c -o $@

# Контракт layout MotorParams: HWT-сценарий адресует поля как символ + смещение
# (DWARF в образе нет, RSP-транспорт выражений не вычисляет), поэтому смещения в
# tools/hwt_stm32g4.AT_MOTOR_PARAM_OFFSETS обязаны совпадать с настоящими.
# Расхождение обязано ломать сборку, а не вердикт сценария: сдвиг поля читается
# как соседнее значение и даёт правдоподобно неверный PASS.
tests/autotune_params_layout_test.exe: tests/autotune_params_layout_test.c src/autotune.h
	$(HOSTED_GCC) -std=c11 -Wall -Wextra -Werror -Isrc tests/autotune_params_layout_test.c -o $@

tests/autotune_math_test.exe: tests/autotune_math_test.c src/autotune_math.c src/autotune_math.h src/autotune.h src/cordic_math.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc $(MOCK_INC) src/autotune_math.c tests/mocks/mock_cordic.c tests/autotune_math_test.c -o $@

tests/rl_ident_test.exe: tests/rl_ident_test.c src/rl_ident.c src/rl_ident.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/rl_ident.c tests/rl_ident_test.c -lm -o $@

tests/ei_diag_test.exe: tests/ei_diag_test.c src/ei_diag.c src/ei_diag.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/ei_diag.c tests/ei_diag_test.c -o $@

tests/run_monitor_test.exe: tests/run_monitor_test.c src/run_monitor.c src/run_monitor.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/run_monitor.c tests/run_monitor_test.c -o $@

tests/vf_start_test.exe: tests/vf_start_test.c src/vf_start.c src/vf_start.h
		$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/vf_start.c tests/vf_start_test.c -o $@

tests/observer_pll_fw_test.exe: tests/observer_pll_fw_test.c src/observer.c src/observer.h src/pll.c src/pll.h src/flux_weakening.c src/flux_weakening.h src/cordic_math.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc $(MOCK_INC) src/observer.c src/pll.c src/flux_weakening.c tests/mocks/mock_cordic.c tests/observer_pll_fw_test.c -o $@

tests/uart_test.exe: tests/uart_test.c src/uart.c src/uart.h tests/uart_mock/stm32g474xx.h tests/uart_mock/registers.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Itests/uart_mock -Isrc src/uart.c tests/uart_mock/registers.c tests/uart_test.c -o $@

tests/telemetry_budget_test.exe: tests/telemetry_budget_test.c src/cli.h src/uart.c src/uart.h tests/uart_mock/stm32g474xx.h tests/uart_mock/registers.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Itests/uart_mock -Isrc src/uart.c tests/uart_mock/registers.c tests/telemetry_budget_test.c -o $@

tests/encoder_test.exe: tests/encoder_test.c src/encoder.c src/encoder.h tests/enc_mock/stm32g474xx.h tests/enc_mock/registers.c
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Itests/enc_mock -Isrc src/encoder.c tests/enc_mock/registers.c tests/encoder_test.c -o $@

tests/cli_test.exe: tests/cli_test.c src/cli.c src/cli.h
	$(HOSTED_GCC) -std=c99 -Wall -Wextra -Werror -Isrc src/cli.c tests/cli_test.c tests/cli_autotune_stub.c -o $@
