#!/usr/bin/env bash
# =============================================================================
# kiosX Clone-Prep: Bereitet ein Referenzgeraet sauber fuer Image-Klonen vor
# =============================================================================
# Verhindert ID-Kollisionen bei geklonten Mini-PCs (Clonezilla / dd):
#   1. Leert /etc/machine-id (eindeutige DHCP-IP pro Klon beim 1. Boot)
#   2. Entfernt SSH-Hostkeys + richtet automatische First-Boot-Neugenerierung ein
#   3. Entfernt Tailscale-Node-State (verhindert doppelte Tailscale-Identitaet)
#   4. Leert kiosX device_id & .flask_secret (neue 4-stellige ID beim 1. Boot)
#   5. Leert Chromium-Kiosk-Profile & Laufzeit-Logs (keine alten Cookies/Sessions)
#   6. Behaelt /opt/kiosX, /opt/party-jukebox, /srv/musik, Netplan, wifi.conf
#      und ~/.git-credentials fuer sofortige Einsatzbereitschaft.
# =============================================================================

set -euo pipefail

CONFIG_FILE="${KIOSX_CONFIG:-/etc/kiosk/config.json}"
SECRET_FILE="/etc/kiosk/.flask_secret"
SERVICE_FILE="/etc/systemd/system/kiosk-ui.service"

DRY_RUN=0
RESET_HARDWARE=0
DO_POWEROFF=0
ASSUME_YES=0

log()  { printf '\033[1;34m[kiosX-Clone]\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m[kiosX-Clone]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[kiosX-Clone WARN]\033[0m %s\n' "$*" >&2; }
err()  { printf '\033[1;31m[kiosX-Clone ERROR]\033[0m %s\n' "$*" >&2; }

usage() {
    cat <<EOF
Verwendung: sudo bash $0 [optionen]

Bereitet dieses Geraet sauber fuer das Image-Klonen (z. B. Clonezilla / dd) vor.

Optionen:
  --dry-run          Zeigt nur an, was bereinigt wuerde (aendert nichts am System)
  --reset-hardware   Setzt zusaetzlich Display-/Touch-/Audio-Geraetenamen in config.json zurueck
  --poweroff         Faehrt das Geraet nach Abschluss sofort herunter (ideal vor Clonezilla)
  --yes, -y          Keine Sicherheitsabfrage anzeigen
  -h, --help         Diese Hilfe anzeigen
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)        DRY_RUN=1; shift ;;
        --reset-hardware) RESET_HARDWARE=1; shift ;;
        --poweroff)       DO_POWEROFF=1; shift ;;
        --yes|-y)         ASSUME_YES=1; shift ;;
        -h|--help)        usage; exit 0 ;;
        *)
            err "Unbekannte Option: $1"
            usage
            exit 1
            ;;
    esac
done

if (( DRY_RUN == 0 )) && [[ "${EUID}" -ne 0 ]]; then
    err "Bitte mit Root-Rechten ausfuehren: sudo kiosx prepare-clone"
    exit 1
fi

# Kiosk-Benutzer ermitteln
KIOSK_USER="${KIOSK_USER:-}"
if [[ -z "${KIOSK_USER}" && -r "${SERVICE_FILE}" ]]; then
    KIOSK_USER="$(awk -F= '/^User=/ {print $2; exit}' "${SERVICE_FILE}")"
fi
if [[ -z "${KIOSK_USER}" && -e "${CONFIG_FILE}" ]]; then
    KIOSK_USER="$(stat -c '%U' "${CONFIG_FILE}" 2>/dev/null || true)"
fi
if [[ -z "${KIOSK_USER}" || "${KIOSK_USER}" == "root" ]]; then
    KIOSK_USER="${SUDO_USER:-kiosk}"
fi
KIOSK_HOME="$(getent passwd "${KIOSK_USER}" 2>/dev/null | cut -d: -f6 || true)"

run_step() {
    local desc="$1"
    shift
    if (( DRY_RUN == 1 )); then
        log "[DRY-RUN] ${desc}"
        return 0
    fi
    log "${desc}"
    "$@"
}

