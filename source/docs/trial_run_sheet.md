# WiSense trial run sheet

Use this page during each planned collection session. Do not start a labeled trial if the participant count or room setup may change before the timer ends.

## Time budget

Each timed capture is 30 seconds. The four-room occupancy scope is `Living Room/Kitchen`, `Master Bedroom`, `Current Bedroom`, and `Bathroom`; `Third Bedroom` is excluded from sensing and model targets, though it remains on the floor-plan drawing. If the full repeated matrix is feasible, plan 25 whole-home captures and 45 room-session captures (five repetitions of two positive behaviors in each of four rooms, plus five empty-home negatives). That is 35 minutes of recording, plus start delays and setup time. Allow another 30–60 minutes per session for moving participants into position, changing room labels, checking the nodes, and recording notes. This is an estimate; interruptions and participant availability can extend it. If a condition cannot be controlled, skip it and report that coverage as incomplete rather than shortening or relabeling a trial.

## Product definition

WiSense is a local, device-free prototype that listens to Wi-Fi CSI measurements from three ESP32-WROOM-32E receiver nodes and sends them over the home Wi-Fi network to a collector running on the Mac. The prototype is intended to estimate (1) whether the whole home is empty or occupied, (2) a whole-home occupant count up to two people, (3) whether occupants are mostly stationary or moving, and (4) which of four included rooms are occupied: Living Room/Kitchen, Master Bedroom, Current Bedroom, and Bathroom. Third Bedroom is excluded from occupancy sensing and evaluation. The Mac combines synchronized two-second receiver windows. Room outputs use all available receiver features, including for rooms without a nearby ESP. They are experimental estimates, not a safety, security, or emergency system.

Three receivers do not guarantee reliable room-by-room coverage across five rooms. The project may report a room feature only if its held-out evaluation supports it; otherwise report it as a prototype limitation. The sensors detect signal changes and do not identify a person.

## Before collecting

- [ ] Start or confirm the single collector on the Mac. Open `http://127.0.0.1:8080`.
- [ ] Confirm all three receiver cards are live at the same time and packet counts are rising.
- [ ] Confirm the saved raw file name at the top of the session notes. Never overwrite or delete raw captures.
- [ ] Keep the Mac awake, on the same home Wi-Fi, and in the current bedroom. Keep all ESPs powered in their marked locations.
- [ ] Use the included room names exactly: `Living Room/Kitchen`, `Master Bedroom`, `Current Bedroom`, `Bathroom`. Do not start or report a Third Bedroom occupancy trial.
- [ ] Map the three receivers to `Living Room/Kitchen`, `Bathroom`, and `Current Bedroom`. Confirm the map is correct before labeling.
- [ ] Set the trial room to `Whole home` for home-wide trials. For room-specific trials enter one exact target room name.
- [ ] Set duration to 30 seconds. Use the 120-second delayed start for empty-home trials. Use a shorter delay only when everyone is already in position and stationary.
- [ ] Confirm the dashboard says `unlabeled` before each new trial. Use anonymous participant codes only in private notes; do not put names in the app.
- [ ] Tell everyone in the home when collection is active. Collect only with the agreement of everyone who may be sensed.

## Rules while rooms may be occupied by roommates

For a `Whole home` trial, count every person physically in the home, whether or not they are participating. If anyone enters, leaves, or changes the intended movement during the 30 seconds, press **Stop trial**, write `INVALID: count/activity changed`, and do not use that trial as labeled evidence. Wait for `unlabeled` before restarting. Do not guess a count afterward.

For a room-specific positive trial, all people staying in the home must be in the target room for the whole capture. Anyone else must leave the home. If that arrangement cannot be guaranteed, skip the trial. For the negative condition, the whole home must be empty. The exterior-movement challenge is a separate labeled condition and must not be mixed with the ordinary empty baseline.

The live unlabeled collector may keep running when other people are home. Those packets remain unlabeled and must not be converted into ground truth later.

## Session A — whole-home behavior

Set the room to `Whole home`. Keep the receiver positions and Wi-Fi setup unchanged. Use this order to start with a clean baseline, then increase activity and headcount. Repeat each feasible condition five times. Rotate the stationary person's location across repetitions; moving repetitions use the same safe, ordinary route through the living/kitchen and bedrooms, without entering the bathroom if that is unsafe or disruptive.

| Order | Dashboard label | People in the whole home | Behavior | Duration | Ground-truth check |
|---|---|---:|---|---:|---|
| 1 | `empty` | 0 | Everyone exits; move away from the home | 30 s | Nobody remains inside |
| 2 | `one_stationary` | 1 | Stay in a chosen spot without walking | 30 s | Exactly 1 person inside |
| 3 | `one_moving` | 1 | Walk the agreed route at a normal pace | 30 s | Exactly 1 person inside |
| 4 | `two_people_stationary` | 2 | Both stay still in chosen spots | 30 s | Exactly 2 people inside |
| 5 | `two_people_moving` | 2 | Both walk the agreed route naturally | 30 s | Exactly 2 people inside |

