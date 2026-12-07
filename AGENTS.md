---
description: Projekt-Spielregeln, Architektur-Konventionen und Praxis-Stolperfallen fuer kiosX
---

# kiosX – Projekt-Spielregeln (`AGENTS.md`)

Diese Datei wird von Antigravity beim Oeffnen des Workspaces `/opt/kiosX` automatisch geladen (auf `infobox`, `infobox2` und jedem weiteren Entwicklungsrechner).

## 1. Zusammenarbeit & Release-Ablauf
- **Sprache:** Immer auf **Deutsch** kommunizieren – knapp, praxisnah und ohne unnoetigen Ballast.
- **Abstimmung vor groesseren Umbauten:** Bei neuen Features oder mehreren Optionen kurz erklaeren, was geplant ist, und erst nach Freigabe umsetzen (bei klaren Einzel-Fixes direkt umsetzen).
- **Versionierung & Doku:**
  - Semantische Version in `VERSION` pflegen (Patch `x.y.Z` fuer Bugfixes, Minor `x.Y.0` fuer neue Features).
  - `README.md` bei neuen Routen, CLI-Befehlen, Konfigurationsfeldern oder Skripten direkt mitaktualisieren.
- **Verifizierung vor jedem Commit:**
  - Shell-Syntax pruefen: `bash -n install.sh kiosk-apply.sh kiosx apps/*.sh scripts/*.sh` und `sh -n kiosk-watchdog.sh`.
  - Python-Syntax pruefen: `python3 -B -m py_compile app.py kiosk-overlay.py`.
  - Flask-Routen & Kernlogik mit `app.test_client()` und isolierten Temp-Verzeichnissen testen.
  - **Niemals** am Entwicklungsrechner echte destruktive Aktionen ausfuehren (kein echtes `reboot`/`poweroff`, kein echtes `prepare-clone` ohne `--dry-run`, keine echte Hostname-/Tailscale-Aenderung, kein `pkill -f` auf eigene Shell-Befehle).

## 2. Zielumgebung & Bekannte Plattform-Stolperfallen
- **System:** Ubuntu Server (minimized, 26.04 LTS) auf Mini-PCs (`infobox`, `infobox2`, `bibliothek`, …) mit Realtek `RTL8821CE` (`rtw88_8821ce`), unprivilegierter Kiosk-Benutzer `infobox`, X11 + Openbox + PipeWire + Avahi + Tailscale.
- **WLAN-Dauerbetrieb (`RTL8821CE`):** `install.sh` deaktiviert PCIe-ASPM & Deep-LPS via `/etc/modprobe.d/kiosx-wifi-powersave.conf` (`rtw88_pci disable_aspm=y`, `rtw88_core disable_lps_deep=y`) sowie `iw set power_save off` (udev), da der Chip sonst nach 2–3 Min Leerlauf offline geht.
- **POSIX `/bin/sh` Pflicht:** `~/.config/openbox/autostart` und `kiosk-watchdog.sh` werden von `openbox-autostart` mit `/bin/sh` (`dash`) ausgefuehrt → **keine Bashismen** (`[[ ... ]]`, Arrays, `local` vermeiden).
- **Snap-Chromium-Confinement:**
  - Alle Profilverzeichnisse liegen unter `~/snap/chromium/common/kiosx-*` (nicht in Dot-Ordnern wie `~/.config/...`).
  - Vor jedem Chromium-Start muessen verwaiste `SingletonLock`, `SingletonCookie` und `SingletonSocket` entfernt werden (verhindert Start-Blockade nach Hostname-Wechsel, Klonen oder Stromausfall).
  - Modernes Chromium ignoriert `--disable-translate` → Popups/Uebersetzer dauerhaft ueber Managed Policies (`TranslateEnabled: false`) in `/etc/chromium-browser/policies/managed/`, `/etc/chromium/policies/managed/` und `/var/snap/chromium/current/policies/managed/` sowie `Preferences` + `--lang=de-AT` deaktivieren.
- **Touchscreens & Standby:**
  - `xinput list` nutzt Unicode `\u239c` (`⎜`) und fuer deaktivierte Geraete `\u223c` (`∼`) mit `[floating slave]`. Beim Aufwecken aus Standby immer `xinput enable` + `reattach` an Master-Pointer ausfuehren.
  - `touch.rotation` bleibt standardmaessig `"auto"`, weil `xinput map-to-output` die `xrandr`-Drehung bereits uebernimmt (keine Doppel-Rotation!).
  - Globale Admin-Touch-Geste (`4x Oben-Links -> 4x Oben-Rechts`) laeuft ueber `stdbuf -oL xinput test-xi2 --root` + `libX11.XQueryPointer` (funktioniert auch ueber Vollbild-Chromium).
