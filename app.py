#!/usr/bin/env python3
"""
kiosX - Flask Backend & Web-UI zur Kiosk-Konfiguration fuer Ubuntu Server Mini-PCs.
"""

from __future__ import annotations

import atexit
import copy
import ctypes
import ctypes.util
from datetime import datetime, timedelta
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)

app = Flask(__name__)

REPO_DIR = Path(__file__).resolve().parent
VERSION_FILE = REPO_DIR / "VERSION"
CONFIG_PATH = Path(os.environ.get("KIOSX_CONFIG", "/etc/kiosk/config.json"))
WALLPAPER_PATH = Path(os.environ.get("KIOSX_WALLPAPER", "/etc/kiosk/wallpaper.jpg"))
APPLY_SCRIPT = Path(os.environ.get("KIOSX_APPLY_SCRIPT", "/opt/kiosX/kiosk-apply.sh"))
OVERLAY_SCRIPT = REPO_DIR / "kiosk-overlay.py"
JUKEBOX_INSTALL_SCRIPT = REPO_DIR / "apps" / "jukebox-install.sh"
JUKEBOX_INSTALL_LOG = Path("/tmp/kiosx-jukebox-install.log")
SET_HOSTNAME_SCRIPT = REPO_DIR / "scripts" / "set-hostname.sh"
PENDING_HOSTNAME_PATH = CONFIG_PATH.parent / ".pending-hostname"
TAILSCALE_CTL_SCRIPT = REPO_DIR / "scripts" / "tailscale-ctl.sh"
PENDING_TAILSCALE_PATH = CONFIG_PATH.parent / ".pending-tailscale"
TAILSCALE_LOGIN_LOG = Path("/tmp/kiosx-tailscale-login.log")
NETWORK_CTL_SCRIPT = REPO_DIR / "scripts" / "network-ctl.sh"
PENDING_NETWORK_PATH = CONFIG_PATH.parent / ".pending-network"
NETWORK_STATE_PATH = CONFIG_PATH.parent / "network-state.json"
WIFI_SCAN_PATH = Path("/tmp/kiosx-wifi-scan.json")
WIFI_CONF_PATH = REPO_DIR / "wifi.conf"
SECRET_KEY_PATH = CONFIG_PATH.parent / ".flask_secret"
LISTEN_HOST = os.environ.get("KIOSX_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("KIOSX_PORT", "8080"))
SERVICE_NAME = "kiosk-ui.service"

DEFAULT_LAN_PIN = "050477"
TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")

_UPDATE_LOCK = threading.Lock()
_TAILSCALE_LOCK = threading.Lock()
_NETWORK_LOCK = threading.Lock()
_PREVIEW_LOCK = threading.Lock()
_PREVIEW_CACHE: dict[str, Any] = {"ts": 0.0, "max_dim": 0, "data": b"", "size": ""}
_IDENTIFY_LOCK = threading.Lock()
_IDENTIFY_TIMER: threading.Timer | None = None
_LOGIN_LOCK = threading.Lock()
_LOGIN_FAILS: dict[str, list[float]] = {}
_LOGIN_LOCKOUT: dict[str, float] = {}


def _load_or_create_secret_key() -> str:
    for candidate in (SECRET_KEY_PATH, Path(tempfile.gettempdir()) / f"kiosx-secret-{os.getuid()}"):
        try:
            if candidate.is_file():
                val = candidate.read_text(encoding="utf-8").strip()
                if len(val) >= 32:
                    return val
            candidate.parent.mkdir(parents=True, exist_ok=True)
            val = secrets.token_hex(32)
            fd = os.open(str(candidate), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(val + "\n")
            return val
        except OSError:
            continue
    return secrets.token_hex(32)


app.secret_key = _load_or_create_secret_key()
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=8)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024 * 1024  # 2 GB fuer Video-Uploads

DEFAULT_WALLPAPER_URL = (
    "https://images.unsplash.com/photo-1493606278519-11aa9f86e40a"
    "?auto=format&fit=crop&w=1920&q=85"
)
DEVICE_ID_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
DEVICE_ID_LENGTH = 4
MAX_WALLPAPER_BYTES = 15 * 1024 * 1024  # 15 MB

VALID_KIOSK_MODES = ("website", "jukebox", "video")
VALID_VIDEO_FITS = ("contain", "cover")
VALID_VIDEO_TRANSITIONS = ("fade", "none")
VIDEO_ALLOWED_EXTS = (".mp4", ".m4v", ".webm", ".mov", ".mkv", ".avi", ".ogv")
IMAGE_ALLOWED_EXTS = (".jpg", ".jpeg", ".png", ".webp")
BROWSER_NATIVE_VIDEO_CODECS = ("h264", "vp8", "vp9", "av1")
BROWSER_NATIVE_AUDIO_CODECS = ("aac", "mp3", "opus", "vorbis", "flac", "pcm_s16le", "")
BROWSER_NATIVE_CONTAINERS = (".mp4", ".m4v", ".webm")
VALID_DISPLAY_ROTATIONS = ("normal", "right", "inverted", "left")
VALID_SECONDARY_MODES = ("off", "right", "left", "mirror")
VALID_TOUCH_ROTATIONS = ("auto", "90", "180", "270")
VALID_SCHEDULE_SCOPES = ("both", "separate")
VALID_SCHEDULE_PRESETS = ("inhouse", "messe", "custom")
DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_LABELS_DE = {
    "mon": "Mo",
    "tue": "Di",
    "wed": "Mi",
    "thu": "Do",
    "fri": "Fr",
    "sat": "Sa",
    "sun": "So",
}
DEFAULT_TIMEZONE = "Europe/Vienna"

SCHEDULE_PRESETS: dict[str, dict[str, dict[str, Any]]] = {
    "inhouse": {
        "mon": {"enabled": True, "start": "07:15", "end": "16:45"},
        "tue": {"enabled": True, "start": "07:15", "end": "16:45"},
        "wed": {"enabled": True, "start": "07:15", "end": "16:45"},
        "thu": {"enabled": True, "start": "07:15", "end": "16:45"},
        "fri": {"enabled": True, "start": "07:15", "end": "12:15"},
        "sat": {"enabled": False, "start": "08:00", "end": "18:00"},
        "sun": {"enabled": False, "start": "08:00", "end": "18:00"},
    },
    "messe": {
        "mon": {"enabled": True, "start": "08:00", "end": "18:00"},
        "tue": {"enabled": True, "start": "08:00", "end": "18:00"},
        "wed": {"enabled": True, "start": "08:00", "end": "18:00"},
        "thu": {"enabled": True, "start": "08:00", "end": "18:00"},
        "fri": {"enabled": True, "start": "08:00", "end": "18:00"},
        "sat": {"enabled": True, "start": "08:00", "end": "18:00"},
        "sun": {"enabled": True, "start": "08:00", "end": "18:00"},
    },
}


def make_default_schedule() -> dict[str, Any]:
    return {
        "enabled": False,
        "timezone": DEFAULT_TIMEZONE,
        "scope": "both",
        "primary": {
            "preset": "inhouse",
            "days": copy.deepcopy(SCHEDULE_PRESETS["inhouse"]),
        },
        "secondary": {
            "preset": "inhouse",
            "days": copy.deepcopy(SCHEDULE_PRESETS["inhouse"]),
        },
    }


TOUCH_NAME_REGEX = re.compile(
    r"(touch|goodix|elan|egalax|ilitek|wacom|ft54|gt9|elo|3m|sis|atmel|"
    r"weida|multitouch|digitizer|pen|eeti|sitronix|novatek|chicony|hid-over-i2c)",
    re.IGNORECASE,
)

DEFAULT_CONFIG: dict[str, Any] = {
    "device_id": "",
    "mode": "website",
    "url": "https://example.com",
    "splash_seconds": 15,
    "wallpaper_url": DEFAULT_WALLPAPER_URL,
    "gesture_enabled": True,
    "auth": {
        "lan_pin": DEFAULT_LAN_PIN,
    },
    "apps": {
        "jukebox": {
            "repo_url": "https://github.com/teletom/party-jukebox.git",
            "install_dir": "/opt/party-jukebox",
            "music_dir": "/srv/musik",
            "port": 8000,
        },
        "video": {
            "media_dir": "/srv/videos",
            "muted": False,
            "fit": "contain",
            "shuffle": False,
            "transition": "fade",
            "image_duration_sec": 10,
            "auto_transcode": True,
            "playlist": [],
        },
    },
    "display": {
        "primary_output": "",
        "resolution": "auto",
        "rotation": "normal",
        "secondary_output": "",
        "secondary_mode": "off",
    },
    "touch": {
        "device": "",
        "rotation": "auto",
    },
    "audio": {
        "card": "",
        "profile": "",
        "volume": 75,
    },
    "schedule": make_default_schedule(),
}


# ---------------------------------------------------------------------------
# Umgebungs- und Prozess-Helfer
# ---------------------------------------------------------------------------
def build_runtime_env() -> dict[str, str]:
    """Erstellt die Prozessumgebung fuer X11- und PipeWire-Kommandos."""
    env = os.environ.copy()
    uid = os.getuid()
    home = str(Path.home())
    xdg_runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"

    env["LC_ALL"] = "C"
    env["DISPLAY"] = env.get("DISPLAY") or ":0"
    env["XAUTHORITY"] = env.get("XAUTHORITY") or str(Path(home) / ".Xauthority")
    env["XDG_RUNTIME_DIR"] = xdg_runtime
    env["PULSE_RUNTIME_PATH"] = env.get("PULSE_RUNTIME_PATH") or str(Path(xdg_runtime) / "pulse")
    return env


def run_cmd(cmd: list[str], timeout: int = 8) -> subprocess.CompletedProcess[str]:
    """Fuehrt einen Systembefehl mit X11/PipeWire-Umgebung sicher aus."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=build_runtime_env(),
        check=False,
    )


def get_runtime_dir() -> Path:
    """Gibt ein beschreibbares Laufzeitverzeichnis fuer PID-Dateien zurueck."""
    xdg = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if xdg.is_dir() and os.access(xdg, os.W_OK):
        return xdg
    return Path(tempfile.gettempdir())


def get_touch_test_pid_file() -> Path:
    return get_runtime_dir() / "kiosx-touch-test.pid"


def resolve_chromium_binary() -> str | None:
    """Ermittelt das installierte Chromium-Binary (apt oder Snap)."""
    for candidate in ("chromium", "/snap/bin/chromium", "chromium-browser"):
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def get_touch_test_profile_dir(chrome_bin: str) -> Path:
    """Liefert ein Snap-kompatibles Profilverzeichnis fuer das Touch-Test-Fenster."""
    real_bin = os.path.realpath(chrome_bin)
    is_snap = "/snap/" in chrome_bin or "/snap/" in real_bin or real_bin.endswith("/snap")
    if not is_snap and os.path.isfile(chrome_bin):
        try:
            with open(chrome_bin, "rb") as fh:
                head = fh.read(2048)
            if head.startswith(b"#!") and b"snap" in head:
                is_snap = True
        except OSError:
            pass

    if is_snap:
        profile = Path.home() / "snap" / "chromium" / "common" / "kiosx-touch-test"
    else:
        profile = get_runtime_dir() / "kiosx-touch-test-profile"
    profile.mkdir(parents=True, exist_ok=True)
    return profile


def generate_device_id(length: int = DEVICE_ID_LENGTH) -> str:
    """Erzeugt eine kurze, verwechslungssichere Kiosk-ID (ohne 0/O/1/I/L/U)."""
    return "".join(secrets.choice(DEVICE_ID_ALPHABET) for _ in range(length))


def normalize_device_id(raw: Any) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]", "", str(raw or "")).upper()
    if 2 <= len(cleaned) <= 12:
        return cleaned
    return ""


# ---------------------------------------------------------------------------
# Netzwerk-Erkennung (LAN, Tailscale, mDNS-Alias)
# ---------------------------------------------------------------------------
def get_network_addresses() -> dict[str, str]:
    """Ermittelt LAN-IP und Tailscale-IP ueber 'ip -4 addr' mit Socket-Fallback."""
    lan_ip = ""
    tailscale_ip = ""

    if shutil.which("ip"):
        try:
            res = run_cmd(["ip", "-4", "-o", "addr", "show", "scope", "global"], timeout=3)
            if res.returncode == 0:
                cgnat = ipaddress.ip_network("100.64.0.0/10")
                for line in res.stdout.splitlines():
                    parts = line.split()
                    if len(parts) < 4:
                        continue
                    iface = parts[1]
                    addr = parts[3].split("/")[0]
                    try:
                        ip_obj = ipaddress.ip_address(addr)
                    except ValueError:
                        continue
                    if iface.startswith("tailscale") or ip_obj in cgnat:
                        if not tailscale_ip:
                            tailscale_ip = addr
                    elif not iface.startswith(("docker", "br-", "veth", "virbr", "lxd")):
                        if not lan_ip:
                            lan_ip = addr
        except (subprocess.TimeoutExpired, OSError):
            pass

    if not lan_ip:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                cand = s.getsockname()[0]
                if not cand.startswith("100."):
                    lan_ip = cand
                elif not tailscale_ip:
                    tailscale_ip = cand
        except OSError:
            pass

    return {"lan_ip": lan_ip, "tailscale_ip": tailscale_ip}


class MdnsAliasManager:
    """Veroeffentlicht den kurzen mDNS-Alias kiosx-<id>.local ueber avahi-publish."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._current_alias: str = ""
        self._current_ip: str = ""
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not shutil.which("avahi-publish"):
            return
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="kiosx-mdns", daemon=True)
        self._thread.start()
        atexit.register(self.stop)

    def sync_now(self, device_id: str | None = None) -> None:
        if not shutil.which("avahi-publish"):
            return
        with self._lock:
            dev_id = normalize_device_id(device_id) if device_id else normalize_device_id(load_config().get("device_id"))
            if not dev_id:
                return
            alias = f"kiosx-{dev_id.lower()}.local"
            addrs = get_network_addresses()
            ip_addr = addrs["lan_ip"]
            if not ip_addr:
                return

            if (
                self._proc is not None
                and self._proc.poll() is None
                and self._current_alias == alias
                and self._current_ip == ip_addr
            ):
                return

            self._terminate_locked()
            try:
                self._proc = subprocess.Popen(
                    ["avahi-publish", "-a", "-R", alias, ip_addr],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._current_alias = alias
                self._current_ip = ip_addr
            except OSError:
                self._proc = None

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.sync_now()
            except Exception:
                pass
            self._stop_event.wait(30.0)

    def _terminate_locked(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
            self._current_alias = ""
            self._current_ip = ""

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            self._terminate_locked()


mdns_manager = MdnsAliasManager()


# ---------------------------------------------------------------------------
# Zeitplan-Steuerung fuer Monitor-Standby (DPMS / xrandr / Touch / Audio)
# ---------------------------------------------------------------------------
def _parse_hhmm(hhmm: str) -> int:
    h, m = hhmm.split(":", 1)
    return int(h) * 60 + int(m)


def _get_tz(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name or DEFAULT_TIMEZONE)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def is_schedule_active_at(plan: dict[str, Any], dt: datetime) -> bool:
    """Prueft, ob das Display laut Zeitplan zum Zeitpunkt dt (timezone-aware) aktiv sein soll."""
    days = plan.get("days") or {}
    weekday = dt.weekday()  # 0=mon..6=sun
    now_min = dt.hour * 60 + dt.minute

    today_cfg = days.get(DAY_KEYS[weekday]) or {}
    if today_cfg.get("enabled"):
        s_min = _parse_hhmm(today_cfg.get("start", "07:15"))
        e_min = _parse_hhmm(today_cfg.get("end", "16:45"))
        if s_min == e_min:
            return True
        if s_min < e_min:
            if s_min <= now_min < e_min:
                return True
        else:
            # Ueber Mitternacht (z. B. 22:00 bis 06:00)
            if now_min >= s_min:
                return True

    # Ueberhang von gestern (falls gestern ein Ueber-Mitternacht-Fenster aktiv war)
    prev_cfg = days.get(DAY_KEYS[(weekday - 1) % 7]) or {}
    if prev_cfg.get("enabled"):
        ps_min = _parse_hhmm(prev_cfg.get("start", "07:15"))
        pe_min = _parse_hhmm(prev_cfg.get("end", "16:45"))
        if ps_min > pe_min and now_min < pe_min:
            return True

    return False


def compute_next_change(plan: dict[str, Any], dt: datetime) -> dict[str, str] | None:
    """Berechnet den naechsten Zustandswechsel (EIN<->AUS) in den kommenden 7 Tagen."""
    current_active = is_schedule_active_at(plan, dt)
    days = plan.get("days") or {}
    tz = dt.tzinfo
    base_date = dt.date()

    candidates: list[datetime] = []
    for offset in range(0, 8):
        d_date = base_date + timedelta(days=offset)
        day_cfg = days.get(DAY_KEYS[d_date.weekday()]) or {}
        if not day_cfg.get("enabled"):
            continue
        s_min = _parse_hhmm(day_cfg.get("start", "07:15"))
        e_min = _parse_hhmm(day_cfg.get("end", "16:45"))
        if s_min == e_min:
            continue
        start_dt = datetime(d_date.year, d_date.month, d_date.day, s_min // 60, s_min % 60, tzinfo=tz)
        if s_min < e_min:
            end_dt = datetime(d_date.year, d_date.month, d_date.day, e_min // 60, e_min % 60, tzinfo=tz)
        else:
            next_date = d_date + timedelta(days=1)
            end_dt = datetime(next_date.year, next_date.month, next_date.day, e_min // 60, e_min % 60, tzinfo=tz)
        candidates.extend([start_dt, end_dt])

    # Eventuelles Ende eines Ueber-Mitternacht-Fensters von gestern
    y_date = base_date - timedelta(days=1)
    y_cfg = days.get(DAY_KEYS[y_date.weekday()]) or {}
    if y_cfg.get("enabled"):
        ys_min = _parse_hhmm(y_cfg.get("start", "07:15"))
        ye_min = _parse_hhmm(y_cfg.get("end", "16:45"))
        if ys_min > ye_min:
            candidates.append(datetime(base_date.year, base_date.month, base_date.day, ye_min // 60, ye_min % 60, tzinfo=tz))

    for cand in sorted(set(candidates)):
        if cand <= dt:
            continue
        next_active = is_schedule_active_at(plan, cand)
        if next_active != current_active:
            delta_days = (cand.date() - base_date).days
            if delta_days == 0:
                day_str = "Heute"
            elif delta_days == 1:
                day_str = "Morgen"
            else:
                day_str = DAY_LABELS_DE[DAY_KEYS[cand.weekday()]]
            return {
                "action": "on" if next_active else "off",
                "label": f"{'Aktiv' if next_active else 'Standby'} ab {day_str} {cand.strftime('%H:%M')}",
                "iso": cand.isoformat(),
            }
    return None


class DisplayScheduleManager:
    """Steuert Display-Standby (DPMS/xrandr), Touch-Sperre und Audio-Mute nach Zeitplan."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._override: dict[str, str | None] = {"primary": None, "secondary": None}
        self._applied_state: tuple[bool, bool, bool] | None = None  # (primary_on, secondary_on, all_off)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="kiosx-schedule", daemon=True)
        self._thread.start()
        atexit.register(self.stop)

    def stop(self) -> None:
        self._stop_event.set()
        self._wakeup.set()

    def _has_secondary(self, cfg: dict[str, Any]) -> bool:
        disp = cfg.get("display") or {}
        return bool(disp.get("secondary_output")) and disp.get("secondary_mode", "off") != "off"

    def evaluate(self, cfg: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
        sched = cfg.get("schedule") or make_default_schedule()
        tz = _get_tz(sched.get("timezone", DEFAULT_TIMEZONE))
        now_dt = now.astimezone(tz) if now is not None else datetime.now(tz)
        enabled = bool(sched.get("enabled", False))
        scope = sched.get("scope", "both")
        has_sec = self._has_secondary(cfg)

        p_plan = sched.get("primary") or {"preset": "inhouse", "days": SCHEDULE_PRESETS["inhouse"]}
        s_plan = sched.get("secondary") or p_plan

        if enabled:
            p_sched = is_schedule_active_at(p_plan, now_dt)
            s_sched = p_sched if scope == "both" else is_schedule_active_at(s_plan, now_dt)
            p_next = compute_next_change(p_plan, now_dt)
            s_next = p_next if scope == "both" else compute_next_change(s_plan, now_dt)
        else:
            p_sched = True
            s_sched = True
            p_next = None
            s_next = None

        with self._lock:
            ov_p = self._override["primary"]
            ov_s = self._override["secondary"]

        p_on = True if ov_p == "on" else (False if ov_p == "off" else p_sched)
        s_on = True if ov_s == "on" else (False if ov_s == "off" else s_sched)
        if not has_sec:
            s_on = False

        all_off = (not p_on) and (not has_sec or not s_on)
        if (ov_p == "off") or (has_sec and ov_s == "off"):
            power_mode = "standby"
        elif (not enabled) or (ov_p == "on"):
            power_mode = "always_on"
        else:
            power_mode = "schedule"

        return {
            "enabled": enabled,
            "power_mode": power_mode,
            "timezone": sched.get("timezone", DEFAULT_TIMEZONE),
            "local_time": now_dt.strftime("%H:%M"),
            "local_day": DAY_LABELS_DE[DAY_KEYS[now_dt.weekday()]],
            "scope": scope,
            "has_secondary": has_sec,
            "primary_preset": p_plan.get("preset", "inhouse"),
            "secondary_preset": s_plan.get("preset", "inhouse"),
            "primary_state": "on" if p_on else "standby",
            "secondary_state": ("on" if s_on else "standby") if has_sec else "disabled",
            "primary_on": p_on,
            "secondary_on": s_on,
            "all_off": all_off,
            "override": {"primary": ov_p, "secondary": ov_s},
            "override_active": (ov_p is not None) or (ov_s is not None),
            "next_change_primary": p_next["label"] if (p_next and power_mode == "schedule") else "",
            "next_change_secondary": (s_next["label"] if (s_next and power_mode == "schedule") else "") if has_sec else "",
        }

    def clear_overrides(self) -> None:
        with self._lock:
            self._override["primary"] = None
            self._override["secondary"] = None

    def set_override(self, action: str, target: str = "both") -> dict[str, Any]:
        val: str | None = None if action == "auto" else action
        with self._lock:
            if target in ("both", "primary"):
                self._override["primary"] = val
            if target in ("both", "secondary"):
                self._override["secondary"] = val
        return self.sync_now(force=True)

    def _ensure_x11_awake(self) -> None:
        """Schaltet Monitor ein und deaktiviert X11-DPMS & Bildschirmschoner vollstaendig."""
        if not shutil.which("xset"):
            return
        run_cmd(["xset", "dpms", "force", "on"], timeout=4)
        run_cmd(["xset", "dpms", "0", "0", "0"], timeout=4)
        run_cmd(["xset", "-dpms"], timeout=4)
        run_cmd(["xset", "s", "off"], timeout=4)
        run_cmd(["xset", "s", "noblank"], timeout=4)
        run_cmd(["xset", "s", "reset"], timeout=4)

    def _guard_dpms_disabled(self) -> None:
        """Prueft leichtgewichtig via 'xset q', ob DPMS/Blanking versehentlich wieder aktiv ist."""
        if not shutil.which("xset"):
            return
        res = run_cmd(["xset", "q"], timeout=3)
        if res.returncode != 0:
            return
        out = res.stdout
        if (
            "DPMS is Enabled" in out
            or "Monitor is Off" in out
            or "Monitor is in Standby" in out
            or "Monitor is in Suspend" in out
        ):
            self._ensure_x11_awake()

    def _set_touch_enabled(self, cfg: dict[str, Any], enabled: bool) -> None:
        touch_dev = (cfg.get("touch") or {}).get("device", "").strip()
        if not touch_dev or not shutil.which("xinput"):
            return
        ids: list[str] = []
        if touch_dev.isdigit():
            ids = [touch_dev]
        else:
            res = run_cmd(["xinput", "list"], timeout=4)
            if res.returncode == 0:
                line_re = re.compile(r"^(.*?)\s+id=(\d+)\s+\[(?:slave\s+pointer|floating\s+slave)\b")
                for line in res.stdout.splitlines():
                    m = line_re.search(line)
                    if not m:
                        continue
                    cleaned = re.sub(r"^[\s\u223c\u239c\u23a1\u23a2\u23a3\u21b3│├└─~]+", "", m.group(1)).strip()
                    if cleaned == touch_dev:
                        ids.append(m.group(2))
        cmd_op = "enable" if enabled else "disable"
        for dev_id in ids:
            run_cmd(["xinput", cmd_op, dev_id], timeout=4)

    def _set_audio_muted(self, muted: bool) -> None:
        if not shutil.which("pactl"):
            return
        flag = "1" if muted else "0"
        run_cmd(["pactl", "set-sink-mute", "@DEFAULT_SINK@", flag], timeout=4)
        if muted:
            # Alle aktiven Sinks stummschalten, damit kein Ton waehrend Standby laeuft
            res = run_cmd(["pactl", "list", "short", "sinks"], timeout=4)
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.split()
                    if len(parts) >= 2:
                        run_cmd(["pactl", "set-sink-mute", parts[1], "1"], timeout=3)

    def _run_apply_script(self, force_off_primary: bool = False, force_off_secondary: bool = False, force_mute: bool = False) -> tuple[bool, str, list[str]]:
        if not APPLY_SCRIPT.is_file():
            return True, "", [f"Apply-Skript nicht gefunden: {APPLY_SCRIPT}"]
        env = build_runtime_env()
        env["KIOSX_FORCE_OFF_PRIMARY"] = "1" if force_off_primary else "0"
        env["KIOSX_FORCE_OFF_SECONDARY"] = "1" if force_off_secondary else "0"
        env["KIOSX_FORCE_MUTE"] = "1" if force_mute else "0"
        try:
            res = subprocess.run(
                ["/usr/bin/env", "bash", str(APPLY_SCRIPT)],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
                check=False,
            )
            combined = "\n".join(part for part in (res.stdout.strip(), res.stderr.strip()) if part)
            warnings = [
                line for line in combined.splitlines() if "[kiosX WARN]" in line or "[kiosX ERROR]" in line
            ]
            return res.returncode == 0, combined, warnings
        except (subprocess.TimeoutExpired, OSError) as exc:
            return False, "", [f"Fehler bei kiosk-apply.sh: {exc}"]

    def sync_now(self, cfg: dict[str, Any] | None = None, force: bool = False) -> dict[str, Any]:
        cfg = cfg or load_config(ensure_id=False)
        status = self.evaluate(cfg)
        target_tuple = (status["primary_on"], status["secondary_on"], status["all_off"])

        with self._lock:
            prev_tuple = self._applied_state
            state_changed = (prev_tuple != target_tuple)

        apply_ok = True
        apply_output = ""
        warnings: list[str] = []

        # Im Modus 'Immer ein' (Zeitplan aus, kein Override, kein force): nur leichtgewichtig DPMS-Aus absichern
        if not status["enabled"] and not status["override_active"] and not force:
            self._guard_dpms_disabled()
            with self._lock:
                self._applied_state = target_tuple
            return {"status": status, "apply_ok": True, "output": "", "warnings": []}

        # 1) Komplett-Standby (alle aktiven Displays AUS)
        if status["all_off"]:
            if state_changed or force:
                self._set_touch_enabled(cfg, False)
                self._set_audio_muted(True)
            # DPMS-Standby setzen / im Standby periodisch absichern
            if shutil.which("xset"):
                run_cmd(["xset", "+dpms"], timeout=4)
                run_cmd(["xset", "dpms", "0", "0", "0"], timeout=4)
                run_cmd(["xset", "dpms", "force", "off"], timeout=4)
            with self._lock:
                self._applied_state = target_tuple
            return {"status": status, "apply_ok": True, "output": "Standby (DPMS off, Touch aus, Audio stumm)", "warnings": []}

        # 2) Mindestens ein Display EIN (Modus 'Immer ein' oder aktive Zeitplan-Phase)
        if state_changed or force:
            waking_from_dpms = prev_tuple is not None and prev_tuple[2]
            self._ensure_x11_awake()
            if waking_from_dpms:
                # Kurz warten, bis HDMI/DP-Monitor EDID nach Standby wieder meldet
                time.sleep(1.0)

            # Beim Einschalten IMMER kiosk-apply.sh ausfuehren -> stellt Aufloesung,
            # Drehung, Wallpaper, Touch (enable + map + Matrix) und Audio (unmute + Vol) wieder her!
            apply_ok, apply_output, warnings = self._run_apply_script(
                force_off_primary=not status["primary_on"],
                force_off_secondary=status["has_secondary"] and not status["secondary_on"],
                force_mute=False,
            )
            # Nach xrandr nochmals DPMS/Screensaver explizit aus (manche Treiber setzen Timer bei xrandr zurueck)
            self._ensure_x11_awake()
            with self._lock:
                self._applied_state = target_tuple
        else:
            # Im Hintergrund absichern, dass DPMS/Blanking nicht von alleine wieder anspringt
            self._guard_dpms_disabled()

        return {"status": status, "apply_ok": apply_ok, "output": apply_output, "warnings": warnings}

    def trigger_wakeup(self) -> None:
        self._wakeup.set()

    def _loop(self) -> None:
        # Beim Dienststart kurz warten, bis X11 ggf. bereit ist
        self._wakeup.wait(3.0)
        while not self._stop_event.is_set():
            self._wakeup.clear()
            try:
                cfg = load_config(ensure_id=False)
                self.sync_now(cfg=cfg, force=False)
            except Exception:
                pass
            self._wakeup.wait(20.0)


schedule_manager = DisplayScheduleManager()


# ---------------------------------------------------------------------------
# Konfiguration laden, validieren & atomar speichern
# ---------------------------------------------------------------------------
def merge_defaults(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    if isinstance(raw.get("device_id"), str):
        cfg["device_id"] = normalize_device_id(raw["device_id"])

    mode_val = str(raw.get("mode") or "").strip().lower()
    if mode_val in VALID_KIOSK_MODES:
        cfg["mode"] = mode_val

    if isinstance(raw.get("url"), str) and raw["url"].strip():
        cfg["url"] = raw["url"].strip()

    raw_apps = raw.get("apps")
    if isinstance(raw_apps, dict):
        raw_jb = raw_apps.get("jukebox")
        if isinstance(raw_jb, dict):
            jb_cfg = cfg["apps"]["jukebox"]
            for key in ("repo_url", "install_dir", "music_dir"):
                if isinstance(raw_jb.get(key), str) and raw_jb[key].strip():
                    jb_cfg[key] = raw_jb[key].strip()
            if "port" in raw_jb and raw_jb["port"] is not None:
                try:
                    jb_cfg["port"] = max(1024, min(65535, int(raw_jb["port"])))
                except (TypeError, ValueError):
                    jb_cfg["port"] = 8000

        raw_vid = raw_apps.get("video")
        if isinstance(raw_vid, dict):
            vid_cfg = cfg["apps"]["video"]
            if isinstance(raw_vid.get("media_dir"), str) and raw_vid["media_dir"].strip():
                vid_cfg["media_dir"] = raw_vid["media_dir"].strip()
            for bkey in ("muted", "shuffle", "auto_transcode"):
                if bkey in raw_vid and raw_vid[bkey] is not None:
                    vid_cfg[bkey] = bool(raw_vid[bkey])
            fit_val = str(raw_vid.get("fit") or "").strip().lower()
            if fit_val in VALID_VIDEO_FITS:
                vid_cfg["fit"] = fit_val
            tr_val = str(raw_vid.get("transition") or "").strip().lower()
            if tr_val in VALID_VIDEO_TRANSITIONS:
                vid_cfg["transition"] = tr_val
            if "image_duration_sec" in raw_vid and raw_vid["image_duration_sec"] is not None:
                try:
                    vid_cfg["image_duration_sec"] = max(2, min(600, int(raw_vid["image_duration_sec"])))
                except (TypeError, ValueError):
                    vid_cfg["image_duration_sec"] = 10
            if isinstance(raw_vid.get("playlist"), list):
                cleaned_pl: list[dict[str, Any]] = []
                for entry in raw_vid["playlist"]:
                    if not isinstance(entry, dict):
                        continue
                    fname = os.path.basename(str(entry.get("filename") or "").strip())
                    item_id = str(entry.get("id") or "").strip()
                    if not fname or not item_id:
                        continue
                    cleaned_pl.append(
                        {
                            "id": item_id,
                            "filename": fname,
                            "title": str(entry.get("title") or fname).strip()[:120] or fname,
                            "type": "image" if str(entry.get("type") or "").lower() == "image" else "video",
                            "enabled": bool(entry.get("enabled", True)),
                            "duration_sec": float(entry.get("duration_sec") or 0.0),
                            "resolution": str(entry.get("resolution") or "").strip(),
                            "size_bytes": int(entry.get("size_bytes") or 0),
                            "codec": str(entry.get("codec") or "").strip(),
                            "status": str(entry.get("status") or "ready").strip(),
                            "error": str(entry.get("error") or "").strip(),
                        }
                    )
                vid_cfg["playlist"] = cleaned_pl

    if "splash_seconds" in raw and raw["splash_seconds"] is not None:
        try:
            cfg["splash_seconds"] = max(0, min(120, int(raw["splash_seconds"])))
        except (TypeError, ValueError):
            cfg["splash_seconds"] = 15

    if "wallpaper_url" in raw and raw["wallpaper_url"] is not None:
        cfg["wallpaper_url"] = str(raw["wallpaper_url"]).strip()

    if "gesture_enabled" in raw and raw["gesture_enabled"] is not None:
        cfg["gesture_enabled"] = bool(raw["gesture_enabled"])

    raw_auth = raw.get("auth")
    if isinstance(raw_auth, dict):
        pin_val = str(raw_auth.get("lan_pin") or "").strip()
        if pin_val:
            cfg["auth"]["lan_pin"] = pin_val

    for section in ("display", "touch", "audio"):
        sub = raw.get(section)
        if isinstance(sub, dict):
            for key in cfg[section]:
                if key in sub and sub[key] is not None:
                    cfg[section][key] = sub[key]

    # Legacy touch.rotation == "0" sauber auf "auto" mappen
    touch_rot = str(cfg["touch"]["rotation"]).strip().lower()
    cfg["touch"]["rotation"] = "auto" if touch_rot in ("", "0", "auto") else touch_rot

    try:
        cfg["audio"]["volume"] = max(0, min(100, int(cfg["audio"]["volume"])))
    except (TypeError, ValueError):
        cfg["audio"]["volume"] = 75

    # Zeitplan-Sektion sanft zusammenfuehren
    raw_sched = raw.get("schedule")
    if isinstance(raw_sched, dict):
        sched = cfg["schedule"]
        if "enabled" in raw_sched:
            sched["enabled"] = bool(raw_sched["enabled"])
        tz_val = str(raw_sched.get("timezone") or "").strip()
        if tz_val:
            sched["timezone"] = tz_val
        scope_val = str(raw_sched.get("scope") or "").strip().lower()
        if scope_val in VALID_SCHEDULE_SCOPES:
            sched["scope"] = scope_val

        for target in ("primary", "secondary"):
            raw_plan = raw_sched.get(target)
            if not isinstance(raw_plan, dict):
                continue
            preset = str(raw_plan.get("preset") or "inhouse").strip().lower()
            if preset not in VALID_SCHEDULE_PRESETS:
                preset = "custom"
            sched[target]["preset"] = preset
            if preset in SCHEDULE_PRESETS and not isinstance(raw_plan.get("days"), dict):
                sched[target]["days"] = copy.deepcopy(SCHEDULE_PRESETS[preset])
            elif isinstance(raw_plan.get("days"), dict):
                base_days = copy.deepcopy(
                    SCHEDULE_PRESETS.get(preset, SCHEDULE_PRESETS["inhouse"])
                )
                for day_key in DAY_KEYS:
                    d_raw = raw_plan["days"].get(day_key)
                    if isinstance(d_raw, dict):
                        if "enabled" in d_raw:
                            base_days[day_key]["enabled"] = bool(d_raw["enabled"])
                        if isinstance(d_raw.get("start"), str) and re.match(r"^\d{2}:\d{2}$", d_raw["start"].strip()):
                            base_days[day_key]["start"] = d_raw["start"].strip()
                        if isinstance(d_raw.get("end"), str) and re.match(r"^\d{2}:\d{2}$", d_raw["end"].strip()):
                            base_days[day_key]["end"] = d_raw["end"].strip()
                sched[target]["days"] = base_days

    return cfg


def load_config(ensure_id: bool = True) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    loaded_from_disk = False
    try:
        if CONFIG_PATH.is_file():
            with CONFIG_PATH.open("r", encoding="utf-8") as fh:
                cfg = merge_defaults(json.load(fh))
                loaded_from_disk = True
    except (OSError, json.JSONDecodeError):
        pass

    if ensure_id and not cfg["device_id"]:
        cfg["device_id"] = generate_device_id()
        if loaded_from_disk or os.access(CONFIG_PATH.parent, os.W_OK):
            try:
                save_config_atomic(cfg)
            except OSError:
                pass
    return cfg


def _validate_http_url(url: str, allow_file: bool = True) -> tuple[str | None, str | None]:
    url = url.strip()
    if not url:
        return "", None
    allowed_re = r"^(https?://|file://)" if allow_file else r"^https?://"
    if not re.match(allowed_re, url, re.IGNORECASE):
        if "://" in url or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d+(/|$))", url):
            allowed_txt = "http://, https:// oder file://" if allow_file else "http:// oder https://"
            return None, f"Nur {allowed_txt} URLs sind zulaessig."
        url = f"https://{url}"
    return url, None


def validate_and_normalize_payload(
    payload: dict[str, Any],
    existing_config: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(payload, dict):
        return None, "Ungueltiges Anfrageformat (JSON-Objekt erwartet)."

    cfg = merge_defaults(payload)

    # Kiosk-ID validieren oder bestehende behalten / generieren
    raw_id = payload.get("device_id")
    if raw_id is not None and str(raw_id).strip():
        norm_id = normalize_device_id(raw_id)
        if not norm_id:
            return None, "Kiosk-ID muss aus 2 bis 12 Buchstaben/Zahlen bestehen."
        cfg["device_id"] = norm_id
    else:
        fallback_id = (existing_config or {}).get("device_id") or generate_device_id()
        cfg["device_id"] = normalize_device_id(fallback_id) or generate_device_id()

    url, url_err = _validate_http_url(cfg["url"], allow_file=True)
    if url_err or not url:
        return None, url_err or "Bitte eine gueltige Kiosk-URL angeben."
    cfg["url"] = url

    # Start-Anzeige Dauer (0 = deaktiviert, 1..120 Sekunden)
    try:
        splash_sec = int(payload.get("splash_seconds", cfg["splash_seconds"]))
        cfg["splash_seconds"] = max(0, min(120, splash_sec))
    except (TypeError, ValueError):
        return None, "Start-Anzeige-Dauer muss eine Zahl zwischen 0 und 120 Sekunden sein."

    # Optionales Hintergrundbild (leer = Standard / kein Download)
    wp_raw = str(payload.get("wallpaper_url", cfg["wallpaper_url"]) or "").strip()
    if wp_raw:
        wp_url, wp_err = _validate_http_url(wp_raw, allow_file=False)
        if wp_err:
            return None, f"Hintergrundbild-URL: {wp_err}"
        cfg["wallpaper_url"] = wp_url or ""
    else:
        cfg["wallpaper_url"] = ""

    disp = cfg["display"]
    disp["primary_output"] = str(disp.get("primary_output", "")).strip()
    disp["resolution"] = str(disp.get("resolution", "auto")).strip() or "auto"
    if disp["resolution"] != "auto" and not re.match(r"^\d+x\d+$", disp["resolution"]):
        return None, f"Ungueltige Aufloesung: {disp['resolution']}"

    if disp["rotation"] not in VALID_DISPLAY_ROTATIONS:
        return None, f"Ungueltige Display-Drehung: {disp['rotation']}"

    disp["secondary_output"] = str(disp.get("secondary_output", "")).strip()
    if disp["secondary_mode"] not in VALID_SECONDARY_MODES:
        return None, f"Ungueltiger Zweitdisplay-Modus: {disp['secondary_mode']}"

    if disp["secondary_output"] and disp["secondary_output"] == disp["primary_output"]:
        disp["secondary_output"] = ""
        disp["secondary_mode"] = "off"

    touch = cfg["touch"]
    touch["device"] = str(touch.get("device", "")).strip()
    touch_rot = str(touch.get("rotation", "auto")).strip().lower()
    if touch_rot == "0":
        touch_rot = "auto"
    if touch_rot not in VALID_TOUCH_ROTATIONS:
        return None, f"Ungueltige Touch-Korrektur: {touch_rot}"
    touch["rotation"] = touch_rot

    audio = cfg["audio"]
    audio["card"] = str(audio.get("card", "")).strip()
    audio["profile"] = str(audio.get("profile", "")).strip()
    try:
        audio["volume"] = max(0, min(100, int(audio.get("volume", 75))))
    except (TypeError, ValueError):
        return None, "Lautstaerke muss eine Zahl zwischen 0 und 100 sein."

    # Zeitplan validieren (wenn im Payload vorhanden; sonst bestehenden beibehalten)
    if "schedule" not in payload and existing_config and isinstance(existing_config.get("schedule"), dict):
        cfg["schedule"] = merge_defaults({"schedule": existing_config["schedule"]})["schedule"]
    else:
        sched = cfg["schedule"]
        tz_name = str(sched.get("timezone") or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
        try:
            ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            return None, f"Unbekannte Zeitzone: {tz_name}"
        sched["timezone"] = tz_name

        if sched.get("scope") not in VALID_SCHEDULE_SCOPES:
            return None, f"Ungueltiger Zeitplan-Bereich: {sched.get('scope')}"

        for target in ("primary", "secondary"):
            plan = sched[target]
            preset = str(plan.get("preset") or "inhouse").strip().lower()
            if preset not in VALID_SCHEDULE_PRESETS:
                return None, f"Ungueltige Zeitplan-Vorlage: {preset}"
            plan["preset"] = preset
            days = plan.get("days")
            if not isinstance(days, dict):
                return None, f"Fehlende Wochentage im Zeitplan ({target})."
            for day_key in DAY_KEYS:
                d = days.get(day_key)
                if not isinstance(d, dict):
                    return None, f"Fehlender Tag '{day_key}' im Zeitplan."
                d["enabled"] = bool(d.get("enabled", False))
                for field in ("start", "end"):
                    val = str(d.get(field, "")).strip()
                    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", val):
                        return None, f"Ungueltige Uhrzeit ({DAY_LABELS_DE[day_key]} {field}): '{val}'"
                    d[field] = val

    # Kiosk-Modus & App-Konfiguration (z. B. Party-Jukebox) validieren
    if "mode" in payload:
        mode_val = str(payload.get("mode") or "website").strip().lower()
        if mode_val not in VALID_KIOSK_MODES:
            return None, f"Ungueltiger Kiosk-Modus: {mode_val}"
        cfg["mode"] = mode_val
    elif existing_config and existing_config.get("mode") in VALID_KIOSK_MODES:
        cfg["mode"] = existing_config["mode"]

    if "apps" not in payload and existing_config and isinstance(existing_config.get("apps"), dict):
        cfg["apps"] = merge_defaults({"apps": existing_config["apps"]})["apps"]
    else:
        jb_cfg = cfg["apps"]["jukebox"]
        jb_dir = str(jb_cfg.get("install_dir") or "/opt/party-jukebox").strip()
        if not jb_dir.startswith(("/opt/", "/srv/", "/home/")):
            return None, "Jukebox-Installationspfad muss unter /opt/, /srv/ oder /home/ liegen."
        jb_cfg["install_dir"] = jb_dir

        music_dir = str(jb_cfg.get("music_dir") or "/srv/musik").strip()
        if not music_dir.startswith("/"):
            return None, "Musikordner muss ein absoluter Pfad sein (z. B. /srv/musik)."
        jb_cfg["music_dir"] = music_dir

        try:
            jb_port = int(jb_cfg.get("port", 8000))
            if not (1024 <= jb_port <= 65535) or jb_port == LISTEN_PORT:
                return None, f"Jukebox-Port muss zwischen 1024 und 65535 liegen (und != {LISTEN_PORT})."
            jb_cfg["port"] = jb_port
        except (TypeError, ValueError):
            return None, "Jukebox-Port muss eine gueltige Portnummer sein."

        # Video-App-Konfiguration validieren (bestehende Playlist behalten, falls nicht im Payload)
        vid_cfg = cfg["apps"]["video"]
        raw_apps_in = payload.get("apps") if isinstance(payload.get("apps"), dict) else {}
        raw_vid_in = raw_apps_in.get("video") if isinstance(raw_apps_in.get("video"), dict) else {}
        existing_vid = ((existing_config or {}).get("apps") or {}).get("video") or {}
        if "playlist" not in raw_vid_in and isinstance(existing_vid.get("playlist"), list):
            vid_cfg["playlist"] = copy.deepcopy(existing_vid["playlist"])

        media_dir = str(vid_cfg.get("media_dir") or "/srv/videos").strip()
        if not media_dir.startswith("/"):
            return None, "Video-Ordner muss ein absoluter Pfad sein (z. B. /srv/videos)."
        vid_cfg["media_dir"] = media_dir

        if vid_cfg.get("fit") not in VALID_VIDEO_FITS:
            vid_cfg["fit"] = "contain"
        if vid_cfg.get("transition") not in VALID_VIDEO_TRANSITIONS:
            vid_cfg["transition"] = "fade"
        try:
            vid_cfg["image_duration_sec"] = max(2, min(600, int(vid_cfg.get("image_duration_sec", 10))))
        except (TypeError, ValueError):
            vid_cfg["image_duration_sec"] = 10

    # Touch-Geste (Z-Muster) & LAN-PIN validieren
    if "gesture_enabled" in payload:
        cfg["gesture_enabled"] = bool(payload.get("gesture_enabled"))
    elif existing_config and "gesture_enabled" in existing_config:
        cfg["gesture_enabled"] = bool(existing_config["gesture_enabled"])

    raw_auth = payload.get("auth")
    if isinstance(raw_auth, dict) and "lan_pin" in raw_auth:
        pin_val = str(raw_auth.get("lan_pin") or "").strip()
        if pin_val:
            if len(pin_val) < 4 or len(pin_val) > 32:
                return None, "Zugangscode muss zwischen 4 und 32 Zeichen lang sein."
            cfg["auth"]["lan_pin"] = pin_val
        elif existing_config and isinstance(existing_config.get("auth"), dict):
            cfg["auth"]["lan_pin"] = str(existing_config["auth"].get("lan_pin") or DEFAULT_LAN_PIN)
    elif existing_config and isinstance(existing_config.get("auth"), dict):
        cfg["auth"]["lan_pin"] = str(existing_config["auth"].get("lan_pin") or DEFAULT_LAN_PIN)

    return cfg, None


def save_config_atomic(cfg: dict[str, Any]) -> None:
    """Schreibt /etc/kiosk/config.json atomar ueber eine temporaere Datei im selben Verzeichnis."""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(CONFIG_PATH.parent),
            prefix=".config.json.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            json.dump(cfg, tmp_file, indent=2, ensure_ascii=False)
            tmp_file.write("\n")
            tmp_file.flush()
            os.fsync(tmp_file.fileno())

        try:
            os.chmod(tmp_path, 0o664)
        except OSError:
            pass
        os.replace(tmp_path, CONFIG_PATH)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def download_wallpaper_atomic(url: str) -> tuple[bool, str | None]:
    """Laedt das Hintergrundbild sicher herunter und speichert es atomar nach WALLPAPER_PATH."""
    if not url:
        return True, None

    req = urllib.request.Request(
        url,
        headers={"User-Agent": "kiosX/1.0 (+https://github.com/teletom/kiosX)"},
    )
    tmp_path: str | None = None
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = resp.read(MAX_WALLPAPER_BYTES + 1)
            if len(data) > MAX_WALLPAPER_BYTES:
                return False, "Hintergrundbild ist groesser als 15 MB."
            if len(data) < 32:
                return False, "Heruntergeladene Datei ist leer oder ungueltig."

            # Einfache Magic-Byte-Pruefung fuer JPEG / PNG / WebP / GIF
            is_image = (
                data.startswith(b"\xff\xd8\xff")
                or data.startswith(b"\x89PNG\r\n\x1a\n")
                or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
                or data.startswith((b"GIF87a", b"GIF89a"))
            )
            if not is_image:
                return False, "URL liefert kein gueltiges Bildformat (JPEG, PNG oder WebP erwartet)."

        WALLPAPER_PATH.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(WALLPAPER_PATH.parent),
            prefix=".wallpaper.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())

        try:
            os.chmod(tmp_path, 0o664)
        except OSError:
            pass
        os.replace(tmp_path, WALLPAPER_PATH)
        tmp_path = None
        return True, None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, f"Hintergrundbild konnte nicht geladen werden: {exc}"
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Dynamische Hardware-Erkennung (xrandr, xinput, pactl)
# ---------------------------------------------------------------------------
def get_displays() -> dict[str, Any]:
    """Liest verbundene Monitore und unterstuetzte Aufloesungen via xrandr --query."""
    if not shutil.which("xrandr"):
        return {"available": False, "error": "xrandr ist nicht installiert.", "displays": []}

    try:
        res = run_cmd(["xrandr", "--query"], timeout=6)
    except subprocess.TimeoutExpired:
        return {"available": False, "error": "Zeitueberschreitung bei xrandr.", "displays": []}
    except OSError as exc:
        return {"available": False, "error": str(exc), "displays": []}

    if res.returncode != 0:
        err_msg = (res.stderr or res.stdout).strip() or "X11-Session nicht erreichbar."
        return {"available": False, "error": err_msg, "displays": []}

    displays: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    header_re = re.compile(r"^(\S+)\s+(connected|disconnected)\b(.*)$")
    mode_re = re.compile(r"^\s+(\d+x\d+)\s+(.*)$")
    geom_rot_re = re.compile(
        r"\b(\d+x\d+)\+\d+\+\d+\s*(normal|left|right|inverted)?\s*\("
    )

    for line in res.stdout.splitlines():
        m_header = header_re.match(line)
        if m_header:
            name, state, rest = m_header.groups()
            if state == "connected":
                is_primary = " primary " in f" {rest} "
                cur_mode = ""
                cur_rot = "normal"
                m_gr = geom_rot_re.search(rest)
                if m_gr:
                    cur_mode = m_gr.group(1) or ""
                    cur_rot = m_gr.group(2) or "normal"
                current = {
                    "name": name,
                    "primary": is_primary,
                    "current_mode": cur_mode,
                    "current_rotation": cur_rot,
                    "resolutions": [],
                }
                displays.append(current)
            else:
                current = None
            continue

        if current is not None:
            m_mode = mode_re.match(line)
            if m_mode:
                mode_str, flags = m_mode.groups()
                if mode_str not in current["resolutions"]:
                    current["resolutions"].append(mode_str)
                if "*" in flags and not current["current_mode"]:
                    current["current_mode"] = mode_str
            elif line and not line[0].isspace():
                current = None

    return {"available": True, "error": None, "displays": displays}


def get_touch_devices() -> dict[str, Any]:
    """Liest verfuegbare Pointer-/Touch-Eingabegeraete via xinput list."""
    if not shutil.which("xinput"):
        return {"available": False, "error": "xinput ist nicht installiert.", "devices": []}

    try:
        res = run_cmd(["xinput", "list"], timeout=6)
    except subprocess.TimeoutExpired:
        return {"available": False, "error": "Zeitueberschreitung bei xinput.", "devices": []}
    except OSError as exc:
        return {"available": False, "error": str(exc), "devices": []}

    if res.returncode != 0:
        err_msg = (res.stderr or res.stdout).strip() or "X11-Session fuer xinput nicht erreichbar."
        return {"available": False, "error": err_msg, "devices": []}

    devices: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    line_re = re.compile(r"^(.*?)\s+id=(\d+)\s+\[(slave\s+pointer|floating\s+slave)\b")

    for raw_line in res.stdout.splitlines():
        m = line_re.search(raw_line)
        if not m:
            continue
        raw_name, dev_id, kind = m.group(1), int(m.group(2)), m.group(3)
        name = re.sub(r"^[\s\u223c\u239c\u23a1\u23a2\u23a3\u21b3│├└─~]+", "", raw_name).strip()
        if not name or "XTEST" in name.upper():
            continue
        if name in seen_names:
            continue
        seen_names.add(name)
        devices.append(
            {
                "id": dev_id,
                "name": name,
                "is_touch": bool(TOUCH_NAME_REGEX.search(name)),
                "disabled": kind.startswith("floating"),
            }
        )

    devices.sort(key=lambda d: (not d["is_touch"], d["name"].lower()))
    return {"available": True, "error": None, "devices": devices}


def _classify_audio_profile(name: str, description: str) -> str:
    combined = f"{name} {description}".lower()
    if "hdmi" in combined or "displayport" in combined:
        return "HDMI / DisplayPort"
    if "analog" in combined or "line" in combined or "headphone" in combined or "speaker" in combined:
        return "Analog / Klinke"
    if "iec958" in combined or "spdif" in combined:
        return "Digital (S/PDIF)"
    return "Ausgang"


def get_audio_cards() -> dict[str, Any]:
    """Liest Soundkarten und verfuegbare Ausgabe-Profile (HDMI vs. Analog) via pactl list cards."""
    if not shutil.which("pactl"):
        return {"available": False, "error": "pactl ist nicht installiert.", "cards": []}

    try:
        res = run_cmd(["pactl", "list", "cards"], timeout=6)
    except subprocess.TimeoutExpired:
        return {"available": False, "error": "Zeitueberschreitung bei pactl.", "cards": []}
    except OSError as exc:
        return {"available": False, "error": str(exc), "cards": []}

    if res.returncode != 0:
        err_msg = (res.stderr or res.stdout).strip() or "PipeWire/PulseAudio nicht erreichbar."
        return {"available": False, "error": err_msg, "cards": []}

    cards: list[dict[str, Any]] = []
    blocks = re.split(r"(?m)^Card #\d+\s*$", res.stdout)

    for block in blocks:
        if not block.strip():
            continue

        name_m = re.search(r"(?m)^\s*Name:\s*(.+)$", block)
        if not name_m:
            continue
        card_name = name_m.group(1).strip()

        desc_m = re.search(r'(?m)^\s*device\.description\s*=\s*"([^"]+)"', block)
        alsa_m = re.search(r'(?m)^\s*alsa\.card_name\s*=\s*"([^"]+)"', block)
        description = (
            (desc_m.group(1).strip() if desc_m else "")
            or (alsa_m.group(1).strip() if alsa_m else "")
            or card_name
        )

        active_m = re.search(r"(?m)^\s*Active Profile:\s*(.+)$", block)
        active_profile = active_m.group(1).strip() if active_m else ""

        profiles: list[dict[str, Any]] = []
        in_profiles = False
        for line in block.splitlines():
            stripped = line.strip()
            if re.match(r"^\tProfiles:\s*$", line) or stripped == "Profiles:":
                in_profiles = True
                continue
            if in_profiles:
                if line.startswith("\t") and not line.startswith("\t\t") and stripped.endswith(":"):
                    break
                if stripped.startswith("Active Profile:") or stripped.startswith("Ports:"):
                    break
                if ": " not in stripped:
                    continue

                prof_key, rest = stripped.split(": ", 1)
                prof_key = prof_key.strip()
                if prof_key == "off":
                    continue

                sinks_m = re.search(r"sinks:\s*(\d+)", rest)
                sinks_count = int(sinks_m.group(1)) if sinks_m else 0
                if sinks_count == 0 and "output:" not in prof_key:
                    continue

                avail_m = re.search(r"available:\s*(yes|no|unknown)", rest, re.IGNORECASE)
                available = (avail_m.group(1).lower() != "no") if avail_m else True

                prof_desc = re.sub(r"\s*\(sinks:.*\)$", "", rest).strip() or prof_key
                kind = _classify_audio_profile(prof_key, prof_desc)
                profiles.append(
                    {
                        "name": prof_key,
                        "description": prof_desc,
                        "kind": kind,
                        "available": available,
                    }
                )

        cards.append(
            {
                "name": card_name,
                "description": description,
                "active_profile": active_profile,
                "profiles": profiles,
            }
        )

    return {"available": True, "error": None, "cards": cards}


# ---------------------------------------------------------------------------
# Touch-Test, Browser-Steuerung & QR-Code
# ---------------------------------------------------------------------------
def is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        stat_path = Path(f"/proc/{pid}/stat")
        if stat_path.is_file():
            content = stat_path.read_text(encoding="utf-8", errors="ignore")
            rparen = content.rfind(")")
            if rparen != -1:
                state = content[rparen + 2 : rparen + 3]
                if state == "Z":
                    return False
        return True
    except OSError:
        return False


def get_touch_test_pid() -> int | None:
    pid_file = get_touch_test_pid_file()
    if not pid_file.is_file():
        return None
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pid_file.unlink(missing_ok=True)
        return None

    if is_pid_alive(pid):
        return pid
    pid_file.unlink(missing_ok=True)
    return None


def stop_touch_test() -> bool:
    """Beendet das aktive Touch-Test-Vollbildfenster sauber."""
    pid_file = get_touch_test_pid_file()
    pid = get_touch_test_pid()
    stopped = False

    if pid is not None:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

        for _ in range(15):
            if not is_pid_alive(pid):
                break
            time.sleep(0.1)

        if is_pid_alive(pid):
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except OSError:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        stopped = True

    try:
        run_cmd(["pkill", "-f", "kiosx-touch-test"], timeout=3)
    except OSError:
        pass

    pid_file.unlink(missing_ok=True)
    return stopped


def _clear_chromium_singleton_locks(profile_dir: Path) -> None:
    """Entfernt verwaiste Chromium Singleton*-Locks (z. B. nach Hostname-Wechsel oder Klonen)."""
    for fname in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        try:
            (profile_dir / fname).unlink(missing_ok=True)
        except OSError:
            pass


def start_touch_test() -> tuple[bool, str]:
    """Oeffnet die Touch-Test-Vollbildansicht auf dem Kiosk-Bildschirm."""
    chrome_bin = resolve_chromium_binary()
    if not chrome_bin:
        return False, "Chromium ist nicht installiert."

    if shutil.which("xset"):
        check = run_cmd(["xset", "q"], timeout=4)
        if check.returncode != 0:
            return False, "Keine aktive X11-Session unter DISPLAY=:0 erreichbar."

    stop_touch_test()
    profile_dir = get_touch_test_profile_dir(chrome_bin)
    _clear_chromium_singleton_locks(profile_dir)
    test_url = f"http://127.0.0.1:{LISTEN_PORT}/touch-test-view"

    cmd = [
        chrome_bin,
        "--kiosk",
        f"--user-data-dir={profile_dir}",
        "--lang=de-AT",
        "--accept-lang=de-AT,de,en",
        "--disable-features=Translate,TranslateUI",
        "--noerrdialogs",
        "--disable-infobars",
        "--no-first-run",
        "--overscroll-history-navigation=0",
        "--disable-pinch",
        "--start-fullscreen",
        "--new-window",
        test_url,
    ]

    try:
        proc = subprocess.Popen(
            cmd,
            env=build_runtime_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return False, f"Touch-Test konnte nicht gestartet werden: {exc}"

    get_touch_test_pid_file().write_text(str(proc.pid), encoding="utf-8")
    return True, "Touch-Testansicht wurde im Vollbild geoeffnet."


def is_browser_running() -> bool:
    """Prueft, ob ein Chromium-Kiosk-Prozess aktiv ist."""
    try:
        res = run_cmd(["pgrep", "-f", "kiosx-(profile|chromium)"], timeout=3)
        if res.returncode == 0:
            return True
        res2 = run_cmd(["pgrep", "-x", "chromium|chrome"], timeout=3)
        return res2.returncode == 0
    except OSError:
        return False


def run_git(args: list[str], timeout: int = 15) -> subprocess.CompletedProcess[str]:
    """Fuehrt einen Git-Befehl im Repository nicht-interaktiv aus."""
    env = build_runtime_env()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", "-C", str(REPO_DIR), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def get_version_info() -> dict[str, str]:
    """Liest Versionsnummer aus VERSION sowie lokalen Git-Commit und Branch."""
    version = "0.0.0"
    try:
        if VERSION_FILE.is_file():
            raw = VERSION_FILE.read_text(encoding="utf-8").strip()
            if raw:
                version = raw
    except OSError:
        pass

    commit = ""
    branch = ""
    commit_date = ""
    if shutil.which("git") and (REPO_DIR / ".git").exists():
        try:
            r1 = run_git(["rev-parse", "--short", "HEAD"], timeout=4)
            if r1.returncode == 0:
                commit = r1.stdout.strip()
            r2 = run_git(["rev-parse", "--abbrev-ref", "HEAD"], timeout=4)
            if r2.returncode == 0:
                branch = r2.stdout.strip()
            r3 = run_git(["log", "-1", "--format=%cs"], timeout=4)
            if r3.returncode == 0:
                commit_date = r3.stdout.strip()
        except (subprocess.TimeoutExpired, OSError):
            pass

    display = f"v{version}" + (f" ({commit})" if commit else "")
    return {
        "version": version,
        "commit": commit,
        "branch": branch or "main",
        "commit_date": commit_date,
        "display": display,
    }


def get_effective_target_url(cfg: dict[str, Any]) -> str:
    """Liefert je nach aktivem Kiosk-Modus die effektive Ziel-URL fuer Chromium und /splash."""
    mode = cfg.get("mode", "website")
    if mode == "jukebox":
        jb_port = int(((cfg.get("apps") or {}).get("jukebox") or {}).get("port", 8000))
        return f"http://127.0.0.1:{jb_port}/"
    if mode == "video":
        return f"http://127.0.0.1:{LISTEN_PORT}/video-player"
    return str(cfg.get("url") or "https://example.com")


def restart_kiosk_browser_now() -> bool:
    """Beendet den laufenden Haupt-Chromium-Kiosk sauber, sodass der Watchdog ihn neu startet."""
    stop_touch_test()
    (get_runtime_dir() / "kiosx-browser.paused").unlink(missing_ok=True)

    patterns = ["kiosx-profile", "kiosx-chromium"]
    signalled = False
    for pattern in patterns:
        res = run_cmd(["pkill", "-TERM", "-f", pattern], timeout=4)
        if res.returncode == 0:
            signalled = True

    if not signalled:
        uid = str(os.getuid())
        for proc_name in ("chromium", "chromium-browser", "chrome"):
            res = run_cmd(["pkill", "-TERM", "-u", uid, "-x", proc_name], timeout=4)
            if res.returncode == 0:
                signalled = True

    if signalled:
        time.sleep(1.0)
        for pattern in patterns:
            run_cmd(["pkill", "-KILL", "-f", pattern], timeout=3)
    return signalled


def get_kiosk_browser_profile_dirs() -> list[Path]:
    """Liefert vorhandene Haupt-Kiosk-Chromium-Profilverzeichnisse (Snap & natives apt)."""
    candidates = [
        Path.home() / "snap" / "chromium" / "common" / "kiosx-profile",
        Path.home() / ".config" / "kiosx-chromium",
    ]
    return [p for p in candidates if p.is_dir()]


def _path_size_bytes(path: Path) -> int:
    total = 0
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            for root, _dirs, files in os.walk(path):
                for f in files:
                    fp = Path(root) / f
                    try:
                        if not fp.is_symlink():
                            total += fp.stat().st_size
                    except OSError:
                        pass
    except OSError:
        pass
    return total


def clear_kiosk_browser_cache(full_reset: bool = False) -> dict[str, Any]:
    """Stoppt Chromium kurz, leert Cache (oder gesamtes Profil) und startet sauber neu."""
    stop_touch_test()
    pause_flag = get_runtime_dir() / "kiosx-browser.paused"
    patterns = ["kiosx-profile", "kiosx-chromium"]

    freed_bytes = 0
    cleared_items = 0
    errors: list[str] = []

    try:
        # Watchdog kurz pausieren, damit Chromium nicht waehrend dem Loeschen neu startet
        try:
            pause_flag.write_text("clear-cache\n", encoding="utf-8")
        except OSError:
            pass

        for pattern in patterns:
            run_cmd(["pkill", "-TERM", "-f", pattern], timeout=4)

        # Kurz warten, bis der Haupt-Chromium-Prozess beendet ist
        for _ in range(15):
            still_up = any(run_cmd(["pgrep", "-f", p], timeout=2).returncode == 0 for p in patterns)
            if not still_up:
                break
            time.sleep(0.2)

        for pattern in patterns:
            run_cmd(["pkill", "-KILL", "-f", pattern], timeout=3)
        time.sleep(0.2)

        cache_subpaths = (
            Path("Default") / "Cache",
            Path("Default") / "Code Cache",
            Path("Default") / "GPUCache",
            Path("Default") / "DawnGraphiteCache",
            Path("Default") / "DawnWebGPUCache",
            Path("Default") / "Service Worker" / "CacheStorage",
            Path("Default") / "Service Worker" / "ScriptCache",
            Path("GrShaderCache"),
            Path("ShaderCache"),
            Path("GraphiteDawnCache"),
            Path("Crash Reports"),
        )

        for prof_dir in get_kiosk_browser_profile_dirs():
            _clear_chromium_singleton_locks(prof_dir)
            if full_reset:
                for child in list(prof_dir.iterdir()):
                    freed_bytes += _path_size_bytes(child)
                    try:
                        if child.is_dir() and not child.is_symlink():
                            shutil.rmtree(child, ignore_errors=False)
                        else:
                            child.unlink(missing_ok=True)
                        cleared_items += 1
                    except OSError as exc:
                        errors.append(f"{child.name}: {exc}")
            else:
                for rel in cache_subpaths:
                    target = prof_dir / rel
                    if target.exists() or target.is_symlink():
                        freed_bytes += _path_size_bytes(target)
                        try:
                            if target.is_dir() and not target.is_symlink():
                                shutil.rmtree(target, ignore_errors=False)
                            else:
                                target.unlink(missing_ok=True)
                            cleared_items += 1
                        except OSError as exc:
                            errors.append(f"{rel}: {exc}")
    finally:
        # Watchdog sofort wieder freigeben -> startet Chromium sauber neu
        pause_flag.unlink(missing_ok=True)

    return {
        "ok": len(errors) == 0,
        "full_reset": full_reset,
        "cleared_items": cleared_items,
        "freed_bytes": freed_bytes,
        "freed_mb": round(freed_bytes / (1024 * 1024), 1),
        "errors": errors,
    }


def _detect_x11_root_size() -> str | None:
    """Ermittelt die aktuelle X11-Root-Aufloesung (z. B. 1080x1920) ueber xrandr."""
    if not shutil.which("xrandr"):
        return None
    res = run_cmd(["xrandr", "--query"], timeout=4)
    if res.returncode != 0:
        return None
    m = re.search(r"current\s+(\d+)\s*x\s*(\d+)", res.stdout)
    if not m:
        return None
    return f"{m.group(1)}x{m.group(2)}"


def capture_screen_preview_jpeg(max_dim: int = 960) -> tuple[bytes | None, str, str]:
    """Erstellt ein skaliertes JPEG-Bild vom laufenden X11-Display (:0).

    Rueckgabe: (jpeg_bytes | None, screen_size_str, error_msg)
    """
    max_dim = max(320, min(1920, int(max_dim)))
    now = time.monotonic()
    with _PREVIEW_LOCK:
        if (
            _PREVIEW_CACHE["data"]
            and _PREVIEW_CACHE["max_dim"] == max_dim
            and (now - _PREVIEW_CACHE["ts"]) < 0.6
        ):
            return _PREVIEW_CACHE["data"], _PREVIEW_CACHE["size"], ""

        env = build_runtime_env()
        display_name = env.get("DISPLAY", ":0")
        screen_size = _detect_x11_root_size()
        if not screen_size:
            return None, "", "Keine aktive X11-Session unter DISPLAY=:0 erreichbar."

        jpeg_bytes: bytes | None = None
        last_err = ""

        # Methode 1 (bevorzugt): ffmpeg x11grab direkt als JPEG in den Speicher (skaliert, keine Temp-Datei)
        ffmpeg_bin = shutil.which("ffmpeg")
        if ffmpeg_bin:
            vf = f"scale='min({max_dim},iw)':'min({max_dim},ih)':force_original_aspect_ratio=decrease"
            cmd = [
                ffmpeg_bin,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "x11grab",
                "-video_size",
                screen_size,
                "-i",
                display_name,
                "-frames:v",
                "1",
                "-vf",
                vf,
                "-q:v",
                "6",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-",
            ]
            try:
                proc = subprocess.run(cmd, env=env, capture_output=True, timeout=6, check=False)
                if proc.returncode == 0 and proc.stdout.startswith(b"\xff\xd8"):
                    jpeg_bytes = proc.stdout
                else:
                    last_err = (proc.stderr.decode("utf-8", errors="ignore") or "").strip()
            except Exception as exc:
                last_err = str(exc)

        # Methode 2 (Fallback): scrot (leichtgewichtiges X11-Tool)
        if jpeg_bytes is None and shutil.which("scrot"):
            tmp_path: str | None = None
            try:
                fd, tmp_path = tempfile.mkstemp(prefix="kiosx-preview-", suffix=".jpg")
                os.close(fd)
                res = subprocess.run(
                    ["scrot", "-o", "-q", "70", tmp_path],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=6,
                    check=False,
                )
                if res.returncode == 0 and os.path.isfile(tmp_path):
                    data = Path(tmp_path).read_bytes()
                    if data.startswith(b"\xff\xd8"):
                        jpeg_bytes = data
                else:
                    last_err = (res.stderr or res.stdout).strip() or last_err
            except Exception as exc:
                last_err = str(exc)
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

        if jpeg_bytes is None:
            if not ffmpeg_bin and not shutil.which("scrot"):
                return None, screen_size, "Weder ffmpeg noch scrot installiert (bitte 'sudo bash /opt/kiosX/install.sh --skip-netplan' ausfuehren)."
            return None, screen_size, f"Bildschirm-Aufnahme fehlgeschlagen: {last_err or 'unbekannter Fehler'}"

        _PREVIEW_CACHE.update(
            {
                "ts": time.monotonic(),
                "max_dim": max_dim,
                "data": jpeg_bytes,
                "size": screen_size,
            }
        )
        return jpeg_bytes, screen_size, ""


# ---------------------------------------------------------------------------
# App-Manager: Party-Jukebox (https://github.com/teletom/party-jukebox)
# ---------------------------------------------------------------------------
class JukeboxManager:
    """Verwaltet Installation, Status, Healthcheck, Steuerung & Logs von party-jukebox."""

    def __init__(self) -> None:
        self._install_lock = threading.Lock()
        self._install_state: str = "idle"  # idle | running | done | failed
        self._install_message: str = ""
        self._install_started_at: float = 0.0

    def _paths(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = cfg or load_config(ensure_id=False)
        jb = (cfg.get("apps") or {}).get("jukebox") or {}
        install_dir = Path(str(jb.get("install_dir") or "/opt/party-jukebox"))
        return {
            "repo_url": str(jb.get("repo_url") or "https://github.com/teletom/party-jukebox.git"),
            "install_dir": install_dir,
            "music_dir": str(jb.get("music_dir") or "/srv/musik"),
            "port": int(jb.get("port") or 8000),
            "cli": install_dir / "jukebox",
            "uvicorn": install_dir / ".venv" / "bin" / "uvicorn",
            "pid_file": install_dir / ".jukebox.pid",
            "log_file": install_dir / "jukebox.log",
            "jb_config": install_dir / "config.json",
        }

    def is_installed(self, cfg: dict[str, Any] | None = None) -> bool:
        p = self._paths(cfg)
        return p["cli"].is_file() and os.access(p["cli"], os.X_OK) and p["uvicorn"].is_file()

    def _find_pids(self, p: dict[str, Any]) -> list[int]:
        pids: list[int] = []
        if p["pid_file"].is_file():
            try:
                pid = int(p["pid_file"].read_text(encoding="utf-8").strip())
                if is_pid_alive(pid):
                    pids.append(pid)
            except (OSError, ValueError):
                pass
        res = run_cmd(["pgrep", "-f", "[u]vicorn app.main:app"], timeout=3)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                line = line.strip()
                if line.isdigit():
                    pid = int(line)
                    if pid not in pids and is_pid_alive(pid):
                        pids.append(pid)
        return pids

    def _fetch_health(self, port: int) -> dict[str, Any] | None:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2.0) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception:
            pass
        return None

    def get_status(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = cfg or load_config(ensure_id=False)
        p = self._paths(cfg)
        installed = self.is_installed(cfg)
        pids = self._find_pids(p) if installed else []
        running = len(pids) > 0
        uptime = ""
        if running:
            ps_res = run_cmd(["ps", "-o", "etime=", "-p", str(pids[0])], timeout=3)
            if ps_res.returncode == 0:
                uptime = ps_res.stdout.strip()

        health = self._fetch_health(p["port"]) if running else None
        commit = ""
        if installed and (p["install_dir"] / ".git").exists() and shutil.which("git"):
            g_res = subprocess.run(
                ["git", "-C", str(p["install_dir"]), "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if g_res.returncode == 0:
                commit = g_res.stdout.strip()

        addrs = get_network_addresses()
        host_ip = addrs["lan_ip"] or addrs["tailscale_ip"] or "127.0.0.1"
        jb_port = p["port"]

        with self._install_lock:
            inst_state = self._install_state
            inst_msg = self._install_message

        lib = (health or {}).get("library") or {}
        cli = (health or {}).get("clients") or {}
        scan = (health or {}).get("last_scan") or {}

        return {
            "installed": installed,
            "running": running,
            "healthy": health is not None,
            "pids": pids,
            "uptime": uptime,
            "commit": commit,
            "install_dir": str(p["install_dir"]),
            "music_dir": p["music_dir"],
            "active_music_dir": scan.get("music_dir") or p["music_dir"],
            "port": jb_port,
            "kiosk_url": f"http://{host_ip}:{jb_port}/",
            "guest_url": f"http://{host_ip}:{jb_port}/guest",
            "admin_url": f"http://{host_ip}:{jb_port}/admin",
            "library": {
                "total_tracks": lib.get("total_tracks", 0),
                "categories": len(lib.get("categories") or []),
                "basis_tracks": lib.get("basis_tracks", 0),
            },
            "clients": {
                "total": cli.get("total", 0),
                "kiosk": cli.get("kiosk", 0),
                "guest": cli.get("guest", 0),
                "admin": cli.get("admin", 0),
            },
            "install_state": inst_state,
            "install_message": inst_msg,
        }

    def sync_jukebox_config(self, cfg: dict[str, Any]) -> bool:
        """Schreibt music_dir & port in party-jukebox/config.json (behalt sonstige Einstellungen)."""
        p = self._paths(cfg)
        jb_cfg_path: Path = p["jb_config"]
        if not jb_cfg_path.parent.is_dir() or not os.access(jb_cfg_path.parent, os.W_OK):
            return False
        data: dict[str, Any] = {}
        if jb_cfg_path.is_file():
            try:
                data = json.loads(jb_cfg_path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        changed = (data.get("music_dir") != p["music_dir"]) or (int(data.get("port", 8000)) != p["port"])
        if not changed:
            return False
        data["music_dir"] = p["music_dir"]
        data["port"] = p["port"]
        data.setdefault("host", "0.0.0.0")
        tmp = jb_cfg_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(jb_cfg_path)
        return True

    def run_action(self, action: str, cfg: dict[str, Any] | None = None) -> tuple[bool, str]:
        cfg = cfg or load_config(ensure_id=False)
        p = self._paths(cfg)
        if not self.is_installed(cfg):
            return False, "Party-Jukebox ist noch nicht installiert."
        if action not in ("start", "stop", "restart"):
            return False, f"Unbekannte Jukebox-Aktion: {action}"

        if action in ("start", "restart"):
            try:
                self.sync_jukebox_config(cfg)
            except OSError:
                pass

        try:
            res = subprocess.run(
                [str(p["cli"]), action],
                capture_output=True,
                text=True,
                timeout=25,
                cwd=str(p["install_dir"]),
                env=build_runtime_env(),
                check=False,
            )
            out = "\n".join(part for part in (res.stdout.strip(), res.stderr.strip()) if part)
            if res.returncode != 0:
                return False, out or f"jukebox {action} fehlgeschlagen (Exit {res.returncode})."
            first_line = (res.stdout.strip().splitlines() or [f"Jukebox {action} ausgefuehrt."])[0]
            return True, first_line
        except subprocess.TimeoutExpired:
            return False, f"Zeitueberschreitung bei 'jukebox {action}'."
        except OSError as exc:
            return False, f"Fehler bei 'jukebox {action}': {exc}"

    def get_logs(self, cfg: dict[str, Any] | None = None, lines: int = 40) -> dict[str, Any]:
        p = self._paths(cfg)
        lines = max(1, min(500, int(lines)))
        log_file: Path = p["log_file"]
        if not log_file.is_file():
            return {"ok": True, "exists": False, "path": str(log_file), "content": "Noch keine Logdatei vorhanden."}
        try:
            all_lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
            tail_txt = "\n".join(all_lines[-lines:])
            return {"ok": True, "exists": True, "path": str(log_file), "content": tail_txt}
        except OSError as exc:
            return {"ok": False, "exists": True, "path": str(log_file), "content": f"Fehler beim Lesen: {exc}"}

    def start_install(self, cfg: dict[str, Any], activate_mode: bool = True, start_after: bool = True) -> tuple[bool, str]:
        with self._install_lock:
            if self._install_state == "running":
                return False, "Eine Party-Jukebox-Installation/Aktualisierung laeuft bereits."

        if not JUKEBOX_INSTALL_SCRIPT.is_file():
            return False, f"Installationsskript nicht gefunden: {JUKEBOX_INSTALL_SCRIPT}"

        # Sudoers-Berechtigung vorab pruefen (falls nicht als root)
        if os.geteuid() != 0:
            chk = subprocess.run(
                ["sudo", "-n", "-l", "/usr/bin/bash", str(JUKEBOX_INSTALL_SCRIPT)],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            if chk.returncode != 0:
                return (
                    False,
                    "Fehlende sudoers-Berechtigung fuer jukebox-install.sh – bitte einmal 'sudo bash /opt/kiosX/install.sh --skip-netplan' ausfuehren.",
                )
            cmd = ["sudo", "-n", "/usr/bin/bash", str(JUKEBOX_INSTALL_SCRIPT)]
        else:
            cmd = ["/usr/bin/bash", str(JUKEBOX_INSTALL_SCRIPT)]

        with self._install_lock:
            self._install_state = "running"
            self._install_message = "Installation / Aktualisierung der Party-Jukebox laeuft..."
            self._install_started_at = time.monotonic()

        def _worker() -> None:
            try:
                with JUKEBOX_INSTALL_LOG.open("w", encoding="utf-8") as lf:
                    lf.write("=== kiosX Party-Jukebox Installation ===\n")
                    lf.flush()
                    proc = subprocess.Popen(
                        cmd,
                        stdout=lf,
                        stderr=subprocess.STDOUT,
                        text=True,
                    )
                    rc = proc.wait(timeout=600)

                if rc != 0:
                    with self._install_lock:
                        self._install_state = "failed"
                        self._install_message = f"Installation fehlgeschlagen (Exit-Code {rc}) – siehe Log."
                    return

                latest_cfg = load_config(ensure_id=False)
                if activate_mode and latest_cfg.get("mode") != "jukebox":
                    latest_cfg["mode"] = "jukebox"
                    try:
                        save_config_atomic(latest_cfg)
                    except OSError:
                        pass

                msg = "Party-Jukebox erfolgreich installiert."
                if start_after:
                    ok_st, st_msg = self.run_action("restart" if self._find_pids(self._paths(latest_cfg)) else "start", latest_cfg)
                    with JUKEBOX_INSTALL_LOG.open("a", encoding="utf-8") as lf:
                        lf.write(f"\n[kiosX] Jukebox-Start: {st_msg}\n")
                    if ok_st:
                        msg = "Party-Jukebox installiert und gestartet – Kiosk-Browser wird geladen."
                        if latest_cfg.get("mode") == "jukebox":
                            restart_kiosk_browser_now()
                    else:
                        msg = f"Installiert, aber Start meldete Fehler: {st_msg}"

                with self._install_lock:
                    self._install_state = "done"
                    self._install_message = msg
            except Exception as exc:
                with JUKEBOX_INSTALL_LOG.open("a", encoding="utf-8") as lf:
                    lf.write(f"\n[kiosX ERROR] {exc}\n")
                with self._install_lock:
                    self._install_state = "failed"
                    self._install_message = f"Installationsfehler: {exc}"

        t = threading.Thread(target=_worker, name="kiosx-jukebox-install", daemon=True)
        t.start()
        return True, "Installation der Party-Jukebox wurde gestartet..."

    def get_install_log(self) -> dict[str, Any]:
        with self._install_lock:
            state = self._install_state
            msg = self._install_message
        content = ""
        if JUKEBOX_INSTALL_LOG.is_file():
            try:
                content = JUKEBOX_INSTALL_LOG.read_text(encoding="utf-8", errors="replace")[-16000:]
            except OSError:
                pass
        return {"ok": True, "state": state, "message": msg, "log": content}


jukebox_manager = JukeboxManager()


# ---------------------------------------------------------------------------
# App-Manager: Video- & Medien-Playlist (Dauerschleife in Chromium)
# ---------------------------------------------------------------------------
class VideoPlaylistManager:
    """Verwaltet Video-/Bild-Uploads, ffprobe-Analyse, H.264-Auto-Konvertierung & Live-Playlist."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._revision: int = 1
        self._cmd_seq: int = 0
        self._cmd_action: str = ""
        self._player_state: dict[str, Any] = {
            "item_id": "",
            "title": "",
            "index": -1,
            "total": 0,
            "paused": False,
            "standby": False,
            "updated_at": 0.0,
        }
        self._transcode_queue: list[tuple[str, str]] = []
        self._transcode_worker_running: bool = False

    def bump_revision(self) -> int:
        with self._lock:
            self._revision += 1
            return self._revision

    def send_control(self, action: str) -> dict[str, Any]:
        with self._lock:
            self._cmd_seq += 1
            self._cmd_action = action
            return {"cmd_seq": self._cmd_seq, "cmd_action": self._cmd_action}

    def update_player_state(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self._player_state = {
                "item_id": str(payload.get("item_id") or "")[:40],
                "title": str(payload.get("title") or "")[:120],
                "index": int(payload.get("index", -1)) if str(payload.get("index", "")).lstrip("-").isdigit() else -1,
                "total": max(0, int(payload.get("total", 0))) if str(payload.get("total", "")).isdigit() else 0,
                "paused": bool(payload.get("paused", False)),
                "standby": bool(payload.get("standby", False)),
                "updated_at": time.time(),
            }

    def get_media_dir(self, cfg: dict[str, Any] | None = None) -> Path:
        cfg = cfg or load_config(ensure_id=False)
        vid = (cfg.get("apps") or {}).get("video") or {}
        return Path(str(vid.get("media_dir") or "/srv/videos"))

    def ensure_media_dir(self, cfg: dict[str, Any] | None = None) -> tuple[Path | None, str | None]:
        mdir = self.get_media_dir(cfg)
        try:
            mdir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return None, f"Video-Ordner '{mdir}' konnte nicht erstellt werden ({exc}). Bitte einmal 'sudo bash /opt/kiosX/install.sh --skip-netplan' ausfuehren."
        if not os.access(mdir, os.W_OK):
            return None, f"Keine Schreibrechte in '{mdir}'. Bitte Rechte fuer den Kiosk-Benutzer setzen."
        return mdir, None

    def get_disk_stats(self, mdir: Path) -> dict[str, Any]:
        probe_path = mdir if mdir.exists() else mdir.parent
        while not probe_path.exists() and probe_path != probe_path.parent:
            probe_path = probe_path.parent
        try:
            usage = shutil.disk_usage(probe_path)
            used_media = _path_size_bytes(mdir) if mdir.is_dir() else 0
            return {
                "path": str(mdir),
                "writable": mdir.is_dir() and os.access(mdir, os.W_OK),
                "free_bytes": usage.free,
                "total_bytes": usage.total,
                "free_gb": round(usage.free / (1024 ** 3), 1),
                "total_gb": round(usage.total / (1024 ** 3), 1),
                "media_mb": round(used_media / (1024 ** 2), 1),
            }
        except OSError:
            return {
                "path": str(mdir),
                "writable": False,
                "free_bytes": 0,
                "total_bytes": 0,
                "free_gb": 0.0,
                "total_gb": 0.0,
                "media_mb": 0.0,
            }

    def sanitize_filename(self, raw_name: str, item_id: str) -> tuple[str, str, str] | None:
        base = os.path.basename(str(raw_name or "").strip())
        if not base or "." not in base:
            return None
        stem, ext = os.path.splitext(base)
        ext = ext.lower()
        if ext in VIDEO_ALLOWED_EXTS:
            media_type = "video"
        elif ext in IMAGE_ALLOWED_EXTS:
            media_type = "image"
        else:
            return None
        clean_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).strip("._-")[:64] or "clip"
        title = re.sub(r"[_-]+", " ", stem).strip()[:100] or clean_stem
        safe_name = f"{item_id}_{clean_stem}{ext}"
        return safe_name, media_type, title

    def probe_media(self, filepath: Path, media_type: str) -> dict[str, Any]:
        info: dict[str, Any] = {
            "duration_sec": 0.0,
            "resolution": "",
            "video_codec": "",
            "audio_codec": "",
            "needs_transcode": False,
        }
        ffprobe = shutil.which("ffprobe")
        if not ffprobe or not filepath.is_file():
            if media_type == "video" and filepath.suffix.lower() not in BROWSER_NATIVE_CONTAINERS:
                info["needs_transcode"] = True
            return info

        try:
            res = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "quiet",
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_streams",
                    str(filepath),
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if res.returncode != 0 or not res.stdout.strip():
                return info
            data = json.loads(res.stdout)
        except Exception:
            return info

        fmt = data.get("format") or {}
        try:
            dur = float(fmt.get("duration") or 0.0)
            if dur > 0:
                info["duration_sec"] = round(dur, 1)
        except (TypeError, ValueError):
            pass

        v_codec = ""
        a_codec = ""
        width = 0
        height = 0
        pix_fmt = ""
        for stream in data.get("streams") or []:
            ctype = stream.get("codec_type")
            if ctype == "video" and not v_codec:
                v_codec = str(stream.get("codec_name") or "").lower()
                width = int(stream.get("width") or 0)
                height = int(stream.get("height") or 0)
                pix_fmt = str(stream.get("pix_fmt") or "").lower()
            elif ctype == "audio" and not a_codec:
                a_codec = str(stream.get("codec_name") or "").lower()

        if width > 0 and height > 0:
            info["resolution"] = f"{width}x{height}"
        info["video_codec"] = v_codec
        info["audio_codec"] = a_codec

        if media_type == "video":
            ext_ok = filepath.suffix.lower() in BROWSER_NATIVE_CONTAINERS
            v_ok = v_codec in BROWSER_NATIVE_VIDEO_CODECS and (not pix_fmt or "10" not in pix_fmt and "12" not in pix_fmt)
            a_ok = a_codec in BROWSER_NATIVE_AUDIO_CODECS
            info["needs_transcode"] = not (ext_ok and v_ok and a_ok)

        return info

    def _enqueue_transcode(self, item_id: str, src_path: Path) -> None:
        with self._lock:
            self._transcode_queue.append((item_id, str(src_path)))
            if self._transcode_worker_running:
                return
            self._transcode_worker_running = True

        t = threading.Thread(target=self._transcode_loop, name="kiosx-video-transcode", daemon=True)
        t.start()

    def _transcode_loop(self) -> None:
        ffmpeg_bin = shutil.which("ffmpeg")
        while True:
            with self._lock:
                if not self._transcode_queue:
                    self._transcode_worker_running = False
                    return
                item_id, src_str = self._transcode_queue.pop(0)

            src_path = Path(src_str)
            if not ffmpeg_bin or not src_path.is_file():
                self._update_item_status(item_id, status="ready" if src_path.is_file() else "error", error="ffmpeg nicht verfuegbar")
                continue

            dst_name = src_path.stem + ".mp4"
            if dst_name == src_path.name:
                dst_name = src_path.stem + "_h264.mp4"
            dst_path = src_path.parent / dst_name
            tmp_out = src_path.parent / f".tmp_{item_id}.mp4"

            cmd = [
                ffmpeg_bin,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(src_path),
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-movflags",
                "+faststart",
                str(tmp_out),
            ]
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, check=False)
                if res.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
                    os.replace(tmp_out, dst_path)
                    try:
                        os.chmod(dst_path, 0o664)
                    except OSError:
                        pass
                    if dst_path != src_path:
                        src_path.unlink(missing_ok=True)
                    meta = self.probe_media(dst_path, "video")
                    self._update_item_status(
                        item_id,
                        status="ready",
                        filename=dst_path.name,
                        size_bytes=dst_path.stat().st_size,
                        duration_sec=meta["duration_sec"],
                        resolution=meta["resolution"],
                        codec=meta["video_codec"] or "h264",
                        error="",
                    )
                else:
                    tmp_out.unlink(missing_ok=True)
                    err_txt = (res.stderr or res.stdout).strip()[:240] or f"ffmpeg Exit {res.returncode}"
                    self._update_item_status(item_id, status="error", error=f"Konvertierung fehlgeschlagen: {err_txt}")
            except Exception as exc:
                tmp_out.unlink(missing_ok=True)
                self._update_item_status(item_id, status="error", error=f"Konvertierungsfehler: {exc}")

    def _update_item_status(self, item_id: str, **updates: Any) -> None:
        cfg = load_config(ensure_id=False)
        vid = (cfg.get("apps") or {}).get("video") or {}
        playlist = vid.get("playlist") or []
        changed = False
        for item in playlist:
            if item.get("id") == item_id:
                item.update(updates)
                changed = True
                break
        if changed:
            try:
                save_config_atomic(cfg)
            except OSError:
                pass
            self.bump_revision()

    def add_uploaded_file(self, file_storage: Any, cfg: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        mdir, dir_err = self.ensure_media_dir(cfg)
        if dir_err or mdir is None:
            return None, dir_err

        item_id = "v_" + secrets.token_hex(4)
        parsed = self.sanitize_filename(getattr(file_storage, "filename", ""), item_id)
        if not parsed:
            allowed = ", ".join(VIDEO_ALLOWED_EXTS + IMAGE_ALLOWED_EXTS)
            return None, f"Nicht unterstuetztes Dateiformat. Erlaubt: {allowed}"

        safe_name, media_type, title = parsed
        dst_path = mdir / safe_name
        try:
            file_storage.save(str(dst_path))
            try:
                os.chmod(dst_path, 0o664)
            except OSError:
                pass
        except OSError as exc:
            dst_path.unlink(missing_ok=True)
            return None, f"Datei konnte nicht gespeichert werden: {exc}"

        size_bytes = dst_path.stat().st_size if dst_path.is_file() else 0
        if size_bytes == 0:
            dst_path.unlink(missing_ok=True)
            return None, "Hochgeladene Datei ist leer (0 Bytes)."

        meta = self.probe_media(dst_path, media_type)
        vid_cfg = (cfg.get("apps") or {}).get("video") or {}
        auto_transcode = bool(vid_cfg.get("auto_transcode", True))
        will_transcode = media_type == "video" and meta["needs_transcode"] and auto_transcode and bool(shutil.which("ffmpeg"))

        item = {
            "id": item_id,
            "filename": safe_name,
            "title": title,
            "type": media_type,
            "enabled": True,
            "duration_sec": meta["duration_sec"],
            "resolution": meta["resolution"],
            "size_bytes": size_bytes,
            "codec": meta["video_codec"] or (dst_path.suffix.lstrip(".").lower()),
            "status": "transcoding" if will_transcode else "ready",
            "error": "",
        }

        vid_cfg.setdefault("playlist", []).append(item)
        save_config_atomic(cfg)
        self.bump_revision()

        if will_transcode:
            self._enqueue_transcode(item_id, dst_path)

        return item, None

    def sync_folder_files(self, cfg: dict[str, Any] | None = None) -> int:
        """Scannt media_dir nach vorhandenen Videos/Bildern, die noch nicht in der Playlist stehen."""
        cfg = cfg or load_config(ensure_id=False)
        vid = cfg.setdefault("apps", {}).setdefault("video", copy.deepcopy(DEFAULT_CONFIG["apps"]["video"]))
        mdir = self.get_media_dir(cfg)
        if not mdir.is_dir():
            return 0

        playlist = vid.setdefault("playlist", [])
        tracked = {os.path.basename(str(it.get("filename") or "")) for it in playlist if isinstance(it, dict)}
        allowed_exts = set(VIDEO_ALLOWED_EXTS + IMAGE_ALLOWED_EXTS)
        auto_transcode = bool(vid.get("auto_transcode", True))
        can_transcode = auto_transcode and bool(shutil.which("ffmpeg")) and os.access(mdir, os.W_OK)

        discovered: list[tuple[dict[str, Any], Path, bool]] = []
        try:
            entries = sorted(mdir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return 0

        for fpath in entries:
            if not fpath.is_file() or fpath.name.startswith("."):
                continue
            if fpath.name in tracked:
                continue
            ext = fpath.suffix.lower()
            if ext not in allowed_exts:
                continue
            try:
                size_bytes = fpath.stat().st_size
            except OSError:
                continue
            if size_bytes <= 0:
                continue

            media_type = "video" if ext in VIDEO_ALLOWED_EXTS else "image"
            item_id = "v_" + secrets.token_hex(4)
            stem = fpath.stem
            # Eventuelles altes v_<hex>_ Praefix fuer schoeneren Titel entfernen
            clean_title = re.sub(r"^v_[0-9a-f]{8}_", "", stem)
            title = re.sub(r"[_-]+", " ", clean_title).strip()[:100] or stem
            meta = self.probe_media(fpath, media_type)
            will_transcode = media_type == "video" and meta["needs_transcode"] and can_transcode

            item = {
                "id": item_id,
                "filename": fpath.name,
                "title": title,
                "type": media_type,
                "enabled": True,
                "duration_sec": meta["duration_sec"],
                "resolution": meta["resolution"],
                "size_bytes": size_bytes,
                "codec": meta["video_codec"] or ext.lstrip("."),
                "status": "transcoding" if will_transcode else "ready",
                "error": "",
            }
            discovered.append((item, fpath, will_transcode))
            tracked.add(fpath.name)

        if not discovered:
            return 0

        for item, _fpath, _wt in discovered:
            playlist.append(item)

        try:
            save_config_atomic(cfg)
        except OSError:
            pass
        self.bump_revision()

        for item, fpath, wt in discovered:
            if wt:
                self._enqueue_transcode(item["id"], fpath)

        return len(discovered)

    def get_state(self, cfg: dict[str, Any] | None = None, sync_disk: bool = True) -> dict[str, Any]:
        cfg = cfg or load_config(ensure_id=False)
        if sync_disk:
            self.sync_folder_files(cfg)
        vid = (cfg.get("apps") or {}).get("video") or copy.deepcopy(DEFAULT_CONFIG["apps"]["video"])
        mdir = self.get_media_dir(cfg)

        items_out: list[dict[str, Any]] = []
        active_ready = 0
        transcoding_count = 0
        for raw in vid.get("playlist") or []:
            fname = os.path.basename(str(raw.get("filename") or ""))
            fpath = mdir / fname
            exists = bool(fname) and fpath.is_file()
            st = str(raw.get("status") or "ready")
            if st == "transcoding":
                transcoding_count += 1
            elif not exists and st == "ready":
                st = "missing"
            if raw.get("enabled", True) and st == "ready" and exists:
                active_ready += 1
            items_out.append(
                {
                    **raw,
                    "filename": fname,
                    "exists": exists,
                    "status": st,
                    "url": f"/media/videos/{urllib.parse.quote(fname)}" if fname else "",
                }
            )

        with self._lock:
            rev = self._revision
            cmd_seq = self._cmd_seq
            cmd_action = self._cmd_action
            pstate = dict(self._player_state)

        # Player-Status nur als "live" werten, wenn letztes Lebenszeichen < 30 s alt
        pstate["live"] = (time.time() - float(pstate.get("updated_at") or 0.0)) < 30.0

        return {
            "media_dir": str(mdir),
            "muted": bool(vid.get("muted", False)),
            "fit": vid.get("fit", "contain"),
            "shuffle": bool(vid.get("shuffle", False)),
            "transition": vid.get("transition", "fade"),
            "image_duration_sec": int(vid.get("image_duration_sec", 10)),
            "auto_transcode": bool(vid.get("auto_transcode", True)),
            "ffmpeg_available": bool(shutil.which("ffmpeg")),
            "playlist": items_out,
            "total_items": len(items_out),
            "active_ready": active_ready,
            "transcoding_count": transcoding_count,
            "revision": rev,
            "cmd_seq": cmd_seq,
            "cmd_action": cmd_action,
            "player_state": pstate,
            "disk": self.get_disk_stats(mdir),
        }


video_manager = VideoPlaylistManager()


def get_network_status() -> dict[str, Any]:
    """Liest Live-Status von Ethernet, WLAN (inkl. Signal/SSID) und Default-Gateway ohne Root."""
    ip_map: dict[str, list[str]] = {}
    state_map: dict[str, str] = {}

    if shutil.which("ip"):
        res = run_cmd(["ip", "-br", "-4", "addr", "show"], timeout=3)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.split()
                if len(parts) < 2:
                    continue
                ifname = parts[0].split("@", 1)[0]
                state_map[ifname] = parts[1].upper()
                ips = [p.split("/", 1)[0] for p in parts[2:] if "/" in p and "." in p]
                ip_map[ifname] = ips

    gateway = ""
    default_dev = ""
    if shutil.which("ip"):
        r_gw = run_cmd(["ip", "route", "show", "default"], timeout=3)
        if r_gw.returncode == 0:
            for line in r_gw.stdout.splitlines():
                m_gw = re.search(r"\bvia\s+([0-9.]+)", line)
                m_dev = re.search(r"\bdev\s+(\S+)", line)
                if m_gw:
                    gateway = m_gw.group(1)
                if m_dev:
                    default_dev = m_dev.group(1)
                if gateway or default_dev:
                    break

    wireless_stats: dict[str, dict[str, Any]] = {}
    proc_wl = Path("/proc/net/wireless")
    if proc_wl.is_file():
        try:
            for line in proc_wl.read_text(encoding="utf-8", errors="ignore").splitlines()[2:]:
                if ":" not in line:
                    continue
                iface_part, rest = line.split(":", 1)
                iface = iface_part.strip()
                cols = rest.split()
                if len(cols) >= 3:
                    try:
                        qual = float(cols[1].rstrip("."))
                        level = float(cols[2].rstrip("."))
                        pct = max(0, min(100, int(round((qual / 70.0) * 100)))) if qual <= 70 else int(min(100, qual))
                        wireless_stats[iface] = {
                            "quality_pct": pct,
                            "signal_dbm": int(round(level)) if level < 0 else None,
                        }
                    except ValueError:
                        pass
        except OSError:
            pass

    iw_bin = shutil.which("iw")
    ethernet_list: list[dict[str, Any]] = []
    wifi_list: list[dict[str, Any]] = []

    net_root = Path("/sys/class/net")
    if net_root.is_dir():
        for entry in sorted(net_root.iterdir(), key=lambda p: p.name):
            iface = entry.name
            if iface == "lo" or iface.startswith(("tailscale", "docker", "br-", "veth", "virbr", "lxd")):
                continue
            is_wifi = (entry / "wireless").is_dir() or (entry / "phy80211").is_dir()
            oper = state_map.get(iface, "")
            if not oper and (entry / "operstate").is_file():
                try:
                    oper = (entry / "operstate").read_text(encoding="utf-8").strip().upper()
                except OSError:
                    oper = "UNKNOWN"
            ips = ip_map.get(iface, [])
            ipv4 = ips[0] if ips else ""
            up = oper == "UP" and bool(ipv4)

            if is_wifi:
                ssid = ""
                wstat = wireless_stats.get(iface, {})
                signal_dbm = wstat.get("signal_dbm")
                quality_pct = wstat.get("quality_pct")
                if iw_bin:
                    r_iw = run_cmd([iw_bin, "dev", iface, "link"], timeout=3)
                    if r_iw.returncode == 0 and "Not connected" not in r_iw.stdout:
                        m_ssid = re.search(r"(?m)^\s*SSID:\s*(.+)$", r_iw.stdout)
                        if m_ssid:
                            ssid = m_ssid.group(1).strip()
                        m_sig = re.search(r"(?m)^\s*signal:\s*(-?\d+)\s*dBm", r_iw.stdout)
                        if m_sig:
                            signal_dbm = int(m_sig.group(1))
                wifi_list.append(
                    {
                        "iface": iface,
                        "state": oper or "DOWN",
                        "connected": up,
                        "ip": ipv4,
                        "ssid": ssid,
                        "signal_dbm": signal_dbm,
                        "quality_pct": quality_pct,
                        "is_default": iface == default_dev,
                    }
                )
            elif iface.startswith(("en", "eth")):
                ethernet_list.append(
                    {
                        "iface": iface,
                        "state": oper or "DOWN",
                        "connected": up,
                        "ip": ipv4,
                        "is_default": iface == default_dev,
                    }
                )

    online_eth = next((e for e in ethernet_list if e["connected"]), None)
    online_wifi = next((w for w in wifi_list if w["connected"]), None)
    online = bool(gateway) and bool(online_eth or online_wifi)

    if online_eth and (not online_wifi or online_eth["is_default"]):
        summary = f"LAN ({online_eth['iface']})"
    elif online_wifi:
        sig_txt = f" · {online_wifi['signal_dbm']} dBm" if online_wifi.get("signal_dbm") is not None else ""
        ssid_txt = online_wifi["ssid"] or online_wifi["iface"]
        summary = f"WLAN: {ssid_txt}{sig_txt}"
    elif online_eth:
        summary = f"LAN ({online_eth['iface']})"
    else:
        summary = "Offline (kein LAN/WLAN)"

    return {
        "online": online,
        "summary": summary,
        "gateway": gateway,
        "default_dev": default_dev,
        "ethernet": ethernet_list,
        "wifi": wifi_list,
    }


def build_device_info(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = cfg or load_config()
    hostname = socket.gethostname()
    device_id = cfg.get("device_id") or ""
    addrs = get_network_addresses()
    lan_ip = addrs["lan_ip"]
    tailscale_ip = addrs["tailscale_ip"]

    mdns_host = f"{hostname}.local"
    mdns_alias = f"kiosx-{device_id.lower()}.local" if device_id else mdns_host

    lan_url = f"http://{lan_ip}:{LISTEN_PORT}" if lan_ip else ""
    tailscale_url = f"http://{tailscale_ip}:{LISTEN_PORT}" if tailscale_ip else ""
    mdns_url = f"http://{mdns_alias}:{LISTEN_PORT}"
    primary_config_url = lan_url or tailscale_url or mdns_url
    ver = get_version_info()

    return {
        "version": ver["version"],
        "commit": ver["commit"],
        "branch": ver["branch"],
        "commit_date": ver["commit_date"],
        "version_display": ver["display"],
        "device_id": device_id,
        "hostname": hostname,
        "lan_ip": lan_ip,
        "tailscale_ip": tailscale_ip,
        "ip": lan_ip or tailscale_ip or "127.0.0.1",
        "mdns_host": mdns_host,
        "mdns_alias": mdns_alias,
        "port": LISTEN_PORT,
        "config_url": primary_config_url,
        "lan_url": lan_url,
        "tailscale_url": tailscale_url,
        "mdns_url": mdns_url,
        "mode": cfg.get("mode", "website"),
        "target_url": get_effective_target_url(cfg),
        "website_url": cfg.get("url", "https://example.com"),
        "splash_seconds": cfg.get("splash_seconds", 15),
        "has_wallpaper": WALLPAPER_PATH.is_file() and WALLPAPER_PATH.stat().st_size > 0,
        "config_path": str(CONFIG_PATH),
        "touch_test_active": get_touch_test_pid() is not None,
        "browser_running": is_browser_running(),
        "schedule_status": schedule_manager.evaluate(cfg),
        "network": get_network_status(),
    }


def collect_hardware(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "displays": get_displays(),
        "touch": get_touch_devices(),
        "audio": get_audio_cards(),
        "system": build_device_info(cfg),
    }


def generate_qr_svg(data: str) -> str | None:
    """Erzeugt einen lokalen Inline-SVG-QR-Code via qrencode (oder python3-qrcode Fallback)."""
    if shutil.which("qrencode"):
        try:
            res = subprocess.run(
                ["qrencode", "-t", "SVG", "-m", "2", "--svg-path", "-o", "-", data],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            if res.returncode == 0 and "<svg" in res.stdout:
                return res.stdout
        except (subprocess.TimeoutExpired, OSError):
            pass

    try:
        import io
        import qrcode  # type: ignore
        import qrcode.image.svg  # type: ignore

        buf = io.BytesIO()
        img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
        img.save(buf)
        return buf.getvalue().decode("utf-8")
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Stereo-Testton erzeugen & abspielen
# ---------------------------------------------------------------------------
def generate_stereo_test_wav(path: str) -> None:
    """Erzeugt eine kurze 1,2s Stereo-Testton-WAV-Datei (Links 440Hz, Rechts 554Hz, Stereo)."""
    sample_rate = 44100
    duration_sec = 1.2
    total_frames = int(sample_rate * duration_sec)
    amplitude = 0.35 * 32767

    frames = bytearray()
    for i in range(total_frames):
        t = i / sample_rate
        left = 0.0
        right = 0.0

        if 0.0 <= t < 0.38:
            env = min(1.0, t / 0.02, max(0.0, (0.38 - t) / 0.03))
            left = math.sin(2.0 * math.pi * 440.0 * t) * env
        elif 0.42 <= t < 0.80:
            dt = t - 0.42
            env = min(1.0, dt / 0.02, max(0.0, (0.80 - t) / 0.03))
            right = math.sin(2.0 * math.pi * 554.37 * t) * env
        elif 0.84 <= t < 1.18:
            dt = t - 0.84
            env = min(1.0, dt / 0.02, max(0.0, (1.18 - t) / 0.05))
            tone = math.sin(2.0 * math.pi * 659.25 * t) * env
            left = tone
            right = tone

        l_val = max(-32767, min(32767, int(left * amplitude)))
        r_val = max(-32767, min(32767, int(right * amplitude)))
        frames.extend(struct.pack("<hh", l_val, r_val))

    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))


# ---------------------------------------------------------------------------
# LAN/WLAN PIN-Authentifizierung (Localhost & Tailscale ohne Code)
# ---------------------------------------------------------------------------
def is_trusted_client(remote_addr: str | None) -> bool:
    """Erlaubt direkten Zugriff ohne Code nur von Localhost und Tailscale (echte TCP-IP)."""
    if not remote_addr:
        return False
    addr_clean = remote_addr.split("%", 1)[0].strip()
    try:
        ip_obj = ipaddress.ip_address(addr_clean)
    except ValueError:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if ip_obj.is_loopback:
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in TAILSCALE_V4:
        return True
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj in TAILSCALE_V6:
        return True
    return False


def _is_rate_limited(client_ip: str) -> int:
    """Gibt verbleibende Sperrsekunden zurueck (0 = nicht gesperrt)."""
    now = time.monotonic()
    with _LOGIN_LOCK:
        until = _LOGIN_LOCKOUT.get(client_ip, 0.0)
        if until > now:
            return int(until - now + 0.99)
        if until:
            _LOGIN_LOCKOUT.pop(client_ip, None)
    return 0


def _record_login_failure(client_ip: str) -> int:
    """Speichert Fehlversuch; ab 5 Fehlversuchen in 5 Min -> 60 s Sperre."""
    now = time.monotonic()
    with _LOGIN_LOCK:
        fails = [t for t in _LOGIN_FAILS.get(client_ip, []) if now - t < 300.0]
        fails.append(now)
        _LOGIN_FAILS[client_ip] = fails
        if len(fails) >= 5:
            _LOGIN_LOCKOUT[client_ip] = now + 60.0
            _LOGIN_FAILS[client_ip] = []
            return 60
    return 0


def _clear_login_failures(client_ip: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(client_ip, None)
        _LOGIN_LOCKOUT.pop(client_ip, None)


@app.before_request
def enforce_lan_pin_auth():
    if request.endpoint in ("login_view", "logout_view", "static"):
        return None
    if is_trusted_client(request.remote_addr):
        return None
    if session.get("lan_authed") is True:
        return None
    if request.path.startswith("/api/") or request.method != "GET":
        return jsonify({"ok": False, "auth_required": True, "message": "Anmeldung erforderlich (LAN-Zugangscode)."}), 401
    return redirect(url_for("login_view", next=request.path))


# ---------------------------------------------------------------------------
# Live-Info-Overlay ("ID am Display anzeigen", Option B + Option A Fallback)
# ---------------------------------------------------------------------------
def get_identify_pid_file() -> Path:
    return get_runtime_dir() / "kiosx-identify.pid"


def get_local_ui_pid_file() -> Path:
    return get_runtime_dir() / "kiosx-local-ui.pid"


def is_local_ui_running() -> bool:
    """Prueft, ob das lokale Web-UI-Vollbildfenster aktuell geoeffnet ist."""
    pid_file = get_local_ui_pid_file()
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            if is_pid_alive(pid):
                return True
        except (OSError, ValueError):
            pass
    try:
        res = run_cmd(["pgrep", "-f", "kiosx-local-ui"], timeout=3)
        return res.returncode == 0
    except OSError:
        return False


def _get_isolated_profile_dir(chrome_bin: str, folder_name: str) -> Path:
    real_bin = os.path.realpath(chrome_bin)
    is_snap = "/snap/" in chrome_bin or "/snap/" in real_bin or real_bin.endswith("/snap")
    if not is_snap and os.path.isfile(chrome_bin):
        try:
            with open(chrome_bin, "rb") as fh:
                head = fh.read(2048)
            if head.startswith(b"#!") and b"snap" in head:
                is_snap = True
        except OSError:
            pass
    if is_snap:
        profile = Path.home() / "snap" / "chromium" / "common" / folder_name
    else:
        profile = get_runtime_dir() / f"{folder_name}-profile"
    profile.mkdir(parents=True, exist_ok=True)
    return profile


def stop_local_ui() -> bool:
    """Schliesst das lokale Web-UI-Vollbildfenster am Kiosk-Bildschirm."""
    pid_file = get_local_ui_pid_file()
    stopped = False
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            if is_pid_alive(pid):
                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except OSError:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
                for _ in range(12):
                    if not is_pid_alive(pid):
                        break
                    time.sleep(0.08)
                if is_pid_alive(pid):
                    try:
                        os.killpg(os.getpgid(pid), signal.SIGKILL)
                    except OSError:
                        pass
                stopped = True
        except (OSError, ValueError):
            pass
        pid_file.unlink(missing_ok=True)

    try:
        run_cmd(["pkill", "-f", "kiosx-local-ui"], timeout=3)
    except OSError:
        pass
    return stopped


def start_local_ui() -> tuple[bool, str]:
    """Oeffnet die kiosX Web-UI direkt am Kiosk-Display ueber dem laufenden Kiosk-Browser."""
    chrome_bin = resolve_chromium_binary()
    if not chrome_bin:
        return False, "Chromium ist nicht installiert."

    if shutil.which("xset"):
        check = run_cmd(["xset", "q"], timeout=4)
        if check.returncode != 0:
            return False, "Keine aktive X11-Session unter DISPLAY=:0 erreichbar."

    stop_identify_overlay()
    stop_local_ui()
    profile_dir = _get_isolated_profile_dir(chrome_bin, "kiosx-local-ui")
    _clear_chromium_singleton_locks(profile_dir)
    ui_url = f"http://127.0.0.1:{LISTEN_PORT}/?local_ui=1"

    cmd = [
        chrome_bin,
        "--kiosk",
        f"--user-data-dir={profile_dir}",
        "--lang=de-AT",
        "--accept-lang=de-AT,de,en",
        "--disable-features=Translate,TranslateUI",
        "--noerrdialogs",
        "--disable-infobars",
        "--no-first-run",
        "--overscroll-history-navigation=0",
        "--disable-pinch",
        "--start-fullscreen",
        "--new-window",
        ui_url,
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            env=build_runtime_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return False, f"Lokale Web-UI konnte nicht gestartet werden: {exc}"

    get_local_ui_pid_file().write_text(str(proc.pid), encoding="utf-8")
    return True, "Web-UI wurde direkt am Kiosk-Display geoeffnet."


def _has_tkinter() -> bool:
    try:
        res = subprocess.run(
            [sys.executable, "-c", "import tkinter"],
            capture_output=True,
            timeout=3,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def _get_overlay_profile_dir(chrome_bin: str) -> Path:
    real_bin = os.path.realpath(chrome_bin)
    is_snap = "/snap/" in chrome_bin or "/snap/" in real_bin or real_bin.endswith("/snap")
    if not is_snap and os.path.isfile(chrome_bin):
        try:
            with open(chrome_bin, "rb") as fh:
                head = fh.read(2048)
            if head.startswith(b"#!") and b"snap" in head:
                is_snap = True
        except OSError:
            pass
    if is_snap:
        profile = Path.home() / "snap" / "chromium" / "common" / "kiosx-overlay"
    else:
        profile = get_runtime_dir() / "kiosx-overlay-profile"
    profile.mkdir(parents=True, exist_ok=True)
    return profile


def stop_identify_overlay() -> bool:
    """Beendet ein aktuell angezeigtes Info-Overlay sauber."""
    global _IDENTIFY_TIMER
    with _IDENTIFY_LOCK:
        if _IDENTIFY_TIMER is not None:
            _IDENTIFY_TIMER.cancel()
            _IDENTIFY_TIMER = None

        pid_file = get_identify_pid_file()
        stopped = False
        if pid_file.is_file():
            try:
                pid = int(pid_file.read_text(encoding="utf-8").strip())
                if is_pid_alive(pid):
                    try:
                        os.killpg(os.getpgid(pid), signal.SIGTERM)
                    except OSError:
                        try:
                            os.kill(pid, signal.SIGTERM)
                        except OSError:
                            pass
                    for _ in range(10):
                        if not is_pid_alive(pid):
                            break
                        time.sleep(0.08)
                    if is_pid_alive(pid):
                        try:
                            os.killpg(os.getpgid(pid), signal.SIGKILL)
                        except OSError:
                            pass
                    stopped = True
            except (OSError, ValueError):
                pass
            pid_file.unlink(missing_ok=True)

        # Eventuelle Restprozesse der Fallback-Chromium-Instanz bereinigen
        try:
            run_cmd(["pkill", "-f", "kiosx-overlay"], timeout=3)
        except OSError:
            pass
        return stopped


def start_identify_overlay(seconds: int = 10) -> tuple[bool, str, str]:
    """Blendet Kiosk-ID & Infos fuer N Sekunden ueber dem laufenden Browser ein (ohne Neustart)."""
    global _IDENTIFY_TIMER
    seconds = max(3, min(60, int(seconds)))

    if shutil.which("xset"):
        check = run_cmd(["xset", "q"], timeout=4)
        if check.returncode != 0:
            return False, "Keine aktive X11-Session unter DISPLAY=:0 erreichbar.", "none"

    stop_identify_overlay()
    info = build_device_info()
    env = build_runtime_env()

    # Option B (bevorzugt): blitzschnelles natives Tkinter-Popup (< 100 ms)
    if OVERLAY_SCRIPT.is_file() and _has_tkinter():
        cmd = [
            sys.executable,
            str(OVERLAY_SCRIPT),
            "--seconds",
            str(seconds),
            "--info-json",
            json.dumps(info, ensure_ascii=False),
        ]
        method = "tkinter"
    else:
        # Option A (Fallback): isolierte Chromium-Overlay-Instanz auf /splash?mode=overlay
        chrome_bin = resolve_chromium_binary()
        if not chrome_bin:
            return False, "Weder python3-tk noch Chromium verfuegbar.", "none"
        profile_dir = _get_overlay_profile_dir(chrome_bin)
        _clear_chromium_singleton_locks(profile_dir)
        overlay_url = f"http://127.0.0.1:{LISTEN_PORT}/splash?mode=overlay&seconds={seconds}"
        cmd = [
            chrome_bin,
            "--kiosk",
            f"--user-data-dir={profile_dir}",
            "--noerrdialogs",
            "--disable-infobars",
            "--no-first-run",
            "--overscroll-history-navigation=0",
            "--disable-pinch",
            "--start-fullscreen",
            "--new-window",
            overlay_url,
        ]
        method = "chromium-fallback"

    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return False, f"Overlay konnte nicht gestartet werden: {exc}", method

    with _IDENTIFY_LOCK:
        get_identify_pid_file().write_text(str(proc.pid), encoding="utf-8")
        timer = threading.Timer(seconds + 3.0, stop_identify_overlay)
        timer.daemon = True
        timer.start()
        _IDENTIFY_TIMER = timer

    return True, f"Kiosk-Info ({info['device_id']}) wird {seconds} s am Display eingeblendet.", method


# ---------------------------------------------------------------------------
# Globale Admin-Touch-Geste (4x Oben-Links -> 4x Oben-Rechts) via XI2 + X11
# ---------------------------------------------------------------------------
class CornerTapGestureDetector:
    """Erkennt 4x Tippen Oben-Links gefolgt von 4x Tippen Oben-Rechts (inkl. Entprellung)."""

    def __init__(
        self,
        required_taps: int = 4,
        corner_frac: float = 0.22,
        debounce_sec: float = 0.12,
        max_gap_sec: float = 2.5,
        max_total_sec: float = 10.0,
        cooldown_sec: float = 5.0,
    ) -> None:
        self.required_taps = required_taps
        self.corner_frac = corner_frac
        self.debounce_sec = debounce_sec
        self.max_gap_sec = max_gap_sec
        self.max_total_sec = max_total_sec
        self.cooldown_sec = cooldown_sec
        self._tl_count: int = 0
        self._tr_count: int = 0
        self._start_ts: float = 0.0
        self._last_ts: float = 0.0
        self._last_event_ts: float = -1e9
        self._cooldown_until: float = 0.0

    def classify_corner(self, x: float, y: float, width: float, height: float) -> str | None:
        if width <= 0 or height <= 0:
            return None
        nx = x / width
        ny = y / height
        f = self.corner_frac
        if ny > f:
            return None
        if nx <= f:
            return "TL"
        if nx >= (1.0 - f):
            return "TR"
        return None

    def _reset(self) -> None:
        self._tl_count = 0
        self._tr_count = 0
        self._start_ts = 0.0
        self._last_ts = 0.0

    def feed_tap(self, x: float, y: float, width: float, height: float, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        if ts < self._cooldown_until:
            return False

        # Entprellung: Touchscreens senden pro Tipp oft RawTouchBegin + RawButtonPress kurz nacheinander
        if ts - self._last_event_ts < self.debounce_sec:
            return False
        self._last_event_ts = ts

        if (self._tl_count > 0 or self._tr_count > 0) and (
            ts - self._last_ts > self.max_gap_sec or ts - self._start_ts > self.max_total_sec
        ):
            self._reset()

        corner = self.classify_corner(x, y, width, height)
        if corner is None:
            self._reset()
            return False

        if corner == "TL":
            if self._tr_count > 0:
                # Neue Sequenz beginnen
                self._reset()
            if self._tl_count == 0:
                self._start_ts = ts
            self._tl_count += 1
            self._last_ts = ts
            return False

        if corner == "TR":
            if self._tl_count >= self.required_taps:
                self._tr_count += 1
                self._last_ts = ts
                if self._tr_count >= self.required_taps:
                    self._reset()
                    self._cooldown_until = ts + self.cooldown_sec
                    return True
                return False
            self._reset()
            return False

        return False


class _X11PointerReader:
    """Liest die aktuelle transformierte Root-Zeigerposition direkt per libX11 (0,1 ms)."""

    def __init__(self) -> None:
        self._lib = None
        self._dpy = None
        self._root = 0

    def open(self, display_name: str) -> bool:
        self.close()
        try:
            lib_name = ctypes.util.find_library("X11") or "libX11.so.6"
            lib = ctypes.CDLL(lib_name)
            lib.XOpenDisplay.restype = ctypes.c_void_p
            lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
            lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
            lib.XDefaultRootWindow.restype = ctypes.c_ulong
            lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            lib.XQueryPointer.restype = ctypes.c_int
            lib.XQueryPointer.argtypes = [
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_uint),
            ]
            dpy = lib.XOpenDisplay(display_name.encode("utf-8") if display_name else None)
            if not dpy:
                return False
            self._lib = lib
            self._dpy = dpy
            self._root = lib.XDefaultRootWindow(dpy)
            return True
        except Exception:
            self.close()
            return False

    def query(self) -> tuple[int, int] | None:
        if not self._lib or not self._dpy:
            return None
        try:
            r_ret, c_ret = ctypes.c_ulong(), ctypes.c_ulong()
            rx, ry, wx, wy = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
            mask = ctypes.c_uint()
            ok = self._lib.XQueryPointer(
                self._dpy,
                self._root,
                ctypes.byref(r_ret),
                ctypes.byref(c_ret),
                ctypes.byref(rx),
                ctypes.byref(ry),
                ctypes.byref(wx),
                ctypes.byref(wy),
                ctypes.byref(mask),
            )
            if ok:
                return rx.value, ry.value
        except Exception:
            pass
        return None

    def close(self) -> None:
        if self._lib and self._dpy:
            try:
                self._lib.XCloseDisplay(self._dpy)
            except Exception:
                pass
        self._dpy = None
        self._lib = None
        self._root = 0


class TouchGestureMonitor:
    """Hoert passiv per 'stdbuf -oL xinput test-xi2 --root' auf globale Raw-Touch/Klick-Events."""

    # RawButtonPress / RawTouchBegin feuern global auch ueber Vollbild-Chromium!
    EVENT_RE = re.compile(r"^EVENT type \d+ \((RawButtonPress|RawTouchBegin|ButtonPress|TouchBegin)\)")
    DETAIL_RE = re.compile(r"^\s+detail:\s*(\d+)")
    ROOT_RE = re.compile(r"^\s+root:\s*([0-9.]+)/([0-9.]+)")
    SCREEN_RE = re.compile(r"current\s+(\d+)\s*x\s*(\d+)")

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._detector = CornerTapGestureDetector()
        self._screen_size: tuple[int, int] = (1920, 1080)
        self._last_size_check: float = 0.0

    def start(self) -> None:
        if not shutil.which("xinput"):
            return
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="kiosx-gesture", daemon=True)
        self._thread.start()
        atexit.register(self.stop)

    def stop(self) -> None:
        self._stop_event.set()
        if self._proc is not None:
            try:
                self._proc.terminate()
            except OSError:
                pass

    def _refresh_screen_size(self) -> tuple[int, int]:
        now = time.monotonic()
        if now - self._last_size_check < 10.0:
            return self._screen_size
        self._last_size_check = now
        if shutil.which("xrandr"):
            try:
                res = run_cmd(["xrandr", "--query"], timeout=3)
                if res.returncode == 0:
                    m = self.SCREEN_RE.search(res.stdout)
                    if m:
                        self._screen_size = (int(m.group(1)), int(m.group(2)))
            except Exception:
                pass
        return self._screen_size

    def _handle_tap(self, x: float, y: float) -> None:
        w, h = self._refresh_screen_size()
        if self._detector.feed_tap(x, y, w, h):
            cfg = load_config(ensure_id=False)
            if cfg.get("gesture_enabled", True):
                print("[kiosX] Admin-Touch-Geste erkannt (4x OL -> 4x OR) – oeffne Info-Overlay.", flush=True)
                start_identify_overlay(seconds=10)

    def _loop(self) -> None:
        self._stop_event.wait(2.0)
        ptr_reader = _X11PointerReader()
        while not self._stop_event.is_set():
            try:
                env = build_runtime_env()
                ptr_reader.open(env.get("DISPLAY", ":0"))

                # stdbuf -oL verhindert 4KB-stdio-Blockpufferung von xinput bei Pipe-Ausgabe!
                cmd = ["xinput", "test-xi2", "--root"]
                if shutil.which("stdbuf"):
                    cmd = ["stdbuf", "-oL", *cmd]

                self._proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                    env=env,
                )
                cur_event: str | None = None
                assert self._proc.stdout is not None
                for line in self._proc.stdout:
                    if self._stop_event.is_set():
                        break
                    if line.startswith("EVENT "):
                        m_ev = self.EVENT_RE.match(line)
                        cur_event = m_ev.group(1) if m_ev else None
                        continue
                    if not cur_event:
                        continue

                    if cur_event in ("RawButtonPress", "RawTouchBegin"):
                        m_det = self.DETAIL_RE.match(line)
                        if m_det:
                            detail_num = int(m_det.group(1))
                            ev_type = cur_event
                            cur_event = None
                            # Mausrad-Events (Buttons 4-7) bei RawButtonPress ignorieren
                            if ev_type == "RawButtonPress" and detail_num not in (1, 2, 3):
                                continue
                            # Kurz warten, damit Xorg den Pointer bei Touch-Events aktualisiert hat
                            time.sleep(0.015)
                            pos = ptr_reader.query()
                            if pos is not None:
                                self._handle_tap(pos[0], pos[1])
                    else:
                        m_root = self.ROOT_RE.match(line)
                        if m_root:
                            cur_event = None
                            self._handle_tap(float(m_root.group(1)), float(m_root.group(2)))
            except Exception:
                pass
            finally:
                ptr_reader.close()
                if self._proc is not None:
                    try:
                        self._proc.terminate()
                        self._proc.wait(timeout=2)
                    except Exception:
                        pass
                    self._proc = None
            self._stop_event.wait(5.0)


gesture_monitor = TouchGestureMonitor()


# ---------------------------------------------------------------------------
# Flask-Routen
# ---------------------------------------------------------------------------
@app.route("/login", methods=["GET", "POST"])
def login_view():
    if is_trusted_client(request.remote_addr) or session.get("lan_authed") is True:
        return redirect(url_for("index"))

    info = build_device_info()
    next_url = request.values.get("next", "/")
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = "/"

    error: str | None = None
    client_ip = request.remote_addr or "unknown"

    if request.method == "POST":
        wait_sec = _is_rate_limited(client_ip)
        if wait_sec > 0:
            error = f"Zu viele Fehlversuche. Bitte {wait_sec} Sekunden warten."
            return render_template("login.html", info=info, error=error, next_url=next_url), 429

        entered_pin = (request.form.get("pin") or "").strip()
        cfg = load_config(ensure_id=False)
        expected_pin = str((cfg.get("auth") or {}).get("lan_pin") or DEFAULT_LAN_PIN)

        if entered_pin and hmac.compare_digest(entered_pin, expected_pin):
            _clear_login_failures(client_ip)
            session.permanent = True
            session["lan_authed"] = True
            return redirect(next_url)

        lock_sec = _record_login_failure(client_ip)
        if lock_sec > 0:
            error = f"Zu viele Fehlversuche. Zugriff fuer {lock_sec} Sekunden gesperrt."
            return render_template("login.html", info=info, error=error, next_url=next_url), 429
        error = "Falscher Zugangscode."
        return render_template("login.html", info=info, error=error, next_url=next_url), 401

    return render_template("login.html", info=info, error=error, next_url=next_url)


@app.route("/logout", methods=["POST"])
def logout_view():
    session.clear()
    return redirect(url_for("login_view"))


@app.route("/", methods=["GET"])
def index():
    config = load_config()
    hardware = collect_hardware(config)
    jukebox_status = jukebox_manager.get_status(config)
    tailscale_status = get_tailscale_status()
    video_state = video_manager.get_state(config)
    network_config = get_network_config_summary()
    return render_template(
        "index.html",
        config=config,
        hardware=hardware,
        jukebox_status=jukebox_status,
        tailscale_status=tailscale_status,
        video_state=video_state,
        network_config=network_config,
        schedule_presets=SCHEDULE_PRESETS,
        lan_session_active=(not is_trusted_client(request.remote_addr) and bool(session.get("lan_authed"))),
    )


@app.route("/video-player", methods=["GET"])
def video_player_view():
    """Vollbild-HTML5-Loop-Player fuer den Kiosk-Modus 'video'."""
    config = load_config()
    info = build_device_info(config)
    video_state = video_manager.get_state(config)
    return render_template("video_player.html", info=info, config=config, video_state=video_state)


@app.route("/media/videos/<path:filename>", methods=["GET"])
def serve_video_media(filename: str):
    """Streamt Video- und Bilddateien sicher aus media_dir inkl. HTTP Range (206 Partial Content)."""
    safe_name = os.path.basename(filename or "")
    if not safe_name or safe_name != filename or safe_name.startswith("."):
        return Response(status=404)
    cfg = load_config(ensure_id=False)
    mdir = video_manager.get_media_dir(cfg).resolve()
    target = (mdir / safe_name).resolve()
    try:
        target.relative_to(mdir)
    except ValueError:
        return Response(status=403)
    if not target.is_file():
        return Response(status=404)
    resp = send_file(str(target), conditional=True)
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@app.route("/splash", methods=["GET"])
def splash():
    config = load_config()
    info = build_device_info(config)
    return render_template("splash.html", info=info, config=config)


@app.route("/api/info", methods=["GET"])
def api_info():
    config = load_config()
    info = build_device_info(config)
    return jsonify({"ok": True, **info})


@app.route("/api/hardware", methods=["GET"])
def api_hardware():
    config = load_config()
    return jsonify({"ok": True, "hardware": collect_hardware(config), "config": config})


@app.route("/wallpaper.jpg", methods=["GET"])
def wallpaper_file():
    if WALLPAPER_PATH.is_file() and WALLPAPER_PATH.stat().st_size > 0:
        resp = send_file(str(WALLPAPER_PATH), mimetype="image/jpeg")
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp
    return Response(status=404)


@app.route("/qr.svg", methods=["GET"])
def qr_svg():
    info = build_device_info()
    target = (request.args.get("target") or "auto").strip().lower()
    if target == "tailscale" and info["tailscale_url"]:
        url = info["tailscale_url"]
    elif target == "mdns":
        url = info["mdns_url"]
    else:
        url = info["config_url"]

    svg = generate_qr_svg(url)
    if not svg:
        return Response(status=404)
    return Response(
        svg,
        mimetype="image/svg+xml",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.route("/save", methods=["POST"])
def save_settings():
    existing_cfg = load_config()
    payload = request.get_json(silent=True)
    if payload is None:
        form = request.form
        payload = {
            "device_id": form.get("device_id", existing_cfg.get("device_id", "")),
            "url": form.get("url", ""),
            "splash_seconds": form.get("splash_seconds", 15),
            "wallpaper_url": form.get("wallpaper_url", ""),
            "display": {
                "primary_output": form.get("primary_output", ""),
                "resolution": form.get("resolution", "auto"),
                "rotation": form.get("rotation", "normal"),
                "secondary_output": form.get("secondary_output", ""),
                "secondary_mode": form.get("secondary_mode", "off"),
            },
            "touch": {
                "device": form.get("touch_device", ""),
                "rotation": form.get("touch_rotation", "auto"),
            },
            "audio": {
                "card": form.get("audio_card", ""),
                "profile": form.get("audio_profile", ""),
                "volume": form.get("audio_volume", 75),
            },
        }

    cfg, err_msg = validate_and_normalize_payload(payload, existing_config=existing_cfg)
    if err_msg or cfg is None:
        return jsonify({"ok": False, "message": err_msg}), 400

    warnings: list[str] = []

    # Optionales Hintergrundbild herunterladen, falls URL geaendert wurde oder Datei fehlt
    new_wp = cfg.get("wallpaper_url", "")
    old_wp = existing_cfg.get("wallpaper_url", "")
    if new_wp and (new_wp != old_wp or not WALLPAPER_PATH.is_file()):
        wp_ok, wp_err = download_wallpaper_atomic(new_wp)
        if not wp_ok and wp_err:
            warnings.append(f"[kiosX WARN] {wp_err}")

    try:
        save_config_atomic(cfg)
    except OSError as exc:
        return (
            jsonify(
                {
                    "ok": False,
                    "message": f"Konnte {CONFIG_PATH} nicht schreiben: {exc}",
                }
            ),
            500,
        )

    # mDNS-Alias sofort aktualisieren, falls sich die Kiosk-ID geaendert hat
    mdns_manager.sync_now(cfg.get("device_id"))

    # Konfiguration inkl. Zeitplan-Zustand sofort anwenden (vorherige manuelle Overrides loeschen)
    schedule_manager.clear_overrides()
    sync_res = schedule_manager.sync_now(cfg=cfg, force=True)
    schedule_manager.trigger_wakeup()
    apply_ok = sync_res["apply_ok"]
    apply_output = sync_res["output"]
    warnings.extend(sync_res["warnings"])

    # Kiosk-Modus-Wechsel (website <-> jukebox) vollautomatisch behandeln
    old_mode = existing_cfg.get("mode", "website")
    new_mode = cfg.get("mode", "website")
    old_jb = (existing_cfg.get("apps") or {}).get("jukebox") or {}
    new_jb = (cfg.get("apps") or {}).get("jukebox") or {}
    jb_cfg_changed = (old_jb.get("music_dir") != new_jb.get("music_dir")) or (old_jb.get("port") != new_jb.get("port"))
    browser_restarted = False

    if new_mode == "jukebox":
        if jukebox_manager.is_installed(cfg):
            jb_status = jukebox_manager.get_status(cfg)
            if not jb_status["running"]:
                ok_jb, msg_jb = jukebox_manager.run_action("start", cfg)
                if not ok_jb:
                    warnings.append(f"[kiosX WARN] Jukebox-Start: {msg_jb}")
            elif jb_cfg_changed:
                ok_jb, msg_jb = jukebox_manager.run_action("restart", cfg)
                if not ok_jb:
                    warnings.append(f"[kiosX WARN] Jukebox-Neustart: {msg_jb}")
            if old_mode != "jukebox" or jb_cfg_changed:
                restart_kiosk_browser_now()
                browser_restarted = True
        else:
            warnings.append("[kiosX WARN] Party-Jukebox ist noch nicht installiert – bitte im Tab 'Kiosk-Modus & Apps' installieren.")
    elif old_mode == "jukebox" and new_mode != "jukebox":
        # Beim Wechsel weg von Jukebox (zu Website oder Video) die Jukebox sauber stoppen (spart RAM/CPU)
        if jukebox_manager.is_installed(cfg):
            jukebox_manager.run_action("stop", cfg)
        restart_kiosk_browser_now()
        browser_restarted = True
    elif old_mode != new_mode and new_mode in ("video", "website"):
        # Wechsel zwischen Website <-> Video -> Browser direkt auf neues Ziel laden
        restart_kiosk_browser_now()
        browser_restarted = True

    if new_mode == "video" or ((existing_cfg.get("apps") or {}).get("video") != (cfg.get("apps") or {}).get("video")):
        video_manager.bump_revision()

    if not apply_ok:
        return (
            jsonify(
                {
                    "ok": False,
                    "message": "Gespeichert, aber beim Anwenden traten Fehler auf.",
                    "warnings": warnings,
                    "output": apply_output,
                    "config": cfg,
                    "info": build_device_info(cfg),
                }
            ),
            500,
        )

    msg = (
        "Konfiguration gespeichert und angewendet (mit Hinweisen)."
        if warnings
        else (
            "Modus gewechselt, gespeichert und Browser neu geladen."
            if browser_restarted
            else "Konfiguration gespeichert und sofort angewendet."
        )
    )
    return jsonify(
        {
            "ok": True,
            "message": msg,
            "warnings": warnings,
            "output": apply_output,
            "config": cfg,
            "info": build_device_info(cfg),
            "jukebox": jukebox_manager.get_status(cfg),
            "video": video_manager.get_state(cfg),
            "browser_restarted": browser_restarted,
        }
    )


@app.errorhandler(413)
def handle_request_entity_too_large(_err):
    return jsonify({"ok": False, "message": "Datei ist zu gross (maximale Upload-Groesse: 2 GB)."}), 413


@app.route("/api/video/playlist", methods=["GET"])
def api_video_playlist_get():
    cfg = load_config(ensure_id=False)
    return jsonify({"ok": True, "video": video_manager.get_state(cfg, sync_disk=True)})


@app.route("/api/video/scan", methods=["POST"])
def api_video_scan():
    cfg = load_config()
    added_count = video_manager.sync_folder_files(cfg)
    state = video_manager.get_state(cfg, sync_disk=False)
    msg = (
        f"{added_count} neue Datei(en) in '{state['media_dir']}' gefunden und zur Playlist hinzugefuegt."
        if added_count > 0
        else f"Ordner '{state['media_dir']}' geprueft – keine neuen Dateien gefunden."
    )
    return jsonify({"ok": True, "added_count": added_count, "message": msg, "video": state})


@app.route("/api/video/upload", methods=["POST"])
def api_video_upload():
    files = request.files.getlist("files")
    if not files and "file" in request.files:
        files = [request.files["file"]]
    files = [f for f in files if f and getattr(f, "filename", "")]
    if not files:
        return jsonify({"ok": False, "message": "Keine Datei zum Hochladen ausgewaehlt."}), 400

    cfg = load_config()
    added: list[dict[str, Any]] = []
    errors: list[str] = []
    for fobj in files:
        item, err_msg = video_manager.add_uploaded_file(fobj, cfg)
        if err_msg:
            errors.append(f"{fobj.filename}: {err_msg}")
        elif item:
            added.append(item)

    state = video_manager.get_state(cfg)
    if not added:
        return jsonify({"ok": False, "message": "Upload fehlgeschlagen.", "errors": errors, "video": state}), 400

    transcoding = sum(1 for x in added if x.get("status") == "transcoding")
    msg = f"{len(added)} Datei(en) zur Playlist hinzugefuegt."
    if transcoding:
        msg += f" ({transcoding} Video(s) werden im Hintergrund nach H.264/MP4 konvertiert.)"
    return jsonify({"ok": True, "added": added, "errors": errors, "message": msg, "video": state})


@app.route("/api/video/playlist", methods=["PUT"])
def api_video_playlist_put():
    payload = request.get_json(silent=True) or {}
    cfg = load_config()
    vid = cfg.setdefault("apps", {}).setdefault("video", copy.deepcopy(DEFAULT_CONFIG["apps"]["video"]))

    # Wiedergabe-Optionen uebernehmen, falls uebergeben
    if "media_dir" in payload:
        mdir_val = str(payload.get("media_dir") or "").strip()
        if mdir_val.startswith("/"):
            vid["media_dir"] = mdir_val
    for bkey in ("muted", "shuffle", "auto_transcode"):
        if bkey in payload:
            vid[bkey] = bool(payload[bkey])
    if "fit" in payload and str(payload["fit"]).lower() in VALID_VIDEO_FITS:
        vid["fit"] = str(payload["fit"]).lower()
    if "transition" in payload and str(payload["transition"]).lower() in VALID_VIDEO_TRANSITIONS:
        vid["transition"] = str(payload["transition"]).lower()
    if "image_duration_sec" in payload:
        try:
            vid["image_duration_sec"] = max(2, min(600, int(payload["image_duration_sec"])))
        except (TypeError, ValueError):
            pass

    # Playlist-Reihenfolge, Aktiv-Schalter & Titel aktualisieren (nur bekannte IDs behalten)
    if isinstance(payload.get("playlist"), list):
        by_id = {str(it.get("id")): it for it in (vid.get("playlist") or []) if isinstance(it, dict) and it.get("id")}
        new_list: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in payload["playlist"]:
            if not isinstance(entry, dict):
                continue
            iid = str(entry.get("id") or "")
            if iid in by_id and iid not in seen:
                seen.add(iid)
                cur = copy.deepcopy(by_id[iid])
                if "enabled" in entry:
                    cur["enabled"] = bool(entry["enabled"])
                if isinstance(entry.get("title"), str) and entry["title"].strip():
                    cur["title"] = entry["title"].strip()[:120]
                new_list.append(cur)
        # Falls im Hintergrund neue Items dazugekommen sind, ans Ende anhaengen
        for iid, cur in by_id.items():
            if iid not in seen:
                new_list.append(cur)
        vid["playlist"] = new_list

    try:
        save_config_atomic(cfg)
    except OSError as exc:
        return jsonify({"ok": False, "message": f"Konnte Playlist nicht speichern: {exc}"}), 500

    video_manager.bump_revision()
    return jsonify({"ok": True, "message": "Playlist aktualisiert (wird live uebernommen).", "video": video_manager.get_state(cfg)})


@app.route("/api/video/item/<item_id>", methods=["DELETE"])
def api_video_item_delete(item_id: str):
    cfg = load_config()
    vid = cfg.setdefault("apps", {}).setdefault("video", copy.deepcopy(DEFAULT_CONFIG["apps"]["video"]))
    playlist = vid.get("playlist") or []
    target_item = next((it for it in playlist if str(it.get("id")) == item_id), None)
    if not target_item:
        return jsonify({"ok": False, "message": "Playlist-Eintrag nicht gefunden."}), 404

    vid["playlist"] = [it for it in playlist if str(it.get("id")) != item_id]
    fname = os.path.basename(str(target_item.get("filename") or ""))
    if fname:
        mdir = video_manager.get_media_dir(cfg)
        try:
            (mdir / fname).unlink(missing_ok=True)
        except OSError:
            pass

    try:
        save_config_atomic(cfg)
    except OSError as exc:
        return jsonify({"ok": False, "message": f"Konnte Konfiguration nicht speichern: {exc}"}), 500

    video_manager.bump_revision()
    return jsonify(
        {
            "ok": True,
            "message": f"'{target_item.get('title') or fname}' wurde entfernt.",
            "video": video_manager.get_state(cfg),
        }
    )


@app.route("/api/video/control", methods=["POST"])
def api_video_control():
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action") or "").strip().lower()
    if action not in ("next", "prev", "restart"):
        return jsonify({"ok": False, "message": "Ungueltige Aktion (erlaubt: next, prev, restart)."}), 400
    cmd = video_manager.send_control(action)
    labels = {
        "next": "Springe zum naechsten Clip...",
        "prev": "Springe zum vorherigen Clip...",
        "restart": "Starte Playlist von vorne...",
    }
    return jsonify({"ok": True, "message": labels[action], **cmd})


@app.route("/api/video/player-state", methods=["POST"])
def api_video_player_state():
    payload = request.get_json(silent=True) or {}
    video_manager.update_player_state(payload)
    return jsonify({"ok": True})


@app.route("/test-audio", methods=["POST"])
def test_audio():
    tmp_wav: str | None = None
    try:
        if shutil.which("paplay"):
            fd, tmp_wav = tempfile.mkstemp(prefix="kiosx-audio-test-", suffix=".wav")
            os.close(fd)
            generate_stereo_test_wav(tmp_wav)
            res = run_cmd(["paplay", tmp_wav], timeout=8)
            if res.returncode == 0:
                return jsonify(
                    {
                        "ok": True,
                        "method": "paplay",
                        "message": "Stereo-Testton (Links / Rechts / Stereo) abgespielt.",
                    }
                )
            paplay_err = (res.stderr or res.stdout).strip()
        else:
            paplay_err = "paplay nicht installiert"

        if shutil.which("speaker-test"):
            res = run_cmd(["speaker-test", "-t", "wav", "-c", "2", "-l", "1"], timeout=10)
            if res.returncode == 0:
                return jsonify(
                    {
                        "ok": True,
                        "method": "speaker-test",
                        "message": "Stereo-Testton via speaker-test abgespielt.",
                    }
                )
            st_err = (res.stderr or res.stdout).strip()
            return (
                jsonify(
                    {
                        "ok": False,
                        "message": f"Testton fehlgeschlagen (paplay: {paplay_err}; speaker-test: {st_err})",
                    }
                ),
                500,
            )

        return (
            jsonify(
                {
                    "ok": False,
                    "message": f"Kein Audio-Testtool erfolgreich ({paplay_err}).",
                }
            ),
            500,
        )
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "message": "Zeitueberschreitung beim Abspielen des Testtons."}), 504
    except OSError as exc:
        return jsonify({"ok": False, "message": f"Audio-Test fehlgeschlagen: {exc}"}), 500
    finally:
        if tmp_wav and os.path.exists(tmp_wav):
            try:
                os.unlink(tmp_wav)
            except OSError:
                pass


@app.route("/touch-test-view", methods=["GET"])
def touch_test_view():
    return render_template("touch_test.html", config=load_config())


@app.route("/touch-test", methods=["POST"])
def touch_test():
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action", "toggle")).strip().lower()
    active_now = get_touch_test_pid() is not None

    if action == "stop" or (action == "toggle" and active_now):
        stop_touch_test()
        return jsonify(
            {
                "ok": True,
                "active": False,
                "message": "Touch-Testansicht wurde geschlossen.",
            }
        )

    if action in ("start", "toggle"):
        ok, msg = start_touch_test()
        status = 200 if ok else 500
        return jsonify({"ok": ok, "active": ok, "message": msg}), status

    return jsonify({"ok": False, "message": f"Unbekannte Aktion: {action}"}), 400


@app.route("/restart-browser", methods=["POST"])
def restart_browser():
    """Beendet den laufenden Chromium-Kiosk-Prozess, sodass der Watchdog ihn sauber neu startet."""
    signalled = restart_kiosk_browser_now()
    if signalled:
        return jsonify(
            {
                "ok": True,
                "message": "Chromium-Kiosk-Browser wird sauber neu gestartet (Openbox-Watchdog).",
            }
        )
    return jsonify(
        {
            "ok": True,
            "message": "Kein laufender Chromium-Prozess gefunden (Watchdog startet automatisch in X11).",
        }
    )


@app.route("/api/clear-cache", methods=["POST"])
def api_clear_cache():
    """Leert den Chromium-Browser-Cache (optional komplettes Profil) und startet den Browser neu."""
    payload = request.get_json(silent=True) or {}
    full_reset = bool(payload.get("full_reset", False))
    res = clear_kiosk_browser_cache(full_reset=full_reset)
    freed_txt = f"{res['freed_mb']:.1f} MB".replace(".", ",")
    if not res["ok"]:
        return (
            jsonify(
                {
                    **res,
                    "message": f"Cache teilweise geleert ({freed_txt}), mit Hinweisen – Browser wird neu geladen.",
                }
            ),
            200,
        )
    if full_reset:
        msg = f"Komplettes Browser-Profil zurueckgesetzt ({freed_txt} entfernt) – Kiosk-Browser wird neu geladen."
    else:
        msg = f"Browser-Cache geleert ({freed_txt} entfernt, Logins/Cookies behalten) – Kiosk-Browser wird neu geladen."
    return jsonify({**res, "message": msg})


@app.route("/api/screen-preview.jpg", methods=["GET"])
def api_screen_preview():
    """Liefert ein aktuelles skaliertes JPEG-Bild des Kiosk-Displays (DISPLAY=:0)."""
    try:
        max_dim = int(request.args.get("max_dim", "960"))
    except (TypeError, ValueError):
        max_dim = 960

    jpeg_bytes, screen_size, err_msg = capture_screen_preview_jpeg(max_dim=max_dim)
    if not jpeg_bytes:
        return jsonify({"ok": False, "message": err_msg or "Bildschirm-Vorschau nicht verfuegbar."}), 503

    sched_status = schedule_manager.evaluate(load_config(ensure_id=False))
    resp = Response(jpeg_bytes, mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["X-Screen-Size"] = screen_size
    resp.headers["X-Standby"] = "1" if sched_status.get("all_off") else "0"
    resp.headers["X-Browser-Running"] = "1" if is_browser_running() else "0"
    return resp


def _resolve_git_upstream(branch: str) -> str:
    res = run_git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], timeout=4)
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return f"origin/{branch or 'main'}"


@app.route("/api/update/check", methods=["GET"])
def api_update_check():
    """Prueft ueber git fetch, ob neue Commits/Versionen auf dem Remote verfuegbar sind."""
    ver = get_version_info()
    if not shutil.which("git") or not (REPO_DIR / ".git").exists():
        return jsonify({"ok": False, "message": "Kein Git-Repository unter /opt/kiosX gefunden.", **ver}), 400

    try:
        fetch_res = run_git(["fetch", "--quiet", "origin"], timeout=20)
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "message": "Zeitueberschreitung bei git fetch (Netzwerk pruefen).", **ver}), 504
    except OSError as exc:
        return jsonify({"ok": False, "message": f"Git-Fehler: {exc}", **ver}), 500

    if fetch_res.returncode != 0:
        err_out = (fetch_res.stderr or fetch_res.stdout).strip()
        auth_err = any(
            marker in err_out.lower()
            for marker in ("could not read username", "authentication failed", "permission denied", "terminal prompts disabled")
        )
        msg = (
            "Git-Authentifizierung fehlt fuer automatische Updates (SSH-Deploy-Key oder 'git config credential.helper store' einrichten)."
            if auth_err
            else f"Update-Pruefung fehlgeschlagen: {err_out}"
        )
        return jsonify({"ok": False, "auth_required": auth_err, "message": msg, **ver}), 502

    upstream = _resolve_git_upstream(ver["branch"])
    behind_res = run_git(["rev-list", "--count", f"HEAD..{upstream}"], timeout=5)
    ahead_res = run_git(["rev-list", "--count", f"{upstream}..HEAD"], timeout=5)
    remote_sha_res = run_git(["rev-parse", "--short", upstream], timeout=5)
    remote_ver_res = run_git(["show", f"{upstream}:VERSION"], timeout=5)
    log_res = run_git(["log", "--oneline", "-n", "10", f"HEAD..{upstream}"], timeout=5)
    dirty_res = run_git(["status", "--porcelain", "--untracked-files=no"], timeout=5)

    commits_behind = int(behind_res.stdout.strip()) if behind_res.returncode == 0 and behind_res.stdout.strip().isdigit() else 0
    commits_ahead = int(ahead_res.stdout.strip()) if ahead_res.returncode == 0 and ahead_res.stdout.strip().isdigit() else 0
    remote_commit = remote_sha_res.stdout.strip() if remote_sha_res.returncode == 0 else ""
    remote_version = remote_ver_res.stdout.strip() if remote_ver_res.returncode == 0 else ver["version"]
    changelog = [line.strip() for line in log_res.stdout.splitlines() if line.strip()] if log_res.returncode == 0 else []
    dirty = bool(dirty_res.stdout.strip()) if dirty_res.returncode == 0 else False

    update_available = commits_behind > 0
    msg = (
        f"Update verfuegbar: v{remote_version} ({remote_commit}) – {commits_behind} neuer Commit(s)."
        if update_available
        else f"kiosX ist aktuell ({ver['display']})."
    )
    return jsonify(
        {
            "ok": True,
            "current_version": ver["version"],
            "current_commit": ver["commit"],
            "branch": ver["branch"],
            "remote_version": remote_version,
            "remote_commit": remote_commit,
            "update_available": update_available,
            "commits_behind": commits_behind,
            "commits_ahead": commits_ahead,
            "changelog": changelog,
            "dirty": dirty,
            "message": msg,
        }
    )


@app.route("/api/update/apply", methods=["POST"])
def api_update_apply():
    """Fuehrt git pull --ff-only aus und startet Web-UI (oder install.sh --skip-netplan) asynchron neu."""
    if not _UPDATE_LOCK.acquire(blocking=False):
        return jsonify({"ok": False, "message": "Ein Update laeuft bereits."}), 409

    try:
        payload = request.get_json(silent=True) or {}
        force_install = bool(payload.get("full_install", False))

        if not shutil.which("git") or not (REPO_DIR / ".git").exists():
            return jsonify({"ok": False, "message": "Kein Git-Repository unter /opt/kiosX gefunden."}), 400

        dirty_res = run_git(["status", "--porcelain", "--untracked-files=no"], timeout=5)
        if dirty_res.returncode == 0 and dirty_res.stdout.strip():
            return (
                jsonify(
                    {
                        "ok": False,
                        "message": "Lokale uncommittete Aenderungen im Repo – Update abgebrochen (bitte per SSH pruefen).",
                    }
                ),
                409,
            )

        old_ver = get_version_info()
        old_head_res = run_git(["rev-parse", "HEAD"], timeout=5)
        old_head = old_head_res.stdout.strip() if old_head_res.returncode == 0 else ""

        try:
            pull_res = run_git(["pull", "--ff-only"], timeout=30)
        except subprocess.TimeoutExpired:
            return jsonify({"ok": False, "message": "Zeitueberschreitung bei git pull."}), 504

        if pull_res.returncode != 0:
            err_out = (pull_res.stderr or pull_res.stdout).strip()
            return jsonify({"ok": False, "message": f"git pull fehlgeschlagen: {err_out}"}), 500

        new_ver = get_version_info()
        new_head_res = run_git(["rev-parse", "HEAD"], timeout=5)
        new_head = new_head_res.stdout.strip() if new_head_res.returncode == 0 else ""

        changed_files: list[str] = []
        if old_head and new_head and old_head != new_head:
            diff_res = run_git(["diff", "--name-only", f"{old_head}..{new_head}"], timeout=5)
            if diff_res.returncode == 0:
                changed_files = [f.strip() for f in diff_res.stdout.splitlines() if f.strip()]

        updated = bool(old_head != new_head)
        needs_install = force_install or ("install.sh" in changed_files)

        if not updated and not force_install:
            return jsonify(
                {
                    "ok": True,
                    "updated": False,
                    "restarting": False,
                    "version": new_ver["version"],
                    "commit": new_ver["commit"],
                    "message": f"Bereits auf dem neuesten Stand ({new_ver['display']}).",
                }
            )

        # Verzoegerten Neustart / install.sh im Hintergrund ausfuehren, damit HTTP-Antwort sauber ankommt
        if needs_install:
            bg_cmd = f"sleep 1; sudo -n /usr/bin/bash {REPO_DIR}/install.sh --skip-netplan >/tmp/kiosx-update.log 2>&1 || sudo -n /usr/bin/systemctl restart {SERVICE_NAME} >>/tmp/kiosx-update.log 2>&1"
        else:
            bg_cmd = f"sleep 1; sudo -n /usr/bin/systemctl restart {SERVICE_NAME} >/tmp/kiosx-update.log 2>&1"

        restarting = True
        try:
            subprocess.Popen(
                ["/bin/sh", "-c", bg_cmd],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            restarting = False

        mode_txt = "Vollstaendiges Update (install.sh --skip-netplan)" if needs_install else "Web-UI Neustart"
        return jsonify(
            {
                "ok": True,
                "updated": updated,
                "restarting": restarting,
                "full_install": needs_install,
                "old_version": old_ver["version"],
                "new_version": new_ver["version"],
                "new_commit": new_ver["commit"],
                "changed_files": changed_files,
                "message": f"Update auf {new_ver['display']} geladen – {mode_txt} laeuft...",
            }
        )
    finally:
        _UPDATE_LOCK.release()


@app.route("/api/display-power", methods=["POST"])
def api_display_power():
    """Schaltet dauerhaft auf 'Immer ein' (always_on/on), 'Zeitplan-Automatik' (schedule/auto) oder 'Standby' (off)."""
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action", "")).strip().lower()
    target = str(payload.get("target", "both")).strip().lower()

    if action not in ("always_on", "on", "schedule", "auto", "off"):
        return jsonify({"ok": False, "message": "Ungueltige Aktion (erlaubt: always_on, on, schedule, auto, off)."}), 400
    if target not in ("both", "primary", "secondary"):
        return jsonify({"ok": False, "message": "Ungueltiges Ziel (erlaubt: both, primary, secondary)."}), 400

    # Bei globalem Umschalten (both) wird 'Immer ein' bzw. 'Zeitplan-Automatik' dauerhaft in config.json gespeichert,
    # sodass Neustarts/Updates/Speichervorgaenge den gewuenschten Modus niemals wieder ueberschreiben!
    if target == "both" and action in ("always_on", "on", "schedule", "auto"):
        cfg = load_config(ensure_id=False)
        sched = cfg.setdefault("schedule", make_default_schedule())
        enable_sched = action in ("schedule", "auto")
        sched["enabled"] = enable_sched
        try:
            save_config_atomic(cfg)
        except OSError as exc:
            return jsonify({"ok": False, "message": f"Konnte Modus nicht speichern: {exc}"}), 500
        schedule_manager.clear_overrides()
        res = schedule_manager.sync_now(cfg=cfg, force=True)
        schedule_manager.trigger_wakeup()
        msg = (
            "Modus 'Immer ein' dauerhaft aktiviert – Display bleibt eingeschaltet (kein automatischer Standby)."
            if not enable_sched
            else "Modus 'Zeitplan-Automatik' dauerhaft aktiviert und sofort angewendet."
        )
        return jsonify(
            {
                "ok": res["apply_ok"],
                "message": msg,
                "schedule_enabled": enable_sched,
                "schedule_status": res["status"],
                "warnings": res["warnings"],
            }
        )

    norm_action = "on" if action == "always_on" else ("auto" if action == "schedule" else action)
    res = schedule_manager.set_override(action=norm_action, target=target)
    status = res["status"]
    labels = {
        "on": "Display eingeschaltet (manuelle Uebersteuerung aktiv – Aufloesung, Touch & Audio wiederhergestellt).",
        "off": "Display(s) in manuellen Standby versetzt (Touch gesperrt, Audio stummgeschaltet).",
        "auto": "Zeitplan-Automatik wieder aktiv.",
    }
    return jsonify(
        {
            "ok": res["apply_ok"],
            "message": labels[norm_action],
            "schedule_enabled": bool(status.get("enabled", False)),
            "schedule_status": status,
            "warnings": res["warnings"],
        }
    )


@app.route("/api/identify", methods=["POST"])
def api_identify():
    """Blendet Kiosk-ID & Infos fuer N Sekunden am Display ein (ohne Browser-Neustart)."""
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action", "start")).strip().lower()

    if action == "stop":
        stop_identify_overlay()
        return jsonify({"ok": True, "active": False, "message": "Info-Overlay wurde geschlossen."})

    if action not in ("start", "toggle"):
        return jsonify({"ok": False, "message": f"Unbekannte Aktion: {action}"}), 400

    try:
        seconds = int(payload.get("seconds", 10))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "message": "Ungueltige Anzeigedauer."}), 400

    seconds = max(3, min(60, seconds))
    ok, msg, method = start_identify_overlay(seconds=seconds)
    return jsonify({"ok": ok, "active": ok, "seconds": seconds, "method": method, "message": msg}), (200 if ok else 500)


@app.route("/api/local-ui", methods=["POST"])
def api_local_ui():
    """Oeffnet, schliesst oder wechselt (toggle) die lokale Web-UI direkt am Kiosk-Bildschirm."""
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action", "open")).strip().lower()

    if action == "toggle":
        if is_local_ui_running():
            stop_local_ui()
            return jsonify({"ok": True, "active": False, "message": "Lokale Web-UI wurde geschlossen."})
        ok, msg = start_local_ui()
        return jsonify({"ok": ok, "active": ok, "message": msg}), (200 if ok else 500)

    if action in ("close", "stop"):
        stop_local_ui()
        return jsonify({"ok": True, "active": False, "message": "Lokale Web-UI wurde geschlossen."})

    if action in ("open", "start"):
        ok, msg = start_local_ui()
        return jsonify({"ok": ok, "active": ok, "message": msg}), (200 if ok else 500)

    return jsonify({"ok": False, "message": f"Unbekannte Aktion: {action}"}), 400


def validate_hostname(raw: str) -> tuple[str | None, str | None]:
    """Validiert einen Linux-/mDNS-Hostnamen (RFC 1123, Kleinbuchstaben)."""
    name = str(raw or "").strip().lower()
    if not name:
        return None, "Bitte einen Rechnernamen eingeben."
    if len(name) > 63:
        return None, "Rechnername darf maximal 63 Zeichen lang sein."
    if not re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", name):
        return (
            None,
            "Ungueltiger Rechnername. Erlaubt sind Kleinbuchstaben (a-z), Ziffern (0-9) und Bindestrich (nicht am Anfang/Ende).",
        )
    if name in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"):
        return None, f"Der reservierte Name '{name}' ist nicht erlaubt."
    return name, None


@app.route("/api/system-hostname", methods=["POST"])
def api_system_hostname():
    """Aendert den System-Hostnamen (hostnamectl, /etc/hosts, avahi-daemon) ohne sudoers-Wildcards."""
    payload = request.get_json(silent=True) or {}
    new_host, err_msg = validate_hostname(payload.get("hostname", ""))
    if err_msg or not new_host:
        return jsonify({"ok": False, "message": err_msg or "Ungueltiger Rechnername."}), 400

    old_host = socket.gethostname().strip()
    if new_host == old_host:
        cfg = load_config(ensure_id=False)
        return jsonify(
            {
                "ok": True,
                "changed": False,
                "hostname": new_host,
                "mdns_url": f"http://{new_host}.local:{LISTEN_PORT}",
                "info": build_device_info(cfg),
                "message": f"Rechnername ist bereits '{new_host}'.",
            }
        )

    if not SET_HOSTNAME_SCRIPT.is_file():
        return jsonify({"ok": False, "message": f"Hilfsskript nicht gefunden: {SET_HOSTNAME_SCRIPT}"}), 500

    if os.geteuid() != 0:
        chk = subprocess.run(
            ["sudo", "-n", "-l", "/usr/bin/bash", str(SET_HOSTNAME_SCRIPT)],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        if chk.returncode != 0:
            return (
                jsonify(
                    {
                        "ok": False,
                        "message": "Fehlende sudoers-Berechtigung fuer set-hostname.sh – bitte einmal 'sudo bash /opt/kiosX/install.sh --skip-netplan' ausfuehren.",
                    }
                ),
                403,
            )
        cmd = ["sudo", "-n", "/usr/bin/bash", str(SET_HOSTNAME_SCRIPT)]
    else:
        cmd = ["/usr/bin/bash", str(SET_HOSTNAME_SCRIPT)]

    try:
        PENDING_HOSTNAME_PATH.parent.mkdir(parents=True, exist_ok=True)
        PENDING_HOSTNAME_PATH.write_text(new_host + "\n", encoding="utf-8")
        try:
            os.chmod(PENDING_HOSTNAME_PATH, 0o660)
        except OSError:
            pass
    except OSError as exc:
        return jsonify({"ok": False, "message": f"Konnte Ziel-Hostnamen nicht uebergeben: {exc}"}), 500

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
    except subprocess.TimeoutExpired:
        PENDING_HOSTNAME_PATH.unlink(missing_ok=True)
        return jsonify({"ok": False, "message": "Zeitueberschreitung beim Aendern des Rechnernamens."}), 504
    except OSError as exc:
        PENDING_HOSTNAME_PATH.unlink(missing_ok=True)
        return jsonify({"ok": False, "message": f"Fehler beim Aendern des Rechnernamens: {exc}"}), 500

    if res.returncode != 0:
        err_out = (res.stderr or res.stdout).strip() or f"Exit-Code {res.returncode}"
        return jsonify({"ok": False, "message": f"Rechnername konnte nicht geaendert werden: {err_out}"}), 500

    cfg = load_config(ensure_id=False)
    mdns_manager.sync_now(cfg.get("device_id"))
    info = build_device_info(cfg)
    return jsonify(
        {
            "ok": True,
            "changed": True,
            "old_hostname": old_host,
            "hostname": info["hostname"],
            "mdns_url": f"http://{info['hostname']}.local:{LISTEN_PORT}",
            "info": info,
            "message": f"Rechnername geaendert: '{old_host}' → '{info['hostname']}' (neu erreichbar unter http://{info['hostname']}.local:{LISTEN_PORT}).",
        }
    )


def is_tailscale_client(remote_addr: str | None) -> bool:
    """Prueft, ob die aktuelle HTTP-Anfrage ueber eine Tailscale-IP eingeht."""
    if not remote_addr:
        return False
    addr_clean = remote_addr.split("%", 1)[0].strip()
    try:
        ip_obj = ipaddress.ip_address(addr_clean)
    except ValueError:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in TAILSCALE_V4:
        return True
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj in TAILSCALE_V6:
        return True
    return False


def get_tailscale_status() -> dict[str, Any]:
    """Liest den aktuellen Tailscale-/Tailnet-Status ohne Root-Rechte."""
    ts_bin = shutil.which("tailscale")
    base: dict[str, Any] = {
        "installed": bool(ts_bin),
        "version": "",
        "backend_state": "NotInstalled" if not ts_bin else "Unknown",
        "logged_in": False,
        "connected": False,
        "offline_warning": False,
        "needs_login": False,
        "online": False,
        "health": [],
        "ip": "",
        "ips": [],
        "hostname": "",
        "dns_name": "",
        "auth_url": "",
        "ui_url": "",
        "error": "",
    }
    if not ts_bin:
        return base

    try:
        v_res = subprocess.run([ts_bin, "version"], capture_output=True, text=True, timeout=3, check=False)
        if v_res.returncode == 0 and v_res.stdout.strip():
            base["version"] = v_res.stdout.strip().splitlines()[0].strip()
    except Exception:
        pass

    try:
        s_res = subprocess.run([ts_bin, "status", "--json"], capture_output=True, text=True, timeout=4, check=False)
    except Exception as exc:
        base["error"] = str(exc)
        return base

    raw = (s_res.stdout or "").strip()
    if not raw:
        err_txt = (s_res.stderr or "").strip()
        if "stopped" in err_txt.lower() or "not running" in err_txt.lower() or "connect" in err_txt.lower():
            base["backend_state"] = "Stopped"
            base["needs_login"] = True
        base["error"] = err_txt
        return base

    try:
        data = json.loads(raw)
    except Exception as exc:
        base["error"] = f"Status-JSON ungueltig: {exc}"
        return base

    state = str(data.get("BackendState") or "Unknown")
    ips = [str(x) for x in (data.get("TailscaleIPs") or []) if x]
    ipv4 = next((x for x in ips if "." in x), ips[0] if ips else "")
    self_info = data.get("Self") or {}
    dns_name = str(self_info.get("DNSName") or "").rstrip(".")
    auth_url = str(data.get("AuthURL") or "").strip()

    # Fallback: Login-URL aus /tmp/kiosx-tailscale-login.log auslesen, falls NeedsLogin aktiv
    if not auth_url and state in ("NeedsLogin", "NoState") and TAILSCALE_LOGIN_LOG.is_file():
        try:
            log_txt = TAILSCALE_LOGIN_LOG.read_text(encoding="utf-8", errors="ignore")
            matches = re.findall(r"https://login\.tailscale\.com/\S+", log_txt)
            if matches:
                auth_url = matches[-1].rstrip(".,;)")
        except OSError:
            pass

    online = bool(self_info.get("Online", False))
    health_list = [str(h).strip() for h in (data.get("Health") or []) if str(h).strip()]
    logged_in = state == "Running" and bool(ipv4)
    connected = logged_in and online
    offline_warning = logged_in and not online
    base.update(
        {
            "backend_state": state,
            "logged_in": logged_in,
            "connected": connected,
            "offline_warning": offline_warning,
            "needs_login": state in ("NeedsLogin", "NoState", "Stopped"),
            "online": online,
            "health": health_list,
            "ip": ipv4,
            "ips": ips,
            "hostname": str(self_info.get("HostName") or ""),
            "dns_name": dns_name,
            "auth_url": auth_url if not logged_in else "",
            "ui_url": f"http://{ipv4}:{LISTEN_PORT}" if logged_in else "",
        }
    )
    return base


@app.route("/api/tailscale/status", methods=["GET"])
def api_tailscale_status():
    return jsonify(
        {
            "ok": True,
            "tailscale": get_tailscale_status(),
            "client_via_tailscale": is_tailscale_client(request.remote_addr),
        }
    )


@app.route("/api/tailscale/qr.svg", methods=["GET"])
def api_tailscale_qr():
    """Erzeugt einen SVG-QR-Code ausschliesslich fuer die aktive Tailscale-AuthURL."""
    status = get_tailscale_status()
    auth_url = status.get("auth_url") or ""
    if not auth_url.startswith("https://"):
        return Response(status=404)
    svg = generate_qr_svg(auth_url)
    if not svg:
        return Response(status=404)
    return Response(
        svg,
        mimetype="image/svg+xml",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.route("/api/tailscale/action", methods=["POST"])
def api_tailscale_action():
    """Steuert Tailscale (login, authkey, logout, install) ueber scripts/tailscale-ctl.sh ohne Wildcards."""
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action") or "").strip().lower()
    authkey = str(payload.get("authkey") or "").strip()

    if action not in ("login", "authkey", "logout", "install", "restart"):
        return jsonify({"ok": False, "message": "Ungueltige Tailscale-Aktion (erlaubt: login, authkey, logout, install, restart)."}), 400

    if action == "authkey":
        if not authkey or any(ch.isspace() for ch in authkey) or len(authkey) < 12:
            return jsonify({"ok": False, "message": "Bitte einen gueltigen Tailscale Auth-Key eingeben (z. B. tskey-auth-...)."}), 400

    if not TAILSCALE_CTL_SCRIPT.is_file():
        return jsonify({"ok": False, "message": f"Hilfsskript nicht gefunden: {TAILSCALE_CTL_SCRIPT}"}), 500

    if not _TAILSCALE_LOCK.acquire(blocking=False):
        return jsonify({"ok": False, "message": "Eine Tailscale-Aktion laeuft bereits – bitte kurz warten."}), 409

    try:
        if os.geteuid() != 0:
            chk = subprocess.run(
                ["sudo", "-n", "-l", "/usr/bin/bash", str(TAILSCALE_CTL_SCRIPT)],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            if chk.returncode != 0:
                return (
                    jsonify(
                        {
                            "ok": False,
                            "message": "Fehlende sudoers-Berechtigung fuer tailscale-ctl.sh – bitte einmal 'sudo bash /opt/kiosX/install.sh --skip-netplan' ausfuehren.",
                        }
                    ),
                    403,
                )
            cmd = ["sudo", "-n", "/usr/bin/bash", str(TAILSCALE_CTL_SCRIPT)]
        else:
            cmd = ["/usr/bin/bash", str(TAILSCALE_CTL_SCRIPT)]

        try:
            PENDING_TAILSCALE_PATH.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(PENDING_TAILSCALE_PATH), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"action": action, "authkey": authkey if action == "authkey" else ""}, fh)
                fh.write("\n")
        except OSError as exc:
            return jsonify({"ok": False, "message": f"Konnte Tailscale-Auftrag nicht schreiben: {exc}"}), 500

        timeout_sec = 180 if action == "install" else 45
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec, check=False)
        except subprocess.TimeoutExpired:
            PENDING_TAILSCALE_PATH.unlink(missing_ok=True)
            return jsonify({"ok": False, "message": f"Zeitueberschreitung bei Tailscale-Aktion '{action}'."}), 504
        except OSError as exc:
            PENDING_TAILSCALE_PATH.unlink(missing_ok=True)
            return jsonify({"ok": False, "message": f"Fehler bei Tailscale-Aktion '{action}': {exc}"}), 500
        finally:
            PENDING_TAILSCALE_PATH.unlink(missing_ok=True)

        status = get_tailscale_status()
        if res.returncode != 0:
            err_out = (res.stderr or res.stdout).strip() or f"Exit-Code {res.returncode}"
            return jsonify({"ok": False, "message": f"Tailscale-Aktion fehlgeschlagen: {err_out}", "tailscale": status}), 500

        if action == "install":
            msg = f"Tailscale installiert ({status.get('version') or 'bereit'}) – du kannst das Geraet jetzt verbinden."
        elif action == "login":
            if status["connected"]:
                msg = f"Tailscale ist bereits verbunden ({status['ip']})."
            elif status["auth_url"]:
                msg = "Login-Link erstellt – bitte Link oeffnen oder QR-Code scannen und anmelden."
            else:
                msg = "Anmeldevorgang gestartet – warte auf Login-Link..."
        elif action == "authkey":
            msg = (
                f"Erfolgreich mit Tailnet verbunden ({status['ip']})."
                if status["connected"]
                else "Auth-Key uebermittelt – pruefe Verbindungsstatus."
            )
        elif action == "restart":
            msg = (
                f"Tailscale-Dienst neu gestartet – online ({status['ip']})."
                if status["connected"]
                else "Tailscale-Dienst neu gestartet (noch offline – Internet/WLAN pruefen)."
            )
        else:
            msg = "Geraet wurde vom Tailnet getrennt."

        cfg = load_config(ensure_id=False)
        return jsonify(
            {
                "ok": True,
                "action": action,
                "message": msg,
                "tailscale": status,
                "info": build_device_info(cfg),
            }
        )
    finally:
        _TAILSCALE_LOCK.release()


def get_network_config_summary() -> dict[str, Any]:
    """Liest bekannte WLAN-SSIDs (ohne Passwoerter!) und den aktiven Verbindungsmodus."""
    mode = "auto"
    selected_ssid = ""
    ssids: list[str] = []

    if NETWORK_STATE_PATH.is_file():
        try:
            data = json.loads(NETWORK_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if data.get("mode") in ("auto", "ethernet", "wifi"):
                    mode = str(data["mode"])
                selected_ssid = str(data.get("selected_ssid") or "")
                for s in data.get("ssids") or []:
                    s_clean = str(s or "").strip()
                    if s_clean and s_clean not in ssids:
                        ssids.append(s_clean)
        except Exception:
            pass

    # Fallback / Ergaenzung aus wifi.conf (nur SSID-Namen, niemals Passwoerter!)
    if WIFI_CONF_PATH.is_file():
        try:
            for line in WIFI_CONF_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                ssid = s.split("=", 1)[0].strip()
                if ssid and ssid not in ssids:
                    ssids.append(ssid)
        except OSError:
            pass

    live = get_network_status()
    return {
        "mode": mode,
        "selected_ssid": selected_ssid,
        "ssids": ssids,
        "live": live,
        "has_wifi": len(live.get("wifi") or []) > 0,
        "has_ethernet": len(live.get("ethernet") or []) > 0,
    }


@app.route("/api/network/config", methods=["GET"])
def api_network_config():
    return jsonify({"ok": True, "network": get_network_config_summary()})


@app.route("/api/network/action", methods=["POST"])
def api_network_action():
    """Steuert Netzwerk-Auswahl & WLAN-Profile ueber scripts/network-ctl.sh ohne Wildcards."""
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action") or "").strip().lower()
    if action not in ("select", "add-wifi", "delete-wifi", "scan", "sync-info"):
        return jsonify({"ok": False, "message": "Ungueltige Netzwerk-Aktion."}), 400

    req_obj: dict[str, Any] = {"action": action}
    if action == "select":
        mode = str(payload.get("mode") or "auto").strip().lower()
        ssid = str(payload.get("ssid") or "").strip()
        if mode not in ("auto", "ethernet", "wifi"):
            return jsonify({"ok": False, "message": "Ungueltiger Modus (erlaubt: auto, ethernet, wifi)."}), 400
        if mode == "wifi" and not ssid:
            return jsonify({"ok": False, "message": "Bitte ein WLAN auswaehlen."}), 400
        req_obj.update({"mode": mode, "ssid": ssid})
    elif action == "add-wifi":
        ssid = str(payload.get("ssid") or "").strip()
        password = str(payload.get("password") or "")
        connect_now = bool(payload.get("connect_now", True))
        if not ssid or len(ssid) > 64 or any(c in ssid for c in ("\n", "\r", "\x00")):
            return jsonify({"ok": False, "message": "Bitte eine gueltige WLAN-SSID eingeben (max. 64 Zeichen)."}), 400
        if password and (len(password) < 8 or len(password) > 128 or any(c in password for c in ("\n", "\r", "\x00"))):
            return jsonify({"ok": False, "message": "WPA-Passwort muss 8 bis 128 Zeichen lang sein (oder leer fuer offenes WLAN)."}), 400
        req_obj.update({"ssid": ssid, "password": password, "connect_now": connect_now})
    elif action == "delete-wifi":
        ssid = str(payload.get("ssid") or "").strip()
        if not ssid:
            return jsonify({"ok": False, "message": "Bitte eine SSID zum Entfernen angeben."}), 400
        req_obj["ssid"] = ssid

    if not NETWORK_CTL_SCRIPT.is_file():
        return jsonify({"ok": False, "message": f"Hilfsskript nicht gefunden: {NETWORK_CTL_SCRIPT}"}), 500

    if not _NETWORK_LOCK.acquire(blocking=False):
        return jsonify({"ok": False, "message": "Eine Netzwerkaenderung laeuft bereits – bitte kurz warten."}), 409

    try:
        if os.geteuid() != 0:
            chk = subprocess.run(
                ["sudo", "-n", "-l", "/usr/bin/bash", str(NETWORK_CTL_SCRIPT)],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            if chk.returncode != 0:
                return (
                    jsonify(
                        {
                            "ok": False,
                            "message": "Fehlende sudoers-Berechtigung fuer network-ctl.sh – bitte einmal 'sudo bash /opt/kiosX/install.sh --skip-netplan' ausfuehren.",
                        }
                    ),
                    403,
                )
            cmd = ["sudo", "-n", "/usr/bin/bash", str(NETWORK_CTL_SCRIPT)]
        else:
            cmd = ["/usr/bin/bash", str(NETWORK_CTL_SCRIPT)]

        try:
            PENDING_NETWORK_PATH.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(PENDING_NETWORK_PATH), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(req_obj, fh)
                fh.write("\n")
        except OSError as exc:
            return jsonify({"ok": False, "message": f"Konnte Netzwerk-Auftrag nicht schreiben: {exc}"}), 500

        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=45, check=False)
        except subprocess.TimeoutExpired:
            PENDING_NETWORK_PATH.unlink(missing_ok=True)
            return jsonify({"ok": False, "message": "Zeitueberschreitung bei der Netzwerkaenderung."}), 504
        except OSError as exc:
            PENDING_NETWORK_PATH.unlink(missing_ok=True)
            return jsonify({"ok": False, "message": f"Fehler bei der Netzwerkaenderung: {exc}"}), 500
        finally:
            PENDING_NETWORK_PATH.unlink(missing_ok=True)

        if res.returncode != 0:
            err_out = (res.stderr or res.stdout).strip() or f"Exit-Code {res.returncode}"
            return jsonify({"ok": False, "message": err_out, "network": get_network_config_summary()}), 500

        if action == "scan":
            scan_data: dict[str, Any] = {"ok": False, "networks": [], "error": "Kein Scan-Ergebnis."}
            if WIFI_SCAN_PATH.is_file():
                try:
                    scan_data = json.loads(WIFI_SCAN_PATH.read_text(encoding="utf-8"))
                except Exception:
                    pass
            return jsonify(
                {
                    "ok": bool(scan_data.get("ok", True)),
                    "networks": scan_data.get("networks") or [],
                    "message": scan_data.get("error") or f"{len(scan_data.get('networks') or [])} WLAN(s) in Reichweite gefunden.",
                    "network": get_network_config_summary(),
                }
            )

        if action == "select":
            mode = req_obj["mode"]
            ssid = req_obj.get("ssid", "")
            msg = (
                "Verbindung auf 'Nur Ethernet (LAN)' umgestellt."
                if mode == "ethernet"
                else (f"Verbindung auf WLAN '{ssid}' umgestellt." if mode == "wifi" else "Verbindung auf 'Automatisch (Ethernet + alle WLANs)' umgestellt.")
            )
        elif action == "add-wifi":
            msg = (
                f"WLAN '{req_obj['ssid']}' gespeichert und aktiviert."
                if req_obj.get("connect_now")
                else f"WLAN '{req_obj['ssid']}' gespeichert."
            )
        elif action == "delete-wifi":
            msg = f"WLAN '{req_obj['ssid']}' wurde entfernt."
        else:
            msg = "Netzwerk-Profile synchronisiert."

        return jsonify({"ok": True, "message": msg, "network": get_network_config_summary()})
    finally:
        _NETWORK_LOCK.release()


@app.route("/api/system-power", methods=["POST"])
def api_system_power():
    """Fuehrt einen sauberen System-Neustart (reboot) oder Shutdown (poweroff) aus."""
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action", "")).strip().lower()

    cmd_map = {
        "reboot": ("/usr/bin/systemctl", "reboot", "Kiosk wird jetzt neu gestartet..."),
        "shutdown": ("/usr/bin/systemctl", "poweroff", "Kiosk wird jetzt heruntergefahren..."),
    }
    if action not in cmd_map:
        return jsonify({"ok": False, "message": "Ungueltige Aktion (erlaubt: reboot, shutdown)."}), 400

    systemctl_bin, subcmd, ok_msg = cmd_map[action]

    # Pruefen, ob sudoers-Regel vorhanden ist (Root darf immer)
    if os.geteuid() != 0:
        chk = subprocess.run(
            ["sudo", "-n", "-l", systemctl_bin, subcmd],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        if chk.returncode != 0:
            return (
                jsonify(
                    {
                        "ok": False,
                        "message": "Fehlende Berechtigung fuer Reboot/Shutdown – bitte einmal 'sudo bash /opt/kiosX/install.sh --skip-netplan' ausfuehren.",
                    }
                ),
                500,
            )
        bg_cmd = f"sleep 1; sudo -n {systemctl_bin} {subcmd}"
    else:
        bg_cmd = f"sleep 1; {systemctl_bin} {subcmd}"

    try:
        subprocess.Popen(
            ["/bin/sh", "-c", bg_cmd],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return jsonify({"ok": False, "message": f"Systembefehl fehlgeschlagen: {exc}"}), 500

    return jsonify({"ok": True, "action": action, "message": ok_msg})


@app.route("/api/apps/jukebox/status", methods=["GET"])
def api_jukebox_status():
    cfg = load_config(ensure_id=False)
    return jsonify({"ok": True, "mode": cfg.get("mode", "website"), "jukebox": jukebox_manager.get_status(cfg)})


@app.route("/api/apps/jukebox/install", methods=["POST"])
def api_jukebox_install():
    payload = request.get_json(silent=True) or {}
    cfg = load_config()
    jb = cfg["apps"]["jukebox"]

    if isinstance(payload.get("music_dir"), str) and payload["music_dir"].strip():
        music_dir = payload["music_dir"].strip()
        if not music_dir.startswith("/"):
            return jsonify({"ok": False, "message": "Musikordner muss ein absoluter Pfad sein (z. B. /srv/musik)."}), 400
        jb["music_dir"] = music_dir

    if "port" in payload and payload["port"] is not None:
        try:
            port = int(payload["port"])
            if not (1024 <= port <= 65535) or port == LISTEN_PORT:
                return jsonify({"ok": False, "message": f"Port muss zwischen 1024 und 65535 liegen (und != {LISTEN_PORT})."}), 400
            jb["port"] = port
        except (TypeError, ValueError):
            return jsonify({"ok": False, "message": "Ungueltige Portnummer."}), 400

    try:
        save_config_atomic(cfg)
    except OSError as exc:
        return jsonify({"ok": False, "message": f"Konnte config.json nicht speichern: {exc}"}), 500

    activate_mode = bool(payload.get("activate_mode", True))
    start_after = bool(payload.get("start_after", True))
    ok, msg = jukebox_manager.start_install(cfg, activate_mode=activate_mode, start_after=start_after)
    return jsonify({"ok": ok, "message": msg, "jukebox": jukebox_manager.get_status(cfg)}), (200 if ok else 500)


@app.route("/api/apps/jukebox/install-log", methods=["GET"])
def api_jukebox_install_log():
    cfg = load_config(ensure_id=False)
    data = jukebox_manager.get_install_log()
    data["jukebox"] = jukebox_manager.get_status(cfg)
    return jsonify(data)


@app.route("/api/apps/jukebox/action", methods=["POST"])
def api_jukebox_action():
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action", "")).strip().lower()
    cfg = load_config(ensure_id=False)

    if action == "update":
        was_running = jukebox_manager.get_status(cfg)["running"]
        ok, msg = jukebox_manager.start_install(
            cfg,
            activate_mode=(cfg.get("mode") == "jukebox"),
            start_after=was_running or (cfg.get("mode") == "jukebox"),
        )
        return jsonify({"ok": ok, "updating": ok, "message": msg, "jukebox": jukebox_manager.get_status(cfg)}), (200 if ok else 500)

    ok, msg = jukebox_manager.run_action(action, cfg)
    if ok and action in ("start", "restart") and cfg.get("mode") == "jukebox":
        restart_kiosk_browser_now()
    return jsonify({"ok": ok, "message": msg, "jukebox": jukebox_manager.get_status(cfg)}), (200 if ok else 500)


@app.route("/api/apps/jukebox/logs", methods=["GET"])
def api_jukebox_logs():
    try:
        lines = int(request.args.get("lines", "40"))
    except ValueError:
        lines = 40
    cfg = load_config(ensure_id=False)
    return jsonify(jukebox_manager.get_logs(cfg, lines=lines))


if __name__ == "__main__":
    # Kiosk-ID beim Start sicherstellen, mDNS-Alias, Zeitplan & Admin-Touch-Geste starten
    boot_cfg = load_config(ensure_id=True)
    mdns_manager.start()
    schedule_manager.start()
    gesture_monitor.start()
    if boot_cfg.get("mode") == "jukebox" and jukebox_manager.is_installed(boot_cfg):
        threading.Thread(
            target=lambda: jukebox_manager.run_action("start", boot_cfg),
            name="kiosx-jukebox-boot",
            daemon=True,
        ).start()
    app.run(host=LISTEN_HOST, port=LISTEN_PORT, debug=False, threaded=True)
