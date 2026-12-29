#include "cli.h"

#include <stdio.h>
#include <string.h>
#include "pwm.h"
/* Биты AT_VALID_* берутся из единственного источника, а не переписываются
 * здесь: локальная копия означала бы, что смена бита в autotune.h не доходит
 * до mp= — молча, потому что проверить это было бы нечем. */
#include "autotune.h"

static void send_text(const CLI_Ops *ops, const char *text)
{
    if (ops->send != 0) ops->send(text);
}

static void send_fault_status(const CLI_Ops *ops, int status)
{
    uint8_t e1 = 0u, e2 = 0u;
    if (ops->em_stop_state != 0) ops->em_stop_state(&e1, &e2);
    ops->send_dbg_fmt("@FAULT:CLEAR:STATUS=%d:em_stop1=%u:em_stop2=%u\r\n> ",
                      status, (unsigned)e1, (unsigned)e2);
}

static int bldc6_busy(const CLI_Ops *ops)
{
    return ops->bldc6_is_running != 0 && ops->bldc6_is_running();
}

static int8_t run_at(const CLI_Ops *ops, CLI_AutotuneKind kind, uint8_t reset_abort)
{
    int8_t rc;
    if (bldc6_busy(ops)) return -1;
    if (reset_abort && ops->autotune_abort_set != 0) ops->autotune_abort_set(0u);
    if (ops->adc_irq_disable != 0) ops->adc_irq_disable();
    rc = ops->autotune_run != 0 ? ops->autotune_run(kind) : -1;
    if (ops->adc_irq_enable != 0) ops->adc_irq_enable();
    return rc;
}

