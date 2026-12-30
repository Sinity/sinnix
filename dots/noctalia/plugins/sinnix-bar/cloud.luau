--!nonstrict
-- Hosted sessions have a sign of their own: the numbers beside it count owners
-- and jobs of this machine. It is hidden while no session is open.
local snapshot = noctalia.state.get("sinnix-bar.overview") or {}

function onClick()
  noctalia.runAsync({"noctalia", "msg", "panel-toggle", "sinity/sinnix-bar:overview", "Cloud"})
end

function update()
  local cloud = snapshot.cloud
  local counts = (cloud or {}).counts
  local act, review, unknown, working = 0, 0, 0, 0
  if counts then act, review, unknown, working = counts.act, counts.review, counts.unknown, counts.working end
  barWidget.setVisible(cloud ~= nil and (not counts or act + review + unknown + working > 0))
  if not cloud then return end
  local known = counts and not snapshot.stale
  local text = {}
  if not known then table.insert(text, "?") end
  if known and act > 0 then table.insert(text, "!" .. act) end
  if known and review > 0 then table.insert(text, review .. " review") end
  local first = (cloud.rows or {})[1]
  barWidget.setTooltip(table.concat({
    "Hosted sessions   ·   as recorded on this machine",
    not counts and "Unavailable" or act .. " need you   ·   " .. review .. " to review",
    not counts and "" or unknown .. " unknown   ·   " .. working .. " working",
    act > 0 and first and (first.title .. "   ·   " .. first.age) or "Click   ·   Cloud page",
  }, "\n"))
  local tint = if act > 0 or not known then "error" elseif review > 0 then "primary" else "on_surface_variant"
  local children = { ui.glyph({ name = "cloud", color = tint }) }
  if #text > 0 then
    table.insert(children, ui.label({ text = table.concat(text, "  "), color = "on_surface", fontWeight = "bold" }))
  end
  barWidget.render(ui.row({ gap = 6, align = "center" }, children))
end

noctalia.state.watch("sinnix-bar.overview", function(value)
  snapshot = value or {}
  update()
end)
