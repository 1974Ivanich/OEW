from __future__ import annotations

import importlib
from pathlib import Path

from tools.hwt_target import (Backend, Target, VERDICT_NOT_EVALUATED,
                              load_scenario, run_case)

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = ROOT / "tests" / "target" / "hw_cordic_trace.py"
REASON = ("NOT_EVALUATED: requires safety.no_hv_confirmed=true and "
          "safety.allow_injections=true (no-HV stand)")


class _WriteRecorder(Backend):
    def __init__(self) -> None:
        self.reads: list[tuple[int, int]] = []
        self.writes: list[tuple[int, bytes]] = []

    def target_info(self) -> dict:
        return {"simulated": False}

    def read_memory(self, addr: int, size: int) -> bytes:
        self.reads.append((addr, size))
        return bytes(size)

    def write_memory(self, addr: int, data: bytes) -> None:
        self.writes.append((addr, data))


def test_unconfirmed_no_hv_returns_not_evaluated_before_target_access() -> None:
    importlib.import_module("tools.hwt_stm32g4")
    meta, scenario = load_scenario(SCENARIO)["HW_CORDIC_TRACE"]
    backend = _WriteRecorder()
    target = Target(backend, meta, allow_injections=True, no_hv_confirmed=False)

    result = run_case(meta, scenario, target)

    assert result.verdict == VERDICT_NOT_EVALUATED
    assert result.notes == [REASON]
    assert backend.reads == []
    assert backend.writes == []
