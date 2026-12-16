--!nonstrict
local generation = 0
local command = "sinnix-desktop-session work"

function onQuery(query)
  generation += 1
  local mine = generation
  noctalia.runAsync(command, function(result)
    if mine ~= generation then return end
    local source = result.exitCode == 0 and noctalia.json.decode(result.stdout)
    local rows = {}
    if type(source) ~= "table" then
      table.insert(rows, { id = "", title = "Work unavailable", subtitle = result.stderr or "No response" })
    else
      for _, row in source do
        local text = (row.title .. " " .. (row.subtitle or "")):lower()
        local matches = true
        for word in query:lower():gmatch("%S+") do
          if not text:find(word, 1, true) then matches = false break end
        end
        if matches or row.id == "" then table.insert(rows, row) end
      end
    end
    launcher.setResults(query, rows)
  end)
end

function onActivate(id)
  if id:match("^[%w_.:-]+$") then
    noctalia.runAsync(command .. " " .. id)
  end
end