For an empty trial, choose the 120-second delay, start it, leave the home promptly, then stay still outside and as far from the exterior walls as practical for the full 30-second capture. Do not walk around the house during this ordinary empty baseline. Note the approximate outside distance in the session record; if someone moves near the home, invalidate the ordinary baseline or repeat it. The Mac and collector stay inside; the ESP boards send wirelessly. Test movement near the home only as the separately tagged exterior-movement challenge.

For a stationary trial, agree the participant position before starting. Do not interpret “stationary” as a whole room being empty; it means the stated participant count stays still somewhere inside the home. Use notes to record the broad zone, such as `living/kitchen`, without a person's name.

## Session B — four-room occupancy

Do this after Session A and only when the room can be isolated from roommate traffic. Keep the chosen participant(s) in the target room for the entire capture; other people leave. Set the dashboard room to the exact target name and use the matching count. For a simple room-presence target, the useful labels are an empty-home negative and a target-room positive. Start with one person, then add moving or multiple-person variants when space and participants allow. Do not force multiple people into a small room.

| Target room | Receiver placement | Negative label | Positive setup |
|---|---|---|---|
| `Living Room/Kitchen` | Receiver A in that zone | `empty`, count 0, Whole home | One person stationary, then moving in that room |
| `Master Bedroom` | No nearby receiver | `empty`, count 0, Whole home | One person stationary, then moving in that room |
| `Current Bedroom` | Receiver C in that room | `empty`, count 0, Whole home | One person stationary, then moving in that room |
| `Bathroom` | Receiver B in that room | `empty`, count 0, Whole home | One person stationary, then moving in that room if safe and practical |

Collect repeated positive setups in each included room, plus repeated empty-home trials. Repeat the matrix in a second independent collector session on another run. Session-held-out evaluation needs both empty and occupied examples for each room in both sessions. A room that lacks this evidence is not evaluated and must not be presented as a validated room output. Occupancy labels mean “at least one person in the named room”; the room model does not estimate how many people are in each room.

Because the five room trials use the three receivers together, keep all three powered and online for every capture. The sensors need not be plugged into the Mac by USB. Room targets without nearby receivers are a test of the combined signal pattern, not a guarantee of coverage.

## Exterior movement challenge

Run only after ordinary empty trials. Leave the indoor rooms empty, choose the `Outside movement challenge` variation, and set `empty`, `Whole home`, count 0. One consenting participant walks a defined path outside at a noted approximate distance; do not enter the home. Capture 30 seconds and record the route/distance. This identifies possible outside-motion false alarms; it is not an occupancy-positive label.

## After each trial

1. Confirm the app returned to `unlabeled` and the receivers remained live.
2. Record the trial label, target room, actual count, behavior, repetition, and any interruption in the notes table below.
3. If interrupted, mark the trial invalid. Do not try to repair its label from memory.
4. Keep the collector running between trials. Start a separate collector run for Session B so the final evaluation can hold out a complete file.

For any invalid attempt, preserve the raw JSONL unchanged and add its exact session filename, trial ID, and reason to `data/invalid_trials.json`. The dataset exporter skips packets from those trials, and the capture audit marks them `INVALID — excluded`. Do not use the audit report's renumbered display name in the manifest; use the original trial ID from the collector/dashboard.

## Session notes

| Session file | Date/time | Trial ID or order | Label / variant | Room | Actual count | Behavior / broad location | Valid? | Notes (door, receiver drop, interruption) |
|---|---|---|---|---|---:|---|---|---|
|  |  |  |  |  |  |  |  |  |

## After a collector session

1. Run `python3 tools/audit_captures.py` and review durations, labels, receiver coverage, packet gaps, and sparse windows.
2. Run `.venv/bin/python tools/prepare_dataset.py` to rebuild the feature tables.
3. Train and evaluate `moving` and `occupant_count` from synchronized whole-home rows with `.venv/bin/python tools/train_model.py`.
4. Train one room-presence model per included room from synchronized system features with `.venv/bin/python tools/train_model.py --target room_occupied --room-name "ROOM NAME"`. Evaluate every model by held-out collector session; do not split adjacent windows between train and test. Omit `Third Bedroom`.
5. Compare the all-receiver configuration with single-receiver-room configurations on the same held-out sessions using `.venv/bin/python tools/compare_receiver_configs.py --target room_occupied`.
6. Report class counts, session counts, balanced accuracy, per-class recall, and confusion matrices. Mark insufficiently supported rooms as unvalidated.

