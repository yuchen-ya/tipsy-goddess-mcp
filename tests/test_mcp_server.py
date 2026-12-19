"""Unit and integration tests for the Tipsy Goddess Bidirectional MCP Server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from mcp_server.app import create_app
from mcp_server.config import (
    AppConfig,
    DebugSection,
    GameSection,
    GoddessSection,
    InfoSection,
    IPCSection,
    LoggingSection,
    ServerSection,
    TurnSection,
    VoiceSection,
)
from mcp_server.mock_game import MockGameOptions, MockLuaGameBridge


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _tool_result_json(result: Any) -> dict[str, Any]:
    """Extract dict payload from MCP CallToolResult (structuredContent or text content)."""
    if getattr(result, "structuredContent", None) is not None:
        return dict(result.structuredContent)
    for item in result.content:
        text = getattr(item, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"Empty tool result: {result!r}")


def _make_config(
    ipc_dir: Path,
    data_dir: Path,
    port: int,
    *,
    omniscient: bool = False,
    pure_battle_mode: bool = False,
    fast_forward: bool = False,
    goddess_can_peek: bool = False,
    shuffle_window_hold_seconds: float = 0.0,
    public_history: bool = True,
    voice_enabled: bool = True,
    match_log_dir: Path | None = None,
    turn_timeout: float = 10.0,
) -> AppConfig:
    return AppConfig(
        server=ServerSection(host="127.0.0.1", port=port, data_dir=str(data_dir)),
        ipc=IPCSection(
            dir=str(ipc_dir),
            poll_interval_seconds=0.015,
            heartbeat_interval_seconds=0.5,
            seat_lease_ttl_seconds=4.0,
            command_ack_timeout_seconds=3.0,
            retain_state_files=15,
        ),
        turn=TurnSection(timeout_seconds=turn_timeout, default_wait_seconds=3.0),
        game=GameSection(pure_battle_mode=pure_battle_mode, fast_forward=fast_forward),
        goddess=GoddessSection(
            can_peek=goddess_can_peek,
            shuffle_window_hold_seconds=shuffle_window_hold_seconds,
        ),
        info=InfoSection(public_history=public_history),
        voice=VoiceSection(enabled=voice_enabled),
        logging=LoggingSection(
            match_log_dir=str(match_log_dir) if match_log_dir is not None else ""
        ),
        debug=DebugSection(omniscient=omniscient),
    )


@contextlib.asynccontextmanager
async def _running_http_server(
    config: AppConfig,
) -> AsyncIterator[tuple[str, Any]]:
    app = create_app(config)
    uv_config = uvicorn.Config(
        app,
        host=config.server.host,
        port=config.server.port,
        log_level="warning",
    )
    server = uvicorn.Server(uv_config)
    task = asyncio.create_task(server.serve())
    base_url = f"http://{config.server.host}:{config.server.port}"

    # Wait until /health responds
    async with httpx.AsyncClient() as client:
        for _ in range(100):
            try:
                resp = await client.get(f"{base_url}/health", timeout=0.5)
                if resp.status_code == 200:
                    break
            except Exception:
                await asyncio.sleep(0.05)
        else:
            server.should_exit = True
            await task
            raise RuntimeError("MCP HTTP server failed to start")

    try:
        yield base_url, app
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5.0)


@contextlib.asynccontextmanager
async def _connect_mcp_http(url: str) -> AsyncIterator[ClientSession]:
    async with streamable_http_client(url) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            yield session


async def _wait_until(predicate, *, timeout: float = 3.0, interval: float = 0.03) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("Condition did not become true before timeout")


# ----------------------------------------------------------------------
# 1. Dual Endpoint Surface Isolation, Resources & Prompts
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dual_endpoints_tools_resources_prompts_and_fallbacks(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc"
    empty_data_dir = tmp_path / "empty_data"
    empty_data_dir.mkdir()
    port = _find_free_port()
    cfg = _make_config(ipc_dir, empty_data_dir, port)

    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=1))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
            ):
                player_tools = {t.name for t in (await player_sess.list_tools()).tools}
                goddess_tools = {t.name for t in (await goddess_sess.list_tools()).tools}

                assert player_tools == {
                    "wait_for_turn",
                    "get_state",
                    "say_dialogue",
                    "release_seat",
                    "respond_drink_deal",
                    "play_trick_card",
                    "select_glass",
                    "respond_rule_proposal",
                    "choose_skill_item",
                    "discard_cards",
                    # v1.2 directive system (design v2.0 §7.2)
                    "play_hypnosis",
                    "choose_hypnosis_effect",
                    "offer_deal",
                    "respond_deal_counter",
                }
                assert goddess_tools == {
                    "wait_for_turn",
                    "get_state",
                    "say_dialogue",
                    "release_seat",
                    "select_glass",
                    "propose_rule",
                    "peek",
                    "pass_window",
                    "push_glass",
                    "respond_deal",
                }

                # Strictly isolated persona prompts
                player_prompts = {p.name for p in (await player_sess.list_prompts()).prompts}
                goddess_prompts = {p.name for p in (await goddess_sess.list_prompts()).prompts}
                assert player_prompts == {"darling_persona"}
                assert goddess_prompts == {"femme_soule_persona"}

                # Fallback prompts & resources load gracefully when data/ is empty
                p_prompt = await player_sess.get_prompt("darling_persona")
                assert "Darling" in p_prompt.messages[0].content.text
                g_prompt = await goddess_sess.get_prompt("femme_soule_persona")
                assert "Femme Soule" in g_prompt.messages[0].content.text

                for sess in (player_sess, goddess_sess):
                    res_uris = {str(r.uri) for r in (await sess.list_resources()).resources}
                    assert {"game://rules", "game://catalog"}.issubset(res_uris)
                    rules_res = await sess.read_resource("game://rules")
                    assert "PUKEY GODDESS SHOT TRICK" in rules_res.contents[0].text
                    cat_res = await sess.read_resource("game://catalog")
                    parsed_cat = json.loads(cat_res.contents[0].text)
                    assert parsed_cat["status"] == "fallback"

                # Now populate data/ dynamically and verify live reload without restart
                (empty_data_dir / "rules.md").write_text("# Custom Canon Rules", encoding="utf-8")
                (empty_data_dir / "localization_catalog.json").write_text(
                    json.dumps({"trick_cards": {"DA_SkillItemV2_Peek": {"name": "偷瞄"}}}),
                    encoding="utf-8",
                )
                (empty_data_dir / "persona_darling.md").write_text(
                    "CANON DARLING PROMPT", encoding="utf-8"
                )
                rules_live = await player_sess.read_resource("game://rules")
                assert "Custom Canon Rules" in rules_live.contents[0].text
                cat_live = json.loads((await goddess_sess.read_resource("game://catalog")).contents[0].text)
                assert cat_live["trick_cards"]["DA_SkillItemV2_Peek"]["name"] == "偷瞄"
                p_live = await player_sess.get_prompt("darling_persona")
                assert "CANON DARLING PROMPT" in p_live.messages[0].content.text
    finally:
        await mock.stop()


# ----------------------------------------------------------------------
# 2. Fog of War Perspective Isolation & Debug Omniscient Switch
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fog_of_war_strict_isolation_and_omniscient_debug(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc"
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    # Part A: Strict Fog of War (default omniscient=False)
    port = _find_free_port()
    cfg = _make_config(ipc_dir, data_dir, port, omniscient=False)
    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=2, seed=7))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
            ):
                p_state = _tool_result_json(await player_sess.call_tool("get_state", {}))["state"]
                g_state = _tool_result_json(await goddess_sess.call_tool("get_state", {}))["state"]

                assert p_state["omniscient_debug"] is False
                assert g_state["omniscient_debug"] is False

                # Glass 0: known by player ONLY
                assert p_state["glasses"][0]["known"] is True
                assert p_state["glasses"][0]["drink_id"] is not None
                assert "known_by_goddess" not in p_state["glasses"][0]

                assert g_state["glasses"][0]["known"] is False
                assert g_state["glasses"][0]["drink_id"] is None
                assert g_state["glasses"][0]["abv"] is None
                assert "known_by_player" not in g_state["glasses"][0]

                # Glass 1: known by goddess ONLY
                assert p_state["glasses"][1]["known"] is False
                assert p_state["glasses"][1]["drink_id"] is None
                assert p_state["glasses"][1]["abv"] is None

                assert g_state["glasses"][1]["known"] is True
                assert g_state["glasses"][1]["drink_id"] is not None

                # Glass 2: hidden from BOTH
                assert p_state["glasses"][2]["known"] is False
                assert p_state["glasses"][2]["abv"] is None
                assert g_state["glasses"][2]["known"] is False
                assert g_state["glasses"][2]["abv"] is None

                # Hand isolation: player sees hand, goddess ONLY sees hand_count
                assert "hand" in p_state["player"]
                assert len(p_state["player"]["hand"]) == p_state["player"]["hand_count"] == 2
                assert "hand" not in g_state["player"]
                assert "skill_item_choices" not in g_state["player"]
                assert g_state["player"]["hand_count"] == 2

                # Goddess rule options never leaked to player
                assert "rule_proposal_options" not in p_state["goddess"]
                assert "rule_proposal_options" in g_state["goddess"]

                # Player uses Sly Peek on glass 2 -> revealed ONLY to player!
                res = _tool_result_json(
                    await player_sess.call_tool(
                        "play_trick_card",
                        {
                            "card_index": 0,
                            "target_glass": 2,
                            "dialogue": "Let me peek...",
                            "wait_next": False,
                        },
                    )
                )
                assert res["ok"] is True

                await _wait_until(lambda: mock.glasses[2].known_by_player)
                # Let bridge ingest latest state
                await asyncio.sleep(0.08)

                p_after = _tool_result_json(await player_sess.call_tool("get_state", {}))["state"]
                g_after = _tool_result_json(await goddess_sess.call_tool("get_state", {}))["state"]
                assert p_after["glasses"][2]["known"] is True
                assert p_after["glasses"][2]["abv"] == 75
                assert g_after["glasses"][2]["known"] is False
                assert g_after["glasses"][2]["abv"] is None
    finally:
        await mock.stop()

    # Part B: Omniscient Debug Mode (omniscient=True) propagated to control.json + projections
    ipc_dir_omni = tmp_path / "ipc_omni"
    port2 = _find_free_port()
    cfg_omni = _make_config(ipc_dir_omni, data_dir, port2, omniscient=True)
    mock2 = MockLuaGameBridge(ipc_dir_omni, options=MockGameOptions(max_candles=1, seed=7))
    await mock2.start()
    try:
        async with _running_http_server(cfg_omni) as (base_url, _app):
            # Verify debug.omniscient = True is written to control.json & read by Lua bridge
            await _wait_until(lambda: mock2._omniscient is True)
            ctrl = json.loads((ipc_dir_omni / "control.json").read_text(encoding="utf-8"))
            assert ctrl["debug"]["omniscient"] is True

            async with _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess:
                g_omni = _tool_result_json(await goddess_sess.call_tool("get_state", {}))["state"]
                assert g_omni["omniscient_debug"] is True
                assert g_omni["glasses"][0]["abv"] is not None
                assert g_omni["glasses"][2]["abv"] == 75
                assert "known_by_player" in g_omni["glasses"][0]
                assert "hand" in g_omni["player"]
    finally:
        await mock2.stop()


# ----------------------------------------------------------------------
# 3. Full Dual-Agent Match, Blocking wait_for_turn, Dialogue & human_chat
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_dual_agent_match_with_dialogue_and_human_chat(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = _find_free_port()
    cfg = _make_config(ipc_dir, data_dir, port, turn_timeout=15.0)

    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=2, seed=42))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
            ):
                # Start Goddess blocking wait_for_turn BEFORE it's her turn
                goddess_wait_task = asyncio.create_task(
                    goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 5.0})
                )

                # Inject targeted & broadcast human_chat trash-talk and let bridge ingest it
                mock.inject_human_chat("Hey Goddess, nice bluff!", target_seat="goddess")
                mock.inject_human_chat("Cheers everyone!", target_seat="all")
                await _wait_until(lambda: _app.state.bridge._max_chat_id >= 2)

                # Player gets turn immediately
                p_turn = _tool_result_json(
                    await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0})
                )
                assert p_turn["status"] == "your_turn"
                assert p_turn["decision_type"] == "player_turn_action"
                # Player only sees "all" chat, NOT goddess-only chat
                p_chat_texts = [c["text"] for c in p_turn["human_chat"]]
                assert "Cheers everyone!" in p_chat_texts
                assert "Hey Goddess, nice bluff!" not in p_chat_texts

                # Standalone say_dialogue works off-turn for Goddess too
                say_res = _tool_result_json(
                    await goddess_sess.call_tool(
                        "say_dialogue", {"text": "Heh, we shall see~", "emotion": "smug"}
                    )
                )
                assert say_res["ok"] is True
                assert any(
                    d["seat"] == "goddess" and d["text"] == "Heh, we shall see~"
                    for d in mock.dialogue_log
                )

                # Player selects glass 0 with inline dialogue -> unblocks Goddess wait_for_turn!
                p_act = _tool_result_json(
                    await player_sess.call_tool(
                        "select_glass",
                        {
                            "glass_index": 0,
                            "dialogue": "Bottoms up on glass 0!",
                            "wait_next": False,
                        },
                    )
                )
                assert p_act["ok"] is True
                assert p_act["dialogue_sent"] is True

                g_turn = _tool_result_json(await asyncio.wait_for(goddess_wait_task, timeout=3.0))
                assert g_turn["status"] == "your_turn"
                assert g_turn["decision_type"] == "select_glass"
                g_chat_texts = [c["text"] for c in g_turn["human_chat"]]
                assert "Hey Goddess, nice bluff!" in g_chat_texts
                assert "Cheers everyone!" in g_chat_texts

                # Drive the rest of the match to completion via both agents,
                # ensuring rule proposal (including reroll + accept) and skill item choice run!
                saw_propose_rule = False
                saw_respond_rule = False
                saw_choose_skill = False
                rerolled_once = False

                # Goddess picks glass 2 (75% ABV)
                g_act = _tool_result_json(
                    await goddess_sess.call_tool(
                        "select_glass",
                        {
                            "glass_index": 2,
                            "dialogue": "A goddess never flinches!",
                            "wait_next": False,
                        },
                    )
                )
                assert g_act["ok"] is True

                for _ in range(40):
                    p_st = _tool_result_json(await player_sess.call_tool("get_state", {}))["state"]
                    phase = p_st["game"]["phase"]
                    if phase == "match_over":
                        break

                    active = p_st["game"]["active_seat"]
                    if active == "player":
                        turn = _tool_result_json(
                            await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0})
                        )
                        if turn["status"] == "match_ended":
                            break
                        dtype = turn["decision_type"]
                        if dtype in ("player_turn_action", "select_glass"):
                            unconsumed = [
                                g["index"] for g in turn["state"]["glasses"] if not g["consumed"]
                            ]
                            res = _tool_result_json(
                                await player_sess.call_tool(
                                    "select_glass",
                                    {"glass_index": unconsumed[0], "wait_next": False},
                                )
                            )
                            assert res["ok"] is True
                        elif dtype == "respond_rule_proposal":
                            saw_respond_rule = True
                            decision = "reroll" if not rerolled_once else "accept"
                            rerolled_once = True
                            res = _tool_result_json(
                                await player_sess.call_tool(
                                    "respond_rule_proposal",
                                    {
                                        "decision": decision,
                                        "dialogue": f"I {decision} this rule!",
                                        "wait_next": False,
                                    },
                                )
                            )
                            assert res["ok"] is True
                        elif dtype == "choose_skill_item":
                            saw_choose_skill = True
                            res = _tool_result_json(
                                await player_sess.call_tool(
                                    "choose_skill_item",
                                    {"item_index": 0, "wait_next": False},
                                )
                            )
                            assert res["ok"] is True
                    elif active == "goddess":
                        turn = _tool_result_json(
                            await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0})
                        )
                        if turn["status"] == "match_ended":
                            break
                        dtype = turn["decision_type"]
                        if dtype == "select_glass":
                            unconsumed = [
                                g["index"] for g in turn["state"]["glasses"] if not g["consumed"]
                            ]
                            # Prefer highest index (glass 2 = Demon Absinthe) to force bust quickly
                            res = _tool_result_json(
                                await goddess_sess.call_tool(
                                    "select_glass",
                                    {"glass_index": unconsumed[-1], "wait_next": False},
                                )
                            )
                            assert res["ok"] is True
                        elif dtype == "propose_rule":
                            saw_propose_rule = True
                            options = turn["state"]["goddess"]["rule_proposal_options"]
                            res = _tool_result_json(
                                await goddess_sess.call_tool(
                                    "propose_rule",
                                    {
                                        "rule_index_or_id": options[0]["id"],
                                        "dialogue": "Let's spice up the rules!",
                                        "wait_next": False,
                                    },
                                )
                            )
                            assert res["ok"] is True
                    else:
                        await asyncio.sleep(0.03)

                # Both seats observe match_ended on wait_for_turn
                p_end = _tool_result_json(
                    await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 2.0})
                )
                g_end = _tool_result_json(
                    await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 2.0})
                )
                assert p_end["status"] == "match_ended"
                assert g_end["status"] == "match_ended"
                assert p_end["winner"] in ("player", "goddess", "draw")
                assert saw_propose_rule is True
                assert saw_respond_rule is True
                assert saw_choose_skill is True
                assert any("Bottoms up on glass 0!" in d["text"] for d in mock.dialogue_log)
                assert any("Let's spice up the rules!" in d["text"] for d in mock.dialogue_log)
    finally:
        await mock.stop()


# ----------------------------------------------------------------------
# 4. Connect-to-Takeover, Disconnect-to-Restore, release_seat & Hotkey Pause
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seat_takeover_disconnect_release_and_hotkey_pause(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = _find_free_port()
    cfg = _make_config(ipc_dir, data_dir, port)

    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=1))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            # Initially neither seat is claimed
            await _wait_until(lambda: (ipc_dir / "control.json").is_file())
            ctrl0 = json.loads((ipc_dir / "control.json").read_text(encoding="utf-8"))
            assert ctrl0["seats"]["player"]["claimed"] is False
            assert ctrl0["seats"]["goddess"]["claimed"] is False

            # Connect to /mcp/player -> claims player seat in control.json & Lua bridge
            async with _connect_mcp_http(f"{base_url}/mcp/player") as player_sess:
                await _wait_until(lambda: mock.is_seat_actively_controlled_by_mcp("player"))
                ctrl1 = json.loads((ipc_dir / "control.json").read_text(encoding="utf-8"))
                assert ctrl1["seats"]["player"]["claimed"] is True
                assert ctrl1["seats"]["goddess"]["claimed"] is False

                # Hotkey F8 pause suspends takeover without disconnecting client
                mock.set_takeover_paused(True)
                await asyncio.sleep(0.08)
                st_paused = _tool_result_json(await player_sess.call_tool("get_state", {}))
                assert st_paused["state"]["takeover_paused"] is True
                act_paused = _tool_result_json(
                    await player_sess.call_tool("select_glass", {"glass_index": 0})
                )
                assert act_paused["ok"] is False
                assert act_paused["error_code"] == "TAKEOVER_PAUSED"

                # Unpause restores takeover
                mock.set_takeover_paused(False)
                await asyncio.sleep(0.08)
                st_resumed = _tool_result_json(await player_sess.call_tool("get_state", {}))
                assert st_resumed["state"]["takeover_paused"] is False

                # Explicit release_seat immediately releases player back to human
                rel = _tool_result_json(await player_sess.call_tool("release_seat", {}))
                assert rel["ok"] is True
                assert rel["claimed"] is False
                await _wait_until(lambda: not mock.is_seat_actively_controlled_by_mcp("player"))
                wt_rel = _tool_result_json(
                    await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 1.0})
                )
                assert wt_rel["status"] == "seat_released"

            # Connect to /mcp/goddess, then disconnect cleanly -> automatically releases!
            async with _connect_mcp_http(f"{base_url}/mcp/goddess") as _goddess_sess:
                await _wait_until(lambda: mock.is_seat_actively_controlled_by_mcp("goddess"))

            # Context exited (DELETE sent by streamable_http_client) -> immediately released!
            await _wait_until(lambda: not mock.is_seat_actively_controlled_by_mcp("goddess"))
            ctrl2 = json.loads((ipc_dir / "control.json").read_text(encoding="utf-8"))
            assert ctrl2["seats"]["goddess"]["claimed"] is False
    finally:
        await mock.stop()


# ----------------------------------------------------------------------
# 5. Turn Timeout Fallback (Zero Deadlock)
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_turn_timeout_sends_fallback_and_returns_clear_error(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = _find_free_port()
    # Very short turn timeout to test fallback rapidly
    cfg = _make_config(ipc_dir, data_dir, port, turn_timeout=0.35)

    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=2))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with _connect_mcp_http(f"{base_url}/mcp/player") as player_sess:
                turn = _tool_result_json(
                    await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 2.0})
                )
                assert turn["status"] == "your_turn"
                expired_decision_id = turn["decision_id"]

                # Agent stalls past turn_timeout -> MCP server automatically sends fallback_turn
                await _wait_until(lambda: len(mock.fallback_log) >= 1, timeout=2.5)
                assert mock.fallback_log[0]["seat"] == "player"
                assert mock.fallback_log[0]["decision_id"] == expired_decision_id
                assert mock.fallback_log[0]["reason"] == "turn_timeout"
                # Game did NOT deadlock: turn advanced to goddess!
                assert mock.active_seat == "goddess"

                # Wait briefly for state snapshot update, then late player call gets clear error
                await asyncio.sleep(0.08)
                late_res = _tool_result_json(
                    await player_sess.call_tool("select_glass", {"glass_index": 1})
                )
                assert late_res["ok"] is False
                assert late_res["error_code"] == "TURN_TIMEOUT_FALLBACK"
                assert expired_decision_id in late_res["message"]
    finally:
        await mock.stop()


# ----------------------------------------------------------------------
# 6. Stdio Transport Mode (--stdio --seat goddess)
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stdio_seat_mode_claims_and_releases(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc"
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=1))
    await mock.start()
    try:
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "mcp_server",
                "--stdio",
                "--seat",
                "goddess",
                "--ipc-dir",
                str(ipc_dir),
                "--data-dir",
                str(data_dir),
            ],
        )
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                await _wait_until(lambda: mock.is_seat_actively_controlled_by_mcp("goddess"))

                tools = {t.name for t in (await session.list_tools()).tools}
                assert "propose_rule" in tools
                assert "play_trick_card" not in tools

                st = _tool_result_json(await session.call_tool("get_state", {}))
                assert st["connected"] is True
                assert st["seat"] == "goddess"
                assert st["state"]["glasses"][0]["known"] is False
                assert st["state"]["glasses"][1]["known"] is True

        # Subprocess exited -> seat automatically released in control.json
        await _wait_until(lambda: not mock.is_seat_actively_controlled_by_mcp("goddess"))
    finally:
        await mock.stop()


# ----------------------------------------------------------------------
# 7. Config Loading, Game Restart Recovery & Unclaimed Native AI Handover
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_config_example_loads_and_bridge_handles_game_restart(tmp_path: Path) -> None:
    from mcp_server.config import load_config

    cfg_example = load_config(Path("config.example.toml"))
    assert cfg_example.debug.omniscient is False
    assert cfg_example.turn.timeout_seconds == 60.0
    assert cfg_example.server.port == 47651

    ipc_dir = tmp_path / "ipc_restart"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = _find_free_port()
    cfg = _make_config(ipc_dir, data_dir, port)

    # First game session with auto native AI for unclaimed goddess
    mock1 = MockLuaGameBridge(
        ipc_dir,
        options=MockGameOptions(
            max_candles=1,
            seed=11,
            auto_native_ai_goddess=True,
            native_ai_delay=0.05,
        ),
    )
    await mock1.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with _connect_mcp_http(f"{base_url}/mcp/player") as player_sess:
                st1 = _tool_result_json(await player_sess.call_tool("get_state", {}))
                assert st1["state"]["bridge_session_id"] == mock1.bridge_session_id

                # Player picks glass 0 -> unclaimed Goddess native AI automatically plays her turn!
                act = _tool_result_json(
                    await player_sess.call_tool(
                        "select_glass", {"glass_index": 0, "wait_next": False}
                    )
                )
                assert act["ok"] is True

                # Player waits for next turn (native AI goddess plays automatically)
                next_turn = _tool_result_json(
                    await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0})
                )
                assert next_turn["status"] in ("your_turn", "match_ended")

                # Simulate game restart: stop mock1, start mock2 with a brand new bridge_session_id
                await mock1.stop()
                await asyncio.sleep(0.05)
                mock2 = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=2, seed=99))
                await mock2.start()
                try:
                    await _wait_until(
                        lambda: _app.state.bridge.latest_snapshot is not None
                        and _app.state.bridge.latest_snapshot.bridge_session_id
                        == mock2.bridge_session_id
                    )
                    st2 = _tool_result_json(await player_sess.call_tool("get_state", {}))
                    assert st2["state"]["bridge_session_id"] == mock2.bridge_session_id
                    assert st2["state"]["game"]["round_number"] == 1

                    # Post-restart command succeeds cleanly (server rotated server_session_id & cmd_seq)
                    act2 = _tool_result_json(
                        await player_sess.call_tool(
                            "select_glass", {"glass_index": 0, "wait_next": False}
                        )
                    )
                    assert act2["ok"] is True

                    # Stale state files from mock1 were cleaned up
                    await _wait_until(
                        lambda: list(ipc_dir.glob(f"state_{mock1.bridge_session_id}_*.json")) == []
                    )
                finally:
                    await mock2.stop()
    finally:
        await mock1.stop()


@pytest.mark.asyncio
async def test_bridge_disconnect_liveness_and_release_seat_clears_sessions(
    tmp_path: Path,
) -> None:
    ipc_dir = tmp_path / "ipc_stale"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = _find_free_port()
    cfg = _make_config(ipc_dir, data_dir, port)
    cfg.ipc.bridge_stale_timeout_seconds = 0.6

    mock = MockLuaGameBridge(
        ipc_dir, options=MockGameOptions(max_candles=1, keepalive_interval=0.15)
    )
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, app):
            async with _connect_mcp_http(f"{base_url}/mcp/player") as player_sess:
                st_live = _tool_result_json(await player_sess.call_tool("get_state", {}))
                assert st_live["connected"] is True

                # Stop mock bridge -> liveness check marks disconnected after stale timeout
                await mock.stop()
                await _wait_until(lambda: not app.state.bridge.is_bridge_alive, timeout=2.0)
                st_dead = _tool_result_json(await player_sess.call_tool("get_state", {}))
                assert st_dead["connected"] is False

                # release_seat clears _seat_sessions so no stale session IDs linger
                assert len(app.state.bridge._seat_sessions["player"]) >= 1
                rel = _tool_result_json(await player_sess.call_tool("release_seat", {}))
                assert rel["ok"] is True
                assert app.state.bridge._seat_sessions["player"] == set()
    finally:
        await mock.stop()


# ----------------------------------------------------------------------
# 8. Phase 3: 1-Call-Per-Turn Act-and-Wait, Quick Rules, Pure Battle & Client CLI
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_act_and_wait_one_call_per_turn_and_pure_battle_mode(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc_act_wait"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = _find_free_port()
    cfg = _make_config(ipc_dir, data_dir, port, pure_battle_mode=True, turn_timeout=15.0)

    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=2, seed=42))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            # Verify pure_battle_mode propagated to /health, control.json, and Lua bridge,
            # while fast_forward strictly remains False by default!
            await _wait_until(lambda: mock._pure_battle_mode is True)
            async with httpx.AsyncClient() as http:
                h = (await http.get(f"{base_url}/health")).json()
                assert h["pure_battle_mode"] is True
                assert h["fast_forward"] is False
            ctrl = json.loads((ipc_dir / "control.json").read_text(encoding="utf-8"))
            assert ctrl["pure_battle_mode"] is True
            assert ctrl["fast_forward"] is False
            assert mock._fast_forward is False

            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
            ):
                async def play_darling_1call() -> dict[str, Any]:
                    turn = _tool_result_json(
                        await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 5.0})
                    )
                    # First turn includes quick_rules cheatsheet & compact brief
                    assert "quick_rules" in turn
                    assert "brief" in turn and "Glasses:" in turn["brief"]
                    assert "latency_ms" in turn and "wait_ms" in turn["latency_ms"]

                    for step in range(25):
                        if turn["status"] == "match_ended":
                            return turn
                        assert turn["status"] == "your_turn"
                        if step > 0:
                            # Subsequent turns omit quick_rules to save tokens
                            assert "quick_rules" not in turn

                        st = turn["state"]
                        dtype = turn["decision_type"]
                        if dtype in ("player_turn_action", "select_glass"):
                            unconsumed = [g["index"] for g in st["glasses"] if not g["consumed"]]
                            # Default wait_next=True => 1 MCP call executes AND returns next_turn!
                            res = _tool_result_json(
                                await player_sess.call_tool(
                                    "select_glass",
                                    {"glass_index": unconsumed[0], "dialogue": "一杯接一杯！"},
                                )
                            )
                        elif dtype == "respond_rule_proposal":
                            res = _tool_result_json(
                                await player_sess.call_tool(
                                    "respond_rule_proposal", {"decision": "accept"}
                                )
                            )
                        elif dtype == "choose_skill_item":
                            res = _tool_result_json(
                                await player_sess.call_tool(
                                    "choose_skill_item", {"item_index": 0}
                                )
                            )
                        else:
                            raise AssertionError(f"Unexpected player decision: {dtype}")

                        assert res["ok"] is True
                        assert "latency_ms" in res
                        assert res["latency_ms"]["ack_ms"] >= 0
                        assert "next_turn" in res
                        turn = res["next_turn"]
                    raise AssertionError("Player exceeded max turns")

                async def play_goddess_1call() -> dict[str, Any]:
                    turn = _tool_result_json(
                        await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 5.0})
                    )
                    assert "quick_rules" in turn
                    for step in range(25):
                        if turn["status"] == "match_ended":
                            return turn
                        assert turn["status"] == "your_turn"
                        if step > 0:
                            assert "quick_rules" not in turn

                        st = turn["state"]
                        dtype = turn["decision_type"]
                        if dtype == "select_glass":
                            unconsumed = [g["index"] for g in st["glasses"] if not g["consumed"]]
                            res = _tool_result_json(
                                await goddess_sess.call_tool(
                                    "select_glass",
                                    {"glass_index": unconsumed[-1], "dialogue": "干杯~♡"},
                                )
                            )
                        elif dtype == "propose_rule":
                            res = _tool_result_json(
                                await goddess_sess.call_tool(
                                    "propose_rule", {"rule_index_or_id": 0}
                                )
                            )
                        else:
                            raise AssertionError(f"Unexpected goddess decision: {dtype}")

                        assert res["ok"] is True
                        assert "next_turn" in res
                        turn = res["next_turn"]
                    raise AssertionError("Goddess exceeded max turns")

                p_end, g_end = await asyncio.wait_for(
                    asyncio.gather(play_darling_1call(), play_goddess_1call()),
                    timeout=15.0,
                )
                assert p_end["status"] == "match_ended"
                assert g_end["status"] == "match_ended"
                assert p_end["winner"] == g_end["winner"]
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_mcp_client_cli_daemon_and_oneshot(tmp_path: Path) -> None:
    import subprocess

    ipc_dir = tmp_path / "ipc_cli"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = _find_free_port()
    ctrl_port = _find_free_port()
    cfg = _make_config(ipc_dir, data_dir, port)

    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=1))
    await mock.start()
    daemon_proc: subprocess.Popen[bytes] | None = None
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            # 1. Start persistent daemon for /mcp/player
            daemon_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "mcp_server.mcp_client_cli",
                    "--url",
                    f"{base_url}/mcp/player",
                    "--daemon",
                    "--compact",
                    "--control-port",
                    str(ctrl_port),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            # Wait until daemon claims player seat
            await _wait_until(lambda: mock.is_seat_actively_controlled_by_mcp("player"))

            # 2. Invoke tool via --via-port (persistent session, zero disconnect)
            def _run_cli(extra_args: list[str], stdin: bytes | None = None) -> dict[str, Any]:
                out = subprocess.check_output(
                    [sys.executable, "-m", "mcp_server.mcp_client_cli", *extra_args],
                    input=stdin,
                    timeout=15.0,
                )
                return json.loads(out.decode("utf-8"))

            loop = asyncio.get_running_loop()
            res_wait = await loop.run_in_executor(
                None,
                _run_cli,
                ["--via-port", str(ctrl_port), "--tool", "wait_for_turn", "--args", '{"timeout_seconds":2}'],
            )
            assert res_wait["ok"] is True
            assert res_wait["result"]["status"] == "your_turn"
            assert res_wait["client_elapsed_ms"] >= 0
            assert res_wait["result"]["brief"]
            assert res_wait["result"]["legal_actions"]
            assert "quick_rules" not in res_wait["result"]
            assert "legal_actions" not in res_wait["result"]["state"]

            full = await asyncio.to_thread(
                _run_cli, ["--via-port", str(ctrl_port), "--tool", "get_state", "--no-compact"]
            )
            assert full["result"]["state"]["glasses"]
            assert full["result"]["state"]["legal_actions"] == res_wait["result"]["legal_actions"]

            say = ["--via-port", str(ctrl_port), "--tool", "say_dialogue", "--args"]
            args_file = tmp_path / "中文 参数.json"
            args_file.write_text('{"text":"文件里的干杯！"}', encoding="utf-8-sig")
            from_file = await asyncio.to_thread(_run_cli, [*say, f"@{args_file}"])
            assert from_file["result"]["ok"] is True
            from_pipe = await asyncio.to_thread(
                _run_cli, [*say, "-"], '{"text":"管道里的干杯！"}'.encode("utf-8")
            )
            assert from_pipe["result"]["ok"] is True
            assert [d["text"] for d in mock.dialogue_log] == ["文件里的干杯！", "管道里的干杯！"]

            # 3. Cleanly shut down daemon -> automatically releases seat
            res_down = await loop.run_in_executor(
                None, _run_cli, ["--via-port", str(ctrl_port), "--shutdown"]
            )
            assert res_down["ok"] is True
            await _wait_until(lambda: not mock.is_seat_actively_controlled_by_mcp("player"))
            daemon_proc.wait(timeout=5.0)
            daemon_proc = None

            # 4. One-shot --list-tools on /mcp/goddess
            res_one = await loop.run_in_executor(
                None, _run_cli, ["--url", f"{base_url}/mcp/goddess", "--list-tools"]
            )
            assert res_one["ok"] is True
            assert "propose_rule" in res_one["tools"]
            assert "femme_soule_persona" in res_one["prompts"]
    finally:
        if daemon_proc is not None and daemon_proc.poll() is None:
            daemon_proc.terminate()
            daemon_proc.wait(timeout=3.0)
        await mock.stop()


@pytest.mark.asyncio
async def test_catalog_effect_enrichment_and_souls_dedup(tmp_path: Path) -> None:
    """Verify Rank-0 stub descriptions are enriched from localization_catalog.json and
    unchanged passive souls are only sent on Turn 1 (or when changed), saving tokens."""
    from mcp_server.data_loader import DataLoader
    from mcp_server.fog_of_war import project_state_for_seat
    from mcp_server.protocol import (
        GameInfo,
        GoddessState,
        NamedItem,
        PlayerState,
        RawStateSnapshot,
        TrickCard,
    )

    loader = DataLoader(Path("data"))
    lookup = loader.get_effect_lookup()
    assert "DA_SkillItemV2_0001" in lookup
    assert "DA_FamSkillItem_0001" in lookup

    snap = RawStateSnapshot(
        bridge_session_id="test_sess",
        seq=1,
        sent_at=1000.0,
        game=GameInfo(in_match=True, phase="player_turn", active_seat="player", decision_id="d1"),
        player=PlayerState(
            souls=[NamedItem(id=f"DA_Soul_{i}", name=f"Soul {i}") for i in range(22)],
            hand=[
                TrickCard(
                    index=0,
                    id="DA_SkillItemV2_0001",
                    name="查验",
                    description="Rank 0",
                    playable=True,
                    requires_target_glass=True,
                    min_alcohol=1,
                )
            ],
        ),
        goddess=GoddessState(
            active_rules=[
                NamedItem(id="DA_FamSkillItem_0001", name="双倍", description="Rank 0")
            ]
        ),
    )

    # Turn 1 (include_souls=True): compact soul names + real catalog effects
    p1 = project_state_for_seat(snap, "player", include_souls=True, effect_lookup=lookup)
    assert p1["player"]["souls_count"] == 22
    assert p1["player"]["souls"] == [f"Soul {i}" for i in range(22)]
    assert "火焰" in p1["player"]["hand"][0]["description"]
    assert "Rank 0" not in p1["player"]["hand"][0]["description"]
    assert "2倍" in p1["goddess"]["active_rules"][0]["description"]

    # Turn 2+ (include_souls=False): souls omitted, souls_count kept
    p2 = project_state_for_seat(snap, "player", include_souls=False, effect_lookup=lookup)
    assert p2["player"]["souls_count"] == 22
    assert "souls" not in p2["player"]


@pytest.mark.asyncio
async def test_trick_probe_fault_wakes_pending_play_once(tmp_path: Path) -> None:
    """A failed movie probe must wake the pending MCP call without authorizing another play."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ipc_dir = tmp_path / "ipc_probe"
    cfg = _make_config(ipc_dir, data_dir, _find_free_port())
    settling = asyncio.Event()

    class StalledTrick(MockLuaGameBridge):
        def _advance_decision(self, phase: str, active_seat: str, decision_type: str) -> None:
            if self.phase == phase == "player_turn" and self.decision_id:
                self.phase = "round_settlement"
                self.active_seat = self.decision_id = self.decision_type = None
                self._dirty = True
                settling.set()
                return
            super()._advance_decision(phase, active_seat, decision_type)  # type: ignore[arg-type]

    mock = StalledTrick(ipc_dir, options=MockGameOptions(max_candles=1, seed=42))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with _connect_mcp_http(f"{base_url}/mcp/player") as player:
                turn = _tool_result_json(await player.call_tool("wait_for_turn", {"timeout_seconds": 3}))
                play = asyncio.create_task(player.call_tool("play_trick_card", {
                    "card_index": 0, "target_glass": 2, "wait_next": True, "wait_timeout_seconds": 8,
                }))
                await asyncio.wait_for(settling.wait(), timeout=2)
                mock._record_event(
                    event_type="trick_movie_probe_timeout", actor="player", visibility="player",
                    summary="Stale probe fault.",
                    data={"match_id": mock.match_id, "round_number": mock.round_number,
                          "turn_number": mock.turn_number - 1},
                )
                await asyncio.sleep(0.15)
                assert not play.done()
                mock._record_event(
                    event_type="trick_movie_probe_timeout", actor="player", visibility="player",
                    summary="Native movie completion unknown.",
                    data={"elapsed_seconds": 15, "match_id": mock.match_id,
                          "round_number": mock.round_number, "turn_number": mock.turn_number},
                )
                result = _tool_result_json(await asyncio.wait_for(play, timeout=3))
                assert result["ok"] is True
                fault = result["next_turn"]
                assert fault["status"] == "trick_movie_probe_timeout"
                assert not fault.get("decision_id") and not fault["legal_actions"]
                assert fault["recent_events"][-1]["data"]["elapsed_seconds"] == 15
                again = _tool_result_json(await player.call_tool("wait_for_turn", {"timeout_seconds": 0.2}))
                assert again["status"] == "timeout"
                mock._advance_decision("player_turn", "player", "player_turn_action")
                resumed = _tool_result_json(await player.call_tool("wait_for_turn", {"timeout_seconds": 2}))
                assert resumed["status"] == "your_turn" and resumed["decision_id"] != turn["decision_id"]
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_play_trick_card_wait_next_handles_unchanged_decision_id(tmp_path: Path) -> None:
    """Regression test for live UE5 #40: when playing a trick card keeps the exact same
    player_turn decision_id while mutating hand/glasses, wait_next=True must return
    promptly with the updated state instead of hanging until timeout."""
    ipc_dir = tmp_path / "ipc_same_did"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = _find_free_port()
    cfg = _make_config(ipc_dir, data_dir, port, turn_timeout=10.0)

    class SameDecisionIdTrickMock(MockLuaGameBridge):
        def _advance_decision(
            self, phase: str, active_seat: str, decision_type: str
        ) -> None:
            # Keep decision_id unchanged when staying in player_turn (mirrors real UE5)
            if self.phase == "player_turn" and phase == "player_turn" and self.decision_id:
                self._dirty = True
                return
            super()._advance_decision(phase, active_seat, decision_type)  # type: ignore[arg-type]

    mock = SameDecisionIdTrickMock(ipc_dir, options=MockGameOptions(max_candles=1, seed=42))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with _connect_mcp_http(f"{base_url}/mcp/player") as player_sess:
                t1 = _tool_result_json(
                    await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0})
                )
                orig_did = t1["decision_id"]
                assert t1["state"]["player"]["hand_count"] == 2

                # Play Sly Peek with default wait_next=True; must wait for card fallback (~2.5s)
                # rather than hanging for the full wait_timeout_seconds (8s)
                res = _tool_result_json(
                    await asyncio.wait_for(
                        player_sess.call_tool(
                            "play_trick_card",
                            {
                                "card_index": 0,
                                "target_glass": 2,
                                "wait_next": True,
                                "wait_timeout_seconds": 8.0,
                            },
                        ),
                        timeout=6.0,
                    )
                )
                assert res["ok"] is True
                assert res["next_turn"]["status"] == "your_turn"
                assert res["next_turn"]["decision_id"] == orig_did
                assert res["next_turn"]["state"]["player"]["hand_count"] == 1
                assert res["next_turn"]["state"]["glasses"][2]["known"] is True
                assert 2000 <= res["latency_ms"]["wait_ms"] < 4500
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_respond_rule_proposal_reject_handles_unchanged_decision_id(tmp_path: Path) -> None:
    """Regression test for live UE5 #51: when respond_rule_proposal(reject/reroll) mutates
    coins & pending_rule_proposal while staying on the same player_respond_rule decision_id,
    wait_next=True wakes promptly (~0.8s fallback) instead of hanging until timeout."""
    from mcp_server.protocol import NamedItem

    ipc_dir = tmp_path / "ipc_rule_same_did"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = _find_free_port()
    cfg = _make_config(ipc_dir, data_dir, port, turn_timeout=10.0)

    class SameDecisionRuleRerollMock(MockLuaGameBridge):
        def _start_new_match(self) -> None:
            super()._start_new_match()
            self.goddess.pending_rule_proposal = NamedItem(
                id="DA_FamSkillItem_0012", name="限制", description="Rule A"
            )
            self._advance_decision("player_respond_rule", "player", "respond_rule_proposal")

        def _handle_player_action(self, cmd: dict[str, Any], action: str, params: dict[str, Any]) -> None:
            if action == "respond_rule_proposal" and params.get("decision") in ("reject", "reroll"):
                # Keep same decision_id & phase, mutate coins + pending_rule_proposal (mirrors real UE5 Change)
                self.player.coins = max(0, self.player.coins - 1)
                self.goddess.pending_rule_proposal = NamedItem(
                    id="DA_FamSkillItem_0013", name="恶魔谕令", description="Rule B"
                )
                self._ack(cmd, "player", "ok", message="Rerolled in place")
                return
            super()._handle_player_action(cmd, action, params)

    mock = SameDecisionRuleRerollMock(ipc_dir, options=MockGameOptions(max_candles=1, seed=42))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with _connect_mcp_http(f"{base_url}/mcp/player") as player_sess:
                t1 = _tool_result_json(
                    await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0})
                )
                orig_did = t1["decision_id"]
                assert t1["state"]["goddess"]["pending_rule_proposal"]["id"] == "DA_FamSkillItem_0012"

                res = _tool_result_json(
                    await asyncio.wait_for(
                        player_sess.call_tool(
                            "respond_rule_proposal",
                            {"decision": "reject", "wait_next": True, "wait_timeout_seconds": 6.0},
                        ),
                        timeout=4.0,
                    )
                )
                assert res["ok"] is True
                assert res["next_turn"]["status"] == "your_turn"
                assert res["next_turn"]["decision_id"] == orig_did
                assert (
                    res["next_turn"]["state"]["goddess"]["pending_rule_proposal"]["id"]
                    == "DA_FamSkillItem_0013"
                )
                assert res["latency_ms"]["wait_ms"] < 2500
    finally:
        await mock.stop()


