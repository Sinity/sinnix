--!nonstrict
local pending = nil
local latest = ""
local command = "sinnix-desktop-session work"

function onQuery(query)
  latest = query
  if pending then return end
  local request = {}
  pending = request
  local function finish(result)
    if pending ~= request then return end
    pending = nil
    -- Inventory is independent of the filter. Apply only the latest query.
    local filter = latest
    local source = result.exitCode == 0 and noctalia.json.decode(result.stdout)
    local rows = {}
    if type(source) ~= "table" then
      table.insert(rows, { id = "", title = "Work unavailable", subtitle = result.stderr or "No response" })
    else
      for _, row in source do
        local text = (row.title .. " " .. (row.subtitle or "")):lower()
        local matches = true
        for word in filter:lower():gmatch("%S+") do
          if not text:find(word, 1, true) then matches = false break end
        end
        if matches or row.id == "" then table.insert(rows, row) end
      end
    end
    launcher.setResults(filter, rows)
  end
  if noctalia.runAsync(command, finish) == false then
    finish({exitCode = 1, stderr = "Could not start Work"})
  end
end

function onActivate(id)
  if id:match("^[%w_.:-]+$") then
    noctalia.runAsync(command .. " " .. id)
  end
end
