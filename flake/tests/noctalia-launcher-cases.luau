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
  PENDING[1]({ exitCode = 0, stdout = "", stderr = "", timedOut = false })
  check(#RESULTS == 2, "stale history answer was dropped")
  PENDING[2]({ exitCode = 1, stdout = "", stderr = "locked", timedOut = false })
  check(RESULTS[3].rows[#RESULTS[3].rows].title == "History unavailable", "a failed read is visible")
  onActivate("u:https://a.test/?q='x'")
  check(COMMANDS[#COMMANDS] == "sinnix-chrome --app='https://a.test/?q='\\''x'\\'''", COMMANDS[#COMMANDS])
elseif provider == "projects" then
  local listed = {
    { id = "sinnix", display_name = "Sinnix", root = "/fixture/sin nix" },
    { id = "other", display_name = "Other", root = "/fixture/other" },
  }
  local rows = projectRows("sin", listed)
  check(#rows == 3, "terminal, agent and editor for one project")
  check(launchCommand(rows[1].id) == "kitty --directory '/fixture/sin nix'", launchCommand(rows[1].id))
  check(launchCommand(rows[2].id) == "kitty --directory '/fixture/sin nix' claude", "agent")
  check(launchCommand(rows[3].id) == "kitty --directory '/fixture/sin nix' nvim .", "editor")
  check(launchCommand("x:/fixture") == nil, "unknown kind")
  print("projects ok")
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
  for _, action in ACTIONS do
    check(not action.command:find("reboot") and not action.command:find("poweroff"), "actions stay reversible")
  end
  print("actions ok")
end
