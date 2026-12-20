--!nonstrict
-- Project checkouts from AgentCTL's declared projects.
--
-- Source: `agentctl project list --json`, re-read at most once per
-- PROJECT_TTL seconds. Each matching project offers a terminal, an agent
-- (Claude Code), an editor and Skwir, all started in the project's checkout root.

local PROJECT_TTL = 60
local projects = nil
local projectsReadAt = -PROJECT_TTL

local function quote(value: string): string
  return "'" .. value:gsub("'", "'\\''") .. "'"
end

local function matches(query: string, haystack: string): boolean
  local lowered = haystack:lower()
  for term in query:lower():gmatch("%S+") do
    if not lowered:find(term, 1, true) then
      return false
    end
  end
  return true
end

local KINDS = {
  { key = "t", label = "Terminal", glyph = "terminal", program = "" },
  { key = "a", label = "Agent", glyph = "robot", program = " claude" },
  { key = "e", label = "Editor", glyph = "code", program = " nvim ." },
  { key = "f", label = "Files", glyph = "folder" },
}

function projectRows(query: string, listed)
  local rows = {}
  for _, project in listed do
    local root = project.root
    if type(root) == "string" then
      local name = (project.id or "") .. " " .. (project.display_name or "") .. " " .. root
      for _, kind in KINDS do
        if not matches(query, name .. " " .. kind.label .. (kind.key == "f" and " skwir" or "")) then
          continue
        end
        table.insert(rows, {
          id = kind.key .. ":" .. root,
          title = (project.display_name or project.id) .. " - " .. kind.label,
          subtitle = root,
          glyph = kind.glyph,
          category = kind.label,
        })
      end
    end
  end
  return rows
end

function launchCommand(id: string): string?
  local key, root = id:match("^(%a):(.+)$")
  for _, kind in KINDS do
    if kind.key == key then
      if key == "f" then return "skwir " .. quote(root) end
      return "kitty --directory " .. quote(root) .. kind.program
    end
  end
  return nil
end

-- One list read at a time: the host refuses a ninth concurrent command, and a
-- refused read would leave the newest query without an answer. Every answer
-- is rendered for the latest query.
local latest = ""
local reading = false

function onQuery(query)
  latest = query
  if projects and os.time() - projectsReadAt < PROJECT_TTL then
    launcher.setResults(query, projectRows(query, projects))
    return
  end
  if reading then
    return
  end
  reading = true
  local function finish(result)
    reading = false
    local parsed = result.exitCode == 0 and noctalia.json.decode(result.stdout)
    if type(parsed) == "table" and type(parsed.projects) == "table" then
      projects, projectsReadAt = parsed.projects, os.time()
    end
    if projectsReadAt + PROJECT_TTL <= os.time() then
      launcher.setResults(latest, {
        { id = "", title = "Projects unavailable", subtitle = result.stderr, glyph = "alert-triangle" },
      })
      return
    end
    launcher.setResults(latest, projectRows(latest, projects))
  end
  if noctalia.runAsync("agentctl project list --json", finish, 10000) == false then
    finish({ exitCode = 1, stderr = "Could not start agentctl" })
  end
end

function onActivate(id)
  local command = launchCommand(id)
  if command then
    noctalia.runAsync(command)
  end
end
