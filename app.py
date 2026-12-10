import os
import time
import socket
import ssl
import signal
import shutil
import threading
import ipaddress
import requests
import logging
import json
import subprocess
import re
import urllib.parse
import hashlib
import csv
import io
from datetime import datetime, timedelta
from functools import wraps
from flask import Flask, render_template, jsonify, request, redirect, url_for, session, Response, abort
from cryptography.fernet import Fernet
from werkzeug.security import generate_password_hash, check_password_hash
import paho.mqtt.publish as mqtt_publish

app = Flask(__name__)
APP_VERSION = os.environ.get("APP_VERSION", "dev")

app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=3650) 
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(message)s')

log = logging.getLogger('werkzeug')
log.setLevel(logging.ERROR)

CONFIG_FILE = "data/config.json"
HISTORY_FILE = "data/history.json"
HISTORY_BACKUP_FILE = "data/history_backup.json"
HISTORY_CATEGORIES = {
    "grid": "Grid",
    "ups": "UPS",
    "watchdog": "Network",
    "snmp": "Hardware",
    "mqtt_errors": "MQTT errors",
    "tailscale_errors": "Tailscale errors",
}
HISTORY_TIMESTAMP_FORMAT = "%Y-%m-%d %I:%M:%S %p"
KEY_DIR = "/app/auth_key"
KEY_FILE = os.path.join(KEY_DIR, "secret.key")
MQTT_PUBLISH_LOCK = threading.Lock()
MQTT_DISCOVERY_STATE = {"signature": None, "published_at": 0}
FAST_REFRESH_SECONDS = 30
IDLE_REFRESH_SECONDS = 300
MQTT_STARTUP_SUPPRESS_SECONDS = 120

# --- Docker Hub Update Check (with caching) ---
_update_cache = {"latest": None, "checked": 0, "error": None}
_update_cache_lock = threading.Lock()

# --- Tailscale Update Check (with caching) ---
_ts_update_cache = {
    "installed": None,
    "latest_upstream": None,
    "available": None,
    "update_available": False,
    "apk_update_available": False,
    "alerted_apk_version": None,
    "checked": 0,
    "error": None,
}
_ts_update_cache_lock = threading.Lock()
_ts_update_refresh_in_progress = False
TS_UPDATE_CACHE_TTL = 3600  # seconds (1 hour) fallback if not configured
TAILSCALE_RELEASES_URL = "https://api.github.com/repos/tailscale/tailscale/releases/latest"
TAILSCALED_STATE_ARG = "--state=/app/data/tailscaled.state"
DOCKERHUB_REPO = "nighthawkatl/outage-tracker"
DOCKERHUB_TAGS_URL = f"https://hub.docker.com/v2/repositories/{DOCKERHUB_REPO}/tags?page_size=50&page=1&ordering=last_updated"
_CACHE_TTL = 3600  # seconds (1 hour)


def parse_semver_tag(tag):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(tag).strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def newest_versioned_tag(tag_names):
    candidates = []
    for name in tag_names:
        parsed = parse_semver_tag(name)
        if parsed is not None:
            candidates.append((parsed, name))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def update_available(current_tag, latest_tag):
    current_semver = parse_semver_tag(current_tag)
    latest_semver = parse_semver_tag(latest_tag)

    if current_semver is not None and latest_semver is not None:
        return latest_semver > current_semver

    return bool(latest_tag) and str(latest_tag).strip() != str(current_tag).strip()


def needs_fast_refresh():
    if state.get("is_outage") and state.get("outage_start_time"):
        return True

    for watchdog_state in state["watchdogs"].values():
        if not watchdog_state.get("online", True) and watchdog_state.get("down_time"):
            return True

    if state.get("nut_enabled"):
        for ups in state.get("ups_data", {}).values():
            if ups.get("online", True) and "OB" in ups.get("status", ""):
                return True

    ha_mains = state.get("ha_mains", {})
    if ha_mains.get("configured") and not ha_mains.get("online", True):
        return True

    last_check = state.get("last_check") or ""
    return "Discover" in last_check or "Heal" in last_check


def refresh_interval_seconds():
    return FAST_REFRESH_SECONDS if needs_fast_refresh() else IDLE_REFRESH_SECONDS


def mqtt_startup_suppression_active():
    started_at = state.get("process_started_at", time.time())
    return (time.time() - started_at) < MQTT_STARTUP_SUPPRESS_SECONDS


def mqtt_connectivity_state_verified():
    if not mqtt_startup_suppression_active():
        return True

    for w_id in ["1", "2"]:
        suffix = "" if w_id == "1" else "_2"
        if app_config.get(f"watchdog_ip{suffix}"):
            wd_state = state["watchdogs"][w_id]
            if wd_state.get("last_check") and wd_state.get("online") is False and not wd_state.get("ever_online"):
                return False

    for s_id in ["1", "2"]:
        suffix = "" if s_id == "1" else "_2"
        if app_config.get(f"snmp_ip{suffix}"):
            snmp_state = state["snmp"][s_id]
            if snmp_state.get("last_check") and snmp_state.get("online") is False and not snmp_state.get("ever_online"):
                return False

    return True


def mqtt_initial_state_ready():
    if not mqtt_startup_suppression_active():
        return True

    has_grid = bool(app_config.get("zip_code") and (app_config.get("kubra_url") or app_config.get("map_url")))
    if has_grid and not (state.get("last_check") or state.get("error_msg") or state.get("discovery_failed")):
        return False

    if state.get("nut_enabled") and not state.get("nut_last_check"):
        return False

    if (app_config.get("watchdog_ip") or app_config.get("watchdog_ip_2")) and not state.get("watchdog_last_check"):
        return False

    for s_id in ["1", "2"]:
        suffix = "" if s_id == "1" else "_2"
        if app_config.get(f"snmp_ip{suffix}") and not state["snmp"][s_id].get("last_check"):
            return False

    if not mqtt_connectivity_state_verified():
        return False

    return True

def get_latest_dockerhub_tag():
    now = time.time()
    with _update_cache_lock:
        if _update_cache["checked"] and now - _update_cache["checked"] < _CACHE_TTL:
            return _update_cache["latest"], _update_cache["error"]
        try:
            resp = requests.get(DOCKERHUB_TAGS_URL, timeout=5)
            resp.raise_for_status()
            data = resp.json()
            results = data.get("results", [])
            if results:
                tag_names = [r.get("name", "") for r in results if r.get("name")]
                tag = newest_versioned_tag(tag_names)
                if tag:
                    _update_cache["latest"] = tag
                    _update_cache["error"] = None
                else:
                    tag = None
                    _update_cache["latest"] = None
                    _update_cache["error"] = "No semantic version tags found"
            else:
                tag = None
                _update_cache["latest"] = None
                _update_cache["error"] = "No tags found"
        except Exception as e:
            tag = None
            _update_cache["latest"] = None
            _update_cache["error"] = str(e)
        _update_cache["checked"] = now
        return _update_cache["latest"], _update_cache["error"]


def get_tailscale_installed_version():
    try:
        res = subprocess.run(["tailscale", "version"], capture_output=True, text=True, timeout=10)
        if res.returncode == 0:
            first_line = res.stdout.strip().splitlines()[0].strip() if res.stdout.strip() else ""
            return first_line.split()[0] if first_line else None
    except Exception:
        pass
    return None


def get_tailscale_latest_upstream_version():
    try:
        resp = requests.get(TAILSCALE_RELEASES_URL, headers={"Accept": "application/vnd.github+json"}, timeout=10)
        resp.raise_for_status()
        tag = str(resp.json().get("tag_name", "")).strip()
        return tag.lstrip("v") or None
    except Exception:
        return None


def _refresh_tailscale_update_cache():
    global _ts_update_refresh_in_progress
    installed = get_tailscale_installed_version()
    latest_upstream = get_tailscale_latest_upstream_version()
    apk_available = None
    error = None
    try:
        subprocess.run(["apk", "update"], capture_output=True, text=True, timeout=10)
        res = subprocess.run(["apk", "list", "--upgradable"], capture_output=True, text=True, timeout=10)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                if line.startswith("tailscale-"):
                    match = re.match(r"tailscale-([\d.]+)-r\d+", line)
                    if match:
                        apk_available = match.group(1)
                    break
        else:
            error = res.stderr.strip() or "apk list failed"
    except Exception as exc:
        error = str(exc)

    if error:
        log_service_error("tailscale", error)

    is_update_available = bool(latest_upstream) and update_available(installed, latest_upstream)
    apk_update_available = bool(apk_available) and update_available(installed, apk_available)

    with _ts_update_cache_lock:
        previously_alerted = _ts_update_cache.get("alerted_apk_version")
        alerted_apk_version = previously_alerted if apk_update_available else None
        _ts_update_cache.update({
            "installed": installed,
            "latest_upstream": latest_upstream,
            "available": apk_available,
            "update_available": is_update_available,
            "apk_update_available": apk_update_available,
            "alerted_apk_version": alerted_apk_version,
            "checked": time.time(),
            "error": error,
        })
        _ts_update_refresh_in_progress = False

    if apk_update_available and apk_available != previously_alerted:
        sent = send_pushover(
            "🔐 Tailscale Update Available",
            f"An Alpine package update is available for Tailscale. Installed: {installed}. Alpine: {apk_available}. Latest upstream: {latest_upstream or 'unknown'}.",
            priority=0,
        )
        with _ts_update_cache_lock:
            if sent:
                _ts_update_cache["alerted_apk_version"] = apk_available


def get_tailscale_update_info(force=False):
    global _ts_update_refresh_in_progress

    if force:
        _refresh_tailscale_update_cache()
        with _ts_update_cache_lock:
            return dict(_ts_update_cache)

    interval_hours = app_config.get("ts_update_check_interval_hours", 24)
    if not interval_hours or int(interval_hours) <= 0:
        # Automatic checks disabled; only the manual "Check Now" (force=True) path runs.
        with _ts_update_cache_lock:
            return dict(_ts_update_cache)

    ttl_seconds = max(int(interval_hours) * 3600, 3600)

    now = time.time()
    with _ts_update_cache_lock:
        is_stale = not _ts_update_cache["checked"] or (now - _ts_update_cache["checked"] >= ttl_seconds)
        should_start_refresh = is_stale and not _ts_update_refresh_in_progress
        if should_start_refresh:
            _ts_update_refresh_in_progress = True
        snapshot = dict(_ts_update_cache)

    # Never block the page render on apk/network calls; refresh in the background instead.
    if should_start_refresh:
        threading.Thread(target=_refresh_tailscale_update_cache, daemon=True).start()

    return snapshot


