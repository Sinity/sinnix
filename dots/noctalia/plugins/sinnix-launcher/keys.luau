--!nonstrict
-- Read the compositor, including dynamically added bindings. Never replay a
-- dispatcher from a search result: the list also includes destructive keys.
local modifiers = { {64, "Super"}, {4, "Ctrl"}, {8, "Alt"}, {1, "Shift"} }
local labels = { slash = "/", Return = "Enter", ["mouse:272"] = "Left click", ["mouse:273"] = "Right click" }

local function chord(bind)
  local parts = {}
  for _, mod in modifiers do
    if math.floor(bind.modmask / mod[1]) % 2 == 1 then table.insert(parts, mod[2]) end
  end
  local key = bind.key
  if key == "" then key = "code:" .. bind.keycode end
  table.insert(parts, labels[key] or key)
  return table.concat(parts, " + ")
end

local function render(query, bindings)
  local rows = {}
  for _, bind in bindings do
    local keys = chord(bind)
    local title = bind.description ~= "" and bind.description or bind.dispatcher
    if bind.submap and bind.submap ~= "" then title = bind.submap .. " · " .. title end
    local text = (keys .. " " .. title .. " " .. bind.key):lower()
    local matches = true
    for term in query:lower():gmatch("%S+") do
      if not text:find(term, 1, true) then matches = false break end
    end
    if matches then
      table.insert(rows, { id = keys, title = title, subtitle = keys .. "    ·    Enter copies shortcut", glyph = "keyboard" })
    end
  end
  launcher.setResults(query, rows)
end

local latest = ""
local pending = false
function onQuery(query)
  latest = query
  if pending then return end
  pending = true
  local function finish(result)
    pending = false
    local bindings = result.exitCode == 0 and noctalia.json.decode(result.stdout)
    if type(bindings) == "table" then
      render(latest, bindings)
    else
      launcher.setResults(latest, { { id = "", title = "Shortcuts unavailable", subtitle = result.stderr } })
    end
  end
  if noctalia.runAsync("hyprctl binds -j", finish) == false then
    finish({exitCode = 1, stderr = "Could not read Hyprland bindings"})
  end
end

function onActivate(id)
  if id ~= "" then
    noctalia.runAsync("noctalia msg clipboard-copy '" .. id:gsub("'", "'\\''") .. "'")
  end
end
