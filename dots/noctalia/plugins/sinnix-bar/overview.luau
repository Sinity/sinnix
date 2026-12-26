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
  return ui.column({ gap = 7, padding = 12, radius = 14, fill = "surface_container" }, children)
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
    if not reading or not reading.claude or string.find(reading.claude.detail, "Refresh failed", 1, true) then
      noctalia.notifyError("Claude refresh failed. Showing local readings.")
    end
    refresh()
    if open then render() end
  end
  if not noctalia.runAsync("sinnix-allowance --refresh", done, 8000) then done({exitCode = 1}) end
end

local function grantLabel(provider)
  local reading = (noctalia.state.get("sinnix-bar.grants") or {})[provider]
  if not reading then return label("No grant reading", "on_surface_variant", 14) end
  local suffix = if reading.stale then " · stale " else " · "
  return label(reading.value .. suffix .. reading.time, reading.stale and "error" or "primary", 14)
end

local function readGrants()
  noctalia.state.set("sinnix-bar.check-grants", not noctalia.state.get("sinnix-bar.check-grants"))
end

noctalia.state.watch("sinnix-bar.checking", function()
  if open then render() end
end)

local function attempt(provider)
  local result = (api.attempts or {})[provider]
  if not result then return label("No recent result seen", "on_surface_variant", 14) end
  return label(result.label, result.ok and "on_surface_variant" or "error", 14)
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
      progress = least / 100, width = 390, height = 5, radius = 3,
      fill = least <= 10 and "error" or "primary",
    }))
  end
  for text in (item.detail or "Waiting for data"):gmatch("[^\n]+") do
    table.insert(rows, label(text, text:find("Observed") and "on_surface_variant" or "on_surface", 15))
  end
  return ui.column({ gap = 3 }, rows)
end

local sources = {
  System = { key = "host", cmd = "sinnix status" },
  Polylogue = { key = "archive", cmd = "polylogue status" },
  Sinex = { key = "capture", cmd = "sinnix-overview sinex" },
}
local page = nil
local offset = 1
local selected
local function selectPage(name)
  offset = 1
  page = name
  if name == "Quota" then readApi() end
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
    label("Only Ask sends your text and public shortcut labels.", "on_surface_variant", 15),
    label("OpenRouter · Gemini Decision 2 · metered and logged locally", "on_surface_variant", 15),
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
    ui.scroll({ key = source.key, height = 285, gap = 9 }, rows),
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
      label(item.detail or "No current reading", "on_surface_variant", 15),
    }),
    action("Details", "Inspect " .. name, function() selectPage(name) end),
  })
end

local function short(text, n)
  text = (text or "Unavailable"):gsub("%s+", " ")
  local cut = utf8.offset(text, n + 1)
  return cut and cut <= #text and (text:sub(1, cut - 1) .. "…") or text
end

local function tab(name, title)
  return action(title, nil, function() selectPage(name) end, page == name and "primary" or "outline")
end

local function frame(content)
  return ui.column({ gap = 14, padding = 18 }, {
    line({
      launcher("Work  /w", "w", "Super + W   ·   Find work and terminals"),
      ui.row({ gap = 6 }, {
        tab(nil, "Overview"), tab("Work", "Owners"), tab("Jobs", "Jobs"),
        tab("Quota", "Quota"), tab("Health", "Health"), tab("Links", "Links"),
      }),
      label(data.time or "No reading", "on_surface_variant", 15),
      action("Refresh", "Update local readings", refresh),
    }),
    content,
  })
end

local function link(row, owner)
  if not row.id or row.id == "" then return label("Unverified", "on_surface_variant", 15) end
  return action(owner and "Watch" or "Logs",
    (owner and "Read only · Ctrl-b d to detach" or "Open this attempt") .. "\n" .. row.subtitle,
    { "sinnix-desktop-session", "work", row.id })
end

local function entry(row, owner, compact)
  local limit = compact and 34 or 76
  local actions = {link(row, owner)}
  if owner and not compact and row.tasks and #row.tasks > 1 then
    table.insert(actions, 1, action(#row.tasks .. " tasks", table.concat(row.tasks, "\n"), function()
      page = "Tasks"
      selected = row.id
      render()
    end))
  end
  local rows = {
    line({ label(short(row.title, compact and 29 or 60), row.alert and "error" or "primary", 17), ui.row({gap = 6}, actions) }),
  }
  if owner then
    table.insert(rows, label(short(row.assignment or row.subtitle, limit + 4), "on_surface", 16))
    if compact and row.waiting then table.insert(rows, label(short(row.waiting, limit + 4), "primary", 15)) end
  end
  local activity = row.progress or row.subtitle
  if not compact and row.waiting then activity ..= "   ·   " .. row.waiting end
  table.insert(rows, label(short(activity, limit + 6), "on_surface_variant", 15))
  return ui.column({ gap = 3 }, rows)