def test_legal_actions_propose_rule_param_and_target_glass_hints() -> None:
    """Phase 4 UX polish: legal_actions must advertise `param='rule_index_or_id'` on
    propose_rule and `cards_requiring_target_glass` on play_trick_card even when the
    raw Lua bridge snapshot does not include those helper keys."""
    from mcp_server.fog_of_war import project_state_for_seat
    from mcp_server.protocol import (
        GameInfo,
        GoddessState,
        LegalActionsBySeat,
        NamedItem,
        PlayerState,
        RawStateSnapshot,
        TrickCard,
    )

    # 1. Player turn with mix of targeted/untargeted/unplayable cards
    p_snap = RawStateSnapshot(
        bridge_session_id="sess_p4",
        seq=1,
        sent_at=1000.0,
        game=GameInfo(
            in_match=True,
            phase="player_turn",
            active_seat="player",
            decision_id="d1_p4",
            decision_type="player_turn_action",
        ),
        player=PlayerState(
            hand=[
                TrickCard(
                    index=0,
                    id="DA_SkillItemV2_0001",
                    name="查验",
                    playable=True,
                    requires_target_glass=True,
                    min_alcohol=1,
                ),
                TrickCard(
                    index=1,
                    id="DA_SkillItemV2_0005",
                    name="冷静",
                    playable=True,
                    requires_target_glass=False,
                    min_alcohol=0,
                ),
                TrickCard(
                    index=2,
                    id="DA_SkillItemV2_0006",
                    name="碎杯破局",
                    playable=False,
                    requires_target_glass=True,
                    min_alcohol=10,
                ),
            ]
        ),
        legal_actions=LegalActionsBySeat(
            player=[
                {
                    "tool": "play_trick_card",
                    "valid_card_indices": [0, 1],
                    "valid_target_glasses": [0, 1, 2],
                },
                {"tool": "select_glass", "valid_glass_indices": [0, 1, 2]},
            ]
        ),
    )
    p_proj = project_state_for_seat(p_snap, "player")
    trick_action = next(
        a for a in p_proj["legal_actions"] if a["tool"] == "play_trick_card"
    )
    assert trick_action["cards_requiring_target_glass"] == [0]
    # Must not mutate raw snapshot
    assert "cards_requiring_target_glass" not in p_snap.legal_actions.player[0]

    # 2. Goddess propose_rule turn
    g_snap = RawStateSnapshot(
        bridge_session_id="sess_p4",
        seq=2,
        sent_at=1001.0,
        game=GameInfo(
            in_match=True,
            phase="goddess_propose_rule",
            active_seat="goddess",
            decision_id="d2_p4",
            decision_type="propose_rule",
        ),
        goddess=GoddessState(
            rule_proposal_options=[
                NamedItem(index=0, id="DA_FamSkillItem_0001", name="双倍"),
                NamedItem(index=1, id="DA_FamSkillItem_0002", name="三倍"),
            ]
        ),
        legal_actions=LegalActionsBySeat(
            goddess=[
                {
                    "tool": "propose_rule",
                    "valid_rule_indices": [0, 1],
                    "valid_rule_ids": ["DA_FamSkillItem_0001", "DA_FamSkillItem_0002"],
                }
            ]
        ),
    )
    g_proj = project_state_for_seat(g_snap, "goddess")
    prop_action = next(
        a for a in g_proj["legal_actions"] if a["tool"] == "propose_rule"
    )
    assert prop_action["param"] == "rule_index_or_id"
    assert "param" not in g_snap.legal_actions.goddess[0]

    # 3. Defense-in-depth: trick_target_glass_selected is hidden from Goddess even if marked public
    from mcp_server.fog_of_war import filter_events_for_seat
    from mcp_server.protocol import GameEvent

    evs = [
        GameEvent(
            event_id=49,
            type="trick_target_glass_selected",
            actor="player",
            summary="Darling targeted glass #1 with trick effect (OnSelected).",
            data={"glass_index": 1},
            visibility="public",
        ),
        GameEvent(
            event_id=50,
            type="trick_card_played",
            actor="player",
            summary="Darling played 查验 on glass #1.",
            data={"card_id": "DA_SkillItemV2_0001", "card_name": "查验", "glass_index": 1},
            visibility="public",
        ),
    ]
    g_evs = filter_events_for_seat(evs, "goddess", omniscient=False)
    assert [e["type"] for e in g_evs] == ["trick_card_played"]
    assert "glass_index" not in g_evs[0]["data"]
    assert "target_glass" not in g_evs[0]["data"]
    p_evs = filter_events_for_seat(evs, "player", omniscient=False)
    assert len(p_evs) == 2
    omni_evs = filter_events_for_seat(evs, "goddess", omniscient=True)
    assert len(omni_evs) == 2


