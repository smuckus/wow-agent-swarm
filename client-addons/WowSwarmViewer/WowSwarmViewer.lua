-- Viewer addon for WoW 1.12.1 (Lua 5.0).
--
-- The headless bridge writes WSV1: commands to a private custom channel.  This
-- addon turns VIEW:<seq>:<agent> into the GM command sequence:
--   reset camera -> .goname <agent> -> TargetByName -> .gm setview
-- Channel protocol messages are suppressed locally so they do not clutter the
-- viewer's chat frame.  The addon never executes arbitrary commands from the
-- channel and only accepts valid player names.

local DEFAULT_CHANNEL = "WowSwarmViewer"
local MARKER = "WSV1:"
local ATTACH_TIMEOUT = 30
local GONAME_RETRY = 4
local TARGET_POLL = 0.25
local SELECTION_DELAY = 0.25
local CAMERA_REFRESH = 5
local TARGET_GRACE = 3
local CAMERA_TURN_SPEED = 120
local CAMERA_DEADBAND = 3
local THIRD_PERSON_VIEW = 2
local RECENTER_TIMEOUT = 2.5
local JOIN_RETRY = 5
local HEARTBEAT_INTERVAL = 10
local UPDATE_INTERVAL = 0.1
local ROSTER_ROWS = 12
local ROSTER_REFRESH = 5
local ROSTER_TIMEOUT = 10

local frame = CreateFrame("Frame")
local channel = DEFAULT_CHANNEL
local announced_channel = nil
local pending_hide = false
local hide_after = 0
local last_heartbeat = 0
local last_join_attempt = 0
local pending_detach = false
local roster = {page = 1, pages = 1, token = 0, names = {}, refresh_at = 0}

local state = "idle"
local request_name = nil
local request_seq = nil
local request_started = 0
local next_check = 0
local next_goname = 0
local settle_after = 0
local camera_check_after = 0
local target_missing_at = nil
local reset_view_after = nil
local current_ack = "ERR:idle"
local next_update = 0
local chase = {enabled = true, bridge = "viewerbridge"}

-- Native 1.12 bars include the unit name. Use explicit show/hide functions
-- because a world transfer or a repeated camera attach can fire more than once.
function chase.apply_nameplates()
  if WowSwarmViewerDB and WowSwarmViewerDB.nameplates == false then
    HideNameplates()
    HideFriendNameplates()
  else
    ShowNameplates()
    ShowFriendNameplates()
  end
end

function chase.speed()
  local speed = GetCVar and tonumber(GetCVar("cameraYawMoveSpeed"))
  if speed and speed > 0 and MoveViewLeftStart and MoveViewLeftStop
      and MoveViewRightStart and MoveViewRightStop then
    return speed
  end
end

function chase.stop()
  if chase.direction == 1 then
    MoveViewLeftStop()
  elseif chase.direction == -1 then
    MoveViewRightStop()
  end
  chase.direction = nil
end

function chase.stop_pulse()
  if chase.pulse_stop then
    chase.pulse_stop()
    chase.pulse_stop = nil
  end
end

function chase.suspend_native_follow()
  if not GetCVar or not SetCVar then return end
  local style = GetCVar("cameraSmoothStyle")
  if style and style ~= "0" then
    chase.original_style = style
    SetCVar("cameraSmoothStyle", "0")
  end
end

function chase.restore_native_follow()
  if chase.original_style then
    if GetCVar("cameraSmoothStyle") == "0" then
      SetCVar("cameraSmoothStyle", chase.original_style)
    end
    chase.original_style = nil
  end
end

function chase.queue_recenter()
  chase.auto_recenter = chase.enabled and chase.heading and ResetView and SetView and true or nil
end

function chase.reset()
  chase.stop()
  chase.stop_pulse()
  chase.heading = nil
  chase.estimate = nil
  chase.last_update = nil
  chase.command_id = nil
  chase.recenter_id = nil
  chase.auto_recenter = nil
  chase.recenter_at = nil
  chase.recenter_deadline = nil
  chase.recenter_aligning = false
