-- SPDX-License-Identifier: GPL-3.0-only
-- FFmpeg exposes the variants of an HLS master as tracks. Select before
-- playback so mpv can pair the audio from the same program automatically.
local mp = require "mp"
local options = {height = 1080}
require("mp.options").read_options(options, "relaytv_pi_hls")

local function rank(track, cap)
    local height = track["demux-h"] or 0
    local fps = track["demux-fps"] or 0
    local rate = track["hls-bitrate"] or 0
    if track.type ~= "video" or track.external or track.albumart or rate <= 0
        or height <= 0 then
        return nil
    end
    -- Prefer known playable frame rates: >=720p at <=30fps first, then up to
    -- 720p60 (whose pixel rate is below 1080p30) or <=480p30, then unspecified
    -- frame rates, avoiding >720p high-frame-rate and UHD programs.
    local speed
    if fps <= 0 then
        speed = 1
    elseif fps <= 30.01 and height >= 720 then
        speed = 3
    elseif (height <= 720 and fps <= 60.01) or fps <= 30.01 then
        speed = 2
    else
        speed = 0
    end
    local avc = track.codec == "h264" and 1 or 0
    -- When no rendition fits, take the smallest rather than mpv's maximum.
    local width = track["demux-w"] or 0
    if height > cap or width > 1920 then return {0, -height, -width, speed, avc} end
    return {1, speed, avc, height, rate}
end

local function better(a, b)
    if not b then return true end
    for i = 1, #a do
        if a[i] ~= b[i] then return a[i] > b[i] end
    end
    return false
end

mp.add_hook("on_preloaded", 50, function()
    if mp.get_property("file-format") ~= "hls" or mp.get_property("vid") ~= "auto"
        or mp.get_property("hls-bitrate") ~= "max" then
        return
    end
    local cap = tonumber(mp.get_property_native("user-data/relaytv-pi-height") or "") or options.height
    local id, best
    for _, track in ipairs(mp.get_property_native("track-list") or {}) do
        local score = rank(track, cap)
        if score and better(score, best) then
            id, best = track.id, score
        end
    end
    if id then mp.set_property("file-local-options/vid", tostring(id)) end
end)

-- Cap >30fps software/copy-decoded streams (such as Twitch 720p60) to 30fps
-- before GPU upload so Pi 4's V3D/QOpenGLWidget compositor keeps locked 30fps
-- pacing with zero VO frame drops. Leave <=30fps and zero-copy HWDEC untouched.
local FPS_FILTER_LABEL = "relaytv_pi_fps"
local fps_filter_active = false

local function has_custom_fps_filter()
    for _, entry in ipairs(mp.get_property_native("vf") or {}) do
        if entry.label ~= FPS_FILTER_LABEL and entry.name == "fps" then
            return true
        end
    end
    return false
end

local function clear_fps_cap()
    if fps_filter_active then
        mp.commandv("vf", "remove", "@" .. FPS_FILTER_LABEL)
        fps_filter_active = false
    end
end

local function sync_fps_cap()
    local fps = mp.get_property_number("container-fps") or 0
    local hwdec = mp.get_property("hwdec-current") or ""
    local sw_or_copy = hwdec == "" or hwdec == "no" or hwdec:sub(-5) == "-copy"
    if fps > 30.5 and sw_or_copy and not has_custom_fps_filter() then
        if not fps_filter_active then
            mp.commandv("vf", "add", "@" .. FPS_FILTER_LABEL .. ":fps=30")
            fps_filter_active = true
        end
    else
        clear_fps_cap()
    end
end

mp.register_event("start-file", clear_fps_cap)
mp.observe_property("container-fps", "number", sync_fps_cap)
mp.observe_property("hwdec-current", "string", sync_fps_cap)
