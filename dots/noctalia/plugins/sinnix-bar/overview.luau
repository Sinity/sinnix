--!nonstrict
local data = {}
local api = {}
local open = false
local render

local function label(text, color, size)
  return ui.label({ text = text, color = color or "on_surface", fontSize = size or 14 })
end

local function line(children)
  return ui.row({ align = "center", justify = "space_between", gap = 8 }, children)
end

local function card(children)
  return ui.column({ gap = 7, padding = 12, radius = 14, fill = "surface_variant/0.36" }, children)
end

local function action(text, tooltip, command, variant)
  return ui.button({
    text = text, tooltip = tooltip, variant = variant or "outline", controlSize = "sm",
    onClick = function()
      if type(command) == "function" then command() return end
      panel.close()
      if not noctalia.runAsync(command) then noctalia.notifyError("Could not open " .. text) end
    end,
  })
end

local function launcher(text, prefix, hint)
  return action(text, hint, "noctalia msg panel-open launcher '/" .. prefix .. " '")
end

local readApi
local function refresh()
  noctalia.state.set("sinnix-bar.refresh", not noctalia.state.get("sinnix-bar.refresh"))
end

local refreshing = false
local function refreshClaude()
  if refreshing then return end
  refreshing = true
  render()
  local function done(result)
    refreshing = false
    local reading = result.exitCode == 0 and noctalia.json.decode(result.stdout)
    if not reading or string.find(reading.claude.detail, "Refresh failed", 1, true) then
      noctalia.notifyError("Claude refresh failed. Showing local readings.")
    end
    refresh()
    if open then render() end
  end
  if not noctalia.runAsync("sinnix-allowance --refresh", done, 8000) then done({exitCode = 1}) end
end

local function grantLabel(provider)
  local reading = (noctalia.state.get("sinnix-bar.grants") or {})[provider]
  if not reading then return label("No grant reading", "on_surface_variant", 12) end
  local suffix = if reading.stale then " · stale " else " · "
  return label(reading.value .. suffix .. reading.time, reading.stale and "error" or "primary", 12)
end

local function readGrants()
  noctalia.state.set("sinnix-bar.check-grants", not noctalia.state.get("sinnix-bar.check-grants"))
end

noctalia.state.watch("sinnix-bar.checking", function()
  if open then render() end
end)

local function attempt(provider)
  local result = (api.attempts or {})[provider]
  if not result then return label("No recent result seen", "on_surface_variant", 12) end
  return label(result.label, result.ok and "on_surface_variant" or "error", 12)
end

local function meter(name, item)
  item = item or {}
  local rows = { label(name, "primary", 16) }
  local least = nil
  for _, window in ipairs(item.windows or {}) do
    least = math.min(least or 100, window.remaining)
  end
  if least then
    table.insert(rows, ui.progress({
      progress = least / 100, width = 236, height = 5, radius = 3,
      fill = least <= 10 and "error" or "primary",
    }))
  end
  for text in (item.detail or "Waiting for data"):gmatch("[^\n]+") do
    table.insert(rows, label(text, text:find("Observed") and "on_surface_variant" or "on_surface", 13))
  end
  return ui.column({ gap = 3 }, rows)
end

local sources = {
  System = { key = "host", cmd = "sinnix status" },
  Polylogue = { key = "archive", cmd = "polylogue status" },
  Sinex = { key = "capture", cmd = "sinnix-overview sinex" },
}
local page = nil
local function selectPage(name)
  page = name
  render()
end

local question = ""
local answer = {}
local request = nil
local function ask()
  if request or not question:match("%S") then return end
  local mine = {}
  request = mine
  answer = {}
  render()
  local function finish(result)
    if request ~= mine then return end
    request = nil
    answer = (result.exitCode == 0 and noctalia.json.decode(result.stdout)) or { message = "Lookup unavailable" }
    if open then render() end
  end
  if not noctalia.runAsync({ "sinnix-overview", "ask", question }, finish, 12000) then finish({exitCode = 1}) end
end

