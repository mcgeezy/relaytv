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
    -- Prefer a known playable frame rate over a larger unspecified variant.
    -- If all variants are high frame rate, still avoid the UHD program.
    local speed = fps <= 0 and 1 or (fps <= 30.01 and 2 or 0)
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
