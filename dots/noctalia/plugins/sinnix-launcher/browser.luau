--!nonstrict
-- Browser history and bookmarks from the shared Chrome profile.
--
-- Source: Chrome's own files, which stay the permanent record; nothing here
-- keeps an index. History is read through an immutable read-only snapshot
-- (Chrome holds its lock), at most HISTORY_LIMIT rows per query. Bookmarks
-- are decoded at most once per BOOKMARK_TTL seconds. Every result matches
-- every query word in its title or URL; exact title or URL matches come
-- first, then visit count, then recency, so usage orders but never hides a
-- match. Enter opens the URL as a Chrome app window, which Hyprland groups
-- as its own client.

local PROFILE = noctalia.expandPath("~/.config/chrome-ws/Default")
local HISTORY_LIMIT = 40
local BOOKMARK_TTL = 60

local function quote(value: string): string
  return "'" .. value:gsub("'", "'\\''") .. "'"
end

local function words(query: string): { string }
  local found = {}
  for word in query:lower():gmatch("%S+") do
    table.insert(found, word)
  end
  return found
end

local function matches(terms: { string }, haystack: string): boolean
  local lowered = haystack:lower()
  for _, term in terms do
    if not lowered:find(term, 1, true) then
      return false
    end
  end
  return true
end

-- One SQL string literal; LIKE wildcards in the query are literal.
local function literal(value: string): string
  return "'" .. value:gsub("'", "''") .. "'"
end

local function likeTerm(term: string): string
  return literal("%" .. term:gsub("[\\%%_]", "\\%0") .. "%")
end

function historySql(query: string): string
  local terms = words(query)
  local exact = literal(noctalia.string.trim(query):lower())
  local filters = {}
  for _, term in terms do
    local pattern = likeTerm(term)
    table.insert(
      filters,
      "(lower(url) LIKE " .. pattern .. " ESCAPE '\\' OR lower(title) LIKE " .. pattern .. " ESCAPE '\\')"
    )
  end
  local where = if #filters > 0 then " WHERE " .. table.concat(filters, " AND ") else ""
  return "SELECT url, title, visit_count FROM urls"
    .. where
    .. " ORDER BY (lower(url) = " .. exact .. " OR lower(title) = " .. exact .. ") DESC,"
    .. " visit_count DESC, last_visit_time DESC LIMIT " .. HISTORY_LIMIT
end

local bookmarks = nil
local bookmarksReadAt = -BOOKMARK_TTL

local function collect(node, into)
  if type(node) ~= "table" then
    return
  end
  if node.type == "url" and type(node.url) == "string" then
    table.insert(into, { title = node.name or node.url, url = node.url })
  end
  for _, child in node.children or {} do
    collect(child, into)
  end
end

local function readBookmarks()
  if bookmarks and os.time() - bookmarksReadAt < BOOKMARK_TTL then
    return bookmarks
  end
  local raw = noctalia.readFile(PROFILE .. "/Bookmarks")
  local parsed = raw and noctalia.json.decode(raw)
  local found = {}
  if type(parsed) == "table" and type(parsed.roots) == "table" then
    for _, root in parsed.roots do
      collect(root, found)
    end
  end
  bookmarks, bookmarksReadAt = found, os.time()
  return found
end

function bookmarkRows(query: string)
  local terms = words(query)
  local exact = noctalia.string.trim(query):lower()
  local rows = {}
  for _, mark in readBookmarks() do
    if matches(terms, mark.title .. " " .. mark.url) then
      local isExact = exact ~= "" and (mark.title:lower() == exact or mark.url:lower() == exact)
      local row = { id = "u:" .. mark.url, title = mark.title, subtitle = mark.url, glyph = "bookmark", category = "Bookmarks" }
      if isExact then
        table.insert(rows, 1, row)
      else
        table.insert(rows, row)
      end
    end
  end
  return rows
end

-- One History read at a time: the host refuses a ninth concurrent command,
-- and a refused read would leave the newest query without history. A query
-- typed during a read waits for it; only the newest waiting query is read.
local waiting = nil
local reading = false

local function readHistory()
  if reading or waiting == nil then
    return
  end
  local query = waiting
  waiting = nil
  reading = true
  local database = "file:" .. PROFILE .. "/History?immutable=1&mode=ro"
  local function finish(result)
    reading = false
    -- A newer query owns the list; read its history instead.
    if waiting == nil then
      local visits = result.exitCode == 0 and not result.timedOut and noctalia.json.decode(result.stdout)
      local merged = bookmarkRows(query)
      if type(visits) == "table" then
        for _, visit in visits do
          table.insert(merged, {
            id = "u:" .. visit.url,
            title = if visit.title and visit.title ~= "" then visit.title else visit.url,
            subtitle = visit.url,
            badge = tostring(visit.visit_count or 0),
            glyph = "history",
            category = "History",
          })
        end
      elseif result.stdout == "" and result.exitCode == 0 then
        -- sqlite3 prints nothing for no rows.
      else
        table.insert(merged, { id = "", title = "History unavailable", subtitle = result.stderr, glyph = "alert-triangle" })
      end
      launcher.setResults(query, merged)
    end
    readHistory()
  end
  local command = "sqlite3 -json " .. quote(database) .. " " .. quote(historySql(query))
  if noctalia.runAsync(command, finish, 3000) == false then
    finish({ exitCode = 1, stdout = "", stderr = "Could not start sqlite3", timedOut = false })
  end
end

function onQuery(query)
  waiting = query
  launcher.setResults(query, bookmarkRows(query))
  readHistory()
end

function onActivate(id)
  if id:sub(1, 2) ~= "u:" then
    return
  end
  noctalia.runAsync("sinnix-chrome --app=" .. quote(id:sub(3)))
end
