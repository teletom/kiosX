#!/usr/bin/env bash
# =============================================================================
# kiosX Helper: Netzwerk- & WLAN-Verwaltung (Netplan + sicheres Rollback)
# =============================================================================
# Liest Auftraege aus /etc/kiosk/.pending-network (JSON, 0600) und loescht sie
# sofort wieder (keine sudoers-Wildcards, Passwoerter nur root-only in
# /etc/kiosk/wifi-profiles.json mit 0600).
#
# Aktionen:
#   sync-info  : Synchronisiert bekannte SSIDs aus Netplan & wifi.conf
#   select     : Waehlt Verbindungsmodus (auto | ethernet | wifi + ssid)
#   add-wifi   : Fuegt neues WLAN (SSID + Passwort) hinzu & verbindet optional
#   delete-wifi: Entfernt gespeichertes WLAN
#   scan       : Scannt verfuegbare WLANs in Reichweite (iw)
# =============================================================================

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WIFI_CONF="${REPO_DIR}/wifi.conf"
CONFIG_DIR="/etc/kiosk"
PROFILES_FILE="${CONFIG_DIR}/wifi-profiles.json"
STATE_FILE="${CONFIG_DIR}/network-state.json"
PENDING_FILE="${KIOSX_PENDING_NETWORK:-${CONFIG_DIR}/.pending-network}"
SCAN_OUT_FILE="/tmp/kiosx-wifi-scan.json"
TARGET_YAML="/etc/netplan/50-kiosx-network.yaml"
SERVICE_FILE="/etc/systemd/system/kiosk-ui.service"

log()  { printf '[kiosX-Net] %s\n' "$*"; }
err()  { printf '[kiosX-Net ERROR] %s\n' "$*" >&2; }

