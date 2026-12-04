#!/usr/bin/env bash
# =============================================================================
# kiosX Helper: Rechnername (Hostname) sauber und sicher aendern
# =============================================================================
# Liest den Ziel-Hostnamen entweder als Argument (CLI/root) oder aus
# /etc/kiosk/.pending-hostname (Web-UI ohne sudoers-Wildcards).
# Aktualisiert hostnamectl, /etc/hosts, Xauthority (falls X11 laeuft),
# avahi-daemon (mDNS) und optional Tailscale-Hostname.
# =============================================================================

set -euo pipefail

CONFIG_DIR="/etc/kiosk"
PENDING_FILE="${KIOSX_PENDING_HOSTNAME:-${CONFIG_DIR}/.pending-hostname}"
SERVICE_FILE="/etc/systemd/system/kiosk-ui.service"

log()  { printf '[kiosX-Host] %s\n' "$*"; }
err()  { printf '[kiosX-Host ERROR] %s\n' "$*" >&2; }

if [[ "${EUID}" -ne 0 ]]; then
    err "Bitte mit Root-Rechten ausfuehren (sudo bash $0)."
    exit 1
fi

RAW_HOST="${1:-}"
if [[ -z "${RAW_HOST}" && -f "${PENDING_FILE}" ]]; then
    RAW_HOST="$(tr -d '[:space:]' < "${PENDING_FILE}" 2>/dev/null || true)"
    rm -f "${PENDING_FILE}"
fi

# In Kleinbuchstaben normalisieren (RFC 1123 / mDNS-kompatibel)
NEW_HOST="$(printf '%s' "${RAW_HOST}" | tr '[:upper:]' '[:lower:]')"

if [[ -z "${NEW_HOST}" ]]; then
    err "Kein Ziel-Hostname angegeben (weder Argument noch ${PENDING_FILE})."
    exit 1
fi

if (( ${#NEW_HOST} > 63 )); then
    err "Hostname darf maximal 63 Zeichen lang sein."
    exit 1
fi

if ! [[ "${NEW_HOST}" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]]; then
    err "Ungueltiger Hostname '${NEW_HOST}'. Erlaubt: a-z, 0-9 und Bindestrich (nicht am Anfang/Ende)."
    exit 1
fi

case "${NEW_HOST}" in
    localhost|localhost.localdomain|ip6-localhost|ip6-loopback)
        err "Reservierter Hostname '${NEW_HOST}' ist nicht erlaubt."
        exit 1
        ;;
esac

OLD_HOST="$(hostname 2>/dev/null || cat /etc/hostname 2>/dev/null || echo "")"
log "Aendere Hostname: '${OLD_HOST:-unbekannt}' -> '${NEW_HOST}'"

# 1. System-Hostname setzen (hostnamectl bevorzugt, sonst /etc/hostname + hostname)
if command -v hostnamectl >/dev/null 2>&1; then
    hostnamectl set-hostname "${NEW_HOST}"
else
    printf '%s\n' "${NEW_HOST}" > /etc/hostname
    hostname "${NEW_HOST}"
fi

# 2. /etc/hosts atomar aktualisieren (127.0.1.1-Eintrag sauber pflegen)
HOSTS_FILE="/etc/hosts"
if [[ -f "${HOSTS_FILE}" ]]; then
    tmp_hosts="$(mktemp /etc/hosts.kiosx.XXXXXX)"
    python3 - "${HOSTS_FILE}" "${tmp_hosts}" "${NEW_HOST}" "${OLD_HOST}" <<'PYHOSTS'
import re, sys
src, dst, new_host, old_host = sys.argv[1:5]
with open(src, "r", encoding="utf-8", errors="replace") as fh:
    lines = fh.readlines()

updated = False
out = []
for line in lines:
    stripped = line.strip()
    if stripped.startswith("127.0.1.1") and (len(stripped) == 9 or stripped[9].isspace()):
        out.append(f"127.0.1.1\t{new_host}\n")
        updated = True
    else:
        out.append(line)

if not updated:
    # Direkt nach 127.0.0.1 localhost einfuegen (oder ans Ende anhaengen)
    inserted = False
    final_out = []
    for line in out:
        final_out.append(line)
        if not inserted and re.match(r"^\s*127\.0\.0\.1\s+localhost\b", line):
            final_out.append(f"127.0.1.1\t{new_host}\n")
            inserted = True
    if not inserted:
        final_out.append(f"127.0.1.1\t{new_host}\n")
    out = final_out

with open(dst, "w", encoding="utf-8") as fh:
    fh.writelines(out)
PYHOSTS
    chmod 0644 "${tmp_hosts}"
    mv "${tmp_hosts}" "${HOSTS_FILE}"
fi

# 3. X11-Xauthority fuer laufende Session um neuen Hostnamen ergaenzen & Chromium-Singleton-Locks bereinigen
KIOSK_USER=""
if [[ -r "${SERVICE_FILE}" ]]; then
    KIOSK_USER="$(awk -F= '/^User=/ {print $2; exit}' "${SERVICE_FILE}")"
fi
if [[ -n "${KIOSK_USER}" ]] && id "${KIOSK_USER}" &>/dev/null; then
    KIOSK_HOME="$(getent passwd "${KIOSK_USER}" | cut -d: -f6)"
    XAUTH_FILE="${KIOSK_HOME}/.Xauthority"
    if [[ -f "${XAUTH_FILE}" ]] && command -v xauth >/dev/null 2>&1; then
        COOKIE="$(runuser -u "${KIOSK_USER}" -- xauth -f "${XAUTH_FILE}" list :0 2>/dev/null | awk 'NR==1 {print $2, $3}' || true)"
        if [[ -n "${COOKIE}" ]]; then
            # shellcheck disable=SC2086
            runuser -u "${KIOSK_USER}" -- xauth -f "${XAUTH_FILE}" add "${NEW_HOST}/unix:0" ${COOKIE} >/dev/null 2>&1 || true
        fi
    fi
    # Verwaiste Chromium SingletonLock-Symlinks (enthalten alten Hostnamen!) entfernen
    for pdir in "${KIOSK_HOME}"/snap/chromium/common/kiosx-* "${KIOSK_HOME}/.config/kiosx-chromium"; do
        if [[ -d "${pdir}" ]]; then
            rm -f "${pdir}/SingletonLock" "${pdir}/SingletonCookie" "${pdir}/SingletonSocket" 2>/dev/null || true
        fi
    done
fi

# 4. Avahi (mDNS) neu starten, damit <NEW_HOST>.local sofort aktiv ist
if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet avahi-daemon.service 2>/dev/null; then
    systemctl restart avahi-daemon.service || true
fi

# 5. Optional: Tailscale-Hostname synchronisieren, falls Tailscale verbunden ist
if command -v tailscale >/dev/null 2>&1 && tailscale status >/dev/null 2>&1; then
    tailscale set --hostname="${NEW_HOST}" >/dev/null 2>&1 || true
fi

log "Hostname erfolgreich auf '${NEW_HOST}' geaendert (mDNS: ${NEW_HOST}.local)."
