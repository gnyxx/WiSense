#!/usr/bin/env python3
"""Train and evaluate a baseline room-presence or motion model."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import joblib
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix
from sklearn.model_selection import GroupShuffleSplit

ROOT = Path(__file__).resolve().parents[1]
FEATURES = ROOT / "data" / "processed" / "features.csv"
MODEL_DIR = ROOT / "models"
META_COLUMNS = {"session", "node", "trial_id", "trial_variant", "window_index", "window_start_utc", "packet_count", "packet_count_total",
                "sensor_room", "trial_room", "occupant_count", "home_occupied", "condition", "room_occupied", "moving"}


def room_slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.casefold()).strip("_") or "room"


def rule_baseline(train_x, train_y, test_x, test_y, *, include_predictions=False, feature=None) -> dict:
    """Fit a simple rule from training sessions only, then score held-out sessions."""
    classes = sorted(train_y.unique())
    if len(classes) == 2:
        positive, negative = ("1", "0") if set(classes) == {"0", "1"} else (classes[-1], classes[0])
        signal_names = ("amplitude_cv", "amplitude_std", "rssi_std", "subcarrier_spread")
        candidates = [name for name in train_x.columns
                      if name in signal_names or any(name.endswith(f"__{signal}") for signal in signal_names)]
        if feature:
            candidates = [feature]
        if not candidates:
            candidates = list(train_x.columns[:1])
        best = None
        for feature in candidates:
            ordered = sorted(set(float(value) for value in train_x[feature]))
            thresholds = [ordered[0] - 1e-9, *[(left + right) / 2 for left, right in zip(ordered, ordered[1:])],
                          ordered[-1] + 1e-9]
            for threshold in thresholds:
                for high_is_positive in (True, False):
                    predicted = [positive if ((float(value) >= threshold) == high_is_positive) else negative
                                 for value in train_x[feature]]
                    score = balanced_accuracy_score(train_y, predicted)
                    candidate = (score, feature, threshold, high_is_positive)
                    if best is None or candidate[0] > best[0]:
                        best = candidate
        _, feature, threshold, high_is_positive = best
        predicted = [positive if ((float(value) >= threshold) == high_is_positive) else negative
                     for value in test_x[feature]]
        rule = {"kind": "single-feature threshold", "feature": feature,
                "threshold": threshold, "positive_when": ">= threshold" if high_is_positive else "< threshold"}
    else:
        majority = str(train_y.value_counts().idxmax())
        predicted = [majority] * len(test_y)
        rule = {"kind": "training-set majority class", "class": majority}
    labels = sorted(set(test_y) | set(predicted))
    result = {
        "rule": rule,
        "accuracy": float(accuracy_score(test_y, predicted)),
        "balanced_accuracy": float(balanced_accuracy_score(test_y, predicted)),
        "confusion_matrix_labels": labels,
        "confusion_matrix": confusion_matrix(test_y, predicted, labels=labels).tolist(),
        "classification_report": classification_report(test_y, predicted, output_dict=True, zero_division=0),
    }
    if include_predictions:
        result["window_predictions"] = predicted
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=None,
                        help="Defaults to node windows for generic room_occupied and synchronized system windows otherwise")
    parser.add_argument("--target", choices=["room_occupied", "moving", "occupant_count", "home_occupied"], default="room_occupied")
    parser.add_argument("--room-name", help="Train one specific floor-plan room-occupancy model from system_features.csv")
    parser.add_argument("--test-size", type=float, default=0.25)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--evaluation-scope", choices=["session", "trial"], default="session",
                        help="Hold out independent capture sessions (default) or individual timed trials for a preliminary same-session check")
    parser.add_argument("--holdout-session", help="Use this exact capture filename stem as the fixed test session")
    parser.add_argument("--output-dir", type=Path, default=MODEL_DIR,
                        help="Destination for models and evaluation reports")
    parser.add_argument("--rule-feature", help="Use just this feature for the binary threshold baseline")
    parser.add_argument("--approve-for-live", action="store_true",
                        help="Mark the refit model for live dashboard use after reviewing its held-out evaluation")
    args = parser.parse_args()

    if args.room_name and args.target != "room_occupied":
        raise SystemExit("--room-name is only valid with --target room_occupied")
    if args.approve_for_live and args.evaluation_scope != "session":
        raise SystemExit("--approve-for-live requires session-held-out evaluation")
    if args.holdout_session and args.evaluation_scope != "session":
        parser.error("--holdout-session requires session evaluation")
    input_path = args.input or (FEATURES.with_name("system_features.csv")
                                if args.room_name or args.target != "room_occupied" else FEATURES)
    target_column = (f"room_{room_slug(args.room_name)}_occupied" if args.room_name else args.target)
    data = pd.read_csv(input_path)
    if args.target == "home_occupied":
        if "occupant_count" not in data.columns:
            raise SystemExit("Home presence requires labeled occupant_count values in system_features.csv.")
        counts = pd.to_numeric(data["occupant_count"], errors="coerce")
        presence = (counts > 0).astype("Int64").where(counts.notna())
        data = pd.concat([data.drop(columns=[target_column], errors="ignore"), presence.rename(target_column)], axis=1)
    if target_column not in data.columns:
        raise SystemExit(f"Target {target_column!r} is not in {input_path}; add the room to the floor plan, collect its trials, and rebuild the feature tables.")
    data = data.dropna(subset=[target_column])
    data = data[data[target_column].astype(str) != ""]
    if args.evaluation_scope == "session" and data["session"].nunique() < 2:
        raise SystemExit("Collect at least two independent session files before evaluating; one file cannot provide a held-out session.")
    if data[target_column].nunique() < 2:
        raise SystemExit(f"Target {target_column!r} has only one class. Collect labeled examples for at least two classes.")

    feature_columns = [name for name in data.columns
                       if name not in META_COLUMNS and not re.fullmatch(r"room_.+_occupied", name)]
    if not feature_columns:
        raise SystemExit("No signal features found. Assign receiver rooms, collect labeled trials, and rebuild the feature tables.")
    if args.rule_feature and args.rule_feature not in feature_columns:
        parser.error("--rule-feature must be a signal feature in the input")
    X = data[feature_columns].fillna(0)
    y = pd.to_numeric(data[target_column]).astype(int).astype(str)
    groups = data["session"].astype(str)
    trial_ids = data["trial_id"].fillna("").astype(str) if "trial_id" in data else pd.Series("", index=data.index)
    trial_groups = groups + "::" + trial_ids
    split_groups = groups if args.evaluation_scope == "session" else trial_groups
    if split_groups.nunique() < 2:
        raise SystemExit("At least two distinct groups are required for the selected evaluation scope.")
    train_idx = test_idx = None
    split_attempt = 0
    classes = set(y.unique())
    if args.holdout_session:
        test_mask = groups.eq(args.holdout_session).to_numpy()
        candidates = [(~test_mask, test_mask)]
    else:
        split = GroupShuffleSplit(n_splits=100, test_size=args.test_size, random_state=args.seed)
        candidates = split.split(X, y, split_groups)
    for split_attempt, (candidate_train, candidate_test) in enumerate(candidates, start=1):
        if (set(y.iloc[candidate_train].unique()) == classes
                and set(y.iloc[candidate_test].unique()) == classes):
            train_idx, test_idx = candidate_train, candidate_test
            break
    if train_idx is None or test_idx is None:
        if args.holdout_session:
            raise SystemExit(f"Fixed holdout {args.holdout_session!r} and development data must each contain every observed class.")
        raise SystemExit(
            f"No {args.evaluation_scope}-held-out split contains every target class in both train and test. "
            "Collect more labeled groups with all conditions represented, then retry."
        )

    model = RandomForestClassifier(n_estimators=250, min_samples_leaf=2, class_weight="balanced_subsample",
                                   random_state=args.seed, n_jobs=-1)
    model.fit(X.iloc[train_idx], y.iloc[train_idx])
    predicted = model.predict(X.iloc[test_idx])
    baseline = rule_baseline(X.iloc[train_idx], y.iloc[train_idx], X.iloc[test_idx], y.iloc[test_idx],
                             include_predictions=True, feature=args.rule_feature)
    labels = sorted(set(y.iloc[test_idx]) | set(predicted))
    timed_votes = pd.DataFrame({
        "trial": trial_groups.iloc[test_idx].to_numpy(),
        "truth": y.iloc[test_idx].to_numpy(),
        "forest": predicted,
        "rule": baseline.pop("window_predictions"),
    })
    timed_votes = timed_votes[trial_ids.iloc[test_idx].to_numpy() != ""]
    trial_scores = {}
    if not timed_votes.empty and timed_votes.groupby("trial")["truth"].nunique().eq(1).all():
        trial_votes = timed_votes.groupby("trial")[["truth", "forest", "rule"]].agg(
            lambda values: values.mode().iloc[0])
        for predictor in ("forest", "rule"):
            trial_scores[predictor] = {
                "trials": len(trial_votes),
                "balanced_accuracy": float(balanced_accuracy_score(trial_votes["truth"], trial_votes[predictor])),
                "confusion_matrix_labels": labels,
                "confusion_matrix": confusion_matrix(trial_votes["truth"], trial_votes[predictor], labels=labels).tolist(),
            }
    report = {
        "target": args.target,
        "target_column": target_column,
        "room_name": args.room_name,
        "input": str(input_path),
        "evaluation_scope": args.evaluation_scope,
        "evaluation": ("one group-held-out split by capture session" if args.evaluation_scope == "session"
                       else "one group-held-out split by timed trial; train and test may share a capture session"),
        "split_seed": args.seed,
        "fixed_holdout_session": args.holdout_session,
        "split_attempt": split_attempt,
        "train_sessions": sorted(groups.iloc[train_idx].unique().tolist()),
        "test_sessions": sorted(groups.iloc[test_idx].unique().tolist()),
        "train_windows": int(len(train_idx)),
        "test_windows": int(len(test_idx)),
        "class_counts_train": {str(label): int(count) for label, count in y.iloc[train_idx].value_counts().sort_index().items()},
        "class_counts_test": {str(label): int(count) for label, count in y.iloc[test_idx].value_counts().sort_index().items()},
        "train_timed_trials": int(trial_groups.iloc[train_idx][trial_ids.iloc[train_idx] != ""].nunique()),
        "test_timed_trials": int(trial_groups.iloc[test_idx][trial_ids.iloc[test_idx] != ""].nunique()),
        "deployment_model_fit": ("after holdout evaluation, the saved model is refit on all eligible windows from all sessions"
                                  if args.evaluation_scope == "session"
                                  else "not saved; trial-held-out results are preliminary and do not qualify a deployment model"),
        "accuracy": float(accuracy_score(y.iloc[test_idx], predicted)),
        "balanced_accuracy": float(balanced_accuracy_score(y.iloc[test_idx], predicted)),
        "confusion_matrix_labels": labels,
        "confusion_matrix": confusion_matrix(y.iloc[test_idx], predicted, labels=labels).tolist(),
        "classification_report": classification_report(y.iloc[test_idx], predicted, output_dict=True, zero_division=0),
        "rule_baseline": baseline,
        "trial_level": trial_scores,
        "trial_vote": "Most frequent window prediction; ties use the lowest class label.",
        "warning": ("Prototype estimate only. A single held-out session is not a broad generalization claim."
                    if args.evaluation_scope == "session"
                    else "Preliminary within-session repeatability only. Shared session conditions can make this optimistic; it is not an independent-session generalization result."),
    }
    args.output_dir.mkdir(parents=True, exist_ok=True)
    model_suffix = f"__{room_slug(args.room_name)}" if args.room_name else ""
    scope_suffix = "_evaluation.json" if args.evaluation_scope == "session" else "_trial_heldout_evaluation.json"
    model_path = args.output_dir / f"{args.target}{model_suffix}.joblib" if args.evaluation_scope == "session" else None
    report_path = args.output_dir / f"{args.target}{model_suffix}{scope_suffix}"
    if args.evaluation_scope == "session":
        deployment_model = RandomForestClassifier(n_estimators=250, min_samples_leaf=2,
                                                  class_weight="balanced_subsample",
                                                  random_state=args.seed, n_jobs=-1)
        deployment_model.fit(X, y)
        joblib.dump({"model": deployment_model, "features": feature_columns, "target": args.target,
                     "target_column": target_column, "room_name": args.room_name,
                     "deployment_ready": bool(args.approve_for_live)}, model_path)
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"model": str(model_path) if model_path else None, "report": str(report_path),
                      **{k: v for k, v in report.items() if k not in {"classification_report"}}}, indent=2))


if __name__ == "__main__":
    main()
