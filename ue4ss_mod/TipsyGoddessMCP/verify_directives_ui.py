"""Offline Lua 5.4 suite for the v2.0 directive UI (P4): ui_immersion.lua directives layer + hotkeys.lua H/B/Enter/Esc.

Covers 催眠手牌与手牌阶段 · H 热键 · 判定演出回调恰好一次 · 四个催眠选项与指定杯流程 ·
「用催眠卡发送」和普通聊天 · 手牌溢出 · 吻我短片与醉酒度滚动 · 敢留印记 · 「她已抢先拿走」印记 ·
交易条倒计时 / 还价 Enter/Esc / 成交 toast
且交易文案无「催眠」 · 原生和探索场景隐藏 · 加浓结算补差 · 纹理加载失败退回文字 · Esc/Enter 不破坏聊天框行为.

Run standalone (same style as verify_offline.py's fake-UE suites):

    uv run --locked --extra dev python ue4ss_mod/TipsyGoddessMCP/verify_directives_ui.py

Also exposes run_directives_ui_suite(lua) for a prepared lupa LuaRuntime caller.
"""

from __future__ import annotations

import re
import sys
import tempfile
from pathlib import Path

MOD_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = MOD_DIR / "Scripts"

# Methods the pre-wired ui_immersion.lua pipeline + hotkeys.lua call (regression guard for the
# half-finished predecessor merge where these were missing and ui_immersion.new crashed).
REQUIRED_UI_METHODS = [
    "init_directive_ui_state", "tick_directives_ui", "refresh_chat_hypnosis_pill", "handle_directive_escape",
    "handle_directive_chat_commit", "on_directive_chat_closed", "directive_chat_side_click", "toggle_deal_kind",
    "chat_mode_allows_empty_submit", "chat_send_with_hypnosis", "directive_chat_pill_text", "directive_chat_key_hint",
    "directive_chat_hint_text", "get_directive_ui_state", "play_hypnosis_roll", "on_directive_event",
    "open_hypnosis_effect_panel", "open_deal_bar", "hotkey_play_hypnosis", "handle_directive_enter",
    "compute_hypnosis_slot_state", "compute_effect_panel_entries", "compute_deal_strip", "compute_glass_overlays",
    "compute_deal_entry_state", "directive_event_toast", "choose_hypnosis_effect_from_panel",
    "choose_force_glass_target", "play_kiss_presentation", "respond_deal_counter", "submit_deal_compose",
    "recover_failed_presentation", "reset_for_scene_change", "open_hand_check_view",
    "is_hand_check_open", "get_unified_hand_order",
]


def check_static() -> list[str]:
    """Static guards: deal copy never mentions 催眠; all required methods defined; hotkeys wired."""
    errors: list[str] = []
    ui_src = (SCRIPTS_DIR / "ui_immersion.lua").read_text(encoding="utf-8")
    deal_src = (SCRIPTS_DIR / "directive_deal_ui.lua").read_text(encoding="utf-8")
    hk_src = (SCRIPTS_DIR / "hotkeys.lua").read_text(encoding="utf-8")

    for name in REQUIRED_UI_METHODS:
        on_host = f"function ui_immersion:{name}(" in ui_src
        on_deal = f"ui_immersion.{name} = deal_ui.{name}" in ui_src and f"function deal:{name}(" in deal_src
        if not (on_host or on_deal):
            errors.append(f"ui_immersion.lua missing ui_immersion:{name}")

    for m in re.finditer(r'"([^"\n]+)"', ui_src + "\n" + deal_src):
        s = m.group(1)
        if "交易" in s and "催眠" in s:
            errors.append(f"ui_immersion.lua deal copy must not mention 催眠: {s!r}")

    for needle in ("hotkey_play_hypnosis", "open_deal_bar", "handle_directive_enter", "directives.hotkeys",
                   "handle_chat_enter_key"):
        if needle not in hk_src:
            errors.append(f"hotkeys.lua missing directive wiring: {needle}")
    return errors