end

function chase.update(now)
  if state == "idle" or state == "offline" or state == "detached" then
    chase.restore_native_follow()
  end
  if chase.pulse_stop and (now >= chase.pulse_until or state ~= "attached" or pending_hide) then
    chase.stop_pulse()
  end
  if state ~= "attached" or pending_hide or chase.recenter_deadline or not chase.enabled or not chase.heading then
    chase.stop()
    return
  end
  local speed = chase.speed()
  if not speed then
    chase.stop()
    return
  end
  if chase.direction then
    chase.estimate = chase.estimate + chase.direction * CAMERA_TURN_SPEED * (now - chase.last_update)
  end
  chase.last_update = now
  local delta = chase.heading - chase.estimate
  delta = delta - 360 * math.floor((delta + 180) / 360)
  if math.abs(delta) <= CAMERA_DEADBAND then
    chase.stop()
    return
  end
  local direction = delta > 0 and 1 or -1
  if direction ~= chase.direction then
    chase.stop()
    if direction == 1 then
      MoveViewLeftStart(CAMERA_TURN_SPEED / speed)
    else
      MoveViewRightStart(CAMERA_TURN_SPEED / speed)
    end
    chase.direction = direction
  end
end

function chase.supports_controls()
  return chase.speed() and MoveViewUpStart and MoveViewUpStop and MoveViewDownStart
    and MoveViewDownStop and CameraZoomIn and CameraZoomOut
end

function chase.resume()
  if not chase.heading then return false end
  chase.stop()
  chase.estimate = chase.heading
  chase.enabled = true
  return true
end

function chase.command(action, now)
  if pending_hide or chase.pulse_stop or chase.recenter_deadline
      or chase.recenter_aligning or not chase.supports_controls() then return false end
  if action == "zoom_in" then
    CameraZoomIn(2)
  elseif action == "zoom_out" then
    CameraZoomOut(2)
  else
    local start, stop, rate, degrees, speed
    if action == "orbit_left" or action == "orbit_right" then
      chase.enabled = false
      chase.stop()
      start = action == "orbit_left" and MoveViewLeftStart or MoveViewRightStart
      stop = action == "orbit_left" and MoveViewLeftStop or MoveViewRightStop
      rate, degrees, speed = 90, 15, chase.speed()
    elseif action == "tilt_up" or action == "tilt_down" then
      start = action == "tilt_up" and MoveViewUpStart or MoveViewDownStart
      stop = action == "tilt_up" and MoveViewUpStop or MoveViewDownStop
      rate, degrees, speed = 30, 6, tonumber(GetCVar("cameraPitchMoveSpeed"))
    else
      return false
    end
    if not speed or speed <= 0 then return false end
    start(rate / speed)
    chase.pulse_stop = stop
    chase.pulse_until = now + degrees / rate
  end
  return true
end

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
    return true
  end
  return false
end

local function send_ack(seq, result)
  if seq and channel_id() then
    if result == "OK" then
      if chase.sender == chase.bridge and chase.supports_controls() then
        result = "OK:CAMERA"
      elseif chase.speed() then
        result = "OK:HEADING"
      end
    end
    channel_send("ACK:" .. seq .. ":" .. result)
  end
end

local function gm_command(command)
  SendChatMessage(command, "SAY")
end

function chase.begin_recenter(now)
  if pending_hide or chase.pulse_stop or not chase.heading or not ResetView or not SetView then
    return false
  end
  chase.stop()
  chase.suspend_native_follow()
  chase.auto_recenter = nil
  -- The stock view is relative to the viewer's facing, which vanilla Lua cannot read.
  -- Select ourselves for the server's read-only GPS query without resetting farsight.
  TargetUnit("player")
  chase.recenter_at = now + SELECTION_DELAY
  chase.recenter_deadline = now + RECENTER_TIMEOUT
  return true
