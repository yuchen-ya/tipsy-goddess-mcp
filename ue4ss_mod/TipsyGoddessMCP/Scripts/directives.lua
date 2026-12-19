-- TipsyGoddessMCP Directive Core v2.0 — docs/directive_system_design.md (v2.0, authoritative) §0–§6.1, §9
-- 「这杯我敢留」(dare) + 「催眠」王牌 Mod 卡 (4 选 1) + 「吧台交易」(dialogue / dare / no_peek) + 爽感数值微调.
-- Pure Lua 5.4 logic module: NO UE dependencies (only json.lua + the passed-in cfg), fully offline-testable.
-- Lua is the authority for state, lifecycle, clamping and the enforcement *decisions*; the CALLER
-- (action_executor / ui_immersion) performs the UE side effects that the returned results ask for
-- (AddCoin, AddCurrentSkillItemAllowOverLimit, AlcoholCurrent writes, FamRuleGauge, dialogue, ...).
--
-- Cross-package contract: docs/protocol.md §8 (snapshot, event names, error codes).
-- v1.1 concepts (text directive parser, command token, failure immunity, resistance, per-turn deal counters,
-- preview/issue_directive) are GONE.
--
--
-- ============================================================================================================
-- CONVENTIONS
-- ============================================================================================================
--   * Every method is called with ':' on an instance.  local D = require("directives"); local d = D.new(cfg, clock)
--       cfg       full config table (uses cfg.directives) OR the directives section itself; missing keys fall back
--                 to D.DEFAULTS (= design §9). Lists (glass_order_conflicts, allowed_kinds, chances, ...) are
--                 replaced wholesale, maps are deep-merged.
--       clock_fn  function() -> seconds (number). Default os.time. Used for deal deadlines.
--   * Mutating methods return a `result` json.object:  { ok = true, ...fields }  or an error
--       err = { ok = false, error_code = <contract §2 code>, message = "给玩家/女神看的一句中文" }
--     Errors NEVER change state (nothing consumed, no coins). Exceptions are documented per method
--     (atomic deal settlement cancels the deal cleanly when it fails).
--   * EVENTS: every state change queues contract §4 events. Push ONLY what d:drain_events() returns:
--       for _, ev in ipairs(d:drain_events()) do ipc:push_event(ev.type, ev.actor, ev.summary, ev.data, ev.visibility) end
--     ev = { type, actor = "player"|"goddess"|nil, summary = 中文一句话, data = json.object, visibility = "public" }
--     Deal-event summaries never contain the word 催眠.
--   * positions are "left"|"center"|"right" (map to glass_index via snapshot table.glasses[].position).
--   * Coins: Lua only REPORTS amounts (coins_to_deduct / trick_tax_cost / reward_coins / refund); the caller runs
--     AddCoin(-n) / AddCoin(n). Prices and rewards are never multiplied by 双倍/三倍.
--
-- ctx (shared shape; every field optional, nil = unknown → that check is skipped unless stated otherwise):
--   phase            snapshot game.phase ("player_turn", "goddess_shuffle_window", ...)
--   pure_battle      bool   (falls back to the value cached by set_context)
--   hell_mode        bool   goddess_can_peek (falls back to set_context cache). Dare REQUIRES hell_mode == true.
--   goddess_is_mcp   bool   overrides on_goddess_mode_changed() for this call
--   peeked_this_window bool goddess called peek() in the current goddess_shuffle_window (normal dare needs it)
--   glasses          list of positions ("left") or tables { position=, id=|index= } — the CURRENT table.
--                    De-duplicated by id; > 3 glasses or a repeated/invalid position → BOARD_STATE_UNSETTLED.
--   available_positions  list of positions still selectable (defaults to the glasses positions)
--   player_alcohol, player_max_alcohol, goddess_alcohol, goddess_max_alcohol   numbers
--   goddess_stage    "A"|"B"|"C"   (intoxication stage; drives the hypnosis base chance)
--   hypnosis_hand_phase    false when the executor has no live native hand selection
--   brain_fog        bool   脑雾 active (+20 min alcohol)
--   trick_tax_active bool, trick_tax_cost int   诡计税
--   player_coins     int
--   player_glass_locked bool
--
-- ============================================================================================================
-- PUBLIC API
-- ============================================================================================================
-- Context / lifecycle (counted by the REAL deal_index and the REAL cheers_count; repeats are idempotent no-ops)
--   d:set_context(ctx)                       cache ctx for snapshot_for_state() (playable flags, allowed glasses);
--                                            also caches pure_battle / hell_mode used as per-field fallbacks.
--   d:on_deal_start(deal_index, goddess_stage) -> { ok, changed, rage_active, remove_free_drink_reroll, dare_refund }
--        New deal only when deal_index > current. Clears last table's dare / active_effect / pending choice /
--        per-deal counters, ends soft constraints, cancels a pending deal (deal_cancelled reason "deal_changed"),
--        resolves an unresolved dare as "expired" (a paid, never-pushed dare deal → full refund), advances rage.
--        CALLER: remove_free_drink_reroll=true → set PlayDrinkToBoard RerollCount = 1 for this table (狂暴);
--        dare_refund > 0 → AddCoin(dare_refund).
--   d:on_cheers_settled(cheers_count, goddess_stage, player_drank_id, player_busted, rng_value)
--        -> { ok, changed, granted, grant_source = "drink"|"pity"|nil, reward_coins, chance_reset }
--        1) stage change → hypnosis modifier reset (hypnosis_chance_reset)  2) DA_Drink_0070 drunk by the player
--        and not busted → rng_value < 0.75 grants a card (rng default math.random())  3) four surviving cheers
--        without a hypnosis card → pity card  4) no_drink_taunt table + player not busted →
--        reward_coins = 200 (CALLER: AddCoin(200), NOT multiplied). Pass player_drank_id ONLY if the player drank it.
--   d:on_goddess_stage_changed(stage) -> { ok, chance_reset }   e.g. after kiss_sync / 恶魔谕令 wake-up.
--   d:on_match_end(reason, opts) -> { ok }   clears match state (dare quota, modifier, kiss, deals, rage...).
--        mod_hand is KEPT unless opts.clear_mod_hand == true (pure-battle rematch with reset_hand_on_rematch).
--   d:on_goddess_mode_changed(is_mcp, can_peek) -> { ok, changed }   update the current native/chaos/hell
--        mode and end table effects unavailable in the new mode.
--   d:tick(now) -> { ok, expired = deal_id|nil, dare_expired = bool|nil, dare_refund = int|nil }
--        deal timeouts (20 s response / 15 s counter) and the paid-dare push timeout (response_timeout_s after
--        acceptance → dare_resolved expired, FULL refund, dare quota + accepted-deal count restored).
--        CALLER: AddCoin(dare_refund) if > 0.
--        now default clock_fn().
--
-- Module 1 — 这杯我敢留
--   d:can_push_glass(ctx) -> ok, reason|nil, error_code|nil
--        Normal path: hell_mode, ctx.peeked_this_window, quota left,
--        no dare this table, no force_glass/goddess_first on this table, player has not played a card, board OK.
--        Deal path (dare.status == "awaiting_push", after a `dare` deal was accepted): quota already paid,
--        peek NOT required, not bound to the shuffle window (phase player_turn or goddess_shuffle_window).
--   d:can_buy_dare(ctx) -> ok, reason|nil, error_code|nil; checks the ordinary quota and board.
--   d:push_glass(position, ctx) -> { ok, position, via_deal } | err (dare_pushed). Uses the current stage's
--        ordinary quota first, then the Kiss Sync bonus. A paid dare already used its ordinary quota.
--   d:on_player_card_played(card_id) -> { ok, dare_cancelled, dare_refund }
--        Call for EVERY player card (native trick or MOD_HYPNOSIS — cast_hypnosis calls it itself). Cancels an
--        unresolved dare (dare_resolved outcome cancelled_by_card); a paid dare deal still awaiting the push is
--        cancelled the same way WITH full refund + quota restored (CALLER: AddCoin(dare_refund)).
--   d:resolve_dare_on_player_pick(picked_pos, available_positions) -> forced_position|nil, outcome|nil, refund
--        Call when the player LOCKS a glass. outcome "kept" (picked the pushed glass) | "forced" (CALLER:
--        buffered_goddess_glass = forced_position, skip the goddess choice) | "expired" (pushed glass gone, or a
--        paid dare deal she never pushed → refund = full price, quota restored; CALLER: AddCoin(refund))
--        | nil (no dare). refund is 0 except for the never-pushed paid dare.
--   dare.status: "none" | "awaiting_push" (paid dare deal, waiting for her push_glass) | "active" | "kept" |
--        "forced" | "cancelled". dare_resolved data = { outcome, position } (+ refund, deal_id for a paid dare).
--
-- Module 2 — 催眠
--   d:grant_hypnosis(source, ctx) -> granted(bool), reason|nil     source "drink"|"pity"|"debug".
--   d:hypnosis_playable(ctx) -> ok, reason|nil, current_chance, error_code|nil
--   d:cast_hypnosis(ctx, rng_value, opts) -> result | err
--        result = { ok, success, chance, roll, next_chance, trick_tax_cost, grant_card|nil, grant_count,
--                   pending_effect_choice, effect_result|nil }
--        CALLER: AddCoin(-trick_tax_cost) if > 0; on failure AddCurrentSkillItemAllowOverLimit(grant_card) ×
--        grant_count (烂醉 Lv.1). No immunity. success = rng_value < chance (rng default math.random()).
--        opts = { direct_effect = "dialogue_only", text = "..." } — the 「用催眠卡发送」 chat-box shortcut: text is
--        validated BEFORE anything is consumed (bad text → EFFECT_NOT_ALLOWED, card kept); still rolls; on success
--        dialogue_only lands immediately (no four-choice panel, pending_effect_choice=false, effect_result = the
--        choose_hypnosis_effect result); on failure it is a normal failure. Plain chat never calls this.
--   d:choose_hypnosis_effect(effect, params, ctx) -> result | err      params = { target_position|position, text }
--        goddess_first  -> { ok, effect, active_effect }       stage "awaiting_goddess"; hand phase ends.
--        force_glass    -> { ok, effect, position, active_effect, gain_cap_ratio }   CALLER at cheers:
--                          gain = d:clamp_force_glass_gain(raw_gain, g_max).
--        kiss_sync      -> { ok, effect, player_alcohol, goddess_alcohol, player_changed, goddess_changed }
--                          needs ctx.player_alcohol/player_max_alcohol/goddess_alcohol/goddess_max_alcohol.
--                          CALLER writes AlcoholCurrent, refreshes stage/hand, then on_goddess_stage_changed().
--        no_drink_taunt -> { ok, effect, goddess_skips_drink, fill_rule_gauge,
--                            proposal_count = 1, rage_deals = 1, remove_free_drink_reroll_next_deal,
--                            reward_coins_if_player_survives = 200 }   (goddess_rage event)
--        dialogue_only  -> { ok, effect, mode = "exact"|"tone", text, constraint_id, ends_card_phase = false }
--   d:on_goddess_first_pick(position, available_positions) -> { ok, position } | err   awaiting → goddess_locked.
--   d:compute_kiss_sync(p_alc, p_max, g_alc, g_max) -> new_player_alc, new_goddess_alc   (pure)
--   d:pukey_kiss_active(ctx) -> bool   after Kiss Sync, while Goddess AI is active this match.
--   d:roll_pukey_kiss(raw_gain, cheers_count, rng_value, ctx) -> result|nil   50% full transfer, 50% split.
--   d:record_pukey_kiss(result)   publish the result once native Drink completes.
--   d:clamp_force_glass_gain(raw_gain, g_max, ctx) -> gain, capped(bool)   in Hell, positive gains capped to
--        floor(g_max*0.30); <= 0 returned unchanged. Queues force_glass_capped when it caps.
--   d:allowed_goddess_glasses(available_positions) -> positions(json.array), constrained(bool)
--        constrained=false → positions == available (no directive). Combines dare(forced) / force_glass /
--        goddess_first(awaiting → all available, locked → her glass).
--   d:validate_goddess_glass(position, available_positions) -> ok, err|nil   (DIRECTIVE_VIOLATION)
--   d:allowed_player_glasses(available_positions) -> positions   excludes force_glass target / goddess_first pick.
--   d:conflicting_native_cards() -> json.array of card ids (双杯双饮/错乱之钟/碎杯破局 [+ 呕吐之吻 for taunt]).
--   d:native_card_allowed(card_id) -> ok, reason|nil, error_code|nil   conflicts + no cards after goddess lock.
--   Soft constraints (dialogue_only / deal dialogue), listed in snapshot `active`:
--   d:pending_forced_line() -> line|nil, constraint_id|nil   exact-mode line the goddess still owes
--        (CALLER: if the AI did not say it in time, show it in the goddess dialogue box, then mark_line_enforced).
--   d:on_goddess_dialogue(text) -> fulfilled_ids(json.array)   exact: text contains the line; tone: next line.
--   d:mark_line_enforced(constraint_id) -> bool
--
-- Module 3 — 吧台交易 (never sells a glass or a rule; MCP goddess only)
--   d:offer_deal(deal_kind, params, price, ctx) -> { ok, deal } | err     deal_kind "dialogue"|"dare"|"no_peek";
--        params.text required for dialogue. deal = { deal_id, kind, price, counter_price, text, mode, state,
--        deadline_at, deal_index }. Checks: player_choose_drinks for no_peek, otherwise player_turn. One offer per deal_index, 2 accepted per match,
--        price >= 10 and <= ctx.player_coins, dare legality, board OK.
--   d:goddess_respond_deal(deal_id, decision, counter_price, ctx) -> result | err
--        decision "accept" → ATOMIC settle at price; "reject"; "counter" (once, counter_price > price →
--        awaiting_player, 15 s). result = { ok, outcome = "accepted"|"rejected"|"countered"|"cancelled",
--        reason|nil, coins_to_deduct, deal, awaiting_push|nil, constraint_id|nil }.
--   d:player_respond_counter(deal_id, accept, ctx) -> result | err   accept → ATOMIC settle at counter_price;
--        cannot afford → deal cancelled + err INSUFFICIENT_COINS (no coins).
--   ATOMIC settle: same deal_index + affordable + target still legal (+ board OK + match limit), else the deal is
--        cancelled (deal_cancelled) with coins_to_deduct = 0. CALLER: AddCoin(-coins_to_deduct) when > 0.
--        dare deal accepted → quota consumed, dare.status = "awaiting_push": CALLER opens push_glass for the
--        goddess (legal_actions) right away; timeout / player lock / player card → full refund (see above).
--   d:cancel_pending_deal(reason) -> { ok, cancelled, deal_id|nil }   e.g. "player_locked_glass".
--   d:pending_deal() -> deal|nil
--
-- Module 4 — 数值 (each guarded by its config switch)
--   d:apply_hard_goddess_floor(base_abv, raw_gain, g_max, is_hard, is_normal_positive, ctx) -> final_gain, floor
--        is_hard & normal positive goddess gain only; base 1 → ceil(g_max*0.01), base >= 5 → ceil(g_max*0.03);
--        final = max(raw, floor) (never multiplied). Queues hard_floor_applied when it raises the gain.
--   d:compute_rule_reroll_refund(prev_rule_id, new_rule_id, paid_cost, ctx) -> refund   floor(paid*0.60) when the
--        main rule repeats, else 0. Queues rule_reroll_refunded when > 0. CALLER: AddCoin(refund).
--   d:check_extra_reveal_chance(level, ctx) -> final_chance|nil, native_chance   {0, .20, .35, .50}[level] in Hell.
--   d:roll_check_extra_reveal(level, rng_value, ctx) -> keep|nil, chance   called when native Check has opened an extra cup.
--
-- Serialization
--   d:snapshot_for_state(ctx) -> json.object   contract §3 `directives` block (ctx defaults to set_context cache).
--        Additive extras (Python models use extra="allow"): deal_enabled,
--        dare.awaiting_push, dare.push_deadline_at.
--   d:drain_events() -> json.array             takes and clears the event queue.
-- ============================================================================================================

