-- TipsyGoddessMCP Bidirectional Action Executor & Async Goddess AI Hijack (UE 5.8)
-- Uses live-verified UE 5.8 Blueprint & C++ symbols from docs/reflection/game_api_map.md (#18):
-- 1. GAS state ability observer hooks registered via NotifyOnNewObject("/Script/Bacchus.BCS_MainGameDirector", ...)
--    so lazily-loaded GA_*_C classes are always hooked when MainGame enters memory.
-- 2. Player seat programmatic actions:
--    - select_glass: during SelectTrickCard calls "On Battle Start" then commits pending glass on SelectGlassPlayer;
--      during SelectGlassPlayer calls SetSelectedActor + glass:Select(Player) (fallback OnGlassSelected).
--    - play_trick_card: calls active SelectTrickCard:OnSelected_Card(skillAsset) (fallback WB_MainGame_SkillCard_C:Pressed),
--      and queues target_glass for GA_SkillEffect_SelectGlass_*_C.
--    - respond_rule_proposal: calls active SuggestChangeRules:Accept() / :Change() (fallback WB_Choise_C).
--    - choose_skill_item: supports GA_MainGameState_ChoiseSkillItem_C ("SkillItem Optionss") &
--      GA_MainGameState_DrawCard_C ("Skill Item Datas" + "On Drawed"), plus WB_MainGame_SkillCard_C fallback.
--    - say_dialogue: injects text via ui_immersion.
-- 3. Non-blocking async Goddess AI hijack:
--    - Pattern A: GA_MainGameState_SelectGlassBartender_C hold/cancel + GA_Fam_SelectGlass_C:Select(GlassParam)
--      pre-hook override (plus BartenderSelectGlassAlgorithmDataAsset:SelectGlass post-hook belt-and-suspenders).
--    - Pattern B: GA_MainGameState_SuggestChangeRules_C hold/cancel (with NextStateAbilityClass + TransitionToNextState
--      guard) + PendingNextFamSkill + Suggest Rule & SelectRandomFamSkillItem override.
-- 4. Idempotent fallback_turn recovery & immediate lease-drop / pause-hotkey restoration.
-- ALL UObject/UFunction interactions execute on the UE game thread wrapped in pcall + :IsValid().

local json = require("json")
local state_reader = require("state_reader")
local directives_mod = require("directives")
local player_glass = require("player_glass")

local is_valid = state_reader.is_valid
local same_uobj = state_reader.same_uobj
local safe_call = state_reader.safe_call
local safe_prop = state_reader.safe_prop
local safe_tarray = state_reader.safe_tarray
local safe_find_first = state_reader.safe_find_first
local safe_find_all = state_reader.safe_find_all
local safe_static_find = state_reader.safe_static_find

local action_executor = {}
action_executor.__index = action_executor

-- Directive system v2.0 (docs/directive_system_design.md): native identifiers the bridge needs.
local RULE_BRAIN_FOG_ID = "DA_FamSkillItem_0009" -- 脑雾: trick cards need +20 alcohol
local RULE_TRICK_TAX_ID = "DA_FamSkillItem_0019" -- 诡计税: trick cards cost coins
local ADD_ALCOHOL_EFFECT = "/Script/Bacchus.BCS_DrinkResultEffect_AddAlcohol"
local SKILL_ITEM_ASSET_FMT = "/Game/Bacchus/Gameplay/MainGame/SkillItem/%s.%s"
local FAM_SKILL_ASSET_FMT = "/Game/Bacchus/Gameplay/MainGame/SkillItem/FamSkill/%s.%s"
local CHEER_SETTLE_FALLBACK_MS = 25000 -- safety net only when Cheer:K2_OnEndAbility never fires (live Cheer ~11s)
local FORCED_LINE_GRACE_S = 6.0 -- exact-mode line: shown by the dialogue box when the AI stays silent
local FORCED_LINE_REPEAT_S = 4.0
-- Protocol v1.2 IPC commands -> owning seat (+ how their decision_id is bound). Async deal commands and
-- the deal-triggered push carry no decision_id; push_glass carries the shuffle window id on the normal path.
local DIRECTIVE_COMMANDS = {
    play_hypnosis = { seat = "player", decision_bound = true },
    choose_hypnosis_effect = { seat = "player", decision_bound = true },
    offer_deal = { seat = "player" },
    respond_deal_counter = { seat = "player" },
    push_glass = { seat = "goddess", window_bound = true },
    respond_deal = { seat = "goddess" },
}

local make_fname_safe = state_reader.make_fname_safe
local safe_fname_str = state_reader.safe_fname_str

local function get_player_controller_safe()
    local ok_h, ue_helpers = pcall(require, "UEHelpers")
    if ok_h and ue_helpers and ue_helpers.GetPlayerController then
        local ok_pc, pc = pcall(ue_helpers.GetPlayerController)
        if ok_pc and is_valid(pc) then
            return pc
        end
    end
    return safe_find_first("BP_PlayerController_MainGame_C")
        or safe_find_first("PlayerController")
end

local function click_wb_choise(w, want_accept)
    if not is_valid(w) then
        return false
    end
    local left_uses_money = safe_prop(w, "UseMoney", false) == true
    local right_uses_money = safe_prop(w, "UseMoneyRight", false) == true
    -- Live UE 5.8 verified: Default layout is Left='更改' (reject/reroll), Right='就是它了' (accept).
    -- Even when '更改' costs 0 coins (UseMoney=false, UseMoneyRight=false), Left is STILL reject and Right is STILL accept!
    -- Only invert if Right explicitly uses money and Left does not.
    local right_is_reject = (right_uses_money and not left_uses_money)
    local want_left
    if want_accept then
        want_left = right_is_reject
    else
        want_left = not right_is_reject
    end
    local primary_fn = want_left
        and "BndEvt__WB_Choise_NavButtonLeft_K2Node_ComponentBoundEvent_7_OnPressedEvent__DelegateSignature"
        or "BndEvt__WB_Choise_NavButtonRight_K2Node_ComponentBoundEvent_6_OnPressedEvent__DelegateSignature"
    local fallback_fn = want_left and "ChobiChoiceLeft" or "ChobiChoiceRight"
    return safe_call(w, primary_fn) or safe_call(w, fallback_fn)
end

function action_executor.new(cfg, ipc_client, reader, ui)
    local self = setmetatable({}, action_executor)
    self.cfg = cfg
    self.ipc = ipc_client
    self.reader = reader
    self.ui = ui

    -- Active phase & decision tracking (fed into state_reader:read_snapshot)
    self.phase = "idle"
    self.active_seat = nil
    self.decision_type = nil
    self.decision_id = nil
    self.winner = nil
    self.decision_counter = 0

    -- Live active Blueprint ability instances captured on K2_ActivateAbility
    self.active_abilities = {
        select_trick_card      = nil,
        select_glass_player    = nil,
        choose_skill_item      = nil,
        draw_card              = nil,
        suggest_change_rules   = nil,
        select_glass_bartender = nil,
        play_drink_to_board    = nil,
    }

    -- Strong references to loaded GA_*_C classes so GC does not collect hooked Blueprint classes
    self.loaded_classes = {}
    self.registered_hooks = {}
    self.director_notify_registered = false

    -- Pending deferred commits & active secondary target-glass trick sub-ability
    self.pending_trick_target_glass = nil
    self.pending_trick_target_glass_obj = nil
    self.active_trick_target_ability = nil
    self.trick_effect_busy_until = 0.0
    self.trick_ends_player_turn_until = 0.0
    self.twohand_active_this_turn = false
    self.skip_player_glass_active = false
    self.trick_bump_token = 0
    self.trick_movie = nil
    player_glass.reset(self)

    -- Async Non-Blocking Goddess Hijack state
    self.goddess_hold = nil -- { kind, decision_id, ability_class_path, ability_obj, saved_next_state, started_at }
    self.last_trick_card_clock = -10.0
    self.buffered_goddess_glass = nil
    self.committed_goddess_glass = nil
    self.buffered_goddess_rule = nil
    self.bypass_goddess_hijack_once = false
    self.bypass_fam_select_glass_active = false
    self.goddess_select_replay_active = false
    self.propose_rule_commit_in_flight = false
    self.suppress_next_transition_ability = nil

    -- Cached latest UObject handles from state_reader:read_snapshot()
    self.latest_handles = nil
    self.latest_snapshot = nil
    self.was_in_match = false

    -- Pure Battle Mode (continuous tabletop rematch loop) state
    self.pure_battle_rematch_pending = false
    self.last_rematch_clock = -100.0
    self.last_pure_sweep_clock = 0.0
    self.last_deal_accept_clock = -100.0
    self.deal_choise_first_seen_clock = 0.0
    self.last_overflow_discard_clock = -100.0
    self.overflow_first_seen_clock = 0.0
    self.last_overflow_tick_clock = -100.0
    self.discard_ctx = nil -- { required_count, hand_limit, valid_indices } exported to state_reader while phase == "player_discard"
    self.overflow_missing_since = 0.0
    self.settlement_since_clock = 0.0
    self.glass_settle_state = nil
    self.baseline_player_max_alcohol = nil
    self.baseline_goddess_max_alcohol = nil
    self.endgame_stage_applied = false
    self.endless_round_idx = nil
    self.endless_start_round_idx = nil
    self.endless_advance_pending = false
    self.endless_reset_pending = false
    self.pending_pure_battle_fam_max = nil
    self.saved_pre_pb_difficulty = nil
    self.pb_save_guard = nil
    self.last_pb_disk_guard_clock = -100.0
    self.last_round_outcome = nil
    self.last_seen_suggested_rule = nil
    self.deferred_tasks = {}
    self.rematch_counter = 0
    self.rematch_started_signal = false
    self.match_gen = 1
    self.table_gen = 1
    self.cheer_seq = 0
    self.rematch_schedule_gen = 0
    self.prohibition_proposal_triggered_this_table = false
    self.turn_timeline = {}
    self.timeline_seq = 0
    self.last_wait_anomaly_key = nil
    self.last_wait_anomaly_clock = -100.0

    -- Protocol v1.1 Hell Mode (A1/A2) & Public History (A4) state
    self.goddess_optional_window = nil
    self.window_counter = 0
    self.goddess_peeked_this_turn = { shuffle = false, select = false }
    self.shuffle_peek_memory = nil
    self.rule_selected_this_cycle = false
    self.active_fam_select_glass = nil
    self.dealt_drinks = {}
    self.player_drink_history = {}
    self.goddess_drink_history = {}
    self.player_special_drinks_drunk = {}
    self.player_special_drinks_seen = {}
    self.player_tricks_used = {}
    self.recorded_glass_addrs = {}
    self.last_recorded_drink_key = nil
    self.last_trick_record_sig = nil
    self.last_trick_record_clock = -10.0

    -- Directive system v2.0 (docs/directive_system_design.md §6.2). directives.lua owns every rule and
    -- all lifecycle state; the executor only keeps the game-side facts it needs to feed ctx and to run
    -- the UE side effects (coins, cards, alcohol, rule gauge) the directives results ask for.
    -- Deal deadlines are wall-clock seconds because the MCP server reads them straight from the snapshot.
    self.directives = directives_mod.new(cfg)
    self.deal_index = 0 -- 真实发酒轮: one per PlayDrinkToBoard:K2_ActivateAbility
    self.cheers_count = 0 -- 实际干杯数: one per GA_MainGameState_Cheer activation
    self.pending_cheer = nil -- { count, ability, settled } for the Cheer currently resolving
    self.cheer_player_drank = {} -- distinct drink ids the Player took into the current cheer
    self.observed_goddess_stage = nil
    self.player_glass_locked = false
    self.goddess_first_glass = nil -- her goddess_first pick (UObject); the Player may not take it
    self.drink_ctx = nil -- the active native Drink() and the changes staged for it
    self.no_drink_this_table = false -- ④「你别喝了」: the Goddess does not drink this table
    self.check_reveal = nil -- Check rank and first newly opened glass
    self.last_notified_trick_asset = nil
    self.rule_reroll = nil -- previous proposal and coin balance while a paid 改签 is landing
    self.rage_reroll_pending = false -- 狂暴: drop this table's free drink reroll once the deal UI is up
    self.line_enforce_at = nil
    self.auto_goddess_line = nil
    self.directive_movie_waiting = false
    self.last_directive_tick_clock = -10.0

    -- 3-Stage AI Pre-Thinking Latency Speedup Pipeline:
    -- Stage 1: Early shuffle window + deferred peek/push/dialogue visuals until cups settle
    self.shuffle_anim_active = false
    self.shuffle_ability = nil
    self.shuffle_visuals_deferred = false
    self.deferred_shuffle_visuals = nil
    self.shuffle_prethink_table_gen = nil
    -- Stage 2: Early Femme rule proposal during cheer/draw animations
    self.prethink_rule = nil
    self.prethink_rule_committed = nil
    self.prethink_rule_offered_this_table = false
    self.prethink_rule_bypass_once = false
    self.triple_rule_active_this_table = false
    -- Stage 3: Early Goddess glass selection during player's pickup animation
    self.prethink_glass = nil
    self.buffered_goddess_glass_is_prethink = false
    self.prethink_glass_attempted_this_table = false
    self.player_played_twohand_this_table = false
    self.player_played_bell_this_table = false

    return self
end

function action_executor:defer_gt(delay_ms, fn)
    -- Single-threaded UE GameThread timer queue driven by main.lua's 20ms GameThread tick!
    -- Eliminates RE-UE4SS v4.0.0 ExecuteWithDelay background-thread Lua registry/stack corruption.
    if type(LoopInGameThreadWithDelay) ~= "function" and type(LoopAsync) ~= "function" then
        pcall(fn)
        return
    end
    local delay_s = (tonumber(delay_ms) or 0) / 1000.0
    self.deferred_tasks[#self.deferred_tasks + 1] = {
        due = os.clock() + delay_s,
        fn = fn,
    }
end

function action_executor:tick_deferred()
    local now = os.clock()
    local ok_ss, err_ss = pcall(function() self:tick_skill_screen(now) end)
    if not ok_ss then
        self:cleanup_failed_skill_screen("tick_skill_screen_error:" .. tostring(err_ss))
    end
    local ok_tm, err_tm = pcall(function() self:tick_trick_movie(now) end)
    if not ok_tm then
        self:log("Isolated tick_trick_movie error: " .. tostring(err_tm))
        self.trick_movie = nil
        if self.ipc then self.ipc:mark_dirty() end
    end
    local ok_dm, err_dm = pcall(function() self:sync_directive_movie() end)
    if not ok_dm then
        self:log("Isolated sync_directive_movie error: " .. tostring(err_dm))
        self.directive_movie_waiting = false
        if self.ui and type(self.ui.recover_failed_presentation) == "function" then
            pcall(self.ui.recover_failed_presentation, self.ui, "sync_directive_movie_error:" .. tostring(err_dm))
        end
        if self.ipc then self.ipc:mark_dirty() end
    end
    if self.kiss_settlement then
        local ok_ks, err_ks = pcall(function() self:tick_kiss_result() end)
        if not ok_ks then
            self:log("Isolated tick_kiss_result error: " .. tostring(err_ks))
        end
    end
    -- Directive system timeouts (deal response / counter / paid-dare push) + exact-line fallback (throttled)
    local ok_td, err_td = pcall(function() self:tick_directives(now) end)
    if not ok_td then
        self:log("Isolated tick_directives error: " .. tostring(err_td))
    end
    -- Safety guard for post-shuffle Goddess perception gate: auto-release into player_turn if
    -- Goddess seat disconnects/pauses, Hell Mode turns off, or safety deadline expires.
    if self.pending_shuffle_release_fn ~= nil then
        -- Never fire a stale post-shuffle gate if we already moved out of round_settlement
        -- or if a Goddess hold (select_glass / propose_rule) is active!
        if self.phase ~= "round_settlement" or self.goddess_hold ~= nil then
            self.pending_shuffle_release_fn = nil
            self.pending_shuffle_release_win_id = nil
            self.pending_shuffle_release_deadline = 0.0
        else
            local timed_out = (self.pending_shuffle_release_deadline or 0.0) > 0.0
                and now >= self.pending_shuffle_release_deadline
            local goddess_active = self.ipc
                and self.ipc:is_goddess_can_peek()
                and self.ipc:is_seat_mcp_active("goddess")
                and (not self.ipc:is_seat_paused("goddess"))
            if timed_out or not goddess_active then
                self:log(string.format(
                    "Auto-releasing post-shuffle player_turn gate (timed_out=%s, goddess_active=%s).",
                    tostring(timed_out),
                    tostring(goddess_active)
                ))
                self:close_goddess_optional_window(true)
            end
        end
    elseif self.goddess_optional_window and self.goddess_optional_window.open == true then
        local goddess_active = self.ipc
            and self.ipc:is_goddess_can_peek()
            and self.ipc:is_seat_mcp_active("goddess")
            and (not self.ipc:is_seat_paused("goddess"))
        if not goddess_active then
            self:close_goddess_optional_window(false)
        end
    end

    if not self.deferred_tasks or #self.deferred_tasks == 0 then
        return
    end
    local remaining = {}
    local due_list = {}
    for _, item in ipairs(self.deferred_tasks) do
        if now >= item.due then
            due_list[#due_list + 1] = item.fn
        else
            remaining[#remaining + 1] = item
        end
    end
    self.deferred_tasks = remaining
    for _, fn in ipairs(due_list) do
        local ok, err = pcall(fn)
        if not ok then
            self:log("Deferred task error: " .. tostring(err))
        end
    end
end

function action_executor:bp_sym(key, default)
    local syms = self.cfg and self.cfg.probe_overrides and self.cfg.probe_overrides.bp_symbols
    if syms and syms[key] ~= nil then
        return syms[key]
    end
    return default
end

function action_executor:load_or_find_class(asset_path, allow_load)
    if not asset_path or asset_path == "" then
        return nil
    end
    local cached = self.loaded_classes[asset_path]
    if is_valid(cached) then
        return cached
    end
    local obj = safe_static_find(asset_path)
    if not is_valid(obj) and allow_load == true and type(LoadAsset) == "function" then
        local ok, loaded = pcall(LoadAsset, asset_path)
        if ok and is_valid(loaded) then
            obj = loaded
        end
    end
    if is_valid(obj) then
        self.loaded_classes[asset_path] = obj
        return obj
    end
    return nil
end

function action_executor:log(msg)
    local prefix = (self.cfg.logging and self.cfg.logging.prefix) or "[TipsyGoddessMCP]"
    print(string.format("%s [Action] %s\n", prefix, tostring(msg)))
end

function action_executor:is_prohibition_active()
    if self.no_drink_this_table == true then
        return true
    end
    local ae = self.directives and self.directives.active_effect
    return ae ~= nil and ae.effect == "no_drink_taunt"
end

function action_executor:current_wait_target()
    if self.goddess_hold ~= nil then
        return "goddess_hold:" .. tostring(self.goddess_hold.kind)
    end
    if self.prethink_glass ~= nil then
        return "prethink_glass"
    end
    if self.prethink_rule ~= nil then
        return "prethink_rule"
    end
    if self.pending_shuffle_release_fn ~= nil or (self.goddess_optional_window and self.goddess_optional_window.open == true) then
        return "shuffle_window"
    end
    if self.skill_screen ~= nil then
        return "skill_screen"
    end
    if self.trick_movie ~= nil then
        return "trick_movie"
    end
    if self.directive_movie_waiting == true then
        return "directive_movie"
    end
    if self.kiss_settlement ~= nil then
        return "kiss_settlement"
    end
    if self.pending_cheer ~= nil and not self.pending_cheer.settled then
        return "pending_cheer:" .. tostring(self.pending_cheer.token or self.pending_cheer.count)
    end
    return nil
end

-- Diagnostics must never dereference a UObject, including during scene teardown.
function action_executor:trace_glass(step, event, op, result, cmd_id)
    op = op or (self.timeline_seq + 1)
    self:record_timeline("glass_" .. event, {
        step = step, op = op, callback_result = result, cmd_id = cmd_id,
    })
    return op
end

--- Event-driven structured turn timeline recorder (NEVER per-frame file writes).
--- Called only on state transitions, native ability enter/cancel/commit/end, wait anomalies, or failures.
function action_executor:record_timeline(event_name, extra)
    extra = type(extra) == "table" and extra or {}
    self.timeline_seq = (self.timeline_seq or 0) + 1
    local ae = self.directives and self.directives.active_effect
    local player_mcp = self.ipc and self.ipc:is_seat_mcp_active("player") or false
    local goddess_mcp = self.ipc and self.ipc:is_seat_mcp_active("goddess") or false
    local paused = self.ipc and self.ipc.paused == true or false
    local entry = {
        seq = self.timeline_seq,
        ts = os.clock(),
        event = tostring(event_name),
        session_id = self.ipc and self.ipc.bridge_session_id or nil,
        match_id = self.latest_snapshot and self.latest_snapshot.game and self.latest_snapshot.game.match_id or nil,
        match_gen = self.match_gen or 1,
        table_gen = self.table_gen or 1,
        deal_index = self.deal_index or 0,
        cheers_count = self.cheers_count or 0,
        decision_id = self.decision_id,
        phase = self.phase,
        active_seat = self.active_seat,
        takeover = { player_mcp = player_mcp, goddess_mcp = goddess_mcp, paused = paused },
        prohibition = self:is_prohibition_active(),
        active_effect = ae and ae.effect or nil,
        native_ability = extra.native_ability,
        native_stage = extra.native_stage,
        -- Presence only. Determining validity here would call into the engine.
        glass_cache = {
            buffered = self.buffered_goddess_glass ~= nil,
            committed = self.committed_goddess_glass ~= nil,
            goddess_first = self.goddess_first_glass ~= nil,
            player_locked = self.player_glass_locked == true,
        },
        step = extra.step,
        op = extra.op,
        cmd_id = extra.cmd_id,
        previous_decision = extra.previous_decision,
        wait_target = extra.wait_target or self:current_wait_target(),
        input_lock = extra.input_lock,
        callback_result = extra.callback_result,
    }
    self.turn_timeline = self.turn_timeline or {}
    self.turn_timeline[#self.turn_timeline + 1] = entry
    if #self.turn_timeline > 200 then
        table.remove(self.turn_timeline, 1)
    end
    self:log(string.format(
        "[Timeline #%d] ev=%s m=%d t=%d d=%d phase=%s dec=%s mcp=%s/%s prohib=%s ab=%s:%s wait=%s lock=%s res=%s session=%s op=%s step=%s cmd=%s prev=%s",
        entry.seq,
        tostring(entry.event),
        entry.match_gen,
        entry.table_gen,
        entry.deal_index,
        tostring(entry.phase),
        tostring(entry.decision_id),
        tostring(player_mcp),
        tostring(goddess_mcp),
        tostring(entry.prohibition),
        tostring(entry.native_ability or "-"),
        tostring(entry.native_stage or "-"),
        tostring(entry.wait_target or "-"),
        entry.input_lock == nil and "unknown" or tostring(entry.input_lock),
        tostring(entry.callback_result or "-"),
        tostring(entry.session_id or "-"),
        tostring(entry.op or "-"),
        tostring(entry.step or "-"),
        tostring(entry.cmd_id or "-"),
        tostring(entry.previous_decision or "-")
    ))
    return entry
end

--- Single authoritative decision point for Goddess glass selection & drinking.
--- Separates "whether native flow needs progression" from "whether goddess actually drinks".
--- Shared by TransitionToNextState, on_goddess_ability_activate, GA_Fam_SelectGlass activate/Select,
--- BartenderSelectGlassAlgorithmDataAsset:SelectGlass, TakeSelectedGlass, and stage_goddess_drink.
function action_executor:resolve_goddess_glass_policy(_context_tag)
    if self:is_prohibition_active() then
        return {
            flow_mode = "prohibition_passthrough",
            goddess_actually_drinks = false,
            need_native_progression = true,
            request_mcp = false,
            cancel_native = false,
            suppress_native_select = false,
            inject_buffered_glass = false,
            deselect_before_take = true,
            skip_drink_side_effects = true,
        }
    end
    local ae = self.directives and self.directives.active_effect
    if self.kiss_settlement ~= nil or (ae ~= nil and ae.effect == "kiss_sync") then
        return {
            flow_mode = "kiss_skip",
            goddess_actually_drinks = false,
            need_native_progression = true,
            request_mcp = false,
            cancel_native = false,
            suppress_native_select = false,
            inject_buffered_glass = false,
            deselect_before_take = true,
            skip_drink_side_effects = true,
        }
    end
    local goddess_mcp = self.ipc and self.ipc:is_seat_mcp_active("goddess") or false
    if not goddess_mcp or self.bypass_goddess_hijack_once or self.bypass_fam_select_glass_active then
        return {
            flow_mode = "bypass_native",
            goddess_actually_drinks = true,
            need_native_progression = true,
            request_mcp = false,
            cancel_native = false,
            suppress_native_select = false,
            inject_buffered_glass = false,
            deselect_before_take = false,
            skip_drink_side_effects = false,
        }
    end
    if is_valid(self.buffered_goddess_glass) or self.goddess_select_replay_active then
        return {
            flow_mode = "buffered_replay",
            goddess_actually_drinks = true,
            need_native_progression = true,
            request_mcp = false,
            cancel_native = false,
            suppress_native_select = false,
            inject_buffered_glass = true,
            deselect_before_take = false,
            skip_drink_side_effects = false,
        }
    end
    local avail = self:get_available_goddess_glasses()
    if #avail == 0 then
        return {
            flow_mode = "zero_glasses",
            goddess_actually_drinks = true,
            need_native_progression = true,
            request_mcp = false,
            cancel_native = false,
            suppress_native_select = false,
            inject_buffered_glass = false,
            deselect_before_take = false,
            skip_drink_side_effects = false,
        }
    end
    if #avail == 1 and self.goddess_hold == nil then
        local gcfg = self.cfg and self.cfg.goddess or {}
        local trick_recent = (os.clock() - (self.last_trick_card_clock or -10.0)) <= 2.5
        if gcfg.auto_pass_single_glass ~= false and not trick_recent then
            return {
                flow_mode = "fast_single_glass",
                goddess_actually_drinks = true,
                need_native_progression = true,
                request_mcp = false,
                cancel_native = false,
                suppress_native_select = false,
                inject_buffered_glass = true,
                deselect_before_take = false,
                skip_drink_side_effects = false,
            }
        end
    end
    return {
        flow_mode = "mcp_hold",
        goddess_actually_drinks = true,
        need_native_progression = false,
        request_mcp = true,
        cancel_native = true,
        suppress_native_select = true,
        inject_buffered_glass = false,
        deselect_before_take = false,
        skip_drink_side_effects = false,
    }
end

function action_executor:is_peek_blocked_by_rule_turn(main_game)
    if self.directives.no_peek then return true, "no_peek_deal" end
    if self.rule_selected_this_cycle == true then
        return true, "rule_selection_turn"
    end
    local mg = is_valid(main_game) and main_game or safe_find_first("BCS_MainGameSubsystem")
    if is_valid(mg) and self.reader and self.reader.read_active_fam_rules then
        local active_rules = self.reader:read_active_fam_rules(mg)
        if type(active_rules) == "table" and #active_rules > 0 then
            return true, "rule_active_turn"
        end
    end
    return false, nil
end

function action_executor:get_runtime_context()
    local _, peek_blocked_reason = self:is_peek_blocked_by_rule_turn(nil)
    local presenting = self:is_gameplay_presentation_active()
    -- v1.2 directive block + the legal_actions merge rules state_reader applies on top of it
    local directives_block, directive_legal = self:directives_runtime(presenting)
    if self.phase == "goddess_propose_rule" then
        self.directives:on_goddess_stage_changed(self:read_goddess_stage())
    end
    return {
        phase = presenting and self.active_seat ~= nil and "round_settlement" or self.phase,
        active_seat = not presenting and self.active_seat or nil,
        decision_type = not presenting and self.decision_type or nil,
        decision_id = not presenting and self.decision_id or nil,
        winner = self.winner,
        active_abilities = self.active_abilities,
        pure_battle_mode = self.ipc and self.ipc:is_pure_battle_mode() or false,
        fast_forward = self.ipc and self.ipc:is_fast_forward() or false,
        pure_battle_config = self.ipc and self.ipc:get_pure_battle_config() or nil,
        endless_round = (self.endless_round_idx ~= nil) and (self.endless_round_idx + 1) or nil,
        goddess_can_peek = self.ipc and self.ipc:is_goddess_can_peek() or false,
        goddess_optional_window = not presenting and self.goddess_optional_window or nil,
        goddess_peeked_this_turn = self.goddess_peeked_this_turn,
        goddess_peek_blocked_reason = peek_blocked_reason,
        shuffle_peek_memory = self.shuffle_peek_memory,
        dealt_drinks = self.dealt_drinks,
        player_drink_history = self.player_drink_history,
        goddess_drink_history = self.goddess_drink_history,
        player_special_drinks_drunk = self.player_special_drinks_drunk,
        player_tricks_used = self.player_tricks_used,
        discard_ctx = (self.phase == "player_discard") and self.discard_ctx or nil,
        directives = directives_block,
        cooling_rule_id = directives_block.enabled and self.directives.cooling_rule_id or nil,
        directive_legal = directive_legal,
    }
end

function action_executor:reset_turn_peek_state()
    self.goddess_peeked_this_turn = { shuffle = false, select = false }
    self.shuffle_peek_memory = nil
    self.player_used_trick_this_turn = false
    self.shuffle_window_offered_this_turn = false
    self.pending_shuffle_release_fn = nil
    self.pending_shuffle_release_win_id = nil
    self.pending_shuffle_release_deadline = 0.0
    self:close_goddess_optional_window(false)
end

function action_executor:reset_match_history()
    self.player_drink_history = {}
    self.goddess_drink_history = {}
    self.player_special_drinks_drunk = {}
    self.player_special_drinks_seen = {}
    self.player_tricks_used = {}
    self.recorded_glass_addrs = {}
    self.last_recorded_drink_key = nil
    self.last_trick_record_sig = nil
    self.last_trick_record_clock = -10.0
    self.rule_selected_this_cycle = false
    self.bypass_fam_select_glass_active = false
    self.goddess_select_replay_active = false
    self:reset_turn_peek_state()
end

function action_executor:open_goddess_shuffle_window()
    if self.directives.no_peek or not self.ipc or not self.ipc:is_goddess_can_peek() then
        self.goddess_optional_window = nil
        return nil
    end
    self.window_counter = (self.window_counter or 0) + 1
    local round_num, turn_num = 0, 0
    local mg = safe_find_first("BCS_MainGameSubsystem")
    if is_valid(mg) then
        local ok_r, r = safe_call(mg, "GetCurrentRoundNumber")
        if ok_r and type(r) == "number" then round_num = math.floor(r) end
        turn_num = math.floor(tonumber(safe_prop(mg, "CurrentTurn", 0)) or 0)
    end
    local win_id = string.format("w%d_r%d_t%d_goddess_shuffle_window", self.window_counter, round_num, turn_num)
    self.shuffle_window_offered_this_turn = true
    self.goddess_optional_window = {
        window = "shuffle",
        window_id = win_id,
        open = true,
        opened_at = os.time(),
        can_peek = true,
    }
    self.ipc:mark_dirty()
    self:log("Opened concurrent Hell Mode goddess_shuffle_window: " .. win_id)
    return win_id
end

function action_executor:close_goddess_optional_window(release_player_turn)
    if self.goddess_optional_window and self.goddess_optional_window.open == true then
        self.goddess_optional_window.open = false
        self.goddess_optional_window.can_peek = false
        if self.ipc then
            self.ipc:mark_dirty()
        end
        self:invalidate_directive_view()
    end
    if release_player_turn == true and self.pending_shuffle_release_fn ~= nil then
        local fn = self.pending_shuffle_release_fn
        self.pending_shuffle_release_fn = nil
        self.pending_shuffle_release_win_id = nil
        self.pending_shuffle_release_deadline = 0.0
        local ok_r, err_r = pcall(fn)
        if not ok_r then
            self:log("Error releasing player_turn after shuffle window: " .. tostring(err_r))
        end
    else
        -- Whenever the window closes without explicit release (false OR nil), always clear
        -- any pending shuffle gate so a stale timer can NEVER fire on a later phase!
        self.pending_shuffle_release_fn = nil
        self.pending_shuffle_release_win_id = nil
        self.pending_shuffle_release_deadline = 0.0
    end
end

function action_executor:show_action_dialogue(seat, text, emotion, voice_asset, voice_id, opts)
    local ok, shown = pcall(self.ui.show_dialogue, self.ui, seat, text, emotion, voice_asset, voice_id, opts)
    if not ok then
        self:log("Action dialogue failed: " .. tostring(shown))
    elseif shown and seat == "goddess" then
        self:on_goddess_said(text)
    end
end

-- Pre-thinking keeps the same executor state shared by native hooks and IPC.
local prethink = require("prethink")
action_executor.is_prethink_enabled = prethink.is_prethink_enabled
action_executor.clear_shuffle_visual_state = prethink.clear_shuffle_visual_state
action_executor.clear_all_prethink_state = prethink.clear_all_prethink_state
action_executor.ensure_deferred_shuffle_visuals = prethink.ensure_deferred_shuffle_visuals
action_executor.flush_deferred_shuffle_visuals = prethink.flush_deferred_shuffle_visuals
action_executor.can_open_early_shuffle_window = prethink.can_open_early_shuffle_window
action_executor.on_shuffle_drinks_activate = prethink.on_shuffle_drinks_activate
action_executor.on_shuffle_drinks_end = prethink.on_shuffle_drinks_end
action_executor.is_any_drinker_busted = prethink.is_any_drinker_busted
action_executor.detect_triple_rule_active = prethink.detect_triple_rule_active
action_executor.will_femme_rule_trigger_next = prethink.will_femme_rule_trigger_next
action_executor.is_cheer_math_resolved = prethink.is_cheer_math_resolved
action_executor.read_live_candidate_fam_rules = prethink.read_live_candidate_fam_rules
action_executor.try_start_prethink_propose_rule = prethink.try_start_prethink_propose_rule
action_executor.is_ability_class_active = prethink.is_ability_class_active
action_executor.can_prethink_goddess_glass = prethink.can_prethink_goddess_glass
action_executor.on_player_glass_selected_post = prethink.on_player_glass_selected_post

local SPECIAL_SIN_DRINKS = {
    DA_Drink_0050 = true,
    DA_Drink_0060 = true,
    DA_Drink_0070 = true,
    DA_Drink_0080 = true,
    DA_Drink_0090 = true,
    DA_Drink_0100 = true,
    DA_Drink_0110 = true,
}

function action_executor:record_consumed_glass(seat, glass)
    if not is_valid(glass) then
        return
    end
    local ok_addr, addr = pcall(function() return glass:GetAddress() end)
    local key = (ok_addr and addr ~= nil) and tostring(addr) or tostring(glass)
    self.recorded_glass_addrs = self.recorded_glass_addrs or {}
    if self.recorded_glass_addrs[key] then
        return
    end
    self.recorded_glass_addrs[key] = true

    local dd = safe_prop(glass, "DrinkData", nil)
    if not is_valid(dd) then
        return
    end

    local mg = safe_find_first("BCS_MainGameSubsystem")
    local round_num, turn_num = 0, 0
    if is_valid(mg) then
        local ok_r, r = safe_call(mg, "GetCurrentRoundNumber")
        if ok_r and type(r) == "number" then round_num = math.floor(r) end
        turn_num = math.floor(tonumber(safe_prop(mg, "CurrentTurn", 0)) or 0)
    end

    local raw_id = safe_prop(dd, "DrinkID", nil)
    local did = nil
    local ok_fn, fname = pcall(function() return dd:GetFName():ToString() end)
    if ok_fn and type(fname) == "string" and fname ~= "" and fname:sub(1, 19) ~= "BCS_DrinkDataAsset_" then
        did = fname
    else
        did = string.format("DA_Drink_%04d", tonumber(raw_id) or 0)
    end
    local dname = state_reader.safe_text(safe_prop(dd, "DrinkName", nil), "")
    if dname == "" and self.reader and self.reader.localize_key then
        dname = self.reader:localize_key(did, did)
    end
    if dname == "" then dname = did end

    local base_abv = tonumber(safe_prop(dd, "Alcohol", nil))
    if base_abv == nil then base_abv = tonumber(safe_prop(dd, "AlcoholValue", 0)) or 0 end
    local mult = 1.0
    local eff_struct = safe_prop(glass, "EffectToDrink", nil)
    if eff_struct ~= nil then
        local ok_m, m_val = pcall(function() return eff_struct.Multiplier end)
        if ok_m and type(m_val) == "number" and m_val > 0 then mult = m_val end
    end
    local eff_abv = math.floor((base_abv * mult) + 0.5)

    local entry = json.object({
        round = round_num,
        turn = turn_num,
        drink_id = did,
        drink_name = dname,
        abv = eff_abv,
    })

    if seat == "player" then
        self.player_drink_history[#self.player_drink_history + 1] = entry
        local is_spec = (safe_prop(dd, "bIsSpecial", false) == true) or (SPECIAL_SIN_DRINKS[did] == true)
        if is_spec and not self.player_special_drinks_seen[did] then
            self.player_special_drinks_seen[did] = true
            self.player_special_drinks_drunk[#self.player_special_drinks_drunk + 1] = did
        end
    else
        self.goddess_drink_history[#self.goddess_drink_history + 1] = entry
    end
    if self.ipc then
        self.ipc:mark_dirty()
    end
end

function action_executor:record_last_drinks()
    local mg = safe_find_first("BCS_MainGameSubsystem")
    if not is_valid(mg) then
        return
    end
    local round_num, turn_num = 0, 0
    local ok_r, r = safe_call(mg, "GetCurrentRoundNumber")
    if ok_r and type(r) == "number" then round_num = math.floor(r) end
    turn_num = math.floor(tonumber(safe_prop(mg, "CurrentTurn", 0)) or 0)
    local key = string.format("%d_%d", round_num, turn_num)

    local function read_status_drinks(drinker)
        local status = is_valid(drinker) and safe_prop(drinker, "DrinkerStatus", nil) or nil
        if not is_valid(status) then
            return {}
        end
        local ok_ld, arr = safe_call(status, "GetLastDrink")
        if not ok_ld or arr == nil then
            return {}
        end
        return safe_tarray(arr)
    end

    local p_drinks = read_status_drinks(safe_prop(mg, "Player", nil))
    local g_drinks = read_status_drinks(safe_prop(mg, "Bartender", nil))
    -- v2.0 ④「你别喝了」: the alcohol write was reverted, so her skipped drink is not a drink
    if self.directives.active_effect and self.directives.active_effect.effect == "kiss_sync" then
        return -- Neither side drank. GetLastDrink still refers to the previous table.
    end
    if self.no_drink_this_table then
        g_drinks = {}
    end
    if #p_drinks == 0 and #g_drinks == 0 then
        return
    end
    if self.last_recorded_drink_key == key then
        return
    end
    self.last_recorded_drink_key = key

    local function format_drink_entry(d)
        if not is_valid(d) then return nil, false end
        local raw_id = safe_prop(d, "DrinkID", nil)
        local did = nil
        local ok_fn, fname = pcall(function() return d:GetFName():ToString() end)
        if ok_fn and type(fname) == "string" and fname ~= "" and fname:sub(1, 19) ~= "BCS_DrinkDataAsset_" then
            did = fname
        else
            did = string.format("DA_Drink_%04d", tonumber(raw_id) or 0)
        end
        local dname = state_reader.safe_text(safe_prop(d, "DrinkName", nil), "")
        if dname == "" and self.reader and self.reader.localize_key then
            dname = self.reader:localize_key(did, did)
        end
        if dname == "" then dname = did end
        local abv = tonumber(safe_prop(d, "Alcohol", nil))
        if abv == nil then abv = tonumber(safe_prop(d, "AlcoholValue", 0)) or 0 end
        local is_spec = (safe_prop(d, "bIsSpecial", false) == true) or (SPECIAL_SIN_DRINKS[did] == true)
        return json.object({
            round = round_num,
            turn = turn_num,
            drink_id = did,
            drink_name = dname,
            abv = math.floor(abv + 0.5),
        }), is_spec, did
    end

    for _, d in ipairs(p_drinks) do
        local entry, is_spec, did = format_drink_entry(d)
        if entry then
            self.player_drink_history[#self.player_drink_history + 1] = entry
            if is_spec and did and not self.player_special_drinks_seen[did] then
                self.player_special_drinks_seen[did] = true
                self.player_special_drinks_drunk[#self.player_special_drinks_drunk + 1] = did
            end
        end
    end
    for _, d in ipairs(g_drinks) do
        local entry = format_drink_entry(d)
        if entry then
            self.goddess_drink_history[#self.goddess_drink_history + 1] = entry
        end
    end
    if self.ipc then
        self.ipc:mark_dirty()
    end
end

function action_executor:resolve_skill_card_info(skill_asset, fallback_idx)
    local raw_id = is_valid(skill_asset) and safe_prop(skill_asset, "SkillItemID", fallback_idx or 0) or (fallback_idx or 0)
    local card_id = nil
    if is_valid(skill_asset) then
        local ok_fn, fname = pcall(function() return skill_asset:GetFName():ToString() end)
        if ok_fn and type(fname) == "string" and fname ~= "" and fname:sub(1, 23) ~= "BCS_SkillItemDataAsset_" then
            card_id = fname
        end
    end
    if not card_id then
        card_id = string.format("DA_SkillItemV2_%04d", tonumber(raw_id) or 0)
    end
    local card_name = is_valid(skill_asset) and state_reader.safe_text(safe_prop(skill_asset, "ItemName", nil), "") or ""
    if card_name == "" and self.reader and self.reader.localize_key then
        card_name = self.reader:localize_key(card_id, card_id)
    end
    if card_name == "" then
        card_name = card_id
    end
    return card_id, card_name
end

function action_executor:record_trick_used(skill_asset, target_glass, fallback_idx)
    local card_id, card_name = self:resolve_skill_card_info(skill_asset, fallback_idx)
    local mg = safe_find_first("BCS_MainGameSubsystem")
    local round_num, turn_num = 0, 0
    if is_valid(mg) then
        local ok_r, r = safe_call(mg, "GetCurrentRoundNumber")
        if ok_r and type(r) == "number" then round_num = math.floor(r) end
        turn_num = math.floor(tonumber(safe_prop(mg, "CurrentTurn", 0)) or 0)
    end
    local sig = string.format("%d_%d_%s", round_num, turn_num, card_id)
    local now = os.clock()
    if self.last_trick_record_sig == sig and (now - self.last_trick_record_clock) < 1.5 then
        -- If NotifyTrickUsed fired synchronously first without target_glass, enrich the entry now!
        if target_glass ~= nil and #self.player_tricks_used > 0 then
            local last_entry = self.player_tricks_used[#self.player_tricks_used]
            if last_entry and last_entry.card_id == card_id and last_entry.target_glass == nil then
                last_entry.target_glass = math.floor(tonumber(target_glass) or 0)
                if self.ipc then
                    self.ipc:mark_dirty()
                end
            end
        end
        return card_id, card_name
    end
    self.last_trick_record_sig = sig
    self.last_trick_record_clock = now
    local entry = {
        round = round_num,
        turn = turn_num,
        card_id = card_id,
        card_name = card_name,
    }
    if target_glass ~= nil then
        entry.target_glass = math.floor(tonumber(target_glass) or 0)
    end
    self.player_tricks_used[#self.player_tricks_used + 1] = json.object(entry)
    if self.ipc then
        self.ipc:mark_dirty()
    end
    return card_id, card_name
end

function action_executor:capture_baseline_max_alcohol()
    if self.baseline_player_max_alcohol == nil then
        local prog = safe_find_first("BCS_PlayerProgressSubsystem")
        if is_valid(prog) then
            local ok_am, am = safe_call(prog, "GetAlcoholMax")
            if ok_am and type(am) == "number" and am > 0 then
                self.baseline_player_max_alcohol = math.floor(am)
            end
        end
        if self.baseline_player_max_alcohol == nil then
            local mg = safe_find_first("BCS_MainGameSubsystem")
            local pl = is_valid(mg) and safe_prop(mg, "Player", nil) or nil
            local pst = is_valid(pl) and safe_prop(pl, "DrinkerStatus", nil) or nil
            local def_p = is_valid(pst) and (tonumber(safe_prop(pst, "DefaultAlcoholMax", 0)) or tonumber(safe_prop(pst, "AlcoholMax", 0))) or 0
            if def_p > 0 then
                self.baseline_player_max_alcohol = math.floor(def_p)
            end
        end
        if self.baseline_player_max_alcohol ~= nil then
            self:log("Captured baseline Player max_alcohol=" .. tostring(self.baseline_player_max_alcohol))
        end
    end

    if self.baseline_goddess_max_alcohol == nil then
        local mg = safe_find_first("BCS_MainGameSubsystem")
        if is_valid(mg) then
            local ok_gm, gm = safe_call(mg, "GetCurrentFamAlcoholMax")
            if ok_gm and type(gm) == "number" and gm > 0 then
                self.baseline_goddess_max_alcohol = math.floor(gm)
            else
                local bt = safe_prop(mg, "Bartender", nil)
                local bst = is_valid(bt) and safe_prop(bt, "DrinkerStatus", nil) or nil
                local def_g = is_valid(bst) and (tonumber(safe_prop(bst, "DefaultAlcoholMax", 0)) or tonumber(safe_prop(bst, "AlcoholMax", 0))) or 0
                if def_g > 0 then
                    self.baseline_goddess_max_alcohol = math.floor(def_g)
                end
            end
        end
        if self.baseline_goddess_max_alcohol ~= nil then
            self:log("Captured baseline Goddess max_alcohol=" .. tostring(self.baseline_goddess_max_alcohol))
        end
    end
end

function action_executor:are_glasses_settled(now)
    -- Offline mock mode (no UE GameThread loop): glasses are instantaneously settled
    if type(LoopInGameThreadWithDelay) ~= "function" and type(LoopAsync) ~= "function" then
        return true
    end
    now = now or os.clock()

    -- 1. Never publish player_turn while GA_MainGameState_ShuffleDrinksOnBoard_C is still active!
    for _, sh in ipairs(safe_find_all("GA_MainGameState_ShuffleDrinksOnBoard_C")) do
        if is_valid(sh) and safe_prop(sh, "bIsActive", false) == true then
            self.glass_settle_state = nil
            return false
        end
    end

    local mg = safe_find_first("BCS_MainGameSubsystem")
    local gh = is_valid(mg) and safe_prop(mg, "GlassPlacementHandler", nil) or nil
    local glasses = is_valid(gh) and safe_tarray(safe_prop(gh, "GlassesOnBoard", nil)) or {}
    if #glasses == 0 then
        self.glass_settle_state = nil
        return false
    end

    local st = self.glass_settle_state
    if st == nil or st.count ~= #glasses then
        st = { first_seen = now, stable_since = now, count = #glasses, last_x = {} }
        self.glass_settle_state = st
    end

    local moved = false
    for idx, g in ipairs(glasses) do
        if is_valid(g) then
            local ok_loc, loc = safe_call(g, "K2_GetActorLocation")
            if ok_loc and loc ~= nil then
                local ok_x, x_val = pcall(function() return tonumber(loc.X) end)
                if ok_x and type(x_val) == "number" then
                    local ok_addr, addr = pcall(function() return g:GetAddress() end)
                    local key = (ok_addr and addr ~= nil) and tostring(addr) or tostring(idx)
                    local prev_x = st.last_x[key]
                    if prev_x == nil or math.abs(x_val - prev_x) >= 0.5 then
                        moved = true
                    end
                    st.last_x[key] = x_val
                end
            end
        end
    end

    if moved then
        st.stable_since = now
        return false
    end

    -- Require >= 0.85s since SelectTrickCard became active AND >= 0.20s of zero ActorLocation.X movement
    return (now - st.first_seen) >= 0.85 and (now - st.stable_since) >= 0.20
end

-- EBCS_SearchModeInteractPointID. Only conversations and passages may be repeated.
local REPEATABLE_SEARCH_SPOTS = {
    [1] = true,  -- BarEntrance
    [2] = true,  -- BackRoomDoor
    [13] = true, -- Stool
    [14] = true, -- DoorToToilet
    [15] = true, -- DoorToBar
    [26] = true, -- FamRoomDoorInside
}

-- After Continue, IsCanSearch() blocks even free prompts when no searches remain.
function action_executor:resume_free_interaction()
    if self.ipc:is_pure_battle_mode() or (self.ui and (self.ui:is_chat_open() or self.ui:is_any_page_open())) then
        return
    end
    local search = safe_find_first("BCS_SearchModeSubsystem")
    if not is_valid(search) then
        return
    end
    local ok_ig, in_game = safe_call(search, "IsInGamePhase")
    local ok_rs, resumed = safe_call(search, "IsResumedFromSave")
    if not (ok_ig and in_game) or not (ok_rs and resumed)
        or not safe_prop(search, "bIsWon", false) or safe_prop(search, "bIsEventScene", false)
        or safe_prop(search, "CurrentCanSearchCount", -1) ~= 0
        or is_valid(safe_prop(search, "CurrentInteractingObject", nil)) then
        return
    end
    local locks = safe_find_first("BCS_InputLockSubsystem")
    local ok_lk, locked = safe_call(locks, "IsInputLocked")
    if not is_valid(locks) or (ok_lk and locked) or (self.ui and type(self.ui.is_native_script_running) == "function" and self.ui:is_native_script_running()) then
        return
    end
    local targeting = safe_find_first("GA_SearchMode_Player_SearchInteractObject_C")
    local spot = safe_prop(targeting, "Current Intractable Object", nil)
    local ok_ca, can_accept = safe_call(spot, "CanAcceptInteractInput")
    if not is_valid(spot) or not safe_prop(spot, "bIsFocused", false) or not (ok_ca and can_accept) then
        return
    end
    local data = safe_prop(spot, "InteractPointData", nil)
    if data == nil then
        return
    end
    local ok_sc, spend_cost = pcall(function() return data.bIsSpendSearchCost end)
    local ok_rc, req_coin = pcall(function() return data.RequiredCoin end)
    if (not ok_sc) or spend_cost ~= false or (tonumber(ok_rc and req_coin or 0) or 0) > 0 then
        return
    end
    -- Never rearm ANY one-time reward (SoulID or RewardEffects), even on repeatable spot IDs!
    local ok_sid, soul_id = pcall(function() return data.SoulID end)
    local ok_re, reward_effects = pcall(function() return data.RewardEffects end)
    if (ok_sid and safe_fname_str(soul_id)) or (ok_re and #safe_tarray(reward_effects) > 0) then
        return
    end
    -- "Continue exploring" leaves the stool marked used even though the prompt
    -- returns and CanAcceptInteractInput() is true. Only repeatable spots may clear bIsInteracted.
    local spot_id = safe_prop(spot, "InteractPointID", nil)
    local was_used = safe_prop(spot, "bIsInteracted", false) == true
    if was_used and not REPEATABLE_SEARCH_SPOTS[spot_id] then
        return
    end
    local orig_count = safe_prop(search, "CurrentCanSearchCount", 0)
    if was_used then
        pcall(function() spot.bIsInteracted = false end)
    end
    -- Only the synchronous native call sees a search available; always restore exact original count.
    pcall(function() search.CurrentCanSearchCount = orig_count + 1 end)
    local ok, err = safe_call(spot, "Interacted")
    if is_valid(search) then
        pcall(function() search.CurrentCanSearchCount = orig_count end)
    end
    if not ok then
        if was_used and is_valid(spot) then
            pcall(function() spot.bIsInteracted = true end)
        end
        self:log(string.format("resume_free_interaction failed cleanly (spot=%s): %s", tostring(spot_id), tostring(err)))
        return
    end
    self:log("Restored free interaction on Continue (spot=" .. tostring(spot_id) .. ").")
end

local SEARCH_INTERACT = "/Game/Bacchus/Gameplay/Search/Player/BP_Player_Search.BP_Player_Search_C"
    .. ":InpActEvt_IA_Interact_K2Node_EnhancedInputActionEvent_0"

local function obj_key(o)
    local ok, addr = pcall(function() return o:GetAddress() end)
    if ok and addr ~= nil then
        return tostring(addr)
    end
    return tostring(o)
end

-- Keep only scalar identities across frames. The world can change before the
-- next snapshot reports that the player has left the previous table.
local function defer_table_start(self, main_game, delay_ms, fn)
    local match_gen, owner = self.match_gen, obj_key(main_game)
    self:defer_gt(delay_ms, function()
        if self.match_gen ~= match_gen or not self.ipc:is_pure_battle_mode() then return end
        local current = safe_find_first("BCS_MainGameSubsystem")
        if current and obj_key(current) == owner then fn(current) end
    end)
end

function action_executor:update_latest_state(snapshot_body, handles)
    if handles and is_valid(handles.main_game) and not self.registered_hooks[SEARCH_INTERACT] then
        self:register_hook_once(SEARCH_INTERACT, function() self:resume_free_interaction() end)
    end
    self.latest_snapshot = snapshot_body
    self.latest_handles = handles
    local in_match = snapshot_body and snapshot_body.game and snapshot_body.game.in_match == true
    if in_match then
        -- On Continue the search world streams before the table abilities are loaded.
        if not self.was_in_match then
            self:install_blueprint_ability_hooks()
            -- A Lua reload after backing out of a stuck skill misses K2_ActivateAbility.
            -- Reattach only to a native hand already on screen. Never replay the card.
            if self.phase == "idle" and self.decision_counter == 0 and self.ipc
                and not self.ipc:is_pure_battle_mode() and not self:is_gameplay_presentation_active() then
                for _, ga in ipairs(safe_find_all("GA_MainGameState_SelectTrickCard_C")) do
                    if safe_prop(ga, "bIsActive", false) == true then
                        local hand = safe_prop(ga, "WB Cards")
                        local mounted, in_view = safe_call(hand, "IsInViewport")
                        local ok, visible = safe_call(hand, "IsVisible")
                        local _, animating = safe_call(safe_prop(hand, "WB_Common_Frame"), "IsAnyAnimationPlaying")
                        if mounted and in_view and ok and visible and not animating then
                            self.active_abilities.select_trick_card = ga
                            self:publish_player_input("player_turn")
                            self:log("Reattached to visible native hand after Lua reload.")
                            break
                        end
                    end
                end
            end
        end
        self:capture_baseline_max_alcohol()
        -- Save-independent True Pure Battle Mode initialization on entry (Lv.20, all cards Lv.MAX,
        -- optional Virtue/Gold-Silver/Common souls, Normal/Hard difficulty, Fixed Stage-4 vs Endless Stage-5):
        if type(LoopInGameThreadWithDelay) == "function"
            and self.ipc and self.ipc:is_pure_battle_mode()
            and not self.endgame_stage_applied and not self.pure_battle_rematch_pending then
            local mg = handles and handles.main_game or safe_find_first("BCS_MainGameSubsystem")
            local prog = handles and handles.progress or safe_find_first("BCS_PlayerProgressSubsystem")
            local pb_cfg = self:get_effective_pure_battle_config()
            local desired_stage = (pb_cfg.goddess_hp_mode == "endless") and 5 or 4
            local cur_lvl = 0
            local cur_plvl = 0
            if is_valid(prog) then
                local ok_gl, gl = safe_call(prog, "GetCurrentGameLevel")
                if ok_gl and type(gl) == "number" then cur_lvl = math.floor(gl) end
                local ok_pl, pl = safe_call(prog, "GetPlayerLevel")
                if ok_pl and type(pl) == "number" then cur_plvl = math.floor(pl) end
            end
            self.endgame_stage_applied = true
            self:log(string.format(
                "[PureBattle] Entering True Pure Battle Mode (cur_stage=%d, cur_plvl=%d -> target_stage=%d, diff=%s, mode=%s); initializing atomically!",
                cur_lvl, cur_plvl, desired_stage, tostring(pb_cfg.difficulty), tostring(pb_cfg.goddess_hp_mode)
            ))
            local cap_mgen, owner = self.match_gen, obj_key(mg)
            self:defer_gt(250, function()
                if self.match_gen == cap_mgen and self.was_in_match and not self.pure_battle_rematch_pending and not self.pb_save_guard then
                    self:execute_pure_battle_rematch("init_pure_battle", { reset_endless = true, expected_game = owner })
                end
            end)
        end
    end
    local staying_in_pure_battle_world = self.ipc and self.ipc:is_pure_battle_mode()
        and (self.pure_battle_rematch_pending or is_valid(handles and handles.main_game))
    -- The native game briefly reports no match while switching from search to the table.
    -- Keep the pending rematch, endless progress and exit edge until we really leave.
    if self.was_in_match and not in_match and staying_in_pure_battle_world then
        return
    end
    if self.pb_save_guard ~= nil and self.ipc and not self.ipc:is_pure_battle_mode() then
        self:restore_pure_battle_save_guard("pure_battle_disabled")
    elseif self.pb_save_guard ~= nil and not in_match and not staying_in_pure_battle_world then
        self:restore_pure_battle_save_guard("left_match")
    end
    if self.was_in_match and not in_match then
        self.goddess_hold = nil
        self.buffered_goddess_glass = nil
        self.committed_goddess_glass = nil
        self.buffered_goddess_rule = nil
        self:clear_all_prethink_state()
        self.pending_trick_target_glass = nil
        self.pending_trick_target_glass_obj = nil
        self.active_trick_target_ability = nil
        player_glass.reset(self)
        self.glass_settle_state = nil
        self.suppress_next_transition_ability = nil
        self.endgame_stage_applied = false
        self.endless_round_idx = nil
        self.endless_start_round_idx = nil
        self.endless_advance_pending = false
        self.endless_reset_pending = false
        self.pending_pure_battle_fam_max = nil
        self.baseline_player_max_alcohol = nil
        self.baseline_goddess_max_alcohol = nil
        self.last_round_outcome = nil
        self:on_left_match()
        if self.saved_pre_pb_difficulty ~= nil then
            local prog = safe_find_first("BCS_PlayerProgressSubsystem")
            if is_valid(prog) then
                pcall(function() prog.Difficulty = self.saved_pre_pb_difficulty end)
                local sd = safe_prop(prog, "SaveData", nil)
                if is_valid(sd) then
                    pcall(function() sd.Difficulty = self.saved_pre_pb_difficulty end)
                end
            end
            self.saved_pre_pb_difficulty = nil
        end
        self:reset_match_history()
        for k in pairs(self.active_abilities) do
            self.active_abilities[k] = nil
        end
        if self.phase ~= "idle" and self.phase ~= "lobby" and self.phase ~= "match_over" then
            self:set_phase("idle")
        end
    end
    self.was_in_match = in_match
end

function action_executor:set_phase(new_phase, opts)
    opts = opts or {}
    -- A full native hand plus hypnosis has no native overflow prompt. Resolve it
    -- before issuing a playable decision, including on release of the peek window.
    local player_input = new_phase == "player_turn" or new_phase == "player_select_glass"
    if player_input and not opts.after_discard and self.ipc and self.ipc:is_seat_mcp_active("player") then
        if self.phase == "player_discard" then
            self.discard_resume_phase = new_phase
            return self.decision_id
        end
        if #self.directives.mod_hand > 0 and not self.directives.pending_effect_choice
            and not self:is_trick_target_ability_active() then
            local widget = self:find_overflow_widget()
            if not same_uobj(widget, self.overflow_confirmed_widget) then
                local ctx = self:read_discard_context(widget)
                if ctx.required > 0 then
                    return self:begin_overflow_decision(ctx, new_phase)
                end
            end
        end
    end
    if self.phase == "player_discard" and new_phase ~= "player_discard" then
        self:set_overflow_input_widget(nil)
        self.discard_resume_phase = nil
        self.discard_ctx = nil
    end
    local meta = state_reader.PHASE_METADATA[new_phase] or { active_seat = nil, decision_type = nil }
    local changed = (self.phase ~= new_phase) or (opts.force_new_decision == true)

    local previous_decision = self.decision_id
    if changed then self.pending_player_glass = nil end
    self.phase = new_phase
    self.active_seat = meta.active_seat
    self.decision_type = meta.decision_type
    if opts.prethink ~= true then
        self.prethink_glass = nil
        self.prethink_rule = nil
    end
    if new_phase ~= "round_settlement" then
        self.pending_shuffle_release_fn = nil
        self.pending_shuffle_release_win_id = nil
        self.pending_shuffle_release_deadline = 0.0
    end
    if new_phase == "player_turn" or new_phase == "player_select_glass" then
        self.shuffle_anim_active = false
        self.shuffle_ability = nil
        self:flush_deferred_shuffle_visuals("phase_" .. tostring(new_phase))
    end
    if opts.winner ~= nil then
        self.winner = opts.winner
    elseif new_phase ~= "match_over" then
        self.winner = nil
    end

    if meta.active_seat ~= nil and changed then
        self.decision_counter = self.decision_counter + 1
        local round_n = (self.latest_snapshot and self.latest_snapshot.game and self.latest_snapshot.game.round_number) or 0
        local turn_n = (self.latest_snapshot and self.latest_snapshot.game and self.latest_snapshot.game.turn_number) or 0
        self.decision_id = string.format(
            "d%d_r%d_t%d_%s",
            self.decision_counter,
            round_n,
            turn_n,
            new_phase
        )
    elseif meta.active_seat == nil then
        self.decision_id = nil
    end

    if changed and self.ipc then
        self.ipc:mark_dirty()
    end
    if changed then
        self:invalidate_directive_view()
        self:record_timeline("phase_changed", {
            previous_decision = previous_decision, callback_result = new_phase,
        })
    end
    return self.decision_id
end

-- ============================================================================
-- Hook Registration (Safe Deduplicated Blueprint & C++ Hooks)
-- ============================================================================

function action_executor:register_hook_once(hook_target, pre_cb, post_cb)
    if type(RegisterHook) ~= "function" then
        return false
    end
    if self.registered_hooks[hook_target] then
        return true
    end
    local ok, err = pcall(function()
        if post_cb then
            RegisterHook(hook_target, pre_cb, post_cb)
        else
            RegisterHook(hook_target, pre_cb)
        end
    end)
    if ok then
        self.registered_hooks[hook_target] = true
        if self.cfg.logging and self.cfg.logging.trace_hooks then
            self:log("Registered hook: " .. hook_target)
        end
        return true
    end
    if self.cfg.logging and self.cfg.logging.debug then
        self:log("Deferred hook (class not loaded yet): " .. hook_target .. " (" .. tostring(err) .. ")")
    end
    return false
end

-- RunSkill can outlive SelectTrickCard. The native TwoHand clip is still visible
-- when SelectGlassPlayer activates. Do not hand a live decision to the next seat
-- until that screen has gone, even if the ability has already been released.
function action_executor:cleanup_failed_skill_screen(reason)
    local screen = self.skill_screen
    self.skill_screen = nil
    if screen and is_valid(screen.widget) then
        local ok_iv, in_vp = safe_call(screen.widget, "IsInViewport")
        if ok_iv and in_vp then
            safe_call(screen.widget, "RemoveFromParent")
        end
    end
    self:log("Cleaned up skill_screen presentation (" .. tostring(reason) .. ").")
    self:record_timeline("presentation_cleanup", { callback_result = "skill_screen:" .. tostring(reason) })
    if self.ipc then
        self.ipc:mark_dirty()
    end
end

-- Match the existing stall diagnostic, beyond the longest (12 s) normal recovery gate.
-- This is a reporting deadline only. Native playback and its delegate remain untouched.
local TRICK_PROBE_TIMEOUT_S = 15.0

local function probe_media_flag(player, method_name)
    -- UE4SS UFunctions can be callable userdata. Protect lookup and invocation
    -- exactly as for other UObject methods. Unknown is not evidence of idle.
    local ok, value = safe_call(player, method_name)
    return ok and type(value) == "boolean", value
end

function action_executor:tick_skill_screen(now)
    local screen = self.skill_screen
    if not screen then return end
    now = now or os.clock()
    screen.started_at = screen.started_at or now

    -- Guard scene validity: if we left the match and no MainGameSubsystem exists, clean up immediately.
    if not self.was_in_match and not is_valid(safe_find_first("BCS_MainGameSubsystem")) then
        self:cleanup_failed_skill_screen("left_match")
        return
    end

    local player = screen.player
    if not is_valid(player) then
        self:cleanup_failed_skill_screen("media_player_invalid")
        return
    end

    if not is_valid(screen.widget) then
        screen.widget = nil
        for _, w in ipairs(safe_find_all("WB_MainGame_RunSkill_C")) do
            if is_valid(w) and same_uobj(safe_prop(w, "MediaPlayer", nil), player) then
                local ok_iv, in_vp = safe_call(w, "IsInViewport")
                if ok_iv and in_vp then
                    screen.widget = w
                    break
                end
            end
        end
    end

    local w = screen.widget
    local movie = self.trick_movie
    local awaiting_end = movie and not movie.finished
        and is_valid(movie.ability) and same_uobj(movie.ability, self.active_abilities.select_trick_card)
        and safe_prop(movie.ability, "bIsActive", true) ~= false
    -- RunSkill owns the native completion delegate. Detaching a mounted widget
    -- on a failed probe can strand SelectTrickCard permanently.
    -- Only consecutive failed ticks for this play count, even if UE reuses the ability.
    local failed_since = movie and movie.probe_failed_since
    if movie then movie.probe_failed_since = nil end
    local function probe_failed(reason)
        if awaiting_end then
            movie.probe_failed_since = failed_since or now
            screen.idle_since = nil
            if not screen.probe_warned then
                screen.probe_warned = true
                self:log("Waiting for native skill completion (" .. reason .. ").")
            end
            return
        end
        self:cleanup_failed_skill_screen(reason)
    end
    local ok_wvp, w_in_vp = false, false
    if is_valid(w) then
        ok_wvp, w_in_vp = safe_call(w, "IsInViewport")
        if not ok_wvp then
            probe_failed("widget_IsInViewport_error")
            return
        end
    end

    if is_valid(w) and w_in_vp then
        local ok_p, playing = probe_media_flag(player, "IsPlaying")
        if not ok_p then
            probe_failed("media_IsPlaying_error:" .. tostring(playing))
            return
        end
        if playing then
            screen.played = true
            screen.idle_since = nil
            return
        end
        local ok_pr, preparing = probe_media_flag(player, "IsPreparing")
        local ok_bf, buffering = probe_media_flag(player, "IsBuffering")
        local ok_ps, paused = probe_media_flag(player, "IsPaused")
        if not (ok_pr and ok_bf and ok_ps) then
            probe_failed("media_state_probe_error")
            return
        end
        if preparing or buffering or paused then
            screen.idle_since = nil
            return
        end
        -- The native end delegate can be unbound by the previous ability teardown.
        -- Retire immediately once the previous ability handed off; otherwise allow a grace window
        -- for pre-first-frame failure or missing end callback without forcibly skipping normal playback.
        if screen.played and not is_valid(self.active_abilities.select_trick_card) then
            safe_call(w, "RemoveFromParent")
            self:log("Released finished trick screen after native handoff")
            self.skill_screen = nil
            if self.ipc then self.ipc:mark_dirty() end
            return
        end
        screen.idle_since = screen.idle_since or now
        if (now - screen.idle_since) >= 1.5 then
            local why = screen.played and "missing_end_callback" or "pre_first_frame_failure"
            self:cleanup_failed_skill_screen(why)
        end
        return
    end

    -- Widget was never mounted (or already left viewport)
    if screen.played or (now - screen.started_at) >= 2.5 then
        local ok_p, playing = probe_media_flag(player, "IsPlaying")
        local ok_pr, preparing = probe_media_flag(player, "IsPreparing")
        local ok_bf, buffering = probe_media_flag(player, "IsBuffering")
        local ok_ps, paused = probe_media_flag(player, "IsPaused")
        if not (ok_p and ok_pr and ok_bf and ok_ps) then
            self:cleanup_failed_skill_screen("media_probe_error_no_widget")
            return
        end
        if playing or preparing or buffering or paused then
            return
        end
        self:cleanup_failed_skill_screen(screen.played and "widget_left_viewport" or "pre_first_frame_widget_missing")
    end
end

-- Native combos keep both coin abilities but only the first glass multiplier.
-- Adjust that live instance for rerolls and its already dealt copies for the first preview.
function action_executor:apply_fivefold_combo(main_game)
    if not self.directives:balance_active(self:directive_mode_context()) then return end
    local pair = safe_tarray(safe_prop(main_game, "CurrentFamSkills", nil))
    if not state_reader.is_fivefold_pair(pair[1], pair[2]) then return end

    for _, ability in ipairs(safe_find_all("BCS_FamSkillAbility_MultiplyGlassAlcohol")) do
        local previous = ability.Multiplier
        if ability.bIsActive and (previous == 2 or previous == 3) then
            main_game.CoinUsedMultiplier = 5
            main_game.FamCoinGainedMultiplier = 5
            ability.Multiplier = 5
            for _, drink in ipairs(safe_tarray(main_game.DrinkDeck)) do
                if not drink.bAlcoholFollowsBartender and drink.Alcohol == drink.DefaultAlcohol * previous then
                    drink.Alcohol = drink.DefaultAlcohol * 5
                end
            end
        end
    end
end

function action_executor:install_cpp_override_hooks()
    self:register_hook_once("/Script/Bacchus.BCS_MainGameSubsystem:ApplyFamSkillCombo",
        function() end, function(ctx) self:apply_fivefold_combo(ctx:get()) end)
    self:register_hook_once("/Script/MediaAssets.MediaPlayer:OpenSource", function(ctx, source_param)
        if not self.trick_movie and not self.directives:pukey_kiss_active(self:directive_mode_context()) then return end
        local ok_s, source = pcall(function() return source_param and source_param:get() end)
        if not ok_s or not is_valid(source) then return end
        local ok_n, name = pcall(function() return source:GetFName():ToString() end)
        if not ok_n or type(name) ~= "string" or not name:match("^T_PLAYER_") then return end
        local ok_mp, mp = pcall(function() return ctx and ctx:get() end)
        if not ok_mp or not is_valid(mp) then return end
        if self.trick_movie then self.skill_screen = { player = mp, started_at = os.clock(), played = false } end
        if name == "T_PLAYER_PUKEYKISS_A" and self.directives:pukey_kiss_active(self:directive_mode_context()) then
            -- Decide once, before the clip. Drink uses the very same roll.
            self.pukey_roll = math.random()
            if self.pukey_roll >= 0.5 and not self.ipc:is_fast_forward() and self.ui and type(self.ui.use_counter_movie) == "function" then
                local ok_cm, err_cm = pcall(self.ui.use_counter_movie, self.ui, mp, source_param)
                if not ok_cm then
                    self:log("use_counter_movie error isolated: " .. tostring(err_cm))
                end
            end
        end
    end)

    local overrides = self.cfg.probe_overrides or {}

    -- Guard TransitionToNextState during intentional Goddess hold-cancel (e.g. SuggestChangeRules)
    -- and redirect SelectGlassPlayer -> SelectedGlassBoth directly under prohibition (Path 1).
    local trans_fn = overrides.transition_to_next_state_fn
        or "/Script/Bacchus.BCS_MainGameStateAbility:TransitionToNextState"
    self:register_hook_once(trans_fn, function(ctx)
        local ability = ctx and ctx:get()
        local policy = self:resolve_goddess_glass_policy("TransitionToNextState")
        if policy.flow_mode == "prohibition_passthrough" and same_uobj(ability, self.active_abilities.select_glass_player) then
            local both = self:load_or_find_class(self.cfg.assets.lifecycle_abilities.selected_glass_both, true)
            if is_valid(both) then
                pcall(function() ability.NextStateAbilityClass = both end)
                self:record_timeline("prohibition_direct_transition", {
                    native_ability = "SelectGlassPlayer",
                    native_stage = "transition",
                    callback_result = "redirected_to_SelectedGlassBoth",
                })
            end
        elseif is_valid(ability) and self.suppress_next_transition_ability == ability then
            pcall(function()
                ability.NextStateAbilityClass = nil
            end)
            self:log("Guarded TransitionToNextState on held Goddess ability.")
        end
    end)

    -- Pattern A belt-and-suspenders post-hook: override UBCS_BartenderSelectGlassAlgorithmDataAsset::SelectGlass
    local algo_fn = overrides.bartender_select_glass_fn
        or "/Script/Bacchus.BCS_BartenderSelectGlassAlgorithmDataAsset:SelectGlass"
    self:register_hook_once(
        algo_fn,
        function() end,
        function(_, _, _, _, return_val_param)
            local policy = self:resolve_goddess_glass_policy("AlgoSelectGlass")
            if policy.inject_buffered_glass and is_valid(self.buffered_goddess_glass) then
                local chosen = self.buffered_goddess_glass
                pcall(function()
                    if return_val_param and return_val_param.set then
                        return_val_param:set(chosen)
                    end
                end)
                self:log("Overrode BartenderSelectGlassAlgorithmDataAsset:SelectGlass with MCP-chosen glass!")
                return chosen
            end
        end
    )

    -- Pattern B C++ post-hook: override UBCS_MainGameSubsystem::SelectRandomFamSkillItem
    -- Note (Bacchus.hpp L5174): SelectRandomFamSkillItem() is void and mutates LastSuggestedFamSkill /
    -- PendingNextFamSkill directly on UBCS_MainGameSubsystem! Overwrite both fields in post-hook.
    local rand_rule_fn = overrides.select_random_fam_skill_fn
        or "/Script/Bacchus.BCS_MainGameSubsystem:SelectRandomFamSkillItem"
    self:register_hook_once(
        rand_rule_fn,
        function() end,
        function(ctx, return_val_param)
            if is_valid(self.buffered_goddess_rule) then
                local chosen = self.buffered_goddess_rule
                local mg = ctx and ctx:get()
                if is_valid(mg) then
                    pcall(function()
                        mg.LastSuggestedFamSkill = chosen
                        mg.PendingNextFamSkill = chosen
                    end)
                end
                pcall(function()
                    if return_val_param and return_val_param.set then
                        return_val_param:set(chosen)
                    end
                end)
                self:log("Overrode SelectRandomFamSkillItem (LastSuggestedFamSkill & PendingNextFamSkill) with MCP-chosen Femme rule!")
                return chosen
            end
        end
    )

    -- Pattern A C++ authoritative pre-hook on ABCS_GlassPlacementHandler::TakeSelectedGlass(Selector, EffectToDrink):
    -- 1. Guarantees Femme ALWAYS drinks the exact MCP-chosen glass even if Blueprint GA_Fam_SelectGlass_C:Select(Glass)
    --    ignores param:set() in RE-UE4SS v4.0.0!
    -- 2. Authoritatively records every consumed drink (both Player & Bartender, including 双杯双饮) into A4 public history!
    self:register_hook_once("/Script/Bacchus.BCS_GlassPlacementHandler:TakeSelectedGlass", function(ctx, selector_param)
        local handler = ctx and ctx:get()
        local selector = selector_param and selector_param:get()
        local main_game = safe_find_first("BCS_MainGameSubsystem")
        if not is_valid(handler) or not is_valid(selector) or not is_valid(main_game) then
            return
        end
        local player = safe_prop(main_game, "Player", nil)
        local bartender = safe_prop(main_game, "Bartender", nil)
        local is_bartender = is_valid(bartender) and same_uobj(selector, bartender)
        local is_player = is_valid(player) and same_uobj(selector, player)

        local policy = is_bartender and self:resolve_goddess_glass_policy("TakeSelectedGlass") or nil
        if is_bartender and policy and not policy.goddess_actually_drinks then
            -- Prohibition / kiss skip: NEVER inject stale buffered/committed glass, and deselect any
            -- native pass-through glass BEFORE TakeSelectedGlass consumes it so Goddess takes 0 drinks
            -- and has zero drink history / TP / special drink side effects!
            self.buffered_goddess_glass = nil
            self.committed_goddess_glass = nil
            local deselected = 0
            for _, g in ipairs(safe_tarray(safe_prop(handler, "GlassesOnBoard", nil))) do
                if is_valid(g) then
                    local sb = safe_prop(g, "SelectedBy", nil)
                    if is_valid(sb) and same_uobj(sb, bartender) then
                        safe_call(g, "Deselect")
                        pcall(function() g.IsSelected = false end)
                        deselected = deselected + 1
                    end
                end
            end
            self:record_timeline("take_selected_glass_skipped", {
                native_ability = "TakeSelectedGlass",
                native_stage = "commit",
                callback_result = string.format("%s:deselected=%d", tostring(policy.flow_mode), deselected),
            })
            return
        end

        if is_bartender and is_valid(self.committed_goddess_glass) then
            local chosen = self.committed_goddess_glass
            self.committed_goddess_glass = nil
            local chosen_sb = safe_prop(chosen, "SelectedBy", nil)
            local chosen_already_selected = is_valid(chosen_sb) and same_uobj(chosen_sb, bartender)
            if not chosen_already_selected then
                for _, g in ipairs(safe_tarray(safe_prop(handler, "GlassesOnBoard", nil))) do
                    if is_valid(g) then
                        local sb = safe_prop(g, "SelectedBy", nil)
                        if is_valid(sb) and same_uobj(sb, bartender) and not same_uobj(g, chosen) then
                            safe_call(g, "Deselect")
                            pcall(function() g.IsSelected = false end)
                        end
                    end
                end
                pcall(function() chosen.IsSelected = false end)
                safe_call(chosen, "Select", bartender)
                local dd = safe_prop(chosen, "DrinkData", nil)
                local alc = is_valid(dd) and safe_prop(dd, "Alcohol", -1) or -1
                self:log(string.format("C++ TakeSelectedGlass pre-hook enforced MCP-chosen Goddess glass (Alcohol=%s)!", tostring(alc)))
            else
                self:log("C++ TakeSelectedGlass pre-hook confirmed MCP-chosen Goddess glass already selected (preserving any multi-glass selection).")
            end
        end

        if is_player or is_bartender then
            local seat_name = is_player and "player" or "goddess"
            for _, g in ipairs(safe_tarray(safe_prop(handler, "GlassesOnBoard", nil))) do
                if is_valid(g) then
                    local sb = safe_prop(g, "SelectedBy", nil)
                    if is_valid(sb) and same_uobj(sb, selector) then
                        if is_player then
                            self:note_cheer_player_drink(g)
                        end
                        self:record_consumed_glass(seat_name, g)
                    end
                end
            end
        end
    end)

    -- A4 Public History C++ hook: record human/AI trick plays via UBCS_MainGameSubsystem::NotifyTrickUsed
    local notify_trick_fn = overrides.notify_trick_used_fn
        or "/Script/Bacchus.BCS_MainGameSubsystem:NotifyTrickUsed"
    self:register_hook_once(notify_trick_fn, function(_, skill_param)
        self.player_used_trick_this_turn = true
        -- Immediately close post-shuffle peek window if player already used a trick card!
        self:close_goddess_optional_window(false)
        local asset = skill_param and skill_param:get()
        if is_valid(asset) then
            self.last_notified_trick_asset = asset
            self:record_trick_used(asset, self.pending_trick_target_glass, 0)
        end
        -- v2.0: every card a human or an MCP Player actually ran (design §2.1 response 3, §3.3 ①)
        self:on_player_card_played(asset)
    end)

    -- v2.0 single native commit point for BOTH seats: ABCS_Glass::Select(Selector).
    -- A Player lock resolves the dare, cancels a pending deal and pre-buffers the glass the Goddess must
    -- drink (敢留反锁 / force_glass / goddess_first); a glass reserved for her can never be taken by the Player.
    -- Stage 3 pre-think post-hook: once Player commits a glass, open goddess_turn immediately during pickup anim!
    local function select_hook(step, on_player)
        return function(ctx, selector_param)
            local op = self:trace_glass(step, "begin")
            local glass = ctx and ctx:get()
            if not is_valid(glass) then
                self:trace_glass(step, "end", op, "invalid_glass")
                return
            end
            local selector = selector_param and selector_param:get()
            local main_game = safe_find_first("BCS_MainGameSubsystem")
            local player = safe_prop(main_game, "Player", nil)
            if same_uobj(selector, player) then
                on_player(glass, selector_param, main_game)
            end
            self:trace_glass(step, "end", op)
        end
    end
    self:register_hook_once("/Script/Bacchus.BCS_Glass:Select",
        select_hook("native_select_pre", function(glass, selector_param, main_game)
            self:on_player_glass_select(glass, selector_param, main_game)
        end),
        select_hook("native_select_post", function(glass, _, main_game)
            self:on_player_glass_selected_post(glass, main_game)
        end)
    )

    self:register_hook_once("/Script/Bacchus.BCS_Glass:OpenToPlayer",
        function(ctx)
            self:on_glass_opening_to_player(ctx and ctx:get())
        end,
        function(ctx)
            self:on_glass_opened_to_player(ctx and ctx:get())
        end
    )

    -- Stage alcohol modifiers before Drink applies the gain, so native bust checks see the adjusted result.
    self:register_hook_once("/Script/Bacchus.BCS_DrinkerStatusComponent:Drink",
        function(ctx, drinks_param, effects_param)
            self:on_drinker_drink_pre(ctx and ctx:get(), drinks_param, effects_param)
        end,
        function(ctx)
            self:on_drinker_drink_post(ctx and ctx:get())
        end
    )
    self:register_hook_once("/Script/Bacchus.BCS_MainGameSubsystem:PayFamRuleChangeCost",
        function(ctx) self:on_rule_reroll_payment(ctx and ctx:get()) end,
        function() self:on_rule_reroll_paid() end)

    -- Pure Battle Save Guard: if the engine auto-saves (AsyncSaveData) while Pure Battle Mode has
    -- mutated UBCS_PlayerProgressSubsystem in memory, immediately schedule a pristine GameData.sav disk restore!
    self:register_hook_once("/Script/Bacchus.BCS_PlayerProgressSubsystem:AsyncSaveData", function()
        if self.pb_disk_guard then
            self:log("[PureBattle][SaveGuard] Intercepted engine AsyncSaveData during Pure Battle Mode; protecting GameData.sav on disk!")
            self:schedule_save_guard_disk_restore("async_save_intercepted")
        end
    end)

    -- Boot-level C++ Title entry hooks (#6 Finding 1A): eliminate the 0.6s Title UI poll race
    -- so clicking Continue / New Game / Challenge ALWAYS clears leaked pure_battle_mode & fast_forward
    -- unless Pure Battle's own Title launcher is actively initiating a Pure Battle session.
    local function on_native_title_cpp_entry(entry_name)
        if self.ui and (self.ui._launching_pure_battle_via_title
            or os.clock() < (self.ui._launching_pure_battle_until or 0.0)) then
            return
        end
        self:close_pure_battle_for_title("native_title_" .. entry_name)
        if self.ipc and (self.ipc:is_pure_battle_mode() or self.ipc:is_fast_forward()) then
            self.ipc:set_ui_settings({ pure_battle_mode = false, fast_forward = false })
            if self.ui and type(self.ui.refresh_control_bar) == "function" then
                pcall(self.ui.refresh_control_bar, self.ui)
            end
            self:log("[PureBattle] Native C++ Title entry (" .. entry_name .. ") cleared pure_battle_mode & fast_forward.")
        end
    end
    for _, title_fn in ipairs({
        "PrepareNormalContinueFromTitle",
        "ResetProgressForNewGame",
        "StartChallengeFromTitle",
    }) do
        self:register_hook_once("/Script/Bacchus.BCS_PlayerProgressSubsystem:" .. title_fn, function()
            on_native_title_cpp_entry(title_fn)
        end)
    end

    -- A Continue can resume search without Start. Both entry points schedule
    -- the same guarded handoff, without retaining a UObject from this hook.
    self:register_hook_once("/Script/Bacchus.BCS_SearchModeSubsystem:Start", function(ctx)
        local search = ctx and ctx:get()
        if is_valid(search) then
            self:schedule_pure_battle_rematch("search_mode_intercepted", 250, search)
        end
    end)
end

function action_executor:install_blueprint_ability_hooks()
    local assets = self.cfg.assets or {}
    local states = assets.state_abilities or {}
    local goddess_abs = assets.goddess_abilities or {}
    local overrides = self.cfg.probe_overrides or {}

    -- Pattern A PRIMARY live-verified hooks on GA_Fam_SelectGlass_C (runs on Bartender.AbilitySystem):
    -- 1. If GA_MainGameState_SelectGlassBartender_C is currently held awaiting MCP Goddess decision,
    --    immediately cancel GA_Fam_SelectGlass_C too so native AI never touches any glass during hold!
    -- 2. When MCP Goddess commits a glass, pre-hook GA_Fam_SelectGlass_C:Select(GlassParam) to
    --    override GlassParam with the exact MCP-chosen glass while keeping all native animations/Cheer!
    if goddess_abs.select_glass and self:load_or_find_class(goddess_abs.select_glass) then
        self:register_hook_once(goddess_abs.select_glass .. ":K2_ActivateAbility", function(ctx)
            local fam_ab = ctx and ctx:get()
            self.active_fam_select_glass = fam_ab
            local policy = self:resolve_goddess_glass_policy("GA_Fam_SelectGlass:Activate")
            self:record_timeline("native_ability_enter", {
                native_ability = "GA_Fam_SelectGlass",
                native_stage = "enter",
                callback_result = policy.flow_mode,
            })
            if policy.flow_mode == "prohibition_passthrough" or policy.flow_mode == "kiss_skip" then
                -- Safe native pass-through: never inject stale glass, never cancel/hold, allow native transition.
                self.buffered_goddess_glass = nil
                self.committed_goddess_glass = nil
                return
            end
            if policy.flow_mode == "fast_single_glass" then
                -- Check lone-glass auto-pass BEFORE cancelling GA_Fam_SelectGlass_C!
                if self:try_prepare_fast_goddess_glass() then
                    return
                end
                policy = self:resolve_goddess_glass_policy("GA_Fam_SelectGlass:ActivatePostFast")
            end
            if policy.cancel_native then
                if is_valid(fam_ab) then
                    safe_call(fam_ab, "K2_CancelAbility")
                    self:log("Cancelled GA_Fam_SelectGlass_C synchronously on Bartender ASC while awaiting /mcp/goddess decision.")
                    self:record_timeline("native_ability_cancel", {
                        native_ability = "GA_Fam_SelectGlass",
                        native_stage = "cancel",
                        callback_result = "awaiting_mcp_goddess",
                    })
                end
            end
        end)

        local fam_commit_fn = overrides.fam_select_glass_commit_fn
            or (goddess_abs.select_glass .. ":Select")
        self:register_hook_once(fam_commit_fn, function(_, glass_param)
            local policy = self:resolve_goddess_glass_policy("GA_Fam_SelectGlass:Select")
            if policy.flow_mode == "prohibition_passthrough" or policy.flow_mode == "kiss_skip" then
                -- Prohibition Path 2: let native Select complete the transition without nil-ing or injecting stale cache.
                self.buffered_goddess_glass = nil
                self.committed_goddess_glass = nil
                self:record_timeline("native_ability_commit", {
                    native_ability = "GA_Fam_SelectGlass:Select",
                    native_stage = "commit",
                    callback_result = policy.flow_mode,
                })
                return
            end
            if policy.inject_buffered_glass and is_valid(self.buffered_goddess_glass) then
                local chosen = self.buffered_goddess_glass
                self.buffered_goddess_glass = nil
                pcall(function()
                    if glass_param and glass_param.set then
                        glass_param:set(chosen)
                    end
                end)
                self:log("Overrode GA_Fam_SelectGlass_C:Select(Glass) with MCP-chosen glass!")
                self:record_timeline("native_ability_commit", {
                    native_ability = "GA_Fam_SelectGlass:Select",
                    native_stage = "commit",
                    callback_result = "injected_mcp_glass",
                })
            elseif self.goddess_select_replay_active then
                -- Multi-glass Goddess turn (e.g. 0005 错乱之钟 Bell of Confusion): 1st glass already applied
                -- buffered_goddess_glass; allow subsequent GA_Fam_SelectGlass_C inside the committed replay!
                self:log("Allowed secondary GA_Fam_SelectGlass_C:Select during committed Goddess multi-glass replay.")
                self:record_timeline("native_ability_commit", {
                    native_ability = "GA_Fam_SelectGlass:Select",
                    native_stage = "commit",
                    callback_result = "multi_glass_replay",
                })
            elseif self.bypass_fam_select_glass_active then
                -- Allow native fallback_turn / lease-drop pick to commit cleanly, then re-arm pre-hold guard.
                self.bypass_fam_select_glass_active = false
                self:record_timeline("native_ability_commit", {
                    native_ability = "GA_Fam_SelectGlass:Select",
                    native_stage = "commit",
                    callback_result = "bypass_native",
                })
            elseif policy.suppress_native_select then
                -- Prevent native pre-hold pick from sticking while awaiting /mcp/goddess command!
                local picked = glass_param and glass_param:get()
                pcall(function()
                    if glass_param and glass_param.set then
                        glass_param:set(nil)
                    end
                end)
                if is_valid(picked) then
                    local cap_mgen, cap_tgen, cap_hold = self.match_gen, self.table_gen, self.goddess_hold
                    local do_deselect = function()
                        if self.match_gen ~= cap_mgen or self.table_gen ~= cap_tgen then
                            self:record_timeline("stale_callback_ignored", {
                                native_ability = "GA_Fam_SelectGlass:Select",
                                callback_result = "stale_glass_deselect",
                            })
                            return
                        end
                        if self:is_prohibition_active() then
                            return
                        end
                        if cap_hold ~= nil and self.goddess_hold ~= cap_hold then
                            return
                        end
                        if is_valid(self.committed_goddess_glass) and same_uobj(picked, self.committed_goddess_glass) then
                            return
                        end
                        if is_valid(picked) then
                            -- Only deselect if still owned by Bartender (never undo a Player-selected glass!)
                            local mg = safe_find_first("BCS_MainGameSubsystem")
                            local bt = is_valid(mg) and safe_prop(mg, "Bartender", nil) or nil
                            local sb = safe_prop(picked, "SelectedBy", nil)
                            if (not is_valid(bt)) or (is_valid(sb) and same_uobj(sb, bt)) then
                                safe_call(picked, "Deselect")
                                pcall(function() picked.IsSelected = false end)
                            end
                        end
                    end
                    if type(ExecuteInGameThread) == "function" then
                        ExecuteInGameThread(do_deselect)
                    else
                        do_deselect()
                    end
                end
                self:log("Suppressed & deselected native pre-hold glass during Goddess MCP hold.")
                self:record_timeline("native_ability_cancel", {
                    native_ability = "GA_Fam_SelectGlass:Select",
                    native_stage = "cancel",
                    callback_result = "suppressed_pre_hold_glass",
                })
            end
        end)
    end

    -- 1. Player Select Trick Card (canonical "player_turn")
    if states.select_trick_card and self:load_or_find_class(states.select_trick_card) then
        self:register_hook_once(states.select_trick_card .. ":K2_ActivateAbility", function(ctx)
            local ability = ctx and ctx:get()
            self.active_abilities.select_trick_card = ability
            self.rematch_started_signal = true
            self.committed_goddess_glass = nil
            self.bypass_fam_select_glass_active = false
            self.goddess_select_replay_active = false
            self.active_trick_target_ability = nil
            self.trick_ends_player_turn_until = 0.0
            self.twohand_active_this_turn = false
            self.skip_player_glass_active = false
            player_glass.reset(self)
            self.glass_settle_state = nil
            self.prethink_glass = nil
            self.buffered_goddess_glass_is_prethink = false
            self.prethink_glass_attempted_this_table = false
            self.player_played_twohand_this_table = false
            self.player_played_bell_this_table = false
            -- Capture any unresolved drinks from previous turn. Preserve an early Stage-1
            -- shuffle window opened during ShuffleDrinksOnBoard for this table!
            self:record_last_drinks()
            if self.shuffle_prethink_table_gen ~= self.table_gen then
                self:reset_turn_peek_state()
            end
            -- Zero-interference passive mode: if NO MCP seat is claimed, skip settle-polling loops completely!
            if type(LoopInGameThreadWithDelay) == "function"
                and self.ipc and (not self.ipc:has_any_active_seat()) then
                self:flush_deferred_shuffle_visuals("passive_player_turn")
                self:set_phase("player_turn", { force_new_decision = true })
                return
            end
            local settle_attempts = 0
            local cap_mgen, cap_tgen = self.match_gen, self.table_gen
            local function is_select_trick_still_primary()
                if self.match_gen ~= cap_mgen or self.table_gen ~= cap_tgen then
                    return false
                end
                if not same_uobj(self.active_abilities.select_trick_card, ability) then
                    return false
                end
                if (not is_valid(ability)) or safe_prop(ability, "bIsActive", true) == false then
                    return false
                end
                -- BUG-08 guard: on 0-hand / Hangover turns, SelectTrickCard immediately hands off to
                -- SelectGlassPlayer (or SelectGlassBartender). Never overwrite player_select_glass back to player_turn!
                local sg = self.active_abilities.select_glass_player
                if is_valid(sg) and safe_prop(sg, "bIsActive", true) ~= false then
                    return false
                end
                if self.goddess_hold ~= nil or self.phase == "player_select_glass" or self.phase == "goddess_turn" then
                    return false
                end
                return true
            end
            local function publish_player_turn()
                if not is_select_trick_still_primary() then
                    return
                end
                if self.phase == "player_turn" or self.pending_shuffle_release_fn ~= nil then
                    return
                end
                self:publish_player_input("player_turn")
            end
            local function try_publish_turn()
                settle_attempts = settle_attempts + 1
                if not is_select_trick_still_primary() then
                    return
                end
                if self.phase == "player_turn" or self.pending_shuffle_release_fn ~= nil then
                    return
                end
                if (not self:are_glasses_settled(os.clock())) and settle_attempts < 15 then
                    self:defer_gt(150, try_publish_turn)
                    return
                end
                -- Cups have landed: flush any deferred Stage-1 peek banner / push glow / dialogue naturally!
                self:flush_deferred_shuffle_visuals("glasses_settled")
                -- If Stage-1 early shuffle window is STILL open (AI still thinking), attach release gate
                -- to the existing window instead of opening a duplicate window!
                if self.goddess_optional_window and self.goddess_optional_window.open == true then
                    if self.phase ~= "round_settlement" then
                        self:set_phase("round_settlement")
                    end
                    local cfg_hold = self.ipc and self.ipc:get_shuffle_window_hold_seconds() or 0.0
                    local max_hold_s = (cfg_hold and cfg_hold > 0.01) and cfg_hold or 45.0
                    self.pending_shuffle_release_fn = publish_player_turn
                    self.pending_shuffle_release_win_id = self.goddess_optional_window.window_id
                    self.pending_shuffle_release_deadline = os.clock() + max_hold_s
                    self:log(string.format(
                        "Attached post-shuffle player_turn gate to in-flight early window (%s, safety_cap=%.1fs).",
                        tostring(self.goddess_optional_window.window_id),
                        max_hold_s
                    ))
                    return
                end
                -- Hell Mode (Balanced Single-Peek Gate): fallback open if early shuffle window did not run!
                local peek_blocked, peek_block_reason = self:is_peek_blocked_by_rule_turn(nil)
                if self.ipc
                    and self.ipc:is_goddess_can_peek()
                    and self.ipc:is_seat_mcp_active("goddess")
                    and (not peek_blocked)
                    and (not self.shuffle_window_offered_this_turn)
                    and (not self.player_used_trick_this_turn) then
                    if self.phase ~= "round_settlement" then
                        self:set_phase("round_settlement")
                    end
                    local win_id = self:open_goddess_shuffle_window()
                    local cfg_hold = self.ipc:get_shuffle_window_hold_seconds()
                    local max_hold_s = (cfg_hold and cfg_hold > 0.01) and cfg_hold or 45.0
                    self.pending_shuffle_release_fn = publish_player_turn
                    self.pending_shuffle_release_win_id = win_id
                    self.pending_shuffle_release_deadline = os.clock() + max_hold_s
                    self:log(string.format(
                        "Holding player_turn for post-shuffle Goddess perception window (%s, safety_cap=%.1fs).",
                        tostring(win_id),
                        max_hold_s
                    ))
                    return
                elseif peek_blocked and self.ipc and self.ipc:is_goddess_can_peek() then
                    self.shuffle_window_offered_this_turn = true
                    self:log("Skipping post-shuffle Goddess peek window (" .. tostring(peek_block_reason) .. ").")
                end
                publish_player_turn()
            end
            -- Gate initial player_turn publish until ShuffleDrinksOnBoard & BP_Glass locations settle!
            self:defer_gt(200, try_publish_turn)
        end)
        self:register_hook_once(states.select_trick_card .. ":K2_OnEndAbility", function(ctx)
            local ability = ctx and ctx:get()
            if same_uobj(self.active_abilities.select_trick_card, ability) then
                self.active_abilities.select_trick_card = nil
            end
            if self.trick_movie and same_uobj(self.trick_movie.ability, ability) then
                self.trick_movie = nil
            end
            self:close_goddess_optional_window()
        end)
        self:register_hook_once(states.select_trick_card .. ":On End Skill Item Movie", function(ctx)
            self.last_trick_card_clock = os.clock()
            local ability = ctx and ctx:get()
            if self.trick_movie then
                if same_uobj(self.trick_movie.ability, ability) then
                    self.trick_movie.finished = true
                end
                return
            end
            if same_uobj(self.active_abilities.select_trick_card, ability) then
                self:resume_player_after_trick("On End Skill Item Movie")
            end
        end)
    end

    -- 2. Player Select Glass
    if states.select_glass_player and self:load_or_find_class(states.select_glass_player) then
        local function on_select_glass_enter(ctx)
            local ability = ctx and ctx:get()
            if not is_valid(ability) then
                self.pending_player_glass = nil
                self:trace_glass("select_glass_enter", "skip", nil, "invalid_ability")
                return
            end
            if same_uobj(self.active_abilities.select_glass_player, ability) then
                self:trace_glass("select_glass_enter", "skip", nil, "already_active")
                return
            end
            self.active_abilities.select_glass_player = ability
            self.trick_ends_player_turn_until = 0.0
            self:flush_deferred_shuffle_visuals("select_glass_player")
            self:close_goddess_optional_window()
            self:record_timeline("native_ability_enter", {
                native_ability = "SelectGlassPlayer",
                native_stage = "enter",
            })
            -- v2.0 ①「这回合你先选」: SelectGlassPlayer only opened to hand the table to the Goddess first
            if self:is_goddess_first_awaiting() then
                if self.phase ~= "goddess_turn" then
                    self:publish_goddess_first_wait()
                end
                return
            end

            if player_glass.activate(self, ability, overrides) then return end

            -- Breakthrough (0006 碎杯破局) briefly activates SelectGlassPlayer_C before native BP
            -- skips straight to SelectGlassBartender_C; defer 350ms so we never emit a spurious player_select_glass!
            if self.skip_player_glass_active then
                local cap_mgen, cap_tgen = self.match_gen, self.table_gen
                self:defer_gt(350, function()
                    if self.match_gen ~= cap_mgen or self.table_gen ~= cap_tgen then return end
                    if same_uobj(self.active_abilities.select_glass_player, ability)
                        and is_valid(ability)
                        and safe_prop(ability, "bIsActive", true) ~= false
                        and self.goddess_hold == nil
                        and self.phase ~= "goddess_turn" then
                        self.skip_player_glass_active = false
                        self:publish_player_input("player_select_glass")
                    end
                end)
                return
            end

            self:publish_player_input("player_select_glass")
        end
        self:register_hook_once(states.select_glass_player .. ":K2_ActivateAbility", function(ctx)
            local op = self:trace_glass("select_glass_enter", "begin")
            on_select_glass_enter(ctx)
            self:trace_glass("select_glass_enter", "end", op)
        end)
        self:register_hook_once(states.select_glass_player .. ":K2_OnEndAbility", function(ctx)
            local ability = ctx and ctx:get()
            if same_uobj(self.active_abilities.select_glass_player, ability) then
                self.active_abilities.select_glass_player = nil
                self.pending_player_glass = nil
            end
            self:record_timeline("native_ability_end", {
                native_ability = "SelectGlassPlayer",
                native_stage = "end",
            })
        end)
    end

    -- 3. Player Choose Skill Item (Level-up ChoiseSkillItem + DrawCard)
    if states.choose_skill_item and self:load_or_find_class(states.choose_skill_item) then
        self:register_hook_once(states.choose_skill_item .. ":K2_ActivateAbility", function(ctx)
            local ability = ctx and ctx:get()
            self.active_abilities.choose_skill_item = ability
            self:set_phase("player_choose_skill_item", { force_new_decision = true })
            self.ipc:push_event("phase_changed", "player", "Player must choose a skill item.", { phase = "player_choose_skill_item" }, "player")
        end)
        self:register_hook_once(states.choose_skill_item .. ":K2_OnEndAbility", function(ctx)
            local ability = ctx and ctx:get()
            if same_uobj(self.active_abilities.choose_skill_item, ability) then
                self.active_abilities.choose_skill_item = nil
            end
        end)
    end

    -- Live gauntlet verified: GA_MainGameState_DrawCard_C is an AUTOMATIC draw animation
    -- (awards all drawn cards automatically into hand without player choice), NOT a manual choice!
    -- Only GA_MainGameState_ChoiseSkillItem_C emits player_choose_skill_item.
    local draw_card_path = assets.lifecycle_abilities and assets.lifecycle_abilities.draw_card
    if draw_card_path and self:load_or_find_class(draw_card_path) then
        self:register_hook_once("/Script/Bacchus.BCS_HandCardsWidget:EnterDiscardMode",
            function() end, function(ctx) self:bind_native_discard(ctx:get()) end)
        self:register_hook_once("/Script/Bacchus.BCS_HandCardsWidget:ConfirmDiscard",
            function(ctx) self:begin_native_discard(ctx:get()) end,
            function(ctx) self:end_native_discard(ctx:get()) end)
        self:register_hook_once(draw_card_path .. ":K2_ActivateAbility", function(ctx)
            local ability = ctx and ctx:get()
            self.active_abilities.draw_card = ability
            self:settle_pending_cheer_if_inactive("draw_card_activated")
            self:reserve_draw_slot()
            self.overflow_confirmed_widget = nil
            -- Stage 2: preserve an in-flight prethink_rule across DrawCard; otherwise try opening it now!
            if self.prethink_rule == nil then
                self:set_phase("round_settlement")
                self:try_start_prethink_propose_rule("draw_card_activated")
            end
            self.ipc:push_event("cards_drawn", "player", "Darling automatically drew trick card(s).", { phase = self.phase }, "player")
        end)
        self:register_hook_once(draw_card_path .. ":K2_OnEndAbility", function(ctx)
            local ability = ctx and ctx:get()
            if same_uobj(self.active_abilities.draw_card, ability) then
                self:cleanup_native_discard("draw_card_ended")
                self.active_abilities.draw_card = nil
            end
        end)
    end

    -- 4. Goddess Select Glass (Async Non-Blocking Hijack Pattern A)
    -- Live UE 5.8 / RE-UE4SS v4.0.0 verified: Blueprint script hooks fire only a single callback.
    -- Cancel on the next ExecuteInGameThread tick (inside on_goddess_ability_activate) so the
    -- Blueprint WaitDelay latent task has started and K2_CancelAbility cleanly aborts it before
    -- GA_Fam_SelectGlass ever runs!
    if states.select_glass_bartender and self:load_or_find_class(states.select_glass_bartender) then
        self:register_hook_once(states.select_glass_bartender .. ":K2_ActivateAbility", function(ctx)
            local ability = ctx and ctx:get()
            self.active_abilities.select_glass_bartender = ability
            self.trick_ends_player_turn_until = 0.0
            self.skip_player_glass_active = false
            self:close_goddess_optional_window()
            self:on_goddess_ability_activate("select_glass", states.select_glass_bartender, ability)
        end)
        self:register_hook_once(states.select_glass_bartender .. ":K2_OnEndAbility", function(ctx)
            local ability = ctx and ctx:get()
            if same_uobj(self.active_abilities.select_glass_bartender, ability) then
                self.active_abilities.select_glass_bartender = nil
                if self.goddess_hold == nil and not is_valid(self.buffered_goddess_glass) then
                    self.goddess_select_replay_active = false
                end
            end
            if same_uobj(self.suppress_next_transition_ability, ability) then
                self.suppress_next_transition_ability = nil
            end
            self:record_timeline("native_ability_end", {
                native_ability = "SelectGlassBartender",
                native_stage = "end",
            })
        end)
    end

    -- 5. Goddess Suggest Change Rules (Async Non-Blocking Hijack Pattern B + Player Respond Rule)
    -- Live gauntlet verified (#38): SuggestChangeRules activates EVERY turn to check if the
    -- Femme Rule Gauge is full (or ForceSuggest == true). When neither is true, it immediately
    -- transitions to PlayDrinkToBoard without proposing a rule — do NOT hijack or emit
    -- player_respond_rule on non-proposal turns!
    if states.suggest_change_rules and self:load_or_find_class(states.suggest_change_rules) then
        self:register_hook_once(states.suggest_change_rules .. ":K2_ActivateAbility", function(ctx)
            local ability = ctx and ctx:get()
            self.active_abilities.suggest_change_rules = ability
            self:settle_pending_cheer_if_inactive("suggest_change_rules_activated")
            local main_game = safe_find_first("BCS_MainGameSubsystem")
            local gauge_full = false
            if is_valid(main_game) then
                local ok_gf, res_gf = safe_call(main_game, "IsFamRuleGaugeFull")
                gauge_full = (ok_gf and res_gf == true)
            end
            local force_suggest = is_valid(ability) and (safe_prop(ability, "ForceSuggest", false) == true)
            -- v2.0 ④「你别喝了」: the table-end proposal is owed ONCE even when the gauge fill did not take.
            -- Allow the committed re-activation (propose_rule_commit_in_flight) to set ForceSuggest, and
            -- latch prohibition_proposal_triggered_this_table ONLY once the proposal actually commits (not held).
            if self.directives.rage_pending > 0
                and (not self.prohibition_proposal_triggered_this_table or self.propose_rule_commit_in_flight)
                and is_valid(ability) and not gauge_full then
                force_suggest = true
                pcall(function() ability.ForceSuggest = true end)
            end
            if not gauge_full and not force_suggest then
                -- Non-proposal turn: discard any stale pre-thought proposal state cleanly
                local was_prethinking = (self.prethink_rule ~= nil)
                self.prethink_rule = nil
                self.prethink_rule_committed = nil
                self.prethink_rule_bypass_once = false
                self.buffered_goddess_rule = nil
                self.propose_rule_commit_in_flight = false
                if was_prethinking or self.phase == "goddess_propose_rule" then
                    self:set_phase("round_settlement")
                end
                return
            end
            -- Balance rule: disable Goddess post-shuffle peek on the Femme rule-selection turn!
            self.rule_selected_this_cycle = true
            -- Stage 2: timeout fallback during pre-think -> let native AI propose without holding
            if self.prethink_rule_bypass_once then
                self.prethink_rule_bypass_once = false
                self.prethink_rule = nil
                self.prethink_rule_committed = nil
                self.buffered_goddess_rule = nil
                self.bypass_goddess_hijack_once = true
            elseif self.prethink_rule_committed ~= nil then
                -- Stage 2: AI already answered during Cheer/DrawCard! Re-validate against live native options.
                local committed = self.prethink_rule_committed
                self.prethink_rule_committed = nil
                local _, live_handles, live_ids = self:read_live_candidate_fam_rules(main_game)
                local resolved_asset = nil
                if committed.rule_id and live_ids[committed.rule_id] then
                    resolved_asset = live_handles[committed.rule_id]
                    if not is_valid(resolved_asset) and is_valid(committed.rule) then
                        resolved_asset = committed.rule
                    end
                    if not is_valid(resolved_asset) then
                        resolved_asset = self:load_rule_asset(committed.rule_id)
                    end
                end
                if is_valid(resolved_asset) then
                    if self.directives:balance_active(self:directive_mode_context()) then
                        self.directives.cooling_rule_id = committed.rule_id
                    end
                    if is_valid(main_game) then
                        pcall(function()
                            main_game.PendingNextFamSkill = resolved_asset
                            main_game.LastSuggestedFamSkill = resolved_asset
                        end)
                    end
                    self.buffered_goddess_rule = resolved_asset
                    self.propose_rule_commit_in_flight = true
                    if type(committed.dialogue_info) == "table" then
                        local di = committed.dialogue_info
                        self:play_action_dialogue("goddess", di.cmd, di.voice_asset, di.voice_id)
                    end
                    self:record_timeline("prethink_propose_rule_applied", {
                        native_ability = "SuggestChangeRules",
                        native_stage = "commit",
                        callback_result = tostring(committed.rule_id),
                    })
                else
                    self:log(string.format(
                        "Discarded stale pre-thought rule '%s' (not in live native rule_proposal_options); falling back to normal decision.",
                        tostring(committed.rule_id)
                    ))
                    self.buffered_goddess_rule = nil
                    self.propose_rule_commit_in_flight = false
                    self:record_timeline("prethink_propose_rule_discarded", {
                        native_ability = "SuggestChangeRules",
                        callback_result = "invalid_live_option:" .. tostring(committed.rule_id),
                    })
                end
            end
            local held = self:on_goddess_ability_activate("propose_rule", states.suggest_change_rules, ability)
            if not held then
                if self.directives.rage_pending > 0 then
                    self.prohibition_proposal_triggered_this_table = true
                end
                -- Native/MCP rule selected; player responds via Accept() / Change() (WB_Choise)
                self:set_phase("player_respond_rule", { force_new_decision = true })
                self.ipc:push_event("rule_proposed", "goddess", "Femme Soule proposed a rule change.", { phase = "player_respond_rule" }, "public")
            end
        end)
        self:register_hook_once(states.suggest_change_rules .. ":K2_OnEndAbility", function(ctx)
            local ability = ctx and ctx:get()
            if same_uobj(self.active_abilities.suggest_change_rules, ability) then
                self.active_abilities.suggest_change_rules = nil
                self.rule_reroll = nil
            end
            if same_uobj(self.suppress_next_transition_ability, ability) then
                self.suppress_next_transition_ability = nil
            end
        end)

        -- Live-verified Blueprint hook: Suggest Rule() — enforce buffered MCP Femme rule onto "Fam Skill Data"
        -- and re-assert LastSuggestedFamSkill / PendingNextFamSkill on MainGameSubsystem!
        local suggest_fn = overrides.suggest_rule_bp_fn or (states.suggest_change_rules .. ":Suggest Rule")
        self:register_hook_once(suggest_fn, function(ctx)
            local ability = ctx and ctx:get()
            if is_valid(ability) and is_valid(self.buffered_goddess_rule) then
                local chosen = self.buffered_goddess_rule
                self.buffered_goddess_rule = nil
                local prop_name = self:bp_sym("rule_fam_skill_prop", "Fam Skill Data")
                pcall(function()
                    ability[prop_name] = chosen
                end)
                local mg = safe_find_first("BCS_MainGameSubsystem")
                if is_valid(mg) then
                    pcall(function()
                        mg.LastSuggestedFamSkill = chosen
                        mg.PendingNextFamSkill = chosen
                    end)
                end
                self:log("Applied MCP-chosen rule to GA_MainGameState_SuggestChangeRules['Fam Skill Data'] & MainGameSubsystem!")
            end
            self:finish_rule_reroll()
        end)
    end

    -- 6. Targeted Trick Sub-Abilities (all 4 GA_SkillEffect_SelectGlass_*_C classes per docs/reflection/game_api_map.md §2.3)
    -- Invokes each sub-ability's exact target-glass handler (OnSelected / OnSelectedGlass) directly instead of
    -- glass:Select(Player), so 0006 碎杯破局 removes the glass without making Player drink it, and 0004/0008/0001
    -- apply their true target effects cleanly (plus WB CoinFlip auto-trigger on 0008 天堂地狱)!
    for _, raw_entry in ipairs(assets.trick_glass_target_abilities or {}) do
        local sub_path = (type(raw_entry) == "table") and raw_entry.path or raw_entry
        local commit_fn = (type(raw_entry) == "table" and raw_entry.commit_fn) or "OnSelected"
        local coinflip_prop = (type(raw_entry) == "table") and raw_entry.coinflip_prop or nil
        local req_unopened = (type(raw_entry) == "table") and (raw_entry.requires_unopened == true) or false
        local ends_player_turn = (type(raw_entry) == "table") and (raw_entry.ends_player_turn == true) or false
        if sub_path and self:load_or_find_class(sub_path, true) then
            self:register_hook_once(sub_path .. ":K2_ActivateAbility", function(ctx)
                local ability = ctx and ctx:get()
                self.last_trick_card_clock = os.clock()
                self.active_trick_target_ability = {
                    obj = ability,
                    commit_fn = commit_fn,
                    coinflip_prop = coinflip_prop,
                    requires_unopened = req_unopened,
                    ends_player_turn = ends_player_turn,
                    path = sub_path,
                }
                -- v2.0 §5.2: 查验 may open a 2nd glass at random; gate it on the configured chance
                if sub_path:find("CheckGlassAlcohol", 1, true) then
                    local level = self:check_card_level()
                    if self.directives:check_extra_reveal_chance(level, self:directive_mode_context()) then
                        self.check_reveal = { level = level }
                    end
                end
                if ends_player_turn then
                    self.skip_player_glass_active = true
                    self.trick_ends_player_turn_until = os.clock() + 12.0
                    self.trick_effect_busy_until = math.max(self.trick_effect_busy_until or 0.0, self.trick_ends_player_turn_until)
                end
                if self.pending_trick_target_glass ~= nil then
                    local target_idx = self.pending_trick_target_glass
                    local target_obj = self.pending_trick_target_glass_obj
                    self.pending_trick_target_glass = nil
                    self.pending_trick_target_glass_obj = nil
                    local ff = self.ipc and self.ipc:is_fast_forward() or false
                    local delay_ms = ff
                        and (overrides.trick_target_glass_delay_ff_ms or 350)
                        or (overrides.trick_target_glass_delay_ms or 750)
                    local ready_attempts = 0
                    local function try_commit_target()
                        ready_attempts = ready_attempts + 1
                        if not self:is_trick_target_ability_active() or not same_uobj(self.active_trick_target_ability.obj, ability) then
                            return
                        end
                        -- Wait until sub-ability's K2_ActivateAbility has populated "Glass Actors" before committing!
                        local ready_glasses = safe_tarray(safe_prop(ability, "Glass Actors", nil))
                        if #ready_glasses == 0 and ready_attempts < 10 then
                            self:defer_gt(100, try_commit_target)
                            return
                        end
                        local ok_sel, _, msg_sel = self:commit_trick_target_glass(target_idx, target_obj)
                        self:log(string.format("Auto-committed trick target_glass=%d via %s: ok=%s (%s)", target_idx, tostring(commit_fn), tostring(ok_sel), tostring(msg_sel)))
                    end
                    self:defer_gt(delay_ms, try_commit_target)
                else
                    -- target_glass was omitted in play_trick_card: expose a clean secondary player_select_glass decision!
                    self.trick_effect_busy_until = 0.0
                    self:set_phase("player_select_glass", { force_new_decision = true })
                    self.ipc:push_event(
                        "trick_target_required",
                        "player",
                        "Trick card requires selecting a target glass.",
                        { phase = "player_select_glass", requires_unopened = req_unopened },
                        "public"
                    )
                end
            end)
            local function on_sub_ability_ended(ctx)
                local ability = ctx and ctx:get()
                if self.active_trick_target_ability and same_uobj(self.active_trick_target_ability.obj, ability) then
                    self.active_trick_target_ability = nil
                end
                if sub_path:find("CheckGlassAlcohol", 1, true) then
                    self.check_reveal = nil
                end
                -- The mutation finishes before K2_OnEndAbility. A tracked native movie also needs its end callback.
                if sub_path:find("CheckGlassAlcohol", 1, true) or sub_path:find("ChangeDrinkByCoinflip", 1, true) then
                    local token = self.trick_bump_token
                    self:defer_gt(350, function()
                        if self.trick_bump_token == token then
                            self:resume_player_after_trick("trick sub-ability K2_OnEndAbility")
                        end
                    end)
                end
            end
            self:register_hook_once(sub_path .. ":K2_OnEndAbility", on_sub_ability_ended)
            if sub_path:find("MultiplyAlcohol", 1, true) then
                self:register_hook_once(sub_path .. ":To End", on_sub_ability_ended)
            end
        end
    end

    -- 7. Lifecycle observer hooks & Pure Battle Mode auto-confirm / rematch triggers (docs/reflection/game_api_map.md §7)
    local life = assets.lifecycle_abilities or {}
    local auto_delay = (self.cfg.pure_battle and self.cfg.pure_battle.auto_confirm_delay_ms) or 320

    local function run_delayed_game_thread(delay_ms, fn)
        self:defer_gt(delay_ms, fn)
    end

    if life.shuffle_drinks and self:load_or_find_class(life.shuffle_drinks) then
        self:register_hook_once(life.shuffle_drinks .. ":K2_ActivateAbility", function(ctx)
            self:on_shuffle_drinks_activate(ctx and ctx:get())
        end)
        self:register_hook_once(life.shuffle_drinks .. ":K2_OnEndAbility", function(ctx)
            self:on_shuffle_drinks_end(ctx and ctx:get())
        end)
    end

    if life.start and self:load_or_find_class(life.start) then
        self:register_hook_once(life.start .. ":K2_ActivateAbility", function()
            self.goddess_hold = nil
            self.buffered_goddess_glass = nil
            self.committed_goddess_glass = nil
            self.goddess_select_replay_active = false
            self.propose_rule_commit_in_flight = false
            self:clear_all_prethink_state()
            self.rematch_started_signal = true
            if self.ipc and self.ipc:is_pure_battle_mode() then
                local main_game = safe_find_first("BCS_MainGameSubsystem")
                if main_game then
                    self:enforce_pure_battle_post_start_stats(main_game)
                    defer_table_start(self, main_game, 80, function(current)
                        self:enforce_pure_battle_post_start_stats(current)
                    end)
                end
            end
            self:set_phase("round_settlement", { winner = nil })
            self.ipc:push_event("round_started", nil, "New round started.", { phase = "round_settlement" }, "public")
        end)
    end

    -- Observe PlayDrinkToBoard activation: expose player_choose_drinks (confirm / reroll) when Player seat is AI!
    if life.play_drink_to_board and self:load_or_find_class(life.play_drink_to_board) then
        self:register_hook_once(life.play_drink_to_board .. ":K2_ActivateAbility", function(ctx)
            local ability = ctx and ctx:get()
            self.active_abilities.play_drink_to_board = ability
            self:apply_fivefold_combo(safe_find_first("BCS_MainGameSubsystem"))
            -- Clear stale prior-turn selection ability references on fresh turn deal
            self.active_abilities.select_glass_player = nil
            self.active_abilities.select_trick_card = nil
            self.active_trick_target_ability = nil
            -- Always purge any stale previous-turn Goddess hold when a new turn deals fresh drinks
            if self.goddess_hold ~= nil then
                self:log("Cleared stale goddess_hold (" .. tostring(self.goddess_hold.decision_id) .. ") on PlayDrinkToBoard start.")
                self.goddess_hold = nil
            end
            self.buffered_goddess_glass = nil
            self.committed_goddess_glass = nil
            self.goddess_select_replay_active = false
            self.propose_rule_commit_in_flight = false
            self.trick_ends_player_turn_until = 0.0
            self.twohand_active_this_turn = false
            self.skip_player_glass_active = false
            player_glass.reset(self)
            self.rematch_started_signal = true
            self.deal_choise_first_seen_clock = 0.0
            self.dealt_drinks = {}
            self:record_last_drinks()
            self:reset_turn_peek_state()
            self:set_phase("round_settlement", { winner = nil })
            -- v2.0 真实发酒轮: every fresh deal closes the previous table's dare / effect / deal
            self:on_new_deal()

            -- Wait until WB Choise is visible & DrinkDeck is populated, then publish player_choose_drinks!
            local wait_attempts = 0
            local cap_mgen, cap_tgen = self.match_gen, self.table_gen
            local function poll_deal_ready()
                wait_attempts = wait_attempts + 1
                if self.match_gen ~= cap_mgen or self.table_gen ~= cap_tgen then
                    return
                end
                if not is_valid(ability) or safe_prop(ability, "bIsActive", true) == false then
                    return
                end
                if self.phase == "player_choose_drinks" or self.phase == "player_turn" then
                    return
                end
                local wc = safe_prop(ability, "WB Choise", nil)
                local vis = false
                if is_valid(wc) then
                    local ok_v, v = safe_call(wc, "IsVisible")
                    vis = (ok_v and v == true)
                end
                if vis then
                    -- v2.0 狂暴: the deal UI is up and has priced the rerolls -> drop the free one now
                    self.drink_choice_ready = true
                    self:apply_rage_reroll(ability)
                    local mg = safe_find_first("BCS_MainGameSubsystem")
                    if is_valid(mg) then
                        self.dealt_drinks = self.reader:read_dealt_drinks(mg, nil)
                    end
                    if self.ipc and self.ipc:is_seat_mcp_active("player") then
                        self:set_phase("player_choose_drinks", { force_new_decision = true })
                        self.ipc:push_event(
                            "drink_deal_ready",
                            "player",
                            "Three drinks dealt on tray (confirm or reroll).",
                            { phase = "player_choose_drinks" },
                            "public"
                        )
                        self:log("Published player_choose_drinks decision (dealt drinks ready on tray).")
                    end
                    return
                end
                if wait_attempts < 28 then
                    self:defer_gt(150, poll_deal_ready)
                end
            end
            self:defer_gt(250, poll_deal_ready)
        end)
        self:register_hook_once(life.play_drink_to_board .. ":Accept", function()
            self:close_pre_shuffle_trade()
        end)
        self:register_hook_once(life.play_drink_to_board .. ":K2_OnEndAbility", function(ctx)
            self:close_pre_shuffle_trade()
            local ability = ctx and ctx:get()
            local mg = safe_find_first("BCS_MainGameSubsystem")
            if is_valid(mg) then
                local latest_dealt = self.reader:read_dealt_drinks(mg, nil)
                if type(latest_dealt) == "table" and #latest_dealt > 0 then
                    self.dealt_drinks = latest_dealt
                end
            end
            if same_uobj(self.active_abilities.play_drink_to_board, ability) then
                self.active_abilities.play_drink_to_board = nil
            end
            if self.phase == "player_choose_drinks" then
                self:set_phase("round_settlement", { winner = nil })
            end
        end)
    end

    -- Auto-pick for 1stCheers opening toast when fast_forward=true OR AI owns player seat (NEVER during human play!)
    if life.first_cheers and self:load_or_find_class(life.first_cheers) then
        self:register_hook_once(life.first_cheers .. ":K2_ActivateAbility", function(ctx)
            local ability = ctx and ctx:get()
            local ff = self.ipc and self.ipc:is_fast_forward() or false
            local player_ai = self.ipc and self.ipc:is_seat_mcp_active("player") or false
            if not (ff or player_ai) then
                return
            end
            local delay_ms = ff and auto_delay or 1400
            local cap_mgen, cap_tgen = self.match_gen, self.table_gen
            run_delayed_game_thread(delay_ms, function()
                if self.match_gen ~= cap_mgen or self.table_gen ~= cap_tgen then
                    return
                end
                local ff2 = self.ipc and self.ipc:is_fast_forward() or false
                local pai2 = self.ipc and self.ipc:is_seat_mcp_active("player") or false
                if not (ff2 or pai2) then
                    return
                end
                local main_game = safe_find_first("BCS_MainGameSubsystem")
                local player = is_valid(main_game) and safe_prop(main_game, "Player", nil) or nil
                local glasses = is_valid(ability) and safe_tarray(safe_prop(ability, "Glasses On Board", nil)) or {}
                if #glasses == 0 and is_valid(main_game) then
                    local gh = safe_prop(main_game, "GlassPlacementHandler", nil)
                    if is_valid(gh) then
                        glasses = safe_tarray(safe_prop(gh, "GlassesOnBoard", nil))
                    end
                end
                local first_glass = glasses[1]
                if is_valid(first_glass) then
                    if is_valid(player) and safe_call(first_glass, "Select", player) then
                        self:log("[PureBattle] Auto-selected opening 1stCheers glass.")
                    elseif is_valid(ability) then
                        safe_call(ability, "OnGlassSelected", first_glass)
                    end
                end
            end)
        end)
    end

    -- Auto-click for CoinFlip when fast_forward=true OR AI owns player seat (NEVER during human play!)
    if life.coin_flip and self:load_or_find_class(life.coin_flip) then
        self:register_hook_once(life.coin_flip .. ":K2_ActivateAbility", function()
            local ff = self.ipc and self.ipc:is_fast_forward() or false
            local player_ai = self.ipc and self.ipc:is_seat_mcp_active("player") or false
            if not (ff or player_ai) then
                return
            end
            local delay_ms = ff and auto_delay or 1500
            local cap_mgen, cap_tgen = self.match_gen, self.table_gen
            run_delayed_game_thread(delay_ms, function()
                if self.match_gen ~= cap_mgen or self.table_gen ~= cap_tgen then
                    return
                end
                local ff2 = self.ipc and self.ipc:is_fast_forward() or false
                local pai2 = self.ipc and self.ipc:is_seat_mcp_active("player") or false
                if not (ff2 or pai2) then
                    return
                end
                local cf = safe_find_first("WB_CoinFlip_C")
                if is_valid(cf) then
                    if safe_call(cf, "BndEvt__WB_CoinFlip_Button_24_K2Node_ComponentBoundEvent_0_OnButtonPressedEvent__DelegateSignature") then
                        self:log("[PureBattle] Auto-triggered WB_CoinFlip_C button.")
                    end
                end
            end)
        end)
    end

    local function hook_lifecycle(key, target_phase, ev_type, summary, winner_val)
        local p = life[key]
        if p and self:load_or_find_class(p) then
            local activation = key == "cheer" and "K2_ActivateAbilityFromEvent" or "K2_ActivateAbility"
            self:register_hook_once(p .. ":" .. activation, function(ctx)
                self:close_goddess_optional_window()
                if key == "selected_glass_both" or key == "cheer" then
                    -- Rule-selection cycle completes once this turn's glasses resolve (even if 0006 Breakthrough
                    -- or 0005 Madnessbell skips SelectedGlassBoth straight to Cheer); multi-turn active rules
                    -- will still block peek via active_rules check.
                    self.rule_selected_this_cycle = false
                    self.bypass_fam_select_glass_active = false
                    self.goddess_select_replay_active = false
                    self.prethink_glass = nil
                    self.buffered_goddess_glass_is_prethink = false
                end
                if self.kiss_settlement then
                    -- The kiss replaces the entire raise-glass and drink sequence.
                    if key == "cheer" then self.kiss_settlement.cheer = ctx:get() end
                    self:set_phase(target_phase)
                    return
                end
                if key == "cheer" then
                    self:on_cheer_started(ctx and ctx:get())
                    self:record_timeline("native_ability_enter", {
                        native_ability = "Cheer",
                        native_stage = "enter",
                        callback_result = "cheer_token=" .. tostring(self.pending_cheer and self.pending_cheer.token),
                    })
                elseif key == "selected_glass_both" then
                    self:record_timeline("native_ability_enter", {
                        native_ability = "SelectedGlassBoth",
                        native_stage = "enter",
                    })
                end
                self:set_phase(target_phase, { winner = winner_val })
                self.ipc:push_event(ev_type, nil, summary, { phase = target_phase, winner = winner_val }, "public")
                if key == "cheer" then
                    local cap_mgen, cap_tgen = self.match_gen, self.table_gen
                    self:defer_gt(1200, function()
                        if self.match_gen == cap_mgen and self.table_gen == cap_tgen then
                            self:record_last_drinks()
                        end
                    end)
                end
            end)
        end
    end

    hook_lifecycle("selected_glass_both", "round_settlement", "glasses_selected", "Both drinkers selected their glasses.", nil)
    hook_lifecycle("cheer", "round_settlement", "cheer", "Cheers! Resolving drinks.", nil)

    -- v2.0 实际干杯数: the cheer counts once its Cheer ability has finished resolving
    if life.cheer and self:load_or_find_class(life.cheer) then
        -- At this point the camera is on BP_Board. Zero-cup paths can omit Apply Drink.
        self:register_hook_once(life.cheer .. ":Apply Drink Bartender", function(ctx)
            if self.kiss_settlement then
                self:apply_kiss_gain()
                return
            end
            local policy = self:resolve_goddess_glass_policy("ApplyDrinkBartender")
            if not policy.goddess_actually_drinks then
                local cheer_ab = ctx and ctx:get()
                if is_valid(cheer_ab) then
                    local b_drinks = safe_prop(cheer_ab, "Drink Datas Bartender", nil)
                    if b_drinks ~= nil then
                        if type(b_drinks) == "table" and b_drinks.Empty == nil then
                            for i = #b_drinks, 1, -1 do b_drinks[i] = nil end
                        else
                            pcall(function() b_drinks:Empty() end)
                        end
                    end
                    local b_effs = safe_prop(cheer_ab, "Effect to Drink Bartender", nil)
                    if b_effs ~= nil then
                        if type(b_effs) == "table" and b_effs.Empty == nil then
                            for i = #b_effs, 1, -1 do b_effs[i] = nil end
                        else
                            pcall(function() b_effs:Empty() end)
                        end
                    end
                end
                self:record_timeline("prohibition_apply_drink_bartender_cleared", {
                    native_ability = "Cheer:ApplyDrinkBartender",
                    native_stage = "commit",
                    callback_result = "cleared_bartender_drink_arrays",
                })
            end
        end)
        self:register_hook_once(life.cheer .. ":K2_OnEndAbility", function(ctx)
            if self.kiss_settlement then
                self:finish_kiss_settlement()
                return
            end
            local end_ab = ctx and ctx:get()
            local pc = self.pending_cheer
            self:record_timeline("native_ability_end", {
                native_ability = "Cheer",
                native_stage = "end",
                callback_result = pc and ("token=" .. tostring(pc.token) .. ",settled=" .. tostring(pc.settled)) or "no_pending_cheer",
            })
            if pc and pc.match_gen == self.match_gen and pc.table_gen == self.table_gen
                and (pc.ability == nil or same_uobj(pc.ability, end_ab)) then
                self:settle_cheer(pc)
            end
        end)
    end

    local function hook_round_end(key, target_phase, winner_val, reason_str, summary_str)
        local p = life[key]
        if p and self:load_or_find_class(p) then
            self:register_hook_once(p .. ":K2_ActivateAbility", function()
                self:close_goddess_optional_window()
                self.rule_selected_this_cycle = false
                self.bypass_fam_select_glass_active = false
                self.goddess_select_replay_active = false
                local cap_mgen, cap_tgen = self.match_gen, self.table_gen
                self:defer_gt(250, function()
                    if self.match_gen == cap_mgen and self.table_gen == cap_tgen then
                        self:record_last_drinks()
                    end
                end)
                self:set_phase(target_phase, { winner = winner_val })
                -- v2.0: each finished match clears dare quota / deal count / hypnosis modifier state
                self:on_match_ended(reason_str)
                self.ipc:push_event(
                    "round_result",
                    winner_val,
                    summary_str,
                    { winner = winner_val, reason = reason_str, phase = target_phase },
                    "public"
                )
                if key == "game_over" then
                    self.ipc:push_event(
                        "match_ended",
                        winner_val,
                        "Match ended (" .. reason_str .. ").",
                        { winner = winner_val, reason = reason_str },
                        "public"
                    )
                end
                if self.ipc and self.ipc:is_pure_battle_mode() then
                    self:on_pure_battle_round_outcome(reason_str)
                    -- Under fast_forward=false (human Pure Battle Mode), let Bust animations & voices play out
                    -- completely naturally! Rematch triggers cleanly when SearchModeSubsystem:Start fires or on GameOver.
                    if self.ipc:is_fast_forward() or key == "game_over" then
                        local delay = self.ipc:is_fast_forward() and nil or 2500
                        self:schedule_pure_battle_rematch(reason_str, delay)
                    end
                end
            end)
        end
    end

    hook_round_end("bust_player", "match_over", "goddess", "player_busted", "Darling busted! Femme Soule wins the round.")
    hook_round_end("bust_bartender", "match_over", "player", "bartender_busted", "Femme Soule busted! Darling wins the round.")
    hook_round_end("bust_both", "match_over", "draw", "both_busted", "Both drinkers busted! Draw round.")
    hook_round_end("game_over", "match_over", "goddess", "game_over", "Match finished (Game Over).")
end

function action_executor:install_hooks()
    self:recover_dirty_save_guard_on_boot()
    self:install_cpp_override_hooks()

    -- Per #18 gotcha #1: only attach GA_*_C Blueprint hooks once MainGameDirector exists (or when MainGame loads)
    -- so we don't trigger unnecessary early boot LoadAsset GC churn.
    local director = safe_find_first("BCS_MainGameDirector")
    if is_valid(director) then
        self:install_blueprint_ability_hooks()
    end

    if not self.director_notify_registered and type(NotifyOnNewObject) == "function" then
        self.director_notify_registered = true
        pcall(function()
            NotifyOnNewObject("/Script/Bacchus.BCS_MainGameDirector", function()
                -- Defer hook installation briefly via single-threaded timer queue so level streaming
                -- finishes cleanly before touching GA_MainGameState_* Blueprint classes.
                self:defer_gt(500, function()
                    self:install_cpp_override_hooks()
                    self:install_blueprint_ability_hooks()
                end)
            end)
        end)
    end
end

-- ============================================================================
-- Non-Blocking Async Goddess AI Hijack (Pattern A & Pattern B)
-- ============================================================================

--- Use the same tray membership, hidden flags and indices as the published snapshot.
function action_executor:get_available_goddess_glasses()
    local available = {}
    for _, entry in ipairs(self:read_board_glasses()) do
        if not entry.consumed then
            available[#available + 1] = entry
        end
    end
    return available
end

--- Zero-latency Goddess glass commitment ONLY when literally 1 unconsumed glass remains on the board
--- (forced pick — zero decision agency lost; async commentary wakes Goddess during Cheers animation).
--- Returns true if `self.buffered_goddess_glass` was populated for seamless 0ms native execution.
function action_executor:try_prepare_fast_goddess_glass()
    if is_valid(self.buffered_goddess_glass) or self.goddess_hold ~= nil then
        return false
    end
    if not self.ipc or not self.ipc:is_seat_mcp_active("goddess") then
        return false
    end

    local avail_list = self:get_available_goddess_glasses()
    if #avail_list ~= 1 then
        return false
    end

    local gcfg = self.cfg and self.cfg.goddess or {}
    local trick_recent = (os.clock() - (self.last_trick_card_clock or -10.0)) <= 2.5
    if gcfg.auto_pass_single_glass ~= false and not trick_recent then
        local only = avail_list[1]
        self.buffered_goddess_glass = only.glass
        self.committed_goddess_glass = only.glass
        self.goddess_select_replay_active = true
        self:set_phase("round_settlement")
        self.ipc:push_event(
            "goddess_auto_selected_last_glass",
            "goddess",
            string.format("Only glass #%d remained; Femme Soule picked it immediately (async commentary).", only.index),
            { glass_index = only.index, remaining_count = 1 },
            "goddess"
        )
        self:log(string.format("Auto-selected lone remaining Goddess glass #%d (0ms wait; async commentary sent).", only.index))
        return true
    end

    return false
end

--- Intercepts Goddess GAS state ability activation when Goddess seat is actively controlled by MCP.
--- Returns true if the ability was held/cancelled awaiting MCP command, false if allowed to run natively.
function action_executor:on_goddess_ability_activate(kind, ability_class_path, ability_obj)
    if kind == "select_glass" then
        local policy = self:resolve_goddess_glass_policy("on_goddess_ability_activate")
        self:record_timeline("native_ability_enter", {
            native_ability = "SelectGlassBartender",
            native_stage = "enter",
            callback_result = policy.flow_mode,
        })
        if policy.flow_mode == "prohibition_passthrough" or policy.flow_mode == "kiss_skip" then
            -- Prohibition Path 2: never request MCP, never cancel/hold, clear any stale glass cache.
            self.buffered_goddess_glass = nil
            self.committed_goddess_glass = nil
            self.buffered_goddess_glass_is_prethink = false
            self.prethink_glass = nil
            self.goddess_hold = nil
            self:set_phase("round_settlement")
            return false
        end
    end
    -- Allow one-shot bypass when re-entering after fallback_turn or lease drop
    if self.bypass_goddess_hijack_once then
        self.bypass_goddess_hijack_once = false
        return false
    end

    -- Live gauntlet verified (#49): Suggest Rule runs inside K2_GiveAbilityAndActivateOnce
    -- and consumes buffered_goddess_rule before/alongside K2_ActivateAbility; guard with explicit flag!
    if kind == "propose_rule" and self.propose_rule_commit_in_flight then
        self.propose_rule_commit_in_flight = false
        return false
    end

    -- Stage 3 validation: if Goddess buffered a glass during Player's pickup animation, verify
    -- it is still unconsumed and passes directive constraints before injecting at 0ms!
    if kind == "select_glass" and self.buffered_goddess_glass_is_prethink then
        self.buffered_goddess_glass_is_prethink = false
        local pre_g = self.buffered_goddess_glass
        local position
        local available = {}
        for _, entry in ipairs(self:get_available_goddess_glasses()) do
            available[#available + 1] = entry.position
            if same_uobj(entry.glass, pre_g) then
                position = entry.position
            end
        end
        local still_valid = position and self.directives:validate_goddess_glass(position, available)
        if not still_valid then
            self:log("Discarded stale pre-thought Goddess glass (consumed or constrained); falling back to normal hold.")
            self.buffered_goddess_glass = nil
            self.committed_goddess_glass = nil
            self.goddess_select_replay_active = false
            self:record_timeline("prethink_select_glass_discarded", {
                native_ability = "SelectGlassBartender",
                callback_result = "invalid_on_activate",
            })
        else
            self:record_timeline("prethink_select_glass_applied", {
                native_ability = "SelectGlassBartender",
                native_stage = "commit",
            })
        end
    end

    -- Fast-path lone-glass commitment BEFORE holding SelectGlassBartender (2+ glasses always wait for Goddess AI!)
    if kind == "select_glass" and not is_valid(self.buffered_goddess_glass) then
        self:try_prepare_fast_goddess_glass()
    end

    -- If MCP decision is already buffered, let the ability run so GA_Fam_SelectGlass:Select / Suggest Rule injects it!
    if kind == "select_glass" and is_valid(self.buffered_goddess_glass) then
        self.prethink_glass = nil
        return false
    end
    -- Never hold SelectGlassBartender when literally 0 unconsumed glasses remain on the board (prevents orphaned holds!)
    if kind == "select_glass" then
        local avail_now = self:get_available_goddess_glasses()
        if #avail_now == 0 then
            self.prethink_glass = nil
            self:log("Skipping Goddess select_glass hold: 0 unconsumed glasses remain on board.")
            return false
        end
    end
    if kind == "propose_rule" and is_valid(self.buffered_goddess_rule) then
        self.prethink_rule = nil
        return false
    end

    -- If Goddess seat is NOT actively taken over by MCP (unclaimed, expired, or paused by hotkey), run native AI
    if not self.ipc or not self.ipc:is_seat_mcp_active("goddess") then
        return false
    end
    if kind == "select_glass" then
        self.goddess_select_replay_active = false
    end

    -- Seamless Stage 2 / Stage 3 promotion: if Goddess AI is STILL thinking on an open pre-think decision
    -- when the native ability activates, promote into goddess_hold keeping the EXACT SAME decision_id!
    local promote_decision_id = nil
    if kind == "select_glass" and self.prethink_glass ~= nil then
        if self.phase == "goddess_turn" and self.decision_id == self.prethink_glass.decision_id then
            promote_decision_id = self.prethink_glass.decision_id
        end
        self.prethink_glass = nil
    elseif kind == "propose_rule" and self.prethink_rule ~= nil then
        if self.phase == "goddess_propose_rule" and self.decision_id == self.prethink_rule.decision_id then
            local live_options = self:read_live_candidate_fam_rules(nil)
            if prethink.same_rule_order(live_options, self.prethink_rule.options) then
                promote_decision_id = self.prethink_rule.decision_id
            else
                self:log("Pre-thought propose_rule options changed on SuggestChangeRules activation; minting fresh decision_id.")
            end
        end
        self.prethink_rule = nil
    end

    -- Non-blocking hold: cancel this activation while guarding NextStateAbilityClass + TransitionToNextState
    local saved_next_state = nil
    local guard_next = (self.cfg.probe_overrides and self.cfg.probe_overrides.guard_next_state_on_cancel ~= false)

    -- Canonical protocol phase & decision_type (docs/protocol.md L281-282):
    -- select_glass -> phase="goddess_turn", decision_type="select_glass"
    -- propose_rule -> phase="goddess_propose_rule", decision_type="propose_rule"
    local phase_name = (kind == "select_glass") and "goddess_turn" or "goddess_propose_rule"

    local ability_cls = nil
    if is_valid(ability_obj) then
        local ok_c, got_cls = pcall(function() return ability_obj:GetClass() end)
        if ok_c and is_valid(got_cls) then
            ability_cls = got_cls
        end
    end

    if is_valid(ability_obj) and guard_next then
        self.suppress_next_transition_ability = ability_obj
        pcall(function()
            saved_next_state = ability_obj.NextStateAbilityClass
            ability_obj.NextStateAbilityClass = nil
        end)
    end

    local cap_mgen, cap_tgen = self.match_gen, self.table_gen
    local hold_entry = {
        kind = kind,
        decision_id = promote_decision_id,
        ability_class_path = ability_class_path,
        ability_class = ability_cls,
        ability_obj = ability_obj,
        saved_next_state = saved_next_state,
        started_at = os.clock(),
        match_gen = cap_mgen,
        table_gen = cap_tgen,
    }
    self.goddess_hold = hold_entry

    if is_valid(ability_obj) then
        -- Defer K2_CancelAbility to the next game-thread tick (1 frame later) so K2_ActivateAbility's
        -- Blueprint UberGraph has finished launching its WaitDelay latent task and K2_CancelAbility
        -- cleanly terminates it BEFORE GA_Fam_SelectGlass / Suggest Rule ever runs!
        local cancel_target = ability_obj
        local hold_kind = kind
        local do_cancel = function()
            if self.goddess_hold ~= hold_entry or self.match_gen ~= cap_mgen or self.table_gen ~= cap_tgen then
                return
            end
            if hold_kind == "select_glass" and self:is_prohibition_active() then
                return
            end
            if is_valid(cancel_target) then
                safe_call(cancel_target, "K2_CancelAbility")
                self:record_timeline("native_ability_cancel", {
                    native_ability = hold_kind == "select_glass" and "SelectGlassBartender" or "SuggestChangeRules",
                    native_stage = "cancel",
                    callback_result = "goddess_hold",
                })
            end
            if hold_kind == "select_glass" and is_valid(self.active_fam_select_glass) then
                safe_call(self.active_fam_select_glass, "K2_CancelAbility")
            end
            if hold_kind == "select_glass" and promote_decision_id ~= nil then
                local mg = safe_find_first("BCS_MainGameSubsystem")
                local bt = is_valid(mg) and safe_prop(mg, "Bartender", nil) or nil
                local gh = is_valid(mg) and safe_prop(mg, "GlassPlacementHandler", nil) or nil
                if is_valid(bt) and is_valid(gh) then
                    for _, g in ipairs(safe_tarray(safe_prop(gh, "GlassesOnBoard", nil))) do
                        if is_valid(g) then
                            local sb = safe_prop(g, "SelectedBy", nil)
                            if is_valid(sb) and same_uobj(sb, bt) then
                                safe_call(g, "Deselect")
                                pcall(function() g.IsSelected = false end)
                            end
                        end
                    end
                end
            end
            -- Per docs/reflection/game_api_map.md §9.1: SuggestChangeRules starts frame-0 Fam animation
            -- & ChobiScript on activation; abort orphan script + glow once at hold-start so the
            -- re-activated cut-in plays cleanly ONCE when MCP commits (zero double-replay!).
            if hold_kind == "propose_rule" then
                local script_sub = safe_find_first("CBS_ScriptSubsystem")
                if is_valid(script_sub) then
                    safe_call(script_sub, "AbortAll")
                end
                local board = safe_find_first("BCS_Board")
                if is_valid(board) then
                    safe_call(board, "EndFamTrickSuggestGlow")
                end
            end
        end
        if type(ExecuteInGameThread) == "function" then
            ExecuteInGameThread(do_cancel)
        else
            do_cancel()
        end
    end

    if promote_decision_id ~= nil then
        self:record_timeline("prethink_promoted_to_hold", {
            native_ability = kind == "select_glass" and "SelectGlassBartender" or "SuggestChangeRules",
            callback_result = tostring(promote_decision_id),
        })
        self:log(string.format("Promoted in-flight pre-think Goddess %s into goddess_hold (kept decision_id=%s)", kind, tostring(promote_decision_id)))
        return true
    end

    local function publish_goddess_hold()
        if self.goddess_hold ~= hold_entry or self.match_gen ~= cap_mgen or self.table_gen ~= cap_tgen then
            return
        end
        -- Before publishing goddess_turn, clear any stray Bartender pre-hold selection so
        -- glass consumed flags reflect ONLY truly player-consumed/removed glasses!
        if kind == "select_glass" then
            if self:is_prohibition_active() then
                self.goddess_hold = nil
                return
            end
            local mg = safe_find_first("BCS_MainGameSubsystem")
            local bt = is_valid(mg) and safe_prop(mg, "Bartender", nil) or nil
            local gh = is_valid(mg) and safe_prop(mg, "GlassPlacementHandler", nil) or nil
            if is_valid(bt) and is_valid(gh) then
                for _, g in ipairs(safe_tarray(safe_prop(gh, "GlassesOnBoard", nil))) do
                    if is_valid(g) then
                        local sb = safe_prop(g, "SelectedBy", nil)
                        if is_valid(sb) and same_uobj(sb, bt) then
                            safe_call(g, "Deselect")
                            pcall(function() g.IsSelected = false end)
                        end
                    end
                end
            end
        end
        local decision_id = self:set_phase(phase_name, { force_new_decision = true })
        hold_entry.decision_id = decision_id
        self.ipc:push_event(
            "goddess_turn_awaiting_mcp",
            "goddess",
            string.format("Femme Soule (%s) awaiting MCP decision.", kind),
            { kind = kind, decision_id = decision_id },
            "goddess"
        )
        self:log(string.format("Held Goddess %s (decision_id=%s) awaiting /mcp/goddess command", kind, tostring(decision_id)))
    end

    -- For select_glass, use a tight settle window (140ms normal, 400ms right after a player trick card
    -- such as 0006 碎杯破局) so pre-hold suppression settles cleanly without wasting 600ms every turn!
    if kind == "select_glass" then
        local gcfg = self.cfg and self.cfg.goddess or {}
        local trick_recent = (os.clock() - (self.last_trick_card_clock or -10.0)) <= 3.0
        local settle_ms = trick_recent
            and (tonumber(gcfg.select_glass_trick_settle_ms) or 400)
            or (tonumber(gcfg.select_glass_settle_ms) or 140)
        self:defer_gt(settle_ms, publish_goddess_hold)
    else
        publish_goddess_hold()
    end
    return true
end

function action_executor:reactivate_held_goddess_ability(hold, bypass_for_native)
    if not hold then
        return false, "No held Goddess ability"
    end

    -- Restore guarded NextStateAbilityClass before re-activation
    self.suppress_next_transition_ability = nil
    if is_valid(hold.ability_obj) and hold.saved_next_state ~= nil then
        pcall(function()
            hold.ability_obj.NextStateAbilityClass = hold.saved_next_state
        end)
    end

    if bypass_for_native then
        self.buffered_goddess_glass = nil
        self.buffered_goddess_rule = nil
        self.bypass_goddess_hijack_once = true
        if hold.kind == "select_glass" then
            self.bypass_fam_select_glass_active = true
        end
    end

    local main_game = safe_find_first("BCS_MainGameSubsystem")
    local asc = nil
    if is_valid(main_game) then
        local ok_a, got_asc = safe_call(main_game, "GetAbilitySystemComponent")
        if ok_a and is_valid(got_asc) then
            asc = got_asc
        else
            local director = safe_prop(main_game, "MainGameDirector", nil)
            if is_valid(director) then
                asc = safe_prop(director, "AbilitySystem", nil)
            end
        end
    end

    -- Live UE 5.8 verified (#44): GA_MainGameState_* Blueprint classes can be swept by UE5 GC
    -- between turns; pass allow_load=true so LoadAsset reloads the UClass cleanly if needed!
    local cls = is_valid(hold.ability_class) and hold.ability_class or self:load_or_find_class(hold.ability_class_path, true)
    if not is_valid(asc) or not is_valid(cls) then
        self:log(string.format("Cannot re-activate %s: asc_valid=%s cls_valid=%s", tostring(hold.ability_class_path), tostring(is_valid(asc)), tostring(is_valid(cls))))
        return false, "ASC or Ability UClass unavailable"
    end

    -- Try TryActivateAbilityByClass first, then K2_GiveAbilityAndActivateOnce (live UE 5.8
    -- verified: MainGameState abilities are granted on demand via GiveAbilityAndActivateOnce!)
    local ok_try, activated = safe_call(asc, "TryActivateAbilityByClass", cls, true)
    if ok_try and activated == true then
        self:log(string.format("Re-activated %s via TryActivateAbilityByClass (bypass_native=%s)", hold.ability_class_path, tostring(bypass_for_native)))
        return true, "Re-activated Goddess ability"
    end
    local ok_give, handle = safe_call(asc, "K2_GiveAbilityAndActivateOnce", cls, 1, nil)
    if ok_give and handle ~= nil then
        self:log(string.format("Re-activated %s via K2_GiveAbilityAndActivateOnce (bypass_native=%s)", hold.ability_class_path, tostring(bypass_for_native)))
        return true, "Re-activated Goddess ability via GiveAbilityAndActivateOnce"
    end
    self:log(string.format("Re-activation of %s failed (try=%s/%s, give=%s)", hold.ability_class_path, tostring(ok_try), tostring(activated), tostring(ok_give)))

    return false, "Could not re-activate Goddess ability via MainGameDirector.AbilitySystem"
end

--- Called immediately by ipc when a seat's effective MCP takeover transitions false<->true.
function action_executor:on_seat_lease_changed(seat, is_active, reason)
    if self.ui and type(self.ui.refresh_status_pill) == "function" then
        pcall(self.ui.refresh_status_pill, self.ui)
    end
    self:record_timeline("seat_lease_changed", {
        callback_result = string.format("%s=%s(%s)", tostring(seat), tostring(is_active), tostring(reason)),
    })
    if seat == "player" and not is_active then
        self.pending_player_glass = nil
    end
    if seat == "goddess" then
        self:refresh_directive_mode()
        self:flush_directive_events()
        if not is_active then
            self:close_goddess_optional_window(true)
            self:clear_shuffle_visual_state()
            self.buffered_goddess_glass = nil
            self.committed_goddess_glass = nil
            self.buffered_goddess_glass_is_prethink = false
            self.prethink_glass = nil
            self.buffered_goddess_rule = nil
            self.prethink_rule = nil
            self.prethink_rule_committed = nil
            self.prethink_rule_bypass_once = false
            self.no_drink_this_table = false
            self.prohibition_proposal_triggered_this_table = false
            if self.goddess_hold == nil and (self.phase == "goddess_turn" or self.phase == "goddess_propose_rule") then
                self:set_phase("round_settlement")
            end
        end
    end
    if seat == "goddess" and not is_active and self.goddess_hold ~= nil then
        self:log("Goddess MCP lease dropped (" .. tostring(reason) .. "); releasing held turn to native AI!")
        local hold = self.goddess_hold
        self.goddess_hold = nil
        self:set_phase("round_settlement")
        self:reactivate_held_goddess_ability(hold, true)
    end
end

-- ============================================================================
-- Individual Seat Action Implementations (Game Thread)
-- ============================================================================

function action_executor:resolve_glass(glass_index)
    local idx = tonumber(glass_index)
    if idx == nil or idx ~= math.floor(idx) or idx < 0 then
        return nil, "INVALID_ACTION", "glass_index must be a non-negative integer"
    end

    local main_game = safe_find_first("BCS_MainGameSubsystem")
    if not is_valid(main_game) then
        return nil, "INVALID_ACTION", "MainGameSubsystem not active"
    end

    local glass = self.latest_handles and self.latest_handles.glasses and self.latest_handles.glasses[idx]
    if not is_valid(glass) then
        local handler = safe_prop(main_game, "GlassPlacementHandler", nil)
        if is_valid(handler) then
            for pos, g in ipairs(safe_tarray(safe_prop(handler, "GlassesOnBoard", nil))) do
                if is_valid(g) then
                    local ok_d, d = safe_call(handler, "GetDisplayIndex", g)
                    local g_idx = (ok_d and type(d) == "number") and math.floor(d) or (pos - 1)
                    if g_idx == idx then
                        glass = g
                        break
                    end
                end
            end
        end
    end

    if not is_valid(glass) then
        return nil, "INVALID_ACTION", string.format("Glass index %d not found on board", idx)
    end

    local ok_sel, already_sel = safe_call(glass, "IsSelectedByDrinker")
    if (ok_sel and already_sel == true) or is_valid(safe_prop(glass, "SelectedBy", nil)) then
        return nil, "INVALID_ACTION", string.format("Glass index %d is already consumed/selected", idx)
    end

    return glass, nil, nil
end

function action_executor:is_trick_target_ability_active()
    local sub = self.active_trick_target_ability
    if not sub then
        return false
    end
    if (not is_valid(sub.obj)) or safe_prop(sub.obj, "bIsActive", true) == false then
        self.active_trick_target_ability = nil
        return false
    end
    return true
end

function action_executor:commit_trick_target_glass(glass_index, explicit_glass)
    local active_sub = self.active_trick_target_ability
    if not active_sub or not is_valid(active_sub.obj) then
        return false, "EXECUTION_FAILED", "No active GA_SkillEffect_SelectGlass_* sub-ability found"
    end

    local glass, err_code, err_msg
    if is_valid(explicit_glass) then
        glass = explicit_glass
    else
        glass, err_code, err_msg = self:resolve_glass(glass_index)
    end
    if not glass then
        return false, err_code, err_msg
    end

    local ab = active_sub.obj
    local fn_name = active_sub.commit_fn or "OnSelected"
    local coinflip_prop = active_sub.coinflip_prop
    local ok_call = safe_call(ab, fn_name, glass)
    if not ok_call then
        -- Secondary fallback between OnSelected / OnSelectedGlass in case a variant uses the other name
        local alt_fn = (fn_name == "OnSelectedGlass") and "OnSelected" or "OnSelectedGlass"
        ok_call = safe_call(ab, alt_fn, glass)
        if ok_call then
            fn_name = alt_fn
        end
    end
    if not ok_call then
        return false, "EXECUTION_FAILED", "Failed to invoke " .. tostring(fn_name) .. "(glass) on trick target sub-ability"
    end

    -- Special case: 0008 天堂地狱 (ChangeDrinkByCoinflip_C) spawns its own WB CoinFlip widget
    -- and waits on OnNext_10400D394E25648B290DC0BE82B7438F() to finalize Change Drink() (-3 Water or +9 Hellspirytus)!
    -- Auto-complete when fast_forward=true OR AI owns player seat; let human players click CoinFlip natively!
    if coinflip_prop and self.ipc and (self.ipc:is_fast_forward() or self.ipc:is_seat_mcp_active("player")) then
        local target_ab = ab
        local cf_attempts = 0
        local cf_initial_delay = self.ipc:is_fast_forward() and 900 or 1600
        local function finish_coinflip()
            cf_attempts = cf_attempts + 1
            if not is_valid(target_ab) or safe_prop(target_ab, "bIsActive", true) == false then
                return
            end
            local cf = safe_prop(target_ab, coinflip_prop, nil)
            if not is_valid(cf) then
                cf = safe_find_first("WB_CoinFlip_C")
            end
            if is_valid(cf) then
                safe_call(cf, "BndEvt__WB_CoinFlip_Button_24_K2Node_ComponentBoundEvent_0_OnButtonPressedEvent__DelegateSignature")
                safe_call(target_ab, "OnNext_10400D394E25648B290DC0BE82B7438F")
                self:log("[PureBattle] Auto-completed trick sub-ability WB CoinFlip (Button_24 + OnNext).")
                return
            end
            if cf_attempts < 12 then
                self:defer_gt(250, finish_coinflip)
            end
        end
        self:defer_gt(cf_initial_delay, finish_coinflip)
    end

    self.ipc:push_event(
        "trick_target_glass_selected",
        "player",
        string.format("Darling targeted glass #%s with trick effect (%s).", tostring(glass_index), tostring(fn_name)),
        { glass_index = glass_index, commit_fn = fn_name },
        "player"
    )
    return true, nil, "Committed trick target glass #" .. tostring(glass_index) .. " via " .. tostring(fn_name)
end

function action_executor:execute_select_glass(seat, glass_index, cmd_id)
    if seat == "player" and self.pending_player_glass then
        return false, "STALE_DECISION", "A glass selection is already in progress."
    end
    local glass, err_code, err_msg = self:resolve_glass(glass_index)
    if not glass then
        return false, err_code, err_msg
    end

    local main_game = safe_find_first("BCS_MainGameSubsystem")
    if seat == "goddess" then
        -- v2.0 ①「这回合你先选」: her pick is asked BEFORE the Player's (no SelectGlassBartender involved)
        if self:is_goddess_first_awaiting() then
            return self:commit_goddess_first_pick(glass, glass_index)
        end
        -- v2.0: force_glass / a dare she lost / her goddess_first glass restrict what she may drink
        local position = self:glass_position(glass)
        local ok_dir, err_dir = self.directives:validate_goddess_glass(position, self:available_glass_positions())
        if not ok_dir then
            return false, err_dir.error_code, err_dir.message
        end
        self.buffered_goddess_glass = glass
        self.committed_goddess_glass = glass
        -- Stage 3: if Goddess answered during Player's glass pickup animation before SelectGlassBartender
        -- activated, buffer the selection cleanly for 0ms native injection instead of direct Select!
        if self.goddess_hold == nil and self.prethink_glass ~= nil then
            self.buffered_goddess_glass_is_prethink = true
            self.goddess_select_replay_active = true
            self.prethink_glass = nil
            self:set_phase("round_settlement")
            self:record_timeline("prethink_select_glass_buffered", {
                native_ability = "SelectGlassBartender",
                callback_result = tostring(glass_index),
            })
            self:log("Buffered pre-thought Goddess glass #" .. tostring(glass_index) .. " for 0ms SelectGlassBartender injection.")
            return true, nil, "Buffered pre-thought Goddess glass #" .. tostring(glass_index)
        end
        local hold = self.goddess_hold
        self.goddess_hold = nil
        if hold then
            self.goddess_select_replay_active = true
            local ok_re = self:reactivate_held_goddess_ability(hold, false)
            if ok_re then
                self:set_phase("round_settlement")
                return true, nil, "Goddess selected glass #" .. tostring(glass_index)
            end
            self.goddess_select_replay_active = false
        end
        -- Fallback direct commit via ABCS_Glass::Select(Bartender) + advance SelectedGlassBoth so Cheers always runs!
        local bartender = is_valid(main_game) and safe_prop(main_game, "Bartender", nil) or nil
        if is_valid(bartender) and safe_call(glass, "Select", bartender) then
            self.buffered_goddess_glass = nil
            self:set_phase("round_settlement")
            local ok_a, asc = safe_call(main_game, "GetAbilitySystemComponent")
            local both_path = self.cfg.assets and self.cfg.assets.lifecycle_abilities and self.cfg.assets.lifecycle_abilities.selected_glass_both
            local both_cls = both_path and self:load_or_find_class(both_path, true) or nil
            if ok_a and is_valid(asc) and is_valid(both_cls) then
                safe_call(asc, "K2_GiveAbilityAndActivateOnce", both_cls, 1, nil)
                self:log("Fallback advanced state machine via SelectedGlassBoth_C.")
            end
            return true, nil, "Goddess directly selected glass #" .. tostring(glass_index)
        end
        return false, "EXECUTION_FAILED", "Failed to commit Goddess glass selection"
    end

    -- Player seat: if a secondary target-glass trick sub-ability (0001/0004/0006/0008) is active
    -- because play_trick_card omitted target_glass, route select_glass to its OnSelected/OnSelectedGlass handler!
    if self:is_trick_target_ability_active() then
        local is_turn_ending_sub = (self.active_trick_target_ability.ends_player_turn == true)
        local is_movie_sub = (self.active_trick_target_ability.coinflip_prop ~= nil)
            or (type(self.active_trick_target_ability.path) == "string"
                and self.active_trick_target_ability.path:find("MultiplyAlcohol", 1, true) ~= nil)
        local ok_t, err_c, err_m = self:commit_trick_target_glass(glass_index, glass)
        if ok_t then
            if is_turn_ending_sub then
                self.trick_ends_player_turn_until = os.clock() + 12.0
                self.trick_effect_busy_until = self.trick_ends_player_turn_until
                self:set_phase("round_settlement")
            else
                local wait_ms = is_movie_sub and 5500 or 1600
                self.trick_effect_busy_until = os.clock() + (wait_ms / 1000.0)
                self:set_phase("round_settlement")
                self:schedule_post_trick_decision_bump(wait_ms)
            end
        end
        return ok_t, err_c, err_m
    end

    -- v2.0: a glass reserved for the Goddess is off limits (her goddess_first pick / the force_glass target)
    if self:is_goddess_first_awaiting() then
        return false, "WRONG_PHASE", "梵正在先选，等她拿完再选"
    end
    local picked_position = self:glass_position(glass)
    if not self:player_may_take_glass(picked_position) then
        return false, "EFFECT_NOT_ALLOWED", "这杯已经归梵，换一杯"
    end

    -- Player committing a drink glass immediately closes the optional Hell Mode shuffle window!
    self:close_goddess_optional_window()

    return player_glass.choose(self, tonumber(glass_index), glass, cmd_id)
end

function action_executor:is_directive_movie_active()
    if self.ui == nil or type(self.ui.is_directive_movie_active) ~= "function" then
        return false
    end
    local ok, active = pcall(self.ui.is_directive_movie_active, self.ui)
    if not ok then
        self:log("Isolated is_directive_movie_active error: " .. tostring(active))
        if type(self.ui.recover_failed_presentation) == "function" then
            pcall(self.ui.recover_failed_presentation, self.ui, "is_directive_movie_active_error")
        end
        return false
    end
    return active == true
end

function action_executor:is_gameplay_presentation_active()
    -- A secondary target is selected before its movie can start.
    return self.skill_screen ~= nil or self:is_directive_movie_active() or (self.trick_movie ~= nil
        and (self.phase ~= "player_select_glass" or not self:is_trick_target_ability_active()))
end

function action_executor:sync_directive_movie()
    local active = self:is_directive_movie_active()
    if active == self.directive_movie_waiting then
        return
    end
    self.directive_movie_waiting = active
    if not active and self.active_seat ~= nil then
        self:set_phase(self.phase, { force_new_decision = true })
    else
        self.ipc:mark_dirty()
    end
end

function action_executor:resume_player_after_trick(source)
    local trick_ability = self.active_abilities.select_trick_card
    local glass_ability = self.active_abilities.select_glass_player
    if self.phase ~= "round_settlement" or self.goddess_hold ~= nil
        or self.pending_shuffle_release_fn ~= nil
        or self.trick_movie ~= nil or self:is_trick_target_ability_active()
        or (self.trick_ends_player_turn_until or 0.0) > os.clock()
        or (is_valid(glass_ability) and safe_prop(glass_ability, "bIsActive", true) ~= false)
        or not is_valid(trick_ability) or safe_prop(trick_ability, "bIsActive", true) == false then
        return
    end
    self.trick_effect_busy_until = 0.0
    self.trick_bump_token = self.trick_bump_token + 1
    local new_id = self:set_phase("player_turn", { force_new_decision = true })
    self:log("Minted post-trick decision_id=" .. tostring(new_id) .. " via " .. source .. ".")
end

function action_executor:tick_trick_movie(now)
    local movie = self.trick_movie
    if movie == nil then
        return
    end
    if not is_valid(movie.ability) or not same_uobj(movie.ability, self.active_abilities.select_trick_card)
        or safe_prop(movie.ability, "bIsActive", true) == false then
        self.trick_movie = nil
        self.ipc:mark_dirty()
        return
    end

    -- If the movie hook is missed, recover only when the same native ability has restored its hand UI.
    -- A wall-clock deadline alone cannot tell whether a movie or its fade is still playing.
    if not movie.finished then
        local cards = safe_prop(movie.ability, "WB Cards", nil)
        local ok, visible = safe_call(cards, "IsVisible")
        if ok and not visible then
            movie.hand_hidden = true
        elseif ok and visible and movie.hand_hidden and now >= movie.recover_after then
            movie.finished = true
        end
    end
    if not movie.finished and self.skill_screen and movie.probe_failed_since
        and not movie.probe_fault_reported and now - movie.probe_failed_since >= TRICK_PROBE_TIMEOUT_S then
        local game = self.latest_snapshot and self.latest_snapshot.game or {}
        self.ipc:push_event("trick_movie_probe_timeout", "player",
            "Cannot confirm native trick completion. Check the game before continuing. Do not replay the card.",
            { elapsed_seconds = now - movie.probe_failed_since, match_id = game.match_id,
              round_number = game.round_number, turn_number = game.turn_number }, "player")
        movie.probe_fault_reported = true
    end
    if movie.finished and not self:is_trick_target_ability_active() then
        if self.skill_screen then return end
        -- A late callback can outlive the 12 s guard. Keep the native handoff in charge
        -- (including duplicate callbacks) until the ability ends or the next state enters.
        if movie.ends_turn and self.phase == "round_settlement"
            and self.trick_ends_player_turn_until > 0 then return end
        -- On End Skill Item Movie precedes Restart V2 and the hand's fade-in.
        -- Submitting a second card in this gap leaks the previous transition.
        local hand = safe_prop(movie.ability, "WB Cards")
        local mounted, visible = safe_call(hand, "IsInViewport")
        if mounted then
            local _, animating = safe_call(safe_prop(hand, "WB_Common_Frame"), "IsAnyAnimationPlaying")
            if not visible or animating then return end
        end
        self.trick_movie = nil
        self.ipc:mark_dirty()
        self:resume_player_after_trick("native trick movie completion")
    end
end

function action_executor:schedule_post_trick_decision_bump(delay_override_ms)
    -- This timer remains for actions with no tracked movie. A tracked movie must reach native completion.
    self.trick_bump_token = (self.trick_bump_token or 0) + 1
    local expected_token = self.trick_bump_token
    local cap_mgen, cap_tgen = self.match_gen, self.table_gen
    self:defer_gt(delay_override_ms or 1600, function()
        if self.match_gen == cap_mgen and self.table_gen == cap_tgen and self.trick_bump_token == expected_token then
            self:resume_player_after_trick("post-trick timer")
        end
    end)
end

function action_executor:execute_play_trick_card(card_index, target_glass)
    self.last_trick_card_clock = os.clock()
    local idx = tonumber(card_index)
    if idx == nil or idx ~= math.floor(idx) or idx < 0 then
        return false, "INVALID_ACTION", "card_index must be a non-negative integer"
    end

    local main_game = safe_find_first("BCS_MainGameSubsystem")
    local progress_sub = safe_find_first("BCS_PlayerProgressSubsystem")
    if not is_valid(main_game) or not is_valid(progress_sub) then
        return false, "EXECUTION_FAILED", "MainGameSubsystem or PlayerProgressSubsystem unavailable"
    end

    local items = self.reader:read_native_hand_items(progress_sub) or {}

    local target_asset = items[idx + 1]
    if not is_valid(target_asset) then
        return false, "INVALID_ACTION", string.format("card_index %d out of range (hand size %d)", idx, #items)
    end

    -- Validate C++ playability via CanUseTrick
    local out_reason = { OutReason = 0 }
    local ok_can, can_use = safe_call(main_game, "CanUseTrick", target_asset, out_reason)
    if ok_can and can_use == false then
        return false, "INVALID_ACTION", string.format("Trick card #%d cannot be used (deny_reason=%s)", idx, tostring(out_reason.OutReason))
    end

    -- Validate optional target_glass upfront if supplied (pin exact ABCS_Glass* handle)
    if target_glass ~= nil then
        local g, g_err_code, g_err_msg = self:resolve_glass(target_glass)
        if not g then
            return false, g_err_code, g_err_msg
        end
        self.pending_trick_target_glass = math.floor(tonumber(target_glass))
        self.pending_trick_target_glass_obj = g
    else
        self.pending_trick_target_glass = nil
        self.pending_trick_target_glass_obj = nil
    end

    -- Turn-ending trick cards (0002 双杯双饮, 0005 错乱之钟, 0006 碎杯破局, 0009 呕吐之吻) exit
    -- SelectTrickCard immediately into SelectGlassPlayer or SelectGlassBartender — never mint a
    -- spurious intermediate player_turn via Watchdog or post-trick bump!
    local card_id, card_name = self:resolve_skill_card_info(target_asset, idx)
    local skill_id = tonumber(card_id:match("^DA_SkillItemV2_(%d%d%d%d)$"))
        or tonumber(safe_prop(target_asset, "SkillItemID", 0)) or 0
    local is_twohand_card = skill_id == 2
    local is_breakthrough_card = skill_id == 6
    local is_turn_ending_card = is_twohand_card or is_breakthrough_card or skill_id == 5 or skill_id == 9
    -- All ten selectable V2 trick assets have native movie sequences (including 0007 and 0010).
    local is_movie_card = skill_id >= 1 and skill_id <= 10
    local bump_delay_ms = is_turn_ending_card and 12000 or (is_movie_card and 6200 or 1800)

    local function mark_trick_busy()
        self.trick_effect_busy_until = os.clock() + (bump_delay_ms / 1000.0)
        if is_twohand_card then
            self.twohand_active_this_turn = true
        end
        if is_breakthrough_card then
            self.skip_player_glass_active = true
        end
        if is_turn_ending_card then
            self.trick_ends_player_turn_until = os.clock() + 12.0
        end
        -- A native invocation may synchronously publish a secondary glass decision.
        if self.phase == "player_turn" then
            self:set_phase("round_settlement")
        end
        if not is_turn_ending_card and self.trick_movie == nil then
            self:schedule_post_trick_decision_bump(bump_delay_ms)
        end
    end

    -- v2.0: the table's active hypnosis effect may forbid this card (glass-order conflicts / no cards after her pick)
    local card_allowed, card_why, card_code = self.directives:native_card_allowed(card_id)
    if not card_allowed then
        self.pending_trick_target_glass = nil
        self.pending_trick_target_glass_obj = nil
        return false, card_code or "EFFECT_NOT_ALLOWED", card_why
    end

    -- 1. Primary native Blueprint path: prefer GA_MainGameState_SelectTrickCard_C:"OnSelected_Card"(skillAsset)
    -- so the game's native UI teardown cleanly hides WB Cards, description panel, gothic frame, and "对决" button
    -- BEFORE playing the trick animation & target-glass selection! Only fall back to WB_MainGame_SkillCard_C:Pressed()
    -- or Run Skill Item V2 (explicitly collapsing WB Cards so hand cards NEVER occlude the animation!).
    local active_trick = self.active_abilities.select_trick_card
    if is_movie_card and is_valid(active_trick) then
        -- Arm before invoking Unreal so a synchronous movie callback belongs to this play as well.
        self.trick_movie = { ability = active_trick, ends_turn = is_turn_ending_card,
            recover_after = os.clock() + bump_delay_ms / 1000.0 }
    end
    if is_valid(active_trick) then
        local select_fn = self:bp_sym("select_trick_card_fn", "OnSelected_Card")
        local run_fn = self:bp_sym("run_skill_item_fn", "Run Skill Item V2")
        local used_fn = nil
        if safe_call(active_trick, select_fn, target_asset) then
            used_fn = select_fn
        else
            -- Try clicking matching WB_MainGame_SkillCard_C widget before raw Run Skill Item V2
            local card_widgets = safe_find_all("WB_MainGame_SkillCard_C")
            for _, widget in ipairs(card_widgets) do
                local skill_data = safe_prop(widget, "SkillData", nil)
                if is_valid(skill_data) and skill_data == target_asset and safe_call(widget, "Pressed") then
                    used_fn = "WB_MainGame_SkillCard_C:Pressed"
                    break
                end
            end
            if not used_fn and safe_call(active_trick, run_fn, target_asset) then
                used_fn = run_fn
                -- Hide WB Cards, FrameAfterSelectCard & TrickTaxCoin when bypassing OnSelected_Card so UI never occludes the animation!
                local wb_cards = safe_prop(active_trick, "WB Cards", nil)
                if is_valid(wb_cards) then
                    safe_call(wb_cards, "SetVisibility", 1)
                end
                local frame_after = safe_prop(active_trick, "FrameAfterSelectCard", nil)
                if is_valid(frame_after) then
                    safe_call(frame_after, "SetVisibility", 1)
                end
                if safe_prop(active_trick, "bTrickTaxCoinShown", false) == true then
                    safe_call(active_trick, "HideTrickTaxCoin")
                end
            end
        end
        if used_fn then
            self:record_trick_used(target_asset, target_glass, idx)
            self.ipc:push_event(
                "trick_card_played",
                "player",
                string.format("Darling played trick card %s (#%d).", card_name, idx),
                { card_index = idx, card_id = card_id, card_name = card_name, target_glass = target_glass },
                "public"
            )
            mark_trick_busy()
            return true, nil, "Played trick card #" .. tostring(idx) .. " via " .. used_fn
        end
    end

    -- 2. Secondary path: find matching UWB_MainGame_SkillCard_C widget and invoke :Pressed()
    local card_widgets = safe_find_all("WB_MainGame_SkillCard_C")
    for _, widget in ipairs(card_widgets) do
        local skill_data = safe_prop(widget, "SkillData", nil)
        if is_valid(skill_data) and skill_data == target_asset then
            if safe_call(widget, "Pressed") then
                self:record_trick_used(target_asset, target_glass, idx)
                self.ipc:push_event(
                    "trick_card_played",
                    "player",
                    string.format("Darling played trick card %s (#%d).", card_name, idx),
                    { card_index = idx, card_id = card_id, card_name = card_name, target_glass = target_glass },
                    "public"
                )
                mark_trick_busy()
                return true, nil, "Played trick card #" .. tostring(idx)
            end
        end
    end

    -- 3. Tertiary path: UBCS_DrinkerSkillComponent:ActivateSkillItem(idx)
    self.trick_movie = nil -- Direct skill activation bypasses the SelectTrickCard movie Blueprint.
    local player = safe_prop(main_game, "Player", nil)
    local drinker_skill = is_valid(player) and safe_prop(player, "DrinkerSkill", nil) or nil
    if is_valid(drinker_skill) and safe_call(drinker_skill, "ActivateSkillItem", idx) then
        self:record_trick_used(target_asset, target_glass, idx)
        self.ipc:push_event(
            "trick_card_played",
            "player",
            string.format("Darling activated trick card %s (#%d).", card_name, idx),
            { card_index = idx, card_id = card_id, card_name = card_name, target_glass = target_glass },
            "public"
        )
        mark_trick_busy()
        return true, nil, "Activated trick card #" .. tostring(idx)
    end

    self.pending_trick_target_glass = nil
    self.pending_trick_target_glass_obj = nil
    self.trick_movie = nil
    return false, "EXECUTION_FAILED", "No active SelectTrickCard ability, WB_MainGame_SkillCard_C widget, or DrinkerSkill found for card #" .. tostring(idx)
end

function action_executor:schedule_post_rule_reroll_decision_bump(prev_rule_obj)
    -- After respond_rule_proposal("reject"/"reroll"), GA_MainGameState_SuggestChangeRules_C:Change()
    -- rerolls LastSuggestedFamSkill while remaining in phase="player_respond_rule".
    -- Mint a fresh decision_id once the reroll lands so wait_next=true wakes immediately!
    local expected_id = self.decision_id
    local attempts = 0
    local function check_and_bump()
        attempts = attempts + 1
        local still_awaiting = (self.phase == "player_respond_rule" and self.decision_id == expected_id)
        if not still_awaiting then
            return
        end
        local mg = safe_find_first("BCS_MainGameSubsystem")
        local cur_rule = is_valid(mg) and safe_prop(mg, "LastSuggestedFamSkill", nil) or nil
        local changed = (cur_rule ~= nil and cur_rule ~= prev_rule_obj)
        if not changed and attempts < 6 then
            self:defer_gt(120, check_and_bump)
            return
        end
        if self.phase == "player_respond_rule" and self.decision_id == expected_id then
            local new_id = self:set_phase("player_respond_rule", { force_new_decision = true })
            self:log("Minted post-reroll decision_id=" .. tostring(new_id) .. " so wait_next wakes with new pending_rule_proposal.")
        end
    end

    self:defer_gt(180, check_and_bump)
end

function action_executor:execute_respond_rule_proposal(decision)
    if decision ~= "accept" and decision ~= "reject" and decision ~= "reroll" then
        return false, "INVALID_ACTION", "decision must be 'accept', 'reject', or 'reroll'"
    end

    local mg_pre = safe_find_first("BCS_MainGameSubsystem")
    local prev_rule = is_valid(mg_pre) and safe_prop(mg_pre, "LastSuggestedFamSkill", nil) or nil
    local is_reroll = (decision == "reject" or decision == "reroll")

    -- 1. Primary live-verified Blueprint path: prefer clicking active WB_Choise button when visible
    -- (so the game's native UI close animation cleans up WB_Choise & WB_Skill), falling back to Accept()/Change().
    local active_suggest = self.active_abilities.suggest_change_rules
    if is_valid(active_suggest) then
        local wb_choise = safe_prop(active_suggest, self:bp_sym("rule_wb_choise_prop", "WB_Choise"), nil)
        if is_valid(wb_choise) then
            local ok_v, vis = safe_call(wb_choise, "IsVisible")
            if ((not ok_v) or vis == true) and click_wb_choise(wb_choise, decision == "accept") then
                self.ipc:push_event(
                    "rule_proposal_responded",
                    "player",
                    string.format("Darling chose '%s' on Femme Soule's rule proposal.", decision),
                    { decision = decision },
                    "public"
                )
                if is_reroll then
                    self:schedule_post_rule_reroll_decision_bump(prev_rule)
                end
                return true, nil, "Submitted rule response via active WB_Choise"
            end
        end

        local fn_name = (decision == "accept")
            and self:bp_sym("rule_accept_fn", "Accept")
            or self:bp_sym("rule_change_fn", "Change")
        if safe_call(active_suggest, fn_name) then
            self.ipc:push_event(
                "rule_proposal_responded",
                "player",
                string.format("Darling chose '%s' on Femme Soule's rule proposal.", decision),
                { decision = decision },
                "public"
            )
            if is_reroll then
                self:schedule_post_rule_reroll_decision_bump(prev_rule)
            end
            return true, nil, "Submitted rule response via SuggestChangeRules:" .. fn_name
        end
    end

    -- 2. Fallback: scan active UWB_Choise_C widgets (UseMoney / UseMoneyRight heuristic)
    local choice_widgets = safe_find_all("WB_Choise_C")
    for _, w in ipairs(choice_widgets) do
        local ok_vis, vis = safe_call(w, "IsVisible")
        if (not ok_vis) or vis == true then
            if click_wb_choise(w, decision == "accept") then
                self.ipc:push_event(
                    "rule_proposal_responded",
                    "player",
                    string.format("Darling chose '%s' on Femme Soule's rule proposal.", decision),
                    { decision = decision },
                    "public"
                )
                if is_reroll then
                    self:schedule_post_rule_reroll_decision_bump(prev_rule)
                end
                return true, nil, "Submitted rule response: " .. decision
            end
        end
    end

    -- 3. Fallback: UBCS_ChoiceListWidget
    for _, lw in ipairs(safe_find_all("BCS_ChoiceListWidget")) do
        local buttons = safe_tarray(safe_prop(lw, "ChoiceButtons", nil))
        if #buttons > 0 then
            local target_idx = (decision == "accept") and 1 or math.min(2, #buttons)
            if decision == "reroll" and #buttons >= 3 then
                target_idx = 3
            end
            local btn = buttons[target_idx]
            if is_valid(btn) and safe_call(btn, "OnButtonClicked") then
                return true, nil, "Submitted rule response via ChoiceListWidget: " .. decision
            end
        end
    end

    return false, "EXECUTION_FAILED", "No active rule response ability or widget found"
end

function action_executor:execute_choose_skill_item(item_index)
    local idx = tonumber(item_index)
    if idx == nil or idx ~= math.floor(idx) or idx < 0 then
        return false, "INVALID_ACTION", "item_index must be a non-negative integer"
    end

    -- 1. Live-verified GA_MainGameState_DrawCard_C: "Skill Item Datas" + "On Drawed"
    local active_draw = self.active_abilities.draw_card
    if is_valid(active_draw) then
        local datas = safe_tarray(safe_prop(active_draw, self:bp_sym("draw_card_datas_prop", "Skill Item Datas"), nil))
        local chosen_asset = datas[idx + 1]
        if is_valid(chosen_asset) then
            local draw_fn = self:bp_sym("draw_card_select_fn", "On Drawed")
            if safe_call(active_draw, draw_fn, chosen_asset) then
                self.ipc:push_event(
                    "skill_item_chosen",
                    "player",
                    string.format("Darling drew skill item #%d.", idx),
                    { item_index = idx },
                    "player"
                )
                return true, nil, "Chose draw card #" .. tostring(idx) .. " via On Drawed"
            end
        end
    end

    -- 2. Live-verified GA_MainGameState_ChoiseSkillItem_C: "SkillItem Optionss" (double 'ss')
    local active_choice = self.active_abilities.choose_skill_item
    if is_valid(active_choice) then
        local actors = safe_tarray(safe_prop(active_choice, self:bp_sym("skill_options_prop", "SkillItem Optionss"), nil))
        local chosen_actor = actors[idx + 1]
        if is_valid(chosen_actor) then
            local sel_sub = safe_find_first("BCS_ActorSelectionSubsystem")
            if is_valid(sel_sub) then
                safe_call(sel_sub, "SetSelectedActor", chosen_actor)
            end
            if safe_call(chosen_actor, "Select") or safe_call(chosen_actor, "ReceiveActorOnClicked", {}) then
                self.ipc:push_event(
                    "skill_item_chosen",
                    "player",
                    string.format("Darling chose skill item #%d.", idx),
                    { item_index = idx },
                    "player"
                )
                return true, nil, "Chose skill item actor #" .. tostring(idx)
            end
        end
    end

    -- 3. Fallback: visible UWB_MainGame_SkillCard_C choice cards
    local visible_cards = {}
    for _, w in ipairs(safe_find_all("WB_MainGame_SkillCard_C")) do
        local ok_vis, vis = safe_call(w, "IsVisible")
        if (not ok_vis) or vis == true then
            visible_cards[#visible_cards + 1] = w
        end
    end
    local chosen_card = visible_cards[idx + 1]
    if is_valid(chosen_card) and safe_call(chosen_card, "Pressed") then
        self.ipc:push_event(
            "skill_item_chosen",
            "player",
            string.format("Darling chose skill item #%d.", idx),
            { item_index = idx },
            "player"
        )
        return true, nil, "Chose skill item #" .. tostring(idx)
    end

    -- 4. Fallback: UBCS_ChoiceListWidget buttons
    for _, lw in ipairs(safe_find_all("BCS_ChoiceListWidget")) do
        local buttons = safe_tarray(safe_prop(lw, "ChoiceButtons", nil))
        local btn = buttons[idx + 1]
        if is_valid(btn) and safe_call(btn, "OnButtonClicked") then
            return true, nil, "Chose skill item #" .. tostring(idx) .. " via ChoiceListWidget"
        end
    end

    return false, "INVALID_ACTION", string.format("Skill item index %d not available", idx)
end

function action_executor:execute_propose_rule(rule_index, rule_id, deferred_dialogue)
    -- Handle refreshes during pre-thinking must not change what an index means.
    if self.prethink_rule and type(rule_index) == "number" and type(rule_id) ~= "string" then
        local option = self.prethink_rule.options[rule_index + 1]
        if not option then
            return false, "INVALID_ACTION", "Rule index outside the offered options"
        end
        rule_id = option.id
        rule_index = nil
    end
    local handles = self.latest_handles and self.latest_handles.rules or {}
    local target_rule = nil

    if type(rule_id) == "string" and rule_id ~= "" then
        target_rule = handles[rule_id]
    end
    if not is_valid(target_rule) and rule_index ~= nil then
        local idx = tonumber(rule_index)
        if idx ~= nil and idx == math.floor(idx) and idx >= 0 then
            target_rule = handles[idx]
        end
    end

    if not is_valid(target_rule) and self.prethink_rule ~= nil then
        local _, live_handles = self:read_live_candidate_fam_rules(nil)
        if type(rule_id) == "string" and rule_id ~= "" then
            target_rule = live_handles[rule_id]
        end
        if not is_valid(target_rule) and rule_index ~= nil then
            local idx = tonumber(rule_index)
            if idx ~= nil and idx == math.floor(idx) and idx >= 0 then
                target_rule = live_handles[idx]
            end
        end
    end

    -- UE 5.8 GC resilience: if handles[id/idx] was swept while Goddess was thinking,
    -- resolve DA_FamSkillItem_XXXX from the latest snapshot options (or direct rule_id)
    -- and reload the DataAsset on demand via StaticFindObject / LoadAsset!
    if not is_valid(target_rule) then
        local resolved_id = nil
        local opts = self.latest_snapshot
            and self.latest_snapshot.goddess
            and self.latest_snapshot.goddess.rule_proposal_options
            or {}
        if type(rule_id) == "string" and rule_id ~= "" then
            for _, opt in ipairs(opts) do
                if opt and opt.id == rule_id then
                    resolved_id = opt.id
                    break
                end
            end
        end
        if not resolved_id and rule_index ~= nil then
            local idx = tonumber(rule_index)
            if idx ~= nil and idx == math.floor(idx) and idx >= 0 then
                for _, opt in ipairs(opts) do
                    if opt and opt.index == idx and type(opt.id) == "string" then
                        resolved_id = opt.id
                        break
                    end
                end
            end
        end
        if type(resolved_id) == "string" and resolved_id ~= "" then
            local asset_path = string.format(
                "/Game/Bacchus/Gameplay/MainGame/SkillItem/FamSkill/%s.%s",
                resolved_id, resolved_id
            )
            local obj = safe_static_find(asset_path)
            if not is_valid(obj) and LoadAsset ~= nil then
                local ok_l, loaded = pcall(LoadAsset, asset_path)
                if ok_l and is_valid(loaded) then
                    obj = loaded
                end
            end
            if is_valid(obj) then
                target_rule = obj
                self:log("Reloaded GC-swept Femme rule asset on demand: " .. resolved_id)
            end
        end
    end

    if not is_valid(target_rule) then
        return false, "INVALID_ACTION", "Requested Femme rule not found in candidate rule_proposal_options"
    end

    local chosen_fmt = self.reader:format_fam_rule_item(target_rule)
    local chosen_id = chosen_fmt and chosen_fmt.id or nil

    -- Stage 2 pre-think buffer: hold rule + cooldown spend + dialogue until SuggestChangeRules actually activates!
    if self.prethink_rule ~= nil and self.goddess_hold == nil then
        if chosen_id == nil or not self.prethink_rule.option_ids or not self.prethink_rule.option_ids[chosen_id] then
            return false, "INVALID_ACTION", "Requested Femme rule not in current pre-think candidate options"
        end
        self.prethink_rule_committed = {
            rule = target_rule,
            rule_id = chosen_id,
            dialogue_info = deferred_dialogue,
            match_gen = self.match_gen,
            table_gen = self.table_gen,
        }
        self.buffered_goddess_rule = target_rule
        self.prethink_rule = nil
        self:set_phase("round_settlement")
        self:record_timeline("prethink_propose_rule_buffered", {
            native_ability = "SuggestChangeRules",
            callback_result = tostring(chosen_id),
        })
        self:log("Buffered pre-thought Femme rule " .. tostring(chosen_id) .. " for 0ms SuggestChangeRules injection.")
        return true, nil, "Buffered pre-thought Femme rule: " .. tostring(chosen_id)
    end

    -- Only a committed AI proposal spends the cooldown. Native Change() rerolls
    -- neither replace it nor get filtered by it, even when the player refuses.
    if self.directives:balance_active(self:directive_mode_context()) then
        self.directives.cooling_rule_id = chosen_id
    end

    local main_game = safe_find_first("BCS_MainGameSubsystem")
    if is_valid(main_game) then
        pcall(function()
            main_game.PendingNextFamSkill = target_rule
            main_game.LastSuggestedFamSkill = target_rule
        end)
    end
    self.buffered_goddess_rule = target_rule
    self.propose_rule_commit_in_flight = true

    local hold = self.goddess_hold
    self.goddess_hold = nil
    if hold then
        local ok_re = self:reactivate_held_goddess_ability(hold, false)
        if ok_re then
            return true, nil, "Goddess proposed Femme rule"
        end
    end
    self.propose_rule_commit_in_flight = false

    local ui_lib = safe_static_find("/Script/Bacchus.Default__BCS_FamRuleUILibrary")
    if is_valid(ui_lib) and is_valid(main_game) then
        safe_call(ui_lib, "NotifyFamTrickSuggestChanged", main_game)
    end
    return true, nil, "Set PendingNextFamSkill for Goddess rule proposal"
end

function action_executor:execute_fallback_turn(seat, decision_id, reason)
    -- Idempotent per docs/protocol.md Section 6 step 4
    if self:is_gameplay_presentation_active()
        or (decision_id ~= nil and decision_id ~= self.decision_id) then
        return true, nil, "Already resolved"
    end

    self:log(string.format("Executing fallback_turn for seat=%s decision=%s reason=%s", tostring(seat), tostring(decision_id), tostring(reason)))

    if seat == "goddess" then
        -- v2.0 ①: a Goddess-first pick that never arrives must not stall the table
        if self:is_goddess_first_awaiting() then
            return self:resolve_goddess_first_fallback(reason)
        end
        local hold = self.goddess_hold
        self.goddess_hold = nil
        if hold then
            self:set_phase("round_settlement")
            local ok_re, msg_re = self:reactivate_held_goddess_ability(hold, true)
            if ok_re then
                return true, nil, "Fallback released Goddess turn to native AI"
            end
            return true, nil, "Fallback cleared Goddess hold (" .. tostring(msg_re) .. ")"
        end
        if self.prethink_glass ~= nil then
            self.prethink_glass = nil
            self.buffered_goddess_glass = nil
            self.committed_goddess_glass = nil
            self.buffered_goddess_glass_is_prethink = false
            self.bypass_goddess_hijack_once = true
            self.bypass_fam_select_glass_active = true
            self:set_phase("round_settlement")
            return true, nil, "Fallback released pre-thought Goddess select_glass to native AI"
        end
        if self.prethink_rule ~= nil then
            self.prethink_rule = nil
            self.prethink_rule_committed = nil
            self.buffered_goddess_rule = nil
            self.prethink_rule_bypass_once = true
            self:set_phase("round_settlement")
            return true, nil, "Fallback released pre-thought Goddess propose_rule to native AI"
        end
        return true, nil, "Already resolved"
    end

    -- A queued selection already has a timeout and must not be replaced by a default.
    if self.pending_player_glass then
        return true, nil, "Glass selection in progress"
    end
    if self.directives.pending_effect_choice then
        local effect = self.directives:_available_effects()[1]
        local res = self:do_choose_hypnosis_effect(effect, { target_position = self:available_glass_positions()[1] })
        return res.ok, res.error_code, res.message
    end
    if self.phase == "player_turn" or self.phase == "player_select_glass" then
        local glasses = (self.latest_snapshot and self.latest_snapshot.table and self.latest_snapshot.table.glasses) or {}
        for _, g in ipairs(glasses) do
            if g.consumed ~= true then
                local ok_s, ec, em = self:execute_select_glass("player", g.index)
                if ok_s then
                    return true, nil, "Fallback selected glass #" .. tostring(g.index)
                end
                return false, ec, em
            end
        end
    elseif self.phase == "player_choose_drinks" then
        return self:execute_respond_drink_deal("confirm")
    elseif self.phase == "player_respond_rule" then
        return self:execute_respond_rule_proposal("accept")
    elseif self.phase == "player_choose_skill_item" then
        return self:execute_choose_skill_item(0)
    elseif self.phase == "player_discard" then
        return self:auto_discard_overflow(nil, reason or "turn_timeout")
    end

    return true, nil, "Fallback acknowledged (no pending interactive widget)"
end

function action_executor:execute_respond_drink_deal(decision)
    local d = string.lower(tostring(decision or ""))
    if d == "accept" then d = "confirm" end
    if d == "change" then d = "reroll" end
    if d ~= "confirm" and d ~= "reroll" then
        return false, "INVALID_ACTION", "decision must be 'confirm' or 'reroll'"
    end

    local pdb = self.active_abilities.play_drink_to_board
    if not is_valid(pdb) or safe_prop(pdb, "bIsActive", true) == false then
        pdb = safe_find_first("GA_MainGameState_PlayDrinkToBoard_C")
        if is_valid(pdb) and safe_prop(pdb, "bIsActive", true) ~= false then
            self.active_abilities.play_drink_to_board = pdb
        else
            pdb = nil
        end
    end
    if not is_valid(pdb) then
        return false, "STALE_DECISION", "No active GA_MainGameState_PlayDrinkToBoard_C found."
    end

    local wc = safe_prop(pdb, "WB Choise", nil)
    local mg = safe_find_first("BCS_MainGameSubsystem")

    if d == "confirm" then
        if is_valid(mg) then
            local dealt = self.reader:read_dealt_drinks(mg, nil)
            if type(dealt) == "table" and #dealt > 0 then
                self.dealt_drinks = dealt
            end
        end
        -- Prefer clicking visible WB Choise right hand so native hand-press & widget close animation plays cleanly!
        local ok_call = false
        if is_valid(wc) then
            local ok_wv, wvis = safe_call(wc, "IsVisible")
            if (not ok_wv) or wvis == true then
                ok_call = click_wb_choise(wc, true)
            end
        end
        if not ok_call then
            ok_call = safe_call(pdb, "Accept") or (is_valid(wc) and click_wb_choise(wc, true))
        end
        if not ok_call then
            return false, "EXECUTION_FAILED", "Failed to invoke PlayDrinkToBoard:Accept() or WB Choise right hand."
        end
        self:set_phase("round_settlement", { winner = nil })
        self:log("Player confirmed dealt drink set (entering shuffle).")
        return true, nil, "Confirmed dealt drink set"
    end

    -- decision == "reroll": verify coins >= RerollCost first!
    local cost = tonumber(safe_prop(pdb, "RerollCost", nil))
    if cost == nil and is_valid(mg) then
        local ok_rc, rc = safe_call(mg, "GetRerollCost", tonumber(safe_prop(pdb, "RerollCount", 0)) or 0)
        if ok_rc and type(rc) == "number" then cost = rc end
    end
    cost = cost and math.floor(cost) or 0
    local prog = safe_find_first("BCS_PlayerProgressSubsystem")
    local coins = nil
    if is_valid(prog) then
        local ok_c, c = safe_call(prog, "GetCoin")
        coins = math.floor(tonumber(ok_c and c or safe_prop(prog, "CurrentCoins", 0)) or 0)
    end
    if coins ~= nil and coins < cost then
        return false, "INSUFFICIENT_COINS", string.format("Not enough coins to reroll drinks (need %d, have %d).", cost, coins)
    end

    local function deck_sig(drinks)
        if type(drinks) ~= "table" or #drinks == 0 then
            return ""
        end
        local parts = {}
        for i = 1, #drinks do
            local d = drinks[i]
            parts[#parts + 1] = tostring(d and d.drink_id or "?") .. ":" .. tostring(d and d.abv or "?")
        end
        return table.concat(parts, ",")
    end

    local prev_count = math.floor(tonumber(safe_prop(pdb, "RerollCount", 0)) or 0)
    local prev_drinks = is_valid(mg) and self.reader:read_dealt_drinks(mg, nil) or self.dealt_drinks
    local prev_sig = deck_sig(prev_drinks)
    local ok_rr = false
    if is_valid(wc) then
        local ok_wv, wvis = safe_call(wc, "IsVisible")
        if (not ok_wv) or wvis == true then
            ok_rr = click_wb_choise(wc, false)
        end
    end
    if not ok_rr then
        ok_rr = safe_call(pdb, "Reroll") or (is_valid(wc) and click_wb_choise(wc, false))
    end
    if not ok_rr then
        return false, "EXECUTION_FAILED", "Failed to invoke PlayDrinkToBoard:Reroll() or WB Choise left hand."
    end

    -- Wait for Rotate Board -> Put Glass to populate the NEW DrinkDeck & re-show WB Choise before minting decision!
    self:set_phase("round_settlement", { winner = nil })
    local attempts = 0
    local function poll_after_reroll()
        attempts = attempts + 1
        if not is_valid(pdb) or safe_prop(pdb, "bIsActive", true) == false then
            return
        end
        if self.phase == "player_choose_drinks" or self.phase == "player_turn" then
            return
        end
        local cur_count = math.floor(tonumber(safe_prop(pdb, "RerollCount", prev_count)) or prev_count)
        local w2 = safe_prop(pdb, "WB Choise", nil)
        local vis = false
        if is_valid(w2) then
            local ok_v, v = safe_call(w2, "IsVisible")
            vis = (ok_v and v == true)
        end
        local mg2 = safe_find_first("BCS_MainGameSubsystem")
        local cur_drinks = is_valid(mg2) and self.reader:read_dealt_drinks(mg2, nil) or {}
        local cur_sig = deck_sig(cur_drinks)
        local deck_changed = (cur_sig ~= "" and cur_sig ~= prev_sig)
        -- Require deck_changed (or >=10 polls = ~2.7s fallback in case RNG dealt identical 3 drinks)
        if cur_count > prev_count and vis and (deck_changed or attempts >= 10) then
            if #cur_drinks > 0 then
                self.dealt_drinks = cur_drinks
            end
            local new_id = self:set_phase("player_choose_drinks", { force_new_decision = true })
            self:log(string.format(
                "Minted post-reroll player_choose_drinks decision_id=%s (reroll_count=%d, deck_changed=%s, drinks=%s).",
                tostring(new_id),
                cur_count,
                tostring(deck_changed),
                cur_sig
            ))
            return
        end
        if attempts < 22 then
            self:defer_gt(200, poll_after_reroll)
        end
    end
    self:defer_gt(900, poll_after_reroll)
    self:log(string.format("Player rerolled drink deal (cost=%d, prev_count=%d).", cost, prev_count))
    return true, nil, string.format("Rerolled drink set (cost=%d)", cost)
end

function action_executor:execute_peek(params, decision_id, dialogue)
    if not self.ipc or not self.ipc:is_goddess_can_peek() then
        return false, "PEEK_DISABLED", "Hell Mode goddess peek is disabled (goddess_can_peek=false)."
    end

    local window = params and params.window or nil
    if window == "select" or self.phase == "goddess_turn" then
        return false, "PEEK_NOT_ALLOWED_IN_PHASE", "Goddess can only peek once right after shuffle before the player acts (not during goddess_turn)."
    end

    local main_game = safe_find_first("BCS_MainGameSubsystem")
    local peek_blocked, peek_block_reason = self:is_peek_blocked_by_rule_turn(main_game)
    if peek_blocked then
        self:close_goddess_optional_window(false)
        return false, "PEEK_DISABLED_ON_RULE_TURN", string.format(
            "Goddess peek is disabled for this table (%s).",
            tostring(peek_block_reason)
        )
    end

    if self.player_used_trick_this_turn == true then
        self:close_goddess_optional_window(false)
        return false, "WINDOW_CLOSED", "Player has already played a trick card this turn; post-shuffle peek window is closed."
    end

    local ow = self.goddess_optional_window
    if not ow or ow.open ~= true then
        return false, "WINDOW_CLOSED", "Post-shuffle peek window is closed (only available right after shuffle before player acts)."
    end
    if decision_id ~= nil and ow.window_id ~= nil and decision_id ~= ow.window_id then
        return false, "WINDOW_CLOSED", string.format("Shuffle window '%s' is closed (current='%s').", tostring(decision_id), tostring(ow.window_id))
    end
    if self.goddess_peeked_this_turn and self.goddess_peeked_this_turn.shuffle == true then
        return false, "ALREADY_PEEKED_THIS_TURN", "Goddess has already peeked once this turn."
    end
    window = "shuffle"

    local base_drinks = self.reader:read_base_drinks_for_peek(main_game)
    if not prethink.shuffle_signature(base_drinks) then
        return false, "BOARD_STATE_UNSETTLED", "Wait for all three glasses to settle before peeking."
    end
    self.goddess_peeked_this_turn.shuffle = true
    ow.can_peek = false

    local round_num, turn_num = 0, 0
    if is_valid(main_game) then
        local ok_r, r = safe_call(main_game, "GetCurrentRoundNumber")
        if ok_r and type(r) == "number" then round_num = math.floor(r) end
        turn_num = math.floor(tonumber(safe_prop(main_game, "CurrentTurn", 0)) or 0)
    end
    self.shuffle_peek_memory = json.object({
        round = round_num,
        turn = turn_num,
        window_id = ow.window_id or "",
        peeked_at = "shuffle",
        glasses = base_drinks,
    })

    -- Immediate public notification (A2: ZERO leak of peeked drink contents!)
    self.ipc:push_event(
        "goddess_peeked",
        "goddess",
        "Femme Soule peeked at the glasses (shuffle window).",
        { window = "shuffle" },
        "public"
    )
    self.ipc:mark_dirty()

    -- Top-of-table in-game peek notification banner + optional voice/dialogue
    -- Stage 1 visual polish: defer UI banner/dialogue/voice until shuffle animation settles so
    -- the pink eye & dialogue appear naturally once cups land (zero edit to ui_immersion.lua!).
    local voice_asset = (type(dialogue) == "table" and dialogue.voice_asset_path)
        or (params and params.voice_asset_path)
    local voice_id = (type(dialogue) == "table" and dialogue.voice_id)
        or (params and params.voice_id)
    if self.shuffle_visuals_deferred == true then
        local q = self:ensure_deferred_shuffle_visuals()
        q.peek_banner = "shuffle"
        if type(dialogue) == "table" and type(dialogue.text) == "string" and dialogue.text ~= "" then
            q.dialogues[#q.dialogues + 1] = {
                seat = "goddess",
                text = dialogue.text,
                emotion = dialogue.emotion,
                voice_asset = voice_asset,
                voice_id = voice_id,
            }
        elseif voice_asset or voice_id then
            q.voices[#q.voices + 1] = { voice_asset = voice_asset, voice_id = voice_id }
        end
    else
        pcall(function()
            self.ui:show_peek_banner("shuffle")
            if type(dialogue) == "table" and type(dialogue.text) == "string" and dialogue.text ~= "" then
                if not self:is_repeated_auto_goddess_line(dialogue.text) then
                    self:show_action_dialogue("goddess", dialogue.text, dialogue.emotion, voice_asset, voice_id)
                end
            elseif voice_asset or voice_id then
                self.ui:play_voice(voice_asset, voice_id)
            end
        end)
    end

    -- If caller finished the shuffle window in 1 call (e.g. peek(wait_next=true)), enter player_turn immediately!
    if params and params.close_shuffle_window == true then
        self:close_goddess_optional_window(true)
    end

    self:log(string.format("Executed Hell Mode Goddess post-shuffle peek (glasses=%d, close_now=%s)", #base_drinks, tostring(params and params.close_shuffle_window == true)))
    return true, nil, string.format("Peeked %d unconsumed glass(es) in shuffle window", #base_drinks)
end

-- ============================================================================
-- Command Envelope Dispatcher (docs/protocol.md Section 6)
-- ============================================================================

function action_executor:play_action_dialogue(seat, cmd, voice_asset, voice_id)
    -- Per docs/reflection/game_api_map.md §9.1: during natively-voiced transitions (propose_rule cut-in),
    -- suppress mod SpawnSound2D voice & route text non-intrusively so native cut-in voice + lip-sync stay 100% in sync!
    local is_voiced_transition = (cmd.action == "propose_rule")
    local dlg_opts = { suppress_voice = is_voiced_transition, prefer_subtitle = is_voiced_transition }
    local defer_shuffle_ui = (self.shuffle_visuals_deferred == true and seat == "goddess" and cmd.action == "push_glass")
    if type(cmd.dialogue) == "table" and type(cmd.dialogue.text) == "string" and cmd.dialogue.text ~= "" then
        if seat == "goddess" and self:is_repeated_auto_goddess_line(cmd.dialogue.text) then
            return
        end
        if defer_shuffle_ui then
            local q = self:ensure_deferred_shuffle_visuals()
            q.dialogues[#q.dialogues + 1] = {
                seat = seat,
                text = cmd.dialogue.text,
                emotion = cmd.dialogue.emotion,
                voice_asset = voice_asset,
                voice_id = voice_id,
                opts = dlg_opts,
            }
        else
            self:show_action_dialogue(seat, cmd.dialogue.text, cmd.dialogue.emotion, voice_asset, voice_id, dlg_opts)
        end
    elseif (not is_voiced_transition) and (voice_asset or voice_id) then
        if defer_shuffle_ui then
            local q = self:ensure_deferred_shuffle_visuals()
            q.voices[#q.voices + 1] = { voice_asset = voice_asset, voice_id = voice_id }
        else
            pcall(function()
                self.ui:play_voice(voice_asset, voice_id)
            end)
        end
    end
end

function action_executor:check_match_state_ready(action)
    local main_game = safe_find_first("BCS_MainGameSubsystem")
    if not is_valid(main_game) then
        local reason = string.format("MainGameSubsystem unavailable; refusing side-effecting action '%s'.", tostring(action))
        self:record_timeline("action_refused", { callback_result = "MATCH_STATE_INSUFFICIENT:" .. tostring(action) })
        return false, "MATCH_STATE_INSUFFICIENT", reason
    end
    local ok_ig, in_game = safe_call(main_game, "IsInGamePhase")
    if ok_ig and in_game == false then
        local reason = string.format("Game is not in an active match phase; refusing side-effecting action '%s'.", tostring(action))
        self:record_timeline("action_refused", { callback_result = "MATCH_STATE_INSUFFICIENT:" .. tostring(action) })
        return false, "MATCH_STATE_INSUFFICIENT", reason
    end
    return true, nil, nil
end

function action_executor:handle_command(seat, cmd)
    local cmd_id = cmd.cmd_id or string.format("cmd_%s_%d", tostring(seat), tonumber(cmd.seq) or 0)
    local seq = tonumber(cmd.seq) or 0
    local action = cmd.action
    local params = type(cmd.params) == "table" and cmd.params or {}
    local decision_id = cmd.decision_id

    local function ack_ok(msg)
        self.ipc:push_ack(cmd_id, seat, seq, "ok", nil, msg or "OK")
    end

    local function ack_err(code, msg)
        self.ipc:push_ack(cmd_id, seat, seq, "error", code, msg or code)
    end

    if seat == "goddess" and self.ipc.paused_seats and self.ipc.paused_seats.goddess then
        ack_err("TAKEOVER_PAUSED", "Goddess AI is disabled.")
        return
    end

    local voice_asset = (type(cmd.dialogue) == "table" and cmd.dialogue.voice_asset_path) or params.voice_asset_path
    local voice_id = (type(cmd.dialogue) == "table" and cmd.dialogue.voice_id) or params.voice_id

    -- 1. say_dialogue is always allowed (not decision-bound, allowed even when paused)
    if action == "say_dialogue" then
        local text = params.text or (type(cmd.dialogue) == "table" and cmd.dialogue.text)
        local emotion = params.emotion or (type(cmd.dialogue) == "table" and cmd.dialogue.emotion)
        local repeated = seat == "goddess" and self:is_repeated_auto_goddess_line(text)
        local ok, msg
        if repeated then
            ok, msg = true, "Goddess dialogue already shown."
        elseif seat == "goddess" and self.shuffle_visuals_deferred == true then
            if type(text) ~= "string" or text == "" then
                ok, msg = false, "Dialogue text must be a non-empty string"
            else
                local q = self:ensure_deferred_shuffle_visuals()
                q.dialogues[#q.dialogues + 1] = {
                    seat = seat,
                    text = text,
                    emotion = emotion,
                    voice_asset = voice_asset,
                    voice_id = voice_id,
                }
                ok, msg = true, "Queued Goddess shuffle dialogue until cups settle."
            end
        else
            ok, msg = self.ui:show_dialogue(seat, text, emotion, voice_asset, voice_id)
        end
        if ok then
            if seat == "goddess" and not repeated and not self.shuffle_visuals_deferred then
                -- v2.0: her line may fulfill an exact-line / tone constraint (台词催眠, bought dialogue)
                self:on_goddess_said(text)
            end
            if seat == "goddess" and params.close_shuffle_window == true and not self:is_gameplay_presentation_active() then
                self:close_goddess_optional_window(true)
            end
            ack_ok(msg)
        else
            ack_err("INVALID_ACTION", msg)
        end
        return
    end

    -- 2. fallback_turn is always processed (idempotent timeout/release recovery)
    if action == "fallback_turn" then
        local ok, err_code, msg = self:execute_fallback_turn(seat, decision_id, params.reason)
        if ok then
            ack_ok(msg)
        else
            ack_err(err_code or "EXECUTION_FAILED", msg)
        end
        return
    end

    if self:is_gameplay_presentation_active() then
        ack_err("STALE_DECISION", "Waiting for the current animation to finish.")
        return
    end

    -- pass_window closes the post-shuffle Goddess perception window and releases player_turn immediately.
    if action == "pass_window" then
        if seat ~= "goddess" then
            ack_err("INVALID_ACTION", "Only 'goddess' seat can call pass_window.")
            return
        end
        self:close_goddess_optional_window(true)
        ack_ok("Passed post-shuffle perception window; entering player turn.")
        return
    end

    -- 3. Pause check (docs/protocol.md Section 6 step 2)
    if self.ipc:is_seat_paused(seat) then
        ack_err("TAKEOVER_PAUSED", string.format("Seat '%s' takeover is paused by in-game hotkey.", seat))
        return
    end

    -- 3b. Hell Mode Goddess peek (supports concurrent shuffle window while active_seat == "player"!)
    if action == "peek" then
        if seat ~= "goddess" then
            ack_err("INVALID_ACTION", "Only 'goddess' seat can call peek.")
            return
        end
        local ok_ms, ms_code, ms_msg = self:check_match_state_ready(action)
        if not ok_ms then
            ack_err(ms_code, ms_msg)
            return
        end
        local ok, err_code, msg = self:execute_peek(params, decision_id, cmd.dialogue)
        if ok then
            ack_ok(msg)
        else
            ack_err(err_code or "EXECUTION_FAILED", msg)
        end
        return
    end

    if seat == "player" and self.pending_player_glass then
        ack_err("STALE_DECISION", "A glass selection is already in progress.")
        return
    end

    -- 3c. Protocol v1.2 directive-system commands (docs/directive_system_design.md §7.2, contract §1)
    local directive = DIRECTIVE_COMMANDS[action]
    if directive then
        if seat ~= directive.seat then
            ack_err("INVALID_ACTION", string.format("Only '%s' seat can call %s.", directive.seat, action))
            return
        end
        local ok_d, code_d, msg_d, data_d = self:execute_directive_command(seat, action, params, decision_id)
        if ok_d then
            self:play_action_dialogue(seat, cmd, voice_asset, voice_id)
            self.ipc:push_ack(cmd_id, seat, seq, "ok", nil, msg_d or "OK", data_d)
        else
            ack_err(code_d or "EXECUTION_FAILED", msg_d)
        end
        return
    end

    -- 4. Decision-bound freshness check (docs/protocol.md Section 6 step 1)
    if decision_id ~= nil then
        if self.decision_id == nil or decision_id ~= self.decision_id or self.active_seat ~= seat then
            ack_err(
                "STALE_DECISION",
                string.format(
                    "Decision '%s' is stale (current decision='%s', active_seat='%s').",
                    tostring(decision_id),
                    tostring(self.decision_id),
                    tostring(self.active_seat)
                )
            )
            return
        end
    end

    -- 5. Match-state sufficiency guard for all side-effecting gameplay commands (Batch A)
    local ok_ms, ms_code, ms_msg = self:check_match_state_ready(action)
    if not ok_ms then
        ack_err(ms_code, ms_msg)
        return
    end

    local defer_propose_dialogue = (action == "propose_rule" and seat == "goddess"
        and self.prethink_rule ~= nil and self.goddess_hold == nil)
    if not defer_propose_dialogue then
        self:play_action_dialogue(seat, cmd, voice_asset, voice_id)
    end

    -- 6. Dispatch gameplay action by seat & action name
    local ok, err_code, msg
    if action == "select_glass" then
        local op = self:trace_glass("command_" .. seat, "begin", nil, nil, cmd_id)
        ok, err_code, msg = self:execute_select_glass(seat, params.glass_index, cmd_id)
        self:trace_glass("command_" .. seat, "end", op, ok and "ok" or err_code, cmd_id)
    elseif action == "respond_drink_deal" and seat == "player" then
        ok, err_code, msg = self:execute_respond_drink_deal(params.decision)
    elseif action == "play_trick_card" and seat == "player" then
        ok, err_code, msg = self:execute_play_trick_card(params.card_index, params.target_glass)
    elseif action == "respond_rule_proposal" and seat == "player" then
        ok, err_code, msg = self:execute_respond_rule_proposal(params.decision)
    elseif action == "choose_skill_item" and seat == "player" then
        ok, err_code, msg = self:execute_choose_skill_item(params.item_index)
    elseif action == "discard_cards" and seat == "player" then
        ok, err_code, msg = self:execute_discard_cards(params.card_indices)
    elseif action == "propose_rule" and seat == "goddess" then
        local deferred_dlg = defer_propose_dialogue
            and { cmd = cmd, voice_asset = voice_asset, voice_id = voice_id } or nil
        ok, err_code, msg = self:execute_propose_rule(params.rule_index, params.rule_id, deferred_dlg)
    else
        ok, err_code, msg = false, "INVALID_ACTION", string.format("Unsupported action '%s' for seat '%s'", tostring(action), tostring(seat))
    end

    if ok then
        ack_ok(msg)
    else
        ack_err(err_code or "EXECUTION_FAILED", msg)
    end
end

-- ============================================================================
-- Directive System v2.0 (docs/directive_system_design.md §2–§6.2; contract §1–§7)
-- directives.lua is the authority for state, lifecycle and every enforcement decision. The helpers below
-- only read the live table, hand that ctx to directives.lua, and perform the UE side effects its results
-- ask for (AddCoin, AddCurrentSkillItemAllowOverLimit, alcohol writes, FamRuleGauge, RerollCount, ...).
-- A paid dare deal that ends without her push is refunded in exactly one place: flush_directive_events().
-- ============================================================================

function action_executor:close_pre_shuffle_trade()
    self.drink_choice_ready = false
    local d = self.directives
    if d.pending and d.pending.kind == "no_peek" then
        d:cancel_pending_deal("shuffle_started")
        self:flush_directive_events()
    end
end

function action_executor:directive_phase()
    -- Human play keeps the native tray controls. Only the AI seat uses a new decision.
    if self.drink_choice_ready and self.phase == "round_settlement" then
        local tray = safe_prop(self.active_abilities.play_drink_to_board, "WB Choise", nil)
        local ok, visible = safe_call(tray, "IsVisible")
        if ok and visible then return "player_choose_drinks" end
    end
    local ow = self.goddess_optional_window
    if ow and ow.open == true then
        return "goddess_shuffle_window"
    end
    return self.phase
end

function action_executor:is_hypnosis_hand_phase(phase)
    if phase ~= "player_turn" or self:is_gameplay_presentation_active()
        or self:is_trick_target_ability_active() or self.pending_player_glass ~= nil then
        return false
    end
    local abilities = self.active_abilities
    local trick = abilities.select_trick_card
    if not is_valid(trick) or safe_prop(trick, "bIsActive", true) == false then
        return false
    end
    for _, glass in pairs({ abilities.select_glass_player, abilities.select_glass_bartender }) do
        if is_valid(glass) and safe_prop(glass, "bIsActive", true) ~= false then
            return false
        end
    end
    local cards = safe_prop(trick, "WB Cards", nil)
    local read_visible, visible = safe_call(cards, "IsVisible")
    if read_visible and not visible then
        return false
    end
    return #self.directives.mod_hand == 0 or self:read_discard_context(nil).required == 0
end

--- Board glasses in snapshot order: { { index, position, consumed, known_by_player, abv_default, glass } }.
function action_executor:read_board_glasses(main_game)
    local listed, handles = self.reader:read_glasses(main_game or safe_find_first("BCS_MainGameSubsystem"), true, nil)
    local out = {}
    for _, g in ipairs(listed) do
        out[#out + 1] = {
            index = g.index,
            position = g.position,
            consumed = g.consumed == true,
            known_by_player = g.known_by_player == true,
            abv_default = g.abv_default,
            glass = handles[g.index],
        }
    end
    return out
end

function action_executor:available_glass_positions()
    local out = {}
    for _, g in ipairs(self:read_board_glasses()) do
        if not g.consumed then
            out[#out + 1] = g.position
        end
    end
    return out
end

function action_executor:glass_position(glass)
    if not is_valid(glass) then
        return nil
    end
    for _, g in ipairs(self:read_board_glasses()) do
        if same_uobj(g.glass, glass) then
            return g.position
        end
    end
    return nil
end

function action_executor:drinker_status(main_game, which)
    local drinker = is_valid(main_game) and safe_prop(main_game, which, nil) or nil
    return is_valid(drinker) and safe_prop(drinker, "DrinkerStatus", nil) or nil
end

--- -> alcohol, max_alcohol, stage("A"|"B"|"C")
function action_executor:status_alcohol(status)
    if not is_valid(status) then
        return nil, nil, nil
    end
    local alcohol = tonumber(safe_prop(status, "AlcoholCurrent", 0)) or 0
    local max_alcohol = tonumber(safe_prop(status, "AlcoholMax", 100)) or 100
    return alcohol, max_alcohol, state_reader.alcohol_stage_from_drinker(status, alcohol, max_alcohol)
end

function action_executor:read_goddess_stage()
    local _, _, stage = self:status_alcohol(self:drinker_status(safe_find_first("BCS_MainGameSubsystem"), "Bartender"))
    return stage
end

function action_executor:read_coins()
    local prog = safe_find_first("BCS_PlayerProgressSubsystem")
    if not is_valid(prog) then
        return nil
    end
    local ok_c, coins = safe_call(prog, "GetCoin")
    if not (ok_c and type(coins) == "number") then
        coins = safe_prop(prog, "CurrentCoins", 0)
    end
    return math.floor(tonumber(coins) or 0)
end

function action_executor:is_hard_mode()
    local pb_cfg = (self.ipc and self.ipc:is_pure_battle_mode()) and self.ipc:get_pure_battle_config() or nil
    return state_reader.read_difficulty(safe_find_first("BCS_PlayerProgressSubsystem"), pb_cfg) == "hard"
end

function action_executor:directive_mode_context()
    return {
        goddess_is_mcp = self.ipc and self.ipc:is_seat_mcp_active("goddess") or false,
        hell_mode = self.ipc and self.ipc:is_goddess_can_peek() or false,
    }
end

function action_executor:refresh_directive_mode()
    local ctx = self:directive_mode_context()
    local d = self.directives
    if ctx.goddess_is_mcp == d.goddess_is_mcp and ctx.hell_mode == d.goddess_can_peek then
        return
    end

    local awaiting_goddess = self:is_goddess_first_awaiting()
    local was_forced = d.dare.status == "forced" or self.goddess_first_glass ~= nil
        or (d.active_effect and d.active_effect.effect == "force_glass")
    d:on_goddess_mode_changed(ctx.goddess_is_mcp, ctx.hell_mode)

    if not ctx.goddess_is_mcp then
        self.no_drink_this_table = false
        self.prohibition_proposal_triggered_this_table = false
        self.rage_reroll_pending = false
        self.rule_reroll = nil
        self.goddess_first_glass = nil
        if was_forced then
            self.buffered_goddess_glass = nil
            self.committed_goddess_glass = nil
        end
        if awaiting_goddess then
            self:set_phase("player_select_glass", { force_new_decision = true })
        end
    elseif was_forced and d.dare.status == "cancelled" and not d.active_effect then
        self.buffered_goddess_glass = nil
        self.committed_goddess_glass = nil
    end
end

--- Live table / Player / Goddess facts in the ctx shape the directives.lua header documents.
--- Returns ctx and the board it was built from.
function action_executor:build_directive_ctx()
    local main_game = safe_find_first("BCS_MainGameSubsystem")
    local board = self:read_board_glasses(main_game)
    local mode_ctx = self:directive_mode_context()
    local phase = self:directive_phase()
    local ctx = {
        phase = phase,
        peek_blocked = phase == "player_choose_drinks" and self:is_peek_blocked_by_rule_turn(main_game),
        hypnosis_hand_phase = self:is_hypnosis_hand_phase(phase),
        pure_battle = self.ipc and self.ipc:is_pure_battle_mode() or false,
        hell_mode = mode_ctx.hell_mode,
        goddess_is_mcp = mode_ctx.goddess_is_mcp,
        peeked_this_window = (self.goddess_peeked_this_turn.shuffle == true)
            and self.goddess_optional_window ~= nil and self.goddess_optional_window.open == true,
        glasses = {},
        available_positions = {},
        player_glass_locked = self.player_glass_locked,
        player_coins = self:read_coins(),
    }
    for _, g in ipairs(board) do
        ctx.glasses[#ctx.glasses + 1] = { position = g.position, id = g.index }
        if not g.consumed then
            ctx.available_positions[#ctx.available_positions + 1] = g.position
        end
    end
    if is_valid(main_game) then
        ctx.player_alcohol, ctx.player_max_alcohol = self:status_alcohol(self:drinker_status(main_game, "Player"))
        ctx.goddess_alcohol, ctx.goddess_max_alcohol, ctx.goddess_stage
            = self:status_alcohol(self:drinker_status(main_game, "Bartender"))
        -- 脑雾 (+20 trick alcohol) and 诡计税 (trick coin cost) are active Femme rules
        for _, rule in ipairs(self.reader:read_active_fam_rules(main_game)) do
            if rule.id == RULE_BRAIN_FOG_ID then
                ctx.brain_fog = true
            elseif rule.id == RULE_TRICK_TAX_ID then
                ctx.trick_tax_active = true
            end
        end
        local ok_tax, tax = safe_call(main_game, "GetTrickUseCoinCost")
        if ok_tax and type(tax) == "number" then
            ctx.trick_tax_cost = math.floor(tax)
            if ctx.trick_tax_cost > 0 then
                ctx.trick_tax_active = true
            end
        end
    end
    return ctx, board
end

--- Contract §3 `directives` snapshot block plus the merge rules state_reader folds into legal_actions.
function action_executor:directives_runtime(presenting)
    local ctx, board = self:build_directive_ctx()
    if presenting then
        ctx.phase = "round_settlement"
        ctx.hypnosis_hand_phase = false
        return self.directives:snapshot_for_state(ctx), nil
    end
    local block = self.directives:snapshot_for_state(ctx)
    return block, self:directive_legal(ctx, board, block)
end

function action_executor:directive_legal(ctx, board, block)
    local d = self.directives
    local legal = { player_glass_blocked = {}, player_card_blocked = {} }
    if not block.enabled then
        return legal
    end
    local ae = d.active_effect
    local hyp = block.hypnosis
    local in_player_turn = (ctx.phase == "player_turn")

    -- Glasses the Player may not drink from: the force_glass target / her goddess_first pick. A trick
    -- target sub-ability is a different decision (查验 / 祝福 may still point at the force_glass target).
    if not self:is_trick_target_ability_active() then
        local allowed = {}
        for _, pos in ipairs(d:allowed_player_glasses(ctx.available_positions)) do
            allowed[pos] = true
        end
        for _, g in ipairs(board) do
            if not g.consumed and not allowed[g.position] then
                legal.player_glass_blocked[g.index] = true
            end
        end
    end

    if ae and ae.effect ~= "dialogue_only" then
        legal.player_select_blocked = self:is_goddess_first_awaiting() or ae.effect == "kiss_sync"
        legal.player_cards_all_blocked = true
    end
    for _, id in ipairs(d:conflicting_native_cards()) do
        legal.player_card_blocked[id] = true
    end

    local pending_deal = d:pending_deal()
    if self.active_seat == "player" then
        local card = hyp.mod_hand[1]
        if d.pending_effect_choice then
            -- a successful roll: the only thing the Player can do is pick one of the offered effects
            legal.player_only_choose = true
            legal.choose_effect = {
                valid_effects = hyp.available_effects,
                valid_target_positions = json.array(ctx.available_positions),
            }
        elseif in_player_turn and hyp.enabled and card and card.playable then
            legal.play_hypnosis = { success_chance = card.success_chance }
        end
        local deal_cfg = d.cfg.deal
        local pre_shuffle = d:can_buy_no_peek(ctx)
        if (in_player_turn or pre_shuffle) and block.deal_enabled and not pending_deal
            and block.deals_this_deal < deal_cfg.max_offers_per_deal
            and block.deals_accepted_this_match < deal_cfg.max_accepted_per_match
            and ctx.player_coins ~= nil and ctx.player_coins >= deal_cfg.min_price then
            local kinds = json.array({ pre_shuffle and "no_peek" or "dialogue" })
            if in_player_turn and d:can_buy_dare(ctx) then
                kinds[#kinds + 1] = "dare"
            end
            legal.offer_deal = { valid_deal_kinds = kinds, min_price = deal_cfg.min_price, max_price = ctx.player_coins }
        end
    end
    if pending_deal and pending_deal.state == "awaiting_player" then
        legal.respond_deal_counter = { deal_id = pending_deal.deal_id, counter_price = pending_deal.counter_price }
    end

    local allowed_goddess, constrained = d:allowed_goddess_glasses(ctx.available_positions)
    if constrained then
        legal.goddess_glass_allowed = allowed_goddess
    end
    if block.dare.enabled and d:can_push_glass(ctx) then
        local indices = json.empty_array()
        for _, g in ipairs(board) do
            if not g.consumed then
                indices[#indices + 1] = g.index
            end
        end
        legal.push_glass = { valid_glass_indices = indices, via_deal = (d.dare.status == "awaiting_push") }
    end
    if pending_deal and pending_deal.state == "awaiting_goddess" then
        legal.respond_deal = {
            deal_id = pending_deal.deal_id, deal_kind = pending_deal.kind,
            price = pending_deal.price, text = pending_deal.text,
        }
    end
    return legal
end

--- Read-only view for ui_immersion (contract §7): the snapshot block plus what the table overlays need.
function action_executor:invalidate_directive_view()
    if self.ui and self.ui.invalidate_directive_view then
        self.ui:invalidate_directive_view()
    end
end

function action_executor:get_directives_view()
    local ctx, board = self:build_directive_ctx()
    local view = self.directives:snapshot_for_state(ctx)
    view.table_gen = self.table_gen
    view.native_discard_active = self.native_discard ~= nil
    -- Stage 1 visual polish: hide dare crimson glow on ui_immersion while shuffle animation is still moving cups
    view.phase = (self.shuffle_visuals_deferred == true) and "round_settlement" or ctx.phase
    view.hypnosis_tax = self.directives:_trick_tax(ctx)
    view.can_buy_dare = ctx.phase == "player_turn" and self.directives:can_buy_dare(ctx) == true
    view.can_buy_no_peek = self.directives:can_buy_no_peek(ctx)
    local omniscient = self.ipc and self.ipc.omniscient == true
    local glasses = json.empty_array()
    local positions = json.empty_array()
    for _, g in ipairs(board) do
        -- The printed 酒度 is only public knowledge on a glass the Player can see (fog of war)
        glasses[#glasses + 1] = {
            position = g.position,
            consumed = g.consumed,
            abv_default = (g.known_by_player or omniscient) and g.abv_default or nil,
        }
        if not g.consumed then
            positions[#positions + 1] = g.position
        end
    end
    view.glasses = glasses
    view.glass_positions = positions
    view.pukey_kiss_in_hand = false
    if ctx.phase == "player_turn" and view.hypnosis.pukey_kiss.active then
        local main_game = safe_find_first("BCS_MainGameSubsystem")
        local progress = safe_find_first("BCS_PlayerProgressSubsystem")
        for _, card in ipairs(self.reader:read_player_hand(main_game, progress)) do
            if card.id == directives_mod.PUKEY_KISS_ID then
                view.pukey_kiss_in_hand = true
                break
            end
        end
    end
    return view
end

--- Push every queued directives event to the IPC stream and the UI. Returns the number of events.
function action_executor:flush_directive_events()
    local events = self.directives:drain_events()
    for _, ev in ipairs(events) do
        local refund = tonumber(ev.data and ev.data.refund) or 0
        if ev.type == "dare_resolved" and refund > 0 then
            self:add_coins(refund)
        end
        if ev.type == "dare_resolved" and ev.data.spoiled then
            if self:advance_rule_gauge(1) then
                ev.summary = "「真扫兴。」梵诡进度 +1。"
            else
                ev.data.spoiled = false
            end
        end
        self.ipc:push_event(ev.type, ev.actor, ev.summary, ev.data, ev.visibility)
        if self.shuffle_visuals_deferred == true and ev.type == "dare_pushed" then
            local q = self:ensure_deferred_shuffle_visuals()
            q.directive_events[#q.directive_events + 1] = ev
        elseif self.ui and type(self.ui.on_directive_event) == "function" then
            local ok_ui, err_ui = pcall(self.ui.on_directive_event, self.ui, ev)
            if not ok_ui then
                self:log("ui:on_directive_event error: " .. tostring(err_ui))
            end
        end
    end
    if #events > 0 then
        self.ipc:mark_dirty()
    end
    return #events
end

function action_executor:add_coins(delta)
    delta = math.floor(tonumber(delta) or 0)
    if delta == 0 then
        return false
    end
    local prog = safe_find_first("BCS_PlayerProgressSubsystem")
    -- AddCoin is the un-multiplied primitive: directive prices / refunds / rewards never take coin multipliers
    local ok = safe_call(prog, "AddCoin", delta)
    if not ok then
        self:log(string.format("[Directive] AddCoin(%d) failed", delta))
    end
    return ok
end

function action_executor:grant_skill_card(card_id, count)
    local prog = safe_find_first("BCS_PlayerProgressSubsystem")
    local path = string.format(SKILL_ITEM_ASSET_FMT, card_id, card_id)
    local asset = self:load_or_find_class(path, true)
    if not is_valid(prog) or not is_valid(asset) then
        self:log(string.format("[Directive] cannot grant %s (progress=%s asset=%s)", tostring(card_id),
            tostring(is_valid(prog)), tostring(is_valid(asset))))
        return false
    end
    for _ = 1, math.max(1, math.floor(tonumber(count) or 1)) do
        if not safe_call(prog, "AddCurrentSkillItemAllowOverLimit", asset) then
            self:log(string.format("[Directive] AddCurrentSkillItemAllowOverLimit(%s) failed", tostring(card_id)))
            return false
        end
    end
    return true
end

--- Write a drinker's alcohol through the native setter so AlcoholState / percent / OnUpdatedAlcohol stay
--- in sync; falls back to the adder, then to the raw field.
function action_executor:set_status_alcohol(status, target, show_change)
    if not is_valid(status) then
        return false
    end
    target = math.floor(tonumber(target) or 0)
    local current = tonumber(safe_prop(status, "AlcoholCurrent", 0)) or 0
    if current == target then
        return true
    end
    local ok = safe_call(status, "SetCurrentAlcohol", target, show_change == true)
    if not ok then
        ok = safe_call(status, "AddCurrentAlcohol", target - current)
    end
    if not ok then
        ok = pcall(function()
            status.AlcoholCurrent = target
        end)
    end
    if not ok then
        self:log(string.format("[Directive] alcohol write to %d failed", target))
    end
    return ok
end

function action_executor:advance_rule_gauge(amount)
    local main_game = safe_find_first("BCS_MainGameSubsystem")
    if not is_valid(main_game) then
        return false
    end
    local ok_max, gauge_max = safe_call(main_game, "GetFamRuleGaugeMax")
    if not (ok_max and type(gauge_max) == "number") then
        gauge_max = 3
    end
    gauge_max = math.floor(gauge_max)
    local current = math.floor(tonumber(safe_prop(main_game, "FamRuleGauge", 0)) or 0)
    if current >= gauge_max then return false end
    local target = math.min(gauge_max, current + (amount or gauge_max))
    local ok = safe_call(main_game, "AddFamRuleGauge", target - current)
    if not ok then
        main_game.FamRuleGauge = target
    end
    self:log(string.format("[Directive] FamRuleGauge %d -> %d", current, target))
    return true
end

--- 狂暴: this table's first drink reroll starts at the base price (design §6.2: RerollCount = 1).
function action_executor:apply_rage_reroll(play_drink_to_board)
    if not self.rage_reroll_pending then
        return
    end
    self.rage_reroll_pending = false
    pcall(function()
        play_drink_to_board.RerollCount = 1
    end)
    safe_call(play_drink_to_board, "Update Reroll Cost")
    self:log(string.format("[Directive] 狂暴: removed this table's free drink reroll (RerollCount=%s, RerollCost=%s)",
        tostring(safe_prop(play_drink_to_board, "RerollCount", nil)), tostring(safe_prop(play_drink_to_board, "RerollCost", nil))))
end

-- ---------------------------------------------------------------- lifecycle

function action_executor:on_new_deal()
    self.table_gen = (self.table_gen or 1) + 1
    player_glass.reset(self)
    self:invalidate_directive_view()
    self.prohibition_proposal_triggered_this_table = false
    self.buffered_goddess_glass = nil
    self.committed_goddess_glass = nil
    self.buffered_goddess_rule = nil
    self.propose_rule_commit_in_flight = false
    self:clear_all_prethink_state()
    self.drink_choice_ready = false
    self:refresh_directive_mode()
    self.deal_index = self.deal_index + 1
    self.pukey_roll = nil
    self.player_glass_locked = false
    self.goddess_first_glass = nil
    self.no_drink_this_table = false
    self.cheer_player_drank = {}
    self.pending_cheer = nil
    self.check_reveal = nil
    self.drink_ctx = nil
    local res = self.directives:on_deal_start(self.deal_index, self:read_goddess_stage())
    self.rage_reroll_pending = res.remove_free_drink_reroll == true
    self:flush_directive_events()
    self:record_timeline("table_started", { callback_result = "deal_index=" .. tostring(self.deal_index) })
end

function action_executor:on_match_ended(reason)
    self:cleanup_native_discard("match_ended:" .. tostring(reason))
    self.match_gen = (self.match_gen or 1) + 1
    self.table_gen = (self.table_gen or 1) + 1
    player_glass.reset(self)
    self:invalidate_directive_view()
    self.rematch_schedule_gen = (self.rematch_schedule_gen or 0) + 1
    self.pure_battle_rematch_pending = false
    self.prohibition_proposal_triggered_this_table = false
    self.buffered_goddess_rule = nil
    self.propose_rule_commit_in_flight = false
    self:clear_all_prethink_state()
    local pb_cfg = (self.ipc and self.ipc:is_pure_battle_mode()) and self.ipc:get_pure_battle_config() or nil
    self.directives:on_match_end(reason, { clear_mod_hand = pb_cfg ~= nil and pb_cfg.reset_hand_on_rematch == true })
    self.deal_index = 0
    self.kiss_settlement = nil
    self.cheers_count = 0
    self.pending_cheer = nil
    self.drink_ctx = nil
    self.check_reveal = nil
    self.no_drink_this_table = false
    self.player_glass_locked = false
    self.goddess_first_glass = nil
    self.rule_reroll = nil
    self.rage_reroll_pending = false
    self.line_enforce_at = nil
    self.auto_goddess_line = nil
    self.trick_movie = nil
    self.skill_screen = nil
    self.pukey_roll = nil
    self.trick_bump_token = self.trick_bump_token + 1
    self:flush_directive_events()
    self:record_timeline("match_ended", { callback_result = tostring(reason) })
end

function action_executor:on_left_match()
    self:on_match_ended("left_match")
    self.observed_goddess_stage = nil
    if self.ui and type(self.ui.reset_for_scene_change) == "function" then
        pcall(self.ui.reset_for_scene_change, self.ui, "left_match")
    end
end

function action_executor:settle_pending_cheer_if_inactive(reason)
    if self.kiss_settlement then
        return false
    end
    local pc = self.pending_cheer
    if not pc or pc.settled or pc.match_gen ~= self.match_gen or pc.table_gen ~= self.table_gen then
        return false
    end
    if is_valid(pc.ability) and safe_prop(pc.ability, "bIsActive", false) == true then
        return false
    end
    self:log(string.format("Settling pending cheer #%s via %s (Cheer already inactive).", tostring(pc.token), tostring(reason)))
    return self:settle_cheer(pc)
end

function action_executor:on_cheer_started(ability)
    self.cheers_count = self.cheers_count + 1
    self.cheer_seq = (self.cheer_seq or 0) + 1
    local count = self.cheers_count
    local cheer_rec = {
        token = self.cheer_seq,
        match_gen = self.match_gen,
        table_gen = self.table_gen,
        count = count,
        ability = ability,
        settled = false,
        player_drank = false,
        goddess_drank = false,
    }
    self.pending_cheer = cheer_rec
    self:detect_triple_rule_active(safe_find_first("BCS_MainGameSubsystem"))
    if type(LoopInGameThreadWithDelay) == "function" then
        -- Safety net ONLY when Cheer:K2_OnEndAbility never fires; never settles prematurely while
        -- Cheer is still actively running (live normal-speed ApplyDrink runs ~7.7s, end ~10.8s).
        local retries = 0
        local function check_fallback()
            if self.pending_cheer ~= cheer_rec or cheer_rec.settled
                or cheer_rec.match_gen ~= self.match_gen or cheer_rec.table_gen ~= self.table_gen then
                return
            end
            if is_valid(cheer_rec.ability) and safe_prop(cheer_rec.ability, "bIsActive", false) == true then
                retries = retries + 1
                if retries <= 15 then
                    self:defer_gt(2000, check_fallback)
                end
                return
            end
            self:settle_cheer(cheer_rec)
        end
        self:defer_gt(CHEER_SETTLE_FALLBACK_MS, check_fallback)
    end
end

function action_executor:note_cheer_player_drink(glass)
    self:note_cheer_player_drink_data(safe_prop(glass, "DrinkData", nil))
end

function action_executor:note_cheer_player_drink_data(drink_data)
    if not is_valid(drink_data) then
        return
    end
    local drink_id = state_reader.safe_asset_id(drink_data, "DA_Drink", safe_prop(drink_data, "DrinkID", 0))
    self.cheer_player_drank[drink_id] = true
end

function action_executor:player_busted_this_cheer(cheer)
    local p_status = self:drinker_status(safe_find_first("BCS_MainGameSubsystem"), "Player")
    if safe_prop(p_status, "bBusted", false) == true then
        return true
    end
    if cheer.ability and safe_prop(cheer.ability, "IsBustedPlayer", false) == true then
        return true
    end
    local alcohol, max_alcohol = self:status_alcohol(p_status)
    return alcohol ~= nil and max_alcohol ~= nil and max_alcohol > 0 and alcohol >= max_alcohol
end

--- One cheer has fully resolved: card drops / recurring pity / ④ survival reward (directives decides).
--- Validates ownership by current cheer object identity & generation token so an old match's cheer #1
--- callback can NEVER settle a new match's cheer #1.
function action_executor:settle_cheer(target)
    local cheer = self.pending_cheer
    if not cheer or cheer.settled then
        return false
    end
    local count
    if type(target) == "table" then
        if cheer ~= target
            or cheer.token ~= target.token
            or cheer.match_gen ~= self.match_gen
            or cheer.table_gen ~= self.table_gen then
            self:record_timeline("stale_callback_ignored", {
                native_ability = "Cheer",
                callback_result = string.format("stale_cheer_token=%s(cur=%s)", tostring(target.token), tostring(cheer.token)),
            })
            return false
        end
        if target.ability ~= nil and cheer.ability ~= nil and not same_uobj(target.ability, cheer.ability) then
            return false
        end
        count = cheer.count
    else
        if cheer.count ~= target
            or cheer.match_gen ~= self.match_gen
            or cheer.table_gen ~= self.table_gen then
            return false
        end
        count = target
    end
    cheer.settled = true
    self:refresh_directive_mode()
    local drank
    for drink_id in pairs(self.cheer_player_drank) do
        if self.directives.cfg.hypnosis.acquire_on_drink[drink_id] then
            drank = drink_id
            break
        end
    end
    local res = self.directives:on_cheers_settled(count, self:read_goddess_stage(),
        drank, self:player_busted_this_cheer(cheer))
    if (tonumber(res.reward_coins) or 0) > 0 then
        self:add_coins(res.reward_coins)
    end
    self:flush_directive_events()
    self:try_start_prethink_propose_rule("cheer_settled")
    self:record_timeline("cheer_settled", {
        native_ability = "Cheer",
        callback_result = string.format("token=%s,reward=%d", tostring(cheer.token), tonumber(res.reward_coins) or 0),
    })
    return true
end

--- Throttled housekeeping on the game thread: deal / paid-dare timeouts, Goddess stage moves, and the
--- exact-line fallback for a Goddess who stays silent.
function action_executor:tick_directives(now)
    if not self.was_in_match then
        return
    end
    if (now - self.last_directive_tick_clock) < 0.25 then
        return
    end
    self.last_directive_tick_clock = now
    local d = self.directives
    self:refresh_directive_mode()
    d:on_goddess_stage_changed(self:read_goddess_stage())
    d:tick()
    if not self:is_gameplay_presentation_active() then
        self:enforce_pending_line(now)
    end
    self:flush_directive_events()

    -- Event-driven wait-anomaly detection: record once if a non-idle wait stalls > 15s on the same state.
    local wt = self:current_wait_target()
    if wt ~= nil then
        local wkey = string.format("%d:%d:%s:%s", self.match_gen or 0, self.table_gen or 0, tostring(self.phase), tostring(wt))
        if self.wait_watch_key ~= wkey then
            self.wait_watch_key = wkey
            self.wait_watch_since = now
        elseif (now - (self.wait_watch_since or now)) >= 15.0 and self.last_wait_anomaly_key ~= wkey then
            self.last_wait_anomaly_key = wkey
            self.last_wait_anomaly_clock = now
            self:record_timeline("wait_anomaly", {
                wait_target = wt,
                callback_result = string.format("stalled_%.1fs", now - (self.wait_watch_since or now)),
            })
        end
    else
        self.wait_watch_key = nil
        self.wait_watch_since = nil
    end
end

--- 原话模式 / bought dialogue: when the AI has not said the line in time, the dialogue box says it.
function action_executor:enforce_pending_line(now)
    local line, constraint_id = self.directives:pending_forced_line()
    if not line then
        self.line_enforce_at = nil
        return
    end
    if self.line_enforce_at == nil then
        self.line_enforce_at = now + FORCED_LINE_GRACE_S
    elseif now >= self.line_enforce_at then
        self.line_enforce_at = nil
        self.directives:mark_line_enforced(constraint_id)
        if self.ui and type(self.ui.show_dialogue) == "function" then
            local ok, shown = pcall(self.ui.show_dialogue, self.ui, "goddess", line)
            if ok and shown then
                self.auto_goddess_line = { text = line, expires = os.clock() + FORCED_LINE_REPEAT_S }
            end
        end
        self.ipc:mark_dirty()
    end
end

function action_executor:is_repeated_auto_goddess_line(text)
    local line = self.auto_goddess_line
    if line == nil then
        return false
    end
    if os.clock() >= line.expires then
        self.auto_goddess_line = nil
        return false
    end
    if text ~= line.text or self.directives:pending_forced_line() == text then
        return false
    end
    self.auto_goddess_line = nil
    return true
end

function action_executor:on_goddess_said(text)
    if type(text) ~= "string" or text == "" then
        return
    end
    self.directives:on_goddess_dialogue(text)
    self.ipc:mark_dirty()
end

-- ---------------------------------------------------------------- player card / glass lock

--- Any card a Player actually ran (human click or MCP play_trick_card), via NotifyTrickUsed.
function action_executor:on_player_card_played(asset)
    if not is_valid(asset) then
        return
    end
    self.last_notified_trick_asset = asset
    local card_id = self:resolve_skill_card_info(asset, 0)
    if card_id == "DA_SkillItemV2_0002" then
        self.player_played_twohand_this_table = true
    elseif card_id == "DA_SkillItemV2_0005" then
        self.player_played_bell_this_table = true
    end
    self.directives:on_player_card_played(card_id)
    self:flush_directive_events()
end

--- Leave SelectTrickCard the native way (the 对决 button, else "On Battle Start") so SelectGlassPlayer
--- takes over and the hand cards are dismissed.
function action_executor:begin_player_glass_selection(active_trick)
    active_trick = active_trick or self.active_abilities.select_trick_card
    if not is_valid(active_trick) then
        return false
    end
    local wb_cards = safe_prop(active_trick, "WB Cards", nil)
    if is_valid(wb_cards) and safe_prop(wb_cards, "Is Draw Card", false) ~= true then
        local ok_wv, wvis = safe_call(wb_cards, "IsVisible")
        if (not ok_wv) or wvis == true then
            if safe_call(wb_cards, "BndEvt__WB_MainGame_BeforeStart_V2_WB_ChoiseHandItem_Right_K2Node_ComponentBoundEvent_1_OnPressedRight__DelegateSignature") then
                return true
            end
        end
    end
    return safe_call(active_trick, self:bp_sym("skip_trick_to_glass_fn", "On Battle Start"))
end

function action_executor:is_goddess_first_awaiting()
    local ae = self.directives.active_effect
    return ae ~= nil and ae.effect == "goddess_first" and ae.stage == "awaiting_goddess"
end

function action_executor:publish_goddess_first_wait()
    local decision_id = self:set_phase("goddess_turn", { force_new_decision = true })
    self.ipc:push_event("goddess_turn_awaiting_mcp", "goddess",
        "Femme Soule picks her glass first (这回合你先选).", { kind = "goddess_first", decision_id = decision_id }, "goddess")
end

--- The Goddess' goddess_first pick: recorded by directives, then pre-buffered so the native
--- SelectGlassBartender run after the Player's own pick injects exactly this glass.
function action_executor:commit_goddess_first_pick(glass, glass_index)
    local ok, err = self.directives:on_goddess_first_pick(self:glass_position(glass), self:available_glass_positions())
    if not ok then
        return false, err.error_code, err.message
    end
    if self.directives.cfg.hypnosis.goddess_first.reveal_drink_on_lock then
        glass:OpenToPlayer(false, nil)
    end
    self.goddess_first_glass = glass
    self.buffered_goddess_glass = glass
    self.committed_goddess_glass = glass
    local phase = "player_select_glass"
    self:set_phase(phase, { force_new_decision = true })
    self.ipc:push_event("phase_changed", "goddess", "Femme Soule picked her glass first; Darling picks from the rest.",
        { phase = phase, glass_index = glass_index }, "public")
    self:flush_directive_events()
    return true, nil, "Goddess picked glass #" .. tostring(glass_index) .. " first"
end

--- A goddess_first pick that never arrives (timeout / lease drop) is made for her so the table cannot stall.
function action_executor:resolve_goddess_first_fallback(reason)
    local pickable = {}
    for _, g in ipairs(self:read_board_glasses()) do
        if not g.consumed and is_valid(g.glass) then
            pickable[#pickable + 1] = g
        end
    end
    if #pickable == 0 then
        self:set_phase("player_select_glass", { force_new_decision = true })
        return true, nil, "Goddess-first skipped: no glass left on the table"
    end
    local pick = pickable[math.random(#pickable)]
    self:log(string.format("[Directive] goddess_first fallback (%s): Goddess takes glass #%d", tostring(reason), pick.index))
    return self:commit_goddess_first_pick(pick.glass, pick.index)
end

function action_executor:reserved_goddess_glass(position)
    if position == nil then
        return false
    end
    local ae = self.directives.active_effect
    if not ae then
        return false
    end
    if ae.effect == "force_glass" then
        return ae.position == position
    end
    if ae.effect == "goddess_first" then
        return ae.goddess_position == position
    end
    return false
end

--- Only a glass reserved for the Goddess is off limits; an unmapped board never blocks a Player pick.
function action_executor:player_may_take_glass(position)
    return not self:reserved_goddess_glass(position)
end

function action_executor:buffer_goddess_glass_at(position)
    for _, g in ipairs(self:read_board_glasses()) do
        if g.position == position and not g.consumed and is_valid(g.glass) then
            self.buffered_goddess_glass = g.glass
            self.committed_goddess_glass = g.glass
            return true
        end
    end
    self:log("[Directive] cannot buffer the Goddess glass at '" .. tostring(position) .. "' (not on the board)")
    return false
end

--- ABCS_Glass:Select(Player) pre-hook: the single "Player locks a glass" point for human and MCP play.
function action_executor:on_player_glass_select(glass, selector_param, main_game)
    local position = self:glass_position(glass)
    if self:reserved_goddess_glass(position) then
        -- Hand the native selection to the Goddess instead, so the Player can never take her glass
        local bartender = is_valid(main_game) and safe_prop(main_game, "Bartender", nil) or nil
        if is_valid(bartender) and selector_param and selector_param.set then
            pcall(function()
                selector_param:set(bartender)
            end)
        end
        self.buffered_goddess_glass = glass
        self.committed_goddess_glass = glass
        self:log(string.format("[Directive] Player tried to take the Goddess-reserved glass '%s'; redirected to her.",
            tostring(position)))
        return
    end
    -- Human input won the race with a queued MCP pick. Close that decision
    -- before a second command can reuse it. The native post-hook handles prethink.
    if self.pending_player_glass then
        player_glass.finish_decision(self)
    end
    if self.player_glass_locked then
        return
    end
    self.player_glass_locked = true
    local d = self.directives
    local available = self:available_glass_positions()
    -- Dare: taking another glass without having played a card locks her into her own pushed glass
    local forced = d:resolve_dare_on_player_pick(position, available)
    if forced then
        self:buffer_goddess_glass_at(forced)
    end
    -- ② force_glass: her target is what the native SelectGlassBartender run after this lock injects
    local ae = d.active_effect
    if ae and ae.effect == "force_glass" then
        self:buffer_goddess_glass_at(ae.position)
    end
    d:cancel_pending_deal("player_locked_glass")
    self:flush_directive_events()
end

-- ---------------------------------------------------------------- Goddess drink (② cap / ④ skip / §5.1 floor)

function action_executor:read_drink_base_abv(drinks)
    -- Several glasses at once (错乱之钟) are settled as one: the strongest base decides the tier
    local base
    for _, drink_data in ipairs(safe_tarray(drinks)) do
        local drink_id = state_reader.safe_asset_id(drink_data, "DA_Drink", safe_prop(drink_data, "DrinkID", 0))
        if drink_id == "DA_Drink_0120" then
            return nil -- 阿斯塔龙舌兰 follows the Goddess' live alcohol
        end
        local v = tonumber(safe_prop(drink_data, "DefaultAlcohol", nil))
        if not v or v <= 0 then
            v = tonumber(state_reader.read_drink_base_alcohol(drink_data))
        end
        if v and v > 0 and (base == nil or v > base) then
            base = v
        end
    end
    return base
end

function action_executor:new_drink_alcohol_offset(status, value)
    local cls = self:load_or_find_class(ADD_ALCOHOL_EFFECT)
    if not is_valid(cls) or type(StaticConstructObject) ~= "function" then
        return nil
    end
    local ok, offset = pcall(StaticConstructObject, cls, status)
    if not ok or not is_valid(offset) then
        self:log("[Directive] Could not construct native alcohol modifier: " .. tostring(offset))
        return nil
    end
    offset.Value = value
    offset.bDoOnce = true -- the native Drink path removes it after use
    return offset
end

function action_executor:stage_pukey_kiss(status, drinks, glass_effects, mode_ctx)
    local d = self.directives
    if not d:pukey_kiss_active(mode_ctx) then
        return nil
    end
    local effects = safe_prop(status, "DrinkResultEffects", nil)
    local effect_list = safe_tarray(effects)
    local kiss_index, kiss
    for index, effect in ipairs(effect_list) do
        local owner = safe_prop(effect, "OwnerSkillItem", nil)
        if safe_prop(effect, "DeltaAlcohol", nil) ~= nil and is_valid(owner)
            and self:resolve_skill_card_info(owner, 0) == directives_mod.PUKEY_KISS_ID then
            kiss_index, kiss = index, effect
            break
        end
    end
    if not kiss or not safe_call(status, "PreviewAlcoholDelta", drinks, glass_effects) then
        return nil
    end
    local raw_gain = tonumber(safe_prop(kiss, "DeltaAlcohol", nil))
    if not raw_gain or raw_gain < 0 then
        return nil
    end
    local count = self.pending_cheer and self.pending_cheer.count or self.cheers_count + 1
    local result = d:roll_pukey_kiss(raw_gain, count, self.pukey_roll, mode_ctx)
    self.pukey_roll = nil
    if result.player_gain == 0 then
        return result
    end
    local before = self:new_drink_alcohol_offset(status, -result.player_gain)
    local after = self:new_drink_alcohol_offset(status, result.player_gain)
    if not before or not after then
        return nil
    end

    -- GiveDeltaAlcohol takes its input for the Goddess, returns zero, then applies the transfer
    -- natively. Put the player's share back into the ongoing computation after that effect.
    for i = #effect_list, kiss_index + 1, -1 do
        effects[i + 2] = effect_list[i]
    end
    effects[kiss_index + 2] = after
    effects[kiss_index + 1] = kiss
    effects[kiss_index] = before
    return result
end

function action_executor:stage_goddess_drink(status, drinks, glass_effects, mode_ctx)
    local policy = self:resolve_goddess_glass_policy("stage_goddess_drink")
    local skip = not policy.goddess_actually_drinks
    local hard = self:is_hard_mode()
    local d = self.directives
    local ae = d.active_effect
    local cap = d:mode(mode_ctx) == "hell" and ae and ae.effect == "force_glass"
    if not skip and not cap and (not hard or not d.cfg.balance.hard_goddess_min_gain.enabled) then
        return nil
    end
    local effects = safe_prop(status, "DrinkResultEffects", nil)
    local prohibition_guard = nil
    if skip then
        -- Snapshot full Goddess drinker state so a pass-through native Drink() call has ZERO side effects
        -- (alcohol, bust, TotalTP, TotalAlcoholConsumed, pre-existing bDoOnce DrinkResultEffects).
        local pre_effects = {}
        for _, eff in ipairs(safe_tarray(effects)) do
            pre_effects[#pre_effects + 1] = eff
        end
        prohibition_guard = {
            pre_alc = safe_prop(status, "AlcoholCurrent", nil),
            pre_state = safe_prop(status, "AlcoholState", nil),
            pre_busted = safe_prop(status, "bBusted", false) == true,
            pre_tp = safe_prop(status, "TotalTP", nil),
            pre_consumed = safe_prop(status, "TotalAlcoholConsumed", nil),
            pre_effects = pre_effects,
        }
    end
    if not effects then
        return prohibition_guard
    end
    local ok, gain = safe_call(status, "PreviewAlcoholDelta", drinks, glass_effects)
    if not ok or type(gain) ~= "number" or gain == 0 then
        return prohibition_guard
    end
    local _, g_max = self:status_alcohol(status)
    local offset = self:new_drink_alcohol_offset(status, 0)
    if not offset then
        return prohibition_guard
    end
    local final = gain
    if skip then
        final = 0
    elseif gain > 0 then
        local base_abv = hard and self:read_drink_base_abv(drinks) or nil
        final = d:apply_hard_goddess_floor(base_abv, gain, g_max, hard, true, mode_ctx)
        if cap then
            final = d:clamp_force_glass_gain(final, g_max, mode_ctx)
        end
    end
    if final ~= gain then
        offset.Value = final - gain
        effects[#effects + 1] = offset
    end
    return prohibition_guard
end

function action_executor:on_drinker_drink_pre(status, drinks_param, effects_param)
    self.drink_ctx = nil
    if self.kiss_settlement then return end
    if not is_valid(status) then
        return
    end
    local mode_ctx = self:directive_mode_context()
    local prohibition = self:is_prohibition_active()
    if not prohibition and not self.directives:balance_active(mode_ctx) then
        return
    end
    local main_game = safe_find_first("BCS_MainGameSubsystem")
    local is_player = same_uobj(status, self:drinker_status(main_game, "Player"))
    local is_goddess = same_uobj(status, self:drinker_status(main_game, "Bartender"))
    if not is_player and not is_goddess then
        return
    end
    local drinks, glass_effects = drinks_param:get(), effects_param:get()
    self.drink_ctx = { comp = status }
    if is_player then
        for _, drink in ipairs(safe_tarray(drinks)) do
            self:note_cheer_player_drink_data(drink)
        end
        if self.directives:balance_active(mode_ctx) then
            self.drink_ctx.kiss = self:stage_pukey_kiss(status, drinks, glass_effects, mode_ctx)
        end
    else
        self.drink_ctx.prohibition_guard = self:stage_goddess_drink(status, drinks, glass_effects, mode_ctx)
    end
end

function action_executor:on_drinker_drink_post(status)
    if self.kiss_settlement then
        self:apply_kiss_gain()
        return
    end
    -- Track per-drinker Drink() completion unconditionally (even if directives balance is inactive)
    -- so Stage-2 pre-thinking knows the exact moment Cheer alcohol math resolves!
    local pc = self.pending_cheer
    if type(pc) == "table" and not pc.settled and is_valid(status) then
        local mg_chk = safe_find_first("BCS_MainGameSubsystem")
        if is_valid(mg_chk) then
            if same_uobj(status, self:drinker_status(mg_chk, "Player")) then
                pc.player_drank = true
            elseif same_uobj(status, self:drinker_status(mg_chk, "Bartender")) then
                pc.goddess_drank = true
            end
        end
    end
    local info = self.drink_ctx
    self.drink_ctx = nil
    if info and same_uobj(status, info.comp) then
        if info.prohibition_guard and is_valid(status) then
            local pg = info.prohibition_guard
            if pg.pre_alc ~= nil and safe_prop(status, "AlcoholCurrent", nil) ~= pg.pre_alc then
                self:set_status_alcohol(status, pg.pre_alc, false)
            end
            if pg.pre_state ~= nil then pcall(function() status.AlcoholState = pg.pre_state end) end
            pcall(function() status.bBusted = pg.pre_busted end)
            if pg.pre_tp ~= nil then pcall(function() status.TotalTP = pg.pre_tp end) end
            if pg.pre_consumed ~= nil then pcall(function() status.TotalAlcoholConsumed = pg.pre_consumed end) end
            if type(pg.pre_effects) == "table" then
                local cur_effs = safe_prop(status, "DrinkResultEffects", nil)
                if cur_effs ~= nil then
                    pcall(function()
                        if type(cur_effs) == "table" and cur_effs.Empty == nil then
                            local restored = {}
                            for i, eff in ipairs(pg.pre_effects) do restored[i] = eff end
                            status.DrinkResultEffects = restored
                        else
                            cur_effs:Empty()
                            for i, eff in ipairs(pg.pre_effects) do cur_effs[i] = eff end
                        end
                    end)
                end
            end
            self:record_timeline("prohibition_drink_post_guarded", {
                native_ability = "DrinkerStatus:Drink",
                native_stage = "commit",
                callback_result = "zero_goddess_side_effects",
            })
        end
        if info.kiss then
            self.directives:record_pukey_kiss(info.kiss)
        end
        self:flush_directive_events()
    end
    -- Stage 2: once Cheer alcohol math has finished for all drinking sides, open goddess_propose_rule early
    -- if Femme's Deception is certain to trigger next and neither drinker busted!
    if type(pc) == "table" and self:is_cheer_math_resolved(pc) then
        local cap_mgen, cap_tgen = self.match_gen, self.table_gen
        local is_live = (type(LoopInGameThreadWithDelay) == "function" or type(LoopAsync) == "function")
        if is_live then
            self:defer_gt(50, function()
                if self.match_gen == cap_mgen and self.table_gen == cap_tgen then
                    self:try_start_prethink_propose_rule("cheer_drink_resolved")
                end
            end)
        else
            self:try_start_prethink_propose_rule("cheer_drink_resolved")
        end
    end
end

-- ---------------------------------------------------------------- 查验 extra reveal (§5.2)

--- Effective rank (1..4) of the 查验 card that launched the active sub-ability, or nil when unknown.
function action_executor:check_card_level()
    local asset = self.last_notified_trick_asset
    if not is_valid(asset) or self:resolve_skill_card_info(asset, 0) ~= "DA_SkillItemV2_0001" then
        return nil
    end
    return self.reader:read_skill_item_rank(asset,
        safe_find_first("BCS_PlayerProgressSubsystem"), safe_find_first("BCS_MainGameSubsystem"))
end

function action_executor:on_glass_opening_to_player(glass)
    local reveal = self.check_reveal
    if reveal and is_valid(glass) then
        reveal.was_open = safe_prop(glass, "bIsOpenedToPlayer", false) == true
        reveal.was_known = safe_prop(glass, "bIsKnownToPlayer", false) == true
    end
end

function action_executor:on_glass_opened_to_player(glass)
    local reveal = self.check_reveal
    if not reveal or reveal.was_open or reveal.extra_checked or not is_valid(glass) then
        return
    end
    if not reveal.target then
        reveal.target = glass
        return
    end
    if same_uobj(glass, reveal.target) then
        return
    end
    reveal.extra_checked = true
    local allowed = self.directives:roll_check_extra_reveal(reveal.level, nil, self:directive_mode_context())
    if allowed == false then
        safe_call(glass, "CloseFromPlayer")
        if not reveal.was_known then
            glass.bIsKnownToPlayer = false
        end
        self:log(string.format("[Directive] 查验 Lv.%s: extra reveal rolled false -> 2nd glass re-closed",
            tostring(reveal.level)))
    end
    self:flush_directive_events()
end

-- ---------------------------------------------------------------- 改签 duplicate refund (§5.3)

function action_executor:rule_asset_id(rule_asset)
    if not is_valid(rule_asset) then
        return nil
    end
    return state_reader.safe_asset_id(rule_asset, "DA_FamSkillItem", safe_prop(rule_asset, "SkillItemID", 0))
end

--- Native PayFamRuleChangeCost is shared by the in-game button and MCP rule responses.
function action_executor:on_rule_reroll_payment(main_game)
    if not is_valid(main_game) or not is_valid(self.active_abilities.suggest_change_rules)
        or not self.directives:balance_active(self:directive_mode_context()) then
        return
    end
    local current_rule = safe_prop(main_game, "LastSuggestedFamSkill", nil)
    self.rule_reroll = {
        prev_rule_id = self:rule_asset_id(current_rule),
        coins_before = self:read_coins(),
    }
end

function action_executor:on_rule_reroll_paid()
    local reroll = self.rule_reroll
    if reroll then
        local coins = self:read_coins()
        reroll.paid = reroll.coins_before and coins and reroll.coins_before - coins or 0
    end
end

--- Called after the native Suggest Rule function has published the new main rule.
function action_executor:finish_rule_reroll()
    local reroll = self.rule_reroll
    if not reroll then
        return
    end
    self.rule_reroll = nil
    local new_rule_id = self:rule_asset_id(
        safe_prop(safe_find_first("BCS_MainGameSubsystem"), "LastSuggestedFamSkill", nil))
    local refund = self.directives:compute_rule_reroll_refund(
        reroll.prev_rule_id, new_rule_id, reroll.paid, self:directive_mode_context())
    if refund > 0 then
        self:add_coins(refund)
    end
    self:flush_directive_events()
end

-- ---------------------------------------------------------------- hypnosis effects

function action_executor:load_rule_asset(rule_id)
    return self:load_or_find_class(string.format(FAM_SKILL_ASSET_FMT, rule_id, rule_id), true)
end

-- The first task appears after a latent delay. Ending it on activation avoids
-- the OnFinished callback that normally starts the second (drinking) animation.
function action_executor:tick_kiss_result()
    local res = self.kiss_settlement
    local cheer = res.cheer
    if not is_valid(cheer) then return end
    if not res.result_started then
        for _, task in ipairs(safe_tarray(cheer.ActiveTasks)) do
            if is_valid(task) and task:GetClass():GetFName():ToString() == "BCS_AbilityTask_PlayFamAnimation" then
                res.result_started = true
                safe_call(task, "EndTask")
                local game = safe_find_first("BCS_MainGameSubsystem")
                safe_call(safe_prop(game, "Bartender", nil), "StopFlipbooks")
                local advanced, err = safe_call(cheer, "After Drink Animation")
                self:log("[Kiss] Native result camera=" .. tostring(advanced) .. " " .. tostring(err))
                break
            end
        end
    end
    if res.result_started and not res.applied and not res.cancelled_toast then
        local sub = safe_find_first("CBS_ScriptSubsystem")
        local ok, scripts = safe_call(sub, "GetRunningInstances")
        if not ok then return end
        for _, script in ipairs(safe_tarray(scripts)) do
            local _, asset = safe_call(script, "GetSourceAsset")
            if is_valid(asset) and asset:GetFName():ToString() == "CS_Battle_Cheers" then
                res.cancelled_toast = safe_call(script, "Abort")
                break
            end
        end
    end
end

-- Use the real score board. The native setter updates the number, level and target fill.
-- Its separate drink delegate supplies the liquid impulse without consuming a drink.
function action_executor:apply_kiss_gain()
    local res = self.kiss_settlement
    if res.applied then return end
    res.applied = true
    local game = safe_find_first("BCS_MainGameSubsystem")
    local board = safe_prop(game, "Board", nil)
    local function increase(side, name, before, after)
        local status = self:drinker_status(game, name)
        if self:set_status_alcohol(status, after, true) then
            local animated = safe_call(board, "OnLiquidAlcoholByDrink" .. side, after, after - before)
            self:log(string.format("[Kiss] %s %d -> %d, native liquid=%s", name, before, after, tostring(animated)))
        end
        return status
    end
    if res.goddess_changed then
        local status = increase("Left", "Bartender", res.goddess_before, res.goddess_alcohol)
        local _, _, stage = self:status_alcohol(status)
        self.observed_goddess_stage = stage
        self.directives:on_goddess_stage_changed(stage)
        self:flush_directive_events()
    elseif res.player_changed then
        increase("Right", "Player", res.player_before, res.player_alcohol)
    end
    self:try_start_prethink_propose_rule("kiss_settled")
end

function action_executor:finish_kiss_settlement()
    self:apply_kiss_gain()
    self.kiss_settlement = nil
end

-- SelectedGlassBoth owns the native turn-end event and activates Cheer with its event payload.
-- No glasses have been selected on a kiss. Route the hand's normal exit straight to settlement.
function action_executor:present_kiss(res, trick, settlement)
    self:set_phase("round_settlement")
    local function finish(completed)
        if completed == false and not self.ui.in_match_ui then return end
        if not same_uobj(trick, self.active_abilities.select_trick_card) then return end
        self.kiss_settlement = res
        trick.NextStateAbilityClass = settlement
        if not self:begin_player_glass_selection(trick) then
            self:finish_kiss_settlement()
            self:log("[Directive] Could not leave the hand after kiss.")
        end
    end
    if self.ui and self.ui.play_kiss_presentation then
        local started = self.ui:play_kiss_presentation(finish)
        if started then return end
    end
    finish()
end

--- Apply the four table actions, or a chat-only performance that leaves the hand open.
function action_executor:apply_hypnosis_effect(res, settlement)
    if res.effect == "kiss_sync" then
        self:present_kiss(res, self.active_abilities.select_trick_card, settlement)
        return
    elseif res.effect == "dialogue_only" then
        return
    elseif res.effect == "no_drink_taunt" then
        self.no_drink_this_table = res.goddess_skips_drink == true
        self.prohibition_proposal_triggered_this_table = false
        self.buffered_goddess_glass = nil
        self.committed_goddess_glass = nil
        self.goddess_hold = nil
        if res.fill_rule_gauge then
            self:advance_rule_gauge()
        end
        self:record_timeline("prohibition_activated", { callback_result = "no_drink_taunt" })
    end
    self:set_phase("round_settlement")
    self:begin_player_glass_selection()
    if res.effect == "goddess_first" and self.phase ~= "goddess_turn" then
        self:publish_goddess_first_wait()
    elseif res.effect ~= "goddess_first" and self.phase == "round_settlement" then
        self:set_phase("player_select_glass", { force_new_decision = true })
    end
end

--- The roll is settled up front. The UI opens the four-choice panel after the result is presented.
function action_executor:play_hypnosis_roll_ui(res)
    local ui = self.ui
    if not ui or type(ui.play_hypnosis_roll) ~= "function" then
        return
    end
    pcall(function()
        ui:play_hypnosis_roll(res.success == true, res.chance, function()
            if res.pending_effect_choice and type(ui.open_hypnosis_effect_panel) == "function" then
                pcall(function()
                    ui:open_hypnosis_effect_panel(self:get_directives_view())
                end)
            end
        end)
    end)
end

-- ---------------------------------------------------------------- shared command / human entry points

function action_executor:do_play_hypnosis(opts)
    if self:is_gameplay_presentation_active() then
        return { ok = false, error_code = "WRONG_PHASE", message = "Waiting for the current animation to finish." }
    end
    local res = self.directives:cast_hypnosis(self:build_directive_ctx(), nil, opts)
    -- cast_hypnosis cancels an active dare itself; a paid dare's refund is paid by flush_directive_events
    self:flush_directive_events()
    if not res.ok then
        return res
    end
    if (tonumber(res.trick_tax_cost) or 0) > 0 then
        self:add_coins(-res.trick_tax_cost)
    end
    if not res.success and res.grant_card then
        self:grant_skill_card(res.grant_card, res.grant_count)
    end
    if res.success and res.effect_result and res.effect_result.ok then
        self:apply_hypnosis_effect(res.effect_result)
    end
    self:flush_directive_events()
    self.ipc:mark_dirty()
    self:play_hypnosis_roll_ui(res)
    self:sync_directive_movie()
    return res
end

function action_executor:do_choose_hypnosis_effect(effect, params)
    if self:is_gameplay_presentation_active() then
        return { ok = false, error_code = "WRONG_PHASE", message = "Waiting for the current animation to finish." }
    end
    local p = {}
    if type(params) == "table" then
        p.target_position = params.target_position or params.position
        p.text = params.text
    end
    local settlement
    if effect == "kiss_sync" and self.directives.pending_effect_choice then
        settlement = self:load_or_find_class(self.cfg.assets.lifecycle_abilities.selected_glass_both, true)
        if not is_valid(settlement) then
            return { ok = false, error_code = "EXECUTION_FAILED", message = "未能加载本桌结算演出" }
        end
    end
    local res = self.directives:choose_hypnosis_effect(effect, p, self:build_directive_ctx())
    if not res.ok then
        self:flush_directive_events()
        return res
    end
    self:apply_hypnosis_effect(res, settlement)
    self:flush_directive_events()
    self.ipc:mark_dirty()
    self:sync_directive_movie()
    return res
end

function action_executor:do_offer_deal(deal_kind, price, text)
    local res = self.directives:offer_deal(deal_kind, { text = text }, price, self:build_directive_ctx())
    -- deal_offered is what wakes the Goddess on the MCP server
    self:flush_directive_events()
    self.ipc:mark_dirty()
    return res
end

function action_executor:do_respond_deal_counter(deal_id, accept)
    if deal_id == nil then
        local pending_deal = self.directives:pending_deal()
        deal_id = pending_deal and pending_deal.deal_id or nil
    end
    local res = self.directives:player_respond_counter(deal_id, accept == true, self:build_directive_ctx())
    if res.ok and (tonumber(res.coins_to_deduct) or 0) > 0 then
        self:add_coins(-res.coins_to_deduct)
    end
    self:flush_directive_events()
    self.ipc:mark_dirty()
    return res
end

function action_executor:do_respond_deal(deal_id, decision, counter_price)
    local res = self.directives:goddess_respond_deal(deal_id, decision, counter_price, self:build_directive_ctx())
    if res.ok and (tonumber(res.coins_to_deduct) or 0) > 0 then
        self:add_coins(-res.coins_to_deduct)
    end
    self:flush_directive_events()
    self.ipc:mark_dirty()
    return res
end

function action_executor:do_push_glass(glass_index, window_id)
    local ow = self.goddess_optional_window
    if window_id ~= nil then
        -- normal path: bound to the shuffle window the Goddess peeked in (a deal-triggered push carries none)
        if not ow or ow.open ~= true then
            return { ok = false, error_code = "WINDOW_CLOSED", message = "洗杯偷看窗口已经关闭，现在不能推杯" }
        end
        if ow.window_id ~= nil and window_id ~= ow.window_id then
            return { ok = false, error_code = "WINDOW_CLOSED",
                message = string.format("Shuffle window '%s' is closed (current='%s').", tostring(window_id), tostring(ow.window_id)) }
        end
    end
    local glass, err_code, err_msg = self:resolve_glass(glass_index)
    if not glass then
        return { ok = false, error_code = err_code, message = err_msg }
    end
    local res = self.directives:push_glass(self:glass_position(glass), self:build_directive_ctx())
    self:flush_directive_events()
    self.ipc:mark_dirty()
    return res
end

--- Protocol v1.2 directive commands (contract §1 / §2). -> ok, error_code, message, ack_data
function action_executor:execute_directive_command(seat, action, params, decision_id)
    local spec = DIRECTIVE_COMMANDS[action]
    -- Decision-bound commands keep the protocol's STALE_DECISION semantics (docs/protocol.md §6 step 1)
    if spec.decision_bound and decision_id ~= nil then
        if self.decision_id == nil or decision_id ~= self.decision_id or self.active_seat ~= seat then
            return false, "STALE_DECISION", string.format(
                "Decision '%s' is stale (current decision='%s', active_seat='%s').",
                tostring(decision_id), tostring(self.decision_id), tostring(self.active_seat))
        end
    end
    local ok_ms, ms_code, ms_msg = self:check_match_state_ready(action)
    if not ok_ms then
        return false, ms_code, ms_msg
    end

    local res, data
    if action == "play_hypnosis" then
        local opts = params.text ~= nil and { direct_effect = "dialogue_only", text = params.text } or nil
        res = self:do_play_hypnosis(opts)
        data = { cast = res }
    elseif action == "choose_hypnosis_effect" then
        res = self:do_choose_hypnosis_effect(params.effect, { target_position = params.target_position, text = params.text })
        data = { effect = res.effect }
    elseif action == "offer_deal" then
        res = self:do_offer_deal(params.deal_kind, params.price, params.text)
        data = { deal = res.deal }
    elseif action == "respond_deal_counter" then
        res = self:do_respond_deal_counter(params.deal_id, params.accept)
        data = { deal = res.deal, outcome = res.outcome }
    elseif action == "respond_deal" then
        res = self:do_respond_deal(params.deal_id, params.decision, params.counter_price)
        data = { deal = res.deal, outcome = res.outcome }
    else -- push_glass
        res = self:do_push_glass(params.glass_index, decision_id)
        if res.ok and decision_id ~= nil and params.close_shuffle_window == true then
            self:close_goddess_optional_window(true)
        end
        data = { position = res.position, via_deal = res.via_deal }
    end

    if not res.ok then
        return false, res.error_code, res.message
    end
    return true, nil, nil, data
end

--- Human entry points (contract §7): the same validation and side effects as the IPC commands.
function action_executor:human_play_hypnosis(opts)
    return self:do_play_hypnosis(opts)
end

function action_executor:human_choose_hypnosis_effect(effect, params)
    return self:do_choose_hypnosis_effect(effect, params)
end

function action_executor:human_offer_deal(deal_kind, price, text)
    return self:do_offer_deal(deal_kind, price, text)
end

function action_executor:human_respond_deal_counter(accept, deal_id)
    return self:do_respond_deal_counter(deal_id, accept)
end

--- Debug (config.directives.hypnosis.debug_grant_hotkey): one card through the same grant path as a
--- drop, so the four-choice can be exercised live without waiting for a 75% roll or the 4-cheer pity.
--- -> ok, reason
function action_executor:debug_grant_hypnosis()
    local ok, reason = self.directives:grant_hypnosis("debug", self:build_directive_ctx())
    self:flush_directive_events()
    self.ipc:mark_dirty()
    return ok, reason
end

-- ============================================================================
-- Pure Battle Mode (Zero-Reload Continuous Tabletop Rematch Loop, §7 & §10 Recipe)
-- ============================================================================

local DEFAULT_VIRTUE_SOUL_IDS = {
    "SOULS_UNIQUE_CHARITY01",
    "SOULS_UNIQUE_COURAGE01",
    "SOULS_UNIQUE_FAITH01",
    "SOULS_UNIQUE_HOPE01",
    "SOULS_UNIQUE_JUSTICE01",
    "SOULS_UNIQUE_ORDER01",
    "SOULS_UNIQUE_PRUDENCE01",
}

local DEFAULT_GOLD_SILVER_SOUL_IDS = {
    "SOULS_SPECIAL_SILVER01",
    "SOULS_SPECIAL_GOLD01",
}

function action_executor:get_effective_pure_battle_config()
    if self.ipc and self.ipc.get_pure_battle_config then
        return self.ipc:get_pure_battle_config()
    end
    local pb = self.cfg.pure_battle or {}
    return {
        difficulty = (pb.difficulty == "hard") and "hard" or "normal",
        goddess_hp_mode = (pb.goddess_hp_mode == "endless") and "endless" or "fixed",
        goddess_fixed_hp = tonumber(pb.goddess_fixed_hp) or tonumber(pb.target_goddess_max_alcohol) or 108,
        endless_start_hp = tonumber(pb.endless_start_hp) or 108,
        endless_start_round = tonumber(pb.endless_start_round) or 0,
        virtue_souls_count = tonumber(pb.virtue_souls_count) or 0,
        gold_silver_souls_count = tonumber(pb.gold_silver_souls_count) or 0,
        temp_souls = (type(pb.temp_souls) == "table") and pb.temp_souls or {},
        starting_coins = tonumber(pb.starting_coins) or tonumber(pb.round_starting_coins) or 300,
        reset_hand_on_rematch = (pb.reset_hand_on_rematch ~= false),
    }
end

function action_executor:resolve_endless_rounds(prog, pb_cfg)
    local rounds = {}
    local target_stage = 5
    local ok_max_l, max_lvl = safe_call(prog, "GetMaxGameLevel")
    if ok_max_l and type(max_lvl) == "number" and max_lvl >= 1 then
        target_stage = math.min(5, math.floor(max_lvl))
    end
    local ok_ld, lvl_data = safe_call(prog, "GetGameLevelData", target_stage)
    if ok_ld and is_valid(lvl_data) then
        for _, rd in ipairs(safe_tarray(safe_prop(lvl_data, "Rounds", nil))) do
            local fm = 0
            local ok_fm, val = pcall(function() return rd.FamAlcoholMax end)
            if ok_fm and type(val) == "number" then
                fm = math.floor(val)
            end
            rounds[#rounds + 1] = fm
        end
    end
    local max_idx = math.max(0, #rounds - 1)
    local start_idx = 0
    local explicit_round = tonumber(pb_cfg.endless_start_round) or 0
    if explicit_round > 0 then
        start_idx = math.min(max_idx, math.max(0, math.floor(explicit_round) - 1))
    elseif #rounds > 0 then
        local start_hp = tonumber(pb_cfg.endless_start_hp) or 108
        start_idx = max_idx
        for i, fm in ipairs(rounds) do
            if fm >= start_hp then
                start_idx = i - 1
                break
            end
        end
    end
    return target_stage, rounds, start_idx, max_idx
end

function action_executor:on_pure_battle_round_outcome(reason_str)
    if not self.ipc or not self.ipc:is_pure_battle_mode() then
        return
    end
    local pb = self:get_effective_pure_battle_config()
    self.last_round_outcome = reason_str
    if pb.goddess_hp_mode ~= "endless" then
        return
    end
    if reason_str == "bartender_busted" then
        self.endless_advance_pending = true
        self.endless_reset_pending = false
    elseif reason_str == "game_over" then
        self.endless_reset_pending = true
        self.endless_advance_pending = false
    elseif reason_str == "player_busted" then
        self.endless_advance_pending = false
        local prog = safe_find_first("BCS_PlayerProgressSubsystem")
        if is_valid(prog) then
            local ok_lp, lp = safe_call(prog, "GetLP")
            if ok_lp and type(lp) == "number" and lp <= 0 then
                self.endless_reset_pending = true
            end
        end
    end
end

function action_executor:enforce_pure_battle_post_start_stats(mg)
    if not self.ipc or not self.ipc:is_pure_battle_mode() or not is_valid(mg) then return end
    local prog = safe_find_first("BCS_PlayerProgressSubsystem")
    local bartender = safe_prop(mg, "Bartender", nil)
    if is_valid(bartender) and self.pending_pure_battle_fam_max ~= nil and self.pending_pure_battle_fam_max > 0 then
        local b_st = safe_prop(bartender, "DrinkerStatus", nil)
        if is_valid(b_st) then
            pcall(function() b_st.DefaultAlcoholMax = self.pending_pure_battle_fam_max end)
            safe_call(b_st, "SetAlcoholMax", self.pending_pure_battle_fam_max)
        end
    end
    if is_valid(prog) then
        safe_call(prog, "RefreshEffectiveAlcoholMax")
        local ok_pm, live_p_max = safe_call(prog, "GetAlcoholMax")
        if ok_pm and type(live_p_max) == "number" and live_p_max > 0 then
            local player = safe_prop(mg, "Player", nil)
            local p_st = is_valid(player) and safe_prop(player, "DrinkerStatus", nil) or nil
            if is_valid(p_st) then
                local pm_int = math.floor(live_p_max)
                pcall(function() p_st.DefaultAlcoholMax = pm_int end)
                safe_call(p_st, "SetAlcoholMax", pm_int)
            end
        end
    end
end

function action_executor:apply_pure_battle_config_now()
    if not self.ipc or not self.ipc:is_pure_battle_mode() then
        return false, "Pure Battle Mode disabled"
    end
    self.endless_round_idx = nil
    self.endless_start_round_idx = nil
    self.endless_advance_pending = false
    self.endless_reset_pending = false
    self.endgame_stage_applied = true
    self.pure_battle_rematch_pending = false
    self.last_rematch_clock = -100.0
    local mg = safe_find_first("BCS_MainGameSubsystem")
    if is_valid(mg) and self.reader and self.reader:is_in_match(mg, safe_find_first("BP_GameMode_MainGame_C")) then
        return self:execute_pure_battle_rematch("config_applied", { reset_endless = true })
    end
    return true, "config_saved_for_next_match"
end

-- Keep the existing executor API for title entry, rematches and game hooks.
local save_guard = require("save_guard")
action_executor.resolve_save_guard_paths = save_guard.resolve_save_guard_paths
action_executor.recover_dirty_save_guard_on_boot = save_guard.recover_dirty_save_guard_on_boot
action_executor.begin_pure_battle_disk_guard = save_guard.begin_pure_battle_disk_guard
action_executor.capture_pure_battle_save_guard = save_guard.capture_pure_battle_save_guard
action_executor.restore_save_guard_disk_now = save_guard.restore_save_guard_disk_now
action_executor.finish_pure_battle_disk_guard = save_guard.finish_pure_battle_disk_guard
action_executor.close_pure_battle_for_title = save_guard.close_pure_battle_for_title
action_executor.schedule_save_guard_disk_restore = save_guard.schedule_save_guard_disk_restore
action_executor.restore_soul_name_arrays = save_guard.restore_soul_name_arrays
action_executor.restore_pure_battle_save_guard = save_guard.restore_pure_battle_save_guard

--- Save-independent True Pure Battle Mode configuration (NEVER mutates user save on disk or Normal Mode!).
--- Strictly gated on pure_battle_mode == true and wrapped in Pure Battle Save Guard so Story / Continue / Challenge
--- stay 100% untouched even if the UE5 engine auto-saves (AsyncSaveData) during Pure Battle Mode.
--- Sets Player Lv.20 (base 34 max_alcohol, 2 init hand, 7 hand limit, 3 candles), unlocks all 11 drinks,
--- sets all 10 playable trick cards to Lv.MAX (rank=3), applies Normal/Hard difficulty & Fixed/Endless
--- Goddess HP, and applies optional Virtue (0..7), Gold/Silver (0..2), and Common Temp (0..3) souls in memory.
function action_executor:apply_pure_battle_endgame_stage(main_game, opts)
    if not self.ipc or not self.ipc:is_pure_battle_mode() then
        return false
    end
    opts = opts or {}
    local pb = self:get_effective_pure_battle_config()
    local cfg_pb = self.cfg.pure_battle or {}
    local starting_coins = tonumber(pb.starting_coins) or 300
    local reset_hand = (pb.reset_hand_on_rematch ~= false)
    local diff_enum = (pb.difficulty == "hard") and 1 or 0
    local diff_mult = (pb.difficulty == "hard") and 1.5 or 1.0

    local prog = safe_find_first("BCS_PlayerProgressSubsystem")
    local soul_sub = safe_find_first("BCS_SoulSubsystem")
    if not is_valid(prog) then
        return false
    end

    -- 0. Capture progress just once, before the first pure table changes the player.
    if not self:capture_pure_battle_save_guard(prog, soul_sub) then return false end

    -- 1. Disable automatic stage progression so Pure Battle controls stage/round deterministically
    if is_valid(soul_sub) then
        safe_call(soul_sub, "SetDisableAutoLevelAdvance", true)
    end

    -- 2. Apply Native Difficulty (0 = Normal 【纯饮】, 1 = Hard 【加浓】) in memory ONLY
    if self.saved_pre_pb_difficulty == nil then
        local ok_gd, orig_d = safe_call(prog, "GetDifficulty")
        if ok_gd and orig_d ~= nil then
            self.saved_pre_pb_difficulty = orig_d
        else
            local raw_d = safe_prop(prog, "Difficulty", nil)
            if raw_d ~= nil then
                self.saved_pre_pb_difficulty = raw_d
            end
        end
    end
    pcall(function() prog.Difficulty = diff_enum end)
    local ok_gd2, cur_d = safe_call(prog, "GetDifficulty")
    if (not ok_gd2) or cur_d ~= diff_enum then
        local sd = safe_prop(prog, "SaveData", nil)
        if is_valid(sd) then
            pcall(function() sd.Difficulty = diff_enum end)
        end
    end

    -- 3. Player Lv.20 (MAX), clear leftover Cool Off penalties, unlock all 11 drinks, all 10 cards Lv.MAX (rank=3)
    local target_plvl = 20
    local ok_mpl, max_plvl = safe_call(prog, "GetMaxPlayerLevel")
    if ok_mpl and type(max_plvl) == "number" and max_plvl >= 1 then
        target_plvl = math.min(20, math.floor(max_plvl))
    end
    pcall(function() prog.PersistentAlcoholMaxBonus = 0 end)
    safe_call(prog, "SetPlayerLevel", target_plvl)

    local unlocked_now = 0
    for dnum = 10, 110, 10 do
        local dpath = string.format("/Game/Bacchus/Gameplay/MainGame/Drink/DA_Drink_%04d.DA_Drink_%04d", dnum, dnum)
        local da = safe_static_find(dpath)
        if (not is_valid(da)) and type(LoadAsset) == "function" then
            local ok_l, loaded = pcall(LoadAsset, dpath)
            if ok_l and is_valid(loaded) then
                da = loaded
            end
        end
        if is_valid(da) then
            local ok_u, is_u = safe_call(prog, "IsDrinkUnlocked", da)
            if (not ok_u) or is_u ~= true then
                if safe_call(prog, "UnlockDrink", da) then
                    unlocked_now = unlocked_now + 1
                end
            end
        end
    end

    for skill_id = 1, 10 do
        safe_call(prog, "SetSkillRank", skill_id, 3)
    end

    -- 4. Reset & apply selected Pure Battle souls cleanly in memory (never calls AsyncSaveData!)
    local applied_virtue = 0
    local applied_gs = 0
    local applied_temp = 0
    if is_valid(soul_sub) then
        safe_call(soul_sub, "DebugClearAll")
        local function grant_soul(sid)
            local fn = make_fname_safe(sid)
            local ok_a = safe_call(soul_sub, "AcquireSoul", fn)
            if not ok_a then
                ok_a = safe_call(soul_sub, "DebugSetSoulAcquiredCount", fn, 1)
            end
            return ok_a
        end

        local virtue_ids = cfg_pb.virtue_soul_ids or DEFAULT_VIRTUE_SOUL_IDS
        local v_cnt = math.max(0, math.min(#virtue_ids, math.floor(tonumber(pb.virtue_souls_count) or 0)))
        for i = 1, v_cnt do
            if grant_soul(virtue_ids[i]) then
                applied_virtue = applied_virtue + 1
            end
        end

        local gs_ids = cfg_pb.gold_silver_soul_ids or DEFAULT_GOLD_SILVER_SOUL_IDS
        local gs_cnt = math.max(0, math.min(#gs_ids, math.floor(tonumber(pb.gold_silver_souls_count) or 0)))
        for i = 1, gs_cnt do
            if grant_soul(gs_ids[i]) then
                applied_gs = applied_gs + 1
            end
        end

        local temp_list = (type(pb.temp_souls) == "table") and pb.temp_souls or {}
        for i = 1, math.min(3, #temp_list) do
            if grant_soul(temp_list[i]) then
                applied_temp = applied_temp + 1
            end
        end
    end

    -- SetPlayerLevel can leave both cached bases at the story level. GetLevelParams
    -- does not return a row through this build's Lua binding. Souls are applied below.
    if target_plvl == 20 then
        prog.CurrentAlcoholMax = cfg_pb.level20.alcohol_max
        prog.BaseHandLimit = cfg_pb.level20.hand_limit
        prog.PersistentAlcoholMaxBonus = 0
    end
    safe_call(prog, "HandleSoulModifiersChanged")
    safe_call(prog, "RefreshEffectiveAlcoholMax")
    if self.reader then
        self.reader._souls_cache = nil
    end

    -- 5. Goddess HP Dual Mode: "fixed" (Stage 4, full 16 Femme rules) vs "endless" (Stage 5, 99-round ladder)
    local target_stage = 4
    local chosen_round_idx = 0
    local base_fam_hp = tonumber(pb.goddess_fixed_hp) or 108

    if pb.goddess_hp_mode == "endless" then
        local st5, rounds, start_idx, max_idx = self:resolve_endless_rounds(prog, pb)
        target_stage = st5
        local ok_set_lvl = safe_call(prog, "SetCurrentGameLevel", target_stage)
        if not ok_set_lvl then
            return false
        end
        if self.endless_round_idx == nil or opts.reset_endless == true or self.endless_start_round_idx ~= start_idx then
            self.endless_start_round_idx = start_idx
            self.endless_round_idx = start_idx
        end
        self.endless_round_idx = math.min(max_idx, math.max(0, self.endless_round_idx))
        chosen_round_idx = self.endless_round_idx
        safe_call(prog, "SetCurrentRoundIndex", chosen_round_idx)
        base_fam_hp = rounds[chosen_round_idx + 1] or tonumber(pb.endless_start_hp) or 108
    else
        local ok_max_l, max_lvl = safe_call(prog, "GetMaxGameLevel")
        if ok_max_l and type(max_lvl) == "number" and max_lvl >= 1 then
            target_stage = math.min(4, math.floor(max_lvl))
        end
        local ok_set_lvl = safe_call(prog, "SetCurrentGameLevel", target_stage)
        if not ok_set_lvl then
            return false
        end
        local ok_ld, lvl_data = safe_call(prog, "GetGameLevelData", target_stage)
        if ok_ld and is_valid(lvl_data) then
            local rounds = safe_tarray(safe_prop(lvl_data, "Rounds", nil))
            for i, rd in ipairs(rounds) do
                local ok_fm, fm = pcall(function() return rd.FamAlcoholMax end)
                if ok_fm and type(fm) == "number" and math.floor(fm) == base_fam_hp then
                    chosen_round_idx = i - 1
                    break
                end
            end
        end
        safe_call(prog, "SetCurrentRoundIndex", chosen_round_idx)
    end

    local effective_fam_max = math.floor((base_fam_hp * diff_mult) + 0.5)
    self.baseline_goddess_max_alcohol = effective_fam_max
    self.pending_pure_battle_fam_max = effective_fam_max
    -- Let the native subsystem compute the effective maximum with soul bonuses.
    self.baseline_player_max_alcohol = nil

    -- 6. Coins & clean hand
    if starting_coins >= 0 then
        safe_call(prog, "SetCoin", starting_coins)
    end
    if reset_hand then
        safe_call(prog, "ResetCurrentSkillItemsToInitial")
    end

    local ok_pm, live_p_max = safe_call(prog, "GetAlcoholMax")
    self:log(string.format(
        "[PureBattle] Applied True Pure Battle (stage=%d, round_idx=%d, diff=%s, mode=%s, fam_max=%d [base=%d], player_lv=%d, player_max=%s, virtue=%d, gs=%d, temp=%d, coins=%d, unlocked=+%d, save_untouched=true)",
        target_stage, chosen_round_idx, pb.difficulty, pb.goddess_hp_mode, effective_fam_max, base_fam_hp,
        target_plvl, tostring(ok_pm and live_p_max or "?"), applied_virtue, applied_gs, applied_temp,
        starting_coins, unlocked_now
    ))
    return true
end

-- ForceEndSearch plays the bar exit sequence. On Continue it queues a held
-- fade to black about two seconds later, after the table has already faded in.
-- End just the search phase and let the native table own its transition.
local function end_search_phase(expected_search)
    local search = safe_find_first("BCS_SearchModeSubsystem")
    if not search then return expected_search == nil end
    if expected_search and obj_key(search) ~= expected_search then return false end
    local ok, active = safe_call(search, "IsInGamePhase")
    if not ok then return false end
    if not active then return expected_search == nil end
    if not safe_call(search, "EndGamePhase") then return false end
    local checked, still_active = safe_call(search, "IsInGamePhase")
    return checked and still_active == false
end

function action_executor:schedule_pure_battle_rematch(reason, override_delay_ms, search)
    if not self.ipc or not self.ipc:is_pure_battle_mode() then
        return false
    end
    local cooldown = (self.cfg.pure_battle and self.cfg.pure_battle.rematch_cooldown_s) or 3.0
    local now = os.clock()
    if self.pure_battle_rematch_pending or (now - self.last_rematch_clock) < cooldown then
        return false
    end
    local main_game = safe_find_first("BCS_MainGameSubsystem")
    if not main_game then return false end
    if not self:begin_pure_battle_disk_guard() then
        self:log("[PureBattle] Cannot schedule rematch without a story save backup.")
        return false
    end
    self.pure_battle_rematch_pending = true
    self.rematch_schedule_gen = (self.rematch_schedule_gen or 0) + 1
    local expected_rm_gen = self.rematch_schedule_gen
    local origin = { expected_game = obj_key(main_game), expected_search = search and obj_key(search) }
    local delay_ms = override_delay_ms or (self.cfg.pure_battle and self.cfg.pure_battle.rematch_delay_ms) or 1200
    self:log(string.format("[PureBattle] Scheduling atomic rematch in %dms (reason=%s)", delay_ms, tostring(reason)))

    self:defer_gt(delay_ms, function()
        if self.rematch_schedule_gen ~= expected_rm_gen or not self.pure_battle_rematch_pending then
            self:record_timeline("stale_callback_ignored", { callback_result = "stale_rematch:" .. tostring(reason) })
            return
        end
        if not self.ipc or not self.ipc:is_pure_battle_mode() then
            self.pure_battle_rematch_pending = false
            return
        end
        self:execute_pure_battle_rematch(reason, origin)
    end)
    return true
end

function action_executor:execute_pure_battle_rematch(reason, opts)
    opts = opts or {}
    self.pure_battle_rematch_pending = false
    self.rematch_schedule_gen = (self.rematch_schedule_gen or 0) + 1
    if not self.ipc or not self.ipc:is_pure_battle_mode() then
        return false, "Pure Battle Mode disabled"
    end

    local main_game = safe_find_first("BCS_MainGameSubsystem")
    if not is_valid(main_game) then
        return false, "BCS_MainGameSubsystem not available"
    end
    if opts.expected_game and obj_key(main_game) ~= opts.expected_game then
        self:record_timeline("stale_callback_ignored", { callback_result = "world_changed:" .. tostring(reason) })
        return false, "Main game world changed"
    end

    if not self:begin_pure_battle_disk_guard() then
        return false, "Story save backup failed"
    end
    if not end_search_phase(opts.expected_search) then
        self:log("[PureBattle] Search changed or failed to end. Skipping table startup: " .. tostring(reason))
        return false, "Search changed or failed to end"
    end
    self:cleanup_native_discard("pure_battle_rematch")
    self.match_gen = (self.match_gen or 1) + 1
    self.table_gen = (self.table_gen or 1) + 1
    player_glass.reset(self)
    self:invalidate_directive_view()
    self.endgame_stage_applied = true
    self.last_rematch_clock = os.clock()
    self.rematch_counter = self.rematch_counter + 1
    self.rematch_started_signal = false

    -- 1. Clear all Lua bridge transient holds & pending queues
    self.goddess_hold = nil
    self.buffered_goddess_glass = nil
    self.committed_goddess_glass = nil
    self.buffered_goddess_rule = nil
    self.pending_trick_target_glass = nil
    self.pending_trick_target_glass_obj = nil
    self.active_trick_target_ability = nil
    self.glass_settle_state = nil
    self.suppress_next_transition_ability = nil
    self:reset_match_history()
    for k in pairs(self.active_abilities) do
        self.active_abilities[k] = nil
    end

    -- 2. Abort active ChobiScripts
    local script_sub = safe_find_first("CBS_ScriptSubsystem")
    if is_valid(script_sub) then
        safe_call(script_sub, "AbortAll")
    end

    -- 3. Cancel active Fam skill abilities & remove lingering settlement widgets
    local ab_lib = safe_static_find("/Script/Bacchus.Default__BCS_AbilitySystemFunctionLibrary")
    if is_valid(ab_lib) then
        safe_call(ab_lib, "CancelFamSkillAbilities", main_game)
    end
    for _, cls_name in ipairs({ "WB_GameOver_C", "BCS_SoulResultWidget", "WB_Choise_C", "WB_CoinFlip_C", "WB_MainGame_SuggestFamRule_C" }) do
        for _, w in ipairs(safe_find_all(cls_name)) do
            safe_call(w, "RemoveFromParent")
        end
    end

    -- 4. Endless round progression (advance on player win, hold on loss with candles > 0, reset on GameOver/init)
    local pb = self:get_effective_pure_battle_config()
    local progress_sub = safe_find_first("BCS_PlayerProgressSubsystem")
    local did_endless_reset = false
    if pb.goddess_hp_mode == "endless" and is_valid(progress_sub) then
        local _, _, start_idx, max_idx = self:resolve_endless_rounds(progress_sub, pb)
        if self.endless_round_idx == nil or self.endless_start_round_idx ~= start_idx then
            self.endless_start_round_idx = start_idx
            self.endless_round_idx = start_idx
        end
        local cur_lp = nil
        local ok_lp, lp_val = safe_call(progress_sub, "GetLP")
        if ok_lp and type(lp_val) == "number" then
            cur_lp = math.floor(lp_val)
        end
        if opts.reset_endless == true or self.endless_reset_pending or reason == "game_over" or (cur_lp ~= nil and cur_lp <= 0) then
            self.endless_round_idx = self.endless_start_round_idx
            self.endless_reset_pending = false
            self.endless_advance_pending = false
            did_endless_reset = true
        elseif self.endless_advance_pending or reason == "bartender_busted" then
            self.endless_round_idx = math.min(max_idx, self.endless_round_idx + 1)
            self.endless_advance_pending = false
        end
    end

    -- 4b. Apply True Pure Battle Mode (Lv.20, all cards Lv.MAX, Difficulty, Souls, Fixed/Endless Goddess HP)
    self:apply_pure_battle_endgame_stage(main_game, { reset_endless = opts.reset_endless })
    if is_valid(progress_sub) then
        local reason_str = tostring(reason or "")
        local is_init_or_apply = (reason_str:sub(1, 5) == "init_") or (reason_str == "config_applied")
        local ok_lp, lp_val = safe_call(progress_sub, "GetLP")
        local lp_zero = (ok_lp and type(lp_val) == "number" and lp_val <= 0)
        -- In fixed mode always restore full candles; in endless mode preserve remaining candles across losses
        -- and reset candles only on init/config_applied/GameOver/reset!
        if pb.goddess_hp_mode ~= "endless" or is_init_or_apply or did_endless_reset or reason_str == "game_over" or lp_zero then
            if not safe_call(progress_sub, "ResetLP") then
                local ok_m, max_lp = safe_call(progress_sub, "GetMaxLP")
                if ok_m and type(max_lp) == "number" and max_lp > 0 then
                    safe_call(progress_sub, "SetLP", math.floor(max_lp))
                end
            end
        end
        if self.baseline_player_max_alcohol ~= nil and self.baseline_player_max_alcohol > 0 then
            -- Fallback path only when progress_sub lacks stage APIs (e.g. minimal offline mock)
            local ok_cur, cur_am = safe_call(progress_sub, "GetAlcoholMax")
            if ok_cur and type(cur_am) == "number" then
                local delta = math.floor(self.baseline_player_max_alcohol - cur_am)
                if delta ~= 0 then
                    safe_call(progress_sub, "AddAlcoholMax", delta)
                end
            else
                safe_call(progress_sub, "SetAlcoholMax", self.baseline_player_max_alcohol)
            end
            safe_call(progress_sub, "RefreshEffectiveAlcoholMax")
        end
    end
    pcall(function() main_game.bIsEventScene = false end)

    -- 5. Reset table actors, drinker statuses, glass placement, turn & rule gauges
    local player = safe_prop(main_game, "Player", nil)
    local bartender = safe_prop(main_game, "Bartender", nil)
    local target_p_max = self.baseline_player_max_alcohol
    if target_p_max == nil and is_valid(progress_sub) then
        local ok_pm, pm = safe_call(progress_sub, "GetAlcoholMax")
        if ok_pm and type(pm) == "number" and pm > 0 then
            target_p_max = math.floor(pm)
        end
    end
    if is_valid(player) then
        safe_call(player, "Reset")
        local p_st = safe_prop(player, "DrinkerStatus", nil)
        if is_valid(p_st) then
            safe_call(p_st, "Reset")
            if target_p_max ~= nil and target_p_max > 0 then
                pcall(function() p_st.DefaultAlcoholMax = target_p_max end)
                safe_call(p_st, "SetAlcoholMax", target_p_max)
            end
        end
    end
    if is_valid(bartender) then
        safe_call(bartender, "Reset")
        local b_st = safe_prop(bartender, "DrinkerStatus", nil)
        if is_valid(b_st) then
            safe_call(b_st, "Reset")
            if self.baseline_goddess_max_alcohol ~= nil and self.baseline_goddess_max_alcohol > 0 then
                pcall(function() b_st.DefaultAlcoholMax = self.baseline_goddess_max_alcohol end)
                safe_call(b_st, "SetAlcoholMax", self.baseline_goddess_max_alcohol)
            end
        end
    end
    local gh = safe_prop(main_game, "GlassPlacementHandler", nil)
    if is_valid(gh) then
        safe_call(gh, "Reset")
    end
    safe_call(main_game, "ResetCurrentTurn")
    safe_call(main_game, "ResetFamRuleGauge")
    safe_call(main_game, "ClearAllSkillItemSeals")
    safe_call(main_game, "ClearAllSkillItemFaceDown")

    -- 6. Start fresh match ID & restart tabletop loop natively in-place (zero level reload!)
    local new_match_id = self.reader and self.reader:start_new_match_id() or ("rematch_" .. tostring(self.rematch_counter))
    self:set_phase("round_settlement", { winner = nil })

    safe_call(main_game, "End")
    safe_call(main_game, "Reset")
    local ok_start = safe_call(main_game, "Start", false)

    -- 6b. Post-Start enforcement: Start(false) promotes PendingNextRoundSoulIDs -> ActiveRoundTotals
    --     and initializes DrinkerStatus from stage tables; re-assert exact effective Goddess HP & live Player max!
    self:enforce_pure_battle_post_start_stats(main_game)

    self.ipc:push_event(
        "rematch_started",
        nil,
        string.format("Pure Battle Mode started continuous rematch #%d (%s).", self.rematch_counter, tostring(new_match_id)),
        {
            rematch_number = self.rematch_counter,
            match_id = new_match_id,
            reason = reason,
            difficulty = pb.difficulty,
            goddess_hp_mode = pb.goddess_hp_mode,
            endless_round = (pb.goddess_hp_mode == "endless" and self.endless_round_idx ~= nil) and (self.endless_round_idx + 1) or nil,
        },
        "public"
    )
    self:log(string.format("[PureBattle] Executed atomic rematch #%d (match_id=%s, Start_ok=%s)", self.rematch_counter, tostring(new_match_id), tostring(ok_start)))

    -- 7. Watchdog fallback: if Start(false) did not auto-launch GA_MainGameState_Start_C within 600ms,
    --    activate GA_MainGameState_Start_C directly via MainGameDirector.AbilitySystem!
    local fb_delay = (self.cfg.pure_battle and self.cfg.pure_battle.start_fallback_delay_ms) or 600
    defer_table_start(self, main_game, fb_delay, function(mg)
        if self.rematch_started_signal then return end
        local ok_a, asc = safe_call(mg, "GetAbilitySystemComponent")
        local start_path = self.cfg.assets and self.cfg.assets.lifecycle_abilities and self.cfg.assets.lifecycle_abilities.start
        local start_cls = start_path and self:load_or_find_class(start_path, true) or nil
        if ok_a and is_valid(asc) and is_valid(start_cls) then
            safe_call(asc, "K2_GiveAbilityAndActivateOnce", start_cls, 1, nil)
            self:log("[PureBattle] Watchdog activated GA_MainGameState_Start_C via K2_GiveAbilityAndActivateOnce.")
        end
    end)

    return true, new_match_id
end

local function widget_on_screen(w)
    local ok_v, vis = safe_call(w, "IsVisible")
    if ok_v and vis == false then
        return false
    end
    local ok_iv, in_vp = safe_call(w, "IsInViewport")
    if ok_iv and in_vp == true then
        return true
    end
    local ok_p, parent = safe_call(w, "GetParent")
    return ok_p and is_valid(parent)
end

--- Pure Battle only: remove WB_Choise_C hand-choice widgets (and stray 挑战加成 WB_MainGame_DrinkDeckBonus_C
--- panels) that stay on screen while no ACTIVE owner ability / GameOver widget references them.
--- Such orphans come from overlapping rematches and otherwise persist for the whole match.
--- A widget must be ownerless for `orphan_widget_grace_s` (default 2.0s) before it is removed, so native
--- FadeOut animations and freshly-activated abilities are never interrupted.
function action_executor:sweep_orphan_choice_widgets(now)
    local pb_cfg = self.cfg.pure_battle or {}
    if pb_cfg.sweep_orphan_widgets == false then
        return
    end
    if (now - (self.last_orphan_sweep_clock or -100.0)) < 0.7 then
        return
    end
    self.last_orphan_sweep_clock = now
    local grace = tonumber(pb_cfg.orphan_widget_grace_s) or 2.0

    local owned = {}
    local function own(w)
        if is_valid(w) then
            owned[obj_key(w)] = true
        end
    end
    local rule_prop = self:bp_sym("rule_wb_choise_prop", "WB_Choise")
    local owners = {
        { "GA_MainGameState_PlayDrinkToBoard_C", { "WB Choise", "WB Bonus" } },
        { "GA_MainGameState_SuggestChangeRules_C", { rule_prop } },
        { "GA_MainGameState_BustBartender_C", { "WB Choise" } },
    }
    for _, spec in ipairs(owners) do
        local active = {}
        for _, ga in ipairs(safe_find_all(spec[1])) do
            if is_valid(ga) and safe_prop(ga, "bIsActive", false) == true then
                active[#active + 1] = ga
            end
        end
        -- A duplicated Start chain can leave a second PlayDrinkToBoard active forever, waiting for input.
        -- Once the bridge tracks a PlayDrinkToBoard (set on every K2_ActivateAbility = latest deal), only
        -- that instance owns deal widgets; an untracked active duplicate's hands/panel count as orphans.
        local tracked = self.active_abilities.play_drink_to_board
        if spec[1] == "GA_MainGameState_PlayDrinkToBoard_C" and is_valid(tracked) then
            local tk = obj_key(tracked)
            local only = {}
            for _, ga in ipairs(active) do
                if obj_key(ga) == tk then
                    only[1] = ga
                end
            end
            active = only
        end
        for _, ga in ipairs(active) do
            for _, prop in ipairs(spec[2]) do
                own(safe_prop(ga, prop, nil))
            end
        end
    end
    for _, go in ipairs(safe_find_all("WB_GameOver_C")) do
        if is_valid(go) then
            own(safe_prop(go, "WB Choise", nil))
        end
    end

    local seen = self.orphan_widget_seen or {}
    local still = {}
    for _, cls_name in ipairs({ "WB_Choise_C", "WB_MainGame_DrinkDeckBonus_C" }) do
        for _, w in ipairs(safe_find_all(cls_name)) do
            if is_valid(w) then
                local key = obj_key(w)
                if not owned[key] and widget_on_screen(w) then
                    local first = seen[key] or now
                    still[key] = first
                    if (now - first) >= grace then
                        safe_call(w, "RemoveFromParent")
                        still[key] = nil
                        self:log(string.format("[PureBattle] Removed orphan %s (no active owner for %.1fs).", cls_name, now - first))
                    end
                end
            end
        end
    end
    self.orphan_widget_seen = still
end

--- Periodic Pure Battle / Fast-Forward sweeper (throttled ~0.35s on game thread).
--- - When pure_battle_mode=true & fast_forward=false (human Pure Battle Mode): ONLY guards against stray
---   3D Bar SearchMode & GameOver exit — ZERO SetFastForward, ZERO OnNext, ZERO RequestSkip, ZERO UI auto-clicks!
--- - When fast_forward=true (opt-in AI-vs-AI speed mode): enables cutscene fast-forward & non-decision auto-confirm.
function action_executor:tick_pure_battle_mode()
    if not self.ipc or self:is_gameplay_presentation_active() then
        return
    end
    local pure_on = self.ipc:is_pure_battle_mode()
    local ff_on = self.ipc:is_fast_forward()
    if not pure_on and not ff_on then
        return
    end
    local now = os.clock()
    local interval = (self.cfg.pure_battle and self.cfg.pure_battle.sweeper_interval_s) or 0.35
    if (now - self.last_pure_sweep_clock) < interval then
        return
    end
    self.last_pure_sweep_clock = now

    -- Pure Battle Save Guard: periodically verify GameData.sav on disk hasn't been touched by engine auto-save (~1.0s)
    if self.pb_save_guard ~= nil and (now - (self.last_pb_disk_guard_clock or -100.0)) >= 1.0 then
        self.last_pb_disk_guard_clock = now
        self:restore_save_guard_disk_now(self.pb_save_guard, "periodic_guard")
    end

    if pure_on then
        self:sweep_orphan_choice_widgets(now)
    end

    -- 0. Self-healing active-ability watchdog (ONLY when an MCP AI seat is claimed so human play has zero FindAllOf scans!)
    -- CRITICAL: NEVER run watchdog recovery while deliberately holding player_turn for goddess_shuffle_window
    -- (`pending_shuffle_release_fn ~= nil`) or while `goddess_hold ~= nil`!
    if self.ipc:has_any_active_seat()
        and self.phase == "round_settlement"
        and self.active_seat == nil
        and self.pending_shuffle_release_fn == nil
        and not (self.goddess_optional_window and self.goddess_optional_window.open == true)
        and self.goddess_hold == nil then
        if self.settlement_since_clock <= 0 then
            self.settlement_since_clock = now
        elseif (now - self.settlement_since_clock) >= 1.5 then
            local snap_glasses = (self.latest_snapshot and self.latest_snapshot.table and self.latest_snapshot.table.glasses) or {}
            local glass_cnt = #snap_glasses
            local unconsumed_cnt = 0
            for _, sg in ipairs(snap_glasses) do
                if type(sg) == "table" and sg.consumed ~= true then
                    unconsumed_cnt = unconsumed_cnt + 1
                end
            end
            local all_gas = safe_find_all("BCS_MainGameStateAbility")
            -- Never hijack mid-Cheer / DrawCard / Shuffle / Bartender / Bust animations for SelectTrickCard/SelectGlassPlayer!
            -- Note: PlayDrinkToBoard_C and SuggestChangeRules_C are intentionally NOT in this blocker list because
            -- they have dedicated WB_Choise visibility-checked recovery branches below.
            local busy_settlement_classes = {
                GA_MainGameState_Cheer_C = true,
                GA_MainGameState_1stCheers_C = true,
                GA_MainGameState_SelectedGlassBoth_C = true,
                GA_MainGameState_DrawCard_C = true,
                GA_MainGameState_ShuffleDrinksOnBoard_C = true,
                GA_MainGameState_SelectGlassBartender_C = true,
                GA_MainGameState_BustPlayer_C = true,
                GA_MainGameState_BustBartender_C = true,
                GA_MainGameState_BustBoth_C = true,
                GA_MainGameState_GameOver_C = true,
            }
            local settlement_busy = false
            local choise_prompt_visible = false
            for _, ga_chk in ipairs(all_gas) do
                if is_valid(ga_chk) and safe_prop(ga_chk, "bIsActive", false) == true then
                    local ok_cn, cname = pcall(function() return ga_chk:GetClass():GetFName():ToString() end)
                    if ok_cn and type(cname) == "string" then
                        if busy_settlement_classes[cname] then
                            settlement_busy = true
                        elseif cname == "GA_MainGameState_PlayDrinkToBoard_C" then
                            local wc = safe_prop(ga_chk, "WB Choise", nil)
                            local ok_wv, wvis = false, false
                            if is_valid(wc) then ok_wv, wvis = safe_call(wc, "IsVisible") end
                            if is_valid(wc) and ok_wv and wvis == true then
                                choise_prompt_visible = true
                            end
                        elseif cname == "GA_MainGameState_SuggestChangeRules_C" then
                            local wc = safe_prop(ga_chk, self:bp_sym("rule_wb_choise_prop", "WB_Choise"), nil)
                            local ok_wv, wvis = false, false
                            if is_valid(wc) then ok_wv, wvis = safe_call(wc, "IsVisible") end
                            if is_valid(wc) and ((not ok_wv) or wvis == true) then
                                choise_prompt_visible = true
                            end
                        end
                    end
                end
            end
            for _, ga in ipairs(all_gas) do
                if is_valid(ga) and safe_prop(ga, "bIsActive", false) == true then
                    local ok_fn, gname = pcall(function() return ga:GetClass():GetFName():ToString() end)
                    gname = (ok_fn and type(gname) == "string") and gname or ""
                    if (not settlement_busy) and (not choise_prompt_visible) and gname == "GA_MainGameState_SelectTrickCard_C" and unconsumed_cnt >= 2 then
                        if (self.trick_effect_busy_until or 0.0) > now
                            or (self.trick_ends_player_turn_until or 0.0) > now
                            or self:is_trick_target_ability_active() then
                            return
                        end
                        if not self:are_glasses_settled(now) then
                            return
                        end
                        self.active_abilities.select_trick_card = ga
                        self.settlement_since_clock = 0.0
                        local peek_blocked_wd, peek_block_reason_wd = self:is_peek_blocked_by_rule_turn(nil)
                        if self.ipc and self.ipc:is_goddess_can_peek()
                            and self.ipc:is_seat_mcp_active("goddess")
                            and (not peek_blocked_wd)
                            and (not self.shuffle_window_offered_this_turn)
                            and (not self.player_used_trick_this_turn)
                            and (not self.goddess_peeked_this_turn or not self.goddess_peeked_this_turn.shuffle)
                            and (not self.goddess_optional_window or not self.goddess_optional_window.open) then
                            local win_id = self:open_goddess_shuffle_window()
                            local cfg_hold = self.ipc:get_shuffle_window_hold_seconds()
                            local max_hold_s = (cfg_hold and cfg_hold > 0.01) and cfg_hold or 45.0
                            self.pending_shuffle_release_fn = function()
                                if self.goddess_hold ~= nil or self.phase ~= "round_settlement" then
                                    return
                                end
                                if not is_valid(self.active_abilities.select_trick_card) then
                                    return
                                end
                                self:set_phase("player_turn", { force_new_decision = true })
                            end
                            self.pending_shuffle_release_win_id = win_id
                            self.pending_shuffle_release_deadline = os.clock() + max_hold_s
                            self:log("[Watchdog] Recovered stuck round_settlement -> goddess_shuffle_window (holding player_turn)!")
                            return
                        end
                        self:set_phase("player_turn", { force_new_decision = true })
                        self:log("[Watchdog] Recovered stuck round_settlement -> player_turn from settled SelectTrickCard_C!")
                        return
                    elseif (not settlement_busy) and (not choise_prompt_visible) and gname == "GA_MainGameState_SelectGlassPlayer_C" and glass_cnt >= 1 then
                        if self.skip_player_glass_active then
                            return
                        end
                        self.active_abilities.select_glass_player = ga
                        self.settlement_since_clock = 0.0
                        self:set_phase("player_select_glass", { force_new_decision = true })
                        self:log("[Watchdog] Recovered stuck round_settlement -> player_select_glass from active SelectGlassPlayer_C!")
                        return
                    elseif gname == "GA_MainGameState_ChoiseSkillItem_C" then
                        self.active_abilities.choose_skill_item = ga
                        self.settlement_since_clock = 0.0
                        self:set_phase("player_choose_skill_item", { force_new_decision = true })
                        self:log("[Watchdog] Recovered stuck round_settlement -> player_choose_skill_item from active ChoiseSkillItem_C!")
                        return
                    elseif gname == "GA_MainGameState_PlayDrinkToBoard_C" and self.ipc:is_seat_mcp_active("player") then
                        local wc = safe_prop(ga, "WB Choise", nil)
                        local ok_wv, wvis = false, false
                        if is_valid(wc) then ok_wv, wvis = safe_call(wc, "IsVisible") end
                        if is_valid(wc) and ok_wv and wvis == true then
                            self.active_abilities.play_drink_to_board = ga
                            self.settlement_since_clock = 0.0
                            local mg = safe_find_first("BCS_MainGameSubsystem")
                            if is_valid(mg) then
                                self.dealt_drinks = self.reader:read_dealt_drinks(mg, nil)
                            end
                            self:set_phase("player_choose_drinks", { force_new_decision = true })
                            self:log("[Watchdog] Recovered round_settlement -> player_choose_drinks from active PlayDrinkToBoard_C!")
                            return
                        end
                    elseif gname == "GA_MainGameState_SuggestChangeRules_C" then
                        local wc = safe_prop(ga, self:bp_sym("rule_wb_choise_prop", "WB_Choise"), nil)
                        local ok_wv, wvis = false, false
                        if is_valid(wc) then ok_wv, wvis = safe_call(wc, "IsVisible") end
                        if is_valid(wc) and ((not ok_wv) or wvis == true) then
                            self.active_abilities.suggest_change_rules = ga
                            self.settlement_since_clock = 0.0
                            self:set_phase("player_respond_rule", { force_new_decision = true })
                            self:log("[Watchdog] Recovered stuck round_settlement -> player_respond_rule from active SuggestChangeRules_C!")
                            return
                        end
                    end
                end
            end
        end
    else
        self.settlement_since_clock = 0.0
    end

    -- 0b. Zero-ExecuteWithDelay rule-reroll detector: while in player_respond_rule,
    -- if LastSuggestedFamSkill changes (e.g. after SuggestChangeRules:Change()), automatically
    -- mint a fresh decision_id on the next 0.35s sweep even if an ExecuteWithDelay callback dropped!
    if self.phase == "player_respond_rule" then
        local mg = safe_find_first("BCS_MainGameSubsystem")
        local cur_rule = is_valid(mg) and safe_prop(mg, "LastSuggestedFamSkill", nil) or nil
        if is_valid(cur_rule) then
            if is_valid(self.last_seen_suggested_rule) and not same_uobj(cur_rule, self.last_seen_suggested_rule) then
                self.last_seen_suggested_rule = cur_rule
                local new_id = self:set_phase("player_respond_rule", { force_new_decision = true })
                self:log("[Watchdog] Detected LastSuggestedFamSkill reroll; minted decision_id=" .. tostring(new_id))
            elseif not is_valid(self.last_seen_suggested_rule) then
                self.last_seen_suggested_rule = cur_rule
            end
        end
    else
        self.last_seen_suggested_rule = nil
    end

    -- 1. Pure Battle Mode guard against stray 3D Bar Exploration mode (safe for both human & AI Pure Battle)
    if pure_on then
        local search_sub = safe_find_first("BCS_SearchModeSubsystem")
        if is_valid(search_sub) then
            local ok_s, in_search = safe_call(search_sub, "IsInGamePhase")
            if ok_s and in_search == true then
                self:schedule_pure_battle_rematch("search_mode_sweeper", 250, search_sub)
                return
            end
        end
    end

    -- STRICT HUMAN-PLAY GATE:
    -- - Human Player (not ff_on and not player_ai): STOP HERE — zero interference!
    -- - Authentic 1x AI Player (not ff_on and player_ai): NO SetFastForward, NO RequestSkip, NO SoulResult/GameOver skip;
    --   ONLY gently advance blocking click-to-continue UI prompts (deal preview, hand-overflow, coinflip, finished-voice dialogue)
    --   after natural human-paced pauses so 1x live AI recordings never stall!
    -- - Fast-Forward AI Arena (ff_on): full turbo cutscene fast-forward & auto-skip.
    local player_ai = self.ipc and self.ipc:is_seat_mcp_active("player") or false
    if (not ff_on) and (not player_ai) then
        self.deal_choise_first_seen_clock = 0.0
        self.overflow_first_seen_clock = 0.0
        self.dlg_wait_first_seen_clock = 0.0
        self.coinflip_first_seen_clock = 0.0
        return
    end

    -- 2. Fast-forward running ChobiScript cutscene instances (FAST-FORWARD ONLY!)
    if ff_on then
        local script_sub = safe_find_first("CBS_ScriptSubsystem")
        if is_valid(script_sub) then
            local ok_i, insts = safe_call(script_sub, "GetRunningInstances")
            if ok_i and insts ~= nil then
                for _, inst in ipairs(safe_tarray(insts)) do
                    if is_valid(inst) then
                        safe_call(inst, "SetFastForward", true)
                    end
                end
            end
        end
    end

    -- 3. Advance dialogue WaitNext cutscenes
    --    - ff_on: immediate reveal + OnNext
    --    - 1x player_ai: wait until voice finishes + 1.2s natural reading pause, never cutting audio!
    local dlg_sub = safe_find_first("BCS_DialogueSubsystem")
    if is_valid(dlg_sub) then
        local ok_w, waiting = safe_call(dlg_sub, "IsWaitingForNext")
        if ok_w and waiting == true then
            if ff_on then
                local ok_id, req_id = safe_call(dlg_sub, "GetDialogueRequestId")
                if ok_id and type(req_id) == "number" then
                    safe_call(dlg_sub, "RequestCompleteDialogueTextReveal", math.floor(req_id))
                end
                local pc = get_player_controller_safe()
                if is_valid(pc) then
                    safe_call(pc, "OnNext")
                end
            else
                local voice_playing = false
                local cur_voice = safe_prop(dlg_sub, "CurrentDialogueVoice", nil)
                if is_valid(cur_voice) then
                    local ok_p, is_p = safe_call(cur_voice, "IsPlaying")
                    if ok_p and is_p == true then
                        voice_playing = true
                    end
                end
                if voice_playing then
                    self.dlg_wait_first_seen_clock = 0.0
                else
                    if (self.dlg_wait_first_seen_clock or 0.0) <= 0.0 then
                        self.dlg_wait_first_seen_clock = now
                    elseif (now - self.dlg_wait_first_seen_clock) >= 1.2 then
                        local pc = get_player_controller_safe()
                        if is_valid(pc) then
                            safe_call(pc, "OnNext")
                            self.dlg_wait_first_seen_clock = 0.0
                        end
                    end
                end
            end
        else
            self.dlg_wait_first_seen_clock = 0.0
        end
    else
        self.dlg_wait_first_seen_clock = 0.0
    end

    -- 4. Auto-skip any available SkipButton (FAST-FORWARD ONLY!)
    if ff_on and self.active_seat == nil
        and (self.trick_effect_busy_until or 0.0) <= now
        and (not self:is_trick_target_ability_active()) then
        for _, btn in ipairs(safe_find_all("BCS_SkipButton")) do
            local ok_av, avail = safe_call(btn, "IsSkipAvailable")
            if ok_av and avail == true then
                safe_call(btn, "RequestSkip", make_fname_safe("PureBattle"))
            end
        end
    end

    -- 5. Auto-confirm SoulResult settlement screen (FAST-FORWARD ONLY — keep victory/defeat intact at 1x!)
    if ff_on then
        for _, sw in ipairs(safe_find_all("BCS_SoulResultWidget")) do
            local ok_v, vis = safe_call(sw, "IsVisible")
            if (not ok_v) or vis == true then
                safe_call(sw, "Confirm")
            end
        end
    end

    -- 6. Auto-skip GameOver growth screen & trigger rematch (FAST-FORWARD ONLY!)
    if ff_on then
        for _, gw in ipairs(safe_find_all("WB_GameOver_C")) do
            local ok_v, vis = safe_call(gw, "IsVisible")
            if (not ok_v) or vis == true then
                safe_call(gw, "SkipGrowth")
                self:schedule_pure_battle_rematch("gameover_widget_sweeper", 400)
            end
        end
    end

    -- 7. Auto-click lingering CoinFlip widget (skip when 0008 ChangeDrinkByCoinflip manages its own timed Button_24 + OnNext)
    if not self:is_trick_target_ability_active() then
        local cf_found = nil
        for _, cf in ipairs(safe_find_all("WB_CoinFlip_C")) do
            local ok_v, vis = safe_call(cf, "IsVisible")
            if (not ok_v) or vis == true then
                cf_found = cf
                break
            end
        end
        if is_valid(cf_found) then
            local cf_wait = ff_on and 0.0 or 1.5
            if (self.coinflip_first_seen_clock or 0.0) <= 0.0 then
                self.coinflip_first_seen_clock = now
            elseif (now - self.coinflip_first_seen_clock) >= cf_wait then
                safe_call(cf_found, "BndEvt__WB_CoinFlip_Button_24_K2Node_ComponentBoundEvent_0_OnButtonPressedEvent__DelegateSignature")
                self.coinflip_first_seen_clock = 0.0
            end
        else
            self.coinflip_first_seen_clock = 0.0
        end
    end

    -- 8. Auto-confirm deal-preview WB_Choise_C ONLY under fast_forward when Player is NOT AI-controlled!
    -- When Player seat is claimed by MCP AI, Player controls confirm/reroll directly via respond_drink_deal().
    if ff_on and (not player_ai) and self.active_seat == nil and self.phase ~= "player_respond_rule" and self.phase ~= "player_choose_drinks" then
        local target_choise = nil
        local pdb = self.active_abilities.play_drink_to_board
        if is_valid(pdb) and safe_prop(pdb, "bIsActive", true) == true then
            local direct_w = safe_prop(pdb, "WB Choise", nil)
            if is_valid(direct_w) then
                local ok_v, vis = safe_call(direct_w, "IsVisible")
                if ok_v and vis == true then
                    target_choise = direct_w
                end
            end
        end
        if is_valid(target_choise) then
            local deal_wait = ff_on and 0.8 or 2.2
            if self.deal_choise_first_seen_clock <= 0 then
                self.deal_choise_first_seen_clock = now
            elseif (now - self.deal_choise_first_seen_clock) >= deal_wait and (now - self.last_deal_accept_clock) >= 3.0 then
                if click_wb_choise(target_choise, true) then
                    self.last_deal_accept_clock = now
                    self.deal_choise_first_seen_clock = 0.0
                    self:log("[PureBattle] Sweeper auto-confirmed deal-preview WB_Choise_C (free Accept side).")
                end
            end
        else
            self.deal_choise_first_seen_clock = 0.0
        end
    else
        self.deal_choise_first_seen_clock = 0.0
    end

    -- 9. Hand-Overflow Discard prompt ("超出手牌上限" / "弃牌 (0/N)") is handled by
    --    action_executor:tick_hand_overflow() (driven from main.lua), which publishes a `player_discard`
    --    decision to an MCP-controlled Player or auto-discards by priority under fast_forward.
end

-- ============================================================================
-- Hand-Overflow Discard ("超出手牌上限" / "弃牌 (0/N)" on WB_MainGame_BeforeStart_V2_C)
-- ============================================================================
-- Reflection (docs/reflection/headers/Bacchus.hpp + WB_MainGame_BeforeStart_V2.hpp):
--   UWB_MainGame_BeforeStart_V2_C : UBCS_HandCardsWidget
--     WidgetSwitcher (active page holds UWB_MainGame_SkillCard_C cards, each with `SkillData`),
--     OnSelected_Event(card), WB_ChoiseHandItem_Right OnPressedRight delegate (= "弃牌" confirm),
--     bDiscardMode, DiscardSelection (UBCS_HandDiscardSelection: AvailableItems / SelectedItems /
--     GetSelectedCount / GetRequiredCount / CanConfirm / IsSelected), HandleDiscardCardSelected, ConfirmDiscard.
--   UBCS_PlayerProgressSubsystem: GetCurrentSkillItems (hand order == player.hand[].index),
--     GetHandLimit, GetHandOverflowCount, DiscardCurrentSkillItems (discards FROM CurrentSkillItems,
--     so the freshly drawn card is already part of GetCurrentSkillItems while the prompt is open).
-- Hand index -> widget mapping is done by matching card.SkillData against the hand data asset
-- (NOT by child position); duplicate copies share one data asset, so any unused copy is equivalent.

-- Fallback auto-discard priority (data-driven; LOWER score = discarded FIRST). Keyed by
-- UBCS_SkillItemDataAsset.SkillItemID. Used only when nobody decides: no MCP client holds the
-- Player seat (fast_forward arena) or the MCP Player's `player_discard` decision timed out.
--   * 烂醉 Bad Buzz (0201-0204): harmful passive -> dumped first, but ONLY if the discard widget lists
--     it in DiscardSelection.AvailableItems (passives are never offered when that list is unreadable).
--   * 查验 Check (0001): most common draw (weight 70) -> spare copies go first among actives.
--   * Low-impact / self-harming cards next (冷静 permanently lowers max_alcohol).
--   * Big swings are kept longest: 双杯双饮, 恶魔的祝福, 碎杯破局, 呕吐之吻.
--   * 恶魔之肝 Demon's Liver (0101-0104): beneficial passive -> last resort.
-- Unknown IDs score DISCARD_PRIORITY_DEFAULT. Ties -> newest card (highest hand index) first.
-- Keep in sync with mcp_server/mock_game.py `_DISCARD_PRIORITY`.
local DISCARD_PRIORITY = {
    [201] = 0, [202] = 0, [203] = 0, [204] = 0, -- 烂醉 Bad Buzz (passive, negative)
    [3]   = 20, -- 冷静 Cool Off
    [10]  = 30, -- 重置一饮 Resetting Shot
    [7]   = 35, -- 兴奋剂 Doping
    [1]   = 40, -- 查验 Check (first copy; extra copies use DISCARD_PRIORITY_DUPLICATE_CHECK)
    [8]   = 50, -- 天堂地狱 Heaven or Hell
    [5]   = 60, -- 错乱之钟 Bell of Confusion
    [2]   = 70, -- 双杯双饮 Double-Fist
    [4]   = 80, -- 恶魔的祝福 Demon's Blessing
    [6]   = 85, -- 碎杯破局 Breakthrough
    [9]   = 90, -- 呕吐之吻 Pukey Kiss
    [101] = 95, [102] = 95, [103] = 95, [104] = 95, -- 恶魔之肝 Demon's Liver (passive, beneficial)
}
local DISCARD_PRIORITY_DUPLICATE_CHECK = 10
local DISCARD_PRIORITY_DEFAULT = 45
action_executor.DISCARD_PRIORITY = DISCARD_PRIORITY

local OVERFLOW_CONFIRM_FN = "BndEvt__WB_MainGame_BeforeStart_V2_WB_ChoiseHandItem_Right_K2Node_ComponentBoundEvent_1_OnPressedRight__DelegateSignature"

local function skill_item_numeric_id(asset)
    local raw = tonumber(safe_prop(asset, "SkillItemID", nil))
    if raw ~= nil then
        return math.floor(raw)
    end
    local ok_n, nm = pcall(function() return asset:GetFName():ToString() end)
    if ok_n and type(nm) == "string" then
        local digits = nm:match("(%d+)$")
        if digits then
            return tonumber(digits)
        end
    end
    return nil
end

local function is_passive_skill_item(asset, sid)
    if sid ~= nil and ((sid >= 101 and sid <= 104) or (sid >= 201 and sid <= 204)) then
        return true
    end
    return safe_prop(asset, "bAutoRemove", false) == true or safe_prop(asset, "bCanSelect", true) == false
end

local function unwrap_skill_asset(item)
    if not is_valid(item) then
        return nil
    end
    local a = safe_prop(item, "SkillItemData", nil)
    if is_valid(a) then
        return a
    end
    return item
end

local function read_int_call(obj, fn_name)
    if not is_valid(obj) then
        return nil
    end
    local ok, v = safe_call(obj, fn_name)
    if ok and type(v) == "number" then
        return math.floor(v)
    end
    return nil
end

--- True when `bs` (WB_MainGame_BeforeStart_V2_C) currently shows the hand-overflow discard prompt.
--- Detection is unchanged from the live-verified sweeper: draw-card mode + visible "弃牌" right button.
function action_executor:is_overflow_widget_active(bs)
    if not is_valid(bs) or safe_prop(bs, "Is Draw Card", false) ~= true then
        return false
    end
    local ok_v, vis = safe_call(bs, "IsVisible")
    if ok_v and vis ~= true then
        return false
    end
    local rh = safe_prop(bs, "WB_ChoiseHandItem_Right", nil)
    if not is_valid(rh) then
        return false
    end
    local ok_rv, rvis = safe_call(rh, "IsVisible")
    return (not ok_rv) or rvis == true
end

function action_executor:find_overflow_widget()
    local dc = self.active_abilities and self.active_abilities.draw_card or nil
    if is_valid(dc) then
        local w = safe_prop(dc, "WB Cards", nil)
        if self:is_overflow_widget_active(w) then
            return w
        end
    end
    for _, w in ipairs(safe_find_all("WB_MainGame_BeforeStart_V2_C")) do
        if self:is_overflow_widget_active(w) then
            return w
        end
    end
    return nil
end

function action_executor:set_overflow_input_widget(widget)
    if same_uobj(self.overflow_input_widget, widget) then
        return
    end
    if self.overflow_input_widget ~= nil then
        safe_call(self.overflow_input_widget, "SetIsEnabled", true)
        self.overflow_input_widget = nil
    end
    local ok, enabled = safe_call(widget, "GetIsEnabled")
    if ok and enabled and safe_call(widget, "SetIsEnabled", false) then
        self.overflow_input_widget = widget
    end
end

function action_executor:begin_overflow_decision(ctx, resume_phase)
    self.discard_resume_phase = resume_phase
    self.discard_ctx = self:export_discard_ctx(ctx)
    self:set_phase("player_discard", { force_new_decision = true })
    if ctx.mod_count > 0 then
        local hand = self.active_abilities.select_trick_card
        self:set_overflow_input_widget(ctx.widget or safe_prop(hand, "WB Cards", nil))
    end
    local ev_data = { phase = "player_discard", required_count = ctx.required }
    if ctx.hand_limit ~= nil then
        ev_data.hand_limit = ctx.hand_limit
    end
    self.ipc:push_event(
        "hand_overflow",
        "player",
        string.format("Hand exceeds the limit: choose %d card(s) to discard.", ctx.required),
        ev_data,
        "player"
    )
    self:log(string.format(
        "[HandOverflow] Published player_discard (required=%d, hand=%d, limit=%s, valid=[%s]).",
        ctx.required,
        #ctx.hand_assets + ctx.mod_count,
        tostring(ctx.hand_limit),
        table.concat(ctx.valid_indices, ",")
    ))
    return self.decision_id
end

function action_executor:publish_player_input(phase, after_discard)
    self:set_phase(phase, { force_new_decision = true, after_discard = after_discard })
    if self.phase ~= phase then return end
    local summary = phase == "player_turn" and "Player turn started (trick card or glass selection)."
        or "Player must select a glass."
    self.ipc:push_event("phase_changed", "player", summary, { phase = phase }, "public")
end

function action_executor:finish_overflow_decision()
    if self.phase ~= "player_discard" then return end
    local resume = self.discard_resume_phase
    if resume == "player_turn" or resume == "player_select_glass" then
        self:publish_player_input(resume, true)
    else
        self:set_phase(resume or "round_settlement", { force_new_decision = true })
    end
end

--- Read hand assets (GetCurrentSkillItems order), required discard count, hand limit, and which
--- hand indices the discard widget accepts.
function action_executor:read_discard_context(bs)
    local ctx = {
        widget = bs,
        hand_assets = {},
        mod_count = #self.directives.mod_hand,
        required = 0,
        hand_limit = nil,
        valid_indices = {},
        selection = nil,
    }
    local prog = safe_find_first("BCS_PlayerProgressSubsystem")
    ctx.progress = prog
    local overflow_count = nil
    if is_valid(prog) then
        local items = self.reader:read_native_hand_items(prog) or {}
        for _, it in ipairs(items) do
            local a = unwrap_skill_asset(it)
            if a ~= nil then
                ctx.hand_assets[#ctx.hand_assets + 1] = a
            end
        end
        local hl = read_int_call(prog, "GetHandLimit")
        if hl ~= nil and hl > 0 then
            ctx.hand_limit = hl
        end
        if is_valid(bs) then
            overflow_count = read_int_call(prog, "GetHandOverflowCount")
        end
    end

    local sel = is_valid(bs) and safe_prop(bs, "DiscardSelection", nil) or nil
    if is_valid(sel) then
        ctx.selection = sel
    end
    local sel_required = read_int_call(ctx.selection, "GetRequiredCount")

    -- The native widget owns its required count. Each mod card occupies an additional slot.
    local hand_n = #ctx.hand_assets
    if is_valid(bs) then
        ctx.native_required = (sel_required and sel_required > 0 and sel_required)
            or (overflow_count and overflow_count > 0 and overflow_count)
            or math.max(1, hand_n - (ctx.hand_limit or hand_n))
        ctx.required = ctx.native_required + ctx.mod_count
    elseif ctx.mod_count > 0 and ctx.hand_limit ~= nil then
        ctx.required = math.max(0, hand_n + ctx.mod_count - ctx.hand_limit)
    end
    if ctx.required == 0 then
        return ctx
    end

    -- Which hand cards may be discarded? Authoritative when DiscardSelection.AvailableItems is readable;
    -- otherwise every active card (passive 恶魔之肝 / 烂醉 are excluded since we cannot confirm the widget
    -- lets them be selected).
    local available = {}
    if ctx.selection ~= nil then
        available = safe_tarray(safe_prop(ctx.selection, "AvailableItems", nil))
    end
    ctx.available_items = available
    for i, a in ipairs(ctx.hand_assets) do
        local ok_idx = false
        if #available > 0 then
            for _, av in ipairs(available) do
                if same_uobj(av, a) then
                    ok_idx = true
                    break
                end
            end
        else
            ok_idx = not is_passive_skill_item(a, skill_item_numeric_id(a))
        end
        if ok_idx then
            ctx.valid_indices[#ctx.valid_indices + 1] = i - 1
        end
    end
    for i = 1, ctx.mod_count do
        ctx.valid_indices[#ctx.valid_indices + 1] = hand_n + i - 1
    end
    -- Never deadlock: if filtering left fewer candidates than required, offer the whole hand.
    if #ctx.valid_indices < ctx.required then
        ctx.valid_indices = {}
        for i = 1, hand_n + ctx.mod_count do
            ctx.valid_indices[#ctx.valid_indices + 1] = i - 1
        end
    end
    return ctx
end

--- Plain-table view of a discard context for state_reader (no UObject handles).
function action_executor:export_discard_ctx(ctx)
    local out = { required_count = ctx.required, hand_limit = ctx.hand_limit, valid_indices = {} }
    for i, v in ipairs(ctx.valid_indices) do
        out.valid_indices[i] = v
    end
    return out
end

--- All candidate card widgets of the overflow prompt: active WidgetSwitcher page first, then other pages.
local function collect_overflow_card_widgets(bs)
    local cards = {}
    local function add_from_panel(panel)
        if not is_valid(panel) then
            return
        end
        local ok_cc, cc = safe_call(panel, "GetChildrenCount")
        if not ok_cc or type(cc) ~= "number" then
            return
        end
        for ci = 0, math.floor(cc) - 1 do
            local ok_c, child = safe_call(panel, "GetChildAt", ci)
            if ok_c and is_valid(child) then
                cards[#cards + 1] = child
            end
        end
    end
    local ws = safe_prop(bs, "WidgetSwitcher", nil)
    if not is_valid(ws) then
        return cards, 0
    end
    local ok_aw, active_box = safe_call(ws, "GetActiveWidget")
    if ok_aw and is_valid(active_box) then
        add_from_panel(active_box)
    end
    local active_count = #cards
    local ok_nw, nw = safe_call(ws, "GetNumWidgets")
    if ok_nw and type(nw) == "number" then
        for wi = 0, math.floor(nw) - 1 do
            local ok_p, page = safe_call(ws, "GetWidgetAtIndex", wi)
            if ok_p and is_valid(page) and not (ok_aw and same_uobj(page, active_box)) then
                add_from_panel(page)
            end
        end
    end
    return cards, active_count
end

--- Resolve hand indices to distinct card widgets, matching by SkillData asset (positional fallback
--- only when the active page has exactly one child per hand card and SkillData is unreadable).
function action_executor:resolve_discard_widgets(bs, ctx, hand_indices)
    local cards, active_count = collect_overflow_card_widgets(bs)
    local used = {}
    local out = {}
    for _, hi in ipairs(hand_indices) do
        local asset = ctx.hand_assets[hi + 1]
        local found = nil
        if asset ~= nil then
            for ci, card in ipairs(cards) do
                if not used[ci] and same_uobj(safe_prop(card, "SkillData", nil), asset) then
                    found = ci
                    break
                end
            end
        end
        if found == nil and active_count == #ctx.hand_assets then
            local ci = hi + 1
            if not used[ci] and is_valid(cards[ci]) and not is_valid(safe_prop(cards[ci], "SkillData", nil)) then
                found = ci
            end
        end
        if found == nil then
            return nil, string.format(
                "Could not locate a discard-prompt card widget for hand index %d (%d card widgets scanned).",
                hi,
                #cards
            )
        end
        used[found] = true
        out[#out + 1] = cards[found]
    end
    return out, nil
end

--- Select the native picks in the overflow prompt and press "弃牌". `force_confirm` (fallback path)
--- confirms even when selection read-back is inconclusive so the match never stalls.
function action_executor:confirm_native_overflow(bs, ctx, hand_indices, force_confirm)
    local widgets, werr = self:resolve_discard_widgets(bs, ctx, hand_indices)
    if widgets == nil then
        if not force_confirm then
            return false, "DISCARD_SELECT_FAILED", werr
        end
        self:log("[HandOverflow] " .. tostring(werr) .. " Falling back to leftmost cards.")
        widgets = {}
        local cards = collect_overflow_card_widgets(bs)
        for i = 1, math.min(#hand_indices, #cards) do
            widgets[#widgets + 1] = cards[i]
        end
    end

    local sel = ctx.selection
    local resize_selection = #hand_indices ~= ctx.native_required
    local available = #ctx.available_items > 0 and ctx.available_items or ctx.hand_assets
    if resize_selection and not safe_call(sel, "Init", available, #hand_indices) then
        return false, "DISCARD_SELECT_FAILED", "Failed to update the native discard count."
    end
    local function restore_required_count()
        if resize_selection then
            safe_call(sel, "Init", available, ctx.native_required)
            safe_call(bs, "RefreshDiscardVisuals")
        end
    end
    local function selected_count()
        return read_int_call(sel, "GetSelectedCount")
    end

    -- Clear any stale partial selection (e.g. a previous attempt) by toggling selected cards off.
    local pre = selected_count()
    if pre ~= nil and pre > 0 then
        local cards = collect_overflow_card_widgets(bs)
        for _, card in ipairs(cards) do
            if (selected_count() or 0) <= 0 then
                break
            end
            local sd = safe_prop(card, "SkillData", nil)
            local ok_is, is_sel = false, false
            if is_valid(sd) then
                ok_is, is_sel = safe_call(sel, "IsSelected", sd)
            end
            if ok_is and is_sel == true then
                safe_call(bs, "OnSelected_Event", card)
            end
        end
    end

    for _, card in ipairs(widgets) do
        local before = selected_count()
        safe_call(bs, "OnSelected_Event", card)
        local after = selected_count()
        if before ~= nil and after ~= nil and after <= before then
            -- Blueprint routing did not register the pick; try the C++ discard handler directly.
            safe_call(bs, "HandleDiscardCardSelected", card)
        end
    end

    local final_count = selected_count()
    local ok_cc, can_confirm = false, nil
    if sel ~= nil then
        ok_cc, can_confirm = safe_call(sel, "CanConfirm")
    end
    local mismatch = (final_count ~= nil and final_count ~= #hand_indices)
        or (ok_cc and can_confirm == false)
    if mismatch and not force_confirm then
        restore_required_count()
        return false, "DISCARD_SELECT_FAILED", string.format(
            "Discard selection read-back mismatch (selected=%s, expected=%d, can_confirm=%s); not confirmed.",
            tostring(final_count),
            #hand_indices,
            tostring(can_confirm)
        )
    end

    local fired = self:commit_native_discard(ctx, hand_indices, bs)
    if not fired then
        restore_required_count()
        return false, "EXECUTION_FAILED", "Failed to press the hand-overflow discard confirm button."
    end
    return true
end

-- Both native discard paths check GetHandOverflowCount independently of the widget.
-- Reserve the slot occupied by a retained hypnosis card only during that synchronous call.
function action_executor:commit_native_discard(ctx, picks, bs)
    local prog = ctx and ctx.progress
    if not is_valid(prog) then
        return false
    end
    local reserve = #picks - (ctx.native_required or 0)
    local base = nil
    if reserve > 0 then
        local raw_base = safe_prop(prog, "BaseHandLimit", nil)
        if type(raw_base) == "number" then
            base = raw_base
            pcall(function() prog.BaseHandLimit = base - reserve end)
        end
    end
    local ok_call, fired = pcall(function()
        if is_valid(bs) then
            local f = safe_call(bs, OVERFLOW_CONFIRM_FN)
            if not f then f = safe_call(bs, "ConfirmDiscard") end
            return f
        else
            return safe_call(prog, "DiscardCurrentSkillItems", picks)
        end
    end)
    if base ~= nil and is_valid(prog) then
        pcall(function() prog.BaseHandLimit = base end)
    end
    if not ok_call then
        self:log("[HandOverflow] commit_native_discard error isolated: " .. tostring(fired))
        return false
    end
    if base ~= nil and is_valid(prog) then
        local remaining = self.reader:read_native_hand_items(prog)
        if not remaining or #remaining ~= #ctx.hand_assets - #picks then
            self:log("[HandOverflow] Native hand did not shrink by the chosen count; keeping discard open.")
            return false
        end
        if not is_valid(bs) then
            local hand = safe_prop(self.active_abilities.select_trick_card, "WB Cards", nil)
            if is_valid(hand) then safe_call(hand, "SyncHandCards", remaining) end
        end
    end
    return fired
end

function action_executor:apply_overflow_discard(bs, ctx, hand_indices, source, force_confirm)
    local names, native_indices, native_assets, mod_indices = {}, {}, {}, {}
    for _, hi in ipairs(hand_indices) do
        local asset = ctx.hand_assets[hi + 1]
        if asset ~= nil then
            native_indices[#native_indices + 1] = hi
            native_assets[#native_assets + 1] = asset
            names[#names + 1] = state_reader.safe_text(
                safe_prop(asset, "ItemName", nil), tostring(skill_item_numeric_id(asset))
            )
        else
            mod_indices[#mod_indices + 1] = hi - #ctx.hand_assets + 1
            names[#names + 1] = directives_mod.HYPNOSIS_NAME
        end
    end
    if is_valid(bs) then
        local ok, code, message = self:confirm_native_overflow(bs, ctx, native_indices, force_confirm and ctx.mod_count == 0)
        if not ok then
            return false, code, message
        end
        self.overflow_confirmed_widget = bs
    elseif #native_assets > 0 then
        if not self:commit_native_discard(ctx, native_assets, nil) then
            return false, "EXECUTION_FAILED", "Failed to discard the selected native hand cards."
        end
    end
    table.sort(mod_indices, function(a, b) return a > b end)
    for _, index in ipairs(mod_indices) do
        table.remove(self.directives.mod_hand, index)
    end

    local now = os.clock()
    self.last_overflow_discard_clock = now
    self.overflow_first_seen_clock = 0.0
    if self.ipc then
        self.ipc:push_event(
            "hand_overflow_discarded",
            "player",
            string.format("Darling discarded %d card(s) to the hand limit.", #hand_indices),
            { count = #hand_indices },
            "public"
        )
        self.ipc:push_event(
            "hand_overflow_discarded_cards",
            "player",
            "Discarded: " .. table.concat(names, ", "),
            { card_indices = json.array(hand_indices), card_names = json.array(names), source = tostring(source) },
            "player"
        )
    end
    self:finish_overflow_decision()
    self:log(string.format(
        "[HandOverflow] Discarded %d card(s) [%s] (indices=%s, source=%s).",
        #hand_indices,
        table.concat(names, ", "),
        table.concat(hand_indices, ","),
        tostring(source)
    ))
    return true, nil, string.format("Discarded %d card(s): %s", #hand_indices, table.concat(names, ", "))
end

--- Pick `ctx.required` hand indices by DISCARD_PRIORITY (lowest score first, ties -> highest index).
function action_executor:pick_fallback_discards(ctx)
    local function score_list(indices)
        local seen_check = 0
        local scored = {}
        for _, hi in ipairs(indices) do
            local a = ctx.hand_assets[hi + 1]
            local sid = (a ~= nil) and skill_item_numeric_id(a) or nil
            local score = (sid ~= nil and DISCARD_PRIORITY[sid]) or DISCARD_PRIORITY_DEFAULT
            if sid == 1 then
                if seen_check >= 1 then
                    score = DISCARD_PRIORITY_DUPLICATE_CHECK
                end
                seen_check = seen_check + 1
            end
            scored[#scored + 1] = { idx = hi, score = score }
        end
        table.sort(scored, function(x, y)
            if x.score ~= y.score then
                return x.score < y.score
            end
            return x.idx > y.idx
        end)
        return scored
    end
    local picks = {}
    local taken = {}
    for _, e in ipairs(score_list(ctx.valid_indices)) do
        if #picks >= ctx.required then
            break
        end
        picks[#picks + 1] = e.idx
        taken[e.idx] = true
    end
    if #picks < ctx.required then
        local all = {}
        for i = 1, #ctx.hand_assets + ctx.mod_count do
            all[#all + 1] = i - 1
        end
        for _, e in ipairs(score_list(all)) do
            if #picks >= ctx.required then
                break
            end
            if not taken[e.idx] then
                picks[#picks + 1] = e.idx
                taken[e.idx] = true
            end
        end
    end
    return picks
end

--- Fallback / fast-forward auto-discard (never stalls the match).
function action_executor:auto_discard_overflow(bs, reason)
    bs = is_valid(bs) and bs or self:find_overflow_widget()
    local ctx = self:read_discard_context(bs)
    if ctx.required == 0 then
        self:finish_overflow_decision()
        return true, nil, "No active hand-overflow prompt (already resolved)."
    end
    local picks = self:pick_fallback_discards(ctx)
    if #picks == 0 and is_valid(bs) then
        safe_call(bs, OVERFLOW_CONFIRM_FN)
        self.last_overflow_discard_clock = os.clock()
        self:finish_overflow_decision()
        return true, nil, "Hand-overflow prompt had no readable cards; pressed confirm."
    end
    if #picks ~= ctx.required then
        return false, "DISCARD_SELECT_FAILED", "Not enough hand cards could be read for overflow discard."
    end
    return self:apply_overflow_discard(bs, ctx, picks, reason or "auto", true)
end

--- Confirm combined or native hand overflow for the current Player decision.
function action_executor:execute_discard_cards(card_indices, source)
    if self.phase ~= "player_discard" then
        return false, "STALE_DECISION", "No hand-overflow discard is pending (phase=" .. tostring(self.phase) .. ")."
    end
    if type(card_indices) ~= "table" then
        return false, "INVALID_ARGUMENT", "card_indices must be a list of hand indices."
    end
    local bs = self:find_overflow_widget()
    local ctx = self:read_discard_context(bs)
    if ctx.required == 0 then
        self:finish_overflow_decision()
        return false, "STALE_DECISION", "The hand-overflow discard prompt is no longer open."
    end
    self.discard_ctx = self:export_discard_ctx(ctx)

    local valid_set = {}
    for _, v in ipairs(ctx.valid_indices) do
        valid_set[v] = true
    end
    local indices = {}
    local seen = {}
    for _, raw in ipairs(card_indices) do
        local v = tonumber(raw)
        if v == nil or v ~= math.floor(v) then
            return false, "INVALID_ARGUMENT", "card_indices must contain integers only (got " .. tostring(raw) .. ")."
        end
        v = math.floor(v)
        if seen[v] then
            return false, "DUPLICATE_CARD_INDEX", string.format("card index %d listed more than once.", v)
        end
        seen[v] = true
        if not valid_set[v] then
            return false, "INVALID_CARD_INDEX", string.format(
                "card index %d is not discardable (valid_card_indices=[%s]).",
                v,
                table.concat(ctx.valid_indices, ",")
            )
        end
        indices[#indices + 1] = v
    end
    if #indices ~= ctx.required then
        return false, "WRONG_DISCARD_COUNT", string.format(
            "Must discard exactly %d card(s); got %d.",
            ctx.required,
            #indices
        )
    end
    return self:apply_overflow_discard(bs, ctx, indices, source or "mcp", false)
end

-- The native draw ability checks its hand limit before EnterDiscardMode.
-- Reserve the hypnosis slot only for that check, never in the saved hand.
function action_executor:reserve_draw_slot()
    if #self.directives.mod_hand == 0 or self.ipc:is_seat_mcp_active("player")
        or self.ipc:is_fast_forward() or self.draw_reservation then return end
    local progress = safe_find_first("BCS_PlayerProgressSubsystem")
    if not is_valid(progress) then return end
    local base = safe_prop(progress, "BaseHandLimit", nil)
    if type(base) ~= "number" then return end
    self.draw_reservation = { progress = progress, base = base }
    pcall(function() progress.BaseHandLimit = base - 1 end)
end

function action_executor:release_draw_slot(expected_res)
    local r = self.draw_reservation
    if not r then return end
    if expected_res ~= nil and r ~= expected_res then return end
    self.draw_reservation = nil
    if is_valid(r.progress) then
        pcall(function() r.progress.BaseHandLimit = r.base end)
    end
end

local function remove_temp_skill_asset(progress, asset)
    if not is_valid(progress) or not is_valid(asset) then
        return false
    end
    local removed = false
    local items = safe_prop(progress, "CurrentSkillItems", nil)
    local list = safe_tarray(items)
    for i = #list, 1, -1 do
        if same_uobj(list[i], asset) then
            local ok_rm = safe_call(progress, "RemoveCurrentSkillItem", asset)
            if not ok_rm and type(items) == "table" then
                pcall(table.remove, items, i)
            end
            removed = true
        end
    end
    return removed
end

function action_executor:cleanup_native_discard(reason)
    local d = self.native_discard
    self.native_discard = nil
    self:invalidate_directive_view()
    if d and (d.injected or d.before ~= nil) and is_valid(d.progress) and is_valid(d.asset) then
        local removed = remove_temp_skill_asset(d.progress, d.asset)
        if removed then
            self:log(string.format("[HandOverflow] Removed interrupted temp hypnosis asset from CurrentSkillItems (reason=%s)", tostring(reason)))
        end
    end
    self:release_draw_slot()
end

function action_executor:bind_native_discard(hand)
    if not self.draw_reservation or self.native_discard then return end
    local res_token = self.draw_reservation
    local progress = res_token.progress
    if not is_valid(progress) or not is_valid(hand) then
        self:release_draw_slot(res_token)
        return
    end
    local cards = self.reader:read_native_hand_items(progress) or {}
    local ok_lim, hand_limit = safe_call(progress, "GetHandLimit")
    local required = (ok_lim and type(hand_limit) == "number") and (#cards - hand_limit) or 0
    local asset = self.ui and type(self.ui.hypnosis_display_asset) == "function" and self.ui:hypnosis_display_asset() or nil
    if required < 1 or not is_valid(asset) then
        self:release_draw_slot(res_token)
        return
    end
    cards[#cards + 1] = asset
    -- SyncHandCards can itself re-enter EnterDiscardMode.
    self.native_discard = { hand = hand, progress = progress, asset = asset, injected = false }
    self:invalidate_directive_view()
    local ok_sync, err_sync = pcall(function()
        hand:SyncHandCards(cards)
        hand.DiscardSelection:Init(cards, required)
        hand:RefreshDiscardVisuals()
    end)
    if not ok_sync then
        self:log("[HandOverflow] bind_native_discard error isolated: " .. tostring(err_sync))
        self:cleanup_native_discard("bind_error")
        return
    end
    -- EnterDiscardMode checks overflow again as it builds the native hand; bind release to THIS reservation!
    self:defer_gt(0, function() self:release_draw_slot(res_token) end)
    self:log("[HandOverflow] Native draw selection: " .. #cards .. " cards, discard " .. required)
end

-- ConfirmDiscard validates its picks against CurrentSkillItems and bakes the selected
-- widgets into the native burn effect. Expose the extra card for that call only.
function action_executor:begin_native_discard(hand)
    local d = self.native_discard
    if not d or not same_uobj(d.hand, hand) or not is_valid(d.progress) or not is_valid(d.asset) then return end
    local ok_cc, can_confirm = pcall(function() return hand.DiscardSelection:CanConfirm() end)
    if not (ok_cc and can_confirm) then return end
    self:release_draw_slot()
    local ok_sel, picked = pcall(function() return hand.DiscardSelection:IsSelected(d.asset) end)
    d.picked = ok_sel and picked == true or false
    d.before = #(self.reader:read_native_hand_items(d.progress) or {})
    local ok_ins, err_ins = pcall(function()
        d.progress.CurrentSkillItems[d.before + 1] = d.asset
        d.injected = true
    end)
    if not ok_ins then
        d.before = nil
        d.injected = false
        self:log("[HandOverflow] begin_native_discard inject failed: " .. tostring(err_ins))
    end
end

function action_executor:end_native_discard(hand)
    local d = self.native_discard
    if not d or not same_uobj(d.hand, hand) or not d.before then return end
    local retained = false
    if is_valid(d.progress) and is_valid(d.asset) then
        retained = remove_temp_skill_asset(d.progress, d.asset)
    end
    d.injected = false
    d.before = nil
    if d.picked and not retained and #self.directives.mod_hand > 0 then
        table.remove(self.directives.mod_hand, 1)
    end
    local held = is_valid(d.progress) and (self.reader:read_native_hand_items(d.progress) or {}) or {}
    local ok_lim, lim = safe_call(d.progress, "GetHandLimit")
    if ok_lim and type(lim) == "number" and #held > lim then
        return
    end
    self:log("[HandOverflow] Native discard complete: hypnosis=" .. tostring(retained) .. " total=" .. #held)
    self.native_discard = nil
    self:invalidate_directive_view()
    self.ipc:mark_dirty()
end

--- Human discard is owned by the native draw widget. Poll only for MCP and fast-forward.
function action_executor:tick_hand_overflow()
    if not self.ipc or self:is_gameplay_presentation_active() then
        return
    end
    local now = os.clock()
    if (now - (self.last_overflow_tick_clock or -100.0)) < 0.3 then
        return
    end
    self.last_overflow_tick_clock = now
    local player_ai = self.ipc:is_seat_mcp_active("player")
    local ff_on = self.ipc:is_fast_forward()
    local combined = #self.directives.mod_hand > 0
    local resuming = self.discard_resume_phase or self.phase
    local at_player_input = (resuming == "player_turn" or resuming == "player_select_glass")
        and not self.directives.pending_effect_choice
        and not self:is_trick_target_ability_active()
    if self.phase ~= "player_discard" and not player_ai and not ff_on then
        self.overflow_first_seen_clock = 0.0
        return
    end

    local bs = self:find_overflow_widget()
    if same_uobj(bs, self.overflow_confirmed_widget) then
        return
    end
    self.overflow_confirmed_widget = nil
    local ctx
    if is_valid(bs) or (combined and at_player_input) then
        ctx = self:read_discard_context(bs)
        if ctx.required == 0 then
            ctx = nil
        end
    end

    if self.phase == "player_discard" then
        if ctx == nil then
            -- Debounce transient visibility flicker (~0.6s) before dropping the open decision.
            if (self.overflow_missing_since or 0.0) <= 0.0 then
                self.overflow_missing_since = now
                return
            elseif (now - self.overflow_missing_since) < 0.6 then
                return
            end
            self.overflow_missing_since = 0.0
            self:log("[HandOverflow] Discard prompt closed outside MCP; leaving player_discard.")
            self.overflow_first_seen_clock = 0.0
            self:finish_overflow_decision()
            return
        end
        self.overflow_missing_since = 0.0
        if player_ai then
            self.discard_ctx = self:export_discard_ctx(ctx)
            if combined then
                local hand = self.active_abilities.select_trick_card
                self:set_overflow_input_widget(bs or safe_prop(hand, "WB Cards", nil))
            end
            return
        end
        self:log("[HandOverflow] Player seat no longer MCP-controlled; releasing player_discard decision.")
        self:finish_overflow_decision()
        self.overflow_first_seen_clock = now
    end

    if ctx == nil or (self.active_seat ~= nil and not (combined and at_player_input))
        or (not player_ai and not ff_on) then
        self.overflow_first_seen_clock = 0.0
        return
    end
    if not combined then
        local overflow_wait = ff_on and 0.8 or 1.5
        if self.overflow_first_seen_clock <= 0 then
            self.overflow_first_seen_clock = now
            return
        end
        if (now - self.overflow_first_seen_clock) < overflow_wait or (now - self.last_overflow_discard_clock) < 1.5 then
            return
        end
    end
    self.overflow_first_seen_clock = 0.0

    if player_ai then
        self:begin_overflow_decision(ctx, self.phase)
        return
    end

    local ok, err_code, msg = self:auto_discard_overflow(bs, "fast_forward_auto")
    if not ok then
        self:log("[HandOverflow] Auto-discard failed: " .. tostring(err_code) .. " " .. tostring(msg))
        self.last_overflow_discard_clock = now
    end
end

return action_executor
