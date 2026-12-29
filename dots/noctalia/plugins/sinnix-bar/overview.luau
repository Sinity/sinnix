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

for _, key in ipairs({"sinnix-bar.checking", "sinnix-bar.looking"}) do
  noctalia.state.watch(key, function()
    if open then render() end
  end)
end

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
local filter = ""
-- The shell fills a field only when it creates it, so an emptied one is new.
local field = 0
local review = false
local selected
local level -- of the hosted sessions, or nil for all that are open
local function selectPage(name, alertsOnly)
  offset, filter, review, level = 1, "", alertsOnly == true, nil
  field += 1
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
      label((data.stale and "Stale · " or "") .. (data.time or "Reading…"), data.stale and "error" or "on_surface_variant", 14),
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
        tab(nil, "Overview"), tab("Work", "Owners"), tab("Jobs", "Jobs"), tab("Runs", "Runs"),
        tab("Cloud", "Cloud"), tab("Quota", "Quota"), tab("Health", "Health"), tab("Links", "Links"),
      }),
      label(data.stale and "STALE" or data.time or "No reading", data.stale and "error" or "on_surface_variant", 15),
      action("Refresh", "Update local readings", refresh),
    }),
    content,
  })
end

local function openWork(id)
  panel.close()
  if not noctalia.runAsync({"sinnix-desktop-session", "work", id}) then
    noctalia.notifyError("Could not open work")
  end
end

local function dispatch(row)
  if data.stale or not row.id or row.id == "" then return end
  openWork(row.id)
end

local function matches(text)
  text = text:lower()
  for word in filter:lower():gmatch("%S+") do
    if not text:find(word, 1, true) then return false end
  end
  return true
end

local function link(row, owner)
  if data.stale then return label("Stale", "error", 15) end
  if not row.id or row.id == "" then return label("Unverified", "on_surface_variant", 15) end
  return action(owner and "Watch" or "Logs",
    (owner and "Read only · Ctrl-b d to detach" or "Open this attempt") .. "\n" .. row.subtitle,
    function() dispatch(row) end)
end