end

local function jobsTitle(work)
  if not work.jobs then return "Jobs unavailable" end
  if work.partial then return "Partial · " .. work.running .. " run / " .. work.queued .. " wait" end
  return (work.running or 0) .. " running  ·  " .. (work.queued or 0) .. " waiting"
end

local function workPage(work)
  local owners = page == "Work"
  local results = page == "Results"
  local items = {}
  if owners then
    items = work.owners or {}
  else
    for _, job in ipairs(work.jobs or {}) do
      if job.terminal == results then table.insert(items, job) end
    end
  end
  local size = owners and 3 or 4
  local pages = math.max(1, math.ceil(#items / size))
  offset = math.clamp(offset, 1, pages)
  local function move(n)
    offset = (offset - 1 + n) % pages + 1
    render()
  end
  local title = owners and (work.owners and #items .. " owners   ·   Quiet after 5 min" or "Owners unavailable")
    or (results and ("Recent results   ·   " .. (work.omitted or 0) .. " omitted") or jobsTitle(work))
  local controls = { label(title, "primary", 17) }
  if not owners and work.jobs then
    table.insert(controls, results and tab("Jobs", "Active jobs") or tab("Results", "Recent results"))
  end
  if pages > 1 then
    table.insert(controls, ui.row({ gap = 12, align = "center" }, {
      action("Previous", "Wrap to the last page", function() move(-1) end),
      label(offset .. " / " .. pages, "on_surface", 16),
      action("Next", "Wrap to the first page", function() move(1) end),
    }))
  end
  local rows = {line(controls)}
  for i = (offset - 1) * size + 1, math.min(offset * size, #items) do
    table.insert(rows, card({entry(items[i], owners)}))
  end
  return ui.column({ gap = 10 }, rows)
end

local function allowance(name, item)
  item = item or {}
  local least
  for _, window in ipairs(item.windows or {}) do least = math.min(least or 100, window.remaining) end
  local text = item.stale and (item.summary or "Stale") or least and (least .. "%") or (item.summary or "Unknown")
  return label(name .. "  " .. text, (not least or item.stale or least <= 10) and "error" or "primary", 16)
end

local function home(work, usage)
  local people, featured = {}, nil
  for i, row in ipairs(work.owners or {}) do
    if i > 3 then break end
    table.insert(people, entry(row, true, true))
  end
  if #people == 0 then table.insert(people, label(work.owners and "No current assignments" or "Try Refresh or open Work to retry.")) end
  for _, row in ipairs(work.jobs or {}) do
    if row.recent_failure then featured = row break end
    if not featured and not row.terminal then featured = row end
  end
  featured = featured or (work.jobs or {})[1]
  local latest
  for _, row in ipairs(work.jobs or {}) do
    if row.terminal and row ~= featured then latest = row break end
  end
  local health = {}
  for _, name in ipairs({"System", "Polylogue", "Sinex"}) do
    local item = data[sources[name].key]
    if not item or item.alert ~= false then table.insert(health, name) end
  end
  local count = work.owners and ((work.working or 0) .. " of " .. #work.owners .. " active") or "Owners unavailable"
  local alerts = work.attention or 0
  return ui.row({ gap = 16 }, {
    ui.column({ width = 430, gap = 10 }, {
      line({label(count, "on_surface", 20), tab("Work", alerts > 0 and (alerts .. (alerts == 1 and " needs attention" or " need attention")) or "All owners")}),
      ui.scroll({key = "preview", height = 338, gap = 14}, people),
    }),
    ui.column({ width = 430, gap = 12 }, {
      card({
        line({label(jobsTitle(work), "on_surface", work.partial and 14 or 17), tab((work.failures or 0) > 0 and "Results" or "Jobs", (work.failures or 0) > 0 and (work.failures .. " failed <15m") or "All jobs")}),
        featured and entry(featured, false, true) or label(work.jobs and "No jobs" or "No reading"),
        latest and line({label(short(latest.title, 29), latest.alert and "error" or "primary", 15), tab("Results", "Recent")}) or tab("Results", "Recent results"),
      }),
      card({
        line({label("Quota left", "on_surface", 18), tab("Quota", "Usage & credits")}),
        line({allowance("Codex", usage.codex), allowance("Claude", usage.claude)}),
      }),
      card({
        line({label(#health == 0 and "All clear" or (#health == 1 and health[1] .. " needs review" or table.concat(health, " · ")), #health == 0 and "primary" or "error", 16), tab("Health", "Health")}),
        label((data.resources or "Pressure unavailable"):gsub("   ·   stalled %(10s%)   ", "  ·  stalls over 10s\n"), "on_surface", 15),
      }),
    }),
  })
end

render = function()
  local work, usage = data.work or {}, data.usage or {}
  if page == "Work" or page == "Jobs" or page == "Results" then panel.render(frame(workPage(work))) return end
  if page == "Tasks" then
    local rows = {action("Back to owners", nil, function() page = "Work" render() end)}
    local found = false
    for _, row in ipairs(work.owners or {}) do
      if row.id == selected then
        found = true
        table.insert(rows, line({label(short(row.title, 68), "primary", 17), link(row, true)}))
        for _, task in ipairs(row.tasks or {}) do
          table.insert(rows, label(short(task, 84), "on_surface", 16))
        end
      end
    end
    if not found then table.insert(rows, label("Owner no longer listed")) end
    panel.render(frame(ui.scroll({key = selected, height = 390, gap = 14}, rows)))
    return
  end
  if page == "Links" then
    panel.render(frame(ui.column({gap = 24}, {
      label("Shortcuts", "primary", 20),
      line({
      launcher("Super + W   Find work", "w", "Filter owners, jobs and terminals"),
      launcher("Keys   /k", "k", "Search live shortcuts"),
      launcher("Projects   /p", "p", "Browse in Skwir or open a terminal"),
      launcher("History   /b", "b", "Chrome history and bookmarks"),
      launcher("Actions   /s", "s", "Search desktop actions"),
      tab("Ask", "How do I…"),
    }),
      label("Super + I   Overview       Super + E   Files       Super + /   Keys       Super + Shift + /   Searches", "on_surface_variant", 14),
    })))
    return
  end
  if page == "Ask" then panel.render(finder()) return end
  if sources[page] then panel.render(details(page)) return end
  if page == "Health" then
    panel.render(frame(ui.scroll({key = page, height = 390, gap = 12}, {
      label(data.resources or "Pressure unavailable", "primary", 17),
      card({statusRow("System", data.host)}),
      card({statusRow("Polylogue", data.archive)}),
      card({statusRow("Sinex", data.capture)}),
    })))
    return
  end
  if page ~= "Quota" then panel.render(frame(home(work, usage))) return end
  panel.render(frame(ui.scroll({key = page, height = 390, gap = 12}, {
    card({
      line({
        label("Subscription remaining", "on_surface", 18),
        action("Refresh credits", "Read API totals and billing pages", function() readApi() readGrants() end),
        action(refreshing and "Reading…" or "Sync Claude", "Request current Claude usage. Codex updates on turns.", refreshClaude),
      }),
      line({ meter("Codex", usage.codex), meter("Claude", usage.claude) }),
    }),
    card({
      line({
        label("API   ·   " .. (api.period or "Reading local estimates…"), "on_surface_variant", 14),
        label(noctalia.state.get("sinnix-bar.checking") and "Reading grants…" or "Grants · 15 min", "on_surface_variant", 14),
      }),
      line({
        ui.column({ gap = 4 }, {
          action("OpenAI credits", "View grant balance and expiry in billing", "sinnix-chrome --app=https://platform.openai.com/settings/organization/billing/credit-grants"),
          label(api.openai or "—", "on_surface", 15),
          attempt("openai"),
          grantLabel("openai"),
        }),
        ui.column({ gap = 4 }, {
          action("Claude credits", "View grant balance and expiry in billing", "sinnix-chrome --app=https://platform.claude.com/spending/billing"),
          label(api.claude or "—", "on_surface", 15),
          attempt("claude"),
          grantLabel("claude"),
        }),
      }),
    }),
  })))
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
  offset = 1
  page = if context == "Ask" or context == "Work" or context == "Jobs" or context == "Quota" or context == "Health" or sources[context] then context else nil
  question, answer, request = "", {}, nil
  open = true
  data = noctalia.state.get("sinnix-bar.overview") or {}
  render()
  refresh()
  if page == "Quota" then readApi() end
end

function onClose()
  question, answer, request = "", {}, nil
  open = false
end

noctalia.state.watch("sinnix-bar.overview", function(value)
  data = value or {}
  if open then render() end
end)
