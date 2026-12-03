# WiSense CSI collection protocol

Use this protocol to generate labels for the receiver setup in the home's current floor plan. The experiment is device-free: participants do not wear or carry transmitters. The ESP32 nodes and router remain fixed during a session.

## Before a session

1. Place and label each receiver node. Record its MAC address, room name, approximate height, distance to the router, and orientation.
2. Record the router model if known, Wi-Fi band/channel if known, and whether doors are open or closed. Keep node and router locations fixed during a session.
3. Start a fresh collector run for each independent session so the saved log can be held out during evaluation.
4. Confirm the dashboard sees every expected node and is receiving CSI packets. The collection panel reports how many of the three expected receivers are live; wait for all three before planned multi-receiver trials. If you deliberately collect with fewer, document the session as a partial-receiver pilot and exclude it from the three-receiver comparison.
5. Keep the Mac awake and connected to the same Wi-Fi network throughout a session. Watch node status during trials; if a required node goes offline or a long capture gap occurs, stop the trial and record it as interrupted rather than treating it as a complete sample.
6. Record no audio or video. Use consented participants and scenario labels only; do not enter personal names.

## Primary: whole-home occupancy and movement trials

For the core system-level count and movement evaluation, keep the three receivers fixed in their assigned rooms and vary the number and activity of people across the whole home. In the dashboard, enter `Whole home` as the trial room. Have only the labeled participants inside the monitored home; additional people should leave for that timed trial. Everyone should agree to participate. Do not record names, audio, or video as part of CSI collection.

Collect these conditions, repeating each at least five times when feasible:

| Label | Whole-home setup |
|---|---|
| `empty` | Everyone leaves the home; count 0 |
| `one_stationary` | One person stays still in the home; count 1 |
| `one_moving` | One person walks naturally through the home; count 1 |
| `two_people_stationary` | Two people stay still; count 2 |
| `two_people_moving` | Two people move naturally through the home; count 2 |

Use a consistent 30-second duration for each trial. For stationary trials, each participant chooses a spot and stays there without walking; vary the spot across repetitions so the result is not tied to one location. With multiple stationary participants, distribute them across monitored areas when practical and record the locations in anonymous session notes. For moving trials, use the same ordinary walking route through the monitored areas each time, at a steady pace. Set up participants before starting the timer; keep the number of people fixed until the trial ends. Moving and stationary are separate labels, so do not combine people sitting and moving under one condition. If someone enters or leaves, stop the trial and treat it as interrupted. Wait for the dashboard to return to `unlabeled` before starting the next trial. These whole-home trials support movement and total-count models. They do not establish which individual room is occupied.

## Follow-up: four-room occupancy trials

Room-by-room occupancy is a separate binary target for each included room. The four target names for this project are `Living Room/Kitchen`, `Master Bedroom`, `Current Bedroom`, and `Bathroom`. `Third Bedroom` is outside the sensing and model scope and must not be trained or reported as an occupancy target, even though it remains visible in the saved floor plan. For a positive trial, keep the consenting participant inside the target room; everyone else must leave the monitored home. For a negative trial, everyone leaves the home. Collect at least five empty and five one-person positive trials per room in each independent session when feasible. A one-person stationary and a one-person moving condition are useful separate positive variants. Add multi-person room trials only when safe and practical; the room target means “one or more people in this room,” not a room-level person count.

For each room, collect at least five repetitions of each condition when feasible and when enough participants are available:

| Label | Setup |
|---|---|
| `empty` | Room empty for 30 seconds |
| `one_stationary` | One participant stands or sits still in the target room for 30 seconds |
| `one_moving` | One participant walks slowly within the target room for 30 seconds |
| `two_people_stationary` | Two participants remain in the target room for 30 seconds |
| `two_people_moving` | Two participants move naturally within the target room for 30 seconds |

For each room-specific trial, choose the condition label, enter that exact room name and matching occupant count, choose 30 seconds, and use **Start timed trial**. Use the start delay to establish the setup before capture. Packets stay `unlabeled` until the countdown finishes. For empty-home trials, use a 120-second delay, leave promptly, then remain still outside and as far from exterior walls as practical for the capture. Record the approximate distance; treat movement near the home as a separate exterior-motion challenge. Keep the Mac awake and collector running inside; the ESPs continue sending over Wi-Fi. The collector gives each trial a unique ID and automatically returns to `unlabeled` when the timer expires. If another person enters or leaves, stop the trial and mark it invalid. Confirm `unlabeled` before the next trial. A room model requires empty and occupied examples from at least two independent collector sessions, with both classes represented in each; otherwise its evaluation must be reported as unavailable or preliminary.

