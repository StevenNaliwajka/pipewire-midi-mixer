-- midi-mixer: start each new playback stream at its MIDI fader level, before it is linked.
--
-- The fader level is the stream's master `volume` prop, which apps and the pulse API never
-- touch (they set channelVolumes). Without this hook a new stream would start at whatever
-- WirePlumber last stored for the app, which is stale if the fader moved while the app
-- wasn't playing; the midi-mixer daemon would then fix it ~30-50 ms in, audibly.
-- Levels come from ~/.local/state/wireplumber/midi-mixer, written by ~/.local/bin/midi-mixer
-- (key = the stream-restore key, value = linear gain; "*" = start level for unseen apps).
-- Loaded by ~/.config/wireplumber/wireplumber.conf.d/90-midi-mixer.conf.

log = Log.open_topic ("s-midi-mixer")

local rules = Conf.get_section_as_json ("stream.rules", Json.Array {})
local state = State ("midi-mixer")

-- same as formKey() in scripts/node/state-stream.lua, so the keys match the restore keys
local function formKey (properties)
  for _, k in ipairs { "media.role", "application.id", "application.name", "media.name", "node.name" } do
    local p = properties [k]
    if p then
      return string.format ("%s:%s:%s",
          properties ["media.class"]:gsub ("^Stream/", ""), k, p)
    end
  end
  return nil
end

SimpleEventHook {
  name = "midi-mixer/apply-fader-level",
  -- after the stock restore, which would otherwise put back the stored (maybe stale) volume
  after = "node/restore-stream",
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "node-added" },
      Constraint { "media.class", "=", "Stream/Output/Audio" },
    },
  },
  execute = function (event)
    local node = event:get_subject ()
    local props = JsonUtils.match_rules_update_properties (rules, node.properties)
    local key = formKey (props)
    if not key then
      return
    end
    local levels = state:load ()
    -- "*" = the quietest fader, for apps the daemon hasn't seen yet (it then raises them)
    local vol = tonumber (levels [key]) or tonumber (levels ["*"])
    if not vol then
      return
    end
    log:info (node, string.format ("fader level %.6f for %s", vol, key))
    node:set_param ("Props", Pod.Object {
      "Spa:Pod:Object:Param:Props", "Props", volume = vol,
    })
  end
}:register ()
