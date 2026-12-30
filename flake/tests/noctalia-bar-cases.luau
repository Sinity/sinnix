-- Appended after the panel: opens its Cloud page on made-up snapshots. A filter
-- must never say that nothing is there while a match is hidden.
local LEVEL_IDS = { "act", "review", "unknown", "working", "settled" }

local function snapshot(groups, omitted)
  local cloud = { rows = {}, counts = {}, omitted = {}, unreadable = 0 }
  for _, id in LEVEL_IDS do
    local names = groups[id] or {}
    cloud.omitted[id] = (omitted or {})[id] or 0
    cloud.counts[id] = #names + cloud.omitted[id]
    for i, name in names do
      table.insert(cloud.rows, {
        id = "cloud:" .. id .. i, provider = "Codex", title = name, level = id, text = "As recorded.",
        age = "1m ago", began = "started 1h ago", facts = "turn ended", mark = "m",
      })
    end
  end
  return cloud
end

local function many(prefix, n)
  local names = {}
  for i = 1, n do names[i] = prefix .. " " .. i end
  return names
end

-- Every visible text, and the controls of one kind.
local function walk(tree, visit)
  visit(tree)
  for _, child in tree.children do walk(child, visit) end
end
local function reads(words)
  local found = false
  walk(SHOWN, function(one)
    if (one.props.text or ""):find(words, 1, true) then found = true end
  end)
  return found
end
local function button(words)
  local found
  walk(SHOWN, function(one)
    if one.kind == "button" and one.props.text == words then found = found or one end
  end)
  check(found, "no button " .. words)
  return found
end
local function cards()
  local n = 0
  walk(SHOWN, function(one)
    if (one.props.key or ""):find("^cloud:") then n += 1 end
  end)
  return n
end
local function field()
  local found
  walk(SHOWN, function(one)
    if (one.props.key or ""):find("^find%-cloud") then found = one end
  end)
  return found.props
end
local function type(text) field().onChange(text) end
local function show(groups, omitted)
  STATE["sinnix-bar.overview"] = { cloud = snapshot(groups, omitted), time = "10:00" }
  onOpen("Cloud")
end

-- 40 urgent sessions must not hide the one to review.
show({ act = many("urgent", 40), review = { "atlas parser" } })
check(cards() == 40, "the drawn rows are limited")
check(reads("Not shown here   ·   1 to review"), "the hidden one is counted")
check(reads("40") and button("40 need you"), "counts cover every session")
button("1 to review").props.onClick()
check(cards() == 1 and reads("atlas parser"), "the level filter finds what was not drawn")
check(not reads("Nothing is open") and not reads("None left") and not reads("Not shown here"), "nothing false is said")
check(reads("Enter to open"), "a single match can be opened")

-- The text filter looks behind the drawn rows as well.
show({ act = many("urgent", 40), review = { "atlas parser" } })
type("PARSER atlas")
check(cards() == 1 and reads("atlas parser") and not reads("No match"), "the text filter finds it")
-- The shell shows a new value only in a new field.
local before = field().key
button("Clear").props.onClick()
check(field().key ~= before and field().value == "" and cards() == 40, "Clear also empties the field")
type("no such thing")
check(cards() == 0 and reads("No matches") and not reads("Not shown here"), "a true absence is said plainly")

-- Settled sessions are not in the open list, and a filter still counts them.
show({ act = { "urgent" }, settled = many("old parser", 45) })
check(cards() == 1 and not reads("Not shown here"), "settled ones are left out of the open list on purpose")
type("parser")
check(cards() == 0 and reads("No match in this list") and reads("45 settled"), "matches of another level are named")
type("")
button("45 settled").props.onClick()
check(cards() == 40 and reads("Not shown here   ·   5 settled"), "the drawn settled rows are limited")
check(reads("45 of 45"), "all of them match")
type("parser 45")
check(cards() == 1 and reads("old parser 45"), "a settled one behind the limit is found")

-- A snapshot that is itself cut says how many it left out.
show({ act = many("urgent", 3), review = many("ready", 2) }, { act = 7, review = 1, settled = 9 })
check(reads("Not shown here   ·   7 need you   ·   1 to review"), "the cut is counted by level")
check(reads("5 of 13"), "and in the total")
button("10 need you").props.onClick()
check(reads("Not shown here   ·   7 need you"), "one level counts only its own")
button("Full list").props.onClick()
local list = table.concat(COMMANDS[#COMMANDS].command, " ")
check(list == "kitty --hold agentctl cloud list --limit 0 --level act", list)
type("nowhere")
check(reads("No match in this list") and reads("17 not searched"), "an unsearched row is no absence")
button("Full list").props.onClick()
list = table.concat(COMMANDS[#COMMANDS].command, " ")
check(list == "kitty --hold agentctl cloud list --limit 0", list)

-- What is known of the log stands on the row, and the filter finds it.
show({ act = { "kept", "cut", "never read" } })
check(not reads("log "), "before the first capture nothing is said of logs")
for i, state in { "captured", "partial" } do
  STATE["sinnix-bar.overview"].cloud.rows[i].log = { state = state, text = "Why it is so." }
end
type("log partial")
check(cards() == 1 and reads("cut") and not reads("kept"), "the filter finds the state of a log")
check(button("log partial").props.tooltip:find("Why it is so.", 1, true), "it says why")
button("log partial").props.onClick()
list = table.concat(COMMANDS[#COMMANDS].command, " ")
check(list == "kitty --hold agentctl cloud show act2", list)

-- Empty for three different reasons.
show({ settled = { "old" } })
check(reads("Nothing is open"), "only settled ones are known")
show({})
check(reads("No hosted sessions recorded") and reads("agentctl cloud codex"), "none is known")
show({ review = { "atlas parser" }, working = { "atlas lexer" } })
button("1 to review").props.onClick()
button("Seen").props.onClick()
COMMANDS[#COMMANDS].done({ exitCode = 0 })
check(reads("None left") and not reads("Nothing is open"), "another level still has one")
print("cloud page ok")

-- Every other page draws, with lists that can scroll.
STATE["sinnix-bar.overview"].work = {
  owners = { { id = "owner:a", title = "release", subtitle = "atlas", tasks = { "first", "second" } } },
}
onOpen("Work")
button("2 tasks").props.onClick()
check(reads("first") and reads("second"), "an owner's tasks are listed")
for _, name in { "Overview", "Jobs", "Runs", "Quota", "Health", "System" } do
  onOpen(name)
  local lists = 0
  walk(SHOWN, function(one)
    if one.kind == "scroll" then lists += 1 end
  end)
  check(lists == (name == "Jobs" and 0 or 1), name .. " has " .. lists .. " lists")
end
print("other pages ok")
