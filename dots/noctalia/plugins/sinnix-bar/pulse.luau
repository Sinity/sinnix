--!nonstrict
local snapshot = noctalia.state.get("sinnix-bar.overview") or {}

local function limit(provider)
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
  local waiting = work.attention or 0
  local warning = not work.owners or not work.jobs
  local tint = if waiting > 0 or warning then "error" else "primary"
  local tooltip = {
    "Sinnix   ·   Super + I",
    work.owners and (work.working .. "/" .. #work.owners .. " active   ·   " .. waiting .. " need attention") or "Owners unavailable",
    waiting > 0 and work.owners[1].title or "Super + W   ·   Find work",
    work.jobs and (work.running .. " running   ·   " .. work.queued .. " waiting" .. (work.partial and " (partial)" or "")) or "Jobs unavailable",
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
    ui.label({ text = waiting > 0 and (waiting .. (waiting == 1 and " alert" or " alerts")) or (work.owners and (work.working .. "/" .. #work.owners) or "—"), color = tint, fontWeight = "bold" }),
    ui.label({ text = "Codex " .. limit(codex), color = "on_surface" }),
    ui.label({ text = "Claude " .. limit(claude), color = "on_surface" }),
  }))
end

noctalia.state.watch("sinnix-bar.overview", function(value)
  snapshot = value or {}
  update()
end)
