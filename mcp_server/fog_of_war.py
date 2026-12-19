"""Defense-in-depth Fog of War projection, split drink/effect isolation, and compact turn formatting."""

from __future__ import annotations

import re
import time
from typing import Any

from mcp_server.protocol import (
    DEAL_AWAITING_GODDESS_STATES,
    DEAL_AWAITING_PLAYER_STATES,
    POSITION_LABELS_ZH,
    DirectivesState,
    GameEvent,
    GlassState,
    HumanChatMessage,
    NamedItem,
    RawStateSnapshot,
    Seat,
    TrickCard,
    classify_dialogue_text,
)

_STUB_DESC_RE = re.compile(r"^(?:rank|lv\.?)\s*(?:\d+|max)$", re.IGNORECASE)

_GODDESS_STRIPPED_TRICK_DATA_KEYS: frozenset[str] = frozenset(
    {
        "target_glass",
        "glass_index",
        "drink_id",
        "drink_name",
        "abv",
        "abv_default",
        "effective_abv",
    }
)

# Strictly mechanical summary — zero tactical advice (docs/goddess_enhancement_plan.md §0).
QUICK_RULES_CHEATSHEET = (
    "PUKEY GODDESS SHOT TRICK Rules Summary:\n"
    "1. Alcohol & Bust: Drinking adds glass ABV to your alcohol meter (Water is -3 ABV). Reaching/exceeding max_alcohol causes a bust (-1 candle); 0 candles ends the match.\n"
    "2. 3 Glasses & Positions: Glasses have index 0/1/2 and screen position left/center/right. "
    "Unknown glasses show known=false (abv=null) until revealed; a glass picked up by the player "
    "(consumed=true) stays hidden to Goddess until both clink & drink (revealed afterwards in drink_history).\n"
    "3. Player (Darling): Before shuffle (player_choose_drinks), inspect table.dealt_drinks and call respond_drink_deal('confirm'|'reroll') (spending table.reroll_cost coins; see table.reroll_cost_schedule). On player_turn you may play_trick_card (requires alcohol >= min_alcohol; pass target_glass for cards in cards_requiring_target_glass) before select_glass; also respond_rule_proposal (accept/reject/reroll, cost=table.rule_change_cost) and choose_skill_item. During player_discard, call discard_cards(card_indices) with exactly player.discard_required distinct indices from legal_actions[].valid_card_indices. Hypnosis counts toward player.hand_limit and can be discarded. Native cards convert to coins.\n"
    "4. Goddess (Femme Soule): Select glasses (select_glass) and propose rules (propose_rule via rule_index_or_id). When Hell Mode (goddess.can_peek) is enabled, peek() is available at most ONCE per turn, strictly in the post-shuffle window BEFORE the player plays any cards (NOT during goddess_turn); peek() reveals current base drinks only (not player-applied modifiers) and immediately emits public event goddess_peeked. The player acts concurrently. Playing a card or locking a glass ends the chance to peek or push.\n"
    "5. 1-Call-Per-Turn Flow: Gameplay action tools default to wait_next=true, executing the move and returning next_turn in one call. Optional dialogue (and voice_id for Goddess) displays in-game asynchronously.\n"
    "6. Goddess modes: Native uses the game's Goddess and mechanics. Chaos (default) and Hell enable Hypnosis and bar deals in story and Pure Battle, plus the Thick Mix (加浓) minimum Goddess drinking gain and the 60% duplicate-rule reroll refund. Only Hell enables peek, dare, Check's lower extra-reveal chances (20% / 35% / 50% at Lv.2 / Lv.3 / Lv.MAX), and the 30% positive-gain cap on a glass forced by Hypnosis.\n"
    "7. Mod directives: [Dare] In Hell, the Goddess may push_glass(glass_index) after peek. "
    "Each intoxication stage (A/B/C) has one ordinary use shared with paid dares, valid only in that stage. "
    "Kiss Sync gives one bonus use for an active push in any stage this match. Active pushes spend the "
    "ordinary use first. If Darling takes another glass without playing a card she drinks the pushed glass. "
    "A card cancels the dare with a 30% chance of +1 rule gauge. [Hypnosis] On player_turn play_hypnosis rolls at 55/65/80% by her stage A/B/C; "
    "then -10 after success or +10 after failure, clamped 30-90%. Failure gives Darling Bad Buzz. On success "
    "choose_hypnosis_effect: goddess_first (she picks and reveals her glass, then Darling picks), force_glass "
    "(assigns her the target, then Darling picks), kiss_sync (once per match, raises the lower drunkenness "
    "ratio to the higher one, rounded up and limited to max minus 1; ends the table without drinking), "
    "or no_drink_taunt (Darling picks immediately, she skips drinking, Darling gains 200 coins if he "
    "survives, and she strikes back). To cast for a line or tone directly and stay in player_turn, use "
    "play_hypnosis(text=...). On success she decides how far the suggestion affects her choices "
    "for the rest of this deal. After Kiss Sync, every native Pukey Kiss this "
    "match has a 50% chance to transfer all positive player drinking gain to the Goddess, otherwise the two split the "
    "gain with the odd point on Darling. Goddess's own drink and normal hand clear still apply. [Bar Deal] "
    "Darling may offer_deal once per deal (dialogue in Chaos and Hell, dare only in Hell, no_peek only in Hell before confirming drinks; price>=10, max 2 "
    "accepted per match). The Goddess uses respond_deal to accept, reject or counter once; reply to a counter "
    "with respond_deal_counter. Violating an enforced glass returns DIRECTIVE_VIOLATION.\n"
    "8. Reference: Read game://rules or game://catalog for full mechanics and card/rule definitions."
)


