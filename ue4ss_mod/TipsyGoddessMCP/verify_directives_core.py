"""Offline Lua 5.4 suite for Scripts/directives.lua v2.0 (docs/directive_system_design.md §12 「离线 Lua」).

Called from verify_offline.py (`_run_directives_suite`) with an already-prepared lupa LuaRuntime whose
package.path points at Scripts/. Can also be run standalone:

    uv run --locked --extra dev python ue4ss_mod/TipsyGoddessMCP/verify_directives_core.py
"""

from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

MOD_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = MOD_DIR / "Scripts"

CONTRACT_TOP_KEYS = {
    "enabled", "mode", "goddess_is_mcp", "deal_index", "cheers_count", "dare", "hypnosis", "goddess_allowed_positions",
    "conflicting_native_cards", "active", "pending_deal", "deals_this_deal", "deals_accepted_this_match",
}
CONTRACT_DARE_KEYS = {"enabled", "uses_remaining", "bonus_uses_remaining", "active_position", "status", "via_deal"}
CONTRACT_HYP_KEYS = {
    "enabled", "mod_hand", "mod_hand_count", "current_chance", "chance_stage", "pending_effect_choice",
    "available_effects", "kiss_sync_used", "pukey_kiss", "ever_granted", "casts_this_deal", "active_effect",
    "rage_deals_remaining",
}
CONTRACT_CARD_KEYS = {"index", "id", "name", "playable", "unplayable_reason", "min_alcohol", "success_chance"}
CONTRACT_DEAL_KEYS = {"deal_id", "kind", "price", "counter_price", "text", "state", "deadline_at", "deal_index"}
CONTRACT_EVENTS = {
    "hypnosis_granted", "hypnosis_cast", "hypnosis_effect_chosen", "hypnosis_chance_reset", "kiss_sync_applied",
    "goddess_first_locked", "force_glass_capped", "no_drink_taunt_reward", "goddess_rage",
    "dare_pushed", "dare_resolved", "deal_offered", "deal_countered", "deal_accepted", "deal_rejected",
    "deal_expired", "deal_cancelled", "rule_reroll_refunded", "hard_floor_applied", "check_extra_reveal_adjusted",
    "pukey_kiss_adjusted",
}
ALL3 = ["left", "center", "right"]
CONFLICTS = ["DA_SkillItemV2_0002", "DA_SkillItemV2_0005", "DA_SkillItemV2_0006"]