int CLI_ProcessLine(const char *line, const CLI_Ops *ops, CLI_State *state)
{
    unsigned int u1 = 0u, u2 = 0u, u3 = 0u, u4 = 0u;
#if OEW_BENCH_APERTURE
    char trailing = '\0';
#endif
    int a1 = 0, a2 = 0, a3 = 0, a4 = 0, a5 = 0, a6 = 0, a7 = 0, a8 = 0;
    if (line == 0 || ops == 0 || state == 0) return -1;

    if (strcmp(line, "a") == 0) {
        CLI_AdcRaw raw;
        ops->adc_start(); ops->adc_raw(&raw);
        ops->send_telem("@ADC:IA=%u:IB=%u:IC=%u:IBUS=%u:VBUS=%u\r\n> ",
                        raw.ia, raw.ib, raw.ic, raw.ibus, raw.vbus);
    } else if (sscanf(line, "a=%u", &u1) == 1) {
        if (u1 == 0u) { state->adc_stream_period_ms = 0u; ops->send_dbg("ADC stream stopped\r\n> "); }
        else if (u1 >= 50u && u1 <= 1000u) {
            state->adc_stream_period_ms = u1; state->adc_stream_last_ms = ops->tick_ms();
            ops->send_dbg_fmt("ADC stream started: %u ms\r\n> ", u1);
        } else ops->send_dbg("err: N must be 0 or 50..1000\r\n> ");
    } else if (strcmp(line, "a?") == 0) {
        CLI_AdcOffsets off; ops->adc_offsets(&off);
        ops->send_telem("@ADC:STATUS:offset_ia=%u:offset_ib=%u:offset_ic=%u:offset_ibus=%u:offset_vbus=%u:vbus_valid=%u:stream=%lu\r\n> ",
                        off.offset_ia, off.offset_ib, off.offset_ic, off.offset_ibus,
                        off.offset_vbus, off.vbus_valid,
                        (unsigned long)state->adc_stream_period_ms);
    } else if (strcmp(line, "c") == 0) {
        if (ops->pwm_is_enabled()) send_text(ops, "err: PWM running — stop FOC/Vf first\r\n> ");
        else {
            int rc;
            CLI_AdcOffsets off;
            ops->adc_irq_disable(); rc = ops->adc_calibrate_256(); ops->adc_irq_enable(); ops->adc_offsets(&off);
            if (rc != 0) {
                ops->send_telem("@ADC:CAL:FAIL:rc=%d (0=OK -1=busy/not converged -2=zero window -3=noise span)\r\n> ", rc);
            } else {
                ops->send_telem("@ADC:CAL:offset_ia=%u:offset_ib=%u:offset_ic=%u:offset_ibus=%u\r\n> ",
                                off.offset_ia, off.offset_ib, off.offset_ic, off.offset_ibus);
            }
        }
    } else if (strcmp(line, "cv") == 0) {
        if (ops->pwm_is_enabled()) send_text(ops, "err: PWM running - stop FOC/Vf first\r\n> ");
        else if (ops->adc_calibrate_vbus == 0) send_text(ops, "err: cv unsupported\r\n> ");
        else {
            int rc;
            CLI_AdcOffsets off;
            ops->adc_irq_disable(); rc = ops->adc_calibrate_vbus(); ops->adc_irq_enable();
            ops->adc_offsets(&off);
            if (rc != 0) {
                ops->send_telem("@ADC:CV:FAIL:rc=%d (0=OK -1=ADC busy/not converged -2=VBUS not at zero)\r\n> ", rc);
            } else {
                ops->send_telem("@ADC:CV:OK:offset_vbus=%u (raw at 0 V)\r\n> ", off.offset_vbus);
            }
        }
    } else if (strcmp(line, "ci 0") == 0 || strcmp(line, "ci 1") == 0 ||
               strcmp(line, "ci 2") == 0 || strcmp(line, "ci 3") == 0 ||
               strcmp(line, "ci 4") == 0) {
        /* TZ_CURRENT_SHUNT_CALIBRATION.md: только сбор данных, без подгонки коэффициентов. */
        if (ops->pwm_is_enabled()) {
            send_text(ops, "err: PWM running - zero/PWM-off only\r\n> ");
        } else if (ops->adc_ci_window == 0) {
            send_text(ops, "err: ci unsupported\r\n> ");
        } else {
            uint32_t ch = (uint32_t)(line[3] - '0');
            int rc;
            ops->adc_irq_disable();
            if (ch == 0u) {
                CLI_CiWindow wa, wb, wc, wbus;
                rc = ops->adc_ci_window(1u, &wa);
                if (rc == 0) rc = ops->adc_ci_window(2u, &wb);
                if (rc == 0) rc = ops->adc_ci_window(3u, &wc);
                if (rc == 0) rc = ops->adc_ci_window(4u, &wbus);
                ops->adc_irq_enable();
                if (rc == 0) {
                    ops->send_telem("@CI:ZERO:samples=%lu:raw_ia_avg=%lu:raw_ib_avg=%lu:raw_ic_avg=%lu:raw_ibus_avg=%lu:raw_ia_min=%u:raw_ia_max=%u:raw_ib_min=%u:raw_ib_max=%u:raw_ic_min=%u:raw_ic_max=%u:raw_ibus_min=%u:raw_ibus_max=%u:dt_ms=%lu:vbus_mv=%ld\r\n> ",
                                    (unsigned long)wa.samples,
                                    (unsigned long)wa.raw_avg, (unsigned long)wb.raw_avg,
                                    (unsigned long)wc.raw_avg, (unsigned long)wbus.raw_avg,
                                    wa.raw_min, wa.raw_max, wb.raw_min, wb.raw_max,
                                    wc.raw_min, wc.raw_max, wbus.raw_min, wbus.raw_max,
                                    (unsigned long)wbus.dt_ms, (long)wbus.vbus_mv);
                }
            } else {
                static const char *const ch_names[5] = { "", "ia", "ib", "ic", "ibus" };
                CLI_CiWindow w;
                rc = ops->adc_ci_window(ch, &w);
                ops->adc_irq_enable();
                if (rc == 0) {
                    ops->send_telem("@CI:PT%lu:samples=%lu:raw_%s_avg=%lu:raw_%s_min=%u:raw_%s_max=%u:dt_ms=%lu:vbus_mv=%ld\r\n> ",
                                    (unsigned long)ch, (unsigned long)w.samples,
                                    ch_names[ch], (unsigned long)w.raw_avg,
                                    ch_names[ch], w.raw_min,
                                    ch_names[ch], w.raw_max, (unsigned long)w.dt_ms,
                                    (long)w.vbus_mv);
                }
            }
            if (rc != 0) {
                ops->send_telem("@CI:FAIL:ch=%lu:rc=%d (0=OK -1=ADC busy/bad channel)\r\n> ",
                                (unsigned long)ch, rc);
            }
        }
    } else if (strcmp(line, "ci ?") == 0) {
        if (ops->adc_offsets == 0) {
            send_text(ops, "err: ci unsupported\r\n> ");
        } else {
            CLI_AdcOffsets off;
            ops->adc_offsets(&off);
            ops->send_telem("@CI:OFF:offset_ia=%lu:offset_ib=%lu:offset_ic=%lu:offset_ibus=%lu\r\n> ",
                            (unsigned long)off.offset_ia, (unsigned long)off.offset_ib,
                            (unsigned long)off.offset_ic, (unsigned long)off.offset_ibus);
        }
    } else if (strcmp(line, "al") == 0) {
        /* TZ_ALIGN_CHECK_AND_TWO_GATE_FIRST_START_PC3.md: report-only
         * align-check after SimpleFOC driverAlign - one known
         * differential vector on a stationary rotor, I1/I2 readback.
         * The firmware never issues a verdict and never writes gains.
         * Vector basis (production): TIM1 PWM mode 1, TIM8 PWM mode 2,
         * Vdiff/Vbus ~= 2*CCR/ARR - 1 with mid-scaled identical CCRs.
         */
        /* Guard on control loops, not MOE: the align aperture raises MOE
         * itself, so a repeated `al` must still work. */
        if (ops->foc_is_running() || ops->vf_is_running() || bldc6_busy(ops)) {
            send_text(ops, "err: stop FOC/Vf first\r\n> ");
        } else if (ops->pwm_align_start == 0 || ops->pwm_align_set_vector == 0 ||
                   ops->pwm_align_stop == 0) {
            send_text(ops, "err: al unsupported\r\n> ");
        } else {
            /* Physical differential vector in the production basis:
             * TIM1 is PWM mode 1 (avg ~= CCR/ARR), TIM8 is PWM mode 2
             * (avg ~= 1 - CCR/ARR), so with mid-scaled identical CCRs the
             * phase leg differential is Vdiff/Vbus ~= 2*CCR/ARR - 1.
             * u = -6%, v = w = +3% (open winding, V = V1 - V2):
             * CCRu = 470, CCRv = CCRw = 515 at ARR = 999. */
            CLI_AdcRaw raw;
            uint16_t v1[3], v2[3];
            const uint16_t ccr_u = 470u, ccr_v = 515u, ccr_w = 515u;
            v1[0] = ccr_u; v1[1] = ccr_v; v1[2] = ccr_w;
            v2[0] = ccr_u; v2[1] = ccr_v; v2[2] = ccr_w;
            ops->pwm_align_stop();
            if (ops->pwm_align_start(999u) != 0) {
                ops->send_telem("@AL:FAIL:start (PWM off, no fault, SD high, ADC idle)\r\n> ");
            } else if (ops->pwm_align_set_vector(v1, v2) != 0) {
                ops->pwm_align_stop();
                ops->send_telem("@AL:FAIL:vector\r\n> ");
            } else {
                ops->adc_start(); ops->adc_raw(&raw);
                ops->send_telem("@AL:OK:code=0:u=%u:uu=%u:v=%u:vv=%u:w=%u:ww=%u:ia_ma=%ld:ib_ma=%ld:align=0 (1=v1_rev 2=v2_rev 3=both; report-only)\r\n> ",
                                v1[0], v2[0], v1[1], v2[1], v1[2], v2[2],
                                (long)raw.ia, (long)raw.ib);
            }
        }
    } else if (strcmp(line, "al off") == 0) {
        /* Explicit stop of the align aperture session: the vector must
         * not stay energized between operator commands. */
        if (ops->foc_is_running() || ops->vf_is_running() || bldc6_busy(ops)) {
            send_text(ops, "err: stop FOC/Vf first\r\n> ");
        } else if (ops->pwm_align_stop == 0) {
            send_text(ops, "err: al unsupported\r\n> ");
        } else {
            ops->pwm_align_stop();
            ops->send_telem("@AL:OFF\r\n> ");
        }
    } else if (strcmp(line, "p?") == 0) {
        CLI_PwmStatus p; ops->pwm_status(&p);
        ops->send_telem("@PWM:CR1=%lu:CCER=%lu:BDTR=%lu:CNT=%lu\r\n> ",
                        (unsigned long)p.cr1, (unsigned long)p.ccer, (unsigned long)p.bdtr, (unsigned long)p.cnt);
#if OEW_BENCH_APERTURE
    } else if (strcmp(line, "bench=0") == 0) {
        CLI_PwmStatus p;
        if (ops->pwm_bench_stop == 0 || ops->pwm_status == 0) {
            send_text(ops, "@BENCH:FAIL:API\r\n> ");
        } else {
            ops->pwm_bench_stop();
            ops->pwm_status(&p);
            ops->send_telem("@BENCH:OK:arr=0:ccr=0,0,0:CCER=%lu:MOE=%u\r\n> ",
                            (unsigned long)p.ccer,
                            (unsigned)((p.bdtr & (1u << 15)) != 0u));
        }
    } else if (sscanf(line, "bench=%u,%u,%u,%u%c", &u1, &u2, &u3, &u4, &trailing) == 4) {
        CLI_PwmStatus p;
        int rc = -1;
        if (u1 <= 65535u && u2 <= 65535u && u3 <= 65535u && u4 <= 65535u &&
            ops->pwm_bench_start != 0 && ops->pwm_status != 0) {
            rc = ops->pwm_bench_start((uint16_t)u1, (uint16_t)u2,
                                      (uint16_t)u3, (uint16_t)u4);
        }
        if (rc != 0) {
            ops->send_telem("@BENCH:FAIL:rc=%d\r\n> ", rc);
        } else {
            ops->pwm_status(&p);
            ops->send_telem("@BENCH:OK:arr=%u:ccr=%u,%u,%u:CCER=%lu:MOE=%u\r\n> ",
                            u1, u2, u3, u4, (unsigned long)p.ccer,
                            (unsigned)((p.bdtr & (1u << 15)) != 0u));
        }
    } else if (sscanf(line, "bench=%u,%u,%u%c", &u1, &u2, &u3, &trailing) == 3) {
        CLI_PwmDump p;
        int rc = -1;
        if (u1 <= 65535u && u2 <= 65535u && u3 <= 65535u &&
            ops->pwm_bench_set_vector != 0 && ops->pwm_dump != 0) {
            rc = ops->pwm_bench_set_vector((uint16_t)u1, (uint16_t)u2,
                                           (uint16_t)u3);
        }
        if (rc != 0) {
            ops->send_telem("@BENCH:FAIL:rc=%d\r\n> ", rc);
        } else {
            ops->pwm_dump(&p);
            ops->send_telem("@BENCH:OK:arr=%lu:ccr=%u,%u,%u:CCER=%lu:MOE=%u\r\n> ",
                            (unsigned long)p.arr, u1, u2, u3,
                            (unsigned long)p.ccer,
                            (unsigned)((p.bdtr & (1u << 15)) != 0u));
        }
#endif
    } else if (sscanf(line, "p=%u,%u,%u,%u", &u1, &u2, &u3, &u4) >= 3) {
        if (ops->pwm_is_enabled()) send_text(ops, "err: PWM running — stop FOC/Vf first\r\n> ");
        else {
            ops->pwm_set_debug((uint16_t)u1, (uint16_t)u2, u3, (uint8_t)u4);
            ops->send_telem("@PWM:OK:arr=%u:duty=%u:dt=%u\r\n> ", u1, u2, u3);
        }
    } else if (line[0] == '1' && line[1] == '\0') {
        if (ops->fault_is_active()) ops->send_dbg("FAULT! send 'f' to clear\r\n> ");
        else {
            int rc;
            if (ops->bldc6_stop != 0) ops->bldc6_stop();
            ops->vf_stop(); rc = ops->foc_start();
            if (rc == 0) ops->send_dbg("FOC started\r\n> ");
            else ops->send_telem("@FOC:START:FAIL:rc=%d (0=OK -1=clock/fault -2=map_unverified -3=calib -4=arm -5=pwm_enable -6=params_out_of_range)\r\n> ", rc);
        }
    } else if (line[0] == '0' && line[1] == '\0') {
        if (ops->bldc6_stop != 0) ops->bldc6_stop();
        ops->foc_stop(); ops->send_dbg("FOC stopped\r\n> ");
    } else if (strcmp(line, "breakdiag") == 0) {
        BreakDiagnostics d;
        if (ops->breakdiag_get == 0 || !ops->breakdiag_get(&d)) {
            ops->send_telem("@BRK:valid=0\r\n> ");
        } else {
            const char *source = (d.source == BREAK_DIAG_SOURCE_TIM1) ? "TIM1" :
                                 (d.source == BREAK_DIAG_SOURCE_TIM8) ? "TIM8" : "NONE";
            ops->send_telem("@BRK:valid=1:seq=%lu:src=%s:cyc=%lu:sr=%lX,%lX:sd=%u,%u:bd=%lX,%lX:ce=%lX,%lX:cnt=%u,%u:cap=%u,%lu,%u\r\n> ",
                            (unsigned long)d.sequence, source,
                            (unsigned long)d.timestamp_cycles,
                            (unsigned long)d.tim1_sr, (unsigned long)d.tim8_sr,
                            (unsigned)d.sd1_high, (unsigned)d.sd2_high,
                            (unsigned long)d.tim1_bdtr, (unsigned long)d.tim8_bdtr,
                            (unsigned long)d.tim1_ccer, (unsigned long)d.tim8_ccer,
                            (unsigned)d.tim1_cnt, (unsigned)d.tim8_cnt,
                            (unsigned)d.capture_state, (unsigned long)d.capture_id,
                            (unsigned)d.capture_frames);
        }
    } else if (strcmp(line, "breakdiag reset") == 0) {
        const bool reset = ops->breakdiag_reset != 0 && ops->breakdiag_reset();
        ops->send_telem("@BRK:RESET:rc=%d\r\n> ", reset ? 0 : -1);
    } else if (ops->mapcap_command != 0 && ops->mapcap_command(line)) {
        /* Commissioning command formatted by the production map-capture adapter. */
    } else if (line[0] == 'm' && line[1] == '\0') {
        if (ops->print_help != 0) ops->print_help();
    } else if (line[0] == 's' && line[1] == '\0') {
        if (ops->swo_test != 0) ops->swo_test(ops->tick_ms());
        send_text(ops, "SWO test sent\r\n> ");
    } else if (line[0] == 'f' && line[1] == '\0') {
        if (ops->foc_is_running() || ops->vf_is_running() ||
            (ops->bldc6_is_running != 0 && ops->bldc6_is_running())) {
            send_fault_status(ops, 2);
            ops->send_dbg("err: stop FOC/Vf first\r\n> ");
        } else {
            int rc = ops->fault_request_clear();
            if (rc == 0) { ops->adc_calibrate(); ops->send_dbg("fault cleared\r\n> "); }
            else {
                /* Диагностика по коду возврата PROTECT_RequestClear() — сама
                 * защита не изменяется: 1 = NOT_LATCHED, 2 = CONTROL_ACTIVE,
                 * 3 = SAMPLE_INVALID, 4 = VALUES_UNSAFE (и любой иной код). */
                send_fault_status(ops, rc);
                switch (rc) {
                    case 1: ops->send_dbg("no latched fault was active\r\n> "); break;
                    case 2: ops->send_dbg("err: stop FOC/Vf first\r\n> "); break;
                    case 3: ops->send_dbg("err: no fresh ADC sample for the recovery check\r\n> "); break;
                    default: ops->send_dbg("fault NOT cleared: Vbus/current still out of range\r\n> "); break;
                }
            }
        }
    } else if (line[0] == 's' && line[1] == '=') {
        long rpm_tmp = 0; char trail = '\0'; int parsed = sscanf(line + 2, "%ld%c", &rpm_tmp, &trail);
        if (parsed < 1) send_text(ops, "err: no digits\r\n> ");
        else if (parsed > 1 && trail != '\0') send_text(ops, "err: trailing chars\r\n> ");
        else if (rpm_tmp > 50000 || rpm_tmp < -50000) send_text(ops, "err: out of range\r\n> ");
        else { ops->foc_set_speed((int32_t)rpm_tmp); ops->send_dbg_fmt("speed=%ld rpm\r\n> ", (long)ops->foc_get_speed()); }
    } else if (strcmp(line, "dump") == 0 || strcmp(line, "dump8") == 0) {
        CLI_PwmDump p;
        if (line[4] == '8') ops->pwm_dump8(&p); else ops->pwm_dump(&p);
        ops->send_telem(line[4] == '8' ? "@PWM8:DUMP:PSC=%lu:ARR=%lu:BDTR=0x%08lX:CR1=0x%08lX:CR2=0x%08lX:CCER=0x%08lX\r\n> " :
                         "@PWM:DUMP:PSC=%lu:ARR=%lu:BDTR=0x%08lX:CR1=0x%08lX:CR2=0x%08lX:CCER=0x%08lX\r\n> ",
                         (unsigned long)p.psc, (unsigned long)p.arr, (unsigned long)p.bdtr,
                         (unsigned long)p.cr1, (unsigned long)p.cr2, (unsigned long)p.ccer);
    } else if (strcmp(line, "dumpa") == 0) {
        uint32_t d[14]; ops->adc_diag(d);
        ops->send_telem("@ADUMP:SQR1=0x%08lX:CFGR=0x%08lX:SMPR1=0x%08lX:JSQR=0x%08lX:DIFSEL=0x%08lX:CR=0x%08lX:ISR=0x%08lX:DR=0x%04lX:JDR1=0x%04lX:JDR2=0x%04lX:JDR3=0x%04lX:JDR4=0x%04lX:ADC1_CR=0x%08lX:ADC1_ISR=0x%08lX\r\n> ",
                        (unsigned long)d[0],(unsigned long)d[1],(unsigned long)d[2],(unsigned long)d[3],
                        (unsigned long)d[4],(unsigned long)d[5],(unsigned long)d[6],(unsigned long)d[7],
                        (unsigned long)d[8],(unsigned long)d[9],(unsigned long)d[10],(unsigned long)d[11],
                        (unsigned long)d[12],(unsigned long)d[13]);

    } else if (strcmp(line, "pdump") == 0) {
        uint32_t d[22]; ops->pwm_full_dump(d);
        ops->send_telem("@PWM:FULL:SYS=%lu:CFGR=0x%08lX:T1:PSC=%u:ARR=%u:CCR=%u,%u,%u:BDTR=0x%08lX:CCER=0x%08lX:CR1=0x%08lX:CNT=%lu:T8:PSC=%u:ARR=%u:CCR=%u,%u,%u:BDTR=0x%08lX:CCER=0x%08lX:CR1=0x%08lX:CNT=%lu\r\n> ",
                        (unsigned long)d[0],(unsigned long)d[1],(unsigned)d[2],(unsigned)d[3],(unsigned)d[4],(unsigned)d[5],(unsigned)d[6],(unsigned long)d[7],(unsigned long)d[8],(unsigned long)d[9],(unsigned long)d[10],(unsigned)d[11],(unsigned)d[12],(unsigned)d[13],(unsigned)d[14],(unsigned)d[15],(unsigned long)d[16],(unsigned long)d[17],(unsigned long)d[18],(unsigned long)d[19]);
    } else if (strcmp(line, "sysinfo") == 0) {
        uint32_t s[4], c[4], h[2];
        ops->pwm_sysinfo(s); ops->adc_counts(c);
        /* uart_health может отсутствовать у старых интеграторов CLI_Ops —
         * печатаем нули, а не падаем по NULL. */
        if (ops->uart_health != 0) { ops->uart_health(h); }
        else { h[0] = 0u; h[1] = 0u; }
        ops->send_telem("@SYS:CLK=%lu:PSC=%lu:TCLK=%lu:PLLCFGR=0x%08lx:OVR=%lu:JEOS=%lu:TO=%lu:JQOVF=%lu:uart_drp=%lu:uart_trunc=%lu\r\n> ",
                        (unsigned long)s[0],(unsigned long)s[1],(unsigned long)s[2],(unsigned long)s[3],
                        (unsigned long)c[0],(unsigned long)c[1],(unsigned long)c[2],(unsigned long)c[3],
                        (unsigned long)h[0],(unsigned long)h[1]);
    } else if (strcmp(line, "regs") == 0) {
        uint32_t r[13] = {0};
        if (ops->dbg_regs != 0) { ops->dbg_regs(r); }
        ops->send_telem("@REG:ADC1_CR=0x%08lX:ADC2_CR=0x%08lX:TIM1_CR1=0x%08lX:TIM1_CR2=0x%08lX:ISER0=0x%08lX:ISER1=0x%08lX:T2_CCR1=%lu:T2_CCR2=%lu:T2_CCMR1=0x%08lX:T2_CCER=0x%08lX:T2_SMCR=0x%08lX:T2_CNT=%lu:T1_CNT=%lu\r\n> ",
                        (unsigned long)r[0],(unsigned long)r[1],(unsigned long)r[2],(unsigned long)r[3],(unsigned long)r[4],(unsigned long)r[5],
                        (unsigned long)r[6],(unsigned long)r[7],(unsigned long)r[8],(unsigned long)r[9],(unsigned long)r[10],(unsigned long)r[11],(unsigned long)r[12]);
    } else if (sscanf(line, "pp=%u", &u1) == 1) {
        if (u1 < 1u || u1 > 24u) send_text(ops, "err: pole pairs must be 1..24\r\n> ");
        else if (ops->foc_is_running() || ops->vf_is_running() || bldc6_busy(ops)) send_text(ops, "err: stop FOC/Vf first\r\n> ");
        else if (ops->foc_set_pole_pairs((uint8_t)u1) == 0) {
            CLI_MotorParams p; ops->motor_get(&p); p.pairs = (int32_t)u1; ops->motor_set(&p);
            ops->send_telem("pole_pairs=%u\r\n> ", u1);
        } else send_text(ops, "err: pole pairs not applied\r\n> ");
    } else if (sscanf(line, "vdc=%u", &u1) == 1) {
        if (u1 < 10u || u1 > 400u) send_text(ops, "err: VDC must be 10..400 V\r\n> ");
        else if (ops->foc_set_vdc_mv((int32_t)u1 * 1000) == 0)
            ops->send_telem("@VDC:OK:%lu mV (VBUS measured=%ld mV)\r\n> ", (unsigned long)u1 * 1000, (long)ops->foc_vbus_mv());
        else send_text(ops, "err: VDC not set\r\n> ");
    } else if (sscanf(line, "fwbase=%u", &u1) == 1) {
        if (u1 < 100u || u1 > 5000u) send_text(ops, "err: FW base speed must be 100..5000 rpm\r\n> ");
        else if (ops->foc_set_base_speed((int32_t)u1) == 0) ops->send_telem("fw_base_speed=%u rpm\r\n> ", u1);
        else send_text(ops, "err: can't set base speed\r\n> ");
    } else if (sscanf(line, "dt=%u", &u1) == 1) {
        if (u1 > 12700u) send_text(ops, "err: max 12700 ns\r\n> ");
        else if (ops->pwm_set_deadtime(u1) != 0) send_text(ops, "err: PWM running — stop FOC/Vf first\r\n> ");
        else ops->send_telem("@PWM:DT=%u ns (DTG=%lu)\r\n> ", u1, (unsigned long)ops->pwm_deadtime_reg());
    } else if (strcmp(line, "curve") == 0) {
        ops->autotune_print_curve(); send_text(ops, "\r\n> ");
    } else if (strcmp(line, "params") == 0) {
        ops->autotune_print_params(); ops->send_telem("@AP:%d\r\n> ", ops->foc_params_applied());
    } else if (strcmp(line, "irot") == 0 || strcmp(line, "inertia") == 0) {
        if (bldc6_busy(ops)) {
            send_text(ops, "err: stop BLDC (b6 stop) first\r\n> ");
        } else {
            int8_t rc = ops->autotune_run(line[0] == 'i' && line[1] == 'r' ? CLI_AT_IROT : CLI_AT_INERTIA);
            send_text(ops, rc == 0 ? (line[1] == 'r' ? "@IROT:OK\r\n> " : "@INERTIA:OK\r\n> ") :
                                      (line[1] == 'r' ? "@IROT:FAIL\r\n> " : "@INERTIA:FAIL\r\n> "));
        }
    } else if (strcmp(line, "ch") == 0 || strcmp(line, "chu") == 0 || strcmp(line, "chv") == 0 || strcmp(line, "chw") == 0) {
        CLI_AutotuneKind k = strcmp(line, "ch") == 0 ? CLI_AT_CH : (line[2] == 'u' ? CLI_AT_CHU : line[2] == 'v' ? CLI_AT_CHV : CLI_AT_CHW);
        int8_t rc = run_at(ops, k, 0u);
        if (k == CLI_AT_CH) send_text(ops, rc == 0 ? "@AT:CH:OK\r\n> " : "@AT:CH:FAIL\r\n> ");
        else if (rc == 0) ops->send_telem("@AT:CH%c:OK\r\n> ", line[2]);
        else send_text(ops, "@AT:CHP:FAIL\r\n> ");
    } else if (strcmp(line, "iv") == 0 || strcmp(line, "pairs") == 0 || strcmp(line, "oew") == 0 || strcmp(line, "rr") == 0 || strcmp(line, "noload") == 0 || strcmp(line, "scope") == 0 || strcmp(line, "lspos") == 0 || strcmp(line, "idle") == 0 || strcmp(line, "tr") == 0) {
        CLI_AutotuneKind k = CLI_AT_IV; int8_t rc;
        if (strcmp(line, "pairs") == 0) k = CLI_AT_PAIRS;
        else if (strcmp(line, "oew") == 0) k = CLI_AT_OEW;
        else if (strcmp(line, "rr") == 0) k = CLI_AT_RR;
        else if (strcmp(line, "noload") == 0) k = CLI_AT_NOLOAD;
        else if (strcmp(line, "scope") == 0) k = CLI_AT_SCOPE;
        else if (strcmp(line, "lspos") == 0) k = CLI_AT_LSPOS;
        else if (strcmp(line, "idle") == 0) k = CLI_AT_IDLE;
        else if (strcmp(line, "tr") == 0) k = CLI_AT_TR;
        rc = run_at(ops, k, (uint8_t)(k >= CLI_AT_OEW));
        if (k == CLI_AT_IV) send_text(ops, rc == 0 ? "@AT:IV:OK\r\n> " : "@AT:IV:FAIL\r\n> ");
        else if (k == CLI_AT_PAIRS) send_text(ops, rc == 0 ? "@AT:PAIRS:RESULT_OK\r\n> " : "@AT:PAIRS:RESULT_FAIL\r\n> ");
        else if (k == CLI_AT_OEW) send_text(ops, rc == 0 ? "@AT:OEW:RESULT_OK\r\n> " : rc == -5 ? "@AT:OEW:ABORTED\r\n> " : "@AT:OEW:RESULT_FAIL\r\n> ");
        else if (k == CLI_AT_RR) send_text(ops, rc == 0 ? "@AT:RR:RESULT_OK\r\n> " : rc == -6 ? "@AT:RR:ABORTED\r\n> " : "@AT:RR:RESULT_FAIL\r\n> ");
        else if (k == CLI_AT_NOLOAD) send_text(ops, rc == 0 ? "@AT:NOLOAD:RESULT_OK\r\n> " : rc == -6 ? "@AT:NOLOAD:ABORTED\r\n> " : "@AT:NOLOAD:RESULT_FAIL\r\n> ");
        else if (k == CLI_AT_SCOPE) send_text(ops, rc == 0 ? "@SCOPE:RESULT_OK\r\n> " : "@SCOPE:RESULT_FAIL\r\n> ");
        else if (k == CLI_AT_LSPOS) send_text(ops, rc == 0 ? "@AT:LSPOS:RESULT_OK\r\n> " : rc == -5 ? "@AT:LSPOS:ABORTED\r\n> " : "@AT:LSPOS:RESULT_FAIL\r\n> ");
        else if (k == CLI_AT_TR) send_text(ops, rc == 0 ? "@AT:TR:RESULT_OK\r\n> " : rc == -6 ? "@AT:TR:ABORTED\r\n> " : "@AT:TR:RESULT_FAIL\r\n> ");
        else send_text(ops, rc == 0 ? "@IDLE:OK\r\n> " : rc == -5 ? "@IDLE:ABORTED\r\n> " : "@IDLE:FAIL\r\n> ");
    } else if (strcmp(line, "abort") == 0) {
        if (ops->autotune_abort_set != 0) ops->autotune_abort_set(1u);
        send_text(ops, "abort requested\r\n> ");
    } else if (sscanf(line, "pi=%u", &u1) == 1) {
        ops->autotune_calc_pi((int32_t)u1); send_text(ops, "> ");
    } else if (sscanf(line, "mp=%d,%d,%d,%d,%d,%d,%d,%d", &a1,&a2,&a3,&a4,&a5,&a6,&a7,&a8) >= 2) {
        CLI_MotorParams p; int rc; int32_t kp, ki, lsig;
        ops->motor_get(&p); p.rs = a1; p.ls = a2;
        if (a3 > 0) p.rr = a3;
        if (a4 > 0) p.lm = a4;
        if (a5 > 0) p.tr = a5;
        if (a6 > 0) p.ke = a6;
        if (a7 > 0) p.pairs = a7;
        if (a8 > 0) p.inertia = a8;
        p.measured_mask |= AT_VALID_RS | AT_VALID_LS;
        if (a3 > 0) p.measured_mask |= AT_VALID_RR;
        if (a4 > 0) p.measured_mask |= AT_VALID_LM;
        if (a5 > 0) p.measured_mask |= AT_VALID_TR_MANUAL;
        if (a6 > 0) p.measured_mask |= AT_VALID_KE;
        if (a7 > 0) p.measured_mask |= AT_VALID_PAIRS;
        if (a8 > 0) p.measured_mask |= AT_VALID_J;
        ops->motor_set(&p); rc = ops->foc_set_params(a1, a2, ops->foc_vbus_mv());
        if (rc == 0) { if (a7 >= 1 && a7 <= 24) (void)ops->foc_set_pole_pairs((uint8_t)a7); ops->foc_get_params(0, 0, &kp, &ki); lsig = ops->foc_sigma_l(); ops->send_telem("@MP:OK:Rs=%d:Ls=%d:Rr=%d:Lm=%d:Tr=%d:Ke=%d:p=%d:J=%d:Kp=%d:Ki=%d:Lsig=%d:AP=1\r\n> ", a1,a2,a3,a4,a5,a6,a7,a8,kp,ki,lsig); }
        else ops->send_telem("@MP:ERROR:%d\r\n> ", rc);
    } else if (line[0] == 's' && line[1] == 'v' && line[2] == 'c' && line[3] == '=') {
        int su = 0, sv = 0, sw = 0, sms = 0;
        if (bldc6_busy(ops)) {
            send_text(ops, "err: stop BLDC (b6 stop) first\r\n> ");
        } else if (sscanf(line + 4, "%d,%d,%d,%d", &su, &sv, &sw, &sms) == 4) {
            (void)Autotune_ServiceVector((uint16_t)su, (uint16_t)sv, (uint16_t)sw, (int32_t)sms);
        } else {
            send_text(ops, "err: svc=<u>,<v>,<w>,<ms>\r\n> ");
        }
    } else if (sscanf(line, "pv=%d,%d", &a1, &a2) == 2) {
        if (bldc6_busy(ops)) send_text(ops, "err: stop BLDC (b6 stop) first\r\n> ");
        else (void)Autotune_ProbeDuty((uint16_t)a1, (int32_t)a2);
    } else if (sscanf(line, "hold=%d,%d", &a1, &a2) == 2) {
        if (bldc6_busy(ops)) send_text(ops, "err: stop BLDC (b6 stop) first\r\n> ");
        else (void)Autotune_HoldVector((uint16_t)a1, (int32_t)a2);
    } else if (sscanf(line, "trm=%d", &a1) == 1) {
        CLI_MotorParams p;
        ops->motor_get(&p);
        if (a1 > 0) {
            p.tr = a1;
            p.measured_mask |= AT_VALID_TR;
            p.measured_mask &= ~AT_VALID_TR_MANUAL;
            ops->motor_set(&p);
        }
        ops->send_telem("@TRM:OK:Tr=%d:mask=0x%08lX\r\n> ", p.tr, (unsigned long)p.measured_mask);
    } else if (strcmp(line, "mpapply") == 0) {
        CLI_MotorParams p; int rc; int32_t kp, ki, lsig;
        ops->motor_get(&p); rc = ops->foc_set_params(p.rs, p.ls, ops->foc_vbus_mv());
        if (rc == 0) { if (p.pairs >= 1 && p.pairs <= 24) (void)ops->foc_set_pole_pairs((uint8_t)p.pairs); ops->foc_get_params(0,0,&kp,&ki); lsig=ops->foc_sigma_l(); ops->send_telem("@MPAPPLY:OK:Rs=%ld:Ls=%ld:Rr=%ld:Lm=%ld:Tr=%ld:p=%d:Kp=%ld:Ki=%ld:Lsig=%ld:AP=1\r\n> ",(long)p.rs,(long)p.ls,(long)p.rr,(long)p.lm,(long)p.tr,(int)p.pairs,(long)kp,(long)ki,(long)lsig); }
        else ops->send_telem("@MPAPPLY:ERROR:%d\r\n> ", rc);
    } else if (strcmp(line, "piapply") == 0) {
        int32_t kp, ki, bw; int rc = ops->autotune_last_pi(&kp,&ki,&bw);
        if (rc == 0) { rc=ops->foc_set_pi(kp,ki); if(rc==0) ops->send_telem("@PI:APPLIED:Kp=%ld:Ki=%ld:AP=1\r\n> ",(long)kp,(long)ki); else ops->send_telem("@PI:ERROR:%d\r\n> ",rc); }
        else send_text(ops,"@PI:ERROR:NOT_CALCULATED\r\n> ");
    } else if (strcmp(line, "stats") == 0) { ops->autotune_print_stats(); send_text(ops, "> ");
    } else if (sscanf(line, "i=%d,%d", &a1, &a2) == 2) { ops->foc_set_current(a1,a2); ops->send_telem("@I:OK:Id=%ld:Iq=%ld\r\n> ",(long)a1,(long)a2);
    } else if (strncmp(line, "run=", 4) == 0) {
        const char *id = line + 4;
        size_t n = strlen(id);
        bool valid = (n > 0u && n < sizeof(state->run_id));
        size_t i;
        for (i = 0u; valid && i < n; ++i) {
            const unsigned char ch = (unsigned char)id[i];
            if (!((ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') ||
                  (ch >= '0' && ch <= '9') || ch == '-' || ch == '_' || ch == '.')) {
                valid = false;
            }
        }
        if (!valid) {
            send_text(ops, "err: run id must be 1..23 chars [A-Za-z0-9_.-]\r\n> ");
        } else {
            memcpy(state->run_id, id, n);
            state->run_id[n] = '\0';
            ops->send_telem("@RUN:ID=%s\r\n> ", state->run_id);
        }
    } else if (sscanf(line, "vf=%d", &a1) == 1) {
        if (a1 == 0) { ops->vf_stop(); state->vflog_period_ms=0u; ops->trig_low(); send_text(ops,"V/f stopped\r\n> "); }
        else if (a1 < -5000 || a1 > 5000) send_text(ops,"err: rpm range -5000..+5000\r\n> ");
        else if (ops->fault_is_active()) send_text(ops,"FAULT! send 'f' to clear\r\n> ");
        else { int rc; uint32_t tick; if (ops->bldc6_stop != 0) ops->bldc6_stop(); ops->foc_stop(); ops->trig_high(); tick=ops->tick_ms(); rc=ops->vf_start(a1); if(rc != 0) { ops->send_telem("V/f blocked: rc=%d (sample context unverified)\r\n> ",rc); state->vflog_period_ms=0u; ops->trig_low(); return 1; } if(state->vflog_period_ms==0u) state->vflog_period_ms=CLI_VFLOG_DEFAULT_PERIOD_MS; state->vflog_last_ms=ops->tick_ms(); ops->send_telem("V/f started: %d rpm\r\n@TRIG:tick=%lu\r\n> ",a1,(unsigned long)tick); }
    } else if (sscanf(line, "vflog=%u", &u1) == 1) {
        if(u1==0u) { state->vflog_period_ms=0u; send_text(ops,"vflog stopped\r\n> "); }
        else if(u1>=10u && u1<=1000u) { state->vflog_period_ms=u1; state->vflog_last_ms=ops->tick_ms(); ops->send_telem("vflog started: %u ms\r\n> ",u1); }
        else send_text(ops,"err: N must be 0 or 10..1000\r\n> ");
    } else if (strcmp(line,"vf?")==0) {
        CLI_VfStatus v; ops->vf_status(&v); ops->send_telem("@VF:target=%ld:meas=%ld:fe=%ld:fslip=%ld:vmag=%ld\r\n> ",(long)v.target,(long)v.measured,(long)v.fe,(long)v.slip,(long)v.vmag);
    } else if (strcmp(line,"enc")==0) {
        CLI_EncoderStatus e; ops->encoder_status(&e); ops->send_telem("@ENC:angle=%u:speed=%ld:period_us=%lu:pulse_us=%lu:err=%u:bad=%lu\r\n> ",(unsigned)e.angle,(long)e.speed,(unsigned long)e.period,(unsigned long)e.pulse,(unsigned)e.error,(unsigned long)e.bad);
    } else if (sscanf(line,"vfk=%d,%d",&a1,&a2)==2) {
        CLI_VfStatus v; ops->vf_set_params(a1,a2); ops->vf_status(&v); ops->send_telem("V/f params: boost=%ld%% rated=%ldHz\r\n> ",(long)v.boost,(long)v.rated);
    } else if (strcmp(line, "b6?") == 0 && ops->bldc6_status != 0) {
        CLI_Bldc6Status s;
        ops->bldc6_status(&s);
        ops->send_telem("@BLDC6:RUN=%u:MODE=%u:STATE=%u:SEC=%u:MASK=%u:DIR=%d:DUTY=%u/%u:FE=%ld/%ld:ILIM=%ld:IPK=%ld:FAIL=%u\r\n> ",
                        (unsigned)s.running, (unsigned)s.mode, (unsigned)s.state,
                        (unsigned)s.sector, (unsigned)s.phase_mask, (int)s.direction,
                        (unsigned)s.eff_duty_permille, (unsigned)s.target_duty_permille,
                        (long)s.cur_fe_hz, (long)s.target_fe_hz,
                        (long)s.i_limit_ma, (long)s.i_peak_ma, (unsigned)s.fail_reason);
    } else if (strcmp(line, "b6 stop") == 0 && ops->bldc6_stop != 0) {
        ops->bldc6_stop();
        ops->send_telem("@BLDC6:STOPPED\r\n> ");
    } else if (sscanf(line, "b6 ol %d %d", &a1, &a2) == 2 && ops->bldc6_start_ol != 0) {
        if (ops->fault_is_active()) send_text(ops, "FAULT! send 'f' to clear\r\n> ");
        else if (a2 <= 0 || a2 > 50) send_text(ops, "err: duty_pct 1..50\r\n> ");
        else {
            int rc;
            ops->foc_stop(); ops->vf_stop();
            rc = ops->bldc6_start_ol(a1, (uint16_t)(a2 * 10));
            if (rc == 0) ops->send_telem("@BLDC6:START:OK:mode=OL:fe=%d:duty=%d%%\r\n> ", a1, a2);
            else ops->send_telem("@BLDC6:START:FAIL:rc=%d\r\n> ", rc);
        }
    } else if (sscanf(line, "b6 enc %d", &a1) == 1 && ops->bldc6_start_enc != 0) {
        if (ops->fault_is_active()) send_text(ops, "FAULT! send 'f' to clear\r\n> ");
        else if (a1 <= 0 || a1 > 50) send_text(ops, "err: duty_pct 1..50\r\n> ");
        else {
            int rc;
            ops->foc_stop(); ops->vf_stop();
            rc = ops->bldc6_start_enc((uint16_t)(a1 * 10));
            if (rc == 0) ops->send_telem("@BLDC6:START:OK:mode=ENC:duty=%d%%\r\n> ", a1);
            else ops->send_telem("@BLDC6:START:FAIL:rc=%d\r\n> ", rc);
        }
    } else if (sscanf(line, "b6 d %d", &a1) == 1 && ops->bldc6_set_duty != 0) {
        if (a1 < 0 || a1 > 50 || ops->bldc6_set_duty((uint16_t)(a1 * 10)) != 0)
            send_text(ops, "err: duty out of range\r\n> ");
        else ops->send_telem("@BLDC6:DUTY:OK:%d%%\r\n> ", a1);
    } else if (sscanf(line, "b6 f %d", &a1) == 1 && ops->bldc6_set_fe != 0) {
        if (ops->bldc6_set_fe(a1) != 0) send_text(ops, "err: fe out of range\r\n> ");
        else ops->send_telem("@BLDC6:FE:OK:%dHz\r\n> ", a1);
    } else if (sscanf(line, "b6 ilim %d", &a1) == 1 && ops->bldc6_set_ilim != 0) {
        if (ops->bldc6_set_ilim(a1) != 0) send_text(ops, "err: ilim 500..20000 mA\r\n> ");
        else ops->send_telem("@BLDC6:ILIM:OK:%dmA\r\n> ", a1);
    } else if (sscanf(line, "b6 dir %d", &a1) == 1 && ops->bldc6_set_dir != 0) {
        if ((a1 != 1 && a1 != -1) || ops->bldc6_set_dir((int8_t)a1) != 0)
            send_text(ops, "err: dir must be 1 or -1 while stopped\r\n> ");
        else ops->send_telem("@BLDC6:DIR:OK:%d\r\n> ", a1);
    } else { send_text(ops, "unknown\r\n> "); return 0; }
    return 1;
}
