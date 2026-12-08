"""HWT: какая Lσ реально ушла в observer и в развязку — вход в §5.6 ТЗ
«slip-модель структурно выключена на машине с ПМ».

Требование 6 того ТЗ меняет Lσ только на классе `ACIM`. Сейчас
`FOC_SetMotorParams()` (`src/foc.c:513–524`) считает `Lσ = Ls − Lm²/(Tr·Rr)`
всякий раз, когда `Rr/Lm/Tr > 0`, и отдаёт результат в `BEMF_Init`
(индуктивность observer) и в развязку `±ω·Lσ·I` (`src/foc.c:1141–1148`).
На значениях BM1109 (Ls 49 200, Lm 32 936 мкГн, Tr 60 мкс, Rr 951 796 мОм)
формула даёт Lσ = 30 205 мкГн = 0,61·Ls — на 39 % ниже Ls, выведенной из
нефизичных Rr/Tr.

Сценарий проверяет инвариант `Ls/10 ≤ Lσ ≤ Ls`, который гарантирует clamp
`FOC_SetMotorParams()`. Согласие с формулой по текущим Rr/Lm/Tr — диагностика,
а не проверка: автонастройка и `trm=` меняют эти параметры без пересчёта Lσ,
поэтому устаревшая Lσ не является FAIL. `FOC_SetMotorParams()` вызывают только
`mp=` и `mpapply` (`src/cli.c:417, 443`).

Но пока на плату не уходили `mp=`/`mpapply`/автопани, применена дефолтная
`FOC_DEFAULT_L_UH = 100` мкГн; тогда `100 − Lm²/Lr < 0`, clamp «не менее 10 % Ls»
не проходит, и `Lσ = Ls`. В этом состоянии требование 6 — no-op: прогон RUN
до/после в приёмку не нужен. Отсюда и сценарий: он отвечает, какое из двух
состояний сейчас на цели, а не проверяет «правильно ли» — правильно здесь
определяет класс машины, которого в прошивке ещё нет.

Что читается и почему так:

* `motor_L_uH` (`src/foc.c:318`) — Ls, применённая последним
  `FOC_SetMotorParams`; при дефолте (100 мкГн) на плату параметров не
  загружали;
* `motor_R_mOhm` (`src/foc.c:317`) — Rs, для отчёта: ею же считаются Kp/Ki;
* `g_motor_params.{Ls_uH,Rr_mOhm,Lm_uH,Tr_rotor_us,measured_mask}` — вход
  формулы Lσ и происхождение Tr (`AT_VALID_TR` без `AT_VALID_TR_MANUAL`);
* `foc_lsigma_uH` (`src/foc.c:325`) — то, что реально ушло в `BEMF_Init` и в
  развязку. Это и есть предмет §5.6.

Смещения полей берутся из `AT_MOTOR_PARAM_OFFSETS` (`tools/hwt_stm32g4.py`),
числа там закреплены `_Static_assert` в `tests/autotune_params_layout_test.c`:
RSP-транспорт не вычисляет выражений вида `g_motor_params.Rr_mOhm`, а DWARF в
образ может не входить.

Сценарий ничего не пишет и не инжектирует — ни `mp=`, ни `mpapply` он не
выполняет и выполнить не может: запись в память здесь не предусмотрена.
Вывод «Lσ ≠ Ls» сам по себе не отказ: это ответ на вопрос о приёмке требования 6.
"""

from __future__ import annotations

from hwt_stm32g4 import (AT_MOTOR_PARAM_OFFSETS, AT_VALID_TR,
                         AT_VALID_TR_MANUAL)
from hwt_target import case

CHECKPOINT = "UART_ReadLine"
MOTOR_PARAMS = "g_motor_params"
APPLIED_LS = "motor_L_uH"
APPLIED_RS = "motor_R_mOhm"
SIGMA_L = "foc_lsigma_uH"
# src/foc.c:193 — дефолт Ls, пока FOC_SetMotorParams не вызван с mp=/автотюном.
DEFAULT_LS_UH = 100
# src/foc.c:192 — дефолт Rs той же природы.
DEFAULT_RS_MOHM = 13000


