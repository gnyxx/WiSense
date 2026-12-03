#!/usr/bin/env python3
"""Prepare synchronized baseline trials and evaluate a fixed session holdout."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

import pandas as pd

from prepare_dataset import ROOT, is_whole_home_trial_room, room_slug


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("captures", nargs="+", type=Path, help="Approved raw captures, development first")
    parser.add_argument("--holdout", type=Path, help="Untouched test capture, also listed under captures")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--rooms", nargs="+", required=True, help="Exact dashboard labels for target rooms")
    parser.add_argument("--prepare-only", action="store_true", help="Audit coverage without fitting models")
    args = parser.parse_args()

    captures = [capture.resolve() for capture in args.captures]
    if len({capture.stem for capture in captures}) != len(captures):
        parser.error("each capture must have a unique filename stem")
    if not args.prepare_only and (len(captures) < 2 or not args.holdout or args.holdout.resolve() not in captures):
        parser.error("evaluation requires at least two captures and an explicit holdout from that list")
    if len({room_slug(room) for room in args.rooms}) != len(args.rooms):
        parser.error("room names must map to distinct target columns")
    output = args.output_dir.resolve()
    report_dir = output / "evaluation"
    if not args.prepare_only and (report_dir.exists() or (output / "evaluation_status.json").exists()):
        parser.error("use a new output directory for each evaluation to avoid stale reports")
    output.mkdir(parents=True, exist_ok=True)
    receiver_map = json.loads((ROOT / "data/sensor_map.json").read_text(encoding="utf-8"))
    expected_nodes = frozenset(node.lower() for node, room in receiver_map.items() if room)
    if len(expected_nodes) != 3:
        parser.error("the saved sensor map must contain exactly three assigned campaign receivers")

    tool_dir = Path(__file__).resolve().parent
    node_path = output / "features.csv"
    subprocess.run([sys.executable, str(tool_dir / "prepare_dataset.py"), *map(str, captures),
                    "--full-trial-windows", "--output", str(node_path)], check=True)
    keys = ["session", "trial_id", "window_index"]
    nodes = pd.read_csv(node_path)
    node_sets = nodes.groupby(keys)["node"].agg(frozenset)
    complete = node_sets[node_sets.map(lambda nodes: nodes == expected_nodes)].reset_index()[keys]
    system = pd.read_csv(output / "system_features.csv")
    baseline = system[system["trial_variant"].eq("baseline")]
    eligible = baseline.merge(complete, on=keys, validate="one_to_one")
    eligible = eligible.drop(columns=[col for col in eligible
                                      if col == "all_receiver_count" or col.endswith("_sensor_count")])
    room_columns = {f"room_{room_slug(room)}_occupied" for room in args.rooms}
    if missing := room_columns.difference(eligible.columns):
        raise SystemExit(f"Missing room target columns: {', '.join(sorted(missing))}")
    eligible = eligible.drop(columns=[col for col in eligible
                                      if col.startswith("room_") and col.endswith("_occupied") and col not in room_columns])
    whole = eligible[eligible["trial_room"].fillna("").map(is_whole_home_trial_room)]
    room_trials = eligible[eligible["trial_room"].isin(args.rooms)
                           & eligible["condition"].isin({"one_stationary", "one_moving"})]
    room_data = pd.concat([whole[whole["condition"].eq("empty")], room_trials], ignore_index=True)
    whole_path = output / "whole_home_baseline.csv"
    room_path = output / "room_baseline.csv"
    whole.to_csv(whole_path, index=False)
    room_data.to_csv(room_path, index=False)
    coverage = eligible.groupby(["session", "trial_room", "condition"], dropna=False).agg(
        trials=("trial_id", "nunique"), windows=("window_index", "size"))
    coverage.to_csv(output / "trial_coverage.csv")
    print(f"Eligible synchronized baseline windows: {len(eligible)} / {len(baseline)}")
    print(coverage.to_string(), flush=True)
    if args.prepare_only:
        return

    # Restrict movement to matched empty/one-person scenarios so a one-off
    # two-person block cannot change the movement class mix across sessions.
    presence_path = output / "whole_home_zero_one.csv"
    whole_zero_one = whole[whole["occupant_count"].isin({0, 1})]
    whole_zero_one.to_csv(presence_path, index=False)
    holdout = args.holdout.stem
    results = {}
    targets = [
        ("moving", presence_path, whole_zero_one, "moving", {0, 1}, None),
        ("home_occupied", presence_path, whole_zero_one, "occupant_count", {0, 1}, None),
        ("occupant_count", whole_path, whole, "occupant_count", {0, 1, 2}, None),
    ]
    targets.extend(("room_occupied", room_path, room_data, f"room_{room_slug(room)}_occupied", {0, 1}, room)
                   for room in args.rooms)
    for target, input_path, data, column, classes, room in targets:
        test = data["session"].eq(holdout)
        if any(set(data.loc[mask, column].dropna()) != classes for mask in (test, ~test)):
            results[room or target] = f"Skipped: development and holdout each need classes {sorted(classes)}."
            continue
        command = [sys.executable, str(tool_dir / "train_model.py"), "--input", str(input_path),
                   "--target", target, "--holdout-session", holdout, "--output-dir", str(report_dir)]
        if room:
            command.extend(["--room-name", room])
        if target == "moving":
            command.extend(["--rule-feature", "all__rssi_std"])
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
        results[room or target] = "Evaluated"
    (output / "evaluation_status.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