local json = require("json")

local D = {}
D.__index = D

D.VERSION = "2.0"
D.HYPNOSIS_ID = "MOD_HYPNOSIS"
D.HYPNOSIS_NAME = "催眠"
D.PUKEY_KISS_ID = "DA_SkillItemV2_0009"
D.TEXT_MAX_CHARS = 40
D.POSITIONS = { "left", "center", "right" }
D.POSITION_LABELS = { left = "左边", center = "中间", right = "右边" }
D.EFFECTS = { "goddess_first", "force_glass", "kiss_sync", "no_drink_taunt" }
D.EFFECT_NAMES = {
    goddess_first = "这回合你先选！",
    force_glass = "选这个！",
    kiss_sync = "吻我！",
    no_drink_taunt = "你别喝了！",
    dialogue_only = "台词催眠",
}

-- §9 (kept in sync with config.lua config.directives)
D.DEFAULTS = {
    enabled = true,
    dare = {
        spoilsport_chance = 0.30,
        enabled = true,
    },
    hypnosis = {
        enabled = true,
        max_held = 1,
        max_casts_per_deal = 1,
        consume_on_cast = true,
        grant_command_token = false,
        acquire_on_drink = { DA_Drink_0070 = 0.75 },
        pity_after_cheers = 4,
        min_alcohol = 8,
        brain_fog_extra_min_alcohol = 20,
        pay_current_trick_tax = true,
        success_by_stage = { A = 0.55, B = 0.65, C = 0.80 },
        chance_delta_success = -0.10,
        chance_delta_failure = 0.10,
        min_chance = 0.30,
        max_chance = 0.90,
        reset_chance_on_stage_change = true,
        immune_turns = 0,
        fail_bad_buzz_card = "DA_SkillItemV2_0201",
        fail_bad_buzz_count = 1,
        glass_order_conflicts = { "DA_SkillItemV2_0002", "DA_SkillItemV2_0005", "DA_SkillItemV2_0006" },
        goddess_first = {
            reveal_drink_on_lock = true,
        },
        force_glass = {
            max_positive_gain_ratio = 0.30,
            round_cap_down = true,
            settle_at_normal_cheers = true,
        },
        kiss_sync = {
            max_uses_per_match = 1,
            leave_headroom = 1,
            counts_as_drink = false,
        },
        no_drink_taunt = {
            reward_coins_if_player_survives = 200,
            multiply_reward_coins = false,
            fill_rule_gauge = true,
            proposal_count = 1,
            rage_deals = 1,
            remove_one_free_drink_reroll = true,
            grant_extra_peek = false,
            block_pukey_kiss = true,
        },
        dialogue_only = {
            guaranteed_cast = false,
            apply_normal_chance_delta = true,
            exact_line_max_chars = 20,
            tone_reply_count = 1,
            fallback_exact_line = true,
            ends_card_phase = false,
        },
    },
    deal = {
        enabled = true,
        allowed_kinds = { "dialogue", "dare", "no_peek" },
        min_price = 10,
        max_offers_per_deal = 1,
        max_accepted_per_match = 2,
        response_timeout_s = 20,
        counter_timeout_s = 15,
    },
    balance = {
        hard_goddess_min_gain = { enabled = true, light_ratio = 0.01, heavy_ratio = 0.03 },
        check_extra_reveal = { enabled = true, chances = { 0.0, 0.20, 0.35, 0.50 } },
        rule_reroll_duplicate_refund = { enabled = true, refund_ratio = 0.60 },
    },
    hotkeys = { hypnosis = "H", deal = "B" },
    card_texture = "assets/hypnosis_card.png",
    line_blocklist = {},
}

-- ------------------------------------------------------------------------------------------------ helpers

local EPS = 1e-9
local QUOTE_PAIRS = { { "“", "”" }, { "「", "」" }, { "『", "』" }, { "‘", "’" }, { "\"", "\"" }, { "'", "'" } }

local function ulen(s)
    return utf8.len(s) or #s
end

local function trim(s)
    return (s:gsub("^%s+", ""):gsub("%s+$", ""))
end

local function deep_copy(v)
    if type(v) ~= "table" or v == json.null then
        return v
    end
    local out = {}
    for k, x in pairs(v) do
        out[k] = deep_copy(x)
    end
    return out
end

local function is_list(t)
    return type(t) == "table" and t[1] ~= nil
end