cleanup() {
    rm -f "${PENDING_FILE}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

if [[ "${EUID}" -ne 0 ]]; then
    err "Bitte mit Root-Rechten ausfuehren (sudo bash $0)."
    exit 1
fi

mkdir -p "${CONFIG_DIR}"

# Kiosk-Benutzer fuer Dateiberechtigungen der oeffentlichen State-Datei (ohne Passwoerter) ermitteln
KIOSK_USER=""
if [[ -r "${SERVICE_FILE}" ]]; then
    KIOSK_USER="$(awk -F= '/^User=/ {print $2; exit}' "${SERVICE_FILE}")"
fi
if [[ -z "${KIOSK_USER}" && -e "${CONFIG_DIR}/config.json" ]]; then
    KIOSK_USER="$(stat -c '%U' "${CONFIG_DIR}/config.json" 2>/dev/null || true)"
fi

# Direktaufruf mit --sync-info (z. B. aus install.sh) unterstuetzen
DIRECT_ACTION=""
if [[ "${1:-}" == "--sync-info" ]]; then
    DIRECT_ACTION="sync-info"
fi

python3 - "${DIRECT_ACTION}" "${PENDING_FILE}" "${PROFILES_FILE}" "${STATE_FILE}" "${WIFI_CONF}" "${TARGET_YAML}" "${SCAN_OUT_FILE}" "${KIOSK_USER}" <<'PYNET'
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

direct_action, pending_p, profiles_p, state_p, wifi_conf_p, target_yaml_p, scan_out_p, kiosk_user = sys.argv[1:9]
pending_path = Path(pending_p)
profiles_path = Path(profiles_p)
state_path = Path(state_p)
wifi_conf_path = Path(wifi_conf_p)
target_yaml_path = Path(target_yaml_p)
scan_out_path = Path(scan_out_p)


def chown_kiosk(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    if kiosk_user:
        try:
            import pwd
            pw = pwd.getpwnam(kiosk_user)
            os.chown(path, pw.pw_uid, pw.pw_gid)
        except Exception:
            pass


def load_profiles() -> dict[str, str]:
    """Laedt gespeicherte SSID -> Passwort Paare aus wifi-profiles.json, Netplan & wifi.conf."""
    profiles: dict[str, str] = {}

    # 1. Standard-WLANs aus wifi.conf
    if wifi_conf_path.is_file():
        for line in wifi_conf_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            ssid, pwd = s.split("=", 1)
            ssid = ssid.strip()
            if ssid:
                profiles[ssid] = pwd

    # 2. Bestehende Netplan-Access-Points auslesen (uebernimmt auch manuell gepflegte Netplan-WLANs)
    netplan_dir = Path("/etc/netplan")
    if netplan_dir.is_dir():
        for yf in sorted(list(netplan_dir.glob("*.yaml")) + list(netplan_dir.glob("*.yml"))):
            try:
                text = yf.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            in_ap = False
            ap_indent = -1
            cur_ssid = None
            for raw_line in text.splitlines():
                if not raw_line.strip() or raw_line.lstrip().startswith("#"):
                    continue
                indent = len(raw_line) - len(raw_line.lstrip(" "))
                stripped = raw_line.strip()
                if stripped == "access-points:":
                    in_ap = True
                    ap_indent = indent
                    cur_ssid = None
                    continue
                if in_ap:
                    if indent <= ap_indent:
                        in_ap = False
                        cur_ssid = None
                        continue
                    if stripped.endswith(":") and not stripped.startswith("password:"):
                        key = stripped[:-1].strip()
                        if (key.startswith('"') and key.endswith('"')) or (key.startswith("'") and key.endswith("'")):
                            key = key[1:-1]
                        key = key.replace('\\"', '"').replace("\\\\", "\\")
                        cur_ssid = key
                        profiles.setdefault(cur_ssid, "")
                    elif cur_ssid is not None and stripped.startswith("password:"):
                        val = stripped.split(":", 1)[1].strip()
                        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                            val = val[1:-1]
                        val = val.replace('\\"', '"').replace("\\\\", "\\")
                        profiles[cur_ssid] = val

    # 3. Root-geschuetzte wifi-profiles.json hat hoechste Prioritaet
    if profiles_path.is_file():
        try:
            saved = json.loads(profiles_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if isinstance(k, str) and k.strip() and isinstance(v, str):
                        profiles[k.strip()] = v
        except Exception:
            pass

    return profiles


def save_profiles(profiles: dict[str, str]) -> None:
    tmp = profiles_path.with_suffix(".json.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(profiles, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, profiles_path)
    os.chmod(profiles_path, 0o600)


def load_state() -> dict:
    default = {"mode": "auto", "selected_ssid": "", "ssids": []}
    if state_path.is_file():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                default.update(data)
        except Exception:
            pass
    return default


def save_state(state: dict, profiles: dict[str, str]) -> None:
    out = {
        "mode": state.get("mode", "auto"),
        "selected_ssid": state.get("selected_ssid", ""),
        "ssids": list(profiles.keys()),
    }
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, state_path)
    chown_kiosk(state_path, 0o644)


def detect_wifi_ifaces() -> list[str]:
    ifaces: list[str] = []
    net_root = Path("/sys/class/net")
    if net_root.is_dir():
        for entry in sorted(net_root.iterdir(), key=lambda p: p.name):
            if (entry / "wireless").is_dir() or (entry / "phy80211").is_dir():
                ifaces.append(entry.name)
    return ifaces


def yaml_esc(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"')


def build_netplan_yaml(mode: str, selected_ssid: str, profiles: dict[str, str]) -> str:
    lines = [
        "# Automatisch generiert von kiosX network-ctl.sh (hardware-unabhaengig)",
        "network:",
        "  version: 2",
        "  renderer: networkd",
        "  ethernets:",
        "    all-en:",
        "      match:",
        '        name: "en*"',
        "      dhcp4: true",
        "      dhcp6: true",
        "      optional: true",
        "      dhcp4-overrides:",
        "        route-metric: 100",
        "      dhcp6-overrides:",
        "        route-metric: 100",
        "    all-eth:",
        "      match:",
        '        name: "eth*"',
        "      dhcp4: true",
        "      dhcp6: true",
        "      optional: true",
        "      dhcp4-overrides:",
        "        route-metric: 100",
        "      dhcp6-overrides:",
        "        route-metric: 100",
    ]

    wifi_ifaces = detect_wifi_ifaces()
    active_aps: dict[str, str] = {}
    if mode == "wifi" and selected_ssid and selected_ssid in profiles:
        active_aps = {selected_ssid: profiles[selected_ssid]}
    elif mode == "auto":
        active_aps = dict(profiles)
    # bei mode == "ethernet" bleiben active_aps leer (WLAN bewusst deaktiviert)

    if wifi_ifaces and active_aps:
        lines.append("  wifis:")
        for iface in wifi_ifaces:
            lines.extend([
                f"    {iface}:",
                "      dhcp4: true",
                "      optional: true",
                "      dhcp4-overrides:",
                "        route-metric: 200",
                "      access-points:",
            ])
            for ssid, pwd in active_aps.items():
                esc_ssid = yaml_esc(ssid)
                if pwd:
                    esc_pwd = yaml_esc(pwd)
                    lines.append(f'        "{esc_ssid}":')
                    lines.append(f'          password: "{esc_pwd}"')
                else:
                    lines.append(f'        "{esc_ssid}": {{}}')

    return "\n".join(lines) + "\n"


def apply_netplan_safely(yaml_content: str) -> None:
    if not shutil.which("netplan"):
        raise RuntimeError("'netplan' ist auf diesem System nicht installiert.")

    netplan_dir = Path("/etc/netplan")
    netplan_dir.mkdir(parents=True, exist_ok=True)
    backup_files: list[tuple[Path, bytes]] = []
    for yf in sorted(list(netplan_dir.glob("*.yaml")) + list(netplan_dir.glob("*.yml"))):
        try:
            backup_files.append((yf, yf.read_bytes()))
        except OSError:
            pass

    # Andere Netplan-Dateien entfernen, damit keine doppelten WLAN-Regeln kollidieren
    for yf, _ in backup_files:
        if yf != target_yaml_path:
            yf.unlink(missing_ok=True)

    fd = os.open(str(target_yaml_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(yaml_content)
    os.chmod(target_yaml_path, 0o600)

    gen = subprocess.run(["netplan", "generate"], capture_output=True, text=True, timeout=20, check=False)
    if gen.returncode != 0:
        # Sofortiges Rollback bei Validierungsfehler!
        target_yaml_path.unlink(missing_ok=True)
        for yf, raw_bytes in backup_files:
            yf.write_bytes(raw_bytes)
            os.chmod(yf, 0o600)
        subprocess.run(["netplan", "generate"], capture_output=True, timeout=15, check=False)
        err_msg = (gen.stderr or gen.stdout).strip() or "netplan generate fehlgeschlagen"
        raise RuntimeError(f"Netplan-Validierung fehlgeschlagen (Rollback ausgefuehrt): {err_msg}")

    app_res = subprocess.run(["netplan", "apply"], capture_output=True, text=True, timeout=30, check=False)
    if app_res.returncode != 0:
        err_msg = (app_res.stderr or app_res.stdout).strip()
        print(f"[kiosX-Net WARN] netplan apply meldete: {err_msg}", file=sys.stderr)


def do_wifi_scan() -> None:
    ifaces = detect_wifi_ifaces()
    iw_bin = shutil.which("iw")
    networks: dict[str, dict] = {}
    err_msg = ""

    if not ifaces:
        err_msg = "Kein WLAN-Adapter gefunden."
    elif not iw_bin:
        err_msg = "'iw' ist nicht installiert (bitte 'sudo bash /opt/kiosX/install.sh --skip-netplan' ausfuehren)."
    else:
        iface = ifaces[0]
        subprocess.run(["ip", "link", "set", iface, "up"], capture_output=True, timeout=5, check=False)
        res = subprocess.run([iw_bin, "dev", iface, "scan"], capture_output=True, text=True, timeout=15, check=False)
        if res.returncode != 0:
            err_msg = (res.stderr or res.stdout).strip() or "WLAN-Scan fehlgeschlagen"
        else:
            cur_sig = None
            cur_sec = "Offen"
            for line in res.stdout.splitlines():
                s = line.strip()
                if s.startswith("BSS "):
                    cur_sig = None
                    cur_sec = "Offen"
                elif s.startswith("signal:"):
                    m = re.search(r"(-?\d+(?:\.\d+)?)\s*dBm", s)
                    if m:
                        cur_sig = int(round(float(m.group(1))))
                elif "RSN:" in s or "WPA:" in s:
                    cur_sec = "WPA/WPA2"
                elif s.startswith("SSID:"):
                    ssid = s[5:].strip()
                    if not ssid or ssid.startswith("\\x00"):
                        continue
                    prev = networks.get(ssid)
                    if prev is None or (cur_sig is not None and (prev["signal_dbm"] is None or cur_sig > prev["signal_dbm"])):
                        networks[ssid] = {"ssid": ssid, "signal_dbm": cur_sig, "security": cur_sec}

    sorted_nets = sorted(
        networks.values(),
        key=lambda x: (x["signal_dbm"] is None, -(x["signal_dbm"] or -999)),
    )
    out = {"ok": not bool(err_msg), "error": err_msg, "networks": sorted_nets}
    tmp = scan_out_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, scan_out_path)
    chown_kiosk(scan_out_path, 0o644)


# Hauptablauf
if direct_action == "sync-info":
    req = {"action": "sync-info"}
else:
    if not pending_path.is_file():
        print(f"[kiosX-Net ERROR] Keine ausstehende Netzwerk-Aktion ({pending_path}).", file=sys.stderr)
        sys.exit(1)
    try:
        req = json.loads(pending_path.read_text(encoding="utf-8"))
    finally:
        pending_path.unlink(missing_ok=True)

action = str(req.get("action") or "").strip().lower()
profiles = load_profiles()
state = load_state()

if action == "sync-info":
    save_profiles(profiles)
    save_state(state, profiles)
    print(f"[kiosX-Net] Synchronisiert: {len(profiles)} WLAN-Profil(e) ({', '.join(profiles.keys()) or 'keine'}).")
    sys.exit(0)

if action == "scan":
    do_wifi_scan()
    print("[kiosX-Net] WLAN-Scan abgeschlossen.")
    sys.exit(0)

if action == "select":
    mode = str(req.get("mode") or "auto").strip().lower()
    ssid = str(req.get("ssid") or "").strip()
    if mode not in ("auto", "ethernet", "wifi"):
        print(f"[kiosX-Net ERROR] Ungueltiger Netzwerk-Modus: {mode}", file=sys.stderr)
        sys.exit(1)
    if mode == "wifi":
        if not ssid or ssid not in profiles:
            print(f"[kiosX-Net ERROR] Unbekanntes WLAN '{ssid}'.", file=sys.stderr)
            sys.exit(1)
    else:
        ssid = ""

    yaml_txt = build_netplan_yaml(mode, ssid, profiles)
    apply_netplan_safely(yaml_txt)
    state["mode"] = mode
    state["selected_ssid"] = ssid
    save_profiles(profiles)
    save_state(state, profiles)
    print(f"[kiosX-Net] Netzwerk umgestellt: mode={mode}" + (f", ssid={ssid}" if ssid else ""))
    sys.exit(0)

if action == "add-wifi":
    ssid = str(req.get("ssid") or "").strip()
    password = str(req.get("password") or "")
    connect_now = bool(req.get("connect_now", True))
    if not ssid or len(ssid) > 64 or any(c in ssid for c in ("\n", "\r", "\x00")):
        print("[kiosX-Net ERROR] Ungueltige SSID.", file=sys.stderr)
        sys.exit(1)
    if password and (len(password) < 8 or len(password) > 128 or any(c in password for c in ("\n", "\r", "\x00"))):
        print("[kiosX-Net ERROR] WPA-Passwort muss zwischen 8 und 128 Zeichen lang sein (oder leer fuer offenes WLAN).", file=sys.stderr)
        sys.exit(1)

    profiles[ssid] = password
    save_profiles(profiles)

    if connect_now:
        state["mode"] = "wifi"
        state["selected_ssid"] = ssid
    yaml_txt = build_netplan_yaml(state.get("mode", "auto"), state.get("selected_ssid", ""), profiles)
    apply_netplan_safely(yaml_txt)
    save_state(state, profiles)
    print(f"[kiosX-Net] WLAN '{ssid}' gespeichert" + (" und aktiviert." if connect_now else "."))
    sys.exit(0)

if action == "delete-wifi":
    ssid = str(req.get("ssid") or "").strip()
    if not ssid or ssid not in profiles:
        print(f"[kiosX-Net ERROR] WLAN '{ssid}' nicht gefunden.", file=sys.stderr)
        sys.exit(1)
    del profiles[ssid]
    if state.get("mode") == "wifi" and state.get("selected_ssid") == ssid:
        state["mode"] = "auto"
        state["selected_ssid"] = ""
    save_profiles(profiles)
    yaml_txt = build_netplan_yaml(state.get("mode", "auto"), state.get("selected_ssid", ""), profiles)
    apply_netplan_safely(yaml_txt)
    save_state(state, profiles)
    print(f"[kiosX-Net] WLAN '{ssid}' entfernt.")
    sys.exit(0)

print(f"[kiosX-Net ERROR] Unbekannte Aktion: {action}", file=sys.stderr)
sys.exit(1)
PYNET