local function finder()
  local rows = {
    line({
      action("Back", "Return to overview", function() selectPage(nil) end),
      label("Find a shortcut", "primary", 20),
      launcher("Local   /k", "k", "Search offline"),
    }),
    label("Describe what you want to do", "on_surface", 16),
    ui.input({
      key = "goal", value = question, focus = true, placeholder = "Copy words from a picture",
      onChange = function(value)
        question = value
        if request or answer.label or answer.message then request = nil answer = {} render() end
      end,
    }),
    label("Only Ask sends your text and public shortcut labels.", "on_surface_variant", 13),
    label("OpenRouter · Gemini Decision 2 · metered and logged locally", "on_surface_variant", 13),
    action(request and "Looking up…" or "Ask OpenRouter", "Suggest a key without running it", ask, "primary"),
  }
  if answer.label then
    table.insert(rows, card({
      label("Suggested action", "primary", 15),
      label(answer.label, "on_surface", 15),
      action("Show shortcut", "Search active keys. Enter copies the chord.", {
        "noctalia", "msg", "panel-open", "launcher", "/k " .. answer.label,
      }),
    }))
  elseif answer.message then table.insert(rows, label(answer.message)) end
  return ui.column({ gap = 15, padding = 22 }, rows)
end

local function details(name)
  local source = sources[name]
  local item = data[source.key] or {}
  local rows = {}
  for _, text in ipairs(item.lines or {}) do
    table.insert(rows, label(text, "on_surface", 14))
  end
  return ui.column({ gap = 16, padding = 20 }, {
    line({
      action("Back", "Return to the overview", function() selectPage(nil) end),
      label(name, "primary", 22),
      action("Refresh", "Read local status", refresh),
    }),
    card({
      label(item.summary or "Unavailable", "primary", 17),
      label(item.detail or "No reading", "on_surface_variant", 14),
    }),
    line({
      label(data.time or "Reading…", "on_surface_variant", 14),
      action("Full status", source.cmd, "kitty --hold " .. source.cmd, "primary"),
    }),
    ui.scroll({ key = source.key, height = 430, gap = 9 }, rows),
  })
end

local function statusRow(name, item)
  item = item or {}
  return line({
    ui.column({ gap = 3 }, {
      ui.row({ gap = 7, align = "center" }, {
        ui.glyph({ name = item.alert == false and "circle-check" or "alert-circle", color = item.alert and "error" or "primary" }),
        label(name .. "   " .. (item.summary or "Unavailable"), "on_surface", 15),
      }),
      label(item.detail or "No current reading", "on_surface_variant", 13),
    }),
    action("Details", "Inspect " .. name, function() selectPage(name) end),
  })
end

