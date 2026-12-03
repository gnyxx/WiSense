#!/usr/bin/env python3
"""Describe CSI signal quality without treating unlabeled captures as results."""

from __future__ import annotations

import argparse
import json
import math
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from prepare_dataset import FEATURE_WINDOW_SECONDS, packet_features

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "data" / "raw"
DEFAULT_OUTPUT = ROOT / "outputs" / "telemetry_diagnostics.md"


def quantiles(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"median": None, "p90": None, "p99": None}
    ordered = sorted(values)

    def at(fraction: float) -> float:
        position = (len(ordered) - 1) * fraction
        lower = math.floor(position)
        upper = math.ceil(position)
        if lower == upper:
            return ordered[lower]
        return ordered[lower] * (upper - position) + ordered[upper] * (position - lower)

    return {"median": statistics.median(ordered), "p90": at(0.90), "p99": at(0.99)}


def diagnose(path: Path) -> dict:
    snapshot_size = path.stat().st_size
    packets: dict[str, list[tuple[float, dict[str, float]]]] = defaultdict(list)
    labels: dict[str, set[str]] = defaultdict(set)
    parsed_records = 0
    unusable_csi = 0
    malformed = 0
    invalid_prefix = 0
    with path.open("rb") as stream:
        stream.seek(max(0, snapshot_size - 1))
        final_byte = stream.read(1) if snapshot_size else b""
        complete_bytes = snapshot_size
        if snapshot_size and final_byte != b"\n":
            end = snapshot_size
            while end:
                start = max(0, end - 65536)
                stream.seek(start)
                block = stream.read(end - start)
                newline = block.rfind(b"\n")
                if newline >= 0:
                    complete_bytes = start + newline + 1
                    break
                end = start
            else:
                complete_bytes = 0
        stream.seek(0)
        remaining = complete_bytes
        while remaining:
            line = stream.readline(remaining)
            if not line:
                break
            remaining -= len(line)
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("record is not an object")
                parsed_records += 1
                invalid_prefix += bool(row.get("first_word_invalid", False))
                feature = packet_features(row)
                if feature is None:
                    unusable_csi += 1
                    continue
                stamp = datetime.fromisoformat(str(row["received"]).replace("Z", "+00:00")).timestamp()
                node = str(row.get("node", "unknown"))
                packets[node].append((stamp, feature))
                labels[node].add(str(row.get("label", "unlabeled")))
            except (json.JSONDecodeError, ValueError, KeyError, TypeError):
                malformed += 1

    nodes = []
    all_times = []
    for index, (node, rows) in enumerate(sorted(packets.items()), start=1):
        rows.sort(key=lambda item: item[0])
        times = [stamp for stamp, _ in rows]
        all_times.extend(times)
        anchor = min(times)
        windows: dict[int, list[float]] = defaultdict(list)
        for stamp, feature in rows:
            window = int((stamp - anchor) // FEATURE_WINDOW_SECONDS)
            windows[window].append(feature["amplitude_mean"])
        packet_amplitude = [feature["amplitude_mean"] for _, feature in rows]
        packet_cv = [feature["amplitude_cv"] for _, feature in rows]
        packet_spread = [feature["subcarrier_spread"] for _, feature in rows]
        window_stats = [statistics.fmean(values) for values in windows.values() if values]
        within_window_cv = []
        multi_packet_windows = 0
        for values in windows.values():
            if len(values) > 1:
                multi_packet_windows += 1
                mean = statistics.fmean(values)
                within_window_cv.append(statistics.pstdev(values) / mean if mean else 0.0)
        nodes.append({
            "name": f"receiver_{index}",
            "packets": len(rows),
            "labels": sorted(labels[node]),
            "amplitude_mean": quantiles(packet_amplitude),
            "amplitude_cv": quantiles(packet_cv),
            "subcarrier_spread": quantiles(packet_spread),
            "window_amplitude_mean": quantiles(window_stats),
            "within_window_cv": quantiles(within_window_cv),
            "windows": len(windows),
            "multi_packet_windows": multi_packet_windows,
        })
    duration = max(all_times) - min(all_times) if len(all_times) > 1 else 0.0
    return {
        "file": path.name,
        "snapshot_bytes": snapshot_size,
        "complete_record_bytes": complete_bytes,
        "parsed_records": parsed_records,
        "packets": sum(len(rows) for rows in packets.values()),
        "unusable_csi": unusable_csi,
        "malformed": malformed,
        "invalid_prefix_packets": invalid_prefix,
        "duration_seconds": duration,
        "nodes": nodes,
    }


def render(result: dict) -> str:
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    lines = [
        "# WiSense telemetry diagnostics",
        "",
        f"Generated: {now}",
        "",
        "**Scope:** Descriptive CSI and transport diagnostics only. This report does not estimate occupancy, movement, people count, or model accuracy. Unlabeled setup packets are not experiment results.",
        "",
        f"- Capture: `{result['file']}`",
        f"- Complete JSON records: {result['parsed_records']:,}; usable CSI packets: {result['packets']:,}; unusable CSI records: {result['unusable_csi']:,}; malformed records: {result['malformed']:,}",
        f"- CSI invalid-prefix flag set: {result['invalid_prefix_packets']:,} records",
        f"- Receivers: {len(result['nodes'])}; duration: {result['duration_seconds']:.1f} s",
        "",
        "Amplitude uses the cleaned, interleaved CSI I/Q samples. `Amplitude CV` summarizes variation within a packet; `within-window CV` summarizes variation among packet means in each fixed two-second window. Subcarrier spread is the difference between the highest and lowest of 16 equal CSI bands.",
        "",
        "| Receiver | Packets | Labels in capture | Packet amplitude median / p90 | Window amplitude median / p90 | Packet CV median / p90 | Subcarrier spread median / p90 | 2-second windows (multi-packet) | Within-window CV median / p90 |",
        "|---|---:|---|---:|---:|---:|---:|---:|---:|",
    ]
    for node in result["nodes"]:
        amp = node["amplitude_mean"]
        window_amp = node["window_amplitude_mean"]
        cv = node["amplitude_cv"]
        spread = node["subcarrier_spread"]
        temporal = node["within_window_cv"]
        lines.append(
            f"| {node['name']} | {node['packets']:,} | {', '.join(node['labels'])} | "
            f"{amp['median']:.3f} / {amp['p90']:.3f} | {window_amp['median']:.3f} / {window_amp['p90']:.3f} | "
            f"{cv['median']:.4f} / {cv['p90']:.4f} | "
            f"{spread['median']:.3f} / {spread['p90']:.3f} | {node['windows']:,} ({node['multi_packet_windows']:,}) | "
            f"{temporal['median']:.4f} / {temporal['p90']:.4f}"
        )
    lines.extend([
        "",
        "These summaries only show whether measurements were parsed and how their numeric values varied during the capture. They do not establish that variation was caused by people; that requires controlled labels, independent sessions, and held-out evaluation.",
        "",
    ])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", type=Path,
                        help="Capture JSONL files; defaults to the newest file in data/raw")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    paths = args.files or sorted(RAW_DIR.glob("*.jsonl"))[-1:]
    if not paths:
        raise SystemExit(f"No raw JSONL captures found under {RAW_DIR}")
    reports = [diagnose(path) for path in paths]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text("\n\n".join(render(report) for report in reports), encoding="utf-8")
    print(f"Wrote descriptive telemetry diagnostics for {len(reports)} capture(s) to {args.output}")


if __name__ == "__main__":
    main()