def tailscale_update_monitor_loop():
    time.sleep(10)
    while True:
        try:
            interval_hours = app_config.get("ts_update_check_interval_hours", 24)
            if interval_hours and int(interval_hours) > 0:
                _refresh_tailscale_update_cache()
        except Exception as e:
            logging.error(f"Tailscale background update monitor error: {e}")

        # Sleep up to the configured interval, checking hourly in case interval setting changed
        interval_hours = app_config.get("ts_update_check_interval_hours", 24)
        total_seconds = max(int(interval_hours) * 3600, 3600) if interval_hours and int(interval_hours) > 0 else 3600
        for _ in range(total_seconds // 60):
            time.sleep(60)
            cur_interval = app_config.get("ts_update_check_interval_hours", 24)
            if cur_interval != interval_hours:
                break


def find_tailscaled_pid():
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/comm", "r") as f:
                    if f.read().strip() == "tailscaled":
                        return int(entry)
            except Exception:
                continue
    except Exception:
        pass
    return None


def restart_tailscaled():
    pid = find_tailscaled_pid()
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
        for _ in range(20):
            if find_tailscaled_pid() is None:
                break
            time.sleep(0.5)

    subprocess.Popen(["tailscaled", TAILSCALED_STATE_ARG], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(3)

os.makedirs("static", exist_ok=True)
os.makedirs("data", exist_ok=True)
os.makedirs(KEY_DIR, exist_ok=True)

if not os.path.exists(KEY_FILE):
    with open(KEY_FILE, 'wb') as kf: kf.write(Fernet.generate_key())

with open(KEY_FILE, 'rb') as kf:
    key_bytes = kf.read()
    cipher_suite = Fernet(key_bytes)

app.secret_key = key_bytes

def load_config():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, 'r') as f:
            cfg = json.load(f)
            cfg.setdefault("map_url", "")
            cfg.setdefault("report_url", "")
            cfg.setdefault("mapbox_token", "")
            cfg.setdefault("latitude", "")
            cfg.setdefault("longitude", "")
            cfg.setdefault("ts_authkey", "")
            cfg.setdefault("ts_accept_routes", False)
            cfg.setdefault("ts_update_check_interval_hours", 24)
            cfg.setdefault("session_timeout", 24)
            cfg.setdefault("timezone", "America/New_York")
            cfg.setdefault("ui_layout", "2x2")
            cfg.setdefault("ui_text_size", "15px")
            cfg.setdefault("watchdog_ip", "")
            cfg.setdefault("watchdog_port", 80)
            cfg.setdefault("watchdog_threshold", 5)
            cfg.setdefault("watchdog_ip_2", "")
            cfg.setdefault("watchdog_port_2", 80)
            cfg.setdefault("watchdog_threshold_2", 5)
            cfg.setdefault("home_public_ip", "")
            cfg.setdefault("cloudflare_radar_token", "")
            cfg.setdefault("watchdog_isp_override", "")
            cfg.setdefault("watchdog_isp_override_2", "")
            cfg.setdefault("nut_host_2", "")
            cfg.setdefault("nut_port_2", 3493)
            cfg.setdefault("nut_ups_names_2", "auto")
            cfg.setdefault("ups_min_runtime_2", 10)
            cfg.setdefault("snmp_ip", "")
            cfg.setdefault("snmp_name", "")
            cfg.setdefault("snmp_version", "2c")
            cfg.setdefault("snmp_port", 161)
            cfg.setdefault("snmp_oid", "1.3.6.1.2.1.1.3.0")
            cfg.setdefault("snmp_community", "public")
            cfg.setdefault("snmp_v3_username", "")
            cfg.setdefault("snmp_v3_auth_protocol", "SHA")
            cfg.setdefault("snmp_v3_auth_password", "")
            cfg.setdefault("snmp_v3_priv_protocol", "AES")
            cfg.setdefault("snmp_v3_priv_password", "")
            cfg.setdefault("snmp_ip_2", "")
            cfg.setdefault("snmp_name_2", "")
            cfg.setdefault("snmp_version_2", "2c")
            cfg.setdefault("snmp_port_2", 161)
            cfg.setdefault("snmp_oid_2", "1.3.6.1.2.1.1.3.0")
            cfg.setdefault("snmp_community_2", "public")
            cfg.setdefault("snmp_v3_username_2", "")
            cfg.setdefault("snmp_v3_auth_protocol_2", "SHA")
            cfg.setdefault("snmp_v3_auth_password_2", "")
            cfg.setdefault("snmp_v3_priv_protocol_2", "AES")
            cfg.setdefault("snmp_v3_priv_password_2", "")
            cfg.setdefault("mqtt_host", "")
            cfg.setdefault("mqtt_port", 1883)
            cfg.setdefault("mqtt_username", "")
            cfg.setdefault("mqtt_password", "")
            cfg.setdefault("mqtt_topic_prefix", "outage_tracker")
            cfg.setdefault("mqtt_discovery_prefix", "homeassistant")
            cfg.setdefault("ha_url", "")
            cfg.setdefault("ha_token", "")
            cfg.setdefault("ha_mains_entity", "")
            cfg.setdefault("ha_mains_voltage", 120)
            cfg.setdefault("ha_mains_threshold_w", 10)
            
            if "admin_username" not in cfg:
                cfg["admin_username"] = "admin"
            if not cfg.get("admin_password"):
                cfg["admin_password"] = generate_password_hash("admin")
            return cfg
    
    config = {
        "admin_username": "admin", "admin_password": generate_password_hash("admin"),
        "session_timeout": 24, "timezone": "America/New_York",
        "ui_layout": "2x2", "ui_text_size": "15px",
        "company_name": "", "zip_code": "", "threshold_mins": 45,
        "kubra_url": "", "map_url": "", "report_url": "",
        "nut_host": "", "nut_port": 3493, "nut_ups_names": "auto", "ups_min_runtime": 10,
        "nut_host_2": "", "nut_port_2": 3493, "nut_ups_names_2": "auto", "ups_min_runtime_2": 10,
        "snmp_ip": "", "snmp_name": "", "snmp_version": "2c", "snmp_port": 161,
        "snmp_oid": "1.3.6.1.2.1.1.3.0", "snmp_community": "public",
        "snmp_v3_username": "", "snmp_v3_auth_protocol": "SHA", "snmp_v3_auth_password": "",
        "snmp_v3_priv_protocol": "AES", "snmp_v3_priv_password": "",
        "snmp_ip_2": "", "snmp_name_2": "", "snmp_version_2": "2c", "snmp_port_2": 161,
        "snmp_oid_2": "1.3.6.1.2.1.1.3.0", "snmp_community_2": "public",
        "snmp_v3_username_2": "", "snmp_v3_auth_protocol_2": "SHA", "snmp_v3_auth_password_2": "",
        "snmp_v3_priv_protocol_2": "AES", "snmp_v3_priv_password_2": "",
        "pushover_user": "", "pushover_token": "",
        "mapbox_token": "", "latitude": "", "longitude": "", "ts_authkey": "",
        "ts_accept_routes": False,
        "ts_update_check_interval_hours": 24,
        "watchdog_ip": "", "watchdog_port": 80, "watchdog_threshold": 5,
        "watchdog_ip_2": "", "watchdog_port_2": 80, "watchdog_threshold_2": 5,
        "home_public_ip": "", "cloudflare_radar_token": "",
        "watchdog_isp_override": "", "watchdog_isp_override_2": "",
        "mqtt_host": "", "mqtt_port": 1883, "mqtt_username": "", "mqtt_password": "",
        "mqtt_topic_prefix": "outage_tracker", "mqtt_discovery_prefix": "homeassistant",
        "ha_url": "", "ha_token": "", "ha_mains_entity": "",
        "ha_mains_voltage": 120, "ha_mains_threshold_w": 10
    }
    save_config(config)
    return config

def save_config(config):
    with open(CONFIG_FILE, 'w') as f: json.dump(config, f, indent=4)

def load_history():
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, 'r') as f:
            data = json.load(f)
            if "watchdog" not in data: data["watchdog"] = []
            if "snmp" not in data: data["snmp"] = []
            if "mqtt_errors" not in data: data["mqtt_errors"] = []
            if "tailscale_errors" not in data: data["tailscale_errors"] = []
            return data
    return {"grid": [], "ups": [], "watchdog": [], "snmp": [], "mqtt_errors": [], "tailscale_errors": []}

def save_history(history):
    history["grid"] = history.get("grid", [])[-50:]
    history["ups"] = history.get("ups", [])[-50:]
    history["watchdog"] = history.get("watchdog", [])[-50:]
    history["snmp"] = history.get("snmp", [])[-50:]
    history["mqtt_errors"] = history.get("mqtt_errors", [])[-20:]
    history["tailscale_errors"] = history.get("tailscale_errors", [])[-20:]
    with open(HISTORY_FILE, 'w') as f: json.dump(history, f, indent=4)

def log_service_error(service, error_msg):
    hist = load_history()
    key = f"{service}_errors"
    if key not in hist:
        hist[key] = []
    now_dt = datetime.now()
    now_str = now_dt.strftime(HISTORY_TIMESTAMP_FORMAT)
    if hist[key]:
        last_entry = hist[key][-1]
        if last_entry.get("error") == str(error_msg):
            last_time = parse_history_timestamp(last_entry.get("time", ""))
            if last_time and (now_dt - last_time).total_seconds() < 300:
                return
    hist[key].append({"time": now_str, "error": str(error_msg)})
    save_history(hist)

def backup_history():
    if os.path.exists(HISTORY_FILE):
        shutil.copyfile(HISTORY_FILE, HISTORY_BACKUP_FILE)

def parse_history_timestamp(value):
    for timestamp_format in (HISTORY_TIMESTAMP_FORMAT, "%Y-%m-%d %I:%M %p"):
        try:
            return datetime.strptime(value, timestamp_format)
        except (ValueError, TypeError):
            continue
    return None

def history_timestamp(entry):
    return parse_history_timestamp(entry.get("start") or entry.get("time", ""))

def format_history_value(key, value):
    if key in ("time", "start", "end"):
        timestamp = parse_history_timestamp(value)
        if timestamp:
            return timestamp.strftime(HISTORY_TIMESTAMP_FORMAT)
    return value

def filter_history_entries(entries, mode, cutoff_date, keep_count):
    if mode == "all":
        return []
    if mode == "count":
        if not keep_count or keep_count <= 0:
            return []
        return entries[-keep_count:]
    if mode == "date":
        if not cutoff_date:
            return entries
        kept = []
        for entry in entries:
            ts = history_timestamp(entry)
            if ts is None or ts >= cutoff_date:
                kept.append(entry)
        return kept
    return entries

def history_records(history):
    records = []
    for category, label in HISTORY_CATEGORIES.items():
        for entry in history.get(category, []):
            timestamp = history_timestamp(entry)
            if category == "grid":
                title = entry.get("status") or entry.get("company") or "Grid outage"
            elif category == "ups":
                title = entry.get("ups_name") or "UPS battery event"
            elif category == "watchdog":
                title = entry.get("target") or "Network downtime"
            elif category == "snmp":
                title = entry.get("name") or "Hardware reboot"
            else:
                title = entry.get("error") or label
            records.append({
                "category": category, "label": label, "title": title,
                "timestamp": format_history_value("time", entry.get("start") or entry.get("time", "")),
                "sort_time": timestamp.isoformat() if timestamp else "",
                "entry": entry,
            })
    return sorted(records, key=lambda record: record["sort_time"], reverse=True)

def history_filters():
    category = request.args.get("category", "all")
    if category != "all" and category not in HISTORY_CATEGORIES:
        abort(400, "Invalid history category")
    filters = {
        "category": category,
        "search": request.args.get("search", "").strip(),
        "from_date": request.args.get("from_date", ""),
        "to_date": request.args.get("to_date", ""),
    }
    for key in ("from_date", "to_date"):
        if filters[key]:
            try:
                datetime.strptime(filters[key], "%Y-%m-%d")
            except ValueError:
                abort(400, "Invalid history date")
    if filters["from_date"] and filters["to_date"] and filters["from_date"] > filters["to_date"]:
        abort(400, "Start date must not be after end date")
    return filters

def filtered_history_records(records, filters):
    result = []
    search = filters["search"].casefold()
    for record in records:
        if filters["category"] != "all" and record["category"] != filters["category"]:
            continue
        if search and search not in json.dumps(record["entry"], ensure_ascii=False).casefold() and search not in record["label"].casefold():
            continue
        date = record["sort_time"][:10]
        if (filters["from_date"] or filters["to_date"]) and not date:
            continue
        if filters["from_date"] and date < filters["from_date"]:
            continue
        if filters["to_date"] and date > filters["to_date"]:
            continue
        result.append(record)
    return result

app_config = load_config()

try:
    subprocess.run(
        ["tailscale", "set", f"--accept-routes={'true' if app_config.get('ts_accept_routes') else 'false'}"],
        check=False,
    )
except Exception:
    pass

os.environ['TZ'] = app_config.get("timezone", "America/New_York")
time.tzset()

state = {
    "process_started_at": time.time(),
    "is_outage": False, "customers_affected": 0, "outage_start_time": None, "outage_max_affected": 0,
    "alert_sent": False, "last_check": None, "error_msg": None, "etr": "Unavailable",
    "discovery_failed": False,
    "nut_enabled": bool(app_config.get("nut_host") or app_config.get("nut_host_2")), 
    "ups_data": {}, "nut_last_check": None, "nut_error": None, "mqtt_error": None,
    "mqtt_last_published": None,
    "watchdogs": {
        "1": {"online": True, "down_time": None, "alert_sent": False, "ever_online": False, "last_check": None, "isp_info": None, "radar_status": None},
        "2": {"online": True, "down_time": None, "alert_sent": False, "ever_online": False, "last_check": None, "isp_info": None, "radar_status": None}
    },
    "watchdog_last_check": None,
    "snmp": {
        "1": {"online": False, "uptime_s": None, "last_check": None, "ever_online": False},
        "2": {"online": False, "uptime_s": None, "last_check": None, "ever_online": False}
    },
    "ha_mains": {
        "configured": False,
        "online": False,
        "watts": None,
        "amps": None,
        "voltage": 120,
        "unit": "W",
        "last_check": None,
        "error": None,
        "alert_sent": False,
        "down_time": None,
        "low_since": None
    }
}

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('logged_in'): return redirect(url_for('login_page'))
        timeout_hours = int(app_config.get("session_timeout", 24))
        if timeout_hours > 0:
            login_time = session.get('login_time', 0)
            if time.time() - login_time > (timeout_hours * 3600):
                session.pop('logged_in', None)
                session.pop('login_time', None)
                return redirect(url_for('login_page', timeout=1))
        return f(*args, **kwargs)
    return decorated_function