local function entry(row, owner, compact)
  local limit = compact and 34 or 76
  local actions = {link(row, owner)}
  if owner and row.job and row.job ~= "" and not data.stale then
    table.insert(actions, 1, action("Job logs", row.waiting, {"sinnix-desktop-session", "work", row.job}))
  end
  if owner and not compact and row.tasks and #row.tasks > 1 then
    table.insert(actions, 1, action(#row.tasks .. " tasks", table.concat(row.tasks, "\n"), function()
      page = "Tasks"
      selected = row.id
      render()
    end))
  end
  local title = short(row.title, compact and (row.job and 21 or 29) or (row.job and 47 or 58))
  if not owner and row.operation and row.phase then
    title = if compact then short(row.operation, 29) else short(row.operation, 46) .. " · " .. row.phase
  end
  local rows = {
    line({label(title, row.alert and "error" or "primary", 17), ui.row({gap = 6}, actions)}),
  }
  if owner then
    table.insert(rows, label(short(row.assignment or row.subtitle, limit + 4), "on_surface", 16))
    if compact and row.waiting then table.insert(rows, label(short(row.waiting, limit + 4), "primary", 15)) end
  end
  local activity = (owner or (compact and row.phase == "running")) and row.progress or row.subtitle
  if compact and not owner and row.phase ~= "running" then
    activity = row.phase == "waiting" and row.reason or ((row.phase or "?") .. " · " .. (row.reason or activity))
  end
  if not compact and not owner and row.phase == "running" and row.progress and row.subtitle:sub(-#row.progress) == row.progress then
    activity = row.progress .. "   ·   " .. row.subtitle:sub(1, -(#row.progress + 1)):gsub(" · $", "")
  end
  if not compact and row.waiting then activity = row.waiting .. "   ·   " .. activity end
  table.insert(rows, label(short(activity, compact and 38 or 80), "on_surface", 16))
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
  if results then
    local ordered = {}
    for _, failed in ipairs({true, false}) do
      for _, row in ipairs(items) do
        if (row.recent_failure == true) == failed then table.insert(ordered, row) end
      end
    end
    items = ordered
  end
  local total = #items
  if filter ~= "" or review then
    local found = {}
    for _, row in ipairs(items) do
      local text = table.concat({row.title, row.subtitle or "", row.state or "", row.waiting or ""}, " ")
      if (not review or row.alert) and matches(text) then table.insert(found, row) end
    end
    items = found
  end
  local size = owners and 3 or 4
  local pages = math.max(1, math.ceil(#items / size))
  offset = math.clamp(offset, 1, pages)
  local function move(n)
    offset = (offset - 1 + n) % pages + 1
    render()
  end
  local title = owners and (work.owners and total .. " owners" or "Owners unavailable")
    or (results and ("Recent results   ·   " .. (work.omitted or 0) .. " omitted") or jobsTitle(work))
  local controls = { label(title, "primary", 17) }
  if owners and work.owners and (review or (work.attention or 0) > 0) then
    table.insert(controls, action(review and "Show all" or (work.attention .. " to review"), "Toggle owners needing attention", function()
      review, offset = not review, 1
      render()
    end, review and "primary" or "outline"))
  end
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
  if #items == 0 then
    local empty = if owners then (work.owners and "No owners" or "Owners unavailable · Refresh to retry")
      elseif not work.jobs then "Jobs unavailable · Refresh to retry"
      elseif results then "No recent results" else "No active jobs"
    table.insert(rows, label(total > 0 and "No matches" or empty))
  end
  for i = (offset - 1) * size + 1, math.min(offset * size, #items) do
    table.insert(rows, card({entry(items[i], owners)}))
  end
  if total > 0 or filter ~= "" or review then
    local unique = #items == 1 and items[1]
    local ready = unique and unique.id and unique.id ~= "" and not data.stale
    table.insert(rows, line({
      ui.input({
        key = (review and "find-review" or "find-" .. page) .. field, width = 560, focus = true, value = filter,
        placeholder = owners and "Filter by owner, task or state" or "Filter by job, owner or phase",
        onChange = function(value)
          filter, offset = value, 1
          render()
        end,
        onSubmit = function()
          if ready then dispatch(unique) end
        end,
      }),
      label(ready and (owners and "Enter to watch" or "Enter for logs") or (#items .. " of " .. total), "primary", 15),
      action("Clear", "Reset filters", function() selectPage(page) end),
    }))
  end
  return ui.column({ gap = 8 }, rows)
end

local function allowance(name, item)
  item = item or {}
  local least
  for _, window in ipairs(item.windows or {}) do least = math.min(least or 100, window.remaining) end
  local text = item.stale and (item.summary or "Stale") or least and (least .. "%") or (item.summary or "Unknown")
  return label(name .. "  " .. text, (not least or item.stale or least <= 10) and "error" or "primary", 16)
end

local function pressure(r)
  return ui.row({ gap = 18, align = "center" }, {
    label("Stalls · 10s", "on_surface_variant", 15),
    label("CPU " .. (r.cpu or "?") .. "%", "on_surface", 16),
    label("RAM " .. (r.memory or "?") .. "%", (r.memory or 0) >= 10 and "error" or "on_surface", 16),
    label("I/O " .. (r.io or "?") .. "%", "on_surface", 16),
  })
end

local function resources()
  local r = data.metrics or {}
  local issues = {}
  for _, name in ipairs({"System", "Polylogue", "Sinex"}) do
    local item = data[sources[name].key]
    if not item or item.alert ~= false then table.insert(issues, name) end
  end
  local health = label("Checks clear", "primary", 16)
  if data.stale then
    health = label("Last read " .. (data.time or "unknown"), "error", 16)
  elseif #issues == 1 then
    local name = issues[1]
    local item = data[sources[name].key]
    health = ui.row({ gap = 10, align = "center" }, {
      label(short(item and item.summary or "Unavailable", 24), "error", 16),
      tab(name, name),
    })
  elseif #issues > 1 then
    health = label("Check " .. table.concat(issues, " / "), "error", 16)
  end
  return card({
    line({
      label("RAM   " .. (r.MemAvailable or "?") .. " available", "on_surface", 17),
      label("Free   NVMe " .. (r.fast or "?") .. "   Realm " .. (r.realm or "?"), "on_surface", 16),
      page == "Health" and tab(nil, "Overview") or tab("Health", "Health"),
    }),
    line({pressure(r), health}),
  })
end

local function runPage()
  local runs = data.runs or {}
  local rows = {}
  for _, row in ipairs(runs.rows or {}) do
    local children = {label(short(row.title, 64), row.alert and "error" or "primary", 17)}
    if row.invocation and row.invocation:match("^%x+$") and not data.stale then
      table.insert(children, action("Journal", "Only this invocation",
        {"kitty", "--hold", "journalctl", "--user", "_SYSTEMD_INVOCATION_ID=" .. row.invocation}))
    end
    table.insert(rows, card({line(children), label(row.subtitle, "on_surface", 16)}))
  end
  if #rows == 0 then table.insert(rows, label(runs.rows and "No transient runs" or "Runs unavailable · Refresh to retry")) end
  return ui.column({gap = 12}, {
    label("Transient user services   ·   " .. (runs.running or "?") .. " running   ·   Exited runs have stopped", "primary", 17),
    ui.scroll({key = "runs", height = 340, gap = 10}, rows),
  })
end

-- Hosted sessions, from receipts on this machine. Drawing them asks nobody, and
-- their numbers never join those of local owners and jobs.
local LEVELS = {
  { id = "act", one = "needs you", many = "need you", color = "error" },
  { id = "review", one = "to review", many = "to review", color = "primary" },
  { id = "unknown", one = "unknown", many = "unknown", color = "on_surface" },
  { id = "working", one = "working", many = "working", color = "primary" },
  { id = "settled", one = "settled", many = "settled", color = "on_surface_variant" },
}

-- How many matches are drawn. The filters look at every row before this.
local DRAWN = 40

local function counted(kind, n)
  return n .. " " .. (n == 1 and kind.one or kind.many)
end

-- A snapshot that began before a session was marked still shows the old level.
local marked = {}
local function settle()
  local cloud = data.cloud or {}
  for _, row in ipairs(cloud.rows or {}) do
    if row.level ~= "settled" and marked[row.id] == row.mark then
      cloud.counts[row.level] -= 1
      cloud.counts.settled += 1
      row.level = "settled"
    end
  end
end

local function markSeen(row)
  local function done(result)
    if result.exitCode == 0 then
      marked[row.id] = row.mark
      settle()
    else
      noctalia.notifyError("Not marked as seen", short(result.stderr or "AgentCTL did not start", 200))
    end
    refresh()
    if open then render() end
  end
  local receipt = row.id:gsub("^cloud:", "")
  if not noctalia.runAsync({"agentctl", "cloud", "ack", receipt, "--mark", row.mark}, done) then done({exitCode = 1}) end
end

local function hostedRow(row)
  local color
  for _, kind in ipairs(LEVELS) do
    if kind.id == row.level then color = kind.color end
  end
  local buttons = {
    action(row.open and "Open" or "Record", row.open or "What AgentCTL recorded", function() openWork(row.id) end),
  }
  if row.link then
    table.insert(buttons, 1, action(row.link.label, row.link.url, {"sinnix-chrome", "--app=" .. row.link.url}))
  end
  if row.level ~= "settled" and row.level ~= "working" then
    table.insert(buttons, action("Seen", "Hide it until something new is recorded", function() markSeen(row) end))
  end
  return ui.column({ key = row.id, gap = 4, padding = 12, radius = 14, fill = "surface_container" }, {
    line({
      ui.row({ gap = 12, align = "center" }, {
        label(short(row.title, 40), color, 17),
        label(row.provider .. " · " .. row.began, "on_surface_variant", 15),
      }),
      ui.row({ gap = 6 }, buttons),
    }),
    line({
      ui.label({ text = row.text, color = "on_surface", fontSize = 16, maxWidth = 730, maxLines = 2 }),
      label(row.age, "on_surface", 15),
    }),
    line({
      ui.label({ text = row.facts, color = "on_surface_variant", fontSize = 14, maxWidth = row.log and 705 or 840, maxLines = 2 }),
      -- A label cannot explain itself, so this is a button.
      row.log and action("log " .. row.log.state, row.log.text .. "\nClick for the record.",
        {"kitty", "--hold", "agentctl", "cloud", "show", (row.id:gsub("^cloud:", ""))}, "ghost"),
    }),
  })
end

local function cloudPage(cloud)
  if not cloud.rows then return label("Hosted sessions unavailable · Refresh to retry") end
  local kinds = {}
  for _, kind in ipairs(LEVELS) do
    local n, chosen = cloud.counts[kind.id] or 0, level == kind.id
    if n > 0 or chosen then
      table.insert(kinds, action(counted(kind, n), chosen and "Show every open session" or "Show only these", function()
        level = if chosen then nil else kind.id
        render()
      end, chosen and "primary" or "outline"))
    end
  end
  if #kinds == 0 then table.insert(kinds, label("No hosted sessions recorded", "primary", 17)) end
  local looking, looked = noctalia.state.get("sinnix-bar.looking"), noctalia.state.get("sinnix-bar.looked")
  local note = label("As recorded on this machine. Look now asks Codex and GitHub once and sends no message.", "on_surface_variant", 15)
  if looking then
    note = label("Asking Codex and GitHub. This can take two minutes.", "primary", 15)
  elseif looked then
    note = label("Look at " .. looked.time .. "   ·   " .. looked.text, looked.alert and "error" or "on_surface_variant", 15)
  end
  local rows, found, behind = {}, {}, {}
  if cloud.unreadable > 0 then
    table.insert(rows, label(cloud.unreadable .. " receipts cannot be read. agentctl cloud list names them.", "error", 16))
  end
  local function listed(id) return if level then id == level else id ~= "settled" end
  for _, row in ipairs(cloud.rows) do
    local log = row.log and "log " .. row.log.state or ""
    if matches(table.concat({row.title, row.provider, row.text, row.facts, log}, " ")) then
      if listed(row.level) then table.insert(found, row) end
      if listed(row.level) and #found <= DRAWN then
        table.insert(rows, hostedRow(row))
      else
        behind[row.level] = (behind[row.level] or 0) + 1
      end
    end
  end
  -- A limit or a filter may hide a match, but never without its number.
  local scope, known, unread, hidden = 0, 0, 0, {}
  for _, kind in ipairs(LEVELS) do
    local n, all, left = behind[kind.id] or 0, cloud.counts[kind.id] or 0, cloud.omitted[kind.id] or 0
    known += all
    if listed(kind.id) then scope += all end
    if filter ~= "" then unread += left elseif listed(kind.id) then n += left else n = 0 end
    if n > 0 then table.insert(hidden, counted(kind, n)) end
  end
  if unread > 0 then table.insert(hidden, unread .. " not searched") end
  if #found == 0 and (filter ~= "" or scope == 0) then
    table.insert(rows, label(filter ~= "" and (#hidden > 0 and "No match in this list" or "No matches")
      or level and "None left" or known > 0 and "Nothing is open"
      or "Start one with agentctl cloud codex or claude, or add one with cloud adopt."))
  end
  local parts = {
    line({
      ui.row({ gap = 6 }, kinds),
      action(looking and "Looking…" or "Look now", "Open Codex threads and read GitHub, once.\nNo message, no checkout.", function()
        noctalia.state.set("sinnix-bar.look", true)
      end, looking and "outline" or "primary"),
    }),
    note,
    -- The column gives the height: a list alone grows with its rows.
    ui.column({ height = #hidden > 0 and 266 or 306 }, { ui.scroll({ key = "cloud", flexGrow = 1, gap = 8 }, rows) }),
  }
  if #hidden > 0 then
    local list = {"kitty", "--hold", "agentctl", "cloud", "list", "--limit", "0"}
    if level and filter == "" then
      table.insert(list, "--level")
      table.insert(list, level)
    end
    table.insert(parts, line({
      label("Not shown here   ·   " .. table.concat(hidden, "   ·   "), "on_surface", 15),
      action("Full list", table.concat(list, " ", 3), list),
    }))
  end
  local unique = #found == 1 and found[1]
  table.insert(parts, line({
    ui.input({
      key = "find-cloud" .. field, width = 560, focus = true, value = filter,
      placeholder = "Filter by project, provider, branch or state",
      onChange = function(value)
        filter = value
        render()
      end,
      onSubmit = function()
        if unique then openWork(unique.id) end
      end,
    }),
    label(unique and "Enter to open" or (#found .. " of " .. scope), "primary", 15),
    action("Clear", "Reset filters", function() selectPage(page) end),
  }))
  return ui.column({ gap = 8 }, parts)
end

local function hostedLine(cloud)
  local parts = {}
  for _, kind in ipairs(LEVELS) do
    local n = kind.id ~= "settled" and (cloud.counts or {})[kind.id] or 0
    if n > 0 and #parts < 2 then table.insert(parts, counted(kind, n)) end
  end
  local text = not cloud.rows and "Hosted unavailable" or #parts > 0 and "Hosted  " .. table.concat(parts, " · ") or "No hosted session open"
  local urgent = cloud.counts and cloud.counts.act > 0
  return line({
    label(text, (not cloud.rows or urgent) and "error" or "on_surface", 16),
    tab("Cloud", "Cloud"),
  })
end

local function home(work, usage)
  local people = {}
  -- Keep one active assignment visible even when the queue starts with several alerts.
  local owners = work.owners or {}
  local second = owners[2]
  local waiting
  for i, row in ipairs(owners) do
    if row.waiting and not waiting then waiting = row end
    if i > 1 and (row.state or ""):find("^working") and not (second.state or ""):find("^working") then second = row end
  end
  for _, row in ipairs({owners[1], second}) do
    table.insert(people, card({entry(row, true, true)}))
  end
  if #people == 0 then table.insert(people, label(work.owners and "No current assignments" or "Refresh to retry owner lookup")) end
  local live, failed
  for _, row in ipairs(work.jobs or {}) do
    if row.recent_failure and not failed then failed = row end
    if not row.terminal and (not live or live.phase ~= "running") then live = row end
  end
  local count = work.owners and ((work.working or 0) .. "/" .. #work.owners .. " working") or "Owners unavailable"
  local alerts = work.attention or 0
  local runs = data.runs or {}
  local jobs = {
    line({label(jobsTitle(work), "on_surface", 16), tab("Jobs", "Jobs")}),
    live and entry(live, false, true) or label(work.jobs and "No active jobs" or "Refresh to retry job lookup"),
    line({label("Recent results", "on_surface", 16),
      tab("Results", failed and (work.failures .. " failed in 15m") or "Results")}),
    line({label("Systemd   " .. (runs.running or "?") .. " running", "on_surface", 16), tab("Runs", "Runs")}),
  }
  if waiting and waiting ~= owners[1] and waiting ~= second then
    local wait = {label(short(waiting.waiting, 27), "primary", 16)}
    if waiting.job and waiting.job ~= "" and not data.stale then
      local task = waiting.job:match("^job:(%d+):")
      table.insert(wait, action(task and ("Logs #" .. task) or "Job logs", waiting.title, {"sinnix-desktop-session", "work", waiting.job}))
    end
    table.insert(jobs, 3, line(wait))
  end
  if failed then
    table.insert(jobs, 2, line({
      label("Failed  " .. short(failed.operation or failed.title, 22), "error", 17),
      link(failed, false),
    }))
  end
  return ui.column({gap = 12}, {
    resources(),
    ui.row({gap = 16}, {
      ui.column({width = 430, gap = 10}, {
        line({label(count, "on_surface", 19), alerts > 0 and action(alerts .. " to review", "Only owners needing attention", function()
          selectPage("Work", true)
        end, "primary") or tab("Work", "Owners")}),
        ui.column({height = 232}, {ui.scroll({key = "preview", flexGrow = 1, gap = 10}, people)}),
        hostedLine(data.cloud or {}),
      }),
      ui.column({width = 430, gap = 10}, {
        card(jobs),
        line({allowance("Codex", usage.codex), allowance("Claude", usage.claude), tab("Quota", "Quota left")}),
      }),
    }),
  })
end

render = function()
  local work, usage = data.work or {}, data.usage or {}
  if page == "Runs" then panel.render(frame(runPage())) return end
  if page == "Cloud" then panel.render(frame(cloudPage(data.cloud or {}))) return end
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
      resources(),
      label("Total RAM   " .. ((data.metrics or {}).MemTotal or "?") .. "     Root free   " .. ((data.metrics or {}).root or "?"), "on_surface", 16),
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
  offset, filter, review, level = 1, "", false, nil
  page = if context == "Ask" or context == "Work" or context == "Jobs" or context == "Runs" or context == "Cloud" or context == "Quota" or context == "Health" or sources[context] then context else nil
  question, answer, request = "", {}, nil
  open = true
  data = noctalia.state.get("sinnix-bar.overview") or {}
  settle()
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
  settle()
  if open then render() end
end)