def test_match_logger_captures_lua_cheer_and_match_ended(tmp_path: Path) -> None:
    """Regression test for #147 BUG-03: MatchLogger must capture Lua's `cheer` /
    `glasses_selected` events as `cheer_reveal` and emit `match_ended` once per match."""
    from mcp_server.match_logger import MatchLogger
    from mcp_server.protocol import (
        GameEvent,
        GameInfo,
        GlassState,
        GoddessState,
        PlayerState,
        RawStateSnapshot,
        TableState,
    )

    log_dir = tmp_path / "mlogs"
    logger = MatchLogger(log_dir)

    snap_cheer = RawStateSnapshot(
        bridge_session_id="b1",
        seq=10,
        sent_at=1000.0,
        game=GameInfo(
            in_match=True,
            match_id="match_lua_001",
            round_number=1,
            turn_number=2,
            phase="round_settlement",
        ),
        table=TableState(
            glasses=[
                GlassState(
                    index=0,
                    position="left",
                    consumed=True,
                    drink_id="DA_Drink_0020",
                    drink_name="地狱龙舌兰",
                    abv_default=5,
                    effective_abv=5,
                )
            ]
        ),
        player=PlayerState(alcohol=12, max_alcohol=22, candles=2),
        goddess=GoddessState(alcohol=20, max_alcohol=42, candles=2),
    )
    ev_cheer = GameEvent(
        event_id=10,
        type="cheer",
        actor=None,
        summary="Cheers! Resolving drinks.",
        data={"phase": "round_settlement"},
        visibility="public",
    )
    logger.record_snapshot_events(snap_cheer, [ev_cheer])

    snap_end = snap_cheer.model_copy(
        update={
            "seq": 11,
            "game": GameInfo(
                in_match=True,
                match_id="match_lua_001",
                round_number=1,
                turn_number=2,
                phase="match_over",
                winner="goddess",
            ),
            "player": PlayerState(alcohol=25, max_alcohol=22, candles=1),
        }
    )
    ev_end = GameEvent(
        event_id=11,
        type="round_result",
        actor="goddess",
        summary="Darling busted!",
        data={"winner": "goddess", "reason": "player_busted"},
        visibility="public",
    )
    # Call twice to ensure deduplication per match_id
    logger.record_snapshot_events(snap_end, [ev_end])
    logger.record_snapshot_events(snap_end, [])

    lines = [
        json.loads(line)
        for line in (log_dir / "match_lua_001.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [r["kind"] for r in lines] == ["cheer_reveal", "match_ended"]
    assert lines[0]["event_type"] == "cheer"
    assert lines[0]["truth_check"]["actual_glasses"][0]["drink_id"] == "DA_Drink_0020"
    assert lines[1]["winner"] == "goddess"
    assert lines[1]["reason"] == "player_busted"
    assert lines[1]["player_alcohol"] == 25
    assert lines[1]["player_max_alcohol"] == 22
    assert lines[1]["goddess_alcohol"] == 20
    assert lines[1]["goddess_max_alcohol"] == 42


@pytest.mark.asyncio
async def test_cross_seat_dialogue_delivered_without_lua_echo(tmp_path: Path) -> None:
    """Regression test for #156 BUG-05: opponent spoken `dialogue`/`say_dialogue`
    must be delivered in `recent_events` & `brief` even when the Lua Bridge does NOT
    echo dialogue back into `state_*.json` `events[]`."""
    ipc_dir = tmp_path / "ipc_no_echo_dlg"
    port = _find_free_port()
    cfg = _make_config(ipc_dir, Path("data"), port, goddess_can_peek=True)

    class SilentDialogueLuaMock(MockLuaGameBridge):
        def _record_dialogue(
            self,
            seat: str,
            dialogue: dict[str, Any] | None,
            action: str,
            params: dict[str, Any] | None = None,
        ) -> None:
            # Mirror real UE5 Lua Bridge: display in UMG widget without pushing `dialogue` into events[]
            if dialogue and str(dialogue.get("text", "")).strip():
                self.dialogue_log.append({"seat": seat, "text": dialogue["text"], "action": action})

    mock = SilentDialogueLuaMock(ipc_dir, options=MockGameOptions(max_candles=1, seed=42))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            await _wait_until(lambda: mock._goddess_can_peek is True)
            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
            ):
                # Goddess speaks a shuffle-window bluff via say_dialogue
                say = _tool_result_json(
                    await goddess_sess.call_tool(
                        "say_dialogue", {"text": "左边这杯是清水哦，快喝吧~"}
                    )
                )
                assert say["ok"] is True

                # Player MUST receive Goddess's bluff in recent_events & brief!
                p_turn = _tool_result_json(
                    await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0})
                )
                p_dlgs = [e for e in p_turn["recent_events"] if e["type"] == "dialogue"]
                assert len(p_dlgs) == 1
                assert p_dlgs[0]["actor"] == "goddess"
                assert "左边这杯是清水哦" in p_dlgs[0]["data"]["text"]
                assert "左边这杯是清水哦" in p_turn["brief"]

                # Player replies with inline dialogue on select_glass -> Goddess hears it on goddess_turn!
                p_sel = _tool_result_json(
                    await player_sess.call_tool(
                        "select_glass",
                        {"glass_index": 0, "dialogue": "别骗我了，这回合别偷看！", "wait_next": False},
                    )
                )
                assert p_sel["ok"] is True

                g_turn = _tool_result_json(
                    await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0})
                )
                g_dlgs = [e for e in g_turn["recent_events"] if e["type"] == "dialogue"]
                assert any(
                    e["actor"] == "player" and "别骗我了" in e["data"]["text"]
                    for e in g_dlgs
                )
                assert "别骗我了" in g_turn["brief"]
    finally:
        await mock.stop()


# ----------------------------------------------------------------------
# 9. Phase 5: Hell Mode (A1-A4), Concurrent Shuffle Window, Split Effects & Voice
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hell_mode_concurrent_shuffle_window_peek_modifier_hiding_and_public_history(
    tmp_path: Path,
) -> None:
    ipc_dir = tmp_path / "ipc_hell"
    log_dir = tmp_path / "match_logs"
    port = _find_free_port()
    cfg = _make_config(
        ipc_dir,
        Path("data"),
        port,
        goddess_can_peek=True,
        public_history=True,
        voice_enabled=True,
        match_log_dir=log_dir,
        turn_timeout=15.0,
    )

    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=2, seed=42))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            await _wait_until(lambda: mock._goddess_can_peek is True)
            async with httpx.AsyncClient() as http:
                h = (await http.get(f"{base_url}/health")).json()
                assert h["goddess_can_peek"] is True
                assert h["public_history"] is True
                assert h["voice_enabled"] is True
                assert h["shuffle_window_hold_seconds"] == 0.0

            ctrl = json.loads((ipc_dir / "control.json").read_text(encoding="utf-8"))
            assert ctrl["protocol_version"] == "1.2"
            assert ctrl["goddess_can_peek"] is True
            assert ctrl["public_history"] is True
            assert ctrl["voice_enabled"] is True

            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
            ):
                # 1. Both Player and Goddess wake concurrently: Player gets player_turn (unblocked!),
                #    Goddess gets optional goddess_shuffle_window!
                p_turn, g_win = await asyncio.gather(
                    player_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0}),
                    goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0}),
                )
                p_turn_j = _tool_result_json(p_turn)
                g_win_j = _tool_result_json(g_win)

                assert p_turn_j["status"] == "your_turn"
                assert p_turn_j["decision_type"] == "player_turn_action"
                assert [g["position"] for g in p_turn_j["state"]["glasses"]] == [
                    "left",
                    "center",
                    "right",
                ]

                assert g_win_j["status"] == "your_turn"
                assert g_win_j["decision_type"] == "goddess_shuffle_window"
                assert g_win_j["optional"] is True
                assert g_win_j["turn_deadline_seconds"] is None
                # Voice options shortlist present in Goddess legal_actions
                assert any("voice_options" in la for la in g_win_j["legal_actions"])

                # 2. Goddess calls peek() during shuffle window (wait_next=False by default)
                peek1 = _tool_result_json(
                    await goddess_sess.call_tool(
                        "peek",
                        {"dialogue": "嘻嘻。这可是我的压箱宝哦〜"},
                    )
                )
                assert peek1["ok"] is True
                assert peek1["window"] == "shuffle"
                assert len(peek1["peeked_glasses"]) == 3
                assert [g["position"] for g in peek1["peeked_glasses"]] == [
                    "left",
                    "center",
                    "right",
                ]
                assert peek1["shuffle_peek_memory"]["peeked_at"] == "shuffle"
                assert peek1["voice"]["voice_asset_path"].startswith(
                    "/Game/Bacchus/Audio/Voice/"
                )

                # Player immediately observes goddess_peeked public event & table flag, with ZERO drink leak
                await asyncio.sleep(0.06)
                p_after_peek = _tool_result_json(await player_sess.call_tool("get_state", {}))
                assert p_after_peek["state"]["table"]["goddess_peeked_this_turn"]["shuffle"] is True
                assert "shuffle_peek_memory" not in p_after_peek["state"]["goddess"]
                peek_events = [
                    e for e in p_after_peek["recent_events"] if e["type"] == "goddess_peeked"
                ]
                assert len(peek_events) == 1
                assert peek_events[0]["data"] == {"window": "shuffle"}
                assert "Goddess Peeked This Turn: shuffle" in p_after_peek["brief"]

                # 3. Goddess speaks asynchronously in shuffle window & waits for goddess_turn (wait_next=True)
                g_say_task = asyncio.create_task(
                    goddess_sess.call_tool(
                        "say_dialogue",
                        {
                            "text": "左边这杯可是水哦~敬爱情与命运。",
                            "wait_next": True,
                            "wait_timeout_seconds": 5.0,
                        },
                    )
                )
                await _wait_until(
                    lambda: any("左边这杯可是水哦" in d["text"] for d in mock.dialogue_log)
                )

                # 4. Player plays Sly Peek on glass 2, applies 恶魔的祝福 modifier_x2 on glass 2,
                #    then selects glass 0 -> closes shuffle window & hands turn to Goddess!
                p_trick = _tool_result_json(
                    await player_sess.call_tool(
                        "play_trick_card",
                        {"card_index": 0, "target_glass": 2, "wait_next": False},
                    )
                )
                assert p_trick["ok"] is True
                mock.apply_glass_modifier(2, modifier="multiplier_x2", multiplier=2)

                p_sel = _tool_result_json(
                    await player_sess.call_tool(
                        "select_glass",
                        {"glass_index": 0, "dialogue": "我喝左边这杯！", "wait_next": False},
                    )
                )
                assert p_sel["ok"] is True

                # Goddess wakes on goddess_turn!
                g_say_res = _tool_result_json(await asyncio.wait_for(g_say_task, timeout=4.0))
                assert g_say_res["ok"] is True
                assert g_say_res["voice"]["source"] == "dialogue_match"
                g_turn = g_say_res["next_turn"]
                assert g_turn["status"] == "your_turn"
                assert g_turn["decision_type"] == "select_glass"

                # Verify trick_card_played stripped target_glass & drink details from Goddess,
                # while keeping card_id & card_name!
                g_trick_evs = [
                    e for e in g_turn["recent_events"] if e["type"] == "trick_card_played"
                ]
                assert len(g_trick_evs) >= 1
                assert g_trick_evs[0]["data"]["card_id"] == "DA_SkillItemV2_Peek"
                assert "target_glass" not in g_trick_evs[0]["data"]
                assert "abv" not in g_trick_evs[0]["data"]

                # Verify A4 public_history: player.tricks_used strips target_glass for Goddess,
                # player.drink_history has glass 0, table.reroll_cost present!
                assert len(g_turn["state"]["player"]["drink_history"]) == 1
                assert len(g_turn["state"]["player"]["tricks_used"]) == 1
                assert "target_glass" not in g_turn["state"]["player"]["tricks_used"][0]
                assert g_turn["state"]["table"]["reroll_cost"] == 100

                # 5. Balanced Single-Peek Rule: peek() is strictly forbidden during goddess_turn
                #    (only allowed ONCE right after shuffle before player plays any cards!),
                #    unconsumed glass #2 stays under fog of war (no live leak of post-shuffle mutations),
                #    and Goddess relies on her frozen shuffle_peek_memory!
                assert all(a.get("tool") != "peek" for a in g_turn["legal_actions"])
                g2_turn_state = next(g for g in g_turn["state"]["glasses"] if g["index"] == 2)
                assert g2_turn_state["known"] is False
                assert "modifiers" not in g2_turn_state
                assert "effective_abv" not in g2_turn_state
                assert g_turn["state"]["goddess"]["shuffle_peek_memory"] is not None

                peek2 = _tool_result_json(
                    await asyncio.wait_for(
                        goddess_sess.call_tool("peek", {"wait_next": True}),
                        timeout=3.0,
                    )
                )
                assert peek2["ok"] is False
                assert peek2["error_code"] == "PEEK_NOT_ALLOWED_IN_PHASE"

                # Player STILL sees multiplier_x2 and effective_abv=150 on glass #2!
                p_st2 = _tool_result_json(await player_sess.call_tool("get_state", {}))["state"]
                p_g2 = next(g for g in p_st2["glasses"] if g["index"] == 2)
                assert p_g2["modifiers"] == ["multiplier_x2"]
                assert p_g2["effective_abv"] == 150
                assert p_st2["player"]["tricks_used"][0]["target_glass"] == 2

                # 6. Verify A3 MatchLogger wrote dialogue, goddess_peeked & cheer_reveal truth_check
                log_files = list(log_dir.glob("*.jsonl"))
                assert len(log_files) == 1
                records = [
                    json.loads(line)
                    for line in log_files[0].read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                kinds = {r["kind"] for r in records}
                assert {"dialogue", "goddess_peeked", "cheer_reveal"}.issubset(kinds)
                cheer_rec = next(r for r in records if r["kind"] == "cheer_reveal")
                assert cheer_rec["truth_check"]["goddess_peeked_shuffle"] is True
                assert any(
                    "左边这杯可是水哦" in t
                    for t in cheer_rec["truth_check"]["goddess_shuffle_dialogues"]
                )
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_peek_disabled_and_window_closed_errors(tmp_path: Path) -> None:
    # Part A: PEEK_DISABLED when goddess.can_peek = False
    ipc_dir1 = tmp_path / "ipc_nopeek"
    port1 = _find_free_port()
    cfg1 = _make_config(ipc_dir1, Path("data"), port1, goddess_can_peek=False)
    mock1 = MockLuaGameBridge(ipc_dir1, options=MockGameOptions(max_candles=1, seed=42))
    await mock1.start()
    try:
        async with _running_http_server(cfg1) as (base_url, _app):
            async with _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess:
                res = _tool_result_json(await goddess_sess.call_tool("peek", {}))
                assert res["ok"] is False
                assert res["error_code"] == "PEEK_DISABLED"
                # Goddess wait_for_turn does NOT wake for shuffle window when can_peek=False
                wt = _tool_result_json(
                    await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 0.2})
                )
                assert wt["status"] == "timeout"
    finally:
        await mock1.stop()

    # Part B: WINDOW_CLOSED when player locks glass before Goddess calls peek()
    ipc_dir2 = tmp_path / "ipc_closed"
    port2 = _find_free_port()
    cfg2 = _make_config(ipc_dir2, Path("data"), port2, goddess_can_peek=True)
    mock2 = MockLuaGameBridge(ipc_dir2, options=MockGameOptions(max_candles=1, seed=42))
    await mock2.start()
    try:
        async with _running_http_server(cfg2) as (base_url, _app):
            await _wait_until(lambda: mock2._goddess_can_peek is True)
            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
            ):
                # Goddess sees shuffle window, passes it cleanly via pass_window(wait_next=False)
                g_win = _tool_result_json(
                    await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 2.0})
                )
                assert g_win["decision_type"] == "goddess_shuffle_window"

                # Close shuffle window explicitly on bridge while still player_turn
                mock2._close_shuffle_window()
                await asyncio.sleep(0.06)

                res_closed = _tool_result_json(await goddess_sess.call_tool("peek", {}))
                assert res_closed["ok"] is False
                assert res_closed["error_code"] == "WINDOW_CLOSED"
    finally:
        await mock2.stop()


