#!/usr/bin/env python3
"""Receive WiSense UDP telemetry, save raw trials, and serve a local dashboard."""

from __future__ import annotations

import argparse
import json
import base64
import binascii
import ipaddress
import hmac
import math
import os
import queue
import re
import socket
import statistics
import subprocess
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "data" / "raw"
HISTORY_DIR = ROOT / "data" / "history"
HISTORY_RETENTION_DAYS = 30
MAP_PATH = ROOT / "data" / "sensor_map.json"
SETTINGS_PATH = ROOT / "data" / "app_config.json"
FLOORPLAN_PATH = ROOT / "data" / "floorplan.json"
PUSH_PRIVATE_KEY_PATH = ROOT / "data" / "push_vapid_private.pem"
PUSH_SUBSCRIPTIONS_PATH = ROOT / "data" / "push_subscriptions.json"
MODEL_DIR = ROOT / "models"
UDP_HOST, UDP_PORT = "0.0.0.0", 3333
HTTP_HOST, HTTP_PORT = "127.0.0.1", 8080
ACCESS_PASSWORD = os.environ.get("WISENSE_ACCESS_PASSWORD", "")
VAPID_SUBJECT = os.environ.get("WISENSE_VAPID_SUBJECT", "mailto:wisense@localhost")
WINDOW_SECONDS = 8
# Exploratory threshold from the trial-held-out movement analysis. This is a
# live hypothesis for validation, not a trained detector or an accuracy claim.
EXPERIMENTAL_MOVEMENT_RSSI_STD_THRESHOLD = 0.5003012838224495
# Exploratory per-room signal-change threshold, reused from the one-person
# live signal check. It marks receiver variation, not verified human presence.
EXPERIMENTAL_ROOM_RSSI_STD_THRESHOLD = 0.5338

lock = threading.Lock()
latest: dict[str, dict] = {}
history: dict[str, deque] = defaultdict(lambda: deque(maxlen=240))
packet_total = 0
active_label = "unlabeled"
label_changed = time.time()
active_room = "unassigned"
active_count: int | None = None
active_trial_id = ""
active_trial_variant = "baseline"
active_trial_token = 0
active_trial_timer: threading.Timer | None = None
active_trial_ends_at = 0.0
pending_trial: dict | None = None
pending_trial_timer: threading.Timer | None = None
pending_trial_starts_at = 0.0
away_mode = False
auto_away_enabled = False
household_occupants = 0
household_devices: list[dict[str, list[str]]] = []
trusted_device_ips: list[str] = []
trusted_device_presence: dict[str, bool | None] = {}
trusted_device_settings_revision = 0
trusted_device_presence_updated_epoch = 0.0
last_trusted_seen_epoch = 0.0
auto_away_grace_seconds = 300
room_map: dict[str, str] = {}
alerts: deque = deque(maxlen=40)
push_queue: queue.Queue = queue.Queue(maxsize=20)
push_subscriptions: list[dict] = []
push_key_lock = threading.Lock()
push_public_key_cache = ""
models: dict[str, dict] = {}
feature_windows: dict[str, list[dict]] = defaultdict(list)
feature_window_indexes: dict[str, int] = {}
window_feature_history: dict[str, deque] = defaultdict(lambda: deque(maxlen=16))
system_predictions: dict[str, dict] = {}
room_occupancy_models: dict[str, dict] = {}
floorplan: dict = {}
last_alert_epoch: dict[str, float] = {}
experimental_movement_history: deque[bool] = deque(maxlen=3)
experimental_room_activity_history: dict[str, deque] = defaultdict(lambda: deque(maxlen=3))
capture_anchor_epoch: float | None = None
last_system_window_index = -1


def expire_trial(token: int) -> None:
    global active_label, active_room, active_count, active_trial_id, active_trial_variant
    global active_trial_timer, active_trial_ends_at, label_changed
    with lock:
        if token != active_trial_token:
            return
        active_label = "unlabeled"
        active_room = "unassigned"
        active_count = None
        active_trial_id = ""
        active_trial_variant = "baseline"
        active_trial_timer = None
        active_trial_ends_at = 0.0
        label_changed = time.time()


def begin_pending_trial(token: int) -> None:
    global active_label, active_room, active_count, active_trial_id, active_trial_variant
    global active_trial_timer, active_trial_ends_at, pending_trial, pending_trial_timer
    global pending_trial_starts_at, label_changed
    with lock:
        if token != active_trial_token or pending_trial is None:
            return
        trial = pending_trial
        pending_trial = None
        pending_trial_timer = None
        pending_trial_starts_at = 0.0
        active_label = trial["label"]
        active_room = trial["room"]
        active_count = trial["count"]
        active_trial_id = trial["trial_id"]
        active_trial_variant = trial["variant"]
        label_changed = time.time()
        active_trial_ends_at = label_changed + trial["duration"]
        active_trial_timer = threading.Timer(trial["duration"], expire_trial, args=(token,))
        active_trial_timer.daemon = True
        active_trial_timer.start()

try:
    from prepare_dataset import (FEATURE_NAMES, FEATURE_WINDOW_SECONDS, aggregate_window_features,
                                 packet_features, usable_csi_values)
except ImportError:
    FEATURE_NAMES = []
    FEATURE_WINDOW_SECONDS = 2.0
    aggregate_window_features = None
    packet_features = None
    usable_csi_values = lambda values, first_word_invalid=False: values[4:] if first_word_invalid else values


def load_map() -> None:
    global room_map
    try:
        room_map = json.loads(MAP_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        room_map = {}


def save_map() -> None:
    MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
    MAP_PATH.write_text(json.dumps(room_map, indent=2) + "\n", encoding="utf-8")


def parse_household_devices(raw_groups, size: int) -> list[dict[str, list[str]]]:
    if not isinstance(raw_groups, list) or len(raw_groups) != size:
        raise ValueError("Provide one device group per household member.")
    groups = []
    seen = set()
    for raw_group in raw_groups:
        if not isinstance(raw_group, dict):
            raise ValueError("Each household member needs a device group.")
        group = {}
        for field in ("tracked", "other"):
            addresses = raw_group.get(field, [])
            if not isinstance(addresses, list):
                raise ValueError("Enter device IP addresses as a list.")
            group[field] = []
            for address in addresses:
                try:
                    parsed = ipaddress.ip_address(str(address).strip())
                except ValueError:
                    raise ValueError("Enter a valid IP address for each device.") from None
                if not parsed.is_private or parsed.is_loopback or parsed.is_multicast or parsed.is_unspecified:
                    raise ValueError("Household devices must use private home-network IP addresses.")
                normalized = str(parsed)
                if normalized in seen:
                    raise ValueError("Assign each device IP only once.")
                seen.add(normalized)
                group[field].append(normalized)
        groups.append(group)
    if len(seen) > 10:
        raise ValueError("Register up to ten household devices.")
    return groups


def legacy_household_devices(raw_devices, size: int) -> list[dict[str, list[str]]]:
    if isinstance(raw_devices, str):
        raw_devices = raw_devices.replace("\n", ",").split(",")
    if not isinstance(raw_devices, list) or len(raw_devices) > 5:
        raise ValueError("Enter up to five trusted-device IP addresses.")
    groups = [{"tracked": [], "other": []} for _ in range(size)]
    devices = list(dict.fromkeys(str(address).strip() for address in raw_devices if str(address).strip()))
    for index, address in enumerate(devices):
        if groups:
            groups[index if index < size else 0]["tracked"].append(address)
    return parse_household_devices(groups, size)


def away_setup_ready() -> bool:
    return household_occupants > 0 and len(household_devices) == household_occupants and all(
        group["tracked"] for group in household_devices
    )


def load_settings() -> None:
    global away_mode, auto_away_enabled, household_occupants, household_devices, trusted_device_ips, auto_away_grace_seconds
    try:
        settings = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            raise ValueError("settings must be an object")
        away_mode = bool(settings.get("away_mode", False))
        auto_away_enabled = bool(settings.get("auto_away", False))
        household_occupants = max(0, min(2, int(settings.get("household_occupants", 0))))
        if "household_devices" in settings:
            household_devices = parse_household_devices(settings["household_devices"], household_occupants)
        else:
            household_devices = legacy_household_devices(settings.get("trusted_devices", []), household_occupants)
        trusted_device_ips = [address for group in household_devices for address in group["tracked"]]
        auto_away_grace_seconds = max(60, min(900, int(settings.get("auto_away_grace_seconds", 300))))
        if not away_setup_ready():
            auto_away_enabled = False
            away_mode = False
    except (FileNotFoundError, json.JSONDecodeError, ValueError, TypeError):
        away_mode = False
        auto_away_enabled = False
        household_occupants = 0
        household_devices = []
        trusted_device_ips = []
        auto_away_grace_seconds = 300
    global last_trusted_seen_epoch
    last_trusted_seen_epoch = time.time()


def save_settings() -> None:
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps({
        "away_mode": away_mode,
        "auto_away": auto_away_enabled,
        "household_occupants": household_occupants,
        "trusted_devices": trusted_device_ips,
        "household_devices": household_devices,
        "auto_away_grace_seconds": auto_away_grace_seconds,
    }, indent=2) + "\n", encoding="utf-8")


