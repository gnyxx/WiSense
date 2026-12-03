#!/usr/bin/env python3
"""Evaluate a separate zero/one-person session with optional empty-home calibration."""

import argparse
import json
from pathlib import Path

import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import balanced_accuracy_score, confusion_matrix


def read(path: Path) -> pd.DataFrame:
    data = pd.read_csv(path)
    return data.loc[data.all_receiver_count.eq(3) & data.trial_variant.eq("baseline")].copy()


def summarize(frame, label, predictions, labels):
    window = frame[["trial_id", "condition", label]].assign(prediction=predictions)
    trials = window.groupby("trial_id").agg(
        actual=(label, "first"), condition=("condition", "first"),
        prediction=("prediction", lambda votes: votes.mode().iloc[0]))
    return {
        "labels": labels,
        "test_windows": len(window),
        "window_balanced_accuracy": balanced_accuracy_score(window[label], window.prediction),
        "window_confusion": confusion_matrix(window[label], window.prediction, labels=labels).tolist(),
        "test_trials": len(trials),
        "trial_balanced_accuracy": balanced_accuracy_score(trials.actual, trials.prediction),
        "trial_confusion": confusion_matrix(trials.actual, trials.prediction, labels=labels).tolist(),
        "trial_conditions": {
            key: {"correct": int(g.actual.eq(g.prediction).sum()), "total": len(g)}
            for key, g in trials.groupby("condition")
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development", type=Path, required=True, help="Combined development system_features.csv")
    parser.add_argument("--holdout", type=Path, required=True, help="Independent holdout system_features.csv")
    parser.add_argument("--calibration-trial", required=True, help="ID of the separate empty-home calibration")
    parser.add_argument("--rooms", nargs="+", required=True, help="Exact room labels")
    parser.add_argument("--movement-threshold", type=float, required=True, help="RSSI threshold fixed on earlier data")
    args = parser.parse_args()
    train = read(args.development)
    session4 = read(args.holdout)
    calibration_rows = session4.trial_id.eq(args.calibration_trial)
    test = session4.loc[~calibration_rows].copy()
    ref = session4.loc[calibration_rows]
    rooms = args.rooms
    if train.empty or test.empty or set(train.trial_id).intersection(test.trial_id):
        parser.error("development and scored holdout must contain separate, nonempty sets of trials")
    if ref.empty or not ref.occupant_count.eq(0).all() or not ref.condition.eq("empty").all():
        parser.error("the specified calibration trial must be a separate empty-home recording")
    if not test.occupant_count.isin([0, 1]).all() or not test.loc[test.occupant_count.eq(1), "trial_room"].isin(rooms).all():
        parser.error("scored holdout trials must be empty or one person in a specified room")
    if set(test.loc[test.occupant_count.eq(1), "trial_room"]) != set(rooms) or not test.occupant_count.eq(0).any():
        parser.error("scored holdout must include empty home and each specified room")
    for frame in (train, test):
        frame["presence"] = frame.occupant_count.gt(0).astype(int)
        frame["location"] = frame.trial_room.where(frame.presence.eq(1), "Empty")

    features = [c for c in train.columns if "__" in c and c in test and not train[c].isna().any() and not test[c].isna().any()]
    if not features or ref[features].isna().any().any():
        parser.error("all required signal features must be available in the calibration")
    raw_train, raw_test = train[features], test[features]
    train_refs = train.loc[train.occupant_count.eq(0)].groupby("session")[features].median()
    if set(train_refs.index) != set(train.session):
        parser.error("each development session requires empty-home reference windows")
    cal_train = raw_train - train_refs.reindex(train.session).set_axis(train.index)
    cal_test = raw_test - ref[features].median()

    results = {}
    for task, label, train_mask, labels in (
        ("presence", "presence", train.presence.isin([0, 1]), [0, 1]),
        ("single_person_room", "location", train.location.isin(["Empty", *rooms]) & train.occupant_count.le(1), ["Empty", *rooms]),
        ("movement", "moving", train.moving.isin([0, 1]), [0, 1]),
    ):
        results[task] = {}
        for method, train_x, test_x in (("uncalibrated", raw_train, raw_test), ("calibrated", cal_train, cal_test)):
            model = RandomForestClassifier(n_estimators=250, min_samples_leaf=2, class_weight="balanced_subsample", random_state=42, n_jobs=2)
            model.fit(train_x.loc[train_mask], train.loc[train_mask, label])
            results[task][method] = summarize(test, label, model.predict(test_x), labels)
            results[task][method]["train_trials"] = train.loc[train_mask].trial_id.nunique()

    results["movement"]["fixed_rssi_threshold"] = summarize(
        test, "moving", test["all__rssi_std"].ge(args.movement_threshold).astype(int), [0, 1]
    )
    report = {
        "development_trials": train.trial_id.nunique(),
        "holdout_trials": test.trial_id.nunique(),
        "holdout_windows": len(test),
        "calibration_windows": len(ref),
        "movement_threshold": args.movement_threshold,
        "results": results,
    }
    print(json.dumps(report, indent=2, default=lambda value: value.item()))


if __name__ == "__main__":
    main()