end

function chase.ack_recenter(result)
  local id = chase.recenter_id
  chase.recenter_id = nil
  if id then
    if id == chase.command_id then chase.command_result = result end
    send_ack(request_seq, "CAMERA:" .. id .. ":" .. result)
  end
end

function chase.finish_recenter(result, facing)
  chase.recenter_at = nil
  chase.recenter_deadline = nil
  if result == "OK" then
    ResetView(THIRD_PERSON_VIEW)
    SetView(THIRD_PERSON_VIEW)
    chase.estimate = facing
    chase.last_update = GetTime()
    chase.enabled = true
    chase.recenter_aligning = true
    return
  end
  chase.ack_recenter(result)
end

function chase.confirm_recenter()
  if not chase.recenter_aligning or chase.direction then return end
  local delta = chase.heading - chase.estimate
  delta = delta - 360 * math.floor((delta + 180) / 360)
  if math.abs(delta) <= CAMERA_DEADBAND then
    chase.recenter_aligning = false
    chase.ack_recenter("OK")
  end
end

function chase.gps(message)
  if not chase.recenter_deadline or chase.recenter_at or state ~= "attached" then
    return
  end
  local _, _, orientation = string.find(message, "[Oo]rientation:%s*([%+%-]?%d+%.?%d*)")
  local facing = tonumber(orientation)
  if facing then
    chase.finish_recenter("OK", math.deg(facing))
  end
end

local function reset_camera()
  chase.reset()
  target_missing_at = nil
  -- VMaNGOS returns the camera to its owner when the owner is selected.
  -- Give the selection packet time to reach the server before sending chat.
  TargetUnit("player")
  reset_view_after = GetTime() + SELECTION_DELAY
end

local function stop_view(next_state, ack)
  state = next_state
  request_name = nil
  current_ack = ack
  reset_camera()
end

local function detach_view()
  stop_view("detached", "DETACHED")
  pending_detach = not channel_send("DETACH")
  message("Camera detached.")
end

local function draw_roster(status)
  local panel = roster.panel
  for index = 1, ROSTER_ROWS do
    local row = panel.rows[index]
    row.agent = roster.names[index]
    if row.agent then
      row:SetText(row.agent)
      row:Show()
    else
      row:Hide()
    end
  end
  panel.status:SetText(status or "")
  if roster.pages > 1 then
    panel.page:SetText(roster.page .. " / " .. roster.pages)
  else
    panel.page:SetText("")
  end
  if not status and roster.page > 1 then
    panel.previous:Enable()
  else
    panel.previous:Disable()
  end
  if not status and roster.page < roster.pages then
    panel.next:Enable()
  else
    panel.next:Disable()
  end
end

local function request_roster(page, clear)
  local now = GetTime()
  roster.page = page
  roster.token = roster.token + 1
  roster.refresh_at = now + ROSTER_REFRESH
  if clear then
    roster.names = {}
    roster.received_at = nil
    draw_roster("Loading agents...")
  end
  if not channel_send("LIST:" .. roster.token .. ":" .. page) then
    roster.names = {}
    draw_roster("Joining viewer channel...")
  end
end

local function receive_roster(token, page, pages, names)
  if not roster.panel or not roster.panel:IsShown() or tonumber(token) ~= roster.token then
    return
  end
  roster.received_at = GetTime()
  roster.names = {}
  roster.pages = tonumber(pages)
  if roster.pages == 0 then
    roster.page = 1
    draw_roster("Agent roster unavailable.")
    return
  end
  roster.page = tonumber(page)
  for name in string.gfind(names, "[^,]+") do
    if valid_name(name) then
      table.insert(roster.names, name)
    end
  end
  if table.getn(roster.names) == 0 then
    draw_roster("No connected agents.")
  else
    draw_roster()
  end
end

