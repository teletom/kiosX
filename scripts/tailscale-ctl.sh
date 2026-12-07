#!/usr/bin/env bash
# =============================================================================
# kiosX Helper: Tailscale / Tailnet sicher ueber Web-UI verwalten
# =============================================================================
# Liest die auszufuehrende Aktion aus /etc/kiosk/.pending-tailscale (JSON) und
# loescht die Datei sofort wieder (keine sudoers-Wildcards, keine dauerhafte
# Speicherung von Auth-Keys).
#
# Unterstuetzte Aktionen im JSON:
#   {"action": "login"}                      -> startet Browser-Login (AuthURL)
#   {"action": "authkey", "authkey": "..."}  -> verbindet direkt via --authkey=file:...
#   {"action": "logout"}                     -> trennt Node sauber vom Tailnet
#   {"action": "install"}                    -> installiert Tailscale & aktiviert tailscaled
# =============================================================================

set -euo pipefail

PENDING_FILE="${KIOSX_PENDING_TAILSCALE:-/etc/kiosk/.pending-tailscale}"
LOGIN_PID_FILE="/run/kiosx-tailscale-up.pid"
LOGIN_LOG_FILE="/tmp/kiosx-tailscale-login.log"
KEY_TMP=""

log()  { printf '[kiosX-Tailscale] %s\n' "$*"; }
err()  { printf '[kiosX-Tailscale ERROR] %s\n' "$*" >&2; }

cleanup() {
    rm -f "${PENDING_FILE}" 2>/dev/null || true
    if [[ -n "${KEY_TMP}" && -f "${KEY_TMP}" ]]; then
        rm -f "${KEY_TMP}" 2>/dev/null || true
    fi
}
trap cleanup EXIT INT TERM

if [[ "${EUID}" -ne 0 ]]; then
    err "Bitte mit Root-Rechten ausfuehren (sudo bash $0)."
    exit 1
fi

if [[ ! -f "${PENDING_FILE}" ]]; then
    err "Keine ausstehende Tailscale-Aktion gefunden (${PENDING_FILE})."
    exit 1
fi

# JSON sicher auslesen und Datei sofort loeschen
PARSED="$(python3 - "${PENDING_FILE}" <<'PYREAD'
import json, sys
p = sys.argv[1]
try:
    data = json.loads(open(p, "r", encoding="utf-8").read())
except Exception as exc:
    print(f"ERR\tUngueltiges JSON: {exc}")
    sys.exit(0)
action = str(data.get("action") or "").strip().lower()
authkey = str(data.get("authkey") or "").strip()
print(f"OK\t{action}\t{authkey}")
PYREAD
)"
rm -f "${PENDING_FILE}"

STATUS_FLAG="${PARSED%%$'\t'*}"
REST="${PARSED#*$'\t'}"
if [[ "${STATUS_FLAG}" != "OK" ]]; then
    err "${REST}"
    exit 1
fi

ACTION="${REST%%$'\t'*}"
AUTHKEY="${REST#*$'\t'}"
if [[ "${ACTION}" == "${REST}" ]]; then
    AUTHKEY=""
fi

stop_pending_login() {
    if [[ -f "${LOGIN_PID_FILE}" ]]; then
        local old_pid
        old_pid="$(cat "${LOGIN_PID_FILE}" 2>/dev/null || true)"
        if [[ -n "${old_pid}" ]] && kill -0 "${old_pid}" 2>/dev/null; then
            kill -TERM "${old_pid}" 2>/dev/null || true
            sleep 0.2
            kill -KILL "${old_pid}" 2>/dev/null || true
        fi
        rm -f "${LOGIN_PID_FILE}"
    fi
}

