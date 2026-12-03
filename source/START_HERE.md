# WiSense: start here

This guide is for a new user installing the WiSense prototype. It explains the hardware, first setup, dashboard, and Away Mode. The system is a research prototype, not a security product.

## What you need

- Three classic ESP32-WROOM-32E development boards and USB data cables.
- A Mac on the same **2.4 GHz Wi-Fi network** as the ESP32 boards.
- An existing Wi-Fi router. The router supplies the radio traffic used for CSI; the ESP32 boards act as receivers.
- Espressif ESP-IDF 6.1 to configure and flash receiver firmware.
- Python 3.12 for the collector, dashboard, and analysis tools.

During collection, place and power the boards around the home. They send CSI measurements wirelessly to the Mac; USB is only needed for flashing or power. Keep the Mac and boards on the same home network. Pick a stable spot for each receiver and keep the positions fixed during a session.

## First-time installation

1. Install ESP-IDF 6.1 and Python 3.12. For offline model evaluation or phone push, also install the optional Python packages from the project folder:

   ```sh
   python3.12 -m venv .venv
   .venv/bin/python -m pip install -r tools/requirements.txt
   ```

2. Configure the receiver's Wi-Fi network. Activate ESP-IDF and open the firmware configuration:

   ```sh
   source "$HOME/.espressif/tools/activate_idf_v6.1.sh"
   cd firmware/wifi_csi_node
   idf.py set-target esp32
   idf.py menuconfig
   ```

   Under **WiSense receiver configuration**, enter the home 2.4 GHz Wi-Fi name and password. Use a network that lets the receivers and Mac communicate with each other. Keep credentials on the owner's Mac; they are not included in this package.

3. Return to the project folder. Connect **one board at a time**, find its serial port with `ls /dev/cu.*`, then flash it:

   ```sh
   cd ../..
   bash tools/flash_node.sh /dev/cu.usbserial-PORT
   ```

   Replace the example port with the actual port shown on the Mac. Wait for the serial monitor to report that the receiver is online. Press **Ctrl+]** to leave the monitor, then repeat for the other two boards. Place each receiver in its planned location and connect it to USB power.

4. Start the Mac collector and dashboard. Keep this Terminal window open:

   ```sh
   python3.12 tools/wisense_server.py
   ```

   If you installed the optional packages, start with `.venv/bin/python tools/wisense_server.py` to make them available.

5. Open `http://127.0.0.1:8080`. Confirm all three receivers show **LIVE**. Assign each receiver to its room, save the room layout, and check that the live signal plot updates. Run one collector at a time. It listens for receiver packets on UDP port 3333 and serves the dashboard on port 8080. If no receivers appear, confirm they joined the same network and allow incoming connections for Python if macOS asks.

## Replay a recording

Open **History** and choose a recording by its date and time range. Drag the timeline to any time in that range or choose **Play**. Use **Refresh** to pick up newly saved history. Amber markers show changes in receiver signal variation using the current room layout and assignments.

Ordinary monitoring saves one compact signal summary per completed two-second window to `data/history/`. WiSense retains 30 calendar days of these summaries and removes older daily files at collector startup or when new data arrives on a new day. Labeled trials save raw CSI and training labels to `data/raw/`. Existing raw captures stay available for replay and research and are retained until manually removed.

## Configure household devices and Away Mode

For phone access and background push, follow the [private HTTPS setup guide](docs/remote_access.md).

Away Mode uses two separate observations: (1) an experimental movement-like Wi-Fi signal, and (2) whether registered household devices reply to a network ping. It does not identify a person or determine that someone is an intruder.

1. In **Away Mode**, set expected household size to **1 or 2**. This is a setup value, not a live occupancy count.
2. Reserve stable home Wi-Fi IPs in the router. Under each person, add at least one device they normally take with them to **Away checks**. Put devices that typically stay home under **Other devices**. A person can register multiple devices. WiSense pings only devices in **Away checks**. Save the settings. Some phones use a private Wi-Fi address or sleep in a way that prevents ping replies; check the actual router reservation and test each device while at home.
3. To receive alerts when the dashboard is closed, open WiSense on the phone through the private Tailscale HTTPS address, allow notifications, choose **Enable background push**, then choose **Send test message**. Confirm the phone receives it. Keep the Mac, collector, and network online.
4. Arm **Away Mode** after household members leave. A possible-activity alert can appear only when the movement-like signal crosses its current threshold and all devices in Away checks have recently failed to respond. Auto-Away is optional and uses the same ping check.

The current alert is a heuristic with a two-minute repeat limit. Ping failure does not prove a device is disconnected from Wi-Fi. The signal can false-alarm or miss movement. In normal (disarmed) mode, the prototype cannot determine whether an extra person is present when household devices are online. Do not use it for real security or emergency response.

## Trials, models, and data

Use [the campaign checkpoint](docs/new_wifi_checkpoint.md) for the December 1 Wi-Fi setup and its active trial matrix. The earlier protocol and trial sheet provide background. Obtain consent, keep the scenario stable for each capture, and check receiver coverage. The Mac records raw CSI while a trial label is active.

The checkpoint includes the fixed-holdout evaluation command. Earlier room and people-count models did not pass held-out evaluation and remain disabled. The live amber room markers show receiver signal variation, not occupied-room predictions.

## What's in the handoff

- `firmware/wifi_csi_node/`: ESP-IDF receiver firmware source.
- `tools/wisense_server.py`: Mac collector, dashboard, Away Mode prototype, and notification path.
- `tools/evaluate_campaign.py`, `tools/prepare_dataset.py`, and `tools/train_model.py`: data preparation and fixed-holdout evaluation.
- `docs/`: experiment notes and private remote access instructions.

The source package excludes Wi-Fi credentials, local room/device configuration, raw CSI, private keys, push subscriptions, model files, and compiled build output. Configure these locally on the computer that runs the system.