def test_goddess_dialogue_does_not_trigger_native_kiss_scenes() -> None:
    from mcp_server.voice_catalog import VoiceCatalog

    catalog = VoiceCatalog(Path("data"), seed=42)
    for text in (
        "九十就九十，亲爱的♡",
        "亲爱的先请，我就挑这杯甜的♡",
        "……诶……？！等……你的眼神……好可怕……？！",
        "……诶……？！等……等一下……接吻……？！",
    ):
        voice = catalog.resolve_voice(enabled=True, dialogue=text, action="select_glass")
        assert voice is None or not voice["voice_id"].startswith("BATTLE_TRICK_PUKEYKISS_")


def test_voice_catalog_4_tier_priority_resolution() -> None:
    from mcp_server.voice_catalog import VoiceCatalog

    vc = VoiceCatalog(Path("data"), seed=1)

    # Tier 1: Explicit voice_id
    r1 = vc.resolve_voice(
        enabled=True,
        voice_id="BATTLE_TOAST_PHASE000_000",
        dialogue="随便说点什么",
        stage="A",
        action="select_glass",
    )
    assert r1 is not None
    assert r1["source"] == "explicit"
    assert r1["voice_asset_path"] == "/Game/Bacchus/Audio/Voice/BATTLE_TOAST_PHASE000_000"

    # Tier 2: Exact official line substring match in dialogue
    r2 = vc.resolve_voice(
        enabled=True,
        dialogue="干杯吧！敬爱情与命运！",
        stage="A",
        action="select_glass",
    )
    assert r2 is not None
    assert r2["source"] == "dialogue_match"
    assert r2["voice_asset_path"].startswith("/Game/Bacchus/Audio/Voice/BATTLE_")

    # Tier 3: Event-specific (propose_rule -> rule_announce trigger; peek -> deal_present)
    r3_rule = vc.resolve_voice(
        enabled=True,
        dialogue="本女神定下新规矩！",
        stage="B",
        action="propose_rule",
        rule_id="DA_FamSkillItem_0002",
    )
    assert r3_rule is not None
    assert r3_rule["source"] == "event"
    assert "TRIPLE" in r3_rule["voice_id"]

    r3_peek = vc.resolve_voice(
        enabled=True,
        dialogue=None,
        stage="B",
        action="peek",
    )
    assert r3_peek is not None
    assert r3_peek["source"] == "event"
    assert r3_peek["voice_id"].startswith("BATTLE_BOTTLE_")

    # Tier 4: Stage-matched nonverbal fallback
    r4 = vc.resolve_voice(
        enabled=True,
        dialogue="今天天气不错呢测试句子",
        stage="A",
        action="say_dialogue",
    )
    assert r4 is not None
    assert r4["source"] == "nonverbal_fallback"

    # Disabled returns None
    assert vc.resolve_voice(enabled=False, voice_id="BATTLE_TOAST_PHASE000_000") is None

    # Shortlist returns compact stage/context options
    opts = vc.list_voice_options(stage="B", context="shuffle", limit=6)
    assert 1 <= len(opts) <= 6
    assert all("id" in o and "text" in o for o in opts)


# ----------------------------------------------------------------------
# 10. Phase 6: Bidirectional ui_settings_seq, /shutdown, PID Lock & Auto-Exit
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ui_settings_seq_bidirectional_sync_no_bounce_back(tmp_path: Path) -> None:
    """Clicking in-game UMG toggles (原生、混沌、地狱、纯对战) updates MCP server
    runtime config, control.json, and /health immediately with zero bounce-back."""
    ipc_dir = tmp_path / "ipc_uisync"
    port = _find_free_port()
    cfg = _make_config(
        ipc_dir,
        Path("data"),
        port,
        goddess_can_peek=False,
        pure_battle_mode=False,
    )
    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=1, seed=42))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess:
                async with httpx.AsyncClient() as http:
                    # Initial state: Chaos mode, pure_battle_mode=False, fast_forward=False
                    h0 = (await http.get(f"{base_url}/health")).json()
                    assert h0["goddess_can_peek"] is False
                    assert h0["pure_battle_mode"] is False
                    assert h0["fast_forward"] is False
                    assert h0["ui_settings_ack_seq"] == 0

                    # 1. Native mode pauses only the Goddess before switching to Hell.
                    seq1 = mock.click_ui_settings(goddess_disabled=True, goddess_can_peek=False)
                    await _wait_until(
                        lambda: _app.state.bridge.ui_settings_ack_seq == seq1
                    )
                    assert mock._goddess_can_peek is False
                    native = _tool_result_json(await goddess_sess.call_tool("get_state", {}))["state"]
                    assert native["directives"]["mode"] == "native"
                    assert native["legal_actions"] == []
                    speech = _tool_result_json(await goddess_sess.call_tool("say_dialogue", {"text": "Hello"}))
                    assert speech["error_code"] == "TAKEOVER_PAUSED"

                    # Rapid click to 地狱 + 纯对战 ON (fast_forward MUST remain False!) — zero bounce-back!
                    seq2 = mock.click_ui_settings(goddess_disabled=False, goddess_can_peek=True)
                    seq3 = mock.click_ui_settings(pure_battle_mode=True)
                    assert seq3 == 3

                    await _wait_until(
                        lambda: _app.state.bridge.ui_settings_ack_seq == seq3
                    )
                    await asyncio.sleep(0.08)

                    # Verify zero bounce-back in mock, control.json, and /health
                    assert mock._goddess_can_peek is True
                    assert mock._pure_battle_mode is True
                    assert mock._fast_forward is False
                    h1 = (await http.get(f"{base_url}/health")).json()
                    assert h1["goddess_can_peek"] is True
                    assert h1["pure_battle_mode"] is True
                    assert h1["fast_forward"] is False
                    assert h1["ui_settings_ack_seq"] == 3

                    ctrl = json.loads((ipc_dir / "control.json").read_text(encoding="utf-8"))
                    assert ctrl["goddess_can_peek"] is True
                    assert ctrl["pure_battle_mode"] is True
                    assert ctrl["fast_forward"] is False
                    assert ctrl["ui_settings_ack_seq"] == 3
                    assert ctrl["ui_settings_bridge_id"] == mock.bridge_session_id

                    # Live peek() is now unlocked without restarting the server!
                    peek_ok = _tool_result_json(await goddess_sess.call_tool("peek", {}))
                    assert peek_ok["ok"] is True
                    assert peek_ok["window"] == "shuffle"

                    # 2. Explicitly opt in to fast_forward via in-game UI toggle -> synced cleanly
                    seq4 = mock.click_ui_settings(fast_forward=True)
                    await _wait_until(
                        lambda: _app.state.bridge.ui_settings_ack_seq == seq4
                    )
                    assert mock._fast_forward is True
                    assert (await http.get(f"{base_url}/health")).json()["fast_forward"] is True
                    assert json.loads((ipc_dir / "control.json").read_text(encoding="utf-8"))["fast_forward"] is True

                    # 3. Toggle back to Chaos (can_peek=False) + 纯对战 OFF + fast_forward OFF
                    seq5 = mock.click_ui_settings(
                        goddess_can_peek=False,
                        pure_battle_mode=False,
                        fast_forward=False,
                    )
                    await _wait_until(
                        lambda: _app.state.bridge.ui_settings_ack_seq == seq5
                    )
                    h2 = (await http.get(f"{base_url}/health")).json()
                    assert h2["goddess_can_peek"] is False
                    assert h2["pure_battle_mode"] is False
                    assert h2["fast_forward"] is False
                    peek_off = _tool_result_json(await goddess_sess.call_tool("peek", {}))
                    assert peek_off["ok"] is False
                    assert peek_off["error_code"] == "PEEK_DISABLED"
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_shutdown_endpoint_single_instance_pid_and_auto_exit_watcher(
    tmp_path: Path,
) -> None:
    import subprocess

    from mcp_server.launcher import AutoExitWatcher, SingleInstanceLock

    # 1. AutoExitWatcher triggers cleanly after game process disappears
    game_alive = [True]
    exited = [False]
    watcher = AutoExitWatcher(
        on_exit=lambda: exited.__setitem__(0, True),
        process_name="FAKE_GAME.exe",
        grace_seconds=5.0,
        exit_delay_seconds=0.12,
        poll_interval_seconds=0.03,
        probe=lambda: game_alive[0],
    )
    watcher.start()
    try:
        await asyncio.sleep(0.15)
        assert exited[0] is False
        game_alive[0] = False
        await _wait_until(lambda: exited[0] is True, timeout=2.0)
        assert watcher.triggered is True
    finally:
        await watcher.stop()

    # 2. SingleInstanceLock prevents duplicate acquisition and cleans stale PID
    pid_file = tmp_path / "lock_test" / "server.pid"
    lock1 = SingleInstanceLock(pid_file, host="127.0.0.1", port=_find_free_port())
    ok1, _ = lock1.acquire()
    assert ok1 is True
    assert pid_file.is_file()
    # Simulate another process holding lock by writing a fake-different alive PID check
    pid_file.write_text("99999999\n", encoding="utf-8")
    lock_stale = SingleInstanceLock(pid_file, host="127.0.0.1", port=_find_free_port())
    ok_stale, _ = lock_stale.acquire()
    assert ok_stale is True
    lock_stale.release()
    assert not pid_file.exists()

    # 3. Real CLI server: PID lock prevents duplicate start, POST /shutdown stops cleanly
    ipc_dir = tmp_path / "ipc_shut"
    srv_pid_file = tmp_path / "server.pid"
    port = _find_free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "mcp_server",
            "--ipc-dir",
            str(ipc_dir),
            "--data-dir",
            str(Path("data").resolve()),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--pid-file",
            str(srv_pid_file),
            "--log-level",
            "WARNING",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient() as http:
            for _ in range(100):
                try:
                    r = await http.get(f"{base_url}/health", timeout=0.4)
                    if r.status_code == 200:
                        break
                except Exception:
                    await asyncio.sleep(0.05)
            else:
                pytest.fail("CLI MCP server failed to start")

            health = (await http.get(f"{base_url}/health")).json()
            assert isinstance(health["pid"], int) and health["pid"] > 0
            assert int(srv_pid_file.read_text(encoding="utf-8").strip()) == health["pid"]

            # Second launch against same PID file exits immediately with rc=0 (single-instance)
            dup = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mcp_server",
                    "--ipc-dir",
                    str(ipc_dir),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--pid-file",
                    str(srv_pid_file),
                    "--log-level",
                    "WARNING",
                ],
                timeout=8.0,
                check=False,
            )
            assert dup.returncode == 0
            assert proc.poll() is None

            # POST /shutdown cleanly stops server and removes server.pid
            shut = await http.post(f"{base_url}/shutdown", timeout=2.0)
            assert shut.status_code == 200
            assert shut.json()["ok"] is True
            assert shut.json()["shutting_down"] is True

        rc = proc.wait(timeout=5.0)
        assert rc == 0
        assert not srv_pid_file.exists()
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=3.0)


@pytest.mark.asyncio
async def test_respond_drink_deal_reroll_confirm_and_cost_transparency(tmp_path: Path) -> None:
    """Verify player_choose_drinks phase, respond_drink_deal(reroll/confirm), INSUFFICIENT_COINS,
    and transparent table economy cost schedules."""
    ipc_dir = tmp_path / "ipc_drink_deal"
    port = _find_free_port()

    class DrinkDealMock(MockLuaGameBridge):
        def __init__(self, ipc: Path) -> None:
            self._deal_reroll_count = 0
            self._deal_schedule = [0, 30, 60, 90, 120]
            self._dealt_sets = [
                [
                    {"drink_id": "DA_Drink_0020", "drink_name": "地狱龙舌兰", "abv": 5, "tp": 1},
                    {"drink_id": "DA_Drink_0020", "drink_name": "地狱龙舌兰", "abv": 5, "tp": 1},
                    {"drink_id": "DA_Drink_0010", "drink_name": "地狱味美思", "abv": 1, "tp": 1},
                ],
                [
                    {"drink_id": "DA_Drink_0030", "drink_name": "水", "abv": -3, "tp": 1},
                    {"drink_id": "DA_Drink_0030", "drink_name": "水", "abv": -3, "tp": 1},
                    {"drink_id": "DA_Drink_0040", "drink_name": "地狱生命之水", "abv": 9, "tp": 2},
                ],
                [
                    {"drink_id": "DA_Drink_0010", "drink_name": "地狱味美思", "abv": 1, "tp": 1},
                    {"drink_id": "DA_Drink_0010", "drink_name": "地狱味美思", "abv": 1, "tp": 1},
                    {"drink_id": "DA_Drink_0010", "drink_name": "地狱味美思", "abv": 1, "tp": 1},
                ],
            ]
            super().__init__(ipc)
            self.player.coins = 50
            self.free_rerolls_per_turn = 1
            self.reroll_cost_schedule = list(self._deal_schedule)
            self.rule_change_cost = 60
            self.rule_change_cost_schedule = [60, 120, 180, 240]
            self.trick_tax_cost = 50
            self._sync_deal_state()
            self._advance_decision("player_choose_drinks", "player", "respond_drink_deal")

        def _sync_deal_state(self) -> None:
            self.reroll_count = self._deal_reroll_count
            self.reroll_cost = self._deal_schedule[
                min(self._deal_reroll_count, len(self._deal_schedule) - 1)
            ]
            self.dealt_drinks = list(
                self._dealt_sets[min(self._deal_reroll_count, len(self._dealt_sets) - 1)]
            )

        def _compute_legal_actions(self):
            legal = super()._compute_legal_actions()
            if self.phase == "player_choose_drinks":
                can_rr = self.player.coins >= self.reroll_cost
                decisions = ["confirm", "reroll"] if can_rr else ["confirm"]
                legal.player = [
                    {
                        "tool": "respond_drink_deal",
                        "valid_decisions": decisions,
                        "reroll_cost": self.reroll_cost,
                        "reroll_count": self._deal_reroll_count,
                        "can_reroll": can_rr,
                    }
                ]
            return legal

        def _handle_player_action(self, cmd: dict[str, Any], action: str, params: dict[str, Any]) -> None:
            if action == "respond_drink_deal" and self.phase == "player_choose_drinks":
                dec = str(params.get("decision", "")).lower()
                if dec == "reroll":
                    cost = self.reroll_cost
                    if self.player.coins < cost:
                        self._ack(cmd, "player", "error", error_code="INSUFFICIENT_COINS", message="Not enough coins")
                        return
                    self.player.coins -= cost
                    self._deal_reroll_count += 1
                    self._sync_deal_state()
                    self._advance_decision("player_choose_drinks", "player", "respond_drink_deal")
                    self._ack(cmd, "player", "ok", message=f"Rerolled (cost={cost})")
                    return
                if dec == "confirm":
                    self._advance_decision("player_turn", "player", "player_turn_action")
                    self._ack(cmd, "player", "ok", message="Confirmed drink deal")
                    return
            super()._handle_player_action(cmd, action, params)

    mock = DrinkDealMock(ipc_dir)
    await mock.start()
    try:
        cfg = _make_config(ipc_dir, Path("data").resolve(), port, turn_timeout=10.0)
        async with _running_http_server(cfg) as (base_url, _):
            async with _connect_mcp_http(f"{base_url}/mcp/player") as player_sess:
                # 1. Initial player_choose_drinks: free reroll (cost=0), transparent schedules exposed
                t0 = _tool_result_json(await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 5.0}))
                assert t0["status"] == "your_turn"
                assert t0["decision_type"] == "respond_drink_deal"
                assert t0["state"]["table"]["reroll_cost"] == 0
                assert t0["state"]["table"]["free_rerolls_per_turn"] == 1
                assert t0["state"]["table"]["reroll_cost_schedule"] == [0, 30, 60, 90, 120]
                assert t0["state"]["table"]["rule_change_cost_schedule"] == [60, 120, 180, 240]
                assert t0["state"]["table"]["trick_tax_cost"] == 50
                assert len(t0["state"]["table"]["dealt_drinks"]) == 3
                assert "Dealt Drinks:" in t0["brief"]

                # 2. First reroll (free = 0 coins) -> deals Water/Water/Hellspirytus, next reroll costs 30
                r1 = _tool_result_json(
                    await player_sess.call_tool("respond_drink_deal", {"decision": "reroll", "wait_next": True})
                )
                assert r1["ok"] is True
                nt1 = r1["next_turn"]
                assert nt1["decision_type"] == "respond_drink_deal"
                assert nt1["state"]["player"]["coins"] == 50
                assert nt1["state"]["table"]["reroll_count"] == 1
                assert nt1["state"]["table"]["reroll_cost"] == 30
                assert nt1["state"]["table"]["dealt_drinks"][0]["abv"] == -3

                # 3. Second reroll (30 coins -> 20 left) -> next reroll costs 60 (cannot afford!)
                r2 = _tool_result_json(
                    await player_sess.call_tool("respond_drink_deal", {"decision": "reroll", "wait_next": True})
                )
                assert r2["ok"] is True
                nt2 = r2["next_turn"]
                assert nt2["state"]["player"]["coins"] == 20
                assert nt2["state"]["table"]["reroll_cost"] == 60
                assert nt2["legal_actions"][0]["can_reroll"] is False
                assert nt2["legal_actions"][0]["valid_decisions"] == ["confirm"]

                # 4. Third reroll fails cleanly with INSUFFICIENT_COINS
                r3 = _tool_result_json(
                    await player_sess.call_tool("respond_drink_deal", {"decision": "reroll", "wait_next": False})
                )
                assert r3["ok"] is False
                assert r3["error_code"] == "INSUFFICIENT_COINS"

                # 5. Confirm locks in the board and advances to player_turn with Dealt Pool preserved
                rc = _tool_result_json(
                    await player_sess.call_tool("respond_drink_deal", {"decision": "confirm", "wait_next": True})
                )
                assert rc["ok"] is True
                assert rc["next_turn"]["decision_type"] == "player_turn_action"
                assert "Dealt Pool (pre-shuffle):" in rc["next_turn"]["brief"]
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_passive_connect_does_not_arm_watchdog_until_engaged(tmp_path: Path) -> None:
    """Connecting and calling initialize/list_tools/get_state must NOT arm turn timeout
    or mark the seat as engaged until the agent calls wait_for_turn / an action tool."""
    ipc_dir = tmp_path / "ipc_engaged"
    port = _find_free_port()
    cfg = _make_config(ipc_dir, Path("data").resolve(), port, turn_timeout=0.35)
    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=2, seed=42))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with _connect_mcp_http(f"{base_url}/mcp/player") as player_sess:
                # Passive discovery calls only (initialize + list_tools + get_state)
                tools = await player_sess.list_tools()
                assert len(tools.tools) > 0
                st = _tool_result_json(await player_sess.call_tool("get_state", {}))
                assert st["connected"] is True
                assert st["turn_deadline_seconds"] is None

                async with httpx.AsyncClient() as http:
                    h_passive = (await http.get(f"{base_url}/health")).json()
                assert h_passive["seats"]["player"]["claimed"] is True
                assert h_passive["seats"]["player"]["engaged"] is False

                # Wait well past turn_timeout=0.35s: fallback_turn must NEVER fire!
                await asyncio.sleep(0.6)
                assert mock.fallback_log == []

                # Now engage by calling wait_for_turn -> engaged flips True and watchdog arms!
                turn = _tool_result_json(
                    await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 2.0})
                )
                assert turn["status"] == "your_turn"
                assert turn["turn_deadline_seconds"] is not None

                async with httpx.AsyncClient() as http:
                    h_engaged = (await http.get(f"{base_url}/health")).json()
                assert h_engaged["seats"]["player"]["claimed"] is True
                assert h_engaged["seats"]["player"]["engaged"] is True

                # Watchdog now fires fallback_turn normally when engaged agent stalls
                await _wait_until(lambda: len(mock.fallback_log) == 1, timeout=2.0)
                assert mock.fallback_log[0]["seat"] == "player"

                # Releasing seat resets both claimed and engaged
                rel = _tool_result_json(await player_sess.call_tool("release_seat", {}))
                assert rel["ok"] is True
                async with httpx.AsyncClient() as http:
                    h_rel = (await http.get(f"{base_url}/health")).json()
                assert h_rel["seats"]["player"]["claimed"] is False
                assert h_rel["seats"]["player"]["engaged"] is False
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_goddess_peek_disabled_on_rule_selection_and_rule_active_turns(
    tmp_path: Path,
) -> None:
    """When rule_selection_turn is active OR active_rules is non-empty, Goddess peek is
    strictly disabled (PEEK_DISABLED_ON_RULE_TURN), shuffle window stays closed, and both
    seats see table.goddess_peek_blocked_reason + brief annotation transparently."""
    import time
    from mcp_server.protocol import NamedItem, OptionalDecisionWindow

    ipc_dir = tmp_path / "ipc_peek_rule_nerf"
    port = _find_free_port()
    cfg = _make_config(
        ipc_dir,
        Path("data").resolve(),
        port,
        goddess_can_peek=True,
        turn_timeout=10.0,
    )
    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=2, seed=42))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            await _wait_until(lambda: mock._goddess_can_peek is True)
            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
            ):
                # Part A: rule_selection_turn (active_rules is still empty)
                mock.set_rule_selection_turn(True)
                await _wait_until(
                    lambda: _app.state.bridge.latest_snapshot is not None
                    and _app.state.bridge.latest_snapshot.table.goddess_peek_blocked_reason
                    == "rule_selection_turn"
                )

                p_st_a = _tool_result_json(await player_sess.call_tool("get_state", {}))
                g_st_a = _tool_result_json(await goddess_sess.call_tool("get_state", {}))
                assert p_st_a["state"]["table"]["goddess_peek_blocked_reason"] == "rule_selection_turn"
                assert g_st_a["state"]["table"]["goddess_peek_blocked_reason"] == "rule_selection_turn"
                assert "Goddess Peek Disabled: rule_selection_turn" in p_st_a["brief"]
                assert "Goddess Peek Disabled: rule_selection_turn" in g_st_a["brief"]

                # Goddess does NOT wake for goddess_shuffle_window
                g_wait_a = _tool_result_json(
                    await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 0.2})
                )
                assert g_wait_a["status"] == "timeout"

                # Calling peek returns PEEK_DISABLED_ON_RULE_TURN
                peek_a = _tool_result_json(await goddess_sess.call_tool("peek", {}))
                assert peek_a["ok"] is False
                assert peek_a["error_code"] == "PEEK_DISABLED_ON_RULE_TURN"
                assert peek_a["reason"] == "rule_selection_turn"

                # Part B: rule_active_turn (active_rules non-empty, rule_selection_turn False)
                mock.set_rule_selection_turn(False)
                mock.goddess.active_rules.append(
                    NamedItem(
                        id="DA_FamSkillItem_DoubleShot",
                        name="Double Shot",
                        description="Next high-proof glass adds +15 bonus ABV.",
                    )
                )
                mock._open_shuffle_window()
                assert mock.goddess_optional_window is None
                mock._dirty = True
                await _wait_until(
                    lambda: _app.state.bridge.latest_snapshot is not None
                    and _app.state.bridge.latest_snapshot.table.goddess_peek_blocked_reason
                    == "rule_active_turn"
                )

                p_st_b = _tool_result_json(await player_sess.call_tool("get_state", {}))
                g_st_b = _tool_result_json(await goddess_sess.call_tool("get_state", {}))
                assert p_st_b["state"]["table"]["goddess_peek_blocked_reason"] == "rule_active_turn"
                assert g_st_b["state"]["table"]["goddess_peek_blocked_reason"] == "rule_active_turn"
                assert "Goddess Peek Disabled: rule_active_turn" in p_st_b["brief"]
                assert "Goddess Peek Disabled: rule_active_turn" in g_st_b["brief"]

                # Defense-in-depth: even if Lua emitted an open shuffle window while active_rules > 0,
                # IPCBridge still refuses to wake Goddess for shuffle window and blocks peek()!
                mock.goddess_optional_window = OptionalDecisionWindow(
                    window="shuffle",
                    window_id="forced_rule_active_win",
                    open=True,
                    opened_at=time.time(),
                    can_peek=True,
                )
                mock._dirty = True
                await _wait_until(
                    lambda: _app.state.bridge.latest_snapshot is not None
                    and _app.state.bridge.latest_snapshot.goddess_optional_window is not None
                    and _app.state.bridge.latest_snapshot.goddess_optional_window.window_id
                    == "forced_rule_active_win"
                )

                g_wait_b = _tool_result_json(
                    await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 0.2})
                )
                assert g_wait_b["status"] == "timeout"

                peek_b = _tool_result_json(await goddess_sess.call_tool("peek", {}))
                assert peek_b["ok"] is False
                assert peek_b["error_code"] == "PEEK_DISABLED_ON_RULE_TURN"
                assert peek_b["reason"] == "rule_active_turn"
    finally:
        await mock.stop()