ensure_tailscaled() {
    if ! command -v tailscale >/dev/null 2>&1; then
        err "Tailscale ist nicht installiert."
        exit 1
    fi
    if command -v systemctl >/dev/null 2>&1; then
        systemctl enable --now tailscaled.service >/dev/null 2>&1 || true
        local i=0
        while (( i < 15 )); do
            if tailscale status --json >/dev/null 2>&1; then
                break
            fi
            sleep 0.3
            i=$((i + 1))
        done
    fi
}

CUR_HOST="$(hostname 2>/dev/null | tr '[:upper:]' '[:lower:]' || echo "kiosk")"

case "${ACTION}" in
    install)
        if command -v tailscale >/dev/null 2>&1; then
            ensure_tailscaled
            log "Tailscale ist bereits installiert ($(tailscale version 2>/dev/null | head -n1 || echo 'ok'))."
            exit 0
        fi
        log "Installiere Tailscale ueber das offizielle Installationsskript..."
        export DEBIAN_FRONTEND=noninteractive
        curl -fsSL https://tailscale.com/install.sh | sh
        ensure_tailscaled
        log "Tailscale erfolgreich installiert und Dienst gestartet."
        ;;

    login)
        ensure_tailscaled
        stop_pending_login
        log "Starte Tailscale Browser-Anmeldung fuer Hostname '${CUR_HOST}'..."
        : > "${LOGIN_LOG_FILE}"
        chmod 0644 "${LOGIN_LOG_FILE}" 2>/dev/null || true
        nohup tailscale up --hostname="${CUR_HOST}" >"${LOGIN_LOG_FILE}" 2>&1 </dev/null &
        UP_PID=$!
        printf '%s\n' "${UP_PID}" > "${LOGIN_PID_FILE}"

        # Kurz warten, bis tailscaled entweder AuthURL liefert oder direkt Running ist
        i=0
        while (( i < 20 )); do
            state_info="$(tailscale status --json 2>/dev/null | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
    print((d.get("BackendState") or "") + "\t" + (d.get("AuthURL") or ""))
except Exception:
    print("\t")
' || true)"
            bstate="${state_info%%$'\t'*}"
            aurl="${state_info#*$'\t'}"
            if [[ -n "${aurl}" || "${bstate}" == "Running" ]]; then
                break
            fi
            if ! kill -0 "${UP_PID}" 2>/dev/null; then
                break
            fi
            sleep 0.4
            i=$((i + 1))
        done
        log "Anmeldevorgang initialisiert (Status: ${bstate:-unbekannt})."
        ;;

    authkey)
        ensure_tailscaled
        stop_pending_login
        if [[ -z "${AUTHKEY}" ]] || [[ "${AUTHKEY}" =~ [[:space:]] ]] || (( ${#AUTHKEY} < 12 )); then
            err "Ungueltiger Tailscale Auth-Key."
            exit 1
        fi
        KEY_TMP="$(mktemp /run/kiosx-tskey.XXXXXX)"
        chmod 0600 "${KEY_TMP}"
        printf '%s' "${AUTHKEY}" > "${KEY_TMP}"
        log "Verbinde '${CUR_HOST}' per Auth-Key mit Tailnet..."
        if ! tailscale up --authkey="file:${KEY_TMP}" --hostname="${CUR_HOST}" --timeout=30s; then
            err "Tailscale-Anmeldung mit Auth-Key fehlgeschlagen."
            exit 1
        fi
        log "Erfolgreich mit Tailnet verbunden."
        ;;

    logout)
        ensure_tailscaled
        stop_pending_login
        log "Melde Geraet vom Tailnet ab..."
        tailscale logout || true
        log "Geraet wurde vom Tailnet getrennt."
        ;;

    restart)
        if ! command -v tailscale >/dev/null 2>&1; then
            err "Tailscale ist nicht installiert."
            exit 1
        fi
        log "Starte tailscaled.service neu..."
        systemctl restart tailscaled.service
        sleep 2
        log "tailscaled.service wurde neu gestartet."
        ;;

    *)
        err "Unbekannte Tailscale-Aktion: ${ACTION}"
        exit 1
        ;;
esac
