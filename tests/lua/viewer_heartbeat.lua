-- Run from the repository root with the WoW-compatible Lua 5.0 interpreter.
local scripts, messages, now, channel = {}, {}, 0, 1
function CreateFrame()
  return {RegisterEvent=function() end, SetScript=function(_,key,fn) scripts[key]=fn end}
end
function GetTime() return now end
function GetChannelName() return channel end
function UnitName() return nil end
function TargetByName() end
function TargetUnit() end
function ShowNameplates() end
function ShowFriendNameplates() end
DEFAULT_CHAT_FRAME = {AddMessage=function() end}
function JoinChannelByName() end
function SendChatMessage(text, kind)
  if kind=="CHANNEL" then table.insert(messages,text) end
end
SlashCmdList = {}
dofile("client-addons/WowSwarmViewer/WowSwarmViewer.lua")
event="ADDON_LOADED"
arg1="WowSwarmViewer"
scripts.OnEvent()
event="PLAYER_ENTERING_WORLD"
scripts.OnEvent()
function tick(t)
  now=t
  scripts.OnUpdate()
  return messages[table.getn(messages)]
end
assert(tick(1)=="WSV1:HELLO")
assert(tick(11)=="WSV1:HELLO")
assert(table.getn(messages)==2)
event="CHAT_MSG_CHANNEL"
arg1="WSV1:VIEW:5:Alice"
arg2="Viewerbridge"
arg9="WowSwarmViewer"
scripts.OnEvent()
assert(tick(22)=="WSV1:HEARTBEAT")
channel=0
tick(23)
channel=1
assert(tick(24)=="WSV1:HELLO")
print("lost greeting, request and rejoin OK")
