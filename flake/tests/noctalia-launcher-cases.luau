-- Appended after a provider: exercises its pure parts and its callbacks.
local provider = PROVIDER
if provider == "browser" then
  print(historySql("rust 50% o'brien"))
  FILES["/home/fixture/.config/chrome-ws/Default/Bookmarks"] = "BOOKMARKS"
  DECODE = function(text)
    if text == "BOOKMARKS" then
      return { roots = { bookmark_bar = { children = {
        { type = "url", name = "Rust book", url = "https://doc.rust-lang.org/book/" },
        { type = "folder", children = { { type = "url", name = "rust", url = "https://rust.test/" } } },
        { type = "url", name = "Other", url = "https://other.test/" },
      } } } }
    end
    return nil
  end
  onQuery("rust")
  local first = RESULTS[1].rows
  check(#first == 2, "two bookmark matches")
  check(first[1].title == "rust", "the exact bookmark title ranks first")
  -- A slower answer to an older query must not replace a newer list.
  onQuery("other")
  check(#PENDING == 1, "one History read at a time")
  PENDING[1]({ exitCode = 0, stdout = "", stderr = "", timedOut = false })
  check(#RESULTS == 2, "stale history answer was dropped")
  check(#PENDING == 2, "the newest waiting query is read next")
  PENDING[2]({ exitCode = 1, stdout = "", stderr = "locked", timedOut = false })
  check(RESULTS[3].rows[#RESULTS[3].rows].title == "History unavailable", "a failed read is visible")
  -- Rapid typing: one read in flight, then only the newest query is read.
  for _, typed in { "r", "ru", "rus", "rust" } do onQuery(typed) end
  check(#PENDING == 3, "typing during a read starts no command")
  PENDING[3]({ exitCode = 0, stdout = "", stderr = "", timedOut = false })
  check(#PENDING == 4 and COMMANDS[#COMMANDS]:find("%rust%", 1, true), "the last typed query is read")
  PENDING[4]({ exitCode = 0, stdout = "", stderr = "", timedOut = false })
  check(RESULTS[#RESULTS].query == "rust" and #RESULTS[#RESULTS].rows == 2, "the last query is answered")
  REFUSE = true
  onQuery("rust")
  REFUSE = false
  check(RESULTS[#RESULTS].rows[#RESULTS[#RESULTS].rows].title == "History unavailable", "a refused read is visible")
  onActivate("u:https://a.test/?q='x'")
  check(COMMANDS[#COMMANDS] == "sinnix-chrome --app='https://a.test/?q='\\''x'\\'''", COMMANDS[#COMMANDS])
elseif provider == "projects" then
  local listed = {
    { id = "sinnix", display_name = "Sinnix", root = "/fixture/sin nix" },
    { id = "other", display_name = "Other", root = "/fixture/other" },
  }
  local rows = projectRows("sin", listed)
  check(#rows == 4, "terminal, agent, editor and files for one project")
  check(launchCommand(rows[1].id) == "kitty --directory '/fixture/sin nix'", launchCommand(rows[1].id))
  check(launchCommand(rows[2].id) == "kitty --directory '/fixture/sin nix' claude", "agent")
  check(launchCommand(rows[3].id) == "kitty --directory '/fixture/sin nix' nvim .", "editor")
  check(launchCommand(rows[4].id) == "skwir '/fixture/sin nix'", "files")
  check(#projectRows("skwir sin", listed) == 1, "filter by destination and project")
  check(launchCommand("x:/fixture") == nil, "unknown kind")
  DECODE = function() return { projects = listed } end
  REFUSE = true
  onQuery("sin")
  REFUSE = false
  check(RESULTS[#RESULTS].rows[1].title == "Projects unavailable", "a refused read is visible")
  -- Rapid typing: one list read, answered for the last typed query.
  for _, typed in { "s", "si", "sin", "other" } do onQuery(typed) end
  check(#PENDING == 1, "typing during a read starts no command")
  PENDING[1]({ exitCode = 0, stdout = "fixture" })
  check(RESULTS[#RESULTS].query == "other" and #RESULTS[#RESULTS].rows == 4, "the last query is answered")
  onQuery("sinnix")
  check(#PENDING == 1 and RESULTS[#RESULTS].query == "sinnix", "a fresh list answers without a command")
  print("projects ok")
elseif provider == "keys" then
  DECODE = function()
    return {
      {key = "slash", modmask = 64, description = "Search shortcuts"},
      {key = "E", modmask = 65, description = "Browse Downloads in Skwir"},
      {key = "F9", modmask = 0, description = "Stop jobs"},
    }
  end
  onQuery("")
  onQuery("shift skwir")
  check(#PENDING == 1, "one live inventory")
  PENDING[1]({exitCode = 0, stdout = "fixture"})
  local rows = RESULTS[1].rows
  check(#rows == 1 and rows[1].id == "Super + Shift + E", "filter across description and key")
  onQuery("/")
  PENDING[2]({exitCode = 0, stdout = "fixture"})
  check(RESULTS[2].rows[1].id == "Super + /", "slash label")
  onActivate("F9")
  check(COMMANDS[3] == "noctalia msg clipboard-copy 'F9'", "copy without executing")
  onQuery("")
  PENDING[3]({exitCode = 1, stderr = "offline"})
  check(RESULTS[3].rows[1].id == "", "failed read is visible")
elseif provider == "work" then
  DECODE = function() return { { id = "job:7:fixture:2", title = "build" } } end
  onQuery("old")
  onQuery("build")
  check(#PENDING == 1, "filters share one inventory")
  PENDING[1]({exitCode = 0, stdout = "fixture"})
  check(#RESULTS == 1 and RESULTS[1].query == "build", "only latest filter rendered")
  onActivate(RESULTS[1].rows[1].id)
  check(COMMANDS[2] == "sinnix-desktop-session work job:7:fixture:2", "exact attempt")
  onQuery("")
  PENDING[1]({exitCode = 1})
  check(#RESULTS == 1, "old reply dropped during next read")
  PENDING[2]({exitCode = 1})
  check(RESULTS[2].rows[1].title == "Work unavailable", "missing source")
elseif provider == "actions" then
  check(#actionRows("") == #ACTIONS, "empty query lists every action")
  check(#actionRows("agent browser") == 1, "word search")
  check(actionRows("hosted claude")[1].id == "cloud", "hosted sessions have a page")
  for _, action in ACTIONS do
    check(not action.command:find("reboot") and not action.command:find("poweroff"), "actions stay reversible")
  end
  print("actions ok")
end
