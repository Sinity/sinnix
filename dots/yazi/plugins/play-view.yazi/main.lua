-- Snapshot the active view, not the filesystem. This includes recursive
-- search, filters and the exact current sort (including random).
local extensions = {}
for ext in ([[
  mp4 mkv webm mov avi m4v mpg mpeg ts mts m2ts wmv asf flv f4v 3gp 3g2
  ogv rm rmvb vob mxf nut y4m
  mp3 m4a aac flac ogg oga opus wav wma aiff aif alac ape ac3 eac3 mka
  jpg jpeg png gif webp avif bmp tiff tif jxl heic heif
]]):gmatch("%S+") do
	extensions[ext] = true
end

local function media(file)
	local cha, url = file.cha, file.url
	if cha.is_dir or cha.is_orphan or cha.is_fifo or cha.is_sock or cha.is_block or cha.is_char then
		return false
	end
	if not (url.spec.is_regular or url.spec.is_search) or not url.path.is_absolute then
		return false
	end
	local mime = file:mime() or ""
	return mime:match("^video/") ~= nil
		or mime:match("^audio/") ~= nil
		or mime:match("^image/") ~= nil
		or extensions[(url.ext or ""):lower()] == true
end

local snapshot = ya.sync(function()
	local folder = cx.active.current
	local entries, start = {}, nil
	for i = 1, #folder.files do
		local file = folder.files[i]
		if media(file) then
			-- Search-result URLs have a virtual scheme. Their path is the
			-- original absolute filesystem path, with no search prefix.
			if file.is_hovered then
				start = #entries
			end
			entries[#entries + 1] = tostring(file.url.path)
		end
	end
	return entries, start
end)

local function notify(content, level)
	ya.notify { title = "Play current view", content = content, level = level, timeout = 5 }
end

local function uri(path)
	-- M3U is line-oriented. file:// percent encoding also handles embedded
	-- newlines, spaces, #, %, and arbitrary non-ASCII filename bytes.
	return "file://" .. path:gsub("([^%w%-%._~/])", function(c)
		return string.format("%%%02X", c:byte())
	end)
end

return {
	entry = function()
		local paths, start = snapshot()
		if start == nil then
			notify("Hover a playable local media file first.", "warn")
			return
		end
		local lines = { "#EXTM3U" }
		for _, path in ipairs(paths) do
			lines[#lines + 1] = uri(path)
		end
		local child, err = Command("mpv")
			:arg { "--no-terminal", "--shuffle=no", "--playlist=-", "--playlist-start=" .. start }
			:stdin(Command.PIPED)
			:spawn()
		if not child then
			notify(tostring(err), "error")
			return
		end
		local ok, write_err = child:write_all(table.concat(lines, "\n") .. "\n")
		if ok then
			ok, write_err = child:flush()
		end
		if not ok then
			child:start_kill()
			notify(tostring(write_err), "error")
			return
		end
		-- Close the input before waiting: mpv reads the entire playlist once.
		-- This is an async plugin; Yazi stays interactive throughout playback.
		child:wait()
	end,
}