- **Display-Standby & Modus „Immer ein“:**
  - Betriebsmodus (`Immer ein` vs. `Zeitplan-Automatik`) wird dauerhaft in `/etc/kiosk/config.json` (`schedule.enabled`) gespeichert.
  - Nach `kiosk-apply.sh` (`xrandr`) immer nochmals `xset dpms force on`, `xset dpms 0 0 0`, `xset -dpms`, `xset s off`, `xset s noblank` setzen; im Hintergrund prueft `_guard_dpms_disabled()` zusaetzlich gegen ungewolltes Blanking.
- **Zeitzone & 24h-Format:**
  - Standard-Zeitzone ist `Europe/Vienna` (via `zoneinfo.ZoneInfo`, unabhaengig von Ubuntu-Server-`Etc/UTC`).
  - Im Web-UI **kein** `<input type="time">` verwenden (zeigt je nach OS-Locale AM/PM), sondern die validierten 24-Stunden-Felder (`HH:MM`, `.time-24h`).
- **Pico CSS v2 UI-Regeln:**
  - Bei `<details> > summary::after` immer `background-image: none !important` setzen, damit sich Picos SVG-Pfeil nicht mit dem eigenen CSS-Chevron ueberlappt.
  - Pico setzt auf `<button>` lokal `--pico-color: #fff` → transparente Buttons (z. B. `.tab-btn`) muessen explizit `--pico-color` und `color` auf `var(--pico-contrast, #1e293b)` setzen.
  - Eingebaute QWERTZ-Touch-Tastatur und „Zurueck zum Kiosk“ bleiben **strikt** auf `?local_ui=1` beschraenkt (niemals am Smartphone/Desktop einblenden).

## 3. Sicherheit, Berechtigungen & App-Integration
- **Keine `sudoers`-Wildcards:** Jede neue Root-Aktion fuer das Web-UI erhaelt ein eigenes, fest freigegebenes Skript unter `scripts/` oder `apps/` in `/etc/sudoers.d/kiosx-updater` (immer `visudo`-geprueft). Parameter werden ueber `/etc/kiosk/config.json` oder kurzlebige `0600`-Dateien (`/etc/kiosk/.pending-*`, sofort nach dem Lesen geloescht) uebergeben.
- **Keine Secrets im Repo:** Niemals Passwoerter, Tokens, Auth-Keys oder private Keys committen. Tailscale Auth-Keys werden ausschliesslich per temporaerer `0600`-Datei (`--authkey=file:...`) uebergeben und sofort geloescht.
- **Authentifizierung:** LAN/WLAN-Zugriffe auf das Web-UI sind durch den PIN-Code (`auth.lan_pin`, Standard `050477`) geschuetzt; Localhost und Tailscale (`100.64.0.0/10`, `fd7a:115c:a1e0::/48`) sind anhand der echten TCP-`remote_addr` ohne Code freigegeben.
- **Party-Jukebox (`/opt/party-jukebox`):**
  - Standard-Musikordner ist `/srv/musik` (`<user>:<user>`, `0775`).
  - Beim Wechsel `jukebox -> website` wird `party-jukebox` automatisch gestoppt; beim Wechsel `website -> jukebox` gestartet und der Browser neu geladen.
  - Beim Klonen nach `/opt/...` legt `root` das Zielverzeichnis an und setzt `chown`, loescht es aber **nicht** mit `rmdir` vor `git clone` (sonst `Permission denied` in `/opt`).
- **Video / Playlist (`/srv/videos`):**
  - 3. Kiosk-Modus (`mode: "video"`) spielt lokale Videos & Bilder ueber `/video-player` in Dauerschleife ab (HTTP Range `206`, Double-Buffering, Standby-Pause, optionale `ffmpeg` H.264-Konvertierung).
  - In `POST /save` muss eine bestehende `apps.video.playlist` erhalten bleiben, wenn das Formular `playlist` nicht explizit mitschickt.
- **Image-Klonen:** Fuer geklonte Mini-PCs steht `sudo kiosx prepare-clone` bereit (bereinigt `machine-id`, SSH-Hostkeys inkl. First-Boot-Service, Tailscale-State, `device_id`, `.flask_secret` und Browser-Profile).