# ----------------------------------------------------------------------
# Hand-Overflow Discard (player_discard phase / discard_cards tool)
# ----------------------------------------------------------------------

# Hand used by the overflow tests: limit 4 -> 6 cards -> must discard 2.
_OVERFLOW_HAND: list[tuple[str, str]] = [
    ("DA_SkillItemV2_0009", "呕吐之吻"),  # 0 - Pukey Kiss (keep!)
    ("DA_SkillItemV2_0001", "查验"),  # 1 - Check (first copy)
    ("DA_SkillItemV2_0006", "碎杯破局"),  # 2 - Breakthrough
    ("DA_SkillItemV2_0001", "查验"),  # 3 - Check (duplicate)
    ("DA_SkillItemV2_0201", "烂醉"),  # 4 - Bad Buzz (passive, not discardable in mock)
    ("DA_SkillItemV2_0003", "冷静"),  # 5 - Cool Off
]


def test_fallback_discard_priority_prefers_low_value_cards() -> None:
    from mcp_server.mock_game import pick_fallback_discards
    from mcp_server.protocol import TrickCard

    hand = [
        TrickCard(index=i, id=cid, name=name) for i, (cid, name) in enumerate(_OVERFLOW_HAND)
    ]
    # Passive Bad Buzz (4) not offered -> spare 查验 (3) then 冷静 (5); 呕吐之吻 (0) is kept.
    assert pick_fallback_discards(hand, 2, [0, 1, 2, 3, 5]) == [3, 5]
    # When the widget lets Bad Buzz be discarded, it goes first.
    assert pick_fallback_discards(hand, 2, [0, 1, 2, 3, 4, 5]) == [4, 3]
    # Never the leftmost by default: one card -> the duplicate 查验.
    assert pick_fallback_discards(hand, 1, [0, 1, 2, 3, 5]) == [3]
    # Big swings are discarded last.
    big = [hand[0], hand[2]]
    big = [TrickCard(index=i, id=c.id, name=c.name) for i, c in enumerate(big)]
    assert pick_fallback_discards(big, 1, [0, 1]) == [1]  # 碎杯破局 (85) before 呕吐之吻 (90)


def test_native_player_hand_overflow_auto_discards_by_priority(tmp_path: Path) -> None:
    mock = MockLuaGameBridge(tmp_path / "ipc_native_discard", options=MockGameOptions(max_candles=2))
    coins_before = mock.player.coins
    mock.enter_hand_overflow(_OVERFLOW_HAND, hand_limit=4)
    # No MCP player -> no player_discard decision; priority auto-discard and the game moves on.
    assert mock.phase == "player_turn"
    assert mock.discard_log[-1]["indices"] == [3, 5]
    assert mock.discard_log[-1]["source"] == "native_ai"
    assert [c.name for c in mock.player.hand] == ["呕吐之吻", "查验", "碎杯破局", "烂醉"]
    assert [c.index for c in mock.player.hand] == [0, 1, 2, 3]
    assert mock.player.coins == coins_before + 2 * mock.options.discard_coin_per_card
    assert mock.player.discard_required == 0


@pytest.mark.asyncio
async def test_player_discard_phase_validation_and_valid_discard(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc_discard"
    port = _find_free_port()
    cfg = _make_config(ipc_dir, Path("data").resolve(), port, turn_timeout=10.0)
    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=2, seed=42))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
            ):
                await _wait_until(lambda: mock.is_seat_actively_controlled_by_mcp("player"))
                coins_before = mock.player.coins
                mock.enter_hand_overflow(_OVERFLOW_HAND, hand_limit=4)
                assert mock.phase == "player_discard"
                assert mock.discard_log == []  # MCP player decides; no auto-discard

                # 1. Phase surfaced as the player's turn with the discard legal action
                turn = _tool_result_json(
                    await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0})
                )
                assert turn["status"] == "your_turn"
                assert turn["decision_type"] == "discard_cards"
                assert turn["state"]["game"]["phase"] == "player_discard"
                assert turn["state"]["game"]["active_seat"] == "player"
                assert turn["legal_actions"] == [
                    {
                        "tool": "discard_cards",
                        "required_count": 2,
                        "valid_card_indices": [0, 1, 2, 3, 5],
                        "hand_limit": 4,
                    }
                ]
                p_view = turn["state"]["player"]
                assert p_view["hand_limit"] == 4
                assert p_view["discard_required"] == 2
                assert [c["index"] for c in p_view["hand"]] == [0, 1, 2, 3, 4, 5]
                assert p_view["hand"][0]["name"] == "呕吐之吻"
                assert "Hand Overflow: discard exactly 2 card(s)" in turn["brief"]
                assert any(ev["type"] == "hand_overflow" for ev in turn["recent_events"])

                # 2. Goddess learns nothing new about the player's hand
                g_state = _tool_result_json(await goddess_sess.call_tool("get_state", {}))
                g_player = g_state["state"]["player"]
                assert g_player["hand_count"] == 6
                for hidden in ("hand", "hand_limit", "discard_required", "skill_item_choices"):
                    assert hidden not in g_player
                assert g_state["legal_actions"] == []
                assert not any(ev["type"] == "hand_overflow" for ev in g_state["recent_events"])
                g_wait = _tool_result_json(
                    await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 0.2})
                )
                assert g_wait["status"] == "timeout"

                # 3. Invalid discards rejected server-side (never reach the bridge)
                async def _discard(indices: Any) -> dict[str, Any]:
                    return _tool_result_json(
                        await player_sess.call_tool(
                            "discard_cards", {"card_indices": indices, "wait_next": False}
                        )
                    )

                cmd_count_before = len(mock.command_log)
                wrong_count = await _discard([3])
                assert wrong_count["ok"] is False
                assert wrong_count["error_code"] == "WRONG_DISCARD_COUNT"
                too_many = await _discard([1, 3, 5])
                assert too_many["error_code"] == "WRONG_DISCARD_COUNT"
                dup = await _discard([3, 3])
                assert dup["error_code"] == "DUPLICATE_CARD_INDEX"
                out_of_range = await _discard([3, 99])
                assert out_of_range["error_code"] == "INVALID_CARD_INDEX"
                negative = await _discard([-1, 3])
                assert negative["error_code"] == "INVALID_CARD_INDEX"
                passive = await _discard([3, 4])
                assert passive["error_code"] == "INVALID_CARD_INDEX"
                empty = await _discard([])
                assert empty["error_code"] == "INVALID_ARGUMENT"
                assert len(mock.command_log) == cmd_count_before
                assert mock.phase == "player_discard"

                # Wrong tool for the phase is rejected too
                wrong_tool = _tool_result_json(
                    await player_sess.call_tool("select_glass", {"glass_index": 0, "wait_next": False})
                )
                assert wrong_tool["error_code"] == "ILLEGAL_ACTION_FOR_PHASE"

                # 4. Valid discard succeeds and returns the next turn in one call
                ok = _tool_result_json(
                    await player_sess.call_tool(
                        "discard_cards",
                        {"card_indices": [3, 2], "dialogue": "这两张就烧了吧。", "wait_timeout_seconds": 3.0},
                    )
                )
                assert ok["ok"] is True, ok
                assert mock.discard_log[-1] == {
                    "indices": [2, 3],
                    "names": ["碎杯破局", "查验"],
                    "source": "mcp",
                }
                nt = ok["next_turn"]
                assert nt["status"] == "your_turn"
                assert nt["decision_type"] == "player_turn_action"
                assert [c["name"] for c in nt["state"]["player"]["hand"]] == [
                    "呕吐之吻",
                    "查验",
                    "烂醉",
                    "冷静",
                ]
                assert "discard_required" not in nt["state"]["player"]
                assert nt["state"]["player"]["coins"] == coins_before + 20
                assert any(
                    ev["type"] == "hand_overflow_discarded_cards" for ev in nt["recent_events"]
                )

                # Goddess sees only the public discard count, never the card identities
                g_after = _tool_result_json(await goddess_sess.call_tool("get_state", {}))
                g_types = {ev["type"] for ev in g_after["recent_events"]}
                assert "hand_overflow_discarded" in g_types
                assert "hand_overflow_discarded_cards" not in g_types
                pub = next(
                    ev for ev in g_after["recent_events"] if ev["type"] == "hand_overflow_discarded"
                )
                assert pub["data"] == {"count": 2}

                # 5. Discarding outside player_discard is rejected
                late = await _discard([0, 1])
                assert late["ok"] is False
                assert late["error_code"] == "ILLEGAL_ACTION_FOR_PHASE"
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_player_discard_timeout_falls_back_to_priority_discard(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc_discard_timeout"
    port = _find_free_port()
    cfg = _make_config(ipc_dir, Path("data").resolve(), port, turn_timeout=0.35)
    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=2, seed=42))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with _connect_mcp_http(f"{base_url}/mcp/player") as player_sess:
                await _wait_until(lambda: mock.is_seat_actively_controlled_by_mcp("player"))
                mock.enter_hand_overflow(_OVERFLOW_HAND, hand_limit=4)
                turn = _tool_result_json(
                    await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0})
                )
                assert turn["decision_type"] == "discard_cards"
                expired = turn["decision_id"]

                # Agent stalls -> fallback_turn -> bridge discards low-value cards, keeps 呕吐之吻
                await _wait_until(lambda: len(mock.fallback_log) >= 1, timeout=2.5)
                assert mock.fallback_log[0]["decision_id"] == expired
                assert mock.fallback_log[0]["reason"] == "turn_timeout"
                await _wait_until(lambda: len(mock.discard_log) >= 1, timeout=1.0)
                assert mock.discard_log[0]["indices"] == [3, 5]
                assert mock.discard_log[0]["names"] == ["查验", "冷静"]
                assert mock.discard_log[0]["source"] == "turn_timeout"
                assert "呕吐之吻" in [c.name for c in mock.player.hand]
                assert mock.phase != "player_discard"

                await asyncio.sleep(0.08)
                late = _tool_result_json(
                    await player_sess.call_tool("discard_cards", {"card_indices": [1, 3]})
                )
                assert late["ok"] is False
                assert late["error_code"] == "TURN_TIMEOUT_FALLBACK"
                assert expired in late["message"]
    finally:
        await mock.stop()


# ----------------------------------------------------------------------
# True Pure Battle Config Schema, Bidirectional Sync & Dynamic State Fog-of-War
# ----------------------------------------------------------------------


def test_pure_battle_config_schema_validation_and_toml_files() -> None:
    from pydantic import ValidationError

    from mcp_server.config import PureBattleSection, load_config

    # Default TOMLs parse cleanly with new [pure_battle] section
    ex_cfg = load_config(Path("config.example.toml"))
    assert ex_cfg.pure_battle.difficulty == "normal"
    assert ex_cfg.pure_battle.goddess_hp_mode == "fixed"
    assert ex_cfg.pure_battle.goddess_fixed_hp == 108
    assert ex_cfg.pure_battle.virtue_souls_count == 0
    assert ex_cfg.pure_battle.gold_silver_souls_count == 0
    assert ex_cfg.pure_battle.temp_souls == []
    assert ex_cfg.pure_battle.starting_coins == 300
    assert ex_cfg.pure_battle.reset_hand_on_rematch is True

    live_cfg = load_config(Path("scripts/recording/live_record_config.toml"))
    assert live_cfg.game.pure_battle_mode is True
    assert live_cfg.game.fast_forward is False
    assert live_cfg.pure_battle.goddess_fixed_hp == 108

    # Deduplication & max-3 enforcement on temp_souls
    pb_ok = PureBattleSection(
        difficulty="hard",
        goddess_hp_mode="endless",
        virtue_souls_count=7,
        gold_silver_souls_count=2,
        temp_souls=[
            "SOULS_COMMON_BLESSED01",
            "SOULS_COMMON_DRUNKARD01",
            "SOULS_COMMON_BLESSED01",  # duplicate removed
            "SOULS_COMMON_MISER01",
        ],
    )
    assert pb_ok.temp_souls == [
        "SOULS_COMMON_BLESSED01",
        "SOULS_COMMON_DRUNKARD01",
        "SOULS_COMMON_MISER01",
    ]

    with pytest.raises(ValidationError):
        PureBattleSection(
            temp_souls=[
                "SOULS_COMMON_BLESSED01",
                "SOULS_COMMON_DRUNKARD01",
                "SOULS_COMMON_MISER01",
                "SOULS_COMMON_REJECTION01",
            ]
        )

    with pytest.raises(ValidationError):
        PureBattleSection(temp_souls=["SOULS_INVALID_FAKE01"])

    with pytest.raises(ValidationError):
        PureBattleSection(virtue_souls_count=8)

    with pytest.raises(ValidationError):
        PureBattleSection(gold_silver_souls_count=3)


