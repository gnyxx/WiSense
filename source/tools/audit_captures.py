#!/usr/bin/env python3
"""Write a privacy-safe inventory of WiSense raw CSI capture files."""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from prepare_dataset import FEATURE_WINDOW_SECONDS, packet_features

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "data" / "raw"
INVALID_TRIALS_PATH = ROOT / "data" / "invalid_trials.json"
DEFAULT_OUTPUT = ROOT / "outputs" / "capture_audit.md"
MIN_PACKETS_PER_FEATURE_WINDOW = 8


def invalid_trials_for(session_name: str) -> dict[str, str]:
    try:
        manifest = json.loads(INVALID_TRIALS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    trials = manifest.get(session_name, {}) if isinstance(manifest, dict) else {}
    if not isinstance(trials, dict):
        return {}
    return {str(trial_id): str(reason) for trial_id, reason in trials.items()}


def parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def has_usable_features(row: dict) -> bool:
    try:
        return packet_features(row) is not None
    except (OverflowError, TypeError, ValueError):
        return False


def audit_file(path: Path) -> dict:
    snapshot_bytes = path.stat().st_size
    snapshot_time = datetime.now().astimezone().isoformat(timespec="seconds")
    nodes: dict[str, dict] = {}
    labels: Counter[str] = Counter()
    variants: Counter[str] = Counter()
    rooms: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    trial_ids: set[str] = set()
    trials: dict[str, dict] = {}
    invalid_trial_reasons = invalid_trials_for(path.name)
    malformed = 0
    packets = 0
    first_word_invalid_packets = 0
    session_anchor: datetime | None = None
    times: list[datetime] = []

    with path.open("rb") as stream:
        complete_bytes = snapshot_bytes
        if complete_bytes:
            stream.seek(complete_bytes - 1)
            if stream.read(1) != b"\n":
                end = complete_bytes
                while end:
                    start = max(0, end - 64 * 1024)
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
            except (json.JSONDecodeError, ValueError):
                malformed += 1
                continue

            packets += 1
            if bool(row.get("first_word_invalid", False)):
                first_word_invalid_packets += 1
            node = str(row.get("node", "unknown"))
            entry = nodes.setdefault(node, {
                "packets": 0, "lengths": Counter(), "channels": Counter(),
                "rssi": [], "labels": Counter(), "times": [],
            })
            entry["packets"] += 1
            csi = row.get("csi")
            entry["lengths"][str(len(csi)) if isinstance(csi, list) else "missing"] += 1
            entry["channels"][str(row.get("channel", "unknown"))] += 1
            try:
                entry["rssi"].append(float(row["rssi"]))
            except (KeyError, TypeError, ValueError):
                pass
            label = str(row.get("label", "unlabeled"))
            labels[label] += 1
            entry["labels"][label] += 1
            variants[str(row.get("trial_variant") or "baseline")] += 1
            room = str(row.get("room", "unassigned"))
            count = row.get("occupant_count")
            trial_id = str(row.get("trial_id", "")).strip()
            features_usable = has_usable_features(row) if session_anchor is None or trial_id else False
            if trial_id:
                trial_ids.add(trial_id)
                trial = trials.setdefault(trial_id, {
                    "packets": 0, "labels": Counter(), "variants": Counter(),
                    "rooms": Counter(), "counts": Counter(), "nodes": set(), "times": [],
                    "window_packets": Counter(), "invalid_reason": invalid_trial_reasons.get(trial_id, ""),
                })
                trial["packets"] += 1
                trial["labels"][label] += 1
                trial["variants"][str(row.get("trial_variant") or "baseline")] += 1
                trial["rooms"][room] += 1
                trial["counts"][str(count) if count is not None else "unknown"] += 1
                trial["nodes"].add(node)
            rooms[room] += 1
            counts[str(count) if count is not None else "unknown"] += 1
            stamp = parse_timestamp(row.get("received"))
            if stamp is not None:
                if session_anchor is None and features_usable:
                    session_anchor = stamp
                times.append(stamp)
                entry["times"].append(stamp)
                if trial_id:
                    trial["times"].append(stamp)
                    if features_usable and session_anchor is not None:
                        window_index = int((stamp - session_anchor).total_seconds() // FEATURE_WINDOW_SECONDS)
                        trial["window_packets"][(node, window_index)] += 1

    times.sort()
    duration = (times[-1] - times[0]).total_seconds() if len(times) > 1 else 0.0
    rate = (packets / duration) if duration > 0 else 0.0
    node_rows = []
    for index, (address, data) in enumerate(sorted(nodes.items()), start=1):
        signal = data["rssi"]
        node_times = sorted(data["times"])
        gaps = [(right - left).total_seconds() for left, right in zip(node_times, node_times[1:])
                if right > left]
        short_gaps = [gap for gap in gaps if gap <= 1.0]
        gaps_sorted = sorted(gaps)
        p95_gap = gaps_sorted[min(len(gaps_sorted) - 1, int(0.95 * (len(gaps_sorted) - 1)))] if gaps_sorted else None
        node_rows.append({
            "name": f"receiver_{index}",
            "packets": data["packets"],
            "csi_lengths": dict(data["lengths"]),
            "channels": dict(data["channels"]),
            "rssi_min": min(signal) if signal else None,
            "rssi_max": max(signal) if signal else None,
            "rssi_mean": statistics.fmean(signal) if signal else None,
            "labels": dict(data["labels"]),
            "active_rate_hz": len(short_gaps) / sum(short_gaps) if short_gaps and sum(short_gaps) else None,
            "median_gap_ms": statistics.median(gaps) * 1000 if gaps else None,
            "p95_gap_ms": p95_gap * 1000 if p95_gap is not None else None,
            "max_gap_seconds": max(gaps) if gaps else None,
            "gaps_over_1s": sum(gap > 1.0 for gap in gaps),
        })

    trial_rows = []
    ordered_trials = sorted(trials.items(), key=lambda item: min(item[1]["times"]) if item[1]["times"] else datetime.max.replace(tzinfo=timezone.utc))
    for index, (_trial_id, data) in enumerate(ordered_trials, start=1):
        trial_times = sorted(data["times"])
        trial_rows.append({
            "name": f"trial_{index}",
            "status": "INVALID — excluded" if data["invalid_reason"] else "included",
            "invalid_reason": data["invalid_reason"],
            "packets": data["packets"],
            "labels": dict(data["labels"]),
            "variants": dict(data["variants"]),
            "rooms": dict(data["rooms"]),
            "counts": dict(data["counts"]),
            "receiver_count": len(data["nodes"]),
            "duration_seconds": (trial_times[-1] - trial_times[0]).total_seconds() if len(trial_times) > 1 else 0.0,
            "eligible_receiver_windows": sum(
                count >= MIN_PACKETS_PER_FEATURE_WINDOW for count in data["window_packets"].values()),
            "sparse_receiver_windows": sum(
                0 < count < MIN_PACKETS_PER_FEATURE_WINDOW for count in data["window_packets"].values()),
        })

    return {
        "name": path.name,
        "snapshot_time": snapshot_time,
        "bytes": snapshot_bytes,
        "complete_record_bytes": complete_bytes,
        "packets": packets,
        "first_word_invalid_packets": first_word_invalid_packets,
        "malformed": malformed,
        "receiver_count": len(nodes),
        "timed_trial_count": len(trial_ids),
        "trials": trial_rows,
        "trial_variants": dict(variants),
        "duration_seconds": duration,
        "packets_per_second": rate,
        "first_packet": times[0].isoformat(timespec="seconds") if times else None,
        "last_packet": times[-1].isoformat(timespec="seconds") if times else None,
        "labels": dict(labels),
        "rooms": dict(rooms),
        "occupant_counts": dict(counts),
        "receivers": node_rows,
    }


def render_report(reports: list[dict]) -> str:
    generated = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    lines = [
        "# WiSense capture audit",
        "",
        f"Generated: {generated}",
        "",
        "This report omits receiver addresses. It inventories capture files; it does not evaluate detection accuracy.",
        "",
    ]
    if not reports:
        lines.extend(["No JSONL capture files were found.", ""])
        return "\n".join(lines)

    for report in reports:
        lines.extend([
            f"## `{report['name']}`",
            "",
            f"- Snapshot taken: {report['snapshot_time']}; complete-record bytes audited: {report['complete_record_bytes']:,}",
            f"- Packets: {report['packets']:,}; malformed records: {report['malformed']:,}",
            f"- ESP32 invalid-prefix flag set: {report['first_word_invalid_packets']:,} packets",
            f"- Receivers: {report['receiver_count']}; duration: {report['duration_seconds']:.1f} s; overall rate: {report['packets_per_second']:.2f} packets/s",
            f"- Timed trials: {report['timed_trial_count']}",
            f"- Trial variations: `{json.dumps(report['trial_variants'], sort_keys=True)}`",
            f"- File size: {report['bytes']:,} bytes",
            f"- First / last packet: {report['first_packet'] or 'unknown'} / {report['last_packet'] or 'unknown'}",
            f"- Labels: `{json.dumps(report['labels'], sort_keys=True)}`",
            f"- Room context: `{json.dumps(report['rooms'], sort_keys=True)}`",
            f"- Occupant-count context: `{json.dumps(report['occupant_counts'], sort_keys=True)}`",
            "",
            "| Receiver | Packets | Active rate Hz* | Median / p95 gap ms | Max gap s | Gaps >1 s | CSI lengths | RSSI min–max dBm | Labels |",
            "|---|---:|---:|---:|---:|---:|---|---:|---|",
        ])
        for receiver in report["receivers"]:
            low, high, mean = receiver["rssi_min"], receiver["rssi_max"], receiver["rssi_mean"]
            range_text = f"{low:g}–{high:g}" if low is not None and high is not None else "unknown"
            active_rate = f"{receiver['active_rate_hz']:.2f}" if receiver["active_rate_hz"] is not None else "unknown"
            gap_text = (f"{receiver['median_gap_ms']:.1f} / {receiver['p95_gap_ms']:.1f}"
                        if receiver["median_gap_ms"] is not None else "unknown")
            max_gap = f"{receiver['max_gap_seconds']:.2f}" if receiver["max_gap_seconds"] is not None else "unknown"
            lines.append(
                f"| {receiver['name']} | {receiver['packets']:,} | {active_rate} | {gap_text} | {max_gap} | "
                f"{receiver['gaps_over_1s']} | `{json.dumps(receiver['csi_lengths'], sort_keys=True)}` | {range_text} | "
                f"`{json.dumps(receiver['labels'], sort_keys=True)}` |"
            )
        lines.extend([
            "",
            "Timed-trial detail (IDs are renumbered for this report):",
            "",
            f"| Trial | Status | Packets | Receivers | Duration s | Eligible / sparse receiver windows (≥{MIN_PACKETS_PER_FEATURE_WINDOW} packets) | Conditions | Variations | Rooms | Counts |",
            "|---|---|---:|---:|---:|---|---|---|---|---|",
        ])
        if report["trials"]:
            for trial in report["trials"]:
                lines.append(
                    f"| {trial['name']} | {trial['status']}" +
                    (f" ({trial['invalid_reason']})" if trial["invalid_reason"] else "") +
                    f" | {trial['packets']:,} | {trial['receiver_count']} | "
                    f"{trial['duration_seconds']:.1f} | {trial['eligible_receiver_windows']} / {trial['sparse_receiver_windows']} | "
                    f"`{json.dumps(trial['labels'], sort_keys=True)}` | "
                    f"`{json.dumps(trial['variants'], sort_keys=True)}` | "
                    f"`{json.dumps(trial['rooms'], sort_keys=True)}` | `{json.dumps(trial['counts'], sort_keys=True)}` |"
                )
        else:
            lines.append("| — | included | 0 | 0 | 0 | 0 / 0 | no timed trials | — | — | — |")
        lines.extend(["", "*Active rate uses packet intervals up to one second; longer pauses are listed separately. Wall-clock rate includes those pauses. Accuracy and generalization require labeled trials and session-held-out evaluation.", ""])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", help="Capture JSONL files (defaults to data/raw/*.jsonl)")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    paths = [Path(item) for item in args.files] if args.files else sorted(RAW_DIR.glob("*.jsonl"))
    reports = [audit_file(path) for path in paths]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(render_report(reports), encoding="utf-8")
    print(f"Wrote privacy-safe capture inventory for {len(reports)} session file(s) to {args.output}")


if __name__ == "__main__":
    main()
