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
  local waiting = archive.waiting or 0
  local warning = host.alert or archive.alert or capture.alert
  local tint = if waiting > 0 or warning then "error" else "primary"
  local tooltip = {
    "Sinnix   ·   Super + I",
    (archive.working or "—") .. " working   ·   " .. waiting .. " waiting",
    "Codex   " .. (codex.summary or "—") .. " left",
    "Claude   " .. (claude.summary or "—") .. " left",
    "Polylogue   " .. (archive.summary or "—"),
    "Sinex   " .. (capture.summary or "—"),
    "System   " .. (host.summary or "—"),
    "Right click   ·   Search shortcuts   ·   Super + /",
  }
  barWidget.setTooltip(table.concat(tooltip, "\n"))
  barWidget.render(ui.row({ gap = 7, align = "center" }, {
    ui.glyph({ name = waiting > 0 and "bell" or "activity", color = tint }),
    ui.label({ text = waiting > 0 and (waiting .. " waiting") or tostring(archive.working or "—"), color = tint, fontWeight = "bold" }),
    ui.label({ text = "Codex " .. limit(codex), color = "on_surface" }),
    ui.label({ text = "Claude " .. limit(claude), color = "on_surface" }),
  }))
end

noctalia.state.watch("sinnix-bar.overview", function(value)
  snapshot = value or {}
  update()
end)
