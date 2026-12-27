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
  local waiting, failures = work.attention or 0, work.failures or 0
  local r = snapshot.metrics or {}
  local warning = snapshot.stale or not work.owners or not work.jobs or work.partial
  local tint = if waiting > 0 or warning then "error" else "primary"
  local tooltip = {
    snapshot.stale and "Stale readings · Super + I to refresh" or "Sinnix   ·   Super + I",
    work.owners and (work.working .. "/" .. #work.owners .. " owners working   ·   " .. (work.attention or 0) .. " need you") or "Owners unavailable",
    (work.attention or 0) > 0 and work.owners and work.owners[1].title or "Super + W   ·   Find work",
    work.jobs and (work.running .. " running   ·   " .. work.queued .. " waiting" .. (work.partial and " (partial)" or "")) or "Jobs unavailable",
    (work.failures or 0) .. " jobs failed in 15m   ·   Waiting includes queued jobs",
    snapshot.resources or "Pressure unavailable",
    "Free   ·   NVMe " .. (r.fast or "?") .. "   ·   Realm " .. (r.realm or "?"),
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
    ui.label({ text = snapshot.stale and "Stale" or (work.owners and (work.working .. "/" .. #work.owners) or "?")
      .. (waiting > 0 and (" !" .. waiting) or "")
      .. (failures > 0 and ("  " .. failures .. " failed") or "")
      .. (work.jobs and ("  " .. work.queued .. (work.partial and "+" or "") .. " wait") or " Jobs ?"), color = "on_surface", fontWeight = "bold" }),
    ui.column({ gap = 0 }, {
      ui.label({ text = "Codex  " .. (snapshot.stale and "?" or limit(codex)), color = "on_surface", fontSize = 12 }),
      ui.label({ text = "Claude " .. (snapshot.stale and "?" or limit(claude)), color = "on_surface", fontSize = 12 }),
    }),
  }))
end

noctalia.state.watch("sinnix-bar.overview", function(value)
  snapshot = value or {}
  update()
end)
