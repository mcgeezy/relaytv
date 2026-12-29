-- SPDX-License-Identifier: GPL-3.0-only
--
-- RelayTV notification toasts drawn by mpv itself, for DRM/KMS playback where
-- no compositor exists to host the X11 or Qt overlay.
--
--   script-message-to relaytv_notify toast <JSON>
--
-- JSON fields: title, text, duration_ms, level, icon, position, dir, locale and
-- an optional bitmap={path,w,h} naming a premultiplied BGRA file of at most
-- 512x288, drawn large below the text. The sender owns that file and rounds its
-- corners; this script only reads it.
--
--   script-message-to relaytv_notify idle-qr <JSON>
--
-- Shows a lasting QR code in the bottom-right corner: size, and rows as a square
-- list of "0101" strings that include the quiet zone. {} removes it. The splash
-- player gets its first one from the RELAYTV_MPV_IDLE_QR environment variable.
--
-- Visible geometry, never text or QR content, is published in the
-- user-data/relaytv_notify property.
--
-- Metrics mirror x11_overlay.html, so both renderers look alike on a TV.

local mp = require "mp"
local msg = require "mp.msg"
local utils = require "mp.utils"

local MAX_TOASTS = 4
local BITMAP_ID_BASE = 60 -- overlay-add ids 60..63 are reserved for toasts
local MAX_MESSAGE_BYTES = 65536
local MAX_CODEPOINTS = 400
local MAX_BITMAP_W, MAX_BITMAP_H = 512, 288
local MIN_MS, MAX_MS, DEFAULT_MS = 250, 30000, 5000
local MIN_QR_SIZE, MAX_QR_SIZE = 96, 280
local MIN_QR_MODULES, MAX_QR_MODULES = 9, 57
local STATE_PROPERTY = "user-data/relaytv_notify"

local POSITIONS = {
    ["top-left"] = true, ["top-right"] = true, ["top-center"] = true,
    ["bottom-left"] = true, ["bottom-right"] = true, ["bottom-center"] = true,
}
local ACCENTS = {info = "38B6FF", success = "34D399", warn = "FBBF24", error = "FB7185"}
local RLM = "\226\128\143"
local ELLIPSIS = "\226\128\166"

local toasts = {} -- newest first
local position = "top-left"
local screen_w, screen_h = 0, 0
local received = 0 -- messages handled, including rejected ones
local visible = {}
local qr -- {size, rows} as last accepted
local badge -- on-screen geometry of the QR card, nil while hidden

local canvas = mp.create_osd_overlay("ass-events")
canvas.z = 1000
local qr_canvas = mp.create_osd_overlay("ass-events")
qr_canvas.z = 1001 -- above the soft shadow of a neighbouring toast
local ruler = mp.create_osd_overlay("ass-events")
ruler.hidden = true
ruler.compute_bounds = true

-- Text ----------------------------------------------------------------------

local function trim(s)
    return (s:gsub("^%s+", ""):gsub("%s+$", ""))
end

local function clean(value)
    if type(value) ~= "string" then return "" end
    local s = value:gsub("\r\n?", "\n")
    s = s:gsub("[\11\12]", "\n"):gsub("\194\133", "\n")
    s = s:gsub("\226\128[\168\169]", "\n")        -- U+2028, U+2029
    s = s:gsub("[%z\1-\9\14-\31\127]", " ")
    return trim(s)
end