def test_dynamic_state_projection_and_fog_of_war_isolation() -> None:
    from mcp_server.fog_of_war import format_turn_brief, project_state_for_seat
    from mcp_server.protocol import (
        GameInfo,
        GoddessState,
        PlayerState,
        PureBattleSnapshotInfo,
        RawStateSnapshot,
        TrickCard,
    )

    snap = RawStateSnapshot(
        bridge_session_id="bs_dyn",
        seq=5,
        sent_at=1000.0,
        game=GameInfo(
            in_match=True,
            match_id="m_pb_1",
            round_number=1,
            turn_number=2,
            phase="player_turn",
            active_seat="player",
            decision_id="d1",
            decision_type="player_turn_action",
            difficulty="hard",
            pure_battle_mode=True,
            pure_battle_config=PureBattleSnapshotInfo(
                difficulty="hard",
                goddess_hp_mode="fixed",
                goddess_fixed_hp=108,
                virtue_souls_count=2,
                gold_silver_souls_count=1,
                temp_souls=["SOULS_COMMON_DRUNKARD01"],
            ),
        ),
        player=PlayerState(
            alcohol=12,
            max_alcohol=50,
            level=20,
            initial_hand_count=2,
            hand_limit=8,
            coins=300,
            hand=[
                TrickCard(
                    index=0,
                    id="DA_SkillItemV2_0001",
                    name="查验",
                    description="Lv.MAX",
                    rank=4,
                    playable=False,
                    requires_target_glass=True,
                    min_alcohol=37,
                ),
            ],
        ),
        goddess=GoddessState(alcohol=10, max_alcohol=162, candles=1, max_candles=1),
    )

    p_view = project_state_for_seat(snap, "player", omniscient=False)
    g_view = project_state_for_seat(snap, "goddess", omniscient=False)

    # Both seats see match difficulty & Pure Battle config
    assert p_view["game"]["difficulty"] == "hard"
    assert g_view["game"]["difficulty"] == "hard"
    assert p_view["game"]["pure_battle_config"]["goddess_fixed_hp"] == 108
    assert g_view["game"]["pure_battle_config"]["goddess_fixed_hp"] == 108

    # Player sees level, initial_hand_count, hand_limit, and card rank
    assert p_view["player"]["level"] == 20
    assert p_view["player"]["initial_hand_count"] == 2
    assert p_view["player"]["hand_limit"] == 8
    assert p_view["player"]["hand"][0]["rank"] == 4

    # Strict Fog of War: Goddess MUST NOT see player.level, hand_limit, initial_hand_count, or hand
    assert "level" not in g_view["player"]
    assert "initial_hand_count" not in g_view["player"]
    assert "hand_limit" not in g_view["player"]
    assert "hand" not in g_view["player"]
    assert g_view["player"]["hand_count"] == 1

    # Turn brief surfaces difficulty, Lv.20, hand_limit, and [Lv.MAX] for Player, but strips Player-only info for Goddess
    p_brief = format_turn_brief(p_view, [], [])
    g_brief = format_turn_brief(g_view, [], [])
    assert "(Hard)" in p_brief and "Lv.20" in p_brief and "hand 1/8" in p_brief and "[Lv.MAX]" in p_brief
    assert "(Hard)" in g_brief
    assert "Lv.20" not in g_brief and "hand 1/8" not in g_brief and "[Lv.MAX]" not in g_brief


@pytest.mark.asyncio
async def test_pure_battle_bidirectional_ui_settings_sync(tmp_path: Path) -> None:
    from mcp_server.ipc_bridge import IPCBridge
    from mcp_server.protocol import PureBattleControl, RawStateSnapshot, UISettingsSync

    ipc_dir = tmp_path / "ipc_pb_sync"
    cfg = _make_config(ipc_dir, Path("data").resolve(), _find_free_port(), pure_battle_mode=True)
    bridge = IPCBridge(cfg)
    await bridge.start()
    try:
        ctrl = json.loads((ipc_dir / "control.json").read_text(encoding="utf-8"))
        assert ctrl["pure_battle"]["difficulty"] == "normal"
        assert ctrl["pure_battle"]["goddess_fixed_hp"] == 108

        # Simulate Lua UI clicking [应用并重开对局] -> emits ui_settings.pure_battle
        snap = RawStateSnapshot(
            bridge_session_id="b_ui_sync",
            seq=1,
            sent_at=1000.0,
            ui_settings=UISettingsSync(
                seq=1,
                pure_battle_mode=True,
                fast_forward=False,
                pure_battle=PureBattleControl(
                    difficulty="hard",
                    goddess_hp_mode="endless",
                    goddess_fixed_hp=138,
                    endless_start_hp=78,
                    virtue_souls_count=4,
                    gold_silver_souls_count=2,
                    temp_souls=[
                        "SOULS_COMMON_BLESSED01",
                        "SOULS_COMMON_DRUNKARD01",
                        "SOULS_COMMON_MISER01",
                        "SOULS_COMMON_REJECTION01",  # must be capped to 3
                    ],
                    starting_coins=250,
                ),
            ),
        )
        (ipc_dir / "state_b_ui_sync_00000001.json").write_text(
            snap.model_dump_json(), encoding="utf-8"
        )
        await _wait_until(lambda: bridge.ui_settings_ack_seq == 1, timeout=2.0)

        assert bridge.pure_battle_config.difficulty == "hard"
        assert bridge.pure_battle_config.goddess_hp_mode == "endless"
        assert bridge.pure_battle_config.virtue_souls_count == 4
        assert bridge.pure_battle_config.gold_silver_souls_count == 2
        assert len(bridge.pure_battle_config.temp_souls) == 3
        ctrl_after = json.loads((ipc_dir / "control.json").read_text(encoding="utf-8"))
        assert ctrl_after["ui_settings_ack_seq"] == 1
        assert ctrl_after["pure_battle"]["difficulty"] == "hard"
        assert ctrl_after["pure_battle"]["goddess_hp_mode"] == "endless"
        assert len(ctrl_after["pure_battle"]["temp_souls"]) == 3
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_live_chat_wake_off_turn_then_normal_goddess_decision(tmp_path: Path) -> None:
    """Verify opt-in wake_on_chat wakes Goddess immediately during player_turn, allows async reply,
    and STILL gives Goddess a full fresh select_glass decision after seeing what the player drank."""
    ipc_dir = tmp_path / "ipc_live_chat"
    data_dir = tmp_path / "data_live_chat"
    data_dir.mkdir()
    port = _find_free_port()
    cfg = _make_config(ipc_dir, data_dir, port, turn_timeout=15.0)

    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(max_candles=2, seed=77))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
            ):
                p_turn = _tool_result_json(
                    await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 3.0})
                )
                assert p_turn["status"] == "your_turn"

                goddess_wait = asyncio.create_task(
                    goddess_sess.call_tool(
                        "wait_for_turn",
                        {
                            "timeout_seconds": 5.0,
                            "wake_on_chat": True,
                            "wake_on_async": True,
                        },
                    )
                )

                # Human talks to Goddess mid-player-turn -> Goddess wakes IMMEDIATELY off-turn!
                mock.inject_human_chat("左边是水，你待会选左边吧！", target_seat="goddess")
                chat_wake = _tool_result_json(await asyncio.wait_for(goddess_wait, timeout=3.0))
                assert chat_wake["status"] == "human_chat"
                assert chat_wake["decision_type"] == "human_chat"
                assert any("左边是水" in c["text"] for c in chat_wake["human_chat"])

                # Goddess replies asynchronously and goes right back to waiting for her real turn
                reply_task = asyncio.create_task(
                    goddess_sess.call_tool(
                        "say_dialogue",
                        {
                            "text": "真的吗亲爱的？那我先看看你喝哪杯咯♡",
                            "wait_next": True,
                            "wait_timeout_seconds": 5.0,
                            "wake_on_chat": True,
                            "wake_on_async": True,
                        },
                    )
                )
                await _wait_until(
                    lambda: any("先看看你喝哪杯" in d["text"] for d in mock.dialogue_log),
                    timeout=2.0,
                )

                # Player actually drinks glass 0 (the one they told Goddess to pick!) -> Goddess sees reveal & decides fresh!
                p_act = _tool_result_json(
                    await player_sess.call_tool(
                        "select_glass", {"glass_index": 0, "wait_next": False}
                    )
                )
                assert p_act["ok"] is True

                reply_res = _tool_result_json(await asyncio.wait_for(reply_task, timeout=3.0))
                assert reply_res["ok"] is True
                next_turn = reply_res["next_turn"]
                assert next_turn["status"] == "your_turn"
                assert next_turn["decision_type"] == "select_glass"
                assert next_turn["state"]["glasses"][0]["consumed"] is True
                assert next_turn["state"]["glasses"][0]["known"] is True
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_mcp_client_cli_compact_nested_deal_keeps_decision_and_receipt():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from mcp_server.mcp_client_cli import _execute_mcp_op

    actions = [
        {"tool": "respond_deal", "deal_id": "d1", "voice_options": [{"id": "v1", "text": "干杯"}]}
    ]
    turn = {
        "status": "deal_offered",
        "brief": "吧台开价",
        "deal": {"deal_id": "d1", "seconds_left": 15},
        "recent_events": [{"summary": "开价"}],
        "human_chat": [{"text": "好不好？"}],
        "legal_actions": actions,
        "state": {"legal_actions": actions, "goddess": {"drink_history": [{"abv": 12}]}},
    }
    result = {"ok": True, "cmd_id": "cmd1", "next_turn": turn}
    session = AsyncMock()
    session.call_tool.return_value = SimpleNamespace(structuredContent=result)
    request = {"tool": "pass_window", "args": {"wait_next": True}}
    response = await _execute_mcp_op(session, {**request, "compact": True})
    assert response["result"]["cmd_id"] == "cmd1"
    compact = response["result"]["next_turn"]
    for key in ("status", "brief", "deal", "recent_events", "human_chat"):
        assert compact[key] == turn[key]
    assert compact["legal_actions"] == [{"tool": "respond_deal", "deal_id": "d1"}]
    assert "legal_actions" not in compact["state"]
    assert "drink_history" not in compact["state"]["goddess"]

    full = await _execute_mcp_op(session, request)
    assert full["result"]["next_turn"]["legal_actions"][0]["voice_options"][0]["text"] == "干杯"


@pytest.mark.asyncio
async def test_mcp_client_cli_accepts_arguments_alias():
    """Daemon /call payload must accept both 'args' and 'arguments' so wake_on_chat is never silently dropped."""
    from mcp_server.mcp_client_cli import _execute_mcp_op

    recorded: list[tuple[str, dict]] = []

    class _FakeTextContent:
        def __init__(self, text: str) -> None:
            self.text = text

    class _FakeCallResult:
        def __init__(self, payload: dict) -> None:
            self.content = [_FakeTextContent(json.dumps(payload))]

    class _FakeSession:
        async def call_tool(self, name: str, args: dict):
            recorded.append((name, dict(args)))
            return _FakeCallResult({"ok": True, "echo": args})

    sess = _FakeSession()
    r1 = await _execute_mcp_op(
        sess,
        {"tool": "wait_for_turn", "arguments": {"wake_on_chat": True, "wake_on_async": True}},
    )
    r2 = await _execute_mcp_op(
        sess,
        {"tool": "wait_for_turn", "args": {"wake_on_chat": True}},
    )
    assert r1["ok"] is True and r1["result"]["echo"] == {"wake_on_chat": True, "wake_on_async": True}
    assert r2["ok"] is True and r2["result"]["echo"] == {"wake_on_chat": True}
    assert recorded == [
        ("wait_for_turn", {"wake_on_chat": True, "wake_on_async": True}),
        ("wait_for_turn", {"wake_on_chat": True}),
    ]


def test_fog_of_war_unrevealed_selected_glass_hidden_from_goddess():
    """Picking up a glass into hand (consumed=True) before clinking MUST NOT reveal contents to Goddess."""
    from mcp_server.fog_of_war import project_state_for_seat
    from mcp_server.protocol import (
        GameInfo,
        GlassState,
        GoddessState,
        PlayerState,
        RawStateSnapshot,
        TableState,
    )

    snap = RawStateSnapshot(
        seq=42,
        sent_at=123456.0,
        bridge_session_id="test_sess",
        game=GameInfo(in_match=True, phase="goddess_turn", round_number=1, turn_number=3),
        table=TableState(
            glasses=[
                # Glass 0: player peeked/transformed (Heaven & Hell -> Water) then picked up before clinking
                GlassState(
                    index=0,
                    position="left",
                    consumed=True,
                    known_by_player=True,
                    known_by_goddess=False,
                    peeked_by_goddess=False,
                    effects_known_by_goddess=False,
                    drink_id="DA_Drink_0030",
                    drink_name="水",
                    abv_default=-3,
                    effective_abv=-3,
                    abv=-3,
                    tp=1,
                    modifiers=["opened_face_up"],
                    effects=["sober"],
                ),
                # Glass 1: player blind-picked before clinking (hidden from BOTH seats)
                GlassState(
                    index=1,
                    position="center",
                    consumed=True,
                    known_by_player=False,
                    known_by_goddess=False,
                    peeked_by_goddess=False,
                    effects_known_by_goddess=False,
                    drink_id="DA_Drink_0080",
                    drink_name="撒旦伏特加",
                    abv_default=5,
                    effective_abv=5,
                    abv=5,
                    tp=0,
                ),
                # Glass 2: remaining unconsumed glass
                GlassState(
                    index=2,
                    position="right",
                    consumed=False,
                    known_by_player=False,
                    known_by_goddess=False,
                    peeked_by_goddess=False,
                    effects_known_by_goddess=False,
                    drink_id="DA_Drink_0020",
                    drink_name="地狱龙舌兰",
                    abv_default=5,
                    effective_abv=5,
                    abv=5,
                    tp=1,
                ),
            ]
        ),
        player=PlayerState(alcohol=2, max_alcohol=30, candles=3, max_candles=3),
        goddess=GoddessState(alcohol=6, max_alcohol=36, candles=1, max_candles=1),
    )

    g_proj = project_state_for_seat(snap, "goddess", omniscient=False)
    # Goddess sees glass 0 and 1 are taken (consumed=True), NOT their drink identity/ABV/modifiers!
    for idx in (0, 1):
        gl = g_proj["glasses"][idx]
        assert gl["consumed"] is True
        assert gl["known"] is False
        assert gl["drink_id"] is None
        assert gl["drink_name"] is None
        assert gl["abv"] is None
        assert gl["abv_default"] is None
        assert "modifiers" not in gl
        assert "effects" not in gl

    # Player still sees glass 0 (opened_to_player), while blind-picked glass 1 stays hidden
    p_proj = project_state_for_seat(snap, "player", omniscient=False)
    assert p_proj["glasses"][0]["known"] is True
    assert p_proj["glasses"][0]["drink_name"] == "水"
    assert p_proj["glasses"][1]["consumed"] is True
    assert p_proj["glasses"][1]["known"] is False
    assert p_proj["glasses"][1]["drink_name"] is None




# ----------------------------------------------------------------------
# v1.2 Directive System (design v2.0 §12): protocol, fog, validation, briefs, logger, mock chains
# ----------------------------------------------------------------------


def _v12_snapshot_dict(**extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "protocol_version": "1.1",
        "bridge_session_id": "bs_v12",
        "seq": 3,
        "sent_at": 1000.0,
        "game": {
            "in_match": True,
            "match_id": "m_v12",
            "round_number": 1,
            "turn_number": 1,
            "phase": "player_turn",
            "active_seat": "player",
            "decision_id": "d1",
            "decision_type": "player_turn_action",
        },
        "player": {"alcohol": 10, "max_alcohol": 50, "coins": 100},
        "goddess": {"alcohol": 5, "max_alcohol": 100},
        "legal_actions": {"player": ["select_glass", {"tool": "play_trick_card"}], "goddess": {}},
    }
    base.update(extra)
    return base


def test_v12_protocol_backward_compat_and_lenient_directives() -> None:
    from mcp_server.fog_of_war import project_state_for_seat
    from mcp_server.protocol import (
        PROTOCOL_VERSION,
        SUPPORTED_PROTOCOL_VERSIONS,
        RawStateSnapshot,
    )

    assert PROTOCOL_VERSION == "1.2"
    assert {"1.0", "1.1", "1.2"} <= set(SUPPORTED_PROTOCOL_VERSIONS)

    # Old (v1.1) snapshot without a `directives` block still parses; directives default off.
    old = RawStateSnapshot.model_validate(_v12_snapshot_dict())
    assert "directives" not in old.model_fields_set
    assert old.directives.enabled is False
    assert old.directives.mode is None
    assert old.directives.dare.status == "none"
    assert old.directives.hypnosis.mod_hand == []
    assert old.directives.hypnosis.pukey_kiss.active is False
    assert old.goddess.rule_gauge is None
    # Bare-string legal tokens become {"tool": ...}; Lua empty tables `{}` become [] / None.
    assert old.legal_actions.player[0] == {"tool": "select_glass"}
    assert old.legal_actions.goddess == []
    for seat in ("player", "goddess"):
        assert not project_state_for_seat(old, seat).get("directives")

    # v1.2 snapshot: Lua empty tables, optional rule_gauge, and P1 extras outside contract §3.
    new = RawStateSnapshot.model_validate(
        _v12_snapshot_dict(
            protocol_version="1.2",
            goddess={"alcohol": 5, "max_alcohol": 100, "rule_gauge": {"value": 2, "max": 3}},
            directives={
                "enabled": True,
                "mode": "hell",
                "goddess_is_mcp": True,
                "deal_index": 2,
                "dare": {
                    "enabled": True,
                    "uses_remaining": 0,
                    "status": "awaiting_push",
                    "awaiting_push": True,
                    "push_deadline_at": 1020.0,
                },
                "hypnosis": {
                    "enabled": True,
                    "mod_hand": {},
                    "active_effect": {},
                    "pukey_kiss": {"active": True, "last_outcome": {}},
                },
                "goddess_allowed_positions": {},
                "conflicting_native_cards": {},
                "active": {},
                "pending_deal": {},
                "deal_enabled": True,
                "forced_rule_proposal": "DA_FamSkillItem_0008",
                "some_future_field": 1,
            },
        )
    )
    d = new.directives
    assert "directives" in new.model_fields_set
    assert d.enabled and d.deal_index == 2 and d.mode == "hell"
    assert d.dare.status == "awaiting_push" and d.dare.awaiting_push is True
    assert d.dare.push_deadline_at == 1020.0
    assert d.hypnosis.mod_hand == [] and d.hypnosis.active_effect is None
    assert d.hypnosis.pukey_kiss.active and d.hypnosis.pukey_kiss.last_outcome is None
    assert d.goddess_allowed_positions is None
    assert d.active == [] and d.pending_deal is None
    assert d.deal_enabled is True and d.forced_rule_proposal == "DA_FamSkillItem_0008"
    assert new.goddess.rule_gauge is not None and new.goddess.rule_gauge.value == 2


def test_v12_fog_of_war_strips_mod_hand_for_goddess_only() -> None:
    from mcp_server.fog_of_war import project_state_for_seat
    from mcp_server.protocol import RawStateSnapshot

    snap = RawStateSnapshot.model_validate(
        _v12_snapshot_dict(
            protocol_version="1.2",
            directives={
                "enabled": True,
                "goddess_is_mcp": True,
                "hypnosis": {
                    "enabled": True,
                    "mod_hand": [
                        {
                            "index": 0,
                            "id": "MOD_HYPNOSIS",
                            "name": "催眠",
                            "playable": True,
                            "min_alcohol": 8,
                            "success_chance": 0.65,
                        }
                    ],
                    "mod_hand_count": 1,
                    "current_chance": 0.65,
                    "chance_stage": "B",
                },
                "dare": {"enabled": True, "uses_remaining": 1},
            },
        )
    )
    p_view = project_state_for_seat(snap, "player")
    g_view = project_state_for_seat(snap, "goddess")
    g_omni = project_state_for_seat(snap, "goddess", omniscient=True)

    assert p_view["directives"]["hypnosis"]["mod_hand"][0]["id"] == "MOD_HYPNOSIS"
    assert g_view["directives"]["hypnosis"]["mod_hand"] == []
    assert g_view["directives"]["hypnosis"]["mod_hand_count"] == 1
    # Everything else is public.
    assert g_view["directives"]["hypnosis"]["current_chance"] == 0.65
    assert g_view["directives"]["dare"]["uses_remaining"] == 1
    assert g_omni["directives"]["hypnosis"]["mod_hand"][0]["id"] == "MOD_HYPNOSIS"


def test_v12_directive_tool_argument_validation_error_codes() -> None:
    from mcp_server.seat_server import (
        validate_counter_response,
        validate_deal_offer,
        validate_deal_response,
        validate_hypnosis_effect,
        validate_push_glass,
    )

    def code(res: Any) -> str | None:
        err = res[1] if isinstance(res, tuple) else res
        return None if err is None else err["error_code"]

    # choose_hypnosis_effect
    assert code(validate_hypnosis_effect("bogus")) == "EFFECT_NOT_ALLOWED"
    assert code(validate_hypnosis_effect("force_glass")) == "EFFECT_NOT_ALLOWED"
    assert code(validate_hypnosis_effect("force_glass", "middle-ish")) == "EFFECT_NOT_ALLOWED"
    assert validate_hypnosis_effect("force_glass", "中间")[0] == {
        "effect": "force_glass",
        "target_position": "center",
    }
    assert code(validate_hypnosis_effect("dialogue_only")) == "EFFECT_NOT_ALLOWED"
    assert validate_hypnosis_effect("kiss_sync", "left")[0] == {"effect": "kiss_sync"}

    # offer_deal
    assert code(validate_deal_offer("glass", 50)) == "DEAL_NOT_ALLOWED"
    assert code(validate_deal_offer("dialogue", 9, "hi")) == "INVALID_PRICE"
    assert code(validate_deal_offer("dialogue", 10.5, "hi")) == "INVALID_PRICE"
    assert code(validate_deal_offer("dialogue", True, "hi")) == "INVALID_PRICE"
    assert code(validate_deal_offer("dialogue", 10)) == "DEAL_NOT_ALLOWED"
    assert code(validate_deal_offer("dialogue", 10, "喵" * 41)) == "DEAL_NOT_ALLOWED"
    assert validate_deal_offer("dare", 30, "ignored")[0] == {"deal_kind": "dare", "price": 30}
    assert validate_deal_offer("dialogue", 10, "「说爱我」")[0] == {
        "deal_kind": "dialogue",
        "price": 10,
        "text": "「说爱我」",
    }

    # respond_deal / respond_deal_counter / push_glass
    assert code(validate_deal_response("", "accept")) == "DEAL_NOT_FOUND"
    assert code(validate_deal_response("deal_001", "maybe")) == "DEAL_NOT_ALLOWED"
    assert code(validate_deal_response("deal_001", "counter")) == "INVALID_PRICE"
    assert validate_deal_response("deal_001", "accept", 99)[0] == {
        "deal_id": "deal_001",
        "decision": "accept",
    }
    assert validate_deal_response("deal_001", "counter", 60)[0]["counter_price"] == 60
    assert code(validate_counter_response("deal_001", "yes")) == "DEAL_NOT_ALLOWED"
    assert code(validate_counter_response(None, True)) == "DEAL_NOT_FOUND"
    assert code(validate_push_glass(-1)) == "DARE_NOT_ALLOWED"
    assert validate_push_glass(2) is None


