"""Tests for midi-mixer: the pieces (unit) and the jobs a user does (workflow).

The workflow tests run the real program against fake `pactl`, `pw-cli`, `aconnect` and
`aseqdump` put first on PATH, with HOME and the XDG folders in a temporary directory, so
they never touch the machine's own audio, systemd or config.
"""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROGRAM = os.path.join(ROOT, "midi-mixer")
EXAMPLE = os.path.join(ROOT, "config.example.json")


def load_module(env):
    """Import the midi-mixer script (no .py suffix) with `env` in place."""
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        loader = importlib.machinery.SourceFileLoader("midi_mixer", PROGRAM)
        spec = importlib.util.spec_from_loader("midi_mixer", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# Processes the tests start stand in for desktop apps. Run in a container (CI does), they
# would inherit its `container=` marker, which the example config sends to the vms fader.
APP_MARKERS = ("container", "SteamAppId", "STEAM_COMPAT_APP_ID", "SteamGameId", "WINEPREFIX")


def read_text(path):
    with open(path) as f:
        return f.read()


def app_env():
    return {k: v for k, v in os.environ.items() if k not in APP_MARKERS}


class Home(unittest.TestCase):
    """A throwaway home: XDG folders, a config, and a folder of fake tools."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="midi-mixer-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {
            "HOME": self.tmp,
            "XDG_CONFIG_HOME": os.path.join(self.tmp, "config"),
            "XDG_STATE_HOME": os.path.join(self.tmp, "state"),
            "XDG_DATA_HOME": os.path.join(self.tmp, "share"),
        }
        self.config = os.path.join(self.env["XDG_CONFIG_HOME"], "midi-mixer", "config.json")
        os.makedirs(os.path.dirname(self.config))
        shutil.copy(EXAMPLE, self.config)
        self.mod = load_module(self.env)

    def path(self, *parts):
        return os.path.join(self.tmp, *parts)


# ----------------------------------------------------------------------------- unit

class Config(Home):
    def test_the_example_config_loads(self):
        cfg = self.mod.load_config()
        names = [c["name"] for c in cfg["categories"]]
        self.assertEqual(names, ["voip", "notifs", "vms", "games", "music"])
        self.assertTrue(all("_rules" in c for c in cfg["categories"]))

    def test_a_missing_config_says_what_to_do(self):
        with self.assertRaises(self.mod.ConfigError) as cm:
            self.mod.load_config(self.path("nope.json"))
        self.assertIn("config.example.json", str(cm.exception))
        self.assertIn("--learn", str(cm.exception))

    def test_broken_configs_are_explained(self):
        cases = {
            "{not json": "not valid JSON",
            "{}": "categories",
            '{"categories": []}': "midi_device",
            '{"midi_device": "x", "categories": [{"cc": 1}]}': "needs a \"name\"",
            '{"midi_device": "x", "categories": [{"name": "a", "cc": "7"}]}': "must be a number",
            '{"midi_device": "x", "categories": [{"name": "a", "match": [{"k": "("}]}]}':
                "bad pattern",
        }
        for text, want in cases.items():
            p = self.path("c.json")
            with open(p, "w") as f:
                f.write(text)
            with self.assertRaises(self.mod.ConfigError, msg=text) as cm:
                self.mod.load_config(p)
            self.assertIn(want, str(cm.exception), text)

    def test_config_path_follows_the_environment(self):
        self.assertEqual(self.mod.CONFIG, self.config)
        self.assertTrue(self.mod.STATE.startswith(self.env["XDG_STATE_HOME"]))
        other = load_module(dict(self.env, MIDI_MIXER_CONFIG="/x/y.json"))
        self.assertEqual(other.CONFIG, "/x/y.json")


class Classify(Home):
    def setUp(self):
        super().setUp()
        self.cfg = self.mod.load_config()

    def cat(self, **props):
        return self.mod.classify(props, self.cfg)

    def test_apps_land_in_their_category(self):
        self.assertEqual(self.cat(**{"application.process.binary": "Discord"}), "voip")
        self.assertEqual(self.cat(**{"application.process.binary": "firefox"}), "music")
        self.assertEqual(self.cat(**{"env.SteamAppId": "620"}), "games")
        self.assertEqual(self.cat(**{"media.role": "event"}), "notifs")
        self.assertEqual(self.cat(**{"process.cgroup": "0::/machine.slice/libpod-1"}), "vms")
        self.assertEqual(self.cat(**{"application.process.binary": "audacity"}), "else")

    def test_the_first_matching_category_wins(self):
        # a browser inside a container is a VM's sound, not music
        self.assertEqual(self.cat(**{"application.process.binary": "firefox",
                                     "env.container": "podman"}), "vms")


class Pieces(Home):
    def test_the_fader_curve_matches_pactl_percent(self):
        self.assertEqual(self.mod.gain(0), 0)
        self.assertEqual(self.mod.gain(127), 1)
        self.assertAlmostEqual(self.mod.gain(64), (64 / 127) ** 3)

    def test_restore_keys_match_wireplumber(self):
        k = self.mod.wp_key({"media.class": "Stream/Output/Audio", "application.name": "Firefox",
                             "media.name": "song"})
        self.assertEqual(k, "Output/Audio:application.name:Firefox")
        self.assertEqual(self.mod.wp_key({"media.class": "Stream/Output/Audio",
                                          "media.role": "Music", "application.name": "x"}),
                         "Output/Audio:media.role:Music")
        self.assertIsNone(self.mod.wp_key({"media.class": "Stream/Output/Audio"}))

    def test_cc_routes(self):
        cfg = {"default_category": "else", "default_fader": {"cc": 10},
               "categories": [{"name": "a", "cc": 5}, {"name": "b", "cc": 5, "channel": 2},
                              {"name": "c"}]}
        r = self.mod.cc_routes(cfg)
        self.assertEqual(r[(None, 5)], "a")
        self.assertEqual(r[(2, 5)], "b")
        self.assertEqual(r[(None, 10)], "else")
        self.assertEqual(len(r), 3)

    def test_options(self):
        p = self.mod.parse_args
        self.assertEqual(p([])["mode"], "run")
        self.assertEqual(p(["--list", "--config", "x.json"]), {"mode": "list", "config": "x.json"})
        self.assertEqual(p(["--config=y.json"])["config"], "y.json")
        with self.assertRaises(self.mod.ConfigError):
            p(["--bogus"])
        with self.assertRaises(self.mod.ConfigError):
            p(["--config"])


class Apply(Home):
    """The order of the two volume writes is what keeps a stream from ever blasting."""

    def setUp(self):
        super().setUp()
        self.calls = []
        self.mod.set_master_volume = lambda node, lvl: self.calls.append(("master", node, lvl)) or True
        self.mod.set_channel_volume = lambda idx, raw: self.calls.append(("channel", idx, raw))
        self.mod.snapshot = lambda cfg, info=None: []
        self.mixer = self.mod.Mixer(self.mod.load_config())

    def test_master_first_then_channel_pinned(self):
        self.mixer._apply(7, 101, 64, 30000)
        self.assertEqual(self.calls, [("master", 101, 64), ("channel", 7, self.mod.FULL)])

    def test_same_level_twice_writes_once(self):
        self.mixer._apply(7, 101, 64, self.mod.FULL)
        self.mixer._apply(7, 101, 64, self.mod.FULL)
        self.assertEqual(self.calls, [("master", 101, 64)])

    def test_no_node_falls_back_to_channel_volume(self):
        self.mixer._apply(7, None, 127, None)
        self.assertEqual(self.calls, [("channel", 7, self.mod.FULL)])

    def test_wireplumber_state_file(self):
        m = self.mixer
        m.keys = {"Output/Audio:application.name:Fire fox=[1]": "music",
                  "Output/Audio:application.name:Discord": "voip"}
        m.levels = {"music": 127}
        m._write_wp_state()
        with open(self.mod.WP_STATE) as f:
            text = f.read()
        self.assertTrue(text.startswith("[midi-mixer]\n"))
        self.assertIn("Output/Audio:application.name:Fire\\sfox\\e\\o1\\c=1.000000", text)
        self.assertNotIn("Discord", text, "a category with no level is left alone")
        self.assertNotIn("*=", text, "no start level until every fader has spoken")
        m.levels = {c: 127 for c in ("voip", "notifs", "vms", "games", "music", "else")}
        m.levels["voip"] = 0
        m._write_wp_state()
        with open(self.mod.WP_STATE) as f:
            self.assertIn("*=0.000000", f.read(), "new apps start at the quietest fader")


class WirePlumberRestart(Home):
    """refresh_streams notices WirePlumber's pid change and schedules one re-apply."""

    def setUp(self):
        super().setUp()
        self.pid = "1111"
        self.master = []
        self.props = {"object.id": "101", "_wp_key": "Audio/Sink:application.name:Firefox",
                      "_volume": self.mod.FULL}
        self.streams = []
        self.mod.set_master_volume = lambda node, lvl: self.master.append((node, lvl)) or True
        self.mod.set_channel_volume = lambda idx, raw: None

        def snap(cfg, info=None):
            if info is not None:
                info["wp_pid"] = self.pid
            return self.streams
        self.mod.snapshot = snap
        patcher = mock.patch.object(self.mod.threading, "Timer")
        self.timer = patcher.start()
        self.addCleanup(patcher.stop)
        self.mixer = self.mod.Mixer(self.mod.load_config())
        self.streams = [(41, "music", self.props)]
        self.mixer.levels = {"music": 64}

    def test_the_first_sight_of_wireplumber_and_an_unchanged_pid_schedule_nothing(self):
        self.mixer.refresh_streams()
        self.mixer.refresh_streams()
        self.timer.assert_not_called()
        self.assertEqual(self.mixer.wp_pid, "1111")

    def test_a_new_pid_schedules_one_reapply_after_it_settles(self):
        self.mixer.refresh_streams()
        self.pid = "2222"
        self.mixer.refresh_streams()
        self.timer.assert_called_once_with(1.5, self.mixer._reapply_all)
        self.timer.return_value.start.assert_called_once_with()
        self.assertEqual(self.mixer.wp_pid, "2222")
        self.mixer.refresh_streams()
        self.timer.assert_called_once()

    def test_a_scan_that_cannot_see_wireplumber_forgets_nothing_and_triggers_nothing(self):
        self.mixer.refresh_streams()
        self.pid = None
        self.mixer.refresh_streams()
        self.assertEqual(self.mixer.wp_pid, "1111")
        self.pid = "1111"
        self.mixer.refresh_streams()
        self.timer.assert_not_called()

    def test_reapplying_writes_the_level_again_even_though_it_was_already_applied(self):
        self.mixer.refresh_streams()
        self.assertEqual(self.master, [(101, 64)])
        self.mixer.refresh_streams()
        self.assertEqual(self.master, [(101, 64)], "unchanged level: one write")
        self.mixer._reapply_all()
        self.assertTrue(self.mixer.need_refresh.is_set())
        self.mixer.refresh_streams()
        self.assertEqual(self.master, [(101, 64), (101, 64)])


class Ancestry(Home):
    def spawn(self, name):
        d = self.path("bin-" + name)
        os.makedirs(d)
        script = os.path.join(d, name)
        pidfile = os.path.join(d, "pid")
        with open(script, "w") as f:
            f.write('#!/bin/sh\nsleep 60 &\necho $! > "$1"\nwait\n')
        os.chmod(script, 0o755)
        proc = subprocess.Popen([script, pidfile], start_new_session=True, env=app_env())
        self.addCleanup(lambda: (os.killpg(proc.pid, signal.SIGKILL), proc.wait()))
        end = time.time() + 10
        while time.time() < end and not (os.path.exists(pidfile) and read_text(pidfile).strip()):
            time.sleep(0.02)
        return int(read_text(pidfile).strip())

    def test_the_chain_lists_the_process_then_each_parent(self):
        pid = self.spawn("my-launcher")
        chain = self.mod.proc_facts(pid)["process.ancestry"].split()
        self.assertEqual(chain[:2], ["sleep", "my-launcher"])
        self.assertGreater(len(chain), 2, "keeps walking up past the launcher")

    def test_a_vanished_process_has_no_facts(self):
        self.assertEqual(self.mod.proc_facts(2 ** 22 + 12345), {})

    def test_the_example_config_sends_a_game_launcher_s_children_to_games(self):
        cfg = self.mod.load_config()
        pid = self.spawn("lutris")
        props = {"application.process.binary": "sleep", **self.mod.proc_facts(pid)}
        self.assertEqual(self.mod.classify(props, cfg), "games")
        other = self.spawn("not-a-launcher")
        props = {"application.process.binary": "sleep", **self.mod.proc_facts(other)}
        self.assertEqual(self.mod.classify(props, cfg), "else")


# ------------------------------------------------------------------------- workflow

FAKES = {
    "pactl": r'''#!/bin/sh
case "$*" in
  "-f json list clients") cat "$FAKE/clients.json" ;;
  "-f json list sink-inputs") cat "$FAKE/sink-inputs.json" ;;
  set-sink-input-volume*) echo "pactl $*" >> "$FAKE/calls.log" ;;
  subscribe) exec sleep 60 ;;
  *) echo "fake pactl: $*" >&2; exit 1 ;;
esac
''',
    "pw-cli": r'''#!/bin/sh
echo "pw-cli $*" >> "$FAKE/calls.log"
''',
    "aconnect": r'''#!/bin/sh
echo "client 0: 'System' [type=kernel]"
echo "client 24: 'LCXL3 1' [type=kernel,card=2]"
''',
    "aseqdump": r'''#!/bin/sh
[ "$1" = "-p" ] && [ "$2" = "24:0" ] || { echo "fake aseqdump: $*" >&2; exit 1; }
echo "Waiting for data. Press Ctrl+C to end."
if [ -s "$FAKE/midi.txt" ]; then
  while IFS= read -r line; do echo "$line"; sleep 0.05; done < "$FAKE/midi.txt"
fi
exec sleep 60
''',
}

STREAMS = [
    {"index": 41, "client": 7, "volume": {"front-left": {"value": 30000}},
     "properties": {"object.id": "101", "media.class": "Stream/Output/Audio",
                    "application.name": "Firefox", "application.process.binary": "firefox",
                    "pipewire.client.access": "flatpak"}},
    {"index": 42, "client": 8, "volume": {"front-left": {"value": 65536}},
     "properties": {"object.id": "102", "media.class": "Stream/Output/Audio",
                    "application.name": "WEBRTC VoiceEngine", "application.process.binary": "Discord",
                    "pipewire.client.access": "flatpak"}},
]


def cc(control, value, channel=0):
    return "24:0   Control change          %d, controller %d, value %d" % (channel, control, value)


class Workflow(Home):
    def setUp(self):
        super().setUp()
        self.fake = self.path("fake")
        os.makedirs(os.path.join(self.fake, "bin"))
        for name, body in FAKES.items():
            p = os.path.join(self.fake, "bin", name)
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, 0o755)
        self.write("clients.json", json.dumps([{"index": 7, "properties": {}},
                                               {"index": 8, "properties": {}}]))
        self.write("sink-inputs.json", json.dumps(STREAMS))
        self.write("midi.txt", "")
        self.run_env = dict(os.environ, **self.env, FAKE=self.fake,
                            PATH=os.path.join(self.fake, "bin") + os.pathsep + os.environ["PATH"])
        self.procs = []
        self.addCleanup(self.stop_all)

    def write(self, name, text):
        with open(os.path.join(self.fake, name), "w") as f:
            f.write(text)

    def calls(self):
        try:
            with open(os.path.join(self.fake, "calls.log")) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def start(self, *args):
        p = subprocess.Popen([sys.executable, PROGRAM, *args], env=self.run_env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             start_new_session=True)
        self.procs.append(p)
        return p

    def stop(self, p):
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGTERM)
        out = p.communicate(timeout=10)[0]
        return out

    def stop_all(self):
        for p in self.procs:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            if p.stdout:
                p.stdout.close()
            p.wait(timeout=10)

    def wait_for(self, what, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            got = what()
            if got:
                return got
            time.sleep(0.05)
        self.fail("timed out; calls so far: %r" % self.calls())

    def test_moving_a_fader_sets_that_apps_volume_and_is_remembered(self):
        # the music fader (cc 7) to half way
        self.write("midi.txt", cc(7, 64) + "\n")
        p = self.start()
        want = "pw-cli set-param 101 Props { volume: %.6f }" % ((64 / 127) ** 3)
        self.wait_for(lambda: want in self.calls())
        levels = self.mod.STATE
        self.wait_for(lambda: os.path.exists(levels))       # saved once the fader rests
        out = self.stop(p)
        self.assertIn("listening on MIDI port 24:0", out)
        self.assertFalse([c for c in self.calls() if " 102 " in c or " 42 " in c],
                         "Discord is on another fader: untouched")
        with open(levels) as f:
            self.assertEqual(json.load(f), {"music": 64})
        with open(self.mod.WP_STATE) as f:
            self.assertIn("Output/Audio:application.name:Firefox=%.6f" % ((64 / 127) ** 3), f.read())

        # restart with the board silent: the saved level goes straight back on, master
        # volume first, then Firefox's own channel volume (30000) pinned to 100 %
        os.remove(os.path.join(self.fake, "calls.log"))
        self.write("midi.txt", "")
        p = self.start()
        self.wait_for(lambda: any(c.startswith("pactl set-sink-input-volume 41") for c in self.calls()))
        self.stop(p)
        calls = self.calls()
        self.assertEqual(calls[0], want)
        self.assertEqual(calls[1], "pactl set-sink-input-volume 41 65536")

    def test_a_fader_on_its_own_midi_channel(self):
        with open(self.config) as f:
            cfg = json.load(f)
        cfg["categories"][0]["channel"] = 3           # voip only on channel 3
        with open(self.config, "w") as f:
            json.dump(cfg, f)
        self.write("midi.txt", cc(5, 127, channel=0) + "\n" + cc(5, 127, channel=3) + "\n")
        p = self.start()
        self.wait_for(lambda: "pw-cli set-param 102 Props { volume: 1.000000 }" in self.calls())
        self.stop(p)

    def test_list_shows_where_each_stream_goes(self):
        out = subprocess.run([sys.executable, PROGRAM, "--list"], env=self.run_env,
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = out.stdout.splitlines()
        self.assertRegex(lines[0], r"^\s+41\s+music\s+firefox \| Firefox")
        self.assertRegex(lines[1], r"^\s+42\s+voip\s+Discord")

    def test_learn_prints_each_control(self):
        self.write("midi.txt", cc(7, 64) + "\n" + cc(13, 0, channel=1) + "\n")
        p = self.start("--learn")
        seen = []
        end = time.time() + 15
        while time.time() < end and len(seen) < 2:
            line = p.stdout.readline()
            if "cc" in line:
                seen.append(line.strip())
        self.stop(p)
        self.assertEqual(seen, ["channel 0  cc 7  value 64", "channel 1  cc 13  value 0"])

    def test_missing_tools_are_named_with_their_package(self):
        os.remove(os.path.join(self.fake, "bin", "aseqdump"))
        env = dict(self.run_env, PATH=os.path.join(self.fake, "bin"))
        out = subprocess.run([sys.executable, PROGRAM], env=env, capture_output=True,
                             text=True, timeout=20)
        self.assertEqual(out.returncode, 3)
        self.assertIn("aseqdump (from alsa-utils)", out.stderr)

    def test_help_version_and_a_missing_config(self):
        run = lambda *a, **kw: subprocess.run([sys.executable, PROGRAM, *a], capture_output=True,
                                               text=True, timeout=20, **kw)
        self.assertIn("--learn", run("--help").stdout)
        self.assertRegex(run("--version").stdout, r"^midi-mixer \d+\.\d+\.\d+")
        os.remove(self.config)
        out = run(env=self.run_env)
        self.assertEqual(out.returncode, 2)
        self.assertIn("no config at", out.stderr)

    # ------------------------------------------------------------- a fake that does more
    def fake_tool(self, name, body):
        p = os.path.join(self.fake, "bin", name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(p, 0o755)

    def lines(self, name):
        try:
            with open(os.path.join(self.fake, name)) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def master(self, node, level):
        return "pw-cli set-param %s Props { volume: %.6f }" % (node, (level / 127) ** 3)

    # --- the board is unplugged and plugged back in
    UNPLUGGABLE_ACONNECT = (
        'echo "client 0: \'System\' [type=kernel]"\n'
        'if [ -e "$FAKE/unplugged" ]; then echo x >> "$FAKE/missed.log"\n'
        'else echo "client 24: \'LCXL3 1\' [type=kernel,card=2]"; fi\n')

    def test_the_board_unplugged_mid_session_is_picked_up_again_when_it_returns(self):
        self.fake_tool("aconnect", self.UNPLUGGABLE_ACONNECT)
        # The first connection delivers one move and then the board vanishes (aseqdump
        # exits, and the port is gone from `aconnect`); the second delivers another.
        self.fake_tool("aseqdump",
            'echo start >> "$FAKE/seq.log"\n'
            'echo "Waiting for data."\n'
            'if [ "$(wc -l < "$FAKE/seq.log")" -eq 1 ]; then\n'
            '  echo "%s"; touch "$FAKE/unplugged"; exit 0\n'
            'fi\n'
            'echo "%s"; exec sleep 60\n' % (cc(7, 64), cc(7, 127)))
        p = self.start()
        self.wait_for(lambda: self.master(101, 64) in self.calls())
        self.wait_for(lambda: self.lines("missed.log"))      # looked for it, found nothing
        self.assertEqual(len(self.lines("seq.log")), 1, "no listener while the board is away")
        self.assertIsNone(p.poll(), "the daemon survives the board going away")
        os.remove(os.path.join(self.fake, "unplugged"))      # plugged back in
        self.wait_for(lambda: self.master(101, 127) in self.calls())
        out = self.stop(p)
        self.assertEqual(len(self.lines("seq.log")), 2)
        self.assertEqual(out.count("listening on MIDI port 24:0"), 2, out)
        self.assertIn("MIDI port went away; waiting for device", out)

    def test_a_board_that_is_not_there_at_start_is_waited_for(self):
        self.fake_tool("aconnect", self.UNPLUGGABLE_ACONNECT)
        self.write("unplugged", "")
        self.write("midi.txt", cc(7, 64) + "\n")
        p = self.start()
        self.wait_for(lambda: self.lines("missed.log"))
        self.assertEqual(self.calls(), [])
        self.assertIsNone(p.poll())
        os.remove(os.path.join(self.fake, "unplugged"))
        self.wait_for(lambda: self.master(101, 64) in self.calls())
        self.assertIn("listening on MIDI port 24:0", self.stop(p))

    # --- WirePlumber restarts under the running daemon
    POKEABLE_PACTL = r"""
case "$*" in
  "-f json list clients") cat "$FAKE/clients.json" ;;
  "-f json list sink-inputs") echo scan >> "$FAKE/scans.log"; cat "$FAKE/sink-inputs.json" ;;
  set-sink-input-volume*) echo "pactl $*" >> "$FAKE/calls.log" ;;
  subscribe) while :; do
               if [ -e "$FAKE/poke" ]; then rm -f "$FAKE/poke"; echo "Event 'change' on sink-input #41"; fi
               sleep 0.05
             done ;;
  *) echo "fake pactl: $*" >&2; exit 1 ;;
esac
"""

    def wireplumber_pid(self, pid):
        self.write("clients.json", json.dumps([
            {"index": 7, "properties": {}}, {"index": 8, "properties": {}},
            {"index": 9, "properties": {"application.process.binary": "wireplumber",
                                        "application.process.id": str(pid)}}]))

    def test_levels_are_applied_again_after_wireplumber_restarts(self):
        # WirePlumber re-runs its own restore on every running stream when it restarts,
        # which can change master volumes behind the daemon's back; it is noticed by the
        # wireplumber client getting a new pid.
        self.fake_tool("pactl", self.POKEABLE_PACTL)
        self.wireplumber_pid(1111)
        self.write("midi.txt", cc(7, 64) + "\n")
        want = self.master(101, 64)
        p = self.start()
        self.wait_for(lambda: self.calls().count(want) == 1)
        # an ordinary change event, same WirePlumber: the level is NOT written again
        scans = len(self.lines("scans.log"))
        self.write("poke", "")
        self.wait_for(lambda: len(self.lines("scans.log")) > scans)
        # ...a new pid is a restart
        self.wireplumber_pid(2222)
        self.write("poke", "")
        self.wait_for(lambda: self.calls().count(want) == 2, timeout=15)
        out = self.stop(p)
        self.assertIn("WirePlumber restarted; re-applying levels", out)
        self.assertEqual(self.calls().count(want), 2, "once per restart, not once per scan")

    # --- the 40 Hz limit
    def test_a_flood_of_fader_events_is_applied_at_most_about_forty_times_a_second(self):
        # 300 moves, 5 ms apart (200 per second), each a new value on the music fader.
        self.fake_tool("aseqdump",
            'echo "Waiting for data."\n'
            'i=1\n'
            'while [ $i -le 120 ]; do\n'
            '  echo "24:0   Control change          0, controller 7, value $i"\n'
            '  i=$((i + 1)); sleep 0.01\n'
            'done\n'
            'exec sleep 60\n')
        self.fake_tool("pw-cli", 'echo "$(date +%s%N) $*" >> "$FAKE/pw.times"\n'
                                 'echo "pw-cli $*" >> "$FAKE/calls.log"\n')
        p = self.start()
        last = self.master(101, 120)
        self.wait_for(lambda: last in self.calls(), timeout=20)
        self.stop(p)
        stamps = [int(l.split()[0]) / 1e9 for l in self.lines("pw.times") if " 101 " in l]
        self.assertGreaterEqual(len(stamps), 5, "it did apply the moves")
        self.assertLess(len(stamps), 120, "moves were coalesced, not applied one by one")
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        self.assertGreaterEqual(min(gaps), 0.02, "two writes closer than the 25 ms spacing")
        self.assertLessEqual((len(stamps) - 1) / (stamps[-1] - stamps[0]), 42,
                             "faster than ~40 applies a second")

    # --- --config and $MIDI_MIXER_CONFIG
    def other_config(self, name="other.json", **changes):
        with open(self.config) as f:
            cfg = json.load(f)
        cfg.update(changes)
        path = self.path(name)
        with open(path, "w") as f:
            json.dump(cfg, f)
        return path

    def list_run(self, *args, env=None):
        return subprocess.run([sys.executable, PROGRAM, *args], env=env or self.run_env,
                              capture_output=True, text=True, timeout=20)

    def test_config_flag_and_environment_variable_pick_the_config_file(self):
        # the default file is gone, so a success can only have come from the named one
        other = self.other_config()
        os.remove(self.config)
        for args, env in ((("--list", "--config", other), self.run_env),
                          (("--list", "--config=" + other), self.run_env),
                          (("--list",), dict(self.run_env, MIDI_MIXER_CONFIG=other))):
            with self.subTest(args=args):
                r = self.list_run(*args, env=env)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertRegex(r.stdout, r"41\s+music")
        r = self.list_run("--list")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no config at " + self.config, r.stderr)

    def test_config_flag_beats_the_environment_variable(self):
        good = self.other_config("good.json")
        bad = self.path("bad.json")
        with open(bad, "w") as f:
            f.write("{not json")
        r = self.list_run("--list", "--config", good, env=dict(self.run_env, MIDI_MIXER_CONFIG=bad))
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.list_run("--list", env=dict(self.run_env, MIDI_MIXER_CONFIG=bad))
        self.assertEqual(r.returncode, 2)
        self.assertIn("not valid JSON", r.stderr)

    def test_config_flag_errors_are_explained(self):
        r = self.list_run("--config")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--config needs a file", r.stderr)
        r = self.list_run("--config", self.path("missing.json"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("no config at " + self.path("missing.json"), r.stderr)

    # --- process.ancestry
    LAUNCHER = '#!/bin/sh\nsleep 60 &\necho $! > "$1"\nwait\n'

    def start_launched_process(self):
        """A `sleep` whose parent is a script named testlauncher: returns its pid."""
        d = self.path("launcher")
        os.makedirs(d, exist_ok=True)
        script = os.path.join(d, "testlauncher")
        with open(script, "w") as f:
            f.write(self.LAUNCHER)
        os.chmod(script, 0o755)
        pidfile = os.path.join(d, "pid")
        proc = subprocess.Popen([script, pidfile], start_new_session=True, env=app_env())
        self.addCleanup(lambda: (os.killpg(proc.pid, signal.SIGKILL), proc.wait()))
        return int(self.wait_for(lambda: read_text(pidfile).strip() if os.path.exists(pidfile) else None))

    def ancestry_stream(self, index, pid, **props):
        return {"index": index, "client": 7, "volume": {"front-left": {"value": 65536}},
                "properties": dict({"object.id": str(100 + index), "media.class": "Stream/Output/Audio",
                                    "application.name": "app%d" % index,
                                    "application.process.binary": "sleep",
                                    "application.process.id": str(pid)}, **props)}

    def test_a_stream_is_sorted_by_the_names_of_its_parent_processes(self):
        launched = self.start_launched_process()
        plain = subprocess.Popen(["sleep", "60"], start_new_session=True, env=app_env())
        self.addCleanup(lambda: (plain.kill(), plain.wait()))
        cfg = self.other_config(categories=[
            {"name": "launched", "cc": 5, "match": [{"process.ancestry": r"\btestlauncher\b"}]}],
            default_fader={"cc": 10})
        self.write("sink-inputs.json", json.dumps([
            self.ancestry_stream(51, launched),
            self.ancestry_stream(52, plain.pid),
            # a sandboxed app's pid is not a host pid: its ancestry is never read
            self.ancestry_stream(53, launched, **{"pipewire.client.access": "flatpak"}),
        ]))
        r = self.list_run("--list", "--config", cfg)
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = {int(l.split()[0]): l.split()[1] for l in r.stdout.splitlines()}
        self.assertEqual(rows, {51: "launched", 52: "else", 53: "else"})

    def test_a_game_started_by_a_launcher_lands_on_the_games_fader(self):
        # the example config's own ancestry rule, with a launcher it names (lutris)
        d = self.path("lutris-dir")
        os.makedirs(d)
        script = os.path.join(d, "lutris")
        with open(script, "w") as f:
            f.write(self.LAUNCHER)
        os.chmod(script, 0o755)
        pidfile = os.path.join(d, "pid")
        proc = subprocess.Popen([script, pidfile], start_new_session=True, env=app_env())
        self.addCleanup(lambda: (os.killpg(proc.pid, signal.SIGKILL), proc.wait()))
        pid = int(self.wait_for(lambda: read_text(pidfile).strip() if os.path.exists(pidfile) else None))
        self.write("sink-inputs.json", json.dumps([self.ancestry_stream(54, pid)]))
        r = self.list_run("--list")
        self.assertRegex(r.stdout, r"^\s+54\s+games\s+sleep", r.stdout + r.stderr)


class Install(Home):
    def install(self, *args):
        env = dict(os.environ, **self.env, MIDI_MIXER_NO_SYSTEMD="1")
        return subprocess.run(["bash", os.path.join(ROOT, "install.sh"), *args], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_install_update_and_uninstall(self):
        os.remove(self.config)
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        placed = [self.path(".local", "bin", "midi-mixer"),
                  self.path("share", "wireplumber", "scripts", "midi-mixer.lua"),
                  self.path("config", "wireplumber", "wireplumber.conf.d", "90-midi-mixer.conf"),
                  self.path("config", "systemd", "user", "midi-mixer.service")]
        for p in placed:
            self.assertTrue(os.path.isfile(p), p)
        self.assertTrue(os.access(placed[0], os.X_OK))
        with open(self.config) as f, open(EXAMPLE) as g:
            self.assertEqual(json.load(f), json.load(g))

        # an update keeps the user's own config
        with open(self.config, "w") as f:
            f.write('{"midi_device": "mine", "categories": []}')
        r = self.install()
        self.assertIn("(kept)", r.stdout)
        with open(self.config) as f:
            self.assertIn("mine", f.read())

        r = self.install("--uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        for p in placed:
            self.assertFalse(os.path.exists(p), p)
        self.assertTrue(os.path.exists(self.config), "uninstall keeps the config")

    def fake_systemctl(self, ok=True):
        d = self.path("fakebin")
        os.makedirs(d, exist_ok=True)
        log = self.path("systemctl.log")
        with open(os.path.join(d, "systemctl"), "w") as f:
            f.write('#!/bin/sh\necho "$*" >> "%s"\n[ "$2" = show-environment ] && exit %d\nexit 0\n'
                    % (log, 0 if ok else 1))
        os.chmod(os.path.join(d, "systemctl"), 0o755)
        return d, log

    def install_with_systemd(self, *args):
        d, log = self.fake_systemctl()
        env = dict(os.environ, **self.env, PATH=d + os.pathsep + os.environ["PATH"])
        env.pop("MIDI_MIXER_NO_SYSTEMD", None)
        r = subprocess.run(["bash", os.path.join(ROOT, "install.sh"), *args], env=env,
                           capture_output=True, text=True, timeout=60)
        return r, (read_text(log).splitlines() if os.path.exists(log) else [])

    def test_install_says_it_restarts_wireplumber_and_does_so(self):
        r, calls = self.install_with_systemd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--user try-restart wireplumber.service", calls)
        self.assertIn("--user restart midi-mixer.service", calls)
        self.assertRegex(r.stdout, r"restarting WirePlumber.*audio drops out")
        # told BEFORE it happens, not after
        self.assertLess(r.stdout.index("restarting WirePlumber"), r.stdout.index("running:"))

    def test_install_without_start_leaves_wireplumber_alone_and_says_nothing_of_it(self):
        r, calls = self.install_with_systemd("--no-start")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse([c for c in calls if "wireplumber" in c], calls)
        self.assertNotIn("WirePlumber", r.stdout)

    def test_install_without_a_systemd_session_does_not_claim_to_restart_anything(self):
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("restarting WirePlumber", r.stdout)

    def test_unknown_option(self):
        self.assertEqual(self.install("--bogus").returncode, 2)


if __name__ == "__main__":
    unittest.main()
