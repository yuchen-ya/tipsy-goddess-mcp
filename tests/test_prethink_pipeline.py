"""Comprehensive tests for the 3-stage AI pre-thinking latency speedup pipeline
and #6/#8 E-key / Pure Battle isolation fixes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from lupa.lua54 import LuaRuntime

from mcp_server.config import AppConfig, GameSection, IPCSection
from mcp_server.fog_of_war import project_state_for_seat
from mcp_server.ipc_bridge import IPCBridge
from mcp_server.protocol import RawStateSnapshot

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "ue4ss_mod" / "TipsyGoddessMCP" / "Scripts"


_LUA_HARNESS = r"""
return function(scripts_dir, ipc_dir)
    package.path = scripts_dir .. "/?.lua;" .. package.path

    local hooks = {}
    local function make_param(val)
        local box = { _v = val }
        function box:get() return self._v end
        function box:set(v) self._v = v end
        return box
    end

    _G.RegisterHook = function(target, pre, post)
        hooks[target] = { pre = pre, post = post }
    end
    _G.StaticFindObject = function(path)
        return _G._MOCK_STATIC[path]
    end
    _G.LoadAsset = function(path)
        return _G._MOCK_STATIC[path]
    end
    _G.FindFirstOf = function(cls)
        return _G._MOCK_FIRST[cls]
    end
    _G.FindAllOf = function(cls)
        return _G._MOCK_ALL[cls] or {}
    end
    _G.FName = function(s)
        return { ToString = function() return tostring(s) end }
    end

    _G._MOCK_STATIC = {}
    _G._MOCK_FIRST = {}
    _G._MOCK_ALL = {}

    local function new_uobj(name, props)
        local o = props or {}
        o._valid = true
        o._addr = tostring(o)
        o._name = name or "UObj"
        function o:IsValid() return self._valid ~= false end
        function o:GetAddress() return self._addr end
        function o:GetFName() return { ToString = function() return self._name end } end
        function o:GetClass()
            local cname = self._class_name or self._name
            return {
                IsValid = function() return true end,
                GetFName = function() return { ToString = function() return cname end } end,
            }
        end
        return o
    end

    local function make_tarray(items)
        local arr = {}
        for i, v in ipairs(items or {}) do arr[i] = v end
        function arr:GetArrayNum() return #self end
        function arr:Empty()
            for i = #self, 1, -1 do self[i] = nil end
        end
        return arr
    end

    local function make_drink(id_num, abv, name, is_spec)
        return new_uobj(string.format("DA_Drink_%04d", id_num), {
            DrinkID = id_num,
            Alcohol = abv,
            DefaultAlcohol = abv,
            TP = 1,
            DrinkName = name or ("Drink_" .. id_num),
            bIsSpecial = is_spec == true,
        })
    end

    local function make_glass(idx, pos_x, drink, mult, opened)
        local g = new_uobj("BP_Glass_" .. idx, {
            _display_index = idx,
            _loc_x = pos_x,
            DrinkData = drink,
            SelectedBy = nil,
            IsSelected = false,
            bIsOpenedToPlayer = opened == true,
            bIsKnownToPlayer = opened == true,
            bIsKnownToBartender = false,
            bActorHiddenInGame = false,
            EffectToDrink = { Multiplier = mult or 1.0 },
        })
        function g:IsSelectedByDrinker() return self.SelectedBy ~= nil end
        function g:IsHidden() return self.bActorHiddenInGame == true end
        function g:K2_GetActorLocation() return { X = self._loc_x, Y = 0, Z = 0 } end
        function g:Select(selector)
            local ctx_p = make_param(self)
            local sel_p = make_param(selector)
            local hk = hooks["/Script/Bacchus.BCS_Glass:Select"]
            if hk and hk.pre then hk.pre(ctx_p, sel_p) end
            self.SelectedBy = sel_p:get()
            self.IsSelected = (self.SelectedBy ~= nil)
            if hk and hk.post then hk.post(ctx_p, sel_p) end
            return true
        end
        function g:Deselect()
            self.SelectedBy = nil
            self.IsSelected = false
        end
        function g:OpenToPlayer()
            self.bIsOpenedToPlayer = true
            self.bIsKnownToPlayer = true
        end
        function g:CloseFromPlayer()
            self.bIsOpenedToPlayer = false
        end
        return g
    end

    local function make_rule(num, req_pct, enabled, name)
        local id = string.format("DA_FamSkillItem_%04d", num)
        local r = new_uobj(id, {
            SkillItemID = num,
            ItemName = name or ("Rule_" .. num),
            RequiredFamAlcoholPercent = req_pct or 0,
            bIsEnabled = (enabled ~= false),
        })
        function r:IsAppearConditionMet() return true end
        _G._MOCK_STATIC[string.format("/Game/Bacchus/Gameplay/MainGame/SkillItem/FamSkill/%s.%s", id, id)] = r
        return r
    end

    local function make_status(alc, max_alc)
        local st = new_uobj("DrinkerStatus", {
            AlcoholCurrent = alc or 0,
            AlcoholMax = max_alc or 100,
            DefaultAlcoholMax = max_alc or 100,
            AlcoholState = 0,
            bBusted = false,
            DrinkResultEffects = make_tarray({}),
            _last_drinks = make_tarray({}),
        })
        function st:SetCurrentAlcohol(v) self.AlcoholCurrent = v; return true end
        function st:AddCurrentAlcohol(d) self.AlcoholCurrent = self.AlcoholCurrent + d; return true end
        function st:PreviewAlcoholDelta() return 10 end
        function st:GetLastDrink() return self._last_drinks end
        function st:Reset() self.AlcoholCurrent = 0; self.bBusted = false end
        function st:Drink(drinks, effs)
            local hk = hooks["/Script/Bacchus.BCS_DrinkerStatusComponent:Drink"]
            local ctx_p = make_param(self)
            local dp = make_param(drinks or make_tarray({}))
            local ep = make_param(effs or make_tarray({}))
            if hk and hk.pre then hk.pre(ctx_p, dp, ep) end
            if hk and hk.post then hk.post(ctx_p, dp, ep) end
        end
        return st
    end

    local cfg = require("config")
    cfg.ipc.dir = ipc_dir
    cfg.logging.debug = false
    cfg.logging.trace_hooks = false

    local ipc_mod = require("ipc")
    local reader_mod = require("state_reader")
    local exec_mod = require("action_executor")

    local ui_calls = {
        peek_banners = {},
        dialogues = {},
        voices = {},
        directive_events = {},
        control_bar_refreshes = 0,
    }
    local mock_ui = {
        _launching_pure_battle_via_title = false,
        _launching_pure_battle_until = 0.0,
        show_peek_banner = function(self, win)
            ui_calls.peek_banners[#ui_calls.peek_banners + 1] = win
        end,
        show_dialogue = function(self, seat, text, emotion, va, vid, opts)
            ui_calls.dialogues[#ui_calls.dialogues + 1] = {
                seat = seat, text = text, emotion = emotion, voice_id = vid,
            }
            return true, "shown"
        end,
        play_voice = function(self, va, vid)
            ui_calls.voices[#ui_calls.voices + 1] = { voice_asset = va, voice_id = vid }
        end,
        on_directive_event = function(self, ev)
            ui_calls.directive_events[#ui_calls.directive_events + 1] = ev.type
        end,
        refresh_status_pill = function() end,
        refresh_control_bar = function()
            ui_calls.control_bar_refreshes = ui_calls.control_bar_refreshes + 1
        end,
        reset_for_scene_change = function() end,
        is_directive_movie_active = function() return false end,
    }

    local ipc_inst = ipc_mod.new(cfg)
    local reader_inst = reader_mod.new(cfg)
    local exec_inst = exec_mod.new(cfg, ipc_inst, reader_inst, mock_ui)
    ipc_inst.on_seat_lease_change = function(seat, active, reason)
        exec_inst:on_seat_lease_changed(seat, active, reason)
    end

    -- Populate Blueprint classes so install_blueprint_ability_hooks registers every hook
    local assets = cfg.assets
    for _, p in pairs(assets.state_abilities) do _G._MOCK_STATIC[p] = new_uobj(p) end
    for _, p in pairs(assets.goddess_abilities) do _G._MOCK_STATIC[p] = new_uobj(p) end
    for _, p in pairs(assets.lifecycle_abilities) do _G._MOCK_STATIC[p] = new_uobj(p) end

    -- Build mock world
    local p_status = make_status(20, 100)
    local g_status = make_status(40, 100)
    local player_actor = new_uobj("BP_Player", { DrinkerStatus = p_status })
    local bartender_actor = new_uobj("BP_Bartender", { DrinkerStatus = g_status })
    function player_actor:Reset() end
    function bartender_actor:Reset() end

    local glasses = {
        make_glass(0, -100, make_drink(10, 1, "Hellmouth"), 1.0, false),
        make_glass(1, 0, make_drink(20, 5, "Hellquila"), 1.0, false),
        make_glass(2, 100, make_drink(40, 9, "Hellspirytus"), 1.0, false),
    }
    -- Native ABCS_GlassPlacementHandler::GetDisplayIndex returns +1 (left), 0 (center), -1 (right)
    local DISP_MAP = { [0] = 1, [1] = 0, [2] = -1 }
    local glass_handler = new_uobj("GlassPlacementHandler", {
        GlassesOnBoard = make_tarray(glasses),
    })
    function glass_handler:GetDisplayIndex(g) return DISP_MAP[g._display_index] or 0 end
    function glass_handler:GetGlassByDisplayIndex(d)
        if d == 1 then return glasses[1] end
        if d == 0 then return glasses[2] end
        if d == -1 then return glasses[3] end
        return nil
    end
    function glass_handler:Reset() end

    local rule_1 = make_rule(1, 0, true, "Double")
    local rule_2 = make_rule(2, 0, true, "Triple")
    local rule_3 = make_rule(3, 0, true, "Rule3")
    local rule_5_disabled = make_rule(5, 0, false, "Disabled5")
    local rule_14_high_stage = make_rule(14, 70, true, "LastCall")

    local asc = new_uobj("MainGameASC", { reactivated = {} })
    function asc:TryActivateAbilityByClass(cls)
        self.reactivated[#self.reactivated + 1] = cls._name
        return true
    end
    function asc:K2_GiveAbilityAndActivateOnce(cls)
        self.reactivated[#self.reactivated + 1] = cls._name
        return { valid = true }
    end

    local main_game = new_uobj("BCS_MainGameSubsystem", {
        Player = player_actor,
        Bartender = bartender_actor,
        GlassPlacementHandler = glass_handler,
        MainGameRule = new_uobj("MainGameRule", {
            FamSkillItemDataAssets = make_tarray({ rule_1, rule_2, rule_3, rule_5_disabled, rule_14_high_stage }),
        }),
        CurrentFamSkills = make_tarray({}),
        CurrentFamSkill = nil,
        LastSuggestedFamSkill = nil,
        PendingNextFamSkill = nil,
        FamRuleGauge = 1,
        CurrentTurn = 2,
        DrinkDeck = make_tarray({ glasses[1].DrinkData, glasses[2].DrinkData, glasses[3].DrinkData }),
        _in_game = true,
        _round = 1,
    })
    function main_game:IsInGamePhase() return self._in_game end
    function main_game:GetCurrentRoundNumber() return self._round end
    function main_game:GetFamRuleGauge() return self.FamRuleGauge end
    function main_game:GetFamRuleGaugeMax() return 3 end
    function main_game:IsFamRuleGaugeFull() return self.FamRuleGauge >= 3 end
    function main_game:AddFamRuleGauge(d) self.FamRuleGauge = math.min(3, self.FamRuleGauge + d) end
    function main_game:GetCurrentFamSkills() return self.CurrentFamSkills end
    function main_game:GetAbilitySystemComponent() return asc end
    function main_game:GetRerollCost(c) return (c or 0) * 40 end
    function main_game:GetFreeChangeCountPerTurn() return 1 end
    function main_game:GetFamRuleChangeCost() return 100 end
    function main_game:GetCoinChangeFamRuleCost(k) return 100 * ((k or 0) + 1) end
    function main_game:GetTrickUseCoinCost() return 0 end

    local save_data = new_uobj("SaveData", {
        Difficulty = 0,
        GameLevel = 2,
        ClearRoundIndex = 1,
        LevelWinCount = 1,
        PlayerLevel = 5,
        TotalXP = 120,
        Coins = 80,
        LP = 3,
        AlcoholMax = 25,
        PersistentAlcoholMaxBonus = 0,
        RunAlcoholConsumed = 10,
        CurrentSkillItemIDs = make_tarray({ 1, 2 }),
        SearchState = { bInProgress = true, bWin = true, RemainingSearchCount = 2 },
        bFamInRoom = true,
        bHasWonAgainstFam = true,
        LastBattleSnapshot = { bValid = true, GameLevel = 2, Coins = 80 },
        RetryFromSearchSnapshot = { bValid = true, RoundIndex = 1 },
    })
    local normal_save = new_uobj("NormalSaveData", {
        Difficulty = 0,
        GameLevel = 2,
        ClearRoundIndex = 1,
        LevelWinCount = 1,
        PlayerLevel = 5,
        TotalXP = 120,
        Coins = 80,
        LP = 3,
        AlcoholMax = 25,
        PersistentAlcoholMaxBonus = 0,
        RunAlcoholConsumed = 10,
        CurrentSkillItemIDs = make_tarray({ 1, 2 }),
        SearchState = { bInProgress = true, bWin = true, RemainingSearchCount = 2 },
        bFamInRoom = true,
        bHasWonAgainstFam = true,
        LastBattleSnapshot = { bValid = true, GameLevel = 2, Coins = 80 },
        RetryFromSearchSnapshot = { bValid = true, RoundIndex = 1 },
    })
    local progress = new_uobj("BCS_PlayerProgressSubsystem", {
        CurrentLP = 3,
        CurrentMaxLP = 3,
        CurrentCoins = 80,
        CurrentAlcoholMax = 25,
        BaseHandLimit = 4,
        PersistentAlcoholMaxBonus = 0,
        CurrentPlayerLevel = 5,
        CurrentTotalXP = 120,
        CurrentGameLevel = 2,
        CurrentRound = 1,
        ClearedRound = 1,
        CurrentLevelWinCount = 1,
        InitialActiveTrickCount = 2,
        CurrentRunAlcoholConsumed = 10,
        Difficulty = 0,
        SaveData = save_data,
        NormalSaveData = normal_save,
        _skills = make_tarray({}),
    })
    function progress:GetLP() return self.CurrentLP end
    function progress:GetMaxLP() return self.CurrentMaxLP end
    function progress:SetLP(v) self.CurrentLP = v end
    function progress:GetCoin() return self.CurrentCoins end
    function progress:SetCoin(v) self.CurrentCoins = v end
    function progress:AddCoin(d) self.CurrentCoins = self.CurrentCoins + d end
    function progress:GetAlcoholMax() return self.CurrentAlcoholMax end
    function progress:GetHandLimit() return self.BaseHandLimit end
    function progress:GetCurrentSkillItems() return self._skills end
    function progress:ClearCurrentSkillItems() self._skills:Empty() end
    function progress:GetCurrentGameLevel() return self.CurrentGameLevel end
    function progress:SetCurrentGameLevel(v) self.CurrentGameLevel = v; return true end
    function progress:GetCurrentRoundIndex() return self.CurrentRound end
    function progress:SetCurrentRoundIndex(v) self.CurrentRound = v end
    function progress:GetClearedRoundIndex() return self.ClearedRound end
    function progress:SetClearedRoundIndex(v) self.ClearedRound = v end
    function progress:GetCurrentLevelWinCount() return self.CurrentLevelWinCount end
    function progress:SetCurrentLevelWinCount(v) self.CurrentLevelWinCount = v end
    function progress:GetPlayerLevel() return self.CurrentPlayerLevel end
    function progress:SetPlayerLevel(v) self.CurrentPlayerLevel = v end
    function progress:GetRawTotalXP() return self.CurrentTotalXP end
    function progress:GetDifficulty() return self.Difficulty end
    function progress:GetSkillRank() return 0 end
    function progress:SetSkillRank() end
    function progress:IsDrinkUnlocked() return true end
    function progress:UnlockDrink() return true end
    function progress:LockDrink() return true end
    function progress:HandleSoulModifiersChanged() end
    function progress:RefreshEffectiveAlcoholMax() end
    function progress:RestoreCurrentSkillItemsFromSaveData() end
    function progress:IsSaving() return false end

    local search_sub = new_uobj("BCS_SearchModeSubsystem", {
        _in_search = false,
        pending_fade_out = false,
    })
    function search_sub:IsInGamePhase() return self._in_search end
    -- On Continue the full exit sequence queues a held fade and leaves search
    -- active for longer than the rematch delay. Ending just the phase is synchronous.
    function search_sub:ForceEndSearch() self.pending_fade_out = true end
    function search_sub:EndGamePhase() self._in_search = false end

    _G._MOCK_FIRST["BCS_MainGameSubsystem"] = main_game
    _G._MOCK_FIRST["BCS_PlayerProgressSubsystem"] = progress
    _G._MOCK_FIRST["BCS_SearchModeSubsystem"] = search_sub
    _G._MOCK_FIRST["BCS_MainGameDirector"] = new_uobj("BCS_MainGameDirector")

    exec_inst:install_hooks()

    -- Activate Goddess MCP seat (Hell Mode by default)
    ipc_inst.last_control_fresh_clock = os.clock()
    ipc_inst.seat_leases.goddess = { claimed = true, last_heartbeat_clock = os.clock(), ttl_seconds = 60.0, effective_mcp = true }
    ipc_inst.seat_leases.player = { claimed = true, last_heartbeat_clock = os.clock(), ttl_seconds = 60.0, effective_mcp = true }
    ipc_inst.paused_seats.player = false
    ipc_inst.paused_seats.goddess = false
    ipc_inst.goddess_can_peek = true
    ipc_inst:reconcile_seat_leases("test_init")
    exec_inst:refresh_directive_mode()

    local json_mod = require("json")

    local env = {
        hooks = hooks,
        ipc = ipc_inst,
        reader = reader_inst,
        exec = exec_inst,
        ui = mock_ui,
        ui_calls = ui_calls,
        main_game = main_game,
        progress = progress,
        search_sub = search_sub,
        glasses = glasses,
        player = player_actor,
        bartender = bartender_actor,
        p_status = p_status,
        g_status = g_status,
        asc = asc,
        rules = { r1 = rule_1, r2 = rule_2, r3 = rule_3, r5 = rule_5_disabled, r14 = rule_14_high_stage },
        new_uobj = new_uobj,
        make_param = make_param,
        make_tarray = make_tarray,
        make_glass = make_glass,
        make_drink = make_drink,
        fire_hook = function(target, ctx_obj, p1, p2)
            local hk = hooks[target]
            assert(hk ~= nil, "Hook not registered: " .. tostring(target))
            local ctx_p = make_param(ctx_obj)
            local a1 = p1 ~= nil and make_param(p1) or nil
            local a2 = p2 ~= nil and make_param(p2) or nil
            if hk.pre then hk.pre(ctx_p, a1, a2) end
            if hk.post then hk.post(ctx_p, a1, a2) end
            return a1 and a1:get() or nil
        end,
        build_snapshot_json = function(omniscient)
            local body, _, handles = reader_inst:read_snapshot(exec_inst:get_runtime_context(), omniscient == true)
            exec_inst:update_latest_state(body, handles)
            local ok_e, path = ipc_inst:emit_state(body)
            assert(ok_e and type(path) == "string", "emit_state failed: " .. tostring(path))
            local fh = assert(io.open(path, "rb"))
            local raw = fh:read("*a")
            fh:close()
            return raw
        end,
        flush_deferred = function()
            for _, item in ipairs(exec_inst.deferred_tasks or {}) do
                item.due = 0
            end
            exec_inst:tick_deferred()
        end,
        dispatch_cmd = function(seat, cmd)
            local before = #ipc_inst.pending_acks
            exec_inst:handle_command(seat, cmd)
            local ack = ipc_inst.pending_acks[#ipc_inst.pending_acks]
            if #ipc_inst.pending_acks == before then return nil end
            return ack
        end,
        reset_glasses = function()
            for _, g in ipairs(glasses) do
                g.SelectedBy = nil
                g.IsSelected = false
                g.bIsOpenedToPlayer = false
                g.bIsKnownToPlayer = false
                g.bActorHiddenInGame = false
                g.EffectToDrink = { Multiplier = 1.0 }
            end
        end,
    }
    return env
end
"""


def _to_lua(lua: LuaRuntime, obj: Any) -> Any:
    if isinstance(obj, dict):
        return lua.table_from({k: _to_lua(lua, v) for k, v in obj.items()})
    if isinstance(obj, list):
        return lua.table_from([_to_lua(lua, v) for v in obj])
    return obj


def _make_lua_env(tmp_path: Path) -> Any:
    ipc_dir = tmp_path / "ipc"
    ipc_dir.mkdir(parents=True, exist_ok=True)
    lua = LuaRuntime(unpack_returned_tuples=True)
    factory = lua.execute(_LUA_HARNESS)
    env = factory(str(SCRIPTS_DIR).replace("\\", "/"), str(ipc_dir).replace("\\", "/"))
    raw_dispatch = env.dispatch_cmd
    raw_uobj = env.new_uobj
    raw_tarray = env.make_tarray
    env._lua = lua
    env.lt = lambda obj: _to_lua(lua, obj)
    env.dispatch_cmd = lambda seat, cmd: raw_dispatch(seat, _to_lua(lua, cmd))
    env.new_uobj = lambda name, props=None: raw_uobj(name, _to_lua(lua, props) if props is not None else None)
    env.make_tarray = lambda items=None: raw_tarray(_to_lua(lua, items) if items is not None else None)
    return env


def _snap(env: Any, omniscient: bool = False) -> RawStateSnapshot:
    raw = env.build_snapshot_json(omniscient)
    return RawStateSnapshot.model_validate_json(raw)


# ============================================================================
# Stage 1: Early goddess_shuffle_window + Deferred Visuals
# ============================================================================


def test_stage1_early_shuffle_window_and_deferred_visuals(tmp_path: Path) -> None:
    env = _make_lua_env(tmp_path)
    life = env.exec.cfg.assets.lifecycle_abilities
    states = env.exec.cfg.assets.state_abilities

    env.exec.on_new_deal(env.exec)
    shuffle_ab = env.new_uobj("ShuffleAb", {"bIsActive": True})
    env.fire_hook(life.shuffle_drinks + ":K2_ActivateAbility", shuffle_ab)

    # Window opens immediately at shuffle start; visuals stay deferred
    ow = env.exec.goddess_optional_window
    assert ow is not None and ow.open is True and ow.can_peek is True
    assert env.exec.shuffle_visuals_deferred is True
    assert env.exec.get_directives_view(env.exec).phase == "round_settlement"

    # Goddess calls peek() + push_glass() + say_dialogue(close_shuffle_window=true) DURING shuffle
    win_id = ow.window_id
    ack_peek = env.dispatch_cmd("goddess", {
        "cmd_id": "c1", "seq": 1, "action": "peek", "decision_id": win_id,
        "params": {"window": "shuffle"},
        "dialogue": {"text": "洗牌时偷看一眼。"},
    })
    assert ack_peek.status == "ok"
    assert env.exec.goddess_peeked_this_turn.shuffle is True
    assert env.exec.shuffle_peek_memory is not None

    ack_push = env.dispatch_cmd("goddess", {
        "cmd_id": "c2", "seq": 2, "action": "push_glass", "decision_id": win_id,
        "params": {"glass_index": 1},
        "dialogue": {"text": "这杯我敢留。"},
    })
    assert ack_push.status == "ok"
    assert env.exec.directives.dare.status == "active"

    ack_say = env.dispatch_cmd("goddess", {
        "cmd_id": "c3", "seq": 3, "action": "say_dialogue",
        "params": {"text": "选吧，亲爱的。", "close_shuffle_window": True},
    })
    assert ack_say.status == "ok"
    assert env.exec.goddess_optional_window.open is False

    # While shuffle animation is still running, ZERO visual UI calls fired and dare glow is hidden!
    assert len(env.ui_calls.peek_banners) == 0
    assert len(env.ui_calls.dialogues) == 0
    assert len(env.ui_calls.directive_events) == 0
    assert env.exec.get_directives_view(env.exec).phase == "round_settlement"

    # Shuffle animation finishes -> deferred visuals flush cleanly!
    shuffle_ab.bIsActive = False
    env.fire_hook(life.shuffle_drinks + ":K2_OnEndAbility", shuffle_ab)

    assert env.exec.shuffle_visuals_deferred is False
    assert list(env.ui_calls.peek_banners.values()) == ["shuffle"]
    assert list(env.ui_calls.directive_events.values()) == ["dare_pushed"]
    dlg_texts = [d.text for d in env.ui_calls.dialogues.values()]
    assert dlg_texts == ["洗牌时偷看一眼。", "这杯我敢留。", "选吧，亲爱的。"]

    # SelectTrickCard activates -> zero duplicate shuffle window, 0ms transition to player_turn!
    trick_ab = env.new_uobj("SelectTrickAb", {"bIsActive": True})
    env.fire_hook(states.select_trick_card + ":K2_ActivateAbility", trick_ab)
    env.flush_deferred()
    assert env.exec.phase == "player_turn"
    assert env.exec.goddess_optional_window.open is False
    assert env.exec.get_directives_view(env.exec).phase == "player_turn"


def test_shuffle_waits_for_three_stable_glasses_and_rechecks_at_peek(tmp_path: Path) -> None:
    env = _make_lua_env(tmp_path)
    env._lua.execute("LoopInGameThreadWithDelay = function() end")
    env.exec.on_new_deal(env.exec)
    handler = env.main_game.GlassPlacementHandler
    full = handler.GlassesOnBoard
    handler.GlassesOnBoard = env.make_tarray([env.glasses[1]])
    shuffle = env.exec.cfg.assets.lifecycle_abilities.shuffle_drinks
    env.fire_hook(shuffle + ":K2_ActivateAbility", env.new_uobj("Shuffle"))
    env.flush_deferred()
    assert env.exec.goddess_optional_window is None

    handler.GlassesOnBoard = full
    env.flush_deferred()
    assert env.exec.goddess_optional_window is None
    env.flush_deferred()
    window = env.exec.goddess_optional_window
    peek = {"action": "peek", "decision_id": window.window_id, "params": {"window": "shuffle"}}
    env.glasses[3].bActorHiddenInGame = True
    assert env.dispatch_cmd("goddess", peek).error_code == "BOARD_STATE_UNSETTLED"
    env.glasses[3].bActorHiddenInGame = False
    assert env.dispatch_cmd("goddess", peek).status == "ok"
    assert len(env.exec.shuffle_peek_memory.glasses) == 3
    assert env.exec.shuffle_peek_memory.turn == env.main_game.CurrentTurn


def test_stage1_shuffle_overlaps_player_input_until_glass_lock(tmp_path: Path) -> None:
    env = _make_lua_env(tmp_path)
    life = env.exec.cfg.assets.lifecycle_abilities
    states = env.exec.cfg.assets.state_abilities

    env.exec.on_new_deal(env.exec)
    shuffle_ab = env.new_uobj("ShuffleAb", {"bIsActive": True})
    env.fire_hook(life.shuffle_drinks + ":K2_ActivateAbility", shuffle_ab)
    early_win_id = env.exec.goddess_optional_window.window_id

    # Goddess is STILL thinking when Shuffle ends and SelectTrickCard activates
    shuffle_ab.bIsActive = False
    env.fire_hook(life.shuffle_drinks + ":K2_OnEndAbility", shuffle_ab)
    trick_ab = env.new_uobj("SelectTrickAb", {"bIsActive": True})
    env.fire_hook(states.select_trick_card + ":K2_ActivateAbility", trick_ab)
    env.flush_deferred()

    # Both seats can act on the same table without waiting for each other.
    assert env.exec.goddess_optional_window.open is True
    assert env.exec.goddess_optional_window.window_id == early_win_id
    assert env.exec.phase == "player_turn"
    assert env.exec.directive_phase(env.exec) == "player_turn"
    env.fire_hook(states.select_trick_card + ":K2_OnEndAbility", trick_ab)
    env.fire_hook(states.select_glass_player + ":K2_ActivateAbility", env.new_uobj("Picker"))
    assert env.exec.goddess_optional_window.open
    assert env.exec.phase == "player_select_glass"

    def act(action, seq, params):
        return env.dispatch_cmd("goddess", {
            "cmd_id": f"c_{seq}", "seq": seq, "action": action,
            "decision_id": early_win_id, "params": params,
        })

    assert act("peek", 1, {}).status == "ok"
    env.glasses[1].Select(env.glasses[1], env.player)
    assert not env.exec.goddess_optional_window.open
    assert act("push_glass", 2, {"glass_index": 1}).error_code == "WINDOW_CLOSED"


def test_quick_card_closes_peek_before_its_effect(tmp_path: Path) -> None:
    env = _make_lua_env(tmp_path)
    env.exec.on_new_deal(env.exec)
    state = env.exec.cfg.assets.state_abilities.select_trick_card
    trick = env.new_uobj("SelectTrickAb", {"bIsActive": True})
    env.fire_hook(state + ":K2_ActivateAbility", trick)
    env.flush_deferred()
    window = env.exec.goddess_optional_window
    assert window.open and env.exec.phase == "player_turn"
    env.fire_hook(state + ":OnSelected_Card", trick, env.new_uobj("Card"))
    assert not window.open
    ack = env.dispatch_cmd("goddess", {
        "cmd_id": "late_peek", "seq": 1, "action": "peek",
        "decision_id": window.window_id, "params": {},
    })
    assert ack.error_code == "WINDOW_CLOSED"


def test_stage1_blocked_by_no_peek_rule_turn_active_rule_and_non_hell(tmp_path: Path) -> None:
    env = _make_lua_env(tmp_path)
    life = env.exec.cfg.assets.lifecycle_abilities

    # 1. no_peek deal blocks early shuffle window
    env.exec.on_new_deal(env.exec)
    env.exec.directives.no_peek = True
    env.fire_hook(life.shuffle_drinks + ":K2_ActivateAbility", env.new_uobj("Sh1", {"bIsActive": True}))
    assert env.exec.goddess_optional_window is None

    # 2. rule_selection_turn blocks early shuffle window
    env.exec.on_new_deal(env.exec)
    env.exec.directives.no_peek = False
    env.exec.rule_selected_this_cycle = True
    env.fire_hook(life.shuffle_drinks + ":K2_ActivateAbility", env.new_uobj("Sh2", {"bIsActive": True}))
    assert env.exec.goddess_optional_window is None

    # 3. active Femme rule blocks early shuffle window
    env.exec.on_new_deal(env.exec)
    env.exec.rule_selected_this_cycle = False
    env.main_game.CurrentFamSkills = env.make_tarray([env.rules.r1])
    env.fire_hook(life.shuffle_drinks + ":K2_ActivateAbility", env.new_uobj("Sh3", {"bIsActive": True}))
    assert env.exec.goddess_optional_window is None

    # 4. Non-Hell mode (goddess_can_peek=false) blocks early shuffle window
    env.exec.on_new_deal(env.exec)
    env.main_game.CurrentFamSkills = env.make_tarray([])
    env.ipc.goddess_can_peek = False
    env.fire_hook(life.shuffle_drinks + ":K2_ActivateAbility", env.new_uobj("Sh4", {"bIsActive": True}))
    assert env.exec.goddess_optional_window is None


# ============================================================================
# Stage 2: Early goddess_propose_rule during Cheer / DrawCard
# ============================================================================


def test_stage2_early_propose_rule_on_gauge_full_fow_and_0ms_apply(tmp_path: Path) -> None:
    env = _make_lua_env(tmp_path)
    life = env.exec.cfg.assets.lifecycle_abilities
    states = env.exec.cfg.assets.state_abilities

    # Goddess at 40% alc (r14 requires 70% -> excluded); r5 disabled -> excluded; r1 on cooldown -> excluded
    env.exec.on_new_deal(env.exec)
    env.exec.directives.cooling_rule_id = "DA_FamSkillItem_0001"
    env.main_game.FamRuleGauge = 3
    env.g_status.AlcoholCurrent = 40
    env.g_status.AlcoholMax = 100
    env.p_status.AlcoholCurrent = 30
    env.p_status.AlcoholMax = 100

    cheer_ab = env.new_uobj("CheerAb", {"bIsActive": True})
    env.fire_hook(life.cheer + ":K2_ActivateAbilityFromEvent", cheer_ab)
    assert env.exec.phase == "round_settlement"

    # Player drinks -> still waiting on Goddess drink
    env.p_status.Drink(env.p_status)
    assert env.exec.phase == "round_settlement"

    # Goddess drinks -> Cheer math resolved -> goddess_propose_rule opens immediately!
    env.g_status.Drink(env.g_status)
    assert env.exec.phase == "goddess_propose_rule"
    assert env.exec.prethink_rule is not None

    # Check snapshot options + Fog of War isolation via Python fog_of_war!
    snap = _snap(env, omniscient=False)
    opt_ids = {r.id for r in snap.goddess.rule_proposal_options}
    assert opt_ids == {"DA_FamSkillItem_0002", "DA_FamSkillItem_0003"}
    assert "DA_FamSkillItem_0001" not in opt_ids  # cooldown respected
    assert "DA_FamSkillItem_0005" not in opt_ids  # bIsEnabled=false respected
    assert "DA_FamSkillItem_0014" not in opt_ids  # stage unlock (70%) respected

    p_proj = project_state_for_seat(snap, "player", omniscient=False)
    g_proj = project_state_for_seat(snap, "goddess", omniscient=False)
    assert "rule_proposal_options" not in p_proj["goddess"]
    assert "hand" not in g_proj["player"]
    assert {r["id"] for r in g_proj["goddess"]["rule_proposal_options"]} == opt_ids

    # Goddess answers during Cheer -> buffered, cooldown & visual dialogue deferred!
    ack = env.dispatch_cmd("goddess", {
        "cmd_id": "pr1", "seq": 1, "action": "propose_rule",
        "decision_id": env.exec.decision_id,
        "params": {"rule_id": "DA_FamSkillItem_0003"},
        "dialogue": {"text": "来点新规矩吧！"},
    })
    assert ack.status == "ok"
    assert env.exec.phase == "round_settlement"
    assert env.exec.prethink_rule is None
    assert env.exec.prethink_rule_committed is not None
    assert env.exec.directives.cooling_rule_id == "DA_FamSkillItem_0001"  # not spent yet!
    assert len(env.ui_calls.dialogues) == 0  # visual dialogue deferred until SuggestChangeRules!

    # SuggestChangeRules activates -> applies buffered rule at 0ms (NO hold!), updates cooldown, shows dialogue!
    suggest_ab = env.new_uobj("SuggestAb", {"bIsActive": True, "ForceSuggest": False})
    env.fire_hook(states.suggest_change_rules + ":K2_ActivateAbility", suggest_ab)
    assert env.exec.goddess_hold is None
    assert env.exec.phase == "player_respond_rule"
    assert env.exec.directives.cooling_rule_id == "DA_FamSkillItem_0003"
    assert env.main_game.PendingNextFamSkill._name == "DA_FamSkillItem_0003"
    assert env.main_game.LastSuggestedFamSkill._name == "DA_FamSkillItem_0003"
    assert [d.text for d in env.ui_calls.dialogues.values()] == ["来点新规矩吧！"]


async def test_reordered_rules_reject_old_index_decision(tmp_path: Path) -> None:
    env = _make_lua_env(tmp_path)
    env.main_game.FamRuleGauge = 3
    assets = env.exec.cfg.assets
    env.fire_hook(assets.lifecycle_abilities.draw_card + ":K2_ActivateAbility", env.new_uobj("Draw"))
    original = _snap(env)
    bridge = IPCBridge(AppConfig(ipc=IPCSection(dir=str(tmp_path / "ipc"))))
    await bridge.start()
    try:
        await bridge.claim_seat("goddess", "test")
        offered = await bridge.get_state("goddess")
        env.main_game.MainGameRule.FamSkillItemDataAssets = env.make_tarray(
            [env.rules.r3, env.rules.r2, env.rules.r1]
        )
        env.fire_hook(assets.state_abilities.suggest_change_rules + ":K2_ActivateAbility", env.new_uobj("Suggest"))
        current = _snap(env)
        first_id = offered["state"]["goddess"]["rule_proposal_options"][0]["id"]
        assert current.goddess.rule_proposal_options[0].id != first_id
        result = await bridge.submit_action("goddess", "propose_rule", {"rule_index": 0}, wait_next=False)
        assert result["error_code"] == "STALE_DECISION"
    finally:
        await bridge.stop()

    # A command already in transit still carries the original decision ID.
    ack = env.dispatch_cmd("goddess", {
        "action": "propose_rule", "decision_id": original.game.decision_id, "params": {"rule_index": 0},
    })
    assert ack.error_code == "STALE_DECISION"


def test_stage2_triple_rule_rage_taunt_bust_cancel_discard_and_promotion(tmp_path: Path) -> None:
    env = _make_lua_env(tmp_path)
    life = env.exec.cfg.assets.lifecycle_abilities
    states = env.exec.cfg.assets.state_abilities

    # 1. Bust cancels Stage 2 completely!
    env.exec.on_new_deal(env.exec)
    env.main_game.FamRuleGauge = 3
    env.g_status.AlcoholCurrent = 100  # Goddess busted!
    env.fire_hook(life.cheer + ":K2_ActivateAbilityFromEvent", env.new_uobj("ChBust", {"bIsActive": True}))
    env.p_status.Drink(env.p_status)
    env.g_status.Drink(env.g_status)
    assert env.exec.phase == "round_settlement"
    assert env.exec.prethink_rule is None

    # 2. Triple rule (DA_FamSkillItem_0002) triggers Stage 2 even when gauge < 3
    env.exec.on_new_deal(env.exec)
    env.g_status.AlcoholCurrent = 30
    env.main_game.FamRuleGauge = 1
    env.main_game.CurrentFamSkills = env.make_tarray([env.rules.r2])
    env.fire_hook(life.cheer + ":K2_ActivateAbilityFromEvent", env.new_uobj("ChTriple", {"bIsActive": True}))
    env.p_status.Drink(env.p_status)
    env.g_status.Drink(env.g_status)
    assert env.exec.phase == "goddess_propose_rule"
    assert env.exec.prethink_rule.trigger_reason == "triple_rule"

    # Seamless promotion if AI is still thinking when SuggestChangeRules activates!
    orig_did = env.exec.decision_id
    env.fire_hook(states.suggest_change_rules + ":K2_ActivateAbility",
                  env.new_uobj("SugPromo", {"bIsActive": True, "ForceSuggest": True}))
    assert env.exec.goddess_hold is not None
    assert env.exec.goddess_hold.decision_id == orig_did
    assert env.exec.decision_id == orig_did
    assert env.exec.prethink_rule is None
    env.exec.goddess_hold = None

    # 3. Rage / no_drink_taunt triggers Stage 2 after ONLY Player drinks
    env.exec.on_new_deal(env.exec)
    env.main_game.CurrentFamSkills = env.make_tarray([])
    env.main_game.FamRuleGauge = 0
    env.exec.no_drink_this_table = True
    env.exec.directives.rage_pending = 1
    env.fire_hook(life.cheer + ":K2_ActivateAbilityFromEvent", env.new_uobj("ChRage", {"bIsActive": True}))
    env.p_status.Drink(env.p_status)
    assert env.exec.phase == "goddess_propose_rule"
    assert env.exec.prethink_rule.trigger_reason == "rage_taunt"

    # Buffer r3, then disable r3 before SuggestChangeRules -> must safely discard & fall back to normal hold!
    env.exec.directives.active = env.lt([{"kind": "say_line", "text": "欠你的台词", "status": "active", "id": "line"}])
    ack = env.dispatch_cmd("goddess", {
        "cmd_id": "pr_stale", "seq": 1, "action": "propose_rule",
        "decision_id": env.exec.decision_id,
        "params": {"rule_id": "DA_FamSkillItem_0003"},
        "dialogue": {"text": "欠你的台词"},
    })
    assert ack.status == "ok"
    env.rules.r3.bIsEnabled = False
    env.fire_hook(states.suggest_change_rules + ":K2_ActivateAbility",
                  env.new_uobj("SugDiscard", {"bIsActive": True, "ForceSuggest": True}))
    assert env.exec.goddess_hold is not None
    assert env.exec.phase == "goddess_propose_rule"
    env.exec.enforce_pending_line(env.exec, 1)
    env.exec.enforce_pending_line(env.exec, 30)
    assert [d.text for d in env.ui_calls.dialogues.values()] == ["欠你的台词"]
    env.rules.r3.bIsEnabled = True
    env.exec.goddess_hold = None

    # 4. Fallback timeout during prethink_rule sets prethink_rule_bypass_once
    env.exec.on_new_deal(env.exec)
    env.main_game.FamRuleGauge = 3
    env.fire_hook(life.draw_card + ":K2_ActivateAbility", env.new_uobj("DrawAb", {"bIsActive": True}))
    assert env.exec.phase == "goddess_propose_rule" and env.exec.prethink_rule is not None
    ack_fb = env.dispatch_cmd("goddess", {
        "cmd_id": "fb_r", "seq": 2, "action": "fallback_turn",
        "decision_id": env.exec.decision_id, "params": {"reason": "turn_timeout"},
    })
    assert ack_fb.status == "ok"
    assert env.exec.prethink_rule_bypass_once is True
    env.fire_hook(states.suggest_change_rules + ":K2_ActivateAbility",
                  env.new_uobj("SugNative", {"bIsActive": True, "ForceSuggest": False}))
    assert env.exec.goddess_hold is None
    assert env.exec.phase == "player_respond_rule"

    # 5. Non-proposal turn (not gauge_full and not force_suggest) discards BOTH buffered rule & in-flight phase
    #    and does NOT prematurely set rule_selected_this_cycle (so Hell Mode shuffle peek stays allowed!)
    env.exec.on_new_deal(env.exec)
    env.exec.rule_selected_this_cycle = False
    env.main_game.FamRuleGauge = 3
    env.fire_hook(life.draw_card + ":K2_ActivateAbility", env.new_uobj("DrawNonProp1", {"bIsActive": True}))
    assert env.exec.phase == "goddess_propose_rule" and env.exec.prethink_rule is not None
    assert env.exec.rule_selected_this_cycle is False  # NOT set prematurely before SuggestChangeRules!
    # Case 5a: AI still thinking when SuggestChangeRules exits early on non-proposal turn
    env.main_game.FamRuleGauge = 1
    env.fire_hook(states.suggest_change_rules + ":K2_ActivateAbility",
                  env.new_uobj("SugNonPropA", {"bIsActive": True, "ForceSuggest": False}))
    assert env.exec.phase == "round_settlement"
    assert env.exec.active_seat is None
    assert env.exec.prethink_rule is None
    assert env.exec.buffered_goddess_rule is None
    assert env.exec.rule_selected_this_cycle is False

    # Case 5b: AI already buffered a rule, then SuggestChangeRules exits early on non-proposal turn
    env.exec.on_new_deal(env.exec)
    env.main_game.FamRuleGauge = 3
    env.fire_hook(life.draw_card + ":K2_ActivateAbility", env.new_uobj("DrawNonProp2", {"bIsActive": True}))
    ack_buf = env.dispatch_cmd("goddess", {
        "cmd_id": "pr_np", "seq": 3, "action": "propose_rule",
        "decision_id": env.exec.decision_id, "params": {"rule_id": "DA_FamSkillItem_0003"},
    })
    assert ack_buf.status == "ok" and env.exec.buffered_goddess_rule is not None
    env.main_game.FamRuleGauge = 1
    env.fire_hook(states.suggest_change_rules + ":K2_ActivateAbility",
                  env.new_uobj("SugNonPropB", {"bIsActive": True, "ForceSuggest": False}))
    assert env.exec.prethink_rule_committed is None
    assert env.exec.buffered_goddess_rule is None
    assert env.exec.propose_rule_commit_in_flight is False
    assert env.exec.rule_selected_this_cycle is False

    # Case 5c: Orphaned pre-think state at ShuffleDrinksOnBoard start is cleaned & phase reset so shuffle window opens
    env.exec.on_new_deal(env.exec)
    env.main_game.FamRuleGauge = 3
    env.fire_hook(life.draw_card + ":K2_ActivateAbility", env.new_uobj("DrawOrphan", {"bIsActive": True}))
    assert env.exec.phase == "goddess_propose_rule"
    env.exec.buffered_goddess_rule = env.rules.r3
    env.exec.propose_rule_commit_in_flight = True
    env.fire_hook(life.shuffle_drinks + ":K2_ActivateAbility", env.new_uobj("ShClean", {"bIsActive": True}))
    assert env.exec.phase == "round_settlement"
    assert env.exec.active_seat is None
    assert env.exec.buffered_goddess_rule is None
    assert env.exec.propose_rule_commit_in_flight is False
    assert env.exec.goddess_optional_window is not None and env.exec.goddess_optional_window.open is True


# ============================================================================
# Stage 3: Early goddess_turn during Player's glass pickup animation
# ============================================================================


def test_stage3_early_goddess_turn_buffer_0ms_apply_and_fog_of_war(tmp_path: Path) -> None:
    env = _make_lua_env(tmp_path)
    states = env.exec.cfg.assets.state_abilities
    g_abs = env.exec.cfg.assets.goddess_abilities

    env.exec.on_new_deal(env.exec)
    env.reset_glasses()
    # Player previously inspected glass #0 and blessed it with 2x multiplier
    env.glasses[1].bIsOpenedToPlayer = True
    env.glasses[1].EffectToDrink = env.lt({"Multiplier": 2.0})
    env.exec.set_phase(env.exec, "player_select_glass", env.lt({"force_new_decision": True}))

    # Player selects glass #0 -> BCS_Glass:Select post-hook immediately opens goddess_turn!
    env.glasses[1].Select(env.glasses[1], env.player)
    assert env.exec.phase == "goddess_turn"
    assert env.exec.prethink_glass is not None
    pre_did = env.exec.decision_id

    # Strict Fog of War check: Goddess must NEVER see Player's picked glass #0 contents or modifiers!
    snap = _snap(env, omniscient=False)
    g_proj = project_state_for_seat(snap, "goddess", omniscient=False)
    g0 = next(g for g in g_proj["glasses"] if g["index"] == 0)
    assert g0["consumed"] is True
    assert g0["known"] is False
    assert g0["drink_id"] is None
    assert g0["abv_default"] is None
    assert g0["abv"] is None
    assert "modifiers" not in g0

    # Goddess answers select_glass(1) during Player's pickup animation -> buffered cleanly!
    ack = env.dispatch_cmd("goddess", {
        "cmd_id": "sg1", "seq": 1, "action": "select_glass",
        "decision_id": pre_did, "params": {"glass_index": 1},
    })
    assert ack.status == "ok"
    assert env.exec.phase == "round_settlement"
    assert env.exec.prethink_glass is None
    assert env.exec.buffered_goddess_glass_is_prethink is True

    # SelectGlassBartender activates -> 0ms pass-through (NO hold!) and GA_Fam_SelectGlass:Select injects glass #1!
    bt_ab = env.new_uobj("SelectGlassBt", {"bIsActive": True})
    env.fire_hook(states.select_glass_bartender + ":K2_ActivateAbility", bt_ab)
    assert env.exec.goddess_hold is None
    # The real Blueprint can call Glass:Select before the Lua callback.
    env.glasses[3].Select(env.glasses[3], env.bartender)
    env.fire_hook(g_abs.select_glass + ":Select", env.new_uobj("FamSel"), env.glasses[3])
    assert env.glasses[3].SelectedBy is None
    assert env.glasses[2].SelectedBy._addr == env.bartender._addr
    assert env.glasses[1].SelectedBy._addr == env.player._addr


def test_hidden_preselected_glass_is_replaced_by_remaining_glass(tmp_path: Path) -> None:
    env = _make_lua_env(tmp_path)
    env.exec.on_new_deal(env.exec)
    env.exec.set_phase(env.exec, "player_select_glass")
    env.glasses[1].Select(env.glasses[1], env.player)
    snap = _snap(env)
    ack = env.dispatch_cmd("goddess", {
        "action": "select_glass", "decision_id": snap.game.decision_id, "params": {"glass_index": 1},
    })
    assert ack.status == "ok"
    env.glasses[2].bActorHiddenInGame = True
    assets = env.exec.cfg.assets
    env.fire_hook(assets.state_abilities.select_glass_bartender + ":K2_ActivateAbility", env.new_uobj("Bartender"))
    injected = env.fire_hook(assets.goddess_abilities.select_glass + ":Select", env.new_uobj("Fam"), env.glasses[2])
    assert injected._display_index == 2


def test_stage3_promotion_invalidation_and_exclusions(tmp_path: Path) -> None:
    env = _make_lua_env(tmp_path)
    states = env.exec.cfg.assets.state_abilities

    # 1. Seamless promotion when Goddess is still thinking as SelectGlassBartender activates
    env.exec.on_new_deal(env.exec)
    env.reset_glasses()
    env.exec.set_phase(env.exec, "player_select_glass", env.lt({"force_new_decision": True}))
    env.glasses[1].Select(env.glasses[1], env.player)
    assert env.exec.phase == "goddess_turn" and env.exec.prethink_glass is not None
    orig_did = env.exec.decision_id

    env.fire_hook(states.select_glass_bartender + ":K2_ActivateAbility",
                  env.new_uobj("BtPromo", {"bIsActive": True}))
    assert env.exec.goddess_hold is not None
    assert env.exec.goddess_hold.decision_id == orig_did
    assert env.exec.decision_id == orig_did
    assert env.exec.prethink_glass is None
    env.exec.goddess_hold = None

    # 2. Unexpected phase change clears prethink_glass safely
    env.exec.on_new_deal(env.exec)
    env.reset_glasses()
    env.exec.set_phase(env.exec, "player_select_glass", env.lt({"force_new_decision": True}))
    env.glasses[1].Select(env.glasses[1], env.player)
    assert env.exec.prethink_glass is not None
    env.exec.set_phase(env.exec, "round_settlement")
    assert env.exec.prethink_glass is None

    # 3. Exclusions: Double-Fist (0002), Bell of Confusion (0005), Dare forced lock,
    #    force_glass, goddess_first, kiss_sync, no_drink_taunt, 1 glass left, 1stCheers
    def _expect_excluded(setup_fn) -> None:
        env.exec.on_new_deal(env.exec)
        env.reset_glasses()
        env.exec.set_phase(env.exec, "player_select_glass", env.lt({"force_new_decision": True}))
        setup_fn()
        env.glasses[1].Select(env.glasses[1], env.player)
        assert env.exec.prethink_glass is None, "Stage 3 must be excluded"

    # Double-Fist
    _expect_excluded(lambda: env.exec.on_player_card_played(
        env.exec, env.new_uobj("DA_SkillItemV2_0002", {"SkillItemID": 2})
    ))
    # Bell of Confusion
    _expect_excluded(lambda: env.exec.on_player_card_played(
        env.exec, env.new_uobj("DA_SkillItemV2_0005", {"SkillItemID": 5})
    ))
    # Forced Dare lock (Goddess pushed glass #2 "right", Player takes glass #0 "left")
    def _setup_dare_forced():
        env.exec.directives.dare.status = "active"
        env.exec.directives.dare.position = "right"
    _expect_excluded(_setup_dare_forced)
    # Hypnosis force_glass
    def _setup_force_glass():
        env.exec.directives.active_effect = env.lt({"effect": "force_glass", "position": "right"})
    _expect_excluded(_setup_force_glass)
    # Hypnosis goddess_first
    def _setup_goddess_first():
        env.exec.directives.active_effect = env.lt({"effect": "goddess_first", "stage": "goddess_locked", "goddess_position": "right"})
    _expect_excluded(_setup_goddess_first)
    # Kiss sync
    def _setup_kiss():
        env.exec.directives.active_effect = env.lt({"effect": "kiss_sync"})
    _expect_excluded(_setup_kiss)
    # Prohibition / no_drink_taunt
    def _setup_prohibition():
        env.exec.no_drink_this_table = True
    _expect_excluded(_setup_prohibition)
    # Only 1 unconsumed glass left after player picks (glass #1 already consumed)
    def _setup_one_left():
        env.glasses[2].SelectedBy = env.player
    _expect_excluded(_setup_one_left)
    # 1stCheers opening toast active
    def _setup_first_cheers():
        env._lua.globals()._MOCK_ALL["GA_MainGameState_1stCheers_C"] = env.make_tarray(
            [env.new_uobj("FirstCheersAb", {"bIsActive": True})]
        )
    _expect_excluded(_setup_first_cheers)
    env._lua.globals()._MOCK_ALL["GA_MainGameState_1stCheers_C"] = env.make_tarray([])

    # 4. Stale buffered pre-thought glass discarded if consumed before SelectGlassBartender activates
    env.exec.on_new_deal(env.exec)
    env.reset_glasses()
    env.exec.set_phase(env.exec, "player_select_glass", env.lt({"force_new_decision": True}))
    env.glasses[1].Select(env.glasses[1], env.player)
    _snap(env, omniscient=False)
    ack = env.dispatch_cmd("goddess", {
        "cmd_id": "sg_stale", "seq": 1, "action": "select_glass",
        "decision_id": env.exec.decision_id, "params": {"glass_index": 1},
    })
    assert ack.status == "ok" and env.exec.buffered_goddess_glass_is_prethink is True
    # Glass #1 unexpectedly becomes consumed before SelectGlassBartender activates
    env.glasses[2].SelectedBy = env.player
    env.fire_hook(states.select_glass_bartender + ":K2_ActivateAbility",
                  env.new_uobj("BtStale", {"bIsActive": True}))
    # Remaining lone glass #2 is auto-selected cleanly OR held (never injects consumed glass #1!)
    assert env.exec.buffered_goddess_glass is None or env.exec.buffered_goddess_glass._display_index != 1

    # 5. fallback_turn & lease drop during prethink_glass cleanly release to native AI
    env.exec.on_new_deal(env.exec)
    env.reset_glasses()
    env.exec.set_phase(env.exec, "player_select_glass", env.lt({"force_new_decision": True}))
    env.glasses[1].Select(env.glasses[1], env.player)
    assert env.exec.prethink_glass is not None
    ack_fb = env.dispatch_cmd("goddess", {
        "cmd_id": "fb_g", "seq": 2, "action": "fallback_turn",
        "decision_id": env.exec.decision_id, "params": {"reason": "turn_timeout"},
    })
    assert ack_fb.status == "ok"
    assert env.exec.prethink_glass is None
    assert env.exec.bypass_goddess_hijack_once is True
    env.exec.bypass_goddess_hijack_once = False
    env.exec.bypass_fam_select_glass_active = False

    env.exec.on_new_deal(env.exec)
    env.reset_glasses()
    env.exec.set_phase(env.exec, "player_select_glass", env.lt({"force_new_decision": True}))
    env.glasses[1].Select(env.glasses[1], env.player)
    assert env.exec.prethink_glass is not None and env.exec.phase == "goddess_turn"
    env.exec.on_seat_lease_changed(env.exec, "goddess", False, "lease_expired")
    assert env.exec.prethink_glass is None
    assert env.exec.phase == "round_settlement"


# ============================================================================
# #6 / #8 E-key Unresponsive Bug Regression Tests
# ============================================================================


def test_ekey_ipc_bridge_resets_pure_battle_and_fast_forward_on_session_switch(tmp_path: Path) -> None:
    # 1. Normal startup (pure_battle_mode=False): restart resets leaked pure_battle_mode & fast_forward
    ipc_dir = tmp_path / "ipc_normal"
    ipc_dir.mkdir()
    cfg = AppConfig(ipc=IPCSection(dir=str(ipc_dir)), game=GameSection(pure_battle_mode=False, fast_forward=False))
    bridge = IPCBridge(cfg)
    bridge._switch_bridge_session("sess_1", 100.0)
    # Simulate in-game Pure Battle + Fast Forward latch
    bridge.config.game.pure_battle_mode = True
    bridge.config.game.fast_forward = True
    bridge._switch_bridge_session("sess_2", 200.0)

    assert bridge.config.game.pure_battle_mode is False
    assert bridge.config.game.fast_forward is False
    ctrl = json.loads((ipc_dir / "control.json").read_text(encoding="utf-8"))
    assert ctrl["pure_battle_mode"] is False
    assert ctrl["fast_forward"] is False

    # 2. Explicit CLI --pure-battle startup (pure_battle_mode=True): preserved across restart, fast_forward reset
    ipc_dir2 = tmp_path / "ipc_cli_pb"
    ipc_dir2.mkdir()
    cfg2 = AppConfig(ipc=IPCSection(dir=str(ipc_dir2)), game=GameSection(pure_battle_mode=True, fast_forward=True))
    bridge2 = IPCBridge(cfg2)
    bridge2._switch_bridge_session("sess_1", 100.0)
    bridge2._switch_bridge_session("sess_2", 200.0)

    assert bridge2.config.game.pure_battle_mode is True
    assert bridge2.config.game.fast_forward is False


def _pure_battle_with_timers(tmp_path: Path, *, before_table: bool = False) -> tuple[Any, Path]:
    env = _make_lua_env(tmp_path)
    save = tmp_path / "GameData.sav"
    save.write_bytes(b"STORY")
    env.exec.cfg.pure_battle.save_guard_disk_path = save.as_posix()
    env.exec.cfg.pure_battle.save_guard_dir = (tmp_path / "ipc").as_posix()
    env._lua.execute("LoopInGameThreadWithDelay = function() end")
    env.ipc.set_ui_settings(env.ipc, env.lt({"pure_battle_mode": True}))
    if before_table:
        assert env.exec.begin_pure_battle_disk_guard(env.exec)
    else:
        assert env.exec.capture_pure_battle_save_guard(env.exec, env.progress, None)
    env.exec.last_pure_sweep_clock = -100.0
    return env, save


@pytest.mark.parametrize("saving", [False, True])
def test_native_new_game_owns_save_after_pure_battle(tmp_path: Path, saving: bool) -> None:
    env, save = _pure_battle_with_timers(tmp_path)
    progress = "/Script/Bacchus.BCS_PlayerProgressSubsystem:"
    env.fire_hook(progress + "AsyncSaveData", env.progress)
    save.write_bytes(b"PURE_BATTLE")
    env.progress.IsSaving = lambda _: saving
    env.fire_hook(progress + "ResetProgressForNewGame", env.progress)
    if saving:
        assert (tmp_path / "ipc" / "pb_save_guard_GameData.sav.bak").read_bytes() == b"STORY"
    else:
        assert save.read_bytes() == b"STORY"
    env.progress.IsSaving = lambda _: False
    env.fire_hook(progress + "AsyncSaveData", env.progress)
    save.write_bytes(b"NEW_STORY")
    env.flush_deferred()
    env.flush_deferred()
    env.exec.recover_dirty_save_guard_on_boot(env.exec)
    assert save.read_bytes() == b"NEW_STORY"


@pytest.mark.parametrize("entry", ["start_hook", "sweeper"])
def test_search_rematch_survives_between_match_snapshot(tmp_path: Path, entry: str) -> None:
    env, _ = _pure_battle_with_timers(tmp_path)
    env.ipc.set_ui_settings(env.ipc, env.lt({
        "pure_battle": {"goddess_hp_mode": "endless", "endless_start_round": 1},
    }))
    level = env.new_uobj("Endless", {"Rounds": [{"FamAlcoholMax": hp} for hp in range(100, 106)]})
    env.progress.GetGameLevelData = lambda *_: level
    env.exec.was_in_match = True
    env.exec.endless_start_round_idx = 0
    env.exec.endless_round_idx = 4
    env.search_sub._in_search = True
    env.main_game._in_game = False
    starts = []
    env.main_game.Start = lambda *_: starts.append((env.progress.CurrentRound, env.search_sub._in_search))
    if entry == "start_hook":
        env.fire_hook("/Script/Bacchus.BCS_SearchModeSubsystem:Start", env.search_sub)
    # The sweeper can see the same search before the scheduled rematch runs.
    env.exec.tick_pure_battle_mode(env.exec)
    _snap(env)
    env.flush_deferred()
    assert starts == [(4, False)]
    assert not env.search_sub.pending_fade_out


@pytest.mark.parametrize("transition", ["another_world", "search_ended"])
def test_pending_rematch_belongs_to_the_search_that_requested_it(tmp_path: Path, transition: str) -> None:
    env, _ = _pure_battle_with_timers(tmp_path)
    env.exec.was_in_match = True
    env.search_sub._in_search = True
    env.fire_hook("/Script/Bacchus.BCS_SearchModeSubsystem:Start", env.search_sub)
    starts = []
    if transition == "another_world":
        env.exec.update_latest_state(env.exec, env.lt({"game": {"in_match": False}}), env.lt({}))
        current = env._lua.globals()._MOCK_FIRST
        current.BCS_MainGameSubsystem = env.new_uobj("OtherGame")
        current.BCS_MainGameSubsystem.Start = lambda *_: starts.append("other")
        other = env.new_uobj("OtherSearch", {"active": True})
        other.IsInGamePhase = lambda _: other.active
        other.EndGamePhase = lambda _: setattr(other, "active", False)
        current.BCS_SearchModeSubsystem = other
    else:
        env.search_sub._in_search = False
        env.main_game.Start = lambda *_: starts.append("ended")
    env.flush_deferred()
    assert not starts
    if transition == "another_world":
        assert other.active


@pytest.mark.parametrize("leave", [True, False])
def test_start_watchdog_is_scoped_to_the_current_match(tmp_path: Path, leave: bool) -> None:
    env, _ = _pure_battle_with_timers(tmp_path)
    env.main_game.Start = lambda *_: None
    env.exec.execute_pure_battle_rematch(env.exec, "config_applied")
    if leave:
        env.exec.on_left_match(env.exec)
    env.flush_deferred()
    assert len(env.asc.reactivated) == (0 if leave else 1)


@pytest.mark.parametrize("transition", ["same_table", "leave", "world_change"])
def test_delayed_start_stats_only_apply_to_the_original_table(tmp_path: Path, transition: str) -> None:
    env, _ = _pure_battle_with_timers(tmp_path)
    env.exec.pending_pure_battle_fam_max = 108
    env.fire_hook(env.exec.cfg.assets.lifecycle_abilities.start + ":K2_ActivateAbility", env.new_uobj("Start"))
    assert env.g_status.DefaultAlcoholMax == 108
    if transition == "leave":
        env.exec.on_left_match(env.exec)
    elif transition == "world_change":
        other = env.new_uobj("OtherGame", {"Bartender": env.bartender})
        env._lua.globals()._MOCK_FIRST.BCS_MainGameSubsystem = other
    env.g_status.DefaultAlcoholMax = 47
    env.flush_deferred()
    assert env.g_status.DefaultAlcoholMax == (108 if transition == "same_table" else 47)


@pytest.mark.parametrize("entry", ["init", "game_over"])
@pytest.mark.parametrize("travel", [False, True])
def test_table_start_uses_the_requesting_world_before_the_next_snapshot(
    tmp_path: Path, entry: str, travel: bool
) -> None:
    env, _ = _pure_battle_with_timers(tmp_path, before_table=entry == "init")
    starts = []
    env.exec.was_in_match = True
    env.main_game.Start = lambda *_: starts.append("current")
    if entry == "init":
        _snap(env)
    else:
        game_over = env.exec.cfg.assets.lifecycle_abilities.game_over
        env.fire_hook(game_over + ":K2_ActivateAbility", env.new_uobj("GameOver"))
    if travel:
        other = env.new_uobj("NextWorld")
        other.Start = lambda *_: starts.append("other")
        env._lua.globals()._MOCK_FIRST.BCS_MainGameSubsystem = other
    env.flush_deferred()
    assert starts == ([] if travel else ["current"])


def test_rematch_waits_if_search_does_not_exit(tmp_path: Path) -> None:
    env, save = _pure_battle_with_timers(tmp_path)
    env.search_sub._in_search = True
    env.search_sub.EndGamePhase = lambda *_: None
    starts = []
    env.main_game.Start = lambda *_: starts.append(True)

    env.exec.tick_pure_battle_mode(env.exec)
    env.flush_deferred()
    assert not starts
    assert save.read_bytes() == b"STORY"

    env.search_sub._in_search = False
    env.exec.execute_pure_battle_rematch(env.exec, "config_applied")
    assert starts == [True]


def test_ekey_lua_mode_off_title_cpp_hooks_search_guard_and_search_state_restore(tmp_path: Path) -> None:
    env = _make_lua_env(tmp_path)

    # 1. ipc:set_goddess_mode("off") clears pure_battle_mode (even if mode was already "off")
    env.ipc.set_ui_settings(env.ipc, env.lt({"pure_battle_mode": True, "goddess_can_peek": True}))
    assert env.ipc.is_pure_battle_mode(env.ipc) is True
    env.ipc.set_goddess_mode(env.ipc, "off")
    assert env.ipc.is_pure_battle_mode(env.ipc) is False
    assert env.ipc.get_goddess_mode(env.ipc) == "off"

    env.ipc.set_ui_settings(env.ipc, env.lt({"pure_battle_mode": True}))
    env.ipc.set_goddess_mode(env.ipc, "off")
    assert env.ipc.is_pure_battle_mode(env.ipc) is False

    # 2. C++ Title entry hooks clear leaked pure_battle_mode & fast_forward
    for fn_name in ("PrepareNormalContinueFromTitle", "ResetProgressForNewGame", "StartChallengeFromTitle"):
        env.ipc.set_ui_settings(env.ipc, env.lt({"pure_battle_mode": True, "fast_forward": True}))
        env.fire_hook("/Script/Bacchus.BCS_PlayerProgressSubsystem:" + fn_name, env.progress)
        assert env.ipc.is_pure_battle_mode(env.ipc) is False
        assert env.ipc.is_fast_forward(env.ipc) is False

    # Title Pure Battle launcher flag protects intentional Pure Battle entry!
    env.ipc.set_ui_settings(env.ipc, env.lt({"pure_battle_mode": True, "fast_forward": False}))
    env.ui._launching_pure_battle_via_title = True
    env.fire_hook("/Script/Bacchus.BCS_PlayerProgressSubsystem:PrepareNormalContinueFromTitle", env.progress)
    assert env.ipc.is_pure_battle_mode(env.ipc) is True
    env.ui._launching_pure_battle_via_title = False

    # 3. Without a save backup the player must retain control of search.
    env.ipc.set_ui_settings(env.ipc, env.lt({"pure_battle_mode": True}))
    env.exec.pb_disk_guard = env.lt({"closing": True})  # forces begin_pure_battle_disk_guard() -> false
    env.search_sub._in_search = True
    env.fire_hook("/Script/Bacchus.BCS_SearchModeSubsystem:Start", env.search_sub)
    env.exec.last_pure_sweep_clock = -100.0
    env.exec.tick_pure_battle_mode(env.exec)
    env.flush_deferred()
    assert env.search_sub._in_search and not env.search_sub.pending_fade_out
    env.exec.pb_disk_guard = None

    # 4. Save guard snapshots & restores SearchState + story flags, and does NOT tear down mid-rematch!
    save_file = tmp_path / "GameData.sav"
    save_file.write_bytes(b"PRISTINE_STORY_SAVE_BYTES")
    env.exec.cfg.pure_battle.save_guard_disk_path = str(save_file).replace("\\", "/")
    env.exec.cfg.pure_battle.save_guard_dir = str(tmp_path / "ipc").replace("\\", "/")

    guard = env.exec.capture_pure_battle_save_guard(env.exec, env.progress, None)
    assert guard is not None

    # Simulate Pure Battle polluting in-memory SaveData.SearchState & story flags
    env.progress.SaveData.SearchState.bInProgress = False
    env.progress.SaveData.SearchState.bWin = False
    env.progress.SaveData.SearchState.RemainingSearchCount = 0
    env.progress.SaveData.bFamInRoom = False
    env.progress.SaveData.bHasWonAgainstFam = False
    env.progress.NormalSaveData.SearchState.RemainingSearchCount = 0

    # Mid-rematch: in_match flips false while handles.main_game is STILL valid in LV_Sandbox_MainGame
    env.exec.was_in_match = True
    env.exec.update_latest_state(env.exec, env.lt({"game": {"in_match": False}}), env.lt({"main_game": env.main_game}))
    assert env.exec.pb_save_guard is not None  # NOT torn down mid-rematch!
    assert env.exec.pb_disk_guard is not None and not env.exec.pb_disk_guard.closing

    # Truly leaving match (Return to Title -> handles.main_game invalid/nil) restores guard & SearchState!
    env.exec.update_latest_state(env.exec, env.lt({"game": {"in_match": False}}), env.lt({}))
    assert env.exec.pb_save_guard is None
    assert env.progress.SaveData.SearchState.bInProgress is True
    assert env.progress.SaveData.SearchState.bWin is True
    assert env.progress.SaveData.SearchState.RemainingSearchCount == 2
    assert env.progress.SaveData.bFamInRoom is True
    assert env.progress.SaveData.bHasWonAgainstFam is True
    assert env.progress.NormalSaveData.SearchState.RemainingSearchCount == 2