local function merge_cfg(base, over)
    local out = deep_copy(base)
    if type(over) ~= "table" then
        return out
    end
    for k, v in pairs(over) do
        if type(v) == "table" and type(out[k]) == "table" and not is_list(out[k]) and not is_list(v) then
            out[k] = merge_cfg(out[k], v)
        else
            out[k] = deep_copy(v)
        end
    end
    return out
end

local function resolve_cfg(cfg)
    local section = cfg
    if type(cfg) == "table" and type(cfg.directives) == "table" then
        section = cfg.directives
    end
    return merge_cfg(D.DEFAULTS, section)
end

local function contains(list, v)
    if type(list) ~= "table" then
        return false
    end
    for _, x in ipairs(list) do
        if x == v then
            return true
        end
    end
    return false
end

local function arr(list)
    local out = json.empty_array()
    if type(list) == "table" then
        for _, x in ipairs(list) do
            out[#out + 1] = x
        end
    end
    return out
end

local function ifloor(x)
    return math.floor(x + EPS)
end

local function iceil(x)
    return math.ceil(x - EPS)
end

local function as_int(v)
    if type(v) == "string" then
        v = tonumber(v)
    end
    if type(v) ~= "number" or v ~= v then
        return nil
    end
    return math.tointeger(v)
end

local function num(v)
    if type(v) == "number" and v == v then
        return math.tointeger(v) or v
    end
    return nil
end

local function ceil_div(a, b)
    if math.type(a) == "integer" and math.type(b) == "integer" then
        return -((-a) // b)
    end
    return iceil(a / b)
end

local function nullable(v)
    if v == nil then
        return json.null
    end
    return v
end

local function err(code, message)
    return json.object({ ok = false, error_code = code, message = message })
end

local function ok_result(t)
    t = t or {}
    t.ok = true
    return json.object(t)
end

local function pos_label(p)
    return D.POSITION_LABELS[p] or tostring(p)
end

local function valid_position(p)
    return D.POSITION_LABELS[p] ~= nil
end

local function pct(chance)
    return string.format("%d%%", ifloor(chance * 100 + 0.5))
end

-- Deal summaries must never say 催眠 (design §0 / §4.1), even if the player typed it.
local function deal_safe(s)
    return (tostring(s or ""):gsub("催眠", "××"))
end

--- Board validation (design §0 「数据先去重」, §6.2 防异常杯位误扣).
--- glasses: list of positions or tables { position=, id=|index= }. Returns positions(list) or nil, message.
function D.check_board(glasses)
    if type(glasses) ~= "table" then
        return nil, "杯位未知"
    end
    local seen_ids, seen_pos, positions = {}, {}, {}
    for _, g in ipairs(glasses) do
        local pos, gid
        if type(g) == "table" then
            pos = g.position
            gid = g.id or g.address or g.uid
            if gid == nil and g.index ~= nil then
                gid = tostring(g.index) .. "@" .. tostring(pos)
            end
        else
            pos = g
        end
        local dup_object = gid ~= nil and seen_ids[gid]
        if not dup_object then
            if gid ~= nil then
                seen_ids[gid] = true
            end
            if not valid_position(pos) then
                return nil, "杯位映射异常"
            end
            if seen_pos[pos] then
                return nil, "杯位重复，桌面还没稳定"
            end
            seen_pos[pos] = true
            positions[#positions + 1] = pos
        end
    end
    if #positions > 3 then
        return nil, "桌上超过 3 只杯子，桌面还没稳定"
    end
    return positions
end

--- Extract the first paired quote. Returns inner text or nil.
local function first_quoted(text)
    local best_s, best_inner
    for _, pair in ipairs(QUOTE_PAIRS) do
        local open, close = pair[1], pair[2]
        local s = text:find(open, 1, true)
        if s then
            local e = text:find(close, s + #open, true)
            if e and (best_s == nil or s < best_s) then
                best_s = s
                best_inner = text:sub(s + #open, e - 1)
            end
        end
    end
    return best_inner
end

-- ------------------------------------------------------------------------------------------------ instance

function D.new(cfg, clock_fn)
    local self = setmetatable({}, D)
    self.cfg = resolve_cfg(cfg)
    self.clock = type(clock_fn) == "function" and clock_fn or os.time
    self.goddess_is_mcp = false
    self.ctx_cache = {}
    self.events = {}
    self.mod_hand = {}
    self.deal_seq = 0
    self.constraint_seq = 0
    self.active = {}
    self.pending = nil
    self:_reset_match()
    return self
end

function D:_reset_table()
    self.no_peek = false
    self.dare = { status = "none", position = nil, via_deal = false }
    self.active_effect = nil
    self.pending_effect_choice = false
    self.casts_this_deal = 0
    self.player_played_card = false
    self.native_played = {}
    self.offers_this_deal = 0
end

function D:_reset_match()
    self.deal_index = 0
    self.cheers_count = 0
    self.goddess_stage = nil
    self.cooling_rule_id = nil
    self.chance_mod_pts = 0
    self.cheers_without_hypnosis = 0
    self.ever_granted = false
    self.kiss_sync_used = 0
    self.last_pukey_kiss = nil
    self.dare_used_by_stage = {}
    self.dare_bonus_used = false
    self.deals_accepted_this_match = 0
    self.rage_pending = 0
    self.rage_deals_remaining = 0
    self:_reset_table()
end

function D:_emit(etype, actor, summary, data)
    self.events[#self.events + 1] = {
        type = etype, actor = actor, summary = summary, data = json.object(data or {}), visibility = "public",
    }
end

function D:drain_events()
    local out = json.empty_array()
    for i, ev in ipairs(self.events) do
        out[i] = json.object(ev)
    end
    self.events = {}
    return out
end

function D:set_context(ctx)
    self.ctx_cache = type(ctx) == "table" and ctx or {}
end

function D:_ctx(ctx)
    if type(ctx) == "table" then
        return ctx
    end
    return self.ctx_cache or {}
end

function D:_flag(ctx, key)
    if type(ctx) == "table" and ctx[key] ~= nil then
        return ctx[key] == true
    end
    if self.ctx_cache and self.ctx_cache[key] ~= nil then
        return self.ctx_cache[key] == true
    end
    return nil
end

function D:_mcp(ctx)
    if type(ctx) == "table" and ctx.goddess_is_mcp ~= nil then
        return ctx.goddess_is_mcp == true
    end
    return self.goddess_is_mcp == true
end

function D:mode(ctx)
    if not self:_mcp(ctx) then
        return "native"
    end
    local can_peek = self:_flag(ctx, "hell_mode")
    if can_peek == nil then
        can_peek = self.goddess_can_peek
    end
    return can_peek and "hell" or "chaos"
end

function D:balance_active(ctx)
    return self.cfg.enabled and self:mode(ctx) ~= "native"
end

--- feature gate: kind "hypnosis"|"deal"|"dare" -> ok, error_code, message
function D:_gate(kind, ctx)
    local c = self.cfg
    if not c.enabled then
        return false, "DIRECTIVES_DISABLED", "指令系统已关闭"
    end
    if kind == "dare" then
        if not c.dare.enabled then
            return false, "DIRECTIVES_DISABLED", "「这杯我敢留」已关闭"
        end
        if self:mode(ctx) ~= "hell" then
            return false, "DARE_NOT_ALLOWED", "只有地狱模式她才敢推杯"
        end
        return true
    end
    local sub = (kind == "deal") and c.deal or c.hypnosis
    if not sub.enabled then
        return false, "DIRECTIVES_DISABLED", (kind == "deal") and "吧台交易已关闭" or "催眠卡已关闭"
    end
    if not self:_mcp(ctx) then
        if kind == "deal" then
            return false, "DEAL_NOT_ALLOWED", "她现在听不懂讨价还价"
        end
        return false, "DIRECTIVES_DISABLED", "女神没有接入 AI，催眠卡暂不可用"
    end
    return true
end

function D:_board(ctx)
    ctx = self:_ctx(ctx)
    if ctx.glasses == nil then
        return true, nil
    end
    local positions, msg = D.check_board(ctx.glasses)
    if not positions then
        return false, msg
    end
    return true, positions
end

local function available_from(ctx, board_positions)
    if type(ctx) == "table" and type(ctx.available_positions) == "table" then
        return ctx.available_positions
    end
    return board_positions
end

-- ------------------------------------------------------------------------------------------------ lifecycle

function D:on_deal_start(deal_index, goddess_stage)
    local di = as_int(deal_index)
    if di == nil or di <= self.deal_index then
        return ok_result({ changed = false, rage_active = self.rage_deals_remaining > 0,
                           remove_free_drink_reroll = false })
    end
    -- close the previous table
    if self.pending then
        self:_close_deal("cancelled", "deal_changed")
    end
    local dare_refund = 0
    if self.dare.status == "awaiting_push" then
        dare_refund = self:_expire_deal_dare("她收了钱却没推杯，这场敢留作废，钱如数退还。")
    elseif self.dare.status == "active" then
        self:_emit("dare_resolved", nil, "敢留赌局随这一桌结束作废。",
            { outcome = "expired", position = nullable(self.dare.position) })
    end
    self:_end_constraints()
    self:_reset_table()
    self.deal_index = di
    -- rage: a running rage table is consumed, a pending one starts now
    local remove_reroll = false
    if self.rage_deals_remaining > 0 then
        self.rage_deals_remaining = self.rage_deals_remaining - 1
    end
    if self.rage_pending > 0 then
        self.rage_deals_remaining = self.rage_pending
        self.rage_pending = 0
        remove_reroll = self.cfg.hypnosis.no_drink_taunt.remove_one_free_drink_reroll and true or false
    end
    self:_observe_stage(goddess_stage)
    return ok_result({ changed = true, rage_active = self.rage_deals_remaining > 0,
                       remove_free_drink_reroll = remove_reroll, dare_refund = dare_refund })
end

function D:on_cheers_settled(cheers_count, goddess_stage, player_drank_id, player_busted, rng_value)
    local cc = as_int(cheers_count)
    if cc == nil or cc <= self.cheers_count then
        return ok_result({ changed = false, granted = false, reward_coins = 0, chance_reset = false })
    end
    self.cheers_count = cc
    local hc = self.cfg.hypnosis
    local res = { changed = true, granted = false, reward_coins = 0 }
    res.chance_reset = self:_observe_stage(goddess_stage)
    if not self:_gate("hypnosis") then
        return ok_result(res)
    end
    -- Only count real cheers without a held card. A drink drop takes priority on the pity cheer.
    if not player_busted and #self.mod_hand == 0 then
        self.cheers_without_hypnosis = self.cheers_without_hypnosis + 1
        local p = hc.acquire_on_drink[player_drank_id]
        local source
        if p and (rng_value or math.random()) < p then
            source = "drink"
        elseif hc.pity_after_cheers > 0 and self.cheers_without_hypnosis >= hc.pity_after_cheers then
            source = "pity"
        end
        if source and self:grant_hypnosis(source) then
            res.granted, res.grant_source = true, source
        end
    end
    -- 4) 你别喝了 reward
    local ae = self.active_effect
    if ae and ae.effect == "no_drink_taunt" and not ae.reward_paid and not player_busted then
        local coins = as_int(hc.no_drink_taunt.reward_coins_if_player_survives) or 0
        ae.reward_paid = true
        if coins > 0 then
            res.reward_coins = coins
            self:_emit("no_drink_taunt_reward", "player",
                string.format("你的勇气连地狱的恶魔都为之震撼，赞助你 %d 金币选个体面的死法。", coins), { coins = coins })
        end
    end
    return ok_result(res)
end

function D:on_goddess_stage_changed(stage)
    return ok_result({ chance_reset = self:_observe_stage(stage) })
end

function D:on_match_end(reason, opts)
    if self.pending then
        self:_close_deal("cancelled", "match_end")
    end
    self.active = {}
    local clear_hand = type(opts) == "table" and opts.clear_mod_hand == true
    self:_reset_match()
    if clear_hand then
        self.mod_hand = {}
    end
    return ok_result({ reason = reason })
end

function D:on_goddess_mode_changed(is_mcp, can_peek)
    is_mcp = is_mcp == true
    local changed = is_mcp ~= self.goddess_is_mcp
        or (can_peek ~= nil and can_peek ~= self.goddess_can_peek)
    self.goddess_is_mcp = is_mcp
    if can_peek ~= nil then
        self.goddess_can_peek = can_peek
    end
    if not is_mcp then
        if self.pending then
            self:_close_deal("cancelled", "goddess_not_mcp")
        end
        self:_end_constraints()
        self.active_effect = nil
        self.pending_effect_choice = false
        self.rage_pending = 0
        self.rage_deals_remaining = 0
    end
    if self:mode() ~= "hell" then
        if self.pending and self.pending.kind ~= "dialogue" then
            self:_close_deal("cancelled", "target_invalid")
        end
        if self.dare.status == "awaiting_push" then
            self:_expire_deal_dare("模式已切换，这场敢留作废，钱如数退还。", "expired")
        elseif self.dare.status == "active" or self.dare.status == "forced" then
            self.dare.status = "cancelled"
            self:_emit("dare_resolved", nil, "模式已切换，这场敢留作废。",
                { outcome = "expired", position = nullable(self.dare.position) })
        end
    end
    return ok_result({ changed = changed })
end

function D:tick(now)
    now = tonumber(now) or self.clock()
    if self.dare.status == "awaiting_push" and self.dare.push_deadline_at and now >= self.dare.push_deadline_at then
        local refund = self:_expire_deal_dare("她收了钱却迟迟不推杯，这场敢留作废，钱如数退还。")
        return ok_result({ dare_expired = true, dare_refund = refund })
    end
    local deal = self.pending
    if deal and now >= deal.deadline_at then
        local id = deal.deal_id
        self:_close_deal("expired", deal.state == "awaiting_player" and "player_timeout" or "goddess_timeout")
        return ok_result({ expired = id })
    end
    return ok_result({})
end

-- ------------------------------------------------------------------------------------------------ hypnosis chance

local function to_pts(x)
    return ifloor((tonumber(x) or 0) * 100 + 0.5)
end

function D:_base_pts(stage)
    local by = self.cfg.hypnosis.success_by_stage or {}
    return to_pts(by[stage] or by.A or 0.55)
end

function D:_chance_pts(stage)
    local hc = self.cfg.hypnosis
    local st = stage or self.goddess_stage or "A"
    local mod = self.chance_mod_pts
    if self.goddess_stage ~= nil and st ~= self.goddess_stage and hc.reset_chance_on_stage_change then
        mod = 0
    end
    local v = self:_base_pts(st) + mod
    local lo, hi = to_pts(hc.min_chance), to_pts(hc.max_chance)
    if v < lo then
        v = lo
    elseif v > hi then
        v = hi
    end
    return v, st
end

--- Stage observation: returns true when the hypnosis modifier was reset.
function D:_observe_stage(stage)
    if stage ~= "A" and stage ~= "B" and stage ~= "C" then
        return false
    end
    local prev = self.goddess_stage
    self.goddess_stage = stage
    if prev == nil or prev == stage then
        return false
    end
    self.cooling_rule_id = nil
    if not self.cfg.hypnosis.reset_chance_on_stage_change then
        return false
    end
    self.chance_mod_pts = 0
    if not self:balance_active() then
        return true
    end
    local chance = self:_chance_pts(stage) / 100
    self:_emit("hypnosis_chance_reset", nil,
        string.format("梵进入 %s 阶段，催眠成功率重置为 %s。", stage, pct(chance)),
        { stage = stage, chance = chance })
    return true
end

function D:current_chance(stage)
    return (self:_chance_pts(stage)) / 100
end

-- ------------------------------------------------------------------------------------------------ hypnosis card

function D:grant_hypnosis(source, ctx)
    source = source or "debug"
    local ok, _, msg = self:_gate("hypnosis", ctx)
    if not ok then
        return false, msg
    end
    if #self.mod_hand >= (as_int(self.cfg.hypnosis.max_held) or 1) then
        return false, "hand_full"
    end
    self.mod_hand[#self.mod_hand + 1] = { id = D.HYPNOSIS_ID }
    self.cheers_without_hypnosis = 0
    self.ever_granted = true
    local summary = ({
        drink = "亲爱的从色欲特调里摸到了一张催眠卡。",
        pity = "亲爱的拿到了保底的催眠卡。",
    })[source] or "亲爱的获得了一张催眠卡。"
    self:_emit("hypnosis_granted", "player", summary, { source = source })
    return true, nil
end

function D:_min_alcohol(ctx)
    local hc = self.cfg.hypnosis
    local m = as_int(hc.min_alcohol) or 8
    if type(ctx) == "table" and ctx.brain_fog then
        m = m + (as_int(hc.brain_fog_extra_min_alcohol) or 20)
    end
    return m
end

function D:_trick_tax(ctx)
    if not self.cfg.hypnosis.pay_current_trick_tax or type(ctx) ~= "table" or not ctx.trick_tax_active then
        return 0
    end
    return as_int(ctx.trick_tax_cost) or 0
end

function D:hypnosis_playable(ctx)
    ctx = self:_ctx(ctx)
    local hc = self.cfg.hypnosis
    local chance = self:_chance_pts(ctx.goddess_stage) / 100
    local ok, code, msg = self:_gate("hypnosis", ctx)
    if not ok then
        return false, msg, chance, code
    end
    local NP = "HYPNOSIS_NOT_PLAYABLE"
    if #self.mod_hand == 0 then
        return false, "没有催眠卡", chance, NP
    end
    if self.pending_effect_choice then
        return false, "请先选择催眠效果", chance, NP
    end
    if ctx.phase ~= "player_turn" or ctx.hypnosis_hand_phase == false then
        if ctx.phase == "goddess_shuffle_window" then
            return false, "梵正在注视酒杯，请稍候", chance, NP
        end
        return false, "非出牌阶段，只能在你的出牌阶段打出", chance, NP
    end
    if self.casts_this_deal >= (as_int(hc.max_casts_per_deal) or 1) then
        return false, "本桌已打过催眠卡", chance, NP
    end
    local ae = self.active_effect
    if ae and ae.effect ~= "dialogue_only" then
        return false, "她已开始先选，不能再出牌", chance, NP
    end
    local need = self:_min_alcohol(ctx)
    local alc = tonumber(ctx.player_alcohol)
    if alc ~= nil and alc < need then
        return false, string.format("醉酒度不足（需要 %d）", need), chance, NP
    end
    local tax = self:_trick_tax(ctx)
    local coins = tonumber(ctx.player_coins)
    if tax > 0 and coins ~= nil and coins < tax then
        return false, string.format("诡计税 %d 硬币付不起", tax), chance, NP
    end
    local bok, bmsg = self:_board(ctx)
    if not bok then
        return false, bmsg, chance, "BOARD_STATE_UNSETTLED"
    end
    return true, nil, chance, nil
end

function D:cast_hypnosis(ctx, rng_value, opts)
    ctx = self:_ctx(ctx)
    local hc = self.cfg.hypnosis
    opts = type(opts) == "table" and opts or {}
    local direct = opts.direct_effect
    if direct ~= nil and direct ~= "dialogue_only" then
        return err("EFFECT_NOT_ALLOWED", "快捷打出只支持台词催眠")
    end
    local parsed, pmsg
    if direct then
        parsed, pmsg = self:_parse_line(opts.text)
        if not parsed then
            return err("EFFECT_NOT_ALLOWED", pmsg)
        end
    end
    -- stage first, so a stage change resets the modifier before the roll
    self:_observe_stage(ctx.goddess_stage)
    local ok, reason, _, code = self:hypnosis_playable(ctx)
    if not ok then
        return err(code, reason)
    end
    if not direct and #self:_available_effects() == 0 then
        return err("EFFECT_NOT_ALLOWED", "本桌没有可选效果，可以随对话打出台词催眠")
    end
    local chance_pts, st = self:_chance_pts(ctx.goddess_stage)
    local chance = chance_pts / 100
    local tax = self:_trick_tax(ctx)
    if hc.consume_on_cast ~= false then
        table.remove(self.mod_hand, 1)
    end
    self.casts_this_deal = self.casts_this_deal + 1
    self:on_player_card_played(D.HYPNOSIS_ID)

    local roll = rng_value
    if type(roll) ~= "number" then
        roll = math.random()
    end
    local success = roll < chance
    local delta = to_pts(success and hc.chance_delta_success or hc.chance_delta_failure)
    local lo, hi = to_pts(hc.min_chance), to_pts(hc.max_chance)
    local nxt = chance_pts + delta
    if nxt < lo then
        nxt = lo
    elseif nxt > hi then
        nxt = hi
    end
    self.chance_mod_pts = nxt - self:_base_pts(st)
    local next_chance = nxt / 100

    local grant_card, grant_count = nil, 0
    if not success then
        grant_card = hc.fail_bad_buzz_card
        grant_count = as_int(hc.fail_bad_buzz_count) or 1
        if not grant_card or grant_count <= 0 then
            grant_card, grant_count = nil, 0
        end
    else
        self.pending_effect_choice = not direct
    end
    local summary
    if success then
        summary = string.format("催眠判定成功（%s）！", pct(chance)) .. (direct and "" or "请选择一个效果。")
    else
        summary = string.format("催眠判定失败（%s），亲爱的多了一张「烂醉 Lv.1」。", pct(chance))
    end
    self:_emit("hypnosis_cast", "player", summary, {
        success = success, chance = chance, roll = roll, next_chance = next_chance,
        grant_card = nullable(grant_card), grant_count = grant_count,
    })
    local res = {
        success = success, chance = chance, roll = roll, next_chance = next_chance, trick_tax_cost = tax,
        grant_card = grant_card, grant_count = grant_count, pending_effect_choice = self.pending_effect_choice,
    }
    if success and direct then
        local c = self:_add_constraint("hypnosis", parsed.mode, parsed.text, nil)
        self.active_effect = { effect = "dialogue_only", mode = parsed.mode, text = parsed.text }
        res.effect_result = ok_result({
            effect = "dialogue_only", mode = parsed.mode, text = parsed.text, constraint_id = c.id,
            ends_card_phase = false, active_effect = self.active_effect,
        })
        self:_emit("hypnosis_effect_chosen", "player", "催眠生效：台词催眠——「" .. parsed.text .. "」",
            { effect = "dialogue_only", mode = parsed.mode, text = parsed.text })
    end
    return ok_result(res)
end

function D:_conflict_ids(effect)
    local hc = self.cfg.hypnosis
    if effect == "goddess_first" or effect == "force_glass" then
        return hc.glass_order_conflicts or {}
    elseif effect == "no_drink_taunt" then
        local out = {}
        for _, id in ipairs(hc.glass_order_conflicts or {}) do
            out[#out + 1] = id
        end
        if hc.no_drink_taunt.block_pukey_kiss then
            out[#out + 1] = D.PUKEY_KISS_ID
        end
        return out
    end
    return {}
end

--- effect allowed right now? -> ok, message
function D:_effect_allowed(effect)
    if not contains(D.EFFECTS, effect) then
        return false, "未知的催眠效果"
    end
    if effect == "kiss_sync" and self.kiss_sync_used >= (as_int(self.cfg.hypnosis.kiss_sync.max_uses_per_match) or 1) then
        return false, "「吻我」本局已经用过了"
    end
    for _, id in ipairs(self:_conflict_ids(effect)) do
        if self.native_played[id] then
            return false, "与本桌已打出的酒诡卡互斥"
        end
    end
    return true
end

function D:_available_effects()
    local out = json.empty_array()
    for _, e in ipairs(D.EFFECTS) do
        if self:_effect_allowed(e) then
            out[#out + 1] = e
        end
    end
    return out
end

--- Parse a 台词 text (≤40 chars; paired quotes with ≤20 inner chars → exact mode). -> {mode,text} | nil, msg
function D:_parse_line(text)
    if type(text) ~= "string" then
        return nil, "要写上台词"
    end
    text = trim(text)
    if text == "" then
        return nil, "要写上台词"
    end
    if ulen(text) > D.TEXT_MAX_CHARS then
        return nil, string.format("台词最多 %d 字", D.TEXT_MAX_CHARS)
    end
    for _, w in ipairs(self.cfg.line_blocklist or {}) do
        if type(w) == "string" and w ~= "" and text:find(w, 1, true) then
            return nil, "这句话不能让她说"
        end
    end
    local inner = first_quoted(text)
    local max_exact = as_int(self.cfg.hypnosis.dialogue_only.exact_line_max_chars) or 20
    if inner then
        inner = trim(inner)
        if inner ~= "" and ulen(inner) <= max_exact then
            return { mode = "exact", text = inner }
        end
    end
    return { mode = "tone", text = text }
end

function D:_add_constraint(source, mode, text, deal_id)
    self.constraint_seq = self.constraint_seq + 1
    local c = {
        id = "c" .. self.constraint_seq, source = source, kind = (mode == "exact") and "say_line" or "tone",
        text = text, status = "active", deal_id = deal_id,
    }
    self.active[#self.active + 1] = c
    return c
end

function D:_end_constraints()
    local keep = {}
    for _, c in ipairs(self.active) do
        if c.status == "active" then
            c.status = "ended"
            keep[#keep + 1] = c
        end
    end
    self.active = keep
end

function D:choose_hypnosis_effect(effect, params, ctx)
    ctx = self:_ctx(ctx)
    params = type(params) == "table" and params or {}
    if not self.pending_effect_choice then
        return err("HYPNOSIS_NO_PENDING_CHOICE", "现在没有待选的催眠效果")
    end
    local ok, code, message = self:_gate("hypnosis", ctx)
    if not ok then
        return err(code, message)
    end
    local allowed, why = self:_effect_allowed(effect)
    if not allowed then
        return err("EFFECT_NOT_ALLOWED", why)
    end
    local bok, board = self:_board(ctx)
    if not bok then
        return err("BOARD_STATE_UNSETTLED", board)
    end
    local hc = self.cfg.hypnosis
    local res = { effect = effect }
    local ev = { effect = effect }
    local mark = #self.events

    if effect == "goddess_first" then
        self.active_effect = { effect = "goddess_first", stage = "awaiting_goddess", goddess_position = nil }
    elseif effect == "force_glass" then
        local pos = params.target_position or params.position
        if not valid_position(pos) then
            return err("EFFECT_NOT_ALLOWED", "要点选一只杯子（left/center/right）")
        end
        local avail = available_from(ctx, board)
        if avail and not contains(avail, pos) then
            return err("EFFECT_NOT_ALLOWED", "那只杯子不在桌上")
        end
        self.active_effect = { effect = "force_glass", position = pos }
        res.position = pos
        if self:mode(ctx) == "hell" then
            res.gain_cap_ratio = hc.force_glass.max_positive_gain_ratio
        end
        ev.position = pos
    elseif effect == "kiss_sync" then
        local p, pm = num(ctx.player_alcohol), num(ctx.player_max_alcohol)
        local g, gm = num(ctx.goddess_alcohol), num(ctx.goddess_max_alcohol)
        if not (p and pm and g and gm) or pm <= 0 or gm <= 0 then
            return err("EFFECT_NOT_ALLOWED", "读不到双方醉酒度，暂时不能「吻我」")
        end
        local np, ng = self:compute_kiss_sync(p, pm, g, gm)
        self.kiss_sync_used = self.kiss_sync_used + 1
        self.active_effect = { effect = "kiss_sync" }
        res.player_before, res.goddess_before = p, g
        res.player_alcohol, res.goddess_alcohol = np, ng
        res.player_changed, res.goddess_changed = np ~= p, ng ~= g
        self:_emit("kiss_sync_applied", "player", "一吻之后，两人的醉意看齐了。", {
            player_before = p, player_after = np, goddess_before = g, goddess_after = ng,
        })
    elseif effect == "no_drink_taunt" then
        local t = hc.no_drink_taunt
        self.cooling_rule_id = nil
        self.active_effect = { effect = "no_drink_taunt", reward_paid = false }
        local rage = as_int(t.rage_deals) or 1
        self.rage_pending = rage
        res.goddess_skips_drink = true
        res.fill_rule_gauge = t.fill_rule_gauge and true or false
        res.proposal_count = as_int(t.proposal_count) or 1
        res.rage_deals = rage
        res.remove_free_drink_reroll_next_deal = t.remove_one_free_drink_reroll and true or false
        res.reward_coins_if_player_survives = as_int(t.reward_coins_if_player_survives) or 0
    end

    self.pending_effect_choice = false
    local summary = "催眠生效：" .. D.EFFECT_NAMES[effect]
    if effect == "force_glass" then
        summary = string.format("催眠生效：选这个！梵本桌必须喝【%s】那杯。", pos_label(ev.position))
    elseif effect == "no_drink_taunt" then
        summary = "催眠生效：你别喝了！梵本桌不喝酒。"
    elseif effect == "goddess_first" then
        summary = "催眠生效：这回合你先选！"
    elseif effect == "kiss_sync" then
        summary = "催眠生效：吻我！"
    end
    -- event order: hypnosis_effect_chosen first, then this call's effect-specific follow-ups
    self:_emit("hypnosis_effect_chosen", "player", summary, ev)
    table.insert(self.events, mark + 1, table.remove(self.events))
    if effect == "no_drink_taunt" then
        self:_emit("goddess_rage", "goddess", "酒瘾暴走！梵拍满梵诡槽，下一桌收走亲爱的首次免费换酒。",
            { deals_remaining = res.rage_deals })
    end
    res.active_effect = self:_active_effect_json()
    return ok_result(res)
end

function D:on_goddess_first_pick(position, available_positions)
    local ae = self.active_effect
    if not ae or ae.effect ~= "goddess_first" or ae.stage ~= "awaiting_goddess" then
        return err("WRONG_PHASE", "现在不是梵先选的时候")
    end
    if not valid_position(position) or (type(available_positions) == "table" and not contains(available_positions, position)) then
        return err("DIRECTIVE_VIOLATION", "她只能从桌上剩下的杯子里选")
    end
    ae.stage = "goddess_locked"
    ae.goddess_position = position
    self:_emit("goddess_first_locked", "goddess", string.format("梵抢先拿走了【%s】那杯。", pos_label(position)),
        { position = position })
    return ok_result({ position = position })
end

function D:compute_kiss_sync(p_alc, p_max, g_alc, g_max)
    local p, pm, g, gm = num(p_alc), num(p_max), num(g_alc), num(g_max)
    if not (p and pm and g and gm) or pm <= 0 or gm <= 0 then
        return p_alc, g_alc
    end
    local kc = self.cfg.hypnosis.kiss_sync
    local head = as_int(kc.leave_headroom) or 1
    local lhs, rhs = p * gm, g * pm -- compare p/pm vs g/gm exactly
    if lhs > rhs then
        return p, math.max(g, math.min(ceil_div(lhs, pm), gm - head))
    elseif rhs > lhs then
        return math.max(p, math.min(ceil_div(rhs, gm), pm - head)), g
    end
    return p, g
end

function D:pukey_kiss_active(ctx)
    return self.kiss_sync_used > 0 and self:balance_active(ctx)
end

function D:roll_pukey_kiss(raw_gain, cheers_count, rng_value, ctx)
    if not self:pukey_kiss_active(ctx) then
        return nil
    end
    local roll = type(rng_value) == "number" and rng_value or math.random()
    local split = roll >= 0.50
    local goddess_gain = split and math.floor(raw_gain / 2) or raw_gain
    return {
        outcome = split and "split" or "success",
        raw_gain = raw_gain,
        player_gain = raw_gain - goddess_gain,
        goddess_gain = goddess_gain,
        deal_index = self.deal_index,
        cheers_count = cheers_count,
    }
end

function D:record_pukey_kiss(result)
    self.last_pukey_kiss = result
    local summary = result.outcome == "split"
        and string.format("呕吐之吻只转移了一半醉意：亲爱的 +%d，梵 +%d。", result.player_gain, result.goddess_gain)
        or string.format("呕吐之吻转移成功，梵接下了全部 %d 点醉意。", result.goddess_gain)
    self:_emit("pukey_kiss_adjusted", "player", summary, result)
end

function D:clamp_force_glass_gain(raw_gain, g_max, ctx)
    local raw, gm = num(raw_gain), num(g_max)
    if not self.cfg.enabled or self:mode(ctx) ~= "hell" or raw == nil or gm == nil or raw <= 0 then
        return raw_gain, false
    end
    local fc = self.cfg.hypnosis.force_glass
    local x = gm * (tonumber(fc.max_positive_gain_ratio) or 0.30)
    local cap = (fc.round_cap_down ~= false) and ifloor(x) or iceil(x)
    if raw > cap then
        self:_emit("force_glass_capped", "goddess", "本能抗拒，强行呛出了一半！",
            { raw_gain = raw, capped_gain = cap })
        return cap, true
    end
    return raw, false
end

function D:_board_positions_cached()
    local c = self.ctx_cache or {}
    if type(c.available_positions) == "table" then
        return c.available_positions
    end
    if c.glasses ~= nil then
        local pos = D.check_board(c.glasses)
        return pos
    end
    return nil
end

function D:allowed_goddess_glasses(available_positions)
    local avail = available_positions
    if type(avail) ~= "table" then
        avail = self:_board_positions_cached() or D.POSITIONS
    end
    local allowed, constrained = {}, false
    for _, p in ipairs(avail) do
        if valid_position(p) and not contains(allowed, p) then
            allowed[#allowed + 1] = p
        end
    end
    local function restrict(pos)
        if contains(allowed, pos) then
            allowed = { pos }
            constrained = true
        end
    end
    if self.dare.status == "forced" and self.dare.position then
        restrict(self.dare.position)
    end
    local ae = self.active_effect
    if ae and ae.effect == "force_glass" then
        restrict(ae.position)
    elseif ae and ae.effect == "goddess_first" then
        if ae.stage == "awaiting_goddess" then
            constrained = true
        elseif ae.stage == "goddess_locked" and ae.goddess_position then
            restrict(ae.goddess_position)
        end
    end
    return arr(allowed), constrained
end

function D:validate_goddess_glass(position, available_positions)
    local allowed, constrained = self:allowed_goddess_glasses(available_positions)
    if constrained and not contains(allowed, position) then
        return false, err("DIRECTIVE_VIOLATION", "这桌她只能选：" .. table.concat(allowed, "/"))
    end
    return true, nil
end

function D:allowed_player_glasses(available_positions)
    local avail = available_positions
    if type(avail) ~= "table" then
        avail = self:_board_positions_cached() or D.POSITIONS
    end
    local blocked = {}
    local ae = self.active_effect
    if ae and ae.effect == "force_glass" then
        blocked[ae.position] = true
    elseif ae and ae.effect == "goddess_first" and ae.goddess_position then
        blocked[ae.goddess_position] = true
    end
    local out = json.empty_array()
    for _, p in ipairs(avail) do
        if not blocked[p] then
            out[#out + 1] = p
        end
    end
    return out
end

function D:conflicting_native_cards()
    local ae = self.active_effect
    if not ae then
        return json.empty_array()
    end
    return arr(self:_conflict_ids(ae.effect))
end

function D:native_card_allowed(card_id)
    local ae = self.active_effect
    if ae and ae.effect ~= "dialogue_only" then
        return false, "催眠已结束出牌阶段", "EFFECT_NOT_ALLOWED"
    end
    return true, nil, nil
end

-- ------------------------------------------------------------------------------------------------ soft constraints

function D:pending_forced_line()
    for _, c in ipairs(self.active) do
        if c.status == "active" and c.kind == "say_line" then
            return c.text, c.id
        end
    end
    return nil, nil
end

function D:on_goddess_dialogue(text)
    local out = json.empty_array()
    if type(text) ~= "string" or text == "" then
        return out
    end
    for _, c in ipairs(self.active) do
        if c.status == "active" then
            if c.kind == "tone" or (c.kind == "say_line" and text:find(c.text, 1, true)) then
                c.status = "fulfilled"
                out[#out + 1] = c.id
            end
        end
    end
    return out
end

function D:mark_line_enforced(constraint_id)
    for _, c in ipairs(self.active) do
        if c.id == constraint_id and c.status == "active" then
            c.status = "fulfilled"
            return true
        end
    end
    return false
end

-- ------------------------------------------------------------------------------------------------ dare

function D:_dare_stage(ctx)
    local stage = ctx.goddess_stage
    if stage == "A" or stage == "B" or stage == "C" then
        return stage
    end
    return self.goddess_stage or "A"
end

function D:_dare_uses_remaining(ctx)
    return self.dare_used_by_stage[self:_dare_stage(ctx)] and 0 or 1
end

function D:_dare_bonus_uses_remaining()
    return (self.kiss_sync_used > 0 and not self.dare_bonus_used) and 1 or 0
end

function D:_table_has_glass_order_effect()
    local ae = self.active_effect
    return ae ~= nil and (ae.effect == "force_glass" or ae.effect == "goddess_first")
end

--- Shared legality for a NEW dare (normal push or a dare deal). -> ok, message, code
function D:_dare_target_ok(ctx, allow_bonus)
    local ok, code, msg = self:_gate("dare", ctx)
    if not ok then
        return false, msg, code
    end
    if self:_dare_uses_remaining(ctx) == 0 and (not allow_bonus or self:_dare_bonus_uses_remaining() == 0) then
        return false, "本阶段已没有可用的「这杯我敢留」次数", "DARE_NOT_ALLOWED"
    end
    if self.dare.status ~= "none" then
        return false, "这一桌她已经推过杯了", "DARE_NOT_ALLOWED"
    end
    if self:_table_has_glass_order_effect() then
        return false, "本桌已有强制杯位的催眠效果", "DARE_NOT_ALLOWED"
    end
    if self.player_played_card or (type(ctx) == "table" and ctx.player_has_played_card) then
        return false, "亲爱的已经出过牌了", "DARE_NOT_ALLOWED"
    end
    if type(ctx) == "table" and ctx.player_glass_locked then
        return false, "亲爱的已经锁杯了", "DARE_NOT_ALLOWED"
    end
    return true
end

function D:can_buy_dare(ctx)
    ctx = self:_ctx(ctx)
    local ok, msg, code = self:_dare_target_ok(ctx)
    if not ok then
        return false, msg, code
    end
    local board_ok, board_msg = self:_board(ctx)
    if not board_ok then
        return false, board_msg, "BOARD_STATE_UNSETTLED"
    end
    return true
end

function D:can_push_glass(ctx)
    ctx = self:_ctx(ctx)
    if self.dare.status == "awaiting_push" then
        -- deal path: quota already paid at acceptance; no peek / shuffle-window requirement (contract §6.1)
        local ok, code, msg = self:_gate("dare", ctx)
        if not ok then
            return false, msg, code
        end
        if ctx.phase ~= nil and ctx.phase ~= "player_turn" and ctx.phase ~= "goddess_shuffle_window" then
            return false, "现在不能推杯", "WRONG_PHASE"
        end
        if self.player_played_card or self:_table_has_glass_order_effect() then
            return false, "赌局条件已经不成立了", "DARE_NOT_ALLOWED"
        end
    else
        local ok, msg, code = self:_dare_target_ok(ctx, true)
        if not ok then
            return false, msg, code
        end
        if ctx.phase ~= nil and ctx.phase ~= "goddess_shuffle_window"
            and ctx.phase ~= "player_turn" and ctx.phase ~= "player_select_glass" then
            return false, "只能在洗杯偷看窗口推杯", "WRONG_PHASE"
        end
        if ctx.peeked_this_window ~= true then
            return false, "要先偷看才能推杯", "DARE_NOT_ALLOWED"
        end
    end
    local bok, bmsg = self:_board(ctx)
    if not bok then
        return false, bmsg, "BOARD_STATE_UNSETTLED"
    end
    return true, nil, nil
end

function D:push_glass(position, ctx)
    ctx = self:_ctx(ctx)
    local ok, msg, code = self:can_push_glass(ctx)
    if not ok then
        return err(code, msg)
    end
    if not valid_position(position) then
        return err("DARE_NOT_ALLOWED", "杯位非法")
    end
    local _, board = self:_board(ctx)
    local avail = available_from(ctx, board)
    if avail and not contains(avail, position) then
        return err("DARE_NOT_ALLOWED", "那只杯子不在桌上")
    end
    local via_deal = self.dare.status == "awaiting_push"
    if not via_deal then
        local stage = self:_dare_stage(ctx)
        if self.dare_used_by_stage[stage] then
            self.dare_bonus_used = true
        else
            self.dare_used_by_stage[stage] = true
        end
    end
    self.dare = { status = "active", position = position, via_deal = via_deal }
    self:_emit("dare_pushed", "goddess",
        string.format("梵把【%s】那杯推给了亲爱的：不信就直接拿别杯，她必须喝这杯。", pos_label(position)),
        { position = position, via_deal = via_deal })
    return ok_result({ position = position, via_deal = via_deal })
end

function D:on_player_card_played(card_id, roll)
    self.player_played_card = true
    if card_id ~= nil then
        self.native_played[card_id] = true
    end
    local res = { dare_cancelled = false, dare_refund = 0 }
    if self.dare.status == "awaiting_push" then
        -- paid dare deal the goddess has not pushed yet: the push can no longer happen → refund + quota back
        res.dare_cancelled = true
        res.dare_refund = self:_expire_deal_dare("她还没推杯亲爱的就出了牌，这场敢留作废，钱如数退还。",
            "cancelled_by_card")
    elseif self.dare.status == "active" then
        local pos = self.dare.position
        self.dare.status = "cancelled"
        res.dare_cancelled = true
        local spoiled = (roll or math.random()) < self.cfg.dare.spoilsport_chance
        self:_emit("dare_resolved", "player", "亲爱的先出了牌，不接这场敢留赌局。",
            { outcome = "cancelled_by_card", position = nullable(pos), spoiled = spoiled })
    end
    return ok_result(res)
end

--- Paid dare deal that never got pushed: dare_resolved(expired|cancelled_by_card), FULL refund, dare quota and
--- the per-match accepted-deal count restored.
--- Returns the refund the CALLER must pay back with AddCoin(refund).
function D:_expire_deal_dare(summary, outcome)
    local dare = self.dare
    local refund = dare.deal_price or 0
    self.dare_used_by_stage[dare.deal_stage] = nil
    -- a fully refunded deal is undone: it no longer counts against max_accepted_per_match
    if dare.deal_id and self.deals_accepted_this_match > 0 then
        self.deals_accepted_this_match = self.deals_accepted_this_match - 1
    end
    self.dare = { status = "cancelled", position = nil, via_deal = true }
    self:_emit("dare_resolved", nil, summary, {
        outcome = outcome or "expired", position = json.null, refund = refund, deal_id = nullable(dare.deal_id),
    })
    return refund
end

function D:resolve_dare_on_player_pick(picked_pos, available_positions)
    local dare = self.dare
    if dare.status == "awaiting_push" then
        local refund = self:_expire_deal_dare("亲爱的锁杯时她还没推杯，这场敢留作废，钱如数退还。")
        return nil, "expired", refund
    end
    if dare.status ~= "active" then
        return nil, nil, 0
    end
    local pos = dare.position
    if picked_pos == pos then
        dare.status = "kept"
        self:_emit("dare_resolved", "player", string.format("亲爱的接下了她推的【%s】那杯。", pos_label(pos)),
            { outcome = "kept", position = pos })
        return nil, "kept", 0
    end
    if type(available_positions) == "table" and not contains(available_positions, pos) then
        dare.status = "cancelled"
        self:_emit("dare_resolved", nil, "她推的那杯已经不在了，敢留作废。", { outcome = "expired", position = pos })
        return nil, "expired", 0
    end
    dare.status = "forced"
    self:_emit("dare_resolved", "player",
        string.format("亲爱的不信她，拿了别杯——梵必须喝下她推出的【%s】那杯！", pos_label(pos)),
        { outcome = "forced", position = pos })
    return pos, "forced", 0
end

-- ------------------------------------------------------------------------------------------------ deals

function D:_deal_json(deal)
    if not deal then
        return json.null
    end
    return json.object({
        deal_id = deal.deal_id, kind = deal.kind, price = deal.price, counter_price = nullable(deal.counter_price),
        text = nullable(deal.text), mode = nullable(deal.mode), state = deal.state, deadline_at = deal.deadline_at,
        deal_index = deal.deal_index,
    })
end

function D:pending_deal()
    if not self.pending then
        return nil
    end
    return self:_deal_json(self.pending)
end

function D:_close_deal(state, reason)
    local deal = self.pending
    if not deal then
        return nil
    end
    deal.state = state
    self.pending = nil
    local data = { deal_id = deal.deal_id, reason = reason }
    if state == "rejected" then
        local s = (reason == "player_declined_counter") and "吧台交易：亲爱的嫌贵，不成交。"
            or "吧台交易：梵摇了摇酒杯，拒绝了这笔买卖。"
        self:_emit("deal_rejected", reason == "player_declined_counter" and "player" or "goddess", s, data)
    elseif state == "expired" then
        self:_emit("deal_expired", nil, "吧台交易：没等到回应，开价作废。", data)
    else
        self:_emit("deal_cancelled", nil, "吧台交易撤单，一分钱没扣。", data)
    end
    return deal
end

function D:can_buy_no_peek(ctx)
    return ctx.phase == "player_choose_drinks" and self:mode(ctx) == "hell"
        and not ctx.peek_blocked and not self.no_peek
end

function D:offer_deal(deal_kind, params, price, ctx)
    ctx = self:_ctx(ctx)
    params = type(params) == "table" and params or {}
    local dc = self.cfg.deal
    local ok, code, msg = self:_gate("deal", ctx)
    if not ok then
        return err(code, msg)
    end
    if deal_kind == "no_peek" then
        if not self:can_buy_no_peek(ctx) then
            return err("DEAL_NOT_ALLOWED", "只有本桌允许偷看时，才能在确认酒组前请梵闭眼")
        end
    elseif ctx.phase ~= nil and ctx.phase ~= "player_turn" then
        return err("WRONG_PHASE", "只能在你的出牌阶段开价")
    end
    if not contains(dc.allowed_kinds, deal_kind) then
        return err("DEAL_NOT_ALLOWED", "吧台没有这笔买卖")
    end
    if self.pending then
        return err("DEAL_NOT_ALLOWED", "上一笔交易还没谈完")
    end
    if self.offers_this_deal >= (as_int(dc.max_offers_per_deal) or 1) then
        return err("DEAL_NOT_ALLOWED", "这一桌已经开过价了")
    end
    if self.deals_accepted_this_match >= (as_int(dc.max_accepted_per_match) or 2) then
        return err("DEAL_NOT_ALLOWED", "本局交易次数已用完")
    end
    local p = as_int(price)
    if p == nil or p < (as_int(dc.min_price) or 10) then
        return err("INVALID_PRICE", string.format("出价至少 %d 硬币", as_int(dc.min_price) or 10))
    end
    local coins = as_int(ctx.player_coins)
    if coins ~= nil and p > coins then
        return err("INSUFFICIENT_COINS", "硬币不够")
    end
    local parsed
    if deal_kind == "dialogue" then
        local m
        parsed, m = self:_parse_line(params.text)
        if not parsed then
            return err("DEAL_NOT_ALLOWED", m)
        end
        local bok, bmsg = self:_board(ctx)
        if not bok then
            return err("BOARD_STATE_UNSETTLED", bmsg)
        end
    elseif deal_kind == "dare" then
        local dok, dmsg, dcode = self:can_buy_dare(ctx)
        if not dok then
            return err(dcode, dmsg)
        end
    end
    self.deal_seq = self.deal_seq + 1
    self.offers_this_deal = self.offers_this_deal + 1
    local deal = {
        deal_id = string.format("deal_%03d", self.deal_seq), kind = deal_kind, price = p, counter_price = nil,
        text = parsed and parsed.text or nil, mode = parsed and parsed.mode or nil, state = "awaiting_goddess",
        deadline_at = self.clock() + (tonumber(dc.response_timeout_s) or 20), deal_index = self.deal_index,
        countered = false,
    }
    self.pending = deal
    local summary
    if deal_kind == "no_peek" then
        summary = string.format("亲爱的拍下 %d 硬币。「这回合，不许偷看。」", p)
    elseif deal_kind == "dare" then
        summary = string.format("吧台交易：亲爱的拍出 %d 硬币——你敢不敢推一杯给我？", p)
    else
        summary = string.format("吧台交易：亲爱的出 %d 硬币，想听你说「%s」。", p, deal_safe(deal.text))
    end
    self:_emit("deal_offered", "player", summary,
        { deal_id = deal.deal_id, kind = deal_kind, price = p, text = nullable(deal.text) })
    return ok_result({ deal = self:_deal_json(deal) })
end

--- ATOMIC settlement. -> result (outcome accepted|cancelled)
function D:_settle_deal(price, ctx, by)
    ctx = self:_ctx(ctx)
    local deal = self.pending
    local reason
    if deal.deal_index ~= self.deal_index then
        reason = "deal_changed"
    elseif not self:_mcp(ctx) then
        reason = "goddess_not_mcp"
    elseif self.deals_accepted_this_match >= (as_int(self.cfg.deal.max_accepted_per_match) or 2) then
        reason = "limit_reached"
    elseif as_int(ctx.player_coins) ~= nil and as_int(ctx.player_coins) < price then
        reason = "insufficient_coins"
    elseif deal.kind == "no_peek" then
        if not self:can_buy_no_peek(ctx) then reason = "peek_unavailable" end
    elseif not self:_board(ctx) then
        reason = "board_unsettled"
    elseif deal.kind == "dare" and not self:_dare_target_ok(ctx) then
        reason = "target_invalid"
    end
    if reason then
        local closed = self:_close_deal("cancelled", reason)
        return ok_result({ outcome = "cancelled", reason = reason, coins_to_deduct = 0,
                           deal = self:_deal_json(closed) })
    end
    deal.price_paid = price
    self.deals_accepted_this_match = self.deals_accepted_this_match + 1
    deal.state = "accepted"
    self.pending = nil
    local res = { outcome = "accepted", coins_to_deduct = price }
    self:_emit("deal_accepted", by, string.format("交易成立 · 钱我收了（%d 硬币）。", price),
        { deal_id = deal.deal_id, kind = deal.kind, price = price })
    if deal.kind == "no_peek" then
        self.no_peek = true
    elseif deal.kind == "dare" then
        local stage = self:_dare_stage(ctx)
        self.dare_used_by_stage[stage] = true
        self.dare = {
            status = "awaiting_push", position = nil, via_deal = true, deal_id = deal.deal_id, deal_price = price,
            deal_stage = stage,
            push_deadline_at = self.clock() + (tonumber(self.cfg.deal.response_timeout_s) or 20),
        }
        res.awaiting_push = true
    else
        local c = self:_add_constraint("deal", deal.mode, deal.text, deal.deal_id)
        res.constraint_id = c.id
    end
    res.deal = self:_deal_json(deal)
    return ok_result(res)
end

function D:goddess_respond_deal(deal_id, decision, counter_price, ctx)
    local deal = self.pending
    if not deal or deal.deal_id ~= deal_id then
        return err("DEAL_NOT_FOUND", "找不到这笔交易")
    end
    if deal.state ~= "awaiting_goddess" then
        return err("DEAL_NOT_ALLOWED", "这笔交易现在轮不到你回应")
    end
    if decision == "accept" then
        return self:_settle_deal(deal.price, ctx, "goddess")
    elseif decision == "reject" then
        local closed = self:_close_deal("rejected", "goddess_rejected")
        return ok_result({ outcome = "rejected", coins_to_deduct = 0, deal = self:_deal_json(closed) })
    elseif decision == "counter" then
        if deal.countered then
            return err("DEAL_NOT_ALLOWED", "只能还价一次")
        end
        local cp = as_int(counter_price)
        if cp == nil or cp <= deal.price then
            return err("INVALID_PRICE", "还价必须高于原价")
        end
        deal.countered = true
        deal.counter_price = cp
        deal.state = "awaiting_player"
        deal.deadline_at = self.clock() + (tonumber(self.cfg.deal.counter_timeout_s) or 15)
        self:_emit("deal_countered", "goddess", string.format("吧台交易：梵挑眉还价——%d 硬币，要不要？", cp),
            { deal_id = deal.deal_id, counter_price = cp })
        return ok_result({ outcome = "countered", coins_to_deduct = 0, deal = self:_deal_json(deal) })
    end
    return err("DEAL_NOT_ALLOWED", "decision 只能是 accept / reject / counter")
end

function D:player_respond_counter(deal_id, accept, ctx)
    local deal = self.pending
    if not deal or deal.deal_id ~= deal_id then
        return err("DEAL_NOT_FOUND", "找不到这笔交易")
    end
    if deal.state ~= "awaiting_player" then
        return err("DEAL_NOT_ALLOWED", "她还没有还价")
    end
    if not accept then
        local closed = self:_close_deal("rejected", "player_declined_counter")
        return ok_result({ outcome = "rejected", coins_to_deduct = 0, deal = self:_deal_json(closed) })
    end
    local res = self:_settle_deal(deal.counter_price, ctx, "player")
    if res.outcome == "cancelled" and res.reason == "insufficient_coins" then
        local e = err("INSUFFICIENT_COINS", "硬币不够，交易已撤单")
        e.deal_cancelled = true
        return e
    end
    return res
end

function D:cancel_pending_deal(reason)
    local deal = self.pending
    if not deal then
        return ok_result({ cancelled = false })
    end
    self:_close_deal("cancelled", reason or "player_locked_glass")
    return ok_result({ cancelled = true, deal_id = deal.deal_id })
end

-- ------------------------------------------------------------------------------------------------ balance tools

function D:apply_hard_goddess_floor(base_abv, raw_gain, g_max, is_hard, is_normal_positive, ctx)
    local raw, gm, base = num(raw_gain), num(g_max), num(base_abv)
    local hc = self.cfg.balance.hard_goddess_min_gain
    if not self:balance_active(ctx) or not hc.enabled or not is_hard or not is_normal_positive
        or raw == nil or gm == nil or base == nil or raw <= 0 then
        return raw_gain, 0
    end
    local ratio
    if base == 1 then
        ratio = tonumber(hc.light_ratio)
    elseif base >= 5 then
        ratio = tonumber(hc.heavy_ratio)
    end
    if not ratio or ratio <= 0 then
        return raw, 0
    end
    local floor_val = iceil(gm * ratio)
    if raw < floor_val then
        self:_emit("hard_floor_applied", nil, string.format("酒度 %d（梵饮用至少 +%d）", base, floor_val),
            { raw_gain = raw, final_gain = floor_val, floor = floor_val })
        return floor_val, floor_val
    end
    return raw, floor_val
end

function D:compute_rule_reroll_refund(prev_rule_id, new_rule_id, paid_cost, ctx)
    local rc = self.cfg.balance.rule_reroll_duplicate_refund
    local paid = num(paid_cost)
    if not self:balance_active(ctx) or not rc.enabled or prev_rule_id == nil or prev_rule_id ~= new_rule_id
        or paid == nil or paid <= 0 then
        return 0
    end
    local refund = ifloor(paid * (tonumber(rc.refund_ratio) or 0.60))
    if refund > 0 then
        self:_emit("rule_reroll_refunded", "player", string.format("重复提案 · 退还 %d 硬币", refund),
            { paid = paid, refund = refund, rule_id = new_rule_id })
    end
    return refund
end

local NATIVE_CHECK_EXTRA_REVEAL_CHANCES = { 0, 0.30, 0.60, 0.90 }

function D:check_extra_reveal_chance(level, ctx)
    local cc = self.cfg.balance.check_extra_reveal
    if not self.cfg.enabled or not cc.enabled or self:mode(ctx) ~= "hell" then
        return nil
    end
    local lv = as_int(level)
    local chances = cc.chances or {}
    if lv == nil or #chances == 0 then
        return nil
    end
    if lv < 1 then
        lv = 1
    elseif lv > #NATIVE_CHECK_EXTRA_REVEAL_CHANCES then
        lv = #NATIVE_CHECK_EXTRA_REVEAL_CHANCES
    end
    local native_chance = NATIVE_CHECK_EXTRA_REVEAL_CHANCES[lv]
    local chance = tonumber(chances[lv]) or native_chance
    return math.max(0, math.min(chance, native_chance)), native_chance
end

-- Called only when the native roll already opened an extra cup.
function D:roll_check_extra_reveal(level, rng_value, ctx)
    local chance, native_chance = self:check_extra_reveal_chance(level, ctx)
    if chance == nil then
        return nil, nil
    end
    local roll = rng_value
    if type(roll) ~= "number" then
        roll = math.random()
    end
    local keep_chance = native_chance > 0 and chance / native_chance or 0
    local revealed = roll < keep_chance
    self:_emit("check_extra_reveal_adjusted", "player",
        string.format("查验额外揭杯概率 %s：%s。", pct(chance), revealed and "多揭开了一杯" or "没有多揭"),
        { level = as_int(level) or level, chance = chance, revealed = revealed })
    return revealed, chance
end

-- ------------------------------------------------------------------------------------------------ snapshot

function D:_active_effect_json()
    local ae = self.active_effect
    if not ae then
        return json.null
    end
    if ae.effect == "goddess_first" then
        return json.object({ effect = ae.effect, stage = ae.stage, goddess_position = nullable(ae.goddess_position) })
    elseif ae.effect == "force_glass" then
        return json.object({ effect = ae.effect, position = ae.position })
    elseif ae.effect == "dialogue_only" then
        return json.object({ effect = ae.effect, mode = ae.mode, text = ae.text })
    end
    return json.object({ effect = ae.effect })
end

function D:snapshot_for_state(ctx)
    ctx = self:_ctx(ctx)
    local hyp_ok = self:_gate("hypnosis", ctx)
    local deal_ok = self:_gate("deal", ctx)
    local dare_ok = self:_gate("dare", ctx)
    local playable, reason, chance = self:hypnosis_playable(ctx)
    local hand = json.empty_array()
    for i, card in ipairs(self.mod_hand) do
        hand[#hand + 1] = json.object({
            index = i - 1, id = card.id, name = D.HYPNOSIS_NAME, playable = playable and true or false,
            unplayable_reason = playable and json.null or nullable(reason),
            min_alcohol = self:_min_alcohol(ctx), success_chance = chance,
        })
    end
    local _, stage = self:_chance_pts(ctx.goddess_stage)
    local allowed, constrained = self:allowed_goddess_glasses(nil)
    local active = json.empty_array()
    for _, c in ipairs(self.active) do
        active[#active + 1] = json.object({ id = c.id, source = c.source, kind = c.kind, text = c.text, status = c.status })
    end
    return json.object({
        enabled = self:balance_active(ctx),
        hypnosis_hand_phase = ctx.hypnosis_hand_phase == true,
        mode = self:mode(ctx),
        goddess_is_mcp = self:_mcp(ctx),
        deal_index = self.deal_index,
        cheers_count = self.cheers_count,
        deal_enabled = deal_ok and true or false,
        dare = json.object({
            enabled = dare_ok and true or false,
            uses_remaining = self:_dare_uses_remaining(ctx),
            bonus_uses_remaining = self:_dare_bonus_uses_remaining(),
            active_position = (self.dare.status == "active" or self.dare.status == "forced" or self.dare.status == "kept")
                and nullable(self.dare.position) or json.null,
            status = self.dare.status,
            via_deal = self.dare.via_deal == true,
            awaiting_push = self.dare.status == "awaiting_push",
            push_deadline_at = (self.dare.status == "awaiting_push") and nullable(self.dare.push_deadline_at) or json.null,
        }),
        hypnosis = json.object({
            enabled = hyp_ok and true or false,
            mod_hand = hand,
            mod_hand_count = #self.mod_hand,
            current_chance = chance,
            chance_stage = stage,
            pending_effect_choice = self.pending_effect_choice == true,
            available_effects = self:_available_effects(),
            kiss_sync_used = self.kiss_sync_used > 0,
            pukey_kiss = json.object({
                active = self:pukey_kiss_active(ctx),
                last_outcome = self.last_pukey_kiss and json.object(self.last_pukey_kiss) or json.null,
            }),
            ever_granted = self.ever_granted == true,
            casts_this_deal = self.casts_this_deal,
            active_effect = self:_active_effect_json(),
            rage_deals_remaining = self.rage_deals_remaining + self.rage_pending,
        }),
        goddess_allowed_positions = constrained and allowed or json.null,
        conflicting_native_cards = self:conflicting_native_cards(),
        active = active,
        pending_deal = self.pending and self:_deal_json(self.pending) or json.null,
        deals_this_deal = self.offers_this_deal,
        deals_accepted_this_match = self.deals_accepted_this_match,
    })
end

return D