def format_uptime(seconds):
    if seconds is None: return "Unknown"
    days = int(seconds // 86400)
    hours = int((seconds % 86400) // 3600)
    mins = int((seconds % 3600) // 60)
    if days > 0: return f"{days}d {hours}h {mins}m"
    if hours > 0: return f"{hours}h {mins}m"
    return f"{mins} mins"

def sanitize_topic_part(value):
    slug = re.sub(r'[^a-z0-9_]+', '_', str(value).strip().lower())
    return slug.strip('_') or "unknown"

def decrypt_if_possible(value):
    if not value:
        return ""
    try:
        return cipher_suite.decrypt(value.encode('utf-8')).decode('utf-8')
    except Exception:
        return value


def is_password_hash(value):
    if not value:
        return False
    text = str(value)
    return text.startswith(("pbkdf2:", "scrypt:", "argon2:"))


def verify_admin_password(stored_value, provided_password):
    if not stored_value:
        return False

    if is_password_hash(stored_value):
        try:
            return check_password_hash(stored_value, provided_password)
        except Exception:
            return False

    try:
        decrypted = cipher_suite.decrypt(str(stored_value).encode('utf-8')).decode('utf-8')
        return provided_password == decrypted
    except Exception:
        # Backward compatibility for legacy plaintext reset values.
        return provided_password == str(stored_value)

def mqtt_enabled():
    return bool(app_config.get("mqtt_host", "").strip())

def mqtt_device_info():
    return {
        "identifiers": ["outage_tracker"],
        "name": "Outage Tracker",
        "manufacturer": "NightHawk-ATL",
        "model": "Outage Tracker",
        "sw_version": APP_VERSION,
    }

def mqtt_auth_config():
    username = app_config.get("mqtt_username", "").strip()
    password = decrypt_if_possible(app_config.get("mqtt_password", ""))
    if username:
        return {"username": username, "password": password}
    return None

def build_dashboard_snapshot():
    now = datetime.now()
    watchdogs = {}
    watchdog_initialized = bool(state.get("watchdog_last_check"))
    for w_id in ["1", "2"]:
        wd_state = state["watchdogs"][w_id]
        duration = 0
        if not wd_state.get("online", True) and wd_state.get("down_time"):
            duration = int((now - wd_state["down_time"]).total_seconds() / 60)
        watchdogs[w_id] = {
            "online": wd_state.get("online", True) if watchdog_initialized else None,
            "alert_sent": wd_state.get("alert_sent", False),
            "down_minutes": duration,
            "target": app_config.get("watchdog_ip" if w_id == "1" else "watchdog_ip_2", ""),
            "port": app_config.get("watchdog_port" if w_id == "1" else "watchdog_port_2", 80),
            "isp_info": wd_state.get("isp_info"),
            "radar_status": wd_state.get("radar_status"),
        }

    ha_mains_snap = {
        "configured": bool(state.get("ha_mains", {}).get("configured")),
        "online": state.get("ha_mains", {}).get("online"),
        "watts": state.get("ha_mains", {}).get("watts"),
        "amps": state.get("ha_mains", {}).get("amps"),
        "voltage": state.get("ha_mains", {}).get("voltage"),
        "unit": state.get("ha_mains", {}).get("unit", "W"),
        "last_check": state.get("ha_mains", {}).get("last_check"),
        "error": state.get("ha_mains", {}).get("error"),
    }

    snmp_devices = {}
    for s_id in ["1", "2"]:
        snmp_state = state["snmp"][s_id]
        suffix = "" if s_id == "1" else "_2"
        snmp_devices[s_id] = {
            "online": snmp_state.get("online", False) if snmp_state.get("last_check") else None,
            "uptime_seconds": snmp_state.get("uptime_s"),
            "uptime_human": format_uptime(snmp_state.get("uptime_s")),
            "last_check": snmp_state.get("last_check"),
            "name": app_config.get(f"snmp_name{suffix}") or f"Hardware {s_id}",
            "ip": app_config.get(f"snmp_ip{suffix}", ""),
        }

    ups = {}
    ups_on_battery = 0
    for ups_name, ups_state in state["ups_data"].items():
        status = ups_state.get("status", "UNKNOWN")
        is_online = ups_state.get("online", True)
        if is_online and "OB" in status:
            ups_on_battery += 1
        ups[ups_name] = {
            "name": ups_state.get("name", ups_name),
            "status": status if is_online else "STALE",
            "last_status": status,
            "online": is_online,
            "stale": not is_online,
            "source": ups_state.get("source"),
            "last_check": ups_state.get("last_check"),
            "charge": ups_state.get("charge"),
            "runtime_mins": ups_state.get("runtime_mins"),
            "alert_sent": ups_state.get("alert_sent", False),
            "on_battery": is_online and "OB" in status,
        }

    overall_status = "ok"
    ha_mains_state = state.get("ha_mains", {})
    ha_mains_outage = (
        ha_mains_state.get("configured")
        and not ha_mains_state.get("error")
        and ha_mains_state.get("watts") is not None
        and ha_mains_state.get("online") is False
    )
    if state.get("error_msg"):
        overall_status = "error"
    elif state.get("is_outage") or ups_on_battery > 0 or ha_mains_outage:
        overall_status = "alert"
    elif (
        state.get("nut_error")
        or any(not ups_state.get("online", True) for ups_state in state.get("ups_data", {}).values())
        or any(item["online"] is False for item in watchdogs.values() if item["target"])
        or any(item["online"] is False for item in snmp_devices.values() if item["ip"])
    ):
        overall_status = "warning"

    return {
        "system": {
            "app_version": APP_VERSION,
            "timezone": app_config.get("timezone", "America/New_York"),
            "tailscale_status": get_ts_status(),
            "overall_status": overall_status,
            "published_at": now.isoformat(),
        },
        "grid": {
            "company": app_config.get("company_name", "Utility"),
            "zip_code": app_config.get("zip_code", ""),
            "is_outage": state.get("is_outage", False),
            "customers_affected": state.get("customers_affected", 0),
            "etr": state.get("etr", "Unavailable"),
            "last_check": state.get("last_check"),
            "error": state.get("error_msg"),
        },
        "nut": {
            "enabled": state.get("nut_enabled", False),
            "last_check": state.get("nut_last_check"),
            "error": state.get("nut_error"),
            "ups_on_battery": ups_on_battery,
            "ups": ups,
        },
        "watchdog": {
            "last_check": state.get("watchdog_last_check"),
            "targets": watchdogs,
        },
        "snmp": {
            "devices": snmp_devices,
        },
        "ha_mains": ha_mains_snap,
    }

def mqtt_messages_for_snapshot(snapshot, force_discovery=False):
    topic_prefix = app_config.get("mqtt_topic_prefix", "outage_tracker").strip() or "outage_tracker"
    discovery_prefix = app_config.get("mqtt_discovery_prefix", "homeassistant").strip() or "homeassistant"
    summary_topic = f"{topic_prefix}/summary"
    device = mqtt_device_info()
    messages = [{"topic": summary_topic, "payload": json.dumps(snapshot), "retain": True, "qos": 1}]

    for ups_name in sorted(snapshot["nut"]["ups"].keys()):
        ups_slug = sanitize_topic_part(ups_name)
        ups_topic = f"{topic_prefix}/ups/{ups_slug}"
        messages.append({
            "topic": ups_topic,
            "payload": json.dumps(snapshot["nut"]["ups"][ups_name]),
            "retain": True,
            "qos": 1,
        })

    discovery_signature = hashlib.sha256(
        json.dumps(
            {
                "summary_topic": summary_topic,
                "discovery_prefix": discovery_prefix,
                "ups_names": sorted(snapshot["nut"]["ups"].keys()),
                "ups_sources": {
                    name: snapshot["nut"]["ups"][name].get("source")
                    for name in sorted(snapshot["nut"]["ups"].keys())
                },
                "ups_fields": ["status", "charge", "runtime_mins", "on_battery", "online"],
            },
            sort_keys=True,
        ).encode('utf-8')
    ).hexdigest()
    now_ts = time.time()
    last_disc_time = MQTT_DISCOVERY_STATE.get("published_at", 0)
    should_publish_discovery = force_discovery or MQTT_DISCOVERY_STATE["signature"] != discovery_signature or (now_ts - last_disc_time > 3600)

    if should_publish_discovery:
        discovery_entities = [
            {
                "component": "sensor",
                "object_id": "overall_status",
                "name": "Overall Status",
                "value_template": "{{ value_json.system.overall_status }}",
                "icon": "mdi:state-machine",
            },
            {
                "component": "binary_sensor",
                "object_id": "grid_outage",
                "name": "Grid Outage Active",
                "value_template": "{{ value_json.grid.is_outage | string | lower }}",
                "payload_on": "true",
                "payload_off": "false",
                "device_class": "problem",
            },
            {
                "component": "sensor",
                "object_id": "grid_customers_affected",
                "name": "Grid Customers Affected",
                "value_template": "{{ value_json.grid.customers_affected }}",
                "icon": "mdi:transmission-tower-off",
            },
            {
                "component": "sensor",
                "object_id": "grid_etr",
                "name": "Grid Estimated Restoration",
                "value_template": "{{ value_json.grid.etr }}",
                "icon": "mdi:clock-outline",
            },
            {
                "component": "sensor",
                "object_id": "tailscale_status",
                "name": "Tailscale Status",
                "value_template": "{{ value_json.system.tailscale_status }}",
                "icon": "mdi:vpn",
            },
            {
                "component": "sensor",
                "object_id": "ups_on_battery_count",
                "name": "UPS On Battery Count",
                "value_template": "{{ value_json.nut.ups_on_battery }}",
                "icon": "mdi:battery-alert",
            },
            {
                "component": "sensor",
                "object_id": "nut_error",
                "name": "UPS Error",
                "value_template": "{{ value_json.nut.error | default('', true) }}",
                "icon": "mdi:alert-circle-outline",
            },
            {
                "component": "binary_sensor",
                "object_id": "watchdog_primary_online",
                "name": "Primary Watchdog Online",
                "value_template": "{{ value_json.watchdog.targets['1'].online | string | lower }}",
                "payload_on": "true",
                "payload_off": "false",
                "device_class": "connectivity",
            },
            {
                "component": "binary_sensor",
                "object_id": "watchdog_secondary_online",
                "name": "Secondary Watchdog Online",
                "value_template": "{{ value_json.watchdog.targets['2'].online | string | lower }}",
                "payload_on": "true",
                "payload_off": "false",
                "device_class": "connectivity",
            },
            {
                "component": "binary_sensor",
                "object_id": "snmp_primary_online",
                "name": "SNMP Primary Online",
                "value_template": "{{ value_json.snmp.devices['1'].online | string | lower }}",
                "payload_on": "true",
                "payload_off": "false",
                "device_class": "connectivity",
            },
            {
                "component": "binary_sensor",
                "object_id": "snmp_secondary_online",
                "name": "SNMP Secondary Online",
                "value_template": "{{ value_json.snmp.devices['2'].online | string | lower }}",
                "payload_on": "true",
                "payload_off": "false",
                "device_class": "connectivity",
            },
        ]

        for entity in discovery_entities:
            discovery_topic = f"{discovery_prefix}/{entity['component']}/outage_tracker/{entity['object_id']}/config"
            payload = {
                "name": entity["name"],
                "unique_id": f"outage_tracker_{entity['object_id']}",
                "state_topic": summary_topic,
                "value_template": entity["value_template"],
                "device": device,
                "object_id": f"outage_tracker_{entity['object_id']}",
            }
            for key in ["icon", "device_class", "payload_on", "payload_off"]:
                if key in entity:
                    payload[key] = entity[key]
            messages.append({"topic": discovery_topic, "payload": json.dumps(payload), "retain": True, "qos": 1})

        for ups_name in sorted(snapshot["nut"]["ups"].keys()):
            ups_slug = sanitize_topic_part(ups_name)
            ups_topic = f"{topic_prefix}/ups/{ups_slug}"
            ups_data = snapshot["nut"]["ups"][ups_name]
            ups_display_name = ups_data.get("name", ups_name)
            source_label = f" ({ups_data['source']})" if ups_data.get("source") else ""
            for field, label, component in [
                ("status", "Status", "sensor"),
                ("charge", "Charge", "sensor"),
                ("runtime_mins", "Runtime Minutes", "sensor"),
                ("on_battery", "On Battery", "binary_sensor"),
                ("online", "Online", "binary_sensor"),
            ]:
                object_id = f"ups_{ups_slug}_{field}"
                discovery_topic = f"{discovery_prefix}/{component}/outage_tracker/{object_id}/config"
                payload = {
                    "name": f"UPS {ups_display_name}{source_label} {label}",
                    "unique_id": f"outage_tracker_{object_id}",
                    "state_topic": ups_topic,
                    "value_template": f"{{{{ value_json.{field} }}}}",
                    "device": device,
                    "object_id": f"outage_tracker_{object_id}",
                }
                if field == "charge":
                    payload["unit_of_measurement"] = "%"
                    payload["icon"] = "mdi:battery"
                elif field == "runtime_mins":
                    payload["unit_of_measurement"] = "min"
                    payload["icon"] = "mdi:battery-clock"
                elif field == "status":
                    payload["icon"] = "mdi:battery-heart-variant"
                elif field == "on_battery":
                    payload["device_class"] = "battery"
                    payload["payload_on"] = "True"
                    payload["payload_off"] = "False"
                else:
                    payload["device_class"] = "connectivity"
                    payload["payload_on"] = "True"
                    payload["payload_off"] = "False"
                messages.append({"topic": discovery_topic, "payload": json.dumps(payload), "retain": True, "qos": 1})

        MQTT_DISCOVERY_STATE["signature"] = discovery_signature
        MQTT_DISCOVERY_STATE["published_at"] = now_ts

    return messages

def publish_mqtt_status(force_discovery=False, force_publish=False):
    if not mqtt_enabled():
        return False

    if not force_publish and not mqtt_initial_state_ready():
        return False

    with MQTT_PUBLISH_LOCK:
        try:
            snapshot = build_dashboard_snapshot()
            messages = mqtt_messages_for_snapshot(snapshot, force_discovery=force_discovery)
            mqtt_publish.multiple(
                messages,
                hostname=app_config.get("mqtt_host", "").strip(),
                port=int(app_config.get("mqtt_port", 1883)),
                client_id="outage-tracker",
                auth=mqtt_auth_config(),
                keepalive=10,
            )
            state["mqtt_error"] = None
            state["mqtt_last_published"] = datetime.now().strftime("%Y-%m-%d %I:%M:%S %p")
            return True
        except Exception as exc:
            state["mqtt_error"] = str(exc)
            log_service_error("mqtt", str(exc))
            logging.warning("MQTT publish failed: %s", exc)
            return False


def mqtt_heartbeat_loop():
    while True:
        publish_mqtt_status()
        interval = refresh_interval_seconds()

        for _ in range(interval):
            time.sleep(1)
            if refresh_interval_seconds() != interval:
                break

def auto_discover_api(map_url, zip_code):
    if not map_url: return ""
    try:
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
        resp = requests.get(map_url, timeout=10, headers=headers)
        resp.raise_for_status()
        text = resp.text
        
        iframes = re.findall(r'<iframe.*?src=[\'"]([^\'"]+)[\'"]', text, re.IGNORECASE)
        for iframe in iframes:
            if not iframe.startswith('http'): iframe = urllib.parse.urljoin(map_url, iframe)
            try: text += " " + requests.get(iframe, timeout=5, headers=headers).text
            except: pass

        scripts = re.findall(r'<script.*?src=[\'"]([^\'"]+\.js[^\'"]*)[\'"]', text, re.IGNORECASE)
        for script in scripts:
            if not script.startswith('http') or urllib.parse.urlparse(script).netloc == urllib.parse.urlparse(map_url).netloc:
                if not script.startswith('http'): script = urllib.parse.urljoin(map_url, script)
                try: text += " " + requests.get(script, timeout=5, headers=headers).text
                except: pass
            
        uuids = list(set(re.findall(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', text, re.IGNORECASE)))
        for uid in uuids:
            test_url = f"https://kubra.io/data/{uid.lower()}/public/thematic-1/thematic_areas.json"
            try:
                r = requests.get(test_url, timeout=5)
                if r.status_code == 200 and "areas" in r.json(): return test_url
            except: pass
        
        json_links = list(set(re.findall(r'[\'"]([^\'"]+\.json)[\'"]', text)))
        for link in json_links:
            full_url = urllib.parse.urljoin(map_url, link) if not link.startswith('http') else link
            try:
                r = requests.get(full_url, timeout=5)
                if r.status_code == 200:
                    data = r.json()
                    if "zips" in data:
                        for z in data["zips"]:
                            if str(z.get("zipCode", "")) == zip_code: return full_url
                    elif "areas" in data:
                        return full_url
            except: pass
    except Exception as e: logging.error(f"Auto-discovery failed: {e}")
    return ""

@app.route("/login", methods=["GET", "POST"])
def login_page():
    error = None
    if request.args.get('timeout'): error = "Your session has expired. Please log in again."
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        cfg_user = app_config.get("admin_username")
        cfg_pass = app_config.get("admin_password", "")
        if username == cfg_user and verify_admin_password(cfg_pass, password):
            if not is_password_hash(cfg_pass):
                app_config["admin_password"] = generate_password_hash(password)
                save_config(app_config)
            session.permanent = True
            session['logged_in'] = True
            session['login_time'] = time.time()
            return redirect(url_for('index'))
        else: error = "Invalid credentials. Please try again."
    return render_template("login.html", error=error)

@app.route("/logout")
def logout():
    session.pop('logged_in', None)
    session.pop('login_time', None)
    return redirect(url_for('login_page'))

@app.route('/api/update')
@login_required
def api_update():
    latest, error = get_latest_dockerhub_tag()
    current = APP_VERSION
    has_update = update_available(current, latest)
    return jsonify({
        "current": current,
        "latest": latest,
        "update": has_update,
        "error": error
    })

def get_ha_status(url, token):
    if not url or not url.strip():
        return "Not Configured"
    url = url.strip().rstrip("/")
    decrypted_token = decrypt_if_possible(token) if token else ""
    if not decrypted_token:
        return "Missing Token"
    headers = {"Authorization": f"Bearer {decrypted_token}"}
    try:
        resp = requests.get(f"{url}/api/", headers=headers, timeout=4)
        if resp.status_code == 200:
            return "Connected"
        elif resp.status_code in (401, 403):
            return "Auth Error (Invalid Token)"
        return f"HTTP {resp.status_code}"
    except Exception as exc:
        return "Offline / Unreachable"


def poll_ha_mains():
    while True:
        url = app_config.get("ha_url", "").strip().rstrip("/")
        raw_token = app_config.get("ha_token", "")
        token = decrypt_if_possible(raw_token) if raw_token else ""
        entity = app_config.get("ha_mains_entity", "").strip()
        voltage = float(app_config.get("ha_mains_voltage", 120) or 120)
        threshold_w = float(app_config.get("ha_mains_threshold_w", 10) if app_config.get("ha_mains_threshold_w") is not None else 10)

        ha_state = state["ha_mains"]

        if not url or not token or not entity:
            ha_state["configured"] = False
            ha_state["online"] = False
            ha_state["watts"] = None
            ha_state["amps"] = None
            ha_state["last_check"] = None
            ha_state["error"] = None
            ha_state["down_time"] = None
            ha_state["low_since"] = None
            ha_state["alert_sent"] = False
            time.sleep(10)
            continue

        ha_state["configured"] = True
        ha_state["voltage"] = voltage

        headers = {"Authorization": f"Bearer {token}"}
        endpoint = f"{url}/api/states/{entity}"
        now_dt = datetime.now()
        now_str = now_dt.strftime(HISTORY_TIMESTAMP_FORMAT)

        try:
            resp = requests.get(endpoint, headers=headers, timeout=5)
            if resp.status_code == 200:
                data = resp.json()
                raw_val = data.get("state", "")
                attrs = data.get("attributes", {})
                unit = str(attrs.get("unit_of_measurement", "W")).strip()

                try:
                    val_float = float(raw_val)
                    if unit.lower() in ("kw", "kilowatt", "kilowatts"):
                        watts = round(val_float * 1000.0, 1)
                    else:
                        watts = round(val_float, 1)

                    amps = round(watts / voltage, 2) if voltage > 0 else 0.0

                    ha_state["watts"] = watts
                    ha_state["amps"] = amps
                    ha_state["unit"] = "W"
                    ha_state["last_check"] = now_str
                    ha_state["error"] = None

                    is_online = (watts > threshold_w)

                    if not is_online:
                        if ha_state.get("low_since") is None:
                            ha_state["low_since"] = now_dt
                        if ha_state["online"] or ha_state["down_time"] is None:
                            ha_state["down_time"] = now_dt
                            hist = load_history()
                            hist.setdefault("grid", [])
                            hist["grid"].append({
                                "time": now_str,
                                "status": f"HOME MAINS OFFLINE ({watts} W <= {threshold_w} W threshold)"
                            })
                            save_history(hist)

                        down_secs = (now_dt - ha_state["low_since"]).total_seconds()
                        if down_secs >= 60 and not ha_state.get("alert_sent"):
                            corr_note = " (Utility grid also reports outage!)" if state.get("is_outage") else " (Utility grid shows OK - possible local breaker/feed drop)"
                            send_pushover("⚠️ Home Mains Power Dropped", f"Home Mains draw dropped to {watts} W (Threshold: {threshold_w} W).{corr_note}", priority=1)
                            ha_state["alert_sent"] = True
                    else:
                        if not ha_state["online"] and ha_state.get("down_time"):
                            elapsed_mins = int((now_dt - ha_state["down_time"]).total_seconds() / 60)
                            hist = load_history()
                            hist.setdefault("grid", [])
                            hist["grid"].append({
                                "time": now_str,
                                "status": f"HOME MAINS RESTORED ({watts} W, draw restored after {elapsed_mins} mins)"
                            })
                            save_history(hist)

                            if ha_state.get("alert_sent"):
                                send_pushover("✅ Home Mains Power Restored", f"Home Mains draw restored to {watts} W ({amps} A).\nDowntime: {elapsed_mins} mins.", priority=0)

                        ha_state["down_time"] = None
                        ha_state["low_since"] = None
                        ha_state["alert_sent"] = False

                    ha_state["online"] = is_online

                except (ValueError, TypeError):
                    ha_state["error"] = f"Invalid numeric state from {entity}: '{raw_val}'"
                    ha_state["last_check"] = now_str
                    ha_state["low_since"] = None
            else:
                ha_state["error"] = f"HA API HTTP {resp.status_code}"
                ha_state["last_check"] = now_str
                ha_state["low_since"] = None
        except Exception as exc:
            ha_state["error"] = f"HA connection error: {exc}"
            ha_state["last_check"] = now_str
            ha_state["low_since"] = None

        interval = 30 if (not ha_state.get("online") or state.get("is_outage")) else 60
        for _ in range(interval):
            time.sleep(1)


@app.route("/test-ha", methods=["POST"])
@login_required
def test_ha():
    test_data = request.get_json(silent=True)
    if not isinstance(test_data, dict):
        test_data = {}

    url = str(test_data.get("ha_url", app_config.get("ha_url", "")) or "").strip().rstrip("/")
    submitted_token = str(test_data.get("ha_token", "") or "").strip()
    token_enc = app_config.get("ha_token", "")
    token = submitted_token or (decrypt_if_possible(token_enc) if token_enc else "")
    entity = str(test_data.get("ha_mains_entity", app_config.get("ha_mains_entity", "")) or "").strip()
    try:
        voltage = float(test_data.get("ha_mains_voltage", app_config.get("ha_mains_voltage", 120)) or 120)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Nominal voltage must be numeric."}), 400

    if not url:
        return jsonify({"status": "error", "message": "Home Assistant URL is not configured."}), 400
    if not token:
        return jsonify({"status": "error", "message": "Home Assistant Token is missing."}), 400

    headers = {"Authorization": f"Bearer {token}"}
    try:
        base_resp = requests.get(f"{url}/api/", headers=headers, timeout=5)
        if base_resp.status_code != 200:
            return jsonify({"status": "error", "message": f"HA API returned HTTP {base_resp.status_code}"}), 400

        if entity:
            ent_resp = requests.get(f"{url}/api/states/{entity}", headers=headers, timeout=5)
            if ent_resp.status_code == 200:
                ent_data = ent_resp.json()
                raw_val = ent_data.get("state", "")
                attrs = ent_data.get("attributes", {})
                unit = str(attrs.get("unit_of_measurement", "W")).strip()
                friendly = attrs.get("friendly_name", entity)
                try:
                    fval = float(raw_val)
                    watts = round(fval * 1000.0, 1) if unit.lower() in ("kw", "kilowatt", "kilowatts") else round(fval, 1)
                    amps = round(watts / voltage, 2) if voltage > 0 else 0.0
                    return jsonify({
                        "status": "success",
                        "message": f"Connected! {friendly}: {watts} W ({amps} A @ {int(voltage)}V)"
                    })
                except Exception:
                    return jsonify({
                        "status": "success",
                        "message": f"Connected to HA! Entity state: '{raw_val}' {unit} (non-numeric)"
                    })
            else:
                return jsonify({
                    "status": "error",
                    "message": f"Connected to HA, but entity '{entity}' returned HTTP {ent_resp.status_code}"
                }), 400

        return jsonify({"status": "success", "message": "Connected to Home Assistant API successfully!"})
    except Exception as exc:
        return jsonify({"status": "error", "message": f"Connection failed: {exc}"}), 500


@app.route("/")
@login_required
def index():
    duration = 0
    event_active = needs_fast_refresh()
    
    if state["is_outage"] and state["outage_start_time"]:
        duration = int((datetime.now() - state["outage_start_time"]).total_seconds() / 60)
        
    wd_durations = {"1": 0, "2": 0}
    for w_id in ["1", "2"]:
        if not state["watchdogs"][w_id]["online"] and state["watchdogs"][w_id]["down_time"]:
            wd_durations[w_id] = int((datetime.now() - state["watchdogs"][w_id]["down_time"]).total_seconds() / 60)
                
    return render_template("index.html", state=state, config=app_config, duration=duration, wd_durations=wd_durations, ts_status=get_ts_status(), event_active=event_active, format_uptime=format_uptime, app_version=APP_VERSION)

@app.route("/history")
@login_required
def history_page():
    history_data = load_history()
    filters = history_filters()
    all_records = history_records(history_data)
    backup_available = os.path.exists(HISTORY_BACKUP_FILE)
    return render_template(
        "history.html", config=app_config, categories=HISTORY_CATEGORIES,
        records=filtered_history_records(all_records, filters),
        filters=filters, backup_available=backup_available, format_history_value=format_history_value,
        clear_preview={
            category: [timestamp.isoformat()[:10] if timestamp else "" for entry in history_data.get(category, [])
                       for timestamp in [history_timestamp(entry)]]
            for category in HISTORY_CATEGORIES
        },
    )

@app.route("/history/export.csv")
@login_required
def export_history_csv():
    records = filtered_history_records(history_records(load_history()), history_filters())
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    columns = [
        ("Event time", None), ("Category", None), ("Start", "start"), ("End", "end"),
        ("Duration (minutes)", "duration_mins"), ("Company", "company"), ("ZIP", "zip"),
        ("Maximum affected", "max_affected"), ("UPS", "ups_name"),
        ("Lowest battery (%)", "min_charge"), ("Network target", "target"),
        ("Hardware name", "name"), ("IP address", "ip"), ("Previous uptime", "old_uptime"),
        ("Status", "status"), ("Error", "error"), ("Additional fields (JSON)", None),
    ]
    writer.writerow([header for header, _ in columns])
    known_fields = {key for _, key in columns if key} | {"time"}
    for record in records:
        entry = record["entry"]
        extra = {key: value for key, value in entry.items() if key not in known_fields}
        values = [record["timestamp"], record["label"]]
        values.extend(format_history_value(key, entry.get(key, "")) for _, key in columns[2:-1])
        values.append(json.dumps(extra, ensure_ascii=False) if extra else "")
        # Spreadsheet applications interpret certain leading characters as formulas.
        writer.writerow([
            "'" + value if isinstance(value, str) and value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@"))
            or isinstance(value, str) and value.startswith(("\t", "\r", "\n"))
            else value for value in values
        ])
    response = Response("\ufeff" + output.getvalue(), mimetype="text/csv")
    response.headers["Content-Disposition"] = 'attachment; filename="outage-tracker-history.csv"'
    response.headers["Cache-Control"] = "no-store"
    return response

@app.route("/history/backup.json")
@login_required
def export_history_backup():
    response = Response(json.dumps(load_history(), indent=4, ensure_ascii=False) + "\n", mimetype="application/json")
    response.headers["Content-Disposition"] = 'attachment; filename="outage-tracker-history-backup.json"'
    response.headers["Cache-Control"] = "no-store"
    return response

@app.route("/history/clear", methods=["POST"])
@login_required
def clear_history_route():
    category = request.form.get("category")
    mode = request.form.get("mode")
    if category != "all" and category not in HISTORY_CATEGORIES:
        abort(400, "Invalid history category")
    if mode not in ("all", "date", "count"):
        abort(400, "Invalid clear mode")

    cutoff_date = None
    if mode == "date":
        try:
            cutoff_date = datetime.strptime(request.form.get("clear_date", "").strip(), "%Y-%m-%d")
        except ValueError:
            abort(400, "A valid cutoff date is required")

    keep_count = None
    if mode == "count":
        try:
            keep_count = int(request.form.get("clear_count", "").strip())
        except ValueError:
            abort(400, "A valid number of entries is required")
        if keep_count < 1:
            abort(400, "At least one entry must be kept")

    history_data = load_history()
    backup_history()

    categories = HISTORY_CATEGORIES if category == "all" else [category]
    for cat in categories:
        if cat not in history_data:
            continue
        history_data[cat] = filter_history_entries(
            history_data[cat], mode, cutoff_date, keep_count
        )

    save_history(history_data)
    return redirect(url_for('history_page'))

@app.route("/history/undo", methods=["POST"])
@login_required
def undo_history_clear_route():
    if os.path.exists(HISTORY_BACKUP_FILE):
        shutil.move(HISTORY_BACKUP_FILE, HISTORY_FILE)
    return redirect(url_for('history_page'))

@app.route("/config", methods=["GET", "POST"])
@login_required
def config_page():
    global app_config
    if request.method == "POST":
        def get_int(field_name, default_value):
            raw_val = request.form.get(field_name, "")
            if raw_val is None:
                return default_value
            text = str(raw_val).strip()
            if text == "":
                return default_value
            try:
                return int(text)
            except ValueError:
                return default_value

        def get_secure(field_name):
            val = request.form.get(field_name, "").strip()
            if not val: return app_config.get(field_name, "")
            if val.lower() == "clear": return ""
            return val

        def get_encrypted_secret(field_name):
            val = request.form.get(field_name, "").strip()
            if not val:
                return app_config.get(field_name, "")
            if val.lower() == "clear":
                return ""
            return cipher_suite.encrypt(val.encode('utf-8')).decode('utf-8')

        new_username = request.form.get("admin_username", "").strip()
        new_password = request.form.get("admin_password", "")
        if new_username: app_config["admin_username"] = new_username
        if new_password: app_config["admin_password"] = generate_password_hash(new_password)

        new_tz = request.form.get("timezone", "America/New_York").strip()
        os.environ['TZ'] = new_tz
        time.tzset()

        new_ts_key = get_secure("ts_authkey")
        ts_accept_routes = request.form.get("ts_accept_routes") == "on"
        if new_ts_key and new_ts_key != app_config.get("ts_authkey"):
            accept_routes_flag = f"--accept-routes={'true' if ts_accept_routes else 'false'}"
            try: subprocess.run(["tailscale", "up", "--authkey", new_ts_key, "--hostname", "outage-tracker", accept_routes_flag], check=True)
            except Exception as e: logging.error(f"Tailscale auth failed: {e}")
        elif request.form.get("ts_authkey", "").strip().lower() == "clear":
            subprocess.run(["tailscale", "logout"])
        else:
            try:
                subprocess.run(["tailscale", "set", f"--accept-routes={'true' if ts_accept_routes else 'false'}"], check=False)
            except Exception:
                pass

        api_url = request.form.get("kubra_url", "").strip()
        map_url = request.form.get("map_url", "").strip()
        zip_c = request.form.get("zip_code", "").strip()
        
        if not api_url and map_url and zip_c:
            logging.info(f"Attempting to auto-discover API URL from {map_url}...")
            discovered = auto_discover_api(map_url, zip_c)
            if discovered:
                api_url = discovered
                logging.info(f"✅ Auto-discovered API URL: {api_url}")
            else:
                logging.warning("❌ Auto-discovery failed.")

        app_config.update({
            "session_timeout": get_int("session_timeout", 24), "timezone": new_tz,
            "ui_layout": request.form.get("ui_layout", "2x2"), "ui_text_size": request.form.get("ui_text_size", "15px"),
            "company_name": request.form.get("company_name", "").strip(), "zip_code": zip_c,
            "threshold_mins": get_int("threshold_mins", 45), "kubra_url": api_url,
            "map_url": map_url, "report_url": request.form.get("report_url", "").strip(),
            "nut_host": request.form.get("nut_host", "").strip(), "nut_port": get_int("nut_port", 3493),
            "nut_ups_names": request.form.get("nut_ups_names", "auto").strip(), "ups_min_runtime": get_int("ups_min_runtime", 10),
            "nut_host_2": request.form.get("nut_host_2", "").strip(), "nut_port_2": get_int("nut_port_2", 3493),
            "nut_ups_names_2": request.form.get("nut_ups_names_2", "auto").strip(), "ups_min_runtime_2": get_int("ups_min_runtime_2", 10),
            "watchdog_ip": request.form.get("watchdog_ip", "").strip(), "watchdog_port": get_int("watchdog_port", 80),
            "watchdog_threshold": get_int("watchdog_threshold", 5),
            "watchdog_ip_2": request.form.get("watchdog_ip_2", "").strip(), "watchdog_port_2": get_int("watchdog_port_2", 80),
            "watchdog_threshold_2": get_int("watchdog_threshold_2", 5),
            "home_public_ip": request.form.get("home_public_ip", "").strip(),
            "cloudflare_radar_token": get_encrypted_secret("cloudflare_radar_token"),
            "watchdog_isp_override": request.form.get("watchdog_isp_override", "").strip(),
            "watchdog_isp_override_2": request.form.get("watchdog_isp_override_2", "").strip(),
            "snmp_ip": request.form.get("snmp_ip", "").strip(), "snmp_name": request.form.get("snmp_name", "").strip(),
            "snmp_version": request.form.get("snmp_version", "2c").strip().lower(),
            "snmp_port": get_int("snmp_port", 161),
            "snmp_oid": request.form.get("snmp_oid", "1.3.6.1.2.1.1.3.0").strip() or "1.3.6.1.2.1.1.3.0",
            "snmp_community": request.form.get("snmp_community", "public").strip(),
            "snmp_v3_username": request.form.get("snmp_v3_username", "").strip(),
            "snmp_v3_auth_protocol": request.form.get("snmp_v3_auth_protocol", "SHA").strip().upper() or "SHA",
            "snmp_v3_auth_password": get_encrypted_secret("snmp_v3_auth_password"),
            "snmp_v3_priv_protocol": request.form.get("snmp_v3_priv_protocol", "AES").strip().upper() or "AES",
            "snmp_v3_priv_password": get_encrypted_secret("snmp_v3_priv_password"),
            "snmp_ip_2": request.form.get("snmp_ip_2", "").strip(), "snmp_name_2": request.form.get("snmp_name_2", "").strip(),
            "snmp_version_2": request.form.get("snmp_version_2", "2c").strip().lower(),
            "snmp_port_2": get_int("snmp_port_2", 161),
            "snmp_oid_2": request.form.get("snmp_oid_2", "1.3.6.1.2.1.1.3.0").strip() or "1.3.6.1.2.1.1.3.0",
            "snmp_community_2": request.form.get("snmp_community_2", "public").strip(),
            "snmp_v3_username_2": request.form.get("snmp_v3_username_2", "").strip(),
            "snmp_v3_auth_protocol_2": request.form.get("snmp_v3_auth_protocol_2", "SHA").strip().upper() or "SHA",
            "snmp_v3_auth_password_2": get_encrypted_secret("snmp_v3_auth_password_2"),
            "snmp_v3_priv_protocol_2": request.form.get("snmp_v3_priv_protocol_2", "AES").strip().upper() or "AES",
            "snmp_v3_priv_password_2": get_encrypted_secret("snmp_v3_priv_password_2"),
            "mqtt_host": request.form.get("mqtt_host", "").strip(),
            "mqtt_port": int(request.form.get("mqtt_port", 1883)),
            "mqtt_username": request.form.get("mqtt_username", "").strip(),
            "mqtt_password": get_encrypted_secret("mqtt_password"),
            "mqtt_topic_prefix": request.form.get("mqtt_topic_prefix", "outage_tracker").strip() or "outage_tracker",
            "mqtt_discovery_prefix": request.form.get("mqtt_discovery_prefix", "homeassistant").strip() or "homeassistant",
            "latitude": get_secure("latitude"), "longitude": get_secure("longitude"),
            "mapbox_token": get_secure("mapbox_token"), "pushover_user": get_secure("pushover_user"),
            "pushover_token": get_secure("pushover_token"), "ts_authkey": new_ts_key,
            "ts_accept_routes": ts_accept_routes,
            "ts_update_check_interval_hours": get_int("ts_update_check_interval_hours", 24),
            "ha_url": request.form.get("ha_url", "").strip(),
            "ha_token": get_encrypted_secret("ha_token"),
            "ha_mains_entity": request.form.get("ha_mains_entity", "").strip(),
            "ha_mains_voltage": get_int("ha_mains_voltage", 120),
            "ha_mains_threshold_w": get_int("ha_mains_threshold_w", 10),
        })
        save_config(app_config)
        state["nut_enabled"] = bool(app_config.get("nut_host") or app_config.get("nut_host_2"))
        publish_mqtt_status(force_discovery=True)
        
        return redirect(url_for('config_page'))
        
    nut_status_1 = get_nut_status(app_config.get("nut_host"), app_config.get("nut_port", 3493))
    nut_status_2 = get_nut_status(app_config.get("nut_host_2"), app_config.get("nut_port_2", 3493))
    mqtt_status = get_mqtt_status(app_config.get("mqtt_host"), app_config.get("mqtt_port", 1883))
    hist = load_history()
    mqtt_errors = hist.get("mqtt_errors", [])[-5:][::-1]
    tailscale_errors = hist.get("tailscale_errors", [])[-5:][::-1]
    return render_template(
        "config.html",
        config=app_config,
        ts_status=get_ts_status(),
        ts_update=get_tailscale_update_info(),
        nut_status=nut_status_1,
        nut_status_2=nut_status_2,
        mqtt_status=mqtt_status,
        mqtt_last_published=state.get("mqtt_last_published"),
        mqtt_errors=mqtt_errors,
        tailscale_errors=tailscale_errors,
        ha_status=get_ha_status(app_config.get("ha_url"), app_config.get("ha_token")),
    )

@app.route("/test-pushover", methods=["POST"])
@login_required
def test_pushover():
    if send_pushover("🔔 Pushover Test", "Configuration working perfectly.", priority=0, include_map=True):
        return jsonify({"status": "success", "message": "Test sent! Check your device."})
    return jsonify({"status": "error", "message": "Failed to send alert. Check keys."}), 500

@app.route("/service-errors/clear", methods=["POST"])
@login_required
def clear_service_errors_route():
    service = request.form.get("service", "")
    if service not in ("mqtt", "tailscale"):
        return jsonify({"status": "error", "message": "Unknown service."}), 400
    hist = load_history()
    hist[f"{service}_errors"] = []
    save_history(hist)
    return jsonify({"status": "success"})

@app.route("/mqtt/republish", methods=["POST"])
@login_required
def mqtt_republish_route():
    if not mqtt_enabled():
        return jsonify({"status": "error", "message": "MQTT is not configured."}), 400
    if publish_mqtt_status(force_discovery=True, force_publish=True):
        return jsonify({
            "status": "success",
            "message": "MQTT status and Home Assistant discovery republished.",
            "last_published": state.get("mqtt_last_published"),
        })
    detail = state.get("mqtt_error") or "Check the broker credentials and connection."
    return jsonify({
        "status": "error",
        "message": f"MQTT republish failed: {detail}",
        "last_published": state.get("mqtt_last_published"),
    }), 502

@app.route("/tailscale/update", methods=["POST"])
@login_required
def tailscale_update_route():
    try:
        update_step = subprocess.run(["apk", "update"], capture_output=True, text=True, timeout=30)
        if update_step.returncode != 0:
            raise RuntimeError(update_step.stderr.strip() or "apk update failed")

        upgrade_step = subprocess.run(["apk", "add", "--upgrade", "tailscale"], capture_output=True, text=True, timeout=120)
        if upgrade_step.returncode != 0:
            raise RuntimeError(upgrade_step.stderr.strip() or "apk upgrade failed")

        restart_tailscaled()
        info = get_tailscale_update_info(force=True)
        return jsonify({
            "status": "success",
            "message": f"Tailscale updated to {info.get('installed') or 'latest'}.",
            "installed": info.get("installed"),
        })
    except Exception as exc:
        log_service_error("tailscale", f"Upgrade failed: {exc}")
        logging.error(f"Tailscale update failed: {exc}")
        return jsonify({"status": "error", "message": "Tailscale update failed. Check server logs."}), 500

@app.route("/tailscale/check-update", methods=["POST"])
@login_required
def tailscale_check_update_route():
    info = get_tailscale_update_info(force=True)
    if info.get("error"):
        return jsonify({"status": "error", "message": f"Check failed: {info['error']}", **info}), 500
    return jsonify({"status": "success", "message": "Update check complete.", **info})

def get_ts_status():
    ts_status = "Offline"
    try:
        res = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True)
        if res.returncode == 0:
            ts_data = json.loads(res.stdout)
            ts_status = ts_data.get("BackendState", "Offline")
            if ts_status == "Running":
                ip = ts_data.get("Self", {}).get("TailscaleIPs", [""])[0]
                ts_status = f"Connected ({ip})"
    except Exception: pass
    return ts_status

def get_nut_status(host, port):
    if not host: return "Not Configured"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect((host, port))
        return "Connected"
    except Exception: return "Offline / Unreachable"

def get_mqtt_status(host, port):
    if not host: return "Not Configured"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(3)
            s.connect((host, int(port)))
        return "Connected"
    except Exception: return "Offline / Unreachable"

def update_outage_map():
    token = app_config.get("mapbox_token")
    lat = app_config.get("latitude")
    lon = app_config.get("longitude")
    if not token or not lat or not lon: return None
    url = f"https://api.mapbox.com/styles/v1/mapbox/dark-v11/static/pin-l+f44336({lon},{lat})/{lon},{lat},13,0/800x400@2x?access_token={token}"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        filepath = "static/outage_map.jpg"
        with open(filepath, 'wb') as f: f.write(resp.content)
        return filepath
    except Exception: return None

def send_pushover(title, message, priority=1, include_map=False):
    user = app_config.get("pushover_user")
    token = app_config.get("pushover_token")
    if not user or not token: return False
    data = {"token": token, "user": user, "title": title, "message": message, "priority": priority}
    image_path = update_outage_map() if include_map else None
    try:
        if image_path and os.path.exists(image_path):
            with open(image_path, "rb") as img:
                files = {"attachment": ("map.jpg", img, "image/jpeg")}
                resp = requests.post("https://api.pushover.net/1/messages.json", data=data, files=files)
        else:
            resp = requests.post("https://api.pushover.net/1/messages.json", data=data)
        resp.raise_for_status()
        return True
    except Exception: return False

def fetch_nut_data(host, port, names):
    if not host: return None
    results = {}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(10)
            s.connect((host, port))
            ups_list = []
            if names.lower() == "auto":
                s.sendall(b"LIST UPS\n")
                data = b""
                while b"END LIST UPS" not in data:
                    chunk = s.recv(4096)
                    if not chunk: break
                    data += chunk
                for line in data.decode('ascii').split('\n'):
                    if line.startswith('UPS '): ups_list.append(line.split(' ')[1])
            else:
                ups_list = [x.strip() for x in names.split(',')]

            for ups_name in ups_list:
                s.sendall(f"LIST VAR {ups_name}\n".encode('ascii'))
                data = b""
                while b"END LIST VAR" not in data:
                    chunk = s.recv(4096)
                    if not chunk: break
                    data += chunk
                vars_dict = {}
                for line in data.decode('ascii').split('\n'):
                    if line.startswith('VAR'):
                        parts = line.strip().split(' ', 3)
                        if len(parts) == 4: vars_dict[parts[2]] = parts[3].strip('"')
                results[ups_name] = vars_dict
        return results
    except: return None

def build_snmpget_command(host, port, oid, version, community, v3_username, v3_auth_protocol, v3_auth_password, v3_priv_protocol, v3_priv_password):
    target_oid = oid or "1.3.6.1.2.1.1.3.0"
    cmd = ["snmpget"]
    target_host = str(host).strip()
    if port:
        target_host = f"{target_host}:{port}"

    if version == "3":
        username = (v3_username or "").strip()
        auth_password = decrypt_if_possible(v3_auth_password).strip()
        privacy_password = decrypt_if_possible(v3_priv_password).strip()
        auth_protocol = (v3_auth_protocol or "SHA").upper()
        priv_protocol = (v3_priv_protocol or "AES").upper()

        if not username or not auth_password:
            return None, "SNMPv3 requires username and auth password"

        cmd.extend(["-v3"])
        if privacy_password:
            cmd.extend(["-l", "authPriv", "-u", username, "-a", auth_protocol, "-A", auth_password, "-x", priv_protocol, "-X", privacy_password])
        else:
            cmd.extend(["-l", "authNoPriv", "-u", username, "-a", auth_protocol, "-A", auth_password])
    else:
        cmd.extend(["-v2c", "-c", community or "public"])

    cmd.extend(["-O", "tv", "-t", "3", "-r", "1", target_host, target_oid])
    return cmd, None


def parse_snmp_uptime_seconds(raw_output):
    if not raw_output:
        return None

    text = str(raw_output).strip()
    if not text:
        return None

    timeticks_match = re.search(r"Timeticks:\s*\((\d+)\)", text, re.IGNORECASE)
    if timeticks_match:
        return int(timeticks_match.group(1)) / 100.0

    hms_match = re.search(r"(?:(\d+)\s+days?,\s*)?(\d{1,2}):(\d{2}):(\d{2})(?:\.(\d+))?", text, re.IGNORECASE)
    if hms_match:
        days = int(hms_match.group(1) or 0)
        hours = int(hms_match.group(2))
        mins = int(hms_match.group(3))
        secs = int(hms_match.group(4))
        fraction = hms_match.group(5) or "0"
        frac_seconds = float(f"0.{fraction}")
        return (days * 86400) + (hours * 3600) + (mins * 60) + secs + frac_seconds

    typed_int_match = re.search(r"(?:INTEGER|Gauge32|Counter32|Counter64|Unsigned32):\s*(-?\d+)", text, re.IGNORECASE)
    if typed_int_match:
        raw_value = int(typed_int_match.group(1))
        if raw_value < 0:
            return None
        if "timeticks" in text.lower():
            return raw_value / 100.0
        return float(raw_value)

    paren_value_match = re.search(r"\((\d+)\)", text)
    if paren_value_match:
        return int(paren_value_match.group(1)) / 100.0

    numeric_match = re.search(r"-?\d+", text)
    if numeric_match:
        raw_value = int(numeric_match.group(0))
        if raw_value < 0:
            return None
        if "timeticks" in text.lower() or raw_value >= 8640000:
            return raw_value / 100.0
        return float(raw_value)

    return None

def poll_snmp():
    while True:
        snmp_snapshot = {
            "snmp_ip": app_config.get("snmp_ip"),
            "snmp_name": app_config.get("snmp_name"),
            "snmp_version": app_config.get("snmp_version"),
            "snmp_port": app_config.get("snmp_port"),
            "snmp_oid": app_config.get("snmp_oid"),
            "snmp_community": app_config.get("snmp_community"),
            "snmp_v3_username": app_config.get("snmp_v3_username"),
            "snmp_v3_auth_protocol": app_config.get("snmp_v3_auth_protocol"),
            "snmp_v3_auth_password": app_config.get("snmp_v3_auth_password"),
            "snmp_v3_priv_protocol": app_config.get("snmp_v3_priv_protocol"),
            "snmp_v3_priv_password": app_config.get("snmp_v3_priv_password"),
            "snmp_ip_2": app_config.get("snmp_ip_2"),
            "snmp_name_2": app_config.get("snmp_name_2"),
            "snmp_version_2": app_config.get("snmp_version_2"),
            "snmp_port_2": app_config.get("snmp_port_2"),
            "snmp_oid_2": app_config.get("snmp_oid_2"),
            "snmp_community_2": app_config.get("snmp_community_2"),
            "snmp_v3_username_2": app_config.get("snmp_v3_username_2"),
            "snmp_v3_auth_protocol_2": app_config.get("snmp_v3_auth_protocol_2"),
            "snmp_v3_auth_password_2": app_config.get("snmp_v3_auth_password_2"),
            "snmp_v3_priv_protocol_2": app_config.get("snmp_v3_priv_protocol_2"),
            "snmp_v3_priv_password_2": app_config.get("snmp_v3_priv_password_2"),
        }
        
        for s_id in ["1", "2"]:
            suffix = "" if s_id == "1" else "_2"
            ip = app_config.get(f"snmp_ip{suffix}")
            port = int(app_config.get(f"snmp_port{suffix}", 161) or 161)
            oid = app_config.get(f"snmp_oid{suffix}", "1.3.6.1.2.1.1.3.0")
            version = str(app_config.get(f"snmp_version{suffix}", "2c") or "2c").strip().lower()
            comm = app_config.get(f"snmp_community{suffix}", "public")
            v3_username = app_config.get(f"snmp_v3_username{suffix}", "")
            v3_auth_protocol = app_config.get(f"snmp_v3_auth_protocol{suffix}", "SHA")
            v3_auth_password = app_config.get(f"snmp_v3_auth_password{suffix}", "")
            v3_priv_protocol = app_config.get(f"snmp_v3_priv_protocol{suffix}", "AES")
            v3_priv_password = app_config.get(f"snmp_v3_priv_password{suffix}", "")
            name = app_config.get(f"snmp_name{suffix}") or f"Hardware {s_id}"

            s_state = state["snmp"][s_id]

            if ip:
                try:
                    cmd, err = build_snmpget_command(ip, port, oid, version, comm, v3_username, v3_auth_protocol, v3_auth_password, v3_priv_protocol, v3_priv_password)
                    s_state["last_check"] = datetime.now().strftime("%I:%M:%S %p")
                    if err:
                        s_state["online"] = False
                        continue

                    res = subprocess.run(cmd, capture_output=True, text=True)
                    
                    if res.returncode == 0:
                        s_state["online"] = True
                        s_state["ever_online"] = True
                        new_uptime_s = parse_snmp_uptime_seconds(res.stdout)
                        if new_uptime_s is not None:
                            if s_state["uptime_s"] is not None:
                                if new_uptime_s < (s_state["uptime_s"] - 60):
                                    send_pushover("🔄 Hardware Reboot", f"{name} ({ip}) has rebooted.\nNew Uptime: {format_uptime(new_uptime_s)}", priority=0)
                                    hist = load_history()
                                    hist["snmp"].append({
                                        "name": name, "ip": ip, "time": datetime.now().strftime(HISTORY_TIMESTAMP_FORMAT),
                                        "old_uptime": format_uptime(s_state["uptime_s"])
                                    })
                                    save_history(hist)
                            s_state["uptime_s"] = new_uptime_s
                        else:
                            s_state["uptime_s"] = None
                            logging.warning("SNMP uptime parse failed for %s (%s). Raw output: %s", name, ip, res.stdout.strip())
                    else:
                        s_state["online"] = False
                except Exception:
                    s_state["online"] = False
            else:
                s_state["online"] = False
                s_state["uptime_s"] = None

        publish_mqtt_status()
                
        for _ in range(300):
            if any(app_config.get(k) != v for k, v in snmp_snapshot.items()):
                break
            time.sleep(1)

def check_watchdog_target(ip, port, timeout=4):
    # Completing the TLS handshake on 443 (instead of an abrupt connect+close) avoids
    # tripping WAF/bouncer tools like CrowdSec that flag bare, protocol-less connections.
    try:
        with socket.create_connection((ip, int(port)), timeout=timeout) as sock:
            if int(port) == 443:
                context = ssl.create_default_context()
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
                with context.wrap_socket(sock, server_hostname=str(ip)):
                    pass
        return True
    except Exception:
        return False

# --- ISP Outage Intelligence & Cloudflare Radar helpers ---
_isp_cache = {}
_isp_cache_lock = threading.Lock()

def is_private_ip(ip_str):
    try:
        ip = ipaddress.ip_address(ip_str)
        return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or (ip in ipaddress.ip_network('100.64.0.0/10'))
    except Exception:
        return False

def resolve_target_public_ip(target, fallback_target=None):
    if not target:
        return None
    raw_target = str(target).strip()
    try:
        resolved_ip = socket.gethostbyname(raw_target)
        if not is_private_ip(resolved_ip):
            return resolved_ip
    except Exception:
        pass

    if fallback_target:
        raw_fb = str(fallback_target).strip()
        try:
            fb_ip = socket.gethostbyname(raw_fb)
            if not is_private_ip(fb_ip):
                return fb_ip
        except Exception:
            pass
    return None

def get_isp_downdetector_url(isp_name, asn_str, manual_override=None):
    if manual_override and manual_override.strip():
        slug = manual_override.strip().lower().replace(" ", "-")
        return f"https://downdetector.com/status/{slug}/"

    text = f"{isp_name or ''} {asn_str or ''}".lower()
    mapping = [
        ("point broadband", "point-broadband"),
        ("as400548", "point-broadband"),
        ("comcast", "comcast-xfinity"),
        ("xfinity", "comcast-xfinity"),
        ("as7922", "comcast-xfinity"),
        ("at&t", "att"),
        ("as7018", "att"),
        ("as7132", "att"),
        ("spectrum", "spectrum"),
        ("charter", "spectrum"),
        ("as10796", "spectrum"),
        ("as20115", "spectrum"),
        ("cox", "cox"),
        ("as22773", "cox"),
        ("centurylink", "centurylink"),
        ("lumen", "centurylink"),
        ("as209", "centurylink"),
        ("frontier", "frontier"),
        ("as5650", "frontier"),
        ("verizon", "verizon"),
        ("as701", "verizon"),
        ("google fiber", "google-fiber"),
        ("as16591", "google-fiber"),
        ("optimum", "optimum"),
        ("suddenlink", "optimum"),
        ("windstream", "windstream"),
        ("mediacom", "mediacom"),
    ]
    for key, slug in mapping:
        if key in text:
            return f"https://downdetector.com/status/{slug}/"
    clean_name = re.sub(r'[^a-zA-Z0-9\s]', '', isp_name or '').strip().replace(' ', '+')
    return f"https://www.google.com/search?q={clean_name}+outage" if clean_name else "https://downdetector.com"

def lookup_isp_info(target_host, fallback_host=None, manual_override=None):
    pub_ip = resolve_target_public_ip(target_host, fallback_host)
    if not pub_ip:
        return None

    cache_key = f"{pub_ip}:{manual_override or ''}"
    now = time.time()
    with _isp_cache_lock:
        cached = _isp_cache.get(cache_key)
        if cached and (now - cached.get("cached_at", 0) < 86400):
            return cached["data"]

    data = None
    try:
        url = f"http://ip-api.com/json/{pub_ip}?fields=status,message,country,regionName,city,zip,isp,org,as,query"
        resp = requests.get(url, timeout=5)
        if resp.status_code == 200:
            res_json = resp.json()
            if res_json.get("status") == "success":
                asn_raw = res_json.get("as", "")
                asn_match = re.search(r'AS\d+', asn_raw)
                asn = asn_match.group(0) if asn_match else ""
                isp = res_json.get("isp") or res_json.get("org") or "Unknown ISP"
                city = res_json.get("city", "")
                region = res_json.get("regionName", "")
                loc = f"{city}, {region}".strip(", ")

                data = {
                    "ip": pub_ip,
                    "isp": isp,
                    "org": res_json.get("org", ""),
                    "asn": asn,
                    "location": loc,
                    "downdetector_url": get_isp_downdetector_url(isp, asn, manual_override),
                }
    except Exception as e:
        logging.warning("ISP lookup failed for %s: %s", pub_ip, e)

    if data:
        with _isp_cache_lock:
            _isp_cache[cache_key] = {"data": data, "cached_at": now}
    return data

def check_cloudflare_radar_outages(asn_str):
    token = decrypt_if_possible(app_config.get("cloudflare_radar_token"))
    if not token or not asn_str:
        return None

    asn_num_match = re.search(r'\d+', str(asn_str))
    if not asn_num_match:
        return None
    asn_num = asn_num_match.group(0)

    try:
        url = f"https://api.cloudflare.com/client/v4/radar/annotations/outages?asn={asn_num}&limit=5"
        headers = {
            "Authorization": f"Bearer {token.strip()}",
            "Accept": "application/json"
        }
        resp = requests.get(url, headers=headers, timeout=6)
        if resp.status_code == 200:
            res_data = resp.json()
            outages = res_data.get("result", {}).get("annotations", [])
            active = []
            for item in outages:
                # If an outage annotation has no 'endDate' or end date is in future, it's active
                if not item.get("endDate"):
                    desc = item.get("description") or item.get("outageType") or "Active routing disruption"
                    active.append(desc)
            if active:
                return {"active": True, "details": "; ".join(active)}
            return {"active": False, "details": "Normal (No active BGP/ASN disruption)"}
        elif resp.status_code == 401 or resp.status_code == 403:
            return {"active": False, "error": "Invalid Cloudflare Token"}
    except Exception as e:
        logging.debug("Cloudflare Radar check failed: %s", e)
    return None

def poll_watchdog():
    while True:
        c_ip1 = app_config.get("watchdog_ip")
        c_port1 = app_config.get("watchdog_port")
        c_ip2 = app_config.get("watchdog_ip_2")
        c_port2 = app_config.get("watchdog_port_2")
        
        for w_id in ["1", "2"]:
            suffix = "" if w_id == "1" else "_2"
            ip = app_config.get(f"watchdog_ip{suffix}")
            port = app_config.get(f"watchdog_port{suffix}", 80)
            thresh = app_config.get(f"watchdog_threshold{suffix}", 5)

            if ip:
                is_online = check_watchdog_target(ip, port)

                state["watchdog_last_check"] = datetime.now().strftime("%I:%M:%S %p")
                wd_state = state["watchdogs"][w_id]
                wd_state["last_check"] = state["watchdog_last_check"]
                name = "Primary WAN" if w_id == "1" else "Secondary WAN"

                fb_ip = app_config.get("home_public_ip")
                override = app_config.get(f"watchdog_isp_override{suffix}")
                isp_info = lookup_isp_info(ip, fb_ip, override)
                if isp_info:
                    wd_state["isp_info"] = isp_info

                if is_online:
                    if not wd_state.get("online", True):
                        elapsed = (datetime.now() - wd_state["down_time"]).total_seconds() / 60
                        hist = load_history()
                        hist["watchdog"].append({
                            "target": f"{name} ({ip}:{port})", 
                            "start": wd_state["down_time"].strftime(HISTORY_TIMESTAMP_FORMAT),
                            "end": datetime.now().strftime(HISTORY_TIMESTAMP_FORMAT),
                            "duration_mins": int(elapsed)
                        })
                        save_history(hist)

                        if wd_state.get("alert_sent"):
                            send_pushover("✅ Network Restored", f"{name} connection to {ip}:{port} restored.\nDowntime: {int(elapsed)} mins.", priority=0)
                    
                    wd_state["online"] = True
                    wd_state["ever_online"] = True
                    wd_state["down_time"] = None
                    wd_state["alert_sent"] = False
                    wd_state["radar_status"] = None
                else:
                    if wd_state.get("online", True):
                        wd_state["online"] = False
                        wd_state["down_time"] = datetime.now()
                        wd_state["alert_sent"] = False

                    if wd_state["down_time"]:
                        elapsed = (datetime.now() - wd_state["down_time"]).total_seconds() / 60
                        if elapsed >= thresh and not wd_state["alert_sent"]:
                            radar_status = None
                            if isp_info and isp_info.get("asn"):
                                radar_status = check_cloudflare_radar_outages(isp_info.get("asn"))
                                wd_state["radar_status"] = radar_status

                            # Build enriched Pushover alert
                            isp_label = f" ({isp_info['isp']})" if (isp_info and isp_info.get("isp")) else ""
                            lines = [f"{name}{isp_label} connection to {ip}:{port} failed for >{thresh} mins."]
                            if isp_info and isp_info.get("asn"):
                                lines.append(f"ASN: {isp_info['asn']} · {isp_info.get('location', '')}")
                            if state.get("is_outage"):
                                zip_code = app_config.get("zip_code", "")
                                lines.append(f"⚠️ Power grid outage active in {zip_code} (Node power likely down).")
                            if radar_status:
                                if radar_status.get("active"):
                                    lines.append(f"🚨 Cloudflare Radar: {radar_status.get('details')}")
                                elif radar_status.get("details"):
                                    lines.append(f"Cloudflare Radar: {radar_status.get('details')}")
                            if isp_info and isp_info.get("downdetector_url"):
                                lines.append(f"Check status: {isp_info['downdetector_url']}")

                            msg = "\n".join(lines)
                            send_pushover("🌐 ⚠️ Network Offline", msg, priority=1)
                            wd_state["alert_sent"] = True

        publish_mqtt_status()

        for _ in range(60):
            if (app_config.get("watchdog_ip") != c_ip1 or app_config.get("watchdog_ip_2") != c_ip2 or
                app_config.get("watchdog_port") != c_port1 or app_config.get("watchdog_port_2") != c_port2):
                break
            time.sleep(1)

def poll_nut():
    while True:
        c_host1 = app_config.get("nut_host")
        c_port1 = app_config.get("nut_port", 3493)
        c_names1 = app_config.get("nut_ups_names", "auto")
        c_thresh1 = app_config.get("ups_min_runtime", 10)

        c_host2 = app_config.get("nut_host_2")
        c_port2 = app_config.get("nut_port_2", 3493)
        c_names2 = app_config.get("nut_ups_names_2", "auto")
        c_thresh2 = app_config.get("ups_min_runtime_2", 10)

        errors = []
        sources = []
        for source_id, source_label, host, port, names, threshold in [
            ("primary", "Primary NUT", c_host1, c_port1, c_names1, c_thresh1),
            ("secondary", "Secondary NUT", c_host2, c_port2, c_names2, c_thresh2),
        ]:
            if not host:
                continue
            data = fetch_nut_data(host, port, names)
            sources.append({
                "id": source_id,
                "key": f"{source_id}:{host}:{port}",
                "label": source_label,
                "host": host,
                "port": port,
                "threshold": threshold,
                "data": data,
            })
            if data is None:
                errors.append(f"{source_label} ({host}) offline")

        active_sources = {source["key"] for source in sources}
        for ups_state in state["ups_data"].values():
            if ups_state.get("source_key") and ups_state["source_key"] not in active_sources:
                ups_state["online"] = False

        name_counts = {}
        for source in sources:
            if source["data"] is None:
                continue
            for ups_name in source["data"]:
                name_counts[ups_name] = name_counts.get(ups_name, 0) + 1

        def process_data(multi_ups_data, source):
            source_id = source["id"]
            source_label = f"{source['label']} ({source['host']})"
            threshold = source["threshold"]
            seen_keys = set()
            for ups_name, vars_dict in multi_ups_data.items():
                duplicate_name = name_counts.get(ups_name, 0) > 1 or any(
                    existing.get("name", existing_name) == ups_name
                    and existing.get("source_key") != source["key"]
                    for existing_name, existing in state["ups_data"].items()
                )
                state_key = f"{source['key']}/{ups_name}" if duplicate_name else ups_name
                existing_key = next((
                    existing_name
                    for existing_name, existing in state["ups_data"].items()
                    if existing.get("source_key") == source["key"]
                    and existing.get("name", existing_name) == ups_name
                ), None)
                if existing_key and existing_key != state_key:
                    ups_state = state["ups_data"].pop(existing_key)
                    state["ups_data"][state_key] = ups_state
                elif state_key in state["ups_data"]:
                    ups_state = state["ups_data"][state_key]
                else:
                    ups_state = {"alert_sent": False, "is_ob": False, "ob_start_time": None, "min_charge": 100}
                    state["ups_data"][state_key] = ups_state

                was_stale = ups_state.get("online") is False
                ups_state["name"] = ups_name
                ups_state["source_id"] = source_id
                ups_state["source_key"] = source["key"]
                ups_state["source"] = source_label
                ups_state["status"] = vars_dict.get("ups.status", "UNKNOWN")
                ups_state["charge"] = int(float(vars_dict.get("battery.charge", 0)))
                ups_state["runtime_mins"] = int(float(vars_dict.get("battery.runtime", 0))) // 60
                ups_state["online"] = True
                ups_state["last_check"] = datetime.now().strftime("%Y-%m-%d %I:%M:%S %p")
                seen_keys.add(state_key)
                
                if "OB" in ups_state["status"]:
                    if not ups_state["is_ob"]:
                        ups_state["is_ob"] = True
                        ups_state["ob_start_time"] = datetime.now()
                        ups_state["min_charge"] = ups_state["charge"]
                    else:
                        if ups_state["charge"] < ups_state["min_charge"]:
                            ups_state["min_charge"] = ups_state["charge"]

                    if ups_state["runtime_mins"] <= threshold and not ups_state["alert_sent"]:
                        send_pushover(title=f"⚠️ CRITICAL: {ups_name} Low!", message=f"UPS '{ups_name}' on battery, {ups_state['runtime_mins']} mins left.", priority=1)
                        ups_state["alert_sent"] = True

                elif "OL" in ups_state["status"]:
                    if ups_state["is_ob"] and ups_state["ob_start_time"]:
                        if not was_stale:
                            elapsed = (datetime.now() - ups_state["ob_start_time"]).total_seconds() / 60
                            hist = load_history()
                            hist["ups"].append({
                                "ups_name": ups_name, "start": ups_state["ob_start_time"].strftime(HISTORY_TIMESTAMP_FORMAT),
                                "end": datetime.now().strftime(HISTORY_TIMESTAMP_FORMAT), "duration_mins": int(elapsed), "min_charge": ups_state["min_charge"]
                            })
                            save_history(hist)
                            if ups_state["alert_sent"]:
                                send_pushover(title=f"🔌 UPS {ups_name} Restored", message="Back on grid power.", priority=0)
                        ups_state["is_ob"] = False
                        ups_state["ob_start_time"] = None
                    ups_state["alert_sent"] = False

            return seen_keys

        for source in sources:
            if source["data"] is None:
                for ups_state in state["ups_data"].values():
                    if ups_state.get("source_key") == source["key"]:
                        ups_state["online"] = False
                continue

            seen_keys = process_data(source["data"], source)
            for state_key, ups_state in state["ups_data"].items():
                if ups_state.get("source_key") == source["key"] and state_key not in seen_keys:
                    ups_state["online"] = False

        state["nut_last_check"] = datetime.now().strftime("%I:%M:%S %p")
        state["nut_error"] = " | ".join(errors) if errors else None
        publish_mqtt_status()
        
        for _ in range(30):
            if (app_config.get("nut_host") != c_host1 or app_config.get("nut_host_2") != c_host2 or
                app_config.get("nut_port") != c_port1 or app_config.get("nut_port_2") != c_port2 or
                app_config.get("nut_ups_names") != c_names1 or app_config.get("nut_ups_names_2") != c_names2):
                break
            time.sleep(1)

def poll_gp_outages():
    while True:
        url = app_config.get("kubra_url")
        map_url = app_config.get("map_url")
        zip_c = app_config.get("zip_code")
        thresh = app_config.get("threshold_mins", 45)
        company = app_config.get("company_name", "Utility")

        if not url and map_url and zip_c:
            if not state.get("discovery_failed"):
                state["last_check"] = "🔍 Discovering API..."
                discovered = auto_discover_api(map_url, zip_c)
                if discovered:
                    app_config["kubra_url"] = discovered
                    save_config(app_config)
                    url = discovered
                    state["last_check"] = "API Discovered! Starting poll..."
                    state["discovery_failed"] = False
                else:
                    state["error_msg"] = "Auto-discovery failed. Please enter the Outage API JSON URL manually."
                    state["last_check"] = "Failed"
                    state["discovery_failed"] = True
        
        if url and zip_c:
            try:
                req = requests.get(url, timeout=10)
                
                if req.status_code == 404 and map_url:
                    state["last_check"] = "🔧 Auto-Healing Link..."
                    logging.warning("API returned 404. Attempting auto-heal...")
                    discovered = auto_discover_api(map_url, zip_c)
                    if discovered:
                        app_config["kubra_url"] = discovered
                        save_config(app_config)
                        url = discovered
                        req = requests.get(url, timeout=10)
                        logging.info(f"✅ Successfully auto-healed API to: {url}")
                        state["discovery_failed"] = False
                    else:
                        state["discovery_failed"] = True
                        raise ValueError("Auto-heal failed. Map website structure might have changed.")
                        
                req.raise_for_status()
                report_data = req.json()
                state["last_check"] = datetime.now().strftime("%I:%M %p")
                state["error_msg"] = None
                affected = 0
                etr_found = "Unavailable"
                
                if "areas" in report_data:
                    for area in report_data.get("areas", []):
                        area_name = str(area.get("name", area.get("id", "")))
                        if zip_c in area_name:
                            cust_a = area.get("cust_a", 0)
                            affected = int(cust_a.get("val", 0)) if isinstance(cust_a, dict) else int(cust_a)
                            raw_etr = area.get("etr", "Unavailable")
                            etr_found = raw_etr.get("val", "Unavailable") if isinstance(raw_etr, dict) else str(raw_etr)
                            if not etr_found or etr_found.lower() == "none": etr_found = "Unavailable"
                            break
                            
                elif "zips" in report_data:
                    for z in report_data.get("zips", []):
                        if str(z.get("zipCode", "")) == zip_c:
                            affected = int(z.get("custOutPlan", 0)) + int(z.get("custOutUnplan", 0))
                            raw_etr = z.get("etr", z.get("estimatedTimeOfRestoration", "Unavailable"))
                            etr_found = raw_etr.get("val", "Unavailable") if isinstance(raw_etr, dict) else str(raw_etr)
                            if not etr_found or etr_found.lower() == "none": etr_found = "Unavailable"
                            break

                state["customers_affected"] = affected
                state["etr"] = etr_found

                if affected > 0:
                    if not state["is_outage"]:
                        state["is_outage"] = True
                        state["outage_start_time"] = datetime.now()
                        state["outage_max_affected"] = affected
                        state["alert_sent"] = False
                    else:
                        if affected > state["outage_max_affected"]:
                            state["outage_max_affected"] = affected
                    
                    elapsed = (datetime.now() - state["outage_start_time"]).total_seconds() / 60
                    if elapsed >= thresh and not state["alert_sent"]:
                        msg = f"Power out in {zip_c} for >{thresh} mins.\nAffected: {affected}\nEst. Restoration: {etr_found}"
                        send_pushover(title=f"🚨 {company} Outage Alert", message=msg, include_map=True)
                        state["alert_sent"] = True
                else:
                    if state["is_outage"]:
                        elapsed = (datetime.now() - state["outage_start_time"]).total_seconds() / 60
                        hist = load_history()
                        hist["grid"].append({
                            "company": company, "zip": zip_c, "start": state["outage_start_time"].strftime(HISTORY_TIMESTAMP_FORMAT),
                            "end": datetime.now().strftime(HISTORY_TIMESTAMP_FORMAT), "duration_mins": int(elapsed), "max_affected": state["outage_max_affected"]
                        })
                        save_history(hist)

                        msg = f"Restored in {zip_c}!\nOutage lasted {int(elapsed)} mins."
                        send_pushover(title=f"✅ {company} Power Restored", message=msg, priority=0)
                        
                    state["is_outage"] = False
                    state["outage_start_time"] = None
                    state["alert_sent"] = False
                    state["etr"] = "Unavailable"
            except Exception as e:
                state["error_msg"] = str(e)
                logging.error(f"API Error: {e}")

        publish_mqtt_status()

        for _ in range(300): 
            if app_config.get("kubra_url") != url or app_config.get("zip_code") != zip_c: break
            time.sleep(1)

if __name__ == "__main__":
    threading.Thread(target=poll_gp_outages, daemon=True).start()
    threading.Thread(target=poll_nut, daemon=True).start()
    threading.Thread(target=poll_watchdog, daemon=True).start()
    threading.Thread(target=poll_snmp, daemon=True).start()
    threading.Thread(target=mqtt_heartbeat_loop, daemon=True).start()
    threading.Thread(target=tailscale_update_monitor_loop, daemon=True).start()
    threading.Thread(target=poll_ha_mains, daemon=True).start()
    app.run(host="0.0.0.0", port=8080)