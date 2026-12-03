# pipewire-midi-mixer

Per-app volume from a MIDI controller's faders, for PipeWire on Linux. One fader for voice chat, one for games, one for music, one for everything else: move it and every app in that group follows, including apps that start later.

```
fader 1  voip    Discord, Teams, Zoom, Mumble, Signal …
fader 2  games   anything Steam, Lutris, Heroic, Wine or Proton started
fader 3  music   browsers, Spotify, VLC, mpv …
fader 4  notifs  desktop sounds and notifications
fader 5  vms     VMs and containers (QEMU, Looking Glass, podman, Waydroid …)
fader 6  else    the rest
```

- **No app can blast you.** A PipeWire stream has two volumes that multiply: the one apps and `pactl` set (channel volume), and a master volume they never touch. The fader drives the master volume and the channel volume is held at 100 %. An app that turns itself up (Firefox does on every new YouTube video) can't go past its fader; it can only turn itself down.
- **New streams start at the fader level.** A WirePlumber hook sets the level before a new stream is connected, so there's no loud first fraction of a second, even for an app whose fader moved while it was closed.
- **Games are found by what started them.** Steam's game id in the environment, or Steam, Wine, Proton or Lutris among the process's parents, so a game's odd process name doesn't matter.
- **Any class-compliant MIDI board.** It reads control changes (CC). `midi-mixer --learn` shows what each of your controls sends. It reads the board through the ALSA sequencer without taking it over, so other programs can still use it.
- Only Python 3.9+ and PipeWire's own tools. No root, no compiled parts, no extra Python packages.

## Install

You need PipeWire with `pipewire-pulse`, WirePlumber 0.5 or newer (for the start-level hook; the mixer itself works without it), and `alsa-utils` (`aseqdump`, `aconnect`). On Fedora, Arch, Debian 13 and Ubuntu 24.10 or newer, these are installed already or one package away.

```sh
git clone https://github.com/StevenNaliwajka/pipewire-midi-mixer
cd pipewire-midi-mixer
./install.sh
```

This copies `midi-mixer` to `~/.local/bin`, the WirePlumber hook to `~/.local/share/wireplumber/scripts`, its loader to `~/.config/wireplumber/wireplumber.conf.d`, and a systemd user service, then starts it. **It also restarts WirePlumber** (to load the hook), which briefly interrupts all audio; use `./install.sh --no-start` to skip the restart and the service start, and restart WirePlumber yourself when it suits you. Your config goes to `~/.config/midi-mixer/config.json` (only if you don't have one yet). Run `./install.sh` again to update. `./install.sh --uninstall` removes it all except your config.

## Set up your board

1. Find your board's name: `aconnect -i -l`. Put a pattern that matches it in `"midi_device"` (a case-insensitive regular expression).
2. Find each fader's CC: `midi-mixer --learn`, then move each fader.
   ```
   channel 0  cc 5  value 64
   ```
3. Put the CC numbers in the config's categories, then `systemctl --user restart midi-mixer`.

The example config is laid out for a Novation Launch Control XL 3 (CC 5 to 10). Other boards just need their numbers.

## The config

midi-mixer reads `~/.config/midi-mixer/config.json` (or `$XDG_CONFIG_HOME/midi-mixer/config.json`). To use a different file, pass `--config FILE` (also `--config=FILE`) to any mode, or set `MIDI_MIXER_CONFIG=FILE`; `--config` wins when both are given.

```json
{
  "midi_device": "LCXL3|Launch Control|nanoKONTROL|X-TOUCH|MIDI Mix",
  "default_category": "else",
  "default_fader": {"cc": 10},
  "categories": [
    {"name": "voip", "cc": 5, "match": [
      {"application.process.binary": "discord|teams|zoom|mumble"},
      {"media.role": "^phone$|communication"}
    ]},
    {"name": "music", "cc": 7, "channel": 0, "match": [
      {"application.process.binary": "firefox|spotify|vlc|mpv"}
    ]}
  ]
}
```

- A stream goes to the **first** category with any matching rule. Each rule is `{"<property>": "<regex>"}`, matched case-insensitively. Streams that match none go to `default_category`, which `default_fader` controls.
- The properties are the stream's PipeWire properties (`application.name`, `application.process.binary`, `media.role`, `media.name`, `pipewire.access.portal.app_id` for Flatpaks …). For apps that aren't sandboxed there are also `process.cgroup`, `process.ancestry` (the names of its parent processes) and `env.SteamAppId`, `env.STEAM_COMPAT_APP_ID`, `env.SteamGameId`, `env.WINEPREFIX`, `env.container`.
- `"channel"` (0 to 15) limits a fader to one MIDI channel; without it, the CC works on any channel.
- `midi-mixer --list` shows every playing stream and the category it lands in, which is the quickest way to write a rule.

## How it works

The daemon follows PipeWire's streams through `pactl subscribe`, sorts each one into a category, and sets its master volume with `pw-cli`. It reads the board with `aseqdump` and waits for the board to come back after it's unplugged. Fader moves are applied at most about 40 times a second, and levels are saved once a fader has rested for a second (`~/.local/state/midi-mixer/levels.json`), so they come back after a restart.

For the hook, the daemon also writes each app's level to `~/.local/state/wireplumber/midi-mixer`, under the same key WirePlumber's own volume restore uses. When a new stream appears, `midi-mixer.lua` runs right after WirePlumber's restore and sets the stream's master volume from that file. An app it hasn't seen yet starts at the quietest fader's level, and the daemon raises it a moment later.

## Troubleshooting

- `journalctl --user -u midi-mixer -f` shows each stream as it's sorted (`stream 41 -> music (Firefox)`) and the MIDI port it listens on.
- **Nothing moves:** check `midi-mixer --learn` shows your faders and the numbers match the config.
- **An app is in the wrong group:** `midi-mixer --list`, then add a rule for it to an earlier category.
- **A new stream is loud for a moment:** check that WirePlumber is 0.5 or newer, and restart it once after installing (`systemctl --user restart wireplumber`).

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The workflow tests run the real program against fake `pactl`, `pw-cli`, `aconnect` and `aseqdump` in a temporary home, so they never touch your audio.

## License

MIT