local function update_roster(now)
  if not roster.panel or not roster.panel:IsShown() or now < roster.refresh_at then
    return
  end
  local expired = not roster.received_at or now - roster.received_at >= ROSTER_TIMEOUT
  request_roster(roster.page, false)
  if expired and channel_id() then
    roster.names = {}
    draw_roster("Waiting for viewer bridge...")
  end
end

local function roster_button(panel, name, label, width, x, y, click)
  local button = CreateFrame("Button", "WowSwarmViewerAgents" .. name, panel, "UIPanelButtonTemplate")
  button:SetWidth(width)
  button:SetHeight(20)
  button:SetPoint("TOPLEFT", panel, "TOPLEFT", x, y)
  button:SetText(label)
  button:SetScript("OnClick", click)
  return button
end

local function open_roster()
  if not roster.panel then
    local panel = CreateFrame("Frame", "WowSwarmViewerAgents", UIParent)
    roster.panel = panel
    panel:SetWidth(238)
    panel:SetHeight(400)
    panel:SetPoint("LEFT", UIParent, "LEFT", 18, 0)
    panel:SetFrameStrata("DIALOG")
    panel:SetBackdrop({
      bgFile = "Interface\\DialogFrame\\UI-DialogBox-Background",
      edgeFile = "Interface\\DialogFrame\\UI-DialogBox-Border",
      tile = true, tileSize = 32, edgeSize = 24,
      insets = {left = 6, right = 6, top = 6, bottom = 6},
    })
    panel:EnableMouse(true)
    panel:SetMovable(true)
    panel:RegisterForDrag("LeftButton")
    panel:SetScript("OnDragStart", function() panel:StartMoving() end)
    panel:SetScript("OnDragStop", function() panel:StopMovingOrSizing() end)
    local close = CreateFrame("Button", "WowSwarmViewerAgentsClose", panel, "UIPanelCloseButton")
    close:SetPoint("TOPRIGHT", panel, "TOPRIGHT", -5, -5)
    close:SetScript("OnClick", function() panel:Hide() end)
    local title = panel:CreateFontString(nil, "OVERLAY", "GameFontNormalLarge")
    title:SetPoint("TOPLEFT", panel, "TOPLEFT", 18, -17)
    title:SetText("Connected agents")
    panel.status = panel:CreateFontString(nil, "OVERLAY", "GameFontHighlight")
    panel.status:SetPoint("CENTER", panel, "CENTER", 0, 8)
    panel.page = panel:CreateFontString(nil, "OVERLAY", "GameFontHighlightSmall")
    panel.page:SetPoint("TOP", panel, "TOP", 0, -341)
    panel.rows = {}
    for index = 1, ROSTER_ROWS do
      panel.rows[index] = roster_button(panel, "Row" .. index, "", 202, 18, -46 - (index - 1) * 23, function()
        if this.agent and not channel_send("WATCH:" .. this.agent) then
          message("Viewer channel unavailable.")
        end
      end)
    end
    panel.previous = roster_button(panel, "Previous", "Previous", 75, 18, -335, function()
      request_roster(roster.page - 1, true)
    end)
    panel.next = roster_button(panel, "Next", "Next", 75, 145, -335, function()
      request_roster(roster.page + 1, true)
    end)
    roster_button(panel, "Detach", "Detach", 100, 69, -367, detach_view)
  end
  roster.panel:Show()
  request_roster(roster.page, true)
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

local function join_channel()
  if channel_id() then
    return
  end
  JoinChannelByName(channel)
end

local function request_teleport(name, now)
  -- Wait before selecting because teleport completion can clear the selection.
  -- .goname is rejected while the agent is still changing maps or loading.
  -- Repeat it while reacquiring instead of making one attempt and stalling.
  next_check = now + 1.0
  next_goname = now + GONAME_RETRY
  gm_command(".goname " .. name)
end

local function recover_target(now)
  request_started = now
  state = "resetting"
  current_ack = "START"
  send_ack(request_seq, current_ack)
  message("Re-acquiring " .. request_name .. ".")
  reset_camera()
end

