#!/usr/bin/env bash
# =============================================================================
# kiosX App-Installer: Party-Jukebox (https://github.com/teletom/party-jukebox)
# =============================================================================
# Idempotentes Installations- & Update-Skript. Liest Zielpfade sicher aus
# /etc/kiosk/config.json und Kiosk-Benutzer aus kiosk-ui.service (keine
# unsicheren sudoers-Wildcards noetig).
# =============================================================================

set -euo pipefail

CONFIG_FILE="${KIOSX_CONFIG:-/etc/kiosk/config.json}"
SERVICE_FILE="/etc/systemd/system/kiosk-ui.service"

log()  { printf '[kiosX-Jukebox] %s\n' "$*"; }
ok()   { printf '[kiosX-Jukebox OK] %s\n' "$*"; }
warn() { printf '[kiosX-Jukebox WARN] %s\n' "$*" >&2; }
err()  { printf '[kiosX-Jukebox ERROR] %s\n' "$*" >&2; }

if [[ "${EUID}" -ne 0 ]]; then
    err "Bitte mit Root-Rechten ausfuehren (sudo bash $0)."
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

if ! id "${KIOSK_USER}" &>/dev/null; then
    err "Kiosk-Benutzer '${KIOSK_USER}' existiert nicht."
    exit 1
fi
KIOSK_HOME="$(getent passwd "${KIOSK_USER}" | cut -d: -f6)"

# Parameter aus /etc/kiosk/config.json lesen (mit sicheren Defaults)
REPO_URL="https://github.com/teletom/party-jukebox.git"
INSTALL_DIR="/opt/party-jukebox"
MUSIC_DIR="/srv/musik"
JUKEBOX_PORT="8000"

if [[ -r "${CONFIG_FILE}" ]] && command -v jq &>/dev/null; then
    val="$(jq -r '.apps.jukebox.repo_url // ""' "${CONFIG_FILE}" 2>/dev/null || true)"
    [[ -n "${val}" ]] && REPO_URL="${val}"
    val="$(jq -r '.apps.jukebox.install_dir // ""' "${CONFIG_FILE}" 2>/dev/null || true)"
    [[ -n "${val}" ]] && INSTALL_DIR="${val}"
    val="$(jq -r '.apps.jukebox.music_dir // ""' "${CONFIG_FILE}" 2>/dev/null || true)"
    [[ -n "${val}" ]] && MUSIC_DIR="${val}"
    val="$(jq -r '.apps.jukebox.port // ""' "${CONFIG_FILE}" 2>/dev/null || true)"
    [[ "${val}" =~ ^[0-9]+$ ]] && JUKEBOX_PORT="${val}"
fi

