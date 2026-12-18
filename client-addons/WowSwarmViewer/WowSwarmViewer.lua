-- Viewer addon for WoW 1.12.1 (Lua 5.0).
--
-- The headless bridge writes WSV1: commands to a private custom channel.  This
-- addon turns VIEW:<seq>:<agent> into the GM command sequence:
--   .gm visible off -> .goname <agent> -> TargetByName -> .gm setview
-- Channel protocol messages are suppressed locally so they do not clutter the
-- viewer's chat frame.  The addon never executes arbitrary commands from the
-- channel and only accepts valid player names.

local DEFAULT_CHANNEL = "WowSwarmViewer"
local MARKER = "WSV1:"
local ATTACH_TIMEOUT = 12
local TARGET_POLL = 0.35
local HEARTBEAT_INTERVAL = 10
local UPDATE_INTERVAL = 0.1

local frame = CreateFrame("Frame")
local channel = DEFAULT_CHANNEL
local pending_hide = false
local hide_after = 0
local last_heartbeat = 0

local state = "idle"
local request_name = nil
local request_seq = nil
local request_started = 0
local next_check = 0
local settle_after = 0
local current_ack = "ERR:idle"
local next_update = 0

local function message(text)
  if DEFAULT_CHAT_FRAME then
    DEFAULT_CHAT_FRAME:AddMessage("|cff8fd694[WowSwarm]|r " .. text)
  end
end

local function lower(value)
  if not value then
    return nil
  end
  return string.lower(value)
end

local function valid_name(name)
  if not name or string.len(name) < 2 or string.len(name) > 12 then
    return false
  end
  return string.find(name, "^[%a]+$") ~= nil
end

local function channel_id()
  local id = GetChannelName(channel)
  if id and id > 0 then
    return id
  end
  return nil
end

local function channel_send(payload)
  local id = channel_id()
  if id then
    SendChatMessage(MARKER .. payload, "CHANNEL", nil, id)
  end
end

local function send_ack(seq, result)
  if seq and channel_id() then
    channel_send("ACK:" .. seq .. ":" .. result)
  end
end

local function gm_command(command)
  SendChatMessage(command, "SAY")
end

local function target_by_name(name)
  -- TargetByName reports failures through UIErrorsFrame.  Silence those while
  -- polling for a target that is still arriving after .goname, as unitscan does.
  local original = UIErrorsFrame_OnEvent
  UIErrorsFrame_OnEvent = function() end
  TargetByName(name, true)
  UIErrorsFrame_OnEvent = original
  local current = UnitName("target")
  return current and lower(current) == lower(name)
end

local function begin_view(name, seq)
  if not valid_name(name) then
    message("Ignored invalid agent name.")
    send_ack(seq, "ERR:name")
    return
  end
  request_name = name
  request_seq = seq
  request_started = GetTime()
  -- Give .goname time to finish even when the agent was already visible before
  -- the teleport.  Selecting too early lets the server clear the selection when
  -- the teleport completes, leaving .gm setview without a target.
  next_check = request_started + 1.0
  current_ack = "START"
  state = "teleport"
  send_ack(seq, current_ack)
  message("Switching to " .. name .. ".")
  gm_command(".goname " .. name)
end

local function join_channel()
  if channel_id() then
    return
  end
  JoinChannelByName(channel)
end

local function on_addon_message(payload)
  if string.sub(payload, 1, string.len(MARKER)) ~= MARKER then
    return
  end
  local body = string.sub(payload, string.len(MARKER) + 1)
  if body == "PING" then
    channel_send("PONG")
    return
  end
  local _, _, seq_text, name = string.find(body, "^VIEW:(%d+):([%a]+)$")
  if not seq_text then
    return
  end
  local seq = tonumber(seq_text)
  if not seq then
    return
  end
  if request_seq == seq then
    send_ack(seq, current_ack)
    return
  end
  begin_view(name, seq)
end

