"""Wire suite: the REAL Lua bridge talks to the REAL Python MCP server over the file IPC.

Everything else in this repo tests one half at a time (Lua against a fake UE world, Python against the
Python `MockLuaGameBridge`). This suite closes the seam: `state_reader` / `ipc` / `action_executor` run in
a Lua 5.4 VM on a fake UE world and are ticked exactly like Scripts/main.lua, the server
(`mcp_server.app`) polls the very `state_*.json` files the Lua writes, and two MCP clients play the
directive flows through real Streamable HTTP:

    催眠 -> 吻我 · 吧台交易(台词) -> 还价 -> 成交 -> 台词履约 · 交易逼敢留 -> 推杯 ·
    洗牌窗 peek -> 敢留 -> 反锁 · 这回合你先选 (她先亮杯 -> 玩家拿剩杯) ·
    不许偷看 -> 本桌禁看 · 你别喝了 -> 填满梵诡槽 -> 自主提案

verify_offline.py runs this suite with the dev extra installed. Standalone:

    uv run --locked --extra dev python ue4ss_mod/TipsyGoddessMCP/verify_directives_wire.py
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import logging
import queue
import socket
import sys
import tempfile
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

MOD_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = MOD_DIR / "Scripts"
REPO_ROOT = MOD_DIR.parent.parent

for _p in (str(REPO_ROOT), str(MOD_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from verify_directives_integration import LUA_FAKE_WORLD, build_world  # noqa: E402
from mcp_server.protocol import CommandAck, Seat  # noqa: E402

# The "native game" side of the fake world + the Scripts/main.lua game-thread tick (steps 2-6).
LUA_GAME = r"""
function(w)
    local ipc, ex, reader = w.ipc, w.ex, w.reader
    local W, main_game = w.W, w.main_game
    local g1, g2, g3, player = w.g1, w.g2, w.g3, w.player
    local log_tail = {}

    local G = { ticks = 0 }

    -- settings page: Player AI on, Goddess in Hell Mode (seat unpaused + goddess_can_peek)
    function G.settings_on()
        if ipc:is_seat_paused("player") then
            ipc:toggle_seat_pause("player")
        end
        if ipc:get_goddess_mode() ~= "hell" then
            ipc:cycle_goddess_mode()
        end
        ex.was_in_match = true
    end

    -- Scripts/main.lua run_game_thread_tick steps 2-6 (UI tick and the Pure Battle sweeper are not in scope)
    function G.tick()
        ex:tick_deferred()
        ipc:poll_control()
        ipc:enforce_lease_timeouts()
        ipc:drain_commands(function(seat, cmd) ex:handle_command(seat, cmd) end)
        local runtime_ctx = ex:get_runtime_context()
        runtime_ctx.pure_battle_mode = ipc:is_pure_battle_mode()
        runtime_ctx.fast_forward = ipc:is_fast_forward()
        local snapshot_body, fingerprint, handles = reader:read_snapshot(runtime_ctx, ipc.omniscient)
        ex:update_latest_state(snapshot_body, handles)
        if ipc:should_emit(fingerprint) then
            ipc:emit_state(snapshot_body, fingerprint)
        end
        G.ticks = G.ticks + 1
    end

    -- ---- native game events (what the UE ability hooks would do) -------------------------------
    function G.new_deal(phase)
        ex:reset_turn_peek_state()
        ex.active_abilities.select_trick_card = (phase == nil or phase == "player_turn")
            and { IsValid = w.valid, bIsActive = true, ["On Battle Start"] = function(self) self.bIsActive = false end } or nil
        ex.active_abilities.select_glass_player = nil
        ex.active_abilities.select_glass_bartender = nil
        ex.active_trick_target_ability = nil
        require("player_glass").reset(ex)
        g1.SelectedBy, g2.SelectedBy, g3.SelectedBy = nil, nil, nil
        main_game.FamRuleGauge = 1
        ex:on_new_deal()
        w.p_status.AlcoholCurrent, w.g_status.AlcoholCurrent, w.g_status.AlcoholState = 20, 60, 1
        ex.directives:on_goddess_stage_changed("B")
        ex:set_phase(phase or "player_turn", { force_new_decision = true })
    end

    -- Real player input and the optional Goddess decision overlap by default.
    function G.open_shuffle_window()
        ex:set_phase("round_settlement", { force_new_decision = true })
        ex:publish_after_shuffle(function() ex:publish_player_input("player_turn") end)
    end

    function G.expire_offer()
        ex.directives:tick(ex.directives:pending_deal().deadline_at)
        ex:flush_directive_events()
    end

    function G.match_end()
        ex.goddess_optional_window = nil
        ex:on_match_ended("scenario")
    end

    function G.set_phase(phase)
        ex:set_phase(phase, { force_new_decision = true })
    end

    -- the Player locks a glass (ABCS_Glass:Select hook)
    function G.player_select(index)
        local g = ({ g1, g2, g3 })[index + 1]
        ex.player_glass_locked = false
        ex:on_player_glass_select(g, { v = player, set = function() end }, main_game)
        g:Select(player)
    end

    function G.grant_card() return ex.directives:grant_hypnosis("drink") == true end
    function G.set_rng(v) W.rng = v end
    function G.simulate_presentation(on) w.UI.simulate_presentation = on end
    function G.presentation() return w.UI.presentation end
    function G.finish_presentation()
        if w.UI.presentation == "kiss" then
            w.UI.kiss_done(true)
            ex:finish_kiss_settlement()
        end
        w.UI.presentation = nil
    end
    -- no bought / hypnosis line is still waiting on her
    function G.lines_fulfilled() return ex.directives:pending_forced_line() == nil end

    function G.state()
        return {
            coins = W.coins, p = w.p_status.AlcoholCurrent, g = w.g_status.AlcoholCurrent,
            gauge = main_game.FamRuleGauge, phase = ex.phase, active_seat = ex.active_seat,
            window = ex.goddess_optional_window ~= nil and ex.goddess_optional_window.open == true,
            dare = ex.directives.dare.status, dare_pos = ex.directives.dare.position,
            last_line = w.UI.dialogue[#w.UI.dialogue],
            goddess_first = ex.directives.active_effect and ex.directives.active_effect.stage or nil,
            buffered_goddess_glass = ({ [g1] = 0, [g2] = 1, [g3] = 2 })[ex.buffered_goddess_glass],
            player_active = ipc:is_seat_mcp_active("player"), goddess_active = ipc:is_seat_mcp_active("goddess"),
        }
    end

    function G.log_tail() return table.concat(log_tail, "\n") end
    _G.print = function(...)
        local parts = {}
        for i = 1, select("#", ...) do parts[#parts + 1] = tostring(select(i, ...)) end
        log_tail[#log_tail + 1] = table.concat(parts, " ")
        if #log_tail > 400 then table.remove(log_tail, 1) end
    end
    return G
end
"""


def _build_lua_game(ipc_dir: str):
    from lupa.lua54 import LuaRuntime

    lua = LuaRuntime(unpack_returned_tuples=True)
    lua.execute(f'package.path = "{SCRIPTS_DIR.as_posix()}/?.lua;" .. package.path')
    lua.execute("_G.TIPSY_MCP_NO_AUTOSTART = true")
    world = build_world(lua, ipc_dir)
    return world, lua.eval(LUA_GAME)(world)


class LuaGame:
    """The Lua bridge + fake game world, driven from one dedicated thread (lupa runtimes are single-threaded)."""

    def __init__(self, ipc_dir: str) -> None:
        self._ipc_dir = ipc_dir
        self._queue: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._g: Any = None
        self._thread = threading.Thread(target=self._run, name="lua-bridge", daemon=True)

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(timeout=30)
        if self._error is not None:
            raise RuntimeError(f"Lua bridge failed to start: {self._error}") from self._error

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def call(self, name: str, *args: Any, timeout: float = 15.0) -> Any:
        """Run G[name](*args) on the Lua thread between two ticks and return its (converted) result."""
        fut: concurrent.futures.Future = concurrent.futures.Future()

        def job() -> None:
            try:
                fut.set_result(_to_py(getattr(self._g, name)(*args)))
            except BaseException as exc:  # surfaced to the caller
                fut.set_exception(exc)

        self._queue.put(job)
        return fut.result(timeout=timeout)

    def _run(self) -> None:
        try:
            _, self._g = _build_lua_game(self._ipc_dir)
        except BaseException as exc:
            self._error = exc
            self._ready.set()
            return
        self._ready.set()
        while not self._stop.is_set():
            try:
                self._queue.get(timeout=0.02)()
            except queue.Empty:
                pass
            except BaseException as exc:  # a job that failed outside its own try (should not happen)
                self._error = exc
            self._g.tick()


def _to_py(value: Any) -> Any:
    if not hasattr(value, "items"):
        return value
    items = list(value.items())
    if items and all(isinstance(k, (int, float)) for k, _ in items) and len(items) == max(int(k) for k, _ in items):
        return [_to_py(v) for _, v in items]
    return {str(k): _to_py(v) for k, v in items}


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _tool_json(result: Any) -> dict[str, Any]:
    if getattr(result, "structuredContent", None) is not None:
        return dict(result.structuredContent)
    for item in result.content:
        text = getattr(item, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"Empty tool result: {result!r}")


async def _wait_until(predicate, *, timeout: float, errors: list[str], label: str) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.03)
    errors.append(f"timed out waiting for: {label}")


@contextlib.asynccontextmanager
async def _running_http_server(config: Any) -> AsyncIterator[str]:
    import uvicorn

    from mcp_server.app import create_app

    server = uvicorn.Server(uvicorn.Config(create_app(config), host=config.server.host, port=config.server.port,
                                             log_level="warning"))
    task = asyncio.create_task(server.serve())
    base_url = f"http://{config.server.host}:{config.server.port}"
    import httpx

    async with httpx.AsyncClient() as client:
        for _ in range(200):
            try:
                if (await client.get(f"{base_url}/health", timeout=0.5)).status_code == 200:
                    break
            except Exception:
                await asyncio.sleep(0.05)
        else:
            server.should_exit = True
            await task
            raise RuntimeError("MCP HTTP server failed to start")
    try:
        yield base_url
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5.0)


@contextlib.asynccontextmanager
async def _connect_mcp_http(url: str) -> AsyncIterator[Any]:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with streamable_http_client(url) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            yield session


def _make_config(ipc_dir: Path, data_dir: Path, port: int):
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

    return AppConfig(
        server=ServerSection(host="127.0.0.1", port=port, data_dir=str(data_dir)),
        ipc=IPCSection(dir=str(ipc_dir), poll_interval_seconds=0.015, heartbeat_interval_seconds=0.5,
                       seat_lease_ttl_seconds=4.0, command_ack_timeout_seconds=3.0, retain_state_files=15),
        turn=TurnSection(timeout_seconds=90.0, default_wait_seconds=6.0),
        game=GameSection(pure_battle_mode=False, fast_forward=False),
        goddess=GoddessSection(can_peek=True, shuffle_window_hold_seconds=0.0),
        info=InfoSection(public_history=True),
        voice=VoiceSection(enabled=False),
        logging=LoggingSection(match_log_dir=""),
        debug=DebugSection(omniscient=False),
    )


async def _state(session: Any) -> dict[str, Any]:
    return _tool_json(await session.call_tool("get_state", {}))


def _tools(state: dict[str, Any]) -> dict[str, Any]:
    """{tool: entry} of the projected legal actions in a tool result."""
    out: dict[str, Any] = {}
    for entry in state.get("legal_actions") or []:
        if isinstance(entry, dict) and entry.get("tool"):
            out[entry["tool"]] = entry
    return out


async def command_publication_scenario(ipc_dir: Path) -> list[str]:
    """Step the Lua tick and Python poll explicitly while injecting file write failures."""
    from mcp_server import ipc_bridge

    errors: list[str] = []
    ipc_dir.mkdir()
    world, game = _build_lua_game(ipc_dir.as_posix())
    config = _make_config(ipc_dir, REPO_ROOT / "data", 0)
    bridge = ipc_bridge.IPCBridge(config)
    await bridge.claim_seat("player", "publication-player")
    await bridge.claim_seat("goddess", "publication-goddess")
    game.settings_on()
    game.tick()
    await bridge._scan_state_files()

    async def send(seat: Seat, line: str) -> CommandAck | None:
        return await bridge._dispatch_command(
            seat=seat, action="say_dialogue", decision_id=None, params={"text": line},
            dialogue=None, await_ack=True,
        )

    async def check_round_trip(seat: Seat, line: str, seq: int) -> None:
        task = asyncio.create_task(send(seat, line))
        await asyncio.sleep(0)  # send publishes before suspending to wait for the Lua ACK
        game.tick()
        await bridge._scan_state_files()
        ack = await task
        if (ack is None or ack.status != "ok" or ack.seat != seat or ack.seq != seq
                or ack.cmd_id != f"cmd_{bridge.server_session_id}_{seat}_{seq}"):
            errors.append(f"{line}: expected a successful ACK for {seat} command {seq}, got {ack}")

    write_error = PermissionError("injected command write failure")
    with patch.object(ipc_bridge, "_atomic_write_json", side_effect=write_error):
        try:
            await send("player", "unpublished")
        except PermissionError as exc:
            if exc is not write_error:
                errors.append(f"expected the original command write error, got {exc}")
        else:
            errors.append("command write error did not reach the caller")
    if list(ipc_dir.glob("cmd_*.json")):
        errors.append("the failed write should leave no published command")

    atomic_write_json = ipc_bridge._atomic_write_json

    def fail_control_write(path: Path, payload: dict[str, Any]) -> None:
        if path.name == "control.json":
            raise PermissionError("injected control write failure")
        atomic_write_json(path, payload)

    control_path = ipc_dir / "control.json"
    previous_control = control_path.read_bytes()
    with patch.object(ipc_bridge, "_atomic_write_json", fail_control_write):
        await check_round_trip("goddess", "control write failed", 1)
    if control_path.read_bytes() != previous_control:
        errors.append("the control hint changed despite the injected control write failure")
    await check_round_trip("goddess", "after control write failure", 2)
    await check_round_trip("player", "after command write failure", 1)

    ack_timeout = config.ipc.command_ack_timeout_seconds
    config.ipc.command_ack_timeout_seconds = 0.01
    timed_out = await send("player", "late ACK")  # Lua has not ticked since publication
    config.ipc.command_ack_timeout_seconds = ack_timeout
    if timed_out is None or timed_out.error_code != "COMMAND_ACK_TIMEOUT" or timed_out.seq != 2:
        errors.append(f"expected command 2 to time out waiting for its ACK, got {timed_out}")
    await check_round_trip("player", "after ACK timeout", 3)
    game.tick()  # a second drain must not repeat any of the published commands
    lines = list(world.UI.dialogue.values())
    if lines != ["goddess:control write failed", "goddess:after control write failure",
                 "player:after command write failure", "player:late ACK", "player:after ACK timeout"]:
        errors.append(f"expected each published command to execute once in order, got {lines}")
    return errors


async def wire_scenario(game: LuaGame, tmp_dir: Path) -> list[str]:
    errors: list[str] = []

    def check(cond: Any, label: str) -> bool:
        if not cond:
            errors.append(label)
        return bool(cond)

    def say(label: str) -> str:
        return f"{label} | lua={json.dumps(game.call('state'), ensure_ascii=False)}"

    ipc_dir = tmp_dir / "ipc"
    ipc_dir.mkdir()
    port = _find_free_port()
    config = _make_config(ipc_dir, REPO_ROOT / "data", port)

    async with _running_http_server(config) as base_url:
        async with (
            _connect_mcp_http(f"{base_url}/mcp/player") as player_sess,
            _connect_mcp_http(f"{base_url}/mcp/goddess") as goddess_sess,
        ):
            await player_sess.call_tool("get_state", {})
            await goddess_sess.call_tool("get_state", {})
            game.call("settings_on")

            # ---------------------------------------------------------------- 0. both seats live over the wire
            await _wait_until(
                lambda: game.call("state")["player_active"] and game.call("state")["goddess_active"],
                timeout=8, errors=errors, label="both seats claimed + leases active on the Lua side",
            )
            game.call("new_deal", "player_turn")
            turn = _tool_json(await player_sess.call_tool("wait_for_turn", {"timeout_seconds": 6}))
            check(turn.get("status") == "your_turn" and turn.get("decision_type") == "player_turn_action",
                  f"player wait_for_turn: {turn.get('status')} / {turn.get('decision_type')} {turn.get('message', '')}")
            ptools = _tools(turn)
            check("offer_deal" in ptools and "play_hypnosis" not in ptools,
                  f"player_turn advertises offer_deal and no play_hypnosis without a card; got {sorted(ptools)}")
            directives = (turn.get("state") or turn)["directives"]
            check(directives["enabled"] is True and directives["goddess_is_mcp"] is True,
                  f"directives block over the wire: {directives}")

            # Chat consumes one card and binds the line without opening a selection or ending the hand.
            game.call("set_rng", 0.0)
            game.call("grant_card")
            line = "我是一个猫娘，我只会喵喵喵。"
            res = _tool_json(await player_sess.call_tool("play_hypnosis", {"text": f"「{line}」", "wait_next": False}))
            st = await _state(player_sess)
            chat_hyp = st["state"]["directives"]["hypnosis"]
            check(res.get("ok") and chat_hyp["mod_hand_count"] == 0 and not chat_hyp["pending_effect_choice"]
                  and chat_hyp["active_effect"]["effect"] == "dialogue_only"
                  and st["state"]["game"]["phase"] == "player_turn" and "choose_hypnosis_effect" not in _tools(st),
                  f"chat cast stays in the hand and skips the panel: {chat_hyp}")
            await goddess_sess.call_tool("say_dialogue", {"text": line, "wait_next": False})
            game.call("player_select", 0)
            game.call("set_phase", "goddess_turn")
            woke = _tool_json(await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 6}))
            brief = woke.get("brief", "")
            check("【催眠余韵】" in brief and line in brief and "必须说出" not in brief,
                  f"the suggestion survives delivery without repeating the line: {brief}")
            check(_tools(woke).get("select_glass", {}).get("valid_glass_indices") == [1, 2],
                  f"the role leaves both remaining glasses legal: {_tools(woke)}")
            game.call("new_deal", "player_turn")
            check(line not in (await _state(goddess_sess))["brief"], "the suggestion ends on the new deal")

            # ---------------------------------------------------------------- 1. 催眠 -> 吻我
            check(game.call("set_rng", 0.0) is None and game.call("grant_card") is True, "card granted")
            st = await _state(player_sess)
            hyp = st["state"]["directives"]["hypnosis"]
            check(hyp["mod_hand_count"] == 1 and hyp["mod_hand"][0]["playable"] is True,
                  f"the Player sees a playable card: {hyp}")
            game.call("simulate_presentation", True)
            rolling = asyncio.create_task(player_sess.call_tool("play_hypnosis", {"wait_next": True}))
            await _wait_until(lambda: game.call("presentation") == "roll", timeout=4, errors=errors,
                              label="hypnosis roll presentation is active")
            st = await _state(player_sess)
            check(st["state"]["game"]["phase"] == "round_settlement" and not _tools(st) and not rolling.done(),
                  "a successful roll withholds both the choice and the wait_next response while presenting")
            game.call("finish_presentation")
            res = _tool_json(await rolling)
            check(res.get("ok") is True and res.get("hypnosis_result", {}).get("success") is True,
                  f"play_hypnosis ok + success: {res.get('error_code')} {res.get('message', '')}")
            check(res.get("hypnosis_result", {}).get("chance") == 0.55, f"stage B after successful chat cast drops to 55%: {res.get('hypnosis_result')}")
            st = await _state(player_sess)
            ptools = _tools(st)
            check(st["state"]["directives"]["hypnosis"]["pending_effect_choice"] is True
                  and set(ptools) == {"choose_hypnosis_effect"} and len(ptools["choose_hypnosis_effect"]["valid_effects"]) == 4,
                  f"pending choice leaves only the four-choice: {sorted(ptools)}")
            kissing = asyncio.create_task(player_sess.call_tool(
                "choose_hypnosis_effect", {"effect": "kiss_sync", "wait_next": True}))
            await _wait_until(lambda: game.call("presentation") == "kiss", timeout=4, errors=errors,
                              label="kiss presentation is active")
            st = await _state(player_sess)
            check(st["state"]["game"]["phase"] == "round_settlement" and not _tools(st) and not kissing.done(),
                  "the kiss withholds the next gameplay decision while presenting")
            check(game.call("state")["p"] == 20, "alcohol does not rise behind the movie")
            game.call("finish_presentation")
            w = game.call("state")
            await _wait_until(lambda: game.call("state")["phase"] == "round_settlement", timeout=3,
                              errors=errors, label="kiss goes straight to settlement")
            game.call("new_deal", "player_turn")
            res = _tool_json(await kissing)
            check(res.get("ok") is True and res.get("next_turn", {}).get("status") == "your_turn",
                  "wait_next resumes on a new table after the kiss")
            game.call("simulate_presentation", False)
            check(w["p"] == 56 and w["g"] == 60, f"kiss_sync lands in the game world (p=56, g=60): {say('kiss_sync')}")

            # An unread event for an expired offer must not ask the Goddess to answer it.
            game.call("new_deal", "player_turn")
            expired = _tool_json(await player_sess.call_tool(
                "offer_deal", {"deal_kind": "dialogue", "price": 10, "text": "晚安", "wait_response": False}))
            check(expired.get("ok"), "offer before expiry")
            game.call("expire_offer")
            # Wait for the expiry snapshot on the player side, leaving the Goddess's events unread.
            async with asyncio.timeout(2):
                while (await _state(player_sess))["state"]["directives"]["pending_deal"] is not None:
                    await asyncio.sleep(0.02)
            late = _tool_json(await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 0.2}))
            check(late.get("status") == "timeout", "expired offers do not wake from unread events")

            # Reproduce the Hell hand phase: peek, close the window, then offer while pass_window waits.
            async def pass_after_peek() -> asyncio.Task:
                game.call("new_deal", None)
                game.call("open_shuffle_window")
                window = _tool_json(await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 3}))
                check("peek" in _tools(window), "peek available before negotiation")
                peek = _tool_json(await goddess_sess.call_tool("peek", {"wait_next": False}))
                check(peek.get("ok"), "peek before negotiation")
                passing = asyncio.create_task(goddess_sess.call_tool(
                    "pass_window", {"wait_next": True, "wait_timeout_seconds": 3}))
                await _wait_until(lambda: not game.call("state")["window"], timeout=2,
                                  errors=errors, label="player may offer after pass_window")
                return passing

            # ---------------------------------------------------------------- 2. 台词交易 -> 还价 -> 成交 -> 履约
            passing = await pass_after_peek()
            offering = asyncio.create_task(player_sess.call_tool(
                "offer_deal", {"deal_kind": "dialogue", "price": 20, "text": "「叫我主人」",
                               "wait_response": True, "wait_timeout_seconds": 8}))
            nested = _tool_json(await passing)["next_turn"]
            check(nested.get("status") == "deal_offered", "pass_window wakes for a dialogue offer")
            # A client may miss the nested response and resume with a standalone wait.
            woke = _tool_json(await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 0.5}))
            check(woke.get("status") == "deal_offered" and "【吧台开价】" in woke.get("brief", ""),
                  f"deal_offered wakes the Goddess: {woke.get('status')} {woke.get('message', '')}")
            deal = woke["state"]["directives"]["pending_deal"]
            check(woke["deal"]["deal_id"] == nested["deal"]["deal_id"]
                  and woke["deal"]["deadline_at"] == nested["deal"]["deadline_at"],
                  "re-reading a deal preserves its ID and deadline")
            check(deal["kind"] == "dialogue" and deal["price"] == 20 and deal["mode"] == "exact",
                  f"pending deal on the Goddess side: {deal}")
            res = _tool_json(await goddess_sess.call_tool(
                "respond_deal", {"deal_id": deal["deal_id"], "decision": "counter", "counter_price": 50}))
            check(res.get("ok") is True, f"counter: {res.get('error_code')} {res.get('message', '')}")
            outcome = _tool_json(await offering)
            check(outcome.get("ok") is True and outcome.get("deal_outcome", {}).get("state") == "countered"
                  and outcome["deal_outcome"].get("awaiting_player_response") is True,
                  f"offer_deal(wait_response) returns the counter: {outcome.get('deal_outcome')}")
            check(game.call("state")["coins"] == 100, say("nothing is paid before acceptance"))
            res = _tool_json(await player_sess.call_tool(
                "respond_deal_counter", {"deal_id": deal["deal_id"], "accept": True,
                                         "wait_response": True, "wait_timeout_seconds": 6}))
            check(res.get("ok") is True and res.get("deal_outcome", {}).get("state") == "accepted",
                  f"counter accepted: {res.get('error_code')} {res.get('deal_outcome')}")
            check(game.call("state")["coins"] == 50, say("the accepted counter price is deducted (100 -> 50)"))
            gst = await _state(goddess_sess)
            check("【吧台交易成立】你收下了 50 硬币" in gst.get("brief", "")
                  and "你被催眠了" not in gst.get("brief", ""),
                  f"Goddess brief separates the deal from hypnosis: {gst.get('brief', '')[:200]}")
            res = _tool_json(await goddess_sess.call_tool(
                "say_dialogue", {"text": "今晚……叫我主人。", "wait_next": False}))
            check(res.get("ok") is True, f"she says the bought line: {res.get('error_code')} {res.get('message', '')}")
            await _wait_until(lambda: game.call("lines_fulfilled"), timeout=4, errors=errors,
                              label="the bought exact line is fulfilled by her say_dialogue")

            # ---------------------------------------------------------------- 3. 交易逼敢留 -> 她推杯
            passing = await pass_after_peek()
            coins_before = game.call("state")["coins"]
            res = _tool_json(await player_sess.call_tool(
                "offer_deal", {"deal_kind": "dare", "price": 25, "wait_response": False}))
            check(res.get("ok") is True, f"dare offer: {res.get('error_code')} {res.get('message', '')}")
            nested = _tool_json(await passing)["next_turn"]
            check(nested.get("status") == "deal_offered", "pass_window wakes for a dare offer")
            woke = _tool_json(await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 0.5}))
            check(woke.get("status") == "deal_offered", f"dare deal wakes the Goddess: {woke.get('status')}")
            deal = woke["state"]["directives"]["pending_deal"]
            res = _tool_json(await goddess_sess.call_tool(
                "respond_deal", {"deal_id": deal["deal_id"], "decision": "accept"}))
            for _ in range(2):
                owed = _tool_json(await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 0.5}))
                check(owed.get("status") == "dare_push_requested" and "push_glass" in _tools(owed)
                      and "respond_deal" not in _tools(owed), "accepted dare only requests the outstanding push")
            check(res.get("ok") is True and game.call("state")["coins"] == coins_before - 25,
                  f"dare accepted + paid: {res.get('error_code')} {say('coins')}")
            gst = await _state(goddess_sess)
            check(gst["state"]["directives"]["dare"]["awaiting_push"] is True,
                  f"Goddess sees awaiting_push: {gst['state']['directives']['dare']}")
            res = _tool_json(await goddess_sess.call_tool(
                "push_glass", {"glass_index": 1, "dialogue": "这杯，留给你。", "wait_next": False}))
            check(res.get("ok") is True and res.get("position") == "center",
                  f"deal-triggered push_glass: {res.get('error_code')} {res.get('message', '')}")
            st = await _state(player_sess)
            dare = st["state"]["directives"]["dare"]
            check(dare["status"] == "active" and dare["active_position"] == "center" and dare["via_deal"] is True,
                  f"the Player sees the pushed glass: {dare}")
            w = game.call("state")
            check(w["dare"] == "active" and w["dare_pos"] == "center", say("dare active on the Lua side"))

            # The stage B deal spent the ordinary use. Kiss Sync still allows an active push.
            game.call("new_deal", None)
            game.call("open_shuffle_window")
            await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 6})
            res = _tool_json(await goddess_sess.call_tool("peek", {"wait_next": False}))
            check(res.get("ok") is True, "peek before the Kiss Sync bonus push")
            gst = await _state(goddess_sess)
            dare = gst["state"]["directives"]["dare"]
            check(dare["uses_remaining"] == 0 and dare["bonus_uses_remaining"] == 1
                  and "push_glass" in _tools(gst), f"bonus-only push is legal over MCP: {dare}")
            res = _tool_json(await goddess_sess.call_tool("push_glass", {"glass_index": 2, "wait_next": False}))
            check(res.get("ok") is True and game.call("state")["dare_pos"] == "right",
                  f"bonus-only push reaches Lua: {res.get('error_code')} {res.get('message', '')}")
            gst = await _state(goddess_sess)
            check(gst["state"]["directives"]["dare"]["bonus_uses_remaining"] == 0,
                  "bonus is consumed in the next snapshot")

            # ---------------------------------------------------------------- 4. 洗牌窗 peek -> 敢留 -> 反锁
            game.call("match_end")  # a fresh match restores the stage quota
            game.call("new_deal", None)
            game.call("open_shuffle_window")
            woke = _tool_json(await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 6}))
            check(woke.get("decision_type") == "goddess_shuffle_window" and woke.get("optional") is True
                  and "peek" in _tools(woke) and "push_glass" not in _tools(woke),
                  f"the concurrent shuffle window reaches the Goddess: {woke.get('decision_type')} {sorted(_tools(woke))}")
            res = _tool_json(await goddess_sess.call_tool("peek", {"wait_next": False}))
            check(res.get("ok") is True, f"peek: {res.get('error_code')} {res.get('message', '')}")
            woke = _tool_json(await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 6}))
            push = _tools(woke).get("push_glass")
            check(push is not None and push.get("via_deal") is False
                  and sorted(push.get("valid_glass_indices", [])) == [0, 1, 2],
                  f"push_glass advertised after the peek: {push}")
            res = _tool_json(await goddess_sess.call_tool("push_glass", {"glass_index": 0, "wait_next": False}))
            check(res.get("ok") is True and res.get("position") == "left",
                  f"window push_glass: {res.get('error_code')} {res.get('message', '')}")
            check(game.call("state")["dare"] == "active" and game.call("state")["window"] is True,
                  say("window dare active, window still open"))
            res = _tool_json(await goddess_sess.call_tool("pass_window", {"wait_next": False}))
            check(res.get("ok") is True, f"pass_window: {res.get('error_code')} {res.get('message', '')}")
            await _wait_until(lambda: game.call("state")["phase"] == "player_turn", timeout=4, errors=errors,
                              label="player turn remains active after pass_window")
            check(game.call("state")["window"] is False, say("the window is closed"))
            game.call("player_select", 2)  # he takes another glass without playing a card
            st = await _state(player_sess)
            check(st["state"]["directives"]["dare"]["status"] == "forced",
                  f"taking another glass forces her own glass: {st['state']['directives']['dare']}")
            check(game.call("state").get("buffered_goddess_glass") == 0, say("the pushed glass is buffered for her"))

            # The default push waits for the next decision. Release the player before waiting.
            game.call("match_end")
            game.call("new_deal", None)
            game.call("open_shuffle_window")
            await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 6})
            await goddess_sess.call_tool("peek", {"wait_next": False})
            res = _tool_json(await goddess_sess.call_tool(
                "push_glass", {"glass_index": 2, "dialogue": "这杯我敢留。", "wait_timeout_seconds": 1}))
            w = game.call("state")
            check(res.get("ok") and not w["window"] and w["phase"] == "player_turn",
                  say("default push closes the window without interrupting the player turn"))
            check(w.get("last_line") == "goddess:这杯我敢留。", say("push dialogue reaches the game"))

            # ---------------------------------------------------------------- 5. 这回合你先选
            game.call("new_deal", "player_turn")
            game.call("set_rng", 0.0)
            game.call("grant_card")
            res = _tool_json(await player_sess.call_tool("play_hypnosis", {"wait_next": False}))
            check(res.get("ok") is True and res.get("hypnosis_result", {}).get("success") is True, f"goddess_first roll: {res}")
            res = _tool_json(await player_sess.call_tool(
                "choose_hypnosis_effect", {"effect": "goddess_first", "wait_next": False}))
            check(res.get("ok") is True, f"choose goddess_first: {res.get('error_code')} {res.get('message', '')}")
            woke = _tool_json(await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 6}))
            check(woke.get("status") == "your_turn" and "select_glass" in _tools(woke)
                  and woke.get("decision_type") == "select_glass",
                  f"she is asked to pick first: {woke.get('status')} {woke.get('decision_type')} {sorted(_tools(woke))}")
            check(game.call("state")["goddess_first"] == "awaiting_goddess", say("awaiting_goddess"))
            res = _tool_json(await goddess_sess.call_tool("select_glass", {"glass_index": 2, "wait_next": False}))
            check(res.get("ok") is True, f"she picks first: {res.get('error_code')} {res.get('message', '')}")
            w = game.call("state")
            check(w["goddess_first"] == "goddess_locked" and w.get("buffered_goddess_glass") == 2,
                  say("her pick is locked + buffered"))
            st = await _state(player_sess)
            ptools = _tools(st)
            pick = ptools.get("select_glass") or {}
            revealed = [g["index"] for g in st["state"]["glasses"] if g["known"] and g["drink_id"]]
            check(revealed == [2], f"only the Goddess's chosen glass is revealed: {revealed}")
            check(sorted(pick.get("valid_glass_indices", [])) == [0, 1] and "play_trick_card" not in ptools,
                  f"the Player picks from the rest and can no longer play cards: {ptools}")
            res = _tool_json(await player_sess.call_tool("select_glass", {"glass_index": 2, "wait_next": False}))
            check(res.get("ok") is False and res.get("error_code") == "EFFECT_NOT_ALLOWED",
                  f"her glass is off limits: {res.get('error_code')}")
            res = _tool_json(await player_sess.call_tool("select_glass", {"glass_index": 0, "wait_next": False}))
            check(res.get("ok") is True, f"he takes a remaining glass: {res.get('error_code')} {res.get('message', '')}")

            game.call("match_end")
            game.call("new_deal", "player_choose_drinks")
            st = await _state(player_sess)
            check(_tools(st).get("offer_deal", {}).get("valid_deal_kinds") == ["no_peek"],
                  f"tray advertises no_peek: {_tools(st)}")
            res = _tool_json(await player_sess.call_tool(
                "offer_deal", {"deal_kind": "no_peek", "price": 20, "wait_response": False}))
            check(res.get("ok") is True, f"no_peek offer: {res}")
            woke = _tool_json(await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 6}))
            check(woke.get("status") == "deal_offered" and "不许偷看" in woke.get("brief", ""),
                  f"no_peek wakes the Goddess: {woke.get('status')}")
            deal = woke["state"]["directives"]["pending_deal"]
            res = _tool_json(await goddess_sess.call_tool(
                "respond_deal", {"deal_id": deal["deal_id"], "decision": "accept"}))
            check(res.get("ok") is True, f"no_peek accepted: {res}")
            game.call("set_phase", "player_turn")
            st = await _state(goddess_sess)
            check("no_peek_deal" in st.get("brief", ""), "no peek is binding until next deal")

            # ---------------------------------------------------------------- 6. 你别喝了 -> 自由提案
            game.call("new_deal", "player_turn")
            game.call("set_rng", 0.0)
            game.call("grant_card")
            res = _tool_json(await player_sess.call_tool("play_hypnosis", {"wait_next": False}))
            res = _tool_json(await player_sess.call_tool(
                "choose_hypnosis_effect", {"effect": "no_drink_taunt", "wait_next": False}))
            check(res.get("ok") is True, f"choose no_drink_taunt: {res.get('error_code')} {res.get('message', '')}")
            gst = await _state(goddess_sess)
            rg = gst["state"].get("goddess", {}).get("rule_gauge")
            check(rg == {"value": 3, "max": 3}, f"her rule gauge is full on the wire: {rg}")
            check("【酒瘾暴走】" in gst.get("brief", "") and "你被催眠了" not in gst.get("brief", ""),
                  f"rage brief, not a hypnosis brief: {gst.get('brief', '')[:200]}")
            game.call("set_phase", "goddess_propose_rule")
            woke = _tool_json(await goddess_sess.call_tool("wait_for_turn", {"timeout_seconds": 6}))
            propose = _tools(woke).get("propose_rule") or {}
            check("DA_FamSkillItem_0003" in propose.get("valid_rule_ids", []),
                  f"the Goddess may choose her proposal: {propose}")
            res = _tool_json(await goddess_sess.call_tool(
                "propose_rule", {"rule_index_or_id": "DA_FamSkillItem_0003", "wait_next": False}))
            check(res.get("ok") is True, f"free rule proposal: {res}")

    return errors


def run_wire_suite() -> list[str]:
    """Plays the wire scenario (own Lua thread + event loop + HTTP server). Returns error strings."""
    logging.disable(logging.INFO)  # the server's own start/stop chatter is noise inside a test run
    with tempfile.TemporaryDirectory(prefix="tipsy_wire_") as tmp:
        tmp_dir = Path(tmp)
        publication_errors = asyncio.run(command_publication_scenario(tmp_dir / "publication"))
        if not publication_errors:
            print("[PASS] File IPC command publication (failed command write, failed control hint, and late ACK).")
        game = LuaGame(str(tmp_dir / "ipc"))
        game.start()
        try:
            errors = asyncio.run(wire_scenario(game, tmp_dir))
        finally:
            try:
                lua_tail = str(game.call("log_tail", timeout=3))
            except Exception:  # the bridge thread itself died: its error is what matters
                lua_tail = f"<no Lua log: {game._error}>"
            game.stop()
        if errors:
            print("----- last Lua bridge log lines -----")
            print(*lua_tail.splitlines()[-60:], sep=chr(10))
            print("------------------------------------")
        else:
            print("[PASS] Directive wire suite (real Lua bridge <-> real Python MCP server over the file IPC: "
                  "催眠→吻我, 台词交易→还价→成交→履约, 交易逼敢留→推杯, 洗牌窗 peek→敢留→反锁, "
                  "这回合你先选 end to end, 你别喝了→自由提案) verified.")
        return publication_errors + errors


def main() -> int:
    try:
        import httpx  # noqa: F401
        import uvicorn  # noqa: F401

        import lupa.lua54  # noqa: F401
    except ImportError as exc:
        print(f'[SKIP] {exc.name} not installed (use: uv run --locked --extra dev '
              'python ue4ss_mod/TipsyGoddessMCP/verify_directives_wire.py).')
        return 0
    errors = run_wire_suite()
    for err in errors:
        print(f"[FAIL] directive wire: {err}")
    if errors:
        print(f"[ERROR] {len(errors)} directive wire check(s) FAILED.")
        return 1
    print("[OK] All directive-wire checks PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
