#!/usr/bin/env bash
# install.sh: put midi-mixer in your home and start it (a systemd user service).
#   ./install.sh               install or update, then (re)start; also restarts WirePlumber,
#                              which briefly interrupts audio
#   ./install.sh --no-start    install only
#   ./install.sh --uninstall   stop it and remove what install put in (keeps your config)
# Nothing here needs root. MIDI_MIXER_NO_SYSTEMD=1 leaves systemd alone (the tests use it).
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
bin="$HOME/.local/bin/midi-mixer"
lua="$data_home/wireplumber/scripts/midi-mixer.lua"
conf="$config_home/wireplumber/wireplumber.conf.d/90-midi-mixer.conf"
unit="$config_home/systemd/user/midi-mixer.service"
cfg="$config_home/midi-mixer/config.json"
have_systemd() { [[ -z "${MIDI_MIXER_NO_SYSTEMD:-}" ]] && command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; }

case "${1:-}" in
  --uninstall)
    if have_systemd; then systemctl --user disable --now midi-mixer.service 2>/dev/null || true; fi
    rm -f "$bin" "$lua" "$conf" "$unit"
    if have_systemd; then systemctl --user daemon-reload; fi
    echo "removed midi-mixer (your config stays at $cfg)"
    echo "restart WirePlumber to unload its hook: systemctl --user restart wireplumber"
    exit 0 ;;
  --no-start|"") ;;
  *) echo "usage: $0 [--no-start | --uninstall]" >&2; exit 2 ;;
esac

missing=()
for t in python3 pactl pw-cli aseqdump aconnect; do command -v "$t" >/dev/null || missing+=("$t"); done
if ((${#missing[@]})); then
  echo "note: not found: ${missing[*]} (pactl: pipewire-pulse; pw-cli: pipewire; aseqdump, aconnect: alsa-utils)" >&2
fi
if command -v wireplumber >/dev/null; then
  wpv="$(wireplumber --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+' | head -n1 || true)"
  case "$wpv" in 0.[0-4]) echo "note: WirePlumber $wpv: the start-level hook needs 0.5 or newer (the mixer itself still works)" >&2 ;; esac
fi

install -Dm755 "$here/midi-mixer" "$bin"
install -Dm644 "$here/wireplumber/midi-mixer.lua" "$lua"
install -Dm644 "$here/wireplumber/90-midi-mixer.conf" "$conf"
install -Dm644 "$here/systemd/midi-mixer.service" "$unit"
if [[ ! -e "$cfg" ]]; then
  install -Dm644 "$here/config.example.json" "$cfg"
  echo "config: $cfg (from config.example.json: set \"midi_device\" and each fader's \"cc\"; midi-mixer --learn shows them)"
else
  echo "config: $cfg (kept)"
fi
echo "installed: $bin"

if [[ "${1:-}" == "--no-start" ]]; then exit 0; fi
if have_systemd; then
  systemctl --user daemon-reload
  systemctl --user enable midi-mixer.service >/dev/null 2>&1
  systemctl --user restart midi-mixer.service
  # WirePlumber has to reload to pick up the start-level hook. Restarting it briefly
  # interrupts all audio, so say so rather than doing it quietly.
  echo "restarting WirePlumber to load the start-level hook: audio drops out for a moment"
  systemctl --user try-restart wireplumber.service || true
  echo "running: systemctl --user status midi-mixer (logs: journalctl --user -u midi-mixer -f)"
else
  echo "no systemd user session: start it yourself with $bin"
fi