local function begin_view(name, seq, sender)
  if not valid_name(name) then
    message("Ignored invalid agent name.")
    send_ack(seq, "ERR:name")
    return
  end
  request_name = name
  request_seq = seq
  chase.sender = lower(sender)
  request_started = GetTime()
  current_ack = "START"
  state = "resetting"
  send_ack(seq, current_ack)
  message("Switching to " .. name .. ".")
  reset_camera()
end

local function on_addon_message(payload, sender)
  if string.sub(payload, 1, string.len(MARKER)) ~= MARKER then
    return
  end
  local body = string.sub(payload, string.len(MARKER) + 1)
  local _, _, camera_seq, id_text, action = string.find(body, "^CAMERA:(%d+):(%d+):([%a_]+)$")
  if camera_seq then
    if state == "attached" and tonumber(camera_seq) == request_seq
        and chase.sender == chase.bridge and lower(sender) == chase.bridge then
      local id = tonumber(id_text)
      if not chase.command_id or id > chase.command_id then
        chase.command_id = id
        if action == "recenter"
            and (chase.recenter_deadline or chase.recenter_aligning or chase.begin_recenter(GetTime())) then
          chase.recenter_id = id
          chase.command_result = nil
        else
          chase.command_result = chase.command(action, GetTime()) and "OK" or "ERR"
        end
      end
      if id == chase.command_id and chase.command_result then
        send_ack(request_seq, "CAMERA:" .. id_text .. ":" .. chase.command_result)
      end
    end
    return
  end
  local _, _, heading_seq, heading_text = string.find(body, "^HEADING:(%d+):(%d%d?%d?)$")
  if heading_seq then
    local heading = tonumber(heading_text)
    if state == "attached" and tonumber(heading_seq) == request_seq
        and chase.sender and lower(sender) == chase.sender and heading < 360 then
      local first_heading = not chase.heading
      chase.heading = heading
      if first_heading then
        -- Seed relative tracking, then obtain an absolute baseline for this attachment.
        chase.estimate = heading
        chase.queue_recenter()
        send_ack(request_seq, "HEADING")
      end
    end
    return
  end
  if body == "PING" then
    channel_send("PONG")
    return
  end
  if body == "WATCH_ERROR" then
    message("Could not watch that agent. The roster may be out of date.")
    return
  end
  local _, _, offline_seq, offline_name = string.find(body, "^OFFLINE:(%d+):([%a]+)$")
  if offline_seq then
    local seq = tonumber(offline_seq)
    if lower(request_name) == lower(offline_name) and request_seq and request_seq <= seq then
      stop_view("offline", "OFFLINE")
      message(offline_name .. " went offline. Camera detached.")
    end
    send_ack(seq, "OFFLINE")
    return
  end
  local _, _, token, page, pages, names = string.find(body, "^ROSTER:(%d+):(%d+):(%d+):([%a,]*)$")
  if token then
    receive_roster(token, page, pages, names)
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
    if state == "idle" then
      begin_view(name, seq, sender)
    else
      send_ack(seq, current_ack)
    end
    return
  end
  begin_view(name, seq, sender)
end

local function check_attached_target(now, defer)
  camera_check_after = now + CAMERA_REFRESH
  if defer then
    chase.apply_nameplates()
    return
  end
  if chase.recenter_at then
    camera_check_after = now + TARGET_POLL
    return
  end
  if target_by_name(request_name) then
    target_missing_at = nil
    -- SetView is a no-op while the server still has the same camera source,
    -- and restores the camera when a load screen or visibility change reset it.
    gm_command(".gm setview")
  elseif target_missing_at and now - target_missing_at >= TARGET_GRACE then
    recover_target(now)
  else
    target_missing_at = target_missing_at or now
    camera_check_after = now + TARGET_POLL
  end
end

