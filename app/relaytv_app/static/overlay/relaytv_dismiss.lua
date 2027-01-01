-- SPDX-License-Identifier: GPL-3.0-only
-- Standalone and external mpv own their pointer; embedded playback uses Qt.
local mp = require "mp"
local opts = {token_file = "", dismiss_url = "", timeout_ms = 3000}
require("mp.options").read_options(opts, "relaytv_dismiss")
if opts.token_file == "" or not opts.dismiss_url:match(
    "^http://127%.0%.0%.1:%d+/x11/overlay/dismiss$") then return end

local timeout = math.max(250, math.min(15000, tonumber(opts.timeout_ms) or 3000)) / 1000
local margin, size = 20, 50
local overlay = mp.create_osd_overlay("ass-events")
overlay.z = 1002
local width, height = 0, 0
local visible, bound, pending = false, false, false
local previous, timer

local function inside(pos)
    return pos and pos.hover ~= false and pos.x >= width - margin - size
        and pos.x < width - margin and pos.y >= margin and pos.y < margin + size
end

local function hide()
    if timer then timer:kill() end
    if bound then mp.remove_key_binding("dismiss") end
    if visible then overlay:remove() end
    visible, bound = false, false
end

local function dismiss()
    if pending or not visible or not inside(mp.get_property_native("mouse-pos")) then return end
    hide()
    local file = io.open(opts.token_file, "rb")
    if not file then return end
    local token = file:read("*a")
    file:close()
    if not token or not token:match("^[%w_-]+$") then return end

    local request = {}
    pending = request
    -- mpv logs subprocess stdin_data at debug level. Let curl (>= 8.3) expand
    -- the validated file so neither argv nor the logged template holds the token.
    mp.command_native_async({
        name = "subprocess", playback_only = false, capture_stdout = true,
        args = {"curl", "-q", "--noproxy", "*", "--silent", "--max-redirs", "0",
            "--max-time", "4", "-X", "POST", "-o", "/dev/null", "-w", "%{http_code}",
            "--variable", "token@" .. opts.token_file, "-K", "-", opts.dismiss_url},
        stdin_data = 'expand-header = "X-RelayTV-Dismiss-Token: {{token}}"\n',
    }, function(ok, result)
        if pending ~= request then return end
        if not ok or not result or result.status ~= 0 or result.stdout ~= "200" then
            pending = false
        end
    end)
end

-- Only take over left clicks while hovering the visible button. The click
-- handler rechecks the coordinates in case a movement is still queued.
local function update_binding(pos)
    if inside(pos) then
        if not bound then mp.add_forced_key_binding("MBTN_LEFT", "dismiss", dismiss) end
        bound = true
    elseif bound then
        mp.remove_key_binding("dismiss")
        bound = false
    end
end

local function draw()
    -- Vector paths in OSD pixels keep the circle and cross independent of fonts.
    local origin = string.format("{\\an7\\pos(%d,%d)\\shad0\\bord0\\p1",
        width - margin - size, margin)
    overlay.res_x, overlay.res_y = width, height
    overlay.data = origin .. "\\1c&H2626DC&}m 25 0 b 39 0 50 11 50 25 50 39 39 50 25 50 "
        .. "11 50 0 39 0 25 0 11 11 0 25 0{\\p0}\n"
        .. origin .. "\\1c&HFFFFFF&}m 13 16 l 16 13 25 22 34 13 37 16 28 25 "
        .. "37 34 34 37 25 28 16 37 13 34 22 25{\\p0}"
    overlay:update()
    visible = true
end

timer = mp.add_timeout(timeout, hide)
timer:kill()
mp.observe_property("osd-dimensions", "native", function(_, dims)
    width, height = dims and dims.w or 0, dims and dims.h or 0
    if width < size + margin or height < size + margin then
        hide()
    elseif visible then
        draw()
        update_binding(previous)
    end
end)
mp.observe_property("mouse-pos", "native", function(_, pos)
    local last = previous
    previous = pos
    if not pos or pos.hover == false then hide(); return end
    if pending or not last or width < size + margin or height < size + margin then return end
    if pos.x == last.x and pos.y == last.y then return end
    if not visible then draw() end
    update_binding(pos)
    timer:kill()
    timer:resume()
end)
-- A successful POST can be superseded by a new load on this same process.
mp.register_event("file-loaded", function() pending = false end)
mp.register_event("shutdown", hide)
