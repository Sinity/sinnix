--!nonstrict
-- Declared Sinnix actions. Each is reversible: nothing here reboots, stops
-- work or changes configuration.

ACTIONS = {
  {
    id = "how",
    title = "How do I… find a shortcut by describing a task",
    subtitle = "Optional OpenRouter lookup   ·   /k for local search",
    glyph = "keyboard",
    command = "noctalia msg panel-open sinity/sinnix-bar:overview Ask",
  },
  {
    id = "overview",
    title = "System health, subscriptions and API credits",
    subtitle = "Super + I   ·   Codex, Claude, quotas, Sinex and Polylogue",
    glyph = "activity",
    command = "noctalia msg panel-open sinity/sinnix-bar:overview",
  },
  {
    id = "cloud",
    title = "Hosted Codex and Claude sessions",
    subtitle = "Cloud   ·   What needs you, pushed work and unknown states",
    glyph = "cloud",
    command = "noctalia msg panel-open sinity/sinnix-bar:overview Cloud",
  },
  {
    id = "capture",
    title = "Inspect Sinex capture and storage",
    subtitle = "Local sources, publication backlog and free space",
    glyph = "database",
    command = "noctalia msg panel-open sinity/sinnix-bar:overview Sinex",
  },
  {
    id = "index",
    title = "Inspect Polylogue indexing",
    subtitle = "Archive counts, unfinished indexing and running sessions",
    glyph = "messages",
    command = "noctalia msg panel-open sinity/sinnix-bar:overview Polylogue",
  },
  {
    id = "system",
    title = "Inspect system health",
    subtitle = "Failed units, mounts and stale checks",
    glyph = "activity",
    command = "noctalia msg panel-open sinity/sinnix-bar:overview System",
  },
  {
    id = "keys",
    title = "Find keyboard shortcuts",
    subtitle = "Super + /   ·   Search Hyprland key bindings",
    glyph = "keyboard",
    command = "noctalia msg panel-open launcher '/k '",
  },
  {
    id = "files",
    title = "Open files in Skwir",
    subtitle = "Super + E   ·   Super + Shift + E for Downloads",
    glyph = "folder",
    command = "uwsm app -- skwir",
  },
  {
    id = "archive",
    title = "Search conversations in Polylogue",
    subtitle = "Local archive   ·   Sessions and messages",
    glyph = "messages",
    command = "sinnix-chrome --app=http://127.0.0.1:8765",
  },
  {
    id = "agent-browser",
    title = "Show or hide the agent browser workspace",
    subtitle = "F7",
    glyph = "browser",
    command = "sinnix-chrome-control toggle-agent-workspace",
  },
  {
    id = "desktop-snapshot",
    title = "Save the desktop session now",
    subtitle = "sinnix-desktop-snapshot.service",
    glyph = "device-floppy",
    command = "systemctl --user start sinnix-desktop-snapshot.service",
  },
  {
    id = "agent-jobs",
    title = "Show active AgentCTL jobs",
    subtitle = "agentctl job list --active",
    glyph = "list-check",
    command = "kitty --hold agentctl job list --active",
  },
}

function actionRows(query: string)
  local rows = {}
  for _, action in ACTIONS do
    local haystack = (action.title .. " " .. action.subtitle):lower()
    local found = true
    for term in query:lower():gmatch("%S+") do
      if not haystack:find(term, 1, true) then
        found = false
        break
      end
    end
    if found then
      table.insert(rows, { id = action.id, title = action.title, subtitle = action.subtitle, glyph = action.glyph })
    end
  end
  return rows
end

function onQuery(query)
  launcher.setResults(query, actionRows(query))
end

function onActivate(id)
  for _, action in ACTIONS do
    if action.id == id then
      noctalia.runAsync(action.command)
      return
    end
  end
end
