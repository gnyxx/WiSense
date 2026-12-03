# Primary sources for the WiSense methodology presentation

These sources support the measurement choices and research context. Published results belong to their authors' test environments; they are not evidence of WiSense performance. The final presentation must report only measurements from our own labeled trials and held-out evaluation.

## Hardware and CSI collection

Espressif Systems. *Wi-Fi Vendor Features — ESP32 — ESP-IDF Programming Guide, release v6.1.* [CSI documentation](https://docs.espressif.com/projects/esp-idf/en/release-v6.1/esp32/api-guides/wifi-driver/wifi-vendor-features.html).

- The guide documents enabling CSI, registering `esp_wifi_set_csi_rx_cb`, configuring CSI with `esp_wifi_set_csi_config`, and enabling it with `esp_wifi_set_csi`.
- The guide says that when `first_word_invalid` is true, the first four CSI bytes are invalid on ESP32. The shared WiSense preprocessing removes those four bytes before computing amplitude features.
- It says the CSI callback executes in the Wi-Fi task and should avoid lengthy work. WiSense therefore keeps processing and network forwarding out of the callback path.
- Cite this for the ESP32 CSI capture procedure and firmware architecture, not as evidence that CSI can distinguish our trial conditions.

## Device-free occupancy and multi-room context

Zou, H., Zhou, Y., Yang, J., & Spanos, C. J. (2018). Device-free occupancy detection and crowd counting in smart buildings with WiFi-enabled IoT. *Energy and Buildings, 174*, 309–322. [https://doi.org/10.1016/j.enbuild.2018.06.040](https://doi.org/10.1016/j.enbuild.2018.06.040).

- This primary experimental study presents WiFree, using CSI for device-free occupancy detection and crowd counting across three indoor environments.
- Use it to motivate the research question and explain that CSI has been explored for occupancy/count estimation. Do not compare its reported accuracy directly with WiSense; its hardware, traffic, features, collection protocol, and evaluation differ.

Shen, L.-H., Hsiao, A.-H., Chu, F.-Y., & Feng, K.-T. (2024). Time-Selective RNN for Device-Free Multi-Room Human Presence Detection Using WiFi CSI. *IEEE Transactions on Instrumentation and Measurement, 73*, Article 2505817. [https://doi.org/10.1109/TIM.2023.3348887](https://doi.org/10.1109/TIM.2023.3348887). [Author preprint](https://arxiv.org/abs/2304.13107).

- This primary study examines multi-room sensing and discusses sensitivity to room partitions, line-of-sight conditions, multipath, and receiver placement.
- Use it to justify testing multiple receiver locations and documenting room/layout conditions. Its architecture and reported performance are not the same as the three ESP32-WROOM-32E WiSense setup.

Park, S., Joo, J., & Kim, S. C. (2025). Device-Free Occupancy Detection via Wi-Fi CSI and Deep Residual CNN. In *Proceedings of the 2025 16th International Conference on Ubiquitous and Future Networks (ICUFN)*. [https://doi.org/10.1109/ICUFN65838.2025.11169962](https://doi.org/10.1109/ICUFN65838.2025.11169962). [Conference program](https://www.manuscriptlink.com/society/kics/conference/icufn2025/programBook).

- The paper reports an ESP32-based single-room, binary empty/one-person experiment with its own collection and model setup.
- Use it as a recent low-cost ESP32 CSI precedent. Its stated packet rate and results must not be attributed to WiSense or used as an expected accuracy target.

## Methodological guardrails for our study

- Define the tested environment, receiver placements, router/Wi-Fi conditions, door state, and trial labels so another person could repeat a session.
- Keep adjacent windows from one recording together during evaluation. Split by independent capture session; report the number of sessions and trials alongside metrics.
- Report a transparent simple rule baseline as well as the supervised classifier, class-wise precision/recall/F1, balanced accuracy, and confusion matrices.
- Keep unlabeled setup telemetry out of training and evaluation. Record missing nodes and long packet gaps rather than silently discarding them.
- State the study's limits: a small home deployment with three classic ESP32 receivers, short collection time, and room/layout-specific evidence cannot establish broad generalization.
- Do not claim identity recognition, exact X/Y tracking, or general-purpose intrusion detection.