def _trim_text(text: str, limit: int = 100) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _resolve_description(
    item_id: str,
    name: str,
    raw_desc: str,
    effect_lookup: dict[str, str] | None,
) -> str:
    cleaned = raw_desc.strip()
    if cleaned and not _STUB_DESC_RE.match(cleaned):
        return cleaned
    if effect_lookup:
        found = effect_lookup.get(item_id) or effect_lookup.get(name)
        if found:
            return found
    return cleaned


def _compact_named_item(
    item: NamedItem,
    *,
    include_description: bool = True,
    desc_limit: int = 100,
    effect_lookup: dict[str, str] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"id": item.id, "name": item.name}
    if item.index is not None:
        out["index"] = item.index
    if include_description:
        resolved = _resolve_description(
            item.id, item.name, item.description, effect_lookup
        )
        if resolved:
            out["description"] = _trim_text(resolved, desc_limit)
    if item.extra:
        out["extra"] = dict(item.extra)
    return out


def _compact_trick_card(
    card: TrickCard, *, effect_lookup: dict[str, str] | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "index": card.index,
        "id": card.id,
        "name": card.name,
        "min_alcohol": card.min_alcohol,
        "playable": card.playable,
        "requires_target_glass": card.requires_target_glass,
    }
    if card.rank is not None:
        out["rank"] = card.rank
    resolved = _resolve_description(
        card.id, card.name, card.description, effect_lookup
    )
    if resolved:
        out["description"] = _trim_text(resolved, 100)
    return out


def _project_glass(glass: GlassState, seat: Seat, omniscient: bool) -> dict[str, Any]:
    base_abv = glass.abv_default if glass.abv_default is not None else glass.abv
    eff_abv = glass.effective_abv if glass.effective_abv is not None else glass.abv

    if seat == "player":
        known = glass.known_by_player
    else:
        known = glass.known_by_goddess or glass.peeked_by_goddess

    entry: dict[str, Any] = {
        "index": glass.index,
        "consumed": glass.consumed,
        "known": known,
    }
    if glass.position is not None:
        entry["position"] = glass.position

    if omniscient:
        entry["known_by_player"] = glass.known_by_player
        entry["known_by_goddess"] = glass.known_by_goddess
        entry["peeked_by_goddess"] = glass.peeked_by_goddess
        entry["effects_known_by_goddess"] = glass.effects_known_by_goddess
        entry["drink_id"] = glass.drink_id
        entry["drink_name"] = glass.drink_name
        entry["abv_default"] = base_abv
        entry["effective_abv"] = eff_abv
        entry["abv"] = eff_abv
        entry["tp"] = glass.tp
        if glass.modifiers:
            entry["modifiers"] = list(glass.modifiers)
        if glass.effects:
            entry["effects"] = list(glass.effects)
        return entry

    if seat == "player":
        if glass.modifiers:
            entry["modifiers"] = list(glass.modifiers)
        if known:
            entry["drink_id"] = glass.drink_id
            entry["drink_name"] = glass.drink_name
            entry["abv_default"] = base_abv
            entry["effective_abv"] = eff_abv
            entry["abv"] = eff_abv
            entry["tp"] = glass.tp
            if glass.effects:
                entry["effects"] = list(glass.effects)
        else:
            entry["drink_id"] = None
            entry["drink_name"] = None
            entry["abv_default"] = None
            entry["effective_abv"] = None
            entry["abv"] = None
            entry["tp"] = None
        return entry

    # Goddess perspective (strict split: base drink vs player-applied effects!)
    # Note: consumed=True (player picked up glass into hand before clinking) does NOT reveal
    # its contents to Goddess unless effects_known_by_goddess is explicitly true.
    effects_visible = glass.effects_known_by_goddess
    if effects_visible:
        entry["drink_id"] = glass.drink_id
        entry["drink_name"] = glass.drink_name
        entry["abv_default"] = base_abv
        entry["effective_abv"] = eff_abv
        entry["abv"] = eff_abv
        entry["tp"] = glass.tp
        if glass.modifiers:
            entry["modifiers"] = list(glass.modifiers)
        if glass.effects:
            entry["effects"] = list(glass.effects)
    elif known:
        # Goddess peeked or knows base drink ONLY — strictly hide modifiers & effective_abv!
        entry["drink_id"] = glass.drink_id
        entry["drink_name"] = glass.drink_name
        entry["abv_default"] = base_abv
        entry["abv"] = base_abv
        entry["tp"] = glass.tp
    else:
        entry["drink_id"] = None
        entry["drink_name"] = None
        entry["abv_default"] = None
        entry["abv"] = None
        entry["tp"] = None
    return entry


def _project_tricks_used(
    tricks_used: list[dict[str, Any]], seat: Seat, omniscient: bool
) -> list[dict[str, Any]]:
    if seat == "player" or omniscient:
        return [dict(item) for item in tricks_used]
    sanitized: list[dict[str, Any]] = []
    for item in tricks_used:
        sanitized.append(
            {k: v for k, v in item.items() if k not in _GODDESS_STRIPPED_TRICK_DATA_KEYS}
        )
    return sanitized