def run_directives_suite(lua) -> list[str]:  # noqa: C901 - one linear scenario script
    errors: list[str] = []
    try:
        from lupa.lua54 import lua_type
    except ImportError:  # pragma: no cover
        from lupa import lua_type  # type: ignore[no-redef]

    D = lua.eval('(require("directives"))')
    ljson = lua.eval('(require("json"))')
    full_cfg = lua.eval('(require("config"))')
    G = lua.globals()
    G.__dir_now = 1000
    clock = lua.eval("function() return _G.__dir_now end")
    all_events: list[dict] = []

    def set_now(t):
        G.__dir_now = t

    def to_lua(v):
        if isinstance(v, dict):
            return lua.table_from({k: to_lua(x) for k, x in v.items() if x is not None})
        if isinstance(v, (list, tuple)):
            return lua.table_from([to_lua(x) for x in v])
        return v

    def py(v):
        if lua_type(v) == "table":
            return json.loads(ljson.encode(v))
        return v

    def call(obj, name, *args):
        r = obj[name](obj, *[to_lua(a) for a in args])
        r = r if isinstance(r, tuple) else (r,)
        return tuple(py(x) for x in r)

    def one(obj, name, *args):
        return call(obj, name, *args)[0]

    def check(cond, msg):
        if not cond:
            errors.append(f"directives: {msg}")

    def drained(d):
        evs = one(d, "drain_events") or []
        all_events.extend(evs)
        return evs

    def types(d):
        return [e["type"] for e in drained(d)]

    def cfg_with(lua_patch: str):
        """Fresh config copy with a Lua statement applied to `c` (the directives section)."""
        return lua.eval(
            "function(base) local function cp(v) if type(v) ~= 'table' then return v end local o = {} "
            "for k, x in pairs(v) do o[k] = cp(x) end return o end local full = cp(base) local c = full.directives "
            + lua_patch + " return full end"
        )(full_cfg)

    def new_d(mcp=True, deal=None, stage="A", cfg=None, hell=True):
        d = D.new(cfg if cfg is not None else full_cfg, clock)
        call(d, "set_context", {"hell_mode": hell, "pure_battle": False})
        if mcp:
            call(d, "on_goddess_mode_changed", True)
        if deal is not None:
            call(d, "on_deal_start", deal, stage)
        drained(d)
        return d

    def ctx(**kw):
        base = {"phase": "player_turn", "player_alcohol": 20, "goddess_stage": "A", "player_coins": 450,
                "glasses": list(ALL3), "hell_mode": True}
        base.update(kw)
        return base

    def snap(d, c=None):
        return one(d, "snapshot_for_state", c) if c is not None else one(d, "snapshot_for_state")

    def grant(d):
        ok, _ = call(d, "grant_hypnosis", "debug")
        assert ok, "debug grant failed"
        drained(d)

    def cast(d, roll, **kw):
        r = one(d, "cast_hypnosis", ctx(**kw), roll)
        return r

    def succeed_into_choice(d, **kw):
        grant(d)
        r = cast(d, 0.0, **kw)
        assert r["ok"] and r["success"], r
        drained(d)
        return r

    try:
        # ================================================================== 0. config / protocol / snapshot shape
        check(full_cfg.protocol_version == "1.2", "config.protocol_version must be 1.2")
        check(full_cfg.supported_protocol_versions["1.2"] is True, "1.2 must be an accepted protocol version")
        dc = full_cfg.directives
        check(dc.hypnosis.success_by_stage.B == 0.65 and dc.hypnosis.min_alcohol == 8
              and dc.deal.max_accepted_per_match == 2 and dc.dare.enabled is True
              and dc.balance.check_extra_reveal.chances[3] == 0.35, "config.directives must be the §9 block")
        check(dc.hypnosis.resistance_per_success is None and dc.reject_keywords is None,
              "v1.1 keys (resistance/reject_keywords) must be gone from config")

        d = new_d(deal=1)
        s = snap(d)
        check(set(s) >= CONTRACT_TOP_KEYS, f"snapshot top keys missing: {CONTRACT_TOP_KEYS - set(s)}")
        check(set(s["dare"]) >= CONTRACT_DARE_KEYS, f"dare keys {s['dare']}")
        check(set(s["hypnosis"]) >= CONTRACT_HYP_KEYS, f"hypnosis keys missing {CONTRACT_HYP_KEYS - set(s['hypnosis'])}")
        check(s["deal_index"] == 1 and s["cheers_count"] == 0 and s["goddess_is_mcp"] is True and s["enabled"] is True,
              f"snapshot counters {s}")
        check(s["dare"]["status"] == "none" and s["dare"]["uses_remaining"] == 1 and s["dare"]["active_position"] is None,
              f"dare initial {s['dare']}")
        check(s["hypnosis"]["available_effects"] == ["goddess_first", "force_glass", "kiss_sync", "no_drink_taunt"], f"available_effects {s['hypnosis']}")
        enc = ljson.encode(lua.eval("function(d) return d:snapshot_for_state() end")(d))
        for frag in ('"mod_hand":[]', '"active":[]', '"conflicting_native_cards":[]', '"pending_deal":null',
                     '"goddess_allowed_positions":null', '"active_effect":null', '"available_effects":["'):
            check(frag in enc, f"snapshot JSON must contain {frag}: {enc[:200]}")
        grant(d)
        s = snap(d, ctx(goddess_stage="B"))
        card = s["hypnosis"]["mod_hand"][0]
        check(set(card) >= CONTRACT_CARD_KEYS and card["index"] == 0 and card["id"] == "MOD_HYPNOSIS"
              and card["name"] == "催眠" and card["playable"] is True and card["unplayable_reason"] is None
              and card["min_alcohol"] == 8 and card["success_chance"] == 0.65, f"mod_hand card {card}")
        check(s["hypnosis"]["mod_hand_count"] == 1 and s["hypnosis"]["chance_stage"] == "B"
              and s["hypnosis"]["current_chance"] == 0.65, f"hypnosis chance fields {s['hypnosis']}")
        s = snap(d, ctx(brain_fog=True, player_alcohol=27))
        card = s["hypnosis"]["mod_hand"][0]
        check(card["playable"] is False and card["min_alcohol"] == 28 and "醉酒度不足" in card["unplayable_reason"],
              f"brain fog card {card}")

        # board validation helper
        def cb(glasses):
            r = D.check_board(to_lua(glasses))
            return py(r[0] if isinstance(r, tuple) else r)

        check(cb(["left", "center", "right"]) == ALL3, "check_board ok")
        check(cb(["left", "left", "right"]) is None, "duplicate position → unsettled")
        check(cb([{"id": "a", "position": "left"}, {"id": "a", "position": "left"},
                  {"id": "b", "position": "right"}]) == ["left", "right"], "same object deduped")
        check(cb([{"id": str(i), "position": p} for i, p in enumerate(["left", "center", "right", "left"])]) is None,
              "4 glasses → unsettled")
        check(cb(["left", "top"]) is None, "invalid position → unsettled")

        # ================================================================== 1. hypnosis acquisition
        # gating: native goddess / pure battle
        dn = new_d(mcp=False, deal=1)
        ok, reason = call(dn, "grant_hypnosis", "debug")
        check(ok is False, "native goddess: no hypnosis card")
        okp, _, _, code = call(dn, "hypnosis_playable", ctx())
        check(okp is False and code == "DIRECTIVES_DISABLED", f"native goddess playable code {code}")
        for pure in (True, False):
            for mode, mcp, peek in (("native", False, True), ("chaos", True, False), ("hell", True, True)):
                dm = new_d(mcp=mcp, hell=peek, deal=1)
                mode_ctx = ctx(pure_battle=pure, hell_mode=peek)
                state = snap(dm, mode_ctx)
                check(state["mode"] == mode and state["enabled"] == mcp
                      and state["hypnosis"]["enabled"] == mcp and state["deal_enabled"] == mcp
                      and state["dare"]["enabled"] == (mode == "hell"), f"mode matrix {mode} pure={pure}")
                check(call(dm, "grant_hypnosis", "debug", mode_ctx)[0] == mcp, f"grants in {mode} pure={pure}")
                check(one(dm, "apply_hard_goddess_floor", 5, 5, 252, True, True, mode_ctx) == (8 if mcp else 5),
                      f"hard floor in {mode} pure={pure}")
                check(one(dm, "compute_rule_reroll_refund", "a", "a", 50, mode_ctx) == (30 if mcp else 0),
                      f"reroll refund in {mode} pure={pure}")
                check(one(dm, "clamp_force_glass_gain", 50, 108, mode_ctx) == (32 if mode == "hell" else 50),
                      f"force glass cap in {mode} pure={pure}")
                check(one(dm, "check_extra_reveal_chance", 2, mode_ctx) == (0.20 if mode == "hell" else None),
                      f"check reveal nerf in {mode} pure={pure}")

        # 75% drop from DA_Drink_0070
        d = new_d(deal=1)
        r = one(d, "on_cheers_settled", 1, "A", "DA_Drink_0070", False, 0.749)
        check(r["granted"] is True and r["grant_source"] == "drink", f"drink drop {r}")
        evs = drained(d)
        check([e["type"] for e in evs] == ["hypnosis_granted"] and evs[0]["data"]["source"] == "drink", f"{evs}")
        r = one(d, "on_cheers_settled", 2, "A", "DA_Drink_0070", False, 0.0)
        check(r["granted"] is False and snap(d)["hypnosis"]["mod_hand_count"] == 1, "max_held = 1")
        r = one(d, "on_cheers_settled", 2, "A", "DA_Drink_0070", False, 0.0)
        check(r["changed"] is False, "same cheers_count is a no-op")
        d = new_d(deal=1)
        check(one(d, "on_cheers_settled", 1, "A", "DA_Drink_0070", False, 0.75)["granted"] is False, "roll 0.75 → no drop")
        check(one(d, "on_cheers_settled", 2, "A", "DA_Drink_0070", True, 0.0)["granted"] is False, "busted → no drop")
        check(one(d, "on_cheers_settled", 3, "A", "DA_Drink_0010", False, 0.0)["granted"] is False, "other drink")
        check(not one(d, "on_cheers_settled", 4, "A", None, False, None)["granted"], "busted cheers did not count")
        check(one(d, "on_cheers_settled", 5, "A", None, False, None)["grant_source"] == "pity", "4th surviving cheers → pity")
        check(types(d) == ["hypnosis_granted"], "pity event")
        for cc in range(6, 11):
            check(not one(d, "on_cheers_settled", cc, "A", None, False, None)["granted"], "no stockpiling")
        call(d, "on_deal_start", 2, "A")
        r = cast(d, 0.99)
        check(r["ok"] and r["success"] is False, f"cast with pity card {r}")
        for cc in range(11, 14):
            check(not one(d, "on_cheers_settled", cc, "A", None, False, None)["granted"], "fresh pity counter")
        check(one(d, "on_cheers_settled", 14, "A", None, False, None)["grant_source"] == "pity", "repeat pity")
        d = new_d(deal=1)
        for cc in range(1, 4):
            one(d, "on_cheers_settled", cc, "A", None, False, None)
        check(one(d, "on_cheers_settled", 4, "A", "DA_Drink_0070", False, 0.1)["grant_source"] == "drink",
              "drink takes priority on fourth cheer")
        check(types(d) == ["hypnosis_granted"], "grant exactly once")
        check(snap(d)["hypnosis"]["ever_granted"] is True, "ever_granted flag")

        # ================================================================== 2. hypnosis playable / cast
        d = new_d(deal=1)
        ok, reason, chance, code = call(d, "hypnosis_playable", ctx())
        check(ok is False and code == "HYPNOSIS_NOT_PLAYABLE" and "没有" in reason, f"no card {reason}")
        grant(d)
        for stage, want in (("A", 0.55), ("B", 0.65), ("C", 0.80)):
            ok, _, chance, _ = call(d, "hypnosis_playable", ctx(goddess_stage=stage))
            check(ok is True and chance == want, f"stage {stage} base chance {chance} != {want}")
        ok, reason, _, code = call(d, "hypnosis_playable", ctx(phase="player_select_glass"))
        check(ok is False and code == "HYPNOSIS_NOT_PLAYABLE" and "出牌阶段" in reason, f"phase {reason}")
        ok, reason, _, _ = call(d, "hypnosis_playable", ctx(player_alcohol=7))
        check(ok is False and "醉酒度不足" in reason, "min alcohol 8")
        check(call(d, "hypnosis_playable", ctx(player_alcohol=8))[0] is True, "alcohol 8 is enough")
        check(call(d, "hypnosis_playable", ctx(player_alcohol=27, brain_fog=True))[0] is False, "brain fog 28")
        check(call(d, "hypnosis_playable", ctx(player_alcohol=28, brain_fog=True))[0] is True, "brain fog 28 ok")
        ok, reason, _, _ = call(d, "hypnosis_playable", ctx(trick_tax_active=True, trick_tax_cost=30, player_coins=20))
        check(ok is False and "诡计税" in reason, "trick tax unaffordable")
        # board unsettled → nothing consumed
        r = cast(d, 0.0, glasses=["left", "center", "right", "left"])
        check(r["ok"] is False and r["error_code"] == "BOARD_STATE_UNSETTLED", f"unsettled cast {r}")
        check(snap(d)["hypnosis"]["mod_hand_count"] == 1 and snap(d)["hypnosis"]["casts_this_deal"] == 0,
              "unsettled cast must not consume the card")
        check(drained(d) == [], "no events on rejected cast")
        # success at A: 55 → 45, trick tax reported
        r = cast(d, 0.54, trick_tax_active=True, trick_tax_cost=30, player_coins=100)
        check(r["ok"] and r["success"] is True and r["chance"] == 0.55 and r["next_chance"] == 0.45
              and r["trick_tax_cost"] == 30 and r.get("grant_card") is None and r["grant_count"] == 0
              and r["pending_effect_choice"] is True, f"success cast {r}")
        evs = drained(d)
        check([e["type"] for e in evs] == ["hypnosis_cast"] and evs[0]["data"]["success"] is True
              and evs[0]["data"]["grant_card"] is None and evs[0]["data"]["roll"] == 0.54
              and evs[0]["data"]["next_chance"] == 0.45, f"cast event {evs}")
        s = snap(d)
        check(s["hypnosis"]["pending_effect_choice"] is True and s["hypnosis"]["mod_hand_count"] == 0
              and s["hypnosis"]["casts_this_deal"] == 1 and s["hypnosis"]["current_chance"] == 0.45, f"after cast {s}")
        # one cast per deal_index (new card same deal)
        r = one(d, "choose_hypnosis_effect", "dialogue_only", {"text": "叫我亲爱的"}, ctx())
        check(not r["ok"] and r["error_code"] == "EFFECT_NOT_ALLOWED", "chat is not a fifth choice")
        check(one(d, "choose_hypnosis_effect", "goddess_first", {}, ctx())["ok"], "can still pick a real effect")
        grant(d)
        ok, reason, _, _ = call(d, "hypnosis_playable", ctx())
        check(ok is False and "本桌已打过" in reason, f"max 1 cast per deal: {reason}")
        call(d, "on_deal_start", 1, "A")  # same deal again → no-op, still blocked
        check(call(d, "hypnosis_playable", ctx())[0] is False, "re-firing deal_index must not reset the cast limit")
        # failure at A: 45 → 55, bad buzz, no immunity
        call(d, "on_deal_start", 2, "A")
        drained(d)
        r = cast(d, 0.45)
        check(r["success"] is False and r["chance"] == 0.45 and r["next_chance"] == 0.55
              and r["grant_card"] == "DA_SkillItemV2_0201" and r["grant_count"] == 1
              and r["pending_effect_choice"] is False, f"failure cast {r}")
        evs = drained(d)
        check(evs[-1]["type"] == "hypnosis_cast" and evs[-1]["data"]["grant_card"] == "DA_SkillItemV2_0201"
              and evs[-1]["data"]["grant_count"] == 1, f"fail event {evs}")
        check(one(d, "choose_hypnosis_effect", "kiss_sync", {}, ctx())["error_code"] == "HYPNOSIS_NO_PENDING_CHOICE",
              "failure → no pending choice")
        call(d, "on_deal_start", 3, "A")
        grant(d)
        check(call(d, "hypnosis_playable", ctx())[0] is True, "no immunity after a failure (next deal castable)")
        # clamp [30, 90]
        d = new_d(deal=1, stage="A")
        seq = []
        for i in range(5):
            call(d, "on_deal_start", 10 + i, "A")
            grant(d)
            r = cast(d, 0.0)
            seq.append(r["next_chance"])
            call(d, "choose_hypnosis_effect", "goddess_first", {}, ctx())
        check(seq == [0.45, 0.35, 0.3, 0.3, 0.3], f"success clamp to 30%: {seq}")
        d = new_d(deal=1, stage="C")
        seq = []
        for i in range(3):
            call(d, "on_deal_start", 10 + i, "C")
            grant(d)
            seq.append(cast(d, 0.999, goddess_stage="C")["next_chance"])
        check(seq == [0.9, 0.9, 0.9], f"failure clamp to 90%: {seq}")
        # stage change resets the modifier (cheers, deal start, explicit, 恶魔谕令 C→B)
        d = new_d(deal=1, stage="A")
        grant(d)
        cast(d, 0.0)
        drained(d)
        check(snap(d)["hypnosis"]["current_chance"] == 0.45, "modifier applied")
        one(d, "on_cheers_settled", 1, "B", None, False, None)
        evs = drained(d)
        check([e["type"] for e in evs] == ["hypnosis_chance_reset"] and evs[0]["data"] == {"stage": "B", "chance": 0.65},
              f"stage reset event {evs}")
        check(snap(d, ctx(goddess_stage="B"))["hypnosis"]["current_chance"] == 0.65, "reset to B base")
        call(d, "on_deal_start", 2, "B")
        grant(d)
        cast(d, 0.99, goddess_stage="B")  # fail → 75
        drained(d)
        call(d, "on_deal_start", 3, "C")
        check(types(d) == ["hypnosis_chance_reset"] and snap(d, ctx(goddess_stage="C"))["hypnosis"]["current_chance"] == 0.8,
              "deal start stage change resets")
        r = one(d, "on_goddess_stage_changed", "B")
        check(r["chance_reset"] is True and types(d) == ["hypnosis_chance_reset"], "恶魔谕令 C→B reset")
        check(one(d, "on_goddess_stage_changed", "B")["chance_reset"] is False, "same stage: no reset")
        # cast with a stage change in ctx resets before rolling
        d = new_d(deal=1, stage="A")
        grant(d)
        cast(d, 0.0)
        call(d, "choose_hypnosis_effect", "goddess_first", {}, ctx())
        call(d, "on_deal_start", 2, "A")
        grant(d)
        drained(d)
        r = cast(d, 0.99, goddess_stage="C")
        check(r["chance"] == 0.8 and r["next_chance"] == 0.9, f"ctx stage change before roll {r}")

        # ================================================================== 3. four effects and chat
        # --- goddess_first
        d = new_d(deal=1)
        succeed_into_choice(d)
        r = one(d, "choose_hypnosis_effect", "goddess_first", {}, ctx())
        check(r["ok"] and r["active_effect"] == {"effect": "goddess_first", "stage": "awaiting_goddess", "goddess_position": None},
              f"goddess_first {r}")
        evs = drained(d)
        check([e["type"] for e in evs] == ["hypnosis_effect_chosen"] and evs[0]["data"]["effect"] == "goddess_first",
              f"chosen event {evs}")
        check(one(d, "conflicting_native_cards") == CONFLICTS, "goddess_first conflicts")
        check(call(d, "native_card_allowed", "DA_SkillItemV2_0002")[0] is False, "双杯双饮 greyed")
        check(call(d, "native_card_allowed", "DA_SkillItemV2_0001")[0] is False, "no more cards while she picks")
        check(call(d, "can_push_glass", ctx(phase="goddess_shuffle_window", peeked_this_window=True))[0] is False,
              "no dare while goddess_first is active")
        a, c = call(d, "allowed_goddess_glasses", ALL3)
        check(a == ALL3 and c is True, f"awaiting: all 3 glasses {a}")
        check(snap(d)["goddess_allowed_positions"] == ALL3, "snapshot allowed during awaiting_goddess")
        check(one(d, "on_goddess_first_pick", "left", ALL3)["ok"] and types(d) == ["goddess_first_locked"], "lock")
        check(call(d, "allowed_goddess_glasses", ALL3) == (["left"], True), "locked: her glass only")
        check(one(d, "allowed_player_glasses", ALL3) == ["center", "right"], "player picks from the other 2")
        check(call(d, "native_card_allowed", "DA_SkillItemV2_0001")[0] is False, "no cards after lock")
        ok, e = call(d, "validate_goddess_glass", "center", ALL3)
        check(ok is False and e["error_code"] == "DIRECTIVE_VIOLATION", "violation after lock")
        check(snap(d)["hypnosis"]["active_effect"]["goddess_position"] == "left", "snapshot goddess_position")
        # conflict with an already played native card
        d = new_d(deal=1)
        call(d, "on_player_card_played", "DA_SkillItemV2_0005")
        succeed_into_choice(d)
        r = one(d, "choose_hypnosis_effect", "goddess_first", {}, ctx())
        check(r["ok"] is False and r["error_code"] == "EFFECT_NOT_ALLOWED", f"conflict with 错乱之钟 {r}")
        check("goddess_first" not in snap(d)["hypnosis"]["available_effects"], "available_effects hides conflicts")
        check(snap(d)["hypnosis"]["pending_effect_choice"] is True, "rejected choice keeps the pending choice")

        # --- force_glass
        d = new_d(deal=1)
        succeed_into_choice(d)
        r = one(d, "choose_hypnosis_effect", "force_glass", {"target_position": "top"}, ctx())
        check(r["error_code"] == "EFFECT_NOT_ALLOWED", "bad position")
        r = one(d, "choose_hypnosis_effect", "force_glass", {"target_position": "right"},
                ctx(glasses=["left", "center"]))
        check(r["error_code"] == "EFFECT_NOT_ALLOWED", "glass not on the board")
        r = one(d, "choose_hypnosis_effect", "force_glass", {"target_position": "right"},
                ctx(glasses=["left", "center", "right", "right"]))
        check(r["error_code"] == "BOARD_STATE_UNSETTLED", "unsettled board at choose")
        r = one(d, "choose_hypnosis_effect", "force_glass", {"target_position": "right"}, ctx())
        check(r["ok"] and r["position"] == "right" and r["active_effect"] == {"effect": "force_glass", "position": "right"},
              f"force_glass {r}")
        evs = drained(d)
        check(evs[0]["type"] == "hypnosis_effect_chosen" and evs[0]["data"] == {"effect": "force_glass",
                                                                                 "position": "right"}, f"{evs}")
        check(call(d, "allowed_goddess_glasses", ALL3) == (["right"], True), "force_glass constrains goddess")
        check(snap(d)["goddess_allowed_positions"] == ["right"], "snapshot allowed = right")
        check(one(d, "allowed_player_glasses", ALL3) == ["left", "center"], "player can't take the forced glass")
        check(one(d, "conflicting_native_cards") == CONFLICTS, "force_glass conflicts")
        check(call(d, "native_card_allowed", "DA_SkillItemV2_0001")[0] is False, "force_glass ends the hand")
        check(call(d, "validate_goddess_glass", "right", ALL3)[0] is True, "goddess drinks forced glass")
        check(call(d, "clamp_force_glass_gain", 50, 108) == (32, True), "108 max → cap +32")
        check(types(d) == ["force_glass_capped"], "capped event")
        check(call(d, "clamp_force_glass_gain", 81, 252) == (75, True), "252 max → cap +75 (81 → 75)")
        evs = drained(d)
        check(evs[0]["data"] == {"raw_gain": 81, "capped_gain": 75}, f"capped data {evs}")
        check(call(d, "clamp_force_glass_gain", 20, 252) == (20, False) and drained(d) == [], "under cap untouched")
        check(call(d, "clamp_force_glass_gain", -9, 252) == (-9, False), "恶魔谕令 negative gain not touched")
        check(call(d, "clamp_force_glass_gain", 0, 252) == (0, False), "zero gain untouched")
        g = call(d, "clamp_force_glass_gain", 100, 252)[0]
        check(178 + g == 253 and 178 + g > 252, "残血斩杀: 178 + 75 = 253 still busts")
        drained(d)
        call(d, "on_deal_start", 2, "A")
        check(snap(d)["hypnosis"]["active_effect"] is None and snap(d)["goddess_allowed_positions"] is None,
              "force_glass never carries to the next table")

        # --- kiss_sync (pure)
        kc = lambda *a: call(d, "compute_kiss_sync", *a)  # noqa: E731
        check(kc(60, 100, 50, 252) == (60, 152), f"raise goddess without the old gain cap: {kc(60, 100, 50, 252)}")
        check(kc(60, 100, 140, 252) == (60, 152), "round goddess ratio upward")
        check(kc(60, 100, 200, 252) == (80, 200), "round player ratio upward")
        check(kc(5, 100, 250, 252) == (99, 250), "raise player unlimited, max-1")
        check(kc(99, 100, 10, 108) == (99, 107), f"goddess target holds at max-1: {kc(99, 100, 10, 108)}")
        check(kc(100, 100, 240, 252) == (100, 251), "goddess at most max-1")
        check(kc(50, 100, 126, 252) == (50, 126), "equal ratios unchanged")
        check(kc(1, 3, 84, 252) == (1, 84), "exact ratio compare (1/3 vs 84/252)")
        # kiss_sync choose
        d = new_d(deal=1)
        succeed_into_choice(d)
        r = one(d, "choose_hypnosis_effect", "kiss_sync", {}, ctx())
        check(r["error_code"] == "EFFECT_NOT_ALLOWED" and snap(d)["hypnosis"]["kiss_sync_used"] is False,
              "kiss without alcohol data → rejected, not consumed")
        r = one(d, "choose_hypnosis_effect", "kiss_sync", {},
                ctx(player_alcohol=60, player_max_alcohol=100, goddess_alcohol=50, goddess_max_alcohol=252))
        check(r["ok"] and r["player_alcohol"] == 60 and r["goddess_alcohol"] == 152 and r["goddess_changed"] is True
              and r["player_changed"] is False, f"kiss choose {r}")
        evs = drained(d)
        check([e["type"] for e in evs] == ["hypnosis_effect_chosen", "kiss_sync_applied"]
              and evs[1]["data"] == {"player_before": 60, "player_after": 60, "goddess_before": 50,
                                     "goddess_after": 152}, f"kiss events {evs}")
        check(snap(d)["hypnosis"]["kiss_sync_used"] is True, "kiss used")
        check("kiss_sync" not in snap(d)["hypnosis"]["available_effects"], "kiss hidden after use")
        check(call(d, "native_card_allowed", "DA_SkillItemV2_0001")[0] is False, "kiss ends the table")
        call(d, "on_deal_start", 2, "A")
        check(snap(d)["hypnosis"]["pukey_kiss"] == {"active": True, "last_outcome": None},
              "the Pukey Kiss modifier persists after the table advances")
        for roll, outcome, player, goddess in ((0.49, "success", 0, 9), (0.50, "split", 5, 4)):
            result = one(d, "roll_pukey_kiss", 9, 2, roll)
            check(result == {"outcome": outcome, "player_gain": player, "goddess_gain": goddess,
                             "raw_gain": 9, "deal_index": 2, "cheers_count": 2}, f"Pukey Kiss outcome: {result}")
            call(d, "record_pukey_kiss", result)
            check(snap(d)["hypnosis"]["pukey_kiss"]["last_outcome"] == result, "last outcome is public")
            evs = drained(d)
            check(evs[-1]["type"] == "pukey_kiss_adjusted" and evs[-1]["data"] == result, "Pukey Kiss event")
        call(d, "on_goddess_mode_changed", False)
        check(one(d, "roll_pukey_kiss", 9, 3, 0.50) is None
              and snap(d)["hypnosis"]["pukey_kiss"] == {"active": False, "last_outcome": result},
              "switching to native immediately disables the modifier and keeps the match memory")
        call(d, "on_goddess_mode_changed", True)
        check(snap(d)["hypnosis"]["pukey_kiss"]["active"] is True, "switching back resumes the match modifier")
        succeed_into_choice(d)
        r = one(d, "choose_hypnosis_effect", "kiss_sync", {},
                ctx(player_alcohol=60, player_max_alcohol=100, goddess_alcohol=50, goddess_max_alcohol=252))
        check(r["error_code"] == "EFFECT_NOT_ALLOWED", "kiss once per match")
        # kiss is only spent when chosen after a success
        d = new_d(deal=1)
        grant(d)
        cast(d, 0.99)
        call(d, "on_deal_start", 2, "A")
        succeed_into_choice(d)
        call(d, "choose_hypnosis_effect", "goddess_first", {}, ctx())
        check(snap(d)["hypnosis"]["kiss_sync_used"] is False, "failed cast / other effect keep kiss available")
        call(d, "on_match_end", "test")
        check(snap(d)["hypnosis"]["kiss_sync_used"] is False, "match end resets kiss")

        # --- no_drink_taunt
        d = new_d(deal=1)
        succeed_into_choice(d)
        r = one(d, "choose_hypnosis_effect", "no_drink_taunt", {}, ctx())
        check(r["ok"] and r["goddess_skips_drink"] is True and r["fill_rule_gauge"] is True
              and r["proposal_count"] == 1 and r["rage_deals"] == 1
              and r["remove_free_drink_reroll_next_deal"] is True and r["reward_coins_if_player_survives"] == 200,
              f"taunt result {r}")
        evs = drained(d)
        check([e["type"] for e in evs] == ["hypnosis_effect_chosen", "goddess_rage"]
              and evs[1]["data"] == {"deals_remaining": 1}, f"taunt events {evs}")
        check(one(d, "conflicting_native_cards") == CONFLICTS + ["DA_SkillItemV2_0009"], "taunt blocks pukey kiss too")
        check(call(d, "native_card_allowed", "DA_SkillItemV2_0009")[0] is False, "no 呕吐之吻 escape")
        check(snap(d)["hypnosis"]["rage_deals_remaining"] == 1, "rage pending shown")
        r = one(d, "on_cheers_settled", 1, "A", None, False, None)
        check(r["reward_coins"] == 200 and types(d) == ["no_drink_taunt_reward"], f"+200 reward {r}")
        check(one(d, "on_cheers_settled", 2, "A", None, False, None)["reward_coins"] == 0, "reward once")
        r = one(d, "on_deal_start", 2, "A")
        check(r["rage_active"] is True and r["remove_free_drink_reroll"] is True, f"rage next deal {r}")
        check(snap(d)["hypnosis"]["rage_deals_remaining"] == 1 and snap(d)["hypnosis"]["active_effect"] is None,
              "rage table")
        r = one(d, "on_deal_start", 3, "A")
        check(r["rage_active"] is False and r["remove_free_drink_reroll"] is False
              and snap(d)["hypnosis"]["rage_deals_remaining"] == 0, "rage lasts exactly 1 table")
        d = new_d(deal=1)
        succeed_into_choice(d)
        call(d, "choose_hypnosis_effect", "no_drink_taunt", {}, ctx())
        drained(d)
        check(one(d, "on_cheers_settled", 1, "A", None, True, None)["reward_coins"] == 0
              and "no_drink_taunt_reward" not in types(d), "busted player gets no reward")
        d = new_d(deal=1)
        call(d, "on_player_card_played", "DA_SkillItemV2_0009")
        succeed_into_choice(d)
        check(one(d, "choose_hypnosis_effect", "no_drink_taunt", {}, ctx())["error_code"] == "EFFECT_NOT_ALLOWED",
              "taunt conflicts with an already played 呕吐之吻")

        # --- dialogue_only
        d = new_d(deal=1)
        grant(d)
        call(d, "offer_deal", "dialogue", {"text": "说点好听的"}, 10, ctx())
        check(snap(d)["hypnosis"]["mod_hand_count"] == 1, "normal chat / deal never eats the hypnosis card")
        call(d, "cancel_pending_deal", "test")
        def chat_cast(text):
            return one(d, "cast_hypnosis", ctx(), 0.0, {"direct_effect": "dialogue_only", "text": text})

        drained(d)
        r = chat_cast("说“我输给你了亲爱的”")["effect_result"]
        check(r["ok"] and r["mode"] == "exact" and r["text"] == "我输给你了亲爱的" and r["ends_card_phase"] is False
              and r["active_effect"] == {"effect": "dialogue_only", "mode": "exact", "text": "我输给你了亲爱的"},
              f"exact line {r}")
        evs = drained(d)
        check(evs[1]["data"] == {"effect": "dialogue_only", "mode": "exact", "text": "我输给你了亲爱的"}, f"{evs}")
        s = snap(d)
        check(s["active"] == [{"id": r["constraint_id"], "source": "hypnosis", "kind": "say_line",
                               "text": "我输给你了亲爱的", "status": "active"}], f"active {s['active']}")
        check(call(d, "pending_forced_line") == ("我输给你了亲爱的", r["constraint_id"]), "pending forced line")
        check(call(d, "native_card_allowed", "DA_SkillItemV2_0001")[0] is True, "dialogue_only keeps card phase")
        check(one(d, "on_goddess_dialogue", "哼，才不会说呢") == [], "line not said yet")
        check(one(d, "on_goddess_dialogue", "好吧……我输给你了亲爱的。") == [r["constraint_id"]], "line fulfilled")
        check(snap(d)["active"][0]["status"] == "fulfilled" and call(d, "pending_forced_line")[0] is None, "fulfilled")
        for text, mode in (("用撒娇的语气叫我主人", "tone"),
                           ("「" + "很" * 21 + "」", "tone"),
                           ("'叫我主人'", "exact")):
            call(d, "on_deal_start", one(d, "snapshot_for_state")["deal_index"] + 1, "A")
            grant(d)
            r = chat_cast(text)["effect_result"]
            check(r["ok"] and r["mode"] == mode, f"dialogue mode for {text!r}: {r}")
        call(d, "on_deal_start", 99, "A")
        s = snap(d)
        check(all(c["status"] in ("ended", "fulfilled") for c in s["active"]) and len(s["active"]) == 1,
              f"soft constraints end at the next table (约定结束) {s['active']}")
        grant(d)
        for bad in ("", "   ", "啊" * 41, None):
            r = chat_cast(bad)
            check(r["ok"] is False and r["error_code"] == "EFFECT_NOT_ALLOWED", f"bad dialogue {bad!r}: {r}")
        check(chat_cast("啊" * 40)["ok"], "40 chars ok")
        check(one(d, "choose_hypnosis_effect", "nope", {}, ctx())["error_code"] == "HYPNOSIS_NO_PENDING_CHOICE",
              "already chosen")
        # 「用催眠卡发送」 shortcut (opts.direct_effect)
        call(d, "on_deal_start", 200, "A")
        grant(d)
        r = one(d, "cast_hypnosis", ctx(), 0.0, {"direct_effect": "dialogue_only", "text": "啊" * 41})
        check(r["error_code"] == "EFFECT_NOT_ALLOWED" and snap(d)["hypnosis"]["mod_hand_count"] == 1,
              "direct cast validates text before consuming")
        check(one(d, "cast_hypnosis", ctx(), 0.0, {"direct_effect": "kiss_sync"})["error_code"] == "EFFECT_NOT_ALLOWED",
              "direct cast is dialogue_only only")
        r = one(d, "cast_hypnosis", ctx(), 0.0, {"direct_effect": "dialogue_only", "text": "说“乖乖喝吧”"})
        check(r["ok"] and r["success"] and r["pending_effect_choice"] is False
              and r["effect_result"]["mode"] == "exact" and r["effect_result"]["text"] == "乖乖喝吧",
              f"direct cast success {r}")
        check(types(d) == ["hypnosis_cast", "hypnosis_effect_chosen"], "direct cast event order")
        check(snap(d)["hypnosis"]["active_effect"]["effect"] == "dialogue_only", "direct cast landed")
        call(d, "on_deal_start", 201, "A")
        grant(d)
        r = one(d, "cast_hypnosis", ctx(), 0.999, {"direct_effect": "dialogue_only", "text": "叫我主人"})
        check(r["success"] is False and r["grant_card"] == "DA_SkillItemV2_0201" and r.get("effect_result") is None
              and snap(d)["hypnosis"]["active_effect"] is None, "direct cast failure = normal failure")
        drained(d)
        # tone mode fulfilled by the next goddess line
        call(d, "on_deal_start", 300, "A")
        grant(d)
        r = chat_cast("下一句叫我主人")["effect_result"]
        check(one(d, "on_goddess_dialogue", "是的，主人。") == [r["constraint_id"]], "tone fulfilled by next line")
        call(d, "on_deal_start", 301, "A")
        grant(d)
        r = chat_cast("“认输吧”")["effect_result"]
        check(one(d, "mark_line_enforced", r["constraint_id"]) is True and call(d, "pending_forced_line")[0] is None,
              "fallback dialogue box enforcement")
        succeed_unknown = one(d, "choose_hypnosis_effect", "unknown", {}, ctx())
        check(succeed_unknown["ok"] is False, "unknown effect")

        # ================================================================== 4. dare (这杯我敢留)
        SW = dict(phase="goddess_shuffle_window", peeked_this_window=True)
        d = new_d(deal=1)
        ok, reason, code = call(d, "can_push_glass", ctx(phase="goddess_shuffle_window"))
        check(ok is False and code == "DARE_NOT_ALLOWED", "must peek first")
        check(call(d, "can_push_glass", ctx(hell_mode=False, **SW))[0] is False, "hell mode only")
        for phase in ("player_turn", "player_select_glass"):
            check(call(d, "can_push_glass", ctx(phase=phase, peeked_this_window=True))[0],
                  "the shuffle window overlaps player input")
        check(call(d, "can_push_glass", ctx(phase="goddess_turn", peeked_this_window=True))[2] == "WRONG_PHASE",
              "no push once the player has committed")
        check(call(d, "can_push_glass", ctx(**SW, glasses=["left", "left", "right"]))[2] == "BOARD_STATE_UNSETTLED",
              "unsettled board")
        r = one(d, "push_glass", "center", ctx(**SW, glasses=ALL3 + ["center"]))
        check(r["error_code"] == "BOARD_STATE_UNSETTLED" and snap(d)["dare"]["uses_remaining"] == 1,
              "unsettled push consumes nothing")
        check(one(d, "push_glass", "top", ctx(**SW))["error_code"] == "DARE_NOT_ALLOWED", "bad position")
        check(one(d, "push_glass", "right", ctx(**SW, glasses=["left", "center"]))["error_code"] == "DARE_NOT_ALLOWED",
              "glass not on table")
        check(snap(d)["dare"]["uses_remaining"] == 1, "failed pushes do not spend the quota")
        check(call(d, "can_push_glass", ctx(**SW))[0] is True, "can push")
        # (1) player takes the pushed glass
        r = one(d, "push_glass", "center", ctx(**SW))
        check(r["ok"] and r["position"] == "center" and r["via_deal"] is False, f"push {r}")
        evs = drained(d)
        check([e["type"] for e in evs] == ["dare_pushed"] and evs[0]["data"] == {"position": "center", "via_deal": False}
              and evs[0]["actor"] == "goddess", f"push events {evs}")
        s = snap(d)
        check(s["dare"]["status"] == "active" and s["dare"]["active_position"] == "center"
              and s["dare"]["uses_remaining"] == 0, f"dare snapshot {s['dare']}")
        check(call(d, "can_push_glass", ctx(**SW))[0] is False, "one push per table")
        check(call(d, "allowed_goddess_glasses", ALL3)[1] is False, "active dare does not constrain her yet")
        check(call(d, "resolve_dare_on_player_pick", "center", ALL3) == (None, "kept", 0), "kept")
        evs = drained(d)
        check(evs[0]["type"] == "dare_resolved" and evs[0]["data"] == {"outcome": "kept", "position": "center"}, f"{evs}")
        check(call(d, "allowed_goddess_glasses", ["left", "right"])[1] is False, "kept: no constraint")
        call(d, "on_deal_start", 2, "A")
        check(call(d, "can_push_glass", ctx(**SW))[0] is False and snap(d)["dare"]["status"] == "none",
              "quota stays spent next table in the same stage")
        # Spend A, earn the Kiss Sync bonus, spend B and C, then use the bonus after returning to B.
        succeed_into_choice(d)
        r = one(d, "choose_hypnosis_effect", "kiss_sync", {},
                ctx(player_alcohol=65, player_max_alcohol=100, goddess_alcohol=10, goddess_max_alcohol=100))
        check(r["ok"] and snap(d)["dare"]["bonus_uses_remaining"] == 1, "Kiss Sync awards one bonus")
        for deal_index, stage in ((3, "B"), (4, "C")):
            call(d, "on_deal_start", deal_index, stage)
            check(snap(d)["dare"]["uses_remaining"] == 1, f"one ordinary use in {stage}")
            check(one(d, "push_glass", "left", ctx(goddess_stage=stage, **SW))["ok"], f"push in {stage}")
            dare = snap(d)["dare"]
            check(dare["uses_remaining"] == 0 and dare["bonus_uses_remaining"] == 1,
                  f"ordinary use is consumed first in {stage}")
        call(d, "on_deal_start", 5, "B")
        check(one(d, "offer_deal", "dare", {}, 20, ctx(goddess_stage="B"))["error_code"] == "DARE_NOT_ALLOWED",
              "paid dare cannot use the bonus")
        check(one(d, "push_glass", "left", ctx(goddess_stage="B", **SW))["ok"]
              and snap(d)["dare"]["bonus_uses_remaining"] == 0, "bonus carries to a previously spent stage")
        for deal_index, stage in ((6, "A"), (7, "C"), (8, "B")):
            call(d, "on_deal_start", deal_index, stage)
            check(not call(d, "can_push_glass", ctx(goddess_stage=stage, **SW))[0],
                  f"returning to {stage} cannot refresh a spent use")
        call(d, "on_match_end", "done")
        dare = snap(d)["dare"]
        check(dare["uses_remaining"] == 1 and dare["bonus_uses_remaining"] == 0, "new match resets both quotas")
        # (2) player takes another glass → goddess forced
        d = new_d(deal=1)
        call(d, "push_glass", "center", ctx(**SW))
        drained(d)
        check(call(d, "resolve_dare_on_player_pick", "left", ALL3) == ("center", "forced", 0), "forced")
        evs = drained(d)
        check(evs[0]["data"] == {"outcome": "forced", "position": "center"}, f"{evs}")
        check(call(d, "allowed_goddess_glasses", ["center", "right"]) == (["center"], True), "forced constraint")
        ok, e = call(d, "validate_goddess_glass", "right", ["center", "right"])
        check(ok is False and e["error_code"] == "DIRECTIVE_VIOLATION", "violation when not drinking pushed glass")
        check(snap(d)["dare"]["status"] == "forced", "status forced")
        check(call(d, "resolve_dare_on_player_pick", "left", ALL3) == (None, None, 0), "resolve is one-shot")
        # (3) player plays a card first → cancelled
        d = new_d(deal=1)
        call(d, "push_glass", "right", ctx(**SW))
        drained(d)
        r = one(d, "on_player_card_played", "DA_SkillItemV2_0001", 0.30)
        check(r["dare_cancelled"] is True, "card cancels dare")
        evs = drained(d)
        check(evs[0]["type"] == "dare_resolved" and evs[0]["data"] == {"outcome": "cancelled_by_card",
                                                                         "position": "right", "spoiled": False}, f"{evs}")
        check(call(d, "resolve_dare_on_player_pick", "left", ALL3) == (None, None, 0), "cancelled dare never forces")
        check(snap(d)["dare"]["status"] == "cancelled" and snap(d)["dare"]["uses_remaining"] == 0, "cancelled snapshot")
        # hypnosis cast cancels the dare too (cannot hold the promise while hypnotising)
        d = new_d(deal=1)
        call(d, "push_glass", "right", ctx(**SW))
        grant(d)
        drained(d)
        cast(d, 0.99)
        check(types(d) == ["dare_resolved", "hypnosis_cast"], "hypnosis cast cancels dare first")
        # dare blocked while force_glass is on the table; unresolved dare expires with the table
        d = new_d(deal=1)
        succeed_into_choice(d)
        call(d, "choose_hypnosis_effect", "force_glass", {"target_position": "left"}, ctx())
        check(call(d, "can_push_glass", ctx(**SW))[0] is False, "no dare with force_glass")
        d = new_d(deal=1)
        call(d, "push_glass", "left", ctx(**SW))
        drained(d)
        call(d, "on_deal_start", 2, "A")
        evs = drained(d)
        check(evs and evs[0]["data"]["outcome"] == "expired", f"unresolved dare expires {evs}")
        call(d, "on_match_end", "done")
        call(d, "on_deal_start", 1, "A")
        check(call(d, "can_push_glass", ctx(**SW))[0] is True, "new match restores the dare quota")
        dn = new_d(mcp=False, deal=1)
        check(call(dn, "can_push_glass", ctx(**SW))[2] == "DARE_NOT_ALLOWED", "native goddess cannot push")

        # ================================================================== 5. bar deals
        set_now(1000)
        d = new_d(deal=1)
        dn = new_d(mcp=False, deal=1)
        r = one(dn, "offer_deal", "dialogue", {"text": "叫我主人"}, 50, ctx())
        check(r["error_code"] == "DEAL_NOT_ALLOWED" and "讨价还价" in r["message"], "native goddess: no deals")
        dp = new_d(deal=1)
        check(one(dp, "offer_deal", "dialogue", {"text": "x"}, 50, ctx(pure_battle=True))["ok"],
              "pure battle: deals work")
        check(one(d, "offer_deal", "dialogue", {"text": "x"}, 50, ctx(phase="goddess_shuffle_window"))["error_code"]
              == "WRONG_PHASE", "player_turn only")
        check(one(d, "offer_deal", "glass", {}, 50, ctx())["error_code"] == "DEAL_NOT_ALLOWED", "no glass selling")
        check(one(d, "offer_deal", "rule", {}, 50, ctx())["error_code"] == "DEAL_NOT_ALLOWED", "no rule selling")
        check(one(d, "offer_deal", "dialogue", {"text": "x"}, 9, ctx())["error_code"] == "INVALID_PRICE", "min 10")
        check(one(d, "offer_deal", "dialogue", {"text": "x"}, 10.5, ctx())["error_code"] == "INVALID_PRICE", "int price")
        check(one(d, "offer_deal", "dialogue", {"text": "x"}, 451, ctx())["error_code"] == "INSUFFICIENT_COINS", "coins")
        check(one(d, "offer_deal", "dialogue", {}, 50, ctx())["error_code"] == "DEAL_NOT_ALLOWED", "dialogue needs text")
        check(one(d, "offer_deal", "dialogue", {"text": "x"}, 50, ctx(glasses=ALL3 + ["left"]))["error_code"]
              == "BOARD_STATE_UNSETTLED", "unsettled board")
        check(snap(d)["deals_this_deal"] == 0 and snap(d)["pending_deal"] is None, "failed offers change nothing")
        # reject
        r = one(d, "offer_deal", "dialogue", {"text": "叫我主人"}, 50, ctx())
        deal = r["deal"]
        check(r["ok"] and set(deal) >= CONTRACT_DEAL_KEYS and deal["deal_id"] == "deal_001" and deal["kind"] == "dialogue"
              and deal["price"] == 50 and deal["counter_price"] is None and deal["state"] == "awaiting_goddess"
              and deal["deadline_at"] == 1020 and deal["deal_index"] == 1 and deal["text"] == "叫我主人", f"offer {r}")
        evs = drained(d)
        check(evs[0]["type"] == "deal_offered" and evs[0]["data"] == {"deal_id": "deal_001", "kind": "dialogue",
                                                                        "price": 50, "text": "叫我主人"}, f"{evs}")
        check(snap(d)["pending_deal"]["deal_id"] == "deal_001" and snap(d)["deals_this_deal"] == 1, "pending in snapshot")
        check(one(d, "offer_deal", "dialogue", {"text": "y"}, 50, ctx())["error_code"] == "DEAL_NOT_ALLOWED",
              "one pending at a time")
        check(one(d, "goddess_respond_deal", "deal_999", "accept", None, ctx())["error_code"] == "DEAL_NOT_FOUND",
              "unknown deal")
        check(one(d, "goddess_respond_deal", "deal_001", "maybe", None, ctx())["error_code"] == "DEAL_NOT_ALLOWED",
              "bad decision")
        check(one(d, "player_respond_counter", "deal_001", True, ctx())["error_code"] == "DEAL_NOT_ALLOWED",
              "no counter yet")
        r = one(d, "goddess_respond_deal", "deal_001", "reject", None, ctx())
        check(r["outcome"] == "rejected" and r["coins_to_deduct"] == 0 and snap(d)["pending_deal"] is None, f"reject {r}")
        evs = drained(d)
        check(evs[0]["type"] == "deal_rejected" and evs[0]["data"]["deal_id"] == "deal_001", f"{evs}")
        check(one(d, "offer_deal", "dialogue", {"text": "y"}, 50, ctx())["error_code"] == "DEAL_NOT_ALLOWED",
              "one offer per deal_index")
        # counter → player accepts
        call(d, "on_deal_start", 2, "A")
        set_now(2000)
        deal_id = one(d, "offer_deal", "dialogue", {"text": "说“我服了”"}, 50, ctx())["deal"]["deal_id"]
        check(one(d, "goddess_respond_deal", deal_id, "counter", 50, ctx())["error_code"] == "INVALID_PRICE",
              "counter must exceed the price")
        r = one(d, "goddess_respond_deal", deal_id, "counter", 150, ctx())
        check(r["outcome"] == "countered" and r["deal"]["counter_price"] == 150 and r["deal"]["state"] == "awaiting_player"
              and r["deal"]["deadline_at"] == 2015, f"counter {r}")
        check(one(d, "goddess_respond_deal", deal_id, "counter", 300, ctx())["error_code"] == "DEAL_NOT_ALLOWED",
              "counter only once")
        check(one(d, "goddess_respond_deal", deal_id, "accept", None, ctx())["error_code"] == "DEAL_NOT_ALLOWED",
              "goddess cannot accept her own counter")
        r = one(d, "player_respond_counter", deal_id, True, ctx())
        check(r["ok"] and r["outcome"] == "accepted" and r["coins_to_deduct"] == 150 and r["constraint_id"], f"{r}")
        check(types(d) == ["deal_offered", "deal_countered", "deal_accepted"], "counter event order")
        s = snap(d)
        check(s["deals_accepted_this_match"] == 1 and s["pending_deal"] is None
              and s["active"][-1] == {"id": r["constraint_id"], "source": "deal", "kind": "say_line", "text": "我服了",
                                      "status": "active"}, f"deal constraint {s['active']}")
        check(s["hypnosis"]["active_effect"] is None, "a deal is never shown as hypnosis")
        # counter → player declines / can't afford / times out
        call(d, "on_deal_start", 3, "A")
        did = one(d, "offer_deal", "dialogue", {"text": "叫我主人"}, 40, ctx())["deal"]["deal_id"]
        call(d, "goddess_respond_deal", did, "counter", 80, ctx())
        r = one(d, "player_respond_counter", did, False, ctx())
        check(r["outcome"] == "rejected" and r["coins_to_deduct"] == 0, "player declines counter")
        call(d, "on_deal_start", 4, "A")
        did = one(d, "offer_deal", "dialogue", {"text": "叫我主人"}, 40, ctx())["deal"]["deal_id"]
        call(d, "goddess_respond_deal", did, "counter", 500, ctx())
        r = one(d, "player_respond_counter", did, True, ctx(player_coins=450))
        check(r["ok"] is False and r["error_code"] == "INSUFFICIENT_COINS" and snap(d)["pending_deal"] is None,
              f"unaffordable counter → cancelled, no coins {r}")
        check(types(d)[-1] == "deal_cancelled", "cancel event")
        call(d, "on_deal_start", 5, "A")
        set_now(3000)
        did = one(d, "offer_deal", "dialogue", {"text": "叫我主人"}, 40, ctx())["deal"]["deal_id"]
        call(d, "goddess_respond_deal", did, "counter", 60, ctx())
        drained(d)
        check(one(d, "tick", 3014).get("expired") is None, "counter not yet expired")
        check(one(d, "tick", 3015)["expired"] == did, "counter 15 s timeout")
        evs = drained(d)
        check(evs[0]["type"] == "deal_expired" and evs[0]["data"] == {"deal_id": did, "reason": "player_timeout"}, f"{evs}")
        # goddess response timeout 20 s
        d = new_d(deal=1)
        set_now(5000)
        did = one(d, "offer_deal", "dare", {}, 30, ctx())["deal"]["deal_id"]
        drained(d)
        check(one(d, "tick", 5019).get("expired") is None and one(d, "tick", None).get("expired") is None, "not yet")
        set_now(5020)
        check(one(d, "tick", None)["expired"] == did, "20 s response timeout (clock)")
        check(drained(d)[0]["data"]["reason"] == "goddess_timeout", "goddess_timeout reason")
        # lock glass → cancel, no coins
        d = new_d(deal=1)
        did = one(d, "offer_deal", "dialogue", {"text": "叫我主人"}, 50, ctx())["deal"]["deal_id"]
        r = one(d, "cancel_pending_deal", "player_locked_glass")
        check(r["cancelled"] is True and r["deal_id"] == did, "lock-glass cancel")
        evs = drained(d)
        check(evs[-1]["type"] == "deal_cancelled" and evs[-1]["data"] == {"deal_id": did, "reason": "player_locked_glass"},
              f"{evs}")
        check(one(d, "goddess_respond_deal", did, "accept", None, ctx())["error_code"] == "DEAL_NOT_FOUND",
              "cancelled deal cannot be accepted")
        check(one(d, "cancel_pending_deal", "x")["cancelled"] is False, "cancel with nothing pending")
        # atomic settlement
        d = new_d(deal=1)
        did = one(d, "offer_deal", "dialogue", {"text": "叫我主人"}, 100, ctx())["deal"]["deal_id"]
        r = one(d, "goddess_respond_deal", did, "accept", None, ctx(player_coins=99))
        check(r["outcome"] == "cancelled" and r["reason"] == "insufficient_coins" and r["coins_to_deduct"] == 0
              and snap(d)["deals_accepted_this_match"] == 0 and snap(d)["active"] == [], f"atomic coins {r}")
        call(d, "on_deal_start", 2, "A")
        did = one(d, "offer_deal", "dialogue", {"text": "叫我主人"}, 100, ctx())["deal"]["deal_id"]
        drained(d)
        call(d, "on_deal_start", 3, "A")
        evs = drained(d)
        check(evs[0]["type"] == "deal_cancelled" and evs[0]["data"]["reason"] == "deal_changed", "new table cancels")
        check(one(d, "goddess_respond_deal", did, "accept", None, ctx())["error_code"] == "DEAL_NOT_FOUND", "stale deal")
        did = one(d, "offer_deal", "dialogue", {"text": "叫我主人"}, 100, ctx())["deal"]["deal_id"]
        r = one(d, "goddess_respond_deal", did, "accept", None, ctx(glasses=["left", "left"]))
        check(r["outcome"] == "cancelled" and r["reason"] == "board_unsettled" and r["coins_to_deduct"] == 0,
              "atomic board check")
        call(d, "on_deal_start", 4, "A")
        did = one(d, "offer_deal", "dare", {}, 100, ctx())["deal"]["deal_id"]
        call(d, "on_player_card_played", "DA_SkillItemV2_0001")
        r = one(d, "goddess_respond_deal", did, "accept", None, ctx())
        check(r["outcome"] == "cancelled" and r["reason"] == "target_invalid" and r["coins_to_deduct"] == 0
              and snap(d)["dare"]["uses_remaining"] == 1, f"atomic dare target {r}")
        call(d, "on_deal_start", 5, "A")
        did = one(d, "offer_deal", "dialogue", {"text": "叫我主人"}, 100, ctx())["deal"]["deal_id"]
        call(d, "on_goddess_mode_changed", False)
        check(types(d)[-1] == "deal_cancelled" and snap(d)["pending_deal"] is None, "native goddess cancels pending")
        # max 2 accepted per match
        d = new_d(deal=1)
        for i in (1, 2):
            call(d, "on_deal_start", i, "A")
            did = one(d, "offer_deal", "dialogue", {"text": "叫我主人"}, 20, ctx())["deal"]["deal_id"]
            check(one(d, "goddess_respond_deal", did, "accept", None, ctx())["coins_to_deduct"] == 20, f"accept {i}")
        call(d, "on_deal_start", 3, "A")
        r = one(d, "offer_deal", "dialogue", {"text": "叫我主人"}, 20, ctx())
        check(r["error_code"] == "DEAL_NOT_ALLOWED" and "本局" in r["message"], "max 2 accepted deals per match")
        call(d, "on_match_end", "done")
        call(d, "on_deal_start", 1, "A")
        check(one(d, "offer_deal", "dialogue", {"text": "叫我主人"}, 20, ctx())["ok"], "new match resets deal count")
        # (4) deal-triggered dare
        set_now(5000)
        d = new_d(deal=1)
        check(one(d, "offer_deal", "dare", {}, 100, ctx(hell_mode=False))["error_code"] == "DARE_NOT_ALLOWED",
              "dare deal needs hell mode")
        did = one(d, "offer_deal", "dare", {}, 100, ctx())["deal"]["deal_id"]
        r = one(d, "goddess_respond_deal", did, "accept", None, ctx())
        check(r["outcome"] == "accepted" and r["coins_to_deduct"] == 100 and r["awaiting_push"] is True, f"dare deal {r}")
        evs = drained(d)
        acc = [e for e in evs if e["type"] == "deal_accepted"][0]
        check(acc["data"] == {"deal_id": did, "kind": "dare", "price": 100} and "交易成立" in acc["summary"], f"{acc}")
        s = snap(d)
        check(s["dare"]["status"] == "awaiting_push" and s["dare"]["awaiting_push"] is True
              and s["dare"]["via_deal"] is True and s["dare"]["uses_remaining"] == 0
              and s["dare"]["push_deadline_at"] == 5020, f"deal consumes the quota {s['dare']}")
        check(call(d, "can_push_glass", ctx(phase="player_turn"))[0] is True, "goddess pushes (her pick) in player_turn")
        r = one(d, "push_glass", "left", ctx(phase="player_turn"))
        check(r["ok"] and r["via_deal"] is True, f"deal push {r}")
        evs = drained(d)
        check(evs[0]["type"] == "dare_pushed" and evs[0]["data"] == {"position": "left", "via_deal": True}, f"{evs}")
        check(snap(d)["dare"]["uses_remaining"] == 0, "deal push does not restore the spent quota")
        check(call(d, "resolve_dare_on_player_pick", "right", ALL3) == ("left", "forced", 0), "deal dare forces too")
        # paid but the player locks before she pushes → expired, full refund, quota restored
        call(d, "on_deal_start", 2, "B")
        did = one(d, "offer_deal", "dare", {}, 100, ctx(goddess_stage="B"))["deal"]["deal_id"]
        call(d, "goddess_respond_deal", did, "accept", None, ctx(goddess_stage="B"))
        drained(d)
        check(snap(d)["dare"]["uses_remaining"] == 0, "second paid dare spends the stage B use")
        call(d, "on_goddess_stage_changed", "A")
        drained(d)
        check(call(d, "resolve_dare_on_player_pick", "right", ALL3) == (None, "expired", 100), "lock before push → refund")
        evs = drained(d)
        check(evs[0]["type"] == "dare_resolved" and evs[0]["data"]["outcome"] == "expired"
              and evs[0]["data"]["refund"] == 100 and evs[0]["data"]["position"] is None, f"refund event {evs}")
        check(snap(d)["dare"]["uses_remaining"] == 0 and snap(d)["dare"]["status"] == "cancelled",
              "refunding stage B does not restore the spent stage A use")
        check(snap(d, ctx(goddess_stage="B"))["dare"]["uses_remaining"] == 1, "stage B quota restored")
        check(snap(d)["deals_accepted_this_match"] == 1, "refunded deal no longer counts as accepted")
        # paid but she never pushes within response_timeout_s → tick expires + refund
        call(d, "on_deal_start", 3, "B")
        set_now(6000)
        did = one(d, "offer_deal", "dare", {}, 70, ctx(goddess_stage="B"))["deal"]["deal_id"]
        call(d, "goddess_respond_deal", did, "accept", None, ctx(goddess_stage="B"))
        drained(d)
        check(one(d, "tick", 6019).get("dare_expired") is None, "push window still open")
        r = one(d, "tick", 6020)
        check(r["dare_expired"] is True and r["dare_refund"] == 70, f"push timeout refund {r}")
        check(drained(d)[0]["data"]["outcome"] == "expired" and snap(d)["dare"]["uses_remaining"] == 1, "timeout restore")
        # paid, player plays a card before her push → cancelled_by_card + refund
        call(d, "on_deal_start", 4, "B")
        did = one(d, "offer_deal", "dare", {}, 40, ctx(goddess_stage="B"))["deal"]["deal_id"]
        call(d, "goddess_respond_deal", did, "accept", None, ctx(goddess_stage="B"))
        drained(d)
        r = one(d, "on_player_card_played", "DA_SkillItemV2_0001", 0.30)
        check(r["dare_cancelled"] is True and r["dare_refund"] == 40, f"card before push refund {r}")
        check(drained(d)[0]["data"]["outcome"] == "cancelled_by_card", "card-cancel outcome")
        # paid, table ends before her push → refund via on_deal_start
        call(d, "on_deal_start", 5, "B")
        did = one(d, "offer_deal", "dare", {}, 30, ctx(goddess_stage="B"))["deal"]["deal_id"]
        call(d, "goddess_respond_deal", did, "accept", None, ctx(goddess_stage="B"))
        check(one(d, "on_deal_start", 6, "B")["dare_refund"] == 30, "deal start refunds an unpushed paid dare")
        d = new_d(deal=1)
        call(d, "push_glass", "left", ctx(**SW))
        r = one(d, "offer_deal", "dare", {}, 100, ctx())
        check(r["error_code"] == "DARE_NOT_ALLOWED", "dare deal after the dare was used")
        d = new_d(deal=1)
        call(d, "on_player_card_played", "DA_SkillItemV2_0001")
        check(one(d, "offer_deal", "dare", {}, 100, ctx())["error_code"] == "DARE_NOT_ALLOWED",
              "dare deal only before the player plays a card")
        # deal summaries never say 催眠 (even when the player typed it)
        d = new_d(deal=1)
        did = one(d, "offer_deal", "dialogue", {"text": "说“我被催眠了”"}, 30, ctx())["deal"]["deal_id"]
        call(d, "goddess_respond_deal", did, "counter", 60, ctx())
        call(d, "player_respond_counter", did, True, ctx())
        drained(d)
        deal_evs = [e for e in all_events if e["type"].startswith("deal_")]
        check(len(deal_evs) > 10 and all("催眠" not in e["summary"] for e in deal_evs),
              "deal event summaries must never contain 催眠")
        check(any(e["data"].get("text") == "我被催眠了" for e in deal_evs), "raw deal text kept in data")

        # ================================================================== 6. balance tools
        d = new_d(deal=1)
        hf = lambda *a: call(d, "apply_hard_goddess_floor", *a)[0]  # noqa: E731
        check(hf(1, 1, 252, True, True) == 3, "light +1 → ceil(2.52)=3")
        check(hf(5, 5, 252, True, True) == 8, "heavy +5 → ceil(7.56)=8")
        check(hf(9, 9, 252, True, True) == 9, "+9 stays 9")
        check(hf(5, 15, 252, True, True) == 15, "三倍 +5 = +15 unchanged (floor never multiplied)")
        for big in (81, 54, 45):
            check(hf(9, big, 252, True, True) == big, f"peak {big} preserved")
        check(hf(1, 1, 108, True, True) == 2 and hf(5, 1, 108, True, True) == 4, "108 max: 2 / 4")
        check(hf(1, 1, 100, True, True) == 1 and hf(5, 1, 100, True, True) == 3, "epsilon-safe ceil (1.0 / 3.0)")
        check(hf(5, 5, 252, False, True) == 5, "normal (non-hard) untouched")
        check(hf(5, 5, 252, True, False) == 5, "not a normal positive gain (玩家饮用/恶魔谕令/阿斯塔) untouched")
        check(hf(5, -5, 252, True, True) == -5, "negative gain untouched")
        check(hf(3, 3, 252, True, True) == 3, "base 3 has no tier")
        drained(d)
        call(d, "apply_hard_goddess_floor", 5, 5, 252, True, True)
        evs = drained(d)
        check(evs[0]["type"] == "hard_floor_applied" and evs[0]["data"] == {"raw_gain": 5, "final_gain": 8, "floor": 8}
              and evs[0]["summary"] == "酒度 5（梵饮用至少 +8）", f"floor event {evs}")
        call(d, "apply_hard_goddess_floor", 5, 15, 252, True, True)
        check(drained(d) == [], "no event when the floor does not raise the gain")
        rr = lambda *a: one(d, "compute_rule_reroll_refund", *a)  # noqa: E731
        check(rr("DA_FamSkillItem_0001", "DA_FamSkillItem_0001", 50) == 30, "60% of 50")
        check(rr("DA_FamSkillItem_0001", "DA_FamSkillItem_0001", 7) == 4, "floor(4.2)")
        check(rr("DA_FamSkillItem_0001", "DA_FamSkillItem_0001", 45) == 27, "floor(27.0)")
        evs = drained(d)
        check(evs[0]["type"] == "rule_reroll_refunded" and evs[0]["data"] == {"paid": 50, "refund": 30,
                                                                                "rule_id": "DA_FamSkillItem_0001"}, f"{evs}")
        check(rr("DA_FamSkillItem_0001", "DA_FamSkillItem_0002", 50) == 0, "different rule → 0")
        check(rr("DA_FamSkillItem_0001", "DA_FamSkillItem_0001", 0) == 0, "free reroll → 0")
        check(rr("DA_FamSkillItem_0001", "DA_FamSkillItem_0001", -5) == 0, "paid <= 0 → 0")
        check(rr(None, "DA_FamSkillItem_0001", 50) == 0, "no previous rule → 0")
        check(rr("DA_FamSkillItem_0001", "DA_FamSkillItem_0001", 1) == 0 and drained(d) == [], "refund 0 → no event")
        chances = [one(d, "check_extra_reveal_chance", lv) for lv in (1, 2, 3, 4)]
        check(chances == [0, 0.2, 0.35, 0.5], f"check reveal chances {chances}")
        check(one(d, "check_extra_reveal_chance", 9) == 0.5, "level clamps to MAX")
        rev = call(d, "roll_check_extra_reveal", 3, 0.34)
        check(rev == (True, 0.35), f"roll reveal {rev}")
        for level, native, final in ((2, 0.30, 0.20), (3, 0.60, 0.35), (4, 0.90, 0.50)):
            conditional = final / native
            check(call(d, "roll_check_extra_reveal", level, conditional - 1e-4) == (True, final)
                  and call(d, "roll_check_extra_reveal", level, conditional) == (False, final),
                  f"Lv.{level}: native chance × keep chance = final chance")
        evs = drained(d)
        check(evs[0]["type"] == "check_extra_reveal_adjusted"
              and evs[0]["data"] == {"level": 3, "chance": 0.35, "revealed": True}, f"{evs}")
        # config switches
        doff = new_d(deal=1, cfg=cfg_with(
            "c.balance.hard_goddess_min_gain.enabled = false c.balance.check_extra_reveal.enabled = false "
            "c.balance.rule_reroll_duplicate_refund.enabled = false"))
        check(call(doff, "apply_hard_goddess_floor", 5, 5, 252, True, True)[0] == 5, "floor switch off")
        check(one(doff, "check_extra_reveal_chance", 2) is None, "reveal switch off → native")
        check(one(doff, "compute_rule_reroll_refund", "a", "a", 50) == 0, "refund switch off")

        # ================================================================== 7. lifecycle / misc
        d = new_d(deal=5)
        check(one(d, "on_deal_start", 5, "A")["changed"] is False and one(d, "on_deal_start", 4, "A")["changed"] is False,
              "deal_index repeat / regression is a no-op")
        check(one(d, "on_deal_start", 6, "A")["changed"] is True, "next deal")
        grant(d)
        call(d, "on_match_end", "game_over")
        s = snap(d)
        check(s["deal_index"] == 0 and s["cheers_count"] == 0 and s["hypnosis"]["mod_hand_count"] == 1,
              "match end keeps mod_hand by default")
        call(d, "on_match_end", "rematch", {"clear_mod_hand": True})
        check(snap(d)["hypnosis"]["mod_hand_count"] == 0, "clear_mod_hand option")
        d = new_d(deal=1, cfg=cfg_with("c.enabled = false"))
        check(call(d, "grant_hypnosis", "debug")[0] is False and snap(d)["enabled"] is False, "master switch")
        check(one(d, "offer_deal", "dialogue", {"text": "x"}, 50, ctx())["error_code"] == "DIRECTIVES_DISABLED",
              "master switch blocks deals")
        # event shape + contract names
        check(all(e["type"] in CONTRACT_EVENTS for e in all_events),
              f"non-contract event types: {sorted({e['type'] for e in all_events} - CONTRACT_EVENTS)}")
        check(all({"type", "summary", "data", "visibility"} <= set(e) and e["visibility"] == "public"
                  and isinstance(e["data"], dict) and e["summary"] for e in all_events), "event shape")
        check(all(e.get("actor") in (None, "player", "goddess") for e in all_events), "event actor")
        missing = CONTRACT_EVENTS - {e["type"] for e in all_events}
        check(not missing, f"contract events never exercised: {sorted(missing)}")
        check(drained(d) == [] or True, "drain")
        d = new_d(deal=1)
        grant(d)
        check(len(one(d, "drain_events")) == 0, "grant events already drained")
        call(d, "grant_hypnosis", "debug")
        check(len(one(d, "drain_events")) == 0, "hand full → no event")

        # ================================================================== 8. prohibition & mode-switch regressions
        d = new_d(deal=1)
        d.cooling_rule_id = "DA_FamSkillItem_0003"
        grant(d)
        r = one(d, "cast_hypnosis", ctx(), 0.0)
        check(r["ok"] and r["success"], "prohibition core cast ok")
        r = one(d, "choose_hypnosis_effect", "no_drink_taunt", {}, ctx())
        check(r["ok"] and d.cooling_rule_id is None and d.rage_pending == 1,
              "no_drink_taunt clears main rule cooldown and schedules 1 rage deal")
        for cid in ("DA_SkillItemV2_0002", "DA_SkillItemV2_0005", "DA_SkillItemV2_0006", "DA_SkillItemV2_0009"):
            check(one(d, "native_card_allowed", cid) is False, f"no_drink_taunt blocks {cid}")
        # Bust pays 0 coins
        res_bust = one(d, "on_cheers_settled", 1, "B", None, True)
        check(res_bust["reward_coins"] == 0, "no_drink_taunt bust pays 0 coins")
        # New deal consumes rage_pending -> removes free drink reroll
        res_deal = one(d, "on_deal_start", 2, "B")
        check(res_deal["remove_free_drink_reroll"] is True and d.rage_deals_remaining == 1,
              "next table after no_drink_taunt loses first free reroll")
        # Mode switch to native clears active prohibition & rage cleanly
        grant(d)
        one(d, "cast_hypnosis", ctx(), 0.0)
        one(d, "choose_hypnosis_effect", "no_drink_taunt", {}, ctx())
        one(d, "on_goddess_mode_changed", False, False)
        check(d.active_effect is None and d.rage_pending == 0 and d.rage_deals_remaining == 0,
              "disconnect/native mode switch clears prohibition effect and rage state")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"directives suite crashed: {exc!r}\n{traceback.format_exc()}")

    if not errors:
        print("[PASS] Directive core v2.0 suite (hypnosis drop 75%/recurring pity@4/A-B-C 55-65-80/±10 clamp [30,90]/stage reset/"
              "bad buzz no immunity; 5 effects goddess_first lock+conflicts, force_glass 30% cap+kill+decree, kiss_sync "
              "uncapped/max-1/once, Pukey Kiss success/split, no_drink_taunt +200/rage/reroll, dialogue_only exact/tone; dare kept/forced/"
              "card-cancel/deal-triggered; deals reject/counter/lock-cancel/atomic/limits/timeouts; balance floor "
              "1%/3%, reveal 20/35/50, reroll refund 60%; contract snapshot + events) verified.")
    return errors


def _standalone() -> int:
    repo_root = MOD_DIR.parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from lupa.lua54 import LuaRuntime

    lua = LuaRuntime(unpack_returned_tuples=True)
    scripts_posix = str(SCRIPTS_DIR).replace("\\", "/")
    lua.execute(f'package.path = "{scripts_posix}/?.lua;" .. package.path')
    errs = run_directives_suite(lua)
    for e in errs:
        print(f"  - {e}")
    return 1 if errs else 0


if __name__ == "__main__":
    raise SystemExit(_standalone())