-- Split into user-perceived characters, roughly: combining marks, variation
-- selectors, skin tones and ZWJ sequences stay with their base character.
local function clusters(s)
    local out, joined, count = {}, false, 0
    for c in s:gmatch("[\1-\127\194-\244][\128-\191]*") do
        local extends = joined
            or c:find("^\204[\128-\191]$") or c:find("^\205[\128-\175]$")
            or c:find("^\217[\139-\159]$")
            or c:find("^\239\184[\128-\143]$")
            or c:find("^\240\159\143[\187-\191]$")
        joined = c == "\226\128\141"
        if #out > 0 and (extends or joined) then
            out[#out] = out[#out] .. c
        else
            out[#out + 1] = c
        end
        count = count + 1
        if count >= MAX_CODEPOINTS then break end
    end
    return out
end

local function join(chars, first, last)
    return trim(table.concat(chars, "", first, last))
end

-- escape-ass neutralises braces and backslashes, so no text can add override
-- tags. Line breaks never reach it: every rendered line is its own event.
local function escape(s)
    return mp.command_native({"escape-ass", s})
end

local function text_event(s, font, rtl)
    -- \fe-1 makes libass take the paragraph direction from the first strong
    -- character, which the leading mark pins to RTL.
    if rtl then s = RLM .. s .. RLM end
    return string.format("{\\q2\\bord0\\shad0\\blur0\\i0\\fsp0\\fs%d\\b%d\\fe%d}%s",
        font.size, font.bold and 1 or 0, rtl and -1 or 1, escape(s))
end

local function measure(s, font, rtl)
    ruler.res_x, ruler.res_y = screen_w, screen_h
    ruler.data = "{\\an7\\pos(0,0)}" .. text_event(s, font, rtl)
    local box = ruler:update()
    if type(box) == "table" and box.x0 and box.x1 then
        return math.max(0, box.x1 - box.x0)
    end
    return #s * font.size * 0.5
end

local function longest_fit(chars, first, width, font, rtl, suffix)
    local low, high = first, #chars -- always place one character
    while low < high do
        local mid = math.ceil((low + high) / 2)
        if measure(join(chars, first, mid) .. suffix, font, rtl) <= width then
            low = mid
        else
            high = mid - 1
        end
    end
    return low
end

local function is_cjk(c)
    local lead = c and c:byte() or 0
    return (lead >= 227 and lead <= 237) or lead == 240 and c:byte(2) >= 160
end

local function wrap(s, max_lines, width, font, rtl)
    local paragraphs, lines = {}, {}
    for line in (s .. "\n"):gmatch("([^\n]*)\n") do
        if trim(line) ~= "" then paragraphs[#paragraphs + 1] = clusters(trim(line)) end
    end
    for index, chars in ipairs(paragraphs) do
        local first = 1
        while first <= #chars do
            local final = #lines == max_lines - 1
            local rest = join(chars, first, #chars)
            local fits = measure(rest, font, rtl) <= width
            if final and (not fits or index < #paragraphs) then
                local last = longest_fit(chars, first, width, font, rtl, ELLIPSIS)
                lines[#lines + 1] = join(chars, first, last) .. ELLIPSIS
                return lines
            elseif fits then
                lines[#lines + 1] = rest
                break
            end
            local last = longest_fit(chars, first, width, font, rtl, "")
            for k = last, first + 1, -1 do
                if chars[k] == " " or chars[k + 1] == " "
                    or is_cjk(chars[k]) or is_cjk(chars[k + 1]) then
                    last = k
                    break
                end
            end
            lines[#lines + 1] = join(chars, first, last)
            first = last + 1
            while chars[first] == " " do first = first + 1 end
        end
    end
    return lines
end

-- Untitled text gets the same headline split as the X11 overlay.
local function split_copy(title, text)
    title = title:gsub("\n", " ")
    if title ~= "" then
        return title, text ~= title and text or ""
    end
    local head, tail = text:match("^([^\n]+)\n(.+)$")
    if head then return trim(head), trim((tail:gsub("%s*\n%s*", " "))) end
    head, tail = text:match("^(%[?[%a\194-\244][^:]*):%s+(.+)$")
    if not head then head, tail = text:match("^(.-)\239\188\154%s*(.+)$") end
    if head then
        local n = #clusters(head)
        if n >= 3 and n <= 50 then return trim(head), tail end
    end
    for _, dash in ipairs({" \226\128\148 ", " \226\128\147 "}) do
        local from, to = text:find(dash, 1, true)
        if from then
            head, tail = trim(text:sub(1, from - 1)), trim(text:sub(to + 1))
            local n = #clusters(head)
            if n >= 4 and n <= 42 and tail ~= "" then return head, tail end
        end
    end
    return text, ""
end

-- Drawing -------------------------------------------------------------------

-- Path builders in a local coordinate space placed at (ox, oy), scaled by k.
local function pen(ox, oy, k)
    local p = {}
    local function pt(x, y) return string.format("%.2f %.2f", ox + x * k, oy + y * k) end

    function p.poly(...)
        local c, out = {...}, {}
        for i = 1, #c, 2 do
            out[#out + 1] = (i == 1 and "m " or "l ") .. pt(c[i], c[i + 1])
        end
        return table.concat(out, " ") .. " "
    end

    function p.rrect(x, y, w, h, r)
        local q, X, Y = r * 0.4477, x + w, y + h
        return table.concat({
            "m", pt(x + r, y), "l", pt(X - r, y),
            "b", pt(X - q, y), pt(X, y + q), pt(X, y + r), "l", pt(X, Y - r),
            "b", pt(X, Y - q), pt(X - q, Y), pt(X - r, Y), "l", pt(x + r, Y),
            "b", pt(x + q, Y), pt(x, Y - q), pt(x, Y - r), "l", pt(x, y + r),
            "b", pt(x, y + q), pt(x + q, y), pt(x + r, y), "",
        }, " ")
    end

    -- Wound like the quads in stroke(), so overlaps add instead of cancelling.
    function p.circle(x, y, r)
        local q = r * 0.5523
        return table.concat({
            "m", pt(x + r, y),
            "b", pt(x + r, y - q), pt(x + q, y - r), pt(x, y - r),
            "b", pt(x - q, y - r), pt(x - r, y - q), pt(x - r, y),
            "b", pt(x - r, y + q), pt(x - q, y + r), pt(x, y + r),
            "b", pt(x + q, y + r), pt(x + r, y + q), pt(x + r, y), "",
        }, " ")
    end

    -- An open polyline with round caps and joins.
    function p.stroke(width, ...)
        local c, r, out = {...}, width / 2, {}
        for i = 1, #c, 2 do
            local x, y, x2, y2 = c[i], c[i + 1], c[i + 2], c[i + 3]
            out[#out + 1] = p.circle(x, y, r)
            if x2 then
                local len = math.sqrt((x2 - x) ^ 2 + (y2 - y) ^ 2)
                local nx, ny = -(y2 - y) / len * r, (x2 - x) / len * r
                out[#out + 1] = p.poly(x + nx, y + ny, x2 + nx, y2 + ny,
                    x2 - nx, y2 - ny, x - nx, y - ny)
            end
        end
        return table.concat(out)
    end

    function p.bell()
        return table.concat({
            "m", pt(32, 14), "b", pt(39.2, 14), pt(44, 19.2), pt(44, 26.5),
            "l", pt(44, 34), pt(47.5, 38), pt(16.5, 38), pt(20, 34), pt(20, 26.5),
            "b", pt(20, 19.2), pt(24.8, 14), pt(32, 14), "",
        }, " ")
    end
    return p
end

local function bgr(rgb)
    return "&H" .. rgb:sub(5, 6) .. rgb:sub(3, 4) .. rgb:sub(1, 2) .. "&"
end

-- opts: alpha, border, border_color, border_alpha, blur (alpha 0 is opaque)
local function shape(path, color, opts)
    opts = opts or {}
    return string.format(
        "{\\an7\\pos(0,0)\\shad0\\1c%s\\1a&H%02X&\\bord%.2f\\3c%s\\3a&H%02X&\\blur%.2f\\p1}%s{\\p0}",
        bgr(color), opts.alpha or 0, opts.border or 0, bgr(opts.border_color or color),
        opts.border_alpha or 0, opts.blur or 0, path)
end

local function draw_icon(out, icon, level, x, y, size, accent)
    local k = size / 64
    local p = pen(x, y, k)
    local function add(path, color, opts) out[#out + 1] = shape(path, color, opts) end
    local function outline(path)
        add(path, "0D2D55", {border = 1.3 * k, border_color = accent})
    end
    add(p.stroke(2, 12, 49, 32, 55, 52, 49), accent, {alpha = 0x60})
    if icon == "camera" then
        outline(p.poly(15, 27, 32, 14, 49, 27, 49, 44, 15, 44))
        add(p.rrect(24.5, 25.5, 15, 14, 4.5), "0F172A", {border = k, border_color = "E0F2FE"})
        add(p.circle(32, 32.5, 3), accent)
    elseif icon == "play" then
        outline(p.rrect(15, 15, 34, 30, 9))
        add(p.poly(27.5, 23.5, 40.5, 30, 27.5, 36.5), "F0F9FF")
    elseif icon == "share" then
        outline(p.rrect(14, 18, 28, 24, 6))
        add(p.stroke(2.8, 31, 31, 47, 15) .. p.stroke(2.8, 37, 15, 47, 15, 47, 25), "F0F9FF")
    elseif icon == "check" or level == "success" then
        outline(p.circle(32, 29, 14.5))
        add(p.stroke(2.8, 25, 29.5, 30, 34.5, 39.5, 24.5), "ECFDF5")
    elseif icon == "warn" or level == "warn" then
        outline(p.poly(32, 14, 49, 43, 15, 43))
        add(p.stroke(2.8, 32, 24.5, 32, 33.5) .. p.circle(32, 38.5, 1.7), "FFFBEB")
    elseif icon == "error" or level == "error" then
        outline(p.circle(32, 29, 14.5))
        add(p.stroke(2.6, 26.5, 23.5, 37.5, 34.5) .. p.stroke(2.6, 37.5, 23.5, 26.5, 34.5), "FFF1F2")
    else
        outline(p.bell())
        add(p.circle(32, 42.5, 2.6), "E0F2FE")
    end
end

-- Bitmaps -------------------------------------------------------------------

local function side(value, limit)
    return type(value) == "number" and value >= 1 and value <= limit
        and value == math.floor(value)
end

-- mpv maps the file, so a short one would crash the player with SIGBUS. It also
-- reads "@n" and "&n" as a descriptor and a raw memory address, hence the
-- insistence on the sender's own absolute path shape.
local function bitmap_usable(b)
    if type(b) ~= "table" or type(b.path) ~= "string"
        or not side(b.w, MAX_BITMAP_W) or not side(b.h, MAX_BITMAP_H) then
        return false
    end
    if not b.path:find("^/.*relaytv%-drm%-[^/]+/[^/]+%.bgra$") or b.path:find("/../", 1, true) then
        return false
    end
    local info = utils.file_info(b.path)
    return info ~= nil and info.is_file and info.size == b.w * b.h * 4
end

local function remove_bitmap(toast)
    if toast.placed then
        mp.command_native({name = "overlay-remove", id = toast.slot})
        toast.placed, toast.picture = nil, nil
    end
end

-- Fit the bitmap into its frame. Returns false after dropping an unusable one,
-- in which case the toast needs a new, compact layout.
local function place_bitmap(toast, m)
    if toast.media_h == 0 then
        remove_bitmap(toast)
        return true
    end
    local b, frame_w = toast.bitmap, toast.w - 2 * m.pad_x
    local fit = math.min(frame_w / b.w, toast.media_h / b.h)
    local dw = math.max(1, math.floor(b.w * fit + 0.5))
    local dh = math.max(1, math.floor(b.h * fit + 0.5))
    local x = toast.x + m.pad_x + math.floor((frame_w - dw) / 2)
    local y = toast.y + toast.h - m.pad_y - toast.media_h + math.floor((toast.media_h - dh) / 2)
    local key = table.concat({x, y, dw, dh}, ":")
    if toast.placed == key then return true end
    -- Success is (nil, nil) on some mpv versions, so only err is meaningful.
    local err = "invalid file"
    if bitmap_usable(b) then
        err = select(2, mp.command_native({
            name = "overlay-add", id = toast.slot, x = x, y = y, file = b.path,
            offset = 0, fmt = "bgra", w = b.w, h = b.h, stride = b.w * 4, dw = dw, dh = dh,
        }))
    end
    if err then
        msg.warn("dropping unusable toast bitmap: " .. tostring(err))
        remove_bitmap(toast)
        toast.bitmap = nil
        return false
    end
    toast.placed, toast.picture = key, {x = x, y = y, w = dw, h = dh}
    return true
end

-- Layout --------------------------------------------------------------------

-- Measure the header row, which is the whole toast unless a picture follows.
local function layout(toast, m, with_media)
    local max_w = with_media and m.media_w or m.max_w
    local key = table.concat({screen_w, screen_h, max_w, tostring(with_media)}, ":")
    if toast.layout == key then return end
    toast.layout = key
    local room = max_w - 2 * m.pad_x - m.tile - m.gap - m.end_pad
    toast.title_font = {size = toast.body ~= "" and m.title or m.single, bold = true}
    toast.body_font = {size = m.body, bold = false}
    toast.title_lines = wrap(toast.title, toast.body ~= "" and 1 or 2, room, toast.title_font, toast.rtl)
    toast.body_lines = wrap(toast.body, 2, room, toast.body_font, toast.rtl)
    local text_w = 0
    for _, line in ipairs(toast.title_lines) do
        text_w = math.max(text_w, measure(line, toast.title_font, toast.rtl))
    end
    for _, line in ipairs(toast.body_lines) do
        text_w = math.max(text_w, measure(line, toast.body_font, toast.rtl))
    end
    toast.w = with_media and max_w
        or math.floor(math.max(m.min_w, math.min(max_w, max_w - room + math.ceil(text_w))))
    toast.text_h = #toast.title_lines * toast.title_font.size
        + #toast.body_lines * toast.body_font.size
        + (#toast.body_lines > 0 and m.text_gap or 0)
    toast.head_h = math.floor(math.max(m.min_h, 2 * m.pad_y + math.max(m.tile, toast.text_h)))
end

local function draw(out, toast, m)
    local x, y = toast.x, toast.y
    local accent, p = ACCENTS[toast.level], pen(0, 0, 1)
    local s = m.scale
    out[#out + 1] = shape(p.rrect(x, y + 8 * s, toast.w, toast.h, m.radius), "02070F",
        {alpha = 0x70, blur = 12 * s})
    out[#out + 1] = shape(p.rrect(x, y, toast.w, toast.h, m.radius), "0A2144",
        {alpha = 0x0C, border = 1.5 * s, border_color = accent, border_alpha = 0x68})
    out[#out + 1] = shape(p.rrect(x + toast.w * 0.22, y - s, toast.w * 0.3, 2 * s, s), "BAE6FD",
        {alpha = 0x20, blur = 1.5 * s})

    local tile_x = toast.rtl and x + toast.w - m.pad_x - m.tile or x + m.pad_x
    local tile_y = y + math.floor((toast.head_h - m.tile) / 2)
    out[#out + 1] = shape(p.rrect(tile_x, tile_y, m.tile, m.tile, m.tile_radius), "071A36",
        {border = s, border_color = "60BDFF", border_alpha = 0xA8})
    local pad = (m.tile - m.icon) / 2
    draw_icon(out, toast.icon, toast.level, tile_x + pad, tile_y + pad, m.icon, accent)
    if toast.media_h > 0 then
        out[#out + 1] = shape(p.rrect(x + m.pad_x, y + toast.h - m.pad_y - toast.media_h,
            toast.w - 2 * m.pad_x, toast.media_h, m.media_radius), "061226",
            {border = s, border_color = "60BDFF", border_alpha = 0xB8})
    end

    local text_x = toast.rtl and tile_x - m.gap or tile_x + m.tile + m.gap
    local text_y = y + (toast.head_h - toast.text_h) / 2
    -- One unbreakable cluster can outgrow any line, and stacked marks any height.
    local clip = string.format("\\clip(%d,%d,%d,%d)",
        toast.rtl and x + m.end_pad or text_x - 2, y + 2,
        toast.rtl and text_x + 2 or x + toast.w - m.end_pad, y + toast.head_h - 2)
    local function line(value, font, color)
        out[#out + 1] = string.format("{\\an%d\\pos(%.1f,%.1f)%s\\1c%s\\1a&H00&}%s",
            toast.rtl and 6 or 4, text_x, text_y + font.size / 2, clip, bgr(color),
            text_event(value, font, toast.rtl))
        text_y = text_y + font.size
    end
    for _, value in ipairs(toast.title_lines) do line(value, toast.title_font, "F0F7FF") end
    text_y = text_y + m.text_gap
    for _, value in ipairs(toast.body_lines) do line(value, toast.body_font, "C4DEFF") end
end

local function metrics()
    local s = math.min(4, math.max(0.75, math.min(screen_w / 1920, screen_h / 1080)))
    local function px(v) return math.floor(v * s + 0.5) end
    local widest = position:find("center$") and 540 or 620
    local media_w = math.floor(math.min(px(540), screen_w * 0.8))
    -- ASS font sizes are line heights: about 1.2 times the CSS pixel sizes.
    return {
        scale = s, max_w = math.floor(math.min(px(widest), screen_w * 0.8)),
        min_w = math.floor(math.min(px(420), screen_w * 0.76)), min_h = px(112),
        stack_gap = px(14), edge_x = px(56), edge_y = px(44), pad_x = px(16), pad_y = px(14),
        end_pad = px(12), radius = px(26), gap = px(22), tile = px(84), tile_radius = px(18),
        media_w = media_w, media_h = math.floor((media_w - 2 * px(16)) * 9 / 16 + 0.5),
        media_gap = px(14), media_radius = px(16), icon = px(72),
        title = px(31), single = px(29), body = px(25), text_gap = px(3), qr_pad = px(9),
    }
end

local function discard(index)
    local toast = table.remove(toasts, index)
    toast.timer:kill()
    remove_bitmap(toast)
end

local function publish()
    mp.set_property_native(STATE_PROPERTY,
        {received = received, count = #toasts, visible = visible, qr = badge and
            {x = badge.x, y = badge.y, w = badge.w, h = badge.h}})
end

-- QR card -------------------------------------------------------------------

-- Returns a boolean for "understood" and the code to show, if any.
local function parse_qr(json)
    if type(json) ~= "string" or #json > MAX_MESSAGE_BYTES or not json:find("^%s*{") then
        return false
    end
    local data = utils.parse_json(json)
    if type(data) ~= "table" then return false end
    if next(data) == nil then return true end
    local size, rows = data.size, data.rows
    if type(size) ~= "number" or not (size >= MIN_QR_SIZE and size <= MAX_QR_SIZE)
        or type(rows) ~= "table" or #rows < MIN_QR_MODULES or #rows > MAX_QR_MODULES then
        return false
    end
    for _, row in ipairs(rows) do
        if type(row) ~= "string" or #row ~= #rows or row:find("[^01]") then return false end
    end
    return true, {size = size, rows = rows}
end

-- Whole pixels per module keep the code sharp; under two it would not scan.
local function qr_layout(m)
    local n = #qr.rows
    local room = math.min(screen_w - 2 * m.edge_x, screen_h - 2 * m.edge_y) - 2 * m.qr_pad
    local pitch = math.min(math.max(2, math.floor(qr.size * m.scale / n)), math.floor(room / n))
    if pitch < 2 then return nil end
    local side_px = n * pitch + 2 * m.qr_pad
    return {x = screen_w - m.edge_x - side_px, y = screen_h - m.edge_y - side_px,
        w = side_px, h = side_px, pitch = pitch}
end

local function draw_qr(m)
    local p, s, b = pen(0, 0, 1), m.scale, badge
    local x, y, inner = b.x + m.qr_pad, b.y + m.qr_pad, b.w - 2 * m.qr_pad
    local modules = {}
    for r, row in ipairs(qr.rows) do
        local top = y + (r - 1) * b.pitch
        for from, to in row:gmatch("()1+()") do
            local left, right = x + (from - 1) * b.pitch, x + (to - 1) * b.pitch
            modules[#modules + 1] = string.format("m %d %d l %d %d %d %d %d %d",
                left, top, right, top, right, top + b.pitch, left, top + b.pitch)
        end
    end
    return table.concat({
        shape(p.rrect(b.x, b.y + 6 * s, b.w, b.h, 18 * s), "02070F",
            {alpha = 0x70, blur = 10 * s}),
        shape(p.rrect(b.x, b.y, b.w, b.h, 18 * s), "0A2144",
            {alpha = 0x0C, border = 1.5 * s, border_color = ACCENTS.info, border_alpha = 0x68}),
        shape(p.rrect(b.x + b.w * 0.22, b.y - s, b.w * 0.3, 2 * s, s), "BAE6FD",
            {alpha = 0x20, blur = 1.5 * s}),
        -- The rounding stays well inside the four-module quiet zone.
        shape(p.rrect(x, y, inner, inner, math.min(10 * s, 2 * b.pitch)), "FFFFFF"),
        shape(table.concat(modules, " "), "04101F"),
    }, "\n")
end

-- Size the stack, newest first. When height runs out a picture first shrinks to
-- as little as half, then gives way to a compact toast, and only then are the
-- oldest toasts left out. Returns how many fit; dropping the others is up to the
-- caller, since losing a bitmap can still make room for them.
--
-- Where the column would reach the QR card, the stack ends above it. If not even
-- the newest toast fits there, the card makes way until the stack has gone.
local function arrange(m)
    local bottom = screen_h - m.edge_y
    if badge then
        local reach = position:find("right$") and screen_w
            or position:find("center$") and (screen_w + m.max_w) / 2 or m.edge_x + m.max_w
        if reach > badge.x - m.stack_gap then bottom = badge.y - m.stack_gap end
    end
    local used, limit, kept = 0, bottom - m.edge_y, #toasts
    for i, toast in ipairs(toasts) do
        local left = limit - used
        toast.media_h = 0
        if toast.bitmap then
            layout(toast, m, true)
            local fits = math.min(m.media_h, left - toast.head_h - m.media_gap)
            if fits >= m.media_h / 2 then toast.media_h = fits end
        end
        if toast.media_h == 0 then layout(toast, m, false) end
        toast.h = toast.head_h + (toast.media_h > 0 and m.media_gap + toast.media_h or 0)
        if i == 1 and toast.h > left and badge then
            badge = nil
            return arrange(m)
        end
        if i > 1 and toast.h > left then
            kept = i - 1
            break
        end
        used = used + toast.h + m.stack_gap
    end

    local y = position:find("^bottom") and bottom - used + m.stack_gap or m.edge_y
    for i = 1, kept do
        local toast = toasts[i]
        toast.x, toast.y = m.edge_x, y
        if position:find("center$") then
            toast.x = math.floor((screen_w - toast.w) / 2)
        elseif position:find("right$") then
            toast.x = screen_w - m.edge_x - toast.w
        end
        y = y + toast.h + m.stack_gap
    end
    return kept
end

local function render_toasts(m)
    local kept, placed
    repeat -- each retry has lost a bitmap, so this ends
        kept, placed = arrange(m), true
        for i = 1, kept do placed = place_bitmap(toasts[i], m) and placed end
    until placed
    while #toasts > kept do discard(#toasts) end
    local out = {}
    for i, toast in ipairs(toasts) do
        draw(out, toast, m)
        visible[i] = {x = toast.x, y = toast.y, w = toast.w, h = toast.h, level = toast.level,
            bitmap = toast.placed ~= nil, picture = toast.picture,
            title_lines = #toast.title_lines, body_lines = #toast.body_lines}
    end
    canvas.res_x, canvas.res_y = screen_w, screen_h
    canvas.data = table.concat(out, "\n")
    canvas:update()
end

local function render()
    visible, badge = {}, nil
    -- Without a video output yet, toasts stay queued until one appears.
    local ready = screen_w > 0 and screen_h > 0
    local m = ready and metrics()
    if ready and qr then badge = qr_layout(m) end
    if ready and #toasts > 0 then render_toasts(m) else canvas:remove() end
    if badge then
        qr_canvas.res_x, qr_canvas.res_y = screen_w, screen_h
        local data = draw_qr(m)
        if data ~= qr_canvas.data then
            qr_canvas.data = data
            qr_canvas:update()
        end
    elseif qr_canvas.data ~= "" then
        qr_canvas.data = ""
        qr_canvas:remove()
    end
    publish()
end

local function clear()
    while #toasts > 0 do discard(#toasts) end
    visible = {}
    canvas:remove()
end

-- An uncaught error would end the script and leave its toasts on screen.
local function guarded(fn)
    return function(...)
        local ok, err = pcall(fn, ...)
        if not ok then
            msg.error("toast failed: " .. tostring(err))
            clear()
        end
    end
end

local function free_slot()
    for slot = BITMAP_ID_BASE, BITMAP_ID_BASE + MAX_TOASTS - 1 do
        local used = false
        for _, toast in ipairs(toasts) do used = used or toast.slot == slot end
        if not used then return slot end
    end
end

local function on_toast(json)
    if type(json) ~= "string" or #json > MAX_MESSAGE_BYTES then
        msg.warn("ignoring oversized or missing toast payload")
        return
    end
    local data = utils.parse_json(json)
    if type(data) ~= "table" then
        msg.warn("ignoring malformed toast payload")
        return
    end
    local bitmap = data.bitmap
    if bitmap ~= nil and not bitmap_usable(bitmap) then
        msg.warn("ignoring invalid toast bitmap")
        bitmap = nil
    end
    local title, body = split_copy(clean(data.title), clean(data.text))
    if title == "" and not bitmap then
        msg.warn("ignoring empty toast")
        return
    end

    local level = type(data.level) == "string" and data.level:lower() or "info"
    if level == "warning" then level = "warn" end
    local icon = type(data.icon) == "string" and data.icon:lower() or ""
    if not ACCENTS[level] then level = "info" end
    if level == "info" then
        level = ({check = "success", warn = "warn", error = "error"})[icon] or level
    end
    local ms = data.duration_ms
    if type(ms) ~= "number" or ms ~= ms then ms = DEFAULT_MS end
    ms = math.min(MAX_MS, math.max(MIN_MS, ms))

    while #toasts >= MAX_TOASTS do discard(#toasts) end
    local toast = {
        title = title ~= "" and title or "RelayTV", body = body, level = level, icon = icon,
        rtl = data.dir == "rtl", bitmap = bitmap, slot = free_slot(),
    }
    -- mpv timers run on the wall clock, so toasts also expire while paused.
    toast.timer = mp.add_timeout(ms / 1000, guarded(function()
        for i, other in ipairs(toasts) do
            if other == toast then
                discard(i)
                break
            end
        end
        render()
    end))
    table.insert(toasts, 1, toast)
    -- The stack moves as a whole to the latest position, as in the X11 overlay.
    position = POSITIONS[data.position] and data.position or "top-left"
    render()
end

local function on_qr(json)
    local understood, code = parse_qr(json)
    if not understood then
        msg.warn("ignoring malformed idle QR payload")
        return
    end
    qr = code
    render()
end

for name, handler in pairs({toast = guarded(on_toast), ["idle-qr"] = guarded(on_qr)}) do
    mp.register_script_message(name, function(json)
        handler(json)
        received = received + 1
        publish()
    end)
end
local initial_qr = os.getenv("RELAYTV_MPV_IDLE_QR")
if initial_qr then guarded(on_qr)(initial_qr) end
mp.observe_property("osd-dimensions", "native", guarded(function(_, dims)
    local w, h = dims and dims.w or 0, dims and dims.h or 0
    if w == screen_w and h == screen_h then return end
    screen_w, screen_h = w, h
    render()
end))
mp.register_event("shutdown", clear)