function chase.check_gps(now)
  if chase.auto_recenter and state == "attached" and not chase.recenter_deadline
      and not chase.recenter_aligning then
    chase.begin_recenter(now)
  end
  if chase.recenter_deadline then
    if now >= chase.recenter_deadline then
      target_by_name(request_name)
      chase.finish_recenter("ERR")
    elseif chase.recenter_at and now >= chase.recenter_at then
      chase.recenter_at = nil
      if UnitName("target") == UnitName("player") then
        chase.gps_quiet_until = now + RECENTER_TIMEOUT
        gm_command(".gps")
      else
        chase.finish_recenter("ERR")
      end
      target_by_name(request_name)
    end
  end
end

local function on_update()
  local now = GetTime()

  if pending_hide and now >= hide_after then
    pending_hide = false
    gm_command(".gm visible off")
  end

  if channel_id() then
    if pending_detach then
      pending_detach = not channel_send("DETACH")
    end
    if announced_channel ~= channel or now - last_heartbeat >= HEARTBEAT_INTERVAL then
      -- Channel membership can appear before the bridge hears the login message.
      -- Retry until VIEW arrives, even on a relog shorter than the bridge TTL.
      if announced_channel ~= channel or (state == "idle" and not request_seq) then
        channel_send("HELLO")
      else
        channel_send("HEARTBEAT")
      end
      announced_channel = channel
      last_heartbeat = now
    end
  else
    announced_channel = nil
    if now - last_join_attempt >= JOIN_RETRY then
      last_join_attempt = now
      join_channel()
    end
  end

  if reset_view_after and now >= reset_view_after then
    reset_view_after = nil
    gm_command(".gm setview")
    if state == "resetting" then
      state = "teleport"
      request_teleport(request_name, now)
    end
  elseif state == "teleport" then
    if now >= next_check and not pending_hide then
      if target_by_name(request_name) then
        state = "selected"
        next_check = now + SELECTION_DELAY
      elseif now - request_started >= ATTACH_TIMEOUT then
        state = "idle"
        current_ack = "ERR:timeout"
        send_ack(request_seq, current_ack)
        message("Could not find " .. request_name .. " after teleporting.")
      elseif now >= next_goname then
        request_teleport(request_name, now)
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
      if target_by_name(request_name) then
        state = "attached"
        current_ack = "OK"
        send_ack(request_seq, current_ack)
        check_attached_target(now, true)
        message("Viewing " .. request_name .. ".")
      else
        recover_target(now)
      end
    end
  elseif state == "attached" and now >= camera_check_after and not pending_hide then
    check_attached_target(now)
  end
end

local function handle_slash(text)
  local _, _, command, argument = string.find(text, "^%s*(%S+)%s*(.*)$")
  if not command or lower(command) == "list" then
    open_roster()
    return
  end
  command = lower(command)
  if command == "help" then
    message("Commands: /wsv list, /wsv view <agent>, /wsv plates on|off, /wsv behind, /wsv orbit, /wsv detach, /wsv channel <name>, /wsv init, /wsv hide, /wsv status")
  elseif command == "plates" then
    local option = lower(argument)
    if option ~= "on" and option ~= "off" then
      message("Usage: /wsv plates on|off")
      return
    end
    WowSwarmViewerDB = WowSwarmViewerDB or {}
    WowSwarmViewerDB.nameplates = option == "on"
    chase.apply_nameplates()
    message("Friendly and enemy nameplates " .. option .. ".")
  elseif command == "view" then
    if valid_name(argument) then
      begin_view(argument, 0)
    else
      message("Usage: /wsv view <agent>")
    end
  elseif command == "detach" then
    detach_view()
  elseif command == "behind" then
    if chase.resume() then
      message("Heading follow uses the current camera angle.")
    else
      message("Watch an agent with a live heading first.")
    end
  elseif command == "orbit" then
    chase.enabled = false
    chase.stop()
    message("Heading follow paused.")
  elseif command == "bridge" then
    if valid_name(argument) then
      WowSwarmViewerDB = WowSwarmViewerDB or {}
      WowSwarmViewerDB.bridge = lower(argument)
      chase.bridge = WowSwarmViewerDB.bridge
      announced_channel = nil
      message("Camera controls trust " .. argument .. ".")
    else
      message("Usage: /wsv bridge <bridge character>")
    end
  elseif command == "channel" then
    if string.len(argument) > 0 and string.len(argument) <= 31 and string.find(argument, "^[%a]%w*$") then
      if channel_id() then
        LeaveChannelByName(channel)
      end
      channel = argument
      WowSwarmViewerDB = WowSwarmViewerDB or {}
      WowSwarmViewerDB.channel = channel
      announced_channel = nil
      join_channel()
      if roster.panel and roster.panel:IsShown() then
        request_roster(1, true)
      end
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
      message("Unknown command. Use /wsv help.")
    end
  end