## Variation trials

After the basic conditions, collect separate sessions with a door state changed, a common furniture/layout change, and (if safely feasible) movement outside the monitored home while the indoor rooms remain empty. For the exterior-motion condition, choose **Outside movement challenge** in the trial variation selector, keep the indoor label and occupant count at `empty`/0, and record the outside participant's approximate location and distance in the session notes. The variation is saved with every CSI packet and carried into the feature tables, so false occupancy estimates can be separated from ordinary empty-room trials. Document each change, then repeat the same labeled trials. Do not mix changed and original layouts or exterior-motion and ordinary empty-room trials without marking which setup was used.

## Session notes

For each collector file, note the date/time, rooms covered, node placements, layout condition, Wi-Fi channel if known, participants as anonymous codes, trial order, and any dropped nodes or unusual events. Keep these notes separate from identity data.

## Evaluation rules

- Keep trials from the same collector session together. Split evaluation data by session, not random packets or adjacent windows.
- To make a class-covered session holdout possible, collect every class you intend to evaluate in at least two independent capture sessions. Repeating a condition many times in only one session does not replace an independent session; the model trainer checks for a split with every target class represented in both training and test sessions.
- Report accuracy, balanced accuracy, per-class precision/recall/F1, and the confusion matrix for both the rule baseline and random-forest classifier.
- Report the number of trials, rooms, people, sessions, and nodes behind each result.
- After each collector session, run `python3 tools/audit_captures.py` and review the timed-trial table for consistent condition, room, count, duration, packet volume, receiver coverage, and per-receiver windows meeting the eight-packet feature threshold. Treat an interrupted or mixed-label trial as invalid or relabel it only when the ground truth is certain; keep the original raw capture intact.
- Compare one-receiver and multi-receiver configurations on matching sessions.
- Compare false-positive rates on ordinary baseline trials and the explicitly tagged exterior-motion challenge.
- Treat missed packets, low signal variation, unassigned rooms, and layout changes as results to document, not records to silently discard.
- If a class has too few examples for held-out evaluation, report that the result is preliminary and collect more sessions.

## Prepare and train the baseline models

After assigning every receiver to a room and collecting multiple independent session files, run the following from the project folder. If the ESP32 packet metadata sets `first_word_invalid`, the processor drops the first four CSI bytes, as specified by Espressif for classic ESP32. Fixed, non-overlapping two-second windows are anchored to the first valid packet in each capture session and shared by all receivers, so whole-home rows combine matching time intervals. Each window includes per-packet CSI/RSSI summaries and temporal amplitude standard deviation, coefficient of variation, and range. The live estimator uses the same cleaned CSI values, window boundary, and shared aggregation function as offline training.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r tools/requirements.txt
.venv/bin/python tools/prepare_dataset.py
.venv/bin/python tools/train_model.py --target moving
.venv/bin/python tools/train_model.py --target occupant_count
.venv/bin/python tools/train_model.py --target room_occupied --room-name "Living Room/Kitchen"
.venv/bin/python tools/train_model.py --target room_occupied --room-name "Master Bedroom"
.venv/bin/python tools/train_model.py --target room_occupied --room-name "Current Bedroom"
.venv/bin/python tools/train_model.py --target room_occupied --room-name "Bathroom"
.venv/bin/python tools/compare_receiver_configs.py --target room_occupied
.venv/bin/python tools/compare_receiver_configs.py --target occupant_count
.venv/bin/python tools/compare_receiver_configs.py --target moving
```

The synchronized system table derives a separate room-presence label for each floor-plan room from controlled room-specific trials. It aggregates features from all receivers, allowing evaluation of rooms without a nearby receiver. Movement and approximate whole-home count use synchronized multi-receiver windows. Trial IDs are retained as metadata, and windows from different timed trials are not merged. The dataset exporter requires at least eight labeled packets in a two-second window by default, matching the live model's minimum history; it reports how many sparse labeled windows it excludes, and the raw log is preserved. Each model command searches session-held-out splits for one that represents every target class in both train and test; it stops with a data-collection message if no such split is found, then refits the saved live model on all eligible sessions. The room comparison evaluates each named room target against the all-receiver features and each individual receiver-room feature group on matching held-out windows. It writes `models/receiver_comparison.json`. Review generated evaluation JSON and confusion matrices before describing any result as successful. The dashboard's room and count estimates remain experimental until held-out evidence supports them. Away Mode uses a separate provisional rule: an experimental three-window movement-like signal plus no response from any registered household-device IP. It can miss activity or false-alarm, cannot identify a person, and needs an end-to-end test before anyone relies on it.
