#!/usr/bin/env python3
"""Convert WiSense raw CSI JSONL sessions into labeled, windowed CSV features."""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "data" / "raw"
INVALID_TRIALS_PATH = ROOT / "data" / "invalid_trials.json"
OUT = ROOT / "data" / "processed" / "features.csv"
FEATURE_WINDOW_SECONDS = 2.0
INVALID_CSI_PREFIX_BYTES = 4
PACKET_FEATURE_NAMES = [
    "rssi_mean", "rssi_std", "amplitude_mean", "amplitude_std", "amplitude_cv",
    "amplitude_min", "amplitude_max", "subcarrier_spread",
] + [f"band_{i:02d}" for i in range(16)]
TEMPORAL_FEATURE_NAMES = ["amplitude_temporal_std", "amplitude_temporal_cv", "amplitude_temporal_range"]
FEATURE_NAMES = PACKET_FEATURE_NAMES + TEMPORAL_FEATURE_NAMES


def usable_csi_values(values: list[int], first_word_invalid: bool = False) -> list[int]:
    """Drop ESP32's invalid four-byte prefix when the CSI metadata marks it."""
    return values[INVALID_CSI_PREFIX_BYTES:] if first_word_invalid else values


def packet_features(row: dict) -> dict | None:
    raw = row.get("csi")
    if not isinstance(raw, list):
        return None
    data = usable_csi_values(raw, bool(row.get("first_word_invalid")))
    magnitudes = [math.hypot(float(i), float(q)) for i, q in zip(data[0::2], data[1::2])]
    if len(magnitudes) < 8:
        return None
    mean = statistics.fmean(magnitudes)
    stdev = statistics.pstdev(magnitudes)
    bins = []
    for band in range(16):
        start = int(band * len(magnitudes) / 16)
        end = max(start + 1, int((band + 1) * len(magnitudes) / 16))
        bins.append(statistics.fmean(magnitudes[start:end]))
    return {
        "rssi_mean": float(row.get("rssi", 0)),
        "rssi_std": 0.0,
        "amplitude_mean": mean,
        "amplitude_std": stdev,
        "amplitude_cv": stdev / mean if mean else 0.0,
        "amplitude_min": min(magnitudes),
        "amplitude_max": max(magnitudes),
        "subcarrier_spread": max(bins) - min(bins),
        **{f"band_{i:02d}": value for i, value in enumerate(bins)},
    }


def aggregate_window_features(packet_feature_rows: list[dict]) -> dict[str, float]:
    """Aggregate packet descriptors with the same fixed-window math online and offline."""
    if not packet_feature_rows:
        return {}
    rssi_values = [row["rssi_mean"] for row in packet_feature_rows]
    amplitude_values = [row["amplitude_mean"] for row in packet_feature_rows]
    amplitude_mean = statistics.fmean(amplitude_values)
    amplitude_temporal_std = statistics.pstdev(amplitude_values) if len(amplitude_values) > 1 else 0.0
    features: dict[str, float] = {}
    for name in FEATURE_NAMES:
        if name == "rssi_std":
            features[name] = statistics.pstdev(rssi_values) if len(rssi_values) > 1 else 0.0
        elif name == "amplitude_temporal_std":
            features[name] = amplitude_temporal_std
        elif name == "amplitude_temporal_cv":
            features[name] = amplitude_temporal_std / amplitude_mean if amplitude_mean else 0.0
        elif name == "amplitude_temporal_range":
            features[name] = max(amplitude_values) - min(amplitude_values)
        else:
            features[name] = statistics.fmean(row[name] for row in packet_feature_rows)
    return features


def is_whole_home_trial_room(value: str) -> bool:
    """Whole-home trials label count/movement, not a specific room's occupancy."""
    return value.strip().casefold() in {"whole home", "whole_home", "entire home"}


def room_slug(value: str) -> str:
    """Create the stable column suffix shared by dataset and model artifacts."""
    return re.sub(r"[^a-z0-9]+", "_", value.casefold()).strip("_") or "room"