def expected_sigma_uH(ls_uH: int, lm_uH: int, rr_mOhm: int,
                      tr_us: int) -> int:
    """Lσ ровно как в `src/foc.c:513–524`: формула АД + clamp «не менее 10 % Ls».

    Значение используется только для диагностической заметки: параметры Rr/Lm/Tr
    могут измениться после последнего `FOC_SetMotorParams()`. Совпадение формулы
    с прошивкой проверяется тестом `tests/test_hwt_lsigma_params.py`, который
    читает `src/foc.c`.
    """
    ls = int(ls_uH)
    if int(rr_mOhm) > 0 and int(lm_uH) > 0 and int(tr_us) > 0:
        lr = int(tr_us) * int(rr_mOhm) // 1000        # Lr = Tr·Rr, мкГн
        if lr > 0:
            sigma = ls - (int(lm_uH) * int(lm_uH)) // lr
            if sigma >= ls // 10:                     # clamp: не менее 10 % Ls
                return sigma
    return ls


@case("HW_LSIGMA_PARAMS", timeout_s=20, labels=("params", "no-hv"),
      contracts=(CHECKPOINT, MOTOR_PARAMS, APPLIED_LS, APPLIED_RS, SIGMA_L),
      description="Проверяет допустимый диапазон Lσ; формулу по текущим "
                  "Rr/Lm/Tr показывает диагностически, устаревшая Lσ не "
                  "является FAIL (§5.6 ТЗ slip-PM-off)")