end

SLASH_WOWSWARMVIEWER1 = "/wsv"
SLASH_WOWSWARMVIEWER2 = "/wowswarmviewer"
SlashCmdList["WOWSWARMVIEWER"] = handle_slash

frame:RegisterEvent("ADDON_LOADED")
frame:RegisterEvent("PLAYER_ENTERING_WORLD")
frame:RegisterEvent("PLAYER_LOGOUT")
frame:RegisterEvent("CHAT_MSG_CHANNEL")
frame:RegisterEvent("CHAT_MSG_SYSTEM")
frame:SetScript("OnEvent", function()
  if event == "ADDON_LOADED" then
    if arg1 == "WowSwarmViewer" then
      WowSwarmViewerDB = WowSwarmViewerDB or {}
      if valid_name(WowSwarmViewerDB.bridge) then
        chase.bridge = lower(WowSwarmViewerDB.bridge)
      end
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
    chase.apply_nameplates()
    last_join_attempt = GetTime()
    if not channel_id() then
      join_channel()
    end
    if state == "attached" then
      camera_check_after = GetTime()
      chase.queue_recenter()
    end
    -- Far teleports strip the GM invisibility aura when leaving the world.
    -- Reapply it after every loading screen, including .goname map changes.
    pending_hide = true
    hide_after = GetTime() + 0.5
  elseif event == "CHAT_MSG_CHANNEL" and lower(arg9) == lower(channel) and arg1 then
    on_addon_message(arg1, arg2)
  elseif event == "PLAYER_LOGOUT" then
    chase.restore_native_follow()
  elseif event == "CHAT_MSG_SYSTEM" and arg1 then
    chase.gps(arg1)
  end
end)

frame:SetScript("OnUpdate", function()
  local now = GetTime()
  chase.update(now)
  chase.check_gps(now)
  chase.confirm_recenter()
  if now < next_update then
    return
  end
  next_update = now + UPDATE_INTERVAL
  on_update()
  update_roster(now)
end)

-- Hide our private control messages in the viewer's chat frame.  These lines
-- are normal custom-channel messages because 1.12.1 SendAddonMessage does not
-- support custom channels.  All other chat passes through unchanged.
local original_chat_frame_on_event = ChatFrame_OnEvent
ChatFrame_OnEvent = function(event, a2, a3, a4, a5, a6, a7, a8, a9, a10)
  if event == "CHAT_MSG_CHANNEL" and arg1 and string.sub(arg1, 1, string.len(MARKER)) == MARKER then
    return
  end
  if event == "CHAT_MSG_SYSTEM" and arg1 and chase.gps_quiet_until
      and GetTime() < chase.gps_quiet_until
      and (string.find(arg1, "^You are %u+door%.?$")
        or string.find(arg1, "^Map: .+ Zone:")
        or string.find(arg1, "^X: .+ Orientation:")
        or string.find(arg1, "^grid%[")
        or string.find(arg1, "^%s*ZoneX:")
        or string.find(arg1, "^GroundZ:")
        or string.find(arg1, "^Transport coords:")) then
    return
  end
  return original_chat_frame_on_event(event, a2, a3, a4, a5, a6, a7, a8, a9, a10)
end
