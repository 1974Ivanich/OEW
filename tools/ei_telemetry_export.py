"""Export OEW UART telemetry (@FOC:...) or @SCOPE:CSV logs to Edge Impulse format.

Supports:
  - Edge Impulse Data Acquisition JSON (v1, optional HS256 HMAC signature)
  - Edge Impulse CSV (timestamp + numeric sensor columns)
  - Sliding-window slicing (--window-samples / --stride-samples)

Pure Python standard library only; no external dependencies required.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import json
import math
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

FOC_SENSORS: tuple[tuple[str, str], ...] = (
    ("I1", "mA"),
    ("I2", "mA"),
    ("Ires", "mA"),
    ("Id", "mA"),
    ("Iq", "mA"),
    ("VBUS", "mV"),
    ("SPD", "rpm"),
    ("vd", "q15"),
    ("vq", "q15"),
)

SCOPE_SENSORS: tuple[tuple[str, str], ...] = (
    ("i1_mA", "mA"),
    ("i2_mA", "mA"),
    ("ires_mA", "mA"),
    ("vbus_mV", "mV"),
    ("duty", "raw"),
)


@dataclass(frozen=True)
class TelemetryDataset:
    source_kind: str  # "foc" or "scope"
    sensors: tuple[tuple[str, str], ...]
    timestamps_ms: tuple[float, ...]
    values: tuple[tuple[float, ...], ...]

    @property
    def interval_ms(self) -> float:
        if len(self.timestamps_ms) < 2:
            raise ValueError("need at least 2 samples to compute interval_ms")
        diffs = [
            self.timestamps_ms[i + 1] - self.timestamps_ms[i]
            for i in range(len(self.timestamps_ms) - 1)
        ]
        if any(d <= 0.0 or not math.isfinite(d) for d in diffs):
            raise ValueError("timestamps must be strictly increasing and finite")
        return float(statistics.median(diffs))


def _parse_foc_line(line: str) -> dict[str, str] | None:
    s = line.strip()
    if not s.startswith("@FOC:"):
        return None
    fields: dict[str, str] = {}
    for token in s[len("@FOC:"):].split(":"):
        if "=" not in token:
            continue
        key, val = token.split("=", 1)
        fields[key] = val
    return fields


def parse_foc_lines(
    lines: Iterable[str],
    *,
    drop_fault: bool = True,
    drop_stale: bool = True,
) -> TelemetryDataset:
    timestamps_ms: list[float] = []
    rows: list[tuple[float, ...]] = []
    for line in lines:
        fields = _parse_foc_line(line)
        if fields is None:
            continue
        if drop_fault and int(fields.get("FAULT", "0")) != 0:
            continue
        if drop_stale and int(fields.get("stale", "0")) != 0:
            continue
        t_ms = float(fields["t"])
        row = tuple(float(fields[name]) for name, _ in FOC_SENSORS)
        if not math.isfinite(t_ms) or not all(math.isfinite(v) for v in row):
            raise ValueError("non-finite value in @FOC telemetry")
        timestamps_ms.append(t_ms)
        rows.append(row)
    if len(rows) < 2:
        raise ValueError("fewer than 2 valid @FOC frames parsed")
    ds = TelemetryDataset(
        source_kind="foc",
        sensors=FOC_SENSORS,
        timestamps_ms=tuple(timestamps_ms),
        values=tuple(rows),
    )
    _ = ds.interval_ms  # validate strict monotonicity
    return ds


def parse_scope_csv_lines(lines: Iterable[str]) -> TelemetryDataset:
    timestamps_ms: list[float] = []
    rows: list[tuple[float, ...]] = []
    header: list[str] | None = None
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        if s.startswith("@SCOPE:CSV:"):
            s = s[len("@SCOPE:CSV:"):]
        parts = [p.strip() for p in s.split(",")]
        if header is None and "time_us" in parts:
            header = parts
            continue
        if header is None:
            continue
        if len(parts) < len(header):
            continue
        rec = dict(zip(header, parts))
        t_ms = float(rec["time_us"]) / 1000.0
        row = tuple(float(rec[name]) for name, _ in SCOPE_SENSORS)
        if not math.isfinite(t_ms) or not all(math.isfinite(v) for v in row):
            raise ValueError("non-finite value in @SCOPE:CSV telemetry")
        timestamps_ms.append(t_ms)
        rows.append(row)
    if len(rows) < 2:
        raise ValueError("fewer than 2 valid @SCOPE:CSV rows parsed")
    ds = TelemetryDataset(
        source_kind="scope",
        sensors=SCOPE_SENSORS,
        timestamps_ms=tuple(timestamps_ms),
        values=tuple(rows),
    )
    _ = ds.interval_ms
    return ds


def slice_dataset(
    ds: TelemetryDataset,
    window_samples: int,
    stride_samples: int,
) -> list[TelemetryDataset]:
    if window_samples < 2:
        raise ValueError("window_samples must be >= 2")
    if stride_samples < 1:
        raise ValueError("stride_samples must be >= 1")
    out: list[TelemetryDataset] = []
    n = len(ds.values)
    for start in range(0, n - window_samples + 1, stride_samples):
        end = start + window_samples
        out.append(
            TelemetryDataset(
                source_kind=ds.source_kind,
                sensors=ds.sensors,
                timestamps_ms=ds.timestamps_ms[start:end],
                values=ds.values[start:end],
            )
        )
    return out


def build_ei_json(
    ds: TelemetryDataset,
    *,
    device_name: str = "OEW-BENCH",
    device_type: str = "OEW-STM32G474RE",
    hmac_key: str | None = None,
) -> dict:
    """Build an Edge Impulse Data Acquisition v1 JSON document."""
    protected = {
        "ver": "v1",
        "alg": "HS256" if hmac_key else "none",
    }
    payload = {
        "device_name": device_name,
        "device_type": device_type,
        "interval_ms": ds.interval_ms,
        "sensors": [{"name": name, "units": units} for name, units in ds.sensors],
        "values": [list(row) for row in ds.values],
    }
    if hmac_key:
        empty_sig = "0" * 64
        doc = {
            "protected": protected,
            "signature": empty_sig,
            "payload": payload,
        }
        encoded = json.dumps(doc, separators=(",", ":")).encode("utf-8")
        sig = hmac.new(hmac_key.encode("utf-8"), encoded, hashlib.sha256).hexdigest()
        doc["signature"] = sig
        return doc
    return {
        "protected": protected,
        "signature": "",
        "payload": payload,
    }


def encode_ei_json(
    ds: TelemetryDataset,
    *,
    device_name: str = "OEW-BENCH",
    device_type: str = "OEW-STM32G474RE",
    hmac_key: str | None = None,
) -> str:
    """Serialize Edge Impulse Data Acquisition v1 JSON using exact signed bytes."""
    doc = build_ei_json(
        ds,
        device_name=device_name,
        device_type=device_type,
        hmac_key=hmac_key,
    )
    if hmac_key:
        # Must match the exact compact serialization used when computing HMAC.
        return json.dumps(doc, separators=(",", ":")) + "\n"
    return json.dumps(doc, indent=2) + "\n"


def write_ei_csv(ds: TelemetryDataset, path: Path) -> None:
    t0 = ds.timestamps_ms[0]
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["timestamp"] + [name for name, _ in ds.sensors])
        for t_ms, row in zip(ds.timestamps_ms, ds.values):
            writer.writerow([f"{t_ms - t0:.6f}"] + [f"{v:.6g}" for v in row])


def _detect_and_parse(
    lines: Sequence[str],
    fmt: str,
    drop_fault: bool,
    drop_stale: bool,
) -> TelemetryDataset:
    if fmt == "foc":
        return parse_foc_lines(lines, drop_fault=drop_fault, drop_stale=drop_stale)
    if fmt == "scope":
        return parse_scope_csv_lines(lines)
    if any(line.lstrip().startswith("@FOC:") for line in lines):
        return parse_foc_lines(lines, drop_fault=drop_fault, drop_stale=drop_stale)
    return parse_scope_csv_lines(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert OEW @FOC / @SCOPE:CSV logs to Edge Impulse JSON or CSV."
    )
    parser.add_argument("input", type=Path, help="Input UART log or CSV file")
    parser.add_argument("-o", "--output", type=Path, required=True, help="Output file or directory (with --window-samples)")
    parser.add_argument("--input-format", choices=("auto", "foc", "scope"), default="auto")
    parser.add_argument("--output-format", choices=("json", "csv"), default="json")
    parser.add_argument("--label", default="nominal", help="Label prefix for sliced window filenames")
    parser.add_argument("--device-name", default="OEW-BENCH")
    parser.add_argument("--device-type", default="OEW-STM32G474RE")
    parser.add_argument("--hmac-key", default=None, help="Optional Edge Impulse HMAC key (HS256)")
    parser.add_argument("--keep-fault", action="store_true", help="Do not filter FAULT!=0 @FOC frames")
    parser.add_argument("--keep-stale", action="store_true", help="Do not filter stale!=0 @FOC frames")
    parser.add_argument("--window-samples", type=int, default=0, help="Split into sliding windows of N samples")
    parser.add_argument("--stride-samples", type=int, default=0, help="Stride between windows (default: window-samples)")
    args = parser.parse_args(argv)

    lines = args.input.read_text(encoding="utf-8", errors="replace").splitlines()
    ds = _detect_and_parse(
        lines,
        fmt=args.input_format,
        drop_fault=not args.keep_fault,
        drop_stale=not args.keep_stale,
    )

    if args.window_samples > 0:
        stride = args.stride_samples if args.stride_samples > 0 else args.window_samples
        windows = slice_dataset(ds, args.window_samples, stride)
        if not windows:
            raise SystemExit("no complete windows produced")
        args.output.mkdir(parents=True, exist_ok=True)
        ext = "json" if args.output_format == "json" else "csv"
        for idx, win in enumerate(windows):
            out_path = args.output / f"{args.label}.{idx:04d}.{ext}"
            if args.output_format == "json":
                text = encode_ei_json(
                    win,
                    device_name=args.device_name,
                    device_type=args.device_type,
                    hmac_key=args.hmac_key,
                )
                out_path.write_text(text, encoding="utf-8")
            else:
                write_ei_csv(win, out_path)
    else:
        if args.output_format == "json":
            text = encode_ei_json(
                ds,
                device_name=args.device_name,
                device_type=args.device_type,
                hmac_key=args.hmac_key,
            )
            args.output.write_text(text, encoding="utf-8")
        else:
            write_ei_csv(ds, args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