# Sicherheitschecks fuer Pfade
case "${INSTALL_DIR}" in
    /opt/*|/srv/*|/home/*) ;;
    *)
        err "Unzulaessiger Installationspfad: ${INSTALL_DIR}"
        exit 1
        ;;
esac
case "${MUSIC_DIR}" in
    /*) ;;
    *)
        err "Musikpfad muss absolut sein: ${MUSIC_DIR}"
        exit 1
        ;;
esac

log "Starte Party-Jukebox Einrichtung fuer Benutzer '${KIOSK_USER}'"
log "  Repo        : ${REPO_URL}"
log "  Zielordner  : ${INSTALL_DIR}"
log "  Musikordner : ${MUSIC_DIR}"
log "  Port        : ${JUKEBOX_PORT}"

# 1. Benoetigte Systempakete installieren (python3-venv + ffmpeg + git)
NEED_PKGS=()
command -v ffmpeg >/dev/null 2>&1 || NEED_PKGS+=(ffmpeg)
command -v git >/dev/null 2>&1 || NEED_PKGS+=(git)
if ! python3 -c "import ensurepip, venv" >/dev/null 2>&1; then
    NEED_PKGS+=(python3-venv)
fi

if (( ${#NEED_PKGS[@]} > 0 )); then
    log "Installiere fehlende Systempakete: ${NEED_PKGS[*]} ..."
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y --no-install-recommends -o Acquire::Retries=3 "${NEED_PKGS[@]}"
else
    ok "Systempakete (ffmpeg, python3-venv, git) sind bereits vorhanden."
fi

# 2. Musikordner & Installationsverzeichnis mit sauberen Rechten anlegen
log "Richte Musikordner ${MUSIC_DIR} mit Rechten fuer '${KIOSK_USER}' ein..."
mkdir -p "${MUSIC_DIR}"
chown "${KIOSK_USER}:${KIOSK_USER}" "${MUSIC_DIR}"
chmod 0775 "${MUSIC_DIR}"

mkdir -p "${INSTALL_DIR}"
chown "${KIOSK_USER}:${KIOSK_USER}" "${INSTALL_DIR}"
chmod 0755 "${INSTALL_DIR}"

# 3. Repository klonen oder aktualisieren (nutzt ~/.git-credentials falls vorhanden)
CRED_FILE="${KIOSK_HOME}/.git-credentials"
GIT_AUTH_ARGS=()
if [[ -f "${CRED_FILE}" ]]; then
    GIT_AUTH_ARGS=(-c "credential.helper=store --file=${CRED_FILE}")
fi

if [[ -d "${INSTALL_DIR}/.git" ]]; then
    log "Aktualisiere bestehendes Repository unter ${INSTALL_DIR}..."
    runuser -u "${KIOSK_USER}" -- env GIT_TERMINAL_PROMPT=0 \
        git -C "${INSTALL_DIR}" "${GIT_AUTH_ARGS[@]}" pull --ff-only
else
    # Falls ein frueherer abgebrochener Versuch Restdateien (ohne .git) hinterlassen hat,
    # Inhalt innerhalb von INSTALL_DIR bereinigen, aber INSTALL_DIR selbst behalten
    # (Elternverzeichnis /opt gehoert root und ist fuer KIOSK_USER nicht beschreibbar).
    if [[ -n "$(ls -A "${INSTALL_DIR}" 2>/dev/null)" ]]; then
        warn "Bereinige unvollstaendigen Ordnerinhalt in ${INSTALL_DIR} vor erneutem Klonen..."
        find "${INSTALL_DIR}" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
        chown "${KIOSK_USER}:${KIOSK_USER}" "${INSTALL_DIR}"
    fi
    log "Klone ${REPO_URL} nach ${INSTALL_DIR}..."
    runuser -u "${KIOSK_USER}" -- env GIT_TERMINAL_PROMPT=0 \
        git "${GIT_AUTH_ARGS[@]}" clone "${REPO_URL}" "${INSTALL_DIR}"
    if [[ -f "${CRED_FILE}" ]]; then
        runuser -u "${KIOSK_USER}" -- git -C "${INSTALL_DIR}" config --local credential.helper "store --file=${CRED_FILE}" || true
    fi
fi

# 4. Python .venv erstellen und Abhaengigkeiten installieren
if [[ ! -x "${INSTALL_DIR}/.venv/bin/python" ]]; then
    log "Erstelle Python-venv unter ${INSTALL_DIR}/.venv ..."
    runuser -u "${KIOSK_USER}" -- python3 -m venv "${INSTALL_DIR}/.venv"
fi

log "Installiere Python-Abhaengigkeiten (requirements.txt)..."
runuser -u "${KIOSK_USER}" -- "${INSTALL_DIR}/.venv/bin/pip" install --quiet --upgrade pip
runuser -u "${KIOSK_USER}" -- "${INSTALL_DIR}/.venv/bin/pip" install --quiet -r "${INSTALL_DIR}/requirements.txt"

# 5. music_dir und port in party-jukebox/config.json abgleichen (sonstige Einstellungen behalten!)
JB_CONFIG="${INSTALL_DIR}/config.json"
log "Aktualisiere ${JB_CONFIG} (music_dir=${MUSIC_DIR}, port=${JUKEBOX_PORT})..."
runuser -u "${KIOSK_USER}" -- python3 - "${JB_CONFIG}" "${MUSIC_DIR}" "${JUKEBOX_PORT}" <<'PYCFG'
import json, sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
music_dir = sys.argv[2]
port = int(sys.argv[3])

data = {}
if cfg_path.is_file():
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        data = {}

data["music_dir"] = music_dir
data["port"] = port
data.setdefault("host", "0.0.0.0")

tmp = cfg_path.with_suffix(".json.tmp")
tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
tmp.replace(cfg_path)
PYCFG

# 6. CLI-Skript ausfuehrbar machen und global unter /usr/local/bin/jukebox verlinken
chmod 0755 "${INSTALL_DIR}/jukebox"
ln -sfn "${INSTALL_DIR}/jukebox" /usr/local/bin/jukebox
chown -R "${KIOSK_USER}:${KIOSK_USER}" "${INSTALL_DIR}"

ok "Party-Jukebox erfolgreich installiert/aktualisiert!"
ok "  CLI      : /usr/local/bin/jukebox"
ok "  Musik    : ${MUSIC_DIR}"
ok "  URL      : http://127.0.0.1:${JUKEBOX_PORT}/"