def hw_lsigma_params(t):
    t.reach(CHECKPOINT)

    applied_ls = t.word_at_symbol(APPLIED_LS)
    applied_rs = t.word_at_symbol(APPLIED_RS)
    mirror_ls = t.word_at_symbol(MOTOR_PARAMS, AT_MOTOR_PARAM_OFFSETS["Ls_uH"])
    mirror_rs = t.word_at_symbol(MOTOR_PARAMS, AT_MOTOR_PARAM_OFFSETS["Rs_mOhm"])
    rr = t.word_at_symbol(MOTOR_PARAMS, AT_MOTOR_PARAM_OFFSETS["Rr_mOhm"])
    lm = t.word_at_symbol(MOTOR_PARAMS, AT_MOTOR_PARAM_OFFSETS["Lm_uH"])
    tr_us = t.word_at_symbol(MOTOR_PARAMS,
                             AT_MOTOR_PARAM_OFFSETS["Tr_rotor_us"])
    mask = t.word_at_symbol(MOTOR_PARAMS,
                            AT_MOTOR_PARAM_OFFSETS["measured_mask"])
    sigma = t.word_at_symbol(SIGMA_L)

    if sigma == 0:
        # bss до FOC_Init: значения ещё нет. Это не PASS и не FAIL, а «не
        # выполнялось» — иначе сценарий выносил бы вердикт по нулю.
        t.not_evaluated(
            "foc_lsigma_uH = 0: FOC_Init ещё не выполнялся в этой сессии — "
            "запустите FOC (или перезагрузите плату) и повторите сценарий")
        return

    expected = expected_sigma_uH(applied_ls, lm, rr, tr_us)
    t.check("Lσ — допустимый результат FOC_SetMotorParams при применённой Ls "
            "(Ls/10 ≤ Lσ ≤ Ls)",
            applied_ls // 10 <= sigma <= applied_ls,
            True,
            detail=f"Ls={applied_ls} мкГн, Lσ={sigma} мкГн; clamp "
                   "src/foc.c:513–524; потребители: BEMF_Init (src/foc.c:530) "
                   "и развязка ±ω·Lσ·I (src/foc.c:1141–1148)")

    formula_inputs = (f"Ls={applied_ls} мкГн, Rr={rr} мОм, Lm={lm} мкГн, "
                      f"Tr={tr_us} мкс")
    if sigma == expected:
        t.note("Lσ согласуется с формулой АД по текущим Rr/Lm/Tr "
               f"(src/foc.c:513–524): {formula_inputs} → Lσ={expected} мкГн")
    else:
        pct = 100.0 * expected / applied_ls if applied_ls else 0.0
        after_apply = (
            " — тогда требование 6 начнёт менять поведение, вывод ниже верен "
            "только для текущего состояния"
            if expected != applied_ls else "")
        t.note(f"Lσ={sigma} не совпадает с формулой по текущим Rr/Lm/Tr "
               f"({expected} мкГн): Rr/Lm/Tr изменены после последнего "
               "FOC_SetMotorParams — автонастройка или trm= без mpapply "
               "(FOC_SetMotorParams вызывают только mp= и mpapply, "
               "src/cli.c:417, 443). Это не дефект прошивки. "
               f"После mpapply Lσ станет {expected} мкГн "
               f"({pct:.1f} % Ls){after_apply}; {formula_inputs}")

    if mirror_ls:
        t.check("зеркало g_motor_params.Ls_uH совпадает с применённой Ls",
                mirror_ls, applied_ls,
                detail="main.c:705 — зеркало восстанавливается после "
                       "Autotune_Init; расхождение = параметры пришли в одно "
                       "место и не дошли до другого")
    else:
        if applied_ls == DEFAULT_LS_UH:
            t.note("g_motor_params.Ls_uH = 0 и применена Ls = "
                   f"FOC_DEFAULT_L_UH = {DEFAULT_LS_UH} мкГн: параметры "
                   "двигателя не загружались (ни mp=, ни mpapply, ни автопани)")
        else:
            t.note(f"g_motor_params.Ls_uH = 0, но применена Ls={applied_ls} мкГн "
                   f"≠ дефолта {DEFAULT_LS_UH}: параметры дошли до FOC_SetMotorParams, "
                   "но не до зеркала — это ровно случай mp= с a7=0 "
                   "(src/cli.c:405): вернул @MP:OK, поле не обновил")

    if mirror_rs:
        t.check("зеркало g_motor_params.Rs_mOhm совпадает с применённой Rs",
                mirror_rs, applied_rs,
                detail="Rs — вторая половина пары, из которой FOC_SetMotorParams "
                       "считает Kp/Ki (src/foc.c:511) и вход observer "
                       "(src/foc.c:530); расхождение зеркала и FOC = "
                       "телеметрия показывает не то сопротивление, которым "
                       "считается регулятор")
    else:
        if applied_rs == DEFAULT_RS_MOHM:
            t.note("g_motor_params.Rs_mOhm = 0 и применена Rs = "
                   f"FOC_DEFAULT_R_MOHM = {DEFAULT_RS_MOHM} мОм: Rs тоже "
                   "не загружалась")
        else:
            t.note(f"g_motor_params.Rs_mOhm = 0, но применена Rs={applied_rs} мОм "
                   f"≠ дефолта {DEFAULT_RS_MOHM}: параметры дошли до FOC, но не "
                   "до зеркала (так же, как Ls выше)")

    tr_manual = bool(mask & AT_VALID_TR_MANUAL)
    tr_measured = bool(mask & AT_VALID_TR) and not tr_manual
    origin = ("замер" if tr_measured else
              "введён оператором (mp=)" if tr_manual else "не отмечено")
    t.note(f"применено: Ls={applied_ls} мкГн, Rs={applied_rs} мОм, "
           f"Lm={lm} мкГн, Rr={rr} мОм, Tr={tr_us} мкс ({origin}, "
           f"mask=0x{mask:08X})")

    if sigma == applied_ls:
        t.note("Lσ = Ls: требование 6 не меняет поведение этой прошивки — "
               "сравнительный RUN до/после для него не нужен. Это ответ только "
               "на вопрос о влиянии на поведение: структурное отключение "
               "slip-модели из него НЕ следует — потребители slip и прочие "
               "АД-допущения FOC-тракта остаются, аудит §5.6 ТЗ нужен отдельно")
    else:
        ratio = 100.0 * sigma / applied_ls if applied_ls else 0.0
        t.note(f"Lσ = {sigma} мкГн = {ratio:.1f} % от Ls={applied_ls} мкГн: "
               "требование 6 меняет и observer, и развязку — приёмка обязана "
               "включать RUN до и после смены класса машины")