echo ""
log "=== kiosX Master-Image Vorbereitung (prepare-clone) ==="
log "  Hostname aktuell : $(hostname)"
log "  Kiosk-Benutzer   : ${KIOSK_USER} (${KIOSK_HOME:-unbekannt})"
log "  Modus            : $( (( DRY_RUN == 1 )) && echo 'DRY-RUN (keine Aenderungen)' || echo 'AKTIV' )"
log "  Hardware-Reset   : $( (( RESET_HARDWARE == 1 )) && echo 'Ja (Display/Touch/Audio auf Auto)' || echo 'Nein (beibehalten)' )"
log "  Danach Poweroff  : $( (( DO_POWEROFF == 1 )) && echo 'Ja' || echo 'Nein' )"
echo ""
log "Folgende geraetespezifische Identitaeten werden bereinigt:"
log "  - /etc/machine-id & /var/lib/dbus/machine-id (neue DHCP-IP je Klon)"
log "  - /etc/ssh/ssh_host_* (+ systemd First-Boot-Unit fuer automatische Neugenerierung)"
log "  - /var/lib/tailscale/tailscaled.state (verhindert doppelte Tailscale-Nodes)"
log "  - kiosX device_id (wird beim 1. Boot neu gewuerfelt) & ${SECRET_FILE}"
log "  - Chromium-Kiosk-Profile & /tmp/kiosx-*.log"
echo ""
log "Bleibt vollstaendig erhalten:"
log "  - /opt/kiosX, /opt/party-jukebox, /srv/musik, Netplan, wifi.conf, ~/.git-credentials"
log "  - URL, Modus, Zeitplan, LAN-PIN, Wallpaper"
echo ""

# Warnung falls aktuelle SSH-Sitzung ueber Tailscale laeuft
if [[ -n "${SSH_CONNECTION:-}" ]] && [[ "${SSH_CONNECTION}" =~ ^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\. ]]; then
    warn "Hinweis: Du bist ueber Tailscale verbunden – am Ende wird tailscaled gestoppt (Verbindung bricht ggf. ab)."
fi

if (( DRY_RUN == 0 && ASSUME_YES == 0 )); then
    if [[ ! -t 0 ]]; then
        err "Nicht-interaktive Ausfuehrung erfordert '--yes'."
        exit 1
    fi
    printf 'Wirklich fuer Image-Klonen bereinigen? [j/N]: '
    read -r answer
    case "${answer}" in
        j|J|ja|JA|y|Y|yes|YES) ;;
        *)
            log "Abgebrochen – es wurden keine Aenderungen vorgenommen."
            exit 0
            ;;
    esac
fi

# 1. kiosk-ui.service stoppen, damit config.json nicht waehrenddessen neu beschrieben wird
if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet kiosk-ui.service 2>/dev/null; then
    run_step "Stoppe kiosk-ui.service..." systemctl stop kiosk-ui.service
fi

# 2. First-Boot-Service fuer SSH-Hostkeys einrichten (wichtig fuer Ubuntu Server!)
if (( DRY_RUN == 1 )); then
    log "[DRY-RUN] Erstelle /etc/systemd/system/kiosx-firstboot-ssh.service und entferne /etc/ssh/ssh_host_*"
else
    log "Richte First-Boot SSH-Hostkey-Regenerierung ein..."
    cat > /etc/systemd/system/kiosx-firstboot-ssh.service <<'EOF'
[Unit]
Description=kiosX First-Boot SSH Host Key Generation
ConditionPathExistsGlob=!/etc/ssh/ssh_host_*_key
Before=ssh.service sshd.service
After=local-fs.target

[Service]
Type=oneshot
ExecStart=/usr/bin/ssh-keygen -A
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
    chmod 0644 /etc/systemd/system/kiosx-firstboot-ssh.service
    systemctl daemon-reload
    systemctl enable kiosx-firstboot-ssh.service >/dev/null 2>&1 || true
    rm -f /etc/ssh/ssh_host_*
fi

