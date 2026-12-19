-- TipsyGoddessMCP In-Game UI Immersion Module (UE 5.8 / UMG + UBCS_DialogueSubsystem)
-- 1. Injects AI dialogue into native UBCS_DialogueSubsystem / UWB_MainGame_DialogueText_C
--    with cutscene safety (IsWaitingForNext) and fallback UMG HUD subtitle banner.
-- 2. Renders an in-game UMG UEditableText gothic chat bar (hotkey T) integrated with
--    UBCS_InputLockSubsystem & SetInputMode_GameAndUIEx for safe, zero-softlock Windows CJK IME input.
--    Submitted text appends to human_chat_events in the IPC stream.
-- ALL UMG/UObject operations run on the game thread wrapped in pcall + :IsValid().
--
-- Immersion redesign (docs/ui_immersion_redesign_spec.md) — one dedicated channel per message kind:
--   A. Goddess lines   -> native WB_MainGame_DialogueText_C (queued while native script/WaitNext/voice is busy)
--   B. Darling lines   -> bottom-left first-person subtitle (cool colour, 「」, UTF-8 typewriter), shares the
--                         chat input slot; the native goddess box is NEVER used for the player seat.
--   C. Ambient hints   -> top-centre narrative peek hint with SetRenderOpacity fades + a pink eye for the rest of the turn
--   D. System layer    -> top-left system toasts only (no always-on bar). Settings live on the modal
--                         "游戏模式" page, opened from the Title menu, the in-match Esc game menu or F5.
-- All fades are driven from tick_game_thread via SetRenderOpacity (never construct UWidgetAnimation).
-- Font note: the game font lacks many symbols — only CJK/ASCII and the proven ● ○ · glyphs are used.

local state_reader = require("state_reader")
local dare_glow = require("dare_glow")
local create_deal_ui = require("directive_deal_ui")

local is_valid = state_reader.is_valid
local same_uobj = state_reader.same_uobj
local safe_call = state_reader.safe_call
local safe_prop = state_reader.safe_prop
local safe_text = state_reader.safe_text
local safe_find_first = state_reader.safe_find_first
local safe_static_find = state_reader.safe_static_find

local ui_immersion = {}
ui_immersion.__index = ui_immersion

local CHAT_TARGETS = { "all", "goddess", "player" }

-- Pure Battle config page (pure_battle_ui.lua registers its live instance as ._instance).
-- Lazy pcall(require) so ui_immersion keeps working if that module is absent.
local function get_pure_battle_ui()
    local ok, mod = pcall(require, "pure_battle_ui")
    if ok and type(mod) == "table" then
        return mod._instance
    end
    return nil
end

local function pure_battle_panel_open()
    local pb = get_pure_battle_ui()
    if pb and type(pb.is_panel_open) == "function" then
        local ok, open = pcall(function() return pb:is_panel_open() end)
        return ok and open == true
    end
    return false
end
local CHAT_TARGET_CN = { all = "双方", goddess = "女神", player = "我方 AI" }
-- Keep "copy" for the existing tgmcp click copy command.
local COPY_SEATS = { copy = "goddess", copy_player = "player" }
local ENDPOINT_LABEL = { goddess = "女神接入地址", player = "玩家接入地址" }
ui_immersion.CHAT_TARGET_CN = CHAT_TARGET_CN

-- Channel styling constants
local CREAM_FG = { R = 0.96, G = 0.92, B = 0.85, A = 1.0 }
local WARM_FALLBACK_FG = { R = 0.99, G = 0.88, B = 0.74, A = 1.0 }
local PLAYER_LINE_FG = { R = 0.82, G = 0.88, B = 0.96, A = 1.0 }
local PLAYER_MARK_FG = { R = 0.62, G = 0.68, B = 0.78, A = 0.75 }
local PEEK_HINT_FG = { R = 0.98, G = 0.80, B = 0.68, A = 1.0 }
local SHADOW_COLOR = { R = 0.0, G = 0.0, B = 0.0, A = 0.85 }
local TOAST_INFO_BG = { R = 0.05, G = 0.035, B = 0.06, A = 0.72 }
local TOAST_WARN_BG = { R = 0.42, G = 0.06, B = 0.08, A = 0.88 }
local TOAST_WARN_FG = { R = 1.0, G = 0.90, B = 0.86, A = 1.0 }

local PLAYER_LINE_FONT_SIZE = 20
local PEEK_HINT_FONT_SIZE = 18
local TOAST_FONT_SIZE = 13
local TOAST_DURATION_S = 2.5
local TOAST_FADE_S = 0.4
local PLAYER_LINE_FADE_S = 0.5
local PEEK_FADE_IN_S = 0.25
local PEEK_FADE_OUT_S = 0.6
-- Grace before a prefer_subtitle (voiced transition, e.g. propose_rule) line may dequeue, so the native
-- cut-in has time to actually start before we test "native is idle".
local PREFER_SUBTITLE_GRACE_S = 0.6
-- User-visible copy (plain, calm Chinese; no exclamation marks, no English)
local UNIFIED_MENU_LABEL = "模式与纯对战"
local AI_SETTINGS_TITLE = "游戏模式"
local PURE_BATTLE_TITLE = "纯对战设置"
local TITLE_PURE_LABEL = UNIFIED_MENU_LABEL
local CHAT_HINT_TEXT = "说点什么……"
local CHAT_KEY_HINT = "F7 切换 · Esc 关闭"
local CHAT_SEND_LABEL = "发送"
local CHAT_DEAL_SEND_LABEL = "开价"
local CHAT_FAB_LABEL = "说"
local CHAT_COLORS = {
    accent     = { R = 0.93, G = 0.0,  B = 0.35, A = 0.92 },
    surface    = { R = 0.05, G = 0.03, B = 0.08, A = 0.95 },
    pill_bg    = { R = 0.36, G = 0.05, B = 0.16, A = 0.96 },
    pill_fg    = { R = 0.99, G = 0.93, B = 0.95, A = 1.0  },
    send_bg    = { R = 0.80, G = 0.04, B = 0.30, A = 0.96 },
    send_fg    = { R = 1.0,  G = 0.96, B = 0.98, A = 1.0  },
    input_fg   = { R = 0.98, G = 0.96, B = 0.95, A = 1.0  },
    hint_fg    = { R = 0.72, G = 0.60, B = 0.66, A = 0.85 },
    hyp_bg     = { R = 0.42, G = 0.06, B = 0.46, A = 0.96 },
}
local CHAT_FAB_COLORS = {
    idle_bg  = { R = 0.06, G = 0.03, B = 0.09, A = 0.88 },
    hover_bg = { R = 0.36, G = 0.05, B = 0.16, A = 0.96 },
    rim      = { R = 0.93, G = 0.0,  B = 0.35, A = 0.78 },
    rim_hyp  = { R = 0.62, G = 0.14, B = 0.72, A = 0.90 },
    fg       = { R = 0.99, G = 0.93, B = 0.95, A = 1.0  },
}
local CHAT_FAB_LAYOUT = {
    anchor = { X = 0.0, Y = 1.0 },
    align  = { X = 0.0, Y = 1.0 },
    pos    = { X = 26.0, Y = -22.0 },
    size   = { X = 44.0, Y = 44.0 },
}
local CHAT_FAB_FADE_IN_S = 0.25
local DEAL_ENTRY_FADE_IN_S = 0.28
local DEAL_ENTRY_GLOW_S = 1.05
ui_immersion.CHAT_FAB_LAYOUT = CHAT_FAB_LAYOUT
-- v2.0 §8 / contract §6.6: the chat-box shortcut is always called exactly this
local CHAT_HYPNOSIS_SEND_LABEL = "用催眠卡发送"
-- Approximate canvas width of that pill (click routing in the chat bar; send pill = right-most 86 units)
local CHAT_HYP_PILL_W = 136.0
local CHAT_SEND_PILL_W = 86.0
local CHAT_BAR_LAYOUT = {
    anchor = { X = 0.5, Y = 0.91 },
    align  = { X = 0.5, Y = 0.5 },
    pos    = { X = 0.0, Y = 0.0 },
    size   = { X = 800.0, Y = 54.0 },
}
local CHAT_ENTER_IME_GUARD_S = 0.06
local CHAT_REFOCUS_INTERVAL_S = 0.15
local GODDESS_MODE_CN = { off = "原生", fair = "混沌", hell = "地狱" }
local guide = require("settings_guide")
ui_immersion.UNIFIED_MENU_LABEL = UNIFIED_MENU_LABEL
ui_immersion.AI_SETTINGS_TITLE = AI_SETTINGS_TITLE
ui_immersion.PURE_BATTLE_TITLE = PURE_BATTLE_TITLE
ui_immersion.GODDESS_MODE_CN = GODDESS_MODE_CN

-- Candidate class names of the in-match Esc game menu (UBCS_GameMenuWidget / its Blueprint child);
-- overridable via cfg.ui.game_menu_widget_classes after a live check.
local DEFAULT_GAME_MENU_CLASSES = { "WB_GameMenu_C", "BCS_GameMenuWidget" }

-- UMG uses linear colour values. Settings artwork is authored at twice the logical size.
local PAGE_COLORS = {
    backdrop      = { R = 0.0,  G = 0.0,  B = 0.0,  A = 0.86 },
    title         = { R = 0.20, G = 0.85, B = 0.55, A = 1.0  },
    desc          = { R = 0.74, G = 0.64, B = 0.69, A = 1.0  },
    bar           = { R = 0.034,G = 0.017,B = 0.037,A = 0.94 },
    bar_hover     = { R = 0.22, G = 0.041,B = 0.095,A = 1.0  },
    tab_active    = { R = 0.22, G = 0.89, B = 0.65, A = 1.0  },
    clear         = { R = 0.0,  G = 0.0,  B = 0.0,  A = 0.0  },
    gold          = { R = 0.87, G = 0.56, B = 0.27, A = 1.0  },
    btn_primary   = { R = 0.42, G = 0.03, B = 0.16, A = 0.96 },
    btn_secondary = { R = 0.05, G = 0.05, B = 0.07, A = 0.94 },
    text          = { R = 1.0,  G = 0.92, B = 0.87, A = 1.0  },
    text_muted    = { R = 0.71, G = 0.61, B = 0.69, A = 1.0  },
    hint          = { R = 0.78, G = 0.78, B = 0.80, A = 0.75 },
}
-- Canvas-unit layout (1080p-equivalent after UMG DPI scaling); every clickable rect is explicit.
local PAGE_LAYOUT = {
    title_y = 18.0, title_font = 38,
    desc_y = 94.0, desc_font = 16,
    tab_y = 134.0, tab_w = 272.0, tab_h = 52.0, tab_gap = 20.0, tab_font = 19,
    hint_font = 14,
    grid_top = 228.0, col_w = 620.0, col_gap = 40.0,
    row_h = 56.0, row_gap = 10.0, row_font = 20,
    small_row_h = 46.0, small_row_gap = 8.0, small_row_font = 16,
    margin_x = 140.0, bottom_margin = 56.0,
    btn_w = 222.0, btn_h = 64.0,
}
-- Native gray "ragged" menu button Blueprint (used only for cloning into native menus)
local NATIVE_BUTTON_CLASS_PATH = "/Game/Bacchus/Art/UI/UINav/WB_UINavButton_UseImage.WB_UINavButton_UseImage_C"
-- Do not apply the click that opened a page to one of its rows.
local PAGE_ARM_DELAY_S = 0.25
local PAGE_REPEAT_GUARD_S = 0.45

local DEFAULT_PEEK_LINES_SHUFFLE = {
    "她的指尖在杯沿停了一瞬。",
    "她垂下眼，像是在听杯里的声音。",
    "洗牌的手还没收回，她已经笑了。",
}
local DEFAULT_PEEK_LINES_OTHER = {
    "她凝视着剩下的酒杯，若有所思。",
    "她轻轻嗅了嗅，眼神变得笃定。",
}

-- Emotion -> EBCS_DialogueStyle (0 = Normal, 1 = Shout, 2 = Monologue)
local EMOTION_TO_STYLE = {
    normal    = 0,
    smug      = 0,
    playful   = 0,
    teasing   = 0,
    confident = 0,
    drunk     = 0,
    shout     = 1,
    angry     = 1,
    furious   = 1,
    excited   = 1,
    shocked   = 1,
    panicked  = 1,
    yandere   = 1,
    whisper   = 2,
    monologue = 2,
    thinking  = 2,
    nervous   = 2,
    shy       = 2,
    secret    = 2,
}

local function get_player_controller()
    local ok_h, ue_helpers = pcall(require, "UEHelpers")
    if ok_h and ue_helpers and ue_helpers.GetPlayerController then
        local ok_pc, pc = pcall(ue_helpers.GetPlayerController)
        if ok_pc and is_valid(pc) then
            return pc
        end
    end
    local pc = safe_find_first("BP_PlayerController_MainGame_C")
        or safe_find_first("PlayerController")
    return is_valid(pc) and pc or nil
end

local function make_ftext(str)
    local s = tostring(str or "")
    if FText ~= nil then
        local ok, ft = pcall(FText, s)
        if ok and ft ~= nil then
            return ft
        end
    end
    local ok_h, ue_helpers = pcall(require, "UEHelpers")
    if ok_h and ue_helpers and ue_helpers.GetKismetTextLibrary then
        local ok_lib, ktl = pcall(ue_helpers.GetKismetTextLibrary)
        if ok_lib and is_valid(ktl) then
            local ok_c, ft = safe_call(ktl, "Conv_StringToText", s)
            if ok_c and ft ~= nil then
                return ft
            end
        end
    end
    return s
end

local make_fname = state_reader.make_fname_safe

-- ============================================================================
-- UTF-8 helpers (Lua 5.4 utf8 library; NEVER split CJK / emoji by bytes)
-- ============================================================================

local function utf8_len(s)
    if type(s) ~= "string" then
        return 0
    end
    local ok, n = pcall(utf8.len, s)
    if ok and type(n) == "number" then
        return n
    end
    return #s -- invalid UTF-8: degrade to byte count (never errors)
end

--- First n UTF-8 characters of s (always cut on a codepoint boundary).
local function utf8_prefix(s, n)
    if type(s) ~= "string" or type(n) ~= "number" or n <= 0 then
        return ""
    end
    if n >= utf8_len(s) then
        return s
    end
    local ok, byte_pos = pcall(utf8.offset, s, math.floor(n) + 1)
    if ok and type(byte_pos) == "number" then
        return s:sub(1, byte_pos - 1)
    end
    return s
end

-- Approximate rendered width in "em" units: CJK / fullwidth / emoji = 1.0, Latin ~= 0.55
local function char_units(cp)
    if cp < 0x80 then
        return 0.55
    elseif cp < 0x2E80 then
        return 0.75
    end
    return 1.0
end

--- Truncate s so its approximate width stays within max_units, appending an ellipsis when cut.
local function utf8_truncate_units(s, max_units, ellipsis)
    if type(s) ~= "string" or type(max_units) ~= "number" or max_units <= 0 then
        return s
    end
    local ok, res = pcall(function()
        local units = 0
        for pos, cp in utf8.codes(s) do
            units = units + char_units(cp)
            if units > max_units then
                return s:sub(1, pos - 1) .. (ellipsis or "…")
            end
        end
        return s
    end)
    if ok and type(res) == "string" then
        return res
    end
    return s
end

local function clamp(v, lo, hi)
    if v < lo then return lo end
    if v > hi then return hi end
    return v
end

local function trim(s)
    return (tostring(s or ""):gsub("^%s+", ""):gsub("%s+$", ""))
end

local function shallow_copy(t)
    local out = {}
    if type(t) == "table" then
        for k, v in pairs(t) do
            out[k] = v
        end
    end
    return out
end

local function obj_class_name(obj)
    local ok, name = pcall(function()
        return obj:GetClass():GetFName():ToString()
    end)
    return ok and tostring(name) or "?"
end

local function vec_xy(v)
    if v == nil then
        return nil, nil
    end
    local ok, x, y = pcall(function() return tonumber(v.X), tonumber(v.Y) end)
    if ok then
        return x, y
    end
    return nil, nil
end

-- Exposed for offline verification (verify_offline.py)
ui_immersion._utf8_len = utf8_len
ui_immersion._utf8_prefix = utf8_prefix
ui_immersion._utf8_truncate_units = utf8_truncate_units

local function construct_umg_object(class_path, outer)
    local cls = safe_static_find(class_path)
    if not is_valid(cls) then
        return nil
    end
    if StaticConstructObject ~= nil then
        local ok, obj = pcall(StaticConstructObject, cls, outer)
        if ok and is_valid(obj) then
            return obj
        end
    end
    return nil
end

--- Style one of OUR OWN TextBlocks (font size on its own Font struct, colour, optional shadow & text).
local function style_text_block(txt, size, color, text, shadow)
    if not is_valid(txt) then
        return
    end
    if size then
        pcall(function()
            local font = txt.Font
            if font ~= nil then
                font.Size = size
                txt:SetFont(font)
            end
        end)
    end
    if color then
        safe_call(txt, "SetColorAndOpacity", { SpecifiedColor = color })
    end
    if shadow then
        safe_call(txt, "SetShadowOffset", { X = 1.0, Y = 1.0 })
        safe_call(txt, "SetShadowColorAndOpacity", SHADOW_COLOR)
    end
    if text ~= nil then
        safe_call(txt, "SetText", make_ftext(text))
    end
    safe_call(txt, "SetVisibility", 3) -- HitTestInvisible
end

--- Style a UMG Border as a UE 5.8 RoundedBox (pcall-guarded; falls back to SetBrushColor safely).
local function apply_round_border_brush(border, radius, outline_width, outline_color, half_height)
    if not is_valid(border) then
        return false
    end
    pcall(function() border.IsFocusable = false end)
    local ok = pcall(function()
        local bg = border.Background
        if bg == nil then
            return
        end
        bg.DrawAs = 4 -- ESlateBrushDrawType::RoundedBox
        local os_cfg = bg.OutlineSettings
        if os_cfg ~= nil then
            -- ESlateBrushRoundingType: 1 = HalfHeightRadius (circle on square border), 0 = FixedRadius
            os_cfg.RoundingType = half_height and 1 or 0
            if os_cfg.CornerRadii ~= nil and radius ~= nil then
                os_cfg.CornerRadii.X = radius
                os_cfg.CornerRadii.Y = radius
                os_cfg.CornerRadii.Z = radius
                os_cfg.CornerRadii.W = radius
            end
            if outline_width ~= nil then
                os_cfg.Width = outline_width
            end
            if outline_color ~= nil and os_cfg.Color ~= nil then
                os_cfg.Color.SpecifiedColor = outline_color
                os_cfg.Color.ColorUseRule = 0
            end
            os_cfg.bUseBrushTransparency = false
            bg.OutlineSettings = os_cfg
        end
        border.Background = bg
    end)
    return ok
end

function ui_immersion.new(cfg, ipc_client, launcher)
    local self = setmetatable({}, ui_immersion)
    self.cfg = cfg
    self.ipc = ipc_client
    self.launcher = launcher

    -- Persistent strong references to injected UMG objects (guarded by :IsValid() across travel).
    -- NOTE: the always-on top-left control bar / corner dot were removed (menu-entry redesign); settings now
    -- live on the modal "游戏模式" page (Title menu / Esc game menu / F5).
    self.host_widget = nil
    self.root_canvas = nil
    self.last_mount_attempt_clock = -10.0
    self.last_bar_refresh_clock = -10.0
    self.copy_feedback_until = 0.0
    self.fallback_border = nil
    self.fallback_text = nil
    self.peek_banner_border = nil
    self.peek_banner_text = nil
    self.peek_eye = nil
    self.chat_border = nil
    self.chat_target_label = nil
    self.chat_input = nil
    self.chat_send_label = nil
    self.chat_fab = nil
    self.chat_fab_label = nil
    self._chat_fab_state = { visible = false, hover = false }
    self._chat_fab_visible = false
    self._chat_fab_hover = false
    self._chat_fab_appeared_at = -10.0
    self._chat_fab_pc_prev = false
    self._chat_fab_last_fire = -10.0
    self._chat_fab_armed_at = 0.0
    self._chat_fab_bg_key = nil
    self._chat_fab_rim_hyp = nil
    self._chat_pc_lmb_prev = false
    self._chat_last_click_at = -10.0

    -- Native Title Screen Menu Option (single unified "模式与纯对战" entry injected into WB_Title_C)
    self.title_wb = nil
    self.title_menu_btn = nil
    self.title_menu_nav_btn = nil
    self.title_pure_btn = nil -- backward-compatible alias to title_menu_btn
    self.title_pure_nav_btn = nil
    self.title_ai_btn = nil -- always nil (unified into the single Title entry)
    self.title_ai_nav_btn = nil
    self.last_title_scan_clock = -10.0
    self.title_hooks_registered = false
    self._launching_pure_battle_via_title = false
    self._launching_pure_battle_until = 0.0

    -- Native in-match Esc game menu (UBCS_GameMenuWidget) "模式与纯对战" entry
    self.gm_widget = nil
    self.gm_btn = nil
    self.gm_nav_btn = nil
    self._gm_visible = false
    self._gm_failed_for = nil
    self._last_gm_scan = -10.0
    self._cached_settings_sub = nil

    -- Rising-edge click state for cloned native buttons: key -> { was_pressed, last_click }
    self._native_click = {}

    -- Unified "模式与纯对战" tabbed modal page (own UUserWidget, ZOrder 997; tabs: "ai" | "pure_battle")
    self.page = nil -- { host, canvas, backdrop, buttons = {...}, rows = {...}, tabs = {...} }
    self.page_open = false
    self.page_tab = "ai"
    self.page_pb_mode = nil -- optional override ("title_start" | "in_match") when opened via pure_battle_ui
    self._last_page_mount_attempt = -10.0
    self._last_esc_clock = -10.0
    self._esc_key = nil

    -- Shared modal input state (AI settings page + Pure Battle config page)
    self._modal_holders = {}
    self._modal_pre_cursor_visible = nil
    self._modal_keep_input = false

    -- Cached lightweight UObject references (eliminates 50Hz FindFirstOf on GameThread!)
    self._cached_pc = nil
    self._cached_script_sub = nil
    self._cached_dlg_sub = nil
    self._lmb_key = nil

    -- Voice asset strong-ref cache & currently playing mod AudioComponent (UE 5.8 GC safety)
    self.voice_cache = {}
    self.voice_sound_class = nil
    self.active_mod_voice_comp = nil

    -- Chat input bar state
    self.chat_open = false
    self.chat_had_focus = false
    self.chat_target_idx = 1
    self.chat_target = (cfg.ui and cfg.ui.default_chat_target) or "all"
    for i, t in ipairs(CHAT_TARGETS) do
        if t == self.chat_target then
            self.chat_target_idx = i
            break
        end
    end
    self.input_lock_active = false
    self.input_lock_owner = nil
    self.modal_keys = {}
    self._locks = {} -- tag -> { owner, reason }
    self._deferred_lock_releases = {} -- tag -> { release_at, hard_deadline, owner }
    self.commit_hook_registered = false
    -- Directive UI: chat or deal input, plus the tabletop overlays.
    self.chat_mode = "chat"
    self.chat_hint_label = nil
    self.chat_hyp_pill = nil
    self.chat_hyp_label = nil
    self._chat_hyp_shown = false
    self:init_directive_ui_state()

    -- Fallback dialogue & top-of-table peek banner auto-hide timers
    self.fallback_hide_at = 0
    self.peek_banner_hide_at = 0 -- legacy (peek hint is now driven by self.peek_hint fade timeline)
    -- T2: goddess lines queued while native ChobiScript / WaitNext / native voice is busy
    -- entries: { text, emotion, voice_asset_path, voice_id, opts, enqueued_at, not_before }
    self.pending_dialogue_queue = {}
    self._last_queue_check = -10.0

    -- Optional back-reference to action_executor (attached by hotkeys.new) for per-turn peek marker
    self.executor = nil

    -- T3: system toast channel
    self.toast_border = nil
    self.toast_text = nil
    self.toast_until = 0

    -- T4: Darling first-person subtitle channel
    self.player_line_border = nil
    self.player_line_text = nil
    self.player_line_mark = nil
    self.player_line = nil -- { full, mark, total, shown, started, typed_done_at, hold, visible, source }

    -- T5: peek ambient hint timeline + per-turn residual marker (pink eye)
    self.peek_hint = nil
    self.peek_marker_active = false
    self._peek_flags_ref = nil
    self._last_peek_line = nil

    -- Status tracking (abnormal-state warn toasts) & scene detection
    self.in_match_ui = false
    self._last_srv_status = nil
    self._last_seat_conn = {}
    self._seat_dropped = {}
    self._cached_main_sub = nil
    self._last_main_sub_scan = -10.0
    self._cached_search_sub = nil
    self._last_search_sub_scan = -10.0
    self._cached_progress_sub = nil
    self._last_progress_sub_scan = -10.0
    self._cached_dlg_widget = nil
    self._native_dlg_probe_done = false
    self._last_dlg_widget_scan = -10.0

    -- Render-state caches (avoid redundant UFunction calls at 50 Hz); reset on every (re)mount
    self._opacity_cache = {}
    self._vis_cache = {}
    self._throttled_log_at = {}

    ui_immersion._instance = self
    return self
end

function ui_immersion:log(msg)
    local prefix = (self.cfg.logging and self.cfg.logging.prefix) or "[TipsyGoddessMCP]"
    print(string.format("%s [UI] %s\n", prefix, tostring(msg)))
end

function ui_immersion:log_throttled(key, msg, period)
    local now = os.clock()
    local last = self._throttled_log_at[key]
    if last ~= nil and (now - last) < (period or 5.0) then
        return
    end
    self._throttled_log_at[key] = now
    self:log(msg)
end

--- Read cfg.ui[key] with a default.
function ui_immersion:ui_cfg(key, default)
    local u = self.cfg and self.cfg.ui
    if type(u) == "table" and u[key] ~= nil then
        return u[key]
    end
    return default
end

--- Attach action_executor so the T5 peek marker can follow its per-turn goddess_peeked_this_turn table.
function ui_immersion:attach_executor(executor)
    self.executor = executor
end

function ui_immersion:set_widget_opacity(widget, key, value, force)
    if not is_valid(widget) then
        return
    end
    local last = self._opacity_cache[key]
    if (not force) and last ~= nil then
        if last == value then
            return
        end
        -- Skip tiny intermediate steps, but always land exactly on the 0.0 / 1.0 endpoints
        if math.abs(last - value) < 0.01 and value > 0.0 and value < 1.0 then
            return
        end
    end
    self._opacity_cache[key] = value
    safe_call(widget, "SetRenderOpacity", value)
end

function ui_immersion:set_widget_vis(widget, key, vis, force)
    if not is_valid(widget) then
        return
    end
    if (not force) and self._vis_cache[key] == vis then
        return
    end
    self._vis_cache[key] = vis
    safe_call(widget, "SetVisibility", vis)
end

function ui_immersion:get_cached_dlg_sub()
    if not is_valid(self._cached_dlg_sub) then
        self._cached_dlg_sub = safe_find_first("BCS_DialogueSubsystem")
    end
    return is_valid(self._cached_dlg_sub) and self._cached_dlg_sub or nil
end

function ui_immersion:get_cached_main_sub()
    if is_valid(self._cached_main_sub) then
        return self._cached_main_sub
    end
    local now = os.clock()
    if (now - self._last_main_sub_scan) < 1.0 then
        return nil
    end
    self._last_main_sub_scan = now
    self._cached_main_sub = safe_find_first("BCS_MainGameSubsystem")
    return is_valid(self._cached_main_sub) and self._cached_main_sub or nil
end

function ui_immersion:get_cached_search_sub(now)
    if is_valid(self._cached_search_sub) then
        return self._cached_search_sub
    end
    now = now or os.clock()
    if (now - (self._last_search_sub_scan or -10.0)) < 1.0 then
        return nil
    end
    self._last_search_sub_scan = now
    self._cached_search_sub = safe_find_first("BCS_SearchModeSubsystem")
    return is_valid(self._cached_search_sub) and self._cached_search_sub or nil
end

function ui_immersion:is_in_search_mode(now)
    local search_sub = self:get_cached_search_sub(now)
    if not is_valid(search_sub) then
        return false
    end
    local ok_s, in_search = safe_call(search_sub, "IsInGamePhase")
    return ok_s and in_search == true
end

--- Live (uncached) 3D bar exploration check for discrete input-mode restore transitions.
function ui_immersion:is_search_mode_active_live()
    local search_sub = safe_find_first("BCS_SearchModeSubsystem")
    if not is_valid(search_sub) then
        return false
    end
    local ok_s, in_search = safe_call(search_sub, "IsInGamePhase")
    return ok_s and in_search == true
end

function ui_immersion:get_cached_progress_sub(now)
    if is_valid(self._cached_progress_sub) then
        return self._cached_progress_sub
    end
    now = now or os.clock()
    if (now - (self._last_progress_sub_scan or -10.0)) < 1.0 then
        return nil
    end
    self._last_progress_sub_scan = now
    self._cached_progress_sub = safe_find_first("BCS_PlayerProgressSubsystem")
    return is_valid(self._cached_progress_sub) and self._cached_progress_sub or nil
end

function ui_immersion:read_player_coins_optional(now)
    local prog = self:get_cached_progress_sub(now)
    if not is_valid(prog) then
        return nil
    end
    local ok_c, coins = safe_call(prog, "GetCoin")
    if ok_c and tonumber(coins) ~= nil then
        return math.floor(tonumber(coins))
    end
    return nil
end

--- Keep the main overlay host HitTestInvisible (3) whenever no interactive child (chat bar / round chat button)
--- is visible, and SelfHitTestInvisible (4) only when one of them is shown so empty screen area never blocks clicks.
function ui_immersion:sync_overlay_host_visibility()
    if not is_valid(self.host_widget) then
        return
    end
    local interactive = (self.chat_open == true) or (self._chat_fab_visible == true)
    self:set_widget_vis(self.host_widget, "overlay_host", interactive and 4 or 3)
end

--- The title menu and the bar exploration scene are both outside the active drinking game.
--- "On Title" = the WB_Title_C we already track is in the viewport AND visible, AND the main game is not
--- in its game phase (guards against a hidden title widget lingering under a cutscene / match).
function ui_immersion:is_on_title_screen()
    if not is_valid(self.title_wb) then
        return false
    end
    local ok_v, in_vp = safe_call(self.title_wb, "IsInViewport")
    if ok_v and in_vp == false then
        return false
    end
    local ok_s, shown = safe_call(self.title_wb, "IsVisible")
    if ok_s and shown == false then
        return false
    end
    local main_sub = self:get_cached_main_sub()
    if is_valid(main_sub) then
        local ok, in_match = pcall(state_reader.is_in_match, state_reader, main_sub, nil)
        if ok and in_match == true then
            return false
        end
    end
    return true
end

function ui_immersion:compute_in_match_ui()
    return state_reader:is_in_match(self:get_cached_main_sub(), nil)
end

function ui_immersion:is_chat_open()
    return self.chat_open == true
end

function ui_immersion:get_chat_target()
    return self.chat_target
end

function ui_immersion:cycle_chat_target()
    self.chat_target_idx = (self.chat_target_idx % #CHAT_TARGETS) + 1
    self.chat_target = CHAT_TARGETS[self.chat_target_idx]
    self:refresh_chat_label()
    self:refresh_status_pill()
    self:log("Human chat target switched to: " .. self.chat_target)
    return self.chat_target
end

-- ============================================================================
-- UMG Overlay Construction (Toast + Fallback Subtitle + Peek Hint/Marker + Darling Line + Chat Input)
-- There is deliberately NO always-on control bar / corner dot any more: settings live on the modal
-- "游戏模式" page (see the "AI Settings Page" section), reachable from the game's own menus and F5.
-- ============================================================================

function ui_immersion:on_overlay_lost()
    if self._deferred_lock_releases then
        for tag, _ in pairs(self._deferred_lock_releases) do
            self._deferred_lock_releases[tag] = nil
            if tag == "chat" then
                self:release_chat_input_lock(self:get_cached_pc())
            else
                self:release_input_lock(tag, self:get_cached_pc())
            end
        end
    end
    if self.chat_open then
        pcall(function() self:close_chat_input() end)
    end
    self._chat_fab_visible = false
    self._chat_fab_hover = false
    if is_valid(self.chat_fab) then
        self:set_widget_vis(self.chat_fab, "chat_fab", 1)
    end
    self:sync_overlay_host_visibility()
    self.host_widget = nil
    self.root_canvas = nil
    self.fallback_border = nil
    self.fallback_text = nil
    self.peek_banner_border = nil
    self.peek_banner_text = nil
    self.peek_eye = nil
    self.chat_border = nil
    self.chat_target_label = nil
    self.chat_input = nil
    self.chat_send_label = nil
    self.chat_fab = nil
    self.chat_fab_label = nil
    self._chat_fab_state = { visible = false, hover = false }
    self._chat_fab_visible = false
    self._chat_fab_hover = false
    self._chat_fab_appeared_at = -10.0
    self._chat_fab_pc_prev = false
    self._chat_fab_last_fire = -10.0
    self._chat_fab_armed_at = 0.0
    self._chat_fab_bg_key = nil
    self._chat_fab_rim_hyp = nil
    self._chat_pc_lmb_prev = false
    self._chat_last_click_at = -10.0
    self.chat_hint_label = nil
    self.chat_hyp_pill = nil
    self.chat_hyp_label = nil
    self._chat_hyp_shown = false
    self.toast_border = nil
    self.toast_text = nil
    self.player_line_border = nil
    self.player_line_text = nil
    self.player_line_mark = nil
    self._opacity_cache = {}
    self._vis_cache = {}
    self._cached_pc = nil
    self._cached_dlg_sub = nil
    self._cached_main_sub = nil
    self._cached_search_sub = nil
    self._cached_progress_sub = nil
    self._cached_script_sub = nil
    self._cached_dlg_widget = nil
    self._cached_settings_sub = nil
    self._cached_status_sub = nil
    self._wll = nil
    self._sbl = nil
    self._native_dlg_probe_done = false
    if self._dir_tex then
        for k, tex in pairs(self._dir_tex) do
            if not is_valid(tex) then self._dir_tex[k] = nil end
        end
    end
    if not is_valid(self._hyp_asset) then
        self._hyp_asset = nil
    end
    if ui_immersion._modal and type(ui_immersion._modal.reset_class_cache) == "function" then
        ui_immersion._modal.reset_class_cache()
    end
end

function ui_immersion:ensure_overlay_mounted()
    if is_valid(self.host_widget) and is_valid(self.root_canvas) then
        return true
    end
    if self.host_widget ~= nil or self.root_canvas ~= nil then
        self:on_overlay_lost()
    end

    local pc = get_player_controller()
    if not is_valid(pc) then
        return false
    end

    local wbl = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
    local user_widget_cls = safe_static_find("/Script/UMG.UserWidget")
    if not is_valid(user_widget_cls) then
        return false
    end

    local host = nil
    if is_valid(wbl) then
        local ok, created = safe_call(wbl, "Create", pc, user_widget_cls, pc)
        if ok and is_valid(created) then
            host = created
        end
    end
    if not is_valid(host) then
        host = construct_umg_object("/Script/UMG.UserWidget", pc)
    end
    if not is_valid(host) then
        return false
    end

    local widget_tree = safe_prop(host, "WidgetTree", nil)
    local outer = is_valid(widget_tree) and widget_tree or host

    local canvas = construct_umg_object("/Script/UMG.CanvasPanel", outer)
    if not is_valid(canvas) then
        safe_call(host, "RemoveFromParent")
        return false
    end
    if is_valid(widget_tree) then
        pcall(function() widget_tree.RootWidget = canvas end)
    end
    -- SelfHitTestInvisible (4) so empty canvas area NEVER blocks game clicks/hover
    safe_call(canvas, "SetVisibility", 4)

    local built = {}
    local ok_build, err_build = pcall(function()

    -- 1. Fallback AI Dialogue subtitle banner (bottom-center, collapsed by default)
    local fb_border = construct_umg_object("/Script/UMG.Border", outer)
    local fb_text = construct_umg_object("/Script/UMG.TextBlock", outer)
    if is_valid(fb_border) and is_valid(fb_text) then
        pcall(function()
            fb_border:SetBrushColor({ R = 0.06, G = 0.04, B = 0.09, A = 0.84 })
            fb_border:SetPadding({ Left = 18.0, Top = 10.0, Right = 18.0, Bottom = 10.0 })
            fb_border:SetContent(fb_text)
        end)
        local ok_s, slot = safe_call(canvas, "AddChildToCanvas", fb_border)
        if ok_s and is_valid(slot) then
            pcall(function()
                slot:SetAnchors({ Minimum = { X = 0.5, Y = 0.84 }, Maximum = { X = 0.5, Y = 0.84 } })
                slot:SetAlignment({ X = 0.5, Y = 0.5 })
                slot:SetAutoSize(true)
            end)
        end
        safe_call(fb_border, "SetVisibility", 1) -- Collapsed
    end

    -- 2. Top-of-table Hell Mode ambient peek hint (T5: narrative, near-transparent vignette, opacity fades)
    local peek_border = construct_umg_object("/Script/UMG.Border", outer)
    local peek_text = construct_umg_object("/Script/UMG.TextBlock", outer)
    if is_valid(peek_border) and is_valid(peek_text) then
        pcall(function()
            peek_border:SetBrushColor({ R = 0.08, G = 0.02, B = 0.05, A = 0.28 })
            peek_border:SetPadding({ Left = 26.0, Top = 8.0, Right = 26.0, Bottom = 8.0 })
            peek_border:SetContent(peek_text)
        end)
        style_text_block(peek_text, PEEK_HINT_FONT_SIZE, PEEK_HINT_FG, nil, true)
        local ok_s, slot = safe_call(canvas, "AddChildToCanvas", peek_border)
        if ok_s and is_valid(slot) then
            pcall(function()
                slot:SetAnchors({ Minimum = { X = 0.5, Y = 0.135 }, Maximum = { X = 0.5, Y = 0.135 } })
                slot:SetAlignment({ X = 0.5, Y = 0.5 })
                slot:SetAutoSize(true)
            end)
        end
        safe_call(peek_border, "SetVisibility", 1) -- Collapsed
    end

    -- Keep the small eye beside Esc, clear of subtitles and the transient banner.
    local eye = self:dl_make_image({ outer = outer, canvas = canvas }, "peek_eye", "assets/peek-eye.png", {
        anchor = { X = 0, Y = 0 }, align = { X = 0.5, Y = 0.5 },
        pos = { X = 220, Y = 58 }, size = { X = 78, Y = 52 },
    })

    -- 2c. T3 system toast (top-left, small, no speaker name; no bar above it any more)
    local toast_border = construct_umg_object("/Script/UMG.Border", outer)
    local toast_text = construct_umg_object("/Script/UMG.TextBlock", outer)
    if is_valid(toast_border) and is_valid(toast_text) then
        pcall(function()
            toast_border:SetBrushColor(TOAST_INFO_BG)
            toast_border:SetPadding({ Left = 10.0, Top = 4.0, Right = 10.0, Bottom = 4.0 })
            toast_border:SetContent(toast_text)
        end)
        style_text_block(toast_text, TOAST_FONT_SIZE, CREAM_FG, nil, false)
        local ok_s, slot = safe_call(canvas, "AddChildToCanvas", toast_border)
        if ok_s and is_valid(slot) then
            pcall(function()
                slot:SetPosition({ X = 16.0, Y = 14.0 })
                slot:SetAutoSize(true)
            end)
        end
        safe_call(toast_border, "SetVisibility", 1) -- Collapsed
    end

    -- 2d. T4 Darling first-person subtitle (same anchor as the chat input; only one of them visible at a time)
    local pl_border = construct_umg_object("/Script/UMG.Border", outer)
    local pl_hbox = construct_umg_object("/Script/UMG.HorizontalBox", outer)
    local pl_text = construct_umg_object("/Script/UMG.TextBlock", outer)
    local pl_mark = construct_umg_object("/Script/UMG.TextBlock", outer)
    if is_valid(pl_border) and is_valid(pl_text) then
        local wrap_px = math.min(380, tonumber(self:ui_cfg("player_line_max_width_px", 760)) or 760)
        pcall(function()
            pl_border:SetBrushColor({ R = 0.02, G = 0.03, B = 0.05, A = 0.35 })
            pl_border:SetPadding({ Left = 12.0, Top = 6.0, Right = 12.0, Bottom = 6.0 })
        end)
        style_text_block(pl_text, PLAYER_LINE_FONT_SIZE, PLAYER_LINE_FG, "", true)
        safe_call(pl_text, "SetJustification", 0) -- Left
        local ok_wrap = safe_call(pl_text, "SetWrapTextAt", wrap_px)
        if not ok_wrap then
            pcall(function() pl_text.WrapTextAt = wrap_px end)
        end
        if is_valid(pl_hbox) then
            safe_call(pl_hbox, "AddChildToHorizontalBox", pl_text)
            if is_valid(pl_mark) then
                style_text_block(pl_mark, 14, PLAYER_MARK_FG, "", false)
                local ok_ms, ms = safe_call(pl_hbox, "AddChildToHorizontalBox", pl_mark)
                if ok_ms and is_valid(ms) then
                    pcall(function()
                        ms:SetPadding({ Left = 10.0, Top = 0.0, Right = 0.0, Bottom = 0.0 })
                        ms:SetVerticalAlignment(3) -- VAlign_Bottom
                    end)
                end
                safe_call(pl_mark, "SetVisibility", 1)
            end
            safe_call(pl_border, "SetContent", pl_hbox)
        else
            safe_call(pl_border, "SetContent", pl_text)
            pl_mark = nil
        end
        local anchor_y = tonumber(self:ui_cfg("player_line_anchor_y", 0.90)) or 0.90
        local ok_s, slot = safe_call(canvas, "AddChildToCanvas", pl_border)
        if ok_s and is_valid(slot) then
            pcall(function()
                slot:SetAnchors({ Minimum = { X = 0.03, Y = anchor_y }, Maximum = { X = 0.03, Y = anchor_y } })
                slot:SetAlignment({ X = 0.0, Y = 0.5 })
                slot:SetAutoSize(true)
            end)
        end
        safe_call(pl_border, "SetVisibility", 1) -- Collapsed
    end

    -- 3. Chat Input Bar (bottom-center gothic obsidian + crimson-pink trim, collapsed until T is pressed)
    local chat_border = construct_umg_object("/Script/UMG.Border", outer)
    local chat_inner = construct_umg_object("/Script/UMG.Border", outer)
    local chat_hbox = construct_umg_object("/Script/UMG.HorizontalBox", outer)
    local chat_pill = construct_umg_object("/Script/UMG.Border", outer)
    local chat_label = construct_umg_object("/Script/UMG.TextBlock", outer)
    local chat_hint_label = construct_umg_object("/Script/UMG.TextBlock", outer)
    local chat_send_pill = construct_umg_object("/Script/UMG.Border", outer)
    local chat_send_label = construct_umg_object("/Script/UMG.TextBlock", outer)
    -- v2.0 §8: 「用催眠卡发送」 pill (only shown while a 催眠 card is held; plain 发送 never consumes the card)
    local chat_hyp_pill = construct_umg_object("/Script/UMG.Border", outer)
    local chat_hyp_label = construct_umg_object("/Script/UMG.TextBlock", outer)
    -- Prefer UEditableText (transparent native Slate surface — zero ugly white box!); fallback to EditableTextBox
    local chat_box = construct_umg_object("/Script/UMG.EditableText", outer)
    local chat_is_editable_text = is_valid(chat_box)
    if not chat_is_editable_text then
        chat_box = construct_umg_object("/Script/UMG.EditableTextBox", outer)
    end

    if is_valid(chat_border) and is_valid(chat_box) then
        pcall(function()
            chat_border:SetBrushColor(CHAT_COLORS.accent)
            chat_border:SetPadding({ Left = 4.0, Top = 1.5, Right = 1.5, Bottom = 1.5 })
        end)
        if is_valid(chat_inner) then
            pcall(function()
                chat_inner:SetBrushColor(CHAT_COLORS.surface)
                chat_inner:SetPadding({ Left = 12.0, Top = 7.0, Right = 10.0, Bottom = 7.0 })
            end)
        end
        if is_valid(chat_pill) then
            pcall(function()
                chat_pill:SetBrushColor(CHAT_COLORS.pill_bg)
                chat_pill:SetPadding({ Left = 10.0, Top = 4.0, Right = 10.0, Bottom = 4.0 })
            end)
        end
        if is_valid(chat_label) then
            style_text_block(chat_label, 16, CHAT_COLORS.pill_fg, "", true)
            if is_valid(chat_pill) then
                safe_call(chat_pill, "SetContent", chat_label)
            end
        end
        if is_valid(chat_hint_label) then
            style_text_block(chat_hint_label, 12, CHAT_COLORS.hint_fg, CHAT_KEY_HINT, false)
        end
        if is_valid(chat_send_pill) and is_valid(chat_send_label) then
            pcall(function()
                chat_send_pill:SetBrushColor(CHAT_COLORS.send_bg)
                chat_send_pill:SetPadding({ Left = 14.0, Top = 4.0, Right = 14.0, Bottom = 4.0 })
            end)
            style_text_block(chat_send_label, 16, CHAT_COLORS.send_fg, CHAT_SEND_LABEL, true)
            safe_call(chat_send_pill, "SetContent", chat_send_label)
        end
        if is_valid(chat_hyp_pill) and is_valid(chat_hyp_label) then
            pcall(function()
                chat_hyp_pill:SetBrushColor(CHAT_COLORS.hyp_bg)
                chat_hyp_pill:SetPadding({ Left = 12.0, Top = 4.0, Right = 12.0, Bottom = 4.0 })
            end)
            style_text_block(chat_hyp_label, 15, CHAT_COLORS.send_fg, CHAT_HYPNOSIS_SEND_LABEL, true)
            safe_call(chat_hyp_pill, "SetContent", chat_hyp_label)
        end

        -- Keep Slate focus sticky while chat is open; explicit Enter / Send button / Esc / outside-click control lifecycle
        pcall(function()
            chat_box.ClearKeyboardFocusOnCommit = false
            chat_box.RevertTextOnEscape = false
            chat_box.SelectAllTextWhenFocused = false
            chat_box:SetHintText(make_ftext(CHAT_HINT_TEXT))
            chat_box:SetText(make_ftext(""))
        end)
        -- Style text colour & size safely (keep background transparent on our gothic dark surface)
        pcall(function()
            local st = chat_box.WidgetStyle
            if st ~= nil then
                if st.Font ~= nil then
                    st.Font.Size = 18
                end
                if chat_is_editable_text then
                    if st.ColorAndOpacity ~= nil then
                        st.ColorAndOpacity.SpecifiedColor = CHAT_COLORS.input_fg
                        st.ColorAndOpacity.ColorUseRule = 0
                    end
                else
                    if st.ForegroundColor ~= nil then
                        st.ForegroundColor.SpecifiedColor = CHAT_COLORS.input_fg
                        st.ForegroundColor.ColorUseRule = 0
                    end
                    if st.BackgroundColor ~= nil then
                        st.BackgroundColor.SpecifiedColor = { R = 0.05, G = 0.03, B = 0.08, A = 0.0 }
                        st.BackgroundColor.ColorUseRule = 0
                    end
                end
                chat_box.WidgetStyle = st
            end
        end)

        local container = is_valid(chat_inner) and chat_inner or chat_border
        if is_valid(chat_hbox) then
            local target_widget = is_valid(chat_pill) and chat_pill or chat_label
            if is_valid(target_widget) then
                local ok_ts, ts = safe_call(chat_hbox, "AddChildToHorizontalBox", target_widget)
                if ok_ts and is_valid(ts) then
                    pcall(function()
                        ts:SetVerticalAlignment(2) -- VAlign_Center
                        ts:SetPadding({ Left = 0.0, Top = 0.0, Right = 12.0, Bottom = 0.0 })
                    end)
                end
            end
            local ok_is, islot = safe_call(chat_hbox, "AddChildToHorizontalBox", chat_box)
            if ok_is and is_valid(islot) then
                pcall(function()
                    islot:SetSize({ SizeRule = 1, Value = 1.0 }) -- Fill remaining width
                    islot:SetVerticalAlignment(2) -- VAlign_Center
                    islot:SetPadding({ Left = 0.0, Top = 0.0, Right = 12.0, Bottom = 0.0 })
                end)
            end
            if is_valid(chat_hint_label) then
                local ok_hs, hs = safe_call(chat_hbox, "AddChildToHorizontalBox", chat_hint_label)
                if ok_hs and is_valid(hs) then
                    pcall(function()
                        hs:SetVerticalAlignment(2) -- VAlign_Center
                        hs:SetPadding({ Left = 0.0, Top = 0.0, Right = 10.0, Bottom = 0.0 })
                    end)
                end
            end
            if is_valid(chat_hyp_pill) then
                local ok_hp, hp = safe_call(chat_hbox, "AddChildToHorizontalBox", chat_hyp_pill)
                if ok_hp and is_valid(hp) then
                    pcall(function()
                        hp:SetVerticalAlignment(2) -- VAlign_Center
                        hp:SetPadding({ Left = 0.0, Top = 0.0, Right = 8.0, Bottom = 0.0 })
                    end)
                end
                safe_call(chat_hyp_pill, "SetVisibility", 1) -- Collapsed until a card is held
            end
            if is_valid(chat_send_pill) then
                local ok_ss, ss = safe_call(chat_hbox, "AddChildToHorizontalBox", chat_send_pill)
                if ok_ss and is_valid(ss) then
                    pcall(function()
                        ss:SetVerticalAlignment(2) -- VAlign_Center
                    end)
                end
            end
            safe_call(container, "SetContent", chat_hbox)
        else
            safe_call(container, "SetContent", chat_box)
        end
        if is_valid(chat_inner) then
            safe_call(chat_border, "SetContent", chat_inner)
        end

        local ok_s, slot = safe_call(canvas, "AddChildToCanvas", chat_border)
        if ok_s and is_valid(slot) then
            pcall(function()
                slot:SetAnchors({ Minimum = CHAT_BAR_LAYOUT.anchor, Maximum = CHAT_BAR_LAYOUT.anchor })
                slot:SetAlignment(CHAT_BAR_LAYOUT.align)
                slot:SetPosition(CHAT_BAR_LAYOUT.pos)
                slot:SetSize(CHAT_BAR_LAYOUT.size)
            end)
        end
        safe_call(chat_border, "SetVisibility", 1) -- Collapsed
    end

    -- 4. Small round pure-mouse chat button (bottom-left gothic frame corner; Collapsed outside tabletop matches)
    local chat_fab = construct_umg_object("/Script/UMG.Border", outer)
    local chat_fab_label = construct_umg_object("/Script/UMG.TextBlock", outer)
    if is_valid(chat_fab) and is_valid(chat_fab_label) then
        pcall(function()
            chat_fab:SetBrushColor(CHAT_FAB_COLORS.idle_bg)
            chat_fab:SetPadding({ Left = 0.0, Top = 0.0, Right = 0.0, Bottom = 0.0 })
            chat_fab:SetHorizontalAlignment(2) -- HAlign_Center
            chat_fab:SetVerticalAlignment(2)   -- VAlign_Center
            chat_fab.IsFocusable = false
        end)
        apply_round_border_brush(chat_fab, CHAT_FAB_LAYOUT.size.Y * 0.5, 1.5, CHAT_FAB_COLORS.rim, true)
        style_text_block(chat_fab_label, 16, CHAT_FAB_COLORS.fg, CHAT_FAB_LABEL, true)
        safe_call(chat_fab_label, "SetJustification", 1) -- Center
        safe_call(chat_fab, "SetContent", chat_fab_label)
        local ok_fs, fslot = safe_call(canvas, "AddChildToCanvas", chat_fab)
        if ok_fs and is_valid(fslot) then
            pcall(function()
                fslot:SetAnchors({ Minimum = CHAT_FAB_LAYOUT.anchor, Maximum = CHAT_FAB_LAYOUT.anchor })
                fslot:SetAlignment(CHAT_FAB_LAYOUT.align)
                fslot:SetPosition(CHAT_FAB_LAYOUT.pos)
                fslot:SetAutoSize(false)
                fslot:SetSize(CHAT_FAB_LAYOUT.size)
            end)
        end
        safe_call(chat_fab, "SetVisibility", 1) -- Collapsed until in-match tabletop
    end

    built.fb_border = fb_border
    built.fb_text = fb_text
    built.peek_border = peek_border
    built.peek_text = peek_text
    built.eye = eye
    built.toast_border = toast_border
    built.toast_text = toast_text
    built.pl_border = pl_border
    built.pl_text = pl_text
    built.pl_mark = pl_mark
    built.chat_border = chat_border
    built.chat_label = chat_label
    built.chat_box = chat_box
    built.chat_send_label = chat_send_label
    built.chat_hint_label = chat_hint_label
    built.chat_hyp_pill = chat_hyp_pill
    built.chat_hyp_label = chat_hyp_label
    built.chat_fab = chat_fab
    built.chat_fab_label = chat_fab_label
    end)

    -- Atomic build: only mount and cache after all critical overlay widgets succeed.
    if (not ok_build)
        or not (is_valid(built.fb_border) and is_valid(built.fb_text)
            and is_valid(built.toast_border) and is_valid(built.toast_text)
            and is_valid(built.chat_border) and is_valid(built.chat_box)) then
        self:log("Overlay build aborted (atomic cleanup): " .. tostring(ok_build and "missing critical widget" or err_build))
        safe_call(canvas, "ClearChildren")
        safe_call(host, "RemoveFromParent")
        return false
    end

    local z_order = (self.cfg.ui and self.cfg.ui.overlay_z_order) or 995
    -- Passive overlays should never take focus or capture the native exploration UI.
    safe_call(host, "SetVisibility", 3)
    local ok_add = safe_call(host, "AddToViewport", z_order)
    if not ok_add then
        safe_call(canvas, "ClearChildren")
        safe_call(host, "RemoveFromParent")
        return false
    end

    self.host_widget = host
    self.root_canvas = canvas
    self.fallback_border = built.fb_border
    self.fallback_text = built.fb_text
    self.peek_banner_border = built.peek_border
    self.peek_banner_text = built.peek_text
    self.peek_eye = built.eye and built.eye.w or nil
    self.chat_border = built.chat_border
    self.chat_target_label = built.chat_label
    self.chat_input = built.chat_box
    self.chat_send_label = is_valid(built.chat_send_label) and built.chat_send_label or nil
    self.chat_hint_label = is_valid(built.chat_hint_label) and built.chat_hint_label or nil
    self.chat_hyp_pill = is_valid(built.chat_hyp_pill) and built.chat_hyp_pill or nil
    self.chat_hyp_label = is_valid(built.chat_hyp_label) and built.chat_hyp_label or nil
    self.chat_fab = is_valid(built.chat_fab) and built.chat_fab or nil
    self.chat_fab_label = is_valid(built.chat_fab_label) and built.chat_fab_label or nil
    self._chat_fab_visible = false
    self._chat_fab_hover = false
    self._chat_fab_bg_key = nil
    self._chat_fab_rim_hyp = nil
    self._chat_hyp_shown = false
    self.toast_border = is_valid(built.toast_border) and built.toast_border or nil
    self.toast_text = is_valid(built.toast_text) and built.toast_text or nil
    self.player_line_border = is_valid(built.pl_border) and built.pl_border or nil
    self.player_line_text = is_valid(built.pl_text) and built.pl_text or nil
    self.player_line_mark = is_valid(built.pl_mark) and built.pl_mark or nil

    -- Fresh widgets: drop render-state caches and re-run the native dialogue widget probe for this world
    self._opacity_cache = {}
    self._vis_cache = {}
    self.toast_until = 0
    self.peek_hint = nil
    self._native_dlg_probe_done = false
    if self.player_line ~= nil then
        self.player_line.visible = false
        self.player_line.shown = -1
    end

    self:refresh_chat_label()
    self:refresh_status()
    self:register_commit_hook_once()
    self:log("Mounted immersion overlay (toast / subtitles / chat; no control bar) ZOrder=" .. tostring(z_order))
    return true
end

function ui_immersion:register_commit_hook_once()
    if self.commit_hook_registered or type(RegisterHook) ~= "function" then
        return
    end
    self.commit_hook_registered = true
    -- Hook BOTH UEditableText and UEditableTextBox commit handlers using same_uobj() (never ~= on UE4SS userdata!).
    local function on_commit(ctx, text_param, commit_method_param)
        if not self.chat_open or not is_valid(self.chat_input) then
            return
        end
        local sender_obj = ctx and ctx:get()
        if not is_valid(sender_obj) or not same_uobj(sender_obj, self.chat_input) then
            return
        end
        local method = commit_method_param and commit_method_param:get()
        local committed_text = text_param and safe_text(text_param:get(), "") or ""
        self:handle_chat_commit(committed_text, method)
    end
    pcall(function()
        RegisterHook("/Script/UMG.EditableText:HandleOnTextCommitted", on_commit)
    end)
    pcall(function()
        RegisterHook("/Script/UMG.EditableTextBox:HandleOnTextCommitted", on_commit)
    end)
end

function ui_immersion:refresh_chat_label()
    if not is_valid(self.chat_target_label) then
        return
    end
    local mode = self.chat_mode or "chat"
    if mode ~= "chat" and type(self.directive_chat_pill_text) == "function" then
        safe_call(self.chat_target_label, "SetText", make_ftext(self:directive_chat_pill_text(mode)))
        return
    end
    local who = CHAT_TARGET_CN[self.chat_target] or tostring(self.chat_target)
    safe_call(self.chat_target_label, "SetText", make_ftext("对 " .. who))
end

--- Pill label + key hint + 「用催眠卡发送」 pill for the current chat mode.
function ui_immersion:refresh_chat_chrome()
    self:refresh_chat_label()
    local mode = self.chat_mode or "chat"
    if is_valid(self.chat_hint_label) then
        local hint = CHAT_KEY_HINT
        if mode ~= "chat" and type(self.directive_chat_key_hint) == "function" then
            hint = self:directive_chat_key_hint(mode)
        end
        safe_call(self.chat_hint_label, "SetText", make_ftext(hint))
    end
    if is_valid(self.chat_input) then
        local hint_text = CHAT_HINT_TEXT
        if mode ~= "chat" and type(self.directive_chat_hint_text) == "function" then
            hint_text = self:directive_chat_hint_text(mode)
        end
        safe_call(self.chat_input, "SetHintText", make_ftext(hint_text))
    end
    if is_valid(self.chat_send_label) then
        safe_call(self.chat_send_label, "SetText", make_ftext(mode == "deal" and CHAT_DEAL_SEND_LABEL or CHAT_SEND_LABEL))
    end
    self:refresh_chat_hypnosis_pill()
end

-- ============================================================================
-- Settings actions (shared by the "游戏模式" page, the tgmcp console command and tests).
-- Each keeps the behaviour + system toast of the old control-bar buttons.
-- ============================================================================

function ui_immersion:action_toggle_server()
    if not self.launcher then
        return nil
    end
    local ok, state_msg = self.launcher:toggle_server()
    self:log(string.format("Setting [连接服务] -> ok=%s (%s)", tostring(ok), tostring(state_msg)))
    self:show_system_toast((state_msg == "stopping") and "连接服务正在关闭…" or "连接服务正在启动…", "info")
    return state_msg
end

function ui_immersion:action_cycle_goddess_mode()
    if not self.ipc then
        return nil
    end
    local mode = self.ipc:cycle_goddess_mode()
    self:log("Setting [女神] -> mode=" .. tostring(mode))
    self:show_system_toast("游戏模式 · " .. (GODDESS_MODE_CN[mode] or GODDESS_MODE_CN.off), "info")
    return mode
end

function ui_immersion:action_toggle_player_ai()
    if not self.ipc then
        return nil
    end
    local is_paused = self.ipc:toggle_seat_pause("player")
    self:log("Setting [由 AI 替我出手] -> paused=" .. tostring(is_paused))
    self:show_system_toast(is_paused and "由 AI 替我出手：关闭" or "由 AI 替我出手：开启", "info")
    return is_paused
end

function ui_immersion:action_toggle_fast_forward()
    if not self.ipc then
        return nil
    end
    local enabled = self.ipc:toggle_fast_forward()
    self:log("Setting [加速演出] -> fast_forward=" .. tostring(enabled))
    self:show_system_toast(enabled and "加速演出：开启" or "加速演出：关闭", "info")
    return enabled
end

function ui_immersion:action_cycle_chat_target()
    local t = self:cycle_chat_target()
    self:show_system_toast("对话对象：" .. (CHAT_TARGET_CN[t] or tostring(t)), "info")
    return t
end

function ui_immersion:get_endpoint_url(seat)
    local base = (self.cfg.server and self.cfg.server.base_url) or "http://127.0.0.1:47651"
    return base .. "/mcp/" .. tostring(seat or "goddess")
end

function ui_immersion:action_copy_endpoint(seat)
    local url = self:get_endpoint_url(seat)
    local copied = false
    if self.launcher then
        local ok_c, got_url = self.launcher:copy_endpoint(seat)
        url = got_url or url
        copied = (ok_c == true)
    end
    self.copied_seat = copied and seat or nil
    self.copy_feedback_until = os.clock() + 2.0
    self:log("Setting [接入地址] copy -> " .. url .. " (clipboard ok=" .. tostring(copied) .. ")")
    self:show_system_toast(copied and ENDPOINT_LABEL[seat] .. "已复制" or "复制失败，请手动抄写 " .. url,
        copied and "info" or "warn")
    return url
end

function ui_immersion:action_toggle_pure_mode()
    if not self.ipc then
        return nil
    end
    local enabled = self.ipc:toggle_pure_battle_mode()
    self:log("Setting [纯对战] -> pure_battle_mode=" .. tostring(enabled))
    self:show_system_toast(enabled and "纯对战设置：开启" or "纯对战设置：关闭", "info")
    return enabled
end

--- Open the Pure Battle tab of the unified modal page. mode = "title_start" | "in_match".
function ui_immersion:open_pure_battle_config(mode, opts)
    opts = opts or {}
    local pb = get_pure_battle_ui()
    if pb and type(pb.sync_draft_from_ipc) == "function" then
        pcall(function() pb:sync_draft_from_ipc() end)
    end
    local open_opts = shallow_copy(opts)
    open_opts.tab = "pure_battle"
    open_opts.pb_mode = mode
    if self.page_open then
        self.page_pb_mode = mode or self.page_pb_mode
        self:set_settings_tab("pure_battle")
        self:log("Switched unified page to Pure Battle tab (mode=" .. tostring(mode) .. ")")
        return true
    end
    local ok = self:open_ai_settings_page(open_opts)
    if ok then
        self:log("Pure Battle config tab opened (mode=" .. tostring(mode) .. ")")
    end
    return ok
end

--- Legacy dispatcher (kept for main.lua's `tgmcp click <id>` console command and older callers).
function ui_immersion:on_bar_button_clicked(id)
    if id == "server" then
        self:action_toggle_server()
    elseif id == "goddess" then
        self:action_cycle_goddess_mode()
    elseif id == "player" then
        self:action_toggle_player_ai()
    elseif id == "fast_forward" then
        self:action_toggle_fast_forward()
    elseif id == "chat_target" then
        self:action_cycle_chat_target()
    elseif id == "chat" then
        self:toggle_chat_input()
    elseif COPY_SEATS[id] then
        self:action_copy_endpoint(COPY_SEATS[id])
    elseif id == "pure" then
        self:action_toggle_pure_mode()
    elseif id == "title_pure_battle" then
        self:open_pure_battle_config("title_start")
    elseif id == "pb_config" then
        self:open_pure_battle_config(self:is_on_title_screen() and "title_start" or "in_match",
            { keep_input_mode = self._modal_keep_input })
    elseif id == "ai_settings" or id == "toggle" then
        self:toggle_ai_settings_page()
    elseif id == "back" then
        self:close_ai_settings_page()
    end
    self:refresh_status()
end

function ui_immersion:get_cached_pc()
    if is_valid(self._cached_pc) then
        return self._cached_pc
    end
    local pc = get_player_controller()
    if is_valid(pc) then
        self._cached_pc = pc
        return pc
    end
    return nil
end

function ui_immersion:register_title_menu_hooks_once()
    if self.title_hooks_registered or type(RegisterHook) ~= "function" then
        return
    end
    local normal_entries = {
        "/Game/Bacchus/Art/UI/Title/WB_Title.WB_Title_C:BndEvt__WB_Title_Button_NewGame_K2Node_ComponentBoundEvent_5_OnPressedEvent__DelegateSignature",
        "/Game/Bacchus/Art/UI/Title/WB_Title.WB_Title_C:BndEvt__WB_Title_Button_Continue_K2Node_ComponentBoundEvent_6_OnPressedEvent__DelegateSignature",
        "/Game/Bacchus/Art/UI/Title/WB_Title.WB_Title_C:BndEvt__WB_Title_Button_Challenge_K2Node_ComponentBoundEvent_4_OnPressedEvent__DelegateSignature",
    }
    local hooked_any = false
    for _, fn_path in ipairs(normal_entries) do
        local ok = pcall(function()
            RegisterHook(fn_path, function()
                local now = os.clock()
                if self._launching_pure_battle_via_title or now < (self._launching_pure_battle_until or 0.0) then
                    return
                end
                if self.executor then
                    self.executor:close_pure_battle_for_title("native_title_entry")
                end
                -- Player chose a normal Title menu mode (New Game / Continue / Challenge):
                -- reset pure_battle_mode & fast_forward to false so Story/Challenge are 100% vanilla!
                if self.ipc and (self.ipc:is_pure_battle_mode() or self.ipc:is_fast_forward()) then
                    self.ipc:set_ui_settings({ pure_battle_mode = false, fast_forward = false })
                    self:refresh_control_bar()
                    self:log("Native Title mode pressed -> reset pure_battle_mode=false, fast_forward=false (vanilla mode)")
                end
            end)
        end)
        if ok then
            hooked_any = true
        end
    end
    if hooked_any then
        self.title_hooks_registered = true
        self:log("Registered native WB_Title_C mode reset hooks (NewGame / Continue / Challenge).")
    end
end

--- Create (but do not parent) a clone of a native UINav button (UWB_UINavButton_UseImage_C & friends):
--- same class, and the template's width/height override, font size, button style and text colours.
--- Copy the per-instance look (ragged image style, text colours, font size; optionally size) from a live native
--- WB_UINavButton_UseImage_C. A freshly created instance only has the class-default (plain white) style.
local function copy_native_button_style(dst, src, with_size)
    if not (is_valid(dst) and is_valid(src)) then
        return false
    end
    local ok = pcall(function()
        if with_size then
            local w_ovr = safe_prop(src, "In Width Override", nil)
            local h_ovr = safe_prop(src, "In Height Override", nil)
            if type(w_ovr) == "number" and w_ovr > 0 then dst["In Width Override"] = w_ovr end
            if type(h_ovr) == "number" and h_ovr > 0 then dst["In Height Override"] = h_ovr end
        end
        local f_sz = safe_prop(src, "FontSize", nil)
        if type(f_sz) == "number" and f_sz > 0 then dst["FontSize"] = f_sz end
        local style = safe_prop(src, "Button Style", nil)
        if style ~= nil then dst["Button Style"] = style end
        local def_col = safe_prop(src, "TextDefaultColor", nil)
        if def_col ~= nil then dst.TextDefaultColor = def_col end
        local nav_col = safe_prop(src, "TextNavigatedColor", nil)
        if nav_col ~= nil then dst.TextNavigatedColor = nav_col end
    end)
    return ok
end

local function clone_native_nav_button(tpl, pc, wbl)
    local ok_cls, btn_cls = pcall(function() return tpl:GetClass() end)
    if (not ok_cls) or (not is_valid(btn_cls)) or (not is_valid(pc)) or (not is_valid(wbl)) then
        return nil
    end
    local ok_cr, btn = safe_call(wbl, "Create", pc, btn_cls, pc)
    if (not ok_cr) or (not is_valid(btn)) then
        return nil
    end
    copy_native_button_style(btn, tpl, true)
    return btn
end

--- After parenting: run PreConstruct, set the label and make the inner UButton non-focusable (zero focus steal).
local function finish_native_nav_button(btn, label)
    safe_call(btn, "PreConstruct", false)
    safe_call(btn, "SetText", make_ftext(label))
    local inner_txt = safe_prop(btn, "NavText", nil)
    if is_valid(inner_txt) then
        safe_call(inner_txt, "SetText", make_ftext(label))
    end
    local nav_btn = safe_prop(btn, "NavButton", nil)
    if is_valid(nav_btn) then
        pcall(function() nav_btn.IsFocusable = false end)
    end
    return is_valid(nav_btn) and nav_btn or nil
end

local function copy_slot_layout(dst_slot, pad, halign)
    if not is_valid(dst_slot) then
        return
    end
    pcall(function()
        if pad ~= nil then dst_slot:SetPadding(pad) end
        if halign ~= nil then dst_slot:SetHorizontalAlignment(halign) end
    end)
end

--- One log line listing the Title menu column: name:visibility for each child (diagnoses hidden entries).
function ui_immersion:log_title_menu_children(container, tag)
    if not is_valid(container) then
        return
    end
    local parts = {}
    local ok_n, n = safe_call(container, "GetChildrenCount")
    for i = 0, ((ok_n and tonumber(n)) or 0) - 1 do
        local ok_c, ch = safe_call(container, "GetChildAt", i)
        if ok_c and is_valid(ch) then
            local ok_nm, nm = safe_call(ch, "GetName")
            local ok_v, vis = safe_call(ch, "GetVisibility")
            local label = ""
            if same_uobj(ch, self.title_menu_btn) then label = "=" .. UNIFIED_MENU_LABEL end
            parts[#parts + 1] = tostring(ok_nm and nm or "?") .. label .. ":" .. tostring(ok_v and vis or "?")
        end
    end
    self:log("[TitleMenu] " .. tostring(tag) .. ": " .. table.concat(parts, ", "))
end

-- WB_Title animates each native row independently. The injected row is not
-- bound to its animation tracks, so follow the adjacent, always-present Settings row.
function ui_immersion:sync_title_button()
    local button = self.title_menu_btn
    if not is_valid(button) then return false end
    local settings = safe_prop(self.title_wb, "Button_Setting", nil)
    local ok, visibility = safe_call(settings, "GetVisibility")
    local _, opacity = safe_call(settings, "GetRenderOpacity")
    if not ok or type(opacity) ~= "number" or visibility == 1 or visibility == 2 then
        safe_call(button, "SetVisibility", (ok and visibility == 1) and 1 or 2)
        return false
    end

    local _, enabled = safe_call(settings, "GetIsEnabled")
    local ready = opacity >= 1 and enabled ~= false and (visibility == 0 or visibility == 4)
    -- Hidden retains the row's layout. HitTestInvisible prevents input mid-transition.
    local target_vis = opacity <= 0 and 2 or (ready and visibility or 3)
    local _, current_vis = safe_call(button, "GetVisibility")
    if target_vis ~= current_vis then safe_call(button, "SetVisibility", target_vis) end
    local _, current_opacity = safe_call(button, "GetRenderOpacity")
    if current_opacity ~= opacity then safe_call(button, "SetRenderOpacity", opacity) end
    local transform = safe_prop(settings, "RenderTransform", nil)
    if transform then
        local offset = transform.Translation
        if offset.X ~= self._title_x or offset.Y ~= self._title_y then
            self._title_x, self._title_y = offset.X, offset.Y
            safe_call(button, "SetRenderTranslation", { X = offset.X, Y = offset.Y })
        end
    end
    return ready
end

--- Inject a single unified 「模式与纯对战」 button into the native WB_Title_C menu.
function ui_immersion:ensure_title_menu_buttons()
    if is_valid(self.title_menu_btn) and is_valid(self.title_wb) then
        return true
    end
    local wb_title = safe_find_first("WB_Title_C")
    if not is_valid(wb_title) then
        self.title_wb = nil
        self.title_menu_btn = nil
        self.title_menu_nav_btn = nil
        self.title_pure_btn = nil
        self.title_pure_nav_btn = nil
        self.title_ai_btn = nil
        self.title_ai_nav_btn = nil
        return false
    end

    -- Register hooks on native Title menu buttons so Story/Continue/Challenge reset Pure Battle cleanly
    self:register_title_menu_hooks_once()

    -- Clone a VISIBLE native entry: on a fresh save Button_Challenge is Collapsed until unlocked, and a clone
    -- of it is laid out/hidden like it. The anchor (insert after) stays the last visible of Challenge/Continue/NewGame.
    local tpl = nil
    for _, pname in ipairs({ "Button_Challenge", "Button_Continue", "Button_NewGame" }) do
        local cand = safe_prop(wb_title, pname, nil)
        if is_valid(cand) then
            local ok_v, vis = safe_call(cand, "GetVisibility")
            local shown = (not ok_v) or vis == nil or vis == 0 or vis == 3 or vis == 4
            if shown then
                tpl = cand
                break
            end
            tpl = tpl or cand -- last-resort template if every candidate is hidden
        end
    end
    if not is_valid(tpl) then
        return false
    end

    local ok_par, container = safe_call(tpl, "GetParent")
    if (not ok_par) or (not is_valid(container)) then
        return false
    end

    local pc = self:get_cached_pc()
    local wbl = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
    local menu_btn = clone_native_nav_button(tpl, pc, wbl)
    if not is_valid(menu_btn) then
        return false
    end

    local tpl_slot = safe_prop(tpl, "Slot", nil)
    local saved_pad = is_valid(tpl_slot) and safe_prop(tpl_slot, "Padding", nil) or nil
    local saved_halign = is_valid(tpl_slot) and safe_prop(tpl_slot, "HorizontalAlignment", nil) or nil

    -- Capture trailing buttons (Setting / Credits / Exit) so our single unified option sits right below Challenge/Continue
    local trailing_widgets = {}
    local trailing_names = { "Button_Setting", "Button_Credits", "Button_DeleteSaveGame", "Button_Exit" }
    for _, pname in ipairs(trailing_names) do
        local tw = safe_prop(wb_title, pname, nil)
        if is_valid(tw) then
            local ok_p, tp = safe_call(tw, "GetParent")
            if ok_p and is_valid(tp) and same_uobj(tp, container) then
                local ts = safe_prop(tw, "Slot", nil)
                trailing_widgets[#trailing_widgets + 1] = {
                    widget = tw,
                    pad = is_valid(ts) and safe_prop(ts, "Padding", nil) or nil,
                    halign = is_valid(ts) and safe_prop(ts, "HorizontalAlignment", nil) or nil,
                }
            end
        end
    end

    for _, item in ipairs(trailing_widgets) do
        safe_call(container, "RemoveChild", item.widget)
    end

    local function add_to_container(w)
        local ok_a, slot = safe_call(container, "AddChildToVerticalBox", w)
        if (not ok_a) or (not is_valid(slot)) then
            ok_a, slot = safe_call(container, "AddChild", w)
        end
        return ok_a, slot
    end

    safe_call(menu_btn, "SetVisibility", 2) -- reserve space without a one-frame flash
    local ok_add, new_slot = add_to_container(menu_btn)
    if not ok_add then
        -- Restore removed trailing widgets before bailing out
        for _, item in ipairs(trailing_widgets) do
            safe_call(container, "AddChild", item.widget)
        end
        return false
    end
    copy_slot_layout(new_slot, saved_pad, saved_halign)

    for _, item in ipairs(trailing_widgets) do
        local ok_re, rslot = add_to_container(item.widget)
        if ok_re then
            copy_slot_layout(rslot, item.pad, item.halign)
        end
    end

    local menu_nav = finish_native_nav_button(menu_btn, UNIFIED_MENU_LABEL)
    local ok_tn, tpl_name = safe_call(tpl, "GetName")

    self.title_wb = wb_title
    self.title_menu_btn = menu_btn
    self._title_x, self._title_y = nil, nil
    self:sync_title_button()
    self.title_menu_nav_btn = menu_nav
    self.title_pure_btn = menu_btn -- backward-compatible alias
    self.title_pure_nav_btn = menu_nav
    self.title_ai_btn = nil
    self.title_ai_nav_btn = nil
    self._native_click.title_menu = nil
    self._native_click.title_pure = nil
    self._native_click.title_ai = nil
    self:log_title_menu_children(container, "after inject (template=" .. tostring(ok_tn and tpl_name or "?") .. ")")
    self:log("Injected unified native Title Screen menu option: '" .. UNIFIED_MENU_LABEL
        .. "' (" .. obj_class_name(menu_btn) .. ")")
    return true
end

--- Backward-compatible name.
function ui_immersion:ensure_title_pure_battle_button()
    return self:ensure_title_menu_buttons()
end

function ui_immersion:launch_pure_battle_from_title()
    if self.executor and type(self.executor.begin_pure_battle_disk_guard) == "function"
        and not self.executor:begin_pure_battle_disk_guard() then
        self:show_system_toast("剧情存档尚未备份完成，未启动纯对战。", "warn")
        return false
    end
    self:log("Title menu option [纯对战设置] activated -> pure_battle_mode=true, fast_forward=false")
    if self.ipc then
        self.ipc:set_ui_settings({ pure_battle_mode = true, fast_forward = false })
    end
    self._launching_pure_battle_via_title = true
    self._launching_pure_battle_until = os.clock() + 3.0
    self:refresh_control_bar()

    local launched = false
    local ok_launch, err_launch = pcall(function()
        local wb_title = is_valid(self.title_wb) and self.title_wb or safe_find_first("WB_Title_C")
        if is_valid(wb_title) then
            local prog = safe_find_first("BCS_PlayerProgressSubsystem")
            local has_save = false
            if is_valid(prog) then
                local ok_s, res_s = safe_call(prog, "DoesSaveDataExist")
                has_save = (ok_s and res_s == true)
            end
            if has_save then
                launched = safe_call(wb_title, "BndEvt__WB_Title_Button_Continue_K2Node_ComponentBoundEvent_6_OnPressedEvent__DelegateSignature")
            end
            if not launched then
                launched = safe_call(wb_title, "Start New Game")
            end
        end
        if not launched then
            local gs = safe_static_find("/Script/Engine.Default__GameplayStatics")
            local pc = self:get_cached_pc()
            if is_valid(gs) and is_valid(pc) then
                launched = safe_call(gs, "OpenLevel", pc, make_fname("LV_Sandbox_MainGame"), true, "")
            end
        end
    end)
    self._launching_pure_battle_via_title = false
    if not ok_launch then
        self:log("launch_pure_battle_from_title error: " .. tostring(err_launch))
        launched = false
    end
    if not launched then
        self._launching_pure_battle_until = 0.0
        if self.executor and type(self.executor.finish_pure_battle_disk_guard) == "function" then
            pcall(function() self.executor:finish_pure_battle_disk_guard("launch_failed") end)
        end
        if self.ipc then self.ipc:set_ui_settings({ pure_battle_mode = false }) end
    end
    self:log("Launched Pure Battle Mode from Title menu (ok=" .. tostring(launched) .. ")")
    return launched
end

-- ============================================================================
-- Click detection for cloned native buttons (zero focus steal: IsPressed OR LMB down + IsHovered,
-- rising edge, debounce). Used by the Title options and the Esc game-menu entry.
-- ============================================================================

function ui_immersion:get_lmb_state()
    local blocked = self:is_chat_input_closing()
    local pc = self:get_cached_pc()
    if not is_valid(pc) then
        return false, false, blocked
    end
    if self._lmb_key == nil then
        self._lmb_key = { KeyName = make_fname("LeftMouseButton") }
    end
    local ok_d, is_down = safe_call(pc, "IsInputKeyDown", self._lmb_key)
    local ok_j, just_pressed = safe_call(pc, "WasInputKeyJustPressed", self._lmb_key)
    local just = (ok_j and just_pressed == true) or self.modal_keys.LeftMouseButton == true
    -- Preserve down-state tracking while the closing chat consumes the edge.
    return (ok_d and is_down == true) or just, just and not blocked, blocked
end

function ui_immersion:get_lmb_active()
    local down, _, blocked = self:get_lmb_state()
    if not blocked then return down end
end

function ui_immersion:poll_lmb_edge(prev_down)
    local down, just, blocked = self:get_lmb_state()
    local edge = not blocked and (just or (down and not prev_down))
    return down, edge
end

--- Poll one button; returns true on a debounced rising edge. state = { was_pressed, last_click }.
local function poll_button_edge(btn, state, lmb_active, now, debounce)
    if lmb_active == nil then
        state.was_pressed = true
        return false
    end
    if not is_valid(btn) then
        state.was_pressed = false
        return false
    end
    local ok_p, pressed = safe_call(btn, "IsPressed")
    local ok_h, hovered = safe_call(btn, "IsHovered")
    local is_pressed = (ok_p and pressed == true) or (lmb_active and ok_h and hovered == true)
    if is_pressed and (not state.was_pressed) and (now - (state.last_click or -10.0)) >= debounce then
        state.last_click = now
        state.was_pressed = true
        return true
    elseif not is_pressed then
        state.was_pressed = false
    end
    return false
end
ui_immersion._poll_button_edge = poll_button_edge

function ui_immersion:poll_native_button(key, btn, nav_btn, lmb_active, now, debounce, callback)
    local target = is_valid(nav_btn) and nav_btn or btn
    if not is_valid(target) then
        return
    end
    local st = self._native_click[key]
    if st == nil then
        st = { was_pressed = false, last_click = -10.0 }
        self._native_click[key] = st
    end
    if poll_button_edge(target, st, lmb_active, now, debounce) then
        local ok_cb, err_cb = pcall(callback)
        if not ok_cb then
            self:log("Native button '" .. tostring(key) .. "' error: " .. tostring(err_cb))
        end
    end
end

function ui_immersion:poll_native_menu_clicks(now)
    local has_title = self:sync_title_button()
    if not has_title and is_valid(self.title_menu_btn) then
        local state = self._native_click.title_menu or {}
        state.was_pressed = true -- a press begun while hidden cannot open the page
        self._native_click.title_menu = state
    end
    local has_gm = self._gm_visible and is_valid(self.gm_btn)
    if (not has_title) and (not has_gm) then
        return
    end
    -- A modal page covers the native menus (its backdrop blocks hover): never fire native entries under it
    if self:is_any_modal_open() or self.chat_open then
        for _, st in pairs(self._native_click) do
            st.was_pressed = true -- require a fresh press after the page closes
        end
        return
    end
    local lmb_active = self:get_lmb_active()
    if has_title then
        self:poll_native_button("title_menu", self.title_menu_btn, self.title_menu_nav_btn, lmb_active, now, 0.5, function()
            self:on_title_mod_menu_clicked()
        end)
    end
    if has_gm then
        self:poll_native_button("gm_ai", self.gm_btn, self.gm_nav_btn, lmb_active, now, 0.5, function()
            self:log("Game menu option [" .. UNIFIED_MENU_LABEL .. "] clicked")
            self:open_ai_settings_page({ keep_input_mode = true, tab = "ai" })
        end)
    end
end

--- Unified Title 「模式与纯对战」 button: opens the unified tabbed modal page.
function ui_immersion:on_title_mod_menu_clicked()
    self:log("Title menu option [" .. UNIFIED_MENU_LABEL .. "] clicked -> opening unified modal page")
    return self:open_ai_settings_page({ tab = "ai", pb_mode = "title_start" })
end

--- Backward-compatible name (opens directly to the Pure Battle tab in title_start mode).
function ui_immersion:on_title_pure_battle_clicked()
    self:log("Title menu Pure Battle shortcut -> opening unified page on Pure Battle tab")
    return self:open_pure_battle_config("title_start")
end

-- ============================================================================
-- In-match Esc game menu (UBCS_GameMenuWidget) entry: clone SettingButton -> 「游戏模式」
-- Polled at >= 0.5 s; FindFirstOf only while the native menu is reported open (or the gate is unknown).
-- ============================================================================

local function widget_is_shown(w)
    if not is_valid(w) then
        return false
    end
    local ok_v, in_vp = safe_call(w, "IsInViewport")
    if ok_v and in_vp == false then
        return false
    end
    local ok_s, shown = safe_call(w, "IsVisible")
    if ok_s and shown == false then
        return false
    end
    return true
end

function ui_immersion:is_game_menu_open()
    if self._gm_visible == true then
        return true
    end
    if not is_valid(self._cached_settings_sub) then
        local now = os.clock()
        if (now - (self._last_settings_sub_scan or -10.0)) >= 1.0 then
            self._last_settings_sub_scan = now
            self._cached_settings_sub = safe_find_first("BCS_UserSettingsSubsystem")
        end
    end
    if is_valid(self._cached_settings_sub) then
        local ok_o, open = safe_call(self._cached_settings_sub, "IsGameMenuOpen")
        if ok_o and open == true then
            return true
        end
    end
    return false
end

function ui_immersion:find_game_menu_widget()
    if not is_valid(self._cached_settings_sub) then
        self._cached_settings_sub = safe_find_first("BCS_UserSettingsSubsystem")
    end
    if is_valid(self._cached_settings_sub) then
        local ok_o, open = safe_call(self._cached_settings_sub, "IsGameMenuOpen")
        if ok_o and open == false then
            return nil
        end
    end
    local names = self:ui_cfg("game_menu_widget_classes", nil)
    if type(names) ~= "table" or #names == 0 then
        names = DEFAULT_GAME_MENU_CLASSES
    end
    for _, cls_name in ipairs(names) do
        local w = safe_find_first(cls_name)
        if is_valid(w) and widget_is_shown(w) then
            return w
        end
    end
    return nil
end

function ui_immersion:scan_game_menu(now)
    if self:ui_cfg("game_menu_entry", true) == false then
        return
    end
    if (now - self._last_gm_scan) < 0.5 then
        return
    end
    self._last_gm_scan = now
    local w = self.gm_widget
    if not (is_valid(w) and widget_is_shown(w)) then
        w = self:find_game_menu_widget()
    end
    if not is_valid(w) then
        self._gm_visible = false
        return
    end
    self._gm_visible = true
    local still_parented = false
    if is_valid(self.gm_btn) then
        local ok_p, parent = safe_call(self.gm_btn, "GetParent")
        still_parented = ok_p and is_valid(parent)
    end
    if same_uobj(w, self.gm_widget) and still_parented then
        return
    end
    -- New (or recreated) game menu widget: (re)inject once; never retry a widget that already failed
    self.gm_widget = w
    self.gm_btn = nil
    self.gm_nav_btn = nil
    self._native_click.gm_ai = nil
    if same_uobj(self._gm_failed_for, w) then
        return
    end
    local ok_i, res = pcall(function() return self:inject_game_menu_button(w) end)
    if not ok_i or res ~= true then
        self._gm_failed_for = w
        self:log("Game menu entry injection failed (" .. tostring(ok_i and res or "error") .. ")")
    end
end

local function widget_name(w)
    local ok, n = pcall(function() return w:GetFName():ToString() end)
    if ok and n ~= nil then
        return tostring(n)
    end
    return obj_class_name(w)
end

local function read_margin(m)
    if m == nil then
        return nil
    end
    local ok, t = pcall(function()
        return {
            Left = tonumber(m.Left) or 0.0, Top = tonumber(m.Top) or 0.0,
            Right = tonumber(m.Right) or 0.0, Bottom = tonumber(m.Bottom) or 0.0,
        }
    end)
    return ok and t or nil
end

--- Snapshot a panel child's slot layout (VerticalBoxSlot: Padding / H+V alignment / Size) as plain Lua values.
local function snapshot_slot(w)
    local slot = safe_prop(w, "Slot", nil)
    if not is_valid(slot) then
        return {}
    end
    local snap = {
        pad = read_margin(safe_prop(slot, "Padding", nil)),
        halign = safe_prop(slot, "HorizontalAlignment", nil),
        valign = safe_prop(slot, "VerticalAlignment", nil),
    }
    local size = safe_prop(slot, "Size", nil)
    if size ~= nil then
        pcall(function() snap.size = { SizeRule = tonumber(size.SizeRule) or 0, Value = tonumber(size.Value) or 1.0 } end)
    end
    return snap
end

local function apply_slot(slot, snap)
    if not is_valid(slot) or snap == nil then
        return
    end
    if snap.pad then pcall(function() slot:SetPadding(snap.pad) end) end
    if snap.halign ~= nil then pcall(function() slot:SetHorizontalAlignment(snap.halign) end) end
    if snap.valign ~= nil then pcall(function() slot:SetVerticalAlignment(snap.valign) end) end
    if snap.size ~= nil then pcall(function() slot:SetSize(snap.size) end) end
end

local function list_children(panel)
    local out = {}
    local ok_n, n = safe_call(panel, "GetChildrenCount")
    if ok_n and type(n) == "number" then
        for i = 0, n - 1 do
            local ok_c, c = safe_call(panel, "GetChildAt", i)
            if ok_c and is_valid(c) then
                out[#out + 1] = c
            end
        end
    end
    return out
end

local function names_of(list)
    local t = {}
    for _, w in ipairs(list) do
        t[#t + 1] = widget_name(w)
    end
    return table.concat(t, ",")
end

local function add_to_panel(panel, w)
    local ok_a, slot = safe_call(panel, "AddChildToVerticalBox", w)
    if (not ok_a) or (not is_valid(slot)) then
        ok_a, slot = safe_call(panel, "AddChild", w)
    end
    if ok_a and not is_valid(slot) then
        slot = safe_prop(w, "Slot", nil)
    end
    return ok_a, slot
end

function ui_immersion:inject_game_menu_button(menu)
    local tpl = safe_prop(menu, "SettingButton", nil)
    if not is_valid(tpl) then
        return "no SettingButton"
    end
    local ok_par, parent = safe_call(tpl, "GetParent")
    if (not ok_par) or (not is_valid(parent)) then
        return "SettingButton has no parent panel"
    end
    local pc = self:get_cached_pc()
    local wbl = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
    local btn = clone_native_nav_button(tpl, pc, wbl)
    if not is_valid(btn) then
        return "clone of " .. obj_class_name(tpl) .. " failed"
    end
    local tpl_snap = snapshot_slot(tpl)

    -- Place ours directly after SettingButton: remove the children after it, add ours, re-add them in their
    -- original order with their original slot layout (UPanelWidget RemoveChild / AddChild only).
    local children = list_children(parent)
    local tpl_idx = nil
    for i, c in ipairs(children) do
        if same_uobj(c, tpl) then
            tpl_idx = i
            break
        end
    end
    local method
    if tpl_idx ~= nil then
        method = "reorder"
        self:log("[GameMenu] child order before: " .. names_of(children))
        local trailing = {}
        for i = tpl_idx + 1, #children do
            trailing[#trailing + 1] = { widget = children[i], snap = snapshot_slot(children[i]) }
        end
        for _, t in ipairs(trailing) do
            safe_call(parent, "RemoveChild", t.widget)
        end
        local ok_a, slot = add_to_panel(parent, btn)
        if not ok_a then
            for _, t in ipairs(trailing) do
                local _, rs = add_to_panel(parent, t.widget)
                apply_slot(rs, t.snap)
            end
            return "AddChild failed on " .. obj_class_name(parent)
        end
        apply_slot(slot, tpl_snap)
        for _, t in ipairs(trailing) do
            local _, rs = add_to_panel(parent, t.widget)
            apply_slot(rs, t.snap)
        end
        self:log("[GameMenu] child order after:  " .. names_of(list_children(parent)))
        if self:ui_cfg("game_menu_compress_padding", true) ~= false then
            self:compress_game_menu_padding(parent, tpl, tpl_snap)
        end
    else
        method = "AddChild"
        local ok_a, slot = add_to_panel(parent, btn)
        if not ok_a then
            return "AddChild failed on " .. obj_class_name(parent)
        end
        apply_slot(slot, tpl_snap)
        self:log("[GameMenu] SettingButton not found among GetChildAt children; appended at the end")
    end

    self.gm_btn = btn
    self.gm_nav_btn = finish_native_nav_button(btn, UNIFIED_MENU_LABEL)
    self:log(string.format("Injected game menu option '%s' via %s (menu=%s parent=%s)",
        UNIFIED_MENU_LABEL, method, obj_class_name(menu), obj_class_name(parent)))
    return true
end

--- Keep the menu stack's total height unchanged after adding one more button: shrink every child's
--- VerticalBoxSlot top/bottom padding proportionally by the height our button adds (so nothing reaches 返回).
function ui_immersion:compress_game_menu_padding(parent, tpl, tpl_snap)
    local added = nil
    local ok_d, d = safe_call(tpl, "GetDesiredSize")
    if ok_d then
        local _, dy = vec_xy(d)
        if dy and dy > 0 then
            added = dy
        end
    end
    if added == nil then
        local h = safe_prop(tpl, "In Height Override", nil)
        if type(h) == "number" and h > 0 then
            added = h
        end
    end
    if added == nil then
        self:log("[GameMenu] padding compression skipped (template height unknown)")
        return nil
    end
    if tpl_snap and tpl_snap.pad then
        added = added + tpl_snap.pad.Top + tpl_snap.pad.Bottom
    end
    local kids = list_children(parent)
    local total, pads = 0.0, {}
    for i, c in ipairs(kids) do
        local slot = safe_prop(c, "Slot", nil)
        local pad = is_valid(slot) and read_margin(safe_prop(slot, "Padding", nil)) or nil
        pads[i] = { slot = slot, pad = pad }
        if pad then
            total = total + pad.Top + pad.Bottom
        end
    end
    if total <= 0 then
        self:log(string.format("[GameMenu] no vertical padding to compress (added %.1f)", added))
        return nil
    end
    local scale = math.max(0.0, (total - added) / total)
    for _, it in ipairs(pads) do
        if it.pad and is_valid(it.slot) then
            local np = { Left = it.pad.Left, Top = it.pad.Top * scale, Right = it.pad.Right, Bottom = it.pad.Bottom * scale }
            pcall(function() it.slot:SetPadding(np) end)
        end
    end
    self:log(string.format("[GameMenu] compressed vertical padding: total %.1f -> %.1f (scale %.2f, added %.1f)",
        total, total * scale, scale, added))
    return scale
end

-- ============================================================================
-- Status refresh (scene detection, abnormal-state warn toasts, peek marker, open settings page)
-- ============================================================================

function ui_immersion:refresh_status()
    if not self.ipc then
        return
    end
    local srv_status = self:get_server_status()
    local g_mode = self.ipc:get_goddess_mode()
    local g_conn = self.ipc:is_seat_connected("goddess")
    local p_conn = self.ipc:is_seat_connected("player")

    self.in_match_ui = self:compute_in_match_ui()

    -- Abnormal-state alerts (service left "running", or a connected seat dropped): warn toast, once per transition
    local alert_msg = nil
    if self._last_srv_status == "running" and srv_status ~= "running" then
        alert_msg = "连接服务已停止"
    end
    self._last_srv_status = srv_status
    local seat_conn_now = { goddess = g_conn, player = p_conn }
    for _, seat in ipairs({ "goddess", "player" }) do
        local prev = self._last_seat_conn[seat]
        local cur = seat_conn_now[seat] == true
        if prev == true and not cur then
            self._seat_dropped[seat] = true
            if alert_msg == nil then
                alert_msg = (seat == "goddess") and "女神 AI 已断开连接" or "我方 AI 已断开连接"
            end
        elseif cur then
            self._seat_dropped[seat] = nil
        end
        self._last_seat_conn[seat] = cur
    end
    if alert_msg ~= nil then
        self:show_system_toast(alert_msg, "warn")
    end

    -- T5: residual peek marker (Hell Mode only; auto-clears when action_executor resets the turn's peek flags)
    local show_marker = self.in_match_ui and g_mode == "hell" and self:is_peek_marker_active()
    self:set_widget_vis(self.peek_eye, "peek_marker", show_marker and 3 or 1)

    if self.page_open then
        self:refresh_ai_settings_page()
    end
end

--- Backward-compatible names (action_executor / hotkeys / hooks call these).
function ui_immersion:refresh_control_bar()
    self:refresh_status()
end

function ui_immersion:refresh_status_pill()
    self:refresh_status()
end

function ui_immersion:get_server_status()
    if self.launcher and type(self.launcher.get_status_label) == "function" then
        local ok, s = pcall(function() return self.launcher:get_status_label() end)
        if ok and type(s) == "string" then
            return s
        end
    end
    if self.ipc and type(self.ipc.is_server_alive) == "function" then
        return self.ipc:is_server_alive() and "running" or "stopped"
    end
    return "stopped"
end

-- ============================================================================
-- T5: Per-Turn Residual Peek Marker
-- ============================================================================

function ui_immersion:set_peek_marker()
    self.peek_marker_active = true
    self._peek_marker_set_at = os.clock()
    local ex = self.executor
    self._peek_flags_ref = (ex ~= nil and type(ex.goddess_peeked_this_turn) == "table") and ex.goddess_peeked_this_turn or nil
    self:refresh_control_bar()
end

--- Clear the residual peek "eye" (called when a new turn starts; also safe to call from action_executor).
function ui_immersion:clear_peek_marker()
    if self.peek_marker_active then
        self:log("Peek marker cleared (new turn)")
    end
    self.peek_marker_active = false
    self._peek_flags_ref = nil
end

--- True while the goddess has peeked this turn. action_executor:reset_turn_peek_state() replaces its
--- goddess_peeked_this_turn table, so a changed table identity (or cleared flags) means "new turn".
function ui_immersion:is_peek_marker_active()
    if not self.peek_marker_active then
        return false
    end
    local ex = self.executor
    if ex ~= nil and self._peek_flags_ref ~= nil then
        local flags = ex.goddess_peeked_this_turn
        if flags ~= self._peek_flags_ref or type(flags) ~= "table"
            or not (flags.shuffle == true or flags.select == true) then
            self:clear_peek_marker()
            return false
        end
    elseif (os.clock() - (self._peek_marker_set_at or 0)) > 120.0 then
        -- No executor attached: never leave a stale marker forever
        self:clear_peek_marker()
        return false
    end
    return true
end

-- ============================================================================
-- Input locks (UBCS_InputLockSubsystem) — one entry per tag ("chat", "modal")
-- ============================================================================

function ui_immersion:acquire_input_lock(tag, pc, reason_str, max_s, preferred_owner)
    if self._locks[tag] ~= nil then
        return true
    end
    local lock_sub = safe_find_first("BCS_InputLockSubsystem")
    if not is_valid(lock_sub) then
        return false
    end
    local owner = (is_valid(preferred_owner) and preferred_owner)
        or (is_valid(self.host_widget) and self.host_widget)
        or pc
    if not is_valid(owner) then
        return false
    end
    -- MaxSeconds safety cap (never 0 = unlimited): a lock leaked by travel/GC self-expires instead of
    -- freezing native interaction forever. Store the returned FBCS_InputLockHandle so release_input_lock()
    -- can still release the lock via ReleaseLock(handle) even if the widget owner becomes invalid across travel.
    local ok, handle = safe_call(lock_sub, "AcquireLock", owner, make_fname(reason_str), max_s)
    if ok then
        self._locks[tag] = { owner = owner, reason = reason_str, handle = handle }
        return true
    end
    return false
end

function ui_immersion:release_input_lock(tag, _pc)
    local entry = self._locks[tag]
    if entry == nil then
        return
    end
    self._locks[tag] = nil
    local lock_sub = safe_find_first("BCS_InputLockSubsystem")
    if not is_valid(lock_sub) then
        return
    end
    local released_by_handle = false
    if entry.handle ~= nil then
        local ok_h, res_h = safe_call(lock_sub, "ReleaseLock", entry.handle)
        if ok_h and res_h ~= false then
            released_by_handle = true
        end
    end
    -- Owner-scoped release fallback (never substitute pc or a foreign host when original owner is invalid).
    if is_valid(entry.owner) then
        if not released_by_handle then
            safe_call(lock_sub, "ReleaseLocksByOwner", entry.owner, make_fname(entry.reason))
        end
    elseif not released_by_handle then
        self:log_throttled("lock_stale_" .. tostring(tag),
            "Skipped ReleaseLocksByOwner for '" .. tostring(tag) .. "': original owner already invalid", 2.0)
    end
end

function ui_immersion:tick_deferred_lock_releases(now)
    local q = self._deferred_lock_releases
    if q == nil or next(q) == nil then
        return
    end
    now = now or os.clock()
    local pc = self:get_cached_pc()
    local esc_held = false
    if is_valid(pc) then
        if self._esc_key == nil then
            self._esc_key = { KeyName = make_fname("Escape") }
        end
        local ok_e, down = safe_call(pc, "IsInputKeyDown", self._esc_key)
        esc_held = ok_e and down == true
    end
    local ready = {}
    for tag, rec in pairs(q) do
        if now >= (rec.hard_deadline or rec.release_at) or (now >= rec.release_at and not esc_held) then
            ready[#ready + 1] = tag
        end
    end
    for _, tag in ipairs(ready) do
        q[tag] = nil
        if tag == "chat" then
            if not self.chat_open then
                self:release_chat_input_lock(pc)
            end
        else
            self:release_input_lock(tag, pc)
        end
    end
end

function ui_immersion:acquire_chat_input_lock(pc)
    if self._deferred_lock_releases then
        self._deferred_lock_releases.chat = nil
    end
    local reason = (self.cfg.ui and self.cfg.ui.input_lock_reason) or "TipsyMCP_Chat"
    local max_s = tonumber(self.cfg.ui and self.cfg.ui.chat_input_lock_max_s) or 90.0
    if self:acquire_input_lock("chat", pc, reason, max_s) then
        self.input_lock_active = true
        self.input_lock_owner = self._locks.chat and self._locks.chat.owner or nil
    end
end

function ui_immersion:release_chat_input_lock(pc)
    if self._deferred_lock_releases then
        self._deferred_lock_releases.chat = nil
    end
    self:release_input_lock("chat", pc)
    self.input_lock_active = false
    self.input_lock_owner = nil
end

function ui_immersion:is_chat_input_closing(now)
    return not self.chat_open and (self._deferred_lock_releases.chat ~= nil
        or (now or os.clock()) - (self._chat_closed_at or -10.0) < 0.05)
end

function ui_immersion:accepts_modal_input(now)
    if self:is_chat_input_closing(now) then return false end
    for tag in pairs(self._locks) do
        if not self._deferred_lock_releases[tag] then return true end
    end
    return false
end

function ui_immersion:release_deal_counter_lock()
    self._deferred_lock_releases.deal_counter = nil
    self:release_input_lock("deal_counter")
end

function ui_immersion:defer_deal_counter_unlock()
    local entry = self._locks.deal_counter
    if not entry then return end
    local now = os.clock()
    self._deferred_lock_releases.deal_counter = {
        release_at = now + 0.18, hard_deadline = now + 0.35, owner = entry.owner,
    }
end

function ui_immersion:sync_deal_counter_lock(counter, owner, table_gen, allow_deferred)
    local entry = self._locks.deal_counter
    if entry then
        local same_table = entry.table_gen == table_gen
        if counter and same_table and entry.deal_id == counter.deal_id and entry.owner == owner then return end
        if not counter and same_table and allow_deferred and self._deferred_lock_releases.deal_counter then return end
        self:release_deal_counter_lock()
    end
    if counter and is_valid(owner)
        and self:acquire_input_lock("deal_counter", nil, "TipsyMCP_DealCounter", counter.remaining_s + 0.35, owner) then
        entry = self._locks.deal_counter
        entry.deal_id, entry.table_gen = counter.deal_id, table_gen
    end
end

-- ============================================================================
-- Shared modal input (AI settings page + Pure Battle config page)
-- First holder: remember the PRE-OPEN cursor state, take the input lock, GameAndUI + cursor.
-- Last holder released: restore exactly like close_chat_input (GameOnly + hidden cursor if the cursor was
-- hidden before, else GameAndUI), then focus the game viewport. Switching between the two pages keeps
-- the original snapshot because the next page acquires before the previous one releases.
-- opts.keep_input_mode = true (opened over a native menu such as the Esc game menu, which already runs a UI
-- input mode with a cursor): the input mode is left untouched on open AND close.
-- ============================================================================

function ui_immersion:is_any_modal_open()
    return self:is_directive_movie_active() or next(self._modal_holders) ~= nil
end

function ui_immersion:modal_input_acquire(key, opts)
    opts = opts or {}
    key = tostring(key or "modal")
    if self._modal_holders[key] then
        return true
    end
    local first = next(self._modal_holders) == nil
    self._modal_holders[key] = true
    if not first then
        return true
    end
    if self.chat_open then
        self:close_chat_input()
    end
    local pc = get_player_controller()
    local pre = false
    if is_valid(pc) then
        local ok_cur, cur = pcall(function() return pc.bShowMouseCursor end)
        pre = (ok_cur and cur == true)
    end
    self._modal_pre_cursor_visible = pre
    self._modal_keep_input = (opts.keep_input_mode == true)

    local reason = (self.cfg.ui and self.cfg.ui.modal_input_lock_reason) or "TipsyMCP_Settings"
    local max_s = tonumber(self.cfg.ui and self.cfg.ui.modal_input_lock_max_s) or 120.0
    local modal_owner = (self.page and is_valid(self.page.host)) and self.page.host or nil
    self:acquire_input_lock("modal", pc, reason, max_s, modal_owner)
    self:release_deal_counter_lock()

    if is_valid(pc) then
        if not self._modal_keep_input then
            local wbl = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
            if is_valid(wbl) then
                -- GameAndUI (not UIOnly): the PlayerController keeps receiving LMB for click detection; the input
                -- lock above makes gameplay ignore it. DoNotLock = 0, no hide-on-capture, bFlushInput = true.
                safe_call(wbl, "SetInputMode_GameAndUIEx", pc, nil, 0, false, true)
            end
        end
        pcall(function() pc.bShowMouseCursor = true end)
    end
    self:log(string.format("Modal input acquired by '%s' (pre_cursor=%s keep_input=%s)",
        key, tostring(pre), tostring(self._modal_keep_input)))
    return true
end

function ui_immersion:modal_input_release(key)
    key = tostring(key or "modal")
    if not self._modal_holders[key] then
        return false
    end
    self._modal_holders[key] = nil
    if next(self._modal_holders) ~= nil then
        return true
    end
    local pc = get_player_controller()
    self:release_input_lock("modal", pc)
    local pre = self._modal_pre_cursor_visible
    local in_search = (not self:is_game_menu_open()) and self:is_search_mode_active_live()
    if is_valid(pc) then
        if self._modal_keep_input and not in_search then
            -- The native menu owns the input mode: only put the cursor back the way it was
            pcall(function() pc.bShowMouseCursor = (pre ~= false) end)
        else
            local wbl = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
            if is_valid(wbl) then
                if in_search or pre == false then
                    -- 3D bar exploration (or cursor-less scene): always restore GameOnly + hidden cursor
                    -- so stale pre_cursor_visible never breaks 'E' interact in the 3D bar.
                    safe_call(wbl, "SetInputMode_GameOnly", pc, false)
                    pcall(function() pc.bShowMouseCursor = false end)
                else
                    -- Mouse-driven scenes (Title / tabletop): GameAndUI like close_chat_input
                    safe_call(wbl, "SetInputMode_GameAndUIEx", pc, nil, 0, false, false)
                    pcall(function() pc.bShowMouseCursor = true end)
                end
                safe_call(wbl, "SetFocusToGameViewport")
            end
        end
    end
    self._modal_pre_cursor_visible = nil
    self._modal_keep_input = false
    -- Diagnostics: a leaked lock blocks native interact; log if anything still holds one
    local lock_sub = safe_find_first("BCS_InputLockSubsystem")
    if is_valid(lock_sub) then
        local ok_l, locked = safe_call(lock_sub, "IsInputLocked")
        if ok_l and locked == true then
            self:log("WARNING: BCS_InputLockSubsystem still reports IsInputLocked()=true after modal close")
        end
    end
    self:log("Modal input released by '" .. key .. "' (restored pre_cursor=" .. tostring(pre) .. ")")
    return true
end

-- ============================================================================
-- Modal pages — look of the native Settings screen: full-screen dark backdrop, large centred green title,
-- a centred description line that follows the hovered row, black bar rows in a two-column grid (hover ->
-- native pink), native-cloned WB_UINavButton_UseImage_C buttons for 返回 / primary actions.
-- Everything is placed with explicit CanvasPanelSlot anchors/positions/sizes so each clickable rect is
-- KNOWN in canvas units: hover = that rect vs WidgetLayoutLibrary:GetMousePositionOnViewport (DPI-scaled),
-- which does not depend on FGeometry marshaling (GetCachedGeometry sizes read back as 0 live).
-- Exposed as ui_immersion._modal for pure_battle_ui.lua.
-- ============================================================================

local modal = {}
ui_immersion._modal = modal
modal.COLORS = PAGE_COLORS
modal.construct = construct_umg_object
modal.LAYOUT = PAGE_LAYOUT

local native_button_class_cache = nil

--- UClass of the native gray "ragged" menu button (cached; StaticFindObject -> LoadAsset -> live clone class).
function modal.get_native_button_class(ui)
    if is_valid(native_button_class_cache) then
        return native_button_class_cache
    end
    local path = (ui and ui:ui_cfg("native_button_class_path", nil)) or NATIVE_BUTTON_CLASS_PATH
    local cls = safe_static_find(path)
    if (not is_valid(cls)) and type(LoadAsset) == "function" then
        local ok_l, loaded = pcall(LoadAsset, path)
        if ok_l and is_valid(loaded) then
            cls = loaded
        end
    end
    if (not is_valid(cls)) and ui ~= nil then
        -- Never use ipairs() over a table with nil holes (Lua ipairs stops at the first nil!).
        local candidates = { ui.title_menu_btn, ui.title_pure_btn, ui.gm_btn }
        for i = 1, 3 do
            local w = candidates[i]
            if is_valid(w) then
                local ok_c, c = pcall(function() return w:GetClass() end)
                if ok_c and is_valid(c) then
                    cls = c
                    break
                end
            end
        end
    end
    native_button_class_cache = is_valid(cls) and cls or nil
    return native_button_class_cache
end

function modal.reset_class_cache()
    native_button_class_cache = nil
end

local function place_on_canvas(canvas, widget, layout)
    local ok_s, slot = safe_call(canvas, "AddChildToCanvas", widget)
    if ok_s and is_valid(slot) then
        pcall(function()
            slot:SetAnchors({ Minimum = layout.anchor, Maximum = layout.anchor })
            slot:SetAlignment(layout.align)
            slot:SetPosition(layout.pos)
            if layout.size then
                slot:SetAutoSize(false)
                slot:SetSize(layout.size)
            else
                slot:SetAutoSize(true)
            end
        end)
    end
    return slot
end

local function new_text(outer, text, size, color, shadow)
    local txt = construct_umg_object("/Script/UMG.TextBlock", outer)
    if is_valid(txt) then
        style_text_block(txt, size, color, text, shadow)
    end
    return txt
end

--- Build the page chrome (not yet in the viewport). opts = { title, description }.
modal.place = place_on_canvas
modal.text = new_text

function modal.skin(page, parent, key, layout)
    local name = "settings_" .. key
    local image = page.ui:dl_make_image({outer=page.outer, canvas=parent}, name,
        "assets/"..name..".png", layout)
    if image then
        page.ui:dl_vis(image, 3)
        return image.w
    end
end

function modal.build_page(ui, opts)
    opts = opts or {}
    local pc = get_player_controller()
    local wbl = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
    local uw_cls = safe_static_find("/Script/UMG.UserWidget")
    if not (is_valid(pc) and is_valid(wbl) and is_valid(uw_cls)) then
        return nil
    end
    local ok_h, host = safe_call(wbl, "Create", pc, uw_cls, pc)
    if (not ok_h) or (not is_valid(host)) then
        return nil
    end
    local tree = safe_prop(host, "WidgetTree", nil)
    local outer = is_valid(tree) and tree or host
    local canvas = construct_umg_object("/Script/UMG.CanvasPanel", outer)
    local backdrop = construct_umg_object("/Script/UMG.Border", outer)
    if not (is_valid(canvas) and is_valid(backdrop)) then
        return nil
    end
    if is_valid(tree) then
        pcall(function() tree.RootWidget = canvas end)
    end
    safe_call(canvas, "SetVisibility", 4) -- SelfHitTestInvisible

    -- Full-screen dark backdrop: Visible (0) ONLY while open so it blocks clicks to whatever is behind it
    safe_call(backdrop, "SetBrushColor", PAGE_COLORS.backdrop)
    local ok_bs, bslot = safe_call(canvas, "AddChildToCanvas", backdrop)
    if ok_bs and is_valid(bslot) then
        pcall(function()
            bslot:SetAnchors({ Minimum = { X = 0.0, Y = 0.0 }, Maximum = { X = 1.0, Y = 1.0 } })
            bslot:SetOffsets({ Left = 0.0, Top = 0.0, Right = 0.0, Bottom = 0.0 })
        end)
    end
    safe_call(backdrop, "SetVisibility", 1) -- Collapsed while closed

    -- Keep the click blocker full screen. Scale the content and its hit coordinates together.
    local board = construct_umg_object("/Script/UMG.CanvasPanel", outer)
    if not is_valid(board) then return nil end
    place_on_canvas(canvas, board, {
        anchor={X=.5,Y=.5}, align={X=.5,Y=.5}, pos={X=0,Y=0}, size={X=1920,Y=1080},
    })
    board:SetVisibility(4)
    canvas = board
    local art = ui:dl_make_image({outer=outer,canvas=canvas}, "settings_gm", "assets/settings_gm.png", nil, true)
    ui:dl_vis(art, 3)
    local L = PAGE_LAYOUT
    local title_txt = new_text(outer, opts.title or "", L.title_font, PAGE_COLORS.title, true)
    if is_valid(title_txt) then
        safe_call(title_txt, "SetJustification", 1)
        place_on_canvas(canvas, title_txt, { anchor = { X = 0.5, Y = 0.0 }, align = { X = 0.5, Y = 0.0 }, pos = { X = 0.0, Y = L.title_y } })
        if art then title_txt:SetVisibility(1) end
    end
    local desc_txt = new_text(outer, opts.description or "", L.desc_font, PAGE_COLORS.desc, true)
    if is_valid(desc_txt) then
        safe_call(desc_txt, "SetJustification", 1)
        place_on_canvas(canvas, desc_txt, { anchor = { X = 0.5, Y = 0.0 }, align = { X = 0.5, Y = 0.0 }, pos = { X = 0.0, Y = L.desc_y } })
    end
    local hint_txt = new_text(outer, opts.hint or "", L.hint_font, PAGE_COLORS.hint, false)
    if is_valid(hint_txt) then
        place_on_canvas(canvas, hint_txt, { anchor = { X = 0.0, Y = 1.0 }, align = { X = 0.0, Y = 1.0 }, pos = { X = L.margin_x, Y = -L.bottom_margin - 18.0 } })
    end
    return {
        host = host, outer = outer, canvas = canvas, backdrop = backdrop, ui = ui,
        title_txt = title_txt, desc_txt = desc_txt, hint_txt = hint_txt,
        default_desc = opts.description or "",
        buttons = {}, rows = {},
    }
end

--- Layout for grid cell (column 1|2, row index from 0) in canvas units (centre-anchored horizontally).
function modal.grid_layout(col, row_idx, row_h, gap, top_y)
    local L = PAGE_LAYOUT
    row_h = row_h or L.row_h
    gap = gap or L.row_gap
    local x = (col == 1) and (-L.col_w - L.col_gap / 2) or (L.col_gap / 2)
    return {
        anchor = { X = 0.5, Y = 0.0 },
        align = { X = 0.0, Y = 0.0 },
        pos = { X = x, Y = (top_y or L.grid_top) + row_idx * (row_h + gap) },
        size = { X = L.col_w, Y = row_h },
    }
end

--- A black bar row: label left, value right; the whole bar is the click target.
function modal.add_bar(page, id, label, hint, layout, font)
    local outer, canvas = page.outer, page.canvas
    local bar = construct_umg_object("/Script/UMG.Border", outer)
    local hbox = construct_umg_object("/Script/UMG.HorizontalBox", outer)
    if not (is_valid(bar) and is_valid(hbox)) then
        return nil
    end
    font = font or PAGE_LAYOUT.row_font
    pcall(function()
        bar:SetBrushColor(PAGE_COLORS.bar)
        bar:SetPadding({ Left = 24.0, Top = 0.0, Right = 24.0, Bottom = 0.0 })
        bar:SetVerticalAlignment(2) -- VAlign_Center
        bar:SetHorizontalAlignment(0) -- HAlign_Fill
    end)
    safe_call(hbox, "SetVisibility", 4)
    local label_txt = new_text(outer, label or "", font, PAGE_COLORS.text, false)
    local value_txt = new_text(outer, "", font, PAGE_COLORS.text, false)
    local ok_l, lslot = safe_call(hbox, "AddChildToHorizontalBox", label_txt)
    if ok_l and is_valid(lslot) then
        pcall(function()
            lslot:SetSize({ SizeRule = 1, Value = 1.0 }) -- Fill
            lslot:SetVerticalAlignment(2)
        end)
    end
    local ok_v, vslot = safe_call(hbox, "AddChildToHorizontalBox", value_txt)
    if ok_v and is_valid(vslot) then
        pcall(function()
            vslot:SetHorizontalAlignment(2) -- Right
            vslot:SetVerticalAlignment(2)
            vslot:SetPadding({ Left = 16.0, Top = 0.0, Right = 0.0, Bottom = 0.0 })
        end)
    end
    safe_call(bar, "SetContent", hbox)
    place_on_canvas(canvas, bar, layout)
    -- Visible (0) so Slate hover tracking works on the bar; it only exists inside the open modal page
    safe_call(bar, "SetVisibility", 0)
    local entry = {
        id = id, kind = "bar", bar = bar, btn = bar, hit = bar, txt = value_txt, label = label_txt,
        hint = hint, layout = layout, was_pressed = false, last_click = -10.0,
    }
    page.buttons[#page.buttons + 1] = entry
    page.rows[id] = entry
    return entry
end

--- Repaint a modal bar or button immediately according to its hover/active state.
local function repaint_entry(entry, hovered, now)
    if entry == nil or not is_valid(entry.bar) then
        return
    end
    local want
    local bg
    local pressed = now and entry.flash_until and now < entry.flash_until
    if entry.variant == "glass" or entry.variant == "link" or entry.skin or entry.variant == "tab" then
        want = pressed and "pressed" or (hovered and "hover" or "idle")
        if entry._paint == want then return end
        bg = want == "idle" and PAGE_COLORS.clear or { R=1, G=.79, B=.65, A=pressed and .15 or .055 }
    elseif pressed then
        want = "pressed"
        bg = { R=.06, G=.41, B=.32, A=1 }
    elseif entry.kind == "button" then
        want = hovered and "hover" or (entry.active and "active" or "idle")
        bg = hovered and PAGE_COLORS.bar_hover or (entry.variant == "primary" and PAGE_COLORS.btn_primary or PAGE_COLORS.btn_secondary)
    elseif entry.kind == "bar" or entry.kind == "bar_button" then
        want = hovered and "hover" or "idle"
        bg = hovered and PAGE_COLORS.bar_hover or PAGE_COLORS.bar
    else
        return
    end
    if entry._paint ~= want then
        entry._paint = want
        safe_call(entry.bar, "SetBrushColor", bg)
        if entry.variant ~= "glass" and entry.variant ~= "tab" then
            local offset = {X=0,Y=pressed and 2 or (hovered and -2 or 0)}
            safe_call(entry.bar, "SetRenderTranslation", offset)
            if entry.skin then entry.skin:SetRenderTranslation(offset) end
        end
        if entry.variant == "tab" then
            if entry.skin then entry.skin:SetVisibility(entry.active and 3 or 1) end
            local fg = entry.active and PAGE_COLORS.tab_active or (hovered and PAGE_COLORS.text or PAGE_COLORS.text_muted)
            safe_call(entry.label, "SetColorAndOpacity", { SpecifiedColor = fg })
        elseif entry.variant == "link" then
            safe_call(entry.label, "SetColorAndOpacity", {SpecifiedColor=hovered and PAGE_COLORS.text or PAGE_COLORS.gold})
        end
    end
end

--- A clean styled modal button (Border + centered TextBlock). Never relies on unstyled white native defaults.
--- opts = { variant = "primary" | "secondary" | "tab", font = number, active = bool, tab = string|nil }
function modal.add_button(page, id, label, hint, layout, opts)
    opts = opts or {}
    local outer, canvas = page.outer, page.canvas
    local bar = construct_umg_object("/Script/UMG.Border", outer)
    if not is_valid(bar) then
        return nil
    end
    local font = opts.font or PAGE_LAYOUT.row_font
    local variant = opts.variant or "secondary"
    local active = (opts.active == true)
    local fg = (variant == "tab" and not active) and PAGE_COLORS.text_muted or PAGE_COLORS.text
    local label_txt
    if variant ~= "glass" then label_txt = new_text(outer, label or "", font, fg, variant=="primary") end
    if is_valid(label_txt) then
        safe_call(label_txt, "SetJustification", 1) -- ETextJustify::Center
    end
    pcall(function()
        bar:SetPadding({ Left = 20.0, Top = 0.0, Right = 20.0, Bottom = 0.0 })
        bar:SetHorizontalAlignment(2) -- HAlign_Center
        bar:SetVerticalAlignment(2)   -- VAlign_Center
        if is_valid(label_txt) then
            bar:SetContent(label_txt)
        end
    end)
    local skin
    if variant == "tab" then
        skin = modal.skin(page, canvas, "tab", {anchor=layout.anchor,align=layout.align,
            pos=layout.pos,size={X=layout.size.X,Y=64}})
    elseif variant == "primary" or variant == "secondary" then
        skin = modal.skin(page, canvas, variant, layout)
    end
    place_on_canvas(canvas, bar, layout)
    safe_call(bar, "SetVisibility", 0)
    local entry = {
        id = id, kind = "button", variant = variant, active = active, tab = opts.tab, skin = skin,
        bar = bar, btn = bar, hit = bar, txt = label_txt, label = label_txt,
        hint = hint, layout = layout, was_pressed = false, last_click = -10.0,
    }
    repaint_entry(entry, false)
    page.buttons[#page.buttons + 1] = entry
    page.rows[id] = entry
    return entry
end

--- Cloned native button helper (kept for compatibility; falls back to styled modal.add_button whenever
--- no live styled native template is available, so a white class-default box can NEVER appear).
function modal.add_native_button(ui, page, id, label, layout, hint)
    -- Never use ipairs() over a table with nil holes (Lua ipairs stops at index 1 when ui.gm_btn is nil!).
    local style_src = nil
    if ui ~= nil then
        local title_wb = is_valid(ui.title_wb) and ui.title_wb or nil
        local cands = {
            ui.gm_btn,
            title_wb and safe_prop(title_wb, "Button_Setting", nil) or nil,
            ui.title_menu_btn,
            ui.title_pure_btn,
        }
        for i = 1, 4 do
            if is_valid(cands[i]) then
                style_src = cands[i]
                break
            end
        end
    end
    local cls = style_src and modal.get_native_button_class(ui) or nil
    local pc = get_player_controller()
    local wbl = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
    local comp = nil
    if is_valid(cls) and is_valid(pc) and is_valid(wbl) and style_src ~= nil then
        local ok_c, created = safe_call(wbl, "Create", pc, cls, pc)
        if ok_c and is_valid(created) then
            comp = created
        end
    end
    if comp == nil then
        return modal.add_button(page, id, label, hint, layout, { variant = (id == "back") and "secondary" or "primary" })
    end
    copy_native_button_style(comp, style_src, false)
    pcall(function()
        local w = (ui and tonumber(ui:ui_cfg("page_button_width", nil))) or (layout and layout.size and layout.size.X)
        local h = (ui and tonumber(ui:ui_cfg("page_button_height", nil))) or (layout and layout.size and layout.size.Y)
        if w and w > 0 then comp["In Width Override"] = w end
        if h and h > 0 then comp["In Height Override"] = h end
    end)
    place_on_canvas(page.canvas, comp, layout)
    local nav = finish_native_nav_button(comp, label)
    local entry = {
        id = id, kind = "native", comp = comp, nav = nav, btn = nav or comp, hit = comp, txt = comp,
        hint = hint, layout = layout, was_pressed = false, last_click = -10.0,
    }
    page.buttons[#page.buttons + 1] = entry
    page.rows[id] = entry
    return entry
end

function modal.set_value(entry, text)
    if entry == nil then
        return
    end
    text = tostring(text or "")
    if entry._value == text then
        return
    end
    entry._value = text
    if entry.kind == "native" then
        safe_call(entry.comp, "SetText", make_ftext(text))
        local inner = safe_prop(entry.comp, "NavText", nil)
        if is_valid(inner) then
            safe_call(inner, "SetText", make_ftext(text))
        end
    elseif entry.kind == "bar_button" or entry.kind == "button" then
        safe_call(entry.label, "SetText", make_ftext(text))
    else
        safe_call(entry.txt, "SetText", make_ftext(text))
    end
end

function modal.set_active(entry, active)
    if entry == nil or entry.kind ~= "button" then
        return
    end
    local want = (active == true)
    if entry.active ~= want then
        entry.active = want
        entry._paint = nil
        repaint_entry(entry, false)
    end
end

function modal.set_label(entry, text)
    if entry == nil then
        return
    end
    if entry.kind ~= "bar" then
        return modal.set_value(entry, text)
    end
    text = tostring(text or "")
    if entry._label_text ~= text then
        entry._label_text = text
        safe_call(entry.label, "SetText", make_ftext(text))
    end
end

function modal.set_hidden(entry, hidden)
    if entry == nil or entry.hidden == (hidden == true) then
        return
    end
    entry.hidden = (hidden == true)
    local w = entry.bar or entry.comp
    safe_call(w, "SetVisibility", entry.hidden and 1 or 0)
    if entry.skin then entry.skin:SetVisibility(entry.hidden and 1 or 3) end
end

--- Show/hide a page. Backdrop: Visible (0) only while open; host Collapsed when closed.
function modal.set_open(page, open)
    if page == nil then
        return
    end
    if open then
        safe_call(page.host, "SetVisibility", 4)
        safe_call(page.backdrop, "SetVisibility", 0)
    else
        safe_call(page.backdrop, "SetVisibility", 1)
        safe_call(page.host, "SetVisibility", 1)
    end
end

--- Canvas-unit rect of an entry from its explicit layout (canvas_w/h = viewport size / DPI scale).
function modal.layout_rect(entry, cw, ch)
    local L = entry.layout
    if L == nil or L.size == nil or cw == nil then
        return nil
    end
    return {
        x = L.anchor.X * cw + L.pos.X - L.align.X * L.size.X,
        y = L.anchor.Y * ch + L.pos.Y - L.align.Y * L.size.Y,
        w = L.size.X, h = L.size.Y,
    }
end

local function rect_has(r, x, y)
    return r ~= nil and x ~= nil and y ~= nil and x >= r.x and x <= r.x + r.w and y >= r.y and y <= r.y + r.h
end

-- ============================================================================
-- Page clicks use the same game-thread mouse state as the other modal controls.
--   hovered = layout rect hit (GetMousePositionOnViewport) OR UWidget:IsHovered OR FGeometry rect hit
--             (GetMousePositionOnPlatform vs GetCachedGeometry + SlateBlueprintLibrary, only if non-zero)
--   click   = IsPressed rising edge OR (GameThread PC LMB edge AND hovered)
-- Poll mouse input on the game thread so page state has one owner.
-- Every LMB press while a page is open logs ONE throttled [PageClick] diagnostics line.
-- ============================================================================

function ui_immersion:get_wll()
    if not is_valid(self._wll) then
        self._wll = safe_static_find("/Script/UMG.Default__WidgetLayoutLibrary")
    end
    return is_valid(self._wll) and self._wll or nil
end

--- Canvas size in DPI-scaled units (cached 1 s).
function ui_immersion:get_canvas_size(now)
    if self._canvas_size and (now - (self._canvas_size_at or -10)) < 1.0 then
        return self._canvas_size.X, self._canvas_size.Y
    end
    local wll, pc = self:get_wll(), self:get_cached_pc()
    if not (wll and is_valid(pc)) then
        return nil, nil
    end
    local ok_v, vs = safe_call(wll, "GetViewportSize", pc)
    local ok_s, scale = safe_call(wll, "GetViewportScale", pc)
    local vx, vy = vec_xy(ok_v and vs or nil)
    scale = (ok_s and tonumber(scale)) or 1.0
    if not (vx and vy and vx > 0 and vy > 0) or scale <= 0 then
        return nil, nil
    end
    self._canvas_size = { X = vx / scale, Y = vy / scale }
    self._canvas_size_at = now
    return self._canvas_size.X, self._canvas_size.Y
end

function ui_immersion:get_mouse_canvas()
    local wll, pc = self:get_wll(), self:get_cached_pc()
    if not (wll and is_valid(pc)) then
        return nil, nil
    end
    local ok, v = safe_call(wll, "GetMousePositionOnViewport", pc)
    return vec_xy(ok and v or nil)
end

function ui_immersion:get_mouse_platform()
    local wll = self:get_wll()
    if not wll then
        return nil, nil
    end
    local ok, v = safe_call(wll, "GetMousePositionOnPlatform")
    return vec_xy(ok and v or nil)
end

--- Absolute rect from FGeometry; nil unless the size reads back non-zero.
function ui_immersion:geometry_rect(widget)
    if not is_valid(widget) then
        return nil
    end
    if not is_valid(self._sbl) then
        self._sbl = safe_static_find("/Script/UMG.Default__SlateBlueprintLibrary")
    end
    local sbl = self._sbl
    if not is_valid(sbl) then
        return nil
    end
    local ok_g, geo = safe_call(widget, "GetCachedGeometry")
    if not ok_g or geo == nil then
        return nil
    end
    local ok_tl, tl = safe_call(sbl, "LocalToAbsolute", geo, { X = 0.0, Y = 0.0 })
    local ok_sz, sz = safe_call(sbl, "GetAbsoluteSize", geo)
    local x, y = vec_xy(ok_tl and tl or nil)
    local w, h = vec_xy(ok_sz and sz or nil)
    if x and y and w and h and w > 0 and h > 0 then
        return { x = x, y = y, w = w, h = h }
    end
    return nil
end

local function fmt_rect(r)
    if r == nil then
        return "-"
    end
    return string.format("%.0f,%.0f,%.0fx%.0f", r.x, r.y, r.w, r.h)
end

function modal.fit(page, cw, ch)
    if not cw or not ch then return end
    local scale = math.min(cw / 1920, ch / 1080)
    if page.scale ~= scale then
        page.canvas:SetRenderScale({X=scale,Y=scale})
        page.scale = scale
    end
end

--- Poll one open page: hover visuals, description line, click dispatch, diagnostics.
function ui_immersion:poll_page(page, now, on_click)
    if page == nil then
        return
    end
    local pc_down, pc_edge = self:poll_lmb_edge(page._pc_lmb_prev == true)
    page._pc_lmb_prev = pc_down

    -- Hover sources
    local cw, ch = self:get_canvas_size(now)
    local mx, my = self:get_mouse_canvas()
    modal.fit(page, cw, ch)
    if page.scale and cw and mx and my then
        mx, my = (mx-cw/2)/page.scale+960, (my-ch/2)/page.scale+540
        cw, ch = 1920, 1080
    end
    guide.animate(page, now)
    local need_geo = pc_edge or (now - (page._geo_at or -10)) >= 0.5
    local px, py = nil, nil
    if need_geo then
        page._geo_at = now
        px, py = self:get_mouse_platform()
    end

    local hovered_entry, pressed_entry = nil, nil
    local diag = {}
    for _, e in ipairs(page.buttons) do
        if not e.hidden then
            local r = modal.layout_rect(e, cw, ch)
            local lay_hit = rect_has(r, mx, my)
            local ok_h, h = safe_call(e.btn, "IsHovered")
            local slate_hov = ok_h and h == true
            local geo_hit = false
            if need_geo then
                e._geo_rect = self:geometry_rect(e.hit)
                geo_hit = rect_has(e._geo_rect, px, py)
                e._geo_hit = geo_hit
            end
            local hovered = lay_hit or slate_hov or geo_hit
            local ok_p, p = safe_call(e.btn, "IsPressed")
            local pressed = ok_p and p == true
            if pressed and not e.was_pressed and pressed_entry == nil then
                pressed_entry = e
            end
            e.was_pressed = pressed
            if hovered and hovered_entry == nil then
                hovered_entry = e
            end
            -- Tint the hovered hit area without covering its artwork.
            if e.kind == "bar" or e.kind == "bar_button" or e.kind == "button" then
                repaint_entry(e, hovered, now)
            end
            if pc_edge then
                diag[#diag + 1] = string.format("%s:l%d/s%d/g%d/p%d[%s|%s]", tostring(e.id),
                    lay_hit and 1 or 0, slate_hov and 1 or 0, geo_hit and 1 or 0, pressed and 1 or 0,
                    fmt_rect(r), fmt_rect(e._geo_rect))
            end
        end
    end

    -- Description line follows the hovered row (native 「更改常规设置」 style)
    local desc = (hovered_entry and hovered_entry.hint) or page.default_desc or ""
    if page._desc_shown ~= desc and is_valid(page.desc_txt) then
        page._desc_shown = desc
        safe_call(page.desc_txt, "SetText", make_ftext(desc))
    end

    if pc_edge then
        self:log_throttled("page_click_diag", string.format(
            "[PageClick] pc_lmb=%s mouse=(%s,%s) plat=(%s,%s) canvas=(%s,%s) hits=[%s]",
            tostring(pc_edge), tostring(mx), tostring(my), tostring(px), tostring(py),
            tostring(cw), tostring(ch), table.concat(diag, " ")), 0.3)
    end

    local fire = pressed_entry
    if fire == nil and pc_edge and hovered_entry ~= nil then
        fire = hovered_entry
    end
    if not fire or now < page._armed_at then return end
    -- Slate and the controller may report one press on different frames.
    -- Extend the guard on repeat clicks without blocking the next distinct row.
    local guard = (fire.variant == "glass" or fire.id:sub(1,6) == "guide:") and .17 or PAGE_REPEAT_GUARD_S
    local repeated = now - (fire.last_press_at or -10) < guard
    fire.last_press_at = now
    if not repeated and now - (page.last_action or -10) >= .085 then
        page.last_action = now
        fire.flash_until = now + .13
        repaint_entry(fire, true, now)
        on_click(fire.id)
    end
end

--- Call right after a page opens: the click that opened it must not also hit a row.
function ui_immersion:arm_page(page)
    if page == nil then
        return
    end
    page._pc_lmb_prev = true
    page._armed_at = os.clock() + PAGE_ARM_DELAY_S
    page._desc_shown = nil
    for _, e in ipairs(page.buttons or {}) do
        e.was_pressed = true
        e.last_press_at = nil
        e.flash_until = nil
        e._paint = nil
    end
end

-- ============================================================================
-- Unified "模式与纯对战" tabbed modal page (own UUserWidget, ZOrder 997)
-- Tabs: "ai" (游戏模式) | "control" (连接与控制) | "pure_battle" (纯对战设置)
-- ============================================================================

local AI_TAB_DESC = "推荐混沌 · 剧情与纯对战共用所选模式，AI 女神接入后生效"
local CONTROL_DESC = "自己玩时只接入女神。双 AI 对战时分别复制两个地址，并开启「由 AI 替我出手」。"
local PB_TAB_DESC = "调整纯对战的难度、酒量与祝福（不改动剧情存档）"

local function get_temp_soul_defs()
    local ok, pb_mod = pcall(require, "pure_battle_ui")
    if ok and type(pb_mod) == "table" and type(pb_mod.TEMP_SOUL_DEFS) == "table" then
        return pb_mod.TEMP_SOUL_DEFS
    end
    return {}
end

function ui_immersion:on_settings_page_lost()
    if self.page_open then
        self.page_open = false
        self.page_pb_mode = nil
        self:modal_input_release("ai_settings")
    end
    self.page = nil
end

function ui_immersion:ensure_ai_settings_page_mounted()
    local p = self.page
    if p ~= nil and is_valid(p.host) and is_valid(p.canvas) then
        return true
    end
    if p ~= nil then
        self:on_settings_page_lost()
    end
    local page = nil
    local ok_build, err_build = pcall(function()
        page = modal.build_page(self, {
            title = UNIFIED_MENU_LABEL,
            description = AI_TAB_DESC,
            hint = self:build_hotkey_hint(),
        })
        if page == nil then
            error("modal.build_page returned nil")
        end
        local L = PAGE_LAYOUT
        local function add_tab_bar(tab_name, id, label, hint, layout, font)
            local e = modal.add_bar(page, id, label, hint, layout, font)
            if e == nil then
                error("failed to construct settings row: " .. tostring(id))
            end
            e.tab = tab_name
            return e
        end

        for i, tab in ipairs({
            {"ai", AI_SETTINGS_TITLE, AI_TAB_DESC},
            {"control", "连接与控制", CONTROL_DESC},
            {"pure_battle", PURE_BATTLE_TITLE, PB_TAB_DESC},
        }) do
            local tb = modal.add_button(page, "tab:"..tab[1], tab[2], tab[3], {
                anchor = { X = 0.5, Y = 0 }, align = { X = 0.5, Y = 0 },
                pos = { X = (i-2)*(L.tab_w+L.tab_gap), Y = L.tab_y },
                size = { X = L.tab_w, Y = L.tab_h },
            }, { variant = "tab", font = L.tab_font, active = i==1 })
            if tb == nil then error("failed to construct tab: " .. tostring(tab[1])) end
        end
        guide.mount(self, page, modal)

        add_tab_bar("control", "server", "连接服务", "点击启动或关闭本机连接服务", modal.grid_layout(1, 0))
        add_tab_bar("control", "goddess", "游戏模式", "回到酒桌，选择原生、混沌或地狱", modal.grid_layout(1, 1))
        add_tab_bar("control", "player", "由 AI 替我出手", "开启后由我方 AI 替你选杯与出牌", modal.grid_layout(1, 2))
        add_tab_bar("control", "fast_forward", "加速演出", "跳过过场与等待，适合 AI 对战", modal.grid_layout(1, 3))
        add_tab_bar("control", "hypnosis_skin", "催眠卡皮肤", "切换原版漩涡或动态爱心，立即生效", modal.grid_layout(1, 4))
        add_tab_bar("control", "chat_target", "对话对象", "开口时，你的话说给谁听", modal.grid_layout(2, 0))
        for id, seat in pairs(COPY_SEATS) do
            add_tab_bar("control", id, ENDPOINT_LABEL[seat], self:get_endpoint_url(seat) .. "　点击复制",
                modal.grid_layout(2, seat == "goddess" and 1 or 2))
        end
        add_tab_bar("control", "pb_config", "纯对战配置", "调整难度、酒量与祝福", modal.grid_layout(2, 3))

        -- Tab 2: "pure_battle" (纯对战设置)
        local pb_left = {
            { "pb:difficulty", "难度", "普通为原版酒量，加浓时女神酒量为 1.5 倍" },
            { "pb:hp_mode", "酒量模式", "固定：第四关全规则；无尽：女神酒量随局数增长" },
            { "pb:hp_value", "女神酒量", "点击切换预设酒量" },
            { "pb:virtue", "美德之魂", "每颗为我方酒量 +5，最多七颗" },
            { "pb:gold_silver", "金银之魂", "每颗为手牌上限 +1，最多两颗" },
            { "pb:clear_temp", "临时祝福", "下一局生效，最多三项，点击清空" },
        }
        for i, def in ipairs(pb_left) do
            add_tab_bar("pure_battle", def[1], def[2], def[3], modal.grid_layout(1, i - 1))
        end
        for i, def in ipairs(get_temp_soul_defs()) do
            add_tab_bar("pure_battle", "pb:temp:" .. def.id, def.label, "点击加入或移出临时祝福（最多三项）",
                modal.grid_layout(2, i - 1, L.small_row_h, L.small_row_gap), L.small_row_font)
        end

        -- Bottom actions use the same layout for artwork, text and hit tests.
        page.primary_entry = modal.add_button(page, "primary", "开始纯对战", "应用当前纯对战配置并立即开始对局", {
            anchor = { X = 0.5, Y = 1.0 }, align = { X = 0.5, Y = 1.0 },
            pos = { X = 0.0, Y = -L.bottom_margin },
            size = { X = 340, Y = L.btn_h },
        }, { variant = "primary", font = 22 })
        local back_btn = modal.add_button(page, "back", "返回", "关闭本页（Esc）", {
            anchor = { X = 1.0, Y = 1.0 }, align = { X = 1.0, Y = 1.0 },
            pos = { X = -L.margin_x, Y = -L.bottom_margin },
            size = { X = L.btn_w, Y = L.btn_h },
        }, { variant = "secondary", font = 20 })
        if back_btn == nil then error("failed to construct back button") end
        page.hotkey_hint = page.hint_txt
    end)

    -- Atomic build: clean up partial objects without mounting or caching on failure.
    if (not ok_build) or page == nil or not (is_valid(page.host) and is_valid(page.canvas))
        or page.rows.back == nil or page.rows["tab:ai"] == nil then
        self:log("Settings page build aborted (atomic cleanup): " .. tostring(ok_build and "incomplete page" or err_build))
        if type(page) == "table" then
            safe_call(page.canvas, "ClearChildren")
            safe_call(page.host, "RemoveFromParent")
        end
        self.page = nil
        return false
    end

    local z = tonumber(self:ui_cfg("settings_page_z_order", 997)) or 997
    if not safe_call(page.host, "AddToViewport", z) then
        safe_call(page.canvas, "ClearChildren")
        safe_call(page.host, "RemoveFromParent")
        self.page = nil
        return false
    end
    modal.set_open(page, false)
    self.page = page
    self:log("Mounted unified '" .. UNIFIED_MENU_LABEL .. "' page (ZOrder=" .. tostring(z) .. ")")
    return true
end

--- Read-only key hint from the ACTUAL bound keys (cfg.hotkeys), e.g. "T 开口说话 · F7 切换对话对象 · F5 打开本页".
function ui_immersion:build_hotkey_hint()
    local hk = (self.cfg and self.cfg.hotkeys) or {}
    local function key_of(v, default)
        if v == false then
            return nil
        end
        if type(v) == "string" and v ~= "" then
            return v:upper()
        end
        return default
    end
    local parts = {}
    local chat_key = key_of(hk.toggle_chat_input, "T")
    if chat_key then parts[#parts + 1] = chat_key .. " 开口说话" end
    local cycle_key = key_of(hk.cycle_chat_target, "F7")
    if cycle_key then parts[#parts + 1] = cycle_key .. " 切换对话对象" end
    local page_key = key_of(hk.toggle_ai_settings_page, "F5")
    if page_key then parts[#parts + 1] = page_key .. " 打开本页" end
    return table.concat(parts, " · ")
end

--- Resolve the primary bottom button's role for the current scene & tab.
--- Returns action ("start" | "apply" | "save" | nil), label, hint.
function ui_immersion:resolve_primary_button()
    local on_title = (self.page_pb_mode == "title_start") or self:is_on_title_screen()
    local pure_on = self.ipc and self.ipc:is_pure_battle_mode() or false
    if on_title then
        return "start", "开始纯对战", "应用当前纯对战配置并立即开始对局"
    end
    if self.page_tab == "pure_battle" then
        if pure_on then
            return "apply", "应用并重开对局", "应用新的纯对战配置并立即重开本局"
        end
        return "save", "保存纯对战配置", "保存配置，下次从主界面进入纯对战时生效"
    end
    return nil, "", ""
end

function ui_immersion:set_settings_tab(tab)
    self.page_tab = tab
    if self.page ~= nil then
        guide.click(self.page, "close")
        self.page._desc_shown = nil
        self:refresh_ai_settings_page()
    end
end

function ui_immersion:refresh_ai_settings_page()
    local p = self.page
    if p == nil or not self.ipc then
        return
    end
    local R = p.rows
    local tab = self.page_tab

    -- Update tab bar & default description
    p.default_desc = R["tab:"..tab].hint
    modal.set_active(R["tab:control"], tab == "control")
    modal.set_active(R["tab:ai"], tab == "ai")
    modal.set_active(R["tab:pure_battle"], tab == "pure_battle")

    -- Show/hide tab-scoped rows
    for _, entry in ipairs(p.buttons) do
        if entry.tab ~= nil and (not entry.group or tab ~= "ai") then
            modal.set_hidden(entry, entry.tab ~= tab)
        end
    end
    guide.refresh(p, modal, tab == "ai", self.ipc)

    -- Refresh AI tab rows
    local srv = self:get_server_status()
    local srv_cn = (srv == "running") and "已启动"
        or ((srv == "starting") and "启动中" or ((srv == "stopping") and "关闭中" or "已停止"))
    modal.set_value(R.server, ((srv == "running") and "● " or "○ ") .. srv_cn)

    local g_mode = self.ipc:get_goddess_mode()
    local g_dot = self.ipc:is_seat_connected("goddess") and "●" or "○"
    modal.set_label(R.goddess, "游戏模式  " .. g_dot)
    modal.set_value(R.goddess, GODDESS_MODE_CN[g_mode] or GODDESS_MODE_CN.off)

    local p_paused = self.ipc:is_seat_paused("player")
    local p_dot = self.ipc:is_seat_connected("player") and "●" or "○"
    modal.set_label(R.player, "由 AI 替我出手  " .. p_dot)
    modal.set_value(R.player, p_paused and "关闭" or "开启")

    modal.set_value(R.fast_forward, self.ipc:is_fast_forward() and "开启" or "关闭")
    modal.set_value(R.hypnosis_skin, self.heart_skin and "动态爱心" or "原版漩涡")
    modal.set_value(R.chat_target, CHAT_TARGET_CN[self.chat_target] or tostring(self.chat_target))
    local copied_seat = os.clock() < self.copy_feedback_until and self.copied_seat
    for id, seat in pairs(COPY_SEATS) do
        modal.set_value(R[id], copied_seat == seat and "已复制" or "复制")
    end
    modal.set_value(R.pb_config, "前往配置")

    -- Refresh Pure Battle tab rows
    local pb = get_pure_battle_ui()
    if pb and type(pb.describe_draft) == "function" then
        local ok_v, v = pcall(function() return pb:describe_draft() end)
        if ok_v and type(v) == "table" then
            modal.set_value(R["pb:difficulty"], v.difficulty)
            modal.set_value(R["pb:hp_mode"], v.hp_mode)
            modal.set_label(R["pb:hp_value"], v.hp_label)
            modal.set_value(R["pb:hp_value"], v.hp_value)
            modal.set_value(R["pb:virtue"], v.virtue)
            modal.set_value(R["pb:gold_silver"], v.gold_silver)
            modal.set_label(R["pb:clear_temp"], v.temp_header)
            modal.set_value(R["pb:clear_temp"], "清空")
            for _, entry in ipairs(p.buttons) do
                local id = entry.id
                if type(id) == "string" and id:sub(1, 8) == "pb:temp:" then
                    local has = pb:has_temp_soul(id:sub(9))
                    modal.set_value(entry, has and "● 已选" or "○")
                end
            end
        end
    end

    -- Refresh bottom primary CTA button
    local action, label, hint = self:resolve_primary_button()
    if R.primary ~= nil then
        modal.set_hidden(R.primary, action == nil)
        if action ~= nil then
            modal.set_value(R.primary, label)
            R.primary.hint = hint
        end
    end
end

function ui_immersion:is_ai_settings_page_open()
    return self.page_open == true
end

function ui_immersion:is_any_page_open()
    if self.page_open then
        return true
    end
    return pure_battle_panel_open()
end

--- opts.keep_input_mode: opened over a native menu (Esc game menu) -> leave its input mode alone.
--- opts.tab: "ai" (default) | "pure_battle". opts.pb_mode: "title_start" | "in_match" | nil.
function ui_immersion:open_ai_settings_page(opts)
    if self:is_directive_movie_active() or self.executor and self.executor.native_discard ~= nil then return false end
    opts = opts or {}
    if opts.tab == "ai" or opts.tab == "control" or opts.tab == "pure_battle" then
        self.page_tab = opts.tab
    elseif not self.page_open then
        self.page_tab = "ai"
    end
    if opts.pb_mode ~= nil then
        self.page_pb_mode = opts.pb_mode
    elseif not self.page_open then
        self.page_pb_mode = nil
    end
    if self.page_open then
        self:set_settings_tab(self.page_tab)
        return true
    end
    if not self:ensure_ai_settings_page_mounted() then
        self:log("Cannot open '" .. UNIFIED_MENU_LABEL .. "': page could not be mounted yet.")
        return false
    end
    local pb = get_pure_battle_ui()
    if pb and type(pb.sync_draft_from_ipc) == "function" then
        pcall(function() pb:sync_draft_from_ipc() end)
    end
    local keep = opts.keep_input_mode
    if keep == nil then
        keep = (self._gm_visible == true) or (self:is_any_modal_open() and self._modal_keep_input)
    end
    self.page_open = true
    self:modal_input_acquire("ai_settings", { keep_input_mode = keep == true })
    self:arm_page(self.page)
    guide.click(self.page, "close")
    modal.fit(self.page, self:get_canvas_size(os.clock()))
    if is_valid(self.page.hotkey_hint) then
        safe_call(self.page.hotkey_hint, "SetText", make_ftext(self:build_hotkey_hint()))
    end
    self:refresh_ai_settings_page()
    modal.set_open(self.page, true)
    self:log("Opened '" .. UNIFIED_MENU_LABEL .. "' page (tab=" .. tostring(self.page_tab)
        .. ", keep_input=" .. tostring(keep == true) .. ")")
    return true
end

function ui_immersion:close_ai_settings_page()
    if not self.page_open then
        return false
    end
    self.page_open = false
    self.page_pb_mode = nil
    if self.page ~= nil then
        modal.set_open(self.page, false)
    end
    self:modal_input_release("ai_settings")
    self:log("Closed '" .. UNIFIED_MENU_LABEL .. "' page")
    return true
end

--- F5: toggles the unified modal page anywhere (title, match, story).
function ui_immersion:toggle_ai_settings_page()
    if self.page_open then
        self:close_ai_settings_page()
        return false
    end
    local pb = get_pure_battle_ui()
    if pure_battle_panel_open() and pb and type(pb.close_panel) == "function" then
        pcall(function() pb:close_panel({ no_return = true }) end)
        return false
    end
    return self:open_ai_settings_page()
end

--- Esc: close the chat input or unified modal page (debounced so UE4SS key bind and PC poll never double-handle one press).
function ui_immersion:handle_escape()
    local now = os.clock()
    if (now - (self._last_esc_clock or -10.0)) < 0.25 then
        return false
    end
    if self.chat_open then
        self._last_esc_clock = now
        self:log("Cancelled trash-talk chat input via Esc.")
        -- Defer releasing the chat input lock briefly (~0.18s) so UE's PauseMenu (WB_GameMenu_C)
        -- does not pop on the same Esc keypress/release.
        self:close_chat_input({ defer_lock_release_s = 0.18 })
        return true
    end
    if self.page_open then
        self._last_esc_clock = now
        self:on_ai_settings_clicked("back")
        return true
    end
    local pb = get_pure_battle_ui()
    if pure_battle_panel_open() and pb and type(pb.close_panel) == "function" then
        self._last_esc_clock = now
        pcall(function() pb:close_panel() end)
        return true
    end
    if self._ro_hand_check_open then
        self._last_esc_clock = now
        self:close_readonly_hand_check("Esc")
        return true
    end
    -- 点杯模式 → back to the choice panel; 还价条 → 算了
    local ok_d, handled = pcall(function() return self:handle_directive_escape() end)
    if ok_d and handled == true then
        self._last_esc_clock = now
        return true
    end
    return false
end

function ui_immersion:on_ai_settings_clicked(id)
    self:log("Settings page click: " .. tostring(id))
    local pb = get_pure_battle_ui()
    if id == "back" and self.page.guide.topic then
        guide.click(self.page, "close")
    elseif id == "back" then
        self:close_ai_settings_page()
    elseif id == "tab:ai" or id == "goddess" then
        self:set_settings_tab("ai")
    elseif id == "tab:control" or id == "status" then
        self:set_settings_tab("control")
    elseif id:sub(1,5) == "mode:" then
        self.ipc:set_goddess_mode(id:sub(6))
    elseif id:sub(1,6) == "guide:" then
        guide.click(self.page, id:sub(7))
    elseif id == "hypnosis_skin" then
        self:toggle_hypnosis_skin()
        self:refresh_ai_settings_page()
    elseif id == "tab:pure_battle" or id == "pb_config" then
        self:set_settings_tab("pure_battle")
    elseif id == "server" then
        self:action_toggle_server()
    elseif id == "player" then
        self:action_toggle_player_ai()
    elseif id == "fast_forward" then
        self:action_toggle_fast_forward()
    elseif id == "chat_target" then
        self:action_cycle_chat_target()
    elseif COPY_SEATS[id] then
        self:action_copy_endpoint(COPY_SEATS[id])
    elseif id == "primary" then
        local action = self:resolve_primary_button()
        if action == "start" then
            if pb and type(pb.push_draft) == "function" then
                pb:push_draft()
            end
            self:close_ai_settings_page()
            self:launch_pure_battle_from_title()
        elseif action == "apply" then
            if pb and type(pb.on_button_clicked) == "function" then
                pb:on_button_clicked("apply")
            else
                self:close_ai_settings_page()
            end
        elseif action == "save" then
            if pb and type(pb.push_draft) == "function" then
                pb:push_draft()
            end
            self:show_system_toast("纯对战配置已保存（下次进入纯对战生效）", "info")
            self:close_ai_settings_page()
        end
    elseif type(id) == "string" and id:sub(1, 3) == "pb:" then
        if pb and type(pb.on_button_clicked) == "function" then
            pb:on_button_clicked(id:sub(4))
        end
    end
    self:refresh_status()
end

function ui_immersion:tick_ai_settings_page(now)
    if not self.page_open then
        return
    end
    local p = self.page
    if p == nil or not is_valid(p.host) or not is_valid(p.canvas) then
        -- Level travel destroyed the page while open: release input cleanly
        self:on_settings_page_lost()
        return
    end
    local pc = self:get_cached_pc()
    if is_valid(pc) then
        if self._esc_key == nil then
            self._esc_key = { KeyName = make_fname("Escape") }
        end
        local ok_e, esc = safe_call(pc, "WasInputKeyJustPressed", self._esc_key)
        if ok_e and esc == true then
            self:handle_escape()
            return
        end
        if self.page_tab == "ai" then
            if not self._guide_keys then
                self._guide_keys = { {KeyName=make_fname("Left")}, {KeyName=make_fname("Right")} }
            end
            for i,key in ipairs(self._guide_keys) do
                local ok, down = safe_call(pc, "WasInputKeyJustPressed", key)
                if (ok and down == true) or self.modal_keys[i == 1 and "Left" or "Right"] then
                    local id = guide.arrow(p, i==1 and -1 or 1)
                    if id then self:on_ai_settings_clicked(id) end
                    return
                end
            end
        end
    end
    self:poll_page(p, now, function(id)
        local ok_cb, err_cb = pcall(function() self:on_ai_settings_clicked(id) end)
        if not ok_cb then
            self:log("Settings page button '" .. tostring(id) .. "' error: " .. tostring(err_cb))
        end
    end)
end

--- opts.mode: "chat" (default) | "deal" (吧台交易 compose).
function ui_immersion:open_chat_input(opts)
    if self.ipc and self.ipc:get_goddess_mode() == "off" then
        return false
    end
    if self:is_directive_movie_active() or self.executor and self.executor.native_discard ~= nil
        or self._dir_panel.open or self._dir_point ~= nil then
        return false
    end
    local mode = (type(opts) == "table" and type(opts.mode) == "string") and opts.mode or "chat"
    if self.chat_open and mode ~= (self.chat_mode or "chat") then
        return false -- never switch modes under an open line (finish or Esc first)
    end
    self.chat_mode = mode
    local ok_open = self:_open_chat_input_impl()
    if not ok_open then
        self.chat_mode = "chat"
        self:refresh_chat_chrome()
        return false
    end
    self:refresh_chat_chrome()
    return true
end

function ui_immersion:_open_chat_input_impl()
    if not self:ensure_overlay_mounted() then
        self:log("Cannot open chat input: UMG overlay could not be mounted yet.")
        return false
    end
    if not is_valid(self.chat_border) or not is_valid(self.chat_input) then
        return false
    end
    -- A settings page owns input while open (its own snapshot/restore); never stack the chat on top
    if self:is_any_modal_open() then
        return false
    end

    local pc = get_player_controller()
    if not is_valid(pc) then
        return false
    end

    -- Never hijack input during 3D bar exploration (story-mode walking / 'E 返回吧台'): trash-talk is a
    -- tabletop feature, and swapping input modes there can leave native interaction unresponsive.
    local search_sub = safe_find_first("BCS_SearchModeSubsystem")
    if is_valid(search_sub) then
        local ok_s, in_search = safe_call(search_sub, "IsInGamePhase")
        if ok_s and in_search == true then
            self:show_system_toast("只能在酒桌对局中开口", "info")
            self:log("Chat input refused: BCS_SearchModeSubsystem is in its exploration phase")
            return false
        end
    end

    self:refresh_chat_label()
    safe_call(self.chat_input, "SetText", make_ftext(""))
    -- T4: the Darling subtitle shares this slot — only one of them is visible at a time
    if is_valid(self.player_line_border) then
        safe_call(self.player_line_border, "SetVisibility", 1)
        if self.player_line ~= nil then
            self.player_line.visible = false
        end
    end
    -- Auto-hide the small round chat button while the chat bar is open
    self._chat_fab_visible = false
    self._chat_fab_hover = false
    if is_valid(self.chat_fab) then
        self:set_widget_vis(self.chat_fab, "chat_fab", 1)
    end
    self:set_widget_vis(self.host_widget, "overlay_host", 4) -- Only the open chat accepts input
    safe_call(self.chat_border, "SetVisibility", 0) -- Visible

    -- Remember the pre-chat cursor state so close_chat_input can restore the scene's own input mode
    -- (story/exploration runs GameOnly with a hidden cursor; forcing GameAndUI there broke 'E' interact).
    local ok_cur, cur = pcall(function() return pc.bShowMouseCursor end)
    self._pre_chat_cursor_visible = (ok_cur and cur == true)

    -- Lock game/menu hotkeys briefly while typing so letters never trigger gameplay actions,
    -- but use GameAndUI (NEVER UIOnly!) so the user can NEVER be softlocked out of clicking or Esc.
    self:acquire_chat_input_lock(pc)
    self:release_deal_counter_lock()

    local wbl = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
    if is_valid(wbl) then
        -- EMouseLockMode::DoNotLock = 0, bHideCursorDuringCapture = false, bFlushInput = false
        safe_call(wbl, "SetInputMode_GameAndUIEx", pc, self.chat_input, 0, false, false)
    end
    pcall(function() pc.bShowMouseCursor = true end)
    safe_call(self.chat_input, "SetKeyboardFocus")

    self.chat_open = true
    self.chat_had_focus = false
    self.chat_opened_at = os.clock()
    self.chat_focus_retries = 0
    self._chat_pc_lmb_prev = true
    self._chat_last_click_at = self.chat_opened_at
    self._chat_enter_pending = nil
    self._chat_last_text = ""
    self._chat_last_text_change_at = self.chat_opened_at
    self._chat_last_refocus_at = self.chat_opened_at
    self:log("Opened in-game trash-talk chat input (target=" .. self.chat_target .. ")")
    return true
end

function ui_immersion:close_chat_input(opts)
    local pc = get_player_controller()
    if is_valid(self.chat_input) then
        safe_call(self.chat_input, "SetText", make_ftext(""))
    end
    if is_valid(self.chat_border) then
        safe_call(self.chat_border, "SetVisibility", 1) -- Collapsed
    end

    local was_open = self.chat_open or self.input_lock_active
    if self.chat_open then self._chat_closed_at = os.clock() end
    local defer_s = type(opts) == "table" and tonumber(opts.defer_lock_release_s) or nil
    local deferred = false
    if defer_s and defer_s > 0 and self._locks and self._locks.chat ~= nil then
        local now = os.clock()
        self._deferred_lock_releases = self._deferred_lock_releases or {}
        self._deferred_lock_releases.chat = {
            release_at = now + defer_s,
            hard_deadline = now + math.max(defer_s + 0.18, 0.35),
            owner = self._locks.chat.owner,
        }
        deferred = true
    else
        self:release_chat_input_lock(pc)
    end

    local wbl = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
    if was_open and is_valid(wbl) and is_valid(pc) then
        local in_search = (not self:is_game_menu_open()) and self:is_search_mode_active_live()
        if in_search or self._pre_chat_cursor_visible == false then
            -- 3D bar exploration (or cursor-less scene): always restore GameOnly + hidden cursor
            -- so stale pre_cursor_visible never breaks 'E' interact in the 3D bar.
            safe_call(wbl, "SetInputMode_GameOnly", pc, false)
            pcall(function() pc.bShowMouseCursor = false end)
        else
            -- Mouse-driven scenes (Title / tabletop): keep the previous GameAndUI behaviour
            safe_call(wbl, "SetInputMode_GameAndUIEx", pc, nil, 0, false, false)
            pcall(function() pc.bShowMouseCursor = true end)
        end
        safe_call(wbl, "SetFocusToGameViewport")
    end
    self._pre_chat_cursor_visible = nil

    -- Diagnostics: a leaked lock blocks native interact (e.g. story-mode 'E'); log if anything still holds one
    local lock_sub = safe_find_first("BCS_InputLockSubsystem")
    if was_open and (not deferred) and is_valid(lock_sub) then
        local ok_l, locked = safe_call(lock_sub, "IsInputLocked")
        if ok_l and locked == true then
            self:log("WARNING: BCS_InputLockSubsystem still reports IsInputLocked()=true after chat close")
        end
    end

    self.chat_open = false
    self.chat_had_focus = false
    self.chat_opened_at = 0
    self.chat_focus_retries = 0
    self._chat_enter_pending = nil
    self._chat_last_text = ""
    self._chat_last_text_change_at = 0
    self._chat_last_refocus_at = 0
    -- Arm the small round chat button briefly so an outside-click over its corner never reopens chat
    self._chat_fab_pc_prev = true
    self._chat_fab_armed_at = os.clock() + 0.20
    self:sync_overlay_host_visibility()

    -- Leaving deal input restores the plain chat chrome.
    local prev_mode = self.chat_mode or "chat"
    self.chat_mode = "chat"
    if prev_mode ~= "chat" then
        self:refresh_chat_chrome()
        local ok_c, err_c = pcall(function() self:on_directive_chat_closed(prev_mode) end)
        if not ok_c then
            self:log("on_directive_chat_closed error: " .. tostring(err_c))
        end
    end
end

function ui_immersion:read_chat_input_text()
    if not is_valid(self.chat_input) then
        return ""
    end
    local ok_t, ft = safe_call(self.chat_input, "GetText")
    local msg = ok_t and safe_text(ft, "") or ""
    return (msg:gsub("^%s+", ""):gsub("%s+$", ""))
end

--- Direct Enter key handler (invoked by hotkeys.lua ONLY while chat_open == true).
--- Uses a 60ms text-delta check so Windows CJK IME composition commits are NEVER mistaken for send,
--- while a real Enter outside composition submits crisply in ~60ms without relying on Slate focus-drop!
function ui_immersion:handle_chat_enter_key()
    if not self.chat_open or not is_valid(self.chat_input) then
        return false
    end
    local now = os.clock()
    if (now - (self.chat_opened_at or 0)) < 0.12 then
        return false
    end
    local pre_text = self:read_chat_input_text()
    self._chat_enter_pending = { at = now, pre_text = pre_text }
    return true
end

function ui_immersion:toggle_chat_input()
    if self.chat_open then
        self:close_chat_input()
        return false
    end
    return self:open_chat_input()
end

--- Handle ETextCommit: 1 = OnEnter (commit), 3 = OnCleared (Esc cancel), 2 = OnUserMovedFocus
function ui_immersion:handle_chat_commit(text_str, commit_method)
    if not self.chat_open then
        return
    end
    local msg = tostring(text_str or ""):gsub("^%s+", ""):gsub("%s+$", "")
    local is_enter = (commit_method == 1)
    local is_cancel = (commit_method == 3)

    -- Deal input reuses this IME-safe bar.
    if (self.chat_mode or "chat") ~= "chat" then
        return self:handle_directive_chat_commit(self.chat_mode, msg, is_enter, is_cancel)
    end

    local echo_msg = nil
    if is_enter and msg ~= "" and self.ipc then
        local chat_id = self.ipc:push_human_chat(msg, self.chat_target)
        self:log(string.format("Submitted human_chat #%s (target=%s): %s", tostring(chat_id), self.chat_target, msg))
        echo_msg = msg
    elseif is_cancel then
        self:log("Cancelled trash-talk chat input.")
    end

    local target = self.chat_target
    self:close_chat_input(is_cancel and { defer_lock_release_s = 0.18 } or nil)

    -- T4: the input box "turns into" the line Darling just said
    if echo_msg ~= nil and self:ui_cfg("echo_human_chat", true) ~= false then
        self:show_player_line(echo_msg, { source = "human", target = target })
    end
end

--- Called periodically on the game thread: mounts the overlay, injects native menu entries, polls clicks,
--- drives the settings page, IME-safe chat & fades.
function ui_immersion:tick_game_thread()
    local now = os.clock()

    -- Unbind stale viewport widgets immediately on level travel before attempting any reuse or remount.
    if (self.host_widget ~= nil or self.root_canvas ~= nil)
        and (not is_valid(self.host_widget) or not is_valid(self.root_canvas)) then
        self:on_overlay_lost()
    end
    if self.page ~= nil and (not is_valid(self.page.host) or not is_valid(self.page.canvas)) then
        self:on_settings_page_lost()
    end
    if self._dl ~= nil and (not is_valid(self._dl.host) or not is_valid(self._dl.canvas)) then
        self:on_directive_layer_lost()
    end
    if self._hc_preview_layer ~= nil and (not is_valid(self._hc_preview_layer.host) or not is_valid(self._hc_preview_layer.canvas)) then
        self:destroy_hand_check_preview_layer()
    end
    if self.title_wb ~= nil and not is_valid(self.title_wb) then
        self.title_wb = nil
        self.title_menu_btn = nil
        self.title_menu_nav_btn = nil
        self.title_pure_btn = nil
        self.title_pure_nav_btn = nil
        self._native_click.title_menu = nil
    end
    if self.gm_widget ~= nil and not is_valid(self.gm_widget) then
        self.gm_widget = nil
        self.gm_btn = nil
        self.gm_nav_btn = nil
        self._gm_visible = false
        self._native_click.gm_ai = nil
    end

    -- Drain deferred input-lock releases (e.g. Esc-closing chat/deal guard against WB_GameMenu_C pop)
    self:run_guarded("deferred_locks", self.tick_deferred_lock_releases, now)

    -- Ensure the overlay is mounted on BOTH Title Screen & MainGame (survives OpenLevel travel!)
    if (not is_valid(self.host_widget) or not is_valid(self.root_canvas))
        and (now - self.last_mount_attempt_clock) >= 0.5 then
        self.last_mount_attempt_clock = now
        self:ensure_overlay_mounted()
    end

    -- Inject single unified native "模式与纯对战" into WB_Title_C (throttled 0.6s, zero overhead in match)
    if (now - self.last_title_scan_clock) >= 0.6 then
        self.last_title_scan_clock = now
        if not is_valid(self.title_menu_btn) then
            self:ensure_title_menu_buttons()
        end
    end

    -- In-match Esc game menu entry (throttled 0.5 s inside)
    self:run_guarded("game_menu", self.scan_game_menu, now)

    -- Rising-edge clicks on the cloned native entries (Title options / game menu option)
    self:run_guarded("native_clicks", self.poll_native_menu_clicks, now)

    -- Modal "游戏模式" page (Esc + button polling only while open)
    self:run_guarded("settings_page", self.tick_ai_settings_page, now)

    -- Periodic status refresh (warn toasts on abnormal transitions, peek marker, open page values)
    if (now - self.last_bar_refresh_clock) >= 0.35 then
        self.last_bar_refresh_clock = now
        self:run_guarded("status", self.refresh_status, now)
    end

    -- Auto-hide fallback dialogue subtitle banner
    if self.fallback_hide_at > 0 and now >= self.fallback_hide_at then
        self.fallback_hide_at = 0
        if is_valid(self.fallback_border) then
            safe_call(self.fallback_border, "SetVisibility", 1) -- Collapsed
        end
    end

    -- Immersion channels (each isolated so one failure never blocks chat focus handling below)
    self:run_guarded("toast", self.tick_toast, now)
    self:run_guarded("peek_hint", self.tick_peek_hint, now)
    self:run_guarded("player_line", self.tick_player_line, now)
    -- T2: flush queued goddess lines once native script / WaitNext / native voice are all idle
    self:run_guarded("goddess_queue", self.flush_goddess_queue, now)
    -- T4/T6: one-shot native dialogue widget geometry log + opt-in native font probe (in-match only)
    self:run_guarded("native_probe", self.probe_native_dialogue_widget, now)
    -- Directive layer (催眠手牌 / 弃牌 / 判定演出 / 催眠选项 / 敢留印记 / 交易条 / 加浓保底)
    self:run_guarded("directives_ui", self.tick_directives_ui, now)
    -- Small round pure-mouse chat button (tabletop only; hidden in 3D bar / cutscenes / modals / open chat)
    self:run_guarded("chat_fab", self.tick_chat_fab, now)

    -- Chat lifecycle while open: explicit Enter (with 60ms IME-delta guard), Send button click,
    -- left target-pill click, click-outside auto-close, and gentle sticky focus (NEVER auto-cancel on focus wobble!).
    if self.chat_open then
        if not is_valid(self.chat_input) then
            self:close_chat_input()
            return
        end
        local elapsed = now - (self.chat_opened_at or 0)

        -- Track current text changes so we can tell IME composition commits apart from real Enter-to-send
        local cur_text = self:read_chat_input_text()
        if cur_text ~= (self._chat_last_text or "") then
            self._chat_last_text = cur_text
            self._chat_last_text_change_at = now
        end

        -- Clicking outside the chat bar immediately closes it; clicking left pill cycles target; clicking right pill sends!
        local pc_down, pc_click = self:poll_lmb_edge(self._chat_pc_lmb_prev == true)
        self._chat_pc_lmb_prev = pc_down
        if pc_click and elapsed >= 0.12 and (now - (self._chat_last_click_at or -10.0)) >= 0.08 then
            self._chat_last_click_at = now
            local cw, ch = self:get_canvas_size(now)
            local wll, pc = self:get_wll(), self:get_cached_pc()
            local mx, my = nil, nil
            if wll and is_valid(pc) then
                local ok_m, mp = safe_call(wll, "GetMousePositionOnViewport", pc)
                mx, my = vec_xy(ok_m and mp or nil)
            end
            local chat_rect = modal.layout_rect({ layout = CHAT_BAR_LAYOUT }, cw, ch)
            if chat_rect ~= nil and mx ~= nil and my ~= nil then
                if not rect_has(chat_rect, mx, my) then
                    -- v2.0: the deal strip's 价格 / 类型 / 取消 buttons live just above the bar while composing a deal
                    if self.chat_mode ~= "chat" and self:directive_chat_side_click(mx, my, now) then
                        if self.chat_open and is_valid(self.chat_input) then
                            safe_call(self.chat_input, "SetKeyboardFocus")
                            self._chat_last_refocus_at = now
                        end
                        return
                    end
                    self:log("Closed trash-talk chat input on outside click.")
                    self:close_chat_input()
                    return
                elseif mx <= (chat_rect.x + 118.0) then
                    -- Clicking the left target pill cycles target ("双方" -> "女神" -> "我方 AI");
                    -- while composing a 吧台交易 it toggles 台词 / 推杯 instead
                    if self.chat_mode == "deal" then
                        self:toggle_deal_kind()
                    elseif self.chat_mode == "chat" then
                        self:cycle_chat_target()
                    end
                    safe_call(self.chat_input, "SetKeyboardFocus")
                    self._chat_last_refocus_at = now
                elseif mx >= (chat_rect.x + chat_rect.w - CHAT_SEND_PILL_W) then
                    -- Clicking the right "发送" / "开价" pill submits immediately (0ms);
                    -- in deal mode always forward so empty 「买台词」 shows its validation toast.
                    if cur_text ~= "" or self.chat_mode == "deal" or self:chat_mode_allows_empty_submit() then
                        self:handle_chat_commit(cur_text, 1)
                        if not self.chat_open then
                            return
                        end
                    end
                    safe_call(self.chat_input, "SetKeyboardFocus")
                    self._chat_last_refocus_at = now
                elseif self._chat_hyp_shown and self.chat_mode == "chat"
                    and mx >= (chat_rect.x + chat_rect.w - CHAT_SEND_PILL_W - CHAT_HYP_PILL_W) then
                    -- 「用催眠卡发送」: the ONLY chat path that spends the 催眠 card (plain 发送 never does)
                    if cur_text ~= "" then
                        self:chat_send_with_hypnosis(cur_text)
                        if not self.chat_open then
                            return
                        end
                    end
                    safe_call(self.chat_input, "SetKeyboardFocus")
                    self._chat_last_refocus_at = now
                else
                    safe_call(self.chat_input, "SetKeyboardFocus")
                    self._chat_last_refocus_at = now
                end
            end
        end

        -- Resolve pending Enter press after 60ms IME-delta guard
        local pend = self._chat_enter_pending
        if pend ~= nil and (now - pend.at) >= CHAT_ENTER_IME_GUARD_S then
            self._chat_enter_pending = nil
            if cur_text ~= pend.pre_text then
                -- Text changed right after Enter -> IME composition committed characters; keep editing!
                safe_call(self.chat_input, "SetKeyboardFocus")
                self._chat_last_refocus_at = now
            elseif cur_text ~= "" or self:chat_mode_allows_empty_submit() then
                self:handle_chat_commit(cur_text, 1)
                return
            end
        end

        -- 「用催眠卡发送」 pill follows whether a 催眠 card is currently held (normal chat mode only)
        if (now - (self._chat_hyp_refresh_at or -10.0)) >= 0.25 then
            self._chat_hyp_refresh_at = now
            self:refresh_chat_hypnosis_pill()
        end

        -- Sticky keyboard focus: if UINav hover or IME momentarily drops focus, gently re-focus instead of cancelling!
        local ok_f, has_focus = safe_call(self.chat_input, "HasKeyboardFocus")
        if ok_f then
            if has_focus == true then
                self.chat_had_focus = true
            elseif (now - (self._chat_last_refocus_at or 0)) >= CHAT_REFOCUS_INTERVAL_S then
                self._chat_last_refocus_at = now
                safe_call(self.chat_input, "SetKeyboardFocus")
            end
        end
    end
end

function ui_immersion:run_guarded(name, fn, now)
    local ok, err = pcall(fn, self, now)
    if not ok then
        self:log_throttled("tick_" .. name, "tick[" .. name .. "] error: " .. tostring(err))
    end
end

--- T3: system toast lifecycle (2.5 s, last 0.4 s fades out via SetRenderOpacity)
function ui_immersion:tick_toast(now)
    if self.toast_until <= 0 then
        return
    end
    if not is_valid(self.toast_border) then
        self.toast_until = 0
        return
    end
    local remaining = self.toast_until - now
    if remaining <= 0 then
        self.toast_until = 0
        safe_call(self.toast_border, "SetVisibility", 1)
        self:set_widget_opacity(self.toast_border, "toast", 1.0, true)
        return
    end
    local op = (remaining < TOAST_FADE_S) and (remaining / TOAST_FADE_S) or 1.0
    self:set_widget_opacity(self.toast_border, "toast", clamp(op, 0.0, 1.0))
end

--- T5: ambient peek hint timeline (fade in 0.25 s -> hold -> fade out 0.6 s)
function ui_immersion:tick_peek_hint(now)
    local ph = self.peek_hint
    if ph == nil then
        return
    end
    local border = self.peek_banner_border
    if not is_valid(border) then
        self.peek_hint = nil
        return
    end
    local e = now - ph.started
    local op
    if e < PEEK_FADE_IN_S then
        op = e / PEEK_FADE_IN_S
    elseif e < PEEK_FADE_IN_S + ph.hold then
        op = 1.0
    elseif e < PEEK_FADE_IN_S + ph.hold + PEEK_FADE_OUT_S then
        op = 1.0 - (e - PEEK_FADE_IN_S - ph.hold) / PEEK_FADE_OUT_S
    else
        self.peek_hint = nil
        safe_call(border, "SetVisibility", 1)
        self:set_widget_opacity(border, "peek_hint", 0.0, true)
        return
    end
    self:set_widget_opacity(border, "peek_hint", clamp(op, 0.0, 1.0))
end

--- T4: Darling subtitle typewriter (UTF-8 codepoints) -> hold -> 0.5 s linear fade -> Collapsed
function ui_immersion:tick_player_line(now)
    local pl = self.player_line
    if pl == nil then
        return
    end
    local border, txt = self.player_line_border, self.player_line_text
    if not is_valid(border) or not is_valid(txt) then
        if (now - pl.started) > 15.0 then
            self.player_line = nil -- overlay never mounted: drop silently
        end
        return
    end

    -- Shares the chat input slot: hidden while the input box is open
    if self.chat_open then
        if pl.visible then
            safe_call(border, "SetVisibility", 1)
            pl.visible = false
        end
    elseif not pl.visible then
        safe_call(border, "SetVisibility", 3) -- HitTestInvisible
        pl.visible = true
    end

    if pl.shown < pl.total then
        local cps = math.max(1.0, tonumber(self:ui_cfg("player_line_chars_per_s", 30)) or 30)
        local n = math.min(pl.total, 1 + math.floor((now - pl.started) * cps))
        if n ~= pl.shown then
            pl.shown = n
            safe_call(txt, "SetText", make_ftext(utf8_prefix(pl.full, n)))
            if n >= pl.total then
                pl.typed_done_at = now
                if is_valid(self.player_line_mark) then
                    if pl.mark then
                        safe_call(self.player_line_mark, "SetText", make_ftext(pl.mark))
                        safe_call(self.player_line_mark, "SetVisibility", 3)
                    else
                        safe_call(self.player_line_mark, "SetVisibility", 1)
                    end
                end
            end
        end
        self:set_widget_opacity(border, "player_line", 1.0)
        return
    end

    local t = now - (pl.typed_done_at or now) - pl.hold
    if t < 0 then
        self:set_widget_opacity(border, "player_line", 1.0)
        return
    end
    if t < PLAYER_LINE_FADE_S then
        self:set_widget_opacity(border, "player_line", clamp(1.0 - t / PLAYER_LINE_FADE_S, 0.0, 1.0))
        return
    end
    self.player_line = nil
    safe_call(border, "SetVisibility", 1)
    self:set_widget_opacity(border, "player_line", 1.0, true)
end

-- ============================================================================
-- T2: Goddess Line Queue (replaces the old bottom-centre fallback during native busy windows)
-- ============================================================================

local TABLETOP_INTERACTIVE_PHASES = {
    player_turn = true,
    player_select_glass = true,
    player_choose_drinks = true,
    player_choose_skill_item = true,
    player_respond_rule = true,
    player_discard = true,
    goddess_turn = true,
    goddess_propose_rule = true,
}

--- True while the human/AI is actively on an interactive tabletop decision screen (glass pick, trick play,
--- drink reroll tray, rule response, etc.). In Stage 2+ Story Mode, an ambient ChobiScript or WaitNext flag
--- can remain true for the entire player turn while zero native voice is playing; never drop live Goddess
--- chat replies during interactive tabletop play!
function ui_immersion:is_tabletop_interactive_phase()
    local ex = self.executor
    if ex == nil then
        return false
    end
    if TABLETOP_INTERACTIVE_PHASES[tostring(ex.phase or "")] == true then
        return true
    end
    local pdb = ex.active_abilities and ex.active_abilities.play_drink_to_board
    if is_valid(pdb) and safe_prop(pdb, "bIsActive", true) ~= false then
        return true
    end
    return false
end

local CHAT_FAB_BLOCKED_PHASES = {
    idle = true,
    title = true,
    bar = true,
    cutscene = true,
    match_over = true,
}

--- Pure-mouse round chat button visibility: shown ONLY on interactive tabletop screens during an AI match;
--- completely hidden in 3D bar exploration, Title, Native mode, cutscenes, menus/modals, and while chat is open.
function ui_immersion:compute_chat_fab_state(now)
    if not self.in_match_ui then
        return { visible = false }
    end
    if self.ipc == nil or self.ipc:get_goddess_mode() == "off" then
        return { visible = false }
    end
    if self.chat_open == true then
        return { visible = false }
    end
    if self:is_on_title_screen() or self:is_in_search_mode(now) then
        return { visible = false }
    end
    if self:is_any_modal_open() or self:is_any_page_open() or pure_battle_panel_open()
        or self:is_game_menu_open() then
        return { visible = false }
    end
    if self:is_directive_movie_active() or self:is_hypnosis_roll_active() then
        return { visible = false }
    end
    if (self._dir_panel and self._dir_panel.open) or self._dir_point ~= nil then
        return { visible = false }
    end
    if self:is_hand_check_open() or self._ro_hand_check_open == true then
        return { visible = false }
    end
    if self.executor and self.executor.native_discard ~= nil then
        return { visible = false }
    end
    local phase = (self.executor and self.executor.phase) or (self._dir_view and self._dir_view.phase) or nil
    if phase ~= nil then
        local ps = tostring(phase)
        if CHAT_FAB_BLOCKED_PHASES[ps] then
            return { visible = false }
        end
        if (not TABLETOP_INTERACTIVE_PHASES[ps]) and ps ~= "goddess_shuffle_window" then
            if self:is_native_script_running() then
                return { visible = false }
            end
        end
    elseif self:is_native_script_running() then
        return { visible = false }
    end
    local hyp_ready = (self._dir_slot_state and self._dir_slot_state.playable == true
        and not self._dir_slot_state.pending_choice
        and not (self.ipc and self.ipc:is_seat_mcp_active("player"))) == true
    return { visible = true, hyp_ready = hyp_ready }
end

--- Drive the small round pure-mouse chat button (fade-in, hover tint, OS/PC LMB click -> open_chat_input).
function ui_immersion:tick_chat_fab(now)
    now = now or os.clock()
    local st = self:compute_chat_fab_state(now)
    local show = st.visible == true and is_valid(self.chat_fab)
    local was_visible = self._chat_fab_visible == true
    self._chat_fab_visible = show
    self._chat_fab_state = { visible = show, hover = false, hyp_ready = st.hyp_ready == true }
    self:sync_overlay_host_visibility()

    if not show then
        self._chat_fab_hover = false
        if is_valid(self.chat_fab) then
            self:set_widget_vis(self.chat_fab, "chat_fab", 1)
        end
        self._chat_fab_pc_prev = self:get_lmb_state()
        return
    end

    if not was_visible then
        self._chat_fab_appeared_at = now
        self._chat_fab_pc_prev = self:get_lmb_state()
    end

    local cw, ch = self:get_canvas_size(now)
    local mx, my = self:get_mouse_canvas()
    local rect = modal.layout_rect({ layout = CHAT_FAB_LAYOUT }, cw, ch)
    local hovered = rect_has(rect, mx, my)
    self._chat_fab_hover = hovered
    self._chat_fab_state.hover = hovered

    local bg_key = hovered and "hover" or "idle"
    if self._chat_fab_bg_key ~= bg_key then
        self._chat_fab_bg_key = bg_key
        safe_call(self.chat_fab, "SetBrushColor", hovered and CHAT_FAB_COLORS.hover_bg or CHAT_FAB_COLORS.idle_bg)
    end
    local rim_hyp = st.hyp_ready == true
    if self._chat_fab_rim_hyp ~= rim_hyp then
        self._chat_fab_rim_hyp = rim_hyp
        apply_round_border_brush(self.chat_fab, CHAT_FAB_LAYOUT.size.Y * 0.5, 1.5,
            rim_hyp and CHAT_FAB_COLORS.rim_hyp or CHAT_FAB_COLORS.rim, true)
    end

    local age = math.max(0.0, now - (self._chat_fab_appeared_at or now))
    local fade = clamp(age / CHAT_FAB_FADE_IN_S, 0.0, 1.0)
    local target_op = hovered and 1.0 or (0.82 * fade)
    self:set_widget_opacity(self.chat_fab, "chat_fab", target_op)
    self:set_widget_vis(self.chat_fab, "chat_fab", 0) -- Visible: absorbs clicks on its small circle

    local pc_down, pc_edge = self:poll_lmb_edge(self._chat_fab_pc_prev == true)
    self._chat_fab_pc_prev = pc_down

    if pc_edge and hovered and now >= (self._chat_fab_armed_at or 0.0)
        and (now - (self._chat_fab_last_fire or -10.0)) >= 0.25 then
        self._chat_fab_last_fire = now
        self._dir_pc_prev = true
        self:open_chat_input()
    end
end

function ui_immersion:is_native_dialogue_busy()
    if self:is_native_voice_playing() then
        return true
    end
    if self:is_tabletop_interactive_phase() then
        return false
    end
    local dlg_sub = self:get_cached_dlg_sub()
    if is_valid(dlg_sub) then
        local ok_w, w = safe_call(dlg_sub, "IsWaitingForNext")
        if ok_w and w == true then
            return true
        end
    end
    if self:is_native_script_running() then
        return true
    end
    return false
end

function ui_immersion:enqueue_goddess_line(text, emotion, voice_asset_path, voice_id, opts, reason_tag)
    local q = self.pending_dialogue_queue
    local now = os.clock()
    local qopts = shallow_copy(opts)
    local had_prefer = qopts.prefer_subtitle == true
    qopts.prefer_subtitle = nil -- never re-enqueue on dequeue (suppress_voice is preserved)
    qopts._dequeued = nil
    q[#q + 1] = {
        text = text,
        emotion = emotion,
        voice_asset_path = voice_asset_path,
        voice_id = voice_id,
        opts = qopts,
        enqueued_at = now,
        not_before = had_prefer and (now + PREFER_SUBTITLE_GRACE_S) or now,
    }
    local max_len = math.max(1, math.floor(tonumber(self:ui_cfg("goddess_line_max_queue_len", 2)) or 2))
    while #q > max_len do
        local dropped = table.remove(q, 1)
        self:log("Goddess line queue full -> dropped oldest: " .. tostring(dropped and dropped.text))
    end
    local why = reason_tag and ("native busy: " .. tostring(reason_tag)) or "native busy"
    self:log(string.format("Queued goddess line (%d/%d, %s): %s", #q, max_len, why, tostring(text)))
end

function ui_immersion:flush_goddess_queue(now)
    if self:is_directive_movie_active() or self._dir_panel.open then return end
    local q = self.pending_dialogue_queue
    if #q == 0 then
        return
    end
    if (now - self._last_queue_check) < 0.1 then
        return
    end
    self._last_queue_check = now
    local max_age = tonumber(self:ui_cfg("goddess_line_max_queue_s", 4.0)) or 4.0
    while #q > 0 and (now - q[1].enqueued_at) > max_age do
        local stale = table.remove(q, 1)
        self:log("Goddess line expired in queue (> " .. tostring(max_age) .. "s), dropped: " .. tostring(stale.text))
    end
    if #q == 0 then
        return
    end
    local head = q[1]
    if now < (head.not_before or 0) then
        return
    end
    if self:is_native_dialogue_busy() then
        return
    end
    table.remove(q, 1)
    local o = shallow_copy(head.opts)
    o.prefer_subtitle = nil
    o._dequeued = true
    self:show_dialogue("goddess", head.text, head.emotion, head.voice_asset_path, head.voice_id, o)
end

-- ============================================================================
-- T4/T6: Native Dialogue Widget Probe (geometry log + opt-in native font reuse)
-- ============================================================================

local function fmt_vec2(v)
    if v == nil then
        return "nil"
    end
    local ok, s = pcall(function()
        return string.format("(%.1f, %.1f)", tonumber(v.X) or -1, tonumber(v.Y) or -1)
    end)
    return ok and s or tostring(v)
end

function ui_immersion:probe_native_dialogue_widget(now)
    if (not self.in_match_ui) or self._native_dlg_probe_done then
        return
    end
    if (now - self._last_dlg_widget_scan) < 2.0 then
        return
    end
    self._last_dlg_widget_scan = now
    local w = safe_find_first("WB_MainGame_DialogueText_C")
    if not is_valid(w) then
        return
    end
    self._cached_dlg_widget = w
    self._native_dlg_probe_done = true
    if self:ui_cfg("log_native_dialogue_geometry", true) ~= false then
        local ok, err = pcall(function() self:log_native_dialogue_geometry(w) end)
        if not ok then
            self:log("[DlgGeometry] probe error: " .. tostring(err))
        end
    end
    if self:ui_cfg("use_native_font", false) == true then
        self:apply_native_font_probe(w)
    end
    -- TODO(T4/§6.3): WB_Choise_C Obi_* band brush reuse as Darling subtitle backplate is intentionally NOT
    -- attempted (FSlateBrush ResourceObject marshaling is unverified on UE 5.8). Needs a live probe first.
end

--- Read-only debug log of the native goddess dialogue widget's on-screen placement (spec §4 / §6.1).
function ui_immersion:log_native_dialogue_geometry(w)
    local parts = { "class=" .. obj_class_name(w) }
    local slot = safe_prop(w, "Slot", nil)
    if is_valid(slot) then
        parts[#parts + 1] = "slot=" .. obj_class_name(slot)
        for _, fn in ipairs({ "GetPosition", "GetSize", "GetAlignment" }) do
            local ok_v, v = safe_call(slot, fn)
            if ok_v then
                parts[#parts + 1] = fn:sub(4) .. "=" .. fmt_vec2(v)
            end
        end
        local ok_a, anchors = safe_call(slot, "GetAnchors")
        if ok_a and anchors ~= nil then
            local ok_f, s = pcall(function()
                return "Anchors=" .. fmt_vec2(anchors.Minimum) .. "-" .. fmt_vec2(anchors.Maximum)
            end)
            if ok_f then parts[#parts + 1] = s end
        end
        local ok_p, parent = safe_call(w, "GetParent")
        if ok_p and is_valid(parent) then
            parts[#parts + 1] = "parent=" .. obj_class_name(parent)
        end
    end
    local ok_g, geo = safe_call(w, "GetCachedGeometry")
    local sbl = safe_static_find("/Script/UMG.Default__SlateBlueprintLibrary")
    if ok_g and geo ~= nil and is_valid(sbl) then
        local ok_ls, ls = safe_call(sbl, "GetLocalSize", geo)
        if ok_ls then parts[#parts + 1] = "LocalSize=" .. fmt_vec2(ls) end
        local ok_as, as = safe_call(sbl, "GetAbsoluteSize", geo)
        if ok_as then parts[#parts + 1] = "AbsSize=" .. fmt_vec2(as) end
        local ok_tl, tl = safe_call(sbl, "LocalToAbsolute", geo, { X = 0.0, Y = 0.0 })
        if ok_tl then parts[#parts + 1] = "AbsTopLeft=" .. fmt_vec2(tl) end
    end
    local wll = safe_static_find("/Script/UMG.Default__WidgetLayoutLibrary")
    local pc = self:get_cached_pc()
    if is_valid(wll) and is_valid(pc) then
        local ok_vs, vs = safe_call(wll, "GetViewportSize", pc)
        if ok_vs then parts[#parts + 1] = "Viewport=" .. fmt_vec2(vs) end
    end
    self:log("[DlgGeometry] WB_MainGame_DialogueText_C " .. table.concat(parts, " "))
end

--- ISOLATED, OPT-IN probe (cfg.ui.use_native_font, default false): copy the native TextBlock_1Line Font onto
--- ONE TextBlock (the Darling subtitle). FSlateFontInfo carries a FontObject pointer — nested struct marshaling
--- is unverified on UE 5.8 / RE-UE4SS, so nothing else depends on this and the result is logged for §6.2.
function ui_immersion:apply_native_font_probe(w)
    local result = "not_attempted"
    local ok, err = pcall(function()
        local src_tb = safe_prop(w, "TextBlock_1Line", nil)
        if not is_valid(src_tb) then
            result = "no TextBlock_1Line"
            return
        end
        local targets = { { self.player_line_text, PLAYER_LINE_FONT_SIZE, "player_line" } }
        if self:ui_cfg("native_font_probe_only", true) == false then
            targets[#targets + 1] = { self.toast_text, TOAST_FONT_SIZE, "toast" }
            targets[#targets + 1] = { self.peek_banner_text, PEEK_HINT_FONT_SIZE, "peek_hint" }
        end
        local applied = {}
        for _, t in ipairs(targets) do
            local tb, size, name = t[1], t[2], t[3]
            if is_valid(tb) then
                -- Read the native struct (never mutate it: the wrapper may alias native widget memory)
                local src_font = src_tb.Font
                if src_font ~= nil then
                    tb:SetFont(src_font)
                    -- Resize OUR OWN copy afterwards
                    local mine = tb.Font
                    if mine ~= nil then
                        mine.Size = size
                        tb:SetFont(mine)
                    end
                    applied[#applied + 1] = name
                end
            end
        end
        result = (#applied > 0) and ("applied_to=" .. table.concat(applied, ",")) or "no_target"
    end)
    self:log(string.format("[FontProbe] use_native_font=true ok=%s result=%s err=%s",
        tostring(ok), tostring(result), tostring(ok and "-" or err)))
    return ok
end

-- ============================================================================
-- Hell Mode Peek Notification Banner & UE 5.8 Official Voice Playback
-- ============================================================================

local function normalize_voice_asset_path(voice_asset_path, voice_id)
    local raw = (type(voice_asset_path) == "string" and voice_asset_path ~= "") and voice_asset_path or nil
    if not raw and type(voice_id) == "string" and voice_id ~= "" then
        raw = "/Game/Bacchus/Audio/Voice/" .. voice_id
    end
    if not raw then
        return nil
    end
    -- UE LoadAsset requires /Package/Path/Asset.Asset format
    if not raw:find(".", 1, true) then
        local tail = raw:match("([^/]+)$")
        if tail and tail ~= "" then
            raw = raw .. "." .. tail
        end
    end
    return raw
end

function ui_immersion:is_native_script_running()
    if not is_valid(self._cached_script_sub) then
        self._cached_script_sub = safe_find_first("CBS_ScriptSubsystem")
    end
    if is_valid(self._cached_script_sub) then
        local ok_r, running = safe_call(self._cached_script_sub, "IsAnyScriptRunning")
        if ok_r and running == true then
            return true
        end
    end
    return false
end

function ui_immersion:is_native_voice_playing()
    if not is_valid(self._cached_dlg_sub) then
        self._cached_dlg_sub = safe_find_first("BCS_DialogueSubsystem")
    end
    if is_valid(self._cached_dlg_sub) then
        local native_voice = safe_prop(self._cached_dlg_sub, "CurrentDialogueVoice", nil)
        if is_valid(native_voice) then
            local ok_p, playing = safe_call(native_voice, "IsPlaying")
            if ok_p and playing == true then
                return true
            end
        end
    end
    return false
end

function ui_immersion:stop_active_voices()
    -- Per docs/reflection/game_api_map.md §9.1 & Tournament Hotfix #3:
    -- 1. NEVER stop native UBCS_DialogueSubsystem.CurrentDialogueVoice (preserves lip-sync & animation pacing).
    -- 2. NEVER dereference previously spawned bAutoDestroy=true UAudioComponent pointers across UE5 GC cycles!
    self.active_mod_voice_comp = nil
end

function ui_immersion:play_voice(voice_asset_path, voice_id)
    if self.ipc and self.ipc.is_voice_enabled and (not self.ipc:is_voice_enabled()) then
        return false, "voice_disabled"
    end
    -- Preserve 100% native audio + lip-sync alignment: never play overlapping mod voice
    -- while a native CurrentDialogueVoice is active, or during non-interactive cutscene ChobiScripts.
    local block_by_script = (not self:is_tabletop_interactive_phase()) and self:is_native_script_running()
    if block_by_script or self:is_native_voice_playing() then
        return false, "native_audio_active_preserved"
    end
    -- Gentle cooldown so back-to-back commands never overlap mod voices without holding auto-destroyed UAudioComponents
    local now = os.clock()
    if self._last_voice_clock and (now - self._last_voice_clock) < 1.2 then
        return false, "voice_cooldown"
    end
    local full_path = normalize_voice_asset_path(voice_asset_path, voice_id)
    if not full_path then
        return false, "no_voice_path"
    end

    -- Tournament Hotfix #3: NEVER cache unrooted LoadAsset() USoundWave/USoundClass pointers across UE5 GC cycles!
    -- Always resolve fresh via StaticFindObject -> LoadAsset so GC-swept pointers can NEVER trigger an AV in SpawnSound2D!
    local sound_obj = safe_static_find(full_path)
    if (not is_valid(sound_obj)) and type(LoadAsset) == "function" then
        local ok_l, loaded = pcall(LoadAsset, full_path)
        if ok_l and is_valid(loaded) then
            sound_obj = loaded
        end
    end
    if not is_valid(sound_obj) then
        return false, "voice_asset_load_failed:" .. full_path
    end

    local world_ctx = self:get_cached_pc() or safe_find_first("BCS_MainGameSubsystem")
    local gs = safe_static_find("/Script/Engine.Default__GameplayStatics")
    if not is_valid(gs) or not is_valid(world_ctx) then
        return false, "gameplay_statics_unavailable"
    end

    local ok_sp, comp = safe_call(gs, "SpawnSound2D", world_ctx, sound_obj, 1.0, 1.0, 0.0, nil, false, true)
    if ok_sp and is_valid(comp) then
        -- Resolve SC_Voice fresh (never cache unrooted USoundClass across GC)
        local sc_path = (self.cfg.voice and self.cfg.voice.sound_class_path) or "/Game/Bacchus/Audio/SC_Voice.SC_Voice"
        local sc = safe_static_find(sc_path)
        if is_valid(sc) then
            pcall(function() comp.SoundClassOverride = sc end)
        end

        -- Register with UBCS_VoiceEffectSubsystem (EBCS_VoiceRoute::Dialogue = 0) for drunk reverb/filters
        local voice_fx = safe_find_first("BCS_VoiceEffectSubsystem")
        if is_valid(voice_fx) then
            safe_call(voice_fx, "RegisterVoice", comp, 0)
        end

        self._last_voice_clock = now
        self:log("Played official voice: " .. tostring(voice_id or full_path))
        return true, "played_spawn_sound_2d"
    end

    -- Fallback: PlaySound2D if SpawnSound2D signature differed
    local ok_ps = safe_call(gs, "PlaySound2D", world_ctx, sound_obj, 1.0, 1.0, 0.0, nil, nil, true)
    if ok_ps then
        self._last_voice_clock = now
        self:log("Played official voice (PlaySound2D fallback): " .. tostring(voice_id or full_path))
        return true, "played_sound_2d_fallback"
    end

    return false, "sound_playback_failed"
end

--- Pick a narrative peek line from the configured pool (never the same line twice in a row).
function ui_immersion:pick_peek_line(window)
    local key = (window == "shuffle") and "peek_hint_lines_shuffle" or "peek_hint_lines_other"
    local pool = self:ui_cfg(key, nil)
    if type(pool) ~= "table" or #pool == 0 then
        pool = (window == "shuffle") and DEFAULT_PEEK_LINES_SHUFFLE or DEFAULT_PEEK_LINES_OTHER
    end
    local pick = pool[1]
    if #pool > 1 then
        for _ = 1, 8 do
            pick = pool[math.random(#pool)]
            if pick ~= self._last_peek_line then
                break
            end
        end
    end
    self._last_peek_line = pick
    return tostring(pick)
end

--- T5 ambient peek hint (signature & (ok, msg) returns unchanged for action_executor).
function ui_immersion:show_peek_banner(window, custom_text)
    local msg = custom_text
    if type(msg) ~= "string" or msg == "" then
        msg = self:pick_peek_line(window)
    end
    self:log(string.format("Hell Mode peek hint (%s): %s", tostring(window), msg))

    -- Residual per-turn marker is a fairness requirement: set it even if the overlay is not mounted yet
    self:set_peek_marker()

    -- Optional non-verbal goddess sound (cfg.ui.peek_hint_voice_ids, empty by default);
    -- play_voice itself refuses while native script / native voice is active.
    local voice_ids = self:ui_cfg("peek_hint_voice_ids", nil)
    if type(voice_ids) == "table" and #voice_ids > 0 then
        pcall(function()
            self:play_voice(nil, voice_ids[math.random(#voice_ids)])
        end)
    end

    if self:ensure_overlay_mounted() and is_valid(self.peek_banner_border) and is_valid(self.peek_banner_text) then
        local hold = tonumber(self:ui_cfg("peek_hint_hold_s", nil))
            or tonumber(self.cfg.voice and self.cfg.voice.peek_banner_duration_s) -- legacy fallback
            or 2.5
        safe_call(self.peek_banner_text, "SetText", make_ftext(msg))
        self:set_widget_opacity(self.peek_banner_border, "peek_hint", 0.0, true)
        safe_call(self.peek_banner_border, "SetVisibility", 3) -- HitTestInvisible
        self.peek_hint = { started = os.clock(), hold = math.max(0.0, hold) }
        return true, "Displayed top-of-table peek hint"
    end
    return false, "Overlay not mounted yet"
end

-- ============================================================================
-- T3: System Toast Channel (top-left; no speaker names)
-- ============================================================================

function ui_immersion:show_system_toast(text, level, duration)
    local msg = tostring(text or "")
    if msg == "" then
        return false
    end
    level = (level == "warn") and "warn" or "info"
    self:log("Toast[" .. level .. "]: " .. msg)
    if not self:ensure_overlay_mounted() or not is_valid(self.toast_border) or not is_valid(self.toast_text) then
        return false
    end
    safe_call(self.toast_border, "SetBrushColor", (level == "warn") and TOAST_WARN_BG or TOAST_INFO_BG)
    safe_call(self.toast_text, "SetColorAndOpacity", { SpecifiedColor = (level == "warn") and TOAST_WARN_FG or CREAM_FG })
    safe_call(self.toast_text, "SetText", make_ftext(msg))
    self:set_widget_opacity(self.toast_border, "toast", 1.0, true)
    safe_call(self.toast_border, "SetVisibility", 3) -- HitTestInvisible
    self.toast_until = os.clock() + (duration or TOAST_DURATION_S) -- new toast replaces the old one (no stacking)
    return true
end

-- ============================================================================
-- T4: Darling First-Person Subtitle
-- ============================================================================

--- Show a Darling line bottom-left (typewriter in tick_game_thread). opts.source = "ai" | "human",
--- opts.target = chat target (a faint "→ 女神" mark is appended only for human lines not aimed at "all").
function ui_immersion:show_player_line(text, opts)
    opts = opts or {}
    if type(text) ~= "string" then
        return false, "Dialogue text must be a string"
    end
    local clean = trim(text)
    if clean == "" then
        return false, "Dialogue text is empty"
    end

    local width_px = math.min(380, tonumber(self:ui_cfg("player_line_max_width_px", 760)) or 760)
    -- ~2 lines of text at PLAYER_LINE_FONT_SIZE; minus room for 「」 and the ellipsis
    local max_units = math.max(8, (width_px / PLAYER_LINE_FONT_SIZE) * 2 - 2)
    local body = utf8_truncate_units(clean, max_units, "…")
    local full = "「" .. body .. "」"

    local mark = nil
    if opts.source == "human" and opts.target ~= nil and opts.target ~= "all" then
        mark = "→ " .. (CHAT_TARGET_CN[opts.target] or tostring(opts.target))
    end

    local nchars = utf8_len(clean)
    self.player_line = {
        full = full,
        mark = mark,
        total = utf8_len(full),
        shown = -1,
        started = os.clock(),
        typed_done_at = nil,
        hold = clamp(1.8 + 0.12 * nchars, 2.5, 7.0),
        visible = false,
        source = opts.source or "ai",
    }
    self:log(string.format("Darling line (%s): %s", tostring(opts.source or "ai"), clean))

    if self:ensure_overlay_mounted() and is_valid(self.player_line_border) and is_valid(self.player_line_text) then
        -- Replace any previous line immediately and restart the typewriter
        safe_call(self.player_line_text, "SetText", make_ftext(""))
        if is_valid(self.player_line_mark) then
            safe_call(self.player_line_mark, "SetVisibility", 1)
        end
        self:set_widget_opacity(self.player_line_border, "player_line", 1.0, true)
        if not self.chat_open then
            safe_call(self.player_line_border, "SetVisibility", 3) -- HitTestInvisible
            self.player_line.visible = true
        end
        return true, "Dialogue displayed in Darling subtitle"
    end
    return false, "Overlay not mounted yet"
end

-- ============================================================================
-- Dynamic AI Dialogue Injection (UBCS_DialogueSubsystem + Fallback HUD)
-- ============================================================================

function ui_immersion:show_fallback_subtitle(seat, text)
    if not self:ensure_overlay_mounted() then
        return false
    end
    if not is_valid(self.fallback_border) or not is_valid(self.fallback_text) then
        return false
    end

    local display = text
    -- Speaker prefix is opt-in only (cfg.ui.show_speaker_prefix_on_fallback, default false since the redesign)
    if self.cfg.ui and self.cfg.ui.show_speaker_prefix_on_fallback == true then
        local speaker = (seat == "goddess") and "Femme Soule" or "Darling"
        display = string.format("[%s] %s", speaker, text)
    end
    safe_call(self.fallback_text, "SetColorAndOpacity", {
        SpecifiedColor = (seat == "player") and PLAYER_LINE_FG or WARM_FALLBACK_FG,
    })
    safe_call(self.fallback_text, "SetText", make_ftext(display))
    safe_call(self.fallback_border, "SetVisibility", 3) -- HitTestInvisible: never block tabletop clicks
    self.fallback_hide_at = os.clock() + ((self.cfg.ui and self.cfg.ui.fallback_dialogue_duration_s) or 6.0)
    return true
end

--- Route an AI line by seat. Signature and (ok, msg) returns are relied on by action_executor (MCP ack).
---   seat "player"  -> Darling subtitle ONLY (never the native goddess box, never play_voice)
---   seat "goddess" -> native WB_MainGame_DialogueText_C; queued (T2) while native script/WaitNext is busy
---   other          -> logged, treated as goddess (backward compatible)
function ui_immersion:show_dialogue(seat, text, emotion, voice_asset_path, voice_id, opts)
    opts = opts or {}
    if type(text) ~= "string" then
        return false, "Dialogue text must be a string"
    end
    local clean = trim(text)
    if clean == "" then
        return false, "Dialogue text is empty"
    end

    -- T1: Darling (player seat) lines never touch the goddess' native box or voice
    if seat == "player" then
        local ok_pl = self:show_player_line(clean, { source = "ai" })
        if ok_pl then
            return true, "Dialogue displayed in Darling subtitle"
        end
        return true, "Darling line logged (overlay not mounted yet)"
    end
    if seat ~= "goddess" then
        self:log("show_dialogue: unknown seat '" .. tostring(seat) .. "', treating as goddess")
        seat = "goddess"
    end

    local dlg_sub = self:get_cached_dlg_sub()
    local main_sub = (not is_valid(dlg_sub)) and self:get_cached_main_sub() or nil
    local target_sub = is_valid(dlg_sub) and dlg_sub or (is_valid(main_sub) and main_sub or nil)

    -- No native dialogue subsystem (Title / lobby): the ONLY remaining fallback-subtitle use (warm, no prefix)
    if not is_valid(target_sub) then
        if (not opts.suppress_voice) and (voice_asset_path or voice_id) then
            self:play_voice(voice_asset_path, voice_id)
        end
        if self:show_fallback_subtitle("goddess", clean) then
            return true, "Dialogue displayed via fallback HUD banner (no native dialogue subsystem)"
        end
        self:log(string.format("Dialogue logged (no active viewport yet) [%s]: %s", tostring(seat), clean))
        return true, "Dialogue queued (no active viewport)"
    end

    local script_busy = self:is_native_script_running()
    local native_speaking = self:is_native_voice_playing()
    local interactive_tabletop = self:is_tabletop_interactive_phase()
    local waiting = false
    if is_valid(dlg_sub) then
        local ok_w, w = safe_call(dlg_sub, "IsWaitingForNext")
        waiting = (ok_w and w == true)
    end

    -- T2: native ChobiScript / cutscene WaitNext / voiced transition (prefer_subtitle) -> queue instead of a
    -- second on-screen goddess text source. On interactive tabletop turns (player_turn / PlayDrinkToBoard / etc.),
    -- ignore lingering ambient script/WaitNext flags when no native voice is playing so live chat replies NEVER drop!
    local busy_for_queue = self:is_directive_movie_active() or self._dir_panel.open or native_speaking or ((not interactive_tabletop) and (script_busy or waiting))
    if (not opts._dequeued) and (opts.prefer_subtitle or busy_for_queue) then
        local phase_tag = (self.executor and tostring(self.executor.phase or "nil")) or "no_ex"
        local reason_tag = string.format(
            "prefer=%s,voice=%s,script=%s,wait=%s,phase=%s",
            tostring(opts.prefer_subtitle == true),
            tostring(native_speaking),
            tostring(script_busy),
            tostring(waiting),
            phase_tag
        )
        self:enqueue_goddess_line(clean, emotion, voice_asset_path, voice_id, opts, reason_tag)
        return true, "Goddess dialogue queued until native dialogue/cutscene is free"
    end

    -- Trigger official Femme Soule voice playback ONLY during silent decision/idle windows
    -- (never collide with active native CurrentDialogueVoice or non-interactive cutscene ChobiScripts!)
    local block_voice = native_speaking or ((not interactive_tabletop) and script_busy)
    if (not opts.suppress_voice) and (not block_voice) and (voice_asset_path or voice_id) then
        self:play_voice(voice_asset_path, voice_id)
    end

    if is_valid(target_sub) then
        local fade_s = (self.cfg.ui and self.cfg.ui.dialogue_fade_in_s) or 0.2
        safe_call(target_sub, "SetDialogueVisible", true, fade_s)

        -- Use live-verified ChangeCurrentDialogueText(FText) directly.
        -- Avoid passing Lua tables containing FText to ChangeCurrentDialogueForRequest
        -- (RE-UE4SS v4.0.0 UE 5.8 struct marshaling of nested FText can AV).
        local ok_simple = safe_call(target_sub, "ChangeCurrentDialogueText", make_ftext(clean))
        if ok_simple then
            self:log(string.format("Injected dialogue (%s/%s): %s", tostring(seat), tostring(emotion or "normal"), clean))
            return true, "Dialogue displayed in native dialogue widget"
        end
    end

    -- Clean fallback when the native ChangeCurrentDialogueText call failed (warm, no prefix)
    if self:show_fallback_subtitle("goddess", clean) then
        return true, "Dialogue displayed via fallback HUD banner"
    end

    self:log(string.format("Dialogue logged (no active viewport yet) [%s]: %s", tostring(seat), clean))
    return true, "Dialogue queued (no active viewport)"
end

-- ============================================================================
-- v2.0 Directive UI (docs/directive_system_design.md §8, contract §6/§7 — P4)
--   原生手牌中的催眠卡 · 弃牌 · 判定演出 · 催眠选项 + 点杯模式 ·
--   「用催眠卡发送」 · 敢留印记 · 「她已抢先拿走」印记 · 非阻塞吧台交易条 ·
--   加浓结算补差 · 事件 toast.
-- READ-ONLY on directives state: everything mutating goes through the executor human entry points
-- (executor:human_* — each guarded by type(...) == "function"; missing → silent degrade).
-- All UMG work is pcall/safe_call guarded; a failure only logs. The layer is its own UUserWidget
-- (ZOrder cfg.ui.directive_z_order, default 996: above the overlay 995, below the settings pages 997).
-- Clicks use the same robust path as the modal pages: explicit canvas-unit rects vs
-- GetMousePositionOnViewport + the player controller mouse edge (never UButton IsPressed alone).
-- Deal UI copy NEVER contains the word 催眠 (design §0 / §4.1): every deal string goes through deal_safe().
-- P4 review of the前任 draft (all fixed in place below):
--   1) Deal input and the hypnosis choice, targeting and presentation are exclusive.
--   2) submit_deal_compose also length-caps the optional dare taunt text (contract §6.4 / §7.2 validation parity);
--   3) poll_directive_input keeps the PC LMB edge state fresh while no clickables exist (no stale first click);
--   4) tick_directives_ui hides the whole layer outside a match (in_match_ui), so the Title screen stays clean.
-- ============================================================================

local json_ok, json_lib = pcall(require, "json")
local JSON_NULL = (json_ok and type(json_lib) == "table") and json_lib.null or nil

--- json.null / nil -> nil
local function nn(v)
    if v == nil or (JSON_NULL ~= nil and v == JSON_NULL) then
        return nil
    end
    return v
end

local function tbl(v)
    v = nn(v)
    return type(v) == "table" and v or nil
end

local function num(v)
    v = nn(v)
    if type(v) == "string" then
        v = v:gsub("^%s*%+", "")
    end
    return tonumber(v)
end

local function pct_text(chance)
    local c = num(chance)
    if c == nil then
        return nil
    end
    if c <= 1.0 then
        c = c * 100.0
    end
    return string.format("%d%%", math.floor(c + 0.5))
end

local DIR_POSITIONS = { "left", "center", "right" }
local DIR_POS_CN = { left = "左边", center = "中间", right = "右边" }
local DIR_GLASS_GETTERS = dare_glow.glass_getters
local DIR_GLASS_FALLBACK_X = { left = 0.39, center = 0.50, right = 0.61 }
local DIR_GLASS_FALLBACK_Y = 0.46
local DIR_EFFECTS = { "goddess_first", "force_glass", "kiss_sync", "no_drink_taunt" }
local DIR_EFFECT_NAMES = {
    goddess_first = "这回合你先选！",
    force_glass = "选这个！",
    kiss_sync = "吻我！",
    no_drink_taunt = "你别喝了！",
    dialogue_only = "台词催眠",
}
local DIR_EFFECT_DESC = {
    goddess_first = "梵先亮出她选的那杯，你再从剩下的两杯里选。",
    force_glass = "先指定梵喝哪杯，再选自己的。",
    kiss_sync = "同步醉酒度，直接结算这桌。每局一次。\n本局再用「呕吐之吻」，全额转移、平分各占一半。",
}
local DIR_TEXT_MAX = 40
local deal_ui = create_deal_ui({
    num = num, tbl = tbl, nn = nn, trim = trim, utf8_len = utf8_len,
    truncate = utf8_truncate_units, clamp = clamp, text_max = DIR_TEXT_MAX,
})
local deal_safe = deal_ui.sanitize
ui_immersion._deal_safe = deal_safe
ui_immersion.dir_min_price = deal_ui.dir_min_price
ui_immersion.directives_clock = deal_ui.directives_clock
ui_immersion.compute_deal_entry_state = deal_ui.compute_deal_entry_state
ui_immersion.deal_compose_text = deal_ui.deal_compose_text
ui_immersion.dir_default_price = deal_ui.dir_default_price
ui_immersion.open_deal_bar = deal_ui.open_deal_bar
ui_immersion.greet_deal = deal_ui.greet_deal
ui_immersion.is_deal_composing = deal_ui.is_deal_composing
ui_immersion.toggle_deal_kind = deal_ui.toggle_deal_kind
ui_immersion.set_deal_kind = deal_ui.set_deal_kind
ui_immersion.set_deal_price = deal_ui.set_deal_price
ui_immersion.adjust_deal_price = deal_ui.adjust_deal_price
ui_immersion.parse_deal_input = deal_ui.parse_deal_input
ui_immersion.submit_deal_compose = deal_ui.submit_deal_compose
ui_immersion.respond_deal_counter = deal_ui.respond_deal_counter
ui_immersion.compute_deal_strip = deal_ui.compute_deal_strip

local DIR_ROLL_SPIN_S = 1.2
local DIR_ROLL_HOLD_S = 0.8
local DIR_DARE_TEXT = "这杯我敢留"
local DIR_FIRST_WAIT_LABEL = "梵正在先挑……"
local DIR_FIRST_STAMP_TEXT = "她已抢先拿走"
local DIR_FORCE_MARK_TEXT = "她必须喝这杯"
local DIR_DEAL_ACCEPTED_TEXT = "交易成立 · 钱我收了"
local DIR_DEAL_PILL_CN = { dialogue = "交易 · 台词", dare = "交易 · 推杯", no_peek = "交易 · 闭眼" }
local DIR_TEXTURES = {
    choice = "assets/hypnosis-choice.png",
    stamp = "assets/goddess_first_stamp.png",
}
local DIR_COLORS = {
    clear = { R = 0.0, G = 0.0, B = 0.0, A = 0.0 },
    card_fg = { R = 0.99, G = 0.90, B = 0.95, A = 1.0 },
    tip_bg = { R = 0.04, G = 0.02, B = 0.05, A = 0.90 },
    pink = { R = 0.93, G = 0.0, B = 0.35, A = 0.94 },
    crimson = { R = 0.66, G = 0.02, B = 0.11, A = 0.92 },
    ink = { R = 0.03, G = 0.02, B = 0.04, A = 0.90 },
    btn = { R = 0.32, G = 0.03, B = 0.21, A = 0.96 },
    btn_hover = { R = 0.93, G = 0.0, B = 0.35, A = 1.0 },
    btn_off = { R = 0.10, G = 0.09, B = 0.11, A = 0.90 },
    text = { R = 1.0, G = 0.97, B = 0.98, A = 1.0 },
    text_off = { R = 0.55, G = 0.52, B = 0.56, A = 1.0 },
    black = { R = 0, G = 0, B = 0, A = 1 },
    success = { R = 1.0, G = 0.55, B = 0.82, A = 1.0 },
    failure = { R = 0.74, G = 0.72, B = 0.78, A = 1.0 },
    floor_fg = { R = 1.0, G = 0.86, B = 0.70, A = 1.0 },
    title = { R = 1.0, G = 0.62, B = 0.84, A = 1.0 },
}

--- Mod root (…/Mods/TipsyGoddessMCP) from this file's own path: Scripts/ui_immersion.lua -> parent of Scripts.
local function detect_mod_root()
    local ok, info = pcall(debug.getinfo, 1, "S")
    local src = (ok and type(info) == "table") and info.source or nil
    if type(src) == "string" and src:sub(1, 1) == "@" then
        local path = src:sub(2):gsub("\\", "/")
        local dir = path:match("^(.*)/[^/]+$")
        local root = dir and dir:match("^(.*)/[^/]+$") or nil
        if root and root ~= "" then
            return root
        end
    end
    return "ue4ss/Mods/TipsyGoddessMCP"
end
local DIR_MOD_ROOT = detect_mod_root()

local function place_fullscreen(canvas, widget)
    local ok_s, slot = safe_call(canvas, "AddChildToCanvas", widget)
    if ok_s and is_valid(slot) then
        pcall(function()
            slot:SetAnchors({ Minimum = { X = 0.0, Y = 0.0 }, Maximum = { X = 1.0, Y = 1.0 } })
            slot:SetOffsets({ Left = 0.0, Top = 0.0, Right = 0.0, Bottom = 0.0 })
        end)
    end
    return slot
end

local function dl_text(dl, text, size, color, layout)
    local t = new_text(dl.outer, text or "", size, color, true)
    if not is_valid(t) then
        return nil
    end
    safe_call(t, "SetJustification", 1) -- Center
    local slot = place_on_canvas(dl.canvas, t, layout)
    safe_call(t, "SetVisibility", 1)
    return { w = t, txt = t, slot = slot, layout = layout, text = text or "" }
end

--- Border + centred TextBlock (a clickable rect when layout.size is set).
local function dl_box(dl, id, label, font, bg, fg, layout, padding)
    local b = construct_umg_object("/Script/UMG.Border", dl.outer)
    if not is_valid(b) then
        return nil
    end
    local t = new_text(dl.outer, label or "", font, fg, true)
    local pad = padding or 14.0
    pcall(function()
        b:SetBrushColor(bg)
        b:SetPadding({ Left = pad, Top = 6.0, Right = pad, Bottom = 6.0 })
        b:SetHorizontalAlignment(2) -- HAlign_Center
        b:SetVerticalAlignment(2)   -- VAlign_Center
        if is_valid(t) then
            b:SetContent(t)
        end
    end)
    if is_valid(t) then
        safe_call(t, "SetJustification", 1)
    end
    local slot = place_on_canvas(dl.canvas, b, layout)
    safe_call(b, "SetVisibility", 1)
    return { id = id, w = b, bar = b, label = t, slot = slot, layout = layout, bg = bg, fg = fg, text = label or "" }
end

-- ----------------------------------------------------------------------------
-- State / config helpers
-- ----------------------------------------------------------------------------

function ui_immersion:init_directive_ui_state()
    self._dl = nil
    self._dl_mount_at = -10.0
    self._dir_view = nil
    self._dir_view_at = -10.0
    self._dare_glow = dare_glow.new(function() return self:get_cached_main_sub() end,
        function(step, event, op, result)
            local ex = self.executor
            if ex and ex.trace_glass then return ex:trace_glass(step, event, op, result) end
        end)
    self.heart_skin = true
    if self.ipc and self.ipc.ipc_dir then
        self.skin_path = self.ipc.ipc_dir .. "/hypnosis_skin.txt"
        local file = io.open(self.skin_path, "r")
        if file then
            self.heart_skin = file:read("l") ~= "original"
            file:close()
        end
    end
    self._dir_tex = {}
    self._dir_tex_failed = {}
    self._dir_roll = nil
    self._dir_panel = { open = false, dismissed = false, deferred = nil, entries = {} }
    self._dir_point = nil
    self._kiss_done = nil
    self._deal = { stage = nil, kind = "dialogue", price = nil }
    self._dir_cast_note = nil
    self._dir_glass_pos = nil
    self._dir_glass_at = -10.0
    self._dir_pc_prev = false
    self._dir_hover = nil
    self._dir_last_fire = -10.0
    self._dir_last_enter = -10.0
    self._dir_chat_submitted = false
    self._dir_slot_state = { visible = false }
    self._dir_overlays = nil
    self._dir_strip = { visible = false }
    self._dir_deal_entry = { visible = false }
    self._deal_entry_anim = { shown = false, kind = nil, appeared_at = -10.0 }
    -- Independent HandCheck binding (UBCS_StatusCheckSubsystem / UBCS_HandCheckWidget) + read-only fallback
    self._cached_status_sub = nil
    self._last_status_sub_scan = -10.0
    self._hand_check = nil
    self._ro_hand_check_open = false
    self._hc_btn_override = nil
    self._hc_btn_scan_at = -10.0
end

function ui_immersion:dir_cfg()
    local d = self.cfg and self.cfg.directives
    return type(d) == "table" and d or {}
end

--- "H" / "B" from config.directives.hotkeys (false disables; nil -> default).
function ui_immersion:dir_hotkey_name(which)
    local hk = self:dir_cfg().hotkeys
    local v = (type(hk) == "table") and hk[which] or nil
    if v == false then
        return nil
    end
    if type(v) ~= "string" or v == "" then
        v = (which == "deal") and "B" or "H"
    end
    return v
end

--- ④ button copy (design §8, spelled out on the button itself).
function ui_immersion:dir_no_drink_taunt_text()
    local coins = 200
    local hyp = self:dir_cfg().hypnosis
    local nd = (type(hyp) == "table") and hyp.no_drink_taunt or nil
    if type(nd) == "table" and num(nd.reward_coins_if_player_survives) then
        coins = math.floor(num(nd.reward_coins_if_player_survives))
    end
    return string.format("阻止一个酒鬼喝酒？这桌你独饮，没爆吐拿 %d 金币。她的梵诡槽立刻填满，暴走到下桌结束，下桌首次换酒也得付钱。", coins)
end

function ui_immersion:invalidate_directive_view()
    self._dir_view_at = -10.0
end

--- executor:get_directives_view() (contract §7), cached 0.1 s. Falls back to the read-only
--- directives:snapshot_for_state() when P3's view method is not there yet.
function ui_immersion:get_directives_view(force, now)
    if not self.in_match_ui or self.ipc:get_goddess_mode() == "off" then
        return nil
    end
    now = now or os.clock()
    if not force and (now - (self._dir_view_at or -10.0)) < 0.1 then
        return self._dir_view
    end
    self._dir_view_at = now
    local ex = self.executor
    local view = nil
    if type(ex) == "table" then
        if type(ex.get_directives_view) == "function" then
            local ok, v = pcall(ex.get_directives_view, ex)
            if ok and type(v) == "table" then
                view = v
            elseif not ok then
                self:log_throttled("dir_view_err", "get_directives_view error: " .. tostring(v), 10.0)
            end
        elseif type(ex.directives) == "table" and type(ex.directives.snapshot_for_state) == "function" then
            local ok, v = pcall(ex.directives.snapshot_for_state, ex.directives)
            if ok and type(v) == "table" then
                view = v
            end
        end
    end
    if view and (view.mode == "native" or view.goddess_is_mcp == false) then
        view = nil
    end
    self._dir_view = view
    return view
end

--- Executor human entry point (contract §7). Missing executor/method → { ok=false, error_code="UI_NOT_READY" }.
function ui_immersion:call_executor(method, ...)
    local ex = self.executor
    if type(ex) ~= "table" or type(ex[method]) ~= "function" then
        self:log_throttled("dir_no_" .. tostring(method), "executor:" .. tostring(method) .. " not available (degraded)", 10.0)
        return { ok = false, error_code = "UI_NOT_READY", message = nil }
    end
    local ok, res = pcall(ex[method], ex, ...)
    self:invalidate_directive_view()
    if not ok then
        self:log("executor:" .. tostring(method) .. " error: " .. tostring(res))
        return { ok = false, error_code = "UI_ERROR", message = "出了点问题，稍后再试" }
    end
    if type(res) ~= "table" then
        return { ok = (res == true) }
    end
    return res
end

local function hyp_of(view)
    return view and tbl(view.hypnosis) or nil
end

function ui_immersion:hypnosis_card_held(view)
    if type(view) ~= "table" or view.enabled == false then
        return false
    end
    local hyp = hyp_of(view)
    if hyp == nil or hyp.enabled == false then
        return false
    end
    local hand = tbl(hyp.mod_hand)
    return (num(hyp.mod_hand_count) or 0) > 0 or (hand ~= nil and #hand > 0)
end

-- ----------------------------------------------------------------------------
-- Pure state computations (offline-testable; no UE calls)
-- ----------------------------------------------------------------------------

--- Card preview and availability in the native hand.
function ui_immersion:compute_hypnosis_slot_state(view)
    local hyp = hyp_of(view)
    local pending = hyp ~= nil and hyp.pending_effect_choice == true
    if not (self:hypnosis_card_held(view) or (pending and view.enabled ~= false)) then
        return { visible = false }
    end
    local hand = tbl(hyp.mod_hand)
    local card = hand and tbl(hand[1]) or nil
    local chance = card and num(card.success_chance) or nil
    if chance == nil then
        chance = num(hyp.current_chance)
    end
    local chance_text = pct_text(chance) or "?"
    local key = self:dir_hotkey_name("hypnosis")
    local key_hint = key and ("点击或按 " .. key .. " 打出") or "点击打出"
    if pending then
        return {
            visible = true, playable = true, pending_choice = true, chance_text = chance_text,
            tooltip = "催眠成功 · 选择此牌继续挑选效果",
        }
    end
    if not card then return { visible = false } end
    local playable = view.hypnosis_hand_phase == true and card.playable == true
    local reason = nn(card.unplayable_reason)
    if not playable and (reason == nil or reason == "") then
        reason = view.hypnosis_hand_phase == true and "现在不能打出" or "只能在出牌阶段使用"
    end
    local heading = card.name
    local main = "让梵盯着牌上的漩涡看，她有" .. chance_text .. "的概率乖乖听你一次。交谈时也可使用。"
        .. "\n※催眠失败时，获得1张“烂醉 Lv. 1”。"
    local cost = string.format("醉酒度要求 %d", card.min_alcohol)
    if (view.hypnosis_tax or 0) > 0 then
        cost = cost .. string.format("　诡计税 %d 币", view.hypnosis_tax)
    end
    local hint = playable and key_hint or reason:gsub("（需要 %d+）", "")
    local footer = cost .. "　·　每桌限一次"
    if hyp.kiss_sync_used then footer = footer .. "　·　「吻我」本局已用" end
    footer = footer .. "　·　" .. hint
    return {
        visible = true, playable = playable, pending_choice = false, reason = (not playable) and reason or nil,
        min_alcohol = card.min_alcohol, chance_text = chance_text, heading = heading, main = main, footer = footer,
        tooltip = heading .. "\n" .. main .. "\n" .. footer,
    }
end

--- Choice entries: { effect, name, desc, enabled, reason }
function ui_immersion:compute_effect_panel_entries(view)
    if view == nil then return {} end
    local hyp = hyp_of(view) or {}
    local avail = tbl(hyp.available_effects)
    local set = nil
    if avail ~= nil then
        set = {}
        for _, e in ipairs(avail) do
            set[tostring(e)] = true
        end
    end
    local kiss_used = hyp.kiss_sync_used == true
    local out = {}
    for _, eff in ipairs(DIR_EFFECTS) do
        local enabled = (set == nil) or set[eff] == true
        local reason = nil
        if eff == "kiss_sync" and kiss_used then
            enabled = false
            reason = "本局已用过"
        end
        if not enabled and reason == nil then
            reason = "与本桌已打出的酒诡卡互斥"
        end
        local desc = (eff == "no_drink_taunt") and self:dir_no_drink_taunt_text() or DIR_EFFECT_DESC[eff]
        if eff == "kiss_sync" and view.mode == "hell" then
            desc = desc .. "\n她还会多一次主动推杯的机会。"
        elseif eff == "force_glass" then
            desc = desc .. (view.mode == "hell" and " · 增醉最多为上限的 30%" or " · 增醉不封顶")
        end
        out[#out + 1] = {
            effect = eff, name = DIR_EFFECT_NAMES[eff], desc = desc, enabled = enabled, reason = reason,
        }
    end
    return out
end

function ui_immersion:directive_glass_infos(view)
    local infos = {}
    local seen = {}
    local function add(g)
        if type(g) == "string" then
            if DIR_POS_CN[g] and not seen[g] then
                seen[g] = true
                infos[#infos + 1] = { position = g }
            end
        elseif type(g) == "table" then
            local pos = nn(g.position)
            if type(pos) == "string" and DIR_POS_CN[pos] then
                local abv = num(g.abv_default) or num(g.base_abv) or num(g.abv)
                if seen[pos] then
                    for _, it in ipairs(infos) do
                        if it.position == pos then
                            it.consumed = it.consumed or g.consumed == true
                            it.abv = it.abv or abv
                        end
                    end
                else
                    seen[pos] = true
                    infos[#infos + 1] = { position = pos, consumed = g.consumed == true, abv = abv }
                end
            end
        end
    end
    if type(view) == "table" then
        for _, key in ipairs({ "glasses", "glass_positions" }) do
            local list = tbl(view[key])
            if list ~= nil then
                for _, g in ipairs(list) do
                    add(nn(g))
                end
            end
        end
        local t = tbl(view.table)
        if t ~= nil and tbl(t.glasses) ~= nil then
            for _, g in ipairs(t.glasses) do
                add(nn(g))
            end
        end
    end
    if #infos == 0 then
        for _, p in ipairs(DIR_POSITIONS) do
            infos[#infos + 1] = { position = p }
        end
    end
    return infos
end

function ui_immersion:compute_glass_overlays(view)
    local out = {}
    if type(view) ~= "table" then
        return out
    end
    local dare = tbl(view.dare)
    local dpos = dare and nn(dare.active_position) or nil
    if dare and dare.status == "active" and DIR_POS_CN[dpos]
        and (view.phase == "goddess_shuffle_window" or view.phase == "player_turn"
            or view.phase == "player_select_glass") then
        out.dare = { position = dpos, text = DIR_DARE_TEXT }
    end
    local hyp = hyp_of(view)
    local ae = hyp and tbl(hyp.active_effect) or nil
    if ae ~= nil then
        if ae.effect == "goddess_first" then
            local gpos = nn(ae.goddess_position)
            if type(gpos) == "string" and DIR_POS_CN[gpos] then
                out.stamp = gpos
            elseif ae.stage == "awaiting_goddess" then
                out.first_wait = true
            end
        elseif ae.effect == "force_glass" then
            local fpos = nn(ae.position)
            if type(fpos) == "string" and DIR_POS_CN[fpos] then
                out.force = { position = fpos, text = DIR_FORCE_MARK_TEXT }
            end
        end
    end
    return out
end

--- Event → (toast text, level). Deal events never mention 催眠. `actor` tells a deal the Player
--- closed himself (Esc on the counter strip) from one the Goddess turned down.
function ui_immersion:directive_event_toast(etype, data, actor)
    local d = tbl(data) or {}
    local pos_cn = DIR_POS_CN[tostring(nn(d.position) or "")]
    if etype == "hypnosis_cast" then
        if d.success == true then
            return nil
        end
        local n = math.max(1, math.floor(num(d.grant_count) or 1))
        return string.format("催眠失败 · 收下 %d 张烂醉", n), "warn"
    elseif etype == "hypnosis_effect_chosen" then
        local name = DIR_EFFECT_NAMES[tostring(d.effect)] or tostring(d.effect or "")
        if pos_cn then
            return "催眠生效 · " .. name .. " · " .. pos_cn .. "那杯", "info"
        end
        return "催眠生效 · " .. name, "info"
    elseif etype == "hypnosis_chance_reset" then
        local p = pct_text(d.chance)
        return p and ("她的醉意变了 · 催眠成功率回到 " .. p) or "她的醉意变了 · 催眠成功率重置", "info"
    elseif etype == "kiss_sync_applied" then
        return "醉意已同步 · 本局再用呕吐之吻，50% 全额转移，50% 平分", "info"
    elseif etype == "pukey_kiss_adjusted" then
        if d.outcome == "split" then
            return string.format("有难同当 · 你这杯由你承担 %d，梵承担 %d", d.player_gain, d.goddess_gain), "warn"
        end
        return string.format("一吻奏效 · 这杯的 %d 点醉意全归梵了", d.goddess_gain), "info"
    elseif etype == "goddess_first_locked" then
        return "她先拿走了" .. (pos_cn or "一只") .. "杯子", "info"
    elseif etype == "force_glass_capped" then
        return "地狱 · 指定杯的增醉已达 30% 上限", "warn"
    elseif etype == "no_drink_taunt_reward" then
        return string.format("你的勇气连地狱的恶魔都为之震撼，\n赞助你 %d 金币选个体面的死法。", d.coins), "info"
    elseif etype == "goddess_rage" then
        return "她被激怒了 · 下一桌狂暴", "warn"
    elseif etype == "dare_pushed" then
        return "她把" .. (pos_cn or "一只") .. "杯子推到你面前", "info"
    elseif etype == "dare_resolved" then
        local refund = math.floor(num(d.refund) or 0)
        local tail = (refund > 0) and string.format(" · 退还 %d 币", refund) or ""
        if d.outcome == "kept" then
            return "你接下了她推的那杯", "info"
        elseif d.outcome == "forced" then
            return "反锁成功 · 她必须喝自己推的那杯", "info"
        elseif d.outcome == "cancelled_by_card" then
            if d.spoiled then return "「真扫兴。」  梵诡进度 +1", "warn" end
            return deal_safe("你先出了牌 · 敢留作废" .. tail), "info"
        end
        return deal_safe("敢留作废" .. tail), "info"
    elseif etype == "deal_countered" then
        return deal_safe(string.format("她还价 · 要 %d 币", math.floor(num(d.counter_price) or 0))), "info"
    elseif etype == "deal_accepted" then
        if d.kind == "no_peek" then return "这回合，我可就闭上眼了哦。", "info" end
        return DIR_DEAL_ACCEPTED_TEXT, "info"
    elseif etype == "deal_rejected" then
        if actor == "player" then
            return "算了吧 · 这单不成交，没扣钱", "info"
        end
        return "她拒绝了这笔交易 · 没扣钱", "info"
    elseif etype == "deal_expired" then
        return "她没理你 · 交易作废，没扣钱", "info"
    elseif etype == "deal_cancelled" then
        return "交易撤销 · 没扣钱", "info"
    elseif etype == "rule_reroll_refunded" then
        return string.format("重复提案 · 退还 %d 硬币", math.floor(num(d.refund) or 0)), "info"
    end
    return nil
end

-- ----------------------------------------------------------------------------
-- Textures (§10 art; §11 #5: ImportFileAsTexture2D, strong refs, text fallback)
-- ----------------------------------------------------------------------------

function ui_immersion:resolve_mod_asset_path(rel)
    rel = tostring(rel or ""):gsub("\\", "/")
    if rel:match("^%a:/") or rel:sub(1, 1) == "/" then
        return rel
    end
    local root = self:ui_cfg("mod_root", nil)
    if type(root) ~= "string" or root == "" then
        root = DIR_MOD_ROOT
    end
    return (root:gsub("\\", "/"):gsub("/+$", "")) .. "/" .. rel:gsub("^%./", "")
end

--- Load (once) a PNG as UTexture2D. Keeps a strong Lua ref (the Image brush UPROPERTY keeps it alive in UE);
--- a failure is remembered for 30 s and the caller falls back to plain colour/text.
function ui_immersion:load_directive_texture(key, rel)
    if self:ui_cfg("directive_textures_enabled", true) == false then
        return nil
    end
    local tex = self._dir_tex[key]
    if is_valid(tex) then
        return tex
    end
    self._dir_tex[key] = nil
    local failed_at = self._dir_tex_failed[key]
    if failed_at ~= nil and (os.clock() - failed_at) < 30.0 then
        return nil
    end
    local path = self:resolve_mod_asset_path(rel)
    local loaded = nil
    local krl = safe_static_find("/Script/Engine.Default__KismetRenderingLibrary")
    if is_valid(krl) then
        local ok, t = safe_call(krl, "ImportFileAsTexture2D", self:get_cached_pc(), path)
        if ok and is_valid(t) then
            loaded = t
        end
    end
    if loaded == nil then
        self._dir_tex_failed[key] = os.clock()
        self:log_throttled("dir_tex_" .. tostring(key),
            "Directive texture '" .. tostring(key) .. "' unavailable (" .. path .. ") -> text/colour fallback", 30.0)
        return nil
    end
    self._dir_tex[key] = loaded
    self:log("Loaded directive texture '" .. tostring(key) .. "' from " .. path)
    return loaded
end

function ui_immersion:dl_make_image(dl, key, rel, layout, fullscreen)
    local tex = self:load_directive_texture(key, rel)
    if tex == nil then
        return nil
    end
    local img = construct_umg_object("/Script/UMG.Image", dl.outer)
    if not is_valid(img) then
        return nil
    end
    local ok_b = safe_call(img, "SetBrushFromTexture", tex, false)
    if not ok_b then
        return nil
    end
    local slot
    if fullscreen then
        slot = place_fullscreen(dl.canvas, img)
    else
        slot = place_on_canvas(dl.canvas, img, layout)
    end
    safe_call(img, "SetVisibility", 1)
    return { w = img, img = img, slot = slot, layout = layout, tex = tex }
end

-- ----------------------------------------------------------------------------
-- Widget setters (per-entry render caches; the layer is rebuilt after level travel)
-- ----------------------------------------------------------------------------

function ui_immersion:dl_vis(entry, vis)
    if entry == nil then
        return
    end
    entry.vis = vis
    local widget = entry.hit or entry.w
    if not is_valid(widget) then
        entry._vis = nil
        return
    end
    if entry._vis == vis then
        return
    end
    entry._vis = vis
    safe_call(widget, "SetVisibility", vis)
end

function ui_immersion:dl_set_text(entry, text)
    if entry == nil then
        return
    end
    text = tostring(text or "")
    entry.text = text
    if entry._text == text then
        return
    end
    entry._text = text
    local w = entry.label or entry.txt
    if is_valid(w) then
        safe_call(w, "SetText", make_ftext(text))
    end
end

function ui_immersion:dl_set_bg(entry, color)
    if entry == nil or color == nil or entry._bg == color or not is_valid(entry.bar) then
        return
    end
    entry._bg = color
    safe_call(entry.bar, "SetBrushColor", color)
end

function ui_immersion:dl_set_fg(entry, color)
    local w = entry and (entry.label or entry.txt)
    if entry == nil or color == nil or entry._fg == color or not is_valid(w) then
        return
    end
    entry._fg = color
    safe_call(w, "SetColorAndOpacity", { SpecifiedColor = color })
end

function ui_immersion:dl_set_opacity(entry, op)
    if entry == nil or not is_valid(entry.w) then
        return
    end
    if entry._op ~= nil and math.abs(entry._op - op) < 0.01 and op > 0.0 and op < 1.0 then
        return
    end
    if entry._op == op then
        return
    end
    entry._op = op
    safe_call(entry.w, "SetRenderOpacity", op)
end

--- Move an absolute-positioned (anchor 0,0) entry to canvas (x, y).
function ui_immersion:dl_set_pos(entry, x, y)
    if entry == nil or entry.layout == nil then
        return
    end
    local p = entry.layout.pos
    if p ~= nil and math.abs((p.X or 0) - x) < 0.5 and math.abs((p.Y or 0) - y) < 0.5 and entry._placed then
        return
    end
    entry.layout.pos = { X = x, Y = y }
    entry._placed = true
    if is_valid(entry.slot) then
        safe_call(entry.slot, "SetPosition", { X = x, Y = y })
    end
end

local function abs_layout(w, h, ax, ay)
    return { anchor = { X = 0.0, Y = 0.0 }, align = { X = ax or 0.5, Y = ay or 0.5 }, pos = { X = 0.0, Y = 0.0 },
        size = (w and h) and { X = w, Y = h } or nil }
end

-- ----------------------------------------------------------------------------
-- Layer construction
-- ----------------------------------------------------------------------------

function ui_immersion:ensure_directive_layer(now, force)
    local dl = self._dl
    if dl ~= nil and is_valid(dl.host) and is_valid(dl.canvas) then
        return dl
    end
    if dl ~= nil then
        self:on_directive_layer_lost()
    end
    now = now or os.clock()
    if not force and (now - (self._dl_mount_at or -10.0)) < 0.5 then
        return nil
    end
    self._dl_mount_at = now
    local pc = get_player_controller()
    local wbl = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
    local uw_cls = safe_static_find("/Script/UMG.UserWidget")
    if not (is_valid(pc) and is_valid(wbl) and is_valid(uw_cls)) then
        return nil
    end
    local ok_h, host = safe_call(wbl, "Create", pc, uw_cls, pc)
    if not ok_h or not is_valid(host) then
        return nil
    end
    local tree = safe_prop(host, "WidgetTree", nil)
    local outer = is_valid(tree) and tree or host
    local canvas = construct_umg_object("/Script/UMG.CanvasPanel", outer)
    if not is_valid(canvas) then
        safe_call(host, "RemoveFromParent")
        return nil
    end
    if is_valid(tree) then
        pcall(function() tree.RootWidget = canvas end)
    end
    safe_call(canvas, "SetVisibility", 4) -- SelfHitTestInvisible: empty area never blocks the table
    dl = { host = host, outer = outer, canvas = canvas, e = {} }
    local ok_b, err_b = pcall(function() self:build_directive_layer(dl) end)
    -- Atomic UI build: abort, clean up partial widgets, and NEVER mount/cache on failure.
    local critical_ok = ok_b
        and type(dl.e) == "table"
        and dl.e.deal_btn ~= nil
        and dl.e.tip ~= nil
        and dl.e.panel_bg ~= nil
        and type(dl.e.effect) == "table"
        and type(dl.e.glass_btn) == "table"
    if not critical_ok then
        self:log("Directive layer build error: " .. tostring(ok_b and "missing critical directive widget" or err_b))
        safe_call(canvas, "ClearChildren")
        safe_call(host, "RemoveFromParent")
        dl.e = {}
        return nil
    end
    local z = tonumber(self:ui_cfg("directive_z_order", 996)) or 996
    local ok_add = safe_call(host, "AddToViewport", z)
    if not ok_add then
        safe_call(canvas, "ClearChildren")
        safe_call(host, "RemoveFromParent")
        return nil
    end
    self._dl = dl
    self:log(string.format("Mounted directive layer ZOrder=%d", z))
    return dl
end

--- Level travel destroyed the layer: drop transient visuals + the input lock (state is re-derived next tick).
function ui_immersion:on_directive_layer_lost()
    self:release_deal_counter_lock()
    self:stop_card_motion()
    self:stop_choice_motion()
    self:sync_dare_glow(nil)
    if self.chat_open and self.chat_mode == "deal" then self:close_chat_input() end
    self._deal.shown_counter = nil
    self:mask_deal_description(nil)
    self:mask_deal_hand(false)
    self:detach_hypnosis_card()
    self:detach_hand_check_card(true)
    self:destroy_hand_check_preview_layer()
    self:close_readonly_hand_check("layer_lost")
    self:restore_hand_check_button()
    if self.directive_movie then
        self:finish_directive_movie(os.clock(), "interrupted")
    elseif self._dir_roll then
        self:finish_hypnosis_roll(os.clock(), true)
    end
    self._dir_panel.open = false
    self._dir_point = nil
    self._dir_hover = nil
    self._deal_entry_anim = { shown = false, kind = nil, appeared_at = -10.0 }
    self._dl = nil
    self._hyp_asset = nil
    self._hyp_draw = nil
    self:release_directive_lock()
    self:release_input_lock("first_pick")
    self:release_input_lock("hand_check")
    self._dir_glass_pos = nil
end

function ui_immersion:build_directive_layer(dl)
    local e = dl.e
    -- Table overlays: forced cup and Goddess-first stamp.
    e.force_txt = dl_box(dl, "force_txt", DIR_FORCE_MARK_TEXT, 15, DIR_COLORS.pink, DIR_COLORS.text, abs_layout(nil, nil, 0.5, 0.0))
    -- Block clicks without hiding the revealed drink. The stamp sits below it.
    e.stamp_cover = dl_box(dl, "stamp_cover", DIR_FIRST_STAMP_TEXT, 18, DIR_COLORS.clear, DIR_COLORS.text,
        abs_layout(170, 230, 0.5, 0.5))
    e.stamp_img = self:dl_make_image(dl, "stamp", DIR_TEXTURES.stamp, abs_layout(200, 100, 0.5, 0.5))

    e.first_wait = dl_box(dl, "first_wait", DIR_FIRST_WAIT_LABEL, 20, DIR_COLORS.ink, DIR_COLORS.text,
        { anchor = { X = 0.5, Y = 0.74 }, align = { X = 0.5, Y = 0.5 }, pos = { X = 0, Y = 0 } })

    -- Match the bottom-centre footprint of the native hand description on the 1080p canvas.
    local tip_layout = { anchor = { X = 0.5, Y = 1 }, align = { X = 0.5, Y = 1 },
        pos = { X = 0, Y = -10 }, size = { X = 984, Y = 234 } }
    e.tip = dl_box(dl, "tip", "", 21, DIR_COLORS.tip_bg, DIR_COLORS.card_fg, tip_layout)

    -- 4. 吧台交易 entry + non-blocking strip (+ compose buttons: -10 / +10 / 类型)
    e.kiss_warning = dl_box(dl, "kiss_warning", "呕吐之吻 · 50% 全额转移，50% 平分你的增醉，仍会清牌",
        15, DIR_COLORS.ink, DIR_COLORS.card_fg,
        { anchor = { X = 0.5, Y = 0.0 }, align = { X = 0.5, Y = 0.0 }, pos = { X = 0, Y = 68 } })
    local path = "/Game/Bacchus/Art/UI/Choice/WB_ChoiseSimpleButton.WB_ChoiseSimpleButton_C"
    local cls = safe_static_find(path)
    if not is_valid(cls) and type(LoadAsset) == "function" then
        local ok, asset = pcall(LoadAsset, path)
        if ok then cls = asset end
    end
    local wbl = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
    local pc = self:get_cached_pc()
    local function choice(id, label, layout)
        if is_valid(cls) and is_valid(wbl) and is_valid(pc) then
            local ok, comp = safe_call(wbl, "Create", pc, cls, pc)
            if ok and is_valid(comp) then
                local nav_btn = finish_native_nav_button(comp, label)
                if is_valid(nav_btn) then
                    local size = layout.size
                    local scale = size.Y / 81.5
                    local base = { anchor = layout.anchor, align = layout.align, pos = layout.pos,
                        size = { X = size.X / scale, Y = 81.5 } }
                    -- This canvas has no UINav parent. The native button & its inner NavButton are strictly
                    -- display-only (HitTestInvisible + non-focusable). The transparent Border owns mouse hit-testing
                    -- and blocks click-through to the tray; Lua handles hover/unhover/click safely.
                    local hit = construct_umg_object("/Script/UMG.Border", dl.outer)
                    if is_valid(hit) then
                        safe_call(hit, "SetBrushColor", DIR_COLORS.clear)
                        safe_call(hit, "SetPadding", { Left = 0, Top = 0, Right = 0, Bottom = 0 })
                        pcall(function() hit.IsFocusable = false end)
                        pcall(function() comp.IsFocusable = false end)
                        pcall(function() nav_btn.IsFocusable = false end)
                        safe_call(nav_btn, "SetVisibility", 3) -- HitTestInvisible: never receive Slate hover/focus
                        safe_call(comp, "SetVisibility", 3) -- HitTestInvisible, including its NavButton
                        local ok_content = safe_call(hit, "SetContent", comp)
                        safe_call(hit, "SetRenderScale", { X = scale, Y = scale })
                        safe_call(hit, "SetVisibility", 1)
                        local slot = ok_content and place_on_canvas(dl.canvas, hit, base) or nil
                        if ok_content and is_valid(slot) then
                            return { id = id, w = comp, label = comp, hit = hit, native = true,
                                slot = slot, layout = layout, text = label }
                        end
                        safe_call(comp, "RemoveFromParent")
                        safe_call(hit, "RemoveFromParent")
                    else
                        safe_call(comp, "RemoveFromParent")
                    end
                else
                    safe_call(comp, "RemoveFromParent")
                end
            end
        end
        return dl_box(dl, id, label, 19, DIR_COLORS.ink, DIR_COLORS.text, layout)
    end
    local deal_btn_layout = { anchor = { X = 0.98, Y = 0.97 },
        align = { X = 0.5, Y = 0.5 }, pos = { X = -128, Y = -24 }, size = { X = 256, Y = 50 } }
    local deal_glow_layout = { anchor = { X = 0.98, Y = 0.97 },
        align = { X = 0.5, Y = 0.5 }, pos = { X = -128, Y = -24 }, size = { X = 266, Y = 60 } }
    local glow_border = construct_umg_object("/Script/UMG.Border", dl.outer)
    if is_valid(glow_border) then
        pcall(function()
            glow_border:SetBrushColor({ R = 0.93, G = 0.0, B = 0.35, A = 0.22 })
            glow_border:SetPadding({ Left = 0, Top = 0, Right = 0, Bottom = 0 })
            glow_border.IsFocusable = false
        end)
        apply_round_border_brush(glow_border, 10.0, 2.0, DIR_COLORS.pink, false)
        local gslot = place_on_canvas(dl.canvas, glow_border, deal_glow_layout)
        safe_call(glow_border, "SetVisibility", 1)
        e.deal_btn_glow = { id = "deal_btn_glow", w = glow_border, bar = glow_border, slot = gslot, layout = deal_glow_layout }
    end
    e.deal_btn = choice("deal_btn", "吧台交易", deal_btn_layout)
    local function bill(x, y, width, height)
        return { anchor = { X = 0.5, Y = 0.72 }, align = { X = 0.5, Y = 0.5 },
            pos = { X = x, Y = y }, size = width and { X = width, Y = height } or nil }
    end
    -- Transparent hit-blocker behind the deal bill so clicks never penetrate to glasses or trick cards underneath
    local bill_blocker = construct_umg_object("/Script/UMG.Border", dl.outer)
    if is_valid(bill_blocker) then
        pcall(function()
            bill_blocker:SetBrushColor(DIR_COLORS.clear)
            bill_blocker:SetPadding({ Left = 0, Top = 0, Right = 0, Bottom = 0 })
            bill_blocker.IsFocusable = false
        end)
        local bslot = place_on_canvas(dl.canvas, bill_blocker, bill(0, 0, 984, 234))
        safe_call(bill_blocker, "SetVisibility", 1)
        e.bill_blocker = { id = "bill_blocker", w = bill_blocker, hit = bill_blocker, slot = bslot, layout = bill(0, 0, 984, 234) }
    end
    local common = safe_static_find("/Game/Bacchus/Art/UI/Common/WB_CommonDialogue.WB_CommonDialogue_C")
    if is_valid(common) then
        local ok, widget = safe_call(wbl, "Create", pc, common, pc)
        if ok and is_valid(widget) then
            e.bill = { w = widget, slot = place_on_canvas(dl.canvas, widget, bill(0, 0, 984, 234)) }
            self:dl_vis(e.bill, 1)
        end
    end
    if not e.bill then
        e.strip_bg = dl_box(dl, "strip_bg", "", 12, DIR_COLORS.ink, DIR_COLORS.text, bill(0, 0, 984, 234))
        e.bill_title = dl_text(dl, "", 25, DIR_COLORS.pink, bill(0, -65))
        e.strip = dl_text(dl, "", 21, DIR_COLORS.text, bill(0, 7))
    end
    e.bill_clock = dl_text(dl, "", 17, DIR_COLORS.text, bill(360, -86))
    e.bill_price = dl_text(dl, "", 20, DIR_COLORS.text, bill(-192, 82))
    e.bill_status = dl_text(dl, "", 19, DIR_COLORS.card_fg, bill(176, 82))
    e.deal_minus50 = choice("deal_minus50", "− 50", bill(-384, 16, 104, 46))
    e.deal_minus = choice("deal_minus", "− 10", bill(-266, 16, 104, 46))
    e.deal_plus = choice("deal_plus", "+ 10", bill(266, 16, 104, 46))
    e.deal_plus50 = choice("deal_plus50", "+ 50", bill(384, 16, 104, 46))
    e.deal_kind_dialogue = choice("deal_kind_dialogue", "买台词", bill(-116, 77, 206, 48))
    e.deal_kind_dare = choice("deal_kind_dare", "逼推杯", bill(116, 77, 206, 48))
    e.deal_kind = e.deal_kind_dare
    e.deal_cancel = choice("deal_cancel", "取消", bill(346, 77, 132, 48))
    e.deal_yes = choice("deal_yes", "成交   Enter", bill(78, 77, 182, 48))
    e.deal_no = choice("deal_no", "算了   Esc", bill(280, 77, 182, 48))
    e.floor_delta = dl_text(dl, "", 25, DIR_COLORS.floor_fg, abs_layout(nil, nil, 0.5, 0.5))

    -- 5. ② 点杯模式: hint + one target button per glass
    e.point_hint = dl_box(dl, "point_hint", "点一只杯子：她这回合必须喝它 · Esc 返回", 18, DIR_COLORS.ink, DIR_COLORS.text,
        { anchor = { X = 0.5, Y = 0.12 }, align = { X = 0.5, Y = 0.5 }, pos = { X = 0.0, Y = 0.0 } })
    e.glass_btn = {}
    for _, pos in ipairs(DIR_POSITIONS) do
        e.glass_btn[pos] = dl_box(dl, "glass:" .. pos, "选这杯 · " .. DIR_POS_CN[pos], 18, DIR_COLORS.btn, DIR_COLORS.text,
            abs_layout(160, 46, 0.5, 0.0))
    end

    local black = construct_umg_object("/Script/UMG.Border", dl.outer)
    if is_valid(black) then
        safe_call(black, "SetBrushColor", DIR_COLORS.black)
        safe_call(black, "SetVisibility", 1)
        e.panel_bg = { w = black, slot = place_fullscreen(dl.canvas, black) }
    end
    local center = { X = 0.5, Y = 0.5 }
    local function centered(x, y, width, height)
        return { anchor = center, align = center, pos = { X = x, Y = y },
            size = width and { X = width, Y = height } or nil }
    end
    local cw, ch = self:get_canvas_size(os.clock())
    local unit = cw and math.min(cw / 16, ch / 9) or 120
    e.choice_frame = self:dl_make_image(dl, "choice", DIR_TEXTURES.choice, centered(0, 0, unit * 16, unit * 9))
    e.effect = {}
    for i, eff in ipairs(DIR_EFFECTS) do
        -- Centre the list in the open left third of the 16:9 artwork, clear of her face.
        local layout = centered(-3.9 * unit, (i - (#DIR_EFFECTS + 1) / 2) * 98, 469.5, 81.5)
        e.effect[eff] = choice("effect:" .. eff, DIR_EFFECT_NAMES[eff], layout)
    end
    e.roll_text = dl_text(dl, "", 40, DIR_COLORS.success, centered(0, -18))
    e.roll_sub = dl_text(dl, "", 19, DIR_COLORS.text, centered(0, 52))

    -- Read-only HandCheck fallback (used ONLY when holding hypnosis-only and native OpenHandCheck refuses 0 native cards)
    local hc_bg = construct_umg_object("/Script/UMG.Border", dl.outer)
    if is_valid(hc_bg) then
        safe_call(hc_bg, "SetBrushColor", { R = 0.02, G = 0.01, B = 0.03, A = 0.78 })
        safe_call(hc_bg, "SetVisibility", 1)
        e.hc_bg = { w = hc_bg, slot = place_fullscreen(dl.canvas, hc_bg) }
    end
    e.hc_card = dl_box(dl, "hc_card", "催眠", 24, DIR_COLORS.btn, DIR_COLORS.card_fg, centered(0, -60, 220, 300))
    e.hc_back = choice("hc_back", "返回   Esc", { anchor = { X = 0.94, Y = 0.92 },
        align = { X = 1.0, Y = 1.0 }, pos = { X = 0, Y = 0 }, size = { X = 190, Y = 52 } })

end

-- ----------------------------------------------------------------------------
-- Input lock while the choice panel / 点杯模式 is up (the table must not take the click)
-- ----------------------------------------------------------------------------

function ui_immersion:acquire_directive_lock()
    local reason = tostring(self:ui_cfg("directive_input_lock_reason", "TipsyMCP_Directive"))
    local max_s = tonumber(self:ui_cfg("directive_input_lock_max_s", 60.0)) or 60.0
    local owner = (self._dl and is_valid(self._dl.host)) and self._dl.host or nil
    pcall(function() self:acquire_input_lock("directive", self:get_cached_pc(), reason, max_s, owner) end)
end

function ui_immersion:release_directive_lock()
    if self._locks and self._locks.directive ~= nil then
        pcall(function() self:release_input_lock("directive", self:get_cached_pc()) end)
    end
end

-- ----------------------------------------------------------------------------
-- Contract §7 pushes from P3: on_directive_event / play_hypnosis_roll / open_hypnosis_effect_panel
-- ----------------------------------------------------------------------------

-- Replace only the source of this play; the shared native movie asset stays intact.
function ui_immersion:use_counter_movie(player, source_param)
    if not is_valid(player) or source_param == nil then return end
    local clip = construct_umg_object("/Script/MediaAssets.FileMediaSource", player)
    if not is_valid(clip) then return end
    local ok_p = safe_call(clip, "SetFilePath", self:resolve_mod_asset_path("assets/pukey-counter.mp4"))
    if not ok_p then return end
    local ok_s, err_s = pcall(function() source_param:set(clip) end)
    if not ok_s then
        self:log("Pukey counter: failed to replace media source: " .. tostring(err_s))
        return
    end
    self:log("Pukey counter: split transfer, playing " .. safe_text(safe_prop(clip, "FilePath", nil), "pukey-counter.mp4"))
end

local function make_movie_surface(host)
    if not is_valid(host) then return nil, nil end
    local player = construct_umg_object("/Script/MediaAssets.MediaPlayer", host)
    local texture = construct_umg_object("/Script/MediaAssets.MediaTexture", host)
    if not is_valid(player) or not is_valid(texture) then
        if is_valid(player) then safe_call(player, "Close") end
        return nil, nil
    end
    local ok = pcall(function()
        player.PlayOnOpen = true
        texture.NewStyleOutput = true
    end)
    local ok_mp = safe_call(texture, "SetMediaPlayer", player)
    -- Keep the transient player reachable by Unreal GC through the image's
    -- texture. SetMediaPlayer alone can leave only the runtime weak reference.
    if ok_mp then texture.MediaPlayer = player end
    local ok_ur = safe_call(texture, "UpdateResource")
    if not (ok and ok_mp and ok_ur) then
        safe_call(player, "Close")
        return nil, nil
    end
    return player, texture
end

-- The waiting animation is silent and never takes a turn or an input lock.
-- Show the success pose until the first decoded frame, including on Esc / reopen.
function ui_immersion:stop_choice_motion()
    local dl = self._dl
    local idle = dl and dl.idle
    if not idle then return end
    dl.idle = nil
    if idle.bound and dl.e and dl.e.choice_frame and is_valid(dl.e.choice_frame.img) and is_valid(dl.e.choice_frame.tex) then
        safe_call(dl.e.choice_frame.img, "SetBrushFromTexture", dl.e.choice_frame.tex, false)
    end
    if is_valid(idle.player) then
        safe_call(idle.player, "Close")
    end
end

function ui_immersion:sync_choice_motion(show)
    local dl = self._dl
    if not dl then return end
    if not show then
        self:stop_choice_motion()
        dl.idle_failed = nil
        return
    end
    local frame = dl.e and dl.e.choice_frame
    if not frame or not is_valid(frame.img) or dl.idle_failed
        or (self.ipc and self.ipc:is_fast_forward()) then return end
    if not dl.idle then
        local player, texture = make_movie_surface(dl.host)
        if not is_valid(player) or not is_valid(texture) then
            dl.idle_failed = true
            self:log("Hypnosis idle: media surface unavailable")
            return
        end
        local ok_open, opened = safe_call(player, "OpenFile", self:resolve_mod_asset_path("assets/hypnosis-idle.mp4"))
        if not ok_open or not opened then
            safe_call(player, "Close")
            dl.idle_failed = true
            self:log("Hypnosis idle: could not open movie")
            return
        end
        safe_call(player, "SetLooping", true)
        dl.idle = { player = player, texture = texture }
    end
    local idle = dl.idle
    if not is_valid(idle.player) or not is_valid(idle.texture) then
        self:stop_choice_motion()
        dl.idle_failed = true
        return
    end
    if not idle.bound then
        local ok_err, has_err = safe_call(idle.player, "HasError")
        if ok_err and has_err == true then
            self:stop_choice_motion()
            dl.idle_failed = true
            return
        end
        local ok_p, playing = safe_call(idle.player, "IsPlaying")
        local ok_w, w = safe_call(idle.texture, "GetWidth")
        if not ok_p or not ok_w then
            self:stop_choice_motion()
            dl.idle_failed = true
            return
        end
        if playing == true and (tonumber(w) or 0) > 2 then
            safe_call(idle.player, "SetLooping", true)
            if safe_call(frame.img, "SetBrushResourceObject", idle.texture) then
                idle.bound = true
                self:log("Hypnosis idle: playing")
            else
                self:stop_choice_motion()
                dl.idle_failed = true
            end
        end
    end
end

-- Native story and card players are never rebound.
function ui_immersion:play_kiss_presentation(on_done)
    if self:is_directive_movie_active() or not self.in_match_ui
        or (self.ipc and self.ipc:is_fast_forward()) then
        return false
    end
    if not self:start_directive_movie("kiss-me-polished.mp4") then return false end
    self._kiss_done = on_done
    local lock_owner = (self.directive_movie and is_valid(self.directive_movie.host)) and self.directive_movie.host or nil
    self:acquire_input_lock("kiss", self:get_cached_pc(), "TipsyMCP_Kiss", 14, lock_owner)
    return true
end

function ui_immersion:begin_kiss_result(movie)
    if movie.handed_off then return end
    movie.handed_off = true
    if type(self._kiss_done) == "function" then
        local ok, err = pcall(self._kiss_done, true)
        if not ok then
            self:log("kiss on_done callback error: " .. tostring(err))
        end
    end
end

function ui_immersion:finish_directive_movie(now, reason)
    local movie = self.directive_movie
    if not movie then return end
    if self._kiss_done and (reason == "skipped" or reason == "finished") then
        self:begin_kiss_result(movie)
        local result = self.executor and self.executor.kiss_settlement or nil
        if result and not result.applied then
            if not movie.wait_for_result then
                movie.wait_for_result = now
                if movie.intro then
                    safe_call(movie.host, "SetRenderOpacity", 1)
                    safe_call(movie.intro.first, "SetRenderOpacity", 0)
                    safe_call(movie.intro.last, "SetRenderOpacity", 0)
                    movie.intro = nil
                end
                safe_call(movie.player, "Pause")
                safe_call(movie.sound, "Stop")
            end
            return
        end
    end
    self.directive_movie = nil
    if is_valid(movie.player) then
        safe_call(movie.player, "Close")
    end
    if is_valid(movie.sound) then
        safe_call(movie.sound, "Stop")
        safe_call(movie.sound, "K2_DestroyComponent", movie.sound)
    end
    if is_valid(movie.host) then
        safe_call(movie.host, "RemoveFromParent")
    end
    self:log(tostring(movie.name) .. ": " .. tostring(reason))
    if self._kiss_done then
        local done = self._kiss_done
        self._kiss_done = nil
        self:release_input_lock("kiss", self:get_cached_pc())
        if not movie.handed_off and type(done) == "function" then
            local ok, err = pcall(done, reason ~= "interrupted")
            if not ok then
                self:log("kiss on_done error: " .. tostring(err))
            end
        end
    elseif self._dir_roll then
        self:finish_hypnosis_roll(now, reason == "interrupted" or tostring(reason):sub(1, 10) == "recovered:")
    end
end

--- Public recovery hook (Batch A/C): cleans up any broken movie, idle motion, or roll and releases its locks.
function ui_immersion:recover_failed_presentation(reason)
    local now = os.clock()
    local tag = "recovered:" .. tostring(reason or "error")
    self:log("Recovering failed presentation (" .. tostring(reason or "error") .. ")")
    pcall(function() self:stop_choice_motion() end)
    if self.directive_movie then
        pcall(function() self:finish_directive_movie(now, tag) end)
    elseif self._dir_roll then
        pcall(function() self:finish_hypnosis_roll(now, true) end)
    end
    if self._kiss_done then
        local done = self._kiss_done
        self._kiss_done = nil
        self:release_input_lock("kiss")
        if type(done) == "function" then
            pcall(done, false)
        end
    end
    self:release_input_lock("roll")
    return true
end

--- Public scene-switch cleanup hook (Batch C): unbinds stale widgets, closes transient overlays,
--- and releases mod-held locks strictly by original owner without touching native state.
function ui_immersion:reset_for_scene_change(reason)
    self:log("Resetting UI state for scene change (" .. tostring(reason or "scene_change") .. ")")
    self:invalidate_directive_view()
    self:release_deal_counter_lock()
    if self._deferred_lock_releases then
        for tag, _ in pairs(self._deferred_lock_releases) do
            self._deferred_lock_releases[tag] = nil
            if tag == "chat" then
                self:release_chat_input_lock(self:get_cached_pc())
            else
                self:release_input_lock(tag, self:get_cached_pc())
            end
        end
    end
    if self.chat_open then
        pcall(function() self:close_chat_input() end)
    end
    self._chat_fab_visible = false
    self._chat_fab_hover = false
    if is_valid(self.chat_fab) then
        self:set_widget_vis(self.chat_fab, "chat_fab", 1)
    end
    self:sync_overlay_host_visibility()
    if self.page_open then
        pcall(function() self:close_ai_settings_page() end)
    end
    pcall(function() self:recover_failed_presentation(reason or "scene_change") end)
    pcall(function() self:close_readonly_hand_check(reason or "scene_change") end)
    pcall(function() self:detach_hand_check_card(true) end)
    pcall(function() self:restore_hand_check_button() end)
    if self._dir_panel and (self._dir_panel.open or self._dir_point) then
        pcall(function() self:close_hypnosis_effect_panel(reason or "scene_change") end)
    end
    pcall(function() self:hide_directive_layer() end)
    self._deal.stage = nil
    self._deal.receipt, self._deal.greeted_index, self._floor_delta = nil, nil, nil
    if (self.host_widget ~= nil or self.root_canvas ~= nil)
        and (not is_valid(self.host_widget) or not is_valid(self.root_canvas)) then
        self:on_overlay_lost()
    end
    if self.page ~= nil and (not is_valid(self.page.host) or not is_valid(self.page.canvas)) then
        self:on_settings_page_lost()
    end
    if self._dl ~= nil and (not is_valid(self._dl.host) or not is_valid(self._dl.canvas)) then
        self:on_directive_layer_lost()
    end
    if self._hc_preview_layer ~= nil and (not is_valid(self._hc_preview_layer.host) or not is_valid(self._hc_preview_layer.canvas)) then
        self:destroy_hand_check_preview_layer()
    end
    return true
end

function ui_immersion:start_directive_movie(name)
    local ok, opened = pcall(self.open_directive_movie, self, name)
    if not ok then self:log(name .. ": media setup failed: " .. tostring(opened)) end
    return ok and opened
end

function ui_immersion:open_directive_movie(name)
    if not self.in_match_ui then return false end
    local pc = self:get_cached_pc()
    local width, height = self:get_canvas_size(os.clock())
    if not is_valid(pc) or not width or not height then return false end
    local lib = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
    local uw_cls = safe_static_find("/Script/UMG.UserWidget")
    if not (is_valid(lib) and is_valid(uw_cls)) then return false end
    local ok, host = safe_call(lib, "Create", pc, uw_cls, pc)
    if not ok or not is_valid(host) then return false end
    local tree = safe_prop(host, "WidgetTree", nil)
    local outer = is_valid(tree) and tree or host
    local canvas = construct_umg_object("/Script/UMG.CanvasPanel", outer)
    local image = construct_umg_object("/Script/UMG.Image", outer)
    local player, texture = make_movie_surface(host)
    local background = construct_umg_object("/Script/UMG.Border", outer)
    local sound = nil
    local function cleanup_partial()
        if is_valid(player) then safe_call(player, "Close") end
        if is_valid(sound) then
            safe_call(sound, "Stop")
            safe_call(sound, "K2_DestroyComponent", sound)
        end
        safe_call(canvas, "ClearChildren")
        safe_call(host, "RemoveFromParent")
    end
    if not (is_valid(canvas) and is_valid(image) and is_valid(player) and is_valid(texture) and is_valid(background)) then
        cleanup_partial()
        self:log(name .. ": media widgets unavailable")
        return false
    end
    if is_valid(tree) then
        pcall(function() tree.RootWidget = canvas end)
    end
    safe_call(background, "SetBrushColor", { R = 0, G = 0, B = 0, A = 1 })
    safe_call(host, "SetCursor", 0) -- EMouseCursor::None, scoped to the movie overlay
    place_fullscreen(canvas, background)
    local center = { X = 0.5, Y = 0.5 }
    local size = math.min(width / 16, height / 9)
    place_on_canvas(canvas, image, { anchor = center, align = center, pos = { X = 0, Y = 0 },
        size = { X = 16 * size, Y = 9 * size } })
    safe_call(player, "SetLooping", false)
    if not safe_call(image, "SetBrushResourceObject", texture) then
        cleanup_partial()
        self:log(name .. ": SetBrushResourceObject failed")
        return false
    end
    local path = self:resolve_mod_asset_path("assets/" .. name)
    local now = os.clock()
    local movie = {
        host = host, player = player, texture = texture, image = image,
        started = now, last_tick = now, active_time = 0.0, buffer_time = 0.0,
    }
    if name == "kiss-me-polished.mp4" then
        -- Keep both parts anchored to the same baseline. Revealing the second
        -- phrase must not move the first, even with a different CJK font.
        local function phrase(text, align)
            local label = new_text(outer, text, 32, DIR_COLORS.text, false)
            if not is_valid(label) then return nil end
            safe_call(label, "SetRenderOpacity", 0)
            place_on_canvas(canvas, label, { anchor = center, align = { X = align, Y = 0.5 },
                pos = { X = 10, Y = 0 } })
            return label
        end
        local first_lbl, last_lbl = phrase("……是……", 1), phrase("亲爱的。", 0)
        if not (is_valid(first_lbl) and is_valid(last_lbl)) then
            cleanup_partial()
            return false
        end
        movie.intro = { first = first_lbl, last = last_lbl, path = path }
    else
        local ok_open, opened = safe_call(player, "OpenFile", path)
        if not ok_open or not opened then
            cleanup_partial()
            self:log(name .. ": could not open " .. path)
            return false
        end
    end
    local hand = safe_prop(self.executor and self.executor.active_abilities and self.executor.active_abilities.select_trick_card, "WB Cards", nil)
    local source = safe_prop(hand, "WB_Common_Frame", nil)
    if name ~= "kiss-me-polished.mp4" and is_valid(source) then
        -- Same vignette and carved frame as the native trick. Never reparent the live hand's frame.
        local ok_cls, src_cls = pcall(function() return source:GetClass() end)
        local created, frame = (ok_cls and is_valid(src_cls)) and safe_call(lib, "Create", pc, src_cls, pc) or false, nil
        if created and is_valid(frame) then
            pcall(function()
                frame.bMuteFadeInSE = true
                frame.bAutoPlayFadeIn = false
            end)
            place_fullscreen(canvas, frame)
            movie.frame = frame
        end
    end
    safe_call(host, "SetRenderOpacity", 0)
    safe_call(image, "SetRenderOpacity", 0)
    local sound_class = safe_static_find("/Script/MediaAssets.MediaSoundComponent")
    if is_valid(sound_class) then
        local transform = { Rotation = { X = 0, Y = 0, Z = 0, W = 1 },
            Translation = { X = 0, Y = 0, Z = 0 }, Scale3D = { X = 1, Y = 1, Z = 1 } }
        local created_s, created_comp = safe_call(pc, "AddComponentByClass", sound_class, true, transform, false)
        if created_s and is_valid(created_comp) then
            sound = created_comp
            movie.sound = sound
            safe_call(sound, "SetMediaPlayer", player)
            safe_call(sound, "Start")
        else
            self:log(name .. ": audio unavailable: " .. tostring(created_comp))
        end
    else
        self:log(name .. ": audio unavailable: nil")
    end
    safe_call(host, "SetVisibility", movie.intro and 0 or 1)
    if not safe_call(host, "AddToViewport", 998) then
        cleanup_partial()
        self:log(name .. ": AddToViewport failed")
        return false
    end
    movie.name = name
    self.directive_movie = movie
    self:log(name .. ": opening " .. path)
    return true
end

local function ease_in_out(t)
    t = math.min(1, math.max(0, t))
    return t * t * (3 - 2 * t)
end

function ui_immersion:tick_directive_movie(now)
    local movie = self.directive_movie
    if not movie then return end
    if not self.in_match_ui or (self.ipc and (self.ipc:is_fast_forward() or self.ipc:get_goddess_mode() == "off")) then
        self:finish_directive_movie(now, "interrupted")
        return
    end
    if movie.wait_for_result then
        local result = self.executor and self.executor.kiss_settlement or nil
        if not result or result.applied or now - movie.wait_for_result >= 3 then
            self:finish_directive_movie(now, "result")
        end
        return
    end
    local player = movie.player
    -- Always validate player, host, and media texture BEFORE intro or playback calls!
    if not is_valid(movie.host) or not is_valid(player) or not is_valid(movie.texture) then
        self:log(string.format("%s: media validity host=%s player=%s texture=%s", movie.name,
            tostring(is_valid(movie.host)), tostring(is_valid(player)), tostring(is_valid(movie.texture))))
        self:finish_directive_movie(now, "media widgets lost")
        return
    end
    local dt = math.max(0, math.min(0.5, now - (movie.last_tick or now)))
    movie.last_tick = now
    if movie.intro then
        local intro = movie.intro
        if not is_valid(intro.first) or not is_valid(intro.last) then
            self:finish_directive_movie(now, "intro widgets lost")
            return
        end
        local age = now - movie.started
        safe_call(movie.host, "SetRenderOpacity", ease_in_out(age / 0.28))
        local fade = 1 - ease_in_out((age - 2.02) / 0.32)
        safe_call(intro.first, "SetRenderOpacity", ease_in_out((age - 0.38) / 0.32) * fade)
        safe_call(intro.last, "SetRenderOpacity", ease_in_out((age - 1.06) / 0.36) * fade)
        if age < 2.36 then return end
        movie.intro = nil
        movie.started = now
        movie.active_time = 0.0
        movie.buffer_time = 0.0
        local ok_open, opened = safe_call(player, "OpenFile", intro.path)
        if not ok_open or not opened then
            self:finish_directive_movie(now, "could not open clip")
        end
        return
    end

    local ok_err, has_err = safe_call(player, "HasError")
    if (not ok_err) or has_err == true then
        self:finish_directive_movie(now, ok_err and "decoder error" or "media HasError exception")
        return
    end
    local ok_play, is_playing = safe_call(player, "IsPlaying")
    if not ok_play then
        self:finish_directive_movie(now, "media IsPlaying exception")
        return
    end
    local ok_pause, is_paused = safe_call(player, "IsPaused")
    local paused = ok_pause and is_paused == true
    local ok_buf, is_buf = safe_call(player, "IsBuffering")
    local buffering = ok_buf and is_buf == true

    if paused then
        -- Normal pause: never forcefully skip and do not advance playback timeout.
        return
    elseif buffering then
        movie.buffer_time = (movie.buffer_time or 0.0) + dt
        if movie.buffer_time >= 20.0 then
            self:finish_directive_movie(now, "buffering timeout")
        end
        return
    end
    movie.buffer_time = 0.0
    movie.active_time = (movie.active_time or 0.0) + dt

    if not movie.visible then
        if movie.active_time > 2.0 then
            -- Electra may start the audio before it has decoded the first image.
            self:finish_directive_movie(now, "no decoded video frame")
            return
        elseif is_playing == true then
            local ok_w, tex_w = safe_call(movie.texture, "GetWidth")
            if not ok_w then
                self:finish_directive_movie(now, "media GetWidth exception")
                return
            end
            if (tonumber(tex_w) or 0) > 2 then
                movie.visible = true
                movie.revealed = now
                movie.active_time = 0
                safe_call(movie.host, "SetVisibility", 0)
                if is_valid(movie.frame) then safe_call(movie.frame, "Play FadeIn") end
                self:log(movie.name .. ": playing " .. tostring(tex_w))
            end
        end
    else
        if movie.active_time >= 9.0 then
            self:finish_directive_movie(now, "decoder error or timeout")
            return
        elseif is_playing ~= true then
            self:finish_directive_movie(now, "finished")
            return
        end
    end
    if not movie.visible or self.directive_movie ~= movie then return end
    local t = now - movie.revealed
    if self._kiss_done then
        -- Only the picture fades in. Keep the black backing opaque through decoder startup.
        safe_call(movie.image, "SetRenderOpacity", ease_in_out(t / 0.34))
        -- Leave the native camera its ~1.9 s lead without letting settlement
        -- remove the overlay during v4's fade. Paused/buffering time doesn't count.
        if movie.active_time >= 6.05 then self:begin_kiss_result(movie) end
    else
        -- The native hand recedes under a brief dip to black. Reveal the framed artwork,
        -- then let the last camera pull-back flow into the untouched final frame.
        safe_call(movie.host, "SetRenderOpacity", ease_in_out(t / 0.14))
        safe_call(movie.image, "SetRenderOpacity", ease_in_out((t - 0.13) / 0.22))
        local elapsed = now - movie.started
        local release = ease_in_out((elapsed - 6.65) / 0.7)
        if is_valid(movie.frame) then
            safe_call(movie.frame, "SetRenderOpacity", 1 - release)
        end
        local zoom = 1 + 0.035 * (1 - ease_in_out(t / 0.65))
        safe_call(movie.image, "SetRenderScale", { X = zoom, Y = zoom })
        if self._dir_roll and not self._dir_roll.success then
            safe_call(movie.host, "SetRenderOpacity", ease_in_out(t / 0.14) * (1 - ease_in_out((elapsed - 7.15) / 0.32)))
        end
    end
end

function ui_immersion:on_directive_event(ev)
    if type(ev) ~= "table" then
        return false
    end
    local etype = tostring(nn(ev.type) or "")
    local data = tbl(ev.data) or {}
    self:invalidate_directive_view()
    if etype == "hypnosis_granted" then
        self._hyp_reward = data.source == "pity" and "保底抽到「催眠」" or "抽到「催眠」"
        return true
    end
    if etype == "kiss_sync_applied" and self._kiss_done then
        return true
    end
    local text, level = self:directive_event_toast(etype, data, nn(ev.actor))
    if etype == "hypnosis_cast" then
        -- Shown after the roll (or right away if no roll is played)
        if text ~= nil and not self._dir_roll then
            self._dir_cast_note = { at = os.clock(), text = text, level = level }
        end
        return true
    end
    if etype == "hard_floor_applied" then
        local cheer = self.executor.pending_cheer
        if cheer then
            self._floor_delta = { cheer = cheer, delta = data.final_gain - data.raw_gain }
        end
        return true
    elseif etype == "deal_countered" or etype == "deal_offered" then
        return true -- the ledger already shows the offer and countdown
    elseif etype == "deal_accepted" or etype == "deal_rejected" or etype == "deal_expired" or etype == "deal_cancelled" then
        if self.chat_open and self.chat_mode == "deal" then self:close_chat_input() end
        self._deal.stage = nil
        local accepted = etype == "deal_accepted"
        if accepted then
            local sound = safe_static_find("/Game/Bacchus/Audio/SE/LoseCoins.LoseCoins")
            if not is_valid(sound) and type(LoadAsset) == "function" then
                sound = LoadAsset("/Game/Bacchus/Audio/SE/LoseCoins.LoseCoins")
            end
            if is_valid(sound) then
                safe_call(safe_static_find("/Script/Engine.Default__GameplayStatics"), "SpawnSound2D",
                    self:get_cached_pc(), sound, 0.7, 1.0, 0, nil, false, true)
            end
        end
        self._deal.receipt = {
            deal_index = self._dir_view and self._dir_view.deal_index,
            table_gen = self._dir_view and self._dir_view.table_gen,
            visible = true, stage = "receipt", title = accepted and "一言为定" or "这单作罢",
            text = text, price = accepted and ("− " .. tostring(data.price) .. " 币") or "0 币",
            status = accepted and "已结清" or "未扣款", until_time = os.clock() + 1.65,
        }
        return true
    end
    if etype == "goddess_first_locked" or etype == "dare_pushed" then
        self._dir_glass_pos = nil -- re-project glasses (the table just changed)
    end
    if text ~= nil then
        if etype:sub(1, 5) == "deal_" then
            text = deal_safe(text)
        end
        self:show_system_toast(text, level, etype == "no_drink_taunt_reward" and 5 or nil)
    end
    return true
end

--- The result is already decided. Release the choice only after its clip finishes.
function ui_immersion:play_hypnosis_roll(success, chance, on_done)
    local now = os.clock()
    if self._dir_roll and self.directive_movie then
        self:finish_directive_movie(now, "interrupted")
    elseif self._dir_roll ~= nil then
        self:finish_hypnosis_roll(now, true)
    end
    local spin = tonumber(self:ui_cfg("hypnosis_roll_s", DIR_ROLL_SPIN_S)) or DIR_ROLL_SPIN_S
    local hold = tonumber(self:ui_cfg("hypnosis_roll_result_hold_s", DIR_ROLL_HOLD_S)) or DIR_ROLL_HOLD_S
    local outcome = success and "success" or "fail"
    local variant = self.heart_skin and "heart" or "v8.1"
    local file = "hypnosis-" .. outcome .. "-" .. variant .. ".mp4"
    local playing = not self.ipc:is_fast_forward() and self:start_directive_movie(file)
    local roll_owner = (playing and self.directive_movie and is_valid(self.directive_movie.host)) and self.directive_movie.host
        or (self._dl and is_valid(self._dl.host) and self._dl.host or nil)
    self:acquire_input_lock("roll", self:get_cached_pc(), "TipsyMCP_Roll", playing and 11 or spin + hold + 1, roll_owner)
    self._dir_cast_note = nil
    self._dir_roll = {
        started = now, success = success == true, chance = num(chance), on_done = on_done,
        done = false, spin_s = math.max(0.0, spin), hold_s = math.max(0.0, hold),
    }
    self:log(string.format("Hypnosis roll show: success=%s chance=%s", tostring(success == true), tostring(chance)))
    self:ensure_directive_layer(now, true)
    if not playing then self:render_hypnosis_roll(now) end
    return true
end

function ui_immersion:fire_roll_callback(r)
    if r.done then
        return
    end
    r.done = true
    if type(r.on_done) == "function" then
        local ok, err = pcall(r.on_done, r.success)
        if not ok then
            self:log("hypnosis roll on_done error: " .. tostring(err))
        end
    end
end

function ui_immersion:finish_hypnosis_roll(now, skip_panel)
    local r = self._dir_roll
    if r == nil then
        return
    end
    self:fire_roll_callback(r)
    if not skip_panel and not r.success then
        self:show_system_toast("催眠失败 · 获得「烂醉 Lv. 1」")
    end
    self._dir_roll = nil
    self:release_input_lock("roll", self:get_cached_pc())
    local dl = self._dl
    if dl ~= nil then
        local e = dl.e
        self:dl_vis(e.panel_bg, 1)
        self:dl_vis(e.roll_text, 1)
        self:dl_vis(e.roll_sub, 1)
    end
    local deferred = self._dir_panel.deferred
    self._dir_panel.deferred = nil
    if deferred ~= nil and not skip_panel then
        self:open_hypnosis_effect_panel(type(deferred) == "table" and deferred or nil)
    end
end

function ui_immersion:tick_hypnosis_roll(now)
    if self.directive_movie then return end
    local r = self._dir_roll
    if r == nil then
        return
    end
    local t = now - r.started
    if t >= r.spin_s then
        self:fire_roll_callback(r)
    end
    if t >= r.spin_s + r.hold_s then
        self:finish_hypnosis_roll(now, false)
        return
    end
    self:render_hypnosis_roll(now)
end

function ui_immersion:render_hypnosis_roll(now)
    local r = self._dir_roll
    local dl = self._dl
    if r == nil or dl == nil then
        return
    end
    local e = dl.e
    local t = now - r.started
    -- Text-only result when media cannot open. Never cover the table with an empty frame.
    local result = t >= r.spin_s
    self:dl_vis(e.roll_text, result and 3 or 1)
    self:dl_vis(e.roll_sub, result and 3 or 1)
    if result then
        self:dl_set_fg(e.roll_text, r.success and DIR_COLORS.success or DIR_COLORS.failure)
        self:dl_set_text(e.roll_text, r.success and "催眠成功" or "催眠失败")
        self:dl_set_text(e.roll_sub, r.success and "她在等你开口。" or "她没上当。你获得了「烂醉」× 1。")
    end
end

function ui_immersion:is_directive_movie_active()
    return self._kiss_done ~= nil or self._dir_roll ~= nil
end

function ui_immersion:is_hypnosis_roll_active()
    return self._dir_roll ~= nil
end

function ui_immersion:tick_cast_note(now)
    local n = self._dir_cast_note
    if n == nil or self._dir_roll ~= nil then
        return
    end
    if (now - n.at) < 0.3 then
        return
    end
    self._dir_cast_note = nil
    self:show_system_toast(n.text, n.level)
end

--- Opens after a successful roll and whenever there is an unresolved choice.
function ui_immersion:open_hypnosis_effect_panel(view)
    if type(view) ~= "table" then
        view = self:get_directives_view(true)
    end
    if self._dir_roll ~= nil then
        self._dir_panel.deferred = view or true -- opens when the roll演出 ends
        return true
    end
    if self.chat_open then self:close_chat_input() end
    self._dir_point = nil
    local p = self._dir_panel
    p.entries = self:compute_effect_panel_entries(view)
    p.dismissed = false
    if not p.open then
        p.open = true
        p.opened_at = os.clock()
        self:acquire_directive_lock()
        -- the click that opened it must not also hit a row
        self._dir_pc_prev = true
        self._dir_last_fire = os.clock()
        self:log("Opened 催眠 choice panel")
    end
    self:ensure_directive_layer(os.clock(), true)
    self:render_effect_panel()
    return true
end

function ui_immersion:close_hypnosis_effect_panel(reason)
    local p = self._dir_panel
    local was = p.open or self._dir_point ~= nil
    p.open = false
    self._dir_point = nil
    self:release_directive_lock()
    self:render_effect_panel()
    self:render_point_mode()
    if was then
        self:log("Closed 催眠 choice panel (" .. tostring(reason) .. ")")
    end
end

function ui_immersion:is_hypnosis_effect_panel_open()
    return self._dir_panel.open == true
end

function ui_immersion:is_glass_point_mode()
    return self._dir_point ~= nil
end

function ui_immersion:render_effect_panel()
    local dl = self._dl
    if dl == nil then
        return
    end
    local e = dl.e
    local p = self._dir_panel
    local show = p.open == true
    local keep_frame = show or self._kiss_done ~= nil
    self:dl_vis(e.panel_bg, keep_frame and 0 or 1)
    self:dl_vis(e.choice_frame, keep_frame and 3 or 1)
    local movie = self.directive_movie
    self:sync_choice_motion(show or (movie and movie.intro and os.clock() - movie.started < 0.3))
    local selected, hovered
    for _, it in ipairs(p.entries) do
        if self._dir_hover == "effect:" .. it.effect then hovered = it end
        if not selected and it.enabled then selected = it end
    end
    local hint = hovered or selected
    local elapsed = os.clock() - (p.opened_at or 0)
    for index, it in ipairs(p.entries) do
        local box = e.effect[it.effect]
        local active = it.enabled and it == hint
        local style = not it.enabled and "disabled" or (active and "selected" or "normal")
        if box and show and style ~= box.style then
            box.enabled = it.enabled
            box.style = style
            if box.native then
                if is_valid(box.w) and (not box.hit or is_valid(box.hit)) then
                    -- Restore the Blueprint's default brush before applying hover to a new row.
                    if active then
                        safe_call(box.w, "SwitchButtonStyle", 2, false)
                    else
                        local nav_btn = safe_prop(box.w, "NavButton", nil)
                        local base_style = safe_prop(box.w, "Button Style", nil)
                        if is_valid(nav_btn) and base_style ~= nil then
                            safe_call(nav_btn, "SetStyle", base_style)
                        else
                            safe_call(box.w, "SwitchButtonStyle", 0, false)
                        end
                    end
                    safe_call(box.w, active and "SwitchTextColorToNavigated" or "SwitchTextColorToDefault")
                    local label = it.name
                    if not it.enabled then
                        label = label .. (it.reason == "本局已用过" and "（已用）" or "（互斥）")
                    end
                    safe_call(box.w, "SetText", make_ftext(label))
                    self:dl_set_opacity(box, it.enabled and 1 or 0.8)
                end
            else
                self:dl_set_bg(box, not it.enabled and DIR_COLORS.btn_off or (active and DIR_COLORS.crimson or DIR_COLORS.ink))
                self:dl_set_fg(box, it.enabled and DIR_COLORS.text or DIR_COLORS.text_off)
            end
        end
        if show then
            local t = math.min(1, math.max(0, (elapsed - (index - 1) * 0.045) / 0.19))
            if box.enter ~= t then
                box.enter = t
                safe_call(box.w, "SetRenderTranslation", { X = -32 * (1 - t)^3, Y = 0 })
            end
            self:dl_set_opacity(box, (it.enabled and 1 or 0.65) * t)
        end
        self:dl_vis(box, show and 3 or 1)
    end
end

function ui_immersion:render_point_mode()
    local dl = self._dl
    if dl == nil then
        return
    end
    local e = dl.e
    local active = self._dir_point ~= nil
    self:dl_vis(e.point_hint, active and 3 or 1)
    local avail = {}
    if active then
        for _, g in ipairs(self:directive_glass_infos(self._dir_view)) do
            if not g.consumed then
                avail[g.position] = true
            end
        end
    end
    local gp = active and self:get_glass_canvas_positions(os.clock()) or nil
    for _, pos in ipairs(DIR_POSITIONS) do
        local b = e.glass_btn and e.glass_btn[pos]
        if b ~= nil then
            if active and avail[pos] and gp and gp[pos] then
                self:dl_set_pos(b, gp[pos].x, gp[pos].y + 105)
                self:dl_set_bg(b, (self._dir_hover == b.id) and DIR_COLORS.btn_hover or DIR_COLORS.btn)
                self:dl_vis(b, 0)
            else
                self:dl_vis(b, 1)
            end
        end
    end
end

function ui_immersion:choose_hypnosis_effect_from_panel(effect)
    if not self._dir_panel.open or self:is_directive_movie_active() then return false end
    local view = self:get_directives_view(true)
    local entries = self:compute_effect_panel_entries(view)
    self._dir_panel.entries = entries
    local it = nil
    for _, x in ipairs(entries) do
        if x.effect == effect then
            it = x
        end
    end
    if it == nil then
        return false
    end
    if not it.enabled then
        self:show_system_toast(it.name .. "：" .. tostring(it.reason), "warn")
        return false
    end
    if effect == "force_glass" then
        -- ② 选这个: point at a glass on the table (input lock stays on)
        self._dir_panel.open = false
        self._dir_glass_pos = nil
        self._dir_point = { since = os.clock() }
        self._dir_pc_prev = true
        self._dir_last_fire = os.clock()
        self:render_effect_panel()
        self:render_point_mode()
        return true
    end
    local res = self:call_executor("human_choose_hypnosis_effect", effect, {})
    if res.ok == true then
        self:close_hypnosis_effect_panel("chosen " .. effect)
        return true
    end
    if res.error_code ~= "UI_NOT_READY" then
        self:show_system_toast(tostring(res.message or "这个效果现在用不了"), "warn")
    end
    return false
end

function ui_immersion:choose_force_glass_target(position)
    if self._dir_point == nil or DIR_POS_CN[tostring(position)] == nil then
        return false
    end
    local res = self:call_executor("human_choose_hypnosis_effect", "force_glass", { position = position })
    if res.ok == true then
        self:close_hypnosis_effect_panel("chosen force_glass " .. tostring(position))
        return true
    end
    if res.error_code ~= "UI_NOT_READY" then
        self:show_system_toast(tostring(res.message or "这只杯子不行"), "warn")
    end
    return false
end

-- ----------------------------------------------------------------------------
-- Human entry points (click / hotkeys)
-- ----------------------------------------------------------------------------

--- Native card press / H: play from the hand or reopen a pending choice.
function ui_immersion:action_play_hypnosis(source)
    if self:is_hand_check_open() then return false end
    if self:is_directive_movie_active() or (self.executor and self.executor.native_discard ~= nil)
        or (self.ipc and self.ipc:is_seat_mcp_active("player")) then return false end
    local view = self:get_directives_view(true)
    if not view or not view.enabled then return false end
    local hyp = hyp_of(view)
    if hyp ~= nil and hyp.pending_effect_choice == true then
        self:open_hypnosis_effect_panel(view)
        return true
    end
    if view.hypnosis_hand_phase ~= true then
        if view.phase == "goddess_shuffle_window" then
            self:show_system_toast("梵正在注视酒杯，请稍候", "info")
        end
        return false
    end
    local res = self:call_executor("human_play_hypnosis", nil)
    if res.ok == true then
        self:log("Hypnosis card played via " .. tostring(source or "?"))
        return true
    end
    if res.error_code ~= "UI_NOT_READY" then
        local msg = res.message
        if msg == nil or msg == "" then
            local s = self:compute_hypnosis_slot_state(view)
            msg = s.tooltip or "现在不能打出催眠卡"
        end
        self:show_system_toast(tostring(msg), "warn")
    end
    return false
end

--- Hotkey H (config.directives.hotkeys.hypnosis).
function ui_immersion:hotkey_play_hypnosis()
    if self:is_hand_check_open() then
        return false
    end
    if self.chat_open or self:is_any_page_open() or self:is_any_modal_open() then
        return false
    end
    if self._dir_panel.open or self._dir_point ~= nil or self._dir_roll ~= nil then
        return false
    end
    return self:action_play_hypnosis("hotkey")
end

function ui_immersion:has_directive_enter_action()
    if self:is_directive_movie_active() then return true end
    return not self.chat_open and not self:is_chat_input_closing()
        and self._locks.deal_counter ~= nil and deal_ui.counter_is_shown(self) == true
end

--- Enter outside the chat line handles the current overlay.
function ui_immersion:handle_directive_enter()
    if self:is_chat_input_closing() then return false end
    if self.directive_movie then
        self:finish_directive_movie(os.clock(), "skipped")
        return true
    end
    if self:is_directive_movie_active() then return true end
    if self.chat_open then
        return false
    end
    local now = os.clock()
    if (now - (self._dir_last_enter or -10.0)) < 0.25 then
        return false
    end
    if self._locks.deal_counter and deal_ui.counter_is_shown(self) then
        self._dir_last_enter = now
        return self:respond_deal_counter(true)
    end
    return false
end

--- Esc (after chat / settings pages): 点杯模式 → back to the panel; 还价 → 算了; panel → 收起.
function ui_immersion:handle_directive_escape()
    if self:is_chat_input_closing() then return false end
    if self:is_directive_movie_active() then return true end
    if self._dir_point ~= nil then
        self._dir_point = nil
        self:render_point_mode()
        self:open_hypnosis_effect_panel(self:get_directives_view(true))
        return true
    end
    if self._locks.deal_counter and self:respond_deal_counter(false) then
        return true
    end
    if self._dir_panel.open then
        self._dir_panel.dismissed = true
        self:close_hypnosis_effect_panel("dismissed")
        return true
    end
    return false
end

--- Chat line 「用催眠卡发送」: the only chat path that spends the card (contract §6.7: rolls first; success →
--- dialogue_only lands directly). Plain 发送 never calls this.
function ui_immersion:chat_send_with_hypnosis(text)
    local msg = trim(text)
    if msg == "" then
        return false
    end
    if utf8_len(msg) > DIR_TEXT_MAX then
        self:show_system_toast(string.format("最多 %d 字", DIR_TEXT_MAX), "warn")
        return false
    end
    if not self:can_send_chat_hypnosis(true) then return false end
    local res = self:call_executor("human_play_hypnosis", { direct_effect = "dialogue_only", text = msg })
    if res.ok ~= true then
        if res.error_code ~= "UI_NOT_READY" then
            self:show_system_toast(tostring(res.message or "现在不能打出催眠卡"), "warn")
        else
            self:show_system_toast("催眠卡还没准备好", "info")
        end
        return false
    end
    local target = self.chat_target
    if self.ipc and type(self.ipc.push_human_chat) == "function" then
        pcall(function() self.ipc:push_human_chat(msg, target) end)
    end
    self:log("Chat line sent with the 催眠 card: " .. msg)
    self:close_chat_input()
    if self:ui_cfg("echo_human_chat", true) ~= false then
        self:show_player_line(msg, { source = "human", target = target })
    end
    return true
end

function ui_immersion:can_send_chat_hypnosis(force)
    if not self.chat_open or self.chat_mode ~= "chat" or self:is_directive_movie_active()
        or self.ipc:is_seat_mcp_active("player") then return false end
    local view = self:get_directives_view(force)
    local slot = self:compute_hypnosis_slot_state(view)
    return slot.playable == true and not slot.pending_choice
end

function ui_immersion:refresh_chat_hypnosis_pill()
    local show = self:can_send_chat_hypnosis(false)
    if show == self._chat_hyp_shown then
        return
    end
    self._chat_hyp_shown = show
    if is_valid(self.chat_hyp_pill) then
        safe_call(self.chat_hyp_pill, "SetVisibility", show and 3 or 1)
    end
end

-- Chat-line hooks for deal input --------------------------------------------------------------

function ui_immersion:chat_mode_allows_empty_submit()
    return self.chat_mode == "deal" and self._deal.kind ~= "dialogue"
end

function ui_immersion:directive_chat_pill_text(mode)
    if mode == "deal" then
        return DIR_DEAL_PILL_CN[self._deal.kind]
    end
    return "对 " .. (CHAT_TARGET_CN[self.chat_target] or tostring(self.chat_target))
end

function ui_immersion:directive_chat_key_hint(mode)
    if mode == "deal" then
        return "点上方调价 · Enter 开价 · Esc 取消"
    end
end

function ui_immersion:directive_chat_hint_text(mode)
    if mode == "deal" then
        if self._deal.kind == "no_peek" then
            return "确认酒组前成交，她就不能偷看。只填价格也行。"
        end
        if self._deal.kind == "dare" then
            return "想加一句挑衅也行（可以不写）"
        end
        return "想听她说什么？引号里写原话"
    end
end

function ui_immersion:handle_directive_chat_commit(mode, msg, is_enter, is_cancel)
    if is_cancel then
        self:close_chat_input({ defer_lock_release_s = 0.18 })
        return
    end
    if not is_enter then
        return -- focus moves never close a directive line
    end
    if mode == "deal" then
        self:submit_deal_compose(msg)
        return
    end
    self:close_chat_input()
end

function ui_immersion:mask_deal_hand(hide)
    local deal = self._deal
    local ability = self.executor.active_abilities and self.executor.active_abilities.select_trick_card
    local hand = hide and safe_prop(ability, "WB Cards", nil) or nil
    if deal.hand and same_uobj(deal.hand, hand) then return end
    if deal.hand then
        safe_call(deal.hand, "SetRenderOpacity", deal.hand_opacity)
        deal.hand, deal.hand_opacity = nil, nil
    end
    if is_valid(hand) then
        deal.hand = hand
        deal.hand_opacity = safe_prop(hand, "RenderOpacity", 1)
        safe_call(hand, "SetRenderOpacity", 0)
    end
end

function ui_immersion:on_directive_chat_closed(prev_mode)
    if prev_mode == "deal" then
        self._deal.compose_table_gen = nil
        self:mask_deal_hand(false)
    end
    local submitted = self._dir_chat_submitted == true
    self._dir_chat_submitted = false
    if prev_mode == "deal" and not submitted and self._deal.stage == "compose" then
        self._deal.stage = nil
    end
end

--- While composing a deal, clicks on the bill's price / kind / cancel buttons (or bill area) must not pass through.
function ui_immersion:directive_chat_side_click(mx, my, now)
    if self.chat_mode ~= "deal" or self._dl == nil then
        return false
    end
    local cw, ch = self:get_canvas_size(now or os.clock())
    local e = self._dl.e
    local buttons = {
        e.deal_minus50, e.deal_minus, e.deal_plus, e.deal_plus50,
        e.deal_kind_dialogue, e.deal_kind_dare, e.deal_cancel,
    }
    for i = 1, #buttons do
        local b = buttons[i]
        if b ~= nil and b.vis == 0 and is_valid(b.hit or b.w) and rect_has(modal.layout_rect(b, cw, ch), mx, my) then
            self:on_directive_clicked(b.id)
            return true
        end
    end
    if e.bill_blocker ~= nil and e.bill_blocker.vis ~= 1
        and rect_has(modal.layout_rect(e.bill_blocker, cw, ch), mx, my) then
        return true
    end
    return false
end

-- ----------------------------------------------------------------------------
-- Click dispatch + polling
-- ----------------------------------------------------------------------------

function ui_immersion:on_directive_clicked(id)
    id = tostring(id or "")
    self:log("Directive UI click: " .. id)
    if id == "hc_back" then
        self:close_readonly_hand_check("back_button")
        return true
    end
    local handled = deal_ui.click(self, id)
    if handled ~= nil then return handled end
    if id:sub(1, 7) == "effect:" then
        return self:choose_hypnosis_effect_from_panel(id:sub(8))
    elseif id:sub(1, 6) == "glass:" then
        return self:choose_force_glass_target(id:sub(7))
    end
    return false
end

--- Entries currently clickable (priority order: readonly HandCheck > panel > 点杯 > table/HUD).
function ui_immersion:directive_clickables()
    local dl = self._dl
    local out = {}
    if dl == nil then
        return out
    end
    local e = dl.e
    local function add(b)
        if b ~= nil and b.layout ~= nil and b.layout.size ~= nil and (b.vis == 0 or b.vis == 3)
            and is_valid(b.hit or b.w) then
            out[#out + 1] = b
        end
    end
    if self._ro_hand_check_open then
        add(e.hc_back)
        return out
    end
    if self:is_hand_check_open() then
        return out
    end
    if (self.ipc and self.ipc:is_seat_mcp_active("player")) or self:is_directive_movie_active() then return out end
    if self._dir_panel.open then
        for _, eff in ipairs(DIR_EFFECTS) do
            add(e.effect and e.effect[eff])
        end
        return out
    end
    if self._dir_point ~= nil then
        for _, pos in ipairs(DIR_POSITIONS) do
            add(e.glass_btn and e.glass_btn[pos])
        end
        return out
    end
    add(e.deal_yes)
    add(e.deal_no)
    add(e.deal_btn)
    return out
end

function ui_immersion:poll_directive_input(now)
    local clickables = self:directive_clickables()
    if #clickables == 0 then
        if self._dir_hover ~= nil then
            self._dir_hover = nil
        end
        -- P4 修正：同步记录 PC 侧 LMB 状态，避免重新出现可点物时用陈旧的上升沿误触发一次点击
        self._dir_pc_prev = self:get_lmb_state()
        return
    end
    if self.chat_open or self.page_open or pure_battle_panel_open()
        or self:is_any_modal_open() or self:is_game_menu_open() then
        self._dir_pc_prev = true
        self._dir_hover = nil
        return
    end
    local pc_down, pc_edge = self:poll_lmb_edge(self._dir_pc_prev == true)
    self._dir_pc_prev = pc_down

    local cw, ch = self:get_canvas_size(now)
    local mx, my = self:get_mouse_canvas()
    local hovered = nil
    for _, b in ipairs(clickables) do
        local rect = modal.layout_rect(b, cw, ch)
        if rect and self._dir_point then
            -- Extend the label's click area upwards over the glass, leaving it visible.
            rect.y = rect.y - 210
            rect.h = rect.h + 210
        end
        if rect_has(rect, mx, my) then
            hovered = b
            break
        end
    end
    self._dir_hover = hovered and hovered.id or nil
    if pc_edge and hovered ~= nil and (now - (self._dir_last_fire or -10.0)) >= 0.25 then
        self._dir_last_fire = now
        local ok, err = pcall(function() self:on_directive_clicked(hovered.id) end)
        if not ok then
            self:log("Directive click '" .. tostring(hovered.id) .. "' error: " .. tostring(err))
        end
    end
end

local read_card_layout
local uobj_key

function ui_immersion:destroy_hand_check_preview_layer()
    local pv = self._hc_preview_layer
    if pv == nil then return end
    self._hc_preview_layer = nil
    if is_valid(pv.canvas) then safe_call(pv.canvas, "ClearChildren") end
    if is_valid(pv.host) then safe_call(pv.host, "RemoveFromParent") end
end

function ui_immersion:ensure_hand_check_preview_layer()
    local pv = self._hc_preview_layer
    if pv ~= nil and is_valid(pv.host) and is_valid(pv.canvas) then
        return pv
    end
    if pv ~= nil then
        self:destroy_hand_check_preview_layer()
    end
    local pc = self:get_cached_pc() or get_player_controller()
    local wbl = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
    local uw_cls = safe_static_find("/Script/UMG.UserWidget")
    if not (is_valid(pc) and is_valid(wbl) and is_valid(uw_cls)) then
        return nil
    end
    local ok_h, host = safe_call(wbl, "Create", pc, uw_cls, pc)
    if not ok_h or not is_valid(host) then
        return nil
    end
    local tree = safe_prop(host, "WidgetTree", nil)
    local outer = is_valid(tree) and tree or host
    local canvas = construct_umg_object("/Script/UMG.CanvasPanel", outer)
    if not is_valid(canvas) then
        safe_call(host, "RemoveFromParent")
        return nil
    end
    if is_valid(tree) then
        pcall(function() tree.RootWidget = canvas end)
    end
    local tip_layout = (self._dl and self._dl.e and self._dl.e.tip and self._dl.e.tip.layout)
        or { anchor = { X = 0.5, Y = 1 }, align = { X = 0.5, Y = 1 }, pos = { X = 0, Y = -10 }, size = { X = 984, Y = 234 } }
    local layer = { host = host, outer = outer, canvas = canvas, e = {} }
    layer.e.tip = dl_box(layer, "hc_tip", "", 21, DIR_COLORS.tip_bg, DIR_COLORS.card_fg, tip_layout)
    if layer.e.tip == nil then
        safe_call(canvas, "ClearChildren")
        safe_call(host, "RemoveFromParent")
        return nil
    end
    safe_call(host, "SetVisibility", 3) -- HitTestInvisible: never steal focus or block HandCheck mouse input
    local z = tonumber(self:ui_cfg("hand_check_preview_z_order", 50000)) or 50000
    if not safe_call(host, "AddToViewport", z) then
        safe_call(canvas, "ClearChildren")
        safe_call(host, "RemoveFromParent")
        return nil
    end
    layer.z_order = z
    self._hc_preview_layer = layer
    return layer
end

function ui_immersion:cleanup_hand_check_inline_preview(b)
    if not b or not b.hc_preview then return end
    local hp = b.hc_preview
    b.hc_preview = nil
    local par = hp.parent
    for _, key in ipairs({ "hand_tip", "hand_cost", "tip" }) do
        local entry = hp[key]
        local w = entry and (entry.hit or entry.w) or nil
        if is_valid(w) then
            if is_valid(par) then safe_call(par, "RemoveChild", w) end
            safe_call(w, "RemoveFromParent")
        end
    end
end

-- Use a separate instance of the game's hand description so its setup never
-- changes the selected native card, its text, or the focus/navigation bindings.
function ui_immersion:show_hypnosis_preview(state, original_override, opts)
    local dl = self._dl
    if not dl or not dl.e or type(state) ~= "table" then return end
    local e = dl.e
    local read_only = type(opts) == "table" and opts.read_only == true
    local above_hc = type(opts) == "table" and opts.above_hand_check == true
    local hc = type(opts) == "table" and opts.hand_check or nil
    local original = original_override
    if original == nil then
        local ability = self.executor and self.executor.active_abilities and self.executor.active_abilities.select_trick_card
        original = safe_prop(safe_prop(ability, "WB Cards", nil), "WB_CommonDialogue", nil)
    end
    local footer = state.footer or ""
    local tooltip = state.tooltip or ""
    if read_only and state.heading and state.main then
        local key = self:dir_hotkey_name("hypnosis")
        local cast_hint = key and ("点击或按 " .. key .. " 打出") or "点击打出"
        if state.playable then
            footer = footer:gsub(cast_hint:gsub("([%(%)%.%%%+%-%*%?%[%]%^%$])", "%%%1"), "仅供查看 · 出牌阶段可用")
        elseif not footer:find("仅供查看", 1, true) then
            footer = footer .. "　·　仅供查看"
        end
        tooltip = state.heading .. "\n" .. state.main .. "\n" .. footer
    end
    local preview = dl.preview
    if preview and preview.text == tooltip and preview.read_only == read_only and preview.above_hc == above_hc and
        (preview.original == original or same_uobj(preview.original, original)) then return end
    self:hide_hypnosis_preview()
    dl.preview = { text = tooltip, original = original, read_only = read_only, above_hc = above_hc }
    if is_valid(original) then
        dl.preview.opacity = safe_prop(original, "RenderOpacity", 1)
        safe_call(original, "SetRenderOpacity", 0)
    end

    -- HandCheck focus preview: render ABOVE UBCS_HandCheckWidget (never behind it on ZOrder=996 dl!)
    if above_hc then
        local b = self._hand_check
        local dlg_parent = nil
        local dlg_layout = nil
        if is_valid(original) and is_valid(hc) then
            local ok_p, par = safe_call(original, "GetParent")
            if ok_p and is_valid(par) then
                local info = read_card_layout(original)
                if info and info.is_canvas then
                    dlg_parent = par
                    dlg_layout = info
                end
            end
        end

        -- Strategy 1 (Primary): mount our separate WB_CommonDialogue_C + cost text directly inside hc's root CanvasPanel
        -- at ZOrder > max(DialogueZOrder, CardAreaZOrder, HelpNavZOrder), mirroring native hc.Dialogue's exact slot.
        if is_valid(dlg_parent) and dlg_layout and b and same_uobj(b.widget, hc) then
            local base_z = math.max(
                tonumber(safe_prop(hc, "DialogueZOrder", 0)) or 0,
                tonumber(safe_prop(hc, "CardAreaZOrder", 0)) or 0,
                tonumber(safe_prop(hc, "HelpNavZOrder", 0)) or 0,
                tonumber(dlg_layout.z) or 0
            )
            local tip_z = base_z + 50
            local cost_z = tip_z + 1
            local hp = b.hc_preview
            if hp == nil or not same_uobj(hp.parent, dlg_parent) then
                self:cleanup_hand_check_inline_preview(b)
                local hc_tree = safe_prop(hc, "WidgetTree", nil)
                hp = { parent = dlg_parent, outer = is_valid(hc_tree) and hc_tree or dlg_parent, canvas = dlg_parent }
                b.hc_preview = hp
            end
            local function apply_dlg_slot(slot, z_val)
                if not is_valid(slot) then return end
                if dlg_layout.anchors then safe_call(slot, "SetAnchors", dlg_layout.anchors) end
                if dlg_layout.ax and dlg_layout.ay then safe_call(slot, "SetAlignment", { X = dlg_layout.ax, Y = dlg_layout.ay }) end
                if dlg_layout.px and dlg_layout.py then safe_call(slot, "SetPosition", { X = dlg_layout.px, Y = dlg_layout.py }) end
                if dlg_layout.auto_size ~= nil then safe_call(slot, "SetAutoSize", dlg_layout.auto_size) end
                if dlg_layout.sx and dlg_layout.sy and dlg_layout.auto_size ~= true then
                    safe_call(slot, "SetSize", { X = dlg_layout.sx, Y = dlg_layout.sy })
                end
                safe_call(slot, "SetZOrder", z_val)
            end

            local rendered_native = false
            if not hp.hand_tip and not state.pending_choice then
                local cls = safe_static_find("/Game/Bacchus/Art/UI/Common/WB_CommonDialogue.WB_CommonDialogue_C")
                if is_valid(cls) then
                    local pc = self:get_cached_pc()
                    local library = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
                    local ok_c, widget = safe_call(library, "Create", pc, cls, pc)
                    if ok_c and is_valid(widget) then
                        local ok_a, slot = safe_call(dlg_parent, "AddChildToCanvas", widget)
                        if not ok_a then ok_a, slot = safe_call(dlg_parent, "AddChild", widget) end
                        if ok_a then
                            if not is_valid(slot) then slot = safe_prop(widget, "Slot", nil) end
                            apply_dlg_slot(slot, tip_z)
                            hp.hand_tip = { w = widget, slot = slot }
                        else
                            safe_call(widget, "RemoveFromParent")
                        end
                    end
                end
            end
            if hp.hand_tip and is_valid(hp.hand_tip.w) and not state.pending_choice then
                local widget = hp.hand_tip.w
                local ok_m = safe_call(widget, "Change Manual", not state.playable, true,
                    make_ftext("酒诡"), make_ftext(state.heading), make_ftext(state.main), make_ftext(""))
                if ok_m then
                    if is_valid(hp.hand_tip.slot) then safe_call(hp.hand_tip.slot, "SetZOrder", tip_z) end
                    safe_call(widget, "SetRenderOpacity", 1.0)
                    self:dl_vis(hp.hand_tip, 3)
                    safe_call(widget, "Request In")
                    safe_call(safe_prop(widget, "WidgetSwitcher_Bottom", nil), "SetVisibility", 2)
                    if not hp.hand_cost or not is_valid(hp.hand_cost.w) then
                        local anchor_pt = { X = 0.5, Y = 1 }
                        local cost_pos = { X = 0, Y = -44 }
                        if dlg_layout.anchors and dlg_layout.anchors.Minimum and dlg_layout.anchors.Maximum
                            and math.abs((dlg_layout.anchors.Minimum.X or 0) - (dlg_layout.anchors.Maximum.X or 0)) < 0.01
                            and math.abs((dlg_layout.anchors.Minimum.Y or 0) - (dlg_layout.anchors.Maximum.Y or 0)) < 0.01 then
                            anchor_pt = { X = dlg_layout.anchors.Minimum.X, Y = dlg_layout.anchors.Minimum.Y }
                            cost_pos = { X = dlg_layout.px or 0, Y = (dlg_layout.py or -10) - 34 }
                        end
                        hp.hand_cost = dl_text(hp, "", 18, DIR_COLORS.text, {
                            anchor = anchor_pt, align = { X = 0.5, Y = 0.5 }, pos = cost_pos,
                        })
                    end
                    if hp.hand_cost and is_valid(hp.hand_cost.slot) then
                        safe_call(hp.hand_cost.slot, "SetZOrder", cost_z)
                    end
                    if hp.hand_cost and is_valid(hp.hand_cost.w) then
                        safe_call(hp.hand_cost.w, "SetRenderOpacity", 1.0)
                    end
                    self:dl_set_text(hp.hand_cost, footer)
                    self:dl_set_fg(hp.hand_cost, state.playable and DIR_COLORS.text or DIR_COLORS.failure)
                    self:dl_vis(hp.hand_cost, 3)
                    self:dl_vis(hp.tip, 1)
                    rendered_native = true
                else
                    self:dl_vis(hp.hand_tip, 1)
                    self:dl_vis(hp.hand_cost, 1)
                end
            end
            if not rendered_native then
                if not hp.tip or not is_valid(hp.tip.w) then
                    local fb_layout = {
                        anchor = (dlg_layout.anchors and dlg_layout.anchors.Minimum) or { X = 0.5, Y = 1 },
                        align = { X = dlg_layout.ax or 0.5, Y = dlg_layout.ay or 1 },
                        pos = { X = dlg_layout.px or 0, Y = dlg_layout.py or -10 },
                        size = { X = dlg_layout.sx or 984, Y = dlg_layout.sy or 234 },
                    }
                    hp.tip = dl_box(hp, "hc_inline_tip", "", 21, DIR_COLORS.tip_bg, DIR_COLORS.card_fg, fb_layout)
                    if hp.tip and is_valid(hp.tip.slot) then
                        apply_dlg_slot(hp.tip.slot, tip_z)
                    end
                end
                if hp.tip and is_valid(hp.tip.slot) then safe_call(hp.tip.slot, "SetZOrder", tip_z) end
                self:dl_set_text(hp.tip, tooltip)
                self:dl_vis(hp.tip, 3)
            end
            local hc_key = uobj_key(hc)
            if self._hc_preview_diag_for ~= hc_key then
                self._hc_preview_diag_for = hc_key
                self:log(string.format(
                    "[HandCheckPreviewDiag] mode=hc_canvas parent=%s z=%d/%d dlg_pos=(%s,%s) dlg_sz=(%s,%s) native_dlg=%s",
                    obj_class_name(dlg_parent), tip_z, cost_z,
                    tostring(dlg_layout.px or "-"), tostring(dlg_layout.py or "-"),
                    tostring(dlg_layout.sx or "-"), tostring(dlg_layout.sy or "-"),
                    tostring(rendered_native)
                ))
            end
            return
        end

        -- Strategy 2 (Fallback): dedicated high-ZOrder viewport overlay (ZOrder=50000) above UBCS_HandCheckWidget.
        local pv = self:ensure_hand_check_preview_layer()
        if pv ~= nil then
            local pe = pv.e
            local rendered_native = false
            if not pe.hand_tip and not state.pending_choice then
                local cls = safe_static_find("/Game/Bacchus/Art/UI/Common/WB_CommonDialogue.WB_CommonDialogue_C")
                if is_valid(cls) then
                    local pc = self:get_cached_pc()
                    local library = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
                    local ok_c, widget = safe_call(library, "Create", pc, cls, pc)
                    if ok_c and is_valid(widget) then
                        pe.hand_tip = { w = widget, slot = place_on_canvas(pv.canvas, widget, pe.tip.layout) }
                    end
                end
            end
            if pe.hand_tip and is_valid(pe.hand_tip.w) and not state.pending_choice then
                local widget = pe.hand_tip.w
                local ok_m = safe_call(widget, "Change Manual", not state.playable, true,
                    make_ftext("酒诡"), make_ftext(state.heading), make_ftext(state.main), make_ftext(""))
                if ok_m then
                    safe_call(widget, "SetRenderOpacity", 1.0)
                    self:dl_vis(pe.hand_tip, 3)
                    safe_call(widget, "Request In")
                    safe_call(safe_prop(widget, "WidgetSwitcher_Bottom", nil), "SetVisibility", 2)
                    if not pe.hand_cost then
                        pe.hand_cost = dl_text(pv, "", 18, DIR_COLORS.text, {
                            anchor = { X = 0.5, Y = 1 }, align = { X = 0.5, Y = 0.5 }, pos = { X = 0, Y = -44 },
                        })
                    end
                    self:dl_set_text(pe.hand_cost, footer)
                    self:dl_set_fg(pe.hand_cost, state.playable and DIR_COLORS.text or DIR_COLORS.failure)
                    self:dl_vis(pe.hand_cost, 3)
                    self:dl_vis(pe.tip, 1)
                    rendered_native = true
                else
                    self:dl_vis(pe.hand_tip, 1)
                    self:dl_vis(pe.hand_cost, 1)
                end
            end
            if not rendered_native then
                self:dl_set_text(pe.tip, tooltip)
                self:dl_vis(pe.tip, 3)
            end
            local hc_key = uobj_key(hc)
            if self._hc_preview_diag_for ~= hc_key then
                self._hc_preview_diag_for = hc_key
                self:log(string.format(
                    "[HandCheckPreviewDiag] mode=viewport_overlay z=%d native_dlg=%s",
                    tonumber(pv.z_order) or 50000, tostring(rendered_native)
                ))
            end
            return
        end
    end

    if not e.hand_tip and not state.pending_choice then
        local cls = safe_static_find("/Game/Bacchus/Art/UI/Common/WB_CommonDialogue.WB_CommonDialogue_C")
        if is_valid(cls) then
            local pc = self:get_cached_pc()
            local library = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
            local ok, widget = safe_call(library, "Create", pc, cls, pc)
            if ok and is_valid(widget) then
                e.hand_tip = { w = widget, slot = place_on_canvas(dl.canvas, widget, e.tip.layout) }
            end
        end
    end
    if e.hand_tip and is_valid(e.hand_tip.w) and not state.pending_choice then
        local widget = e.hand_tip.w
        local ok = safe_call(widget, "Change Manual", not state.playable, true,
            make_ftext("酒诡"), make_ftext(state.heading), make_ftext(state.main), make_ftext(""))
        if ok then
            self:dl_vis(e.hand_tip, 3)
            safe_call(widget, "Request In")
            -- Change Manual keeps the native asset's empty cost row. Preserve its space,
            -- then draw the live requirement, tax and action hint together.
            safe_call(safe_prop(widget, "WidgetSwitcher_Bottom", nil), "SetVisibility", 2)
            if not e.hand_cost then
                e.hand_cost = dl_text(dl, "", 18, DIR_COLORS.text, {
                    anchor = { X = 0.5, Y = 1 }, align = { X = 0.5, Y = 0.5 }, pos = { X = 0, Y = -44 },
                })
            end
            self:dl_set_text(e.hand_cost, footer)
            self:dl_set_fg(e.hand_cost, state.playable and DIR_COLORS.text or DIR_COLORS.failure)
            self:dl_vis(e.hand_cost, 3)
            return
        end
        self:dl_vis(e.hand_tip, 1)
    end
    self:dl_set_text(e.tip, tooltip)
    self:dl_vis(e.tip, 3)
end

function ui_immersion:hide_hypnosis_preview()
    local dl = self._dl
    if dl and dl.preview then
        local preview = dl.preview
        dl.preview = nil
        if is_valid(preview.original) then
            safe_call(preview.original, "SetRenderOpacity", preview.opacity)
        end
    end
    if dl and dl.e then
        self:dl_vis(dl.e.hand_tip, 1)
        self:dl_vis(dl.e.hand_cost, 1)
        self:dl_vis(dl.e.tip, 1)
    end
    local pv = self._hc_preview_layer
    if pv and pv.e then
        self:dl_vis(pv.e.hand_tip, 1)
        self:dl_vis(pv.e.hand_cost, 1)
        self:dl_vis(pv.e.tip, 1)
    end
    local b = self._hand_check
    if b and b.hc_preview then
        self:dl_vis(b.hc_preview.hand_tip, 1)
        self:dl_vis(b.hc_preview.hand_cost, 1)
        self:dl_vis(b.hc_preview.tip, 1)
    end
end

-- The game owns the fan, focus and navigation. The display asset cannot cast
-- a native skill, and is selectable for discard through its hand widget.
local HAND_CARD_PRESSED = "/Game/Bacchus/Art/UI/MainGame/BeforeStart/WB_MainGame_SkillCard.WB_MainGame_SkillCard_C:Pressed"

uobj_key = function(obj)
    if not is_valid(obj) then return "nil" end
    local ok_a, addr = pcall(function() return obj:GetAddress() end)
    if ok_a and addr ~= nil then return tostring(addr) end
    return tostring(obj)
end

local function active_hand_page(hand)
    if not is_valid(hand) then return nil end
    local ok, page = safe_call(safe_prop(hand, "WidgetSwitcher", nil), "GetActiveWidget")
    if ok and is_valid(page) then return page end
end

local function displayed_cards(page, omit)
    if not is_valid(page) then return nil end
    local ok_n, count = safe_call(page, "GetChildrenCount")
    if not ok_n or type(count) ~= "number" then return nil end
    local items = {}
    for i = 0, count - 1 do
        local ok_c, child = safe_call(page, "GetChildAt", i)
        local item = (ok_c and is_valid(child)) and safe_prop(child, "SkillData", nil) or nil
        if not is_valid(item) then return nil end -- native hand is still being populated
        if not same_uobj(item, omit) then items[#items + 1] = item end
    end
    return items
end

--- Read-only unified hand order (native items followed by directives.mod_hand) + lightweight signature.
--- NEVER mutates CurrentSkillItems, BaseHandLimit, or save data.
function ui_immersion:get_unified_hand_order(view, native_items_override)
    local native_items = native_items_override
    if native_items == nil then
        local prog = safe_find_first("BCS_PlayerProgressSubsystem")
        native_items = is_valid(prog) and (state_reader:read_native_hand_items(prog) or {}) or {}
    end
    local mod_cards = {}
    if self:hypnosis_card_held(view) then
        local hyp = hyp_of(view)
        local mh = hyp and tbl(hyp.mod_hand) or nil
        if mh ~= nil then
            for i = 1, #mh do
                if type(mh[i]) == "table" then
                    mod_cards[#mod_cards + 1] = mh[i]
                end
            end
        end
    end
    -- Structural hand-order signature ONLY (native item identities + mod_hand card IDs/order).
    -- Dynamic fields (playable/chance/tax/reason) update tint & preview in place without rebuilding cards!
    local parts = { "N=" .. tostring(#native_items) }
    for i = 1, #native_items do
        parts[#parts + 1] = uobj_key(native_items[i])
    end
    parts[#parts + 1] = "M=" .. tostring(#mod_cards)
    for i = 1, #mod_cards do
        parts[#parts + 1] = tostring(mod_cards[i].id or "")
    end
    return native_items, mod_cards, table.concat(parts, ";")
end

function ui_immersion:detach_hypnosis_card()
    if self._hand_check == nil and not self._ro_hand_check_open then
        self:hide_hypnosis_preview()
    end
    local binding = self._hyp_hand
    if not binding then return end
    self._hyp_hand = nil
    if not is_valid(binding.hand) then return end
    local page = active_hand_page(binding.hand)
    if not page or not same_uobj(page, binding.page) then return end
    local visible, shown = safe_call(binding.hand, "IsVisible")
    if visible and shown == false then return end
    local ok_n, count = safe_call(page, "GetChildrenCount")
    local items = displayed_cards(page, binding.asset)
    if items and ok_n and type(count) == "number" and #items < count then
        local ok, err = safe_call(binding.hand, "SyncHandCards", items)
        if not ok then self:log("Native hand restore failed: " .. tostring(err)) end
    end
end

function ui_immersion:press_hypnosis_card(card)
    if not is_valid(card) then return end
    -- Read-only HandCheck guard: clicking a hypnosis card in HandCheck NEVER casts or triggers native cards.
    if self:is_hand_check_open() then
        local hc = self._hand_check
        if hc and hc.mod_cards then
            for _, mc in ipairs(hc.mod_cards) do
                if same_uobj(card, mc) then
                    safe_call(card, "StopAnimation", safe_prop(card, "Error", nil))
                    return
                end
            end
        end
        return
    end
    local binding = self._hyp_hand
    if (self.executor and self.executor.native_discard) or not binding or not is_valid(binding.hand)
        or not same_uobj(card, binding.card)
        or not same_uobj(safe_prop(card, "SkillData", nil), binding.asset)
        or not same_uobj(active_hand_page(binding.hand), binding.page) or self.chat_open
        or self:is_any_page_open() or self:is_any_modal_open()
        or (self.ipc and self.ipc:is_seat_mcp_active("player")) then return end
    -- The display asset cannot activate a game skill. Replace its denied press with
    -- the same action as H, leaving the native error animation for blocked casts.
    if self:action_play_hypnosis("native_card") then
        safe_call(card, "StopAnimation", safe_prop(card, "Error", nil))
        self:hide_hypnosis_preview()
        self._dir_view_at = -10.0
    end
end

function ui_immersion:hypnosis_icon()
    if self.heart_skin then
        return self:load_directive_texture("heart", "assets/hypnosis-heart.png")
    end
    return self:load_directive_texture("card", self:dir_cfg().card_texture)
end

function ui_immersion:toggle_hypnosis_skin()
    self.heart_skin = not self.heart_skin
    local file, err = io.open(self.skin_path, "w")
    if file then
        local written
        written, err = file:write(self.heart_skin and "heart" or "original")
        file:close()
    end
    if err then self:show_system_toast("无法保存催眠卡皮肤：" .. err, "warn") end
    self:stop_card_motion()
    if is_valid(self._hyp_asset) then
        local icon = self:hypnosis_icon()
        if is_valid(icon) then self._hyp_asset.Icon = icon end
    end
end

function ui_immersion:stop_card_motion()
    local motion = self._card_motion
    if not motion then return end
    if is_valid(motion.player) then safe_call(motion.player, "Close") end
    self._card_motion = nil
end

-- SkillData.Icon requires UTexture2D. Only the visible UImage gets the looping video.
function ui_immersion:sync_card_motion(card)
    local img = safe_prop(card, "Image", nil)
    if not is_valid(img) then
        self:stop_card_motion()
        return
    end
    local motion = self._card_motion
    if not motion then
        motion = {}
        self._card_motion = motion
        if self.heart_skin then
            local player, texture = make_movie_surface(self._dl.host)
            if is_valid(player) then
                local ok, opened = safe_call(player, "OpenFile", self:resolve_mod_asset_path("assets/hypnosis-heart.mp4"))
                if ok and opened then
                    motion.player, motion.texture = player, texture
                    safe_call(player, "SetLooping", true)
                else
                    safe_call(player, "Close")
                    self:log("Hypnosis heart: cannot open movie")
                end
            end
        end
    end
    if not same_uobj(motion.img, img) then
        motion.img = img
        motion.bound = false
        safe_call(img, "SetBrushFromTexture", self._hyp_asset.Icon, false)
    end
    if motion.bound or not is_valid(motion.player) then return end
    local _, playing = safe_call(motion.player, "IsPlaying")
    local ok, width = safe_call(motion.texture, "GetWidth")
    if playing and ok and width > 2 then
        safe_call(motion.player, "SetLooping", true)
        motion.bound = safe_call(img, "SetBrushResourceObject", motion.texture)
        if motion.bound then self:log("Hypnosis heart: playing " .. tostring(width)) end
    end
end

function ui_immersion:hypnosis_display_asset()
    local min_alcohol = self._dir_slot_state and self._dir_slot_state.min_alcohol or nil
    if is_valid(self._hyp_asset) then
        if min_alcohol then pcall(function() self._hyp_asset.RequiredAlcohol = min_alcohol end) end
        return self._hyp_asset
    end
    if not self._dl or not is_valid(self._dl.host) then return nil end
    local texture = self:hypnosis_icon()
    if not is_valid(texture) then return end
    local asset = construct_umg_object("/Script/Bacchus.BCS_SkillItemDataAsset", self._dl.host)
    if not is_valid(asset) then return end
    pcall(function()
        asset.ItemName = make_ftext("催眠")
        if min_alcohol then asset.RequiredAlcohol = min_alcohol end
        asset.Icon = texture
        asset.bIsEnabled = true
        asset.bCanSelect = false
    end)
    self._hyp_asset = asset
    return asset
end

-- Share the game's draw row, flip and flight without entering its award delegate.
-- Only native cards are committed to PlayerProgress by On Drawed.
function ui_immersion:tick_hypnosis_draw(ability)
    if not is_valid(ability) then return end
    local row = safe_prop(safe_prop(ability, "WB DrawCard", nil), "HorizontalBox_Card", nil)
    local hand = safe_prop(ability, "WB Cards", nil)
    local ok_rc, rcount = safe_call(row, "GetChildrenCount")
    if not is_valid(row) or not is_valid(hand) or not ok_rc or (tonumber(rcount) or 0) == 0 then return end
    local draw = self._hyp_draw
    if draw and (not is_valid(draw.card) or not is_valid(draw.sibling)) then
        self._hyp_draw = nil
        draw = nil
    end
    if not draw then
        local asset = self:hypnosis_display_asset()
        if not is_valid(asset) then return end
        local ok_sib, sibling = safe_call(row, "GetChildAt", 0)
        if not ok_sib or not is_valid(sibling) then return end
        local library = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
        local pc = self:get_cached_pc()
        local ok_cls, sib_cls = pcall(function() return sibling:GetClass() end)
        if not (is_valid(library) and is_valid(pc) and ok_cls and is_valid(sib_cls)) then return end
        local ok_cr, card = safe_call(library, "Create", pc, sib_cls, pc)
        if not ok_cr or not is_valid(card) then return end
        pcall(function() card["Skill Data"] = asset end)
        local ok_sl, slot = safe_call(row, "AddChildToHorizontalBox", card)
        if not ok_sl then
            safe_call(card, "RemoveFromParent")
            return
        end
        if is_valid(slot) then
            apply_slot(slot, snapshot_slot(sibling))
        end
        safe_call(safe_prop(card, "Image", nil), "SetBrushFromTexture", safe_prop(asset, "Icon", nil), false)
        safe_call(card, "SetRenderOpacity", 0)
        draw = { card = card, sibling = sibling }
        self._hyp_draw = draw
    end
    local card, sibling = draw.card, draw.sibling
    local ok_f, flip_playing = safe_call(sibling, "IsAnimationPlaying", safe_prop(sibling, "ChangeToCard", nil))
    if not draw.flipped and ok_f and flip_playing == true then
        draw.flipped = true
        safe_call(card, "SetRenderOpacity", 1)
        safe_call(card, "Change To Card")
        safe_call(safe_prop(card, "Image", nil), "SetBrushFromTexture", safe_prop(self._hyp_asset, "Icon", nil), false)
    end
    local ok_d, draw_playing = safe_call(sibling, "IsAnimationPlaying", safe_prop(sibling, "Draw", nil))
    local ok_cd, card_draw_playing = safe_call(card, "IsAnimationPlaying", safe_prop(card, "Draw", nil))
    if not draw.flying and ok_d and draw_playing == true then
        draw.flying = true
        safe_call(card, "SetRenderOpacity", 1)
        safe_call(card, "PlayAnimation", safe_prop(card, "Draw", nil), 0, 1, 0, 1, false)
        self:show_hypnosis_received()
    elseif draw.flying and not draw.landed and (not ok_cd or card_draw_playing ~= true) then
        draw.landed = true
        safe_call(card, "SetVisibility", 2)
        if is_valid(self._hyp_asset) then
            safe_call(hand, "Add Card", self._hyp_asset)
        end
        self:log("Hypnosis joined native draw hand")
    end
end

function ui_immersion:show_hypnosis_received()
    if not self._hyp_reward then return end
    local source = self._hyp_reward
    self._hyp_reward = nil
    local hint = (self.ipc and self.ipc:is_seat_mcp_active("player")) and "已加入手牌" or "出牌时选中它查看效果"
    self:show_system_toast(source .. " · " .. hint, "info")
end

function ui_immersion:sync_hypnosis_card(hand, view)
    local page = active_hand_page(hand)
    if not page then return end
    local binding = self._hyp_hand
    local asset = self:hypnosis_display_asset()
    if not is_valid(asset) then return end
    local items = displayed_cards(page, asset)
    if not items then return end
    local _, _, sig = self:get_unified_hand_order(view, items)
    local ok_n, count = safe_call(page, "GetChildrenCount")
    if binding and is_valid(binding.hand) and same_uobj(binding.hand, hand)
        and is_valid(binding.page) and same_uobj(binding.page, page)
        and is_valid(binding.card) and binding.sig == sig
        and ok_n and type(count) == "number" and count == #items + 1 then
        local ok_last, last_card = safe_call(page, "GetChildAt", count - 1)
        if ok_last and same_uobj(last_card, binding.card)
            and same_uobj(safe_prop(binding.card, "SkillData", nil), binding.asset) then
            return binding.card
        end
    end
    if binding then
        self:hide_hypnosis_preview()
        self._hyp_hand = nil
    end
    if self.executor and type(self.executor.register_hook_once) == "function" then
        if not self.executor:register_hook_once(HAND_CARD_PRESSED, function(ctx)
            self:press_hypnosis_card(ctx and ctx:get())
        end) then return end
    end
    items[#items + 1] = asset
    local ok, err = safe_call(hand, "SyncHandCards", items)
    if not ok then
        self:log_throttled("hyp_hand", "Native hand sync failed: " .. tostring(err), 10)
        return
    end
    page = active_hand_page(hand)
    local ok_n2, count2 = safe_call(page, "GetChildrenCount")
    if not page or not ok_n2 or count2 ~= #items then return end
    local ok_c, card = safe_call(page, "GetChildAt", #items - 1)
    if not ok_c or not is_valid(card) or not same_uobj(safe_prop(card, "SkillData", nil), asset) then return end
    self._hyp_hand = { hand = hand, page = page, card = card, asset = asset, sig = sig }
    return card
end

-- ----------------------------------------------------------------------------
-- Independent HandCheck View (UBCS_StatusCheckSubsystem / UBCS_HandCheckWidget)
-- Read-only binding: reuses unified hand order (native + mod_hand) without mutating
-- CurrentSkillItems, BaseHandLimit, or save data. Refreshes ONLY on widget instance
-- change or hand-order change (never rebuilds every frame).
-- ----------------------------------------------------------------------------

function ui_immersion:get_cached_status_sub(now)
    if is_valid(self._cached_status_sub) then
        return self._cached_status_sub
    end
    now = now or os.clock()
    if (now - (self._last_status_sub_scan or -10.0)) < 0.25 then
        return nil
    end
    self._last_status_sub_scan = now
    self._cached_status_sub = safe_find_first("BCS_StatusCheckSubsystem")
    return is_valid(self._cached_status_sub) and self._cached_status_sub or nil
end

function ui_immersion:find_active_hand_check_widget(status_sub)
    local sub = is_valid(status_sub) and status_sub or self:get_cached_status_sub()
    if is_valid(sub) then
        local ok_o, is_open = safe_call(sub, "IsStatusCheckOpen")
        if ok_o and is_open == false then
            return nil
        end
        local screen = safe_prop(sub, "Screen", nil)
        if is_valid(screen) and widget_is_shown(screen) then
            local card_area = safe_prop(screen, "CardArea", nil)
            if is_valid(card_area) then
                return screen
            end
        end
    end
    local direct = safe_find_first("BCS_HandCheckWidget")
    if is_valid(direct) and widget_is_shown(direct) and is_valid(safe_prop(direct, "CardArea", nil)) then
        return direct
    end
    return nil
end

function ui_immersion:is_hand_check_open()
    if self._ro_hand_check_open == true then
        return true
    end
    if self._hand_check ~= nil and is_valid(self._hand_check.widget) and widget_is_shown(self._hand_check.widget) then
        return true
    end
    return self:find_active_hand_check_widget() ~= nil
end

function ui_immersion:restore_hand_check_button()
    local ov = self._hc_btn_override
    if ov == nil then return end
    self._hc_btn_override = nil
    if is_valid(ov.open_btn) then
        safe_call(ov.open_btn, "SetIsEnabled", ov.was_enabled == true)
    end
end

local function hc_nav_target(w)
    if not is_valid(w) then return nil end
    local nb = safe_prop(w, "NavButton", nil)
    if is_valid(nb) then return nb end
    return w
end

-- Wire explicit Slate/UINav directional navigation on both a UUINavComponent and its inner NavButton.
-- EUINavigation: 0=Left, 1=Right, 2=Up, 3=Down
local function wire_hc_nav(from_w, dir, to_w)
    if not (is_valid(from_w) and is_valid(to_w)) then return end
    local target = hc_nav_target(to_w)
    safe_call(from_w, "SetNavigationRuleExplicit", dir, target)
    local nb = safe_prop(from_w, "NavButton", nil)
    if is_valid(nb) and not same_uobj(nb, from_w) then
        safe_call(nb, "SetNavigationRuleExplicit", dir, target)
    end
end

read_card_layout = function(card)
    local info = { is_canvas = false, tx = 0, ty = 0, rt_angle = 0, scx = 1, scy = 1 }
    if not is_valid(card) then return info end
    local slot = safe_prop(card, "Slot", nil)
    if is_valid(slot) then
        info.slot_cls = obj_class_name(slot)
        local ok_p, pos = safe_call(slot, "GetPosition")
        if ok_p and pos ~= nil then
            local px, py = vec_xy(pos)
            if px ~= nil and py ~= nil then
                info.is_canvas = true
                info.px, info.py = px, py
                local ok_sz, sz = safe_call(slot, "GetSize")
                info.sx, info.sy = vec_xy(ok_sz and sz or nil)
                local ok_al, al = safe_call(slot, "GetAlignment")
                info.ax, info.ay = vec_xy(ok_al and al or nil)
                local ok_as, asz = safe_call(slot, "GetAutoSize")
                if ok_as and type(asz) == "boolean" then info.auto_size = asz end
                local ok_z, z = safe_call(slot, "GetZOrder")
                if ok_z and type(z) == "number" then info.z = z end
                local ok_an, an = safe_call(slot, "GetAnchors")
                if ok_an and an ~= nil then
                    local ok_a, anchors = pcall(function()
                        return {
                            Minimum = { X = tonumber(an.Minimum.X) or 0, Y = tonumber(an.Minimum.Y) or 0 },
                            Maximum = { X = tonumber(an.Maximum.X) or 0, Y = tonumber(an.Maximum.Y) or 0 },
                        }
                    end)
                    if ok_a then info.anchors = anchors end
                end
            end
        end
    end
    local rt = safe_prop(card, "RenderTransform", nil)
    if rt ~= nil then
        pcall(function()
            local tx, ty = vec_xy(rt.Translation)
            if tx and ty then info.tx, info.ty = tx, ty end
            if type(rt.Angle) == "number" then info.rt_angle = rt.Angle end
            local scx, scy = vec_xy(rt.Scale)
            if scx and scy and scx > 0 and scy > 0 then info.scx, info.scy = scx, scy end
        end)
    end
    local bp_ang = tonumber(safe_prop(card, "Angle", nil))
    if bp_ang ~= nil then info.bp_angle = bp_ang end
    local itx, ity = vec_xy(safe_prop(card, "Init Translation", nil))
    if itx ~= nil and ity ~= nil then info.itx, info.ity = itx, ity end
    return info
end

local function resolve_hand_check_panel(hc, mod_set)
    local card_area = safe_prop(hc, "CardArea", nil)
    if not is_valid(card_area) then
        return nil, nil
    end
    -- 1. Prefer the exact direct parent panel of native hc.Cards (handles WidgetSwitcher -> CanvasPanel/HorizontalBox/Overlay
    --    and even nested UserWidget/SizeBox wrappers automatically!).
    local hc_cards = safe_prop(hc, "Cards", nil)
    if hc_cards ~= nil then
        local arr = state_reader.safe_tarray(hc_cards)
        for i = 1, #arr do
            local c = arr[i]
            if is_valid(c) and not (mod_set and mod_set[uobj_key(c)]) then
                local ok_p, par = safe_call(c, "GetParent")
                if ok_p and is_valid(par) then
                    local ok_cn, _ = safe_call(par, "GetChildrenCount")
                    if ok_cn then
                        return par, card_area
                    end
                end
            end
        end
    end
    -- 2. Unwrap UWidgetSwitcher (or any container exposing GetActiveWidget) to its active page panel.
    local ok_aw, active = safe_call(card_area, "GetActiveWidget")
    if ok_aw and is_valid(active) then
        local ok_cn, _ = safe_call(active, "GetChildrenCount")
        if ok_cn then
            return active, card_area
        end
    end
    -- 3. Direct panel (CanvasPanel / HorizontalBox / Overlay).
    return card_area, card_area
end

local function compute_hand_check_fan_layout(card_area, native_children, idx)
    local n = #native_children
    local ca_cls = obj_class_name(card_area)
    local is_overlay = ca_cls:find("Overlay", 1, true) ~= nil
    if n >= 1 then
        local L_last = read_card_layout(native_children[n])
        local pos, tr, init_tr, angle
        local last_ang = L_last.bp_angle or L_last.rt_angle or 0
        local has_tr_fan = (math.abs(L_last.tx or 0) > 0.01) or (math.abs(L_last.ty or 0) > 0.01)
            or (math.abs(L_last.itx or 0) > 0.01) or (math.abs(L_last.ity or 0) > 0.01)
            or (math.abs(last_ang) > 0.01)
        if n >= 2 then
            local L_prev = read_card_layout(native_children[n - 1])
            local dx = (L_last.px or 0) - (L_prev.px or 0)
            local dy = (L_last.py or 0) - (L_prev.py or 0)
            local dtx = (L_last.tx or 0) - (L_prev.tx or 0)
            local dty = (L_last.ty or 0) - (L_prev.ty or 0)
            local ditx = (L_last.itx or L_last.tx or 0) - (L_prev.itx or L_prev.tx or 0)
            local dity = (L_last.ity or L_last.ty or 0) - (L_prev.ity or L_prev.ty or 0)
            local prev_ang = L_prev.bp_angle or L_prev.rt_angle or 0
            local da = last_ang - prev_ang
            if math.abs(dtx) > 0.01 or math.abs(dty) > 0.01 or math.abs(ditx) > 0.01
                or math.abs(dity) > 0.01 or math.abs(da) > 0.01 then
                has_tr_fan = true
            end
            if n >= 3 then
                local L_prev2 = read_card_layout(native_children[n - 2])
                local d2y = clamp(((L_last.py or 0) - (L_prev.py or 0)) - ((L_prev.py or 0) - (L_prev2.py or 0)), -40.0, 40.0)
                local d2ty = clamp(((L_last.ty or 0) - (L_prev.ty or 0)) - ((L_prev.ty or 0) - (L_prev2.ty or 0)), -40.0, 40.0)
                local d2ity = clamp(((L_last.ity or L_last.ty or 0) - (L_prev.ity or L_prev.ty or 0)) - ((L_prev.ity or L_prev.ty or 0) - (L_prev2.ity or L_prev2.ty or 0)), -40.0, 40.0)
                dy = dy + d2y
                dty = dty + d2ty
                dity = dity + d2ity
            end
            if L_last.is_canvas and math.abs(dx) < 5.0 and math.abs(dtx) < 5.0 then
                dx = math.max(120.0, (L_last.sx or 220.0) * 0.58)
            elseif is_overlay and not L_last.is_canvas and math.abs(dtx) < 5.0 then
                dtx = 135.0
                ditx = 135.0
                has_tr_fan = true
            end
            pos = { X = (L_last.px or 0) + dx * idx, Y = (L_last.py or 0) + dy * idx }
            tr = { X = (L_last.tx or 0) + dtx * idx, Y = (L_last.ty or 0) + dty * idx }
            init_tr = { X = (L_last.itx or L_last.tx or 0) + ditx * idx, Y = (L_last.ity or L_last.ty or 0) + dity * idx }
            angle = clamp(last_ang + da * idx, -40.0, 40.0)
        else
            local step_x = math.max(130.0, (L_last.sx or 220.0) * 0.60)
            pos = { X = (L_last.px or 0) + step_x * idx, Y = (L_last.py or 0) + 14.0 * idx }
            tr = { X = (L_last.tx or 0) + (is_overlay and not L_last.is_canvas and (135.0 * idx) or 0), Y = L_last.ty or 0 }
            init_tr = { X = (L_last.itx or L_last.tx or 0) + (is_overlay and not L_last.is_canvas and (135.0 * idx) or 0), Y = L_last.ity or L_last.ty or 0 }
            angle = (L_last.is_canvas or is_overlay or has_tr_fan) and clamp(last_ang + 7.5 * idx, -40.0, 40.0) or 0.0
            if is_overlay and not L_last.is_canvas then has_tr_fan = true end
        end
        if L_last.is_canvas then
            return {
                is_canvas = true,
                is_overlay = false,
                has_fan_transform = true,
                anchors = L_last.anchors,
                align = (L_last.ax and L_last.ay) and { X = L_last.ax, Y = L_last.ay } or { X = 0.5, Y = 1.0 },
                pos = pos,
                size = (L_last.sx and L_last.sy) and { X = L_last.sx, Y = L_last.sy } or { X = 260.0, Y = 380.0 },
                auto_size = L_last.auto_size,
                z_order = (L_last.z or n) + idx,
                tr = tr,
                init_tr = init_tr,
                angle = angle,
                scale = { X = L_last.scx or 1.0, Y = L_last.scy or 1.0 },
                last_info = L_last,
            }
        end
        return {
            is_canvas = false,
            is_overlay = is_overlay,
            has_fan_transform = has_tr_fan,
            tr = tr,
            init_tr = init_tr,
            angle = angle,
            scale = { X = L_last.scx or 1.0, Y = L_last.scy or 1.0 },
            last_info = L_last,
        }
    end
    -- Zero native cards (hypnosis-only): check if target panel is a CanvasPanel
    if ca_cls:find("Canvas", 1, true) then
        return {
            is_canvas = true,
            is_overlay = false,
            has_fan_transform = true,
            anchors = { Minimum = { X = 0.5, Y = 1.0 }, Maximum = { X = 0.5, Y = 1.0 } },
            align = { X = 0.5, Y = 1.0 },
            pos = { X = 0.0, Y = -90.0 },
            size = { X = 260.0, Y = 380.0 },
            auto_size = false,
            z_order = idx,
            tr = { X = 0.0, Y = 0.0 },
            init_tr = { X = 0.0, Y = 0.0 },
            angle = 0.0,
            scale = { X = 1.0, Y = 1.0 },
        }
    end
    return { is_canvas = false, is_overlay = is_overlay, has_fan_transform = false, scale = { X = 1.0, Y = 1.0 } }
end

local function is_hc_card_focused(hc, card)
    if not is_valid(card) then return false end
    local ok_nav, nav = safe_call(card, "IsBeingNavigated")
    if ok_nav and nav == true then return true end
    local ok_hov, hov = safe_call(card, "IsHovered")
    if ok_hov and hov == true then return true end
    local ok_kf, kf = safe_call(card, "HasKeyboardFocus")
    if ok_kf and kf == true then return true end
    local ok_uf, uf = safe_call(card, "HasAnyUserFocus")
    if ok_uf and uf == true then return true end
    local nb = safe_prop(card, "NavButton", nil)
    if is_valid(nb) then
        local ok_nkf, nkf = safe_call(nb, "HasKeyboardFocus")
        if ok_nkf and nkf == true then return true end
        local ok_nh, nh = safe_call(nb, "IsHovered")
        if ok_nh and nh == true then return true end
    end
    if is_valid(hc) then
        local cur = safe_prop(hc, "CurrentComponent", nil)
        if is_valid(cur) and same_uobj(cur, card) then return true end
    end
    return false
end

function ui_immersion:detach_hand_check_card(lost)
    local b = self._hand_check
    if not b then return end
    self:cleanup_hand_check_inline_preview(b)
    self._hand_check = nil
    if not lost then
        self:hide_hypnosis_preview()
        -- Restore focus away from any mod card before removing it
        local mod_had_focus = false
        for _, c in ipairs(b.mod_cards or {}) do
            if is_hc_card_focused(b.widget, c) then
                mod_had_focus = true
                break
            end
        end
        local nav = b.nav_restore
        if nav then
            if is_valid(nav.last_native) and is_valid(nav.back_btn) then
                wire_hc_nav(nav.last_native, 1, nav.back_btn)
                wire_hc_nav(nav.back_btn, 0, nav.last_native)
            end
            if mod_had_focus then
                local fallback = is_valid(nav.last_native) and nav.last_native or nav.back_btn
                local tgt = hc_nav_target(fallback)
                if is_valid(tgt) then
                    safe_call(tgt, "SetKeyboardFocus")
                    safe_call(tgt, "SetFocus")
                end
            end
        end
    end
    if type(b.mod_cards) == "table" then
        for _, c in ipairs(b.mod_cards) do
            if is_valid(b.card_area) and is_valid(c) then
                safe_call(b.card_area, "RemoveChild", c)
            end
            if is_valid(c) then
                safe_call(c, "RemoveFromParent")
            end
        end
    end
    if not lost and is_valid(b.dialogue) and b.dialogue_opacity ~= nil then
        safe_call(b.dialogue, "SetRenderOpacity", b.dialogue_opacity)
    end
end

function ui_immersion:open_readonly_hand_check(view)
    view = view or self:get_directives_view(true)
    if not self:hypnosis_card_held(view) then
        return false
    end
    local dl = self:ensure_directive_layer(os.clock(), true)
    if dl == nil then
        return false
    end
    self._dir_slot_state = self:compute_hypnosis_slot_state(view)
    if self.chat_open then
        self:close_chat_input()
    end
    self._ro_hand_check_open = true
    local owner = is_valid(dl.host) and dl.host or nil
    self:acquire_input_lock("hand_check", self:get_cached_pc(), "TipsyMCP_HandCheck", 90.0, owner)
    self._dir_pc_prev = true
    self._dir_last_fire = os.clock()
    self:render_readonly_hand_check()
    self:log("Opened read-only HandCheck fallback (hypnosis-only)")
    return true
end

function ui_immersion:close_readonly_hand_check(reason)
    if not self._ro_hand_check_open then
        return false
    end
    self._ro_hand_check_open = false
    self:release_input_lock("hand_check", self:get_cached_pc())
    self:hide_hypnosis_preview()
    if self._dl and self._dl.e then
        self:dl_vis(self._dl.e.hc_bg, 1)
        self:dl_vis(self._dl.e.hc_card, 1)
        self:dl_vis(self._dl.e.hc_back, 1)
    end
    self:log("Closed read-only HandCheck fallback (" .. tostring(reason or "close") .. ")")
    return true
end

function ui_immersion:render_readonly_hand_check()
    local dl = self._dl
    if not dl or not dl.e then return end
    local e = dl.e
    local show = self._ro_hand_check_open == true
    self:dl_vis(e.hc_bg, show and 0 or 1)
    self:dl_vis(e.hc_card, show and 3 or 1)
    self:dl_vis(e.hc_back, show and 0 or 1)
    if show then
        local state = self._dir_slot_state or {}
        self:dl_set_text(e.hc_card, (state.heading or "催眠") .. "\n" .. tostring(state.chance_text or ""))
        self:dl_set_opacity(e.hc_card, (state.playable or state.pending_choice) and 1.0 or 0.55)
        self:show_hypnosis_preview(state, nil, { read_only = true })
    end
end

--- Public entry point to open HandCheck (supports hypnosis-only when native GetHandCardCount() == 0).
function ui_immersion:open_hand_check_view(view)
    view = view or self:get_directives_view(true)
    if not self:hypnosis_card_held(view) then
        return false
    end
    local sub = self:get_cached_status_sub(os.clock())
    if is_valid(sub) then
        local screen_cls = self._hc_btn_override and is_valid(self._hc_btn_override.screen_class)
            and self._hc_btn_override.screen_class or nil
        if screen_cls == nil then
            for _, btn in ipairs(state_reader.safe_find_all("BCS_StatusCheckButton")) do
                if safe_prop(btn, "Phase", nil) == 3 then
                    local sc = safe_prop(btn, "ScreenClass", nil)
                    if is_valid(sc) then
                        screen_cls = sc
                        break
                    end
                end
            end
        end
        safe_call(sub, "OpenHandCheck", screen_cls)
        local hc = self:find_active_hand_check_widget(sub)
        if is_valid(hc) then
            self._dir_slot_state = self:compute_hypnosis_slot_state(view)
            self:sync_hand_check_widget(hc, view)
            return true
        end
    end
    -- Native OpenHandCheck rejected 0 native cards: open read-only fallback without mutating CurrentSkillItems.
    return self:open_readonly_hand_check(view)
end

function ui_immersion:sync_hand_check_widget(hc, view)
    local b = self._hand_check
    local mod_set = {}
    if b and type(b.mod_cards) == "table" then
        for _, mc in ipairs(b.mod_cards) do
            mod_set[uobj_key(mc)] = true
        end
    end
    local target_panel, root_area = resolve_hand_check_panel(hc, mod_set)
    if not is_valid(target_panel) then
        return
    end
    local asset = self:hypnosis_display_asset()
    if not is_valid(asset) then
        return
    end
    -- Build native card membership set from hc.Cards so decorative children never pollute native_children
    local hc_cards_arr = safe_prop(hc, "Cards", nil)
    local hc_cards_list = hc_cards_arr ~= nil and state_reader.safe_tarray(hc_cards_arr) or {}
    local hc_cards_set = {}
    for i = 1, #hc_cards_list do
        if is_valid(hc_cards_list[i]) then
            hc_cards_set[uobj_key(hc_cards_list[i])] = true
        end
    end
    local has_hc_cards_ref = #hc_cards_list > 0

    -- Collect current native children in target_panel (excluding any mod-created cards so we preserve native order & never duplicate)
    local ok_n, count = safe_call(target_panel, "GetChildrenCount")
    if not ok_n or type(count) ~= "number" then return end
    local native_children, native_items, existing_mod = {}, {}, {}
    for i = 0, count - 1 do
        local ok_c, ch = safe_call(target_panel, "GetChildAt", i)
        if ok_c and is_valid(ch) then
            local sd = safe_prop(ch, "SkillData", nil)
            local key = uobj_key(ch)
            if mod_set[key] or same_uobj(sd, asset) then
                existing_mod[#existing_mod + 1] = { idx = i, card = ch }
            elseif (not has_hc_cards_ref) or hc_cards_set[key] or is_valid(sd) then
                native_children[#native_children + 1] = ch
                if is_valid(sd) then
                    native_items[#native_items + 1] = sd
                end
            end
        end
    end

    local _, mod_cards, sig = self:get_unified_hand_order(view, native_items)
    local state = self._dir_slot_state or {}
    local usable = state.playable == true or state.pending_choice == true

    -- Refresh ONLY on widget instance change, active page/panel rebuild (e.g. help-page return), or hand-order change!
    local unchanged = b ~= nil
        and same_uobj(b.widget, hc)
        and same_uobj(b.card_area, target_panel)
        and same_uobj(b.root_area, root_area)
        and b.sig == sig
        and #existing_mod == #mod_cards
        and type(b.mod_cards) == "table"
        and #b.mod_cards == #mod_cards
    if unchanged then
        for i = 1, #mod_cards do
            local em = existing_mod[i]
            if not (em and em.idx == (count - #mod_cards + i - 1) and same_uobj(em.card, b.mod_cards[i]) and is_valid(em.card)) then
                unchanged = false
                break
            end
        end
    end

    if not unchanged then
        -- Remove ONLY mod-created cards before re-adding at tail in exact unified order
        if b then
            self:detach_hand_check_card(false)
        end
        for _, em in ipairs(existing_mod) do
            if is_valid(em.card) then
                safe_call(target_panel, "RemoveChild", em.card)
                safe_call(em.card, "RemoveFromParent")
            end
        end
        local card_cls = safe_prop(hc, "CardClass", nil)
        if not is_valid(card_cls) and is_valid(native_children[1]) then
            local ok_cls, ccls = pcall(function() return native_children[1]:GetClass() end)
            if ok_cls and is_valid(ccls) then card_cls = ccls end
        end
        if not is_valid(card_cls) then
            card_cls = safe_static_find("/Game/Bacchus/Art/UI/MainGame/BeforeStart/WB_MainGame_SkillCard.WB_MainGame_SkillCard_C")
        end
        local library = safe_static_find("/Script/UMG.Default__WidgetBlueprintLibrary")
        local pc = self:get_cached_pc()
        if not (is_valid(card_cls) and is_valid(library) and is_valid(pc)) then
            return
        end
        if self.executor and type(self.executor.register_hook_once) == "function" then
            self.executor:register_hook_once(HAND_CARD_PRESSED, function(ctx)
                self:press_hypnosis_card(ctx and ctx:get())
            end)
        end
        local sibling_snap = is_valid(native_children[1]) and snapshot_slot(native_children[1]) or nil
        local created_cards = {}
        local card_meta = {}
        local tint = usable and 1.0 or 0.2
        local first_layout = nil
        for idx = 1, #mod_cards do
            local layout = compute_hand_check_fan_layout(target_panel, native_children, idx)
            if idx == 1 then first_layout = layout end
            local ok_cr, card = safe_call(library, "Create", pc, card_cls, pc)
            if ok_cr and is_valid(card) then
                local ok_add, slot
                if layout.is_canvas then
                    ok_add, slot = safe_call(target_panel, "AddChildToCanvas", card)
                    if not ok_add then
                        ok_add, slot = safe_call(target_panel, "AddChild", card)
                    end
                    if ok_add and not is_valid(slot) then
                        slot = safe_prop(card, "Slot", nil)
                    end
                elseif layout.is_overlay then
                    ok_add, slot = safe_call(target_panel, "AddChildToOverlay", card)
                    if not ok_add then
                        ok_add, slot = safe_call(target_panel, "AddChild", card)
                    end
                    if ok_add and not is_valid(slot) then
                        slot = safe_prop(card, "Slot", nil)
                    end
                else
                    ok_add, slot = safe_call(target_panel, "AddChildToHorizontalBox", card)
                    if not ok_add then
                        ok_add, slot = safe_call(target_panel, "AddChild", card)
                    end
                    if ok_add and not is_valid(slot) then
                        slot = safe_prop(card, "Slot", nil)
                    end
                end
                if ok_add then
                    if layout.is_canvas and is_valid(slot) then
                        if layout.anchors then safe_call(slot, "SetAnchors", layout.anchors) end
                        if layout.align then safe_call(slot, "SetAlignment", layout.align) end
                        if layout.pos then safe_call(slot, "SetPosition", layout.pos) end
                        if layout.auto_size ~= nil then safe_call(slot, "SetAutoSize", layout.auto_size) end
                        if layout.size and layout.auto_size ~= true then safe_call(slot, "SetSize", layout.size) end
                        if layout.z_order ~= nil then safe_call(slot, "SetZOrder", layout.z_order) end
                    elseif sibling_snap then
                        apply_slot(slot, sibling_snap)
                    end
                    -- Wire UUINavComponent ownership & WB_MainGame_SkillCard_C fan properties
                    pcall(function()
                        card.ParentWidget = hc
                        card.SkillData = asset
                        card.CanSelect = false
                        card.bDiscardMode = false
                        if layout.has_fan_transform then
                            card.Angle = layout.angle
                            if layout.init_tr then card["Init Translation"] = layout.init_tr end
                        end
                    end)
                    safe_call(card, "PreConstruct", false)
                    safe_call(card, "Change SkillData", asset)
                    -- Re-assert read-only + art + fan transform after PreConstruct / Change SkillData
                    pcall(function()
                        card.SkillData = asset
                        card.CanSelect = false
                        card.bDiscardMode = false
                    end)
                    local img = safe_prop(card, "Image", nil)
                    if is_valid(img) then
                        if is_valid(safe_prop(asset, "Icon", nil)) then
                            safe_call(img, "SetBrushFromTexture", asset.Icon, false)
                        end
                        safe_call(img, "SetColorAndOpacity", { R = tint, G = tint, B = tint, A = 1 })
                    end
                    safe_call(card, "SetVisibility", 0)
                    safe_call(card, "SetRenderOpacity", 1.0)
                    if layout.has_fan_transform then
                        safe_call(card, "SetRenderTransformAngle", layout.angle)
                        if layout.tr then safe_call(card, "SetRenderTranslation", layout.tr) end
                        if layout.scale then safe_call(card, "SetRenderScale", layout.scale) end
                    end
                    local nb = safe_prop(card, "NavButton", nil)
                    if is_valid(nb) then
                        pcall(function() nb.IsFocusable = true end)
                        safe_call(nb, "SetVisibility", 0)
                    end
                    created_cards[#created_cards + 1] = card
                    card_meta[card] = {
                        slot = slot,
                        is_canvas = layout.is_canvas,
                        base_z = layout.z_order,
                        base_scale = layout.scale or { X = 1.0, Y = 1.0 },
                        focused = false,
                    }
                else
                    safe_call(card, "RemoveFromParent")
                end
            end
        end

        -- Wire bidirectional explicit UINav navigation: last_native <-> mod_card(s) <-> BackButton
        local last_native = native_children[#native_children]
        local back_btn = safe_prop(hc, "BackButton", nil)
        if #created_cards > 0 then
            if is_valid(last_native) then
                wire_hc_nav(last_native, 1, created_cards[1])
                wire_hc_nav(created_cards[1], 0, last_native)
            end
            for i = 1, #created_cards - 1 do
                wire_hc_nav(created_cards[i], 1, created_cards[i + 1])
                wire_hc_nav(created_cards[i + 1], 0, created_cards[i])
            end
            if is_valid(back_btn) then
                wire_hc_nav(created_cards[#created_cards], 1, back_btn)
                wire_hc_nav(back_btn, 0, created_cards[#created_cards])
            end
            -- Hypnosis-only native screen: give initial focus to our card so info is visible right away
            if #native_children == 0 then
                local tgt = hc_nav_target(created_cards[1])
                if is_valid(tgt) then
                    safe_call(tgt, "SetKeyboardFocus")
                    safe_call(tgt, "SetFocus")
                end
            end
        end

        -- One-shot diagnostic log per widget instance for live UE5 layout verification
        local hc_key = uobj_key(hc)
        if self._hc_diag_logged_for ~= hc_key then
            self._hc_diag_logged_for = hc_key
            local hc_cards_n = hc_cards_arr ~= nil and #hc_cards_list or -1
            local li = first_layout and first_layout.last_info or nil
            self:log(string.format(
                "[HandCheckDiag] CardArea=%s Panel=%s native=%d hc.Cards=%d mod=%d canvas=%s last_slot=%s last_pos=(%s,%s) last_sz=(%s,%s) last_tr=(%s,%s) last_ang=%s placed_pos=(%s,%s) placed_tr=(%s,%s) placed_ang=%s placed_z=%s nav=(%s->%s)",
                obj_class_name(root_area), obj_class_name(target_panel),
                #native_children, hc_cards_n, #created_cards,
                tostring(first_layout and first_layout.is_canvas == true),
                tostring(li and li.slot_cls or "?"),
                tostring(li and li.px or "-"), tostring(li and li.py or "-"),
                tostring(li and li.sx or "-"), tostring(li and li.sy or "-"),
                tostring(li and li.tx or "-"), tostring(li and li.ty or "-"),
                tostring(li and (li.bp_angle or li.rt_angle) or "-"),
                tostring(first_layout and first_layout.pos and first_layout.pos.X or "-"),
                tostring(first_layout and first_layout.pos and first_layout.pos.Y or "-"),
                tostring(first_layout and first_layout.tr and first_layout.tr.X or "-"),
                tostring(first_layout and first_layout.tr and first_layout.tr.Y or "-"),
                tostring(first_layout and first_layout.angle or "-"),
                tostring(first_layout and first_layout.z_order or "-"),
                tostring(is_valid(last_native)), tostring(is_valid(back_btn))
            ))
        end

        local dlg = safe_prop(hc, "Dialogue", nil)
        local focus_scale = tonumber(safe_prop(hc, "FocusedCardScale", nil))
        if not focus_scale or focus_scale <= 0 then focus_scale = 1.10 end
        self._hand_check = {
            widget = hc,
            root_area = root_area,
            card_area = target_panel,
            mod_cards = created_cards,
            card_meta = card_meta,
            focus_scale = focus_scale,
            nav_restore = { last_native = last_native, back_btn = back_btn },
            asset = asset,
            sig = sig,
            usable = usable,
            dialogue = dlg,
            dialogue_opacity = is_valid(dlg) and safe_prop(dlg, "RenderOpacity", 1) or nil,
            native_count = #native_children,
        }
        b = self._hand_check
    end

    if not b then return end
    -- Sync dim tint on availability transition AND heal native BP tint drift (e.g. Change SkillData / UnFocusd).
    local hc_tint = usable and 1.0 or 0.2
    local hc_need_tint = (b.usable ~= usable)
    for _, c in ipairs(b.mod_cards or {}) do
        if is_valid(c) then
            local img = safe_prop(c, "Image", nil)
            if is_valid(img) then
                local drifted = false
                local cur = safe_prop(img, "ColorAndOpacity", nil)
                if cur ~= nil then
                    local ok_r, r = pcall(function() return tonumber(cur.R) end)
                    if ok_r and r ~= nil and math.abs(r - hc_tint) > 0.05 then
                        drifted = true
                    end
                end
                if hc_need_tint or drifted then
                    safe_call(img, "SetColorAndOpacity", { R = hc_tint, G = hc_tint, B = hc_tint, A = 1 })
                end
            end
        end
    end
    b.usable = usable

    -- Focus / hover preview + focus scale/ZOrder animation (strictly read-only; never casts or consumes)
    local any_focused = false
    local fscale = b.focus_scale or 1.10
    for _, c in ipairs(b.mod_cards or {}) do
        if is_valid(c) then
            local focused = is_hc_card_focused(hc, c)
            if focused then any_focused = true end
            local meta = b.card_meta and b.card_meta[c]
            if meta and meta.focused ~= focused then
                meta.focused = focused
                if focused then
                    safe_call(c, "Focused")
                    safe_call(c, "SetRenderScale", { X = meta.base_scale.X * fscale, Y = meta.base_scale.Y * fscale })
                    if meta.is_canvas and is_valid(meta.slot) and meta.base_z ~= nil then
                        safe_call(meta.slot, "SetZOrder", meta.base_z + 20)
                    end
                else
                    safe_call(c, "UnFocusd")
                    safe_call(c, "SetRenderScale", { X = meta.base_scale.X, Y = meta.base_scale.Y })
                    if meta.is_canvas and is_valid(meta.slot) and meta.base_z ~= nil then
                        safe_call(meta.slot, "SetZOrder", meta.base_z)
                    end
                end
            end
        end
    end
    if any_focused and not self.chat_open and not self:is_any_page_open() then
        self:show_hypnosis_preview(state, b.dialogue, { read_only = true, above_hand_check = true, hand_check = hc })
    else
        self:hide_hypnosis_preview()
    end
end

function ui_immersion:tick_hand_check(view, now)
    local sub = self:get_cached_status_sub(now)
    local hc = self:find_active_hand_check_widget(sub)
    -- Whenever HandCheck first opens (or widget instance changes), refresh directives view immediately
    -- so a stale 0.1s cache never flickers a card that was just spent or misses one just granted.
    if is_valid(hc) and (self._hand_check == nil or not same_uobj(self._hand_check.widget, hc)) then
        local fresh = self:get_directives_view(true, now)
        if fresh ~= nil then
            view = fresh
            self._dir_slot_state = self:compute_hypnosis_slot_state(view)
        end
    end
    local held = self:hypnosis_card_held(view)
    if not held then
        -- No-hypnosis invariance: remove only our own artifacts and never touch native HandCheck UI.
        if self._hand_check then
            self:detach_hand_check_card(false)
        end
        if self._ro_hand_check_open then
            self:close_readonly_hand_check("no_hypnosis_card")
        end
        self:restore_hand_check_button()
        return
    end

    if self._ro_hand_check_open then
        self:render_readonly_hand_check()
        return
    end

    if is_valid(hc) then
        self:sync_hand_check_widget(hc, view)
        return
    end

    if self._hand_check then
        self:detach_hand_check_card(false)
    end

    -- Hypnosis-only HandCheck opening: when native GetHandCardCount() == 0, keep the HandCheckButton
    -- enabled and handle its click without mutating CurrentSkillItems or BaseHandLimit.
    local native_count = nil
    if is_valid(sub) then
        local ok_cnt, cnt = safe_call(sub, "GetHandCardCount")
        if ok_cnt and type(cnt) == "number" then
            native_count = cnt
        end
    end
    if native_count == nil then
        local prog = safe_find_first("BCS_PlayerProgressSubsystem")
        if is_valid(prog) then
            native_count = #(state_reader:read_native_hand_items(prog) or {})
        end
    end
    if native_count == 0 then
        local ov = self._hc_btn_override
        if ov == nil or not is_valid(ov.btn) or not is_valid(ov.open_btn) then
            if ov ~= nil then self:restore_hand_check_button() end
            if (now - (self._hc_btn_scan_at or -10.0)) >= 0.15 then
                self._hc_btn_scan_at = now
                for _, btn in ipairs(state_reader.safe_find_all("BCS_StatusCheckButton")) do
                    if is_valid(btn) and safe_prop(btn, "Phase", nil) == 3 then
                        local ob = safe_prop(btn, "OpenButton", nil)
                        if is_valid(ob) then
                            local ok_en, was_en = safe_call(ob, "GetIsEnabled")
                            self._hc_btn_override = {
                                btn = btn,
                                open_btn = ob,
                                screen_class = safe_prop(btn, "ScreenClass", nil),
                                was_enabled = (ok_en and was_en == true),
                                click_state = { was_pressed = false, last_click = -10.0 },
                            }
                            if not (ok_en and was_en == true) then
                                safe_call(ob, "SetIsEnabled", true)
                            end
                            break
                        end
                    end
                end
            end
        else
            local ok_en, cur_en = safe_call(ov.open_btn, "GetIsEnabled")
            if ok_en and cur_en == false then
                safe_call(ov.open_btn, "SetIsEnabled", true)
            end
            if not self.chat_open and not self:is_any_page_open() and not self:is_any_modal_open() then
                local lmb = self:get_lmb_active()
                if poll_button_edge(ov.open_btn, ov.click_state, lmb, now, 0.35) then
                    self:open_hand_check_view(view)
                end
            end
        end
    else
        self:restore_hand_check_button()
    end
end

function ui_immersion:tick_hypnosis_hand(view)
    local state = self._dir_slot_state
    local abilities = (self.executor and self.executor.active_abilities) or {}
    -- While independent HandCheck is open, HandCheck owns preview & read-only display.
    if self:is_hand_check_open() then
        return self._hand_check and self._hand_check.mod_cards[1]
    end
    if not state.visible then
        self._hyp_reward, self._hyp_draw = nil, nil
        self:detach_hypnosis_card()
        return
    end
    if view.phase == "player_select_glass" then
        self:hide_hypnosis_preview()
        self._hyp_hand = nil
        return
    end
    local discard = self.executor and self.executor.native_discard or nil
    if discard then
        if not is_valid(discard.hand) then
            self._discard_focus = nil
            return
        end
        local page = active_hand_page(discard.hand)
        local ok_n, count = safe_call(page, "GetChildrenCount")
        if not page or not ok_n or (tonumber(count) or 0) == 0 then return end
        local ok_c, card = safe_call(page, "GetChildAt", count - 1)
        if not ok_c or not is_valid(card) then return end
        local ok_nav, is_nav = safe_call(card, "IsBeingNavigated")
        local hypnosis = same_uobj(safe_prop(card, "SkillData", nil), discard.asset)
        if hypnosis and ok_nav and is_nav == true then
            local dialogue = safe_prop(discard.hand, "WB_CommonDialogue", nil)
            if is_valid(dialogue) and self._discard_focus ~= discard then
                self._discard_focus = discard
                safe_call(dialogue, "Change Manual", false, true, make_ftext("酒诡"), make_ftext(state.heading),
                    make_ftext(state.main), make_ftext(""))
                safe_call(safe_prop(dialogue, "00_Text_NeedValue_01", nil), "SetText", make_ftext(" : " .. tostring(state.min_alcohol)))
                safe_call(dialogue, "Request In")
            end
        else
            self._discard_focus = nil
        end
        return hypnosis and card or nil
    end
    self._discard_focus = nil
    local drawing = is_valid(abilities.draw_card)
    if drawing and (self._hyp_reward or self._hyp_draw) then
        self:tick_hypnosis_draw(abilities.draw_card)
        return self._hyp_draw and self._hyp_draw.flipped and self._hyp_draw.card or nil
    end
    self._hyp_draw = nil
    local hand = safe_prop(abilities.draw_card or abilities.select_trick_card, "WB Cards", nil)
    if not is_valid(hand) or self:is_directive_movie_active() or self._dir_panel.open or self._dir_point
        or (self.executor and (self.executor.trick_movie or self.executor.skill_screen)) then
        self:hide_hypnosis_preview()
        return
    end
    local _, shown = safe_call(hand, "IsVisible")
    if shown == false or safe_prop(hand, "bDiscardMode", false) == true then return end
    local card = self:sync_hypnosis_card(hand, view)
    if not is_valid(card) then return end
    if not drawing then self:show_hypnosis_received() end
    if drawing then
        self:hide_hypnosis_preview()
        return card
    end
    local usable = (state.playable or state.pending_choice) == true
    local tint = usable and 1.0 or 0.2
    local img = safe_prop(card, "Image", nil)
    if is_valid(img) then
        local drifted = false
        local cur = safe_prop(img, "ColorAndOpacity", nil)
        if cur ~= nil then
            local ok_r, r = pcall(function() return tonumber(cur.R) end)
            if ok_r and r ~= nil and math.abs(r - tint) > 0.05 then
                drifted = true
            end
        end
        if (not self._hyp_hand) or self._hyp_hand.usable ~= usable or drifted then
            if self._hyp_hand then self._hyp_hand.usable = usable end
            -- Change SkillData / native card updates dim non-native actions. Re-assert the real
            -- hypnosis eligibility whenever usability changes OR native BP resets Image tint.
            safe_call(img, "SetColorAndOpacity", { R = tint, G = tint, B = tint, A = 1 })
        end
    elseif self._hyp_hand then
        self._hyp_hand.usable = usable
    end
    local _, focused = safe_call(card, "IsBeingNavigated")
    if focused == true and not self._dir_strip.visible and not self.chat_open
        and not self:is_any_page_open() and not self:is_any_modal_open() then
        self:show_hypnosis_preview(state)
    else
        self:hide_hypnosis_preview()
    end
    return card
end

-- ----------------------------------------------------------------------------
-- Glass screen positions (projected from GlassPlacementHandler; fixed fallback anchors)
-- ----------------------------------------------------------------------------

function ui_immersion:project_glasses(cw, ch)
    if self:ui_cfg("directive_project_glasses", true) == false then
        return nil
    end
    local main_sub = self:get_cached_main_sub()
    local handler = safe_prop(main_sub, "GlassPlacementHandler", nil)
    if not is_valid(handler) then
        return nil
    end
    local wll, pc = self:get_wll(), self:get_cached_pc()
    if not (wll and is_valid(pc)) then
        return nil
    end
    local res, n = {}, 0
    for _, pos in ipairs(DIR_POSITIONS) do
        local ok_g, g = safe_call(handler, DIR_GLASS_GETTERS[pos])
        if ok_g and is_valid(g) then
            local ok_l, loc = safe_call(g, "K2_GetActorLocation")
            if ok_l and loc ~= nil then
                -- Widget coordinates already include the viewport DPI scale.
                local screen = {}
                local ok_p, on_screen = safe_call(wll, "ProjectWorldLocationToWidgetPosition", pc, loc, screen, false)
                if ok_p and on_screen then
                    local x, y = vec_xy(screen)
                    if x and y and x > 1.0 and y > 1.0 and x < cw and y < ch then
                        res[pos] = { x = x, y = y }
                        n = n + 1
                    end
                end
            end
        end
    end
    return (n > 0) and res or nil
end

function ui_immersion:get_glass_canvas_positions(now)
    now = now or os.clock()
    if self._dir_glass_pos ~= nil and (now - (self._dir_glass_at or -10.0)) < 0.05 then
        return self._dir_glass_pos
    end
    local cw, ch = self:get_canvas_size(now)
    cw, ch = cw or 1920.0, ch or 1080.0
    local projected = nil
    local ok_p, res = pcall(function() return self:project_glasses(cw, ch) end)
    if ok_p then
        projected = res
    end
    local fx = self:ui_cfg("directive_glass_fallback_x", nil)
    if type(fx) ~= "table" then
        fx = DIR_GLASS_FALLBACK_X
    end
    local fy = tonumber(self:ui_cfg("directive_glass_fallback_y", DIR_GLASS_FALLBACK_Y)) or DIR_GLASS_FALLBACK_Y
    local out = {}
    for _, pos in ipairs(DIR_POSITIONS) do
        local p = projected and projected[pos]
        if p ~= nil then
            out[pos] = { x = p.x, y = p.y, projected = true }
        else
            out[pos] = { x = (tonumber(fx[pos]) or DIR_GLASS_FALLBACK_X[pos]) * cw, y = fy * ch, projected = false }
        end
    end
    self._dir_glass_pos = out
    self._dir_glass_at = now
    return out
end

-- ----------------------------------------------------------------------------
-- Per-tick driver
-- ----------------------------------------------------------------------------

function ui_immersion:sync_dare_glow(position, view)
    local table_gen = self.executor and self.executor.table_gen
    if view and view.table_gen ~= table_gen then position = nil end
    self._dare_glow:sync(table_gen, position)
end

function ui_immersion:mask_deal_description(widget)
    local previous = self._deal.description
    if previous and same_uobj(previous, widget) then return end
    if previous then
        safe_call(previous, "SetRenderOpacity", self._deal.description_opacity)
        self._deal.description = nil
    end
    if is_valid(widget) then
        self:hide_hypnosis_preview()
        self._deal.description = widget
        self._deal.description_opacity = safe_prop(widget, "RenderOpacity", 1)
        safe_call(widget, "SetRenderOpacity", 0)
    end
end

function ui_immersion:hide_directive_layer()
    self:release_deal_counter_lock()
    self:stop_card_motion()
    self:stop_choice_motion()
    self:mask_deal_hand(false)
    self:mask_deal_description(nil)
    self._deal.shown_counter = nil
    self:sync_dare_glow(nil)
    self:detach_hypnosis_card()
    self:detach_hand_check_card(false)
    self:close_readonly_hand_check("hide_layer")
    self:restore_hand_check_button()
    self:release_input_lock("first_pick", self:get_cached_pc())
    self:release_input_lock("hand_check", self:get_cached_pc())
    local dl = self._dl
    if dl == nil then
        return
    end
    local e = dl.e
    if self._deal_entry_anim then
        self._deal_entry_anim.shown = false
        self._deal_entry_anim.kind = nil
    end
    for _, key in ipairs({ "bill_blocker", "bill", "offer_amount", "force_txt", "stamp_cover", "stamp_img", "first_wait",
        "tip", "kiss_warning", "deal_btn_glow", "deal_btn", "strip_bg", "strip",
        "deal_minus50", "deal_minus", "deal_plus", "deal_plus50",
        "deal_kind_dialogue", "deal_kind_dare", "deal_cancel",
        "bill_title", "bill_clock", "bill_status", "bill_price", "deal_yes", "deal_no", "floor_delta",
        "point_hint", "choice_frame", "roll_text", "roll_sub", "hc_bg", "hc_card", "hc_back" }) do
        self:dl_vis(e[key], 1)
    end
    self:dl_vis(e.panel_bg, 1)
    for _, group in ipairs({ e.glass_btn, e.effect }) do
        if type(group) == "table" then
            for _, b in pairs(group) do
                self:dl_vis(b, 1)
            end
        end
    end
end

function ui_immersion:tick_directives_ui(now)
    now = now or os.clock()
    self:tick_directive_movie(now)
    self:tick_hypnosis_roll(now)
    self:tick_cast_note(now)
    local view = self:get_directives_view(false, now)
    if not view or not view.enabled then
        if self.chat_open and self.chat_mode == "deal" then
            self:close_chat_input()
        end
        if self.directive_movie then
            self:finish_directive_movie(now, "interrupted")
        elseif self._dir_roll then
            self:finish_hypnosis_roll(now, true)
        end
        if self._dir_panel.open or self._dir_point then
            self:close_hypnosis_effect_panel("left AI match")
        end
        self._deal.stage = nil
        self._deal.receipt, self._deal.greeted_index, self._floor_delta = nil, nil, nil
        if self._dl then
            self:hide_directive_layer()
        end
        return
    end

    -- Choice panel lifecycle follows pending_effect_choice.
    local hyp = hyp_of(view)
    local pending = hyp ~= nil and hyp.pending_effect_choice == true
    if pending then
        if not self._dir_panel.open and self._dir_point == nil and not self:is_directive_movie_active()
            and not self._dir_panel.dismissed then
            self:open_hypnosis_effect_panel(view)
        end
    else
        self._dir_panel.dismissed = false
        self._dir_panel.deferred = nil
        if self._dir_panel.open or self._dir_point ~= nil then
            self:close_hypnosis_effect_panel("choice resolved")
        end
    end

    self._dir_slot_state = self:compute_hypnosis_slot_state(view)
    deal_ui.refresh(self, view)
    self._dir_overlays = self:compute_glass_overlays(view)

    local dl = self:ensure_directive_layer(now)
    if dl == nil then
        return
    end
    self:render_directive_layer(view, now)
    self:poll_directive_input(now)
    self:tick_hand_check(view, now)
    local card = self:tick_hypnosis_hand(view)
    self:sync_card_motion(card)
end

local function style_deal_button(self, button, selected, opts)
    if button == nil then return end
    local disabled = type(opts) == "table" and opts.disabled == true
    local active = type(opts) == "table" and opts.active == true
    local highlight = (not disabled) and (selected == true or active)
    if not button.native then
        if is_valid(button.bar) then
            local bg = disabled and DIR_COLORS.btn_off
                or active and DIR_COLORS.pink
                or selected and DIR_COLORS.crimson
                or DIR_COLORS.ink
            self:dl_set_bg(button, bg)
            self:dl_set_fg(button, disabled and DIR_COLORS.text_off or DIR_COLORS.text)
        end
        self:dl_set_opacity(button, disabled and 0.42 or 1.0)
        return
    end
    -- Batch C crash hardening: validate UObjects, verify parent ownership, keep native button
    -- HitTestInvisible/non-focusable, and NEVER pass nil to NavButton:SetStyle.
    if not is_valid(button.w) or (button.hit ~= nil and not is_valid(button.hit)) then
        button.selected = nil
        return
    end
    if button.hit ~= nil then
        local ok_p, parent = safe_call(button.w, "GetParent")
        if ok_p and parent ~= nil and not same_uobj(parent, button.hit) then
            return
        end
    end
    if disabled then
        self:dl_set_opacity(button, 0.38)
    elseif opts ~= nil then
        self:dl_set_opacity(button, 1.0)
    end
    if button.selected == highlight then return end
    button.selected = highlight
    if highlight then
        safe_call(button.w, "SwitchButtonStyle", 2, false)
    else
        local nav_btn = safe_prop(button.w, "NavButton", nil)
        local base_style = safe_prop(button.w, "Button Style", nil)
        if is_valid(nav_btn) and base_style ~= nil then
            safe_call(nav_btn, "SetStyle", base_style)
        else
            safe_call(button.w, "SwitchButtonStyle", 0, false)
        end
    end
    safe_call(button.w, highlight and "SwitchTextColorToNavigated" or "SwitchTextColorToDefault")
end

function ui_immersion:render_deal_bill(view, now)
    local e, st = self._dl.e, self._dir_strip
    local allow_counter = not self:is_any_page_open() and not self:is_any_modal_open()
        and not pure_battle_panel_open() and not self:is_game_menu_open()
        and not self._dir_panel.open and not self._dir_point
        and not self:is_directive_movie_active() and not view.native_discard_active
        and (view.phase == "player_turn" or view.phase == "player_choose_drinks")
    local show = st.visible and allow_counter
    allow_counter = allow_counter and not self.chat_open and not self:is_hand_check_open()
        and not self:is_chat_input_closing(now)
    local previous = self._deal.shown_counter
    local counter = allow_counter and st.controls and e.deal_yes and e.deal_no
        and is_valid(e.deal_yes.hit or e.deal_yes.w) and is_valid(e.deal_no.hit or e.deal_no.w) and st or nil
    self:sync_deal_counter_lock(counter, self._dl.host, view.table_gen, allow_counter)
    self._deal.counter_changed = counter ~= nil and
        (previous == nil or previous.deal_id ~= counter.deal_id or previous.table_gen ~= counter.table_gen)
    self._deal.shown_counter = counter
    local compose = show and st.stage == "compose"
    local is_no_peek = compose and (self._deal.kind == "no_peek" or view.can_buy_no_peek == true)
    if compose and not is_no_peek and self._deal.kind == "dare" and not view.can_buy_dare then
        self._deal.kind = "dialogue"
        self:refresh_chat_chrome()
    end
    local show_kind_dialogue = compose and not is_no_peek
    local dare_enabled = show_kind_dialogue and view.can_buy_dare == true
    local show_kind_dare = show_kind_dialogue and (dare_enabled or view.mode == "hell")
    self:mask_deal_hand(show and (compose or self.ipc:is_seat_mcp_active("player")))
    local ability = self.executor.active_abilities and self.executor.active_abilities.select_trick_card
    local description = show and safe_prop(safe_prop(ability, "WB Cards", nil), "WB_CommonDialogue", nil)
    self:mask_deal_description(description)
    self:dl_vis(e.bill_blocker, show and 0 or 1)
    if e.bill then
        local widget = e.bill.w
        if show and (e.bill.title ~= st.title or e.bill.line ~= st.text) then
            e.bill.title, e.bill.line = st.title, st.text
            safe_call(widget, "Change Manual", true, true, make_ftext("交易"), make_ftext(st.title),
                make_ftext(compose and "" or st.text), make_ftext(""))
            safe_call(safe_prop(widget, "WidgetSwitcher_Bottom", nil), "SetVisibility", 2)
            if not e.offer_amount then
                e.offer_amount = dl_text(self._dl, "", 24, DIR_COLORS.text, {
                    anchor = { X = 0.5, Y = 0.72 }, align = { X = 0.5, Y = 0.5 }, pos = { X = 0, Y = 16 } })
            end
        end
        local opening = show and e.bill.vis ~= 3
        self:dl_vis(e.bill, show and 3 or 1)
        if opening then safe_call(widget, "Request In") end
        self:dl_vis(e.offer_amount, compose and 3 or 1)
        if compose then self:dl_set_text(e.offer_amount, st.text) end
    else
        for _, key in ipairs({ "strip_bg", "bill_title", "strip" }) do
            self:dl_vis(e[key], show and 3 or 1)
        end
    end
    self:dl_vis(e.bill_clock, (show and st.clock) and 3 or 1)
    self:dl_vis(e.bill_price, (show and (not compose or is_no_peek)) and 3 or 1)
    self:dl_vis(e.bill_status, (show and not compose and not st.controls) and 3 or 1)
    -- All interactive deal buttons use Visible (0) while shown so mouse clicks never penetrate to glasses/cards
    self:dl_vis(e.deal_minus50, compose and 0 or 1)
    self:dl_vis(e.deal_minus, compose and 0 or 1)
    self:dl_vis(e.deal_plus, compose and 0 or 1)
    self:dl_vis(e.deal_plus50, compose and 0 or 1)
    self:dl_vis(e.deal_kind_dialogue, show_kind_dialogue and 0 or 1)
    self:dl_vis(e.deal_kind_dare, show_kind_dare and 0 or 1)
    self:dl_vis(e.deal_cancel, compose and 0 or 1)
    self:dl_vis(e.deal_yes, counter and 0 or 1)
    self:dl_vis(e.deal_no, counter and 0 or 1)
    if not show then return end
    self:dl_set_text(e.bill_title, st.title)
    self:dl_set_text(e.bill_clock, st.clock or "")
    self:dl_set_text(e.strip, st.text)
    self:dl_set_text(e.bill_price, compose and st.status or st.price)
    self:dl_set_text(e.bill_status, st.status)
    self:dl_set_pos(e.bill_price, is_no_peek and -60 or -192, 82)
    if show_kind_dialogue then
        local is_dlg = self._deal.kind == "dialogue"
        self:dl_set_text(e.deal_kind_dialogue, is_dlg and "● 买台词" or "买台词")
    end
    if show_kind_dare then
        local is_dare = dare_enabled and self._deal.kind == "dare"
        self:dl_set_text(e.deal_kind_dare, (not dare_enabled) and "逼推杯 · 不可用" or (is_dare and "● 逼推杯" or "逼推杯"))
        e.deal_kind_dare.disabled = not dare_enabled
    elseif e.deal_kind_dare ~= nil then
        e.deal_kind_dare.disabled = false
    end
    local mx, my = self:get_mouse_canvas()
    local cw, ch = self:get_canvas_size(now)
    local bill_btns = {
        e.deal_minus50, e.deal_minus, e.deal_plus, e.deal_plus50,
        e.deal_kind_dialogue, e.deal_kind_dare, e.deal_cancel,
        e.deal_yes, e.deal_no,
    }
    for i = 1, #bill_btns do
        local b = bill_btns[i]
        if b ~= nil and b.vis ~= 1 and is_valid(b.hit or b.w) then
            local over = rect_has(modal.layout_rect(b, cw, ch), mx, my)
            if b == e.deal_kind_dialogue then
                style_deal_button(self, b, over, { active = (self._deal.kind == "dialogue") })
            elseif b == e.deal_kind_dare then
                style_deal_button(self, b, over, { active = (dare_enabled and self._deal.kind == "dare"), disabled = not dare_enabled })
            else
                style_deal_button(self, b, over or (b == e.deal_yes and self._dir_hover ~= "deal_no"), {})
            end
        end
    end
end

-- round_settlement also covers card movies and shuffling. Only the current
-- Cheer ability's native result widget can put the correction on screen.
function ui_immersion:render_floor_delta(label, view, now)
    local gain = self._floor_delta
    if not gain then return end
    local cheer = gain.cheer
    if cheer ~= self.executor.pending_cheer or view.phase ~= "round_settlement" then
        self._floor_delta = nil
        self:dl_vis(label, 1)
        return
    end
    local result = safe_prop(cheer.ability, "WB Result", nil)
    if not widget_is_shown(result) then
        if gain.at then self._floor_delta = nil end
        self:dl_vis(label, 1)
        return
    end
    gain.at = gain.at or now
    local age = now - gain.at
    if age >= 1.5 then
        self._floor_delta = nil
        self:dl_vis(label, 1)
        return
    end
    local cw, ch = self:get_canvas_size(now)
    -- Above the native bottle value on Femme's side, away from both meter titles.
    self:dl_set_pos(label, (cw or 1920) * 0.105, (ch or 1080) * 0.485 - age * 18)
    self:dl_set_text(label, "加浓  +" .. gain.delta)
    self:dl_set_opacity(label, math.min(1, (1.5 - age) * 2))
    self:dl_vis(label, 3)
end

function ui_immersion:render_directive_layer(view, now)
    local dl = self._dl
    if dl == nil then
        return
    end
    local e = dl.e
    local hover = self._dir_hover

    -- Only the local player sees the risk reminder, before committing the native card.
    local show_warning = view.hypnosis_hand_phase == true and view.pukey_kiss_in_hand and not self.ipc:is_seat_mcp_active("player")
        and not self._dir_panel.open and not self._dir_point and not self._dir_strip.visible
    self:dl_vis(e.kiss_warning, show_warning and 3 or 1)

    -- 吧台交易 entry: appears ONLY when usable with a brief restrained fade-in + subtle border glow;
    -- completely collapsed (zero footprint, zero click interception) whenever unavailable.
    local de = self._dir_deal_entry or { visible = false }
    local show_deal_entry = de.visible and not self._dir_strip.visible and not self.chat_open
        and not self._dir_panel.open and not self._dir_point and self._dir_roll == nil
        and not self:is_directive_movie_active() and not self:is_hand_check_open()
        and not self:is_any_page_open() and not self:is_any_modal_open()
        and not pure_battle_panel_open() and not self:is_game_menu_open()
    local anim = self._deal_entry_anim
    if show_deal_entry then
        if (not anim.shown) or anim.kind ~= de.kind then
            anim.shown = true
            anim.kind = de.kind
            anim.appeared_at = now
        end
        local age = math.max(0.0, now - (anim.appeared_at or now))
        local btn_fade = clamp(0.18 + 0.82 * (age / DEAL_ENTRY_FADE_IN_S), 0.18, 1.0)
        self:dl_set_text(e.deal_btn, deal_safe(de.label))
        style_deal_button(self, e.deal_btn, de.enabled and hover == "deal_btn")
        self:dl_set_opacity(e.deal_btn, (de.enabled and 1.0 or 0.55) * btn_fade)
        self:dl_vis(e.deal_btn, 0)
        if e.deal_btn_glow ~= nil then
            if age < DEAL_ENTRY_GLOW_S then
                local peak_t = 0.22
                local glow_op = (age < peak_t) and (0.16 + 0.39 * (age / peak_t))
                    or (0.55 * (1.0 - (age - peak_t) / (DEAL_ENTRY_GLOW_S - peak_t)))
                self:dl_set_opacity(e.deal_btn_glow, clamp(glow_op, 0.0, 0.55))
                self:dl_vis(e.deal_btn_glow, 3) -- HitTestInvisible halo only
            else
                self:dl_set_opacity(e.deal_btn_glow, 0.0)
                self:dl_vis(e.deal_btn_glow, 1)
            end
        end
    else
        anim.shown = false
        anim.kind = nil
        style_deal_button(self, e.deal_btn, false)
        if self._dir_hover == "deal_btn" then
            self._dir_hover = nil
        end
        self:dl_vis(e.deal_btn, 1)
        if e.deal_btn_glow ~= nil then
            self:dl_set_opacity(e.deal_btn_glow, 0.0)
            self:dl_vis(e.deal_btn_glow, 1)
        end
    end

    self:render_deal_bill(view, now)
    self:render_floor_delta(e.floor_delta, view, now)

    -- Table overlays anchored to the glasses
    local ov = self._dir_overlays or {}
    if view.phase ~= "player_turn" and view.phase ~= "player_select_glass" and view.phase ~= "goddess_shuffle_window" then
        ov = { first_wait = ov.first_wait }
    end
    local need_pos = ov.force ~= nil or ov.stamp ~= nil or self._dir_point ~= nil
    local gp = need_pos and self:get_glass_canvas_positions(now) or nil
    local below = 72
    self:sync_dare_glow(ov.dare and ov.dare.position, view)
    if ov.force and gp and gp[ov.force.position] then
        local p = gp[ov.force.position]
        self:dl_set_text(e.force_txt, ov.force.text)
        self:dl_set_pos(e.force_txt, p.x, p.y + below)
        self:dl_vis(e.force_txt, 3)
    else
        self:dl_vis(e.force_txt, 1)
    end
    if ov.stamp and gp and gp[ov.stamp] then
        local p = gp[ov.stamp]
        self:dl_set_pos(e.stamp_cover, p.x, p.y)
        self:dl_set_text(e.stamp_cover, e.stamp_img ~= nil and "" or DIR_FIRST_STAMP_TEXT)
        e.stamp_cover.stamp_text = DIR_FIRST_STAMP_TEXT
        self:dl_vis(e.stamp_cover, 0) -- Visible to hit testing
        if e.stamp_img ~= nil then
            self:dl_set_pos(e.stamp_img, p.x, p.y + 132)
            self:dl_vis(e.stamp_img, 3)
        end
    else
        self:dl_vis(e.stamp_cover, 1)
        self:dl_vis(e.stamp_img, 1)
    end
    -- Native glass input is already live while the AI makes its first pick.
    if ov.first_wait and not self.ipc:is_seat_mcp_active("player") then
        local fp_owner = is_valid(dl.host) and dl.host or nil
        self:acquire_input_lock("first_pick", self:get_cached_pc(), "TipsyMCP_FirstPick", 45, fp_owner)
    elseif self._locks.first_pick then
        self:release_input_lock("first_pick", self:get_cached_pc())
    end
    self:dl_vis(e.first_wait, ov.first_wait and not self._dir_panel.open and 3 or 1)

    self:render_point_mode()
    self:render_effect_panel()
end

--- Debug/test snapshot of what the directive layer currently shows.
function ui_immersion:get_directive_ui_state()
    return {
        slot = self._dir_slot_state, deal_entry = self._dir_deal_entry, strip = self._dir_strip,
        overlays = self._dir_overlays, panel_open = self._dir_panel.open == true,
        panel_entries = self._dir_panel.entries, point_mode = self._dir_point ~= nil,
        roll_active = self._dir_roll ~= nil, deal = self._deal, chat_mode = self.chat_mode,
        native_card_visible = self._hyp_hand ~= nil, layer = self._dl,
        deal_entry_anim = self._deal_entry_anim, chat_fab = self._chat_fab_state,
    }
end
return ui_immersion
