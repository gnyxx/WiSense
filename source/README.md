# WiSense

WiSense explores privacy-aware indoor occupancy sensing from Wi-Fi Channel State Information (CSI). The current prototype target is three classic ESP32-WROOM-32E development boards connected to the same 2.4 GHz home Wi-Fi network. Each board acts as a CSI receiver, pings the router, and sends CSI measurements over UDP to a laptop elsewhere on the network.

**New to the project? Start with [START_HERE.md](START_HERE.md)** for required hardware, first-time installation, flashing, dashboard setup, and Away Mode configuration.

## Current prototype

Three ESP32-WROOM-32E receivers send CSI over the existing 2.4 GHz Wi-Fi network to a Mac. The local dashboard shows receiver status, live signal plots, room assignments, a floor-plan view, timed collection, and saved-session playback. Amber markers display changes in receiver signal variation. Occupancy and people-count estimates are disabled. Away Mode can send a possible-activity alert when its movement-like signal is active and enrolled devices fail to respond.

## Run the collector

Use Python 3.12 from the directory containing this README:

```sh
python3.12 tools/wisense_server.py
```

The collector uses UDP port 3333 and serves the dashboard at `http://127.0.0.1:8080`. Local capture, signal visualization, and timed labels use the standard library. Run one collector at a time. Ordinary monitoring saves compact replay summaries for 30 calendar days. A raw CSI file is created only when a labeled trial receives packets. Stop with **Control+C** after any active trial ends.

Install optional packages to run the offline model evaluation or use background push:

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r tools/requirements.txt
.venv/bin/python tools/wisense_server.py
```

See [the campaign checkpoint](docs/new_wifi_checkpoint.md) for the December evaluation, including the separate Session 4 holdout. See [private remote access](docs/remote_access.md) for authenticated phone access and Web Push.

## Repository map

- `firmware/wifi_csi_node/`: ESP-IDF firmware for each of the three receiver boards.
- `tools/wisense_server.py`: laptop UDP collector, raw JSONL recorder, and live local dashboard. Its system-level inference now combines receiver features only when they belong to the same completed two-second capture window, matching the offline dataset alignment.
- The collection panel warns when fewer than the three expected receivers are live. Timed trials clear room/count context when a trial ends.
- `tools/flash_node.sh`: one-at-a-time board setup helper that activates ESP-IDF 6.1, flashes the current firmware to the selected USB serial port, and opens the serial monitor.
- The dashboard includes timed trials that return to `unlabeled` automatically, a local installable app shell, notification plumbing, saved-session CSI playback, manual Away Mode, optional trusted-device Auto-Away, and floor-plan upload with editable room suggestions and sensor-to-room mapping. The Away Mode prototype can raise a **possible activity** alert when its three-window movement-like CSI signal is active and every registered household-device IP fails to respond. Set an expected household size of one or two and group devices by person, with at least one device in Away checks per person. Ping reachability only approximates Wi-Fi presence; sleeping phones may not respond. One controlled configuration delivered a real Away Mode alert to an iPhone over cellular. The signal does not identify people or establish the cause of the alert. Room estimates remain unavailable because no room detector passed held-out evaluation. Background push requires `pywebpush`, a supported browser, notification permission, and a secure HTTPS origin (localhost is also accepted); the Mac and collector must stay online. Use the built-in test-message control to check delivery before relying on it. Private remote access is configured through Tailscale Serve and has been confirmed from the authorized phone. See [private remote access](docs/remote_access.md).
- `tools/prepare_dataset.py`: timed-trial-aware, labeled, fixed two-second CSI feature-window exporter. It drops the first four CSI bytes when ESP32 marks them invalid, includes temporal amplitude standard deviation, coefficient of variation, and range, and shares window math with live inference. Windows from separate timed trials stay separate.
- `tools/audit_captures.py`: privacy-safe raw-capture inventory for later multi-node sessions.
- `tools/telemetry_diagnostics.py`: descriptive CSI amplitude and within-window variation summaries for the newest raw capture; these are signal-quality diagnostics, not occupancy results.
- `docs/remote_access.md`: loopback-only default and requirements for authenticated private remote access.
- `docs/experiment_protocol.md`, `docs/trial_run_sheet.md`, and `docs/session_record_template.md`: controlled CSI trial conditions, data-quality rules, four-room model scope, and per-session evidence log.
- `tools/evaluate_calibrated_holdout.py`: evaluates a separate zero/one-person session with and without empty-home calibration.
- `tools/train_model.py`: session-held-out room occupancy, movement, and whole-home count baseline evaluation after enough trials exist.
- `tools/compare_receiver_configs.py`: compares room-level occupancy and whole-home movement/count models using all receiver-room feature groups versus each single-room group on the same session-held-out windows.
- Timed trials can tag the exterior-movement challenge separately; the feature pipeline preserves that tag and the comparison report breaks out false-positive rates by trial variation.
- `references/methodology_sources.md`: verified primary CSI/occupancy sources and presentation guardrails; published results are explicitly separated from WiSense results.

## Safety and privacy in the study

Collect only the signal measurements needed for the study. Do not record audio or video. Label experiments with scenario codes and avoid collecting personal identifiers. Obtain consent from anyone participating in the room trials, and delete raw data when it is no longer needed.