def load_push_subscriptions() -> None:
    global push_subscriptions
    try:
        value = json.loads(PUSH_SUBSCRIPTIONS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        push_subscriptions = []
        return
    push_subscriptions = [item for item in value if valid_push_subscription(item)] if isinstance(value, list) else []


def save_push_subscriptions() -> None:
    PUSH_SUBSCRIPTIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
    PUSH_SUBSCRIPTIONS_PATH.write_text(json.dumps(push_subscriptions, indent=2) + "\n", encoding="utf-8")
    os.chmod(PUSH_SUBSCRIPTIONS_PATH, 0o600)


def valid_push_subscription(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    endpoint = value.get("endpoint")
    keys = value.get("keys")
    if not isinstance(endpoint, str) or len(endpoint) > 4096 or not isinstance(keys, dict):
        return False
    parsed = urlparse(endpoint)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return False
    hostname = parsed.hostname.lower().rstrip(".")
    allowed_hosts = ("fcm.googleapis.com", "push.services.mozilla.com", "push.apple.com",
                     "notify.windows.com")
    if not any(hostname == host or hostname.endswith("." + host) for host in allowed_hosts):
        return False
    return (isinstance(keys.get("p256dh"), str) and 16 <= len(keys["p256dh"]) <= 256
            and isinstance(keys.get("auth"), str) and 8 <= len(keys["auth"]) <= 128)


def get_push_public_key() -> str:
    """Load or create the persistent local VAPID key; return its URL-safe public part."""
    global push_public_key_cache
    if push_public_key_cache:
        return push_public_key_cache
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from pywebpush import webpush  # noqa: F401 - confirms the optional sender is installed
    except ImportError:
        return ""
    with push_key_lock:
        if push_public_key_cache:
            return push_public_key_cache
        if PUSH_PRIVATE_KEY_PATH.exists():
            private_key = serialization.load_pem_private_key(PUSH_PRIVATE_KEY_PATH.read_bytes(), password=None)
            if not isinstance(private_key, ec.EllipticCurvePrivateKey) or not isinstance(private_key.curve, ec.SECP256R1):
                raise ValueError("WiSense push key must use the P-256 curve.")
        else:
            private_key = ec.generate_private_key(ec.SECP256R1())
            private_bytes = private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            PUSH_PRIVATE_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
            PUSH_PRIVATE_KEY_PATH.write_bytes(private_bytes)
            os.chmod(PUSH_PRIVATE_KEY_PATH, 0o600)
        public_bytes = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
        push_public_key_cache = base64.urlsafe_b64encode(public_bytes).rstrip(b"=").decode("ascii")
        return push_public_key_cache


def queue_push_notification(body: str | None = None, tag: str = "wisense-away-activity") -> bool:
    if not push_subscriptions:
        return False
    payload = json.dumps({
        "title": "WiSense push test" if tag == "wisense-test-alert" else "WiSense activity alert",
        "body": body or "Possible movement-like Wi-Fi activity while Away Mode is on. No registered household device responded.",
        "tag": tag,
        "url": "/",
    })
    try:
        push_queue.put_nowait(payload)
        return True
    except queue.Full:
        print("WiSense push queue is full; skipped one notification.")
        return False


def maybe_alert_away_activity(now: float) -> None:
    """Raise a provisional alert when live activity occurs and no household device responds."""
    if not away_mode or not away_setup_ready():
        return
    if (trusted_device_presence_updated_epoch <= 0
            or now - trusted_device_presence_updated_epoch > 45
            or any(trusted_device_presence.get(address) is not False for address in trusted_device_ips)):
        return
    movement = system_predictions.get("experimental_movement", {})
    if (movement.get("prediction") != "1" or movement.get("sensor_count", 0) < 3
            or now - movement.get("updated_epoch", 0.0) > 5.0):
        return
    alert_key = "away_activity"
    if now - last_alert_epoch.get(alert_key, 0.0) < 120.0:
        return
    alerts.appendleft({
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "room": "Home",
        "node": "system",
        "message": (
            "Possible movement-like Wi-Fi activity while Away Mode is on. "
            "No device enrolled in Away checks responded."
        ),
        "probability": None,
    })
    queue_push_notification()
    last_alert_epoch[alert_key] = now


def push_sender_contact(value: str) -> str:
    """Accept a copied dashboard URL and use only its HTTPS host for VAPID."""
    value = value.strip()
    if value.startswith("https://"):
        try:
            address = urlparse(value)
        except ValueError:
            return value
        if address.hostname and not address.username and not address.password:
            return f"https://{address.hostname}"
    return value


def push_sender_worker() -> None:
    contact = push_sender_contact(VAPID_SUBJECT)
    while True:
        payload = push_queue.get()
        try:
            with lock:
                subscriptions = list(push_subscriptions)
            if not subscriptions:
                continue
            if not get_push_public_key():
                continue
            from py_vapid import VapidException
            from pywebpush import WebPushException, webpush
            expired = set()
            for subscription in subscriptions:
                try:
                    response = webpush(
                        subscription_info=subscription,
                        data=payload,
                        vapid_private_key=str(PUSH_PRIVATE_KEY_PATH),
                        vapid_claims={"sub": contact},
                        ttl=300,
                        timeout=5,
                    )
                    print(f"WiSense push accepted by provider (HTTP {response.status_code}).", flush=True)
                except WebPushException as exc:
                    status = exc.response.status_code if exc.response is not None else None
                    reason = ""
                    if exc.response is not None:
                        try:
                            reason = exc.response.json().get("reason", "")
                        except (ValueError, AttributeError):
                            pass
                    detail = reason if isinstance(reason, str) and re.fullmatch(r"[A-Za-z0-9_]{1,64}", reason) else "no reason provided"
                    print(f"WiSense push rejected (HTTP {status or 'unavailable'}, {detail}).", flush=True)
                    if status in {404, 410}:
                        expired.add(subscription["endpoint"])
                except VapidException:
                    print("WiSense push signing failed. Set WISENSE_VAPID_SUBJECT to the dashboard HTTPS URL or a valid mailto: contact.", flush=True)
                except Exception as exc:
                    print(f"WiSense push send failed ({type(exc).__name__}).")
            if expired:
                with lock:
                    push_subscriptions[:] = [item for item in push_subscriptions
                                             if item.get("endpoint") not in expired]
                    save_push_subscriptions()
        except Exception as exc:
            print(f"WiSense push worker error ({type(exc).__name__}).")
        finally:
            push_queue.task_done()


def probe_trusted_device(address: str) -> bool | None:
    """Distinguish a missing ICMP reply from an unavailable check on macOS."""
    ipv6 = ":" in address
    command = ["ping6", "-c", "1", address] if ipv6 else ["ping", "-c", "1", "-W", "1000", address]
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False, timeout=2.5,
        )
        if result.returncode in {0, 2}:
            return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def trusted_device_monitor() -> None:
    global away_mode, trusted_device_presence, trusted_device_presence_updated_epoch, last_trusted_seen_epoch
    while True:
        with lock:
            auto_enabled = auto_away_enabled and away_setup_ready()
            addresses = list(trusted_device_ips)
            grace = auto_away_grace_seconds
            settings_revision = trusted_device_settings_revision
        if addresses:
            presence = {address: probe_trusted_device(address) for address in addresses}
            now = time.time()
            with lock:
                if settings_revision == trusted_device_settings_revision:
                    trusted_device_presence = presence
                    trusted_device_presence_updated_epoch = now
                    if any(value is True for value in presence.values()):
                        last_trusted_seen_epoch = now
                        if auto_enabled and away_mode:
                            away_mode = False
                            save_settings()
                    elif any(value is None for value in presence.values()):
                        last_trusted_seen_epoch = now
                    elif auto_enabled and now - last_trusted_seen_epoch >= grace and not away_mode:
                        away_mode = True
                        save_settings()
        else:
            with lock:
                if settings_revision == trusted_device_settings_revision:
                    trusted_device_presence = {}
                    trusted_device_presence_updated_epoch = 0.0
        time.sleep(15)


def load_floorplan() -> None:
    global floorplan
    try:
        candidate = json.loads(FLOORPLAN_PATH.read_text(encoding="utf-8"))
        image_name = candidate.get("image", "")
        if image_name in {"floorplan.png", "floorplan.jpg"} and (ROOT / "data" / image_name).is_file():
            floorplan = candidate
        else:
            floorplan = {}
    except (FileNotFoundError, json.JSONDecodeError):
        floorplan = {}


def save_floorplan(image_data: str, image_type: str, rooms: list[dict]) -> dict:
    global floorplan
    if image_type not in {"image/png", "image/jpeg"}:
        raise ValueError("Use a PNG or JPEG floor plan.")
    if not isinstance(rooms, list):
        raise ValueError("Room suggestions must be a list of room records.")
    if len(rooms) > 12:
        raise ValueError("A floor plan can contain at most 12 room areas.")
    try:
        content = base64.b64decode(image_data, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("The floor-plan image data is invalid.") from exc
    if not content or len(content) > 5 * 1024 * 1024:
        raise ValueError("The image must be smaller than 5 MB.")
    if image_type == "image/png" and not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("The uploaded file is not a valid PNG image.")
    if image_type == "image/jpeg" and not content.startswith(b"\xff\xd8\xff"):
        raise ValueError("The uploaded file is not a valid JPEG image.")
    if any(not isinstance(room, dict) for room in rooms):
        raise ValueError("Room suggestions must be a list of room records.")
    extension = "png" if image_type == "image/png" else "jpg"
    image_path = ROOT / "data" / f"floorplan.{extension}"
    normalized_rooms = []
    names = set()
    for room in rooms:
        name = str(room.get("name", "")).strip()[:32]
        if not name or name.lower() in names:
            raise ValueError("Give every room a unique, non-empty name.")
        names.add(name.lower())
        try:
            x, y, width, height = (float(room[key]) for key in ("x", "y", "width", "height"))
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError("A room suggestion has invalid boundaries.") from exc
        if not (0 <= x < 1 and 0 <= y < 1 and 0 < width <= 1 and 0 < height <= 1
                and x + width <= 1.001 and y + height <= 1.001):
            raise ValueError("Room boundaries must remain inside the floor-plan image.")
        normalized_rooms.append({"name": name, "x": x, "y": y, "width": width, "height": height})
    image_path.write_bytes(content)
    floorplan = {"image": image_path.name, "image_type": image_type, "rooms": normalized_rooms,
                 "confirmed": True, "updated": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    FLOORPLAN_PATH.write_text(json.dumps(floorplan, indent=2) + "\n", encoding="utf-8")
    for extension_to_remove in ({"png", "jpg"} - {extension}):
        old = ROOT / "data" / f"floorplan.{extension_to_remove}"
        if old.exists():
            old.unlink()
    return floorplan


def reload_models() -> dict:
    global room_occupancy_models
    models.clear()
    room_occupancy_models = {}
    try:
        import joblib
    except ImportError:
        return {"loaded": [], "message": "Install tools/requirements.txt to load trained models."}
    for target in ("room_occupied", "moving", "occupant_count"):
        path = MODEL_DIR / f"{target}.joblib"
        if path.exists():
            try:
                bundle = joblib.load(path)
                if bundle.get("deployment_ready") is True:
                    models[target] = bundle
            except Exception as exc:
                print(f"Could not load {path.name}: {exc}")
    for path in sorted(MODEL_DIR.glob("room_occupied__*.joblib")):
        try:
            bundle = joblib.load(path)
            if bundle.get("deployment_ready") is not True:
                continue
            room_name = str(bundle.get("room_name", "")).strip()
            if room_name:
                room_occupancy_models[room_name] = bundle
        except Exception as exc:
            print(f"Could not load {path.name}: {exc}")
    loaded_names = sorted(models) + [f"room_occupied:{room}" for room in sorted(room_occupancy_models)]
    message = ("Model estimates are experimental; check held-out session reports."
               if loaded_names else
               "No model is approved for live estimates yet. Review held-out results before enabling one.")
    return {"loaded": loaded_names, "message": message}


def energy_from_csi(values: list[int], first_word_invalid: bool = False) -> float | None:
    # ESP-IDF marks the first four CSI bytes invalid on affected ESP32 packets.
    data = usable_csi_values(values, first_word_invalid)
    magnitudes = [math.hypot(float(i), float(q)) for i, q in zip(data[0::2], data[1::2])]
    if not magnitudes:
        return None
    return sum(magnitudes) / len(magnitudes)


def packet_variation(samples: deque) -> float | None:
    now = time.time()
    values = [entry[1] for entry in samples if now - entry[0] <= WINDOW_SECONDS]
    if len(values) < 8:
        return None
    mean = sum(values) / len(values)
    if mean == 0:
        return None
    variance = sum((value - mean) ** 2 for value in values) / len(values)
    return math.sqrt(variance) / mean


def dashboard_snapshot() -> dict:
    now = time.time()
    sensors = []
    for node, data in latest.items():
        last_seen = data["received_epoch"]
        samples = history[node]
        recent_times = [stamp for stamp, _ in samples if now - stamp <= WINDOW_SECONDS]
        recent_gaps = [right - left for left, right in zip(recent_times, recent_times[1:]) if right > left]
        packet_rate = ((len(recent_times) - 1) / (recent_times[-1] - recent_times[0])
                       if len(recent_times) > 1 and recent_times[-1] > recent_times[0] else None)
        sensors.append({
            "node": node,
            "room": room_map.get(node, "Unassigned"),
            "rssi": data.get("rssi"),
            "channel": data.get("channel"),
            "packets": data.get("packets", 0),
            "packet_rate_hz": round(packet_rate, 2) if packet_rate is not None else None,
            "max_recent_gap_ms": round(max(recent_gaps) * 1000, 1) if recent_gaps else None,
            "last_seen_seconds": round(now - last_seen, 1),
            "online": now - last_seen < 3.0,
            "energy": round(data["energy"], 2) if data.get("energy") is not None else None,
            "variation": round(packet_variation(samples), 3) if packet_variation(samples) is not None else None,
            "room_occupied_prediction": data.get("room_occupied_prediction"),
            "prediction_probability": data.get("prediction_probability"),
            "series": [{"t": round(t, 1), "v": round(v, 2)} for t, v in samples],
        })
    sensors.sort(key=lambda sensor: sensor["node"])
    return {
        "sensors": sensors,
        "packet_total": packet_total,
        "label": active_label,
        "trial_id": active_trial_id,
        "trial_variant": active_trial_variant,
        "trial_ends_at": active_trial_ends_at,
        "trial_pending": pending_trial is not None,
        "trial_start_at": pending_trial_starts_at,
        "pending_label": pending_trial["label"] if pending_trial else "",
        "room": active_room,
        "occupant_count": active_count,
        "away_mode": away_mode,
        "auto_away": auto_away_enabled,
        "household_occupants": household_occupants,
        "trusted_device_setup_ready": away_setup_ready(),
        "trusted_device_presence_updated_epoch": trusted_device_presence_updated_epoch,
        "trusted_devices": [
            {"address": address, "online": trusted_device_presence.get(address)}
            for address in trusted_device_ips
        ],
        "auto_away_grace_seconds": auto_away_grace_seconds,
        "models": sorted(models) + [f"room_occupied:{room}" for room in sorted(room_occupancy_models)],
        "system_predictions": {name: value for name, value in system_predictions.items()
                               if now - value.get("updated_epoch", 0.0) < 4.0},
        "alerts": list(alerts),
        "label_age_seconds": round(now - label_changed, 1),
        "saved_file": str(raw_file.relative_to(ROOT)),
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def update_model_estimate(node: str, sample: dict, now: float) -> None:
    """Update estimates when a complete fixed two-second CSI window closes."""
    if packet_features is None or aggregate_window_features is None or capture_anchor_epoch is None:
        return
    features = packet_features(sample)
    if features is None:
        return
    window = feature_windows[node]
    window_index = int(max(0.0, now - capture_anchor_epoch) // FEATURE_WINDOW_SECONDS)
    previous_index = feature_window_indexes.get(node)
    if previous_index is None:
        feature_window_indexes[node] = window_index
    elif window_index != previous_index:
        if window_index > previous_index and len(window) >= 8:
            averaged = aggregate_window_features([entry["features"] for entry in window])
            window_feature_history[node].append((previous_index, averaged))
            bundle = models.get("room_occupied")
            if bundle:
                columns = bundle["features"]
                vector = [[averaged.get(name, 0.0) for name in columns]]
                classifier = bundle["model"]
                prediction = str(classifier.predict(vector)[0])
                probabilities = classifier.predict_proba(vector)[0] if hasattr(classifier, "predict_proba") else []
                classes = [str(value) for value in getattr(classifier, "classes_", [])]
                probability = float(probabilities[classes.index(prediction)]) if prediction in classes and len(probabilities) else None
                current = latest.get(node)
                if current is not None:
                    current["room_occupied_prediction"] = prediction
                    current["prediction_probability"] = probability
            update_system_predictions(now)
        window.clear()
        feature_window_indexes[node] = window_index
    window.append({"time": now, "features": features})


def update_system_predictions(now: float) -> None:
    global last_system_window_index
    recent_nodes = [node for node in window_feature_history
                    if room_map.get(node, "") and now - latest.get(node, {}).get("received_epoch", 0.0) < 4.0]
    if not recent_nodes:
        return
    available_indexes = [
        {index for index, _ in window_feature_history[node]}
        for node in recent_nodes
    ]
    common_indexes = set.intersection(*available_indexes) if available_indexes else set()
    if not common_indexes:
        return
    window_index = max(common_indexes)
    if window_index <= last_system_window_index:
        return
    recent = {
        node: next(features for index, features in reversed(window_feature_history[node])
                   if index == window_index)
        for node in recent_nodes
    }
    rooms = sorted({room_map.get(node, "") for node in recent})
    slugs: dict[str, str] = {}
    used: set[str] = set()
    for room in rooms:
        base = re.sub(r"[^a-z0-9]+", "_", room.lower()).strip("_") or "room"
        slug, suffix = base, 2
        while slug in used:
            slug = f"{base}_{suffix}"
            suffix += 1
        used.add(slug)
        slugs[room] = slug
    values_by_column: dict[str, list[float]] = defaultdict(list)
    nodes_by_room: dict[str, list[str]] = defaultdict(list)
    for node in recent:
        room = room_map.get(node, "")
        if room:
            nodes_by_room[room].append(node)
    for room, nodes in nodes_by_room.items():
        slug = slugs[room]
        values_by_column[f"room_{slug}_sensor_count"].append(float(len(nodes)))
        for name in FEATURE_NAMES:
            values_by_column[f"room_{slug}__{name}"].extend(recent[node][name] for node in nodes)
    values_by_column["all_receiver_count"].append(float(len(recent)))
    for name in FEATURE_NAMES:
        values_by_column[f"all__{name}"].extend(recent[node][name] for node in recent)

    # Surface an experimental movement-like signal using the same all-receiver
    # RSSI-variation feature and training-derived threshold as the session-held-out
    # rule baseline. A three-window majority reduces one-window flicker; this is
    # a display stabilizer, not an additional accuracy claim.
    all_rssi_values = values_by_column.get("all__rssi_std", [])
    movement_value = statistics.fmean(all_rssi_values) if all_rssi_values else None
    if len(recent) < 3 or window_index != last_system_window_index + 1:
        experimental_movement_history.clear()
    if movement_value is not None and len(recent) >= 3:
        experimental_movement_history.append(movement_value >= EXPERIMENTAL_MOVEMENT_RSSI_STD_THRESHOLD)
    movement_window_count = len(experimental_movement_history)
    movement_state = (
        "1" if movement_window_count >= 3 and
        sum(experimental_movement_history) >= (movement_window_count // 2 + 1)
        else "0" if movement_window_count >= 3 else None
    )
    system_predictions["experimental_movement"] = {
        "prediction": movement_state,
        "feature": "all_receiver_rssi_std",
        "value": round(movement_value, 3) if movement_value is not None else None,
        "threshold": EXPERIMENTAL_MOVEMENT_RSSI_STD_THRESHOLD,
        "updated_epoch": now,
        "sensor_count": len(recent),
        "window_count": movement_window_count,
        "window_index": window_index,
        "status": "experimental; majority of up to three recent windows",
    }
    maybe_alert_away_activity(now)

    # Show a room-local activity-like marker when that room's receiver has
    # elevated RSSI variation in a majority of three consecutive windows.
    # This is a live signal visualization, not a room-occupancy prediction.
    room_activity = {}
    for room, slug in slugs.items():
        room_rssi_values = values_by_column.get(f"room_{slug}__rssi_std", [])
        if not room_rssi_values:
            continue
        value = statistics.fmean(room_rssi_values)
        history_for_room = experimental_room_activity_history[room]
        history_for_room.append(value >= EXPERIMENTAL_ROOM_RSSI_STD_THRESHOLD)
        enough_windows = len(history_for_room) >= 3
        active = enough_windows and sum(history_for_room) >= 2
        room_activity[room] = {
            "active": active,
            "value": round(value, 3),
            "threshold": EXPERIMENTAL_ROOM_RSSI_STD_THRESHOLD,
            "window_count": len(history_for_room),
            "sensor_count": len(nodes_by_room.get(room, [])),
        }
    system_predictions["experimental_room_activity"] = {
        "rooms": room_activity,
        "updated_epoch": now,
        "sensor_count": len(recent),
        "window_index": window_index,
        "status": "experimental local receiver signal variation; not occupancy",
    }

    for target in ("moving", "occupant_count"):
        bundle = models.get(target)
        if not bundle:
            continue
        features = [statistics.fmean(values_by_column[name]) if values_by_column.get(name) else 0.0
                    for name in bundle["features"]]
        classifier = bundle["model"]
        predicted = str(classifier.predict([features])[0])
        probabilities = classifier.predict_proba([features])[0] if hasattr(classifier, "predict_proba") else []
        classes = [str(value) for value in getattr(classifier, "classes_", [])]
        probability = float(probabilities[classes.index(predicted)]) if predicted in classes and len(probabilities) else None
        system_predictions[target] = {"prediction": predicted, "probability": probability,
                                      "updated_epoch": now, "sensor_count": len(recent),
                                      "window_index": window_index}
    if room_occupancy_models:
        predictions = {}
        for room_name, bundle in room_occupancy_models.items():
            if len(recent) < 3:
                predictions[room_name] = {"prediction": None, "probability": None,
                                          "reason": "waiting_for_three_receivers"}
                continue
            features = [statistics.fmean(values_by_column[name]) if values_by_column.get(name) else 0.0
                        for name in bundle["features"]]
            classifier = bundle["model"]
            predicted = str(classifier.predict([features])[0])
            probabilities = classifier.predict_proba([features])[0] if hasattr(classifier, "predict_proba") else []
            classes = [str(value) for value in getattr(classifier, "classes_", [])]
            probability = float(probabilities[classes.index(predicted)]) if predicted in classes and len(probabilities) else None
            predictions[room_name] = {"prediction": predicted, "probability": probability}
        system_predictions["room_occupancy"] = {"rooms": predictions, "updated_epoch": now,
                                                 "sensor_count": len(recent), "window_index": window_index}
    last_system_window_index = window_index


def capture_timestamp(row: dict) -> float:
    return datetime.fromisoformat(row["received"]).timestamp()


def history_timestamp(row: dict) -> float:
    if "window" in row:
        return float(row["window"])
    return capture_timestamp(row)


def recording_bounds(stream) -> tuple[float, float, int]:
    first = stream.readline()
    end = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, end - 65536))
    complete = stream.read().rsplit(b"\n", 2)
    if len(complete) < 2:
        raise ValueError("No complete recording data yet.")
    first_row, last_row = json.loads(first), json.loads(complete[-2])
    last_stamp = history_timestamp(last_row)
    if "window" in last_row:
        last_stamp += FEATURE_WINDOW_SECONDS
    return history_timestamp(first_row), last_stamp, end


def playback_session_list() -> list[dict]:
    sessions = []
    for path in (*HISTORY_DIR.glob("signals_*.jsonl"), *RAW_DIR.glob("csi_*.jsonl")):
        try:
            with path.open("rb") as stream:
                start, end, _ = recording_bounds(stream)
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            continue
        sessions.append({"id": path.name, "start": start, "end": end,
                         "kind": "Signal history" if path.parent == HISTORY_DIR else "Raw capture"})
    return sorted(sessions, key=lambda session: session["end"], reverse=True)


def seek_capture_time(stream, target: float, end: int) -> None:
    """Seek to the first packet or summary at or after target."""
    low, high = 0, end
    while low < high:
        midpoint = (low + high) // 2
        stream.seek(max(0, midpoint - 1))
        if midpoint and stream.read(1) != b"\n":
            stream.readline()
        try:
            stamp = history_timestamp(json.loads(stream.readline()))
        except (ValueError, KeyError, TypeError):
            high = midpoint
            continue
        if stamp < target:
            low = max(midpoint + 1, stream.tell())
        else:
            high = midpoint
    stream.seek(max(0, low - 1))
    if low and stream.read(1) != b"\n":
        stream.readline()


def append_signal_window(path: Path, window: int, samples: dict[str, list[int]]) -> None:
    variation = {node: round(statistics.pstdev(values), 6)
                 for node, values in samples.items() if len(values) >= 8}
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"window": window, "variation": variation}, separators=(",", ":")) + "\n")


def prune_signal_history(now: datetime) -> None:
    cutoff = (now.date() - timedelta(days=HISTORY_RETENTION_DAYS - 1)).strftime("%Y%m%d")
    for path in HISTORY_DIR.glob("signals_*.jsonl"):
        match = re.fullmatch(r"signals_(\d{8})\.jsonl", path.name)
        if match and match[1] < cutoff:
            path.unlink(missing_ok=True)


def load_playback(session_name: str, at: str = "") -> dict:
    summarized = bool(re.fullmatch(r"signals_\d{8}\.jsonl", session_name))
    if not summarized and not re.fullmatch(r"csi_[A-Za-z0-9_-]+\.jsonl", session_name):
        raise ValueError("Invalid recording name.")
    path = (HISTORY_DIR if summarized else RAW_DIR) / session_name
    with lock:
        assignments = room_map.copy()
    windows: dict[int, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    variations: dict[int, dict[str, float]] = {}
    with path.open("rb") as stream:
        anchor, end, size = recording_bounds(stream)
        target = capture_timestamp({"received": at}) if at else anchor
        start = min(end, max(anchor, target))
        stop = min(end, start + 30)
        seek_capture_time(stream, max(anchor, start - 10), size)
        while stream.tell() < size:
            line = stream.readline()
            if not line or stream.tell() > size or not line.endswith(b"\n"):
                break
            try:
                row = json.loads(line)
                stamp = history_timestamp(row)
                if stamp > stop + FEATURE_WINDOW_SECONDS:
                    break
                index = int((stamp - anchor) // FEATURE_WINDOW_SECONDS)
                if summarized:
                    variations[index] = row["variation"]
                else:
                    rssi = float(row["rssi"])
                    if math.isfinite(rssi):
                        windows[index][str(row["node"]).lower()].append(rssi)
            except (ValueError, KeyError, TypeError, OverflowError):
                continue
    if not summarized:
        final_incomplete = int((end - anchor) // FEATURE_WINDOW_SECONDS)
        variations = {index: {node: statistics.pstdev(samples) for node, samples in nodes.items()
                              if len(samples) >= 8}
                      for index, nodes in windows.items() if index != final_incomplete}
    recent: dict[str, deque] = defaultdict(lambda: deque(maxlen=3))
    previous_index = None
    frames = [{"offset": 0, "active_rooms": []}]
    for index, values in sorted(variations.items()):
        by_room: dict[str, list[float]] = defaultdict(list)
        for node, value in values.items():
            if room := assignments.get(node):
                by_room[room].append(value)
        if previous_index is not None and index != previous_index + 1:
            recent.clear()
        for room in recent.keys() - by_room.keys():
            del recent[room]
        previous_index = index
        for room, values in by_room.items():
            recent[room].append(statistics.fmean(values) >= EXPERIMENTAL_ROOM_RSSI_STD_THRESHOLD)
        active = sorted(room for room, votes in recent.items() if len(votes) == 3 and sum(votes) >= 2)
        stamp = anchor + (index + 1) * FEATURE_WINDOW_SECONDS
        if stamp <= start:
            if start - stamp < FEATURE_WINDOW_SECONDS:
                frames[0]["active_rooms"] = active
        elif stamp <= stop:
            frames.append({"offset": round(stamp - start, 3), "active_rooms": active})
    return {"session": session_name, "start": start, "duration": stop - start, "frames": frames}

PWA_MANIFEST = json.dumps({
    "name": "WiSense CSI Monitor", "short_name": "WiSense", "start_url": "/",
    "display": "standalone", "background_color": "#07131d", "theme_color": "#07131d",
    "description": "Local Wi-Fi CSI sensing experiment dashboard",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}],
})
PWA_ICON_SVG = """<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 128 128\"><rect width=\"128\" height=\"128\" rx=\"26\" fill=\"#07131d\"/><g fill=\"none\" stroke=\"#47d5d0\" stroke-linecap=\"round\"><path stroke-width=\"8\" d=\"M27 51a52 52 0 0 1 74 0M40 66a34 34 0 0 1 48 0M53 81a16 16 0 0 1 22 0\"/><circle cx=\"64\" cy=\"99\" r=\"5\" fill=\"#47d5d0\" stroke=\"none\"/></g></svg>"""
SERVICE_WORKER_JS = r"""self.addEventListener('install',event=>event.waitUntil(self.skipWaiting()));
self.addEventListener('activate',event=>event.waitUntil(caches.delete('wisense-shell-v1').then(()=>self.clients.claim())));
self.addEventListener('push',event=>{let data={};try{data=event.data?event.data.json():{};}catch{}event.waitUntil(self.registration.showNotification(data.title||'WiSense alert',{body:data.body||'A WiSense alert is available.',icon:'/icon.svg',tag:data.tag||'wisense-alert',data:{url:data.url||'/'}}));});
self.addEventListener('notificationclick',event=>{event.notification.close();let target=new URL('/',self.location.origin);try{const proposed=new URL(event.notification.data?.url||'/',self.location.origin);if(proposed.origin===self.location.origin)target=proposed;}catch{}event.waitUntil(self.clients.matchAll({type:'window',includeUncontrolled:true}).then(clients=>{for(const client of clients){if(new URL(client.url).origin===self.location.origin){client.focus();client.navigate(target.href);return;}}return self.clients.openWindow(target.href);}));});
"""


HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>WiSense | CSI monitor</title>
<link rel="manifest" href="/manifest.webmanifest"><meta name="theme-color" content="#000000">
<style>
:root{color-scheme:dark;--page:#000;--panel:#1c1c1e;--line:#38383a;--ink:#f5f5f7;--muted:#98989d;--accent:#0a84ff;--accent-soft:#17283a;--good:#30d158;--warn:#ffd60a;--bad:#ff453a;--shadow:0 8px 24px #0006}
*{box-sizing:border-box}html{scroll-behavior:smooth;scroll-padding-top:92px}body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}main{max-width:1240px;margin:auto;padding:24px 24px 56px}
.top{position:sticky;top:0;z-index:5;margin:-24px -24px 24px;padding:14px 24px;background:#fffffff0;backdrop-filter:blur(12px);border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;gap:18px;flex-wrap:wrap}.brand{font-size:11px;letter-spacing:.12em;color:var(--accent);text-transform:uppercase;font-weight:750}.top h1{font-size:23px;line-height:1.2;margin:3px 0}.top .muted{font-size:13px}.pill{border:1px solid #cde5d8;border-radius:999px;padding:6px 11px;background:#f2faf5;color:var(--good);font-size:12px;font-weight:650;white-space:nowrap}.nav{display:flex;gap:5px;align-items:center;flex-wrap:wrap}.nav a{padding:7px 10px;border-radius:8px;color:var(--muted);font-size:13px;text-decoration:none}.nav a:hover,.nav a:focus{background:var(--accent-soft);color:var(--accent)}
.grid{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:14px;align-items:start}.card{min-width:0;background:var(--panel);border:1px solid var(--line);border-radius:13px;padding:17px;box-shadow:var(--shadow)}.card h2{font-size:16px;letter-spacing:-.01em;margin:0 0 12px}.card h3{font-size:13px;margin:14px 0 7px}.wide{grid-column:1/-1}#receiverCard{grid-column:span 7}#statusCard{grid-column:span 5}#liveMapCard,#floorplanSetupCard,#collectionCard{grid-column:1/-1}#liveFeedCard{grid-column:span 8}#protectionCard{grid-column:span 4}#historyCard{grid-column:1/-1}.muted{color:var(--muted)}.eyebrow{font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);font-weight:650}.stats{display:flex;gap:20px;flex-wrap:wrap}.stat strong{display:block;font-size:21px;line-height:1.2;font-variant-numeric:tabular-nums}.stat span{font-size:12px;color:var(--muted)}
.nodes{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:9px}.node{background:#fbfcfb;border:1px solid var(--line);border-radius:10px;padding:12px}.nodehead{display:flex;align-items:center;justify-content:space-between;gap:8px}.node strong{font-size:13px}.status{display:inline-flex;align-items:center;gap:5px;font-size:11px;font-weight:700;color:var(--good)}.status:before{content:"";width:7px;height:7px;border-radius:50%;background:currentColor}.offline{color:var(--warn)}.node p{margin:7px 0 0;color:var(--muted);font-size:12px;line-height:1.6}.node .map{margin-top:9px}
button,select,input{font:inherit}button,.map button{min-height:36px;border:1px solid #d7e1dc;border-radius:8px;background:#fff;color:var(--ink);padding:7px 11px;cursor:pointer;transition:background .15s,border-color .15s,color .15s}button:hover,.map button:hover{background:var(--accent-soft);border-color:#bad6c9;color:var(--accent)}button:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible{outline:2px solid #4b9e80;outline-offset:2px}.map{display:flex;gap:8px;margin-top:9px;align-items:center;flex-wrap:wrap}.map input,.map select,.floorplan-toolbar input,.floorplan-toolbar select,.controls input,.controls select{min-width:0;max-width:100%;min-height:36px;background:#fff;color:var(--ink);border:1px solid #d7e1dc;border-radius:8px;padding:7px 9px}.map input{flex:1}.labels{display:flex;flex-wrap:wrap;gap:7px}.labels button{font-size:12px}.labels button.active{background:var(--accent-soft);border-color:#96c4ad;color:var(--accent);box-shadow:none}.labels button[data-label-display]{font-size:0}.labels button[data-label-display]::after{content:attr(data-label-display);font-size:12px}#trialSelection{font-size:14px;font-weight:650;color:var(--ink)}#trialSelection::after{display:none}
.notice{margin-top:12px;color:var(--muted);font-size:12px;border-top:1px solid var(--line);padding-top:11px}.notice p{margin:7px 0}.file{font:12px ui-monospace,monospace;overflow-wrap:anywhere;color:#52645c}canvas{width:100%;height:250px;display:block}#floorplanCanvas{display:block;width:auto;height:auto;max-width:100%;max-height:72vh;object-fit:contain;border:0;border-radius:9px;background:#111114;margin:0;touch-action:none;user-select:none}#liveMapCanvas{display:block;width:100%;height:auto;aspect-ratio:12/7;max-height:none;border:1px solid var(--line);border-radius:16px;background:#111114;margin:12px 0;touch-action:none;user-select:none}.floorplan-stage{width:100%;min-height:160px;display:flex;align-items:center;justify-content:center;overflow:auto;background:#111114;border:1px solid var(--line);border-radius:14px;padding:12px;margin:12px 0}.floorplan-toolbar{display:flex;flex-wrap:wrap;gap:7px;margin:10px 0}.floorplan-help{font-size:13px;color:var(--muted);margin:8px 0}.room-list{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:7px}.room-edit{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:7px;align-items:center;margin-top:8px;padding:7px;border:1px solid var(--line);border-radius:9px;background:#fbfcfb}.room-edit.selected{border-color:#93c7ad;box-shadow:0 0 0 1px #93c7ad inset}.room-edit input{min-width:0;width:100%;background:#fff;color:var(--ink);border:1px solid #d7e1dc;border-radius:6px;padding:8px}.room-edit button{white-space:nowrap}.room-tool-status{min-height:1.5em;color:var(--accent);font-size:13px}.card-head{display:flex;justify-content:space-between;align-items:flex-start;gap:10px}.card-head p{margin:4px 0 0;font-size:13px}.signal-readout{border:1px solid var(--line);border-radius:9px;background:#fbfcfb;padding:11px 12px;margin-top:10px;font-size:13px}.status-line{display:flex;justify-content:space-between;align-items:center;gap:8px}.summary-line{font-size:20px;font-weight:650;letter-spacing:-.02em;margin:3px 0 9px}.notice#receiverReadiness{border-top:0;border-radius:8px;padding:9px 11px;margin-top:10px;background:#f5f8f6}
details{border-top:1px solid var(--line);margin-top:12px;padding-top:10px}details>summary{cursor:pointer;color:var(--accent);font-size:13px;font-weight:650;list-style:none;display:flex;align-items:center;justify-content:space-between;gap:10px}details>summary::-webkit-details-marker{display:none}details>summary:after{content:"+";font-size:17px;font-weight:400}details[open]>summary:after{content:"−"}.controls[open]>summary{margin-bottom:10px}.trialTimer{font-size:13px;font-weight:600}.alert-item{padding:8px 0;border-bottom:1px solid var(--line);font-size:13px}.map input[type=file]{flex:1}.nav{margin-left:auto}.floorplan-toolbar{align-items:center}.node-config{border-top:0;margin-top:8px;padding-top:0}.node-config>summary{font-size:12px;font-weight:550;color:var(--muted)}.node-config .map{margin-top:7px}
@media(max-width:850px){main{padding:16px 14px 40px}.top{margin:-16px -14px 16px;padding:12px 14px}#receiverCard,#statusCard,#liveFeedCard,#protectionCard{grid-column:1/-1}.grid{gap:11px}}
@media(max-width:520px){.top{gap:10px}.top h1{font-size:20px}.nav{order:3;width:100%;overflow:auto;flex-wrap:nowrap}.nav a{white-space:nowrap}.card{padding:14px}.nodes{grid-template-columns:1fr}.map select,.map input{flex:1 1 45%}.stats{gap:14px}.labels{gap:6px}.labels button{flex:1 1 calc(50% - 6px)}}
/* Native-feeling dark surfaces, quiet separators, and a familiar system blue. */
.top{background:#000000eF}.pill{border-color:#234d32;background:#14271a;color:var(--good)}
.node,.signal-readout,.room-edit,.notice#receiverReadiness{background:#232326}
button,.map button,.map input,.map select,.floorplan-toolbar input,.floorplan-toolbar select,.controls input,.controls select,.room-edit input{background:#2c2c2e;color:var(--ink);border-color:#48484a}
button:hover,.map button:hover{background:#39393c;border-color:#6e6e73;color:#7dbbff}
.labels button.active{background:#17283a;border-color:#315c86;color:#7dbbff}
.pill{white-space:nowrap}.file{color:#b8b8bd}
#floorplanCanvas{background:#111114}.floorplan-stage{background:#111114;border-color:var(--line)}#liveMapCanvas{background:#111114;border-color:var(--line)}.button-link{display:inline-flex;align-items:center;justify-content:center;min-height:36px;padding:7px 11px;border:1px solid var(--line);border-radius:8px;color:var(--accent);text-decoration:none;font-size:13px;font-weight:600}.button-link:hover{background:var(--accent-soft)}.map-legend{display:flex;gap:10px 18px;flex-wrap:wrap;margin:8px 0 2px;color:var(--muted);font-size:12px}.map-legend span{display:inline-flex;align-items:center;gap:7px}.legend-swatch{width:11px;height:11px;border-radius:3px;background:#777}.legend-swatch.occupied{background:#ff625d}.legend-swatch.empty{background:#35c878}.legend-swatch.unknown{background:#8e8e93}.legend-dot{width:9px;height:9px;border-radius:50%;background:#ff9f0a;box-shadow:0 0 0 2px #fff}.legend-link{width:18px;height:5px;border-radius:4px;background:#65656d;box-shadow:0 0 0 2px #252529}

[hidden]{display:none!important}
html{scroll-behavior:auto;scroll-padding-top:0}
body{background:#111113}
main{width:min(100%,1040px);padding:0 24px max(32px,env(safe-area-inset-bottom));margin:auto}
.top{position:static;display:block;margin:0;padding:18px 0 0;background:transparent;border:0;backdrop-filter:none}
.top-row{display:flex;align-items:center;justify-content:space-between;gap:12px}
.top h1{font-size:28px;letter-spacing:-.035em;margin:0}
.nav{margin:14px 0 20px;display:flex;flex-wrap:wrap;gap:5px;border-bottom:1px solid var(--line);padding-bottom:8px}
.nav a{min-height:40px;display:flex;align-items:center;padding:7px 12px;white-space:nowrap;color:#c4c4cc}
.nav a[aria-current=page]{background:var(--accent-soft);color:#9bc8ff;font-weight:650}
.card.dashboard-view{padding:clamp(16px,3vw,28px);border-radius:14px;box-shadow:none}
.dashboard-view h2{font-size:clamp(21px,4vw,30px);letter-spacing:-.025em}
#statusCard{margin-top:20px}
#historyMapCanvas,#liveMapCanvas{width:100%;height:auto;aspect-ratio:12/7;border:1px solid var(--line);border-radius:12px;margin:14px 0;background:#111114}
.history-fields{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;align-items:end}
.history-fields label{display:grid;gap:4px;font-size:13px;color:#dedee4;min-width:0}
#liveFeedCard .card-head select{width:auto;min-width:min(200px,100%)}
.history-fields select,.history-fields input,#liveNodeSelect{width:100%;min-width:0;max-width:100%;min-height:44px;border:1px solid #48484a;border-radius:8px;background:#2c2c2e;color:var(--ink);padding:8px}
button,.button-link,.map button,.map input,.map select{min-height:44px}
button:disabled{cursor:default;opacity:.55}
.timeline{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:12px;align-items:center}
.timeline input{width:100%;margin:0;accent-color:#7dbbff}
.timeline output{font-size:13px;color:#c4c4cc;font-variant-numeric:tabular-nums}
fieldset{min-width:0;border:1px solid var(--line);border-radius:9px;margin:12px 0;padding:10px 12px}
fieldset .map label{flex:1 1 190px;min-width:0}
fieldset .map input{display:block;width:100%;margin-top:3px}
#roomModelStatus .legend-dot{display:inline-block;margin-right:7px}
.visually-hidden{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
@media(max-width:600px){
  main{padding-inline:12px}
  .top{padding-top:12px}
  .top h1{font-size:23px}
  .nav{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:4px;margin:12px 0 14px}
  .nav a{justify-content:center;padding:6px 4px;font-size:13px;min-height:44px}
  .card-head{flex-wrap:wrap}
  #trialVariant{flex-basis:100%}
  .history-fields select,.history-fields input,.map input,.map select,.room-edit input,#liveNodeSelect{font-size:16px}
  .timeline{gap:8px}
  .history-fields{gap:8px}
  .floorplan-toolbar>*{max-width:100%}
}

.live-dashboard{display:grid;grid-template-columns:minmax(0,1fr);gap:14px}
.live-panel{padding:clamp(14px,2vw,22px);border-radius:14px;box-shadow:none}
.live-panel h2{font-size:20px;margin-bottom:6px}
#receiverCard{grid-column:1/-1}
#receiverCard .nodes{grid-template-columns:repeat(auto-fit,minmax(min(100%,200px),1fr))}
#liveFeedCard{grid-column:auto}
#liveFeedCard .card-head{align-items:center;flex-wrap:wrap}
#liveFeedCard #plot{height:clamp(180px,25vw,265px)}
#liveMapPanel .notice,#liveFeedCard .notice{margin-bottom:0}
@media(max-width:720px){
  .live-dashboard{gap:11px}
  #liveFeedCard #plot{height:190px}
}
@media(max-width:600px){.nav{grid-template-columns:repeat(3,minmax(0,1fr))}}
</style></head><body><main>
<header class="top"><div class="top-row"><h1>WiSense</h1><div class="pill" id="connection">Waiting for sensors</div></div><nav class="nav" aria-label="Dashboard pages"><a href="#liveMapCard">Live</a><a href="#historyCard">History</a><a href="#protectionCard">Away mode</a><a href="#floorplanSetupCard">Room setup</a><a href="#collectionCard">Trials</a></nav></header>
<section class="dashboard-pages">
<section class="dashboard-view live-dashboard" id="liveMapCard" aria-label="Live dashboard">
<article class="card live-panel" id="liveMapPanel"><div class="card-head"><div><h2>Live view</h2></div><a class="button-link" href="#floorplanSetupCard">Set up rooms</a></div><canvas id="liveMapCanvas" width="1200" height="700" aria-label="Live room-status map"></canvas><div class="notice" id="roomModelStatus"><span class="legend-dot"></span> Amber shows changes in receiver signal variation.</div></article>
<article class="card live-panel" id="liveFeedCard"><div class="card-head"><div><h2>Live signal</h2><p class="muted">Recent CSI amplitude from the selected sensor</p></div><select id="liveNodeSelect" aria-label="Sensor for live signal"></select></div><canvas id="plot"></canvas><div class="notice">A signal-change view; it is not a person or room prediction.</div><details class="diagnostics" id="statusCard"><summary>Signal and model details</summary><div class="summary-line" id="systemEstimates">No validated occupancy estimate</div><p class="muted" id="modelStatus">No room or people-count model is approved for live estimates.</p><div class="signal-readout"><div class="eyebrow">Live movement-like signal · experimental</div><div id="experimentalMovement" class="muted">Waiting for synchronized receiver windows.</div></div><p class="notice">The dashboard uses a candidate threshold from the earlier Wi-Fi setup. It needs three consecutive windows from the three assigned receivers. Room and people-count estimates remain unavailable.</p></details></article>
<article class="card live-panel" id="receiverCard"><div class="card-head"><div><h2>Sensors</h2></div></div><div class="nodes" id="nodes"><div class="muted">Waiting for sensor data…</div></div></article>
</section>
<article class="card dashboard-view" id="historyCard" hidden>
  <h2>History</h2>
  <div class="history-fields">
    <label>Recording<select id="sessionSelect" disabled></select></label>
    <button id="refreshHistory" type="button">Refresh</button>
  </div>
  <canvas class="room-canvas" id="historyMapCanvas" width="1200" height="700" aria-label="Recorded receiver signal activity map"></canvas>
  <div class="timeline">
    <button type="button" id="playButton" disabled onclick="togglePlayback()">Play</button>
    <label class="visually-hidden" for="playhead">Replay position</label>
    <input id="playhead" type="range" min="0" max="0" value="0" disabled>
    <output id="playbackTime" for="playhead"></output>
  </div>
  <p class="muted" id="playbackStatus" role="status">Loading recordings…</p>
  <p class="notice">Amber shows receiver signal changes reconstructed from the recording using today’s room layout and assignments.</p>
</article>
<article class="card dashboard-view" id="protectionCard" hidden><h2>Away mode</h2><button id="awayButton" onclick="toggleAway()">Away mode: off</button><div id="awayModeStatus" class="muted">Set household size and add an Away check device for each person.</div><details><summary>Household devices and Auto-Away</summary><p class="muted">Group device IPs by person. Use reserved home Wi-Fi IPs and put devices that stay home under Other devices. WiSense pings only devices listed under Away checks.</p><div class="map"><label>Household members <input id="householdSize" onchange="showHouseholdMembers()" type="number" min="1" max="2" step="1" placeholder="2" aria-label="Number of household members"></label></div><div id="householdDevices"></div><div class="map"><select id="awayGrace" aria-label="Away grace period"><option value="60">1 minute grace</option><option value="120">2 minute grace</option><option value="300" selected>5 minute grace</option><option value="600">10 minute grace</option></select></div><label class="muted"><input id="autoAwayEnabled" type="checkbox"> Enable Auto-Away</label><button type="button" onclick="saveAwaySettings()">Save settings</button><div id="awaySettingsResult" role="status"></div><div id="autoAwayStatus" class="muted">Auto-Away is off.</div></details><details><summary>Alerts</summary><div class="map"><button type="button" id="desktopAlertButton" aria-pressed="false" onclick="toggleDesktopAlerts()">Enable desktop alerts</button><button type="button" id="pushButton" onclick="togglePushNotifications()">Enable background push</button><button type="button" onclick="sendTestAlert()">Send test message</button></div><div id="notificationStatus" class="muted">Desktop alerts require this dashboard to stay open.</div><div id="pushStatus" class="muted">Background push is off.</div><div id="testAlertStatus" class="muted"></div><div id="alerts" class="muted">No alerts.</div><p class="notice">A possible-activity alert requires Away Mode, all Away check devices to be unreachable, and a movement-like Wi-Fi signal. It cannot identify a person and may false-alarm. Test notification delivery before relying on it.</p></details></article>
<article class="card dashboard-view" id="floorplanSetupCard" hidden><div class="card-head"><div><h2>Floor plan setup</h2><p class="muted">Upload the home plan and save room boundaries. Live View uses the last saved version.</p></div></div><div class="muted" id="floorplanStatus">No floor plan loaded.</div><details id="floorplanEditor"><summary>Open floor plan editor</summary><p class="floorplan-help">Upload a drawing or phone photo. Suggestions are optional. Draw a room area by dragging; drag inside an area to move it, or drag a corner to resize.</p><div class="floorplan-stage"><canvas id="floorplanCanvas" width="800" height="450" aria-label="Floor plan setup editor"></canvas></div><div id="roomSuggestions" class="room-list"></div><div class="floorplan-toolbar"><input id="floorplanFile" type="file" accept="image/png,image/jpeg" aria-label="Upload a floor plan"><button type="button" onclick="suggestRooms()">Suggest rooms</button><button type="button" id="drawRoomButton" onclick="startRoomDrawing()">Draw room area</button><button type="button" onclick="undoRoomEdit()">Undo</button><button type="button" onclick="clearRoomAreas()">Clear areas</button><button type="button" onclick="confirmFloorplan()">Save floor plan</button></div><div id="roomToolStatus" class="room-tool-status">After adding areas, give each one its room name.</div></details></article>
<article class="card dashboard-view" id="collectionCard" hidden><div class="card-head"><div><h2>Trials</h2></div><span class="eyebrow" id="label">unlabeled</span></div><div class="stats"><div class="stat"><strong id="packetCount">0</strong><span>Packets received</span></div><div class="stat"><strong id="nodeCount">0</strong><span>Sensors online</span></div></div><div class="notice" id="receiverReadiness">Waiting for receiver status.</div><p class="muted">Selected condition: <b id="trialSelection" data-display="Empty home">empty</b></p><div class="muted trialTimer" id="trialTimer">No trial active. Capture is unlabeled.</div><div class="muted" id="trialStatus"></div><details class="controls" open><summary>Trial controls</summary><h3>Condition</h3><div class="labels" id="labels"></div><div class="map"><select id="trialVariant" aria-label="Trial variation"><option value="baseline" selected>Baseline indoor trial</option><option value="exterior_motion">Outside movement challenge</option></select><select id="trialDuration" aria-label="Trial duration"><option value="30" selected>30 seconds</option><option value="60">60 seconds</option><option value="120">2 minutes</option><option value="300">5 minutes</option></select><select id="trialStartDelay" aria-label="Trial start delay"><option value="0" selected>Start now</option><option value="30">Start in 30 seconds</option><option value="60">Start in 1 minute</option><option value="90">Start in 90 seconds</option><option value="120">Start in 2 minutes</option></select><button type="button" onclick="startTimedTrial()">Start trial</button><button type="button" onclick="stopTimedTrial()">Stop</button></div><div class="map"><input id="trialRoom" placeholder="Room name" aria-label="Room under trial"><select id="trialCount" aria-label="Occupant count"><option value="">Count unknown</option><option value="0">0 people</option><option value="1">1 person</option><option value="2">2 people</option></select><button onclick="setContext()">Save label</button></div><p class="notice">Set the condition, location, and participant count before starting. Keep the selected conditions stable until the timer ends; stop and mark a trial invalid if someone enters or leaves unexpectedly.</p></details></article>
</section></main>
<script>
const trialLabels=['empty','one_moving','one_stationary','two_people_moving','two_people_stationary'];const trialLabelDisplay={empty:'Empty home',one_moving:'1 person · moving',one_stationary:'1 person · stationary',two_people_moving:'2 people · moving',two_people_stationary:'2 people · stationary'};const trialCountByLabel={empty:0,one_moving:1,one_stationary:1,two_people_moving:2,two_people_stationary:2};let selectedNode=null,playback=null,playTimer=null,planImage=null,planDataUrl='',planType='',proposedRooms=[],confirmedRooms=[],liveSensors=[],liveRoomPredictions={},liveRoomActivity={},liveRoomActivityReceivedAt=-Infinity,layoutIsConfirmed=false,roomDrafts={},chosenTrialLabel='empty',roomDrawMode=false,selectedRoomIndex=-1,roomPointerAction=null,roomUndoStack=[];
const labels=document.getElementById('labels'),trialCountInput=document.getElementById('trialCount'),trialSelection=document.getElementById('trialSelection');trialCountInput.value=String(trialCountByLabel[chosenTrialLabel]);trialLabels.forEach(label=>{const b=document.createElement('button');b.textContent=label;b.dataset.labelDisplay=trialLabelDisplay[label];b.setAttribute('aria-label',trialLabelDisplay[label]);b.classList.toggle('active',label===chosenTrialLabel);b.onclick=()=>{chosenTrialLabel=label;trialCountInput.value=String(trialCountByLabel[label]);trialSelection.dataset.display=trialLabelDisplay[label];trialSelection.textContent=label;labels.querySelectorAll('button').forEach(button=>button.classList.toggle('active',button.textContent===chosenTrialLabel));};labels.appendChild(b)});
function setFloorplanImage(img){planImage=img;const c=document.getElementById('floorplanCanvas'),scale=Math.min(1,1100/img.width,620/img.height);c.width=Math.max(1,Math.round(img.width*scale));c.height=Math.max(1,Math.round(img.height*scale));drawFloorplan();}
document.getElementById('floorplanFile').addEventListener('change',event=>{const file=event.target.files[0];if(!file)return;if(file.size>5*1024*1024){document.getElementById('floorplanStatus').textContent='Choose an image smaller than 5 MB.';return;}if(!['image/png','image/jpeg'].includes(file.type)){document.getElementById('floorplanStatus').textContent='Use a PNG or JPEG image.';return;}planType=file.type;const reader=new FileReader();reader.onload=()=>{planDataUrl=reader.result;proposedRooms=[];roomUndoStack=[];selectedRoomIndex=-1;layoutIsConfirmed=false;const img=new Image();img.onload=()=>{setFloorplanImage(img);document.getElementById('floorplanStatus').textContent='Draft image loaded. Live View keeps using the saved plan until you save this one.';document.getElementById('roomToolStatus').textContent='Choose Draw room area, then drag over a room.';renderRoomEditor();};img.src=planDataUrl;};reader.readAsDataURL(file);});
function grayAt(pixels,index){return Math.round(.299*pixels[index]+.587*pixels[index+1]+.114*pixels[index+2]);}
function otsuThreshold(gray){const histogram=new Uint32Array(256);let sum=0;for(const value of gray){histogram[value]++;sum+=value;}const total=gray.length;let sumBackground=0,weightBackground=0,bestVariance=-1,threshold=127;for(let t=0;t<256;t++){weightBackground+=histogram[t];if(!weightBackground)continue;const weightForeground=total-weightBackground;if(!weightForeground)break;sumBackground+=t*histogram[t];const meanBackground=sumBackground/weightBackground,meanForeground=(sum-sumBackground)/weightForeground,variance=weightBackground*weightForeground*(meanBackground-meanForeground)**2;if(variance>bestVariance){bestVariance=variance;threshold=t;}}return threshold;}
function suggestRooms(){
  layoutIsConfirmed=false;if(!planImage){document.getElementById('floorplanStatus').textContent='Upload a floor-plan image first.';return;}
  const maxSide=560,scale=Math.min(1,maxSide/planImage.width,maxSide/planImage.height),w=Math.max(1,Math.round(planImage.width*scale)),h=Math.max(1,Math.round(planImage.height*scale)),n=w*h,small=document.createElement('canvas');small.width=w;small.height=h;const sctx=small.getContext('2d',{willReadFrequently:true});sctx.drawImage(planImage,0,0,w,h);const pixels=sctx.getImageData(0,0,w,h).data,gray=new Uint8Array(n);for(let i=0;i<n;i++)gray[i]=grayAt(pixels,i*4);const threshold=otsuThreshold(gray),wall=new Uint8Array(n);for(let i=0;i<n;i++)wall[i]=gray[i]<threshold?1:0;
  // Thicken pen strokes slightly so small gaps in photographed or hand-drawn walls close.
  for(let pass=0;pass<2;pass++){const expanded=wall.slice();for(let y=1;y<h-1;y++)for(let x=1;x<w-1;x++){const i=y*w+x;if(wall[i]){expanded[i-1]=1;expanded[i+1]=1;expanded[i-w]=1;expanded[i+w]=1;}}wall.set(expanded);}
  const seen=new Uint8Array(n),queue=new Int32Array(n),components=[];
  for(let start=0;start<n;start++){if(seen[start]||wall[start])continue;let head=0,tail=0,minX=w,maxX=0,minY=h,maxY=0,count=0,touchesEdge=false;queue[tail++]=start;seen[start]=1;while(head<tail){const idx=queue[head++],x=idx%w,y=(idx/w)|0;count++;if(x<minX)minX=x;if(x>maxX)maxX=x;if(y<minY)minY=y;if(y>maxY)maxY=y;if(x===0||y===0||x===w-1||y===h-1)touchesEdge=true;const neighbors=[];if(x>0)neighbors.push(idx-1);if(x+1<w)neighbors.push(idx+1);if(y>0)neighbors.push(idx-w);if(y+1<h)neighbors.push(idx+w);for(const next of neighbors)if(!seen[next]&&!wall[next]){seen[next]=1;queue[tail++]=next;}}
    const area=count/n,boxArea=((maxX-minX+1)*(maxY-minY+1))/n,aspect=(maxX-minX+1)/(maxY-minY+1);if(!touchesEdge&&area>.0025&&boxArea<.48&&aspect>.22&&aspect<4.5)components.push({x:minX/w,y:minY/h,width:(maxX-minX+1)/w,height:(maxY-minY+1)/h,area});}
  components.sort((a,b)=>b.area-a.area);const unique=[];for(const room of components){const overlaps=unique.some(other=>{const ix=Math.max(0,Math.min(room.x+room.width,other.x+other.width)-Math.max(room.x,other.x)),iy=Math.max(0,Math.min(room.y+room.height,other.y+other.height)-Math.max(room.y,other.y)),intersection=ix*iy;return intersection/Math.min(room.width*room.height,other.width*other.height)>.72;});if(!overlaps)unique.push(room);}
  if(!unique.length){document.getElementById('floorplanStatus').textContent=`Suggestions couldn't outline rooms in this photo (contrast threshold ${threshold}). That's okay—draw the areas directly on the plan.`;document.getElementById('roomToolStatus').textContent='Choose Draw room area, then drag a rectangle over each room.';return;}
  pushRoomUndo();proposedRooms=unique.slice(0,12).map((r,i)=>({name:`Room ${i+1}`,x:r.x,y:r.y,width:r.width,height:r.height}));selectedRoomIndex=0;renderRoomEditor();drawFloorplan();document.getElementById('floorplanStatus').textContent=`Found ${proposedRooms.length} approximate area(s). Rename and adjust them before saving.`;document.getElementById('roomToolStatus').textContent='Select an area to move or resize it; name each room before saving.';
}
function pushRoomUndo(snapshot=proposedRooms){roomUndoStack.push(JSON.parse(JSON.stringify(snapshot)));if(roomUndoStack.length>30)roomUndoStack.shift();}
function startRoomDrawing(){if(!planImage){document.getElementById('floorplanStatus').textContent='Upload a floor plan first.';return;}if(!roomDrawMode&&proposedRooms.length>=12){document.getElementById('floorplanStatus').textContent='A floor plan can contain at most 12 areas.';return;}roomDrawMode=!roomDrawMode;const c=document.getElementById('floorplanCanvas');c.classList.toggle('drawing',roomDrawMode);document.getElementById('drawRoomButton').textContent=roomDrawMode?'Cancel drawing':'Draw room area';document.getElementById('roomToolStatus').textContent=roomDrawMode?'Drag from one corner of a room to the opposite corner.':'Choose Draw room area, then drag over a room.';document.getElementById('floorplanStatus').textContent=roomDrawMode?'Drawing mode is on. Drag a room rectangle on the plan.':'Drawing cancelled.';}
function canvasPoint(event){const c=document.getElementById('floorplanCanvas'),rect=c.getBoundingClientRect();return{x:(event.clientX-rect.left)*c.width/rect.width,y:(event.clientY-rect.top)*c.height/rect.height};}
function roomHandlePoints(room){const c=document.getElementById('floorplanCanvas'),x=room.x*c.width,y=room.y*c.height,w=room.width*c.width,h=room.height*c.height;return[{key:'nw',x,y},{key:'ne',x:x+w,y},{key:'se',x:x+w,y:y+h},{key:'sw',x,y:y+h}];}
function hitRoom(point){const c=document.getElementById('floorplanCanvas'),radius=Math.max(11,c.width/55);for(let i=proposedRooms.length-1;i>=0;i--){const r=proposedRooms[i],x=r.x*c.width,y=r.y*c.height,w=r.width*c.width,h=r.height*c.height;for(const handle of roomHandlePoints(r))if(Math.abs(point.x-handle.x)<=radius&&Math.abs(point.y-handle.y)<=radius)return{index:i,handle:handle.key};if(point.x>=x&&point.x<=x+w&&point.y>=y&&point.y<=y+h)return{index:i,handle:null};}return null;}
function attachFloorplanEditor(){const c=document.getElementById('floorplanCanvas');c.addEventListener('pointerdown',event=>{if(!planImage||event.button!==0)return;const point=canvasPoint(event);c.setPointerCapture(event.pointerId);if(roomDrawMode){roomPointerAction={kind:'draw',start:point,current:point};drawFloorplan();return;}const hit=hitRoom(point);if(!hit){selectedRoomIndex=-1;renderRoomEditor();drawFloorplan();return;}selectedRoomIndex=hit.index;layoutIsConfirmed=false;const room=proposedRooms[hit.index];roomPointerAction={kind:hit.handle?'resize':'move',handle:hit.handle,start:point,origin:{...room},before:JSON.parse(JSON.stringify(proposedRooms))};renderRoomEditor();drawFloorplan();});
  c.addEventListener('pointermove',event=>{if(!roomPointerAction)return;const point=canvasPoint(event),action=roomPointerAction,dx=point.x-action.start.x,dy=point.y-action.start.y;if(action.kind==='draw'){action.current=point;drawFloorplan();return;}const r=proposedRooms[selectedRoomIndex],o=action.origin;if(!r)return;const cw=c.width,ch=c.height;if(action.kind==='move'){r.x=Math.max(0,Math.min(1-o.width,o.x+dx/cw));r.y=Math.max(0,Math.min(1-o.height,o.y+dy/ch));}else{let left=o.x*cw,top=o.y*ch,right=(o.x+o.width)*cw,bottom=(o.y+o.height)*ch;if(action.handle.includes('w'))left=Math.max(0,Math.min(right-12,left+dx));if(action.handle.includes('e'))right=Math.min(cw,Math.max(left+12,right+dx));if(action.handle.includes('n'))top=Math.max(0,Math.min(bottom-12,top+dy));if(action.handle.includes('s'))bottom=Math.min(ch,Math.max(top+12,bottom+dy));r.x=left/cw;r.y=top/ch;r.width=(right-left)/cw;r.height=(bottom-top)/ch;}drawFloorplan();});
  const finish=event=>{if(!roomPointerAction)return;const action=roomPointerAction;roomPointerAction=null;if(action.kind==='draw'){const end=action.current||canvasPoint(event),left=Math.min(action.start.x,end.x),top=Math.min(action.start.y,end.y),width=Math.abs(end.x-action.start.x),height=Math.abs(end.y-action.start.y);if(width>14&&height>14){pushRoomUndo();proposedRooms.push({name:`Room ${proposedRooms.length+1}`,x:left/c.width,y:top/c.height,width:width/c.width,height:height/c.height});selectedRoomIndex=proposedRooms.length-1;roomDrawMode=false;c.classList.remove('drawing');document.getElementById('drawRoomButton').textContent='Draw room area';document.getElementById('floorplanStatus').textContent='Room area added. Give it the correct name.';document.getElementById('roomToolStatus').textContent='Drag a room area to move it; drag a corner handle to resize it.';renderRoomEditor();document.querySelector(`[data-room-index="${selectedRoomIndex}"][data-room-key="name"]`)?.focus();}else{document.getElementById('roomToolStatus').textContent='That area was too small. Choose Draw room area and drag a larger rectangle.';drawFloorplan();}}else{const end=canvasPoint(event),moved=Math.abs(end.x-action.start.x)+Math.abs(end.y-action.start.y)>2;if(moved)pushRoomUndo(action.before);renderRoomEditor();drawFloorplan();}};c.addEventListener('pointerup',finish);c.addEventListener('pointercancel',finish);}
function selectRoom(index){selectedRoomIndex=index;renderRoomEditor();drawFloorplan();}
function removeRoom(index){if(!proposedRooms[index])return;pushRoomUndo();proposedRooms.splice(index,1);selectedRoomIndex=Math.min(selectedRoomIndex,proposedRooms.length-1);layoutIsConfirmed=false;renderRoomEditor();drawFloorplan();}
function undoRoomEdit(){if(!roomUndoStack.length){document.getElementById('roomToolStatus').textContent='Nothing to undo yet.';return;}proposedRooms=roomUndoStack.pop();selectedRoomIndex=Math.min(selectedRoomIndex,proposedRooms.length-1);layoutIsConfirmed=false;renderRoomEditor();drawFloorplan();document.getElementById('floorplanStatus').textContent='Last room edit undone.';}
function clearRoomAreas(){if(!proposedRooms.length)return;pushRoomUndo();proposedRooms=[];selectedRoomIndex=-1;layoutIsConfirmed=false;renderRoomEditor();drawFloorplan();document.getElementById('floorplanStatus').textContent='Areas cleared. Use Undo to restore them.';}
function renderRoomEditor(){const box=document.getElementById('roomSuggestions');if(!proposedRooms.length){box.innerHTML='<div class="floorplan-help">No areas yet. Choose Draw room area, then drag a rectangle over the first room.</div>';return;}box.innerHTML=proposedRooms.map((r,i)=>`<div class="room-edit ${i===selectedRoomIndex?'selected':''}"><button type="button" data-select-room="${i}" aria-label="Select room area ${i+1}">${i+1}</button><input data-room-index="${i}" data-room-key="name" aria-label="Room ${i+1} name" placeholder="Enter room name" value="${esc(r.name)}"><button type="button" data-remove-room="${i}" aria-label="Remove ${esc(r.name||`room ${i+1}`)}">Remove</button></div>`).join('');box.querySelectorAll('[data-room-index]').forEach(input=>input.addEventListener('input',()=>updateRoomField(Number(input.dataset.roomIndex),input.value)));box.querySelectorAll('[data-select-room]').forEach(button=>button.addEventListener('click',()=>selectRoom(Number(button.dataset.selectRoom))));box.querySelectorAll('[data-remove-room]').forEach(button=>button.addEventListener('click',()=>removeRoom(Number(button.dataset.removeRoom))));}
function updateRoomField(i,value){if(!proposedRooms[i])return;proposedRooms[i].name=value;layoutIsConfirmed=false;drawFloorplan();}
function drawFloorplan(){const c=document.getElementById('floorplanCanvas');if(!c)return;const ctx=c.getContext('2d');ctx.clearRect(0,0,c.width,c.height);if(!planImage){drawLiveFloorplan();return;}ctx.drawImage(planImage,0,0,c.width,c.height);const editing=!layoutIsConfirmed;proposedRooms.forEach((r,i)=>{const x=r.x*c.width,y=r.y*c.height,w=r.width*c.width,h=r.height*c.height,model=liveRoomPredictions[r.name],occupied=model?.prediction==='1',empty=model?.prediction==='0',selected=i===selectedRoomIndex;ctx.fillStyle=editing?(selected?'rgba(10,132,255,.25)':'rgba(10,132,255,.12)'):occupied?'rgba(255,98,93,.27)':empty?'rgba(53,200,120,.2)':'rgba(142,142,147,.12)';ctx.strokeStyle=editing?(selected?'#7dbbff':'#0a84ff'):occupied?'#ff625d':empty?'#35c878':'#8e8e93';ctx.lineWidth=selected?3:Math.max(2,c.width/400);ctx.setLineDash(editing?[7,4]:[]);ctx.fillRect(x,y,w,h);ctx.strokeRect(x,y,w,h);ctx.setLineDash([]);const label=`${i+1}  ${r.name||'Name this room'}`,fontSize=Math.max(12,Math.min(20,c.width/48));ctx.font=`bold ${fontSize}px sans-serif`;const labelWidth=Math.min(w,ctx.measureText(label).width+16),labelHeight=fontSize+10;ctx.fillStyle='#101012';ctx.fillRect(x,y,labelWidth,labelHeight);ctx.fillStyle='#fff';ctx.fillText(label,x+8,y+fontSize+2,Math.max(10,labelWidth-12));if(editing&&selected){const size=Math.max(9,c.width/70);for(const handle of roomHandlePoints(r)){ctx.fillStyle='#eaf3ff';ctx.strokeStyle='#0a84ff';ctx.lineWidth=2;ctx.fillRect(handle.x-size/2,handle.y-size/2,size,size);ctx.strokeRect(handle.x-size/2,handle.y-size/2,size,size);}}});if(roomPointerAction?.kind==='draw'){const start=roomPointerAction.start,end=roomPointerAction.current||start,left=Math.min(start.x,end.x),top=Math.min(start.y,end.y),width=Math.abs(end.x-start.x),height=Math.abs(end.y-start.y);ctx.fillStyle='rgba(255,214,10,.2)';ctx.strokeStyle='#ffd60a';ctx.lineWidth=2;ctx.setLineDash([6,4]);ctx.fillRect(left,top,width,height);ctx.strokeRect(left,top,width,height);ctx.setLineDash([]);}drawLiveFloorplan();}
function drawLiveFloorplan(){
  const fresh=performance.now()-liveRoomActivityReceivedAt<6000;
  const active=new Set(fresh?Object.keys(liveRoomActivity).filter(room=>liveRoomActivity[room].active):[]);
  drawRoomMap(document.getElementById('liveMapCanvas'),liveRoomPredictions,active);
}
function snapRoomEdges(rooms){
  // Close small drawing gaps only where rooms already share an edge direction.
  const tolerance=.012, overlapMinimum=.02;
  const tiles=rooms.map(room=>({...room}));
  for(const [axis,size,cross,crossSize] of [
    ['x','width','y','height'],['y','height','x','width']
  ]){
    for(const [index,room] of rooms.entries()){
      const edge=room[axis]+room[size];
      let closest=Infinity;
      for(const other of rooms){
        if(other===room) continue;
        const gap=other[axis]-edge;
        const overlap=Math.min(room[cross]+room[crossSize],other[cross]+other[crossSize])-Math.max(room[cross],other[cross]);
        if(gap>0&&gap<=tolerance&&overlap>=overlapMinimum) closest=Math.min(closest,gap);
      }
      if(Number.isFinite(closest)) tiles[index][size]+=closest;
    }
  }
  return tiles;
}
function drawRoomMap(c,predictions,activeRooms){if(!c||!c.clientWidth)return;const ctx=c.getContext('2d');ctx.clearRect(0,0,c.width,c.height);ctx.fillStyle='#111114';ctx.fillRect(0,0,c.width,c.height);if(!confirmedRooms.length){ctx.fillStyle='#98989d';ctx.font='20px -apple-system,BlinkMacSystemFont,sans-serif';ctx.textAlign='center';ctx.fillText('Save room areas in Floor Plan Setup to build your live map',c.width/2,c.height/2);ctx.textAlign='left';return;}const markerScale=Math.max(1,c.width/Math.max(1,c.clientWidth||c.width));
const rooms=snapRoomEdges(confirmedRooms),pad=34;
const minX=Math.min(...rooms.map(room=>room.x)),minY=Math.min(...rooms.map(room=>room.y));
const maxX=Math.max(...rooms.map(room=>room.x+room.width)),maxY=Math.max(...rooms.map(room=>room.y+room.height));
const spanX=Math.max(.001,maxX-minX),spanY=Math.max(.001,maxY-minY);
const scale=Math.min((c.width-pad*2)/spanX,(c.height-pad*2)/spanY);
const offsetX=(c.width-spanX*scale)/2-minX*scale,offsetY=(c.height-spanY*scale)/2-minY*scale;
const boxes=rooms.map(room=>({x:offsetX+room.x*scale,y:offsetY+room.y*scale,w:room.width*scale,h:room.height*scale}));
confirmedRooms.forEach((room,i)=>{const {x,y,w,h}=boxes[i],prediction=predictions[room.name]?.prediction,occupied=prediction==='1',empty=prediction==='0',signalActive=activeRooms.has(room.name);ctx.fillStyle=occupied?'#382523':empty?'#1d3027':'#232326';ctx.strokeStyle=occupied?'#ff625d':empty?'#35c878':'#48484d';ctx.lineWidth=3;ctx.fillRect(x,y,w,h);ctx.strokeRect(x,y,w,h);const titleSize=Math.max(15,Math.min(11*markerScale,w/4,h/4)),name=room.name||`Room ${i+1}`;ctx.fillStyle='#8e8e93';ctx.font='600 12px -apple-system,BlinkMacSystemFont,sans-serif';ctx.fillStyle='#f5f5f7';ctx.font=`650 ${titleSize}px -apple-system,BlinkMacSystemFont,sans-serif`;ctx.fillText(name,x+18,y+Math.min(h/2,18+titleSize),Math.max(16,w-36));const label=occupied?'OCCUPIED ESTIMATE':empty?'EMPTY ESTIMATE':'';ctx.fillStyle=occupied?'#ff8f89':empty?'#75d39f':signalActive?'#ffbf66':'#98989d';ctx.font='600 12px -apple-system,BlinkMacSystemFont,sans-serif';ctx.fillText(label,x+18,y+h-17,Math.max(20,w-36));if(occupied){const radius=Math.max(9,Math.min(15,Math.min(w,h)/9)),cx=x+w/2,cy=y+h/2;ctx.beginPath();ctx.arc(cx,cy,radius+7,0,Math.PI*2);ctx.fillStyle='rgba(10,132,255,.18)';ctx.fill();ctx.beginPath();ctx.arc(cx,cy,radius,0,Math.PI*2);ctx.fillStyle='#0a84ff';ctx.fill();ctx.lineWidth=3;ctx.strokeStyle='#f5f5f7';ctx.stroke();}if(signalActive){const radius=Math.min(Math.min(w,h)/5,Math.max(10,5*markerScale)),inset=Math.max(28,2*radius),cx=x+w-inset,cy=y+inset;ctx.beginPath();ctx.arc(cx,cy,radius*1.65,0,Math.PI*2);ctx.fillStyle='rgba(255,159,10,.20)';ctx.fill();ctx.beginPath();ctx.arc(cx,cy,radius,0,Math.PI*2);ctx.fillStyle='#ff9f0a';ctx.fill();ctx.lineWidth=3;ctx.strokeStyle='#fff2d8';ctx.stroke();}});ctx.textAlign='left';}
function renderLiveRoomStatus(roomModel){const status=document.getElementById('roomModelStatus');if(!confirmedRooms.length){status.textContent='Save a floor plan in Set up rooms to use it here.';return;}const names=Object.keys(liveRoomPredictions);if(!names.length){status.innerHTML='<span class="legend-dot" aria-hidden="true"></span> Amber shows receiver signal changes. Room occupancy estimates are off.';return;}const estimates=confirmedRooms.map(room=>{const prediction=liveRoomPredictions[room.name]?.prediction;if(prediction==='1')return `${room.name}: occupied estimate`;if(prediction==='0')return `${room.name}: empty estimate`;return `${room.name}: waiting`}).join(' · ');status.textContent=`${roomModel?.sensor_count??'—'} live receiver(s) · ${estimates}. Estimates are experimental.`;}
attachFloorplanEditor();
async function loadSavedFloorplan(){
  const status=document.getElementById('floorplanStatus');
  try{
    const layoutResponse=await fetch('/api/floorplan',{cache:'no-store'});
    if(!layoutResponse.ok) throw new Error('Could not load the saved layout.');
    const {floorplan}=await layoutResponse.json();
    if(!floorplan||!floorplan.image){
      status.textContent='No saved floor plan yet. Open this section to add one.';
      renderLiveRoomStatus(null);
      drawLiveFloorplan();
      return;
    }
    confirmedRooms=floorplan.rooms||[];
    updateRoomAssignmentChoices();
    proposedRooms=confirmedRooms.map(room=>({...room}));
    layoutIsConfirmed=true;
    planType=floorplan.image_type;
    renderRoomEditor();
    renderLiveRoomStatus(null);
    drawLiveFloorplan();

    const imageResponse=await fetch('/'+floorplan.image);
    if(!imageResponse.ok) throw new Error('The room layout is available, but the editor image could not load.');
    const blob=await imageResponse.blob(),reader=new FileReader();
    reader.onerror=()=>{status.textContent='Could not read the saved floor-plan image.';};
    reader.onload=()=>{
      planDataUrl=reader.result;
      const img=new Image();
      img.onerror=()=>{status.textContent='Could not open the saved floor-plan image.';};
      img.onload=()=>{
        setFloorplanImage(img);
        status.textContent='Saved layout loaded. Live View uses this saved version.';
      };
      img.src=planDataUrl;
    };
    reader.readAsDataURL(blob);
  }catch(e){
    status.textContent=e.message||'Could not load the saved layout.';
  }
}
async function confirmFloorplan(){if(!planImage||!planDataUrl){document.getElementById('floorplanStatus').textContent='Upload a floor-plan image before saving.';return;}if(!proposedRooms.length){document.getElementById('floorplanStatus').textContent='Add at least one room area before saving.';return;}const r=await(await fetch('/api/floorplan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({image_data:planDataUrl.split(',')[1],image_type:planType,rooms:proposedRooms})})).json();if(r.error){document.getElementById('floorplanStatus').textContent=r.error;return;}confirmedRooms=r.floorplan.rooms;updateRoomAssignmentChoices();layoutIsConfirmed=true;renderRoomEditor();drawFloorplan();document.getElementById('floorplanStatus').textContent='Layout saved. Live View now uses this version. Assign sensors to rooms in the Sensors section.';renderLiveRoomStatus(null);}
async function assignRoom(node){const control=[...document.querySelectorAll('[data-room-node]')].find(el=>el.dataset.roomNode===node),room=(control?.value||'').trim();if(!room)return;const response=await fetch('/api/map',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({node,room})}),result=await response.json();if(result.error){document.getElementById('connection').textContent=result.error;return;}roomDrafts[node]=room;}
function receiverName(node,sensors=liveSensors){const names=[...new Set((sensors||[]).map(sensor=>typeof sensor==='string'?sensor:sensor.node))].sort((a,b)=>a.localeCompare(b));const index=names.indexOf(node);return index<0?'Receiver':`Receiver ${String.fromCharCode(65+index)}`;}
function sensorRoomControl(sensor){const node=esc(sensor.node),current=sensor.room==='Unassigned'?'':sensor.room,value=roomDrafts[sensor.node]??current,label=receiverName(sensor.node);if(!confirmedRooms.length)return `<input data-room-node="${node}" value="${esc(value)}" placeholder="Assign a room" aria-label="Room for ${label}">`;const names=confirmedRooms.map(room=>room.name),choices=[...names];if(value&&!choices.includes(value))choices.push(value);return `<select data-room-node="${node}" aria-label="Room for ${label}"><option value="">Choose a room</option>${choices.map(name=>`<option value="${esc(name)}" ${name===value?'selected':''}>${esc(name)}</option>`).join('')}</select>`;}
async function startTimedTrial(){const room=document.getElementById('trialRoom').value.trim(),count=document.getElementById('trialCount').value,status=document.getElementById('trialStatus'),variant=document.getElementById('trialVariant').value,delay=Number(document.getElementById('trialStartDelay').value);if(!room||count===''){status.textContent='Enter the trial room and occupant count first.';return;}try{const response=await fetch('/api/trial',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'start',label:chosenTrialLabel,variant,room,count:Number(count),duration_seconds:Number(document.getElementById('trialDuration').value),start_delay_seconds:delay})}),result=await response.json();if(!response.ok){status.textContent=result.error||'Could not start trial.';return;}status.textContent=result.pending?`Scheduled ${result.label} · starts in ${delay} seconds · ${result.trial_id}`:`Started ${result.label} · ${result.trial_id}`;refresh();}catch(e){status.textContent='Could not start trial; check the dashboard connection.';}}
async function stopTimedTrial(){const status=document.getElementById('trialStatus');try{const response=await fetch('/api/trial',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'stop'})}),result=await response.json();status.textContent=response.ok?'Trial stopped; new packets will be marked unlabeled.':(result.error||'Could not stop trial.');refresh();}catch(e){status.textContent='Could not stop trial; check the dashboard connection.';}}
function renderTrialState(s){const timer=document.getElementById('trialTimer');if(s.trial_pending){const remaining=Math.max(0,Math.ceil(s.trial_start_at-Date.now()/1000));timer.textContent=`${s.pending_label} trial starts in ${remaining} seconds. Leave the home before it starts if this is an empty-home trial.`;return;}if(s.label==='unlabeled'){timer.textContent='No trial active. Capture is unlabeled.';const status=document.getElementById('trialStatus');if(/^(Scheduled|Started)/.test(status.textContent))status.textContent='Timed capture finished. New packets are unlabeled.';return;}const variant=s.trial_variant==='exterior_motion'?' · outside movement challenge':'';if(s.trial_ends_at){const remaining=Math.max(0,Math.ceil(s.trial_ends_at-Date.now()/1000));timer.textContent=remaining?`Trial recording${variant} · ${remaining} seconds remaining`:'Finishing trial…';}else{timer.textContent=`A label is active without a timer${variant}.`;}}
async function setContext(){const room=document.getElementById('trialRoom').value.trim()||'unassigned',count=document.getElementById('trialCount').value;await fetch('/api/context',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({room,count:count===''?null:Number(count)})});}
async function toggleAway(){try{const response=await fetch('/api/away',{method:'POST'}),s=await response.json();if(!response.ok){document.getElementById('awayModeStatus').textContent=s.error||'Could not change Away Mode.';return;}document.getElementById('awayButton').textContent=`Away mode: ${s.away_mode?'on':'off'}`;document.getElementById('awayModeStatus').textContent=s.message||'Away Mode updated.';}catch(e){document.getElementById('awayModeStatus').textContent='Could not change Away Mode.';}}
function showHouseholdMembers(){
  const size=Math.max(0,Math.min(2,Number(document.getElementById('householdSize').value)||0));
  for(let index=0;index<2;index++) document.getElementById(`householdMember${index}`).hidden=index>=size;
}
function showSavedAwaySettings(s){
  const devices=(s.trusted_devices||[]).map(address=>({address,online:s.presence?.[address]??null}));
  const status={...s,trusted_devices:devices,trusted_device_presence_updated_epoch:s.presence_updated_epoch||0};
  setAutoAwayStatus(status);
  setAwayModeStatus(status);
}
async function loadAwaySettings(){
  try{
    const response=await fetch('/api/settings');
    if(!response.ok) throw new Error('settings');
    const s=await response.json(), groups=s.household_devices||[];
    document.getElementById('householdSize').value=s.household_occupants||'';
    document.getElementById('householdDevices').innerHTML=[0,1].map(index=>`<fieldset id="householdMember${index}"><legend>Person ${index+1}</legend><div class="map"><label>Away checks <input id="trackedIPs${index}" placeholder="Device IPs, comma-separated"></label><label>Other devices <input id="otherIPs${index}" placeholder="Devices that stay home"></label></div></fieldset>`).join('');
    for(let index=0;index<2;index++){
      document.getElementById(`trackedIPs${index}`).value=(groups[index]?.tracked||[]).join(', ');
      document.getElementById(`otherIPs${index}`).value=(groups[index]?.other||[]).join(', ');
    }
    showHouseholdMembers();
    document.getElementById('autoAwayEnabled').checked=!!s.auto_away;
    document.getElementById('awayGrace').value=String(s.grace_seconds||120);
    showSavedAwaySettings(s);
  }catch(e){document.getElementById('awaySettingsResult').textContent='Could not load household device settings.';}
}
function setAutoAwayStatus(s){const box=document.getElementById('autoAwayStatus');if(!s.auto_away){box.textContent='Auto-Away is off. Manual Away Mode remains available.';return;}const devices=s.trusted_devices||[];if(!devices.length){box.textContent='Auto-Away is enabled, waiting for the first device check.';return;}const present=devices.filter(d=>d.online===true).length,known=devices.filter(d=>d.online!==null&&d.online!==undefined).length;box.textContent=known?`${present} of ${devices.length} trusted device(s) currently respond to ping.`:`Auto-Away is enabled for ${devices.length} trusted device(s); waiting for a ping check.`;}
function setAwayModeStatus(s){const box=document.getElementById('awayModeStatus'),ready=!!s.trusted_device_setup_ready,devices=s.trusted_devices||[],checked=Number(s.trusted_device_presence_updated_epoch||0),fresh=checked>0&&Date.now()/1000-checked<45,online=devices.some(d=>d.online===true);if(!ready){box.textContent='Setup required: choose household size and add an Away check device per person.';return;}if(!s.away_mode){box.textContent='Setup ready. Arm Away Mode when household members have left. A possible-activity alert needs a movement-like signal and all Away check devices unreachable.';return;}if(!fresh||devices.some(d=>d.online==null)){box.textContent='Away Mode is on. Possible-activity alerts are paused until all Away checks are available.';return;}box.textContent=online?'Away Mode is on, but possible-activity alerts are suppressed while a registered household device responds.':'Away Mode is on. A movement-like signal can trigger a possible-activity alert; it cannot identify a person.';}
async function saveAwaySettings(){
  const resultBox=document.getElementById('awaySettingsResult'), size=Number(document.getElementById('householdSize').value)||0;
  if(![0,1,2].includes(size)){resultBox.textContent='Choose one or two household members.';return;}
  const addresses=(field,index)=>document.getElementById(`${field}IPs${index}`).value.split(',').map(value=>value.trim()).filter(Boolean);
  const groups=Array.from({length:size},(_,index)=>({tracked:addresses('tracked',index),other:addresses('other',index)}));
  const payload={household_occupants:size,household_devices:groups,auto_away:document.getElementById('autoAwayEnabled').checked,grace_seconds:Number(document.getElementById('awayGrace').value)};
  try{
    const response=await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    const result=await response.json();
    if(!response.ok){resultBox.textContent=result.error||'Could not save household settings.';return;}
    showSavedAwaySettings(result);
    resultBox.textContent='Household settings saved.';
  }catch(e){resultBox.textContent='Could not save household settings.';}
}
async function sendTestAlert(){const status=document.getElementById('testAlertStatus');status.textContent='Sending test message…';try{const response=await fetch('/api/alerts/test',{method:'POST'}),result=await response.json();status.textContent=result.message||result.error||'Could not send the test message.';}catch(e){status.textContent='Could not send the test message.';}}
let desktopAlertsEnabled=false;
async function toggleDesktopAlerts(){
  const status=document.getElementById('notificationStatus'),button=document.getElementById('desktopAlertButton');
  if(!('Notification'in window)){status.textContent='This browser does not support desktop notifications.';return;}
  try{
    desktopAlertsEnabled=!desktopAlertsEnabled&&await Notification.requestPermission()==='granted';
    button.setAttribute('aria-pressed',String(desktopAlertsEnabled));
    button.textContent=desktopAlertsEnabled?'Disable desktop alerts':'Enable desktop alerts';
    status.textContent=desktopAlertsEnabled?'Desktop alerts are enabled while this dashboard is open and background push is off.':
      Notification.permission==='denied'?'Notifications are blocked in browser settings.':'Desktop alerts are off.';
  }catch(e){status.textContent='Could not change desktop alerts.';}
}
let pushRegistration=null,activePushSubscription=null,pushPublicKeyData=null;
function base64UrlToBytes(value){const padding='='.repeat((4-value.length%4)%4),base64=(value+padding).replace(/-/g,'+').replace(/_/g,'/'),raw=atob(base64);return Uint8Array.from(raw,char=>char.charCodeAt(0));}
async function togglePushNotifications(){
  const status=document.getElementById('pushStatus'),button=document.getElementById('pushButton');
  if(activePushSubscription){try{const response=await fetch('/api/push/unsubscribe',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({endpoint:activePushSubscription.endpoint})});if(!response.ok)throw new Error('Could not remove the server subscription.');await activePushSubscription.unsubscribe();activePushSubscription=null;status.textContent='Background push is off for this browser.';button.textContent='Enable background push';}catch(e){status.textContent=e.message||'Could not disable background push.';}return;}
  if(!pushRegistration||!pushPublicKeyData?.enabled){
    await refreshPushButton();
    if(pushRegistration&&pushPublicKeyData?.enabled&&!activePushSubscription) status.textContent='Push is ready. Tap Enable background push again to grant permission.';
    return;
  }
  if(!('Notification'in window)){status.textContent='This browser does not support notifications.';return;}
  const permissionRequest=Notification.permission==='default'?Notification.requestPermission():Promise.resolve(Notification.permission);
  try{const permission=await permissionRequest;if(permission!=='granted'){status.textContent=permission==='denied'?'Notifications are blocked in browser settings.':'Notification permission was not granted.';return;}const subscription=await pushRegistration.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:base64UrlToBytes(pushPublicKeyData.public_key)});const response=await fetch('/api/push/subscribe',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({subscription:subscription.toJSON()})}),result=await response.json();if(!response.ok){await subscription.unsubscribe();throw new Error(result.error||'Could not save the push subscription.');}activePushSubscription=subscription;status.textContent='Background push is enabled for this browser.';button.textContent='Disable background push';}catch(e){status.textContent=e.message||'Could not configure background push.';}
}
async function refreshPushButton(){
  const status=document.getElementById('pushStatus'),button=document.getElementById('pushButton');
  if(!window.isSecureContext||!('serviceWorker'in navigator)||!('PushManager'in window)||!('Notification'in window)){
    button.disabled=true;
    status.textContent='For iPhone push, open the HTTPS WiSense Home Screen app.';
    return;
  }
  button.disabled=true;
  status.textContent='Preparing background push…';
  let timeout;
  try{
    const setup=Promise.all([
      navigator.serviceWorker.register('/sw.js').then(()=>navigator.serviceWorker.ready),
      fetch('/api/push/public-key')
    ]);
    const deadline=new Promise((_,reject)=>{timeout=setTimeout(()=>reject(new Error('Background push setup timed out. Tap to retry.')),8000);});
    const [registration,keyResponse]=await Promise.race([setup,deadline]);
    if(!keyResponse.ok) throw new Error('Sign in to WiSense and tap to retry background push.');
    const keyData=await keyResponse.json();
    activePushSubscription=await registration.pushManager.getSubscription();
    pushRegistration=registration;
    pushPublicKeyData=keyData;
    button.textContent=activePushSubscription?'Disable background push':'Enable background push';
    if(activePushSubscription){
      status.textContent=Notification.permission==='granted'?'Background push is enabled for this app.':'Allow notifications for WiSense in iPhone Settings.';
    }else{
      status.textContent=keyData.enabled?'Background push is off.':keyData.message||'Background push is unavailable on this Mac.';
    }
  }catch(e){
    status.textContent=e.message||'Background push setup failed. Tap to retry.';
  }finally{
    clearTimeout(timeout);
    button.disabled=false;
  }
}
let notificationBaselineSet=false,lastNotificationKey='';
function announceNewAlerts(items){
  if(!Array.isArray(items)) return;
  const newest=items[0], key=newest?`${newest.time}|${newest.node}|${newest.message}`:'';
  if(!notificationBaselineSet){notificationBaselineSet=true;lastNotificationKey=key;return;}
  if(!key||key===lastNotificationKey) return;
  lastNotificationKey=key;
  if(!desktopAlertsEnabled||activePushSubscription||!('Notification'in window)||Notification.permission!=='granted') return;
  const notice=new Notification('WiSense alert',{body:`${newest.room}: ${newest.message}`,tag:key});
  notice.onclick=()=>{window.focus();notice.close();};
}
const historySelect=document.getElementById('sessionSelect');
const historySlider=document.getElementById('playhead');
const historyStatus=document.getElementById('playbackStatus');
const historyPlay=document.getElementById('playButton');
const historyClock=new Intl.DateTimeFormat(undefined,{hour:'numeric',minute:'2-digit',second:'2-digit'});
const historyDate=new Intl.DateTimeFormat(undefined,{month:'short',day:'numeric',year:'numeric'});
let historySessions=[], historyRecording=null, historyRequest=0, historyListRequest=0, historyChunk=null;

function historyRange(recording){
  const start=new Date(recording.start*1000),end=new Date(recording.end*1000);
  const endDate=start.toDateString()===end.toDateString()?'':historyDate.format(end)+' ';
  return `${historyDate.format(start)} · ${historyClock.format(start)} – ${endDate}${historyClock.format(end)}`;
}
async function loadSessions(){
  const request=++historyListRequest;
  const refreshButton=document.getElementById('refreshHistory');
  refreshButton.disabled=true;
  try{
    const response=await fetch('/api/sessions',{cache:'no-store'});
    if(!response.ok) throw new Error('Could not load recordings.');
    const result=await response.json();
    if(request!==historyListRequest)return;
    const current=historyRecording?.id, position=Number(historySlider.value);
    historySessions=result.sessions;
    historySelect.replaceChildren(...historySessions.map(item=>
      new Option(`${historyRange(item)}${item.kind==='Raw capture'?' · Raw capture':''}`,item.id)));
    historySelect.disabled=!historySessions.length;
    if(historySessions.some(item=>item.id===current))historySelect.value=current;
    if(!historySessions.length)historySelect.add(new Option('No recordings yet',''));
    selectHistoryRecording(historySelect.value===current?position:0);
  }catch(error){historyStatus.textContent=error.message;}
  finally{if(request===historyListRequest)refreshButton.disabled=false;}
}
function pausePlayback(){
  clearInterval(playTimer);
  playTimer=null;
  historyPlay.textContent='Play';
}
function selectHistoryRecording(position=0){
  pausePlayback();
  historyRequest++;
  historyChunk=null;
  playback=null;
  historyRecording=historySessions.find(item=>item.id===historySelect.value)||null;
  const duration=historyRecording?historyRecording.end-historyRecording.start:0;
  historySlider.max=String(Math.ceil(duration));
  historySlider.value=String(Math.min(position,Math.ceil(duration)));
  historySlider.disabled=historyPlay.disabled=!duration;
  historyStatus.textContent=historyRecording?'':'No signal history yet.';
  drawPlayback();
}
function drawPlayback(){
  const canvas=document.getElementById('historyMapCanvas');
  if(!historyRecording){
    document.getElementById('playbackTime').textContent='';
    drawRoomMap(canvas,{},new Set());
    return;
  }
  const {start,end,id}=historyRecording;
  const stamp=Math.min(end,start+Number(historySlider.value));
  document.getElementById('playbackTime').textContent=historyClock.format(new Date(stamp*1000));
  historySlider.setAttribute('aria-valuetext',historyClock.format(new Date(stamp*1000)));
  const chunk=Math.max(0,Math.floor((Math.min(stamp,Math.max(start,end-0.001))-start)/30));
  if(playback?.chunk!==chunk){
    drawRoomMap(canvas,{},new Set());
    if(historyChunk!==chunk)loadHistoryChunk(id,chunk,start+chunk*30);
    return;
  }
  if(historyChunk!==chunk){
    historyRequest++;
    historyChunk=chunk;
    historyStatus.textContent='';
  }
  const offset=stamp-playback.start;
  const frame=playback.frames.findLast(item=>item.offset<=offset);
  const rooms=frame&&offset-frame.offset<2.5?frame.active_rooms:[];
  drawRoomMap(canvas,{},new Set(rooms));
}
async function loadHistoryChunk(id,chunk,start){
  const request=++historyRequest;
  historyChunk=chunk;
  historyStatus.textContent='Loading signal history…';
  try{
    const params=new URLSearchParams({session:id,at:new Date(start*1000).toISOString()});
    const response=await fetch('/api/playback?'+params,{cache:'no-store'});
    const result=await response.json();
    if(request!==historyRequest)return;
    if(!response.ok)throw new Error(result.error||'Could not load this recording.');
    playback={...result,chunk};
    historyStatus.textContent='';
    drawPlayback();
  }catch(error){
    if(request!==historyRequest)return;
    pausePlayback();
    historyStatus.textContent=error.message;
  }
}
function togglePlayback(){
  if(playTimer){pausePlayback();return;}
  if(!historyRecording||historyPlay.disabled)return;
  if(Number(historySlider.value)>=Number(historySlider.max))historySlider.value='0';
  drawPlayback();
  historyPlay.textContent='Pause';
  playTimer=setInterval(()=>{
    if(historyStatus.textContent==='Loading signal history…')return;
    historySlider.value=String(Number(historySlider.value)+1);
    drawPlayback();
    if(Number(historySlider.value)>=Number(historySlider.max))pausePlayback();
  },1000);
}
function showDashboardPage(){
  const hash=location.hash.slice(1),requested=['receiverCard','liveFeedCard'].includes(hash)?'liveMapCard':hash,views=[...document.querySelectorAll('.dashboard-view')];
  const page=views.some(view=>view.id===requested)?requested:'liveMapCard';
  for(const view of views) view.hidden=view.id!==page;
  for(const link of document.querySelectorAll('.nav a')){
    if(link.hash==='#'+page) link.setAttribute('aria-current','page');
    else link.removeAttribute('aria-current');
  }
  if(page==='historyCard'){loadSessions();drawPlayback();}
  else pausePlayback();
  if(page==='liveMapCard'){
    drawLiveFloorplan();
    draw(liveSensors.find(sensor=>sensor.node===selectedNode)||liveSensors[0]);
  }
  if(page==='floorplanSetupCard') drawFloorplan();
  window.scrollTo(0,0);
}
function draw(sensor){const canvas=document.getElementById('plot'),ctx=canvas.getContext('2d'),dpr=devicePixelRatio||1,w=canvas.clientWidth,h=canvas.clientHeight;canvas.width=w*dpr;canvas.height=h*dpr;ctx.scale(dpr,dpr);ctx.clearRect(0,0,w,h);ctx.strokeStyle='#244151';ctx.fillStyle='#9db3bf';ctx.font='11px sans-serif';for(let i=0;i<4;i++){let y=12+i*(h-28)/3;ctx.beginPath();ctx.moveTo(42,y);ctx.lineTo(w-8,y);ctx.stroke();}if(!sensor||sensor.series.length<2){ctx.fillText('Waiting for enough packets to plot…',52,35);return;}const vals=sensor.series.map(p=>p.v),min=Math.min(...vals),max=Math.max(...vals),range=Math.max(max-min,1);ctx.fillStyle='#9db3bf';ctx.fillText(max.toFixed(0),5,17);ctx.fillText(min.toFixed(0),5,h-12);ctx.strokeStyle='#47d5d0';ctx.lineWidth=2;ctx.beginPath();sensor.series.forEach((p,i)=>{let x=44+i*(w-54)/(sensor.series.length-1),y=10+(max-p.v)*(h-22)/range;if(i===0)ctx.moveTo(x,y);else ctx.lineTo(x,y)});ctx.stroke();}
function updateReceiverReadiness(){const online=liveSensors.filter(sensor=>sensor.online).length,element=document.getElementById('receiverReadiness');element.textContent=online>=3?'All three expected receivers are live. This session is ready for the planned multi-receiver trials.':`${online} of 3 expected receivers are live. You can do a pilot, but mark it as partial-receiver data; wait for all three before the planned multi-receiver trials.`;}
function esc(s){return s.replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}

const receiverCards = new Map();

function mountReceiverCards(sensors) {
  const container = document.getElementById('nodes');
  const nodes = new Set(sensors.map(sensor => sensor.node));
  for (const [node, card] of receiverCards) {
    if (!nodes.has(node)) {
      card.remove();
      receiverCards.delete(node);
    }
  }

  for (const sensor of sensors) {
    if (receiverCards.has(sensor.node)) continue;
    container.querySelector('.muted')?.remove();
    const card = document.createElement('div');
    card.className = 'node';
    card.innerHTML = `<div class="nodehead"><strong></strong><span class="status"></span></div>
      <p></p><details class="node-config"><summary>Room assignment</summary>
      <div class="map"><span data-room-control style="display:contents"></span><button type="button">Save</button></div></details>`;
    card.querySelector('button').addEventListener('click', () => assignRoom(sensor.node));
    receiverCards.set(sensor.node, card);
    mountRoomAssignment(card, sensor);
    container.append(card);
  }

  if (!sensors.length && !container.firstElementChild) {
    container.innerHTML = '<div class="muted">Waiting for the first CSI packet…</div>';
  }
}

function mountRoomAssignment(card, sensor) {
  const editor = card.querySelector('[data-room-control]');
  editor.innerHTML = sensorRoomControl(sensor);
  const control = editor.firstElementChild;
  control.addEventListener(control.tagName === 'SELECT' ? 'change' : 'input', () => {
    roomDrafts[sensor.node] = control.value;
  });
}

function updateRoomAssignmentChoices() {
  for (const sensor of liveSensors) {
    const card = receiverCards.get(sensor.node);
    if (card) mountRoomAssignment(card, sensor);
  }
}

function updateReceiverTelemetry(sensors) {
  for (const sensor of sensors) {
    const card = receiverCards.get(sensor.node);
    card.querySelector('strong').textContent = sensor.room;
    const status = card.querySelector('.status');
    status.classList.toggle('offline', !sensor.online);
    status.textContent = sensor.online ? 'LIVE' : 'OFFLINE';
    const rate = sensor.packet_rate_hz === null ? '—' : `${sensor.packet_rate_hz} Hz`;
    const prediction = sensor.room_occupied_prediction;
    const estimate = prediction == null ? 'not available' : prediction === '1' ? 'occupied estimate' : 'empty estimate';
    const probability = sensor.prediction_probability == null ? '' : ` (${Math.round(sensor.prediction_probability * 100)}%)`;
    card.querySelector('p').innerHTML = `${receiverName(sensor.node, sensors)}<br>RSSI ${sensor.rssi} dBm · channel ${sensor.channel}<br>
      ${sensor.packets.toLocaleString()} packets · ${rate}<br>
      CSI amplitude ${sensor.energy ?? '—'} · variation ${sensor.variation ?? '—'}${prediction==null?'':`<br>${estimate}${probability}`}`;
  }
}
async function refresh(){try{const s=await(await fetch('/api/latest',{cache:'no-store'})).json();document.getElementById('connection').textContent=s.sensors.some(sensor=>sensor.online)?'Receiving telemetry':'Waiting for telemetry';document.getElementById('packetCount').textContent=s.packet_total.toLocaleString();document.getElementById('nodeCount').textContent=s.sensors.filter(sensor=>sensor.online).length;document.getElementById('label').textContent=s.label;document.getElementById('awayButton').textContent=`Away mode: ${s.away_mode?'on':'off'}`;setAutoAwayStatus({auto_away:s.auto_away,trusted_devices:s.trusted_devices});setAwayModeStatus(s);document.getElementById('modelStatus').textContent=s.models.length?`Loaded: ${s.models.join(', ')}. Estimates are experimental.`:'No room or people-count model is approved for live estimates.';const roomModel=s.system_predictions.room_occupancy;liveRoomPredictions=roomModel?.rooms||{};const roomActivity=s.system_predictions.experimental_room_activity;liveRoomActivity=roomActivity?.rooms||{};liveRoomActivityReceivedAt=roomActivity?performance.now():-Infinity;renderLiveRoomStatus(roomModel);const mv=s.system_predictions.moving,ct=s.system_predictions.occupant_count;document.getElementById('systemEstimates').textContent=(mv||ct)?`Movement: ${mv? (mv.prediction==='1'?'movement estimate':'mostly stationary estimate'):'—'} · Approximate count: ${ct? (ct.prediction==='3'?'3+':ct.prediction):'—'}`:'No validated occupancy estimate';const em=s.system_predictions.experimental_movement;document.getElementById('experimentalMovement').textContent=!em?'Waiting for synchronized receiver windows.':em.prediction===null?`Calibrating movement signal · ${em.window_count}/3 synchronized windows`:`${em.prediction==='1'?'Movement-like change':'Lower-variation signal'} · all-receiver RSSI variation ${em.value} (candidate threshold ${em.threshold.toFixed(3)}) · majority of the latest three windows, refreshed every 2 seconds.`;document.getElementById('alerts').innerHTML=s.alerts.length?s.alerts.map(a=>`<p>${esc(a.time)} · ${esc(a.room)}: ${esc(a.message)}${a.probability===null?'':` (${Math.round(a.probability*100)}% model score)`}</p>`).join(''):'No alerts.';announceNewAlerts(s.alerts);document.getElementById('trialSelection').textContent=chosenTrialLabel;labels.querySelectorAll('button').forEach(b=>b.classList.toggle('active',b.textContent===chosenTrialLabel));renderTrialState(s);const roomInput=document.getElementById('trialRoom');if(document.activeElement!==roomInput&&s.room!=='unassigned')roomInput.value=s.room;liveSensors=s.sensors;updateReceiverReadiness();drawFloorplan();mountReceiverCards(s.sensors);updateReceiverTelemetry(s.sensors);const liveNodeSelect=document.getElementById('liveNodeSelect');if(s.sensors.length&&!s.sensors.some(x=>x.node===selectedNode))selectedNode=s.sensors[0].node;if(liveNodeSelect){const signature=JSON.stringify(s.sensors.map(x=>[x.node,x.room]));if(liveNodeSelect.dataset.options!==signature){liveNodeSelect.replaceChildren(...s.sensors.map(x=>new Option(`${receiverName(x.node,s.sensors)} · ${x.room}`,x.node)));liveNodeSelect.dataset.options=signature;liveNodeSelect.value=selectedNode||'';selectedNode=liveNodeSelect.value;}}if(!document.getElementById('liveMapCard').hidden)draw(s.sensors.find(x=>x.node===selectedNode)||s.sensors[0]);drawLiveFloorplan();}catch(e){document.getElementById('connection').textContent='Dashboard connection error';}}
setInterval(updateReceiverReadiness,1000);
refreshPushButton();
historySelect.addEventListener('change',()=>selectHistoryRecording());
document.getElementById('refreshHistory').addEventListener('click',loadSessions);
historySlider.addEventListener('input',()=>{
  pausePlayback();
  clearTimeout(historySlider.seekTimer);
  if(!historyRecording)return;
  const {start,end}=historyRecording;
  const stamp=Math.min(end,start+Number(historySlider.value));
  document.getElementById('playbackTime').textContent=historyClock.format(new Date(stamp*1000));
  historySlider.seekTimer=setTimeout(drawPlayback,120);
});
historySlider.addEventListener('change',drawPlayback);
document.getElementById('liveNodeSelect').addEventListener('change',event=>{
  selectedNode=event.target.value;
  draw(liveSensors.find(sensor=>sensor.node===selectedNode)||liveSensors[0]);
});
window.addEventListener('hashchange',showDashboardPage);
window.addEventListener('resize',()=>{drawLiveFloorplan();drawPlayback();if(!document.getElementById('liveMapCard').hidden)draw(liveSensors.find(sensor=>sensor.node===selectedNode));});
showDashboardPage();
loadSavedFloorplan().then(()=>{if(!document.getElementById('historyCard').hidden)drawPlayback();});
loadAwaySettings();
refresh();
setInterval(refresh,1000);
</script></body></html>"""


def make_handler():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _json(self, value: dict, status: int = 200) -> None:
            body = json.dumps(value).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            if not ACCESS_PASSWORD:
                return True
            header = self.headers.get("Authorization", "")
            if not header.startswith("Basic "):
                self._send_auth_required()
                return False
            try:
                supplied = base64.b64decode(header[6:], validate=True)
            except (ValueError, binascii.Error):
                self._send_auth_required()
                return False
            expected = f"wisense:{ACCESS_PASSWORD}".encode("utf-8")
            if not hmac.compare_digest(supplied, expected):
                self._send_auth_required()
                return False
            return True

        def _send_auth_required(self) -> None:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="WiSense", charset="UTF-8"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            request = urlparse(self.path)
            # Installation assets are static. The dashboard and every API still require authentication.
            if request.path not in {"/sw.js", "/manifest.webmanifest", "/icon.svg"} and not self._authorized():
                return
            if request.path == "/api/latest":
                with lock:
                    self._json(dashboard_snapshot())
            elif request.path == "/api/sessions":
                self._json({"sessions": playback_session_list()})
            elif request.path == "/api/floorplan":
                self._json({"floorplan": floorplan})
            elif request.path == "/api/settings":
                with lock:
                    self._json({
                        "away_mode": away_mode,
                        "auto_away": auto_away_enabled,
                        "household_occupants": household_occupants,
                        "trusted_devices": trusted_device_ips,
                        "household_devices": household_devices,
                        "trusted_device_setup_ready": away_setup_ready(),
                        "presence": trusted_device_presence,
                        "presence_updated_epoch": trusted_device_presence_updated_epoch,
                        "grace_seconds": auto_away_grace_seconds,
                    })
            elif request.path == "/api/push/public-key":
                try:
                    public_key = get_push_public_key()
                except Exception as exc:
                    print(f"WiSense push setup unavailable ({type(exc).__name__}).")
                    public_key = ""
                self._json({"enabled": bool(public_key), "public_key": public_key,
                            "message": "Install tools/requirements.txt and restart WiSense to enable background push."
                            if not public_key else ""})
            elif request.path == "/manifest.webmanifest":
                body = PWA_MANIFEST.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif request.path == "/sw.js":
                body = SERVICE_WORKER_JS.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Service-Worker-Allowed", "/")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
            elif request.path == "/icon.svg":
                body = PWA_ICON_SVG.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(body)
            elif request.path == "/api/playback":
                params = parse_qs(request.query)
                session_name = params.get("session", [""])[0]
                try:
                    self._json(load_playback(session_name, params.get("at", [""])[0]))
                except ValueError as exc:
                    self._json({"error": str(exc)}, 400)
                except FileNotFoundError:
                    self._json({"error": "session not found"}, 404)
            elif request.path in {"/floorplan.png", "/floorplan.jpg"}:
                image_name = floorplan.get("image")
                if image_name != request.path.lstrip("/"):
                    self.send_error(404)
                    return
                content = (ROOT / "data" / image_name).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", floorplan.get("image_type", "application/octet-stream"))
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
            elif request.path == "/":
                body = HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)

        def do_POST(self):
            global active_label, label_changed, active_room, active_count, away_mode
            global auto_away_enabled, household_occupants, household_devices, trusted_device_ips, trusted_device_presence
            global trusted_device_presence_updated_epoch, auto_away_grace_seconds, last_trusted_seen_epoch
            global trusted_device_settings_revision
            global active_trial_id, active_trial_variant, active_trial_token, active_trial_timer, active_trial_ends_at
            global pending_trial, pending_trial_timer, pending_trial_starts_at
            if not self._authorized():
                return
            origin = self.headers.get("Origin")
            if ACCESS_PASSWORD and (not origin or urlparse(origin).netloc.lower() != self.headers.get("Host", "").lower()):
                self._json({"error": "cross-site requests are not allowed"}, 403)
                return
            if self.path.startswith("/api/push/") and origin:
                if urlparse(origin).netloc.lower() != self.headers.get("Host", "").lower():
                    self._json({"error": "cross-site requests are not allowed"}, 403)
                    return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._json({"error": "invalid request length"}, 400)
                return
            if length < 0:
                self._json({"error": "invalid request length"}, 400)
                return
            if length > 7 * 1024 * 1024:
                self._json({"error": "request is too large; floor-plan images must be 5 MB or smaller"}, 413)
                return
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                self._json({"error": "invalid JSON"}, 400)
                return
            if not isinstance(data, dict):
                self._json({"error": "expected a JSON object"}, 400)
                return
            path = urlparse(self.path).path
            if path in {"/api/push/subscribe", "/api/push/unsubscribe"}:
                if path.endswith("/subscribe"):
                    subscription = data.get("subscription")
                    if not valid_push_subscription(subscription):
                        self._json({"error": "The browser supplied an invalid push subscription."}, 400)
                        return
                    try:
                        if not get_push_public_key():
                            self._json({"error": "Install tools/requirements.txt and restart WiSense to enable background push."}, 503)
                            return
                    except Exception as exc:
                        print(f"WiSense push setup unavailable ({type(exc).__name__}).")
                        self._json({"error": "Background push could not be initialized on this Mac."}, 503)
                        return
                    with lock:
                        endpoint = subscription["endpoint"]
                        push_subscriptions[:] = [item for item in push_subscriptions
                                                 if item.get("endpoint") != endpoint]
                        if len(push_subscriptions) >= 10:
                            self._json({"error": "WiSense already has the maximum of 10 browser subscriptions."}, 409)
                            return
                        push_subscriptions.append(subscription)
                        save_push_subscriptions()
                    self._json({"saved": True})
                    return
                endpoint = data.get("endpoint")
                if not isinstance(endpoint, str) or len(endpoint) > 4096:
                    self._json({"error": "The browser supplied an invalid push endpoint."}, 400)
                    return
                with lock:
                    before = len(push_subscriptions)
                    push_subscriptions[:] = [item for item in push_subscriptions
                                             if item.get("endpoint") != endpoint]
                    removed = len(push_subscriptions) != before
                    if removed:
                        save_push_subscriptions()
                self._json({"removed": removed})
                return
            with lock:
                if path == "/api/trial":
                    action = str(data.get("action", "")).strip()
                    if action == "stop":
                        active_trial_token += 1
                        if active_trial_timer is not None:
                            active_trial_timer.cancel()
                        if pending_trial_timer is not None:
                            pending_trial_timer.cancel()
                        active_trial_timer = None
                        pending_trial_timer = None
                        pending_trial = None
                        pending_trial_starts_at = 0.0
                        active_trial_ends_at = 0.0
                        active_trial_id = ""
                        active_trial_variant = "baseline"
                        active_label = "unlabeled"
                        active_room = "unassigned"
                        active_count = None
                        label_changed = time.time()
                        self._json({"active": False, "label": active_label})
                        return
                    if action != "start":
                        self._json({"error": "choose start or stop for a trial"}, 400)
                        return
                    if pending_trial is not None or active_trial_timer is not None and active_label != "unlabeled":
                        self._json({"error": "a timed trial is already running; stop it before starting another"}, 409)
                        return
                    label = str(data.get("label", "")).strip()
                    variant = str(data.get("variant", "baseline")).strip()
                    room = str(data.get("room", "")).strip()[:40]
                    count = data.get("count")
                    try:
                        duration = int(data.get("duration_seconds", 30))
                        start_delay = int(data.get("start_delay_seconds", 0))
                    except (TypeError, ValueError):
                        self._json({"error": "trial duration and start delay must be whole numbers of seconds"}, 400)
                        return
                    expected_counts = {
                        "empty": 0,
                        "one_moving": 1,
                        "one_stationary": 1,
                        "two_people_moving": 2,
                        "two_people_stationary": 2,
                        "three_plus_moving": 3,
                        "three_plus_stationary": 3,
                    }
                    valid_labels = set(expected_counts)
                    if label not in valid_labels:
                        self._json({"error": "choose a supported trial condition"}, 400)
                        return
                    if variant not in {"baseline", "exterior_motion"}:
                        self._json({"error": "choose a supported trial variation"}, 400)
                        return
                    if not room or type(count) is not int or count not in {0, 1, 2, 3}:
                        self._json({"error": "enter the trial room and occupant count before starting"}, 400)
                        return
                    if count != expected_counts[label]:
                        self._json({"error": "occupant count must match the selected trial condition"}, 400)
                        return
                    if variant == "exterior_motion" and (label != "empty" or count != 0):
                        self._json({"error": "the exterior-motion challenge must be labeled as an empty indoor home with count 0"}, 400)
                        return
                    if duration < 15 or duration > 300:
                        self._json({"error": "trial duration must be between 15 and 300 seconds"}, 400)
                        return
                    if start_delay not in {0, 30, 60, 90, 120}:
                        self._json({"error": "trial start delay must be 0, 30, 60, 90, or 120 seconds"}, 400)
                        return
                    active_trial_token += 1
                    token = active_trial_token
                    if active_trial_timer is not None:
                        active_trial_timer.cancel()
                    trial_id = f"trial_{int(time.time() * 1000)}"
                    pending_trial = {"label": label, "room": room, "count": count,
                                     "variant": variant, "duration": duration, "trial_id": trial_id}
                    pending_trial_starts_at = time.time() + start_delay
                    pending_trial_timer = threading.Timer(start_delay, begin_pending_trial, args=(token,))
                    pending_trial_timer.daemon = True
                    pending_trial_timer.start()
                    self._json({"active": start_delay == 0, "pending": start_delay > 0,
                                "label": label, "trial_id": trial_id,
                                "variant": variant, "starts_at": pending_trial_starts_at,
                                "duration_seconds": duration})
                elif path == "/api/label":
                    label = str(data.get("label", "")).strip()
                    if label not in {"empty", "one_moving", "one_stationary", "two_people_moving", "two_people_stationary", "three_plus_moving", "three_plus_stationary", "unlabeled"}:
                        self._json({"error": "unsupported trial label"}, 400)
                        return
                    active_trial_token += 1
                    if pending_trial_timer is not None:
                        pending_trial_timer.cancel()
                    pending_trial_timer = None
                    pending_trial = None
                    pending_trial_starts_at = 0.0
                    if active_trial_timer is not None:
                        active_trial_timer.cancel()
                    active_trial_timer = None
                    active_trial_ends_at = 0.0
                    active_trial_id = ""
                    active_trial_variant = "baseline"
                    active_label = label
                    if label == "unlabeled":
                        active_room = "unassigned"
                        active_count = None
                    label_changed = time.time()
                    self._json({"label": active_label})
                elif path == "/api/context":
                    room = str(data.get("room", "unassigned")).strip()[:40] or "unassigned"
                    count = data.get("count")
                    if count is not None and count not in {0, 1, 2, 3}:
                        self._json({"error": "count must be 0, 1, 2, 3+, or blank"}, 400)
                        return
                    active_room = room
                    active_count = count
                    self._json({"room": active_room, "count": active_count})
                elif path == "/api/map":
                    node, room = str(data.get("node", "")).strip(), str(data.get("room", "")).strip()
                    if not node or len(room) > 40:
                        self._json({"error": "invalid sensor or room"}, 400)
                        return
                    room_map[node] = room
                    save_map()
                    self._json({"node": node, "room": room})
                elif path == "/api/away":
                    if not away_mode and not away_setup_ready():
                        self._json({"error": "Set the household size and add at least one Away check device per person before arming Away Mode."}, 400)
                        return
                    away_mode = not away_mode
                    save_settings()
                    self._json({"away_mode": away_mode,
                                "message": "Possible activity alerts are enabled when all registered household devices are unreachable." if away_mode else "Away Mode is off."})
                elif path == "/api/alerts/test":
                    message = "This is a test of WiSense notifications. It does not indicate detected activity."
                    alerts.appendleft({
                        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "room": "Test",
                        "node": "system",
                        "message": message,
                        "probability": None,
                    })
                    pushed = queue_push_notification(message, "wisense-test-alert")
                    self._json({"saved": True, "push_queued": pushed,
                                "message": "Test alert added locally and Web Push queued. Check the phone for WiSense push test." if pushed else "Test alert added locally. Enable background push on this device to receive it when the dashboard is closed."})
                elif path == "/api/settings":
                    raw_household_size = data.get("household_occupants", household_occupants)
                    try:
                        expected_occupants = int(raw_household_size or 0)
                    except (TypeError, ValueError):
                        self._json({"error": "Household size must be 1 or 2, or blank while setup is incomplete."}, 400)
                        return
                    if expected_occupants < 0 or expected_occupants > 2 or str(expected_occupants) != str(raw_household_size or 0).strip():
                        self._json({"error": "Household size must be 1 or 2, or blank while setup is incomplete."}, 400)
                        return
                    try:
                        if "household_devices" in data:
                            groups = parse_household_devices(data["household_devices"], expected_occupants)
                        else:
                            groups = legacy_household_devices(data.get("trusted_devices", []), expected_occupants)
                    except ValueError as exc:
                        self._json({"error": str(exc)}, 400)
                        return
                    try:
                        grace = int(data.get("grace_seconds", 120))
                    except (TypeError, ValueError):
                        self._json({"error": "The away grace period must be a whole number of seconds."}, 400)
                        return
                    if grace < 60 or grace > 900:
                        self._json({"error": "Choose an away grace period from 60 to 900 seconds."}, 400)
                        return
                    enabled = bool(data.get("auto_away", False))
                    if enabled and (not groups or not all(group["tracked"] for group in groups)):
                        self._json({"error": "Add at least one Away check device per person before enabling Auto-Away."}, 400)
                        return
                    household_occupants = expected_occupants
                    household_devices = groups
                    trusted_device_ips = [address for group in groups for address in group["tracked"]]
                    auto_away_enabled = enabled
                    auto_away_grace_seconds = grace
                    trusted_device_settings_revision += 1
                    if not away_setup_ready():
                        away_mode = False
                    trusted_device_presence = {}
                    trusted_device_presence_updated_epoch = 0.0
                    last_trusted_seen_epoch = time.time()
                    save_settings()
                    self._json({"away_mode": away_mode, "auto_away": auto_away_enabled,
                                "household_occupants": household_occupants,
                                "trusted_devices": trusted_device_ips,
                                "household_devices": household_devices,
                                "trusted_device_setup_ready": away_setup_ready(),
                                "grace_seconds": auto_away_grace_seconds})
                elif path == "/api/models":
                    self._json(reload_models())
                elif path == "/api/floorplan":
                    try:
                        saved = save_floorplan(str(data.get("image_data", "")),
                                               str(data.get("image_type", "")), data.get("rooms", []))
                        self._json({"floorplan": saved})
                    except ValueError as exc:
                        self._json({"error": str(exc)}, 400)
                else:
                    self.send_error(404)

    return Handler


def main() -> None:
    global packet_total, active_label, raw_file, capture_anchor_epoch
    global last_trusted_seen_epoch
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resume-capture", metavar="FILENAME",
                        help="Append to an existing capture for the same acquisition session.")
    options = parser.parse_args()
    if options.resume_capture:
        name = options.resume_capture
        if Path(name).name != name or not re.fullmatch(r"csi_\d{8}_\d{6}\.jsonl", name):
            parser.error("provide an existing CSI capture filename from data/raw")
        raw_file = RAW_DIR / name
        try:
            with raw_file.open("rb") as capture:
                first = json.loads(capture.readline())
                capture_anchor_epoch = float(first.get("capture_anchor", capture_timestamp(first)))
                capture.seek(-1, os.SEEK_END)
                if capture.read(1) != b"\n":
                    parser.error("the capture ends with an incomplete record")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            parser.error(f"cannot resume {name}: {exc}")
    else:
        raw_file = RAW_DIR / f"csi_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl"
    load_map()
    load_settings()
    load_floorplan()
    load_push_subscriptions()
    reload_models()
    if ACCESS_PASSWORD and len(ACCESS_PASSWORD) < 12:
        raise SystemExit("WISENSE_ACCESS_PASSWORD must be at least 12 characters when authentication is enabled.")
    last_trusted_seen_epoch = time.time()
    threading.Thread(target=trusted_device_monitor, daemon=True, name="trusted-device-monitor").start()
    threading.Thread(target=push_sender_worker, daemon=True, name="push-sender").start()
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    prune_signal_history(datetime.now())
    web = ThreadingHTTPServer((HTTP_HOST, HTTP_PORT), make_handler())
    threading.Thread(target=web.serve_forever, daemon=True).start()
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    udp.bind((UDP_HOST, UDP_PORT))
    print(f"WiSense collector listening on UDP {UDP_PORT}; dashboard http://{HTTP_HOST}:{HTTP_PORT}")
    print(f"Saving raw CSI only during labeled trials: {raw_file}")
    print("Allow Python through the macOS firewall if prompted. Press Ctrl+C to stop.")
    raw_log = None
    signal_samples: dict[str, list[int]] = defaultdict(list)
    signal_window = -1
    signal_path = None
    signal_day = None
    try:
        while True:
            payload, _ = udp.recvfrom(4096)
            received = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            try:
                sample = json.loads(payload)
                node = sample["node"]
                csi = sample["csi"]
                if not isinstance(node, str) or not node.strip():
                    continue
                node = node.lower()
                if not isinstance(csi, list) or len(csi) < 4 or any(
                    type(value) is not int or not -128 <= value <= 127 for value in csi
                ):
                    continue
                rssi = int(sample.get("rssi", 0))
                channel = int(sample.get("channel", 0))
                sample.update(node=node, rssi=rssi, channel=channel)
                energy = energy_from_csi(csi, bool(sample.get("first_word_invalid", False)))
                if energy is None:
                    continue
            except (ValueError, KeyError, TypeError, OverflowError):
                continue
            packet_epoch = datetime.fromisoformat(received).timestamp()
            with lock:
                if capture_anchor_epoch is None:
                    capture_anchor_epoch = packet_epoch
                packet_total += 1
                history[node].append((packet_epoch, energy))
                latest[node] = {
                    "received": received,
                    "received_epoch": packet_epoch,
                    "rssi": rssi,
                    "channel": channel,
                    "energy": energy,
                    "packets": latest.get(node, {}).get("packets", 0) + 1,
                    "room_occupied_prediction": latest.get(node, {}).get("room_occupied_prediction"),
                    "prediction_probability": latest.get(node, {}).get("prediction_probability"),
                }
                update_model_estimate(node, sample, packet_epoch)
                if active_label != "unlabeled":
                    if raw_log is None:
                        RAW_DIR.mkdir(parents=True, exist_ok=True)
                        raw_log = raw_file.open("a" if options.resume_capture else "x", encoding="utf-8")
                    row = {"node": node, "rssi": rssi, "channel": channel, "csi": csi,
                           "first_word_invalid": bool(sample.get("first_word_invalid")),
                           "received": received, "capture_anchor": capture_anchor_epoch,
                           "label": active_label, "trial_id": active_trial_id,
                           "trial_variant": active_trial_variant, "room": active_room,
                           "occupant_count": active_count}
                    raw_log.write(json.dumps(row, separators=(",", ":")) + "\n")
                    raw_log.flush()
            window = int(packet_epoch // FEATURE_WINDOW_SECONDS) * int(FEATURE_WINDOW_SECONDS)
            if window > signal_window:
                if signal_path is not None:
                    append_signal_window(signal_path, signal_window, signal_samples)
                day = datetime.fromtimestamp(window)
                signal_path = HISTORY_DIR / f"signals_{day:%Y%m%d}.jsonl"
                if signal_day != day.date():
                    prune_signal_history(day)
                    signal_day = day.date()
                signal_window = window
                signal_samples.clear()
            if window == signal_window:
                signal_samples[node].append(rssi)
            if packet_total == 1 or packet_total % 200 == 0:
                print(f"{packet_total} packets · {len(latest)} node(s) · latest {node} RSSI {sample.get('rssi')} dBm")
    except KeyboardInterrupt:
        print("\nCollector stopped.")
    finally:
        if raw_log is not None:
            raw_log.close()
        udp.close()
        web.shutdown()


if __name__ == "__main__":
    main()
