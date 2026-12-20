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

render = function()
  if page then panel.render(details(page)) return end
  local usage, archive = data.usage or {}, data.archive or {}
  panel.render(ui.column({ gap = 12, padding = 18 }, {
    line({
      label("Sinnix", "primary", 23),
      label("Super + I    ·    " .. (data.time or "Reading…"), "on_surface_variant", 13),
      action("Refresh", "Read the local clients again", function() refresh() readApi() end),
    }),
    card({
      line({
        label("Subscription remaining", "on_surface", 16),
        action(refreshing and "Reading…" or "Sync Claude", "Request current Claude usage. Codex updates on turns.", refreshClaude),
      }),
      line({ meter("Codex", usage.codex), meter("Claude", usage.claude) }),
    }),
    card({
      label("Direct API   ·   " .. (api.period or "Reading local estimates…"), "on_surface_variant", 13),
      line({
        ui.column({ gap = 4 }, {
          action("OpenAI credits", "View grant balance and expiry in billing", "sinnix-chrome --app=https://platform.openai.com/settings/organization/billing/overview"),
          label(api.openai or "—", "on_surface", 13),
          attempt("openai"),
        }),
        ui.column({ gap = 4 }, {
          action("Claude credits", "View grant balance and expiry in billing", "sinnix-chrome --app=https://platform.claude.com/spending/billing"),
          label(api.claude or "—", "on_surface", 13),
          attempt("claude"),
        }),
      }),
    }),
    card({
      statusRow("System", data.host),
      statusRow("Polylogue", archive),
      statusRow("Sinex", data.capture),
    }),
    line({
      label((archive.working or "—") .. " working   ·   " .. (archive.waiting or "—") .. " waiting", "primary", 16),
      launcher("Work   /w", "w", "Return to a terminal or job   ·   Super + W"),
      action("Jobs", "View active AgentCTL jobs", "kitty --hold agentctl job list --active"),
    }),
    line({
      launcher("Keys   /k", "k", "Search live shortcuts   ·   Super + /"),
      launcher("Projects   /p", "p", "Browse in Skwir or open a terminal   ·   Super + P"),
      launcher("History   /b", "b", "Chrome history and bookmarks"),
      launcher("Actions   /s", "s", "Search desktop actions"),
    }),
    label("Super + E   Files     ·     Super + Shift + /   All searches", "on_surface_variant", 13),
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
  page = if sources[context] then context else nil
  open = true
  data = noctalia.state.get("sinnix-bar.overview") or {}
  render()
  refresh()
  readApi()
end

function onClose()
  open = false
end

noctalia.state.watch("sinnix-bar.overview", function(value)
  data = value or {}
  if open then render() end
end)
