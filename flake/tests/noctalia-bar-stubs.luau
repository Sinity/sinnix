-- Host stubs for running the Sinnix bar panel under plain Luau. A control is a
-- table with its kind, properties and children, so a case can read the page.
STATE = {}
WATCHERS = {}
COMMANDS = {}
SHOWN = nil
noctalia = {
  state = {
    get = function(key) return STATE[key] end,
    set = function(key, value)
      STATE[key] = value
      for _, watcher in WATCHERS[key] or {} do watcher(value) end
    end,
    watch = function(key, watcher)
      WATCHERS[key] = WATCHERS[key] or {}
      table.insert(WATCHERS[key], watcher)
    end,
  },
  runAsync = function(command, onResult)
    table.insert(COMMANDS, { command = command, done = onResult })
    return true
  end,
  notifyError = function() end,
  json = { decode = function() return nil end },
}
ui = setmetatable({}, {
  __index = function(_, kind)
    return function(props, children)
      -- The shell ignores this height, and the list grows off the panel.
      check(kind ~= "scroll" or not props.height, "only a column can limit a scroll list")
      return { kind = kind, props = props or {}, children = children or {} }
    end
  end,
})
panel = { render = function(tree) SHOWN = tree end, close = function() end }
function check(condition, message)
  if not condition then error(message, 2) end
end
