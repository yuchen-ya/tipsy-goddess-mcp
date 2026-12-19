"""Offline Lua 5.4 suite for the v2.0 directive system's game-side integration (P3):
action_executor.lua hooks / command routing / human entry points + state_reader.lua snapshot additions.

Covers (task P3 完成标准): the 6 IPC commands with their contract error codes · goddess_first end to end ·
force_glass 30% cap (kill not blocked) · kiss_sync write-back · no_drink_taunt side effects (drink reverted,
rule gauge filled, free rule choice, rage reroll, +200 reward) · dare kept / forced / card-cancel / deal-triggered ·
deals (counter, reject, atomic cancel, per-deal limit, lock cancel) · 加浓 floor without re-multiplication ·
查验 extra-reveal gating · 改签 duplicate refund 60% · BOARD_STATE_UNSETTLED consumes nothing · snapshot
carries `directives` + `goddess.rule_gauge` + the new legal_actions tokens · the registered UE hook
closures driven the way the engine calls them (section S).

Run standalone (same fake-UE style as verify_offline.py's suites):

    uv run --locked --extra dev python ue4ss_mod/TipsyGoddessMCP/verify_directives_integration.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

MOD_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = MOD_DIR / "Scripts"
REPO_ROOT = MOD_DIR.parent.parent

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


"""Fake UE world (3 glasses, two drinkers, subsystems, asset registry) + the real Lua bridge
(state_reader / ipc / action_executor) on a fake UI. Shared by the P3 scenario below and by the
real-Lua <-> real-Python wire suite (verify_directives_wire.py).
-> world table with everything both suites drive.
"""
LUA_FAKE_WORLD = r"""
function(ipc_dir_posix)
    local config = require("config")
    local json = require("json")
    local ipc_mod = require("ipc")
    local state_reader = require("state_reader")
    local action_executor = require("action_executor")

    -- ------------------------------------------------------------------ fake world
    local W = {
        coins = 100, coin_log = {}, grant_log = {}, sets = {}, adds = {}, closed = {}, select_log = {},
        difficulty = 0, rng = 0.0, battle_start = 0, active_rules = {}, trick_tax = 0,
    }
    local real_random = math.random
    math.random = function(a, b)
        if a == nil then
            return W.rng -- every directive roll reads this value
        end
        if b == nil then
            return real_random(a)
        end
        return real_random(a, b)
    end

    local function valid() return true end
    local function ftext(s) return { ToString = function() return s end } end
    local function asset(id, extra)
        local a = { IsValid = valid, GetFName = function() return ftext(id) end, id = id, ItemName = ftext(id) }
        for k, v in pairs(extra or {}) do a[k] = v end
        return a
    end

    local p_status = {
        IsValid = valid, AlcoholCurrent = 20, AlcoholMax = 100, AlcoholState = 0, bBusted = false,
        DrinkResultEffects = {},
        SetCurrentAlcohol = function(s, v, show)
            s.AlcoholCurrent = v
            s.AlcoholState = (v * 100 >= s.AlcoholMax * 70) and 2 or ((v * 100 >= s.AlcoholMax * 35) and 1 or 0)
            W.sets[#W.sets + 1] = { to = v, show = show == true }
        end,
        AddCurrentAlcohol = function(s, v)
            s.AlcoholCurrent = s.AlcoholCurrent + v
            W.adds[#W.adds + 1] = v
        end,
    }
    local g_status = {
        IsValid = valid, AlcoholCurrent = 60, AlcoholMax = 108, AlcoholState = 1, bBusted = false,
        DrinkResultEffects = {},
        SetCurrentAlcohol = function(s, v, show)
            s.AlcoholCurrent = v
            s.AlcoholState = (v * 100 >= s.AlcoholMax * 70) and 2 or ((v * 100 >= s.AlcoholMax * 35) and 1 or 0)
            W.sets[#W.sets + 1] = { to = v, show = show == true }
        end,
        AddCurrentAlcohol = function(s, v)
            s.AlcoholCurrent = s.AlcoholCurrent + v
            W.adds[#W.adds + 1] = v
        end,
    }
    local player = { IsValid = valid, DrinkerStatus = p_status }
    local bartender = { IsValid = valid, DrinkerStatus = g_status }

    local function preview_alcohol(s, _, glass_effects)
        local gain = glass_effects.gain
        for _, effect in ipairs(s.DrinkResultEffects) do
            if effect.DeltaAlcohol ~= nil then
                effect.DeltaAlcohol = math.max(0, gain)
                gain = 0
            else
                gain = gain + effect.Value
            end
        end
        return gain
    end
    p_status.PreviewAlcoholDelta = preview_alcohol
    g_status.PreviewAlcoholDelta = preview_alcohol
    local function native_drink(s, drinks, effects)
        local gain = preview_alcohol(s, drinks, effects)
        local retained = {}
        for _, effect in ipairs(s.DrinkResultEffects) do
            if effect.DeltaAlcohol ~= nil then
                g_status.AlcoholCurrent = g_status.AlcoholCurrent + effect.DeltaAlcohol
                g_status.bBusted = g_status.AlcoholCurrent >= g_status.AlcoholMax
            end
            if not effect.bDoOnce then
                retained[#retained + 1] = effect
            end
        end
        s.DrinkResultEffects = retained
        s.AlcoholCurrent = math.max(0, s.AlcoholCurrent + gain)
        s.bBusted = s.AlcoholCurrent >= s.AlcoholMax
    end

    local POS = { "left", "center", "right" }
    local function drink(id, abv)
        return { IsValid = valid, GetFName = function() return ftext(id) end, DrinkID = 0, Alcohol = abv,
                 DrinkName = ftext(id) }
    end
    local function glass(i, d)
        local g = {
            IsValid = valid, addr = 1000 + i, disp = i, DrinkData = d, bIsOpenedToPlayer = false,
            GetAddress = function(s) return s.addr end,
            IsSelectedByDrinker = function(s) return s.SelectedBy ~= nil end,
            IsHidden = function() return false end,
            Select = function(s, who)
                s.SelectedBy = who
                W.select_log[#W.select_log + 1] = (who == player and "player" or "goddess") .. ":" .. POS[i + 1]
            end,
            Deselect = function(s) s.SelectedBy = nil end,
            OpenToPlayer = function(s) s.bIsOpenedToPlayer = true end,
            CloseFromPlayer = function(s)
                s.bIsOpenedToPlayer = false
                W.closed[#W.closed + 1] = POS[i + 1]
            end,
        }
        return g
    end
    local g1, g2, g3 = glass(0, drink("DA_Drink_0010", 1)), glass(1, drink("DA_Drink_0050", 5)),
        glass(2, drink("DA_Drink_0090", 9))
    local handler = {
        IsValid = valid, GlassesOnBoard = { g1, g2, g3 },
        GetGlassLeft = function() return g1 end,
        GetGlassCenter = function() return g2 end,
        GetGlassRight = function() return g3 end,
        GetDisplayIndex = function(_, g) return g.disp end,
    }
    local main_game = {
        IsValid = valid, Player = player, Bartender = bartender, GlassPlacementHandler = handler,
        IsInGamePhase = function() return true end,
        GetCurrentRoundNumber = function() return 1 end, CurrentTurn = 3,
        GetCurrentFamSkills = function() return W.active_rules end,
        GetTrickUseCoinCost = function() return W.trick_tax end,
        FamRuleGauge = 1, rule_gauge_max = 3,
        GetFamRuleGaugeMax = function(s) return s.rule_gauge_max end,
        AddFamRuleGauge = function(s, amount) s.FamRuleGauge = s.FamRuleGauge + amount end,
        IsFamRuleGaugeFull = function(s) return s.FamRuleGauge >= s.rule_gauge_max end,
        LastSuggestedFamSkill = nil,
    }
    local progress = {
        IsValid = valid,
        GetCoin = function() return W.coins end,
        AddCoin = function(_, delta)
            W.coins = W.coins + delta
            W.coin_log[#W.coin_log + 1] = delta
        end,
        AddCurrentSkillItemAllowOverLimit = function(_, a) W.grant_log[#W.grant_log + 1] = a.id end,
        GetDifficulty = function() return W.difficulty end,
        GetCurrentSkillItems = function() return W.hand or {} end,
        GetLP = function() return 3 end, GetMaxLP = function() return 3 end,
    }
    local assets = {}
    local function reg(a)
        local path = "/Game/Bacchus/Gameplay/MainGame/SkillItem/" .. a.id .. "." .. a.id
        assets[path] = a
        return a
    end
    local buzz = reg(asset("DA_SkillItemV2_0201"))
    local check_card = reg(asset("DA_SkillItemV2_0001"))
    local pukey_card = reg(asset("DA_SkillItemV2_0009"))
    local function fam_rule(id_num)
        local a = asset(string.format("DA_FamSkillItem_%04d", id_num), { SkillItemID = id_num })
        assets["/Game/Bacchus/Gameplay/MainGame/SkillItem/FamSkill/" .. a.id .. "." .. a.id] = a
        return a
    end
    local attack_rule = fam_rule(8)
    local other_rule = fam_rule(3)

    _G.FindFirstOf = function(cls)
        if cls == "BCS_MainGameSubsystem" then return main_game end
        if cls == "BCS_PlayerProgressSubsystem" then return progress end
        return nil
    end
    _G.FindAllOf = function() return {} end
    _G.StaticFindObject = function(path) return assets[path] end
    _G.LoadAsset = _G.StaticFindObject
    assets["/Script/Bacchus.BCS_DrinkResultEffect_AddAlcohol"] = { IsValid = valid }
    _G.StaticConstructObject = function() return { IsValid = valid } end

    -- ------------------------------------------------------------------ bridge under test
    assets[config.assets.lifecycle_abilities.selected_glass_both] = { IsValid = valid }
    config.ipc.dir = ipc_dir_posix
    local reader = state_reader.new(config)
    local executor_ref = nil
    -- same wiring as Scripts/main.lua: lease transitions reach the executor through the IPC callback
    local ipc = ipc_mod.new(config, {
        on_seat_lease_changed = function(seat, is_active, reason)
            if executor_ref then
                executor_ref:on_seat_lease_changed(seat, is_active, reason)
            end
        end,
    })
    local UI = { events = {}, rolls = {}, panels = 0, dialogue = {} }
    local ui = {
        refresh_status_pill = function() end,
        show_dialogue = function(_, seat, text)
            UI.dialogue[#UI.dialogue + 1] = seat .. ":" .. tostring(text)
            return true, "ok"
        end,
        play_voice = function() end,
        on_directive_event = function(_, ev)
            UI.events[#UI.events + 1] = ev.type
        end,
        play_kiss_presentation = function(_, done)
            if not UI.simulate_presentation then return false end
            UI.presentation, UI.kiss_done = "kiss", done
            return true
        end,
        play_hypnosis_roll = function(_, success, chance, on_done)
            UI.rolls[#UI.rolls + 1] = { success = success, chance = chance }
            UI.roll_done = on_done
            if UI.simulate_presentation then UI.presentation = "roll" end
        end,
        is_directive_movie_active = function() return UI.presentation ~= nil end,
        open_hypnosis_effect_panel = function() UI.panels = UI.panels + 1 end,
    }
    local ex = action_executor.new(config, ipc, reader, ui)
    executor_ref = ex
    return {
        W = W, player = player, bartender = bartender, g1 = g1, g2 = g2, g3 = g3, handler = handler,
        main_game = main_game, progress = progress, p_status = p_status, g_status = g_status,
        ipc = ipc, reader = reader, ui = ui, UI = UI, ex = ex,
        valid = valid, ftext = ftext, asset = asset, reg = reg, fam_rule = fam_rule, drink = drink,
        glass = glass, check_card = check_card, pukey_card = pukey_card, attack_rule = attack_rule, other_rule = other_rule,
        native_drink = native_drink,
    }
end
"""

"""P3 scenario proper (helpers + sections A-R), run on top of LUA_FAKE_WORLD. -> R (errors, logs)
"""
LUA_INTEGRATION_BODY = r"""
function(w)
    local config = require("config")
    local json = require("json")
    local state_reader = require("state_reader")
    local same_uobj = state_reader.same_uobj
    local W, player, bartender, g1, g2, g3, handler, main_game, progress, p_status, g_status =
        w.W, w.player, w.bartender, w.g1, w.g2, w.g3, w.handler, w.main_game, w.progress, w.p_status, w.g_status
    local ipc, reader, UI, ui, ex = w.ipc, w.reader, w.UI, w.ui, w.ex
    local d = ex.directives
    local valid, ftext, asset, reg, fam_rule, drink, glass =
        w.valid, w.ftext, w.asset, w.reg, w.fam_rule, w.drink, w.glass
    local check_card, attack_rule, other_rule = w.check_card, w.attack_rule, w.other_rule

    local R = { errors = {} }
    local function check(cond, label)
        if not cond then
            R.errors[#R.errors + 1] = label
        end
        return cond
    end

    -- scenario setup: the settings page opts the Player AI in and turns Hell Mode on
    ipc:poll_control()
    ipc:toggle_seat_pause("player")
    ipc:set_ui_settings({ goddess_can_peek = true })
    ex.was_in_match = true
    ex:on_seat_lease_changed("goddess", true, "test")

    local seq = 0
    local function cmd(seat, action, params, decision_id)
        seq = seq + 1
        local before = #ipc.pending_acks
        ex:handle_command(seat, { cmd_id = "c" .. seq, seq = seq, action = action, params = params or {},
                                 decision_id = decision_id })
        local ack = ipc.pending_acks[#ipc.pending_acks]
        if #ipc.pending_acks == before then
            return false, "<no-ack>", nil, nil
        end
        return ack.status == "ok", ack.error_code, ack.message, ack.data
    end
    local function has_event(etype)
        for _, ev in ipairs(ipc.pending_events) do
            if ev.type == etype then return true, ev end
        end
        return false
    end
    local function last_event(etype)
        local found
        for _, ev in ipairs(ipc.pending_events) do
            if ev.type == etype then found = ev end
        end
        return found
    end
    local function tool(list, name)
        for _, entry in ipairs(list) do
            if entry.tool == name then return entry end
        end
        return nil
    end
    local function uses_left()
        return d:snapshot_for_state({}).dare.uses_remaining
    end
    local function snapshot(phase)
        ex:set_phase(phase or ex.phase, { force_new_decision = true })
        local snap = reader:read_snapshot(ex:get_runtime_context(), false)
        return snap, json.encode(snap)
    end
    local function fresh_table(phase)
        ex.goddess_optional_window = nil
        ex.goddess_peeked_this_turn = { shuffle = false, select = false }
        ex.active_abilities.select_trick_card = phase == "player_turn" and {
            IsValid = valid, bIsActive = true,
            ["On Battle Start"] = function(self)
                W.battle_start = W.battle_start + 1
                W.settlement = self.NextStateAbilityClass
            end,
        } or nil
        ex.active_abilities.select_glass_player = nil
        ex.active_abilities.select_glass_bartender = nil
        ex.active_trick_target_ability = nil
        require("player_glass").reset(ex)
        g1.SelectedBy, g2.SelectedBy, g3.SelectedBy = nil, nil, nil
        main_game.FamRuleGauge = 1
        ex:on_new_deal()
        p_status.AlcoholCurrent, g_status.AlcoholCurrent, g_status.AlcoholState = 20, 60, 1
        p_status.bBusted, g_status.bBusted = false, false
        d:on_goddess_stage_changed("B")
        if phase then
            ex:set_phase(phase, { force_new_decision = true })
        end
    end
    local function open_shuffle_window()
        ex.goddess_optional_window = { window = "shuffle", window_id = "w9", open = true, can_peek = true }
        ex.goddess_peeked_this_turn = { shuffle = true, select = false }
        ex:set_phase("round_settlement")
    end
    local cast_n = 0
    local function cast_ok(opts)
        fresh_table("player_turn")
        cast_n = cast_n + 1
        local granted, why = d:grant_hypnosis("debug")
        check(granted == true, "grant_hypnosis failed (cast #" .. cast_n .. "): " .. tostring(why))
        W.rng = 0.0
        return cmd("player", "play_hypnosis", {}, ex.decision_id)
    end
    local function drinks_param(...)
        local list = { ... }
        return { get = function() return list end }
    end
    local function settle_drink(status, gain, drink_data, hook)
        local object = { get = function() return status end }
        local drinks = drinks_param(drink_data)
        local effects = { get = function() return { gain = gain } end }
        if hook then
            hook.pre(object, drinks, effects)
        else
            ex:on_drinker_drink_pre(status, drinks, effects)
        end
        w.native_drink(status, drinks:get(), effects:get())
        if hook then
            hook.post(object)
        else
            ex:on_drinker_drink_post(status)
        end
    end

    -- ================================================================== A. routing & error codes
    fresh_table("player_turn")
    check(d.deal_index >= 1 and ex.deal_index == d.deal_index, "on_new_deal must advance both deal counters")
    local ok, code = cmd("goddess", "play_hypnosis", {})
    check(ok == false and code == "INVALID_ACTION", "play_hypnosis is player-only, got " .. tostring(code))
    ok, code = cmd("player", "push_glass", { glass_index = 0 }, "w9")
    check(ok == false and code == "INVALID_ACTION", "push_glass is goddess-only, got " .. tostring(code))
    ok, code = cmd("goddess", "offer_deal", { deal_kind = "dialogue", price = 20, text = "x" })
    check(ok == false and code == "INVALID_ACTION", "offer_deal is player-only, got " .. tostring(code))
    ok, code = cmd("player", "play_hypnosis", {}, "stale_decision")
    check(ok == false and code == "STALE_DECISION", "stale decision_id must be rejected, got " .. tostring(code))
    ok, code = cmd("player", "play_hypnosis", {}, ex.decision_id)
    check(ok == false and code == "HYPNOSIS_NOT_PLAYABLE", "no card must be HYPNOSIS_NOT_PLAYABLE, got " .. tostring(code))
    W.hand = { w.pukey_card }
    check(d:grant_hypnosis("debug") == true, "a held hypnosis card is appended to the native hand")
    local hand_snap = snapshot("player_turn")
    local native_play = tool(hand_snap.legal_actions.player, "play_trick_card")
    check(hand_snap.player.hand[2].index == 1 and hand_snap.player.hand[2].id == "MOD_HYPNOSIS"
        and native_play ~= nil and #native_play.valid_card_indices == 1 and native_play.valid_card_indices[1] == 0
        and tool(hand_snap.legal_actions.player, "play_hypnosis") ~= nil,
        "the merged hand exposes hypnosis through play_hypnosis only")
    ok, code = cmd("player", "play_trick_card", { card_index = 1 }, ex.decision_id)
    check(ok == false and code == "INVALID_ACTION", "the appended index cannot play a native trick")

    ex.active_abilities.select_glass_player = { IsValid = valid, bIsActive = true }
    hand_snap = snapshot("player_turn")
    local cast_during_cup_select = ex:human_play_hypnosis()
    check(tool(hand_snap.legal_actions.player, "play_hypnosis") == nil
        and cast_during_cup_select.ok == false and #d.mod_hand == 1,
        "the actual glass selector blocks hypnosis and preserves the held card")
    ex.active_abilities.select_glass_player = nil
    W.hand = {}
    d.mod_hand = {}
    ok, code = cmd("player", "choose_hypnosis_effect", { effect = "kiss_sync" }, ex.decision_id)
    check(ok == false and code == "HYPNOSIS_NO_PENDING_CHOICE", "no pending choice, got " .. tostring(code))
    ok, code = cmd("player", "respond_deal_counter", { deal_id = "deal_999", accept = true })
    check(ok == false and code == "DEAL_NOT_FOUND", "unknown deal, got " .. tostring(code))
    ok, code = cmd("goddess", "respond_deal", { deal_id = "deal_999", decision = "accept" })
    check(ok == false and code == "DEAL_NOT_FOUND", "goddess unknown deal, got " .. tostring(code))
    ok, code = cmd("player", "offer_deal", { deal_kind = "glass", price = 20 })
    check(ok == false and code == "DEAL_NOT_ALLOWED", "only dialogue/dare are sold, got " .. tostring(code))
    ok, code = cmd("player", "offer_deal", { deal_kind = "dialogue", price = 5, text = "x" })
    check(ok == false and code == "INVALID_PRICE", "price below minimum, got " .. tostring(code))
    ex:set_phase("round_settlement")
    ok, code = cmd("player", "offer_deal", { deal_kind = "dialogue", price = 20, text = "x" })
    check(ok == false and code == "WRONG_PHASE", "deals need player_turn, got " .. tostring(code))

    -- ================================================================== B. hypnosis success -> kiss_sync (write-back)
    UI.simulate_presentation = true
    ok, code, msg, data = cast_ok()
    check(ok == true, "play_hypnosis must succeed: " .. tostring(code))
    check(type(data) == "table" and type(data.cast) == "table" and data.cast.success == true
        and data.cast.pending_effect_choice == true, "play_hypnosis ACK must carry data.cast")
    check(data ~= nil and data.cast ~= nil and data.cast.chance == 0.65,
        "stage B base chance is 65%, got " .. tostring(data and data.cast and data.cast.chance))
    check(#d.mod_hand == 0, "the card is consumed on cast")
    check(d.pending_effect_choice == true, "success opens the four-choice")
    check(#UI.rolls == 1 and UI.rolls[1].success == true, "ui:play_hypnosis_roll(success) must be asked once")
    local roll_id = ex.decision_id
    local snap = reader:read_snapshot(ex:get_runtime_context(), false)
    check(snap.game.phase == "round_settlement" and snap.game.active_seat == json.null
        and snap.game.decision_id == json.null and #snap.legal_actions.player == 0,
        "success roll presents a settlement instead of advertising the pending choice")
    ok, code = cmd("player", "choose_hypnosis_effect", { effect = "kiss_sync" }, roll_id)
    check(ok == false and code == "STALE_DECISION" and d.pending_effect_choice,
        "a queued choice cannot resolve the roll during its animation")
    ex:execute_fallback_turn("player", roll_id, "turn_timeout")
    check(d.pending_effect_choice, "Player timeout cannot settle the choice during its animation")
    UI.roll_done()
    check(UI.panels == 1, "the UI has been asked to open the four-choice")
    check(ex:get_runtime_context().decision_id == nil, "the result hold still gates the decision after the spin")
    UI.presentation = nil
    ex:tick_deferred()
    check(ex.decision_id ~= roll_id, "finishing the roll publishes a fresh decision")
    snap = reader:read_snapshot(ex:get_runtime_context(), false)
    local la = snap.legal_actions
    check(#la.player == 1 and la.player[1].tool == "choose_hypnosis_effect",
        "a pending choice leaves choose_hypnosis_effect as the only player action")
    local choose_entry = tool(la.player, "choose_hypnosis_effect")
    check(choose_entry ~= nil and #choose_entry.valid_effects == 4, "only the four table effects are offered")
    ok, code = cmd("player", "choose_hypnosis_effect", { effect = "kiss_sync" }, ex.decision_id)
    check(ok == true, "choose kiss_sync: " .. tostring(code))
    check(p_status.AlcoholCurrent == 20, "no gauge change behind the kiss movie")
    check(has_event("kiss_sync_applied") and has_event("hypnosis_effect_chosen"), "kiss_sync events must be pushed")
    local kiss_id = ex.decision_id
    check(UI.presentation == "kiss" and ex:get_runtime_context().decision_id == nil,
        "the kiss movie hides the next Player decision")
    ok, code = cmd("player", "play_trick_card", { card_index = 0 }, kiss_id)
    check(ok == false and code == "STALE_DECISION", "a native card cannot interrupt the kiss movie")
    local pulses = 0
    main_game.Board = { IsValid = valid, OnLiquidAlcoholByDrinkRight = function(_, value, delta)
        if value == 56 and delta == 36 then pulses = pulses + 1 end
    end }
    UI.presentation = nil
    UI.kiss_done(true)
    ex:tick_deferred()
    check(ex.phase == "round_settlement" and ex.active_seat == nil and W.settlement ~= nil,
        "kiss skips the glass selection and enters native settlement")
    ex:on_drinker_drink_post(p_status)
    ex:on_drinker_drink_post(g_status)
    check(p_status.AlcoholCurrent == 56 and g_status.AlcoholCurrent == 60 and W.sets[#W.sets].show, "native score setter")
    check(pulses == 1, "single drink board impulse with the actual gain")
    ex.kiss_settlement = nil
    ex:set_phase("player_turn", { force_new_decision = true })
    W.hand = { w.pukey_card }
    check(ex:get_directives_view().pukey_kiss_in_hand == true, "show warning during player turn with 0009 in hand")
    W.hand = {}
    check(ex:get_directives_view().pukey_kiss_in_hand == false, "hide warning once 0009 is out of hand")
    ok, code = cmd("player", "play_hypnosis", {}, ex.decision_id)
    check(ok == false and code == "HYPNOSIS_NOT_PLAYABLE", "one cast per deal: " .. tostring(code))

    -- ================================================================== C. failure -> 1x 烂醉 Lv.1, no immunity, +10%
    fresh_table("player_turn")
    d:grant_hypnosis("debug")
    W.rng = 0.99
    ok, code, msg = cmd("player", "play_hypnosis", {}, ex.decision_id)
    check(ok == true, "a failed roll is still a successful command: " .. tostring(code))
    check(#W.grant_log == 1 and W.grant_log[1] == "DA_SkillItemV2_0201", "failure grants exactly one 烂醉 Lv.1")
    check(d:current_chance() == 0.65, "the B success cost 10% and the failure gives them back (65 -> 55 -> 65), got "
        .. tostring(d:current_chance()))
    check(last_event("hypnosis_cast").data.next_chance == 0.65, "hypnosis_cast carries next_chance")
    check(d.immune_turns == nil and #d.mod_hand == 0, "no immunity, card gone")
    check(has_event("hypnosis_cast") and last_event("hypnosis_cast").data.success == false, "hypnosis_cast event")
    local failed_roll_id = ex.decision_id
    ok, code = cmd("player", "select_glass", { glass_index = 0 }, failed_roll_id)
    check(ok == false and code == "STALE_DECISION" and ex:get_runtime_context().decision_id == nil,
        "a failed roll also holds gameplay until its result is shown")
    UI.presentation = nil
    ex:tick_deferred()
    check(ex.decision_id ~= failed_roll_id and ex:get_runtime_context().active_seat == "player",
        "finishing a failed roll returns the Player to regular gameplay")
    UI.simulate_presentation = false

    -- ================================================================== D. force_glass 30% cap (kill not blocked)
    fresh_table("player_turn")
    d:grant_hypnosis("debug")
    W.rng = 0.0
    ok = cmd("player", "play_hypnosis", {}, ex.decision_id)
    ok, code = cmd("player", "choose_hypnosis_effect", { effect = "force_glass", target_position = "right" },
        ex.decision_id)
    check(ok == true, "choose force_glass: " .. tostring(code))
    check(d.active_effect.position == "right", "force_glass target recorded")
    local allowed, constrained = d:allowed_goddess_glasses({ "left", "center", "right" })
    check(constrained and #allowed == 1 and allowed[1] == "right", "she may only drink the forced glass")
    check(d:validate_goddess_glass("center", { "left", "center", "right" }) == false, "other glass = DIRECTIVE_VIOLATION")
    check(select(2, d:validate_goddess_glass("center", { "left", "center", "right" })).error_code == "DIRECTIVE_VIOLATION",
        "violation error code")
    check(d:native_card_allowed("DA_SkillItemV2_0002") == false, "双杯双饮 conflicts with force_glass")
    check(ex.phase == "player_select_glass" and not d:native_card_allowed("DA_SkillItemV2_0001"), "force_glass immediately ends the hand")
    ex:on_cheer_started(nil)
    settle_drink(g_status, 45, drink("DA_Drink_0090", 9))
    check(g_status.AlcoholCurrent == 60 + 32, "a +45 gain is capped at floor(108*0.30)=32, got " .. tostring(g_status.AlcoholCurrent))
    check(has_event("force_glass_capped"), "force_glass_capped event")
    -- a small gain is untouched; a lethal capped gain still kills
    settle_drink(g_status, 5, drink("DA_Drink_0050", 5))
    check(g_status.AlcoholCurrent == 60 + 32 + 5, "a gain under the cap is untouched")
    g_status.AlcoholCurrent = 75
    settle_drink(g_status, 45, drink("DA_Drink_0090", 9))
    check(g_status.AlcoholCurrent == 107 and not g_status.bBusted, "native bust observes the capped amount")
    g_status.AlcoholCurrent = 97
    settle_drink(g_status, 45, drink("DA_Drink_0090", 9))
    check(g_status.AlcoholCurrent == 129 and g_status.bBusted, "97 + 32 still busts, got "
        .. tostring(g_status.AlcoholCurrent))
    ipc:set_ui_settings({ goddess_can_peek = false })
    g_status.AlcoholCurrent = 60
    settle_drink(g_status, 45, drink("DA_Drink_0090", 9))
    check(g_status.AlcoholCurrent == 105, "the same forced glass in Chaos leaves its native gain intact")
    ipc:set_ui_settings({ goddess_can_peek = true })
    -- the Player may not take her glass
    check(ex:player_may_take_glass("right") == false and ex:player_may_take_glass("left") == true,
        "the force_glass target is reserved for the Goddess")
    local param = { v = player, set = function(self, x) self.v = x end }
    ex.player_glass_locked = false
    ex:on_player_glass_select(g3, param, main_game)
    check(param.v == bartender and ex.player_glass_locked == false,
        "a Player click on the reserved glass is redirected to the Goddess")
    check(same_uobj(ex.buffered_goddess_glass, g3) and same_uobj(ex.committed_goddess_glass, g3),
        "her glass is pre-buffered for the native SelectGlassBartender run")
    snap = snapshot()
    check(tool(snap.legal_actions.player, "select_glass") == nil or
        not (function()
            for _, idx in ipairs(tool(snap.legal_actions.player, "select_glass").valid_glass_indices) do
                if idx == 2 then return true end
            end
        end)(), "legal_actions must not offer the reserved glass to the Player")

    -- ================================================================== E. 加浓分档保底 (no re-multiplication)
    fresh_table() -- no active effect: only the floor may touch these gains
    ex:on_cheer_started(nil)
    local function goddess_gain(base, raw, id)
        g_status.AlcoholCurrent = 100
        settle_drink(g_status, raw, drink(id or "DA_Drink_X", base))
        return g_status.AlcoholCurrent - 100
    end
    W.difficulty = 0
    check(goddess_gain(1, 1) == 1, "Normal mode: no floor")
    W.difficulty = 1
    check(goddess_gain(1, 1) == 2, "Hard +1 light drink -> ceil(108*1%)=2")
    check(goddess_gain(5, 5) == 5, "Hard +5 stays +5 (floor 4 is lower)")
    check(goddess_gain(5, 15) == 15, "triple +5 stays +15 (never re-multiplied)")
    check(goddess_gain(9, 45) == 45, "45 peak untouched")
    check(goddess_gain(5, -3) == -3, "a healing drink is untouched")
    check(goddess_gain(5, 0) == 0, "a nullified drink is untouched")
    check(goddess_gain(1, 1, "DA_Drink_0120") == 1, "Astaquila keeps its dynamic gain")
    ipc:set_ui_settings({ goddess_can_peek = false })
    check(goddess_gain(1, 1) == 2, "Hard floor also applies in Chaos")
    ipc:toggle_seat_pause("goddess")
    check(goddess_gain(1, 1) == 1 and ex:get_directives_view().hard_floor_hint == nil,
          "the native mode neither applies nor advertises the floor")
    ipc:toggle_seat_pause("goddess")
    ipc:set_ui_settings({ goddess_can_peek = true })
    local before = #ipc.pending_events
    check(goddess_gain(5, 15) == 15 and #ipc.pending_events == before, "no event when the floor does not raise the gain")
    check(ex:get_directives_view().hard_floor_hint == nil, "no floor preview before settlement")
    W.difficulty = 0

    -- AI proposals alternate independently of the player's acceptance or random rerolls.
    local function proposals()
        ex:set_phase("goddess_propose_rule", { force_new_decision = true })
        local state, _, handles = reader:read_snapshot(ex:get_runtime_context(), false)
        ex.latest_snapshot, ex.latest_handles = state, handles
        return state.goddess.rule_proposal_options
    end
    fresh_table()
    check(#proposals() == 2 and ex:execute_propose_rule(nil, other_rule.id), "first proposal")
    local pool = proposals()
    check(#pool == 1 and pool[1].id == attack_rule.id and pool[1].index == 0, "dense filtered pool")
    check(not ex:execute_propose_rule(nil, other_rule.id), "direct ID cannot reload a cooling rule")
    check(ex:execute_propose_rule(0, nil), "index selects the remaining rule")
    pool = proposals()
    check(#pool == 1 and pool[1].id == other_rule.id, "first rule available again after one proposal")
    g_status.AlcoholState = 2
    check(#proposals() == 2, "stage change clears cooldown before the next proposal")
    fresh_table()
    proposals()
    check(ex:execute_propose_rule(nil, other_rule.id), "prime cooldown for taunt")
    check(#proposals() == 1, "the chosen rule is on cooldown")

    -- ================================================================== F. no_drink_taunt side effects
    ok = cast_ok()
    ok, code = cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
    check(ok == true, "choose no_drink_taunt: " .. tostring(code))
    check(ex.no_drink_this_table and ex.phase == "player_select_glass", "player picks immediately and Goddess skips")
    check(main_game.FamRuleGauge == 3, "the Femme rule gauge is filled, got " .. tostring(main_game.FamRuleGauge))
    check(has_event("goddess_rage"), "goddess_rage event")
    ex:on_cheer_started(nil)
    settle_drink(g_status, 9, drink("DA_Drink_0090", 9))
    check(g_status.AlcoholCurrent == 60, "her drink's gain is zero")
    settle_drink(g_status, -3, drink("DA_Drink_0003", -3))
    check(g_status.AlcoholCurrent == 60, "a healing drink has zero effect too")
    settle_drink(p_status, 9, drink("DA_Drink_0090", 9))
    check(p_status.AlcoholCurrent == 29, "the Player's own alcohol delta is untouched")
    local coins_before = W.coins
    ex:note_cheer_player_drink(g1)
    ex:on_cheer_started(nil)
    ex:settle_cheer(ex.cheers_count)
    check(W.coins == coins_before + 200, "surviving the table pays +200 (unmultiplied)")
    check(has_event("no_drink_taunt_reward"), "no_drink_taunt_reward event")
    ex:set_phase("goddess_propose_rule", { force_new_decision = true })
    check(#proposals() == 2, "taunt clears cooldown even without a stage change")
    local ok_p, code_p = ex:execute_propose_rule(nil, "DA_FamSkillItem_0003")
    check(ok_p == true, "an angry Goddess may choose her own proposal: " .. tostring(code_p))
    -- rage: the next table loses its free drink reroll
    fresh_table()
    check(ex.rage_reroll_pending == true, "the next deal inherits the 狂暴 reroll removal")
    local pdb = { IsValid = valid, RerollCount = 0, RerollCost = 0,
                  ["Update Reroll Cost"] = function(s) s.RerollCost = 10 end }
    ex:apply_rage_reroll(pdb)
    check(pdb.RerollCount == 1 and pdb.RerollCost == 10 and ex.rage_reroll_pending == false,
        "RerollCount = 1 and the price is recomputed once")

    -- ================================================================== G. dare (normal path)
    open_shuffle_window()
    ex.goddess_peeked_this_turn.shuffle = false
    ok, code = cmd("goddess", "push_glass", { glass_index = 0 }, "w9")
    check(ok == false and code == "DARE_NOT_ALLOWED", "no peek, no push: " .. tostring(code))
    ex.goddess_peeked_this_turn.shuffle = true
    ok, code = cmd("goddess", "push_glass", { glass_index = 0 }, "wrong_window")
    check(ok == false and code == "WINDOW_CLOSED", "push is bound to the shuffle window id: " .. tostring(code))
    snap = snapshot("round_settlement")
    local push_entry = tool(snap.legal_actions.goddess, "push_glass")
    check(push_entry ~= nil and push_entry.via_deal == false and #push_entry.valid_glass_indices == 3,
        "push_glass is advertised after the peek")
    ok, code = cmd("goddess", "push_glass", { glass_index = 0 }, "w9")
    check(ok == true, "push_glass: " .. tostring(code))
    check(d.dare.status == "active" and d.dare.position == "left" and d.dare.via_deal == false,
        "the pushed glass is recorded")
    check(uses_left() == 0, "the current stage's ordinary dare is spent")
    ok, code = cmd("goddess", "push_glass", { glass_index = 1 }, "w9")
    check(ok == false and code == "DARE_NOT_ALLOWED", "one push per table: " .. tostring(code))
    check(has_event("dare_pushed") and last_event("dare_pushed").data.position == "left", "dare_pushed event")
    -- response 2: the Player takes another glass without playing a card -> she must drink her own glass
    ex:on_player_glass_select(g2, { v = player, set = function() end }, main_game)
    check(d.dare.status == "forced", "taking another glass locks her into the pushed glass")
    check(same_uobj(ex.buffered_goddess_glass, g1), "buffered_goddess_glass = the pushed glass (no Goddess wait)")
    check(last_event("dare_resolved").data.outcome == "forced", "dare_resolved forced")
    check(d:validate_goddess_glass("center", { "left", "center", "right" }) == false,
        "she can no longer pick freely after losing the dare")

    -- response 3: any card cancels the dare
    ex:on_match_ended("scenario") -- a fresh match restores the stage quota
    fresh_table()
    open_shuffle_window()
    ok = cmd("goddess", "push_glass", { glass_index = 2 }, "w9")
    check(ok == true and d.dare.status == "active", "second dare pushed")
    W.rng = 0.29
    ex:on_player_card_played(check_card)
    ex:on_player_card_played(check_card)
    check(main_game.FamRuleGauge == 2, "spoilsport adds just one step even after two cards")
    check(d.dare.status == "cancelled", "a Player card cancels the dare")
    check(last_event("dare_resolved").data.outcome == "cancelled_by_card", "dare_resolved cancelled_by_card")
    check(d:native_card_allowed("DA_SkillItemV2_0001") == true, "no leftover card restriction")

    -- response 1: taking the pushed glass keeps it
    ex:on_match_ended("scenario")
    fresh_table()
    open_shuffle_window()
    ok = cmd("goddess", "push_glass", { glass_index = 1 }, "w9")
    check(ok == true, "third dare pushed: " .. tostring(d.dare.status))
    ex:on_player_glass_select(g2, { v = player, set = function() end }, main_game)
    check(d.dare.status == "kept" and last_event("dare_resolved").data.outcome == "kept", "kept")

    -- no_peek is negotiated on the tray, before there are settled glass positions.
    ex:on_match_ended("scenario")
    fresh_table("player_choose_drinks")
    W.coins = 100
    local tray_offer = tool(snapshot().legal_actions.player, "offer_deal")
    check(tray_offer and #tray_offer.valid_deal_kinds == 1 and tray_offer.valid_deal_kinds[1] == "no_peek",
        "only no_peek is offered before shuffle")
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "no_peek", price = 20 })
    check(ok, "no_peek before shuffle: " .. tostring(code))
    local eyes_id = data.deal.deal_id
    ok = cmd("goddess", "respond_deal", { deal_id = eyes_id, decision = "counter", counter_price = 35 })
    check(ok and W.coins == 100, "counter alone is not binding")
    ok = cmd("player", "respond_deal_counter", { deal_id = eyes_id, accept = true })
    ex:close_pre_shuffle_trade()
    ex:reset_turn_peek_state()
    check(ok and W.coins == 65 and not ex:open_goddess_shuffle_window()
        and snapshot("player_turn").table.goddess_peek_blocked_reason == "no_peek_deal",
        "signed deal survives shuffle and prevents the peek window")
    fresh_table("player_choose_drinks")
    check(ex:get_directives_view().can_buy_no_peek, "no_peek lasts one table")
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "no_peek", price = 20 })
    ex:close_pre_shuffle_trade()
    check(ok and not d:pending_deal() and W.coins == 65 and not d.no_peek,
        "confirming the tray cancels unsigned no_peek for free")
    fresh_table("player_turn")
    check(not cmd("player", "offer_deal", { deal_kind = "no_peek", price = 20 }),
        "cannot buy no_peek after shuffle")
    -- ================================================================== H. deal-triggered dare (+ refund paths)
    ex:on_match_ended("scenario") -- a bought dare needs an ordinary use
    fresh_table("player_turn")
    W.coins = 100
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "dare", price = 30 })
    check(ok == true and type(data) == "table" and type(data.deal) == "table" and data.deal.deal_id,
        "offer_deal ACK carries data.deal: " .. tostring(code))
    local dare_deal_id = data.deal.deal_id
    check(d:pending_deal().state == "awaiting_goddess", "dare deal awaits the Goddess")
    check(has_event("deal_offered") and last_event("deal_offered").data.deal_id == dare_deal_id,
        "deal_offered event with deal_id")
    snap = snapshot("player_turn")
    check(tool(snap.legal_actions.goddess, "respond_deal") ~= nil
        and tool(snap.legal_actions.goddess, "respond_deal").deal_id == dare_deal_id,
        "the Goddess is offered respond_deal")
    ok, code = cmd("goddess", "respond_deal", { deal_id = dare_deal_id, decision = "accept" })
    check(ok == true, "goddess accepts: " .. tostring(code))
    check(W.coins == 70, "the price is deducted once (100 -> 70), got " .. tostring(W.coins))
    check(d.dare.status == "awaiting_push" and uses_left() == 0,
        "an accepted dare deal waits for her push and spends the use")
    check(has_event("deal_accepted") and last_event("deal_accepted").data.deal_id == dare_deal_id, "deal_accepted event")
    snap = snapshot("player_turn")
    push_entry = tool(snap.legal_actions.goddess, "push_glass")
    check(push_entry ~= nil and push_entry.via_deal == true,
        "push_glass is advertised to her during player_turn after the deal")
    ok, code = cmd("goddess", "push_glass", { glass_index = 2 }) -- no window id on the deal path
    check(ok == true and d.dare.status == "active" and d.dare.via_deal == true, "deal-triggered push: " .. tostring(code))
    -- once she has pushed, the normal dare rules apply: a Player card cancels it and the deal stays paid
    ex:on_player_card_played(check_card)
    check(d.dare.status == "cancelled" and W.coins == 70 and uses_left() == 0 and d.deals_accepted_this_match == 1,
        "a card after her push cancels the dare; the delivered deal is not refunded")
    check(last_event("dare_resolved").data.outcome == "cancelled_by_card", "dare_resolved cancelled_by_card")
    -- she never pushes -> a card (or the table moving on) voids the paid dare and refunds in full
    ex:on_match_ended("scenario")
    fresh_table("player_turn")
    W.coins = 100
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "dare", price = 25 })
    check(ok == true, "second dare offer: " .. tostring(code) .. " / " .. tostring(msg))
    ok = cmd("goddess", "respond_deal", { deal_id = data.deal.deal_id, decision = "accept" })
    check(ok == true and W.coins == 75 and d.dare.status == "awaiting_push", "paid 25, waiting for her push")
    local deal_id_25 = data.deal.deal_id
    -- Player locks a glass first -> expired, refunded, use + deal count restored
    ex:on_player_glass_select(g1, { v = player, set = function() end }, main_game)
    check(W.coins == 100 and uses_left() == 1 and d.deals_accepted_this_match == 0,
        "locking a glass before her push refunds the dare deal in full")
    check(last_event("dare_resolved").data.outcome == "expired" and last_event("dare_resolved").data.refund == 25
        and last_event("dare_resolved").data.deal_id == deal_id_25, "dare_resolved expired carries refund + deal_id")
    -- and the same when the next deal starts without her push
    W.coins = 100
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "dare", price = 25 })
    check(ok == false and code == "DEAL_NOT_ALLOWED", "no second offer on the same deal: " .. tostring(code))
    ex.player_glass_locked = false
    ex:on_match_ended("scenario")
    fresh_table("player_turn")
    W.coins = 100
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "dare", price = 25 })
    ok = cmd("goddess", "respond_deal", { deal_id = data.deal.deal_id, decision = "accept" })
    check(ok == true and W.coins == 75, "paid 25 again")
    fresh_table()
    check(W.coins == 100 and uses_left() == 1, "a new deal without her push refunds the price and restores the use")

    -- ================================================================== I. dialogue deals
    fresh_table("player_turn")
    W.coins = 100
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "dialogue", price = 20, text = "「叫我主人」" })
    check(ok == true, "dialogue offer: " .. tostring(code))
    local deal_id = data.deal.deal_id
    check(data.deal.mode == "exact", "a quoted line is exact mode")
    ok, code = cmd("player", "offer_deal", { deal_kind = "dialogue", price = 20, text = "x" })
    check(ok == false and code == "DEAL_NOT_ALLOWED", "one offer per deal: " .. tostring(code))
    ok, code = cmd("goddess", "respond_deal", { deal_id = deal_id, decision = "counter", counter_price = 10 })
    check(ok == false and code == "INVALID_PRICE", "a counter must exceed the price: " .. tostring(code))
    ok, code = cmd("goddess", "respond_deal", { deal_id = deal_id, decision = "counter", counter_price = 50 })
    check(ok == true and d:pending_deal().state == "awaiting_player", "counter lands on the Player")
    check(has_event("deal_countered") and last_event("deal_countered").data.deal_id == deal_id, "deal_countered event")
    snap = snapshot("player_turn")
    local counter_entry = tool(snap.legal_actions.player, "respond_deal_counter")
    check(counter_entry ~= nil and counter_entry.deal_id == deal_id and counter_entry.counter_price == 50,
        "respond_deal_counter is advertised")
    ok, code = cmd("player", "respond_deal_counter", { deal_id = deal_id, accept = true })
    check(ok == true and W.coins == 50, "accepting the counter deducts 50 (100 -> 50), got " .. tostring(W.coins))
    check(#d.active == 1 and d.active[1].kind == "say_line" and d.active[1].source == "deal", "the bought line is active")
    ex:on_goddess_said("今晚……叫我主人。")
    check(d.active[1].status == "fulfilled", "her line fulfills the bought exact line")
    check(select(1, has_event("deal_accepted")) and last_event("deal_accepted").summary:find("催眠", 1, true) == nil,
        "the deal-accepted summary never says 催眠")
    -- reject
    fresh_table("player_turn")
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "dialogue", price = 20, text = "温柔一点" })
    check(ok == true and data.deal.mode == "tone", "an unquoted line is tone mode")
    ok, code = cmd("goddess", "respond_deal", { deal_id = data.deal.deal_id, decision = "reject" })
    check(ok == true and d:pending_deal() == nil and W.coins == 50, "a rejection costs nothing")
    check(has_event("deal_rejected"), "deal_rejected event")
    -- atomic: cannot afford the counter -> cancelled, no coins
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "dialogue", price = 10, text = "温柔一点" })
    check(ok == false and code == "DEAL_NOT_ALLOWED", "one offer per deal even after a rejection: " .. tostring(code))
    fresh_table("player_turn")
    W.coins = 15
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "dialogue", price = 10, text = "温柔一点" })
    check(ok == true, "affordable offer")
    ok = cmd("goddess", "respond_deal", { deal_id = data.deal.deal_id, decision = "counter", counter_price = 40 })
    ok, code = cmd("player", "respond_deal_counter", { deal_id = data.deal.deal_id, accept = true })
    check(ok == false and code == "INSUFFICIENT_COINS" and W.coins == 15 and d:pending_deal() == nil,
        "an unaffordable counter cancels cleanly: " .. tostring(code))
    -- locking a glass withdraws the pending offer
    W.coins = 100
    d.deals_accepted_this_match = 0
    fresh_table("player_turn")
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "dialogue", price = 20, text = "温柔一点" })
    check(ok == true, "offer before locking")
    ex:on_player_glass_select(g1, { v = player, set = function() end }, main_game)
    check(d:pending_deal() == nil and W.coins == 100, "locking a glass cancels the pending deal at no cost")
    check(last_event("deal_cancelled").data.reason == "player_locked_glass", "deal_cancelled reason")
    -- human entry points share the same path
    fresh_table("player_turn")
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "dialogue", price = 20, text = "温柔一点" })
    ok, code = cmd("goddess", "respond_deal", { deal_id = data.deal.deal_id, decision = "counter", counter_price = 30 })
    ok, code = cmd("goddess", "respond_deal", { deal_id = data.deal.deal_id, decision = "counter", counter_price = 31 })
    check(ok == false and code == "DEAL_NOT_ALLOWED", "one counter only: " .. tostring(code))
    local human = ex:human_respond_deal_counter(true)
    check(human.ok == true and W.coins == 70, "human_respond_deal_counter accepts with the pending deal id")

    -- ================================================================== J. BOARD_STATE_UNSETTLED consumes nothing
    fresh_table("player_turn")
    d:grant_hypnosis("debug")
    W.coins = 100
    local get_center = handler.GetGlassCenter
    handler.GetGlassCenter = function() return g1 end -- g1 claims left AND center; g2 falls back to display index 1 -> left
    ok, code = cmd("player", "play_hypnosis", {}, ex.decision_id)
    check(ok == false and code == "BOARD_STATE_UNSETTLED", "an unmapped board refuses the card: " .. tostring(code))
    check(#d.mod_hand == 1 and d.casts_this_deal == 0, "the card is not consumed on an unsettled board")
    ok, code = cmd("player", "offer_deal", { deal_kind = "dialogue", price = 20, text = "x" })
    check(ok == false and code == "BOARD_STATE_UNSETTLED" and d:pending_deal() == nil and d.offers_this_deal == 0,
        "no deal on an unsettled board: " .. tostring(code))
    open_shuffle_window()
    ok, code = cmd("goddess", "push_glass", { glass_index = 0 }, "w9")
    check(ok == false and code == "BOARD_STATE_UNSETTLED" and d.dare.status == "none",
        "no push on an unsettled board: " .. tostring(code))
    handler.GetGlassCenter = get_center
    -- the card J left in hand is only dropped by a rematch that resets the hand (Pure Battle option)
    d:on_match_end("scenario", { clear_mod_hand = true })
    check(#d.mod_hand == 0, "clear_mod_hand drops the held card on rematch")

    -- ================================================================== K. 查验 extra reveal (§5.2)
    local function extra_reveal(level, rng)
        W.closed = {}
        ex.check_reveal = { level = level, opened = 0 }
        W.rng = rng
        ex:on_glass_opened_to_player(g1)
        ex:on_glass_opened_to_player(g2)
        ex.check_reveal = nil
        return #W.closed
    end
    check(extra_reveal(1, 0.0) == 1, "Lv.1 never keeps the extra glass (0%)")
    check(extra_reveal(2, 0.60) == 0 and extra_reveal(2, 0.70) == 1, "Lv.2 keeps 20/30 of native extras")
    check(extra_reveal(3, 0.30) == 0 and extra_reveal(3, 0.60) == 1, "Lv.3 keeps it 35% of the time")
    check(extra_reveal(4, 0.40) == 0 and extra_reveal(4, 0.90) == 1, "Lv.MAX keeps it 50% of the time")
    ipc:set_ui_settings({ goddess_can_peek = false })
    check(extra_reveal(4, 0.90) == 0, "Chaos preserves the native extra reveal")
    ipc:set_ui_settings({ goddess_can_peek = true })
    check(has_event("check_extra_reveal_adjusted"), "check_extra_reveal_adjusted event")
    W.closed = {}
    ex.check_reveal = nil
    ex:on_glass_opened_to_player(g2)
    check(#W.closed == 0, "outside a 查验 nothing is re-closed")

    -- ================================================================== L. 改签 duplicate refund (§5.3)
    fresh_table("player_respond_rule")
    ex.active_abilities.suggest_change_rules = { IsValid = valid }
    local function rule_reroll(paid, replacement)
        W.coins = 100
        main_game.LastSuggestedFamSkill = other_rule
        ex:on_rule_reroll_payment(main_game)
        W.coins = W.coins - paid
        ex:on_rule_reroll_paid()
        main_game.LastSuggestedFamSkill = replacement
        ex:finish_rule_reroll()
    end
    rule_reroll(40, other_rule)
    check(W.coins == 60 + 24, "a 40-coin reroll onto the same main rule refunds floor(40*0.6)=24, got " .. tostring(W.coins))
    check(has_event("rule_reroll_refunded"), "rule_reroll_refunded event")
    check(ex.rule_reroll == nil, "the refund is paid once")
    rule_reroll(40, attack_rule)
    check(W.coins == 60, "a different main rule refunds nothing")
    rule_reroll(0, other_rule)
    check(W.coins == 100, "a free reroll refunds nothing")
    ipc:set_ui_settings({ goddess_can_peek = false })
    rule_reroll(40, other_rule)
    check(W.coins == 84, "a duplicate proposal in Chaos earns the same refund")
    ipc:toggle_seat_pause("goddess")
    rule_reroll(40, other_rule)
    check(W.coins == 60, "native rerolls preserve the full charge")
    local dialogues_before = #UI.dialogue
    ok, code = cmd("goddess", "say_dialogue", { text = "不会显示" })
    check(not ok and code == "TAKEOVER_PAUSED" and #UI.dialogue == dialogues_before,
        "disabled Goddess cannot send MCP dialogue")
    ipc:toggle_seat_pause("goddess")
    ipc:toggle_global_pause()
    ok = cmd("goddess", "say_dialogue", { text = "暂停时仍可对话" })
    check(ok and #UI.dialogue == dialogues_before + 1, "global pause still permits standalone dialogue")
    ipc:toggle_global_pause()
    ipc:set_ui_settings({ goddess_can_peek = true })

    -- ================================================================== M. goddess_first end to end
    local function goddess_first_setup()
        local okc = cast_ok()
        local okf, codef = cmd("player", "choose_hypnosis_effect", { effect = "goddess_first" }, ex.decision_id)
        check(okc == true and okf == true, "goddess_first chosen: " .. tostring(codef))
    end
    local starts_before = W.battle_start
    goddess_first_setup()
    check(not d:native_card_allowed("DA_SkillItemV2_0001"), "the hand ends immediately")
    check(ex.phase == "goddess_turn" and ex.active_seat == "goddess", "the table is handed to the Goddess")
    check(W.battle_start == starts_before + 1, "the native flow left SelectTrickCard (no more cards)")
    ok, code = cmd("player", "select_glass", { glass_index = 0 }, ex.decision_id)
    check(ok == false and code == "STALE_DECISION", "the Player cannot act while she picks: " .. tostring(code))
    snap = snapshot("goddess_turn")
    check(tool(snap.legal_actions.goddess, "select_glass") ~= nil and #snap.legal_actions.player == 0,
        "only the Goddess has actions while she picks first")
    check(d.active_effect.stage == "awaiting_goddess", "awaiting_goddess")
    ok, code = cmd("goddess", "select_glass", { glass_index = 2 }, ex.decision_id)
    check(ok == true, "she picks first: " .. tostring(code))
    check(d.active_effect.stage == "goddess_locked" and d.active_effect.goddess_position == "right", "goddess_locked")
    check(same_uobj(ex.buffered_goddess_glass, g3) and same_uobj(ex.committed_goddess_glass, g3),
        "her pick is pre-buffered for the native bartender run")
    check(ex.phase == "player_select_glass" and ex.active_seat == "player", "the Player picks from the rest")
    ok, code = cmd("player", "select_glass", { glass_index = 2 }, ex.decision_id)
    check(ok == false and code == "EFFECT_NOT_ALLOWED", "her glass is off limits: " .. tostring(code))
    snap = snapshot("player_select_glass")
    local pick = tool(snap.legal_actions.player, "select_glass")
    local offered = {}
    for _, idx in ipairs(pick.valid_glass_indices) do offered[idx] = true end
    check(not g1.bIsOpenedToPlayer and not g2.bIsOpenedToPlayer and g3.bIsOpenedToPlayer,
        "only her locked glass is revealed")
    check(offered[0] and offered[1] and not offered[2], "legal select_glass excludes her glass")
    check(tool(snap.legal_actions.player, "play_trick_card") == nil or
        #tool(snap.legal_actions.player, "play_trick_card").valid_card_indices == 0,
        "no cards after she locked her glass")
    check(d:native_card_allowed("DA_SkillItemV2_0001") == false, "Lua refuses cards after her lock")
    ok, code = cmd("player", "select_glass", { glass_index = 0 }, ex.decision_id)
    check(ok == true, "the Player takes a remaining glass: " .. tostring(code))
    check(has_event("goddess_first_locked"), "goddess_first events")
    -- fallback: she never answers
    goddess_first_setup()
    check(ok == true and ex.phase == "goddess_turn", "awaiting her pick")
    local ok_fb, _, msg_fb = ex:execute_fallback_turn("goddess", ex.decision_id, "turn_timeout")
    check(ok_fb == true and d.active_effect.stage == "goddess_locked" and ex.active_seat == "player",
        "a timeout picks for her: " .. tostring(msg_fb))
    -- with SelectGlassPlayer already active (呕吐之吻 path) the Player lands in player_select_glass
    goddess_first_setup()
    ex.active_abilities.select_glass_player = { IsValid = valid, bIsActive = true }
    ex:set_phase("goddess_turn", { force_new_decision = true })
    ok, code = cmd("goddess", "select_glass", { glass_index = 0 }, ex.decision_id)
    check(ok == true and ex.phase == "player_select_glass", "already selecting -> player_select_glass: " .. tostring(code))
    ex.active_abilities.select_glass_player = nil
    ex.active_abilities.select_trick_card = nil

    -- ================================================================== N. player fallback with a pending choice
    ok = cast_ok()
    ex:execute_fallback_turn("player", ex.decision_id, "turn_timeout")
    check(not d.pending_effect_choice and ex.phase == "goddess_turn", "timeout chooses an available table action")
    fresh_table()

    -- ================================================================== O. snapshot (contract §3) + rule_gauge + view
    snap = snapshot("player_turn")
    check(snap.directives ~= nil and snap.directives.enabled == true, "snapshot carries the directives block")
    check(snap.directives.goddess_is_mcp == true and snap.directives.deal_index == d.deal_index,
        "snapshot directives reflect the live state")
    la = snap.legal_actions
    local kinds = {}
    for _, entry in ipairs(la.player) do kinds[entry.tool] = true end
    check(kinds.play_hypnosis == nil, "play_hypnosis only with a playable card")
    check(kinds.offer_deal ~= nil, "offer_deal advertised in player_turn")
    view = ex:get_directives_view()
    check(type(view.glasses) == "table" and #view.glasses == 3 and view.glasses[1].position == "left",
        "the view lists the table glasses")
    check(#view.glass_positions == 3, "the view lists the unconsumed positions")
    check(view.hard_floor_hint == nil, "no hard-floor hint outside Hard mode")

    -- ================================================================== P. tick: mode sync + exact-line fallback
    fresh_table("player_turn")
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "dialogue", price = 20, text = "「叫我主人」" })
    ok = cmd("goddess", "respond_deal", { deal_id = data.deal.deal_id, decision = "accept" })
    check(ok == true and d:pending_forced_line() == "叫我主人", "the bought exact line is pending")
    local line_before = #UI.dialogue
    ex.last_directive_tick_clock = -10
    ex:tick_directives(1000.0)
    check(#UI.dialogue == line_before, "the fallback waits for the grace period")
    ex.last_directive_tick_clock = -10
    ex:tick_directives(1010.0)
    check(#UI.dialogue == line_before + 1 and d:pending_forced_line() == nil,
        "a silent Goddess gets the line from the dialogue box")
    ex:play_action_dialogue("goddess", { action = "select_glass", dialogue = { text = "叫我主人" } })
    check(#UI.dialogue == line_before + 1, "the first matching action line does not repeat the auto-played line")
    ex:play_action_dialogue("goddess", { action = "select_glass", dialogue = { text = "叫我主人" } })
    check(#UI.dialogue == line_before + 2, "a subsequent deliberate repeat may play")
    -- her own line through say_dialogue fulfils a tone constraint right away
    ex:on_match_ended("scenario") -- the match-level deal quota is spent by the earlier sections
    fresh_table("player_turn")
    W.coins = 100
    ok, code, msg, data = cmd("player", "offer_deal", { deal_kind = "dialogue", price = 20, text = "温柔一点" })
    check(ok == true, "tone offer: " .. tostring(code) .. " / " .. tostring(msg))
    ok = cmd("goddess", "respond_deal", { deal_id = data.deal.deal_id, decision = "accept" })
    ok = cmd("goddess", "say_dialogue", { text = "慢慢喝，别呛到。" })
    check(ok == true and d:pending_forced_line() == nil, "say_dialogue from the Goddess fulfils the tone constraint")

    -- ================================================================== Q. match end resets per-match state
    d.dare_used_by_stage.A = true
    d.dare_bonus_used = true
    d.deals_accepted_this_match = 2
    d.kiss_sync_used = 1
    ex:on_match_ended("test")
    local match_end_dare = d:snapshot_for_state({ goddess_stage = "A" }).dare
    check(match_end_dare.uses_remaining == 1 and match_end_dare.bonus_uses_remaining == 0
        and d.deals_accepted_this_match == 0 and d.kiss_sync_used == 0
        and d.deal_index == 0 and ex.deal_index == 0 and ex.cheers_count == 0,
        "on_match_ended clears the per-match quotas and counters")

    -- ================================================================== R. the hook closures UE actually calls
    -- Sections A-Q call the handler methods directly. Here install_cpp_override_hooks /
    -- install_blueprint_ability_hooks run under a recording RegisterHook and the v2.0 closures are
    -- driven the way the engine does (ctx:get() + param:get()/set()).
    local reg = {}
    local orig_register, orig_find = _G.RegisterHook, _G.StaticFindObject
    _G.RegisterHook = function(fn, pre, post) reg[fn] = { pre = pre, post = post } end
    _G.StaticFindObject = function(path)
        local found = orig_find(path)
        if found == nil and type(path) == "string" and path:sub(1, 14) == "/Game/Bacchus/" then
            found = { IsValid = valid, cls = path } -- every blueprint class the ability hooks are registered on
        end
        return found
    end
    ex:install_cpp_override_hooks()
    ex:install_blueprint_ability_hooks()
    _G.RegisterHook, _G.StaticFindObject = orig_register, orig_find
    local function hctx(obj) return { get = function() return obj end } end
    local states_cfg, life_cfg = config.assets.state_abilities, config.assets.lifecycle_abilities
    local select_glass_hook = "/Script/Bacchus.BCS_Glass:Select"
    local open_hook = "/Script/Bacchus.BCS_Glass:OpenToPlayer"
    local drink_hook = "/Script/Bacchus.BCS_DrinkerStatusComponent:Drink"
    local coin_hook = "/Script/Bacchus.BCS_MainGameSubsystem:PayFamRuleChangeCost"
    local notify_hook = (config.probe_overrides and config.probe_overrides.notify_trick_used_fn)
        or "/Script/Bacchus.BCS_MainGameSubsystem:NotifyTrickUsed"
    check(reg[select_glass_hook] and reg[open_hook] and reg[drink_hook] and reg[coin_hook] and reg[notify_hook]
        and reg[states_cfg.select_glass_player .. ":K2_ActivateAbility"]
        and reg[states_cfg.suggest_change_rules .. ":K2_ActivateAbility"]
        and reg[life_cfg.play_drink_to_board .. ":K2_ActivateAbility"]
        and reg[life_cfg.cheer .. ":K2_ActivateAbilityFromEvent"] and reg[life_cfg.cheer .. ":K2_OnEndAbility"],
        "S: every v2.0 hook is registered")

    -- Only a single accepted pair gets fivefold ABV and coin rates. Native abilities own expiry.
    do
        local hook = reg["/Script/Bacchus.BCS_MainGameSubsystem:ApplyFamSkillCombo"]
        local double, triple = fam_rule(1), fam_rule(2)
        local old_find_all = _G.FindAllOf
        local multiplier = { IsValid = valid, bIsActive = true, Multiplier = 3 }
        _G.FindAllOf = function(cls)
            if cls == "BCS_FamSkillAbility_MultiplyGlassAlcohol" then return { multiplier } end
            return old_find_all(cls)
        end
        local old_deck = main_game.DrinkDeck
        local cup = drink("DA_Drink_0020", 15)
        cup.DefaultAlcohol = 5
        main_game.DrinkDeck = {cup}
        main_game.CoinUsedMultiplier, main_game.FamCoinGainedMultiplier = 2, 2
        main_game.LastSuggestedFamSkill, main_game.LastSuggestedFamSkillPartner = triple, double
        local proposal = snapshot("player_respond_rule").goddess.pending_rule_proposal
        check(proposal.extra.partner.id == double.id and proposal.extra.combined_multiplier == 5,
            "player sees both rules and the combined rate before accepting")
        main_game.LastSuggestedFamSkill, main_game.LastSuggestedFamSkillPartner = nil, nil
        for _, single in ipairs({triple, double}) do
            main_game.CurrentFamSkills = {single}
            hook.post(hctx(main_game))
        end
        check(cup.Alcohol == 15 and main_game.CoinUsedMultiplier == 2, "successive proposals never combine")
        main_game.CurrentFamSkills = {triple, double}
        ipc:toggle_seat_pause("goddess")
        hook.post(hctx(main_game))
        check(cup.Alcohol == 15 and main_game.FamCoinGainedMultiplier == 2, "native combo untouched")
        ipc:toggle_seat_pause("goddess")
        for _, pair in ipairs({{triple, double}, {double, triple}}) do
            main_game.CurrentFamSkills = pair
            multiplier.Multiplier = pair[1].SkillItemID + 1
            cup.Alcohol = 5 * multiplier.Multiplier
            hook.post(hctx(main_game))
            hook.post(hctx(main_game))
            check(cup.Alcohol == 25 and cup.DefaultAlcohol == 5 and multiplier.Multiplier == 5
                and main_game.CoinUsedMultiplier == 5 and main_game.FamCoinGainedMultiplier == 5,
                "fivefold initial deck, rerolls and coins in either order")
        end
        _G.FindAllOf = old_find_all
        main_game.DrinkDeck, main_game.CurrentFamSkills = old_deck, nil
        main_game.CoinUsedMultiplier, main_game.FamCoinGainedMultiplier = 1, 1
    end

    -- ABCS_Glass:Select(player) on another glass locks her into the pushed one
    ex:on_match_ended("scenario")
    fresh_table()
    open_shuffle_window()
    ok = cmd("goddess", "push_glass", { glass_index = 1 }, "w9")
    check(ok == true, "S: dare pushed: " .. tostring(d.dare.status))
    reg[select_glass_hook].pre(hctx(g3), { get = function() return player end })
    check(d.dare.status == "forced" and same_uobj(ex.buffered_goddess_glass, g2),
        "S: ABCS_Glass:Select(player) on another glass locks her into the pushed glass")

    -- NotifyTrickUsed: the card is recorded and cancels the dare
    ex:on_match_ended("scenario")
    fresh_table()
    open_shuffle_window()
    ok = cmd("goddess", "push_glass", { glass_index = 2 }, "w9")
    reg[notify_hook].pre(nil, { get = function() return check_card end })
    check(d.dare.status == "cancelled" and ex.last_notified_trick_asset == check_card
        and ex.player_used_trick_this_turn == true,
        "S: NotifyTrickUsed records the card and cancels the dare")

    -- force_glass: the reserved glass is redirected to her, and Drink pre/post caps her gain
    ok = cast_ok()
    ok, code = cmd("player", "choose_hypnosis_effect", { effect = "force_glass", target_position = "right" },
        ex.decision_id)
    check(ok == true, "S: choose force_glass: " .. tostring(code))
    local selector = { v = player, get = function(s) return s.v end, set = function(s, x) s.v = x end }
    reg[select_glass_hook].pre(hctx(g3), selector)
    check(selector.v == bartender and ex.player_glass_locked == false
        and same_uobj(ex.committed_goddess_glass, g3),
        "S: ABCS_Glass:Select(player) on the reserved glass is redirected to her")
    local g_before = g_status.AlcoholCurrent
    ex:on_cheer_started(nil)
    settle_drink(g_status, 45, drink("DA_Drink_0090", 9), reg[drink_hook])
    check(g_status.AlcoholCurrent == g_before + 32,
        "S: Drink pre/post caps her gain at 30%, got " .. tostring(g_status.AlcoholCurrent - g_before))
    -- 查验 (Lv.MAX = 50%): the sub-ability activation opens the context, the 2nd OpenToPlayer is
    -- closed again when the roll says no, and the sub-ability end closes the context
    local check_path
    for _, entry in ipairs(config.assets.trick_glass_target_abilities) do
        if entry.path:find("CheckGlassAlcohol", 1, true) then check_path = entry.path end
    end
    progress.GetSkillRankByAsset = function() return 3 end -- 0-based: Lv.MAX
    reg[notify_hook].pre(nil, { get = function() return check_card end })
    reg[check_path .. ":K2_ActivateAbility"].pre(hctx({ IsValid = valid }))
    check(ex.check_reveal ~= nil and ex.check_reveal.level == 4,
        "S: the 查验 sub-ability activation opens the reveal context")
    W.closed = {}
    W.rng = 0.9
    g1.bIsOpenedToPlayer, g2.bIsOpenedToPlayer = false, false
    reg[open_hook].pre(hctx(g1))
    g1.bIsOpenedToPlayer = true
    reg[open_hook].post(hctx(g1))
    reg[open_hook].pre(hctx(g2))
    g2.bIsOpenedToPlayer, g2.bIsKnownToPlayer = true, true
    reg[open_hook].post(hctx(g2))
    check(#W.closed == 1 and W.closed[1] == "center" and ex.check_reveal ~= nil,
        "S: OpenToPlayer post re-closes the extra 查验 glass")
    check(g1.bIsOpenedToPlayer and not g2.bIsOpenedToPlayer and not g2.bIsKnownToPlayer,
        "S: denial hides the native extra but keeps the selected glass open")
    reg[check_path .. ":K2_OnEndAbility"].pre(hctx({ IsValid = valid }))
    check(ex.check_reveal == nil, "S: the 查验 context ends with the sub-ability")
    progress.GetSkillRankByAsset = nil

    -- Both the human and MCP playing paths arrive at NotifyTrickUsed and the same native Drink.
    ex:on_match_ended("scenario")
    fresh_table("player_turn")
    local function play_pukey_kiss()
        reg[notify_hook].pre(nil, hctx(w.pukey_card))
        p_status.DrinkResultEffects = {{ IsValid = valid, OwnerSkillItem = w.pukey_card,
            DeltaAlcohol = 0, bDoOnce = true }}
        ex:on_cheer_started(nil)
    end
    play_pukey_kiss()
    settle_drink(p_status, 9, drink("DA_Drink_0050", 5), reg[drink_hook])
    check(p_status.AlcoholCurrent == 20 and g_status.AlcoholCurrent == 69,
        "before 吻我 the 0009 card transfers all alcohol natively")
    local adjusted_before = last_event("pukey_kiss_adjusted")
    ok = cast_ok()
    ok, code = cmd("player", "choose_hypnosis_effect", { effect = "kiss_sync" }, ex.decision_id)
    check(ok == true, "choose 吻我 for next turns: " .. tostring(code))
    do
        local raises, cameras = 0, 0
        local cheer = {IsValid = valid, ActiveTasks = {}}
        cheer["After Drink Animation"] = function() cameras = cameras + 1 end
        local cheers_before = ex.cheers_count
        reg[life_cfg.cheer .. ":K2_ActivateAbilityFromEvent"].pre(hctx(cheer))
        ex:tick_deferred()
        check(cameras == 0, "the native opening animation is deferred")
        local task = {IsValid = valid, EndTask = function() raises = raises + 1 end}
        function task:GetClass() return self end
        function task:GetFName() return self end
        function task:ToString() return "BCS_AbilityTask_PlayFamAnimation" end
        cheer.ActiveTasks = {task}
        ex:tick_deferred()
        ex:tick_deferred()
        check(raises == 1 and cameras == 1 and ex.cheers_count == cheers_before, "kiss skips drinking and advances the native camera once")
        reg[life_cfg.cheer .. ":K2_OnEndAbility"].pre(hctx(cheer))
    end
    for _, outcome in ipairs({
        { roll = 0.49, kind = "success", player = 0, goddess = 9, mode = "hell" },
        { roll = 0.50, kind = "split", player = 5, goddess = 4, mode = "chaos" },
    }) do
        fresh_table("player_turn")
        ipc:set_ui_settings({ goddess_can_peek = outcome.mode == "hell" })
        W.rng = outcome.roll
        p_status.AlcoholCurrent = 95
        play_pukey_kiss()
        settle_drink(p_status, 9, drink("DA_Drink_0050", 5), reg[drink_hook])
        settle_drink(g_status, 7, drink("DA_Drink_0050", 5), reg[drink_hook])
        check(p_status.AlcoholCurrent == 95 + outcome.player and p_status.bBusted == (outcome.kind == "split"),
            "native player bust sees the retained share: " .. outcome.kind)
        check(g_status.AlcoholCurrent == 67 + outcome.goddess,
            "梵 retains her own cup with the transfer applied separately: " .. outcome.kind)
        check(#p_status.DrinkResultEffects == 0, "native 0009 and its one-time adjustments are consumed")
        local adjusted = last_event("pukey_kiss_adjusted")
        local memory = snapshot().directives.hypnosis.pukey_kiss
        check(adjusted ~= nil and adjusted ~= adjusted_before and adjusted.visibility == "public"
            and adjusted.data.outcome == outcome.kind and adjusted.data.raw_gain == 9
            and adjusted.data.player_gain == outcome.player and adjusted.data.goddess_gain == outcome.goddess
            and adjusted.data.cheers_count == ex.cheers_count and memory.active
            and memory.last_outcome.outcome == outcome.kind, "public event and persistent 0009 memory")
        adjusted_before = adjusted
    end
    ipc:toggle_seat_pause("goddess")
    fresh_table("player_turn")
    play_pukey_kiss()
    settle_drink(p_status, 9, drink("DA_Drink_0050", 5), reg[drink_hook])
    check(p_status.AlcoholCurrent == 20 and g_status.AlcoholCurrent == 69
        and last_event("pukey_kiss_adjusted") == adjusted_before
        and snapshot().directives.hypnosis.pukey_kiss.active == false,
        "switching to Native restores the full 0009 transfer without clearing memory")
    ipc:toggle_seat_pause("goddess")
    ipc:set_ui_settings({ goddess_can_peek = true })
    ex:on_match_ended("scenario")
    local reset = snapshot().directives.hypnosis.pukey_kiss
    check(not reset.active and reset.last_outcome == json.null, "match end resets the Pukey Kiss modifier and memory")

    -- 你别喝了 through the native call points
    ok = cast_ok()
    ok, code = cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
    check(ok == true, "S: choose no_drink_taunt: " .. tostring(code))
    ex:on_cheer_started(nil)
    settle_drink(g_status, 9, drink("DA_Drink_0090", 9), reg[drink_hook])
    check(g_status.AlcoholCurrent == 60, "S: her native Drink completes with zero gain, got "
        .. tostring(g_status.AlcoholCurrent))

    -- the owed rule proposal: SuggestChangeRules is forced even if the gauge fill did not take
    main_game.FamRuleGauge = 1
    -- leftovers of the earlier sections: section F's MCP proposal is still buffered for the native
    -- "Suggest Rule" hook (which consumes it in the real game), and a hold released for the native AI
    -- leaves the one-shot bypass that its own re-activation consumes
    ex.buffered_goddess_rule = nil
    ex.bypass_goddess_hijack_once = false
    local suggest = { IsValid = valid, ForceSuggest = false }
    reg[states_cfg.suggest_change_rules .. ":K2_ActivateAbility"].pre(hctx(suggest))
    check(suggest.ForceSuggest == true and ex.buffered_goddess_rule == nil and ex.phase == "goddess_propose_rule",
        "S: the forced proposal sets ForceSuggest and is left to the MCP Goddess: " .. tostring(ex.phase))
    ex:set_phase("player_respond_rule")
    main_game.LastSuggestedFamSkill = other_rule
    W.coins = 100
    reg[coin_hook].pre(hctx(main_game))
    W.coins = 60
    reg[coin_hook].post(hctx(main_game))
    local suggest_rule_method = config.probe_overrides.suggest_rule_bp_fn or states_cfg.suggest_change_rules .. ":Suggest Rule"
    reg[suggest_rule_method].pre(hctx(suggest))
    check(W.coins == 84, "S: native coin payment and new proposal hooks pay the duplicate refund")

    -- PlayDrinkToBoard: a new deal starts and the 狂暴 reroll removal lands once the deal UI is up
    ex.rage_reroll_pending = true
    local deal_before = d.deal_index
    local pdb = { IsValid = valid, RerollCount = 0, RerollCost = 0, ["Update Reroll Cost"] = function(s) s.RerollCost = 10 end,
                  ["WB Choise"] = { IsValid = valid, IsVisible = function() return true end } }
    reg[life_cfg.play_drink_to_board .. ":K2_ActivateAbility"].pre(hctx(pdb))
    check(d.deal_index == deal_before + 1 and pdb.RerollCount == 1 and pdb.RerollCost == 10
        and ex.rage_reroll_pending == false,
        "S: PlayDrinkToBoard starts a new deal and applies the 狂暴 reroll removal")

    -- Human play stays in round_settlement behind the native drink tray.
    ex:set_phase("round_settlement")
    ex.rule_selected_this_cycle = true
    check(not ex:get_directives_view().can_buy_no_peek, "never charge for a peek blocked by a rule")
    ex.rule_selected_this_cycle = false
    check(ex:get_directives_view().can_buy_no_peek, "native drink tray offers no_peek")
    local unsigned = ex:human_offer_deal("no_peek", 20)
    reg[life_cfg.play_drink_to_board .. ":Accept"].pre(hctx(pdb))
    check(unsigned.ok and not d:pending_deal() and not ex:get_directives_view().can_buy_no_peek,
        "native tray confirmation ends bargaining")

    -- Cheer: counts once the Cheer ability ends; the ④ reward is paid on that settle
    ok = cast_ok()
    ok, code = cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
    check(ok == true, "S: choose no_drink_taunt again: " .. tostring(code))
    local cheer_ability = { IsValid = valid }
    local cheers_before, coins_before = ex.cheers_count, W.coins
    reg[life_cfg.cheer .. ":K2_ActivateAbilityFromEvent"].pre(hctx(cheer_ability))
    check(ex.cheers_count == cheers_before + 1 and ex.pending_cheer ~= nil, "S: Cheer activation opens the cheer")
    reg[life_cfg.cheer .. ":K2_OnEndAbility"].pre(hctx(cheer_ability))
    check(ex.pending_cheer.settled == true and W.coins == coins_before + 200 and has_event("no_drink_taunt_reward"),
        "S: Cheer end settles it and pays the ④ reward")
    reg[life_cfg.cheer .. ":K2_OnEndAbility"].pre(hctx(cheer_ability))
    check(W.coins == coins_before + 200, "S: the reward is never paid twice")

    -- goddess_first: SelectGlassPlayer opens only to hand the table to her
    fresh_table("player_turn")
    check(d:grant_hypnosis("debug") == true, "S: card granted")
    W.rng = 0.0
    cmd("player", "play_hypnosis", {}, ex.decision_id)
    cmd("player", "choose_hypnosis_effect", { effect = "goddess_first" }, ex.decision_id)
    check(ex.phase == "goddess_turn", "S: handed to her: " .. tostring(ex.phase))
    ex:set_phase("round_settlement")
    reg[states_cfg.select_glass_player .. ":K2_ActivateAbility"].pre(hctx({ IsValid = valid }))
    check(ex.phase == "goddess_turn" and ex.active_abilities.select_glass_player ~= nil,
        "S: SelectGlassPlayer keeps the table with her while she picks first: " .. tostring(ex.phase))

    ex:on_match_ended("scenario")
    fresh_table("player_turn")

    -- ================================================================== S. debug grant (config.directives.hypnosis.debug_grant_hotkey)
    local granted, why = ex:debug_grant_hypnosis()
    check(granted == true and #d.mod_hand == 1 and last_event("hypnosis_granted").data.source == "debug",
        "the debug grant hands out one card through the normal grant path")
    granted, why = ex:debug_grant_hypnosis()
    check(granted == false and why == "hand_full" and #d.mod_hand == 1,
        "the debug grant respects max_held: " .. tostring(why))

    -- ================================================================== T. wire format: the state file the MCP server reads
    snap = snapshot("player_turn")
    local emitted, emit_result = ipc:emit_state(snap)
    check(emitted == true, "ipc:emit_state accepts the snapshot: " .. tostring(emit_result))

    -- ================================================================== U. Stability & Prohibition Fail-First Suite
    -- Re-install hooks cleanly onto a fresh recording table so we drive the exact native call chains.
    local u_reg = {}
    local saved_reg, saved_sfo = _G.RegisterHook, _G.StaticFindObject
    _G.RegisterHook = function(fn, pre, post) u_reg[fn] = { pre = pre, post = post } end
    _G.StaticFindObject = function(path)
        local found = saved_sfo(path)
        if found == nil and type(path) == "string" and path:sub(1, 14) == "/Game/Bacchus/" then
            found = { IsValid = valid, cls = path }
        end
        return found
    end
    ex.registered_hooks = {}
    ex:install_cpp_override_hooks()
    ex:install_blueprint_ability_hooks()
    _G.RegisterHook, _G.StaticFindObject = saved_reg, saved_sfo

    local trans_hook = u_reg["/Script/Bacchus.BCS_MainGameStateAbility:TransitionToNextState"]
    local take_hook = u_reg["/Script/Bacchus.BCS_GlassPlacementHandler:TakeSelectedGlass"]
    local fam_act_hook = u_reg[config.assets.goddess_abilities.select_glass .. ":K2_ActivateAbility"]
    local fam_sel_hook = u_reg[config.assets.goddess_abilities.select_glass .. ":Select"]
    local sgb_act_hook = u_reg[states_cfg.select_glass_bartender .. ":K2_ActivateAbility"]
    local sgb_end_hook = u_reg[states_cfg.select_glass_bartender .. ":K2_OnEndAbility"]
    local sgp_act_hook = u_reg[states_cfg.select_glass_player .. ":K2_ActivateAbility"]
    local sgp_end_hook = u_reg[states_cfg.select_glass_player .. ":K2_OnEndAbility"]
    local sgboth_act_hook = u_reg[life_cfg.selected_glass_both .. ":K2_ActivateAbility"]
    local cheer_act_hook = u_reg[life_cfg.cheer .. ":K2_ActivateAbilityFromEvent"]
    local cheer_apply_g_hook = u_reg[life_cfg.cheer .. ":Apply Drink Bartender"]
    local cheer_end_hook = u_reg[life_cfg.cheer .. ":K2_OnEndAbility"]
    local suggest_act_hook = u_reg[states_cfg.suggest_change_rules .. ":K2_ActivateAbility"]
    local pdb_act_hook = u_reg[life_cfg.play_drink_to_board .. ":K2_ActivateAbility"]
    local u_select_hook = u_reg["/Script/Bacchus.BCS_Glass:Select"]
    local u_drink_hook = u_reg["/Script/Bacchus.BCS_DrinkerStatusComponent:Drink"]

    -- U1: Prohibition Path 1 (direct transition SelectGlassPlayer -> SelectedGlassBoth -> Cheer -> SuggestChangeRules)
    do
        ex:on_match_ended("u1_start")
        fresh_table("player_turn")
        W.coins = 100
        main_game.CoinGainedMultiplier = 3 -- +200 reward MUST NOT be multiplied!
        g_status.TotalTP, g_status.TotalAlcoholConsumed = 5, 12
        -- prime main rule cooldown
        ex:set_phase("goddess_propose_rule", { force_new_decision = true })
        ex.latest_snapshot, _, ex.latest_handles = reader:read_snapshot(ex:get_runtime_context(), false)
        ex:execute_propose_rule(nil, other_rule.id)
        fresh_table("player_turn")
        d:grant_hypnosis("debug")
        W.rng = 0.0
        ok = cmd("player", "play_hypnosis", {}, ex.decision_id)
        check(ok == true, "U1: play_hypnosis ok")
        ok = cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
        check(ok == true and ex.no_drink_this_table == true, "U1: choose no_drink_taunt")
        -- All 4 mutually exclusive native cards must be blocked
        for _, cid in ipairs({ "DA_SkillItemV2_0002", "DA_SkillItemV2_0005", "DA_SkillItemV2_0006", "DA_SkillItemV2_0009" }) do
            check(d:native_card_allowed(cid) == false, "U1: conflicting native card blocked: " .. cid)
        end
        local sgp = { IsValid = valid, bIsActive = true, NextStateAbilityClass = nil }
        sgp_act_hook.pre(hctx(sgp))
        -- Player selects g3 via native BCS_Glass:Select
        g3.SelectedBy = player
        u_select_hook.pre(hctx(g3), { get = function() return player end, set = function() end })
        -- TransitionToNextState redirects directly to SelectedGlassBoth
        trans_hook.pre(hctx(sgp))
        sgp_end_hook.pre(hctx(sgp))
        local both_cls = StaticFindObject(life_cfg.selected_glass_both)
        check(sgp.NextStateAbilityClass == both_cls, "U1: Path 1 redirects SelectGlassPlayer -> SelectedGlassBoth directly")
        sgboth_act_hook.pre(hctx({ IsValid = valid }))
        -- TakeSelectedGlass for player and bartender
        ex.goddess_drink_history = {}
        take_hook.pre(hctx(handler), { get = function() return player end })
        take_hook.pre(hctx(handler), { get = function() return bartender end })
        check(#ex.goddess_drink_history == 0, "U1: no goddess history recorded on direct transition")
        local cheer_u1 = { IsValid = valid }
        cheer_act_hook.pre(hctx(cheer_u1))
        settle_drink(p_status, 9, drink("DA_Drink_0090", 9), u_drink_hook)
        check(p_status.AlcoholCurrent == 29 and g_status.AlcoholCurrent == 60, "U1: player drank, goddess untouched")
        cheer_end_hook.pre(hctx(cheer_u1))
        check(W.coins == 300, "U1: player survived -> +200 coins unmultiplied, got " .. tostring(W.coins))
        -- Duplicate cheer end must NOT pay again
        cheer_end_hook.pre(hctx(cheer_u1))
        check(W.coins == 300, "U1: duplicate cheer end never double-pays")
        -- Non-endgame: SuggestChangeRules holds for MCP -> execute_propose_rule re-activates & commits ONCE
        -- -> a subsequent spurious SuggestChangeRules activation on the same table MUST NOT force a 2nd proposal!
        main_game.FamRuleGauge = 1
        local sug_hold = { IsValid = valid, ForceSuggest = false }
        suggest_act_hook.pre(hctx(sug_hold))
        check(sug_hold.ForceSuggest == true and ex.phase == "goddess_propose_rule" and ex.goddess_hold ~= nil,
            "U1: first SuggestChangeRules sets ForceSuggest and holds for MCP Goddess")
        ex.latest_snapshot, _, ex.latest_handles = reader:read_snapshot(ex:get_runtime_context(), false)
        local ok_prop = ex:execute_propose_rule(nil, other_rule.id)
        check(ok_prop == true, "U1: MCP execute_propose_rule succeeds")
        -- Simulate native re-activation of a fresh SuggestChangeRules instance (ForceSuggest starts false!)
        local sug_commit = { IsValid = valid, ForceSuggest = false }
        suggest_act_hook.pre(hctx(sug_commit))
        check(sug_commit.ForceSuggest == true and ex.phase == "player_respond_rule",
            "U1: committed re-activation after MCP propose_rule MUST set ForceSuggest and enter player_respond_rule, got phase="
            .. tostring(ex.phase) .. " ForceSuggest=" .. tostring(sug_commit.ForceSuggest))
        -- Now a second spurious SuggestChangeRules activation on the same table MUST NOT force again
        ex:set_phase("round_settlement")
        local sug_dup = { IsValid = valid, ForceSuggest = false }
        suggest_act_hook.pre(hctx(sug_dup))
        check(sug_dup.ForceSuggest == false and ex.phase ~= "goddess_propose_rule" and ex.phase ~= "player_respond_rule",
            "U1: second SuggestChangeRules on same table MUST NOT force a second proposal")
        -- Next table: first swap not free
        local pdb_u1 = { IsValid = valid, RerollCount = 0, RerollCost = 0,
            ["Update Reroll Cost"] = function(s) s.RerollCost = 40 end,
            ["WB Choise"] = { IsValid = valid, IsVisible = function() return true end } }
        pdb_act_hook.pre(hctx(pdb_u1))
        check(pdb_u1.RerollCount == 1 and pdb_u1.RerollCost == 40, "U1: next table first swap is not free")
        main_game.CoinGainedMultiplier = 1
    end

    -- U2: Prohibition Path 2 (LIVE SMOKING GUN: native STILL runs SelectGlassBartender -> GA_Fam_SelectGlass -> Select)
    do
        ex:on_match_ended("u2_start")
        fresh_table("player_turn")
        W.coins = 100
        g_status.TotalTP, g_status.TotalAlcoholConsumed = 7, 19
        local special_eff = { IsValid = valid, Value = 0, bDoOnce = true, tag = "keep_me" }
        g_status.DrinkResultEffects = { special_eff }
        d:grant_hypnosis("debug")
        W.rng = 0.0
        ok = cmd("player", "play_hypnosis", {}, ex.decision_id)
        ok = cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
        check(ok == true and ex.no_drink_this_table == true, "U2: no_drink_taunt active")
        -- Pre-plant stale goddess glass caches to guarantee zero stale injection!
        ex.buffered_goddess_glass = g1
        ex.committed_goddess_glass = g1
        -- Player selects g3
        g3.SelectedBy = player
        u_select_hook.pre(hctx(g3), { get = function() return player end, set = function() end })
        -- Native STILL enters SelectGlassBartender -> GA_Fam_SelectGlass -> Select(g2)
        local sgb_cancelled, fam_cancelled = 0, 0
        local sgb = { IsValid = valid, bIsActive = true, K2_CancelAbility = function() sgb_cancelled = sgb_cancelled + 1 end }
        local fam = { IsValid = valid, bIsActive = true, K2_CancelAbility = function() fam_cancelled = fam_cancelled + 1 end }
        sgb_act_hook.pre(hctx(sgb))
        fam_act_hook.pre(hctx(fam))
        local glass_param = { v = g2, get = function(s) return s.v end, set = function(s, x) s.v = x end }
        fam_sel_hook.pre(hctx(fam), glass_param)
        -- Simulate native Select putting Bartender on g2 if not nilled out
        local fam_progressed = (sgb_cancelled == 0) and (fam_cancelled == 0) and (glass_param.v == g2) and (ex.goddess_hold == nil)
        check(fam_progressed, string.format(
            "U2: Path 2 MUST NOT cancel SelectGlassBartender(%d)/GA_Fam_SelectGlass(%d), MUST NOT hold(%s), MUST NOT nil/override glass_param(%s)",
            sgb_cancelled, fam_cancelled, tostring(ex.goddess_hold ~= nil), tostring(glass_param.v == g2)))
        if fam_progressed then
            g2.SelectedBy = bartender
            sgb_end_hook.pre(hctx(sgb))
            sgboth_act_hook.pre(hctx({ IsValid = valid }))
            ex.goddess_drink_history = {}
            take_hook.pre(hctx(handler), { get = function() return player end })
            take_hook.pre(hctx(handler), { get = function() return bartender end })
            check(g2.SelectedBy == nil, "U2: TakeSelectedGlass(bartender) deselects pass-through glass so bartender takes 0 drinks")
            check(g1.SelectedBy == nil, "U2: stale buffered/committed glass g1 was NEVER injected")
            check(#ex.goddess_drink_history == 0, "U2: zero goddess drink history on Path 2")
            local cheer_u2 = { IsValid = valid, ["Drink Datas Bartender"] = { g2.DrinkData }, ["Effect to Drink Bartender"] = { { gain = 9 } } }
            cheer_act_hook.pre(hctx(cheer_u2))
            cheer_apply_g_hook.pre(hctx(cheer_u2))
            -- Even if native Drink is still called on Bartender with +9 or -3, zero side effects occur!
            local old_nd = w.native_drink
            local function tracked_drink(s, drks, effs)
                if #drks > 0 then
                    s.TotalTP = (s.TotalTP or 0) + 2
                    s.TotalAlcoholConsumed = (s.TotalAlcoholConsumed or 0) + math.max(0, effs.gain or 0)
                end
                old_nd(s, drks, effs)
            end
            w.native_drink = tracked_drink
            settle_drink(g_status, 9, drink("DA_Drink_0090", 9), u_drink_hook)
            settle_drink(g_status, -3, drink("DA_Drink_0030", -3), u_drink_hook)
            w.native_drink = old_nd
            check(g_status.AlcoholCurrent == 60 and g_status.bBusted == false,
                "U2: goddess alcohol/bust unchanged on Path 2 (got " .. tostring(g_status.AlcoholCurrent) .. ")")
            check(g_status.TotalTP == 7 and g_status.TotalAlcoholConsumed == 19,
                "U2: goddess TotalTP/TotalAlcoholConsumed untouched (got TP=" .. tostring(g_status.TotalTP) .. ", consumed=" .. tostring(g_status.TotalAlcoholConsumed) .. ")")
            check(#g_status.DrinkResultEffects == 1 and g_status.DrinkResultEffects[1] == special_eff,
                "U2: goddess pre-existing bDoOnce DrinkResultEffects NOT consumed by skipped drink")
            settle_drink(p_status, 5, drink("DA_Drink_0050", 5), u_drink_hook)
            cheer_end_hook.pre(hctx(cheer_u2))
            check(W.coins == 300, "U2: Path 2 completes Cheer and pays +200 once, got " .. tostring(W.coins))
        end
        g_status.DrinkResultEffects = {}
        -- Player busted under prohibition -> 0 coins!
        fresh_table("player_turn")
        W.coins = 100
        d:grant_hypnosis("debug")
        W.rng = 0.0
        cmd("player", "play_hypnosis", {}, ex.decision_id)
        cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
        local cheer_bust = { IsValid = valid, IsBustedPlayer = true }
        p_status.bBusted = true
        cheer_act_hook.pre(hctx(cheer_bust))
        cheer_end_hook.pre(hctx(cheer_bust))
        check(W.coins == 100, "U2b: player bust under prohibition awards 0 coins, got " .. tostring(W.coins))
        -- Hard mode (加浓): apply_hard_goddess_floor MUST NEVER override prohibition 0-drink / 0-gain guard!
        fresh_table("player_turn")
        W.difficulty = 1
        d:grant_hypnosis("debug")
        W.rng = 0.0
        cmd("player", "play_hypnosis", {}, ex.decision_id)
        cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
        local g_hard_before = g_status.AlcoholCurrent
        ex:on_cheer_started({ IsValid = valid })
        settle_drink(g_status, 1, drink("DA_Drink_0010", 1), u_drink_hook)
        settle_drink(g_status, 9, drink("DA_Drink_0090", 9), u_drink_hook)
        check(g_status.AlcoholCurrent == g_hard_before and g_status.bBusted == false,
            "U2d: Hard mode (加浓) floor MUST NOT override prohibition 0-gain guard (got "
            .. tostring(g_status.AlcoholCurrent - g_hard_before) .. ")")
        W.difficulty = 0

        -- Takeover interruption (接管中断) mid-prohibition clears stale holds/caches cleanly and hands off!
        fresh_table("player_turn")
        d:grant_hypnosis("debug")
        W.rng = 0.0
        cmd("player", "play_hypnosis", {}, ex.decision_id)
        cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
        ex.buffered_goddess_glass = g1
        ex.committed_goddess_glass = g1
        ipc:toggle_seat_pause("goddess") -- triggers on_seat_lease_changed("goddess", false, ...)
        check(ex.no_drink_this_table == false and ex.buffered_goddess_glass == nil
            and ex.committed_goddess_glass == nil and d.active_effect == nil
            and d.rage_pending == 0 and ex.prohibition_proposal_triggered_this_table == false,
            "U2e: takeover interruption mid-prohibition clears stale prohibition state & glass caches cleanly")
        ipc:toggle_seat_pause("goddess") -- restore MCP Goddess for subsequent sections

        -- Next normal table resumes MCP hijack (GA_Fam_SelectGlass IS cancelled when 2+ glasses remain)
        fresh_table("player_turn")
        local fam_norm_cancelled = 0
        local fam_norm = { IsValid = valid, bIsActive = true, K2_CancelAbility = function() fam_norm_cancelled = fam_norm_cancelled + 1 end }
        g3.SelectedBy = player
        fam_act_hook.pre(hctx(fam_norm))
        check(fam_norm_cancelled == 1, "U2c: normal table after prohibition restores MCP GA_Fam_SelectGlass cancel")
    end

    -- U3: Structured turn timeline records state transitions and separates native ability enter/cancel/commit/end
    do
        check(type(ex.turn_timeline) == "table" and #ex.turn_timeline > 0,
            "U3: turn_timeline must record structured entries")
        if type(ex.turn_timeline) == "table" and #ex.turn_timeline > 0 then
            local stages = {}
            local has_required_fields = false
            for _, entry in ipairs(ex.turn_timeline) do
                if entry.native_stage then stages[entry.native_stage] = true end
                if entry.match_gen ~= nil and entry.table_gen ~= nil and entry.phase ~= nil
                    and entry.takeover ~= nil and entry.prohibition ~= nil and entry.glass_cache ~= nil then
                    has_required_fields = true
                end
            end
            check(has_required_fields, "U3: timeline entries carry match_gen/table_gen/phase/takeover/prohibition/glass_cache")
            check(stages.enter and stages.cancel and stages.commit and stages["end"],
                string.format("U3: timeline separates enter=%s cancel=%s commit=%s end=%s",
                    tostring(stages.enter), tostring(stages.cancel), tostring(stages.commit), tostring(stages["end"])))
        end
    end

    do
        local calls, old_find, old_glass = 0, FindFirstOf, ex.buffered_goddess_glass
        local function unexpected_ue_read() calls = calls + 1 end
        FindFirstOf = unexpected_ue_read
        ex.buffered_goddess_glass = { IsValid = unexpected_ue_read }
        local old_pause = ipc.paused
        ipc.paused = true
        local op = ex:trace_glass("diagnostic_test", "begin")
        ex:trace_glass("diagnostic_test", "end", op)
        FindFirstOf, ex.buffered_goddess_glass = old_find, old_glass
        local last = ex.turn_timeline[#ex.turn_timeline]
        ipc.paused = old_pause
        check(last.takeover.paused, "U3: trace records global pause")
        check(calls == 0 and last.input_lock == nil, "U3: tracing must not query UE or assume unlocked")
        check(last.op == op and last.event == "glass_end", "U3: trace operation paired")
    end

    -- U4: Batch B stale callbacks across matches (Match 1 cheer #1 timer MUST NOT settle Match 2 cheer #1!)
    do
        local orig_clock, orig_loop, orig_exec_gt = os.clock, _G.LoopInGameThreadWithDelay, _G.ExecuteInGameThread
        local fake_now = 1000.0
        os.clock = function() return fake_now end
        _G.LoopInGameThreadWithDelay = function() end -- enable deferred timer queue
        local queued_gt = {}
        _G.ExecuteInGameThread = function(fn) queued_gt[#queued_gt + 1] = fn end

        -- Match 1: Cheer #1 starts (queues fallback at t=1025.0)
        ex:on_match_ended("u4_m1")
        fresh_table("player_turn")
        W.coins = 100
        d:grant_hypnosis("debug")
        W.rng = 0.0
        cmd("player", "play_hypnosis", {}, ex.decision_id)
        cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
        local cheer_m1 = { IsValid = valid, bIsActive = false, name = "cheer_m1" }
        ex:on_cheer_started(cheer_m1)
        check(ex.cheers_count == 1 and ex.pending_cheer ~= nil, "U4: Match 1 cheer #1 started")

        -- Match 1 ends before fallback fires; Match 2 starts at t=1005.0 with its own Cheer #1!
        fake_now = 1005.0
        ex:on_match_ended("u4_m2")
        fresh_table("player_turn")
        W.coins = 100
        d:grant_hypnosis("debug")
        W.rng = 0.0
        cmd("player", "play_hypnosis", {}, ex.decision_id)
        cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
        local cheer_m2 = { IsValid = valid, bIsActive = false, name = "cheer_m2" }
        ex:on_cheer_started(cheer_m2)
        check(ex.cheers_count == 1 and ex.pending_cheer ~= nil and ex.pending_cheer.settled == false,
            "U4: Match 2 cheer #1 active with cheers_count == 1")

        -- Advance to t=1026.0: Match 1's fallback timer fires (due 1025.0), Match 2's is due at 1030.0!
        fake_now = 1026.0
        ex:tick_deferred()
        check(ex.pending_cheer.settled == false and W.coins == 100,
            "U4: Match 1 stale cheer #1 fallback MUST NOT settle Match 2 cheer #1 (coins=" .. tostring(W.coins) .. ")")

        -- Now Match 2's Cheer #1 finishes via K2_OnEndAbility, then duplicate end + late fallback at t=1035.0
        cheer_end_hook.pre(hctx(cheer_m2))
        check(ex.pending_cheer.settled == true and W.coins == 300, "U4: Match 2 cheer #1 settles normally (+200)")
        cheer_end_hook.pre(hctx(cheer_m2))
        fake_now = 1035.0
        ex:tick_deferred()
        check(W.coins == 300, "U4: duplicate end and late fallback never double-reward")

        -- U4b: Live normal-speed Cheer timing regression (live ApplyDrink at ~7.7s, K2_OnEndAbility at ~10.8s):
        -- (a) NOT settled at +3s/+8s while Cheer is still active, (b) busted player gets +0 coins,
        -- (c) surviving player settles at K2_OnEndAbility and gets +200 once,
        -- (d) true missed-callback safety net waits while bIsActive==true and settles once bIsActive==false.
        fake_now = 1100.0
        ex:on_match_ended("u4b_bust")
        fresh_table("player_turn")
        W.coins = 100
        d:grant_hypnosis("debug")
        W.rng = 0.0
        cmd("player", "play_hypnosis", {}, ex.decision_id)
        cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
        local cheer_live_bust = { IsValid = valid, bIsActive = true, IsBustedPlayer = false }
        cheer_act_hook.pre(hctx(cheer_live_bust))
        fake_now = 1104.0 -- +4s (past old 3s fallback!)
        ex:tick_deferred()
        check(ex.pending_cheer.settled == false and W.coins == 100,
            "U4b: normal-speed Cheer MUST NOT settle prematurely at +4s before ApplyDrink (coins=" .. tostring(W.coins) .. ")")
        fake_now = 1108.0 -- +8s: Drink runs and busts the player!
        p_status.AlcoholCurrent = 95
        settle_drink(p_status, 9, drink("DA_Drink_0090", 9), u_drink_hook)
        cheer_live_bust.IsBustedPlayer = p_status.bBusted
        check(p_status.bBusted == true, "U4b: player busted on Drink at +8s")
        fake_now = 1111.0 -- +11s: Cheer:K2_OnEndAbility fires
        cheer_live_bust.bIsActive = false
        cheer_end_hook.pre(hctx(cheer_live_bust))
        check(ex.pending_cheer.settled == true and W.coins == 100,
            "U4b: busted player under prohibition gets +0 coins at Cheer end (got " .. tostring(W.coins) .. ")")

        -- Surviving player under normal-speed Cheer: NOT settled at +4s, settles at K2_OnEndAbility (+200 once)
        fake_now = 1200.0
        ex:on_match_ended("u4b_survive")
        fresh_table("player_turn")
        W.coins = 100
        d:grant_hypnosis("debug")
        W.rng = 0.0
        cmd("player", "play_hypnosis", {}, ex.decision_id)
        cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
        local cheer_live_ok = { IsValid = valid, bIsActive = true, IsBustedPlayer = false }
        cheer_act_hook.pre(hctx(cheer_live_ok))
        fake_now = 1204.0
        ex:tick_deferred()
        check(ex.pending_cheer.settled == false and W.coins == 100, "U4b: surviving Cheer not settled prematurely at +4s")
        fake_now = 1208.0
        settle_drink(p_status, 5, drink("DA_Drink_0050", 5), u_drink_hook)
        fake_now = 1211.0
        cheer_live_ok.bIsActive = false
        cheer_end_hook.pre(hctx(cheer_live_ok))
        check(ex.pending_cheer.settled == true and W.coins == 300,
            "U4b: surviving player settles at Cheer end and receives +200 once (got " .. tostring(W.coins) .. ")")

        -- True missed-callback safety net: never settles while bIsActive==true, settles once bIsActive==false
        fake_now = 1300.0
        ex:on_match_ended("u4b_missed")
        fresh_table("player_turn")
        W.coins = 100
        d:grant_hypnosis("debug")
        W.rng = 0.0
        cmd("player", "play_hypnosis", {}, ex.decision_id)
        cmd("player", "choose_hypnosis_effect", { effect = "no_drink_taunt" }, ex.decision_id)
        local cheer_missed = { IsValid = valid, bIsActive = true, IsBustedPlayer = false }
        cheer_act_hook.pre(hctx(cheer_missed))
        fake_now = 1326.0 -- past 25s fallback, but Cheer is still bIsActive==true!
        ex:tick_deferred()
        check(ex.pending_cheer.settled == false and W.coins == 100,
            "U4b: fallback MUST NOT settle while Cheer ability is still bIsActive==true")
        cheer_missed.bIsActive = false -- Cheer ended natively without firing K2_OnEndAbility
        fake_now = 1329.0
        ex:tick_deferred()
        check(ex.pending_cheer.settled == true and W.coins == 300,
            "U4b: missed-callback fallback settles cleanly once Cheer becomes inactive (+200)")

        -- Stale glass-deselect callback from Match 2 MUST NOT deselect a glass selected in Match 3!
        queued_gt = {}
        fresh_table("player_turn")
        g2.SelectedBy = bartender
        local gp_stale = { v = g2, get = function(s) return s.v end, set = function(s, x) s.v = x end }
        fam_sel_hook.pre(hctx({ IsValid = valid }), gp_stale)
        -- Transition to Match 3 where player selects g2
        ex:on_match_ended("u4_m3")
        fresh_table("player_turn")
        g2.SelectedBy = player
        for _, fn in ipairs(queued_gt) do pcall(fn) end
        check(g2.SelectedBy == player, "U4: stale glass-deselect from old match MUST NOT undo glass in new match")

        -- Stale rematch callback scheduled before match exit MUST NOT fire after rematch cancelled/disabled
        ipc.pure_battle_mode = true
        ex.last_rematch_clock = -100.0
        ex.pure_battle_rematch_pending = false
        local rematch_calls = 0
        local orig_exec_rm = ex.execute_pure_battle_rematch
        ex.execute_pure_battle_rematch = function(self_e, ...)
            rematch_calls = rematch_calls + 1
            return orig_exec_rm(self_e, ...)
        end
        ex:schedule_pure_battle_rematch("stale_test", 500)
        ex:on_left_match() -- leaves match before rematch fires
        fake_now = 1010.0
        ex:tick_deferred()
        check(rematch_calls == 0, "U4: stale rematch timer MUST NOT fire after leaving match")
        ex.execute_pure_battle_rematch = orig_exec_rm
        ipc.pure_battle_mode = false

        os.clock, _G.LoopInGameThreadWithDelay, _G.ExecuteInGameThread = orig_clock, orig_loop, orig_exec_gt
    end

    -- U5: Batch A main-loop isolation under injected media/UI error + media validity + insufficient match state refusal
    do
        local orig_clock, orig_find_all = os.clock, _G.FindAllOf
        local fake_now = 2000.0
        os.clock = function() return fake_now end
        -- 1. Inject throwing media player in tick_skill_screen -> MUST clean up without aborting tick_deferred
        local removed_widgets = 0
        local bad_widget = {
            IsValid = valid,
            IsInViewport = function() return true end,
            RemoveFromParent = function() removed_widgets = removed_widgets + 1 end,
        }
        local throwing_player = {
            IsValid = valid,
            IsPlaying = function() error("injected media player crash") end,
            IsPreparing = function() return false end,
            IsBuffering = function() return false end,
            IsPaused = function() return false end,
        }
        ex.skill_screen = { player = throwing_player, widget = bad_widget, started_at = fake_now }
        local ok_td, err_td = pcall(function() ex:tick_deferred() end)
        check(ok_td == true, "U5: tick_deferred MUST isolate media error: " .. tostring(err_td))
        check(ex.skill_screen == nil and removed_widgets == 1, "U5: failed media presentation cleaned up")

        -- 2. Normal playback / pause / buffering MUST NOT be forcibly skipped
        for _, mode in ipairs({ "playing", "paused", "buffering", "preparing" }) do
            local normal_widget = { IsValid = valid, IsInViewport = function() return true end, RemoveFromParent = function() removed_widgets = removed_widgets + 1 end }
            local normal_player = {
                IsValid = valid,
                IsPlaying = function() return mode == "playing" end,
                IsPaused = function() return mode == "paused" end,
                IsBuffering = function() return mode == "buffering" end,
                IsPreparing = function() return mode == "preparing" end,
            }
            ex.skill_screen = { player = normal_player, widget = normal_widget, started_at = fake_now }
            fake_now = fake_now + 5.0
            ex:tick_deferred()
            check(ex.skill_screen ~= nil, "U5: normal " .. mode .. " MUST NOT be forcibly skipped")
        end
        ex.skill_screen = nil

        -- 3. Pre-first-frame failure & invalidated player & missing end callback cleanup
        local dead_player = { IsValid = function() return false end }
        ex.skill_screen = { player = dead_player, widget = bad_widget, started_at = fake_now }
        ex:tick_deferred()
        check(ex.skill_screen == nil, "U5: invalidated media player cleaned up immediately")

        local stalled_player = {
            IsValid = valid,
            IsPlaying = function() return false end,
            IsPreparing = function() return false end,
            IsBuffering = function() return false end,
            IsPaused = function() return false end,
        }
        ex.skill_screen = { player = stalled_player, widget = bad_widget, started_at = fake_now }
        ex:tick_deferred()
        fake_now = fake_now + 3.0
        ex:tick_deferred()
        check(ex.skill_screen == nil, "U5: pre-first-frame stalled media cleaned up after grace window")

        -- 4. Refuse side-effecting command with explicit reason when match state is insufficient
        fresh_table("player_turn")
        local orig_in_game = main_game.IsInGamePhase
        main_game.IsInGamePhase = function() return false end
        local ok_ref, code_ref, msg_ref = cmd("player", "select_glass", { glass_index = 0 }, ex.decision_id)
        check(ok_ref == false and code_ref == "MATCH_STATE_INSUFFICIENT" and type(msg_ref) == "string" and #msg_ref > 0,
            "U5: insufficient match state refuses side-effecting select_glass: " .. tostring(code_ref))
        -- Status/chat query (say_dialogue) still works!
        local ok_chat = cmd("player", "say_dialogue", { text = "still responsive" })
        check(ok_chat == true, "U5: say_dialogue still works when match state insufficient")
        main_game.IsInGamePhase = orig_in_game

        -- U5b: UE4SS exposes UFunctions as callable objects. The native RunSkill widget
        -- owns the end callback, so detaching it mid-clip can strand the next decision.
        do
            fresh_table("player_turn")
            local ability, old_id = ex.active_abilities.select_trick_card, ex.decision_id
            ex:set_phase("round_settlement")
            ex.trick_movie = { ability = ability, recover_after = fake_now + 1.6 }
            local media = { IsValid = valid }
            local mounted, removed = true, 0
            local widget = {
                IsValid = valid, MediaPlayer = media,
                IsInViewport = function() return mounted end,
                RemoveFromParent = function() removed = removed + 1; mounted = false end,
            }
            _G.FindAllOf = function(cls)
                if cls == "WB_MainGame_RunSkill_C" then return { widget } end
                return orig_find_all(cls)
            end
            for _, name in ipairs({ "IsPlaying", "IsPreparing", "IsBuffering", "IsPaused" }) do
                media[name] = setmetatable({}, { __call = function(_, receiver)
                    assert(receiver == media, "UFunction needs its MediaPlayer receiver")
                    if media.fail then error("transient media query failure") end
                    return media.mode == name
                end })
            end
            u_reg["/Script/MediaAssets.MediaPlayer:OpenSource"].pre(hctx(media), hctx(asset("T_PLAYER_CHECK_A")))
            for _, mode in ipairs({ "IsPreparing", "IsBuffering", "IsPlaying", "IsPaused" }) do
                media.mode = mode
                ex:tick_deferred()
                fake_now = fake_now + 2.0 -- beyond the 1.5 s first-frame watchdog
                ex:tick_deferred()
                check(ex.skill_screen and not ex.skill_screen.probe_warned and not ex.skill_screen.idle_since
                    and removed == 0 and ex.phase == "round_settlement",
                    "U5b: callable " .. mode .. " must keep the native movie and its callback alive")
            end
            check(ex.skill_screen and ex.skill_screen.played, "U5b: callable IsPlaying detected first frame")
            media.mode, media.fail = "IsPlaying", true
            ex:tick_deferred()
            check(ex.skill_screen and removed == 0, "U5b: transient probe error must not detach a live widget")
            media.fail = false
            ex:tick_deferred()
            check(ex.trick_movie and ex.decision_id == nil, "U5b: no decision before native completion")
            media.mode = nil
            u_reg[states_cfg.select_trick_card .. ":On End Skill Item Movie"].pre(hctx(ability))
            ex:tick_deferred()
            check(ex.trick_movie and ex.trick_movie.finished and ex.skill_screen and removed == 0
                and ex.decision_id == nil, "U5b: early end callback must wait for RunSkill to leave the viewport")
            mounted = false
            ex:tick_deferred()
            check(not ex.skill_screen and not ex.trick_movie and ex.phase == "player_turn"
                and ex.decision_id and ex.decision_id ~= old_id,
                "U5b: native end and widget departure unlock a fresh player decision")
            local resumed = ex.decision_id
            ex:tick_deferred()
            check(ex.decision_id == resumed, "U5b: movie completion must not publish a second decision")
        end

        -- U5c: backing out of an interrupted movie can restore the native hand
        -- before the reloaded Lua bridge has registered the ability's start hook.
        do
            local mounted, visible, animating = true, true, false
            local hand = {
                IsValid = valid,
                IsInViewport = function() return mounted end,
                IsVisible = function() return visible end,
                WB_Common_Frame = { IsValid = valid, IsAnyAnimationPlaying = function() return animating end },
            }
            local ability = { IsValid = valid, bIsActive = true, ["WB Cards"] = hand }
            _G.FindAllOf = function(cls)
                if cls == "GA_MainGameState_SelectTrickCard_C" then return { ability } end
                return orig_find_all(cls)
            end
            local function reload_hand()
                local bridge = require("action_executor").new(config, ipc, reader, ui)
                local state = { game = { in_match = true, round_number = 2, turn_number = 1 } }
                bridge:update_latest_state(state, {})
                bridge:update_latest_state(state, {})
                return bridge
            end
            mounted = false
            check(reload_hand().decision_id == nil, "U5c: no input for an unmounted hand")
            mounted, visible = true, false
            check(reload_hand().decision_id == nil, "U5c: no input for a hidden hand")
            visible, animating = true, true
            check(reload_hand().decision_id == nil, "U5c: no input during the hand animation")
            animating, ability.bIsActive = false, false
            check(reload_hand().decision_id == nil, "U5c: no input for an inactive ability")
            ability.bIsActive = true
            local resumed = reload_hand()
            check(resumed.phase == "player_turn" and resumed.active_abilities.select_trick_card == ability
                and resumed.decision_counter == 1, "U5c: reattach to a visible, settled hand exactly once")
        end

        -- U5d: a failed query is neither a stop signal nor permission to replay a card.
        for _, ends_turn in ipairs({ false, true }) do
            fresh_table("player_turn")
            local ability, old_id = ex.active_abilities.select_trick_card, ex.decision_id
            local old_hand = W.hand
            W.hand = { ends_turn and w.pukey_card or check_card }
            ability.OnSelected_Card = function() end
            check(ex:execute_play_trick_card(0) and ex.trick_movie and ex.phase == "round_settlement",
                "U5d: native card starts a tracked movie")
            W.hand = old_hand
            local failing, mounted, removed = true, true, 0
            local media = { IsValid = valid, IsPlaying = function()
                if failing then error("persistent media query failure") end
                return true
            end }
            local widget = { IsValid = valid, IsInViewport = function() return mounted end,
                RemoveFromParent = function() removed = removed + 1 end }
            ex.skill_screen = { player = media, widget = widget, started_at = fake_now, played = true }
            local function faults()
                local count, last = 0, nil
                for _, event in ipairs(ipc.pending_events) do
                    if event.type == "trick_movie_probe_timeout" then count, last = count + 1, event end
                end
                return count, last
            end
            local before = faults()
            ex:tick_deferred()
            fake_now, failing = fake_now + 10, false
            ex:tick_deferred()
            failing = true
            ex:tick_deferred()
            fake_now = fake_now + 14
            ex:tick_deferred()
            check(faults() == before, "U5d: successful probe resets the failure interval")
            for _, advance in ipairs({ 1, 20 }) do
                fake_now = fake_now + advance
                ex:tick_deferred()
                local count, fault = faults()
                check(count == before + 1 and fault.visibility == "player" and fault.data.elapsed_seconds == 15,
                    "U5d: one player-only fault for sustained failure")
                check(removed == 0 and ex.skill_screen and ex.trick_movie and not ex.trick_movie.finished
                    and not ex:get_runtime_context().decision_id, "U5d: timeout must not advance native play")
            end
            mounted = false
            local finish = u_reg[states_cfg.select_trick_card .. ":On End Skill Item Movie"].pre
            finish(hctx(ability))
            ex:tick_deferred()
            local resumed = ex.decision_id
            finish(hctx(ability))
            ex:tick_deferred()
            if ends_turn then
                check(not resumed and not ex.decision_id, "U5d: late end cannot reopen a turn-ending card")
                u_reg[states_cfg.select_trick_card .. ":K2_OnEndAbility"].pre(hctx(ability))
                check(not ex.trick_movie and not ex.decision_id, "U5d: native handoff retires the movie")
            else
                check(resumed and resumed ~= old_id and ex.decision_id == resumed and ex.phase == "player_turn"
                    and not ex.trick_movie and not ex.skill_screen, "U5d: late completion resumes exactly once")
            end
        end

        os.clock, _G.FindAllOf = orig_clock, orig_find_all
    end

    R.ui_events = UI.events
    R.coin_log = W.coin_log
    return R
end
"""

def build_world(lua, ipc_dir_posix: str):
    """Fake world + real Lua bridge inside a prepared lupa runtime, IPC files rooted at ipc_dir_posix."""
    return lua.eval(LUA_FAKE_WORLD)(ipc_dir_posix)



def _fail(errors: list[str], label: str) -> None:
    errors.append(label)


def run_integration_suite(lua) -> list[str]:
    """Runs the Lua scenario on a prepared lupa LuaRuntime (package.path already set). Returns error strings."""
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="tipsy_dir_ipc_") as tmp:
        tmp_dir = Path(tmp)
        now = time.time()
        control = {
            "protocol_version": "1.2",
            "server_session_id": "srv_dirtest",
            "updated_at": now,
            "debug": {"omniscient": False},
            "seats": {
                # the default control file shape: Player AI off until opted in; Goddess claimed
                "player": {"claimed": False, "client_id": None, "heartbeat_at": 0, "ttl_seconds": 10.0},
                "goddess": {"claimed": True, "client_id": "g1", "heartbeat_at": now, "ttl_seconds": 600.0},
            },
        }
        (tmp_dir / "control.json").write_text(json.dumps(control), encoding="utf-8")
        world = build_world(lua, str(tmp_dir).replace("\\", "/"))
        result = lua.eval(LUA_INTEGRATION_BODY)(world)

        for err in result.errors.values():
            errors.append(f"directive integration: {err}")

        state_files = sorted(tmp_dir.glob("state_*.json"))
        if not state_files:
            errors.append("directive integration: the bridge wrote no state file")
            return errors
        try:
            from mcp_server.protocol import RawStateSnapshot  # deferred: needs pydantic on the path

            # the exact file the MCP server's data_loader picks up
            parsed = RawStateSnapshot.model_validate(json.loads(state_files[-1].read_text(encoding="utf-8")))
            if not parsed.directives or parsed.directives.enabled is not True:
                _fail(errors, "RawStateSnapshot.directives must parse with enabled=true")
            if parsed.goddess.rule_gauge is None or parsed.goddess.rule_gauge.value != 1 \
                    or parsed.goddess.rule_gauge.max != 3:
                _fail(errors, f"RawStateSnapshot.goddess.rule_gauge must parse to 1/3, got {parsed.goddess.rule_gauge}")
            player_tools = {entry.get("tool") for entry in parsed.legal_actions.player}
            if "offer_deal" not in player_tools:
                _fail(errors, "RawStateSnapshot.legal_actions.player must carry the offer_deal token")
        except ImportError:
            pass

    # Batch A Main-Loop Isolation test on real main.lua: inject throwing UI/media error across 6 consecutive ticks
    with tempfile.TemporaryDirectory(prefix="tipsy_main_iso_") as tmp2:
        tmp2_dir = Path(tmp2)
        now2 = time.time()
        ctrl2 = {
            "protocol_version": "1.2",
            "server_session_id": "srv_main_iso",
            "updated_at": now2,
            "debug": {"omniscient": False},
            "seats": {
                "player": {"claimed": True, "client_id": "p1", "heartbeat_at": now2, "ttl_seconds": 600.0},
                "goddess": {"claimed": True, "client_id": "g1", "heartbeat_at": now2, "ttl_seconds": 600.0},
            },
        }
        (tmp2_dir / "control.json").write_text(json.dumps(ctrl2), encoding="utf-8")
        for seq_i in range(1, 7):
            cmd_payload = {
                "protocol_version": "1.2",
                "cmd_id": f"cmd_iso_{seq_i}",
                "server_session_id": "srv_main_iso",
                "seat": "player",
                "seq": seq_i,
                "sent_at": now2 + seq_i,
                "decision_id": None,
                "action": "say_dialogue",
                "params": {"text": f"ping {seq_i}"},
            }
            (tmp2_dir / f"cmd_srv_main_iso_player_{seq_i:08d}.json").write_text(
                json.dumps(cmd_payload), encoding="utf-8"
            )
        lua_main_iso = r"""
        function(ipc_dir_posix)
            local errs = {}
            local function check(cond, msg) if not cond then errs[#errs + 1] = msg end end
            _G.TIPSY_MCP_NO_AUTOSTART = true
            package.loaded["main"] = nil
            local config = require("config")
            config.ipc.dir = ipc_dir_posix
            local main_mod = require("main")
            -- Inject persistent recoverable errors in BOTH ui:tick_game_thread and media playback
            local ui_throws = 0
            main_mod.ui.tick_game_thread = function()
                ui_throws = ui_throws + 1
                error("injected UI presentation error #" .. tostring(ui_throws))
            end
            main_mod.ui.show_dialogue = function() return true, "ok" end
            local media_throws = 0
            main_mod.executor.skill_screen = {
                player = {
                    IsValid = function() return true end,
                    IsPlaying = function() media_throws = media_throws + 1; error("injected media tick error") end,
                },
                widget = { IsValid = function() return true end, IsInViewport = function() return true end, RemoveFromParent = function() end },
                started_at = os.clock(),
            }
            local total_acked = 0
            local orig_push_ack = main_mod.ipc.push_ack
            main_mod.ipc.push_ack = function(self_i, ...)
                total_acked = total_acked + 1
                return orig_push_ack(self_i, ...)
            end
            for i = 1, 6 do
                local ok_t, err_t = pcall(main_mod.run_tick)
                check(ok_t == true, "main.run_tick #" .. i .. " threw: " .. tostring(err_t))
                main_mod.ipc:mark_dirty()
            end
            check(ui_throws == 6, "ui error injected on all 6 ticks, got " .. tostring(ui_throws))
            check(total_acked == 6, "main loop MUST still drain & ACK all 6 commands despite UI/media errors, got " .. tostring(total_acked))
            check(main_mod.ipc.state_seq >= 6, "main loop MUST still publish snapshots on all 6 ticks, got state_seq=" .. tostring(main_mod.ipc.state_seq))
            check(main_mod.ipc.server_session_id == "srv_main_iso", "main loop MUST still poll control.json")
            package.loaded["main"] = nil
            return errs
        end
        """
        iso_errs = lua.eval(lua_main_iso)(str(tmp2_dir).replace("\\", "/"))
        for err in iso_errs.values():
            errors.append(f"main loop isolation: {err}")

    if errors:
        return errors
    print("[PASS] Directive integration suite (6 IPC commands + contract error codes, goddess_first end to end, "
          "force_glass 30% cap, kiss_sync write-back, no_drink_taunt side effects, dare kept/forced/card-cancel/"
          "deal-triggered + refunds, dialogue deals, 加浓 floor, 查验 reveal gating, 改签 refund 60%, "
          "BOARD_STATE_UNSETTLED, snapshot directives + rule_gauge, the registered hook closures) verified.")
    return []


def main() -> int:
    errors: list[str] = []
    try:
        from lupa.lua54 import LuaRuntime  # type: ignore
    except ImportError:
        print("[SKIP] lupa not installed; Lua integration suite not run "
              "(use: uv run --locked --extra dev python <this file>).")
        return 0

    lua = LuaRuntime(unpack_returned_tuples=True)
    lua.execute(f'package.path = "{str(SCRIPTS_DIR).replace(chr(92), "/")}/?.lua;" .. package.path')
    lua.execute("_G.TIPSY_MCP_NO_AUTOSTART = true")
    errors.extend(run_integration_suite(lua))

    for err in errors:
        print(f"[FAIL] {err}")
    if errors:
        print(f"[ERROR] {len(errors)} directive integration check(s) FAILED.")
        return 1
    print("[OK] All directive-integration (P3) checks PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
