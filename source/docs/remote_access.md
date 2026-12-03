# Private remote dashboard access

The WiSense collector listens on `127.0.0.1:8080` by default. Keep it on loopback. For remote viewing, use Tailscale Serve as a private HTTPS reverse proxy; it shares the local service only with devices allowed on the same Tailscale network (tailnet) and provisions HTTPS. The command syntax was rechecked against the official documentation on November 23, 2026: `tailscale serve --bg 8080` runs the HTTPS proxy in the background; check it with `tailscale serve status`, and disable it with `tailscale serve --bg 8080 off`. Do not use Tailscale Funnel, which makes a service public. See the official [Tailscale Serve command reference](https://tailscale.com/docs/reference/tailscale-cli/serve) and [Serve overview](https://tailscale.com/docs/features/tailscale-serve).

## Configure the collector password

The dashboard has a second, application-level password gate. Set `WISENSE_ACCESS_PASSWORD` before starting the collector; passwords must be at least 12 characters. A silent prompt avoids putting the password itself into shell history:

```zsh
read -s 'WISENSE_ACCESS_PASSWORD?Enter a WiSense dashboard password: '
export WISENSE_ACCESS_PASSWORD
.venv/bin/python tools/wisense_server.py
```

Run these commands from the project folder. The collector must be restarted after setting the variable because it reads the password at startup. Keep the password private and do not put it in project files, screenshots, the presentation, or the demo video.

## Enable the private HTTPS route

1. Install Tailscale on the Mac and the device you will use to view the dashboard, then sign both into the intended tailnet. Review who and which devices have access to that tailnet. Keep the WiSense Mac online with the collector running.
2. In Terminal, run `tailscale serve --bg 8080`. Follow any prompt to enable tailnet HTTPS certificates. Tailscale will print the private `https://…ts.net` URL. Open that URL only from an authorized device connected to the same tailnet, then enter the WiSense dashboard password.
3. Do not enable Funnel, configure router port forwarding, or change the collector host to `0.0.0.0`. Serve should proxy to the existing loopback service.
4. To disable the route, use `tailscale serve --bg 8080 off`.

## Verify before relying on it

- On a second authorized Tailscale device, confirm the HTTPS URL loads the dashboard and the browser prompts for the WiSense password.
- Confirm the dashboard data APIs work after authentication and that a wrong password is rejected.
- Confirm the route is listed by `tailscale serve status` and is available within the tailnet only. Do not share its URL outside the intended tailnet.
- Confirm the dashboard is still reachable locally at `http://127.0.0.1:8080` and the collector continues receiving telemetry.

The Away Mode prototype raises a possible-activity alert when the live three-window movement-like CSI signal is active and none of the registered household device IPs respond to ping. Setup accepts one or two household members. Group devices by person and assign at least one reserved home Wi-Fi IP to **Away checks** for each person. Devices in **Other devices** belong to the person but are excluded from ping checks. This is only a rough Wi-Fi-presence check: a sleeping phone may not reply, a person can lack their device, and the CSI signal cannot identify anyone. One live-rule alert was delivered to an iPhone over cellular. This verifies the alert path in that test. The trigger does not establish an intrusion. Enable background push from the dashboard using **Enable background push** on a secure origin: Tailscale's HTTPS URL or localhost. The browser sends its subscription to the local collector, which stores it in `data/push_subscriptions.json`; the VAPID private key stays in `data/push_vapid_private.pem`. Both files are excluded from version control and are created with owner-only permissions. Install dependencies with `python3.12 -m venv .venv` and `.venv/bin/python -m pip install -r tools/requirements.txt`, then restart WiSense only when the current collector is idle. Set `WISENSE_VAPID_SUBJECT` to a real contact URI such as `mailto:you@example.com` before starting the collector. Web Push uses the browser vendor's push service, so notification content is encrypted and generic; delivery requires internet access, browser permission, and the Mac/collector to remain online and awake. Raw CSI files stay on the Mac and are not included in dashboard responses.

To verify background delivery on the authorized phone, grant notification permission and select **Enable background push** on the device. Move the phone dashboard into the background, then choose **Send test message** from the Mac dashboard. Confirm a notification appears on the phone. The dashboard test alert checks local recording, and a queued push only confirms the collector accepted the message for sending. The phone notification confirms delivery for that test.

The possible-activity rule requires Away Mode, fresh ping checks with no replies from every registered device, and a fresh movement-like signal based on three receivers. Ping command errors or unavailable readings pause the rule. The experimental signal and device checks can still produce false alarms or miss activity.