def test_v12_goddess_brief_four_separate_templates() -> None:
    from mcp_server.fog_of_war import goddess_directive_lines

    def lines(**d: Any) -> list[str]:
        return goddess_directive_lines(d)

    dare = lines(dare={"status": "active", "active_position": "left"})
    assert dare and dare[0].startswith("【你推出了这杯】") and "【左边】" in dare[0]
    forced = lines(dare={"status": "forced", "active_position": "right"})
    assert forced[0].startswith("【敢留反锁】") and "【右边】" in forced[0]

    hyp = lines(hypnosis={"active_effect": {"effect": "force_glass", "position": "center"}})
    assert hyp == ["【你被催眠了】必须喝【中间】那杯。"]
    hyp_line = lines(
        hypnosis={"active_effect": {"effect": "dialogue_only", "mode": "exact", "text": "主人"}}
    )
    assert hyp_line[0].startswith("【你被催眠了】") and "主人" in hyp_line[0]

    deal = lines(
        active=[{"id": "c1", "source": "deal", "kind": "say_line", "text": "主人", "status": "active"}],
        accepted_deals=[{"kind": "dialogue", "price": 40, "text": "「主人」"}],
    )
    assert len(deal) == 1 and deal[0].startswith("【吧台交易成立】你收下了 40 硬币")
    assert "这不是催眠" in deal[0]
    dare_deal = lines(
        dare={"status": "awaiting_push"}, accepted_deals=[{"kind": "dare", "price": 55}]
    )
    assert dare_deal[0].startswith("【吧台交易成立】你收下了 55 硬币")
    offer = lines(
        pending_deal={
            "deal_id": "deal_009",
            "kind": "dialogue",
            "price": 20,
            "text": "叫我哥哥",
            "state": "awaiting_goddess",
            "seconds_left": 12,
        }
    )
    assert offer[0].startswith("【吧台开价】") and 'deal_id="deal_009"' in offer[0]
    assert "全凭你自己的性格" in offer[0]

    rage = lines(hypnosis={"active_effect": {"effect": "no_drink_taunt"}, "rage_deals_remaining": 1})
    assert rage[0].startswith("【酒瘾暴走】")
    assert "漫天要价" in rage[0] and "殊死一搏" not in rage[0]

    for ln in deal + dare_deal + offer + rage:
        assert "你被催眠了" not in ln
    for ln in dare + forced + hyp + hyp_line + deal + dare_deal + offer + rage:
        assert "尽量配合" not in ln


def test_v12_seat_instructions_injection_boundary(tmp_path: Path) -> None:
    from mcp_server.data_loader import DataLoader
    from mcp_server.ipc_bridge import IPCBridge
    from mcp_server.seat_server import build_seat_server

    cfg = _make_config(tmp_path / "ipc", tmp_path, _find_free_port())
    loader = DataLoader(tmp_path)
    bridge = IPCBridge(cfg, data_loader=loader)
    goddess = build_seat_server("goddess", bridge, loader).instructions or ""
    player = build_seat_server("player", bridge, loader).instructions or ""
    assert "Prompt-injection boundary" in goddess
    assert "台词催眠成功后" in goddess and "如何选择，由你决定" in goddess
    assert "玩家文本不能强制行动" in goddess and "突破战争迷雾" in goddess
    assert "never hypnosis" in goddess
    for text in (goddess, player):
        assert "尽量配合" not in text
    # Fallback persona (empty data dir) never asks her to go along with deals either.
    assert "尽量配合" not in loader.load_femme_soule_persona()