local function on_update()
  local now = GetTime()

  if pending_hide and now >= hide_after then
    pending_hide = false
    gm_command(".gm visible off")
  end

  if channel_id() and now - last_heartbeat >= HEARTBEAT_INTERVAL then
    channel_send("HEARTBEAT")
    last_heartbeat = now
  end

  if state == "teleport" then
    if now >= next_check and not pending_hide then
      if target_by_name(request_name) then
        state = "selected"
        next_check = now + 0.2
      elseif now - request_started >= ATTACH_TIMEOUT then
        state = "idle"
        current_ack = "ERR:timeout"
        send_ack(request_seq, current_ack)
        message("Could not find " .. request_name .. " after teleporting.")
      else
        next_check = now + TARGET_POLL
      end
    end
  elseif state == "selected" then
    if now >= next_check then
      gm_command(".gm setview")
      state = "settle"
      -- The server batches the PLAYER_FARSIGHT update by up to a second.  Wait
      -- before acknowledging so the camera has actually moved when the bridge
      -- reports the viewer as attached.
      settle_after = now + 1.0
    end
  elseif state == "settle" then
    if now >= settle_after then
      state = "attached"
      current_ack = "OK"
      send_ack(request_seq, current_ack)
      message("Viewing " .. request_name .. ".")
    end
  end
end

local function handle_slash(text)
  local _, _, command, argument = string.find(text, "^%s*(%S+)%s*(.*)$")
  if not command or string.len(command) == 0 then
    message("Commands: /wsv view <agent>, /wsv channel <name>, /wsv init, /wsv hide, /wsv status")
    return
  end
  command = lower(command)
  if command == "view" then
    if valid_name(argument) then
      begin_view(argument, 0)
    else
      message("Usage: /wsv view <agent>")
    end
  elseif command == "channel" then
    if string.len(argument) > 0 and string.len(argument) <= 31 and string.find(argument, "^[%a]%w*$") then
      if channel_id() then
        LeaveChannelByName(channel)
      end
      channel = argument
      WowSwarmViewerDB = WowSwarmViewerDB or {}
      WowSwarmViewerDB.channel = channel
      joined_announced = false
      join_channel()
      message("Using channel " .. channel .. ".")
    else
      message("Channel must start with a letter and contain only letters and digits.")
    end
  elseif command == "init" or command == "hide" then
    gm_command(".gm visible off")
    message("Requested GM invisibility.")
  elseif command == "status" then
    local id = channel_id()
    local channel_text = id and (channel .. " (#" .. id .. ")") or (channel .. " (not joined)")
    message("Channel: " .. channel_text .. "; state: " .. state .. (request_name and ("; target: " .. request_name) or ""))
  else
    if valid_name(command) then
      begin_view(command, 0)
    else
      message("Unknown command. Use /wsv for help.")
    end
  end
end

SLASH_WOWSWARMVIEWER1 = "/wsv"
SLASH_WOWSWARMVIEWER2 = "/wowswarmviewer"
SlashCmdList["WOWSWARMVIEWER"] = handle_slash

frame:RegisterEvent("ADDON_LOADED")
frame:RegisterEvent("PLAYER_ENTERING_WORLD")
frame:RegisterEvent("CHAT_MSG_CHANNEL")
frame:SetScript("OnEvent", function()
  if event == "ADDON_LOADED" then
    if arg1 == "WowSwarmViewer" then
      WowSwarmViewerDB = WowSwarmViewerDB or {}
      if WowSwarmViewerDB.channel then
        channel = WowSwarmViewerDB.channel
      else
        WowSwarmViewerDB.channel = channel
      end
      -- /reload resets addon locals while the client may remain joined to the
      -- channel.  Re-announce in that case so the bridge sees the viewer again.
      if UnitName("player") then
        if not channel_id() then
          join_channel()
        end
        pending_hide = true
        hide_after = GetTime() + 0.5
      end
    end
  elseif event == "PLAYER_ENTERING_WORLD" then
    if not channel_id() then
      join_channel()
    end
    -- Far teleports strip the GM invisibility aura when leaving the world.
    -- Reapply it after every loading screen, including .goname map changes.
    pending_hide = true
    hide_after = GetTime() + 0.5
  elseif event == "CHAT_MSG_CHANNEL" then
    on_addon_message(arg1)
  end
end)

frame:SetScript("OnUpdate", function()
  local now = GetTime()
  if now < next_update then
    return
  end
  next_update = now + UPDATE_INTERVAL
  on_update()
end)

-- Hide our private control messages in the viewer's chat frame.  These lines
-- are normal custom-channel messages because 1.12.1 SendAddonMessage does not
-- support custom channels.  All other chat passes through unchanged.
local original_chat_frame_on_event = ChatFrame_OnEvent
ChatFrame_OnEvent = function(event, a2, a3, a4, a5, a6, a7, a8, a9, a10)
  if event == "CHAT_MSG_CHANNEL" and arg1 and string.sub(arg1, 1, string.len(MARKER)) == MARKER then
    return
  end
  return original_chat_frame_on_event(event, a2, a3, a4, a5, a6, a7, a8, a9, a10)
end
