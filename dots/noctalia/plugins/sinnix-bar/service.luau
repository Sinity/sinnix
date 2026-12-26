--!nonstrict
-- Bar widget probe. Owns the polling so the widgets stay render-only: every few
-- seconds it asks Hyprland which scratch or agent workspaces hold windows. No
-- daemon, no timer unit — this runs inside the shell the widgets already live in.

-- Surface name -> the workspace its verb toggles. These mirror the F8/F6/F7
-- binds: two special scratchpads and the ordinary named agent-browser workspace.
local TARGETS = {
  rawlog = "special:scratch_rawlog",
  weechat = "special:scratch_weechat",
  agentbrowser = "agentbrowser",
}

local polling = false

local function pollScratchpads()
  if polling then return end
  polling = true
  local accepted = noctalia.runAsync("hyprctl -j clients", function(result)
    polling = false
    if result.exitCode ~= 0 or result.timedOut then
      noctalia.state.set("sinnix-bar.scratch", nil)
      return
    end
    local clients = noctalia.json.decode(result.stdout)
    if type(clients) ~= "table" then return end
    local presence = {}
    for name in pairs(TARGETS) do
      presence[name] = false
    end
    for _, client in ipairs(clients) do
      local workspace = type(client) == "table" and type(client.workspace) == "table" and client.workspace.name or nil
      for name, target in pairs(TARGETS) do
        if workspace == target then presence[name] = true end
      end
    end
    noctalia.state.set("sinnix-bar.scratch", presence)
  end, 5000)
  if not accepted then polling = false end
end

noctalia.setUpdateInterval(5000)
pollScratchpads()

local reading = false
local ticks = 0
local function refresh()
  if reading then return end
  reading = true
  ticks = 0
  local function finish(result)
    reading = false
    local value = result.exitCode == 0 and noctalia.json.decode(result.stdout)
    if type(value) ~= "table" or not value.time then
      value = noctalia.state.get("sinnix-bar.overview") or {}
      value.stale = true
    end
    noctalia.state.set("sinnix-bar.overview", value)
  end
  if not noctalia.runAsync("sinnix-overview", finish, 6000) then
    finish({exitCode = 1})
  end
end

noctalia.state.watch("sinnix-bar.refresh", refresh)
refresh()

-- Separate from local status: opening the panel must not start a browser read.
local checking = false
local lastCheck = 0
local function billing()
  if checking then return end
  checking = true
  lastCheck = os.time()
  noctalia.state.set("sinnix-bar.checking", true)
  local function finish(result)
    checking = false
    local fresh = result.exitCode == 0 and noctalia.json.decode(result.stdout) or {}
    local old = noctalia.state.get("sinnix-bar.grants") or {}
    local grants = {}
    for _, name in ipairs({ "openai", "claude" }) do
      local reading = fresh[name]
      if reading and reading.value then
        grants[name] = reading
      elseif old[name] and old[name].value then
        grants[name] = { value = old[name].value, time = old[name].time, stale = true }
      end
    end
    noctalia.state.set("sinnix-bar.grants", grants)
    noctalia.state.set("sinnix-bar.checking", false)
  end
  if not noctalia.runAsync("sinnix-allowance --billing", finish, 90000) then finish({exitCode = 1}) end
end
noctalia.state.watch("sinnix-bar.check-grants", billing)

function update()
  if os.time() - lastCheck >= 900 then billing() end
  pollScratchpads()
  ticks += 1
  if ticks >= 12 then refresh() end
end