# 3. kiosX device_id & .flask_secret zuruecksetzen (und optional Hardware-Felder)
if [[ -f "${CONFIG_FILE}" ]] && command -v jq >/dev/null 2>&1; then
    if (( DRY_RUN == 1 )); then
        log "[DRY-RUN] Leere .device_id in ${CONFIG_FILE} und loesche ${SECRET_FILE}"
    else
        log "Leere device_id in ${CONFIG_FILE} (wird beim 1. Boot automatisch neu gewuerfelt)..."
        tmp_cfg="$(mktemp "${CONFIG_FILE}.clone.XXXXXX")"
        if (( RESET_HARDWARE == 1 )); then
            jq '
                .device_id = "" |
                .display.primary_output = "" |
                .display.secondary_output = "" |
                .touch.device = "" |
                .audio.card = "" |
                .audio.profile = ""
            ' "${CONFIG_FILE}" > "${tmp_cfg}"
        else
            jq '.device_id = ""' "${CONFIG_FILE}" > "${tmp_cfg}"
        fi
        chown "${KIOSK_USER}:${KIOSK_USER}" "${tmp_cfg}" 2>/dev/null || true
        chmod 0664 "${tmp_cfg}"
        mv "${tmp_cfg}" "${CONFIG_FILE}"
        rm -f "${SECRET_FILE}" /etc/kiosk/.pending-hostname
    fi
fi

# 4. Chromium-Kiosk-Profile & Laufzeit-Logs bereinigen
if [[ -n "${KIOSK_HOME}" && -d "${KIOSK_HOME}" ]]; then
    if (( DRY_RUN == 1 )); then
        log "[DRY-RUN] Bereinige Chromium-Profile unter ${KIOSK_HOME}/snap/chromium/common/kiosx-* & ${KIOSK_HOME}/.config/kiosx-chromium"
    else
        log "Bereinige Chromium-Kiosk-Profile & temporaere Logs..."
        rm -rf \
            "${KIOSK_HOME}/snap/chromium/common/kiosx-profile" \
            "${KIOSK_HOME}/snap/chromium/common/kiosx-touch-test" \
            "${KIOSK_HOME}/snap/chromium/common/kiosx-overlay" \
            "${KIOSK_HOME}/snap/chromium/common/kiosx-local-ui" \
            "${KIOSK_HOME}/.config/kiosx-chromium"
        rm -f /tmp/kiosx-*.log
    fi
fi

# 5. /etc/machine-id & dbus machine-id leeren (fuer eindeutige DHCP-IP pro Klon)
if (( DRY_RUN == 1 )); then
    log "[DRY-RUN] Leere /etc/machine-id und entferne /var/lib/dbus/machine-id"
else
    log "Leere /etc/machine-id (systemd erzeugt beim naechsten Boot eine eindeutige ID)..."
    truncate -s 0 /etc/machine-id
    rm -f /var/lib/dbus/machine-id
fi

# 6. Tailscale-State ganz zum Schluss entfernen (verhindert Node-Kollisionen im Tailnet)
if [[ -f /var/lib/tailscale/tailscaled.state ]] || command -v tailscale >/dev/null 2>&1; then
    if (( DRY_RUN == 1 )); then
        log "[DRY-RUN] Stoppe tailscaled.service und loesche /var/lib/tailscale/tailscaled.state"
    else
        log "Bereinige Tailscale-Node-State (/var/lib/tailscale/tailscaled.state)..."
        systemctl stop tailscaled.service 2>/dev/null || true
        rm -f /var/lib/tailscale/tailscaled.state
    fi
fi

# 7. Dateisystem-Puffer synchronisieren
if (( DRY_RUN == 0 )); then
    sync
fi

echo ""
ok "============================================================"
if (( DRY_RUN == 1 )); then
    ok "DRY-RUN abgeschlossen – es wurden keine Aenderungen vorgenommen."
else
    ok "Geraet ist sauber fuer das Image-Klonen vorbereitet!"
    log "WICHTIG: Jetzt direkt herunterfahren ('sudo poweroff') und das"
    log "Image ziehen (z. B. per Clonezilla), OHNE vorher neu zu booten."
    log ""
    log "Ablauf auf jedem geklonten Rechner nach dem ersten Start:"
    log "  1. Neue DHCP-IP, SSH-Keys & Kiosk-ID werden automatisch erzeugt."
    log "  2. Web-UI oeffnen -> Tab 'System & Sicherheit' -> Rechnername aendern."
    log "  3. Optional bei Bedarf: 'sudo tailscale up' ausfuehren."
fi
ok "============================================================"

if (( DRY_RUN == 0 && DO_POWEROFF == 1 )); then
    log "Fahre Geraet jetzt herunter..."
    systemctl poweroff
fi
