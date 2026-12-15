--!nonstrict
-- Declared Sinnix actions. Each is reversible: nothing here reboots, stops
-- work or changes configuration.

ACTIONS = {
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