def parse_time(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def mode(values: list):
    cleaned = [value for value in values if value not in (None, "", "unassigned", "unlabeled")]
    return Counter(cleaned).most_common(1)[0][0] if cleaned else ""


def load_invalid_trial_ids() -> dict[str, set[str]]:
    try:
        manifest = json.loads(INVALID_TRIALS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    if not isinstance(manifest, dict):
        return {}
    return {
        str(session): {str(trial_id) for trial_id in trials}
        for session, trials in manifest.items()
        if isinstance(trials, dict)
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", help="Raw JSONL files (defaults to data/raw/*.jsonl)")
    parser.add_argument("--output", type=Path, default=OUT)
    parser.add_argument("--min-packets", type=int, default=8,
                        help="Minimum labeled CSI packets in a two-second feature window (default: 8)")
    parser.add_argument("--full-trial-windows", action="store_true",
                        help="Keep only complete windows inside a timed trial")
    args = parser.parse_args()
    if args.min_packets < 1:
        raise SystemExit("--min-packets must be at least 1")
    files = [Path(item) for item in args.files] if args.files else sorted(RAW_DIR.glob("*.jsonl"))
    if not files:
        raise SystemExit(f"No raw session files found under {RAW_DIR}")
    try:
        sensor_map = json.loads((ROOT / "data" / "sensor_map.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        sensor_map = {}

    invalid_trial_ids = load_invalid_trial_ids()
    excluded_invalid_packets = 0
    windows: dict[tuple, list] = defaultdict(list)
    trial_bounds: dict[tuple, tuple[float, float]] = {}
    for session_path in files:
        session = session_path.stem
        # Live inference anchors every receiver to the first valid packet of the
        # collector run. Use the same session-wide anchor offline; a per-node
        # anchor would shift receiver windows and fuse different time intervals
        # into a single whole-home training example.
        session_anchor: float | None = None
        with session_path.open("rb") as stream:
            remaining = session_path.stat().st_size
            for line_number, line in enumerate(stream, 1):
                remaining -= len(line)
                if remaining < 0 or not line.endswith(b"\n"):
                    break
                try:
                    # The collector writes compact JSON.
                    # Older captures store the anchor as their first usable packet.
                    if session_anchor is not None and b'"label":"unlabeled"' in line:
                        continue
                    row = json.loads(line)
                    if session_anchor is not None and row.get("label") == "unlabeled":
                        continue
                    features = packet_features(row)
                    if features is None:
                        continue
                    stamp = parse_time(row["received"])
                    if session_anchor is None:
                        session_anchor = float(row.get("capture_anchor", stamp))
                    trial_id = str(row.get("trial_id", ""))
                    if trial_id in invalid_trial_ids.get(session_path.name, set()):
                        excluded_invalid_packets += 1
                        continue
                    if row.get("label") == "unlabeled" or (args.full_trial_windows and not trial_id):
                        continue
                    window_index = int((stamp - session_anchor) // FEATURE_WINDOW_SECONDS)
                    window_start = session_anchor + window_index * FEATURE_WINDOW_SECONDS
                    if args.full_trial_windows:
                        bound_key = (session, trial_id)
                        first, last = trial_bounds.get(bound_key, (stamp, stamp))
                        trial_bounds[bound_key] = (min(first, stamp), max(last, stamp))
                    node = str(row["node"]).lower()
                    key = (session, node, trial_id, window_index)
                    windows[key].append({
                        "time": stamp,
                        "window_start": window_start,
                        "features": features,
                        "trial_id": trial_id,
                        "trial_variant": str(row.get("trial_variant") or "baseline"),
                        "label": row.get("label", ""),
                        "trial_room": row.get("room", ""),
                        "occupant_count": row.get("occupant_count"),
                        "sensor_room": sensor_map.get(node, ""),
                    })
                except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                    print(f"Skipping {session_path}:{line_number}: {exc}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    fields = ["session", "node", "trial_id", "trial_variant", "window_index", "window_start_utc", "packet_count",
              "sensor_room", "trial_room", "occupant_count", "condition", "room_occupied", "moving"] + FEATURE_NAMES
    written = 0
    sparse_labelled_windows = 0
    system_windows: dict[tuple, list[dict]] = defaultdict(list)
    with args.output.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for (session, node, trial_id, window_index), packets in sorted(windows.items()):
            window_start = packets[0]["window_start"]
            if args.full_trial_windows:
                first, last = trial_bounds[(session, trial_id)]
                if window_start < first or window_start + FEATURE_WINDOW_SECONDS > last:
                    continue
            labelled = [packet for packet in packets if packet["label"] != "unlabeled"]
            if not labelled:
                continue
            if len(labelled) < args.min_packets:
                sparse_labelled_windows += 1
                continue
            trial_room = mode([packet["trial_room"] for packet in labelled])
            sensor_room = mode([packet["sensor_room"] for packet in labelled])
            count_values = [int(packet["occupant_count"]) for packet in labelled if packet["occupant_count"] is not None]
            count = mode(count_values)
            condition = mode([packet["label"] for packet in labelled])
            trial_variant = mode([packet["trial_variant"] for packet in labelled]) or "baseline"
            features = aggregate_window_features([packet["features"] for packet in labelled])
            occupied = ""
            room_label_known = condition == "empty" or (trial_room != "" and not is_whole_home_trial_room(trial_room))
            if count != "" and sensor_room != "" and room_label_known:
                occupied = int(int(count) > 0 and (condition != "empty") and sensor_room != "" and trial_room == sensor_room)
            moving = ""
            if condition in {"one_moving", "two_people_moving", "three_plus_moving"}:
                moving = 1
            elif condition in {"one_stationary", "two_people_stationary", "three_plus_stationary", "empty"}:
                moving = 0
            row = {
                "session": session,
                "node": node,
                "trial_id": mode([packet["trial_id"] for packet in labelled]),
                "trial_variant": trial_variant,
                "window_index": window_index,
                "window_start_utc": datetime.fromtimestamp(min(p["time"] for p in packets), tz=timezone.utc).isoformat(timespec="seconds"),
                "packet_count": len(labelled),
                "sensor_room": sensor_room,
                "trial_room": trial_room,
                "occupant_count": count,
                "condition": condition,
                "room_occupied": occupied,
                "moving": moving,
                **features,
            }
            writer.writerow(row)
            system_windows[(session, trial_id, window_index)].append(row)
            written += 1

    # Combine synchronized node windows. Target-room names can come from
    # receiver locations, explicit room-specific trial labels, or the saved
    # floor plan. This lets rooms without a nearby receiver use all receiver
    # features for supervised occupancy classification.
    sensor_room_names = {str(row["sensor_room"]) for rows in system_windows.values()
                         for row in rows if row["sensor_room"]}
    target_room_names = {str(row["trial_room"]) for rows in system_windows.values()
                         for row in rows if row["trial_room"] and not is_whole_home_trial_room(str(row["trial_room"]))}
    try:
        saved_floorplan = json.loads((ROOT / "data" / "floorplan.json").read_text(encoding="utf-8"))
        target_room_names.update(str(room["name"]).strip() for room in saved_floorplan.get("rooms", [])
                                 if str(room.get("name", "")).strip())
    except (FileNotFoundError, json.JSONDecodeError, AttributeError, TypeError):
        pass
    room_names = sorted(sensor_room_names | target_room_names)
    target_room_columns: dict[str, str] = {}
    sensor_room_columns: dict[str, str] = {}
    used_slugs: set[str] = set()
    for room in room_names:
        base = room_slug(room)
        slug = base
        suffix = 2
        while slug in used_slugs:
            slug = f"{base}_{suffix}"
            suffix += 1
        used_slugs.add(slug)
        target_room_columns[room] = slug
        if room in sensor_room_names:
            sensor_room_columns[room] = slug
    system_fields = ["session", "trial_id", "trial_variant", "window_index", "window_start_utc", "packet_count_total",
                     "trial_room", "occupant_count", "condition", "moving", "all_receiver_count"]
    system_fields.extend(f"all__{name}" for name in FEATURE_NAMES)
    for slug in target_room_columns.values():
        system_fields.append(f"room_{slug}_occupied")
        system_fields.append(f"room_{slug}_sensor_count")
    for slug in sensor_room_columns.values():
        system_fields.extend(f"room_{slug}__{name}" for name in FEATURE_NAMES)
    system_path = args.output.with_name("system_features.csv")
    with system_path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=system_fields)
        writer.writeheader()
        for (session, trial_id, window_index), rows in sorted(system_windows.items()):
            labels = [str(row["condition"]) for row in rows]
            condition = mode(labels)
            trial_variant = mode([row["trial_variant"] for row in rows]) or "baseline"
            count = mode([int(row["occupant_count"]) for row in rows if row["occupant_count"] != ""])
            trial_room = mode([row["trial_room"] for row in rows])
            moving = ""
            if condition in {"one_moving", "two_people_moving", "three_plus_moving"}:
                moving = 1
            elif condition in {"one_stationary", "two_people_stationary", "three_plus_stationary", "empty"}:
                moving = 0
            start = min(datetime.fromisoformat(row["window_start_utc"]) for row in rows)
            system_row = {
                "session": session,
                "trial_id": trial_id,
                "trial_variant": trial_variant,
                "window_index": window_index,
                "window_start_utc": start.isoformat(timespec="seconds"),
                "packet_count_total": sum(int(row["packet_count"]) for row in rows),
                "trial_room": trial_room,
                "occupant_count": count,
                "condition": condition,
                "moving": moving,
                "all_receiver_count": len(rows),
            }
            for room, slug in target_room_columns.items():
                room_rows = [row for row in rows if row["sensor_room"] == room]
                room_occupied = ""
                room_label_known = condition == "empty" or (trial_room != "" and not is_whole_home_trial_room(trial_room))
                if count != "" and room_label_known:
                    room_occupied = int(count > 0 and condition != "empty" and trial_room == room)
                system_row[f"room_{slug}_occupied"] = room_occupied
                system_row[f"room_{slug}_sensor_count"] = len(room_rows)
            for room, slug in sensor_room_columns.items():
                room_rows = [row for row in rows if row["sensor_room"] == room]
                for name in FEATURE_NAMES:
                    values = [float(row[name]) for row in room_rows]
                    system_row[f"room_{slug}__{name}"] = statistics.fmean(values) if values else ""
            for name in FEATURE_NAMES:
                values = [float(row[name]) for row in rows]
                system_row[f"all__{name}"] = statistics.fmean(values) if values else ""
            writer.writerow(system_row)
    print(f"Wrote {written} labeled windows from {len(files)} session file(s) to {args.output}")
    print(f"Excluded {excluded_invalid_packets} packets from trials listed in {INVALID_TRIALS_PATH.name}; raw packets remain unchanged.")
    print(f"Skipped {sparse_labelled_windows} labeled windows with fewer than {args.min_packets} packets; raw packets remain unchanged.")
    print(f"Wrote synchronized whole-system windows to {system_path}")
    print("For an honest evaluation, collect multiple independent sessions; do not split adjacent windows randomly.")


if __name__ == "__main__":
    main()
