-- Host stubs for running the Sinnix launcher providers under plain Luau.
RESULTS = {}
COMMANDS = {}
PENDING = {}
FILES = {}
noctalia = {
  expandPath = function(path) return (path:gsub("^~", "/home/fixture")) end,
  readFile = function(path) return FILES[path] end,
  runAsync = function(command, onResult)
    -- The host refuses commands past its concurrency limit.
    if REFUSE then return false end
    table.insert(COMMANDS, command)
    if onResult then table.insert(PENDING, onResult) end
    return true
  end,
  json = {
    decode = function(text) return DECODE and DECODE(text) or nil end,
  },
  string = { trim = function(text) return (text:gsub("^%s+", ""):gsub("%s+$", "")) end },
}
launcher = {
  setResults = function(query, rows) table.insert(RESULTS, { query = query, rows = rows }) end,
}
function check(condition, message)
  if not condition then error(message, 2) end
end