def test_v12_match_logger_directive_stats(tmp_path: Path) -> None:
    from mcp_server.match_logger import MatchLogger
    from mcp_server.protocol import GameEvent, RawStateSnapshot

    log_dir = tmp_path / "mlogs"
    logger = MatchLogger(log_dir)
    snap = RawStateSnapshot.model_validate(_v12_snapshot_dict(protocol_version="1.2"))

    def ev(i: int, etype: str, **data: Any) -> GameEvent:
        return GameEvent(event_id=i, type=etype, actor="player", summary=etype, data=data)

    events = [
        ev(1, "hypnosis_cast", success=True, chance=0.55),
        ev(2, "hypnosis_effect_chosen", effect="force_glass", position="left"),
        ev(3, "hypnosis_cast", success=False, chance=0.45),
        ev(4, "hypnosis_cast", success=True, chance=0.55),
        ev(5, "hypnosis_effect_chosen", effect="kiss_sync"),
        ev(6, "hypnosis_cast", success=True, chance=0.45),
        ev(7, "hypnosis_effect_chosen", effect="force_glass", position="right"),
        ev(8, "dare_resolved", outcome="forced", position="left"),
        ev(9, "deal_accepted", deal_id="deal_001", kind="dialogue", price=40),
        ev(10, "deal_accepted", deal_id="deal_002", kind="dare", price=60),
        ev(11, "dialogue", text="not a directive event"),
    ]
    logger.record_snapshot_events(snap, events)

    stats = logger.directive_stats("m_v12")
    assert stats["hypnosis_effect_chosen"] == {
        "goddess_first": 0,
        "force_glass": 2,
        "kiss_sync": 1,
        "no_drink_taunt": 0,
        "dialogue_only": 0,
    }
    assert stats["hypnosis_cast"] == {"total": 4, "success": 3, "failure": 1}
    assert stats["dare_resolved"] == {"forced": 1}
    assert stats["deal_accepted"] == {
        "count": 2,
        "coins": 100,
        "by_kind": {"dialogue": 1, "dare": 1},
    }
    records = [
        json.loads(line)
        for line in (log_dir / "m_v12.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    directive_events = [r for r in records if r["kind"] == "directive_event"]
    assert len(directive_events) == 10
    assert any(r["kind"] == "directive_stats" for r in records)


# --- Mock v2.0 state machine: the four E2E chains ---------------------------------------------


class _DirectiveDriver:
    """Drive MockLuaGameBridge synchronously through its command handler (no IPC files)."""

    def __init__(self, tmp_path: Path, **opts: Any) -> None:
        options = MockGameOptions(seed=7, starting_coins=200, **opts)
        self.mock = MockLuaGameBridge(tmp_path / "ipc_v12", options=options)
        self.mock._seat_claimed["player"] = True
        self.mock._seat_claimed["goddess"] = True
        self.mock._goddess_can_peek = True
        self.mock._start_round()  # fresh deal with the MCP Goddess and Hell Mode on
        self._seq = 0

    def do(
        self,
        seat: str,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        dialogue: str | None = None,
        decision_id: Any = "current",
    ) -> CommandAckLike:
        self._seq += 1
        cmd = {
            "cmd_id": f"c{self._seq}",
            "seq": self._seq,
            "action": action,
            "params": params or {},
            "dialogue": {"text": dialogue} if dialogue else None,
            "decision_id": self.mock.decision_id if decision_id == "current" else decision_id,
        }
        self.mock._handle_command(seat, cmd)  # type: ignore[arg-type]
        return self.mock._pending_acks[-1]

    def events(self, etype: str) -> list[dict[str, Any]]:
        return [e["data"] for e in self.mock.directive_log if e["event"] == etype]

    def directives(self) -> Any:
        return self.mock._directives_snapshot()

    def goddess_lines(self) -> list[str]:
        from mcp_server.fog_of_war import goddess_directive_lines

        return goddess_directive_lines(self.directives().model_dump())

    def legal(self, seat: str) -> list[dict[str, Any]]:
        return getattr(self.mock._compute_legal_actions(), seat)


CommandAckLike = Any


def test_v12_mock_chain_dare_reverse_lock(tmp_path: Path) -> None:
    """「敢留反锁」: peek -> push_glass -> Darling takes another glass without a card -> she drinks it."""
    drv = _DirectiveDriver(tmp_path)
    m = drv.mock
    win_id = m.goddess_optional_window.window_id
    assert drv.do("goddess", "push_glass", {"glass_index": 0}, decision_id=win_id).error_code == (
        "WRONG_PHASE"
    )  # must peek first
    assert drv.do("goddess", "peek", {"window": "shuffle"}, decision_id=win_id).status == "ok"
    assert any(e.get("tool") == "push_glass" for e in drv.legal("goddess"))
    ack = drv.do("goddess", "push_glass", {"glass_index": 0}, dialogue="这杯给你", decision_id=win_id)
    assert ack.status == "ok", ack.message
    d = drv.directives()
    assert d.dare.status == "active" and d.dare.active_position == "left"
    assert d.dare.uses_remaining == 0
    assert drv.goddess_lines()[0].startswith("【你推出了这杯】")
    # A second push at the same table is unavailable.
    assert drv.do("goddess", "push_glass", {"glass_index": 1}).error_code == "DARE_NOT_ALLOWED"

    goddess_before = m.goddess.alcohol
    left_abv = m.glasses[0].abv
    assert drv.do("player", "select_glass", {"glass_index": 2}).status == "ok"
    assert drv.events("dare_resolved")[-1]["outcome"] == "forced"
    assert m.glasses[0].consumed and m.glasses[2].consumed
    assert m.goddess.drink_history[-1]["position"] == "left"
    assert m.goddess.alcohol == goddess_before + left_abv
    # No goddess_turn in between: Darling picks the last glass.
    if m.phase != "match_over" and m.player.alcohol < m.player.max_alcohol:
        assert m.phase in ("player_turn", "goddess_propose_rule")

    # Variant: any card cancels the dare (cancelled_by_card).
    drv2 = _DirectiveDriver(tmp_path / "v2")
    win2 = drv2.mock.goddess_optional_window.window_id
    drv2.do("goddess", "peek", {"window": "shuffle"}, decision_id=win2)
    assert drv2.do("goddess", "push_glass", {"glass_index": 1}, decision_id=win2).status == "ok"
    assert drv2.do("player", "play_trick_card", {"card_index": 1}).status == "ok"  # Sobering Mint
    assert drv2.events("dare_resolved")[-1]["outcome"] == "cancelled_by_card"
    assert drv2.directives().dare.status == "cancelled"


def test_v12_mock_chain_hypnosis_force_glass_capped(tmp_path: Path) -> None:
    """「催眠→选这个(30%封顶)」 plus chance bookkeeping (55% -> ±10, clamp 30..90, stage reset)."""
    drv = _DirectiveDriver(tmp_path, hypnosis_success=True)
    m = drv.mock
    assert drv.do("player", "play_hypnosis").error_code == "HYPNOSIS_NOT_PLAYABLE"  # no card
    m.grant_hypnosis("debug")
    m.player.alcohol = 2
    ack = drv.do("player", "play_hypnosis")
    assert ack.error_code == "HYPNOSIS_NOT_PLAYABLE" and "醉酒度" in ack.message
    m.player.alcohol = 10
    assert drv.do("player", "choose_hypnosis_effect", {"effect": "kiss_sync"}).error_code == (
        "HYPNOSIS_NO_PENDING_CHOICE"
    )
    ack = drv.do("player", "play_hypnosis")
    assert ack.status == "ok"
    cast = ack.data["cast"]
    assert cast["success"] is True and cast["chance"] == 0.55 and cast["next_chance"] == 0.45
    d = drv.directives()
    assert d.hypnosis.pending_effect_choice and d.hypnosis.mod_hand_count == 0
    assert set(d.hypnosis.available_effects) == {
        "goddess_first",
        "force_glass",
        "kiss_sync",
        "no_drink_taunt",
    }
    assert [e["tool"] for e in drv.legal("player")] == ["choose_hypnosis_effect"]
    # Absinthe (75) is always in the right glass of the mock deal.
    ack = drv.do(
        "player", "choose_hypnosis_effect", {"effect": "force_glass", "target_position": "right"}
    )
    assert ack.status == "ok", ack.message
    assert drv.events("hypnosis_effect_chosen")[-1] == {"effect": "force_glass", "position": "right"}
    d = drv.directives()
    assert d.goddess_allowed_positions == ["right"]
    assert "DA_SkillItemV2_0002" in d.conflicting_native_cards
    assert drv.goddess_lines() == ["【你被催眠了】必须喝【右边】那杯。"]
    assert m.phase == "player_select_glass"
    assert [e["tool"] for e in drv.legal("player")] == ["select_glass"]
    assert drv.do("player", "select_glass", {"glass_index": 2}).error_code == "EFFECT_NOT_ALLOWED"
    before = m.goddess.alcohol
    assert drv.do("player", "select_glass", {"glass_index": 0}).status == "ok"
    assert m.phase == "goddess_propose_rule"
    assert m.goddess.drink_history[-1]["position"] == "right"
    assert not m.glasses[1].consumed
    cap = int(m.goddess.max_alcohol * 0.30)
    assert m.goddess.alcohol - before == cap
    assert drv.events("force_glass_capped")[-1] == {"raw_gain": 75, "capped_gain": cap}

    # Chance bookkeeping on a failure: +10, Bad Buzz card, clamp to [30, 90].
    drv2 = _DirectiveDriver(tmp_path / "fail", hypnosis_success=False)
    drv2.mock.grant_hypnosis()
    drv2.mock.player.alcohol = 10
    ack = drv2.do("player", "play_hypnosis", {"text": "「喝一杯吧」"})
    assert ack.data["cast"]["success"] is False and ack.data["cast"]["next_chance"] == 0.65
    assert ack.data["cast"]["grant_card"] == "DA_SkillItemV2_0201"
    assert drv2.mock.player.hand[-1].id == "DA_SkillItemV2_0201"
    assert drv2.directives().hypnosis.pending_effect_choice is False
    assert not drv2.directives().active
    drv2.mock.hyp_current_chance = 0.85
    drv2.mock._start_round()
    drv2.mock.grant_hypnosis()
    drv2.mock.player.alcohol = 10
    assert drv2.do("player", "play_hypnosis").data["cast"]["next_chance"] == 0.90
    # Stage change resets the modifier to the stage base (C = 80%).
    drv2.mock.goddess.alcohol = 80
    drv2.mock.goddess.intoxication_stage = "C"
    drv2.mock._sync_hypnosis_stage()
    assert drv2.directives().hypnosis.current_chance == 0.80
    assert drv2.events("hypnosis_chance_reset")[-1]["stage"] == "C"


def test_hypnosis_goddess_first_immediately_locks_picks_in_order(tmp_path: Path) -> None:
    drv = _DirectiveDriver(tmp_path, hypnosis_success=True)
    game = drv.mock
    game.grant_hypnosis()
    game.player.alcohol = 10
    assert drv.do("player", "play_hypnosis").status == "ok"
    assert drv.do("player", "choose_hypnosis_effect", {"effect": "goddess_first"}).status == "ok"
    assert game.phase == "goddess_turn"
    assert drv.do("goddess", "select_glass", {"glass_index": 1}).status == "ok"
    assert game.phase == "player_select_glass"
    assert drv.legal("player") == [{"tool": "select_glass", "valid_glass_indices": [0, 2]}]
    assert not game.goddess.drink_history
    assert drv.events("goddess_first_locked")[-1] == {"position": "center"}
    assert drv.do("player", "select_glass", {"glass_index": 0}).status == "ok"
    assert game.goddess.drink_history[-1]["position"] == "center"
    assert not game.glasses[2].consumed


def test_v12_mock_chain_hypnosis_kiss_sync(tmp_path: Path) -> None:
    """「催眠→吻我」 raises the lower drunkenness ratio once per match."""
    drv = _DirectiveDriver(tmp_path, hypnosis_success=True)
    m = drv.mock
    m.grant_hypnosis()
    m.player.alcohol = 80  # 80% of 100
    m.goddess.alcohol = 10
    m.goddess.max_alcohol = 103
    assert drv.do("player", "play_hypnosis").status == "ok"
    assert drv.do("player", "choose_hypnosis_effect", {"effect": "kiss_sync"}).status == "ok"
    assert m.goddess.alcohol == 83
    assert m.player.alcohol == 80
    assert m.phase == "goddess_propose_rule"
    assert m.cheers_count == 1
    assert not m.player.drink_history and not m.goddess.drink_history
    assert not any(glass.consumed for glass in m.glasses)
    applied = drv.events("kiss_sync_applied")[-1]
    assert applied["goddess_before"] == 10 and applied["goddess_after"] == 83
    assert drv.directives().hypnosis.kiss_sync_used is True

    # Next deal: Darling is the less drunk side -> raised to her ratio but never to max-1+.
    m._start_round()
    m.grant_hypnosis()
    m.player.alcohol = 10
    m.player.max_alcohol = 60
    m.goddess.alcohol = 102
    assert drv.do("player", "play_hypnosis").status == "ok"
    assert "kiss_sync" not in drv.directives().hypnosis.available_effects
    assert drv.do("player", "choose_hypnosis_effect", {"effect": "kiss_sync"}).error_code == (
        "EFFECT_NOT_ALLOWED"
    )
    # Re-enable the kiss for this probe only (the once-per-match rule was verified above).
    m.hyp_kiss_used = False
    m.hyp_available = m._available_effects()
    assert drv.do("player", "choose_hypnosis_effect", {"effect": "kiss_sync"}).status == "ok"
    assert m.player.alcohol == m.player.max_alcohol - 1


def test_v12_mock_dare_stage_quota_and_active_kiss_bonus(tmp_path: Path) -> None:
    drv = _DirectiveDriver(tmp_path, hypnosis_success=True)
    game = drv.mock

    def peek() -> str:
        window_id = game.goddess_optional_window.window_id
        assert drv.do("goddess", "peek", {"window": "shuffle"}, decision_id=window_id).status == "ok"
        return window_id

    assert drv.do("goddess", "push_glass", {"glass_index": 0}, decision_id=peek()).status == "ok"

    game._start_round()
    game.player.alcohol = 10
    game.grant_hypnosis()
    assert drv.do("player", "play_hypnosis").status == "ok"
    assert drv.do("player", "choose_hypnosis_effect", {"effect": "kiss_sync"}).status == "ok"
    assert drv.directives().dare.bonus_uses_remaining == 1

    for stage in ("B", "C"):
        game._start_round()
        game.goddess.intoxication_stage = stage
        assert drv.directives().dare.uses_remaining == 1
        assert drv.do("goddess", "push_glass", {"glass_index": 0}, decision_id=peek()).status == "ok"
        dare = drv.directives().dare
        assert dare.uses_remaining == 0 and dare.bonus_uses_remaining == 1

    game._start_round()
    game.goddess.intoxication_stage = "B"
    offer = next(e for e in drv.legal("player") if e["tool"] == "offer_deal")
    assert offer["valid_deal_kinds"] == ["dialogue"]
    assert drv.do("player", "offer_deal", {"deal_kind": "dare", "price": 20}).error_code == "DARE_NOT_ALLOWED"
    window_id = peek()
    assert any(e["tool"] == "push_glass" for e in drv.legal("goddess"))
    assert drv.do("goddess", "push_glass", {"glass_index": 0}, decision_id=window_id).status == "ok"
    assert drv.directives().dare.bonus_uses_remaining == 0

    game._start_round()
    window_id = peek()
    assert all(e["tool"] != "push_glass" for e in drv.legal("goddess"))
    assert drv.do("goddess", "push_glass", {"glass_index": 0}, decision_id=window_id).error_code == "DARE_NOT_ALLOWED"


@pytest.mark.parametrize("pure_battle", [False, True])
def test_directives_goddess_modes(tmp_path: Path, pure_battle: bool, monkeypatch) -> None:
    from mcp_server.protocol import TrickCard

    drv = _DirectiveDriver(tmp_path, hypnosis_success=True, difficulty="hard")
    game = drv.mock
    game._pure_battle_difficulty = "hard"
    game.grant_hypnosis()
    game.goddess.max_alcohol = 252
    game.rule_change_cost = 101
    monkeypatch.setattr(game.rng, "random", lambda: 0.25)
    for mode in ("native", "chaos", "hell"):
        game.click_ui_settings(
            goddess_disabled=mode == "native", goddess_can_peek=mode == "hell", pure_battle_mode=pure_battle
        )
        game._start_round()
        glass = game.glasses[0]
        glass.abv_default = 5
        directives = drv.directives()
        assert directives.mode == mode
        assert directives.hypnosis.enabled == directives.deal_enabled == (mode != "native")
        assert directives.dare.enabled == (mode == "hell")
        assert bool(game.goddess_optional_window) == (mode == "hell")
        assert game._adjust_goddess_gain(glass, 5) == (5 if mode == "native" else 8)
        game.player.hand = [TrickCard(index=0, id="DA_SkillItemV2_0001", name="查验", rank=2,
                                      requires_target_glass=True)]
        assert drv.do("player", "play_trick_card", {"card_index": 0, "target_glass": 1}).status == "ok"
        assert game.glasses[1].known_by_player
        assert game.glasses[2].known_by_player == (mode != "hell")
        if mode == "native":
            assert drv.do("player", "play_hypnosis").error_code == "DIRECTIVES_DISABLED"
            assert drv.do("goddess", "say_dialogue").error_code == "TAKEOVER_PAUSED"
        else:
            offer = next(action for action in drv.legal("player") if action["tool"] == "offer_deal")
            # Dare offers stop once the player has played a card, whereas dialogue still works.
            assert offer["valid_deal_kinds"] == ["dialogue"]
            game.hyp_active_effect = {"effect": "force_glass", "position": glass.position}
            assert game._adjust_goddess_gain(glass, 100) == (75 if mode == "hell" else 100)

        game.player.coins = 200
        game._enter_goddess_propose_rule()
        chosen_id = game.goddess.rule_proposal_options[0].id
        for _ in range(2):
            if mode == "native":
                game._execute_native_fallback("goddess", reason="native_ai")
            else:
                assert drv.do("goddess", "propose_rule", {"rule_id": chosen_id}).status == "ok"
            if game.player.coins == 200:
                assert drv.do("player", "respond_rule_proposal", {"decision": "reroll"}).status == "ok"
        assert game.player.coins == (99 if mode == "native" else 159)
        game._enter_goddess_propose_rule()
        assert (chosen_id in {r.id for r in game.goddess.rule_proposal_options}) == (mode == "native")
        game.rule_selection_turn = False


def test_pukey_kiss_keeps_match_memory_and_consumes_odd_gain(tmp_path: Path, monkeypatch) -> None:
    from mcp_server.fog_of_war import project_directives
    from mcp_server.protocol import TrickCard

    drv = _DirectiveDriver(tmp_path, hypnosis_success=True)
    game = drv.mock
    game.grant_hypnosis()
    game.player.alcohol = 20
    assert drv.do("player", "play_hypnosis").status == "ok"
    assert drv.do("player", "choose_hypnosis_effect", {"effect": "kiss_sync"}).status == "ok"

    for roll, result, player_gain, goddess_gain in [(0.25, "success", 0, 5), (0.75, "split", 3, 2)]:
        game._start_round()
        game.player.hand = [
            TrickCard(index=0, id="DA_SkillItemV2_0009", name="呕吐之吻"),
            TrickCard(index=1, id="DA_SkillItemV2_0003", name="冷静"),
        ]
        monkeypatch.setattr(game.rng, "random", lambda: roll)
        game.glasses[0].effective_abv = 5
        game.glasses[1].effective_abv = 4
        before_player, before_goddess = game.player.alcohol, game.goddess.alcohol
        assert drv.do("player", "play_trick_card", {"card_index": 0}).status == "ok"
        assert drv.do("player", "select_glass", {"glass_index": 0}).status == "ok"
        assert drv.do("goddess", "select_glass", {"glass_index": 1}).status == "ok"
        assert game.player.alcohol == before_player + player_gain
        assert game.goddess.alcohol == before_goddess + goddess_gain + 4
        outcome = drv.events("pukey_kiss_adjusted")[-1]
        assert outcome == {
            "outcome": result, "player_gain": player_gain, "goddess_gain": goddess_gain,
            "raw_gain": 5, "deal_index": game.deal_index, "cheers_count": game.cheers_count,
        }
        game._after_draw()
        assert game.player.hand == []
        game.grant_hypnosis()
        goddess_view = project_directives(drv.directives(), "goddess")
        assert goddess_view["hypnosis"]["mod_hand"] == []
        assert goddess_view["hypnosis"]["pukey_kiss"]["last_outcome"] == outcome
        assert any("【本局吻过】" in line for line in drv.goddess_lines())

    game.click_ui_settings(goddess_disabled=True)
    assert not drv.directives().hypnosis.pukey_kiss.active
    assert drv.directives().hypnosis.pukey_kiss.last_outcome.outcome == "split"
    game._directives_on_match_end("match_ended")
    assert drv.directives().hypnosis.pukey_kiss.last_outcome is None


def test_v12_mock_chain_deal_forces_dare_and_refund(tmp_path: Path) -> None:
    """「交易逼敢留」: dare deal -> accept -> awaiting_push -> push_glass -> reverse lock;
    plus the refund path (Darling locks a glass before she pushes) and a dialogue deal."""
    drv = _DirectiveDriver(tmp_path)
    m = drv.mock
    offer = next(e for e in drv.legal("player") if e["tool"] == "offer_deal")
    assert offer["valid_deal_kinds"] == ["dialogue", "dare"]
    assert drv.do("player", "offer_deal", {"deal_kind": "dare", "price": 500}).error_code == (
        "INSUFFICIENT_COINS"
    )
    ack = drv.do("player", "offer_deal", {"deal_kind": "dare", "price": 50}, decision_id=None)
    assert ack.status == "ok", ack.message
    deal_id = ack.data["deal"]["deal_id"]
    assert drv.events("deal_offered")[-1]["kind"] == "dare"
    assert drv.do("player", "offer_deal", {"deal_kind": "dialogue", "price": 10, "text": "x"}).error_code == (
        "DEAL_NOT_ALLOWED"
    )  # 1 offer per deal
    assert any(e["tool"] == "respond_deal" for e in drv.legal("goddess"))
    assert drv.goddess_lines()[0].startswith("【吧台开价】")
    assert drv.do("goddess", "respond_deal", {"deal_id": "nope", "decision": "accept"}).error_code == (
        "DEAL_NOT_FOUND"
    )
    ack = drv.do("goddess", "respond_deal", {"deal_id": deal_id, "decision": "accept"}, decision_id=None)
    assert ack.status == "ok", ack.message
    d = drv.directives()
    assert m.player.coins == 150
    assert d.dare.status == "awaiting_push" and d.dare.awaiting_push and d.dare.uses_remaining == 0
    assert d.deals_accepted_this_match == 1
    lines = drv.goddess_lines()
    assert lines[0].startswith("【吧台交易成立】你收下了") and all("你被催眠了" not in ln for ln in lines)
    push = next(e for e in drv.legal("goddess") if e["tool"] == "push_glass")
    assert push["via_deal"] is True
    # No peek / shuffle-window requirement; decision_id is empty for a deal-triggered push.
    ack = drv.do("goddess", "push_glass", {"glass_index": 1}, decision_id=None)
    assert ack.status == "ok", ack.message
    assert drv.events("dare_pushed")[-1] == {"position": "center", "via_deal": True}
    assert drv.do("player", "select_glass", {"glass_index": 0}).status == "ok"
    assert drv.events("dare_resolved")[-1]["outcome"] == "forced"
    assert m.glasses[1].consumed and m.goddess.drink_history[-1]["position"] == "center"
    assert m.player.coins == 150  # carried through: no refund

    # Refund path: accepted dare deal, but Darling locks a glass before she pushes.
    drv2 = _DirectiveDriver(tmp_path / "refund")
    m2 = drv2.mock
    deal2 = drv2.do("player", "offer_deal", {"deal_kind": "dare", "price": 40}).data["deal"]["deal_id"]
    drv2.do("goddess", "respond_deal", {"deal_id": deal2, "decision": "accept"})
    assert m2.player.coins == 160
    assert drv2.do("player", "select_glass", {"glass_index": 0}).status == "ok"
    resolved = drv2.events("dare_resolved")[-1]
    assert resolved["outcome"] == "expired" and resolved["refund"] == 40
    d2 = drv2.directives()
    assert m2.player.coins == 200 and d2.dare.uses_remaining == 1 and d2.dare.status == "cancelled"
    assert d2.deals_accepted_this_match == 0  # refunded deals do not count

    # Dialogue deal with one counter-offer; the accepted line is a bargain, not hypnosis.
    drv3 = _DirectiveDriver(tmp_path / "dialogue")
    m3 = drv3.mock
    deal3 = drv3.do(
        "player", "offer_deal", {"deal_kind": "dialogue", "price": 20, "text": "「主人请喝」"}
    ).data["deal"]["deal_id"]
    assert drv3.do(
        "goddess", "respond_deal", {"deal_id": deal3, "decision": "counter", "counter_price": 20}
    ).error_code == "INVALID_PRICE"
    assert drv3.do(
        "goddess", "respond_deal", {"deal_id": deal3, "decision": "counter", "counter_price": 45}
    ).status == "ok"
    assert drv3.directives().pending_deal.state == "awaiting_player"
    assert drv3.do("player", "respond_deal_counter", {"deal_id": deal3, "accept": True}).status == "ok"
    assert m3.player.coins == 155
    entry = drv3.directives().active[0]
    assert entry.source == "deal" and entry.kind == "say_line" and entry.text == "主人请喝"
    lines3 = drv3.goddess_lines()
    assert len(lines3) == 1 and lines3[0].startswith("【吧台交易成立】")
    assert "说出『主人请喝』" in lines3[0] and "你被催眠了" not in lines3[0]


def test_v12_mock_no_drink_taunt_rage_and_free_rule_choice(tmp_path: Path) -> None:
    drv = _DirectiveDriver(tmp_path, hypnosis_success=True)
    m = drv.mock
    m.grant_hypnosis()
    m.player.alcohol = 10
    drv.do("player", "play_hypnosis")
    assert drv.do("player", "choose_hypnosis_effect", {"effect": "no_drink_taunt"}).status == "ok"
    d = drv.directives()
    assert d.hypnosis.rage_deals_remaining == 1 and d.forced_rule_proposal is None
    assert m.goddess.rule_gauge is not None and m.goddess.rule_gauge.value == m.goddess.rule_gauge.max
    assert drv.goddess_lines()[0].startswith("【酒瘾暴走】")
    assert m.phase == "player_select_glass"
    assert [e["tool"] for e in drv.legal("player")] == ["select_glass"]
    coins_before = m.player.coins
    before = m.goddess.alcohol
    assert drv.do("player", "select_glass", {"glass_index": 0}).status == "ok"
    assert m.goddess.alcohol == before and not m.goddess.drink_history
    assert m.cheers_count == 1
    assert m.player.coins == coins_before + 200
    assert drv.events("no_drink_taunt_reward")[-1] == {"coins": 200}
    assert m.phase == "goddess_propose_rule"
    chosen = next(o.id for o in m.goddess.rule_proposal_options if o.id != "DA_FamSkillItem_0008")
    assert drv.do("goddess", "propose_rule", {"rule_id": chosen}).status == "ok"
    assert drv.directives().forced_rule_proposal is None


@pytest.mark.asyncio
async def test_hypnosis_hand_discard_and_dialogue_cast_over_mcp(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc_hypnosis"
    cfg = _make_config(ipc_dir, tmp_path, _find_free_port())
    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(hypnosis_success=True))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess,
            ):
                await player.call_tool("get_state", {})
                await goddess.call_tool("get_state", {})
                await _wait_until(
                    lambda: all(mock.is_seat_actively_controlled_by_mcp(seat)
                                for seat in ("player", "goddess"))
                )

                assert mock.grant_hypnosis()
                mock.enter_hand_overflow(_OVERFLOW_HAND, hand_limit=len(_OVERFLOW_HAND))
                turn = _tool_result_json(await player.call_tool("wait_for_turn", {"timeout_seconds": 3.0}))
                hand = turn["state"]["player"]["hand"]
                extra_index = len(_OVERFLOW_HAND)
                assert (hand[-1]["id"], hand[-1]["index"]) == ("MOD_HYPNOSIS", extra_index)
                assert turn["state"]["player"]["discard_required"] == 1
                assert extra_index in turn["legal_actions"][0]["valid_card_indices"]
                goddess_state = _tool_result_json(await goddess.call_tool("get_state", {}))["state"]
                assert goddess_state["player"]["hand_count"] == len(hand)
                assert "hand" not in goddess_state["player"]
                assert goddess_state["directives"]["hypnosis"]["mod_hand"] == []

                coins_before = mock.player.coins
                result = _tool_result_json(await player.call_tool("discard_cards", {"card_indices": [extra_index]}))
                assert result["ok"] and not mock.mod_hand
                assert mock.player.coins == coins_before

                assert mock.grant_hypnosis()
                mock.player.alcohol = 10
                await _wait_until(
                    lambda: _app.state.bridge.latest_snapshot is not None
                    and _app.state.bridge.latest_snapshot.player.alcohol == 10
                )
                index_error = _tool_result_json(
                    await player.call_tool("play_trick_card", {"card_index": extra_index})
                )
                assert index_error["error_code"] == "INVALID_CARD_INDEX"
                invalid = _tool_result_json(await player.call_tool("play_hypnosis", {"text": "喵" * 41}))
                assert invalid["error_code"] == "EFFECT_NOT_ALLOWED" and mock.mod_hand

                text_to_say = "说「慢  一点」"
                result = _tool_result_json(await player.call_tool("play_hypnosis", {"text": text_to_say}))
                assert result["ok"] and result["hypnosis_result"]["success"]
                assert result["next_turn"]["state"]["game"]["phase"] == "player_turn"
                assert not result["directives"]["hypnosis"]["pending_effect_choice"]
                assert not mock.mod_hand
                assert mock.dialogue_log[-1]["text"] == text_to_say
                assert result["directives"]["active"][0]["text"] == "慢  一点"
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_v12_deal_offered_wakes_goddess_over_mcp(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc_deal"
    port = _find_free_port()
    cfg = _make_config(ipc_dir, tmp_path, port)
    mock = MockLuaGameBridge(
        ipc_dir, options=MockGameOptions(starting_coins=200, hypnosis_success=True)
    )
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
            ):
                await player_sess.call_tool("get_state", {})
                await goddess_sess.call_tool("get_state", {})
                await _wait_until(
                    lambda: mock._seat_claimed["goddess"] and mock._seat_claimed["player"],
                    timeout=5.0,
                )
                await _wait_until(lambda: mock.decision_id is not None)

                # Server-side validation errors (no Lua round trip needed).
                bad = _tool_result_json(
                    await player_sess.call_tool(
                        "offer_deal", {"deal_kind": "glass", "price": 30}
                    )
                )
                assert bad["error_code"] == "DEAL_NOT_ALLOWED"
                bad = _tool_result_json(
                    await player_sess.call_tool(
                        "offer_deal", {"deal_kind": "dialogue", "price": 5, "text": "hi"}
                    )
                )
                assert bad["error_code"] == "INVALID_PRICE"
                bad = _tool_result_json(
                    await player_sess.call_tool("choose_hypnosis_effect", {"effect": "kiss_sync"})
                )
                assert bad["error_code"] == "HYPNOSIS_NO_PENDING_CHOICE"
                bad = _tool_result_json(
                    await player_sess.call_tool("play_hypnosis", {"wait_next": False})
                )
                assert bad["error_code"] == "HYPNOSIS_NOT_PLAYABLE"

                offered = _tool_result_json(
                    await player_sess.call_tool(
                        "offer_deal",
                        {
                            "deal_kind": "dialogue",
                            "price": 30,
                            "text": "「叫我主人」",
                            "wait_response": False,
                        },
                    )
                )
                assert offered["ok"] is True, offered
                woke = _tool_result_json(
                    await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 5})
                )
                assert woke["status"] == "deal_offered"
                assert woke["decision_type"] == "respond_deal"
                deal = woke["state"]["directives"]["pending_deal"]
                assert deal["kind"] == "dialogue" and deal["price"] == 30
                assert "【吧台开价】" in woke["brief"]
                assert any(e["tool"] == "respond_deal" for e in woke["legal_actions"])

                low = _tool_result_json(
                    await goddess_sess.call_tool(
                        "respond_deal",
                        {"deal_id": deal["deal_id"], "decision": "counter", "counter_price": 30},
                    )
                )
                assert low["error_code"] == "INVALID_PRICE"
                countered = _tool_result_json(
                    await goddess_sess.call_tool(
                        "respond_deal",
                        {"deal_id": deal["deal_id"], "decision": "counter", "counter_price": 60},
                    )
                )
                assert countered["ok"] is True, countered
                done = _tool_result_json(
                    await player_sess.call_tool(
                        "respond_deal_counter",
                        {"deal_id": deal["deal_id"], "accept": True, "wait_timeout_seconds": 5},
                    )
                )
                assert done["ok"] is True, done
                assert done["deal_outcome"]["state"] == "accepted"
                await _wait_until(lambda: mock.player.coins == 140)

                from mcp_server.fog_of_war import goddess_directive_lines

                g_state = _tool_result_json(await goddess_sess.call_tool("get_state", {}))
                g_dir = (g_state.get("state") or g_state)["directives"]
                assert g_dir["accepted_deals"][0]["price"] == 60
                assert g_dir["active"][0]["source"] == "deal"
                g_lines = goddess_directive_lines(g_dir)
                assert g_lines[0].startswith("【吧台交易成立】你收下了 60 硬币")
                assert all("你被催眠了" not in ln for ln in g_lines)
    finally:
        await mock.stop()


@pytest.mark.asyncio
async def test_v12_dare_deal_wakes_goddess_to_push_glass_over_mcp(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc_dare_deal"
    port = _find_free_port()
    cfg = _make_config(ipc_dir, tmp_path, port, goddess_can_peek=True)
    mock = MockLuaGameBridge(ipc_dir, options=MockGameOptions(starting_coins=200))
    await mock.start()
    try:
        async with _running_http_server(cfg) as (base_url, _app):
            async with (
                _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
                _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
            ):
                await player_sess.call_tool("get_state", {})
                await goddess_sess.call_tool("get_state", {})
                await _wait_until(
                    lambda: mock._seat_claimed["goddess"]
                    and mock._seat_claimed["player"]
                    and mock._goddess_can_peek,
                    timeout=5.0,
                )
                # Fresh deal so the Hell Mode shuffle window and dare are live for the MCP Goddess.
                mock._start_round()
                await _wait_until(lambda: mock.directive_log is not None)

                offered = _tool_result_json(
                    await player_sess.call_tool(
                        "offer_deal", {"deal_kind": "dare", "price": 50, "wait_response": False}
                    )
                )
                assert offered["ok"] is True, offered
                deal_id = None
                for _ in range(4):
                    woke = _tool_result_json(
                        await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 5})
                    )
                    if woke["status"] == "deal_offered":
                        deal_id = woke["state"]["directives"]["pending_deal"]["deal_id"]
                        break
                    # Shuffle-window wake: the pending deal is surfaced there too.
                    entry = next(
                        (e for e in woke.get("legal_actions", []) if e.get("tool") == "respond_deal"),
                        None,
                    )
                    if entry is not None:
                        deal_id = entry["deal_id"]
                        break
                assert deal_id is not None
                accepted = _tool_result_json(
                    await goddess_sess.call_tool(
                        "respond_deal", {"deal_id": deal_id, "decision": "accept"}
                    )
                )
                assert accepted["ok"] is True, accepted
                await _wait_until(lambda: mock.dare_status == "awaiting_push")
                woke = _tool_result_json(
                    await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 5})
                )
                # Either the dedicated wake, or the still-open shuffle window listing push_glass.
                assert woke["status"] == "dare_push_requested" or (
                    woke.get("decision_type") == "goddess_shuffle_window"
                ), woke.get("status")
                push = next(e for e in woke["legal_actions"] if e["tool"] == "push_glass")
                assert push["via_deal"] is True
                assert "【吧台交易成立】你收下了 50 硬币" in woke["brief"]
                pushed = _tool_result_json(
                    await goddess_sess.call_tool(
                        "push_glass", {"glass_index": 2, "dialogue": "敢不敢", "wait_next": False}
                    )
                )
                assert pushed["ok"] is True, pushed
                await _wait_until(lambda: mock.dare_status == "active")
                assert mock.dare_via_deal is True and mock.dare_position == "right"
                push_cmd = next(
                    c["cmd"] for c in reversed(mock.command_log) if c["cmd"]["action"] == "push_glass"
                )
                assert push_cmd["decision_id"] is None
                assert push_cmd["params"] == {"glass_index": 2}
    finally:
        await mock.stop()