LUA_SUITE = r"""
function()
    local saved = {
        FindFirstOf = _G.FindFirstOf, FindAllOf = _G.FindAllOf,
        StaticFindObject = _G.StaticFindObject, StaticConstructObject = _G.StaticConstructObject,
        FText = _G.FText, FName = _G.FName, clock = os.clock,
        RegisterKeyBind = _G.RegisterKeyBind, Key = _G.Key, ExecuteInGameThread = _G.ExecuteInGameThread,
    }
    local fake_now = 20000.0
    os.clock = function() return fake_now end

    local ok_all, err_all = pcall(function()
        local json = require("json")
        local function ftext(s) return { ToString = function() return s end } end
        _G.FText = ftext
        _G.FName = ftext
        _G.ExecuteInGameThread = nil

        local function mk_widget(kind, strict)
            local w = { kind = kind, texts = {}, children = {}, _valid = true, _strict = strict == true }
            w.IsValid = function(self) return self._valid == true end
            w.Invalidate = function(self) self._valid = false end
            w.SetText = function(self, ft)
                assert(self._valid, "SetText called on invalid " .. tostring(self.kind))
                local s = (type(ft) == "table" and ft.ToString) and ft:ToString() or tostring(ft)
                self.text = s
                self.texts[#self.texts + 1] = s
            end
            w.SetVisibility = function(self, v)
                assert(self._valid, "SetVisibility called on invalid " .. tostring(self.kind))
                self.vis = v
            end
            w.GetVisibility = function(self)
                assert(self._valid, "GetVisibility called on invalid " .. tostring(self.kind))
                return self.vis
            end
            w.SetRenderOpacity = function(self, v)
                assert(self._valid, "SetRenderOpacity called on invalid " .. tostring(self.kind))
                self.opacity = v
            end
            w.SetRenderScale = function(self, v)
                assert(self._valid, "SetRenderScale called on invalid " .. tostring(self.kind))
                self.scale = v.X
            end
            w.SetRenderTranslation = function(self, v)
                assert(self._valid, "SetRenderTranslation called on invalid " .. tostring(self.kind))
                self.lift = v.Y
            end
            w.SetBrushColor = function(self, c)
                assert(self._valid, "SetBrushColor called on invalid " .. tostring(self.kind))
                self.brush = c
            end
            w.SetPadding = function(self, p)
                assert(self._valid, "SetPadding called on invalid " .. tostring(self.kind))
                self.padding = p
            end
            w.SetContent = function(self, c)
                assert(self._valid, "SetContent called on invalid " .. tostring(self.kind))
                self.content = c
                if type(c) == "table" then c._parent = self end
            end
            w.AddToViewport = function(self, z)
                assert(self._valid, "AddToViewport called on invalid " .. tostring(self.kind))
                self._in_viewport = true
                self._z = z
            end
            w.RemoveFromParent = function(self)
                self._in_viewport = false
                if self._parent and type(self._parent.children) == "table" then
                    for idx, ch in ipairs(self._parent.children) do
                        if ch == self then
                            table.remove(self._parent.children, idx)
                            break
                        end
                    end
                end
                self._parent = nil
            end
            w.ClearChildren = function(self)
                for _, ch in ipairs(self.children) do
                    if type(ch) == "table" then ch._parent = nil end
                end
                self.children = {}
            end
            w.RemoveChild = function(self, c)
                assert(self._valid, "RemoveChild called on invalid " .. tostring(self.kind))
                for idx, ch in ipairs(self.children) do
                    if ch == c then
                        table.remove(self.children, idx)
                        if type(c) == "table" then c._parent = nil end
                        return true
                    end
                end
                return false
            end
            w.GetChildrenCount = function(self)
                assert(self._valid, "GetChildrenCount called on invalid " .. tostring(self.kind))
                return #self.children
            end
            w.GetChildAt = function(self, i)
                assert(self._valid, "GetChildAt called on invalid " .. tostring(self.kind))
                return self.children[i + 1]
            end
            w.IsInViewport = function(self) return self._valid and self._in_viewport ~= false end
            w.IsVisible = function(self) return self._valid and self.vis ~= 1 and self.vis ~= 2 end
            w.IsPressed = function(self) return self._valid and self._pressed == true end
            w.IsHovered = function(self) return self._valid and self._hovered == true end
            w.HasKeyboardFocus = function(self) return self._valid and self._focused == true end
            w.GetParent = function(self) return self._valid and self._parent or nil end
            w.GetText = function(self) return ftext(self.text or "") end
            return setmetatable(w, { __index = function(self, k)
                if type(k) == "string" and k:find("^AddChild") then
                    return function(s, c)
                        assert(s._valid, tostring(k) .. " called on invalid " .. tostring(s.kind))
                        if type(c) == "table" then
                            c._parent = s
                            s.children[#s.children + 1] = c
                        end
                        return mk_widget("slot")
                    end
                end
                if rawget(self, "_strict") then
                    return nil
                end
                return function() return nil end
            end })
        end

        local constructed = {}
        local input_calls = {}
        local wbl = {
            IsValid = function() return true end,
            Create = function(_, _, cls)
                local widget = mk_widget("UserWidget")
                if cls.kind == "choice" then
                    widget.NavButton = mk_widget("NavButton")
                    widget.NavText = mk_widget("NavText")
                end
                return widget
            end,
            SetInputMode_GameOnly = function() input_calls[#input_calls + 1] = "GameOnly" end,
            SetInputMode_GameAndUIEx = function() input_calls[#input_calls + 1] = "GameAndUI" end,
            SetFocusToGameViewport = function() input_calls[#input_calls + 1] = "FocusViewport" end,
        }
        -- Viewport 3840x2160 at DPI scale 2 -> canvas 1920x1080
        local mouse = { vx = 0.0, vy = 0.0, px = 0.0, py = 0.0 }
        local wll = {
            IsValid = function() return true end,
            GetViewportSize = function() return { X = 3840.0, Y = 2160.0 } end,
            GetViewportScale = function() return 2.0 end,
            GetMousePositionOnViewport = function() return { X = mouse.vx, Y = mouse.vy } end,
            GetMousePositionOnPlatform = function() return { X = mouse.px, Y = mouse.py } end,
        }
        local sbl = {
            IsValid = function() return true end,
            LocalToAbsolute = function(_, geo) return geo.tl end,
            GetAbsoluteSize = function(_, geo) return geo.size end,
        }
        _G.StaticFindObject = function(path)
            if path:find("WB_ChoiseSimpleButton_C", 1, true) then return mk_widget("choice") end
            if path == "/Script/UMG.Default__WidgetBlueprintLibrary" then return wbl end
            if path == "/Script/Bacchus.BCS_SkillItemDataAsset" then return { IsValid = function() return true end, path = path } end
            if path == "/Script/UMG.Default__WidgetLayoutLibrary" then return wll end
            if path == "/Script/UMG.Default__SlateBlueprintLibrary" then return sbl end
            -- KismetRenderingLibrary deliberately absent: texture load must fail -> text/colour fallback
            if type(path) == "string" and path:find("^/Script/UMG%.") and not path:find("Default__") then
                return { IsValid = function() return true end, path = path }
            end
            return nil
        end
        _G.StaticConstructObject = function(cls)
            constructed[#constructed + 1] = tostring(cls.path)
            return mk_widget(cls.path)
        end

        local reg_keybind_calls = 0
        _G.Key = setmetatable({}, { __index = function(_, k) return k end })
        _G.RegisterKeyBind = function() reg_keybind_calls = reg_keybind_calls + 1 end

        local pc = mk_widget("pc")
        pc.bShowMouseCursor = false
        local key_down, key_just = {}, {}
        local function key_id(k)
            if type(k) == "table" then
                local kn = k.KeyName
                if type(kn) == "table" and kn.ToString then return kn:ToString() end
                return tostring(kn or "")
            end
            return tostring(k or "")
        end
        pc.IsInputKeyDown = function(_, k) return key_down[key_id(k)] == true end
        pc.WasInputKeyJustPressed = function(_, k) return key_just[key_id(k)] == true end
        local locks = { acquired = 0, released = 0 }
        local lock_sub = {
            IsValid = function() return true end,
            AcquireLock = function(_, _, _, max_s)
                assert(type(max_s) == "number" and max_s > 0, "input lock must carry a MaxSeconds cap")
                locks.acquired = locks.acquired + 1
            end,
            ReleaseLocksByOwner = function() locks.released = locks.released + 1 end,
            IsInputLocked = function() return false end,
        }
        local playing = false
        local main_sub = { IsValid = function() return true end, IsInGamePhase = function() return playing end }
        _G.FindFirstOf = function(cls)
            if cls == "BP_PlayerController_MainGame_C" then return pc end
            if cls == "BCS_InputLockSubsystem" then return lock_sub end
            if cls == "BCS_MainGameSubsystem" then return main_sub end
            return nil
        end
        _G.FindAllOf = function() return {} end

        local config = require("config")
        local ipc_mod = require("ipc")
        local ui_immersion = require("ui_immersion")
        local hotkeys_mod = require("hotkeys")
        config.ipc.dir = TIPSY_TEST_IPC_DIR_UI

        -- ---- fake executor (contract §7): records every human_* call, serves a scripted view ----
        local exec = { view = nil, table_gen = 1, calls = {}, play_calls = 0, choose_calls = 0,
                       offer_calls = 0, respond_calls = 0 }
        exec.get_directives_view = function(selfx) return selfx.view end
        exec.human_play_hypnosis = function(selfx, opts)
            selfx.play_calls = selfx.play_calls + 1
            selfx.calls[#selfx.calls + 1] = { name = "human_play_hypnosis", opts = opts }
            return { ok = true }
        end
        exec.human_choose_hypnosis_effect = function(selfx, effect, params)
            selfx.choose_calls = selfx.choose_calls + 1
            selfx.calls[#selfx.calls + 1] = { name = "human_choose_hypnosis_effect", effect = effect, params = params }
            return { ok = true }
        end
        exec.human_offer_deal = function(selfx, kind, price, text)
            selfx.offer_calls = selfx.offer_calls + 1
            selfx.calls[#selfx.calls + 1] = { name = "human_offer_deal", kind = kind, price = price, text = text }
            return { ok = true }
        end
        exec.human_respond_deal_counter = function(selfx, accept, deal_id)
            selfx.respond_calls = selfx.respond_calls + 1
            selfx.calls[#selfx.calls + 1] = { name = "human_respond_deal_counter", accept = accept, deal_id = deal_id }
            selfx.view.pending_deal = nil
            return { ok = true }
        end

        local ipc_client = ipc_mod.new(config, {})
        local ui = ui_immersion.new(config, ipc_client)
        local logs = {}
        local orig_log = ui.log
        ui.log = function(selfx, msg)
            logs[#logs + 1] = tostring(msg)
            return orig_log(selfx, msg)
        end
        local function logged(pat)
            for _, l in ipairs(logs) do if l:find(pat, 1, true) then return true end end
            return false
        end
        local pushed = {}
        ui.ipc.push_human_chat = function(_, txt, tgt)
            pushed[#pushed + 1] = { text = txt, target = tgt }
            return #pushed
        end

        local hk = hotkeys_mod.new(config, ipc_client, ui, exec) -- attach_executor happens here
        hk:install()

        assert(reg_keybind_calls == 0, "hotkeys/ui must NEVER call off-GameThread RegisterKeyBind")
        local function has_hk(inst, ue_name)
            for _, b in ipairs(inst.bindings or {}) do
                if b.ue_key_name == ue_name then return true end
            end
            return false
        end
        assert(has_hk(hk, "H") and has_hk(hk, "B") and has_hk(hk, "Enter") and has_hk(hk, "Escape")
            and has_hk(hk, "T") and has_hk(hk, "F5") and has_hk(hk, "F7"),
            "H / B / Enter / Esc / T / F5 / F7 must all be bound on GameThread (existing hotkeys intact)")

        -- GameThread input simulator matching the old binds.* helpers without off-GameThread RegisterKeyBind
        local KEY_ALIAS = {
            ESCAPE = "Escape", RETURN = "Enter", LEFT_MOUSE_BUTTON = "LeftMouseButton",
        }
        local function make_binds(inst)
            return setmetatable({}, {
                __index = function(_, k)
                    local ue = KEY_ALIAS[k] or k
                    if ue == "LeftMouseButton" then
                        return function()
                            key_just.LeftMouseButton = true
                            key_down.LeftMouseButton = true
                        end
                    end
                    if not has_hk(inst, ue) then return nil end
                    return function()
                        key_just[ue] = true
                        key_down[ue] = true
                        inst:tick_game_thread()
                        key_down[ue] = false
                        key_just[ue] = false
                        inst:tick_game_thread()
                    end
                end,
            })
        end
        local binds = make_binds(hk)

        local function tick(seconds)
            local t = 0
            repeat
                fake_now = fake_now + 0.05
                t = t + 0.05
                hk:tick_game_thread()
                ui:tick_game_thread()
                key_down.LeftMouseButton = false
                key_just.LeftMouseButton = false
            until t >= (seconds or 0.05)
        end
        local function A(cond, msg)
            if not cond then
                error(msg or "assert failed", 2)
            end
        end
        local function last_call()
            return exec.calls[#exec.calls]
        end
        local function no_hyp(s)
            return tostring(s):find("催眠", 1, true) == nil
        end

        -- Regression for the predecessor's half-merge: every method the pipeline calls must exist
        for _, name in ipairs({
            "init_directive_ui_state", "tick_directives_ui", "refresh_chat_hypnosis_pill", "handle_directive_escape",
            "handle_directive_chat_commit", "on_directive_chat_closed", "directive_chat_side_click", "toggle_deal_kind",
            "chat_mode_allows_empty_submit", "chat_send_with_hypnosis", "directive_chat_pill_text",
            "directive_chat_key_hint", "directive_chat_hint_text", "get_directive_ui_state", "play_hypnosis_roll",
            "on_directive_event", "open_hypnosis_effect_panel", "open_deal_bar", "hotkey_play_hypnosis",
            "handle_directive_enter",
        }) do
            A(type(ui_immersion[name]) == "function", "missing ui_immersion method: " .. name)
        end

        -- ---- scripted view helpers (contract §3 snapshot shape) ----
        local function cp(v)
            if type(v) ~= "table" then return v end
            local o = {}
            for k, x in pairs(v) do o[k] = cp(x) end
            return o
        end
        local function set_view(over)
            local v = {
                phase = "player_turn", hypnosis_hand_phase = true, can_buy_dare = true, mode = "hell",
                enabled = true, goddess_is_mcp = true, deal_enabled = true, deal_index = 3, cheers_count = 2,
                table_gen = exec.table_gen,
                dare = { enabled = true, uses_remaining = 1, status = "none", via_deal = false },
                hypnosis = {
                    enabled = true, mod_hand = {}, mod_hand_count = 0, current_chance = 0.65, chance_stage = "B",
                    pending_effect_choice = false, kiss_sync_used = false,
                    available_effects = { "goddess_first", "force_glass", "kiss_sync", "no_drink_taunt", "dialogue_only" },
                },
                conflicting_native_cards = {},
                glasses = {
                    { position = "left", consumed = false, abv = 1 },
                    { position = "center", consumed = false, abv = 5 },
                    { position = "right", consumed = false, abv = 9 },
                },
            }
            if over ~= nil then
                for k, x in pairs(over) do v[k] = x end
            end
            exec.view = v
            return v
        end
        local function held_card(playable, reason)
            return {
                hypnosis = {
                    enabled = true, mod_hand_count = 1,
                    mod_hand = { { index = 0, id = "MOD_HYPNOSIS", name = "催眠", playable = playable,
                                   unplayable_reason = reason, min_alcohol = 8, success_chance = 0.65 } },
                    current_chance = 0.65, chance_stage = "B", pending_effect_choice = false, kiss_sync_used = false,
                    available_effects = { "goddess_first", "force_glass", "kiss_sync", "no_drink_taunt", "dialogue_only" },
                },
            }
        end

        -- ==================================================================
        -- A. The active native hand panel owns presentation and input.
        local hand, picker, ability = mk_widget("hand"), mk_widget("switcher"), mk_widget("ability")
        hand.WidgetSwitcher = picker
        ability["WB Cards"] = hand
        exec.active_abilities = { select_trick_card = ability }
        local page, presses, resyncs = nil, {}, 0
        exec.register_hook_once = function(_, path, callback)
            if not presses[path] then presses[path] = callback end
            return true
        end
        local function press(card)
            local _, callback = next(presses)
            callback({ get = function() return card end })
        end
        picker.GetActiveWidget = function() return page end
        hand.SyncHandCards = function(_, items)
            resyncs = resyncs + 1
            page = mk_widget("panel")
            page.GetChildrenCount = function(p) return #p.children end
            page.GetChildAt = function(p, i) return p.children[i + 1] end
            for _, item in ipairs(items) do
                local c = mk_widget("skillcard")
                c.SkillData, c.Image = item, mk_widget("image")
                c.Image.SetColorAndOpacity = function(img, v)
                    img.tint = v.R
                    img.ColorAndOpacity = { R = v.R, G = v.G, B = v.B, A = v.A }
                end
                c.IsBeingNavigated = function(card) return card.navigated == true end
                page.children[#page.children+1] = c
            end
        end
        local native = { mk_widget("trick1"), mk_widget("trick2") }
        hand:SyncHandCards(native)
        ui:toggle_hypnosis_skin()
        ui._dir_tex.card = mk_widget("texture")

        -- ==================================================================
        set_view(held_card(true, nil))
        tick(0.8)
        binds.H()
        binds.B()
        A(not ui.in_match_ui and not ui._dl and not ui.chat_open and exec.play_calls == 0 and locks.acquired == 0,
            "Continue into bar exploration must not mount the deal bar or take native interaction input")
        playing = true
        tick(0.8)
        A(ui.in_match_ui == true, "in-match scene detection")
        A(ui._dl ~= nil and ui._dl.canvas ~= nil, "directive layer mounted")
        A(#page.children == 3 and page.children[1].SkillData == native[1] and page.children[2].SkillData == native[2]
            and page.children[3].SkillData.Icon == ui._dir_tex.card and resyncs == 2, "one stable native fan in hand order")
        A(logged("text/colour fallback"), "texture fallback must be logged")
        for _, p in ipairs(constructed) do
            A(p ~= "/Script/UMG.Button", "directive layer must not construct UMG Buttons")
        end
        local st = ui._dir_slot_state
        A(st.visible == true and st.playable == true, "playable card slot visible & playable")
        A(st.chance_text == "65%", "chance text 65%, got " .. tostring(st.chance_text))
        A(st.tooltip:find("65%", 1, true) ~= nil and st.tooltip:find("H", 1, true) ~= nil,
            "playable tooltip shows chance + hotkey: " .. tostring(st.tooltip))
        A(page.children[3].Image.tint == 1, "a playable hypnosis card has native brightness")

        binds.H()
        tick(0.05)
        A(exec.play_calls == 1 and last_call().name == "human_play_hypnosis" and last_call().opts == nil,
            "H hotkey must call human_play_hypnosis(nil)")

        press(page.children[1])
        local stale = page.children[3]
        hand:SyncHandCards({native[2]})
        tick(0.3)
        A(#page.children == 2 and page.children[1].SkillData == native[2], "native hand refresh changes fan size")
        press(stale)
        local current = page.children[2]
        current.navigated = true
        tick(0.2)
        local tip = ui._dl.e.tip
        A(tip.vis == 3 and tip.text:find("65%", 1, true) and tip.text:find("烂醉 Lv. 1", 1, true)
            and tip.text:find("交谈", 1, true) and tip.text:find("每桌限一次", 1, true),
            "hover explains cost and effects even when the native widget is unavailable")
        A(exec.play_calls == 1, "native cards, old widgets and focus do not cast hypnosis")
        -- Regression (Bug #1B): if native BP resets card.Image.ColorAndOpacity back to 0.2 while playable,
        -- tick_hypnosis_hand heals it back to 1.0 immediately on the next tick.
        current.Image.ColorAndOpacity = { R = 0.2, G = 0.2, B = 0.2, A = 1 }
        current.Image.tint = 0.2
        tick(0.05)
        A(current.Image.tint == 1, "native BP tint drift must heal back to 1.0 when hypnosis is playable")
        -- Regression (Bug #1A): while SelectTrickCard hand is already shown during goddess_shuffle_window
        -- (hypnosis_hand_phase=false), hovering the hypnosis card MUST STILL hide the blank native
        -- WB_CommonDialogue and display our full hypnosis preview with the wait reason, then brighten
        -- back to 1.0 as soon as player_turn starts.
        local native_dlg = mk_widget("WB_CommonDialogue")
        native_dlg.RenderOpacity = 1.0
        hand.WB_CommonDialogue = native_dlg
        local sw_view = held_card(false, "梵正在注视酒杯，请稍候")
        sw_view.phase = "goddess_shuffle_window"
        sw_view.hypnosis_hand_phase = false
        set_view(sw_view)
        tick(0.15)
        A(current.Image.tint == 0.2, "card is dimmed during goddess_shuffle_window")
        A(native_dlg.opacity == 0, "blank native WB_CommonDialogue must be hidden during goddess_shuffle_window hover")
        A(tip.vis == 3 and tip.text:find("催眠", 1, true) and tip.text:find("梵正在注视酒杯", 1, true),
            "hover during goddess_shuffle_window shows full hypnosis preview, got: " .. tostring(tip.text))
        set_view(held_card(true, nil))
        tick(0.15)
        A(current.Image.tint == 1, "card immediately brightens back to 1.0 once player_turn begins")
        hand.WB_CommonDialogue = nil
        press(current)
        A(exec.play_calls == 2, "native press plays once")
        set_view({})
        tick(0.3)
        A(#page.children == 1 and page.children[1].SkillData == native[2] and tip.vis == 1,
            "spending hypnosis restores the remaining native card")

        -- ==================================================================
        -- B. 不可打压暗 + 原因（含 json.null 原因回退）
        -- ==================================================================
        set_view(held_card(false, "这桌已经打出过催眠卡"))
        tick(0.2)
        st = ui._dir_slot_state
        A(st.visible == true and st.playable == false, "unplayable card slot state")
        A(st.tooltip:find("这桌已经打出过催眠卡", 1, true) ~= nil, "tooltip must show the unplayable reason")
        A(st.heading == "催眠" and st.main:find("65%", 1, true), "tooltip must show the current chance")
        A(page.children[2].Image.tint == 0.2, "blocked card uses native unavailable tint")

        set_view(held_card(false, json.null))
        tick(0.2)
        st = ui._dir_slot_state
        A(st.playable == false and st.reason == "现在不能打出", "json.null reason falls back to a generic reason")

        -- The native hand keeps its selected card and restores its original appearance on exit.
        do
            local old_find, old_create = _G.StaticFindObject, wbl.Create
            local original = mk_widget("dialogue")
            original.RenderOpacity = 0.7
            hand.WB_CommonDialogue = original
            ability["WB Cards"] = hand
            exec.active_abilities = { select_trick_card = ability }
            local cls, preview = mk_widget("class"), mk_widget("preview")
            _G.StaticFindObject = function(path)
                if path:find("WB_CommonDialogue_C", 1, true) then return cls end
                return old_find(path)
            end
            wbl.Create = function(lib, owner, widget_class, pc)
                if widget_class == cls then return preview end
                return old_create(lib, owner, widget_class, pc)
            end
            preview.WidgetSwitcher_Bottom = mk_widget("switcher")
            preview["Change Manual"] = function(self, red, _, category, title, desc)
                self.red, self.title, self.desc = red, title:ToString(), desc:ToString()
            end
            local v = set_view(held_card(false, "醉酒度不足（需要 28）"))
            v.hypnosis.mod_hand[1].min_alcohol = 28
            v.hypnosis_tax = 20
            page.children[2].navigated = true
            tick(0.2)
            local cost = ui._dl.e.hand_cost
            A(preview.vis == 3 and preview.red and original.opacity == 0 and tip.vis == 1,
                "native preview replaces the prior card description, without a second tooltip")
            A(preview.title == "催眠" and preview.desc:find("65%", 1, true),
                "the native title is just the card name, even when blocked")
            A(cost.vis == 3 and cost.text:find("醉酒度要求 28") and cost.text:find("诡计税 20 币")
                and cost.text:find("醉酒度不足"), "brain fog, tax and blocked reason are shown together")
            v = set_view(held_card(true))
            v.hypnosis.kiss_sync_used = true
            v.hypnosis.mod_hand[1].success_chance = 0.8
            tick(0.2)
            A(not preview.red and preview.title == "催眠" and preview.desc:find("80%", 1, true)
                and not preview.desc:find("65%", 1, true) and cost.text:find("本局已用")
                and cost.text:find("按 H") and not cost.text:find("诡计税"), "preview updates while hovered")
            page.children[2].navigated = false
            tick(0.2)
            A(original.opacity == 0.7 and preview.vis == 1 and cost.vis == 1 and exec.play_calls == 2,
                "native description returns unchanged and hover never consumes a card")
            _G.StaticFindObject, wbl.Create = old_find, old_create
        end

        -- ==================================================================
        -- C. 1.2 s 判定演出: callback fires exactly once, at the end of the spin
        -- ==================================================================
        local roll_cb_count, roll_cb_success = 0, nil
        ui:play_hypnosis_roll(false, 0.65, function(s)
            roll_cb_count = roll_cb_count + 1
            roll_cb_success = s
        end)
        A(ui:is_hypnosis_roll_active() and ui._locks.roll, "roll locks gameplay")
        tick(0.5)
        A(roll_cb_count == 0, "callback must NOT fire during the 1.2 s spin")
        tick(0.8) -- total 1.3 s
        A(roll_cb_count == 1 and roll_cb_success == false, "callback fires exactly once with success=false")
        A(ui._dl.e.roll_text.text == "催眠失败", "roll result text: " .. tostring(ui._dl.e.roll_text.text))
        tick(0.5)
        A(roll_cb_count == 1, "callback must never fire twice")
        tick(1.0)
        A(not ui:is_hypnosis_roll_active() and not ui._locks.roll, "result hold gives control back")

        local c2, c3 = 0, 0
        ui:play_hypnosis_roll(true, 0.70, function() c2 = c2 + 1 end)
        ui:play_hypnosis_roll(true, 0.70, function() c3 = c3 + 1 end) -- preempts roll 2
        A(c2 == 1 and c3 == 0, "preempted roll fires its callback exactly once")
        tick(1.5)
        A(c2 == 1 and c3 == 1, "replacement roll fires exactly once")

        A(ui:is_directive_movie_active() and ui._dl.e.panel_bg.vis == 1, "missing video never covers the table with black")
        tick(0.7)
        A(not ui:is_directive_movie_active() and ui._dl.e.panel_bg.vis == 1, "stage released on completion")
        ui:on_directive_event({ type = "hypnosis_granted", actor = "player", summary = "获得催眠卡",
                                data = { source = "pity" } })
        tick(0.05)
        A(ui.toast_text.text:find("保底抽到「催眠」", 1, true) ~= nil,
            "pity grant toast: " .. tostring(ui.toast_text.text))

        -- ==================================================================
        -- D. Four choices: auto-open, availability, disabled click, close and reopen
        -- ==================================================================
        set_view({
            hypnosis = {
                enabled = true, mod_hand = {}, mod_hand_count = 0, current_chance = 0.65, chance_stage = "B",
                pending_effect_choice = true, kiss_sync_used = false,
                available_effects = { "goddess_first", "force_glass", "no_drink_taunt", "dialogue_only" },
            },
        })
        tick(0.3)
        A(ui:is_hypnosis_effect_panel_open() == true, "panel auto-opens while pending_effect_choice")
        local entries = ui._dir_panel.entries
        A(#entries == 4, "panel has four entries, got " .. tostring(#entries))
        A(entries[1].name == "这回合你先选！" and entries[2].name == "选这个！" and entries[3].name == "吻我！"
            and entries[4].name == "你别喝了！", "four effects in order")
        A(entries[4].enabled == true, "④ enabled by default")
        A(entries[4].desc:find("阻止一个酒鬼喝酒？") and entries[4].desc:find("200 金币")
            and entries[4].desc:find("梵诡槽立刻填满") and entries[4].desc:find("首次换酒也得付钱"),
            "④ taunt, reward and consequences: " .. tostring(entries[4].desc))
        A(entries[3].enabled == false and entries[3].reason == "与本桌已打出的酒诡卡互斥",
            "kiss_sync greyed with conflict reason when not in available_effects")
        A(ui._dl.e.effect.kiss_sync.text == "吻我！", "compact native-style label")

        -- clicking a greyed effect: toast with the reason, no executor call
        tick(0.3)
        mouse.vx, mouse.vy = 546.0, 589.0 -- effect ③ row
        tick(0.1)
        A(ui._dl.e.effect.kiss_sync.style == "disabled", "disabled choices stay grey on hover")
        binds.LEFT_MOUSE_BUTTON()
        tick(0.05)
        A(exec.choose_calls == 0, "disabled effect must not call the executor")
        A(ui.toast_text.text:find("与本桌已打出的酒诡卡互斥", 1, true) ~= nil,
            "disabled click toast: " .. tostring(ui.toast_text.text))
        mouse.vx, mouse.vy = 5.0, 5.0

        -- kiss_sync_used=true also greys it even when available
        entries = ui:compute_effect_panel_entries({
            enabled = true,
            hypnosis = { pending_effect_choice = true, kiss_sync_used = true,
                         available_effects = { "goddess_first", "force_glass", "kiss_sync", "no_drink_taunt", "dialogue_only" } },
        })
        A(entries[3].enabled == false and entries[3].reason == "本局已用过", "kiss_sync_used greys ③")

        -- 先收起（点手牌再打开）
        tick(0.3)
        binds.ESCAPE()
        tick(0.05)
        A(not ui:is_hypnosis_effect_panel_open(), "Esc collapses the panel")
        tick(0.3)
        press(page.children[#page.children])
        tick(0.05)
        A(ui:is_hypnosis_effect_panel_open() == true, "pressing the native card reopens a pending panel")
        mouse.vx, mouse.vy = 5.0, 5.0
        tick(0.3)

        -- ==================================================================
        -- E. Immediate choices and goddess-first waiting/stamp
        -- ==================================================================
        for _, effect in ipairs({ "goddess_first", "kiss_sync", "no_drink_taunt" }) do
            set_view({ hypnosis = { enabled = true, pending_effect_choice = true } })
            tick(0.2)
            A(ui:choose_hypnosis_effect_from_panel(effect) and last_call().effect == effect
                and not ui:is_hypnosis_effect_panel_open() and not ui:is_glass_point_mode(),
                effect .. " submits immediately without another confirmation or target")
        end
        set_view({ hypnosis = { enabled = true, mod_hand = {}, mod_hand_count = 0, current_chance = 0.65,
                                pending_effect_choice = false, kiss_sync_used = false,
                                active_effect = { effect = "goddess_first", stage = "awaiting_goddess", goddess_position = nil } } })
        tick(0.3)
        local ov = ui._dir_overlays
        A(ov.first_wait and ui._dl.e.first_wait.vis == 3, "waiting for the goddess uses a passive label")

        set_view({ hypnosis = { enabled = true, mod_hand = {}, mod_hand_count = 0, current_chance = 0.65,
                                pending_effect_choice = false, kiss_sync_used = false,
                                active_effect = { effect = "goddess_first", stage = "goddess_locked", goddess_position = "left" } } })
        tick(0.2)
        ov = ui._dir_overlays
        A(ov.stamp == "left", "goddess_locked with position shows the stamp overlay")
        A(ui._dl.e.stamp_cover.vis == 0, "stamp blocks the reserved glass")
        A(not ov.first_wait, "waiting label clears after she picked")

        -- ==================================================================
        -- F. ② 选这个 -> 点杯模式 -> human_choose_hypnosis_effect("force_glass", {position=...})
        -- ==================================================================
        set_view({
            hypnosis = {
                enabled = true, mod_hand = {}, mod_hand_count = 0, current_chance = 0.65, chance_stage = "B",
                pending_effect_choice = true, kiss_sync_used = false,
                available_effects = { "goddess_first", "force_glass", "kiss_sync", "no_drink_taunt", "dialogue_only" },
            },
        })
        ui._dl.e.choice_frame = {w=mk_widget("image")}
        tick(0.2)
        A(ui:is_hypnosis_effect_panel_open() and ui._dl.e.choice_frame.vis == 3, "force_glass panel visible")
        tick(0.2)
        mouse.vx, mouse.vy = 546.0, 491.0 -- effect ②
        tick(0.1)
        binds.LEFT_MOUSE_BUTTON()
        tick(0.05)
        A(ui:is_glass_point_mode() == true and not ui:is_hypnosis_effect_panel_open(),
            "② enters glass-point mode and closes the panel")
        A(ui.toast_text.text:find("点一只杯子", 1, true) ~= nil or ui._dl.e.point_hint.vis == 3,
            "point-mode hint shown")
        tick(0.4)
        A(ui._dl.e.glass_btn.center.vis == 0, "centre glass button rendered in point mode")
        A(ui._dl.e.panel_bg.vis == 1 and ui._dl.e.choice_frame.vis == 1,
            "point mode exposes the live table")
        A(ui._dl.e.glass_btn.center.layout.pos.Y > 590, "label sits below the glass")
        mouse.vx, mouse.vy = 960.0, 497.0 -- fallback centre glass anchor
        tick(0.1)
        binds.LEFT_MOUSE_BUTTON()
        tick(0.05)
        A(last_call().effect == "force_glass"
            and type(last_call().params) == "table" and last_call().params.position == "center",
            "glass click calls human_choose_hypnosis_effect('force_glass', {position='center'})")
        mouse.vx, mouse.vy = 5.0, 5.0
        set_view({}) -- choice resolved -> no auto reopen
        tick(0.2)
        A(not ui:is_hypnosis_effect_panel_open() and not ui:is_glass_point_mode(), "point mode settled")

        -- Esc in point mode goes back to the panel
        set_view({
            hypnosis = {
                enabled = true, mod_hand = {}, mod_hand_count = 0, current_chance = 0.65, chance_stage = "B",
                pending_effect_choice = true, kiss_sync_used = false,
                available_effects = { "goddess_first", "force_glass", "kiss_sync", "no_drink_taunt", "dialogue_only" },
            },
        })
        tick(0.2)
        ui:open_hypnosis_effect_panel(exec.view)
        tick(0.2)
        mouse.vx, mouse.vy = 546.0, 491.0
        tick(0.3)
        binds.LEFT_MOUSE_BUTTON()
        tick(0.05)
        A(ui:is_glass_point_mode() == true, "point mode re-entered")
        binds.ESCAPE()
        tick(0.05)
        A(ui:is_glass_point_mode() == false and ui:is_hypnosis_effect_panel_open() == true,
            "Esc in point mode returns to the choice panel")
        tick(0.3) -- handle_escape debounce
        binds.ESCAPE()
        tick(0.05)
        A(ui:is_hypnosis_effect_panel_open() == false, "Esc again collapses the panel")
        tick(0.3)

        -- ==================================================================
        -- G. Only the hand phase allows casting; other table phases still allow regular chat.
        -- ==================================================================
        mouse.vx, mouse.vy = 5.0, 5.0
        local glass_phase = held_card(true, nil)
        glass_phase.phase = "player_select_glass"
        glass_phase.hypnosis_hand_phase = false
        set_view(glass_phase)
        tick(0.2)
        A(ui._hyp_hand == nil and not ui:hotkey_play_hypnosis() and exec.play_calls == 2,
            "holding a card while selecting a glass must not allow casting")
        A(ui:open_chat_input(), "plain chat remains available when choosing a glass")
        ui.chat_input.GetText = function(selfb) return ftext(selfb.text or "") end
        tick(0.2)
        A(not ui._chat_hyp_shown and not ui:chat_send_with_hypnosis("看这边") and exec.play_calls == 2,
            "dialogue hypnosis is unavailable while selecting a glass")
        ui:close_chat_input()

        -- ==================================================================
        -- H. 「用催眠卡发送」 spends the card; plain 发送 / Enter never does
        -- ==================================================================
        set_view(held_card(true, nil))
        tick(0.2)
        A(ui:open_chat_input() == true, "plain chat opens")
        tick(0.4)
        A(ui._chat_hyp_shown == true, "「用催眠卡发送」 pill shown while a card is held")
        A(not ui:chat_send_with_hypnosis(string.rep("酒", 41)) and ui.chat_open and exec.play_calls == 2,
            "overlong dialogue stays in the chat for editing")
        ui.chat_input.text = "叫我主人的小酒杯"
        mouse.vx, mouse.vy = 1200.0, 982.0
        binds.LEFT_MOUSE_BUTTON()
        tick(0.05)
        A(exec.play_calls == 3 and last_call().name == "human_play_hypnosis"
            and type(last_call().opts) == "table" and last_call().opts.direct_effect == "dialogue_only"
            and last_call().opts.text == "叫我主人的小酒杯",
            "hyp pill calls human_play_hypnosis({direct_effect='dialogue_only', text=...})")
        A(#pushed == 1 and pushed[1].text == "叫我主人的小酒杯", "the line is also pushed as human chat")
        A(ui.chat_open == false, "hyp send closes the line")
        mouse.vx, mouse.vy = 5.0, 5.0

        tick(0.3)
        A(ui:open_chat_input() == true, "chat reopens for the plain-send check")
        tick(0.4)
        A(ui._chat_hyp_shown == true, "pill still shown (card held again after executor ok)")
        ui.chat_input.text = "今晚就听这一句"
        mouse.vx, mouse.vy = 1320.0, 982.0
        binds.LEFT_MOUSE_BUTTON()
        tick(0.05)
        A(exec.play_calls == 3, "plain 发送 must NEVER spend the card")
        A(#pushed == 2 and pushed[2].text == "今晚就听这一句", "plain send pushes chat once")
        mouse.vx, mouse.vy = 5.0, 5.0

        tick(0.3)
        A(ui:open_chat_input() == true, "chat reopens for the plain-Enter check")
        tick(0.2)
        ui.chat_input.text = "普通回车发送"
        A(ui:handle_chat_enter_key() == true, "Enter queued")
        tick(0.08)
        A(exec.play_calls == 3, "plain Enter must NEVER spend the card")
        A(#pushed == 3 and pushed[3].text == "普通回车发送", "plain Enter pushes chat")
        binds.ESCAPE()
        tick(0.05)
        A(ui.chat_open == false and #pushed == 3, "Esc closes the chat line without submitting")

        -- ==================================================================
        -- I. 吧台交易条: compose / price parse / kind toggle / counter Enter+Esc / toasts
        -- ==================================================================
        local hand = mk_widget("WB Cards")
        hand.RenderOpacity = 0.8
        exec.active_abilities = { select_trick_card = { ["WB Cards"] = hand, IsValid = function() return true end } }
        local voices = {}
        local show = ui.show_dialogue
        ui.show_dialogue = function(_, seat, text, emotion, path, id)
            voices[#voices + 1] = {seat = seat, text = text, id = id}
        end
        binds.B()
        tick(0.1)
        A(#voices == 1 and voices[1].seat == "goddess" and voices[1].id == "BATTLE_F-TRICK_TAX_010",
            "opening the deal from the hand plays the original money line")
        A(hand.opacity == 0 and ui._dl.e.deal_btn.vis == 1, "compose hides native hand and extra entry")
        A(ui.chat_open == true and ui.chat_mode == "deal", "B opens the deal compose line")
        A(ui._dir_strip.visible == true and ui._dir_strip.stage == "compose", "compose strip visible")
        A(no_hyp(ui._dir_strip.text), "compose strip copy has no 催眠: " .. tostring(ui._dir_strip.text))
        A(ui:directive_chat_pill_text("deal") == "交易 · 台词", "deal pill copy (dialogue)")
        tick(0.2)
        ui.chat_input.text = "120 叫我主人"
        A(ui:handle_chat_enter_key() == true, "Enter queued")
        tick(0.08)
        A(ui.chat_open == false and hand.opacity == 0.8, "deal submit restores original hand opacity")
        A(exec.offer_calls == 1 and last_call().kind == "dialogue" and last_call().price == 120
            and last_call().text == "叫我主人", "offer parsed: kind/price/text")
        A(ui._deal.stage == "waiting", "deal strip switches to waiting")

        -- waiting strip with countdown
        set_view({ pending_deal = { deal_id = "deal_1", kind = "dialogue", price = 120, state = "awaiting_goddess",
                                    deadline_at = os.time() + 18, deal_index = 3 } })
        tick(0.2)
        A(ui._dir_strip.visible == true and ui._dir_strip.stage == "waiting", "waiting strip stage")
        A(ui._dir_strip.text == "买她一句台词" and ui._dir_strip.clock == "18 秒", "waiting strip copy, got: " .. tostring(ui._dir_strip.text))

        -- price below the minimum is refused and keeps the line open (pending_deal cleared first: while a
        -- deal still awaits her answer, B must refuse with「上一笔还没谈完」)
        tick(0.3)
        binds.B()
        tick(0.1)
        A(ui.chat_open == false and exec.offer_calls == 1, "B refuses to compose while a deal is still pending")
        A(ui.toast_text.text:find("上一笔还没谈完", 1, true) ~= nil, "pending-deal refusal toast")
        set_view({})
        tick(0.2)
        tick(0.3)
        binds.B()
        tick(0.1)
        A(ui.chat_open == true and ui.chat_mode == "deal", "B reopens compose")
        A(#voices == 1, "reopening the bill at the same table does not repeat the greeting")
        ui.show_dialogue = show
        tick(0.2)
        ui.chat_input.text = "5 干一杯"
        A(ui:handle_chat_enter_key() == true, "Enter queued")
        tick(0.08)
        A(exec.offer_calls == 1, "below-minimum price must not offer")
        A(ui.chat_open == true, "line stays open after the price refusal")
        A(ui.toast_text.text:find("出价至少 10 币", 1, true) ~= nil, "min-price toast")
        binds.ESCAPE()
        tick(0.05)
        A(ui.chat_open == false and ui._deal.stage == nil and hand.opacity == 0.8, "Esc restores hand")
        exec.active_abilities = nil
        tick(0.3)

        -- dare compose: kind strip button, empty text allowed, price kept
        set_view({})
        binds.B()
        tick(0.1)
        tick(0.2)
        mouse.vx, mouse.vy = 1136.0, 846.0 -- 换成推杯对赌
        binds.LEFT_MOUSE_BUTTON()
        tick(0.05)
        A(ui.chat_open == true, "strip button click must not close the compose line")
        A(ui:directive_chat_pill_text("deal") == "交易 · 推杯", "kind toggled to dare")
        mouse.vx, mouse.vy = 5.0, 5.0
        A(ui:handle_chat_enter_key() == true, "Enter queued")
        tick(0.08)
        A(exec.offer_calls == 2 and last_call().kind == "dare" and last_call().price == 120
            and last_call().text == nil, "dare offer without text uses the kept price")
        A(ui.chat_open == false, "dare offer closes the line")
        tick(0.3)

        -- left pill toggles the kind while composing
        binds.B()
        tick(0.1)
        tick(0.2)
        mouse.vx, mouse.vy = 600.0, 982.0
        binds.LEFT_MOUSE_BUTTON()
        tick(0.05)
        A(ui.chat_open == true and ui:directive_chat_pill_text("deal") == "交易 · 台词",
            "left pill toggles dare -> dialogue")
        mouse.vx, mouse.vy = 5.0, 5.0
        binds.ESCAPE()
        tick(0.05)
        tick(0.3)

        do
            local function counter(id)
                return { deal_id = id, kind = "dialogue", price = 100, counter_price = 150,
                    state = "awaiting_player", deadline_at = os.time() + 14, deal_index = 3 }
            end
            set_view({pending_deal = counter("deal_1")})
            tick(0.2)
            A(ui._dir_strip.visible == true and ui._dir_strip.stage == "counter", "counter strip stage")
            A(ui._dir_strip.price == "100 币   →   150 币" and ui._dir_strip.clock == "14 秒" and ui._dl.e.deal_yes.vis == 0,
                "counter strip copy, got: " .. tostring(ui._dir_strip.text))
            A(ui._locks.deal_counter and ui._locks.deal_counter.owner == ui._dl.host and ui:accepts_modal_input(),
                "the visible counter suppresses native Enter and accepts modal relay input")
            mouse.vx, mouse.vy = 1038, 846
            binds.LEFT_MOUSE_BUTTON()
            ui.modal_keys.Enter = true
            tick(0.05)
            ui.modal_keys.Enter = nil
            A(exec.respond_calls == 1 and last_call().accept and last_call().deal_id == "deal_1",
                "relayed Enter and mouse submit one intent even with native input locked")
            A(ui._locks.deal_counter and ui._deferred_lock_releases.deal_counter and not ui:accepts_modal_input(),
                "the answering key cannot reach gameplay during the short release guard")
            tick(0.3)
            A(not ui._locks.deal_counter, "answer guard releases the counter lock")

            set_view({pending_deal = counter("deal_2")})
            tick(0.2)
            binds.ESCAPE()
            tick(0.05)
            A(exec.respond_calls == 2 and last_call().accept == false and last_call().deal_id == "deal_2",
                "Esc declines the counter by identity")
            tick(0.3)

            set_view({pending_deal = counter("prior")})
            tick(0.2)
            exec.table_gen = exec.table_gen + 1
            set_view({pending_deal = counter("current")})
            ui:invalidate_directive_view()
            binds.LEFT_MOUSE_BUTTON()
            binds.RETURN()
            tick(0.05)
            A(exec.respond_calls == 2 and ui._dl.e.deal_yes.vis == 0,
                "the previous bill's input is discarded while the replacement bill is drawn")
            tick(0.3)
            binds.LEFT_MOUSE_BUTTON()
            tick(0.05)
            A(exec.respond_calls == 3 and last_call().accept and last_call().deal_id == "current",
                "a fresh click accepts the visible counter")

            set_view({pending_deal = counter("timed")})
            tick(0.3)
            exec.view.pending_deal.deadline_at = os.time()
            binds.RETURN()
            tick(0.05)
            A(exec.respond_calls == 3 and not ui._locks.deal_counter
                and ui._dl.e.deal_yes.vis == 1 and ui._dir_strip.clock == "0 秒",
                "a counter becomes ineligible at its deadline even before the timeout event arrives")
            set_view({deals_this_deal = 1})
            ui:on_directive_event({type = "deal_expired", data = {deal_id = "timed"}})
            tick(0.15)
            A(ui._dir_strip.stage == "receipt" and ui._dl.e.bill_price.text == "0 币",
                "timeout displays the unpaid receipt")

            set_view({pending_deal = counter("discard")})
            tick(0.3)
            exec.view.native_discard_active = true
            ui:invalidate_directive_view()
            binds.RETURN()
            binds.ESCAPE()
            binds.B()
            tick(0.05)
            A(exec.respond_calls == 3 and not ui.chat_open and not ui._locks.deal_counter
                and ui._dl.e.bill_blocker.vis == 1,
                "discard owns Enter, Esc and the mouse while native hand input is required")

            set_view({pending_deal = counter("lost_layer")})
            tick(0.3)
            ui._dl.host:Invalidate()
            binds.RETURN()
            tick(0.05)
            A(exec.respond_calls == 3, "the lost directive layer cannot answer a counter")

            set_view({pending_deal = counter("under_chat")})
            tick(0.3)
            A(ui._locks.deal_counter and ui:open_chat_input() and ui._locks.chat and not ui._locks.deal_counter,
                "chat takes ownership when opened above a counter")
            tick(0.2)
            ui.modal_keys.Escape, ui.modal_keys.Enter, ui.modal_keys.LeftMouseButton = true, true, true
            tick(0.05)
            ui.modal_keys.Escape, ui.modal_keys.Enter, ui.modal_keys.LeftMouseButton = nil, nil, nil
            A(not ui.chat_open and ui._deferred_lock_releases.chat and not ui:accepts_modal_input()
                and not ui._locks.deal_counter and exec.respond_calls == 3,
                "same-frame modal Enter, Escape and mouse are still owned by the closing chat")
            A(not ui:handle_directive_enter() and not ui:handle_directive_escape() and exec.respond_calls == 3,
                "native key dispatch cannot answer the counter while the chat lock is deferring")
            tick(0.4)
            A(not ui._locks.chat and ui._locks.deal_counter and ui:accepts_modal_input(),
                "the same counter resumes only after chat releases its own lock")
            ui:reset_for_scene_change("test_counter")
            A(not ui._locks.deal_counter, "scene reset releases the counter immediately")

            -- A spectator can see both prices and the request but cannot answer for the AI.
            ipc_client.seat_leases.player.effective_mcp = true
            local spectator = counter("spectator")
            spectator.text = "这回我怕你了。"
            set_view({pending_deal = spectator})
            tick(0.2)
            A(ui._dl.e.strip.text == "这回我怕你了。" and ui._dl.e.deal_yes.vis == 1
                and not ui:has_directive_enter_action() and ui._dl.e.deal_btn.vis == 1, "spectator bill is passive")
            ipc_client.seat_leases.player.effective_mcp = false
            mouse.vx, mouse.vy = 0, 0
        end
        set_view({deals_this_deal = 1})
        ui:on_directive_event({ type = "deal_rejected", actor = "goddess", data = {} })
        tick(0.2)
        A(ui._dl.e.strip.text == "她拒绝了这笔交易 · 没扣钱", "rejection receipt")
        ui:on_directive_event({ type = "deal_rejected", actor = "player", data = {} })
        tick(0.05)
        A(ui._dl.e.strip.text == "算了吧 · 这单不成交，没扣钱", "declined counter receipt")
        ui:on_directive_event({ type = "deal_accepted", actor = "goddess",
                                data = { deal_id = "deal_1", kind = "dialogue", price = 150 } })
        tick(0.05)
        A(ui._dl.e.strip.text == "交易成立 · 钱我收了" and ui._dl.e.bill_price.text == "− 150 币",
            "receipt shows actual price")
        tick(1.8)
        A(not ui._dir_strip.visible and ui._dl.e.deal_btn.vis == 1, "bill closes and spent offer stays hidden")
        set_view({})
        tick(0.3)

        A(ui:open_chat_input(), "open ordinary chat over a ready bar-deal entry")
        tick(0.2)
        mouse.vx, mouse.vy = 1760, 1024
        ui.modal_keys.LeftMouseButton = true
        binds.LEFT_MOUSE_BUTTON()
        ui:close_chat_input()
        ui:tick_game_thread()
        ui.modal_keys.LeftMouseButton = nil
        A(not ui.chat_open and not ui:is_deal_composing(), "closing chat does not replay a same-frame click on the bar-deal entry")
        tick(0.1)

        A(ui:open_deal_bar() and ui._locks.chat, "compose holds the chat input lock")
        ui.chat_input.text = "这单来自上一桌"
        exec.table_gen = exec.table_gen + 1
        set_view({})
        ui:invalidate_directive_view()
        ui:handle_chat_commit(ui.chat_input.text, 1)
        A(exec.offer_calls == 2 and not ui.chat_open and not ui._locks.chat,
            "compose from an earlier table cannot submit or retain the input lock after dealing again")

        -- deal copy audit across the compose pipeline
        ui._deal.stage = "compose"
        ui._deal.kind = "dialogue"
        ui._deal.price = 50
        A(no_hyp(ui:deal_compose_text()), "compose text has no 催眠")
        A(no_hyp(ui:directive_chat_key_hint("deal")), "deal key hint has no 催眠")
        A(no_hyp(ui:directive_chat_hint_text("deal")), "deal hint text has no 催眠")
        A(no_hyp(ui:compute_deal_entry_state(exec.view).label), "deal entry label has no 催眠")
        A(ui._deal_safe("用催眠卡来交易") == "用卡来交易", "deal_safe strips 催眠")
        ui._deal.stage = nil

        -- ==================================================================
        -- J. Native mode leaves the whole table alone. Chaos has no paid dare or 30% cap.
        -- ==================================================================
        set_view(held_card(true, nil))
        exec.view.goddess_is_mcp = false
        tick(0.2)
        A(ui._dl.e.deal_btn.vis == 1 and ui._hyp_hand == nil, "native mode hides deal and card entries")
        tick(0.4)
        binds.B()
        tick(0.05)
        A(ui.chat_open == false and exec.offer_calls == 2, "B must not compose a deal for a native goddess")
        set_view({mode = "chaos", can_buy_dare = false, dare = {enabled = false}, pukey_kiss_in_hand = true})
        tick(0.3)
        A(ui:compute_effect_panel_entries(exec.view)[2].desc:find("不封顶"), "chaos force glass uncapped")
        A(ui._dl.e.kiss_warning.vis == 3 and ui._dl.e.kiss_warning.text:find("50%% 全额转移，50%% 平分"), "risk before playing 0009")
        A(ui:open_deal_bar() and ui:toggle_deal_kind() == "dialogue", "chaos deal only buys dialogue")
        playing = false
        tick(0.5)
        A(not ui.chat_open and ui._dl.e.kiss_warning.vis == 1 and ui._dl.e.strip.vis == 1,
            "leaving the match closes the transaction and clears its overlay")
        playing = true
        tick(0.5)
        local msg = ui:directive_event_toast("pukey_kiss_adjusted", {outcome="split",player_gain=8,goddess_gain=7})
        A(msg:find("8") and msg:find("7"), "split toast reports both shares")
        msg = ui:directive_event_toast("pukey_kiss_adjusted", {outcome="success",player_gain=0,goddess_gain=15})
        A(msg:find("15") and msg:find("全归梵"), "success toast reports the full transfer")
        tick(0.3)

        -- ==================================================================
        set_view({phase = "player_choose_drinks", mode = "hell", can_buy_no_peek = true, can_buy_dare = false})
        tick(0.3)
        local deal_button = ui._dl.e.deal_btn
        mouse.vx, mouse.vy = 1760, 1024
        tick(0.1)
        A(deal_button.w.vis == 3 and ui._dir_hover == "deal_btn" and not ui.chat_open,
            "no_peek hover is handled by Lua without native navigation or opening the offer")
        binds.LEFT_MOUSE_BUTTON()
        tick(0.05)
        A(ui.chat_open and ui:is_deal_composing(), "click buys no_peek before shuffle")
        mouse.vx, mouse.vy = 0, 0
        tick(0.1)
        A(ui:toggle_deal_kind() == "no_peek" and ui:chat_mode_allows_empty_submit(), "tray only sells no_peek")
        A(ui:submit_deal_compose("35"), "price-only offer")
        local offer = exec.calls[#exec.calls]
        A(offer.kind == "no_peek" and offer.price == 35, "tray sends the requested price")
        -- K. The correction belongs only to this Cheer's visible result screen.
        set_view(held_card(true, nil))
        tick(0.2)
        A(ui._dir_overlays.floor == nil, "no floor previews on the glasses")
        local result = mk_widget("WB_MainGame_DrinkResult")
        function result:IsInViewport() return self.mounted end
        function result:IsVisible() return self.shown end
        result.mounted, result.shown = false, true
        -- The three-second settle watchdog can fire before the board opens.
        exec.pending_cheer = { settled = true, ability = { IsValid = function() return true end, ["WB Result"] = result } }
        exec.view.phase = "round_settlement"
        local correction = {type = "hard_floor_applied", data = {raw_gain=5, final_gain=8}}
        ui:on_directive_event(correction)
        tick(0.15)
        local label = ui._dl.e.floor_delta
        A(label.w.vis == 1, "settlement phase alone cannot show a correction")
        result.mounted = true
        tick(0.1)
        A(label.text == "加浓  +3" and label.vis == 3, "show only the actual bonus")
        result.shown = false
        tick(0.1)
        A(label.vis == 1, "hide immediately with the result screen")
        result.shown = true
        ui:on_directive_event(correction)
        exec.pending_cheer = nil
        tick(0.1)
        A(label.vis == 1, "old correction never follows a different cheer")
        exec.view.phase = "player_turn"

        -- ==================================================================
        -- L. 敢留印记 / 交易逼敢留 awaiting_push 条
        -- ==================================================================
        do
            local function new_glass(green)
                local fx = mk_widget("flipbook")
                fx.SpriteColor = {R=0.9,G=green,B=0.7,A=1}
                fx.writes = 0
                function fx:SetSpriteColor(color)
                    self.writes = self.writes + 1
                    self.SpriteColor = color
                end
                local glass = mk_widget("glass")
                glass.bIsOpenedToPlayer = false
                glass.PaperFlipbook_OpenToPlayer = fx
                glass.starts, glass.stops = 0, 0
                glass["Active Effect"] = function(self, opened)
                    self.starts = self.starts + 1
                    self.bIsOpenedToPlayer = self.bIsOpenedToPlayer or opened
                end
                glass["Deactive Effect"] = function(self) self.stops = self.stops + 1 end
                glass.OpenToPlayer = function(self) self.bIsOpenedToPlayer = true end
                return glass, fx
            end

            local traces, op_id = {}, 0
            function exec:trace_glass(step, event, op, result)
                if event == "begin" then
                    op_id = op_id + 1
                    op = op_id
                end
                traces[#traces + 1] = {step = step, event = event, op = op, result = result}
                return op
            end
            local dare = {enabled = true, active_position = "center", status = "active"}
            local glass, glow = new_glass(0.81)
            local current = glass
            main_sub.GlassPlacementHandler = {IsValid=function() return true end, GetGlassCenter=function() return current end}
            set_view({dare = dare})
            tick(0.2)
            ov = ui._dir_overlays
            A(ov.dare ~= nil and ov.dare.position == "center", "dare overlay on the pushed glass")
            A(ov.dare.text == "这杯我敢留", "dare marker copy verbatim")
            A(glass.starts == 1 and glow.SpriteColor.G < 0.1 and not glass.bIsOpenedToPlayer,
                "tint the native effect once and preserve hidden drink information")
            A(#traces == 2 and traces[1].step == "glow_apply" and traces[1].event == "begin"
                and traces[2].event == "end" and traces[1].op == traces[2].op and traces[2].result == "ok",
                "only the native changes emit a paired lifecycle trace")

            current = nil
            tick(0.1)
            current = glass
            tick(0.1)
            A(glass.starts == 1 and glow.writes == 1, "temporarily missing cup does not replay on its return")
            exec.view.phase, exec.view.hypnosis_hand_phase = "round_settlement", false
            tick(0.2)
            A(glass.stops == 1 and glow.SpriteColor.G == 0.81 and ui._dl.e.deal_btn.vis == 1 and ui._hyp_hand == nil,
                "pickup and cheers clear the overlays and restore the original color")

            set_view({dare = dare})
            tick(0.2)
            local replacement, next_glow = new_glass(0.72)
            current = replacement
            tick(0.2)
            A(glass.stops == 1 and glow.writes == 3 and replacement.starts == 1,
                "a replacement in the same position binds without mutating detached objects")
            replacement:Invalidate()
            next_glow:Invalidate()
            current = nil
            exec.view.phase = "round_settlement"
            tick(0.2)
            A(replacement.stops == 0 and next_glow.writes == 1, "destroyed cup and component require no restoration calls")

            local next_glass, next_color = new_glass(0.63)
            current = next_glass
            set_view({dare = dare})
            tick(0.2)
            local last_glass, last_color = new_glass(0.54)
            current = last_glass
            exec.table_gen = exec.table_gen + 1
            tick(0.2)
            A(next_glass.stops == 0 and next_color.writes == 1 and last_glass.starts == 0,
                "prior table view cannot mark a cup at the same position on the new table")
            set_view({dare = dare})
            ui:invalidate_directive_view()
            tick(0.05)
            A(last_glass.starts == 1 and not last_glass.bIsOpenedToPlayer, "current table owns its highlight")
            last_glass.bIsOpenedToPlayer = true
            exec.view.phase = "round_settlement"
            ui:invalidate_directive_view()
            tick(0.05)
            A(last_glass.stops == 0 and last_color.SpriteColor.G == 0.54,
                "native reveal survives removal of the mod tint")
            exec.trace_glass = nil
        end
        ui:on_directive_event({ type = "dare_resolved", actor = "goddess", summary = "反锁",
                                data = { outcome = "forced", position = "center" } })
        tick(0.05)
        A(ui.toast_text.text:find("反锁成功", 1, true) ~= nil, "dare forced toast")

        set_view({})
        exec.view.dare = { enabled = true, uses_remaining = 0, status = "awaiting_push", via_deal = true,
                           push_deadline_at = os.time() + 7 }
        tick(0.2)
        A(ui._dir_strip.visible == true and ui._dir_strip.stage == "awaiting_push", "awaiting_push strip stage")
        A(ui._dir_strip.text == "钱我收了。让我挑一杯……",
            "awaiting_push strip copy, got: " .. tostring(ui._dir_strip.text))
        A(no_hyp(ui._dir_strip.text), "awaiting_push copy has no 催眠")

        -- remaining directive events render sane toasts
        ui:on_directive_event({ type = "rule_reroll_refunded", actor = "player", summary = "重复提案退还",
                                data = { refund = 30 } })
        tick(0.05)
        A(ui.toast_text.text == "重复提案 · 退还 30 硬币", "reroll refund toast: " .. tostring(ui.toast_text.text))
        ui:on_directive_event({ type = "goddess_rage", actor = "goddess", summary = "狂暴", data = { deals_remaining = 1 } })
        tick(0.05)
        A(ui.toast_text.text:find("狂暴", 1, true) ~= nil, "rage toast")
        ui:on_directive_event({ type = "no_drink_taunt_reward", actor = "player", summary = "挑衅奖励",
                                data = { coins = 200 } })
        tick(0.05)
        A(ui.toast_text.text:find("赞助你 200 金币选个体面的死法", 1, true) ~= nil, "taunt reward toast")

        -- ==================================================================
        -- M. Esc / Enter keep the plain chat behaviour intact (no directive hijack)
        -- ==================================================================
        A(ui:handle_directive_enter() == false, "Enter outside any deal flow is a no-op")
        set_view(held_card(true, nil))
        tick(0.2)
        A(ui:open_chat_input() == true, "plain chat opens for the final Esc check")
        tick(0.2)
        binds.ESCAPE()
        tick(0.05)
        A(ui.chat_open == false and #pushed == 3, "Esc still closes the plain chat without submitting")

        -- ==================================================================
        -- Clip playback, skip and media failure hand off directly to native settlement.
        do
            local find_cls, construct = _G.StaticFindObject, _G.StaticConstructObject
            local player, texture, host, decoded = mk_widget("player"), mk_widget("texture"), nil, 2
            local opened, closed, media_playing = 0, 0, true
            function player:OpenFile(path)
                self.file = path:match("([^/]+)$")
                opened = opened + 1
                return true
            end
            function player:IsPlaying() return media_playing end
            function player:Close() closed = closed + 1 end
            function texture:GetWidth() return decoded end
            local media = { ["/Script/MediaAssets.MediaPlayer"] = player, ["/Script/MediaAssets.MediaTexture"] = texture }
            _G.StaticFindObject = function(path)
                if media[path] then return { path = path, IsValid = function() return true end } end
                return find_cls(path)
            end
            _G.StaticConstructObject = function(cls) return media[cls.path] or construct(cls) end
            local create = wbl.Create
            wbl.Create = function()
                host = mk_widget("host")
                host.WidgetTree = {}
                return host
            end
            local calls = {}
            local function on_done(completed) calls[#calls + 1] = completed end
            local old_ff = ipc_client.is_fast_forward
            ipc_client.is_fast_forward = function() return true end
            A(not ui:play_kiss_presentation(on_done) and opened == 0 and #calls == 0,
                "fast forward skips the kiss presentation")
            ipc_client.is_fast_forward = function() return false end
            A(ui:play_kiss_presentation(on_done), "kiss presentation accepts settlement callback")
            tick(0.8)
            local intro = ui.directive_movie.intro
            A(host.vis == 0 and host.opacity == 1 and intro.first.text == "……是……" and intro.first.opacity == 1
                and intro.last.opacity == 0, "first phrase on black")
            tick(0.8)
            A(intro.last.text == "亲爱的。" and intro.last.opacity == 1 and opened == 0, "second phrase before audio")
            tick(0.85)
            A(opened == 1 and player.file == "kiss-me-polished.mp4" and intro.last.opacity == 0
                and ui.directive_movie.image.opacity == 0, "black remains through decoder start")
            decoded = 1920
            tick(0.1)
            A(host.vis == 0 and ui:is_any_modal_open(), "decoded frame opens the movie")
            tick(5.8)
            A(#calls == 0 and ui._locks.kiss, "v4 close-up must not start settlement too early")
            tick(0.4)
            A(#calls == 1 and calls[1] and ui._locks.kiss, "native result begins under the outgoing movie")
            media_playing = false
            tick(0.1)
            A(closed == 1 and #calls == 1 and calls[1] and not ui._locks.kiss, "movie hands off immediately")
            media_playing = true
            A(ui:play_kiss_presentation(on_done), "restart")
            tick(0.1)
            exec.kiss_settlement = {applied = false}
            binds.RETURN()
            tick(0.5)
            A(#calls == 2 and ui._locks.kiss and host.vis == 0 and host.opacity == 1 and opened == 1,
                "skipping mid-fade keeps the camera change covered without starting audio")
            exec.kiss_settlement.applied = true
            tick(0.05)
            exec.kiss_settlement = nil
            A(closed == 2 and #calls == 2 and calls[2] and not ui._locks.kiss, "skip signals settlement once")
            decoded = 2
            A(ui:play_kiss_presentation(on_done), "retry")
            tick(4.6)
            A(closed == 3 and not ui._locks.kiss and #calls == 3, "audio only does not stall settlement")
            decoded = 1920
            for _, case in ipairs({{"success", "v8.1"}, {"fail", "v8.1"}, {"success", "heart"}, {"fail", "heart"}}) do
                local outcome, variant = case[1], case[2]
                ui.heart_skin = variant == "heart"
                local roll
                media_playing = true
                ui:play_hypnosis_roll(outcome == "success", 0.65, function(ok) roll = ok end)
                tick(0.1)
                A(player.file == "hypnosis-" .. outcome .. "-" .. variant .. ".mp4" and host.vis == 0,
                    "roll matches the selected skin and outcome")
                tick(6.9)
                A(roll == nil and ui._locks.roll, "wait for the complete movie")
                media_playing = false
                tick(0.5)
                A(roll == (outcome == "success") and not ui._locks.roll, "outcome released once")
            end
            ui.heart_skin = false
            local still, image = mk_widget("still"), mk_widget("image")
            function image:SetBrushResourceObject(resource) self.resource = resource end
            function image:SetBrushFromTexture(resource) self.resource = resource end
            function player:SetLooping(on) self.loop = on end
            ui._dl.e.choice_frame = {img=image, w=image, tex=still}
            media_playing = true
            ui:open_hypnosis_effect_panel({enabled=true, hypnosis={pending_effect_choice=true}})
            A(player.file == "hypnosis-idle.mp4" and player.loop and image.resource == texture
                and not ui:is_directive_movie_active(), "silent loop leaves choices interactive")
            ui:close_hypnosis_effect_panel("Esc")
            A(image.resource == still and closed == 8, "menu close stops playback and restores the first pose")

            local card = mk_widget("hypnosis")
            card.Image = image
            ui._dir_tex.heart = mk_widget("heart")
            ui._hyp_asset = ui:hypnosis_display_asset()
            ui:toggle_hypnosis_skin()
            decoded = 2
            ui:sync_card_motion(card)
            A(image.resource == ui._dir_tex.heart and player.file == "hypnosis-heart.mp4",
                "switch immediately displays the heart while its video opens")
            decoded = 1024
            ui:sync_card_motion(card)
            A(image.resource == texture and player.loop and not ui:is_directive_movie_active(),
                "heart loop animates without taking movie input")
            ui:toggle_hypnosis_skin()
            ui:sync_card_motion(card)
            A(image.resource == ui._dir_tex.card and closed == 9, "original skin stops the heart and restores art")
            A(not ui_immersion.new(config, ipc_client).heart_skin, "skin choice survives restart")
            ui:sync_card_motion(nil)
            _G.StaticFindObject, _G.StaticConstructObject = find_cls, construct
            wbl.Create, ipc_client.is_fast_forward = create, old_ff
        end

        playing = false
        tick(0.5)
        A(not ui:handle_directive_escape() and not ui:handle_directive_enter(), "no bar input during exploration")
        playing = true
        tick(0.5)

        -- N. hotkey config: false disables a directive hotkey (and keeps the others)
        -- ==================================================================
        config.directives.hotkeys.hypnosis = false
        local hk2 = hotkeys_mod.new(config, ipc_client, ui, nil)
        hk2:install()
        local binds2 = make_binds(hk2)
        A(binds2.H == nil, "hotkeys.hypnosis=false must disable H")
        A(binds2.B ~= nil and binds2.RETURN ~= nil and binds2.ESCAPE ~= nil, "B / Enter / Esc stay bound")
        config.directives.hotkeys.hypnosis = "H"

        -- debug grant hotkey (config.directives.hypnosis.debug_grant_hotkey): off unless configured
        A(binds.F11 == nil, "debug_grant_hotkey is off by default")
        config.directives.hypnosis.debug_grant_hotkey = "F11"
        local grants = {}
        exec.debug_grant_hypnosis = function(selfx)
            grants[#grants + 1] = true
            return true, nil
        end
        local hk3 = hotkeys_mod.new(config, ipc_client, ui, exec)
        hk3:install()
        local binds3 = make_binds(hk3)
        A(binds3.F11 ~= nil, "debug_grant_hotkey binds its key")
        binds3.F11()
        A(#grants == 1, "the debug hotkey calls executor:debug_grant_hypnosis")
        A(reg_keybind_calls == 0, "zero RegisterKeyBind calls across all hotkey instances")
        config.directives.hotkeys.debug_grant_hotkey = nil
        config.directives.hypnosis.debug_grant_hotkey = nil

        -- ==================================================================
        -- O. glass projection: ProjectWorldLocationToWidgetPosition returns canvas units; anchors as the fallback
        -- ==================================================================
        do
            local function glass_at(px, py)
                return { IsValid = function() return true end,
                         K2_GetActorLocation = function() return { X = px, Y = py, Z = 0.0 } end }
            end
            main_sub.GlassPlacementHandler = {
                IsValid = function() return true end,
                GetGlassLeft = function() return glass_at(1500.0, 1200.0) end,
                GetGlassCenter = function() return glass_at(1920.0, 1200.0) end,
                GetGlassRight = function() return glass_at(9000.0, 1200.0) end, -- off-screen
            }
            ui._cached_main_sub = main_sub
            wll.ProjectWorldLocationToWidgetPosition = function(_, controller, loc, screen, viewport_relative)
                assert(controller == pc and viewport_relative == false)
                screen.X, screen.Y = loc.X / 2, loc.Y / 2
                return true
            end
            ui._dir_glass_pos, ui._dir_glass_at = nil, -10.0
            local gp = ui:get_glass_canvas_positions(os.clock())
            A(gp.left.projected and gp.left.x == 750.0 and gp.left.y == 600.0,
                "left glass: 1500/1200 px on a 3840x2160 @2x viewport lands at 750/600 canvas units")
            A(gp.center.projected and gp.center.x == 960.0 and gp.center.y == 600.0, "center glass projected")
            A(not gp.right.projected and gp.right.x == 0.61 * 1920.0,
                "a glass projected off-screen falls back to its fixed anchor")
            -- no usable projection (older call shape / missing function) -> anchors for every glass
            wll.ProjectWorldLocationToWidgetPosition = nil
            ui._dir_glass_pos, ui._dir_glass_at = nil, -10.0
            gp = ui:get_glass_canvas_positions(os.clock())
            A(not gp.left.projected and not gp.center.projected and gp.left.x == 0.39 * 1920.0,
                "without projection every glass uses its fixed anchor")
            main_sub.GlassPlacementHandler = nil
            ui._dir_glass_pos, ui._dir_glass_at = nil, -10.0
        end

        -- ==================================================================
        -- P. Atomic UI build: mid-build failure cleans up without mounting/caching; next open succeeds
        -- ==================================================================
        do
            -- P1: Directive layer mid-build failure must NOT mount or cache self._dl
            local old_dl = ui._dl
            ui._dl = nil
            ui._dl_mount_at = -10.0
            local old_build = ui.build_directive_layer
            local old_create = wbl.Create
            local created_hosts = {}
            wbl.Create = function(lib, owner, cls, p)
                local w = old_create(lib, owner, cls, p)
                if cls and cls.path == "/Script/UMG.UserWidget" then
                    created_hosts[#created_hosts + 1] = w
                end
                return w
            end
            ui.build_directive_layer = function()
                error("simulated mid-build directive failure")
            end
            local res_fail = ui:ensure_directive_layer(fake_now + 10.0, true)
            A(res_fail == nil and ui._dl == nil, "mid-build directive failure must not return or cache _dl")
            A(#created_hosts >= 1 and created_hosts[#created_hosts]._in_viewport ~= true,
                "mid-build failed directive host must NOT be mounted to viewport")
            -- Restore builder: next open must succeed cleanly
            ui.build_directive_layer = old_build
            local res_ok = ui:ensure_directive_layer(fake_now + 11.0, true)
            A(res_ok ~= nil and ui._dl == res_ok and res_ok.host._in_viewport == true,
                "next directive layer build after failure must succeed cleanly")
            wbl.Create = old_create

            -- P2: Settings page mid-build failure must NOT mount, cache self.page, or leak modal lock
            local old_page = ui.page
            ui.page = nil
            ui.page_open = false
            local guide_mod = require("settings_guide")
            local old_gmount = guide_mod.mount
            local fail_hosts = {}
            wbl.Create = function(lib, owner, cls, p)
                local w = old_create(lib, owner, cls, p)
                if cls and cls.path == "/Script/UMG.UserWidget" then
                    fail_hosts[#fail_hosts + 1] = w
                end
                return w
            end
            guide_mod.mount = function()
                error("simulated settings_guide mid-build crash")
            end
            local locks_before = locks.acquired
            local opened_fail = ui:open_ai_settings_page({ tab = "ai" })
            A(opened_fail == false and ui.page == nil and ui.page_open == false,
                "mid-build settings page failure must return false without caching page or marking open")
            A(#fail_hosts >= 1 and fail_hosts[#fail_hosts]._in_viewport ~= true,
                "mid-build failed settings host must NOT be mounted to viewport")
            A(locks.acquired == locks_before, "mid-build settings failure must not leak modal input lock")
            guide_mod.mount = old_gmount
            local opened_ok = ui:open_ai_settings_page({ tab = "ai" })
            A(opened_ok == true and ui.page ~= nil and ui.page_open == true and ui.page.host._in_viewport == true,
                "next settings page open after mid-build failure must succeed")
            ui:close_ai_settings_page()
            wbl.Create = old_create
            if old_page then ui.page = old_page end

            -- P3: Overlay mid-build failure must NOT mount or cache host_widget
            local old_host, old_canvas = ui.host_widget, ui.root_canvas
            ui.host_widget, ui.root_canvas = nil, nil
            local old_construct = _G.StaticConstructObject
            local n_cons = 0
            local ov_hosts = {}
            wbl.Create = function(lib, owner, cls, p)
                local w = old_create(lib, owner, cls, p)
                if cls and cls.path == "/Script/UMG.UserWidget" then
                    ov_hosts[#ov_hosts + 1] = w
                end
                return w
            end
            _G.StaticConstructObject = function(cls, outer)
                n_cons = n_cons + 1
                if cls and (cls.path == "/Script/UMG.EditableText" or cls.path == "/Script/UMG.EditableTextBox") then
                    return nil -- simulate critical chat_input missing
                end
                return old_construct(cls, outer)
            end
            local ov_fail = ui:ensure_overlay_mounted()
            A(ov_fail == false and ui.host_widget == nil and ui.root_canvas == nil,
                "overlay missing critical chat_input must abort without caching host_widget")
            A(#ov_hosts >= 1 and ov_hosts[#ov_hosts]._in_viewport ~= true,
                "failed overlay build must NOT be mounted to viewport")
            _G.StaticConstructObject = old_construct
            wbl.Create = old_create
            local ov_ok = ui:ensure_overlay_mounted()
            A(ov_ok == true and ui.host_widget ~= nil and ui.host_widget._in_viewport == true,
                "overlay remount after mid-build failure must succeed")
            if old_host and old_host:IsValid() then
                ui.host_widget, ui.root_canvas = old_host, old_canvas
            end
            if old_dl and old_dl.host and old_dl.host:IsValid() then
                ui._dl = old_dl
            end
        end

        -- ==================================================================
        -- Q. B-key ("不许偷看 · B") hover/unhover/click/close hardening & owner-scoped lock release
        -- ==================================================================
        do
            -- Q1: Strict native WB_ChoiseSimpleButton_C without "Button Style" (unhover must never pass nil to SetStyle)
            local old_create = wbl.Create
            local strict_choice_btn = nil
            local set_style_bad_calls = 0
            wbl.Create = function(lib, owner, cls, p)
                if cls and cls.kind == "choice" then
                    local comp = mk_widget("WB_ChoiseSimpleButton_C", true)
                    local nav = mk_widget("NavButton", true)
                    nav.SetStyle = function(selfn, style)
                        if style == nil then
                            set_style_bad_calls = set_style_bad_calls + 1
                            error("SetStyle(nil) access violation simulation")
                        end
                        selfn._style = style
                    end
                    comp.NavButton = nav
                    comp.NavText = mk_widget("NavText", true)
                    comp.PreConstruct = function() end
                    comp.SwitchButtonStyle = function(selfc, idx)
                        assert(selfc._valid and selfc._parent ~= nil, "SwitchButtonStyle called on invalid/unparented comp")
                        selfc._btn_style_idx = idx
                    end
                    comp.SwitchTextColorToNavigated = function(selfc) selfc._text_nav = true end
                    comp.SwitchTextColorToDefault = function(selfc) selfc._text_nav = false end
                    strict_choice_btn = comp
                    return comp
                end
                return old_create(lib, owner, cls, p)
            end
            ui._dl = nil
            ui._dl_mount_at = -10.0
            set_view({ phase = "player_choose_drinks", mode = "hell", can_buy_no_peek = true, can_buy_dare = false })
            tick(0.3)
            local db = ui._dl.e.deal_btn
            A(db ~= nil and db.native == true and db.hit ~= nil and db.w ~= nil, "deal_btn built with transparent border + native artwork")
            A(db.w:GetParent() == db.hit and db.hit:GetParent() == ui._dl.canvas, "button parent chain: comp -> hit Border -> dl.canvas")
            A(db.w.vis == 3 and db.w.NavButton.vis == 3 and db.w.NavButton.IsFocusable == false,
                "native choice button & NavButton must be HitTestInvisible and non-focusable")
            A(db.hit.vis == 0, "transparent hit border owns mouse hit-test (Visible, blocks click-through)")

            -- Hover ON -> Hover OFF -> Hover ON -> Click -> Esc Close
            mouse.vx, mouse.vy = 1760.0, 1024.0
            tick(0.1)
            A(ui._dir_hover == "deal_btn" and db.w._text_nav == true and not ui.chat_open, "hover ON styles button without opening")
            mouse.vx, mouse.vy = 10.0, 10.0
            tick(0.1)
            A(ui._dir_hover == nil and set_style_bad_calls == 0 and db.w._text_nav == false,
                "hover OFF must not call SetStyle(nil) and must unhover cleanly")
            -- Click triggers once; simultaneous B key must NOT double-trigger
            mouse.vx, mouse.vy = 1760.0, 1024.0
            tick(0.3)
            local offers_before = exec.offer_calls
            binds.LEFT_MOUSE_BUTTON()
            tick(0.05)
            A(ui.chat_open == true and ui:is_deal_composing(), "mouse click on 不许偷看 · B opens compose once")
            A(ui:open_deal_bar() == false, "B key while compose open must not double-trigger")
            -- Esc closes deal compose and restores original cursor/input mode & focus;
            -- lock release is briefly deferred (~0.18s) so the same Esc press cannot pop WB_GameMenu_C!
            input_calls = {}
            pc.bShowMouseCursor = true
            tick(0.3)
            local rel_before_esc = locks.released
            binds.ESCAPE()
            A(ui.chat_open == false and not ui:is_deal_composing(), "Esc closes deal compose immediately")
            A(input_calls[#input_calls] == "FocusViewport", "closing deal compose restores focus to game viewport")
            A(ui._locks.chat ~= nil and locks.released == rel_before_esc,
                "Esc closing deal compose must briefly defer chat lock release to prevent WB_GameMenu_C pop")
            tick(0.25)
            A(ui._locks.chat == nil and locks.released == rel_before_esc + 1,
                "deferred Esc chat lock must release cleanly after guard window")
            -- Reopening chat before deferred release completes must cancel deferral cleanly
            tick(0.3)
            A(ui:open_chat_input() == true, "reopen chat for cancel-deferral test")
            local rel_before_esc2 = locks.released
            binds.ESCAPE()
            A(ui.chat_open == false and ui._locks.chat ~= nil, "second Esc defers lock release")
            tick(0.05)
            A(ui:open_chat_input() == true and ui._locks.chat ~= nil, "reopening chat within guard window cancels pending release")
            tick(0.25)
            A(ui.chat_open == true and ui._locks.chat ~= nil and locks.released == rel_before_esc2,
                "cancelled deferral must not drop active chat lock")
            ui:close_chat_input()
            A(ui.chat_open == false and ui._locks.chat == nil and locks.released == rel_before_esc2 + 1,
                "direct close_chat_input releases lock immediately")
            -- Invalidate button mid-hover: next tick must recover without crashing
            mouse.vx, mouse.vy = 1760.0, 1024.0
            tick(0.1)
            db.w:Invalidate()
            tick(0.1)
            mouse.vx, mouse.vy = 5.0, 5.0
            wbl.Create = old_create

            -- Q2: Owner-scoped input lock release (never release foreign owner / pc when original owner is invalid)
            local owner_releases = {}
            local old_rel = lock_sub.ReleaseLocksByOwner
            lock_sub.ReleaseLocksByOwner = function(_, owner, reason)
                owner_releases[#owner_releases + 1] = { owner = owner, reason = reason and reason:ToString() or "" }
                return old_rel(lock_sub, owner, reason)
            end
            local foreign_host = mk_widget("OldOverlayHost", true)
            ui._locks.test_owner = { owner = foreign_host, reason = "TipsyMCP_TestOwner" }
            foreign_host:Invalidate()
            ui:release_input_lock("test_owner", pc)
            A(#owner_releases == 0 and ui._locks.test_owner == nil,
                "invalid original lock owner must NOT fall back to releasing locks on pc or another host")
            local valid_owner = mk_widget("ValidLockHost", true)
            ui._locks.test_owner2 = { owner = valid_owner, reason = "TipsyMCP_TestOwner2" }
            ui:release_input_lock("test_owner2", pc)
            A(#owner_releases == 1 and owner_releases[1].owner == valid_owner,
                "valid original lock owner must release strictly on that original owner")
            lock_sub.ReleaseLocksByOwner = old_rel
        end

        -- ==================================================================
        -- R. Stale widget invalidation across scene / level switch
        -- ==================================================================
        do
            set_view(held_card(true, nil))
            tick(0.3)
            A(ui:open_chat_input() == true, "chat open before scene switch")
            local old_ov_host = ui.host_widget
            local old_dl_host = ui._dl and ui._dl.host
            A(old_ov_host ~= nil and old_dl_host ~= nil, "overlay and directive layer mounted")
            -- Simulate OpenLevel destroying all viewport widgets
            old_ov_host:Invalidate()
            old_dl_host:Invalidate()
            tick(0.6)
            A(ui.chat_open == false, "scene switch invalidating overlay must close open chat cleanly")
            A(ui.host_widget ~= nil and ui.host_widget ~= old_ov_host and ui.host_widget:IsValid(),
                "overlay cleanly unbound old host and remounted fresh host")
            A(ui._dl ~= nil and ui._dl.host ~= old_dl_host and ui._dl.host:IsValid(),
                "directive layer cleanly unbound old host and remounted fresh host")
        end

        -- ==================================================================
        -- S. Media presentation safety (throwing calls, invalid mid-intro, pause/buffer preserved, recovery helper)
        -- ==================================================================
        do
            local find_cls, construct, create = _G.StaticFindObject, _G.StaticConstructObject, wbl.Create
            local player, texture, host = mk_widget("player", true), mk_widget("texture", true), nil
            local m_playing, m_paused, m_buffering, m_throw_playing, m_decoded = true, false, false, false, 1920
            local m_closed = 0
            function player:OpenFile() return true end
            function player:SetLooping() end
            function player:Pause() m_paused = true end
            function player:HasError() return false end
            function player:IsPlaying()
                if m_throw_playing then error("simulated media IsPlaying exception") end
                return m_playing
            end
            function player:IsPaused() return m_paused end
            function player:IsBuffering() return m_buffering end
            function player:Close() m_closed = m_closed + 1 end
            function texture:SetMediaPlayer() end
            function texture:UpdateResource() end
            function texture:GetWidth() return m_decoded end
            local media = { ["/Script/MediaAssets.MediaPlayer"] = player, ["/Script/MediaAssets.MediaTexture"] = texture }
            _G.StaticFindObject = function(path)
                if media[path] then return { path = path, IsValid = function() return true end } end
                return find_cls(path)
            end
            _G.StaticConstructObject = function(cls, outer) return media[cls.path] or construct(cls, outer) end
            wbl.Create = function(lib, owner, cls, p)
                if cls and cls.path == "/Script/UMG.UserWidget" then
                    host = mk_widget("movie_host", true)
                    host.WidgetTree = mk_widget("tree", true)
                    host.SetCursor = function() end
                    return host
                end
                return create(lib, owner, cls, p)
            end

            -- S1: Throwing media call must clean up movie, release lock, fire callback once (never stall main loop)
            local cb_s1 = 0
            ui:play_hypnosis_roll(true, 0.65, function() cb_s1 = cb_s1 + 1 end)
            tick(0.1)
            A(ui.directive_movie ~= nil and ui._locks.roll ~= nil, "roll movie started")
            m_throw_playing = true
            tick(0.1)
            m_throw_playing = false
            A(ui.directive_movie == nil and ui._locks.roll == nil and cb_s1 == 1 and host._in_viewport ~= true,
                "throwing media call must clean up movie, remove host, release roll lock, and fire callback once")

            -- S2: Normal pause & buffering MUST NOT be forcefully skipped
            local cb_s2 = 0
            m_playing, m_paused, m_buffering = true, false, false
            ui:play_hypnosis_roll(true, 0.65, function() cb_s2 = cb_s2 + 1 end)
            tick(0.1) -- reveals first frame
            A(ui.directive_movie ~= nil and ui.directive_movie.visible == true, "movie revealed")
            m_playing, m_paused = false, true
            tick(1.5)
            A(ui.directive_movie ~= nil and cb_s2 == 0, "paused movie must NOT be forcefully skipped")
            m_paused, m_buffering = false, true
            tick(1.5)
            A(ui.directive_movie ~= nil and cb_s2 == 0, "buffering movie must NOT be forcefully skipped")
            -- S3: Recovery helper cleanly aborts and releases lock
            A(type(ui.recover_failed_presentation) == "function", "ui:recover_failed_presentation helper must exist")
            ui:recover_failed_presentation("test_recovery")
            A(ui.directive_movie == nil and ui._locks.roll == nil and cb_s2 == 1,
                "recover_failed_presentation cleans up active presentation and releases locks")

            -- S4: Invalid player mid-intro during kiss presentation
            local cb_s4 = 0
            player._valid = true
            m_playing, m_paused, m_buffering = true, false, false
            A(ui:play_kiss_presentation(function() cb_s4 = cb_s4 + 1 end), "kiss started for mid-intro invalidation")
            tick(0.5)
            player:Invalidate()
            tick(0.1)
            A(ui.directive_movie == nil and ui._locks.kiss == nil and cb_s4 == 1,
                "invalid player mid-intro must clean up without crashing or leaking kiss lock")

            _G.StaticFindObject, _G.StaticConstructObject, wbl.Create = find_cls, construct, create
        end

        -- ==================================================================
        -- T. Independent HandCheck (UBCS_StatusCheckSubsystem / UBCS_HandCheckWidget) & Unified Hand Order
        -- ==================================================================
        do
            local old_find_first = _G.FindFirstOf
            local old_find_all = _G.FindAllOf
            local old_create = wbl.Create

            -- Native progress subsystem (must NEVER be mutated by read-only HandCheck!)
            local native_skill_items = { mk_widget("DA_Skill_1"), mk_widget("DA_Skill_2") }
            local base_hand_limit = 5
            local prog_sub = {
                IsValid = function() return true end,
                BaseHandLimit = base_hand_limit,
                CurrentSkillItems = native_skill_items,
                GetCurrentSkillItems = function(selfp) return selfp.CurrentSkillItems end,
                GetHandLimit = function(selfp) return selfp.BaseHandLimit end,
            }

            local card_cls = mk_widget("WB_MainGame_SkillCard_C_Class", true)
            local hc_mod_creates = 0
            local function mk_skill_card(skill_data)
                local c = mk_widget("WB_MainGame_SkillCard_C", true)
                c.SkillData = skill_data
                c.Image = mk_widget("image")
                c.Image.SetColorAndOpacity = function(img, v)
                    img.tint = v.R
                    img.ColorAndOpacity = { R = v.R, G = v.G, B = v.B, A = v.A }
                end
                c.Image.SetBrushFromTexture = function(img, tex) img._tex = tex end
                c["Change SkillData"] = function(selfc, data) selfc.SkillData = data end
                c.IsBeingNavigated = function(selfc) return selfc.navigated == true end
                c.StopAnimation = function() end
                c.GetClass = function() return card_cls end
                return c
            end

            wbl.Create = function(lib, owner, cls, p)
                if cls == card_cls then
                    hc_mod_creates = hc_mod_creates + 1
                    return mk_skill_card(nil)
                end
                return old_create(lib, owner, cls, p)
            end

            local hc_widget = nil
            local hc_open = false
            local hc_allow_empty_open = true
            local status_sub = {
                IsValid = function() return true end,
                Screen = nil,
                IsStatusCheckOpen = function() return hc_open end,
                IsHandCheckAvailable = function() return #native_skill_items > 0 end,
                GetHandCardCount = function() return #native_skill_items end,
                GetAvailablePhase = function() return 3 end, -- HandCheck
                OpenHandCheck = function(selfs, screen_cls)
                    if not hc_allow_empty_open and #native_skill_items == 0 then
                        return false
                    end
                    hc_open = true
                    local w = mk_widget("WB_MainGame_HandCheck_C", true)
                    w.CardClass = card_cls
                    w.CardArea = mk_widget("HorizontalBox_CardArea", true)
                    w.Dialogue = mk_widget("WB_CommonDialogue_C", true)
                    w.Dialogue.RenderOpacity = 0.85
                    w.BackButton = mk_widget("BackButton", true)
                    w.Cards = {}
                    for _, item in ipairs(native_skill_items) do
                        local c = mk_skill_card(item)
                        w.CardArea:AddChildToHorizontalBox(c)
                        w.Cards[#w.Cards + 1] = c
                    end
                    hc_widget = w
                    selfs.Screen = w
                    return true
                end,
                CloseStatusCheck = function(selfs)
                    hc_open = false
                    if hc_widget then hc_widget:SetVisibility(1) end
                    selfs.Screen = nil
                end,
            }
            local hc_btn = mk_widget("WB_MainGame_HandCheckButton_C", true)
            hc_btn.Phase = 3
            hc_btn.ScreenClass = mk_widget("HandCheckScreenClass", true)
            hc_btn.OpenButton = mk_widget("OpenButton", true)
            hc_btn.OpenButton.SetIsEnabled = function(selfb, en) selfb._enabled = en end
            hc_btn.OpenButton.GetIsEnabled = function(selfb) return selfb._enabled ~= false end

            _G.FindFirstOf = function(cls)
                if cls == "BCS_StatusCheckSubsystem" then return status_sub end
                if cls == "BCS_PlayerProgressSubsystem" then return prog_sub end
                if cls == "BCS_HandCheckWidget" then return hc_open and hc_widget or nil end
                return old_find_first(cls)
            end
            _G.FindAllOf = function(cls)
                if cls == "BCS_StatusCheckButton" then return { hc_btn } end
                return old_find_all(cls)
            end
            ui._dir_tex.card = mk_widget("texture")

            -- T1: No-hypnosis invariance (native HandCheck untouched)
            set_view({ phase = "player_select_glass", hypnosis_hand_phase = false })
            status_sub:OpenHandCheck(hc_btn.ScreenClass)
            tick(0.2)
            A(#hc_widget.CardArea.children == 2 and hc_mod_creates == 0,
                "without hypnosis card, HandCheck native UI must be completely unchanged")
            status_sub:CloseStatusCheck()
            tick(0.1)

            -- T2: Mixed hand (2 native + 1 hypnosis), order matches combat hand, no per-frame rebuild, read-only H/click guard
            local v_mixed = set_view(held_card(true, nil))
            v_mixed.phase = "player_turn"
            v_mixed.hypnosis_hand_phase = true
            v_mixed.hypnosis_tax = 15
            status_sub:OpenHandCheck(hc_btn.ScreenClass)
            tick(0.1)
            A(#hc_widget.CardArea.children == 3, "HandCheck must show 2 native + 1 hypnosis card, got " .. tostring(#hc_widget.CardArea.children))
            A(hc_widget.CardArea.children[1].SkillData == native_skill_items[1]
                and hc_widget.CardArea.children[2].SkillData == native_skill_items[2]
                and hc_widget.CardArea.children[3].SkillData == ui._hyp_asset,
                "HandCheck card order must match combat hand (native..., hypnosis)")
            A(#prog_sub.CurrentSkillItems == 2 and prog_sub.BaseHandLimit == base_hand_limit,
                "HandCheck must NEVER mutate CurrentSkillItems or BaseHandLimit")
            local creates_after_first = hc_mod_creates
            -- Tick 20 frames (1.0s): MUST NOT rebuild every frame!
            tick(1.0)
            A(hc_mod_creates == creates_after_first, "HandCheck must NOT rebuild card every frame")
            -- Helper: active HandCheck preview text & visibility (must render ABOVE HandCheck, NOT on ZOrder 996 dl.e.tip!)
            local function hc_tip_entry()
                local pv = ui._hc_preview_layer
                if pv and pv.e and pv.e.tip then return pv.e.tip, pv.host end
                return nil, nil
            end

            -- Focus shows name/effect/cost (read-only) ABOVE HandCheck (ZOrder >= 10000, NOT on ZOrder 996 dl!)
            local hc_hyp = hc_widget.CardArea.children[3]
            hc_hyp.navigated = true
            tick(0.1)
            local hct, hchost = hc_tip_entry()
            A(hct ~= nil and hchost ~= nil and (hchost._z or 0) >= 10000,
                "HandCheck preview must mount on high-ZOrder layer (>=10000) above UBCS_HandCheckWidget")
            A(ui._dl.e.tip.vis == 1,
                "HandCheck preview must NOT draw on low-ZOrder (996) dl.e.tip behind UBCS_HandCheckWidget")
            A(hct.vis == 3 and hct.text:find("催眠", 1, true)
                and hct.text:find("65%", 1, true) and hct.text:find("15", 1, true),
                "HandCheck focus must show hypnosis name, effect/chance, and cost")
            -- Read-only guard: H hotkey and clicking/pressing card in HandCheck NEVER casts or consumes!
            local plays_before_hc = exec.play_calls
            A(ui:hotkey_play_hypnosis() == false, "H hotkey must be blocked while HandCheck is open")
            press(hc_hyp)
            tick(0.05)
            A(exec.play_calls == plays_before_hc and not ui:is_hypnosis_effect_panel_open(),
                "pressing H or clicking card in HandCheck must NEVER cast or consume")
            -- Closing removes ONLY mod-created card and restores native cards & Dialogue opacity
            hc_hyp.navigated = false
            local saved_hc = hc_widget
            status_sub:CloseStatusCheck()
            tick(0.15)
            A(#saved_hc.CardArea.children == 2 and saved_hc.CardArea.children[1].SkillData == native_skill_items[1]
                and saved_hc.CardArea.children[2].SkillData == native_skill_items[2],
                "closing HandCheck must remove ONLY mod-created cards and keep native cards intact")
            A(saved_hc.Dialogue.opacity == 0.85, "closing HandCheck must restore native Dialogue opacity")

            -- T3: Help-page return (widget instance recreated / CardArea rebuilt)
            status_sub:OpenHandCheck(hc_btn.ScreenClass)
            tick(0.1)
            A(#hc_widget.CardArea.children == 3, "open before help page")
            -- Simulate returning from help page: native rebuilds CardArea with only native cards
            hc_widget.CardArea:ClearChildren()
            for _, item in ipairs(native_skill_items) do
                hc_widget.CardArea:AddChildToHorizontalBox(mk_skill_card(item))
            end
            tick(0.1)
            A(#hc_widget.CardArea.children == 3 and hc_widget.CardArea.children[3].SkillData == ui._hyp_asset,
                "help-page return rebuilding CardArea must restore hypnosis card cleanly")
            status_sub:CloseStatusCheck()
            tick(0.1)

            -- T4: 10x rapid reopen — no duplicates, no gaps, no focus loss, no accidental cast
            for rep = 1, 10 do
                status_sub:OpenHandCheck(hc_btn.ScreenClass)
                tick(0.05)
                A(#hc_widget.CardArea.children == 3, "rapid reopen #" .. rep .. " must have exact count 3")
                hc_widget.CardArea.children[3].navigated = true
                tick(0.05)
                local r_tip = hc_tip_entry()
                A(r_tip ~= nil and r_tip.vis == 3, "rapid reopen #" .. rep .. " focus preview must display above HandCheck")
                hc_widget.CardArea.children[3].navigated = false
                local w_ref = hc_widget
                status_sub:CloseStatusCheck()
                tick(0.05)
                A(#w_ref.CardArea.children == 2, "rapid close #" .. rep .. " must leave exact 2 native cards")
            end
            A(exec.play_calls == plays_before_hc, "10x rapid reopen must never accidentally cast")

            -- T5: Temporarily unavailable & full hand (5 native + 1 hypnosis)
            local full_items = {}
            for i = 1, 5 do full_items[i] = mk_widget("DA_Skill_Full_" .. i) end
            native_skill_items = full_items
            prog_sub.CurrentSkillItems = full_items
            set_view(held_card(false, "脑雾下醉酒度不足（需要 28）"))
            status_sub:OpenHandCheck(hc_btn.ScreenClass)
            tick(0.1)
            A(#hc_widget.CardArea.children == 6 and hc_widget.CardArea.children[6].Image.tint == 0.2,
                "full hand + unavailable hypnosis stays visible at index 6 with unavailable dim tint")
            hc_widget.CardArea.children[6].navigated = true
            tick(0.1)
            local u_tip = hc_tip_entry()
            A(u_tip ~= nil and u_tip.text:find("脑雾", 1, true) ~= nil, "unavailable HandCheck focus shows reason")
            -- Discard / use while HandCheck open removes mod card cleanly
            set_view({})
            tick(0.2)
            A(#hc_widget.CardArea.children == 5 and (hc_tip_entry() == nil or hc_tip_entry().vis == 1) and ui._dl.e.tip.vis == 1,
                "using/discarding hypnosis removes it from HandCheck leaving 5 native cards")
            status_sub:CloseStatusCheck()
            tick(0.1)

            -- T6: Hypnosis-only (0 native cards + 1 hypnosis card) — MUST allow opening HandCheck!
            native_skill_items = {}
            prog_sub.CurrentSkillItems = {}
            set_view(held_card(true, nil))
            hc_btn.OpenButton:SetIsEnabled(false) -- native disables button when GetHandCardCount() == 0
            tick(0.2)
            A(hc_btn.OpenButton:GetIsEnabled() == true,
                "hypnosis-only hand must enable native HandCheckButton without mutating CurrentSkillItems")
            A(#prog_sub.CurrentSkillItems == 0, "CurrentSkillItems remains 0 (never mutated)")
            -- Case 6a: native OpenHandCheck refuses 0 native cards -> fallback read-only HandCheck opens!
            hc_allow_empty_open = false
            A(type(ui.open_hand_check_view) == "function" and ui:open_hand_check_view() == true,
                "hypnosis-only HandCheck must open even when native OpenHandCheck rejects 0 native cards")
            tick(0.1)
            A(ui:is_hand_check_open() == true, "read-only HandCheck fallback reports open")
            A(ui:hotkey_play_hypnosis() == false and exec.play_calls == plays_before_hc,
                "read-only HandCheck fallback blocks H cast")
            tick(0.3)
            binds.ESCAPE()
            tick(0.05)
            A(ui:is_hand_check_open() == false, "Esc closes hypnosis-only read-only HandCheck cleanly")
            -- Case 6b: native OpenHandCheck allows 0 native cards -> binds hypnosis card into native Screen
            hc_allow_empty_open = true
            A(ui:open_hand_check_view() == true, "hypnosis-only opens native HandCheck when allowed")
            tick(0.1)
            A(#hc_widget.CardArea.children == 1 and hc_widget.CardArea.children[1].SkillData == ui._hyp_asset,
                "hypnosis-only native HandCheck displays the 1 hypnosis card")
            status_sub:CloseStatusCheck()
            tick(0.1)

            -- T7: Cross-table transition (deal_index 3 -> 4, new native cards + updated chance 80%)
            local t4_native = { mk_widget("DA_Skill_Table4_A") }
            native_skill_items = t4_native
            prog_sub.CurrentSkillItems = t4_native
            local v_t4 = set_view(held_card(true, nil))
            v_t4.deal_index = 4
            v_t4.hypnosis.current_chance = 0.80
            v_t4.hypnosis.mod_hand[1].success_chance = 0.80
            status_sub:OpenHandCheck(hc_btn.ScreenClass)
            tick(0.15)
            A(#hc_widget.CardArea.children == 2
                and hc_widget.CardArea.children[1].SkillData == t4_native[1]
                and hc_widget.CardArea.children[2].SkillData == ui._hyp_asset,
                "cross-table HandCheck reflects new table native cards + hypnosis order")
            hc_widget.CardArea.children[2].navigated = true
            tick(0.1)
            local x_tip = hc_tip_entry()
            A(x_tip ~= nil and x_tip.vis == 3 and x_tip.text:find("80%", 1, true) ~= nil,
                "cross-table HandCheck focus shows updated 80% chance")
            hc_widget.CardArea.children[2].navigated = false
            status_sub:CloseStatusCheck()
            tick(0.1)

            -- T8: Strict mock widget guard — missing critical methods must fail loudly, not silently return nil
            local strict_w = mk_widget("StrictProbe", true)
            local ok_miss = pcall(function() strict_w:NonExistentCriticalMethod() end)
            A(ok_miss == false, "strict mock widget must error on missing critical method")
            strict_w:Invalidate()
            A(strict_w:IsValid() == false, "mock widget invalidation sets IsValid() -> false")
            local ok_inv = pcall(function() strict_w:SetVisibility(0) end)
            A(ok_inv == false, "calling mutating method on invalidated mock widget must error")

            -- T9: Realistic UE5 UCanvasPanel fan-arc HandCheck layout + bidirectional UINav wiring + focus scale
            do
                local function mk_canvas_slot(pos, size, anchors, align, auto_size, z)
                    local sl = mk_widget("CanvasPanelSlot", true)
                    sl._pos = { X = pos.X, Y = pos.Y }
                    sl._size = { X = size.X, Y = size.Y }
                    sl._anchors = anchors or { Minimum = { X = 0.5, Y = 1.0 }, Maximum = { X = 0.5, Y = 1.0 } }
                    sl._align = { X = align.X, Y = align.Y }
                    sl._auto_size = auto_size == true
                    sl._z = z or 0
                    sl.GetPosition = function(s) return { X = s._pos.X, Y = s._pos.Y } end
                    sl.SetPosition = function(s, v) s._pos = { X = v.X, Y = v.Y } end
                    sl.GetSize = function(s) return { X = s._size.X, Y = s._size.Y } end
                    sl.SetSize = function(s, v) s._size = { X = v.X, Y = v.Y } end
                    sl.GetAnchors = function(s) return s._anchors end
                    sl.SetAnchors = function(s, v) s._anchors = v end
                    sl.GetAlignment = function(s) return { X = s._align.X, Y = s._align.Y } end
                    sl.SetAlignment = function(s, v) s._align = { X = v.X, Y = v.Y } end
                    sl.GetAutoSize = function(s) return s._auto_size end
                    sl.SetAutoSize = function(s, v) s._auto_size = v == true end
                    sl.GetZOrder = function(s) return s._z end
                    sl.SetZOrder = function(s, v) s._z = v end
                    return sl
                end
                local function mk_fan_card(skill_data)
                    local c = mk_skill_card(skill_data)
                    c.NavButton = mk_widget("NavButton", true)
                    c.NavButton._nav = {}
                    c.NavButton.SetNavigationRuleExplicit = function(s, dir, target) s._nav[dir] = target end
                    c.NavButton.SetFocus = function(s) s._focused = true end
                    c.NavButton.SetKeyboardFocus = function(s) s._focused = true end
                    c._nav = {}
                    c.SetNavigationRuleExplicit = function(s, dir, target) s._nav[dir] = target end
                    c.PreConstruct = function(s) s._preconstructed = true end
                    c.SetRenderTransformAngle = function(s, a) s._rt_angle = a; s.RenderTransform.Angle = a end
                    c.SetRenderTranslation = function(s, v) s.RenderTransform.Translation = { X = v.X, Y = v.Y } end
                    c.SetRenderScale = function(s, v) s.RenderTransform.Scale = { X = v.X, Y = v.Y }; s.scale = v.X end
                    c.Focused = function(s) s._focused_calls = (s._focused_calls or 0) + 1 end
                    c.UnFocusd = function(s) s._unfocused_calls = (s._unfocused_calls or 0) + 1 end
                    c.HasAnyUserFocus = function(s) return s._focused == true end
                    c.RenderTransform = { Translation = { X = 0, Y = 0 }, Angle = 0, Scale = { X = 1, Y = 1 } }
                    c.Angle = 0
                    c["Init Translation"] = { X = 0, Y = 0 }
                    return c
                end
                local fan_cls = mk_widget("WB_MainGame_SkillCard_FanClass", true)
                local fan_old_create = wbl.Create
                wbl.Create = function(lib, owner, cls, p)
                    if cls == fan_cls then
                        local c = mk_fan_card(nil)
                        c.GetClass = function() return fan_cls end
                        return c
                    end
                    return fan_old_create(lib, owner, cls, p)
                end
                local six_items = {}
                for i = 1, 6 do six_items[i] = mk_widget("DA_Fan_" .. i) end
                native_skill_items = six_items
                prog_sub.CurrentSkillItems = six_items

                local fan_hc = mk_widget("WB_MainGame_HandCheck_C", true)
                fan_hc.CardClass = fan_cls
                fan_hc.FocusedCardScale = 1.12
                local fan_canvas = mk_widget("CanvasPanel", true)
                fan_canvas.GetClass = function() return { GetFName = function() return ftext("CanvasPanel") end } end
                fan_canvas.AddChildToCanvas = function(selfc, child)
                    child._parent = selfc
                    selfc.children[#selfc.children + 1] = child
                    local sl = mk_canvas_slot({ X = 0, Y = 0 }, { X = 100, Y = 30 }, nil, { X = 0, Y = 0 }, false, 0)
                    child.Slot = sl
                    return sl
                end
                fan_canvas.AddChild = fan_canvas.AddChildToCanvas
                fan_hc.CardArea = fan_canvas
                fan_hc.Dialogue = mk_widget("WB_CommonDialogue_C", true)
                fan_hc.Dialogue.RenderOpacity = 0.9
                fan_hc.BackButton = mk_widget("BackButton", true)
                fan_hc.BackButton.NavButton = mk_widget("BackNavButton", true)
                fan_hc.BackButton._nav = {}
                fan_hc.BackButton.NavButton._nav = {}
                fan_hc.BackButton.SetNavigationRuleExplicit = function(s, dir, target) s._nav[dir] = target end
                fan_hc.BackButton.NavButton.SetNavigationRuleExplicit = function(s, dir, target) s._nav[dir] = target end
                fan_hc.Cards = {}
                for i, item in ipairs(six_items) do
                    local c = mk_fan_card(item)
                    c.GetClass = function() return fan_cls end
                    local sl = fan_canvas:AddChildToCanvas(c)
                    -- Realistic 6-card fan arc: X steps +140, Y arcs down at edges, Angle steps +7 deg
                    local x = -420 + (i - 1) * 140
                    local y = -220 + (i - 3.5) * (i - 3.5) * 10
                    local ang = -17.5 + (i - 1) * 7.0
                    sl:SetPosition({ X = x, Y = y })
                    sl:SetSize({ X = 260, Y = 380 })
                    sl:SetAlignment({ X = 0.5, Y = 1.0 })
                    sl:SetZOrder(i)
                    c.Angle = ang
                    c.RenderTransform.Angle = ang
                    c["Init Translation"] = { X = 0, Y = 0 }
                    fan_hc.Cards[#fan_hc.Cards + 1] = c
                end
                -- Native wiring: Card #6 Right -> BackButton, BackButton Left -> Card #6
                local card6 = fan_hc.Cards[6]
                card6:SetNavigationRuleExplicit(1, fan_hc.BackButton.NavButton)
                card6.NavButton:SetNavigationRuleExplicit(1, fan_hc.BackButton.NavButton)
                fan_hc.BackButton:SetNavigationRuleExplicit(0, card6.NavButton)
                fan_hc.BackButton.NavButton:SetNavigationRuleExplicit(0, card6.NavButton)

                status_sub.Screen = fan_hc
                hc_widget = fan_hc
                hc_open = true
                set_view(held_card(true, nil))
                tick(0.15)

                A(#fan_canvas.children == 7, "CanvasPanel HandCheck must have 7 cards (6 native + 1 hypnosis)")
                local card7 = fan_canvas.children[7]
                A(card7.SkillData == ui._hyp_asset and card7.vis == 0 and card7.ParentWidget == fan_hc,
                    "7th fan card must be visible, have hypnosis SkillData, and ParentWidget == hc")
                -- Extrapolated fan slot: X = card6.X + 140 = 420, Size = 260x380, ZOrder = 7, Angle > card6.Angle
                A(math.abs(card7.Slot._pos.X - 420) < 1 and card7.Slot._size.X == 260 and card7.Slot._size.Y == 380,
                    "7th fan card must extrapolate CanvasPanelSlot position & copy card size (got X="
                    .. tostring(card7.Slot._pos.X) .. ", W=" .. tostring(card7.Slot._size.X) .. ")")
                A(card7.Slot._z == 7 and card7.Angle > card6.Angle and card7._rt_angle == card7.Angle,
                    "7th fan card must continue fan ZOrder and Angle arc")
                -- Bidirectional UINav explicit navigation: card6 <-> card7 <-> BackButton
                A(card6.NavButton._nav[1] == card7.NavButton and card7.NavButton._nav[0] == card6.NavButton,
                    "Card #6 Right <-> Card #7 Left navigation must be wired")
                A(card7.NavButton._nav[1] == fan_hc.BackButton.NavButton and fan_hc.BackButton.NavButton._nav[0] == card7.NavButton,
                    "Card #7 Right <-> BackButton Left navigation must be wired")
                -- Focus via NavButton keyboard focus scales card7, fires Focused(), and shows read-only preview
                card7.NavButton._focused = true
                tick(0.1)
                A((card7._focused_calls or 0) >= 1 and math.abs((card7.scale or 0) - 1.12) < 0.01 and card7.Slot._z > 7,
                    "focusing 7th fan card via NavButton focus must scale by FocusedCardScale & raise ZOrder")
                local f_tip = hc_tip_entry()
                A(f_tip ~= nil and f_tip.vis == 3 and f_tip.text:find("仅供查看", 1, true) ~= nil and ui._dl.e.tip.vis == 1,
                    "focusing 7th fan card must show read-only preview above HandCheck")
                -- Unfocus restores scale, ZOrder, and fires UnFocusd()
                card7.NavButton._focused = false
                tick(0.1)
                A((card7._unfocused_calls or 0) >= 1 and math.abs((card7.scale or 0) - 1.0) < 0.01 and card7.Slot._z == 7,
                    "unfocusing 7th fan card must restore base scale & ZOrder")
                -- Closing HandCheck removes ONLY card7 and restores card6 <-> BackButton navigation
                status_sub:CloseStatusCheck()
                tick(0.1)
                A(#fan_canvas.children == 6 and card6.NavButton._nav[1] == fan_hc.BackButton.NavButton
                    and fan_hc.BackButton.NavButton._nav[0] == card6.NavButton and fan_hc.Dialogue.opacity == 0.9,
                    "closing CanvasPanel HandCheck removes only card7 and restores Card #6 <-> BackButton nav & Dialogue opacity")

                -- T10: Live UE5 exact hierarchy: hc.CardArea is a UWidgetSwitcher wrapping the active card page!
                -- (a) WidgetSwitcher -> active CanvasPanel (6 fanned native cards)
                local sw_hc = mk_widget("WB_MainGame_HandCheck_C", true)
                sw_hc.CardClass = fan_cls
                sw_hc.FocusedCardScale = 1.12
                local sw = mk_widget("WidgetSwitcher", true)
                sw.GetClass = function() return { GetFName = function() return ftext("WidgetSwitcher") end } end
                local sw_page = mk_widget("CanvasPanel", true)
                sw_page.GetClass = function() return { GetFName = function() return ftext("CanvasPanel") end } end
                sw_page.AddChildToCanvas = function(selfc, child)
                    child._parent = selfc
                    selfc.children[#selfc.children + 1] = child
                    local sl = mk_canvas_slot({ X = 0, Y = 0 }, { X = 100, Y = 30 }, nil, { X = 0, Y = 0 }, false, 0)
                    child.Slot = sl
                    return sl
                end
                sw_page.AddChild = sw_page.AddChildToCanvas
                sw:AddChild(sw_page)
                sw.GetActiveWidget = function() return sw_page end
                sw_hc.CardArea = sw
                sw_hc.Dialogue = mk_widget("WB_CommonDialogue_C", true)
                sw_hc.Dialogue.RenderOpacity = 0.9
                sw_hc.BackButton = mk_widget("BackButton", true)
                sw_hc.BackButton.NavButton = mk_widget("BackNavButton", true)
                sw_hc.BackButton._nav = {}
                sw_hc.BackButton.NavButton._nav = {}
                sw_hc.BackButton.SetNavigationRuleExplicit = function(s, dir, target) s._nav[dir] = target end
                sw_hc.BackButton.NavButton.SetNavigationRuleExplicit = function(s, dir, target) s._nav[dir] = target end
                sw_hc.Cards = {}
                for i, item in ipairs(six_items) do
                    local c = mk_fan_card(item)
                    c.GetClass = function() return fan_cls end
                    local sl = sw_page:AddChildToCanvas(c)
                    sl:SetPosition({ X = -420 + (i - 1) * 140, Y = -220 + (i - 3.5) * (i - 3.5) * 10 })
                    sl:SetSize({ X = 260, Y = 380 })
                    sl:SetAlignment({ X = 0.5, Y = 1.0 })
                    sl:SetZOrder(i)
                    c.Angle = -17.5 + (i - 1) * 7.0
                    c.RenderTransform.Angle = c.Angle
                    sw_hc.Cards[#sw_hc.Cards + 1] = c
                end
                local sw_c6 = sw_hc.Cards[6]
                sw_c6:SetNavigationRuleExplicit(1, sw_hc.BackButton.NavButton)
                sw_c6.NavButton:SetNavigationRuleExplicit(1, sw_hc.BackButton.NavButton)
                sw_hc.BackButton:SetNavigationRuleExplicit(0, sw_c6.NavButton)
                sw_hc.BackButton.NavButton:SetNavigationRuleExplicit(0, sw_c6.NavButton)

                status_sub.Screen = sw_hc
                hc_widget = sw_hc
                hc_open = true
                tick(0.15)
                A(#sw.children == 1,
                    "WidgetSwitcher CardArea must NEVER receive mod_card as an inactive page (got children=" .. tostring(#sw.children) .. ")")
                A(#sw_page.children == 7,
                    "active page inside WidgetSwitcher must hold 6 native + 1 hypnosis card (got " .. tostring(#sw_page.children) .. ")")
                local sw_c7 = sw_page.children[7]
                A(sw_c7.SkillData == ui._hyp_asset and math.abs(sw_c7.Slot._pos.X - 420) < 1 and sw_c7.Slot._z == 7,
                    "7th card inside WidgetSwitcher->CanvasPanel must extrapolate fan position & ZOrder")
                A(sw_c6.NavButton._nav[1] == sw_c7.NavButton and sw_c7.NavButton._nav[0] == sw_c6.NavButton
                    and sw_c7.NavButton._nav[1] == sw_hc.BackButton.NavButton,
                    "WidgetSwitcher->CanvasPanel must wire Card #6 <-> Card #7 <-> BackButton navigation")
                status_sub:CloseStatusCheck()
                tick(0.1)
                A(#sw.children == 1 and #sw_page.children == 6 and sw_c6.NavButton._nav[1] == sw_hc.BackButton.NavButton,
                    "closing WidgetSwitcher HandCheck must remove card7 from active page and restore nav")

                -- (b) WidgetSwitcher -> active HorizontalBox (6 cards using Angle + Init Translation fan)
                local hb_hc = mk_widget("WB_MainGame_HandCheck_C", true)
                hb_hc.CardClass = fan_cls
                hb_hc.FocusedCardScale = 1.15
                local sw2 = mk_widget("WidgetSwitcher", true)
                sw2.GetClass = function() return { GetFName = function() return ftext("WidgetSwitcher") end } end
                local hb_page = mk_widget("HorizontalBox", true)
                hb_page.GetClass = function() return { GetFName = function() return ftext("HorizontalBox") end } end
                sw2:AddChild(hb_page)
                sw2.GetActiveWidget = function() return hb_page end
                hb_hc.CardArea = sw2
                hb_hc.Dialogue = mk_widget("WB_CommonDialogue_C", true)
                hb_hc.Dialogue.RenderOpacity = 0.85
                hb_hc.BackButton = mk_widget("BackButton", true)
                hb_hc.BackButton.NavButton = mk_widget("BackNavButton", true)
                hb_hc.BackButton._nav = {}
                hb_hc.BackButton.NavButton._nav = {}
                hb_hc.BackButton.SetNavigationRuleExplicit = function(s, dir, target) s._nav[dir] = target end
                hb_hc.BackButton.NavButton.SetNavigationRuleExplicit = function(s, dir, target) s._nav[dir] = target end
                hb_hc.Cards = {}
                for i, item in ipairs(six_items) do
                    local c = mk_fan_card(item)
                    c.GetClass = function() return fan_cls end
                    hb_page:AddChildToHorizontalBox(c)
                    c.Angle = -15.0 + (i - 1) * 6.0
                    c.RenderTransform.Angle = c.Angle
                    local ty = (i - 3.5) * (i - 3.5) * 4.0
                    c["Init Translation"] = { X = 0, Y = ty }
                    c.RenderTransform.Translation = { X = 0, Y = ty }
                    hb_hc.Cards[#hb_hc.Cards + 1] = c
                end
                local hb_c6 = hb_hc.Cards[6]
                hb_c6.NavButton:SetNavigationRuleExplicit(1, hb_hc.BackButton.NavButton)
                hb_hc.BackButton.NavButton:SetNavigationRuleExplicit(0, hb_c6.NavButton)

                status_sub.Screen = hb_hc
                hc_widget = hb_hc
                hc_open = true
                tick(0.15)
                A(#sw2.children == 1 and #hb_page.children == 7,
                    "WidgetSwitcher->HorizontalBox must attach 7th card to active HorizontalBox, not WidgetSwitcher")
                local hb_c7 = hb_page.children[7]
                A(hb_c7.Angle > hb_c6.Angle and hb_c7._rt_angle == hb_c7.Angle
                    and hb_c7.RenderTransform.Translation.Y > hb_c6.RenderTransform.Translation.Y,
                    "WidgetSwitcher->HorizontalBox 7th card must extrapolate fan Angle and RenderTransform Y arc")
                A(hb_c6.NavButton._nav[1] == hb_c7.NavButton and hb_c7.NavButton._nav[0] == hb_c6.NavButton
                    and hb_c7.NavButton._nav[1] == hb_hc.BackButton.NavButton,
                    "WidgetSwitcher->HorizontalBox must wire Card #6 <-> Card #7 <-> BackButton navigation")
                hb_c7.NavButton._focused = true
                tick(0.1)
                A(math.abs((hb_c7.scale or 0) - 1.15) < 0.01 and (hb_c7._focused_calls or 0) >= 1,
                    "focusing 7th card in HorizontalBox must apply FocusedCardScale & Focused()")
                hb_c7.NavButton._focused = false
                status_sub:CloseStatusCheck()
                tick(0.1)
                A(#sw2.children == 1 and #hb_page.children == 6 and hb_c6.NavButton._nav[1] == hb_hc.BackButton.NavButton,
                    "closing WidgetSwitcher->HorizontalBox HandCheck removes only card7 and restores nav")

                -- T11: HandCheck focus description box ABOVE UBCS_HandCheckWidget
                -- (a) Strategy 1: hc.Dialogue sits inside hc's root CanvasPanel with DialogueZOrder/CardAreaZOrder/HelpNavZOrder
                --     and WB_CommonDialogue_C is available -> mod mounts separate WB_CommonDialogue_C + cost text directly on
                --     hc's root CanvasPanel at ZOrder > max(DialogueZOrder, CardAreaZOrder, HelpNavZOrder), hides hc.Dialogue
                --     without mutating it, restores hc.Dialogue on native focus, and cleans up all mod widgets on close!
                local dlg_cls = mk_widget("WB_CommonDialogue_C_Class", true)
                local old_static_find = _G.StaticFindObject
                _G.StaticFindObject = function(path)
                    if path == "/Game/Bacchus/Art/UI/Common/WB_CommonDialogue.WB_CommonDialogue_C" then
                        return dlg_cls
                    end
                    return old_static_find(path)
                end
                local created_hc_dlgs = {}
                local t11_old_create = wbl.Create
                wbl.Create = function(lib, owner, cls, p)
                    if cls == dlg_cls then
                        local d = mk_widget("WB_CommonDialogue_Mod", true)
                        d.WidgetSwitcher_Bottom = mk_widget("WidgetSwitcher_Bottom", true)
                        d["Change Manual"] = function(selfd, is_red, is_two, title, heading, main, sub)
                            local function txt(v) return (type(v) == "table" and v.ToString) and v:ToString() or tostring(v) end
                            selfd._manual_calls = (selfd._manual_calls or 0) + 1
                            selfd._is_red = is_red
                            selfd._title = txt(title)
                            selfd._heading = txt(heading)
                            selfd._main = txt(main)
                            return true
                        end
                        d["Request In"] = function(selfd) selfd._req_in = (selfd._req_in or 0) + 1 end
                        created_hc_dlgs[#created_hc_dlgs + 1] = d
                        return d
                    end
                    return t11_old_create(lib, owner, cls, p)
                end

                local p_hc = mk_widget("WB_MainGame_HandCheck_C", true)
                p_hc.CardClass = fan_cls
                p_hc.FocusedCardScale = 1.12
                p_hc.CardAreaZOrder = 5
                p_hc.DialogueZOrder = 10
                p_hc.HelpNavZOrder = 15
                local p_root = mk_widget("RootCanvasPanel", true)
                p_root.GetClass = function() return { GetFName = function() return ftext("CanvasPanel") end } end
                p_root.AddChildToCanvas = function(selfc, child)
                    child._parent = selfc
                    selfc.children[#selfc.children + 1] = child
                    local sl = mk_canvas_slot({ X = 0, Y = 0 }, { X = 100, Y = 30 }, nil, { X = 0, Y = 0 }, false, 0)
                    child.Slot = sl
                    return sl
                end
                p_root.AddChild = p_root.AddChildToCanvas
                local p_sw = mk_widget("WidgetSwitcher", true)
                p_sw.GetClass = function() return { GetFName = function() return ftext("WidgetSwitcher") end } end
                local p_hb = mk_widget("HorizontalBox", true)
                p_hb.GetClass = function() return { GetFName = function() return ftext("HorizontalBox") end } end
                p_sw:AddChild(p_hb)
                p_sw.GetActiveWidget = function() return p_hb end
                p_root:AddChildToCanvas(p_sw)
                p_hc.CardArea = p_sw

                local native_dlg = mk_widget("WB_CommonDialogue_Native", true)
                native_dlg.RenderOpacity = 0.92
                local native_dlg_slot = p_root:AddChildToCanvas(native_dlg)
                native_dlg_slot:SetAnchors({ Minimum = { X = 0.5, Y = 1.0 }, Maximum = { X = 0.5, Y = 1.0 } })
                native_dlg_slot:SetAlignment({ X = 0.5, Y = 1.0 })
                native_dlg_slot:SetPosition({ X = 0, Y = -10 })
                native_dlg_slot:SetSize({ X = 984, Y = 234 })
                native_dlg_slot:SetZOrder(10)
                native_dlg._manual_calls = 0
                native_dlg["Change Manual"] = function(selfd) selfd._manual_calls = selfd._manual_calls + 1 end
                p_hc.Dialogue = native_dlg
                p_hc.BackButton = mk_widget("BackButton", true)
                p_hc.BackButton.NavButton = mk_widget("BackNavButton", true)
                p_hc.BackButton._nav = {}
                p_hc.BackButton.NavButton._nav = {}
                p_hc.BackButton.SetNavigationRuleExplicit = function(s, dir, target) s._nav[dir] = target end
                p_hc.BackButton.NavButton.SetNavigationRuleExplicit = function(s, dir, target) s._nav[dir] = target end
                p_hc.Cards = {}
                for i, item in ipairs(six_items) do
                    local c = mk_fan_card(item)
                    c.GetClass = function() return fan_cls end
                    p_hb:AddChildToHorizontalBox(c)
                    p_hc.Cards[#p_hc.Cards + 1] = c
                end
                local root_children_before = #p_root.children

                status_sub.Screen = p_hc
                hc_widget = p_hc
                hc_open = true
                local v_t11 = set_view(held_card(true, nil))
                v_t11.hypnosis_tax = 15
                tick(0.15)
                local p_c7 = p_hb.children[7]
                p_c7.NavButton._focused = true
                tick(0.1)

                A(#created_hc_dlgs == 1, "HandCheck preview with CanvasPanel Dialogue parent must create separate WB_CommonDialogue_C")
                local mod_dlg = created_hc_dlgs[1]
                A(mod_dlg._parent == p_root and mod_dlg.Slot ~= nil and (mod_dlg.Slot._z or 0) > 15,
                    "HandCheck preview WB_CommonDialogue_C must mount on hc root CanvasPanel with ZOrder > max(DialogueZOrder,CardAreaZOrder,HelpNavZOrder)")
                A(mod_dlg.Slot._pos.X == 0 and mod_dlg.Slot._pos.Y == -10 and mod_dlg.Slot._size.X == 984 and mod_dlg.Slot._size.Y == 234,
                    "HandCheck preview WB_CommonDialogue_C must mirror hc.Dialogue slot position & size")
                A(mod_dlg.vis == 3 and (mod_dlg._manual_calls or 0) >= 1 and (mod_dlg._req_in or 0) >= 1
                    and mod_dlg._heading:find("催眠", 1, true) ~= nil and mod_dlg._main ~= "",
                    "HandCheck preview WB_CommonDialogue_C must call Change Manual + Request In with name & effect")
                A(native_dlg.opacity == 0 and native_dlg._manual_calls == 0,
                    "native hc.Dialogue must be faded out while hypnosis is focused, and NEVER mutated")
                A(ui._dl.e.tip.vis == 1 and (ui._dl.e.hand_tip == nil or ui._dl.e.hand_tip.vis == 1),
                    "low-ZOrder (996) directive layer tips must stay hidden during HandCheck focus")
                -- Verify cost/read-only footer TextBlock is also mounted on p_root above mod_dlg
                local found_cost = false
                for _, ch in ipairs(p_root.children) do
                    if ch ~= p_sw and ch ~= native_dlg and ch ~= mod_dlg and ch.vis == 3
                        and tostring(ch.text or ""):find("仅供查看", 1, true) and tostring(ch.text or ""):find("15", 1, true) then
                        A((ch.Slot and ch.Slot._z or 0) > (mod_dlg.Slot._z or 0),
                            "HandCheck preview cost footer must sit above mod WB_CommonDialogue_C")
                        found_cost = true
                    end
                end
                A(found_cost, "HandCheck preview must render cost/tax + 仅供查看 footer on hc root CanvasPanel")

                -- Moving focus back to a native card restores native hc.Dialogue opacity and hides mod preview!
                p_c7.NavButton._focused = false
                p_hc.Cards[6].NavButton._focused = true
                tick(0.1)
                A(native_dlg.opacity == 0.92 and mod_dlg.vis == 1,
                    "moving focus back to native card must immediately restore native hc.Dialogue opacity and hide mod preview")

                -- Closing HandCheck removes all mod preview widgets from hc root CanvasPanel (zero residue!)
                p_hc.Cards[6].NavButton._focused = false
                status_sub:CloseStatusCheck()
                tick(0.1)
                A(#p_root.children == root_children_before and native_dlg.opacity == 0.92,
                    "closing HandCheck must remove all mod preview widgets from hc root CanvasPanel (got "
                    .. tostring(#p_root.children) .. " vs " .. tostring(root_children_before) .. ")")

                _G.StaticFindObject = old_static_find
                wbl.Create = fan_old_create
            end

            _G.FindFirstOf, _G.FindAllOf, wbl.Create = old_find_first, old_find_all, old_create
        end

        -- ==================================================================
        -- U. Batch D: Pure Battle UI save protection (Story mode guard + failed launch cleanup)
        -- ==================================================================
        do
            local pb_mod = require("pure_battle_ui")
            local apply_calls = 0
            local disk_guard_finished = 0
            local pb_exec = {
                apply_pure_battle_config_now = function() apply_calls = apply_calls + 1; return true end,
                begin_pure_battle_disk_guard = function() return true end,
                finish_pure_battle_disk_guard = function(_, reason) disk_guard_finished = disk_guard_finished + 1; return true end,
            }
            local pb_ui = pb_mod.new(config, ipc_client, pb_exec)
            -- In Story mode (pure_battle_mode == false), clicking "apply" MUST NOT trigger pure-battle rematch!
            ipc_client:set_ui_settings({ pure_battle_mode = false })
            pb_ui:on_button_clicked("apply")
            A(apply_calls == 0, "pure_battle_ui 'apply' in Story mode must NEVER invoke apply_pure_battle_config_now")
            -- In Pure Battle mode (pure_battle_mode == true), clicking "apply" DOES trigger rematch
            ipc_client:set_ui_settings({ pure_battle_mode = true })
            pb_ui:on_button_clicked("apply")
            A(apply_calls == 1, "pure_battle_ui 'apply' in Pure Battle mode invokes apply_pure_battle_config_now once")
            ipc_client:set_ui_settings({ pure_battle_mode = false })

            -- Failed launch from Title must always finish disk guard and reset pure_battle_mode=false
            local old_exec = ui.executor
            ui.executor = pb_exec
            local old_twb = ui.title_wb
            ui.title_wb = nil
            local launched = ui:launch_pure_battle_from_title()
            A(launched == false and disk_guard_finished == 1 and not ipc_client:is_pure_battle_mode(),
                "failed pure battle launch must finish disk guard and restore pure_battle_mode=false")
            ui.executor = old_exec
            ui.title_wb = old_twb
        end
    end)

    _G.FindFirstOf = saved.FindFirstOf
    _G.FindAllOf = saved.FindAllOf
    _G.StaticFindObject = saved.StaticFindObject
    _G.StaticConstructObject = saved.StaticConstructObject
    _G.FText = saved.FText
    _G.FName = saved.FName
    _G.RegisterKeyBind = saved.RegisterKeyBind
    _G.Key = saved.Key
    _G.ExecuteInGameThread = saved.ExecuteInGameThread
    os.clock = saved.clock
    if not ok_all then
        return tostring(err_all)
    end
    return "ok"
end
"""


