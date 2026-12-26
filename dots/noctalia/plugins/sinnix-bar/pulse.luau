--!nonstrict
local snapshot = noctalia.state.get("sinnix-bar.overview") or {}

local function limit(provider)
  if provider.stale then return "?" end
  local least = nil
  for _, window in ipairs(provider.windows or {}) do
    if not least or window.remaining < least.remaining then least = window end
  end
  return least and (least.remaining .. "%") or "—"
end

function onClick()
  noctalia.togglePanel("sinity/sinnix-bar:overview")
end

function onRightClick()
  noctalia.runAsync("noctalia msg panel-open launcher '/k '")
end

function update()
  local usage = snapshot.usage or {}
  local host, archive, capture = snapshot.host or {}, snapshot.archive or {}, snapshot.capture or {}
  local codex, claude = usage.codex or {}, usage.claude or {}
  local work = snapshot.work or {}
  local waiting = (work.attention or 0) + (work.failures or 0)
  local warning = not work.owners or not work.jobs or work.partial
  local tint = if waiting > 0 or warning then "error" else "primary"
  local tooltip = {
    "Sinnix   ·   Super + I",
    work.owners and (work.working .. "/" .. #work.owners .. " active   ·   " .. (work.attention or 0) .. " need attention") or "Owners unavailable",
    (work.attention or 0) > 0 and work.owners and work.owners[1].title or "Super + W   ·   Find work",
    work.jobs and (work.running .. " running   ·   " .. work.queued .. " waiting" .. (work.partial and " (partial)" or "")) or "Jobs unavailable",
    (work.failures or 0) .. " failed in 15m   ·   Q = queued   ·   C = Codex   ·   A = Claude",
    snapshot.resources or "Pressure unavailable",
    "Observed   " .. (snapshot.time or "—"),
    "Codex   " .. (codex.summary or "—"),
    "Claude   " .. (claude.summary or "—"),
    "Polylogue   " .. (archive.summary or "—"),
    "Sinex   " .. (capture.summary or "—"),
    "System   " .. (host.summary or "—"),
    "Right click   ·   Search shortcuts   ·   Super + /",
  }
  barWidget.setTooltip(table.concat(tooltip, "\n"))
  barWidget.render(ui.row({ gap = 7, align = "center" }, {
    ui.glyph({ name = waiting > 0 and "bell" or "activity", color = tint }),
    ui.label({ text = (work.owners and (work.working .. "/" .. #work.owners) or "?")
      .. (waiting > 0 and (" !" .. waiting) or "")
      .. (work.jobs and (" Q" .. work.queued .. (work.partial and "+" or "")) or " Q?"), color = tint, fontWeight = "bold" }),
    ui.label({ text = "C " .. limit(codex), color = codex.stale and "error" or "on_surface" }),
    ui.label({ text = "A " .. limit(claude), color = claude.stale and "error" or "on_surface" }),
  }))
end

noctalia.state.watch("sinnix-bar.overview", function(value)
  snapshot = value or {}
  update()
end)
