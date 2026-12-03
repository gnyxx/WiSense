# WiSense new Wi-Fi campaign checkpoint

## Collection

Sessions 1–3 contain 33, 17, and 17 accepted 30-second trials. Session 4 adds 20 scored trials and a separate 60-second empty-home calibration. Keep cancelled and superseded attempts excluded through the local invalid-trial manifest.

| Session | Trial matrix | Role |
|---|---|---|
| 1 | Three repetitions of each of the 11 baseline conditions | Development |
| 2 | One repetition of each baseline condition, plus three two-person stationary and three two-person walking trials | Development |
| 3 | One repetition of each baseline condition, plus three two-person stationary and three two-person walking trials | Fixed holdout in the first evaluation, development in the later evaluation |
| 4 | Four empty-home trials, eight stationary and eight walking trials across four rooms | Independent zero/one-person holdout |

The 11 baseline conditions cover empty home, one person stationary and walking under `Whole home`, and one person stationary and walking in each of `Bedroom 2`, `Bathroom`, `Living Room`, and `Kitchen`. The Kitchen has no assigned receiver. Master Bedroom and exterior movement are outside this evaluation.

Run each new session in a separate acquisition block and fresh collector capture file. Keep receiver positions and Wi-Fi setup fixed. Verify all three receivers, the room label, the actual number of people inside, and the intended behavior before recording. Record any invalid trial ID and reason in the campaign's local invalid-trial manifest. Preserve raw captures.

Keep two-person trials in a separate, clearly documented block while participant availability is limited. For a three-class 0/1/2 result, development and the predeclared holdout need two-person data as well as matched empty and one-person controls under the same acquisition conditions. If two-person data comes from just one block, report it as exploratory.

## Evaluation

From the campaign root, use the Python environment created in the first-run guide. Set the three variables to your approved raw capture paths before running this command. Use `--prepare-only` with any collected session to verify coverage without fitting.

```sh
.venv/bin/python tools/evaluate_campaign.py "$SESSION_1" "$SESSION_2" "$SESSION_3" \
  --holdout "$SESSION_3" --output-dir data/processed/new_wifi_final \
  --rooms 'Bedroom 2' Bathroom 'Living Room' Kitchen
```

- The workflow removes partial boundary windows, excludes manifest entries, and requires all three assigned receivers in each synchronized window. Use the trial coverage table to check for missing conditions before reporting scores.
- The workflow uses whole-home 0/1 trials for primary movement and presence. Room evaluation uses explicit one-person room labels and whole-home empty captures. Movement compares a Random Forest with an all-receiver RSSI-variation threshold fit only on development data. The evaluator reports window and trial scores and uses the specified test session for each eligible target.
- Review balanced accuracy, the confusion matrix, and class support together. Small trial counts limit the conclusions. Keep live occupancy and count estimates disabled and report any skipped target or missed class.

### December 2 fixed-holdout results

The three sessions yielded 936 synchronized two-second windows from 67 accepted trials. Sessions 1 and 2 supplied development data. Session 3 was the fixed holdout and contributed 238 windows. The target-specific test sets below overlap.

| Target | Session 3 test support | Outcome |
|---|---|---|
| Whole-home movement | 3 trials, 42 windows | RSSI variation threshold reached 98.2% balanced accuracy with one false movement window and zero missed movement windows. Random Forest reached 76.8%. |
| Whole-home presence, 0/1 | 3 trials, 42 windows | Random Forest predicted occupied for all windows, missing all 14 empty windows. |
| Whole-home count, 0/1/2 | 9 trials, 126 windows | Random Forest reached 36.1% balanced accuracy and missed all 14 empty windows. |
| Room occupancy | 9 trials, 126 windows per classifier | Random Forest detected 8 of 28 Living Room occupied windows and produced 37 false positives. It detected 0 of 28 occupied windows each for Bedroom 2, Bathroom, and Kitchen. |

The movement threshold got all three whole-home trial votes correct, including the single walking trial. This small held-out set supports a preliminary movement result. Keep the experimental receiver markers labeled as signal variation and leave occupancy and count inference disabled.

### Session 4 held-out results

Sessions 1–3 supplied 67 development trials. Session 4 supplied 20 scored trials and 279 synchronized two-second windows. A separate 60-second empty-home recording supplied 29 calibration windows only. The evaluator excludes the calibration recording from scoring. The Session 4 capture was split from the earlier collector file using recorded trial boundaries before preprocessing. The original records stay local.

| Target | Session 4 outcome |
|---|---|
| Movement | The Random Forest classified 20/20 trials by majority vote and reached 93.9% balanced accuracy per window. The fixed RSSI threshold classified 19/20 trials. |
| Whole-home presence | Both Random Forest variants classified all four empty-home trials as occupied. |
| Room location | Empty-home calibration improved five-class trial-level balanced accuracy from 20% to 40%. The calibrated model located 4/8 walking and 1/8 stationary trials correctly. |

To reproduce these metrics, run `tools/evaluate_calibrated_holdout.py` with the existing development and isolated holdout `system_features.csv` files, the calibration trial ID, the exact room labels, and the earlier fitted RSSI threshold (0.4818807062998862). Run the script with `--help` for arguments.

### Original research questions

- The three-receiver setup supported live signal visualization and preliminary movement classification. It did not provide reliable occupancy counting or room localization.
- The earlier receiver-subset movement comparison produced mixed results on a small trial-held-out split. The minimum effective receiver count remains undetermined.
- Empty-home calibration does not test robustness to furniture or layout changes. That comparison remains open.
- The December indoor trials do not establish whether outside movement can be separated from indoor occupancy.

## Away Mode and delivery

On December 2, Away Mode logged a live possible-activity event and the corresponding notification reached an iPhone over cellular. The phone had home Wi-Fi off and was the only device enrolled in Away checks. The event fired before the planned walk while people were still inside. This confirms delivery in that test. The cause of the signal change, the false-alarm rate, and intrusion detection were not established.
