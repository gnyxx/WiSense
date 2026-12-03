#!/usr/bin/env python3
"""Compare room and whole-home models using all receivers versus one room group at a time."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix
from sklearn.model_selection import GroupShuffleSplit

from train_model import rule_baseline

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT = ROOT / "data" / "processed" / "system_features.csv"
DEFAULT_OUTPUT = ROOT / "models" / "receiver_comparison.json"


def room_feature_columns(columns: list[str]) -> dict[str, list[str]]:
    """Map exported room slugs to their aligned feature columns."""
    rooms: dict[str, list[str]] = {}
    for column in columns:
        match = re.fullmatch(r"room_(.+)__(.+)", column)
        if match:
            room_slug = match.group(1)
            rooms.setdefault(room_slug, []).append(column)
    for room_slug in rooms:
        count_column = f"room_{room_slug}_sensor_count"
        if count_column in columns:
            rooms[room_slug].append(count_column)
    return {room: sorted(set(features)) for room, features in sorted(rooms.items())}


def score_config(data: pd.DataFrame, target: str, columns: list[str],
                 train_idx, test_idx, train_sessions: list[str], test_sessions: list[str], seed: int) -> dict:
    train_x = data.iloc[train_idx][columns].fillna(0)
    test_x = data.iloc[test_idx][columns].fillna(0)
    train_y = data.iloc[train_idx][target].astype(str)
    test_y = data.iloc[test_idx][target].astype(str)
    model = RandomForestClassifier(n_estimators=250, min_samples_leaf=2,
                                   class_weight="balanced_subsample", random_state=seed,
                                   n_jobs=-1)
    model.fit(train_x, train_y)
    predicted = model.predict(test_x)
    baseline = rule_baseline(train_x, train_y, test_x, test_y)
    labels = sorted(set(test_y) | set(predicted))
    train_rows = data.iloc[train_idx]
    test_rows = data.iloc[test_idx]
    test_variants = (test_rows["trial_variant"].fillna("baseline").astype(str)
                     if "trial_variant" in test_rows else pd.Series("baseline", index=test_rows.index))
    numeric_truth = pd.to_numeric(test_y, errors="coerce")
    numeric_prediction = pd.to_numeric(pd.Series(predicted, index=test_y.index), errors="coerce")
    variant_metrics = {}
    for variant in sorted(test_variants.unique()):
        variant_mask = test_variants == variant
        truth = numeric_truth[variant_mask]
        prediction = numeric_prediction[variant_mask]
        negatives = truth == 0
        positives = truth > 0
        variant_metrics[variant] = {
            "test_windows": int(variant_mask.sum()),
            "negative_windows": int(negatives.sum()),
            "false_positive_rate": (float((prediction[negatives] > 0).mean()) if negatives.any() else None),
            "positive_windows": int(positives.sum()),
            "true_positive_rate": (float((prediction[positives] > 0).mean()) if positives.any() else None),
        }
    receiver_count_columns = [column for column in columns if column.endswith("_sensor_count")]
    test_receiver_counts = (test_rows[receiver_count_columns].fillna(0).sum(axis=1)
                            if receiver_count_columns else pd.Series(0, index=test_rows.index))

    def timed_trial_count(rows: pd.DataFrame) -> int:
        if "trial_id" not in rows:
            return 0
        trials = rows.loc[rows["trial_id"].notna() & rows["trial_id"].astype(str).ne(""),
                          ["session", "trial_id"]].drop_duplicates()
        return int(len(trials))

    return {
        "receiver_features": columns,
        "train_sessions": train_sessions,
        "test_sessions": test_sessions,
        "train_windows": int(len(train_idx)),
        "test_windows": int(len(test_idx)),
        "train_timed_trials": timed_trial_count(train_rows),
        "test_timed_trials": timed_trial_count(test_rows),
        "room_groups": len(receiver_count_columns),
        "max_receivers_in_test_window": int(test_receiver_counts.max()) if len(test_receiver_counts) else 0,
        "class_counts_test": {str(label): int(count) for label, count in test_y.value_counts().sort_index().items()},
        "test_variant_metrics": variant_metrics,
        "random_forest": {
            "accuracy": float(accuracy_score(test_y, predicted)),
            "balanced_accuracy": float(balanced_accuracy_score(test_y, predicted)),
            "confusion_matrix_labels": labels,
            "confusion_matrix": confusion_matrix(test_y, predicted, labels=labels).tolist(),
            "classification_report": classification_report(test_y, predicted, output_dict=True, zero_division=0),
        },
        "rule_baseline": baseline,
    }


def receiver_deltas(configurations: dict[str, dict]) -> dict[str, dict[str, float]]:
    """Show the held-out balanced-accuracy change from each single room group to all groups."""
    full = configurations["all_receivers"]
    full_rf = full["random_forest"]["balanced_accuracy"]
    full_rule = full["rule_baseline"]["balanced_accuracy"]
    return {
        name: {
            "random_forest_balanced_accuracy_delta": round(
                full_rf - result["random_forest"]["balanced_accuracy"], 6),
            "rule_baseline_balanced_accuracy_delta": round(
                full_rule - result["rule_baseline"]["balanced_accuracy"], 6),
        }
        for name, result in configurations.items() if name != "all_receivers"
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--target", choices=["room_occupied", "occupant_count", "moving"], default="room_occupied")
    parser.add_argument("--test-size", type=float, default=0.25)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--evaluation-scope", choices=["session", "trial"], default="session",
                        help="Hold out independent capture sessions (default) or timed trials for a preliminary within-session comparison")
    args = parser.parse_args()
    if not 0 < args.test_size < 1:
        raise SystemExit("--test-size must be between 0 and 1")
    if not args.input.is_file():
        raise SystemExit(f"System feature table not found: {args.input}. Collect labeled sessions and run prepare_dataset.py first.")

    data = pd.read_csv(args.input)
    room_columns = room_feature_columns(list(data.columns))
    if not room_columns:
        raise SystemExit("No per-room receiver features found. Assign receiver rooms and rebuild system_features.csv.")

    if args.target == "room_occupied":
        target_columns = {
            match.group(1): column
            for column in data.columns
            if (match := re.fullmatch(r"room_(.+)_occupied", column))
        }
        if not target_columns:
            raise SystemExit("Room-occupancy labels are missing. Rebuild system_features.csv with the current prepare_dataset.py first.")
        data = data.dropna(subset=list(target_columns.values()))
        complete_labels = data[list(target_columns.values())].apply(
            lambda column: column.astype(str).str.strip().ne("")).all(axis=1)
        data = data.loc[complete_labels].copy()
    else:
        target_columns = {args.target: args.target}
        data = data.dropna(subset=[args.target])
        data = data[data[args.target].astype(str) != ""]
        if args.target == "occupant_count":
            numeric_target = pd.to_numeric(data[args.target], errors="coerce").astype("Int64")
            data = data.loc[numeric_target.notna()].copy()
            data[args.target] = numeric_target.loc[data.index].astype(str)

    if data.empty:
        raise SystemExit(f"No labeled {args.target} windows found. Collect labeled trials first.")
    if args.evaluation_scope == "session" and data["session"].nunique() < 2:
        raise SystemExit("Collect at least two independent sessions before comparing receiver configurations.")

    sessions = data["session"].astype(str)
    if args.evaluation_scope == "session":
        groups = sessions
    else:
        if "trial_id" not in data:
            raise SystemExit("Timed trial IDs are required for trial-held-out comparison.")
        trial_ids = data["trial_id"].fillna("").astype(str)
        groups = sessions + "::" + trial_ids
        groups = groups.where(trial_ids.ne(""), "")
        valid = groups.ne("")
        data = data.loc[valid].copy()
        groups = groups.loc[valid]
        sessions = sessions.loc[valid]
        if groups.nunique() < 2:
            raise SystemExit("At least two labeled timed trials are required for trial-held-out comparison.")
    for target_column in target_columns.values():
        if data[target_column].astype(str).nunique() < 2:
            raise SystemExit(f"Target {target_column!r} has only one class across the labeled sessions.")

    split = GroupShuffleSplit(n_splits=100, test_size=args.test_size, random_state=args.seed)
    train_idx = test_idx = None
    split_attempt = 0
    for split_attempt, (candidate_train, candidate_test) in enumerate(
            split.split(data, groups=groups), start=1):
        class_coverage = all(
            data.iloc[candidate_train][column].astype(str).nunique() >= 2
            and data.iloc[candidate_test][column].astype(str).nunique() >= 2
            for column in target_columns.values())
        if class_coverage:
            train_idx, test_idx = candidate_train, candidate_test
            break
    if train_idx is None or test_idx is None:
        raise SystemExit("No shared session-held-out split contains at least two classes for every target. Collect more varied independent sessions, then retry.")

    train_sessions = sorted(sessions.iloc[train_idx].unique().tolist())
    test_sessions = sorted(sessions.iloc[test_idx].unique().tolist())

    all_receiver_columns = sorted(
        {column for columns in room_columns.values() for column in columns}
        | {column for column in data.columns if column == "all_receiver_count" or column.startswith("all__")}
    )
    configurations: dict[str, list[str]] = {"all_receivers": all_receiver_columns}
    for room, columns in room_columns.items():
        configurations[f"single_room_{room}"] = columns

    if args.target == "room_occupied":
        results = {}
        for room, target_column in target_columns.items():
            room_results = {
                name: score_config(data, target_column, columns, train_idx, test_idx,
                                   train_sessions, test_sessions, args.seed)
                for name, columns in configurations.items()
            }
            results[room] = {
                "target_column": target_column,
                "configurations": room_results,
                "all_receivers_minus_single_room_balanced_accuracy": receiver_deltas(room_results),
            }
    else:
        results = {
            name: score_config(data, args.target, columns, train_idx, test_idx,
                               train_sessions, test_sessions, args.seed)
            for name, columns in configurations.items()
        }
        receiver_change = receiver_deltas(results)

    report = {
        "target": args.target,
        "input": str(args.input),
        "evaluation_scope": args.evaluation_scope,
        "evaluation": ("one shared group-held-out split by capture session; first deterministic split with class coverage for every evaluated target"
                       if args.evaluation_scope == "session"
                       else "one shared group-held-out split by timed trial; train and test may share a capture session"),
        "split_seed": args.seed,
        "split_attempt": split_attempt,
        "train_sessions": train_sessions,
        "test_sessions": test_sessions,
        "train_windows": int(len(train_idx)),
        "test_windows": int(len(test_idx)),
        "comparison_note": "The single_room configurations use one receiver-room feature group; all_receivers uses every available receiver-room group. Every configuration uses the exact same held-out system windows.",
        "warning": ("Prototype estimate only. One held-out session split does not establish broad generalization; compare against the rule baseline and report trial, room, node, and session counts."
                    if args.evaluation_scope == "session"
                    else "Preliminary within-session receiver comparison only. Shared session conditions can make results optimistic; this does not establish independent-session generalization."),
        "configurations": results,
    }
    if args.target != "room_occupied":
        report["all_receivers_minus_single_room_balanced_accuracy"] = receiver_change
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.target == "room_occupied":
        summary = {
            room: {
                name: {
                    "random_forest_balanced_accuracy": result["random_forest"]["balanced_accuracy"],
                    "rule_baseline_balanced_accuracy": result["rule_baseline"]["balanced_accuracy"],
                }
                for name, result in room_result["configurations"].items()
            }
            for room, room_result in results.items()
        }
    else:
        summary = {name: {
            "random_forest_balanced_accuracy": result["random_forest"]["balanced_accuracy"],
            "rule_baseline_balanced_accuracy": result["rule_baseline"]["balanced_accuracy"],
        } for name, result in results.items()}
    print(json.dumps({"report": str(args.output), "target": args.target,
                      "test_sessions": test_sessions, "summary": summary}, indent=2))


if __name__ == "__main__":
    main()