local function workPage()
  local work = data.work or {}
  local rows = {}
  local function section(name)
    table.insert(rows, label(name, "primary", 15))
  end
  local function entry(row, verb)
    local hint = verb == "Watch" and "Read only · Ctrl-b d to detach" or "Open this attempt"
    local content = { ui.column({ gap = 3 }, {
      label(row.title, row.alert and "error" or "on_surface", 15),
      label(row.compact or row.subtitle, "on_surface_variant", 13),
    }) }
    if row.id and row.id ~= "" then
      table.insert(content, action(verb, hint .. "\n" .. row.subtitle, {
        "sinnix-desktop-session", "work", row.id,
      }))
    end
    table.insert(rows, line(content))
  end
  if page == "Work" then
    section(work.owners and ("Owners   ·   " .. #work.owners) or "Owners unavailable")
    for _, row in ipairs(work.owners or {}) do entry(row, "Watch") end
  else
    section(work.jobs and (work.running .. " running   ·   " .. work.queued .. " waiting" .. (work.partial and " (partial)" or "")) or "Jobs unavailable")
    for _, row in ipairs(work.jobs or {}) do
      if not row.terminal then entry(row, "Logs") end
    end
    if work.jobs then
      section("Recent results   ·   " .. work.omitted .. " more jobs in AgentCTL")
      for _, row in ipairs(work.jobs) do
        if row.terminal then entry(row, "Logs") end
      end
    end
  end
  return ui.column({ gap = 12, padding = 18 }, {
    line({
      action("Back", "Return to overview", function() selectPage(nil) end),
      label(data.time or "Unavailable", "primary", 16),
      action(page == "Work" and "Jobs" or "Owners", "Switch work view", function()
        selectPage(page == "Work" and "Jobs" or "Work")
      end),
      launcher("Search  /w", "w", "Filter owners, jobs and terminals"),
      action("Refresh", "Read local status", refresh),
    }),
    label(data.resources or "Pressure unavailable", "on_surface_variant", 13),
    label(page == "Jobs" and "Times show when jobs finished, started or entered the queue." or "Owner times show the last model or tool event. Quiet after 5 min.", "on_surface_variant", 13),
    ui.scroll({ key = page, height = 600, gap = 13 }, rows),
  })
end

render = function()
  if page == "Work" or page == "Jobs" then panel.render(workPage()) return end
  if page == "Ask" then panel.render(finder()) return end
  if page then panel.render(details(page)) return end
  local usage, archive = data.usage or {}, data.archive or {}
  local work = data.work or {}
  local headline = work.owners and (work.working .. "/" .. #work.owners .. " active") or "Owners unavailable"
  if work.attention and work.attention > 0 then headline = work.attention .. (work.attention == 1 and " alert" or " alerts") end
  local jobs = work.jobs and (work.running .. " running   ·   " .. work.queued .. " waiting" .. (work.partial and " (partial)" or "")) or "Jobs unavailable"
  if (work.failures or 0) > 0 then jobs ..= "   ·   " .. work.failures .. " failed <15m" end
  panel.render(ui.column({ gap = 9, padding = 16 }, {
    line({
      label("Sinnix", "primary", 23),
      label("Super + I    ·    " .. (data.time or "Reading…"), "on_surface_variant", 13),
      action("Refresh", "Update local readings and billing pages", function()
        refresh()
        readApi()
        readGrants()
      end),
    }),
    card({
      line({
        label(headline, (work.attention or 0) > 0 and "error" or "primary", 16),
        action(jobs, "Running, waiting and recent job logs", function() selectPage("Jobs") end),
        action("Work", "Owners, claims and job logs", function() selectPage("Work") end, "primary"),
      }),
      label(data.resources or "Pressure unavailable", "on_surface_variant", 13),
    }),
    card({
      line({
        label("Subscription remaining", "on_surface", 16),
        action(refreshing and "Reading…" or "Sync Claude", "Request current Claude usage. Codex updates on turns.", refreshClaude),
      }),
      line({ meter("Codex", usage.codex), meter("Claude", usage.claude) }),
    }),
    card({
      line({
        label("API   ·   " .. (api.period or "Reading local estimates…"), "on_surface_variant", 12),
        label(noctalia.state.get("sinnix-bar.checking") and "Reading grants…" or "Grants · 15 min", "on_surface_variant", 12),
      }),
      line({
        ui.column({ gap = 4 }, {
          action("OpenAI credits", "View grant balance and expiry in billing", "sinnix-chrome --app=https://platform.openai.com/settings/organization/billing/credit-grants"),
          label(api.openai or "—", "on_surface", 13),
          attempt("openai"),
          grantLabel("openai"),
        }),
        ui.column({ gap = 4 }, {
          action("Claude credits", "View grant balance and expiry in billing", "sinnix-chrome --app=https://platform.claude.com/spending/billing"),
          label(api.claude or "—", "on_surface", 13),
          attempt("claude"),
          grantLabel("claude"),
        }),
      }),
    }),
    card({
      statusRow("System", data.host),
      statusRow("Polylogue", archive),
      statusRow("Sinex", data.capture),
    }),
    line({
      launcher("Work   /w", "w", "Find owners, terminals and jobs   ·   Super + W"),
      launcher("Keys   /k", "k", "Search live shortcuts   ·   Super + /"),
      launcher("Projects   /p", "p", "Browse in Skwir or open a terminal   ·   Super + P"),
      launcher("History   /b", "b", "Chrome history and bookmarks"),
      launcher("Actions   /s", "s", "Search desktop actions"),
    }),
    line({
      label("Super + E   Files   ·   Super + Shift + /   Searches", "on_surface_variant", 12),
      action("How do I…", "Optional online shortcut finder", function() selectPage("Ask") end),
    }),
  }))
end

local loading = false
readApi = function()
  if loading then return end
  loading = true
  local function finish(result)
    loading = false
    local totals = result.exitCode == 0 and noctalia.json.decode(result.stdout)
    api = totals or { period = "Local estimates unavailable" }
    if open then render() end
  end
  if not noctalia.runAsync("sinnix-allowance --api", finish, 7000) then finish({exitCode = 1}) end
end

function onOpen(context)
  page = if context == "Ask" or context == "Work" or context == "Jobs" or sources[context] then context else nil
  question, answer, request = "", {}, nil
  open = true
  data = noctalia.state.get("sinnix-bar.overview") or {}
  render()
  refresh()
  readApi()
end

function onClose()
  question, answer, request = "", {}, nil
  open = false
end

noctalia.state.watch("sinnix-bar.overview", function(value)
  data = value or {}
  if open then render() end
end)