def run_directives_ui_suite(lua) -> list[str]:
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="tipsy_lua_dirui_") as tmp:
        lua.globals().TIPSY_TEST_IPC_DIR_UI = str(Path(tmp)).replace("\\", "/")
        run = lua.eval(LUA_SUITE)
        result = run()
    if result != "ok":
        return [f"Directives UI suite failed: {result}"]
    print("[PASS] Directives UI suite (native hand order, focus, press, availability + H hotkey, roll callback fires once, "
          "four choices + force_glass point flow, 用催眠卡发送 vs plain send, "
          "v8.1 clips + native kiss handoff, goddess-first waiting and stamp, deal compose/counter Enter-Esc + toasts "
          "without 催眠, native & exploration UI hidden, result-only hard-floor correction, texture->text fallback, glass projection "
          "pixels->canvas units with anchor fallback, chat Esc/Enter intact, atomic UI build recovery, B-key hover/unhover/click/close "
          "& owner-scoped input locks, scene-switch widget invalidation, media safety/pause/buffering/recovery, independent HandCheck "
          "[no-hypnosis, mixed, full, unavailable, hypnosis-only, help-return, 10x rapid reopen, cross-table, read-only H/click guard], "
          "pure_battle_ui Story save guard) verified.")
    return []


def main() -> int:
    all_errors: list[str] = []
    static_errors = check_static()
    if not static_errors:
        print("[PASS] Directives UI static checks (all ui_immersion directive methods defined; deal copy "
              "never mentions 催眠; hotkeys.lua wires H/B/Enter/Esc).")
    all_errors.extend(static_errors)

    try:
        from lupa.lua54 import LuaRuntime
    except ImportError:
        try:
            from lupa import LuaRuntime  # type: ignore[no-redef]
        except ImportError:
            print("[WARN] 'lupa' not installed; only static checks ran.")
            print("       Run with: uv run --locked --extra dev python ue4ss_mod/TipsyGoddessMCP/verify_directives_ui.py")
            return 1 if all_errors else 0

    lua = LuaRuntime(unpack_returned_tuples=True)
    scripts_posix = str(SCRIPTS_DIR).replace("\\", "/")
    lua.execute(f'package.path = "{scripts_posix}/?.lua;" .. package.path')
    lua.execute("_G.TIPSY_MCP_NO_AUTOSTART = true")
    all_errors.extend(run_directives_ui_suite(lua))

    if all_errors:
        print("\n[FAIL] Directives UI validation found issues:")
        for e in all_errors:
            print(f"  - {e}")
        return 1
    print("\n[OK] All directive-UI (P4) checks PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