def _enrich_legal_actions(
    raw_actions: list[dict[str, Any]],
    snapshot: RawStateSnapshot,
    seat: Seat,
    *,
    goddess_can_peek: bool = False,
    voice_options: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Copy and enrich legal_actions with explicit parameter hints and Hell Mode / voice metadata."""
    enriched: list[dict[str, Any]] = []
    seen_tools: set[str] = set()
    for entry in raw_actions:
        item = dict(entry)
        tool_name = str(item.get("tool", ""))
        seen_tools.add(tool_name)
        if tool_name == "propose_rule" and seat == "goddess":
            item["param"] = "rule_index_or_id"
        elif tool_name == "play_trick_card" and seat == "player":
            valid_indices = item.get("valid_card_indices")
            valid_set = (
                set(valid_indices)
                if isinstance(valid_indices, list)
                else {c.index for c in snapshot.player.hand if c.playable}
            )
            item["cards_requiring_target_glass"] = [
                c.index
                for c in snapshot.player.hand
                if c.index in valid_set and c.requires_target_glass
            ]
        enriched.append(item)

    if seat == "goddess":
        # Note: peek() is strictly post-shuffle window ONLY (goddess_shuffle_window), NEVER advertised on goddess_turn!
        # Attach concise voice_options shortlist on Goddess action entries when enabled
        if voice_options and enriched:
            for item in enriched:
                if item.get("tool") in {
                    "select_glass",
                    "propose_rule",
                    "peek",
                    "say_dialogue",
                    "respond_deal",
                    "push_glass",
                }:
                    item.setdefault("voice_options", voice_options)

    return enriched


def _deal_seconds_left(deadline_at: float | None, now: float | None = None) -> float | None:
    """Seconds until a deal deadline (only for Unix-epoch deadlines; Lua uses os.time())."""
    if deadline_at is None or deadline_at < 1_000_000_000:
        return None
    current = time.time() if now is None else now
    return max(0.0, round(float(deadline_at) - current, 1))


def project_directives(
    directives: DirectivesState,
    seat: Seat,
    *,
    omniscient: bool = False,
    present: bool = True,
    deal_ledger: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Project the v1.2 `directives` block for `seat` (contract §3).

    Everything is public except `hypnosis.mod_hand`, which the Goddess sees as `[]` (she keeps
    `mod_hand_count`). Returns None for pre-v1.2 bridges that never sent the block.
    `deal_ledger` (server-derived from `deal_accepted` events) is attached as `accepted_deals`
    so briefs can quote the price of the deals accepted on the current deal.
    """
    if not present and not directives.enabled:
        return None
    view = directives.model_dump()
    if seat != "player" and not omniscient:
        view["hypnosis"]["mod_hand"] = []
    pending = view.get("pending_deal")
    if isinstance(pending, dict):
        secs = _deal_seconds_left(directives.pending_deal.deadline_at if directives.pending_deal else None)
        if secs is not None:
            pending["seconds_left"] = secs
    if deal_ledger:
        view["accepted_deals"] = [
            dict(d) for d in deal_ledger if d.get("deal_index") == directives.deal_index
        ]
    return view


def project_state_for_seat(
    snapshot: RawStateSnapshot,
    seat: Seat,
    *,
    omniscient: bool = False,
    include_souls: bool = True,
    effect_lookup: dict[str, str] | None = None,
    public_history: bool = True,
    goddess_can_peek: bool = False,
    voice_options: list[dict[str, str]] | None = None,
    deal_ledger: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a strict Fog-of-War filtered, token-compact view of the state for `seat`."""
    glasses = [_project_glass(g, seat, omniscient) for g in snapshot.table.glasses]

    player_view: dict[str, Any] = {
        "alcohol": snapshot.player.alcohol,
        "max_alcohol": snapshot.player.max_alcohol,
        "intoxication_stage": snapshot.player.intoxication_stage,
        "candles": snapshot.player.candles,
        "max_candles": snapshot.player.max_candles,
        "coins": snapshot.player.coins,
        "souls_count": len(snapshot.player.souls),
        "hand_count": len(snapshot.player.hand),
    }
    if include_souls and snapshot.player.souls:
        player_view["souls"] = [s.name for s in snapshot.player.souls]
    if public_history:
        player_view["drink_history"] = [dict(d) for d in snapshot.player.drink_history]
        player_view["special_drinks_drunk"] = list(snapshot.player.special_drinks_drunk)
        player_view["tricks_used"] = _project_tricks_used(
            snapshot.player.tricks_used, seat, omniscient
        )
    if seat == "player" or omniscient:
        # Progression level, initial hand count, hand limit & overflow discard count are Player-only
        # (the Goddess only ever sees hand_count).
        if snapshot.player.level is not None:
            player_view["level"] = snapshot.player.level
        if snapshot.player.initial_hand_count is not None:
            player_view["initial_hand_count"] = snapshot.player.initial_hand_count
        if snapshot.player.hand_limit is not None:
            player_view["hand_limit"] = snapshot.player.hand_limit
        if snapshot.player.discard_required > 0:
            player_view["discard_required"] = snapshot.player.discard_required
        player_view["hand"] = [
            _compact_trick_card(c, effect_lookup=effect_lookup)
            for c in snapshot.player.hand
        ]
        player_view["skill_item_choices"] = [
            _compact_named_item(
                item, include_description=True, effect_lookup=effect_lookup
            )
            for item in snapshot.player.skill_item_choices
        ]

    goddess_view: dict[str, Any] = {
        "alcohol": snapshot.goddess.alcohol,
        "max_alcohol": snapshot.goddess.max_alcohol,
        "intoxication_stage": snapshot.goddess.intoxication_stage,
        "candles": snapshot.goddess.candles,
        "max_candles": snapshot.goddess.max_candles,
        "souls_count": len(snapshot.goddess.souls),
        "active_rules": [
            _compact_named_item(
                r, include_description=True, effect_lookup=effect_lookup
            )
            for r in snapshot.goddess.active_rules
        ],
        "pending_rule_proposal": (
            _compact_named_item(
                snapshot.goddess.pending_rule_proposal,
                include_description=True,
                effect_lookup=effect_lookup,
            )
            if snapshot.goddess.pending_rule_proposal is not None
            else None
        ),
    }
    if include_souls and snapshot.goddess.souls:
        goddess_view["souls"] = [s.name for s in snapshot.goddess.souls]
    if snapshot.goddess.rule_gauge is not None:
        goddess_view["rule_gauge"] = snapshot.goddess.rule_gauge.model_dump()
    if public_history:
        goddess_view["drink_history"] = [dict(d) for d in snapshot.goddess.drink_history]
    if seat == "goddess" or omniscient:
        goddess_view["rule_proposal_options"] = [
            _compact_named_item(
                r, include_description=True, effect_lookup=effect_lookup
            )
            for r in snapshot.goddess.rule_proposal_options
        ]
        if snapshot.goddess.shuffle_peek_memory is not None:
            goddess_view["shuffle_peek_memory"] = dict(
                snapshot.goddess.shuffle_peek_memory
            )

    seat_legal_actions = _enrich_legal_actions(
        snapshot.legal_actions.player
        if seat == "player"
        else snapshot.legal_actions.goddess,
        snapshot,
        seat,
        goddess_can_peek=goddess_can_peek,
        voice_options=voice_options,
    )
    if seat == "goddess" and seat in snapshot.takeover_control.paused_seats:
        seat_legal_actions = []

    table_meta: dict[str, Any] = {
        "goddess_peeked_this_turn": snapshot.table.goddess_peeked_this_turn.model_dump(),
    }
    raw_peek_blocked = snapshot.table.goddess_peek_blocked_reason
    peek_blocked_reason = (
        raw_peek_blocked.strip()
        if isinstance(raw_peek_blocked, str) and raw_peek_blocked.strip()
        else ("rule_active_turn" if len(snapshot.goddess.active_rules) > 0 else None)
    )
    if peek_blocked_reason:
        table_meta["goddess_peek_blocked_reason"] = peek_blocked_reason
    if public_history and snapshot.table.reroll_cost is not None:
        table_meta["reroll_cost"] = snapshot.table.reroll_cost
    if snapshot.table.reroll_count is not None:
        table_meta["reroll_count"] = snapshot.table.reroll_count
    if snapshot.table.free_rerolls_per_turn is not None:
        table_meta["free_rerolls_per_turn"] = snapshot.table.free_rerolls_per_turn
    if snapshot.table.reroll_cost_schedule:
        table_meta["reroll_cost_schedule"] = list(snapshot.table.reroll_cost_schedule)
    if snapshot.table.rule_change_cost is not None:
        table_meta["rule_change_cost"] = snapshot.table.rule_change_cost
    if snapshot.table.rule_change_cost_schedule:
        table_meta["rule_change_cost_schedule"] = list(snapshot.table.rule_change_cost_schedule)
    if snapshot.table.trick_tax_cost is not None and snapshot.table.trick_tax_cost > 0:
        table_meta["trick_tax_cost"] = snapshot.table.trick_tax_cost
    if snapshot.table.dealt_drinks:
        table_meta["dealt_drinks"] = [dict(d) for d in snapshot.table.dealt_drinks]

    projected: dict[str, Any] = {
        "perspective": seat,
        "omniscient_debug": omniscient,
        "bridge_session_id": snapshot.bridge_session_id,
        "state_seq": snapshot.seq,
        "game": snapshot.game.model_dump(exclude_none=True),
        "takeover_paused": snapshot.takeover_control.is_seat_paused(seat),
        "table": table_meta,
        "glasses": glasses,
        "player": player_view,
        "goddess": goddess_view,
        "legal_actions": seat_legal_actions,
    }
    directives_view = project_directives(
        snapshot.directives,
        seat,
        omniscient=omniscient,
        present="directives" in snapshot.model_fields_set,
        deal_ledger=deal_ledger,
    )
    if directives_view is not None:
        projected["directives"] = directives_view
    if projected["takeover_paused"]:
        projected["takeover_hotkey"] = snapshot.takeover_control.hotkey
    return projected


def filter_events_for_seat(
    events: list[GameEvent],
    seat: Seat,
    *,
    omniscient: bool = False,
) -> list[dict[str, Any]]:
    """Filter delta events according to Fog-of-War visibility and strip secret target_glass."""
    result: list[dict[str, Any]] = []
    for ev in events:
        if not (omniscient or ev.visibility == "public" or ev.visibility == seat):
            continue
        # Defense-in-depth: never leak player's trick-card target glass to Goddess
        if ev.type == "trick_target_glass_selected" and seat == "goddess" and not omniscient:
            continue
        entry: dict[str, Any] = {
            "event_id": ev.event_id,
            "type": ev.type,
            "actor": ev.actor,
            "summary": ev.summary,
            "visibility": ev.visibility,
        }
        if ev.data:
            if ev.type == "trick_card_played" and seat == "goddess" and not omniscient:
                filtered_data = {
                    k: v
                    for k, v in ev.data.items()
                    if k not in _GODDESS_STRIPPED_TRICK_DATA_KEYS
                }
                if filtered_data:
                    entry["data"] = filtered_data
                # Also strip target glass reference from summary if raw summary leaked it
                card_name = filtered_data.get("card_name") or filtered_data.get("card_id")
                if card_name and ("glass #" in ev.summary.lower() or "abv" in ev.summary.lower()):
                    entry["summary"] = f"Darling played trick card '{card_name}'."
            elif ev.type == "goddess_peeked" and seat == "player" and not omniscient:
                # Never leak peeked drinks to player — only expose window
                entry["data"] = {"window": ev.data.get("window", "unknown")}
            else:
                entry["data"] = dict(ev.data)
        result.append(entry)
    return result


def filter_human_chat_for_seat(
    messages: list[HumanChatMessage],
    seat: Seat,
) -> list[dict[str, Any]]:
    """Return human trash-talk messages addressed to this seat or to all."""
    return [
        {
            "chat_id": m.chat_id,
            "sender": m.sender,
            "text": m.text,
            "target_seat": m.target_seat,
        }
        for m in messages
        if m.target_seat == "all" or m.target_seat == seat
    ]


def _pos_label(position: Any) -> str:
    return POSITION_LABELS_ZH.get(str(position), str(position or "?"))


def deal_summary_zh(kind: Any, text: Any) -> str:
    """Chinese summary of what a bar deal buys (never mentions hypnosis)."""
    if kind == "no_peek":
        return "「这回合，不许偷看。」成交后本桌洗杯时无法感知杯底。"
    if kind == "dare":
        return "发动一次「这杯我敢留」——用 push_glass 把 1 杯推给亲爱的（推哪杯你自己挑）"
    mode, line = classify_dialogue_text(str(text or ""))
    if mode == "exact":
        return f"说出『{line}』"
    return f"下一句按「{line}」的语气/称呼回应"


def hypnosis_effect_summary_zh(effect: dict[str, Any]) -> str | None:
    """Chinese `<效果摘要>` of an active hypnosis effect (None for effects without a brief line)."""
    name = effect.get("effect")
    if name == "goddess_first":
        if effect.get("stage") == "goddess_locked" and effect.get("goddess_position"):
            return f"你已先拿走【{_pos_label(effect.get('goddess_position'))}】那杯，现在轮到亲爱的从剩下的杯子里选"
        return "你必须先从 3 杯里选 1 杯，选中后这杯酒会立刻公开"
    if name == "force_glass":
        return f"必须喝【{_pos_label(effect.get('position'))}】那杯"
    if name == "dialogue_only":
        text = str(effect.get("text") or "").strip()
        mode = effect.get("mode")
        if mode is None:
            mode, text = classify_dialogue_text(text)
        elif mode == "exact":
            mode2, inner = classify_dialogue_text(text)
            if mode2 == "exact":
                text = inner
        if mode == "exact":
            return f"必须说出『{text}』"
        return f"下一句按这个暗示入戏：「{text}」"
    if name == "kiss_sync":
        return "亲爱的吻了你，你们的醉意被强行拉齐了"
    return None


_DIALOGUE_SUGGESTION = (
    "这桌还没结束。试着从这个角色的心境出发做选择。"
    "你可以一时偏心亲爱的、凭直觉随手选，也可以照样争胜。入戏多深，由你自己拿捏。"
)
_RAGE_LINE = (
    "【酒瘾暴走】亲爱的居然敢不让你喝酒！这次可别让他好过。"
    "谈交易时尽管漫天要价，提规则时冲着他的软肋去。怎么赢，由你决定。"
)
_DEAL_DONE_SUFFIX = "（按你自己的性格嘴炮，这不是催眠！）"


def _ledger_price(
    accepted: list[dict[str, Any]], kind: str, entry: dict[str, Any] | None = None
) -> Any:
    if entry is not None:
        if entry.get("price") is not None:
            return entry.get("price")
        deal_id = entry.get("deal_id")
        if deal_id:
            for d in accepted:
                if d.get("deal_id") == deal_id:
                    return d.get("price")
    for d in reversed(accepted):
        if d.get("kind") == kind:
            return d.get("price")
    return None


def goddess_directive_lines(
    directives: dict[str, Any], *, deal_timeout_s: float = 20.0
) -> list[str]:
    """§7.3 Goddess brief lines (dare / hypnosis / bar deal / rage), placed at the top of the brief.

    The four scenes use separate templates: a bar deal line never says 「你被催眠了」.
    """
    lines: list[str] = []
    dare = directives.get("dare") or {}
    hyp = directives.get("hypnosis") or {}
    effect = hyp.get("active_effect") if isinstance(hyp.get("active_effect"), dict) else None
    active = [d for d in directives.get("active") or [] if isinstance(d, dict)]
    accepted = [d for d in directives.get("accepted_deals") or [] if isinstance(d, dict)]

    # 1) 「这杯我敢留」
    if dare.get("status") == "active" and dare.get("active_position"):
        lines.append(
            f"【你推出了这杯】你把【{_pos_label(dare['active_position'])}】那杯推给了亲爱的；"
            "若他不信且不出牌直接拿别杯，你必须喝这杯。"
        )
    elif dare.get("status") == "forced" and dare.get("active_position"):
        lines.append(
            f"【敢留反锁】亲爱的没出牌就拿了别杯，你必须喝自己推出的【{_pos_label(dare['active_position'])}】那杯。"
        )

    # 2) Hypnosis effects (破例)
    if effect is not None and effect.get("effect") != "no_drink_taunt":
        summary = hypnosis_effect_summary_zh(effect)
        if effect.get("effect") == "dialogue_only":
            # The dialogue box may have delivered the line before her first decision.
            if any(d.get("source") == "hypnosis" and d.get("status") == "fulfilled" for d in active):
                lines.append(f"【催眠余韵】你已回应过「{effect['text']}」，不用重说。{_DIALOGUE_SUGGESTION}")
            else:
                lines.append(f"【你被催眠了】{summary}。{_DIALOGUE_SUGGESTION}")
        elif summary:
            lines.append(f"【你被催眠了】{summary}。")
    elif effect is None:
        for d in active:
            if d.get("source") == "hypnosis" and d.get("status", "active") == "active":
                text = str(d.get("text") or "")
                summary = hypnosis_effect_summary_zh(
                    {
                        "effect": "dialogue_only",
                        "mode": "exact" if d.get("kind") == "say_line" else "tone",
                        "text": text,
                    }
                )
                lines.append(f"【你被催眠了】{summary}。{_DIALOGUE_SUGGESTION}")

    pukey_kiss = hyp.get("pukey_kiss") or {}
    if pukey_kiss.get("active"):
        lines.append(
            "【本局吻过】亲爱的本局用过「吻我」。此后他的「呕吐之吻」有一半概率把他的增醉全部转给你，"
            "另一半你们平分他的增醉，奇数多的 1 点归他。你自己的酒照常结算。"
        )
        outcome = pukey_kiss.get("last_outcome")
        if outcome:
            result = "你接下了他全部的醉意" if outcome["outcome"] == "success" else "你们分担了他的醉意"
            lines.append(
                f"【上次呕吐之吻】{result}。他 +{outcome['player_gain']}，你 +{outcome['goddess_gain']}。"
            )

    # 3) Rage (被挑衅狂暴)
    if (effect is not None and effect.get("effect") == "no_drink_taunt") or int(
        hyp.get("rage_deals_remaining") or 0
    ) > 0:
        lines.append(_RAGE_LINE)

    # 4) Bar deals (交锋)
    for d in active:
        if d.get("source") != "deal" or d.get("status", "active") != "active":
            continue
        kind = "say_line" if d.get("kind") == "say_line" else "tone"
        text = str(d.get("text") or "").strip()
        if kind == "say_line":
            _mode, inner = classify_dialogue_text(text)
            summary = f"说出『{inner}』"
        else:
            summary = f"下一句按「{text}」的语气/称呼回应"
        price = _ledger_price(accepted, "dialogue", d)
        price_str = f"{price} 硬币" if price is not None else "约定的硬币"
        lines.append(f"【吧台交易成立】你收下了 {price_str}，履行约定：{summary}。{_DEAL_DONE_SUFFIX}")
    if dare.get("status") == "awaiting_push":
        price = _ledger_price(accepted, "dare")
        price_str = f"{price} 硬币" if price is not None else "约定的硬币"
        lines.append(
            f"【吧台交易成立】你收下了 {price_str}，履行约定："
            f"{deal_summary_zh('dare', None)}。{_DEAL_DONE_SUFFIX}"
        )

    deal = directives.get("pending_deal")
    if isinstance(deal, dict):
        state = str(deal.get("state") or "")
        summary = deal_summary_zh(deal.get("kind"), deal.get("text"))
        secs = deal.get("seconds_left")
        secs_val = int(round(secs)) if isinstance(secs, (int, float)) else int(deal_timeout_s)
        if state in DEAL_AWAITING_GODDESS_STATES:
            lines.append(
                f"【吧台开价】亲爱的出 {deal.get('price')} 硬币，想买：{summary}。"
                f"{secs_val} 秒内用 respond_deal(deal_id=\"{deal.get('deal_id')}\", "
                "decision=\"accept\"|\"reject\"|\"counter\") 回应；还价只能 1 次且必须高于原价。"
                "接不接、要价多少，全凭你自己的性格。"
            )
        elif state in DEAL_AWAITING_PLAYER_STATES:
            lines.append(
                f"【吧台开价】你已还价 {deal.get('counter_price')} 硬币（他想买：{summary}），等亲爱的决定。"
            )
    return lines


_EFFECT_HINTS: dict[str, str] = {
    "goddess_first": "she picks and reveals her glass, then you pick from the rest",
    "force_glass": "target_position reserves her glass; you pick immediately; Hell caps her gain at 30%",
    "kiss_sync": "once per match; raises the lower ratio up to max minus 1 and ends the table without drinking",
    "no_drink_taunt": "you pick immediately and she skips drinking; survive +200 coins; she strikes back",
}


def _directive_status_lines(directives: dict[str, Any], seat: str) -> list[str]:
    """Compact English status lines for the directive system (both seats)."""
    lines: list[str] = []
    hyp = directives.get("hypnosis") or {}
    dare = directives.get("dare") or {}

    if seat == "player" and hyp.get("mod_hand"):
        parts = []
        for c in hyp["mod_hand"]:
            chance = c.get("success_chance")
            chance_str = f"{round(float(chance) * 100)}%" if isinstance(chance, (int, float)) else "?"
            status = "ok" if c.get("playable") else f"not playable: {c.get('unplayable_reason') or '?'}"
            parts.append(f"{c.get('name') or c.get('id')}(chance={chance_str}, {status})")
        lines.append("Hypnosis: [" + ", ".join(parts) + "] -> play_hypnosis or play_hypnosis(text=...)")
    elif seat != "player" and hyp.get("mod_hand_count"):
        chance = hyp.get("current_chance")
        chance_str = (
            f", chance {round(float(chance) * 100)}%" if isinstance(chance, (int, float)) else ""
        )
        lines.append(f"Darling Mod Cards: {hyp['mod_hand_count']} (Hypnosis{chance_str})")

    if seat == "player" and hyp.get("pending_effect_choice"):
        effects = hyp.get("available_effects") or []
        hints = "; ".join(f"{e} ({_EFFECT_HINTS.get(e, '')})" for e in effects)
        lines.append(f"Hypnosis SUCCEEDED -> choose_hypnosis_effect(effect=...): {hints}")
        if "kiss_sync" in effects:
            lines.append(
                "Kiss Sync risk: you can end up one point from a bust. Your later Pukey Kiss "
                "keeps all the gain on you 50% of the time and at least half the rest of the time."
            )

    if seat == "player" and (hyp.get("pukey_kiss") or {}).get("active"):
        lines.append(
            "Kiss Sync used this match. Pukey Kiss now has a 50% chance of full transfer to the Goddess and a 50% "
            "chance to split your drinking gain, with any odd point on you. The normal hand clear remains."
        )

    effect = hyp.get("active_effect") if isinstance(hyp.get("active_effect"), dict) else None
    if effect is not None:
        name = effect.get("effect")
        if name == "goddess_first":
            stage = effect.get("stage")
            detail = (
                f"Goddess took the {effect.get('goddess_position')} glass first"
                if stage in ("goddess_locked", "done")
                else "Goddess chooses first"
            )
            lines.append(f"Hypnosis Effect: goddess_first ({detail})")
        elif name == "force_glass":
            lines.append(
                f"Hypnosis Effect: force_glass (Goddess must drink the {effect.get('position')} glass)"
            )
        elif name == "no_drink_taunt":
            lines.append(
                "Hypnosis Effect: no_drink_taunt (Goddess skips drinking this deal; Darling +200 coins "
                "if he survives; she chooses a rule and removes his first free drink reroll next deal)"
            )
        elif name == "dialogue_only":
            if seat == "player":
                lines.append(
                    f"Hypnosis Effect: dialogue_only ({effect.get('mode')}: {effect.get('text')}). "
                    "She decides how it affects her choices this deal."
                )
        elif name:
            lines.append(f"Hypnosis Effect: {name}")
    rage = int(hyp.get("rage_deals_remaining") or 0)
    if rage > 0:
        lines.append(f"Goddess Rage: {rage} deal(s)")

    if dare.get("status") == "active" and dare.get("active_position"):
        pos = dare.get("active_position")
        if seat == "player":
            lines.append(
                f"Dare: Goddess pushed the {pos} glass -> take it, or take another glass WITHOUT "
                "playing any card and she must drink it; playing any card cancels the dare (30% chance of +1 rule gauge)"
            )
        else:
            lines.append(f"Dare: you pushed the {pos} glass")
    elif dare.get("status") == "awaiting_push":
        lines.append(
            "Dare: dare deal accepted -> the Goddess must push_glass(glass_index) now"
            if seat != "player"
            else "Dare: dare deal accepted - waiting for the Goddess to push a glass"
        )
    elif seat == "goddess" and dare.get("enabled") and dare.get("status", "none") == "none":
        lines.append(
            f"Dare uses: {dare.get('uses_remaining', 0)} this stage, "
            f"{dare.get('bonus_uses_remaining', 0)} active-only Kiss Sync bonus"
        )

    allowed = directives.get("goddess_allowed_positions")
    if seat != "player" and isinstance(allowed, list) and allowed:
        lines.append("Allowed Glasses (enforced): [" + ", ".join(str(a) for a in allowed) + "]")

    active = [
        d for d in directives.get("active") or []
        if isinstance(d, dict) and d.get("status", "active") == "active"
    ]
    if active and seat == "player":
        parts = [f"{d.get('source')}:{d.get('kind')} \"{d.get('text')}\"" for d in active]
        lines.append("Performance Constraints: [" + "; ".join(parts) + "]")

    deal = directives.get("pending_deal")
    if isinstance(deal, dict) and seat == "player":
        state = str(deal.get("state") or "")
        secs = deal.get("seconds_left")
        secs_str = f" ({int(round(secs))}s left)" if isinstance(secs, (int, float)) else ""
        if state in DEAL_AWAITING_GODDESS_STATES:
            lines.append(
                f"Deal Pending: {deal.get('kind')} for {deal.get('price')} coins - waiting for the "
                f"Goddess{secs_str}"
            )
        elif state in DEAL_AWAITING_PLAYER_STATES:
            lines.append(
                f"Deal Counter: Goddess wants {deal.get('counter_price')} coins -> "
                f"respond_deal_counter(deal_id=\"{deal.get('deal_id')}\", accept=true|false){secs_str}"
            )
    if seat == "player" and directives.get("enabled") and directives.get("goddess_is_mcp"):
        lines.append(
            f"Bar Deals: {directives.get('deals_accepted_this_match', 0)} accepted this match, "
            f"{directives.get('deals_this_deal', 0)} offered this deal"
        )
    return lines


def format_turn_brief(
    projected: dict[str, Any],
    recent_events: list[dict[str, Any]],
    human_chat: list[dict[str, Any]],
    *,
    deal_timeout_s: float = 20.0,
) -> str:
    """Build a crisp tactical-free factual digest for fast LLM comprehension."""
    game = projected["game"]
    p = projected["player"]
    g = projected["goddess"]
    seat = projected["perspective"]
    directives = projected.get("directives")

    diff_str = game.get("difficulty")
    diff_tag = f" ({'Hard' if diff_str == 'hard' else 'Normal'})" if diff_str else ""
    player_extra_parts: list[str] = [
        f"{p['candles']}/{p['max_candles']} candles",
        f"{p['coins']} coins",
    ]
    if seat == "player" or projected.get("omniscient_debug"):
        if p.get("level") is not None:
            player_extra_parts.insert(0, f"Lv.{p['level']}")
        if p.get("hand_limit") is not None:
            player_extra_parts.append(f"hand {p.get('hand_count', 0)}/{p['hand_limit']}")

    lines: list[str] = []
    if seat == "goddess" and isinstance(directives, dict):
        # §7.3: dare / hypnosis / deal / rage lines go FIRST in the Goddess brief
        lines.extend(goddess_directive_lines(directives, deal_timeout_s=deal_timeout_s))
    lines.append(
        (
            f"R{game.get('round_number', 0)} T{game.get('turn_number', 0)} "
            f"[{game.get('phase', 'idle')}]{diff_tag} | "
            f"Player {p['alcohol']}/{p['max_alcohol']} alc ({', '.join(player_extra_parts)}) | "
            f"Goddess {g['alcohol']}/{g['max_alcohol']} alc ({g['candles']}/{g['max_candles']} candles)"
        )
    )

    glass_parts: list[str] = []
    for gl in projected["glasses"]:
        idx = gl["index"]
        pos = gl.get("position")
        label = f"{idx}({pos})" if pos else str(idx)
        if gl["consumed"]:
            glass_parts.append(f"{label}:EMPTY")
        elif gl["known"] or projected.get("omniscient_debug"):
            name = gl.get("drink_name") or gl.get("drink_id") or "Drink"
            abv = gl.get("abv")
            tp = gl.get("tp")
            mods = gl.get("modifiers")
            extras: list[str] = []
            if tp is not None:
                extras.append(f"TP{tp}")
            if mods:
                extras.append("+".join(mods))
            extra_str = ("," + ",".join(extras)) if extras else ""
            glass_parts.append(f"{label}:{name}({abv}ABV{extra_str})")
        else:
            glass_parts.append(f"{label}:?")
    lines.append("Glasses: [" + ", ".join(glass_parts) + "]")

    table_meta = projected.get("table") or {}
    dealt = table_meta.get("dealt_drinks") or []
    if dealt:
        dealt_parts = [
            f"{d.get('drink_name') or d.get('drink_id')}({d.get('abv')}ABV)"
            for d in dealt
        ]
        if game.get("phase") == "player_choose_drinks":
            rc = table_meta.get("reroll_cost")
            rc_cnt = table_meta.get("reroll_count", 0)
            sched = table_meta.get("reroll_cost_schedule")
            sched_str = f", schedule={sched}" if sched else ""
            lines.append(
                f"Dealt Drinks: [{', '.join(dealt_parts)}] | Reroll Cost: {rc} (count={rc_cnt}{sched_str})"
            )
        else:
            lines.append("Dealt Pool (pre-shuffle): [" + ", ".join(dealt_parts) + "]")

    if game.get("phase") == "player_respond_rule" and table_meta.get("rule_change_cost") is not None:
        rc_sched = table_meta.get("rule_change_cost_schedule")
        rc_sched_str = f" (schedule={rc_sched})" if rc_sched else ""
        lines.append(f"Rule Reject/Reroll Cost: {table_meta['rule_change_cost']}{rc_sched_str}")

    if table_meta.get("trick_tax_cost"):
        lines.append(f"Active Trick Tax: {table_meta['trick_tax_cost']} coins/card")

    peeked = table_meta.get("goddess_peeked_this_turn") or {}
    if peeked.get("shuffle") or peeked.get("select"):
        windows = [w for w in ("shuffle", "select") if peeked.get(w)]
        lines.append("Goddess Peeked This Turn: " + ", ".join(windows))

    peek_blocked = table_meta.get("goddess_peek_blocked_reason")
    if peek_blocked:
        lines.append(f"Goddess Peek Disabled: {peek_blocked}")

    if seat == "player" and p.get("hand"):
        hand_parts: list[str] = []
        for c in p["hand"]:
            r_val = c.get("rank")
            if isinstance(r_val, int) and r_val > 0:
                r_label = "[Lv.MAX]" if r_val >= 4 else f"[Lv.{r_val}]"
            else:
                r_label = ""
            hand_parts.append(
                f"{c['index']}:{c['name']}{r_label}(minAlc={c['min_alcohol']},ok={c['playable']})"
            )
        lines.append("Hand: [" + ", ".join(hand_parts) + "]")

    if seat == "player" and game.get("phase") == "player_discard":
        need = p.get("discard_required", 0)
        limit = p.get("hand_limit")
        lines.append(
            f"Hand Overflow: discard exactly {need} card(s) via discard_cards(card_indices) "
            f"(hand {p.get('hand_count', 0)} / limit {limit if limit is not None else '?'})"
        )

    if g.get("active_rules"):
        rule_names = [r["name"] for r in g["active_rules"]]
        lines.append("Active Rules: [" + ", ".join(rule_names) + "]")

    gauge = g.get("rule_gauge")
    if isinstance(gauge, dict) and gauge.get("max"):
        lines.append(f"Rule Gauge: {gauge.get('value')}/{gauge.get('max')}")

    if isinstance(directives, dict):
        lines.extend(_directive_status_lines(directives, seat))

    if recent_events:
        ev_summaries = [ev["summary"] for ev in recent_events[-4:] if ev.get("summary")]
        if ev_summaries:
            lines.append("Recent: " + " | ".join(ev_summaries))

    if human_chat:
        chats = [c["text"] for c in human_chat]
        lines.append("Human Chat: " + " | ".join(chats))

    return "\n".join(lines)
