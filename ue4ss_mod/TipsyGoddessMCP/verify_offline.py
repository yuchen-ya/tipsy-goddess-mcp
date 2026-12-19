"""Offline Lua 5.4 + Protocol v1.2 + UE 5.8 Reflection Validator for TipsyGoddessMCP.

Runs 100% offline (NEVER launches PUKEY GODDESS SHOT TRICK).
If `lupa` (Lua 5.4 VM) is available (included in the dev extra), executes
the real Lua modules end-to-end against `mcp_server.protocol` Pydantic models!
Always runs static hygiene & UE 5.8 C++ header symbol checks.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

MOD_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = MOD_DIR / "Scripts"
REPO_ROOT = MOD_DIR.parent.parent
HEADERS_DIR = REPO_ROOT / "docs" / "reflection" / "headers"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def check_static_hygiene() -> list[str]:
    """Verify pure-Lua 5.4 constraints (no lfs, io.popen, os.execute, ffi) & file presence."""
    errors: list[str] = []
    required_files = [
        MOD_DIR / "enabled.txt",
        SCRIPTS_DIR / "config.lua",
        SCRIPTS_DIR / "json.lua",
        SCRIPTS_DIR / "ipc.lua",
        SCRIPTS_DIR / "server_launcher.lua",
        SCRIPTS_DIR / "state_reader.lua",
        SCRIPTS_DIR / "action_executor.lua",
        SCRIPTS_DIR / "save_guard.lua",
        SCRIPTS_DIR / "player_glass.lua",
        SCRIPTS_DIR / "prethink.lua",
        SCRIPTS_DIR / "directive_deal_ui.lua",
        SCRIPTS_DIR / "dare_glow.lua",
        SCRIPTS_DIR / "ui_immersion.lua",
        SCRIPTS_DIR / "settings_guide.lua",
        SCRIPTS_DIR / "pure_battle_ui.lua",
        SCRIPTS_DIR / "hotkeys.lua",
        SCRIPTS_DIR / "main.lua",
        SCRIPTS_DIR / "directives.lua",
    ]
    for path in required_files:
        if not path.exists():
            errors.append(f"Missing required file: {path}")

    banned_patterns = [
        (re.compile(r"\bRegisterKeyBind\s*\("), "poll player input on the game thread instead of RegisterKeyBind"),
        (re.compile(r"\bio\.popen\b"), "io.popen is forbidden by docs/protocol.md"),
        (re.compile(r"\bos\.execute\b"), "os.execute is forbidden outside server_launcher.lua"),
        (re.compile(r"""require\s*\(?\s*['"]lfs['"]"""), "lfs is forbidden by docs/protocol.md"),
        (re.compile(r"""require\s*\(?\s*['"]ffi['"]"""), "LuaJIT ffi is forbidden in pure Lua 5.4"),
    ]
    for lua_file in sorted(SCRIPTS_DIR.glob("*.lua")):
        text = lua_file.read_text(encoding="utf-8")
        for pat, msg in banned_patterns:
            # server_launcher.lua is the single isolated module allowed to invoke fixed bin/*.vbs helpers
            if lua_file.name == "server_launcher.lua" and "os.execute" in msg:
                continue
            # Ignore comment lines
            for lineno, line in enumerate(text.splitlines(), start=1):
                stripped = line.lstrip()
                if stripped.startswith("--"):
                    continue
                if pat.search(line):
                    errors.append(f"{lua_file.name}:{lineno}: {msg}")

    return errors


def check_header_symbols() -> list[str]:
    """Cross-check core C++ / Blueprint symbols used in Lua against local docs/reflection/headers/ (optional)."""
    errors: list[str] = []
    hpp_files = list(HEADERS_DIR.glob("*.hpp")) if HEADERS_DIR.exists() else []
    if not hpp_files:
        print(
            "[SKIP] Reflection header symbol cross-check "
            "(docs/reflection/headers/*.hpp is omitted from the open-source repo; "
            "dump headers locally via UE4SS GenerateSDK() to enable)."
        )
        return []

    corpus = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in hpp_files
    )

    expected_symbols = [
        "UBCS_MainGameSubsystem",
        "UBCS_PlayerProgressSubsystem",
        "UBCS_SoulSubsystem",
        "UBCS_DialogueSubsystem",
        "UBCS_InputLockSubsystem",
        "UBCS_ActorSelectionSubsystem",
        "UBCS_LocalizedTextSubsystem",
        "UBCS_DrinkerStatusComponent",
        "UBCS_DrinkerSkillComponent",
        "UBCS_BartenderSelectGlassAlgorithmDataAsset",
        "UBCS_SkillDataFunctionLibrary",
        "UBCS_FamRuleUILibrary",
        "UBCS_ChoiceListWidget",
        "ABCS_Glass",
        "ABCS_GlassPlacementHandler",
        "ABCS_SkillItemPlacementHandler",
        "UWB_Choise_C",
        "UWB_MainGame_DialogueText_C",
        "UWB_MainGame_SkillCard_C",
        "bIsOpenedToPlayer",
        "bIsKnownToPlayer",
        "bIsKnownToBartender",
        "GlassesOnBoard",
        "GetDisplayIndex",
        "CanUseTrick",
        "GetCurrentFamSkills",
        "PendingNextFamSkill",
        "LastSuggestedFamSkill",
        "SelectRandomFamSkillItem",
        "ChangeCurrentDialogueText",
        "ChangeCurrentDialogueForRequest",
        "SetDialogueVisible",
        "IsWaitingForNext",
        "AcquireLock",
        "ReleaseLocksByOwner",
        "ChobiChoiceLeft",
        "ChobiChoiceRight",
        # Hand-overflow discard (player_discard / discard_cards)
        "UWB_MainGame_BeforeStart_V2_C",
        "UBCS_HandDiscardSelection",
        "DiscardSelection",
        "AvailableItems",
        "GetSelectedCount",
        "GetRequiredCount",
        "HandleDiscardCardSelected",
        "ConfirmDiscard",
        "GetHandOverflowCount",
        "GetHandLimit",
        "BndEvt__WB_MainGame_BeforeStart_V2_WB_ChoiseHandItem_Right_K2Node_ComponentBoundEvent_1_OnPressedRight__DelegateSignature",
        # True Pure Battle Mode (Lv.20, Lv.MAX, Difficulty, Souls, Endless Stage 5)
        "SetPlayerLevel",
        "GetPlayerLevel",
        "GetInitialActiveTrickCount",
        "SetSkillRank",
        "GetSkillRank",
        "GetDifficulty",
        "DebugClearAll",
        "AcquireSoul",
        "HandleSoulModifiersChanged",
        "RefreshEffectiveAlcoholMax",
        "SetCurrentRoundIndex",
        "SetDisableAutoLevelAdvance",
        "PendingNextRoundSoulIDs",
        "ActiveRoundTotals",
        # v2.0 directive system (敢留 / 催眠 4 选 1 / 吧台交易): the native call points action_executor.lua hooks
        "OpenToPlayer",
        "CloseFromPlayer",
        "NotifyTrickUsed",
        "AddCurrentAlcohol",
        "SetCurrentAlcohol",
        "AlcoholState",
        "bBusted",
        "AddCoin",
        "AddCurrentSkillItemAllowOverLimit",
        "FamRuleGauge",
        "AddFamRuleGauge",
        "GetFamRuleGaugeMax",
        "IsFamRuleGaugeFull",
        "GetTrickUseCoinCost",
        "ForceSuggest",
        "RerollCount",
        "Update Reroll Cost",
        "IsBustedPlayer",
    ]

    for sym in expected_symbols:
        if sym not in corpus:
            errors.append(f"Reflected symbol '{sym}' not found in docs/reflection/headers/*.hpp")

    return errors


def run_lua54_runtime_suite() -> list[str]:
    """Run real Lua 5.4 runtime tests via lupa against mcp_server.protocol."""
    errors: list[str] = []
    try:
        from lupa.lua54 import LuaRuntime
    except ImportError:
        try:
            from lupa import LuaRuntime  # type: ignore[no-redef]
        except ImportError:
            print("[WARN] 'lupa' not installed in this Python env; skipping live Lua 5.4 VM execution.")
            print("       Run with: uv run --locked --extra dev python ue4ss_mod/TipsyGoddessMCP/verify_offline.py")
            return []

    from mcp_server.fog_of_war import project_state_for_seat
    from mcp_server.protocol import ControlFile, ControlSeats, DebugControl, RawStateSnapshot, SeatLease

    lua = LuaRuntime(unpack_returned_tuples=True)
    scripts_posix = str(SCRIPTS_DIR).replace("\\", "/")
    lua.execute(f'package.path = "{scripts_posix}/?.lua;" .. package.path')
    lua.execute("_G.TIPSY_MCP_NO_AUTOSTART = true")

    # Load every flat deployment module with entry-point autostart disabled.
    modules = sorted(path.stem for path in SCRIPTS_DIR.glob("*.lua"))
    for mod_name in modules:
        lua.execute("assert(require(...))", mod_name)
    print(f"[PASS] All {len(modules)} Lua modules compiled & loaded cleanly in Lua 5.4 VM.")

    # 2. Pure-Lua UTF-8 JSON round-trip (Chinese, Japanese, Emoji, surrogate pairs, [] vs {}, null, ints/floats)
    lua_json_test = lua.eval(
        r"""
        function()
            local json = require("json")
            local sample = json.object({
                zh = "梵·醺儿：喝下这杯龙舌兰，亲爱的♡",
                ja = "酔いどれ女神のショットトリック",
                empty_arr = json.empty_array(),
                empty_obj = json.empty_object(),
                nums = json.array({0, 1, -42, 3.14159}),
                flags = json.array({true, false}),
                nothing = json.null,
                escaped = 'line1\n"quoted"\\slash\t\x01'
            })
            local encoded = json.encode(sample)
            -- Decode UTF-16 surrogate pair (🍸 = U+1F378 = \uD83C\uDF78) + Chinese \uXXXX
            local decoded_surr = json.decode('{"drink":"\\uD83C\\uDF78","cn":"\\u9152\\u9b3c"}')
            return encoded, decoded_surr.drink, decoded_surr.cn
        end
        """
    )
    encoded_str, surr_emoji, surr_cn = lua_json_test()
    parsed_py = json.loads(encoded_str)
    assert parsed_py["zh"] == "梵·醺儿：喝下这杯龙舌兰，亲爱的♡", f"Chinese mismatch: {parsed_py['zh']}"
    assert parsed_py["ja"] == "酔いどれ女神のショットトリック"
    assert parsed_py["empty_arr"] == [], f"Expected [], got {parsed_py['empty_arr']!r}"
    assert parsed_py["empty_obj"] == {}, f"Expected {{}}, got {parsed_py['empty_obj']!r}"
    assert parsed_py["nums"] == [0, 1, -42, 3.14159]
    assert parsed_py["flags"] == [True, False]
    assert parsed_py["nothing"] is None
    assert parsed_py["escaped"] == 'line1\n"quoted"\\slash\t\x01'
    assert surr_emoji == "🍸", f"Surrogate pair decode failed: {surr_emoji!r}"
    assert surr_cn == "酒鬼", f"\\uXXXX decode failed: {surr_cn!r}"
    print("[PASS] json.lua UTF-8 CJK/Japanese/Emoji/surrogate/[]-vs-{}/null round-trip verified.")

    # 3. Full IPC v1.0 + Fog of War + Async Goddess Hijack + fallback_turn + hotkey pause test
    with tempfile.TemporaryDirectory(prefix="tipsy_lua_verify_") as tmp:
        tmp_dir = Path(tmp)
        now = time.time()
        ctrl = ControlFile(
            server_session_id="srv_test_9999",
            updated_at=now,
            debug=DebugControl(omniscient=False),
            seats=ControlSeats(
                player=SeatLease(claimed=True, client_id="c-player", heartbeat_at=now, ttl_seconds=10.0),
                goddess=SeatLease(claimed=True, client_id="c-goddess", heartbeat_at=now, ttl_seconds=10.0),
            ),
        )
        (tmp_dir / "control.json").write_text(ctrl.model_dump_json(), encoding="utf-8")

        # Enqueue say_dialogue + invalid stale select_glass commands for player
        cmd1 = {
            "protocol_version": "1.0",
            "cmd_id": "cmd_srv_test_9999_player_1",
            "server_session_id": "srv_test_9999",
            "seat": "player",
            "seq": 1,
            "sent_at": now,
            "decision_id": None,
            "action": "say_dialogue",
            "params": {"text": "来吧，这一杯我喝！", "emotion": "confident"},
            "dialogue": {"text": "来吧，这一杯我喝！", "emotion": "confident"},
        }
        cmd2 = {
            "protocol_version": "1.0",
            "cmd_id": "cmd_srv_test_9999_player_2",
            "server_session_id": "srv_test_9999",
            "seat": "player",
            "seq": 2,
            "sent_at": now,
            "decision_id": "wrong_stale_id",
            "action": "select_glass",
            "params": {"glass_index": 0},
            "dialogue": None,
        }
        (tmp_dir / "cmd_srv_test_9999_player_00000001.json").write_text(
            json.dumps(cmd1, ensure_ascii=False), encoding="utf-8"
        )
        (tmp_dir / "cmd_srv_test_9999_player_00000002.json").write_text(
            json.dumps(cmd2, ensure_ascii=False), encoding="utf-8"
        )

        # Also test Goddess async hijack -> fallback_turn recovery
        cmd_g1 = {
            "protocol_version": "1.0",
            "cmd_id": "cmd_srv_test_9999_goddess_1",
            "server_session_id": "srv_test_9999",
            "seat": "goddess",
            "seq": 1,
            "sent_at": now,
            "decision_id": "d1_r0_t0_goddess_propose_rule",
            "action": "fallback_turn",
            "params": {"reason": "turn_timeout"},
            "dialogue": None,
        }
        (tmp_dir / "cmd_srv_test_9999_goddess_00000001.json").write_text(
            json.dumps(cmd_g1, ensure_ascii=False), encoding="utf-8"
        )

        tmp_posix = str(tmp_dir).replace("\\", "/")
        lua_ipc_test = lua.eval(
            f"""
            function()
                local config = require("config")
                local ipc_mod = require("ipc")
                local state_reader = require("state_reader")
                local ui_immersion = require("ui_immersion")
                local action_executor = require("action_executor")

                config.ipc.dir = "{tmp_posix}"
                local reader = state_reader.new(config)
                local executor
                local ipc_client = ipc_mod.new(config, {{
                    on_seat_lease_changed = function(seat, active, reason)
                        if executor then
                            executor:on_seat_lease_changed(seat, active, reason)
                        end
                    end
                }})
                local ui = ui_immersion.new(config, ipc_client)
                executor = action_executor.new(config, ipc_client, reader, ui)

                -- Poll control.json (claims both seats, omniscient=false)
                -- By default on fresh launch, "由 AI 替我出手" (player AI) is OFF (paused=true) until opted in!
                ipc_client:poll_control()
                assert(ipc_client:is_seat_paused("player") == true, "player AI MUST default OFF (paused=true) on launch")
                assert(ipc_client:is_seat_mcp_active("player") == false, "player lease stays human until player AI is toggled ON")
                assert(ipc_client:is_seat_mcp_active("goddess") == true, "goddess lease should be active")
                -- Explicitly opt-in player AI (F9 / UI toggle) -> player lease becomes active
                assert(ipc_client:toggle_seat_pause("player") == false, "toggling player AI ON should unpause player seat")
                assert(ipc_client:is_seat_mcp_active("player") == true, "player lease should be active after opt-in")

                -- Simulate Goddess rule proposal hijack -> verify canonical phase & decision_type
                local held = executor:on_goddess_ability_activate("propose_rule", "GA_SuggestChangeRules", nil)
                assert(held == true, "goddess propose_rule should be held when MCP active")
                assert(executor.phase == "goddess_propose_rule", "phase must be goddess_propose_rule")
                assert(executor.decision_type == "propose_rule", "decision_type must be propose_rule (protocol.md L282)")
                assert(executor.decision_id == "d1_r0_t0_goddess_propose_rule", "unexpected decision_id: " .. tostring(executor.decision_id))

                -- Push human trash-talk chat event (Chinese UTF-8)
                ipc_client:push_human_chat("女神别耍赖，敢不敢喝中间那杯！", "goddess")

                -- Read snapshot + drain commands
                local snap1, fp1, handles1 = reader:read_snapshot(executor:get_runtime_context(), ipc_client.omniscient)
                executor:update_latest_state(snap1, handles1)
                local processed = ipc_client:drain_commands(function(seat, cmd)
                    executor:handle_command(seat, cmd)
                end)
                assert(processed == 3, "Expected 3 commands drained, got " .. tostring(processed))

                -- Emit state snapshot #1
                local snap2, fp2 = reader:read_snapshot(executor:get_runtime_context(), ipc_client.omniscient)
                local ok_emit, emitted_path = ipc_client:emit_state(snap2, fp2)
                assert(ok_emit == true, "emit_state failed: " .. tostring(emitted_path))

                -- Test Fog of War projection helper on mock table glasses
                local json = require("json")
                snap2.table.glasses = json.array({{
                    json.object({{
                        index = 0, consumed = false,
                        known_by_player = true, known_by_goddess = false,
                        drink_id = "DA_Drink_0010", drink_name = "Tequila", abv = 40,
                        effects = json.array({{"high_proof"}}), modifiers = json.empty_array()
                    }}),
                    json.object({{
                        index = 1, consumed = false,
                        known_by_player = false, known_by_goddess = true,
                        drink_id = "DA_Drink_0020", drink_name = "Water", abv = 0,
                        effects = json.array({{"sober"}}), modifiers = json.empty_array()
                    }}),
                }})
                local p_view = state_reader.project_seat_view(snap2, "player", false)
                local g_view = state_reader.project_seat_view(snap2, "goddess", false)
                assert(p_view.glasses[1].drink_id == "DA_Drink_0010", "player should see glass 0")
                assert(p_view.glasses[2].drink_id == json.null, "player must NOT see glass 1")
                assert(g_view.glasses[1].drink_id == json.null, "goddess must NOT see glass 0")
                assert(g_view.glasses[2].drink_id == "DA_Drink_0020", "goddess should see glass 1")

                -- Test hotkey pause toggle -> seat_states drops back to human/native_ai
                ipc_client:toggle_global_pause()
                local tc = ipc_client:get_takeover_control()
                assert(tc.paused == true, "paused must be true")
                assert(tc.seat_states.player == "human", "player must revert to human when paused")
                assert(tc.seat_states.goddess == "native_ai", "goddess must revert to native_ai when paused")

                return emitted_path
            end
            """
        )
        emitted_path_str = lua_ipc_test()
        emitted_path = Path(emitted_path_str)
        assert emitted_path.exists(), f"Emitted state file missing: {emitted_path}"

        # Validate Lua-emitted JSON directly against Python Pydantic RawStateSnapshot!
        raw_text = emitted_path.read_text(encoding="utf-8")
        snapshot = RawStateSnapshot.model_validate_json(raw_text)
        assert snapshot.protocol_version == "1.2"
        assert snapshot.seq == 1
        assert len(snapshot.human_chat_events) == 1
        assert snapshot.human_chat_events[0].text == "女神别耍赖，敢不敢喝中间那杯！"
        assert snapshot.human_chat_events[0].target_seat == "goddess"
        assert len(snapshot.command_acks) == 3

        ack_by_id = {a.cmd_id: a for a in snapshot.command_acks}
        assert ack_by_id["cmd_srv_test_9999_player_1"].status == "ok"
        assert ack_by_id["cmd_srv_test_9999_player_2"].status == "error"
        assert ack_by_id["cmd_srv_test_9999_player_2"].error_code == "STALE_DECISION"
        assert ack_by_id["cmd_srv_test_9999_goddess_1"].status == "ok"

        # Verify Python fog_of_war projection accepts the Lua-emitted snapshot cleanly
        proj_player = project_state_for_seat(snapshot, "player", omniscient=False)
        proj_goddess = project_state_for_seat(snapshot, "goddess", omniscient=False)
        assert proj_player["perspective"] == "player"
        assert proj_goddess["perspective"] == "goddess"

        # Verify consumed cmd_* files were cleaned up by Lua
        assert not (tmp_dir / "cmd_srv_test_9999_player_00000001.json").exists()
        assert not (tmp_dir / "cmd_srv_test_9999_player_00000002.json").exists()
        assert not (tmp_dir / "cmd_srv_test_9999_goddess_00000001.json").exists()

    print("[PASS] End-to-end Lua 5.4 <-> Python Pydantic RawStateSnapshot / ControlFile / CommandAck / Fog-of-War verified.")

    # 4. Mock UE 5.8 UObject & real Python IPCBridge interop test (source-level Fog of War, all actions,
    #    inline dialogue injection, pause guard, server_session_id restart reset)
    with tempfile.TemporaryDirectory(prefix="tipsy_lua_ue_mock_") as tmp2:
        tmp2_dir = Path(tmp2)
        tmp2_posix = str(tmp2_dir).replace("\\", "/")
        now2 = time.time()

        ctrl_normal = ControlFile(
            server_session_id="srv_mock_A",
            updated_at=now2,
            pure_battle_mode=True,
            debug=DebugControl(omniscient=False),
            seats=ControlSeats(
                player=SeatLease(claimed=True, client_id="p1", heartbeat_at=now2, ttl_seconds=10.0),
                goddess=SeatLease(claimed=True, client_id="g1", heartbeat_at=now2, ttl_seconds=10.0),
            ),
        )
        (tmp2_dir / "control.json").write_text(ctrl_normal.model_dump_json(), encoding="utf-8")

        lua_ue_mock = lua.eval(
            f"""
            function()
                -- Build minimal UE 5.8 mock UObject environment in _G
                local function ftext(s)
                    return {{ ToString = function() return s end }}
                end
                _G.FText = ftext
                _G.FName = ftext

                local function make_tarray(items)
                    local arr = {{}}
                    for i, v in ipairs(items) do arr[i] = v end
                    function arr:ForEach(cb)
                        for idx, v in ipairs(items) do
                            cb(idx, {{ get = function() return v end }})
                        end
                    end
                    return arr
                end

                local selected_glasses = {{}}
                local pressed_cards = {{}}
                local dialogue_calls = {{}}
                local choise_calls = {{}}

                local function make_drink(id_num, asset_name, name_str, abv, special)
                    return {{
                        IsValid = function() return true end,
                        GetFName = function() return ftext(asset_name) end,
                        DrinkID = id_num,
                        DrinkName = ftext(name_str),
                        Alcohol = abv,
                        DefaultAlcohol = abv,
                        FinalAlcohol = 0,
                        ResultAlcohol = 0,
                        TP = abv * 2,
                        bIsSpecial = special,
                        AppliedBlessingCount = 0,
                        Effects = make_tarray({{}}),
                    }}
                end

                local function make_glass(disp_idx, signed_disp, drink, opened_p, known_p, known_g)
                    local g = {{
                        _disp_idx = disp_idx,
                        _signed_disp = signed_disp,
                        DrinkData = drink,
                        bIsOpenedToPlayer = opened_p,
                        bIsKnownToPlayer = known_p,
                        bIsKnownToBartender = known_g,
                        SelectedBy = nil,
                        IsSelected = false,
                        IsLieToPlayerWhenUnknown = false,
                        EffectToDrink = {{ Multiplier = 1.0 }},
                        IsValid = function() return true end,
                        IsSelectedByDrinker = function(self) return self.SelectedBy ~= nil end,
                        Select = function(self, selector)
                            self.SelectedBy = selector
                            selected_glasses[#selected_glasses + 1] = disp_idx
                        end,
                    }}
                    return g
                end

                local d0 = make_drink(10, "BCS_DrinkDataAsset_9991", "龙舌兰", 40, false)
                local d1 = make_drink(20, "DA_Drink_0020", "苏打水", 0, false)
                local d2 = make_drink(30, "DA_Drink_0030", "苦艾酒", 70, true)

                local g0 = make_glass(0, 1, d0, true,  true, true)  -- Left (+1), opened to player (查验)
                local g1 = make_glass(1, 0, d1, false, true, true)  -- Center (0), stale KnownP/B=true after shuffle -> MUST be hidden!
                local g2 = make_glass(2, -1, d2, false, true, true) -- Right (-1), stale KnownP/B=true after shuffle -> MUST be hidden!

                local glass_handler = {{
                    IsValid = function() return true end,
                    -- Intentionally scrambled order (matching real UE5 board array)
                    GlassesOnBoard = make_tarray({{ g1, g2, g0 }}),
                    GetDisplayIndex = function(_, g) return g._signed_disp end,
                    GetGlassLeft = function() return g0 end,
                    GetGlassCenter = function() return g1 end,
                    GetGlassRight = function() return g2 end,
                }}

                local card0 = {{
                    IsValid = function() return true end,
                    GetFName = function() return ftext("DA_SkillItemV2_0001") end,
                    SkillItemID = 1,
                    ItemName = ftext("偷窥"),
                    RequiredAlcohol = 0,
                    bCanSelect = true,
                    bRequiresUnopenedGlass = true,
                    bIsSealed = false,
                }}

                local card_widget0 = {{
                    IsValid = function() return true end,
                    IsVisible = function() return true end,
                    SkillData = card0,
                    Pressed = function() pressed_cards[#pressed_cards + 1] = "DA_SkillItemV2_0001" end,
                }}

                local choise_widget = {{
                    IsValid = function() return true end,
                    IsVisible = function() return true end,
                    UseMoney = false,
                    UseMoneyRight = true,
                    ChobiChoiceLeft = function() choise_calls[#choise_calls + 1] = "left" end,
                    ChobiChoiceRight = function() choise_calls[#choise_calls + 1] = "right" end,
                }}

                local player_actor = {{
                    IsValid = function() return true end,
                    DrinkerStatus = {{
                        IsValid = function() return true end,
                        AlcoholCurrent = 25, AlcoholMax = 100, AlcoholState = 0, bBusted = false,
                        GetLastDrink = function() return make_tarray({{ d2 }}) end,
                    }},
                }}
                local bartender_actor = {{
                    IsValid = function() return true end,
                    DrinkerStatus = {{
                        IsValid = function() return true end,
                        AlcoholCurrent = 55, AlcoholMax = 100, AlcoholState = 1, bBusted = false,
                        GetLastDrink = function() return make_tarray({{ d1 }}) end,
                    }},
                }}

                local main_game = {{
                    IsValid = function() return true end,
                    bIsGamePhase = true,
                    IsInGamePhase = function() return true end,
                    GetCurrentRoundNumber = function() return 2 end,
                    CurrentTurn = 4,
                    Player = player_actor,
                    Bartender = bartender_actor,
                    GlassPlacementHandler = glass_handler,
                    DrinkDeck = make_tarray({{ d0, d1, d2 }}),
                    CurrentFamSkills = make_tarray({{}}),
                    GetCurrentFamSkills = function() return make_tarray({{}}) end,
                    CanUseTrick = function() return true end,
                    GetFreeChangeCountPerTurn = function() return 0 end,
                    GetFamRuleChangeCost = function() return 40 end,
                    GetCoinChangeFamRuleCost = function(_, k) return (tonumber(k) or 0) * 40 end,
                    GetTrickUseCoinCost = function() return 0 end,
                    GetRerollCost = function(_, k) return (tonumber(k) or 0) * 40 end,
                }}

                local card4 = {{
                    IsValid = function() return true end,
                    SkillItemID = 4,
                    ItemName = FText("恶魔的祝福"),
                    bCanSelect = true,
                    bIsSealed = false,
                    bRequiresUnopenedGlass = false,
                    RequiredAlcohol = 0,
                    GetFName = function() return FName("DA_SkillItemV2_0004") end,
                }}
                local card6 = {{
                    IsValid = function() return true end,
                    SkillItemID = 6,
                    ItemName = FText("碎杯破局"),
                    bCanSelect = true,
                    bIsSealed = false,
                    bRequiresUnopenedGlass = false,
                    RequiredAlcohol = 0,
                    GetFName = function() return FName("DA_SkillItemV2_0006") end,
                }}
                local card8 = {{
                    IsValid = function() return true end,
                    SkillItemID = 8,
                    ItemName = FText("天堂地狱"),
                    bCanSelect = true,
                    bIsSealed = false,
                    bRequiresUnopenedGlass = false,
                    RequiredAlcohol = 0,
                    GetFName = function() return FName("DA_SkillItemV2_0008") end,
                }}

                local mock_cur_max_alc = 100
                local restored_max_alc = {{ delta = 0, refreshed = false }}
                local progress_sub = {{
                    IsValid = function() return true end,
                    GetLP = function() return 3 end,
                    GetMaxLP = function() return 3 end,
                    GetCoin = function() return 2 end,
                    GetAlcoholMax = function() return mock_cur_max_alc end,
                    AddAlcoholMax = function(_, d) mock_cur_max_alc = mock_cur_max_alc + d; restored_max_alc.delta = restored_max_alc.delta + d end,
                    RefreshEffectiveAlcoholMax = function() restored_max_alc.refreshed = true end,
                    GetCurrentSkillItems = function() return make_tarray({{ card0, card4, card6, card8 }}) end,
                    GetSkillRankByAsset = function() return 1 end,
                }}

                local dlg_sub = {{
                    IsValid = function() return true end,
                    IsWaitingForNext = function() return false end,
                    SetDialogueVisible = function() end,
                    AllocateDialogueRequestId = function() return 1 end,
                    ChangeCurrentDialogueForRequest = function(_, req)
                        dialogue_calls[#dialogue_calls + 1] = req.Text:ToString()
                    end,
                    ChangeCurrentDialogueText = function(_, ft)
                        dialogue_calls[#dialogue_calls + 1] = ft:ToString()
                    end,
                }}

                _G.FindFirstOf = function(cls)
                    if cls == "BCS_MainGameSubsystem" then return main_game end
                    if cls == "BCS_PlayerProgressSubsystem" then return progress_sub end
                    if cls == "BCS_DialogueSubsystem" then return dlg_sub end
                    return nil
                end
                _G.FindAllOf = function(cls)
                    if cls == "WB_MainGame_SkillCard_C" then return {{ card_widget0 }} end
                    if cls == "WB_Choise_C" then return {{ choise_widget }} end
                    return {{}}
                end
                _G.StaticFindObject = function() return nil end

                local config = require("config")
                local ipc_mod = require("ipc")
                local state_reader = require("state_reader")
                local ui_immersion = require("ui_immersion")
                local action_executor = require("action_executor")

                config.ipc.dir = "{tmp2_posix}"
                local reader = state_reader.new(config)
                local ipc_client = ipc_mod.new(config, {{}})
                local ui = ui_immersion.new(config, ipc_client)
                local executor = action_executor.new(config, ipc_client, reader, ui)

                ipc_client:poll_control()
                -- Enable opt-in Player AI for this dual-seat mock suite
                ipc_client:toggle_seat_pause("player")
                assert(ipc_client:is_pure_battle_mode() == true, "pure_battle_mode should sync true from control.json")
                executor:set_phase("player_turn", {{ force_new_decision = true }})
                local rctx = executor:get_runtime_context()
                rctx.pure_battle_mode = ipc_client:is_pure_battle_mode()
                local snap_fow, fp_fow, handles_fow = reader:read_snapshot(rctx, false)
                executor:update_latest_state(snap_fow, handles_fow)
                local ok_e1, path_fow = ipc_client:emit_state(snap_fow, fp_fow)
                assert(ok_e1 == true)

                -- Omniscient mode reveals hidden glass #2 at source
                local snap_omni, fp_omni = reader:read_snapshot(rctx, true)
                local ok_e2, path_omni = ipc_client:emit_state(snap_omni, fp_omni)
                assert(ok_e2 == true)

                -- Phase 4 regression assertions:
                -- 1. All 4 target-glass cards (0001/0004/0006/0008) must advertise requires_target_glass=true
                assert(#snap_fow.player.hand == 4, "expected 4 hand cards")
                for _, hc in ipairs(snap_fow.player.hand) do
                    assert(hc.requires_target_glass == true, "card " .. tostring(hc.id) .. " must require target_glass")
                end
                -- 2. Baseline max_alcohol captured on match entry (100), simulate 冷静 -3 (97), & restored on rematch (100)!
                mock_cur_max_alc = 97
                local ok_rm, new_mid = executor:execute_pure_battle_rematch("bartender_busted")
                assert(ok_rm == true and type(new_mid) == "string", "atomic rematch should succeed")
                assert(mock_cur_max_alc == 100 and restored_max_alc.delta == 3 and restored_max_alc.refreshed == true, "rematch must restore baseline player max_alcohol via AddAlcoholMax(+3)")
                assert(ipc_client:toggle_pure_battle_mode() == false, "F6 toggle should flip pure_battle_mode off")
                assert(ipc_client:toggle_pure_battle_mode() == true, "F6 toggle should flip pure_battle_mode back on")
                executor:set_phase("player_turn", {{ force_new_decision = true }})
                executor:update_latest_state(snap_fow, handles_fow)

                -- 3. Secondary target-glass sub-ability routing (OnSelectedGlass for 0004, OnSelected for 0006 — NEVER glass:Select(Player)!)
                local sub_calls = {{}}
                local mock_mul_ab = {{
                    IsValid = function() return true end,
                    OnSelectedGlass = function(_, g) sub_calls[#sub_calls + 1] = "OnSelectedGlass:" .. tostring(g.DrinkData.DrinkID) end,
                }}
                executor.active_trick_target_ability = {{ obj = mock_mul_ab, commit_fn = "OnSelectedGlass" }}
                executor:set_phase("player_select_glass", {{ force_new_decision = true }})
                executor:handle_command("player", {{
                    cmd_id = "c_sub_mul", seq = 90, decision_id = executor.decision_id,
                    action = "select_glass", params = {{ glass_index = 2 }},
                }})
                assert(sub_calls[1] == "OnSelectedGlass:30" and #selected_glasses == 0, "0004 must invoke OnSelectedGlass without calling glass:Select(Player)")
                executor.active_trick_target_ability = nil
                executor:set_phase("player_turn", {{ force_new_decision = true }})

                -- Execute play_trick_card + select_glass + respond_rule_proposal
                executor:handle_command("player", {{
                    cmd_id = "c1", seq = 1, decision_id = executor.decision_id,
                    action = "play_trick_card", params = {{ card_index = 0, target_glass = 2 }},
                    dialogue = {{ text = "让我偷看第三杯！", emotion = "smug" }},
                }})
                assert(#pressed_cards == 1, "play_trick_card should press WB_MainGame_SkillCard_C")
                -- UI redesign T1: a PLAYER-seat inline line must go to the Darling subtitle, never the native goddess box
                assert(#dialogue_calls == 0, "player-seat inline dialogue must NOT touch the native goddess dialogue box")
                assert(ui.player_line ~= nil and ui.player_line.full == "「让我偷看第三杯！」", "player-seat inline dialogue must fire as a Darling line")
                assert(#executor.player_tricks_used >= 1 and executor.player_tricks_used[1].card_id == "DA_SkillItemV2_0001", "tricks_used must record card_id")

                -- Protocol v1.1 Hell Mode peek tests:
                -- (a) PEEK_DISABLED when goddess_can_peek=false
                ipc_client.goddess_can_peek = false
                executor:handle_command("goddess", {{
                    cmd_id = "c_peek_off", seq = 10, decision_id = "w1",
                    action = "peek", params = {{ window = "shuffle" }},
                }})
                local last_ack = ipc_client.pending_acks[#ipc_client.pending_acks]
                assert(last_ack.status == "error" and last_ack.error_code == "PEEK_DISABLED", "peek must return PEEK_DISABLED when off")

                -- (b) Enable Hell Mode, open post-shuffle window, peek() succeeds ONCE!
                ipc_client.goddess_can_peek = true
                executor:reset_turn_peek_state()
                local released_player_turn = false
                executor.pending_shuffle_release_fn = function()
                    released_player_turn = true
                    executor:set_phase("player_turn", {{ force_new_decision = true }})
                end
                local win_id = executor:open_goddess_shuffle_window()
                assert(win_id ~= nil and executor.goddess_optional_window.open == true, "shuffle window must open")
                executor:handle_command("goddess", {{
                    cmd_id = "c_peek_shuf", seq = 11, decision_id = win_id,
                    action = "peek", params = {{ window = "shuffle" }},
                }})
                last_ack = ipc_client.pending_acks[#ipc_client.pending_acks]
                assert(last_ack.status == "ok", "shuffle peek must succeed while window open")
                assert(executor.goddess_peeked_this_turn.shuffle == true, "goddess_peeked_this_turn.shuffle must flip true")
                assert(executor.shuffle_peek_memory ~= nil and #executor.shuffle_peek_memory.glasses == 3, "shuffle_peek_memory must capture 3 base drinks")
                executor:record_last_drinks()
                local snap_hell, _ = reader:read_snapshot(executor:get_runtime_context(), false)
                local ok_eh, path_hell = ipc_client:emit_state(snap_hell, "fp_hell")
                assert(ok_eh, "emit_state(hell) failed")

                -- (b2) 2nd peek in the same turn MUST fail with ALREADY_PEEKED_THIS_TURN!
                executor:handle_command("goddess", {{
                    cmd_id = "c_peek_dup", seq = 12, decision_id = win_id,
                    action = "peek", params = {{ window = "shuffle" }},
                }})
                last_ack = ipc_client.pending_acks[#ipc_client.pending_acks]
                assert(last_ack.status == "error" and last_ack.error_code == "ALREADY_PEEKED_THIS_TURN", "2nd peek in same turn must return ALREADY_PEEKED_THIS_TURN")

                -- (b3) pass_window closes shuffle window and immediately releases into player_turn!
                executor:handle_command("goddess", {{
                    cmd_id = "c_pass_win", seq = 13, decision_id = win_id,
                    action = "pass_window", params = {{}},
                }})
                last_ack = ipc_client.pending_acks[#ipc_client.pending_acks]
                assert(last_ack.status == "ok", "pass_window must succeed")
                assert(released_player_turn == true and executor.phase == "player_turn", "pass_window must release into player_turn")
                assert(executor.goddess_optional_window.open == false, "pass_window must close shuffle window")

                -- (c) Player commits select_glass -> late peek during goddess_turn MUST return PEEK_NOT_ALLOWED_IN_PHASE!
                executor:handle_command("player", {{
                    cmd_id = "c2", seq = 2, decision_id = executor.decision_id,
                    action = "select_glass", params = {{ glass_index = 0 }},
                }})
                assert(selected_glasses[1] == 0, "select_glass should select glass 0")
                executor:set_phase("goddess_turn", {{ force_new_decision = true }})
                executor:handle_command("goddess", {{
                    cmd_id = "c_peek_gturn", seq = 14, decision_id = executor.decision_id,
                    action = "peek", params = {{ window = "select" }},
                }})
                last_ack = ipc_client.pending_acks[#ipc_client.pending_acks]
                assert(last_ack.status == "error" and last_ack.error_code == "PEEK_NOT_ALLOWED_IN_PHASE", "goddess_turn peek must return PEEK_NOT_ALLOWED_IN_PHASE")

                executor:set_phase("player_respond_rule", {{ force_new_decision = true }})
                executor:handle_command("player", {{
                    cmd_id = "c3", seq = 3, decision_id = executor.decision_id,
                    action = "respond_rule_proposal", params = {{ decision = "reject" }},
                }})
                assert(choise_calls[1] == "right", "reject should click coin-cost right hand")

                -- (d) Regression tests for live deadlock fixes:
                -- (d1) close_goddess_optional_window() with nil arg MUST clear pending_shuffle_release_fn
                executor:reset_turn_peek_state()
                assert(executor.shuffle_window_offered_this_turn == false, "reset_turn_peek_state must clear shuffle_window_offered_this_turn")
                local w_reg = executor:open_goddess_shuffle_window()
                assert(w_reg ~= nil and executor.shuffle_window_offered_this_turn == true, "open_goddess_shuffle_window must mark offered")
                local stale_fired = false
                executor.pending_shuffle_release_fn = function() stale_fired = true end
                executor.pending_shuffle_release_deadline = os.clock() - 10.0
                executor:close_goddess_optional_window() -- nil arg!
                assert(executor.pending_shuffle_release_fn == nil, "close_goddess_optional_window(nil) MUST clear pending_shuffle_release_fn")
                assert(stale_fired == false, "close_goddess_optional_window(nil) MUST NOT fire stale release fn")

                -- (d2) set_phase('goddess_propose_rule') + tick_deferred() MUST NEVER clobber into player_turn
                executor.pending_shuffle_release_fn = function()
                    stale_fired = true
                    executor:set_phase("player_turn", {{ force_new_decision = true }})
                end
                executor.pending_shuffle_release_deadline = os.clock() - 10.0
                executor:set_phase("goddess_propose_rule", {{ force_new_decision = true }})
                executor:tick_deferred()
                assert(executor.phase == "goddess_propose_rule", "tick_deferred MUST NOT clobber goddess_propose_rule")
                assert(stale_fired == false, "stale shuffle timer MUST NOT fire after set_phase")

                -- (d3) read_dealt_drinks MUST return empty during goddess_propose_rule
                local dealt_during_rule = reader:read_dealt_drinks(main_game, executor:get_runtime_context())
                assert(#dealt_during_rule == 0, "dealt_drinks MUST be empty during goddess_propose_rule")

                -- (e) Regression tests for #231:
                -- (e1) play_trick_card MUST prefer OnSelected_Card over Run Skill Item V2 (and collapse WB Cards + FrameAfterSelectCard on Run Skill Item V2 fallback!)
                local trick_calls = {{}}
                local wb_cards_vis = 0
                local frame_after_vis = 0
                local tax_coin_hidden = false
                local mock_wb_cards = {{
                    IsValid = function() return true end,
                    SetVisibility = function(_, v) wb_cards_vis = v end,
                }}
                local mock_frame_after = {{
                    IsValid = function() return true end,
                    SetVisibility = function(_, v) frame_after_vis = v end,
                }}
                local mock_select_trick = {{
                    IsValid = function() return true end,
                    bIsActive = true,
                    ["WB Cards"] = mock_wb_cards,
                    FrameAfterSelectCard = mock_frame_after,
                    bTrickTaxCoinShown = true,
                    HideTrickTaxCoin = function() tax_coin_hidden = true end,
                    OnSelected_Card = function(_, asset) trick_calls[#trick_calls + 1] = "OnSelected_Card:" .. asset:GetFName():ToString() end,
                    ["Run Skill Item V2"] = function(_, asset) trick_calls[#trick_calls + 1] = "RunSkillItemV2:" .. asset:GetFName():ToString() end,
                }}
                executor.active_abilities.select_trick_card = mock_select_trick
                executor:set_phase("player_turn", {{ force_new_decision = true }})
                executor:handle_command("player", {{
                    cmd_id = "c_trick_native", seq = 4, decision_id = executor.decision_id,
                    action = "play_trick_card", params = {{ card_index = 0, target_glass = 2 }},
                }})
                assert(trick_calls[1] == "OnSelected_Card:DA_SkillItemV2_0001", "play_trick_card MUST prefer OnSelected_Card over Run Skill Item V2, got: " .. tostring(trick_calls[1]))
                mock_select_trick.bIsActive = false
                executor:tick_deferred()
                mock_select_trick.bIsActive = true

                -- Fallback path: if OnSelected_Card & WB_MainGame_SkillCard_C fail, Run Skill Item V2 MUST collapse WB Cards & FrameAfterSelectCard + HideTrickTaxCoin
                local orig_find_all = _G.FindAllOf
                _G.FindAllOf = function(cls)
                    if cls == "WB_MainGame_SkillCard_C" then return {{}} end
                    return orig_find_all(cls)
                end
                mock_select_trick.OnSelected_Card = nil
                executor:set_phase("player_turn", {{ force_new_decision = true }})
                executor:handle_command("player", {{
                    cmd_id = "c_trick_fallback", seq = 5, decision_id = executor.decision_id,
                    action = "play_trick_card", params = {{ card_index = 0, target_glass = 2 }},
                }})
                _G.FindAllOf = orig_find_all
                assert(trick_calls[2] == "RunSkillItemV2:DA_SkillItemV2_0001", "fallback must invoke Run Skill Item V2")
                assert(wb_cards_vis == 1, "Run Skill Item V2 fallback must collapse WB Cards (SetVisibility(1))")
                assert(frame_after_vis == 1, "Run Skill Item V2 fallback must collapse FrameAfterSelectCard (SetVisibility(1))")
                assert(tax_coin_hidden == true, "Run Skill Item V2 fallback must hide TrickTaxCoin")
                executor.active_abilities.select_trick_card = nil
                executor:tick_deferred()

                -- (e2) Goddess peek nerf: rule_selected_this_cycle=true -> PEEK_DISABLED_ON_RULE_TURN & goddess_peek_blocked_reason='rule_selection_turn'
                ipc_client.goddess_can_peek = true
                executor:reset_turn_peek_state()
                executor.rule_selected_this_cycle = true
                executor:set_phase("player_turn", {{ force_new_decision = true }})
                local snap_rule_sel, _ = reader:read_snapshot(executor:get_runtime_context(), false)
                assert(snap_rule_sel.table.goddess_peek_blocked_reason == "rule_selection_turn", "expected rule_selection_turn, got: " .. tostring(snap_rule_sel.table.goddess_peek_blocked_reason))
                local ok_ers, path_rule_sel = ipc_client:emit_state(snap_rule_sel, "fp_rule_sel")
                assert(ok_ers, "emit_state(rule_sel) failed")
                executor:handle_command("goddess", {{
                    cmd_id = "c_peek_rule_sel", seq = 15, decision_id = "w_rs",
                    action = "peek", params = {{ window = "shuffle" }},
                }})
                last_ack = ipc_client.pending_acks[#ipc_client.pending_acks]
                assert(last_ack.status == "error" and last_ack.error_code == "PEEK_DISABLED_ON_RULE_TURN", "rule_selection_turn peek MUST return PEEK_DISABLED_ON_RULE_TURN, got: " .. tostring(last_ack.error_code))

                -- (e3) Goddess peek nerf: active_rules non-empty -> PEEK_DISABLED_ON_RULE_TURN & goddess_peek_blocked_reason='rule_active_turn'
                executor.rule_selected_this_cycle = false
                local mock_fam_rule = {{
                    IsValid = function() return true end,
                    FamSkillID = 2,
                    SkillName = FText("三倍"),
                    GetFName = function() return FName("DA_FamSkillItem_0002") end,
                }}
                main_game.CurrentFamSkills = make_tarray({{ mock_fam_rule }})
                main_game.GetCurrentFamSkills = function() return make_tarray({{ mock_fam_rule }}) end
                local snap_rule_act, _ = reader:read_snapshot(executor:get_runtime_context(), false)
                assert(snap_rule_act.table.goddess_peek_blocked_reason == "rule_active_turn", "expected rule_active_turn, got: " .. tostring(snap_rule_act.table.goddess_peek_blocked_reason))
                local ok_era, path_rule_act = ipc_client:emit_state(snap_rule_act, "fp_rule_act")
                assert(ok_era, "emit_state(rule_act) failed")
                executor:handle_command("goddess", {{
                    cmd_id = "c_peek_rule_act", seq = 16, decision_id = "w_ra",
                    action = "peek", params = {{ window = "shuffle" }},
                }})
                last_ack = ipc_client.pending_acks[#ipc_client.pending_acks]
                assert(last_ack.status == "error" and last_ack.error_code == "PEEK_DISABLED_ON_RULE_TURN", "rule_active_turn peek MUST return PEEK_DISABLED_ON_RULE_TURN, got: " .. tostring(last_ack.error_code))

                -- Also verify state_reader fallback when runtime_ctx omits goddess_peek_blocked_reason while active_rules > 0
                local rctx_no_reason = executor:get_runtime_context()
                rctx_no_reason.goddess_peek_blocked_reason = nil
                local snap_sr_fb, _ = reader:read_snapshot(rctx_no_reason, false)
                assert(snap_sr_fb.table.goddess_peek_blocked_reason == "rule_active_turn", "state_reader must infer rule_active_turn when active_rules > 0")

                -- Clear active_rules -> goddess_peek_blocked_reason returns to json.null
                local json_mod = require("json")
                main_game.CurrentFamSkills = make_tarray({{}})
                main_game.GetCurrentFamSkills = function() return make_tarray({{}}) end
                local snap_rule_clr, _ = reader:read_snapshot(executor:get_runtime_context(), false)
                assert(snap_rule_clr.table.goddess_peek_blocked_reason == json_mod.null, "goddess_peek_blocked_reason must be json.null when no rule turn/active rules")

                -- Continue at zero searches. Cancelling the stool prompt leaves bIsInteracted set.
                do
                    local find, pure = _G.FindFirstOf, ipc_client.is_pure_battle_mode
                    ipc_client.is_pure_battle_mode = function() return false end
                    local count, resumed = 0, true
                    local search = {{
                        IsValid = function() return true end, IsInGamePhase = function() return true end,
                        IsResumedFromSave = function() return resumed end,
                        bIsWon = true, CurrentCanSearchCount = 0,
                    }}
                    local spot = {{
                        IsValid = function() return true end, bIsFocused = true, InteractPointID = 13,
                        CanAcceptInteractInput = function() return true end,
                        InteractPointData = {{ bIsSpendSearchCost = false, RequiredCoin = 0 }},
                        Interacted = function(self)
                            if search.CurrentCanSearchCount > 0 and not self.bIsInteracted then
                                self.bIsInteracted = true
                                count = count + 1
                            end
                        end,
                    }}
                    local subs = {{
                        BCS_SearchModeSubsystem = search,
                        BCS_InputLockSubsystem = {{ IsValid = spot.IsValid, IsInputLocked = function() return false end }},
                        GA_SearchMode_Player_SearchInteractObject_C = {{ IsValid = spot.IsValid, ["Current Intractable Object"] = spot }},
                    }}
                    _G.FindFirstOf = function(cls) return subs[cls] or find(cls) end
                    executor:resume_free_interaction()
                    search.CurrentInteractingObject = spot
                    executor:resume_free_interaction()
                    assert(count == 1, "do not restart a live dialogue")
                    search.CurrentInteractingObject = nil
                    executor:resume_free_interaction()
                    assert(count == 2 and search.CurrentCanSearchCount == 0, "talk again after continuing exploration")
                    spot.InteractPointID = 14
                    executor:resume_free_interaction()
                    assert(count == 3 and search.CurrentCanSearchCount == 0, "free door after bar talk")
                    spot.InteractPointID = 5
                    executor:resume_free_interaction()
                    assert(count == 3 and spot.bIsInteracted, "never rearm a used reward")
                    spot.bIsInteracted = false
                    spot.InteractPointData.RewardEffects = make_tarray({{ {{}} }})
                    executor:resume_free_interaction()
                    assert(count == 3, "a reward is not a free prompt")
                    spot.InteractPointData.RewardEffects = make_tarray({{}})
                    executor:resume_free_interaction()
                    assert(count == 4 and search.CurrentCanSearchCount == 0, "other free prompts also work")
                    spot.bIsInteracted = false
                    spot.InteractPointData.RequiredCoin = 10
                    executor:resume_free_interaction()
                    spot.InteractPointData.RequiredCoin = 0
                    spot.InteractPointData.bIsSpendSearchCost = true
                    executor:resume_free_interaction()
                    spot.InteractPointData.bIsSpendSearchCost = false
                    resumed = false
                    executor:resume_free_interaction()
                    resumed, search.CurrentCanSearchCount = true, 2
                    executor:resume_free_interaction()
                    assert(count == 4 and search.CurrentCanSearchCount == 2, "paid searches and normal input stay native")

                    -- Batch D fail-first E-key hardening regressions:
                    -- 1. nil InteractPointData must return safely without crashing
                    search.CurrentCanSearchCount = 0
                    spot.bIsInteracted = false
                    local saved_ipd = spot.InteractPointData
                    spot.InteractPointData = nil
                    local ok_nil_ipd, err_nil_ipd = pcall(function() executor:resume_free_interaction() end)
                    assert(ok_nil_ipd == true, "E-key with nil InteractPointData must not crash: " .. tostring(err_nil_ipd))
                    spot.InteractPointData = saved_ipd

                    -- 2. Repeatable spot ID with SoulID / RewardEffects must NEVER rearm a one-time reward!
                    spot.InteractPointID = 13 -- repeatable Stool ID
                    spot.bIsInteracted = true
                    spot.InteractPointData.RewardEffects = make_tarray({{ {{}} }})
                    executor:resume_free_interaction()
                    assert(count == 4 and spot.bIsInteracted == true and search.CurrentCanSearchCount == 0,
                        "repeatable spot with RewardEffects must never rearm one-time reward")
                    spot.InteractPointData.RewardEffects = make_tarray({{}})
                    spot.InteractPointData.SoulID = FName("SOULS_UNIQUE_HOPE01")
                    executor:resume_free_interaction()
                    assert(count == 4 and spot.bIsInteracted == true and search.CurrentCanSearchCount == 0,
                        "repeatable spot with SoulID must never rearm one-time reward")
                    spot.InteractPointData.SoulID = nil

                    -- 3. Throwing spot:Interacted() must NOT escape hook and must restore CurrentCanSearchCount & bIsInteracted
                    spot.InteractPointID = 13
                    spot.bIsInteracted = true
                    search.CurrentCanSearchCount = 0
                    local orig_interacted = spot.Interacted
                    spot.Interacted = function() error("injected Interacted failure") end
                    local ok_throw, err_throw = pcall(function() executor:resume_free_interaction() end)
                    assert(ok_throw == true, "E-key must catch Interacted error safely, got: " .. tostring(err_throw))
                    assert(search.CurrentCanSearchCount == 0 and spot.bIsInteracted == true,
                        "E-key failure must restore CurrentCanSearchCount=0 and bIsInteracted=true")
                    spot.Interacted = orig_interacted

                    _G.FindFirstOf, ipc_client.is_pure_battle_mode = find, pure
                end

                -- Batch D fail-first draw hand-limit override & discard temp card interrupt cleanup regressions:
                do
                    local orig_find = _G.FindFirstOf
                    local orig_loop = _G.LoopInGameThreadWithDelay
                    local orig_clock = os.clock
                    local fake_t = 5000.0
                    os.clock = function() return fake_t end
                    _G.LoopInGameThreadWithDelay = function() end
                    local fake_hyp_asset = {{ IsValid = function() return true end, SkillItemID = 9999, GetFName = function() return FName("MOD_HYPNOSIS_DISPLAY") end }}
                    local items_list = {{ card0, card4 }}
                    local prog_d = {{
                        IsValid = function() return true end,
                        BaseHandLimit = 2,
                        CurrentSkillItems = items_list,
                        GetHandLimit = function(self) return self.BaseHandLimit end,
                        GetCurrentSkillItems = function() return items_list end,
                        RemoveCurrentSkillItem = function(_, target)
                            for i = #items_list, 1, -1 do
                                if items_list[i] == target then
                                    table.remove(items_list, i)
                                    return true
                                end
                            end
                            return false
                        end,
                    }}
                    _G.FindFirstOf = function(cls)
                        if cls == "BCS_PlayerProgressSubsystem" then return prog_d end
                        return orig_find(cls)
                    end
                    local orig_hyp_disp = ui.hypnosis_display_asset
                    ui.hypnosis_display_asset = function() return fake_hyp_asset end
                    local orig_player_active = ipc_client.is_seat_mcp_active
                    local orig_ff = ipc_client.is_fast_forward
                    ipc_client.is_seat_mcp_active = function(_, seat) return seat == "goddess" end
                    ipc_client.is_fast_forward = function() return false end
                    executor.directives.mod_hand = {{ {{ id = "MOD_HYPNOSIS" }} }}

                    -- 1. bind_native_discard error mid-call MUST restore BaseHandLimit and clear native_discard
                    executor:reserve_draw_slot()
                    assert(prog_d.BaseHandLimit == 1, "reserve_draw_slot lowers BaseHandLimit by 1")
                    local throwing_hand = {{
                        IsValid = function() return true end,
                        SyncHandCards = function() error("injected SyncHandCards error") end,
                        DiscardSelection = {{ Init = function() end }},
                        RefreshDiscardVisuals = function() end,
                    }}
                    local ok_bind, err_bind = pcall(function() executor:bind_native_discard(throwing_hand) end)
                    assert(ok_bind == true, "bind_native_discard must isolate error: " .. tostring(err_bind))
                    assert(prog_d.BaseHandLimit == 2 and executor.draw_reservation == nil and executor.native_discard == nil,
                        "bind_native_discard failure must restore BaseHandLimit=2 and clean native_discard")

                    -- 2. Stale defer_gt(0, release_draw_slot) from draw #1 MUST NOT release draw #2's reservation!
                    local ok_hand = {{
                        IsValid = function() return true end,
                        SyncHandCards = function() end,
                        DiscardSelection = {{ Init = function() end, CanConfirm = function() return true end, IsSelected = function() return false end }},
                        RefreshDiscardVisuals = function() end,
                    }}
                    executor:reserve_draw_slot()
                    executor:bind_native_discard(ok_hand) -- queues defer_gt(0) to release reservation #1
                    executor:release_draw_slot() -- manually released early (e.g. draw #1 ended)
                    executor.native_discard = nil
                    executor:reserve_draw_slot() -- reservation #2 starts
                    assert(prog_d.BaseHandLimit == 1, "reservation #2 lowered BaseHandLimit to 1")
                    fake_t = fake_t + 1.0
                    executor:tick_deferred() -- fires draw #1's stale release_draw_slot callback
                    assert(prog_d.BaseHandLimit == 1 and executor.draw_reservation ~= nil,
                        "stale draw #1 release callback MUST NOT release draw #2's BaseHandLimit reservation!")
                    executor:release_draw_slot()
                    assert(prog_d.BaseHandLimit == 2, "explicit release restores BaseHandLimit to 2")

                    -- 3. begin_native_discard interrupted by on_match_ended MUST remove fake temp card from CurrentSkillItems!
                    executor:reserve_draw_slot()
                    executor:bind_native_discard(ok_hand)
                    executor:begin_native_discard(ok_hand)
                    assert(#items_list == 3 and items_list[3] == fake_hyp_asset, "begin_native_discard appended temp hypnosis asset")
                    executor:on_match_ended("interrupted_discard")
                    assert(#items_list == 2 and executor.native_discard == nil and prog_d.BaseHandLimit == 2,
                        "interrupted discard on_match_ended MUST remove temp hypnosis asset from CurrentSkillItems and restore BaseHandLimit")

                    -- 4. Pure Battle disk save-guard restore task MUST survive on_match_ended / on_left_match!
                    local disk_restored = 0
                    local orig_restore_disk = executor.restore_save_guard_disk_now
                    executor.restore_save_guard_disk_now = function()
                        disk_restored = disk_restored + 1
                        return true, "ok"
                    end
                    executor.pb_disk_guard = {{ flag_path = "{tmp2_posix}/pb_guard_test.flag", closing = false }}
                    local f_flag = io.open(executor.pb_disk_guard.flag_path, "wb")
                    if f_flag then f_flag:write("1"); f_flag:close() end
                    executor:schedule_save_guard_disk_restore("batch_d_test", false)
                    executor:on_match_ended("pb_exit")
                    executor:on_left_match()
                    fake_t = fake_t + 1.0
                    executor:tick_deferred()
                    assert(disk_restored >= 1, "independent save-guard disk restore task MUST survive match end/exit")
                    os.remove(executor.pb_disk_guard.flag_path)
                    executor.pb_disk_guard = nil
                    executor.restore_save_guard_disk_now = orig_restore_disk

                    executor.directives.mod_hand = {{}}
                    ui.hypnosis_display_asset = orig_hyp_disp
                    ipc_client.is_seat_mcp_active = orig_player_active
                    ipc_client.is_fast_forward = orig_ff
                    _G.FindFirstOf = orig_find
                    _G.LoopInGameThreadWithDelay = orig_loop
                    os.clock = orig_clock
                end

                -- (e4) Bell of Confusion (0005 错乱之钟) multi-glass Goddess replay regression:
                -- Pre-hold synchronous cancel MUST fire before commit, MUST NOT cancel the 2nd GA_Fam_SelectGlass_C
                -- inside a committed SelectGlassBartender replay, and TakeSelectedGlass MUST preserve both glasses!
                local reg_hooks = {{}}
                local orig_reg = _G.RegisterHook
                local orig_sfo = _G.StaticFindObject
                _G.RegisterHook = function(fn, pre, post)
                    reg_hooks[fn] = {{ pre = pre, post = post }}
                end
                _G.StaticFindObject = function(path)
                    if type(path) == "string" and (path:find("GA_Fam_SelectGlass", 1, true)
                        or path:find("SelectGlassBartender", 1, true) or path:find("SelectTrickCard", 1, true)) then
                        return {{ IsValid = function() return true end }}
                    end
                    return nil
                end
                executor:install_cpp_override_hooks()
                executor:install_blueprint_ability_hooks()
                _G.RegisterHook = orig_reg
                _G.StaticFindObject = orig_sfo

                -- 兴奋剂 remains in settlement until the native movie completes, even after timer/watchdog deadlines.
                local movie_hook = reg_hooks[config.assets.state_abilities.select_trick_card .. ":On End Skill Item Movie"].pre
                local movie_context = {{ get = function() return mock_select_trick end }}
                local old_items = progress_sub.GetCurrentSkillItems
                local old_clock, old_loop = os.clock, _G.LoopInGameThreadWithDelay
                local movie_now, movie_plays = 100.0, 0
                os.clock = function() return movie_now end
                _G.LoopInGameThreadWithDelay = function() end
                local card7 = {{
                    IsValid = function() return true end,
                    SkillItemID = 7,
                    GetFName = function() return FName("DA_SkillItemV2_0007") end,
                }}
                progress_sub.GetCurrentSkillItems = function() return make_tarray({{ card7 }}) end
                mock_select_trick.OnSelected_Card = function()
                    movie_plays = movie_plays + 1
                    wb_cards_vis = 1
                end
                mock_wb_cards.IsVisible = function() return wb_cards_vis == 0 end
                executor.active_abilities.select_trick_card = mock_select_trick
                local function play_doping(id)
                    executor:handle_command("player", {{
                        cmd_id = "c_doping", seq = 16, decision_id = id,
                        action = "play_trick_card", params = {{ card_index = 0 }},
                    }})
                end
                local original_id = executor:set_phase("player_turn", {{ force_new_decision = true }})
                play_doping(original_id)
                assert(movie_plays == 1 and executor.phase == "round_settlement", "Doping starts one native movie")
                for _, elapsed in ipairs({{ 2.4, 7.0 }}) do
                    movie_now = 100 + elapsed
                    executor:tick_deferred()
                    executor:tick_pure_battle_mode()
                    play_doping(original_id)
                    local blocked = executor:get_runtime_context()
                    assert(movie_plays == 1 and blocked.decision_id == nil and blocked.active_seat == nil,
                        "Doping must block the next card through timer/watchdog deadlines")
                end
                movie_hook(movie_context)
                movie_hook(movie_context)
                executor:tick_deferred()
                local resumed_id = executor.decision_id
                assert(executor.phase == "player_turn" and resumed_id ~= nil and resumed_id ~= original_id,
                    "native movie completion publishes the next Player decision")
                movie_hook(movie_context)
                assert(executor.decision_id == resumed_id, "duplicate movie callback cannot mint another decision")
                play_doping(resumed_id)
                movie_now = 114
                executor:tick_deferred()
                assert(executor.decision_id == nil, "missing movie callback still waits for native readiness")
                wb_cards_vis = 0
                executor:tick_deferred()
                assert(executor.phase == "player_turn" and executor.decision_id ~= resumed_id,
                    "restoring the native hand after a missed callback recovers the decision")
                progress_sub.GetCurrentSkillItems = old_items
                os.clock, _G.LoopInGameThreadWithDelay = old_clock, old_loop
                executor.active_abilities.select_trick_card = nil

                local fam_act_key = config.assets.goddess_abilities.select_glass .. ":K2_ActivateAbility"
                local fam_sel_key = config.assets.goddess_abilities.select_glass .. ":Select"
                local bt_end_key = config.assets.state_abilities.select_glass_bartender .. ":K2_OnEndAbility"
                local take_key = "/Script/Bacchus.BCS_GlassPlacementHandler:TakeSelectedGlass"
                assert(reg_hooks[fam_act_key] and reg_hooks[fam_sel_key] and reg_hooks[bt_end_key] and reg_hooks[take_key], "Bell of Confusion hooks must register")

                -- 1) Pre-hold (before MCP commit): GA_Fam_SelectGlass_C MUST be cancelled synchronously!
                executor.goddess_select_replay_active = false
                executor.buffered_goddess_glass = nil
                local pre_cancelled = false
                local fam_pre = {{ IsValid = function() return true end, K2_CancelAbility = function() pre_cancelled = true end }}
                reg_hooks[fam_act_key].pre({{ get = function() return fam_pre end }})
                assert(pre_cancelled == true, "Pre-hold GA_Fam_SelectGlass_C MUST be cancelled synchronously")

                -- 2) Committed replay: 1st glass applies buffered_goddess_glass; 2nd glass (Bell of Confusion) MUST NOT cancel or nil!
                local mock_bt_ab = {{ IsValid = function() return true end }}
                executor.active_abilities.select_glass_bartender = mock_bt_ab
                executor.goddess_select_replay_active = true
                executor.buffered_goddess_glass = g1
                executor.committed_goddess_glass = g1
                local g1_cancelled = false
                local fam_1 = {{ IsValid = function() return true end, K2_CancelAbility = function() g1_cancelled = true end }}
                reg_hooks[fam_act_key].pre({{ get = function() return fam_1 end }})
                assert(g1_cancelled == false, "1st GA_Fam_SelectGlass_C during replay MUST NOT cancel")
                local sel1_val = g2
                reg_hooks[fam_sel_key].pre(nil, {{ get = function() return sel1_val end, set = function(_, v) sel1_val = v end }})
                assert(sel1_val == g1 and executor.buffered_goddess_glass == nil, "1st Select MUST override to buffered g1 and clear buffer")

                -- 2nd GA_Fam_SelectGlass_C fires after buffer cleared (Bell of Confusion 2nd drink)
                local g2_cancelled = false
                local fam_2 = {{ IsValid = function() return true end, K2_CancelAbility = function() g2_cancelled = true end }}
                reg_hooks[fam_act_key].pre({{ get = function() return fam_2 end }})
                assert(g2_cancelled == false, "2nd GA_Fam_SelectGlass_C during Bell of Confusion replay MUST NOT cancel!")
                local sel2_val = g2
                reg_hooks[fam_sel_key].pre(nil, {{ get = function() return sel2_val end, set = function(_, v) sel2_val = v end }})
                assert(sel2_val == g2, "2nd Select during Bell of Confusion replay MUST preserve remaining glass g2 (not nil)!")

                -- 3) TakeSelectedGlass when both g1 & g2 are SelectedBy bartender MUST NOT deselect g2!
                local g2_deselected = false
                g1.SelectedBy = bartender_actor
                g1.IsSelected = true
                g2.SelectedBy = bartender_actor
                g2.IsSelected = true
                g2.Deselect = function() g2_deselected = true; g2.SelectedBy = nil; g2.IsSelected = false end
                reg_hooks[take_key].pre({{ get = function() return glass_handler end }}, {{ get = function() return bartender_actor end }})
                assert(g2_deselected == false and g2.SelectedBy == bartender_actor, "TakeSelectedGlass MUST preserve 2nd Bell of Confusion glass when MCP glass is already selected!")
                g1.SelectedBy = nil; g1.IsSelected = false
                g2.SelectedBy = nil; g2.IsSelected = false

                -- 4) SelectGlassBartender:K2_OnEndAbility resets goddess_select_replay_active -> next turn pre-hold cancel re-armed!
                reg_hooks[bt_end_key].pre({{ get = function() return mock_bt_ab end }})
                assert(executor.goddess_select_replay_active == false, "SelectGlassBartender K2_OnEndAbility MUST reset goddess_select_replay_active")

                -- 5) Anti-X-Ray check: player picks up glass g0 (opened_to_player=true) and g1 (blind-picked, opened_to_player=false)
                -- BEFORE clinking/drinking -> consumed=true MUST NOT leak drink_id/drink_name/abv/modifiers to Goddess!
                local json_mod = require("json")
                g0.IsSelectedByDrinker = function() return true end
                g1.IsSelectedByDrinker = function() return true end
                local snap_sel_body, _ = reader:read_snapshot(executor:get_runtime_context(), false)
                local g_view_sel = reader.project_seat_view(snap_sel_body, "goddess", false)
                assert(snap_sel_body.table.glasses[1].consumed == true and snap_sel_body.table.glasses[1].known_by_player == true, "Opened picked glass stays known_by_player")
                assert(snap_sel_body.table.glasses[1].known_by_goddess == false and snap_sel_body.table.glasses[1].effects_known_by_goddess == false, "Picked glass MUST NOT leak to goddess before clink!")
                assert(snap_sel_body.table.glasses[2].consumed == true and snap_sel_body.table.glasses[2].known_by_player == false and snap_sel_body.table.glasses[2].known_by_goddess == false, "Blind-picked glass MUST stay hidden from BOTH seats before clink!")
                assert(snap_sel_body.table.glasses[2].drink_id == json_mod.null and snap_sel_body.table.glasses[2].abv == json_mod.null, "Blind-picked glass MUST be stripped at Lua source!")
                assert(g_view_sel.glasses[1].consumed == true and g_view_sel.glasses[1].known == false and g_view_sel.glasses[1].drink_id == json_mod.null and g_view_sel.glasses[1].abv == json_mod.null, "Lua goddess_view MUST hide player-opened picked glass before clink!")
                assert(g_view_sel.glasses[2].consumed == true and g_view_sel.glasses[2].known == false and g_view_sel.glasses[2].drink_id == json_mod.null and g_view_sel.glasses[2].abv == json_mod.null, "Lua goddess_view MUST hide blind-picked glass before clink!")
                g0.IsSelectedByDrinker = function() return false end
                g1.IsSelectedByDrinker = function() return false end

                -- 6) Duplicate / 6-glass transition dedupe check: lingering stale glass actors + duplicate pointers
                -- in GlassesOnBoard MUST resolve strictly to the 3 canonical Left/Center/Right glasses!
                local stale_a = {{
                    IsValid = function() return true end,
                    GetAddress = function() return 9001 end,
                    DrinkData = d2,
                    IsSelectedByDrinker = function() return false end,
                    IsHidden = function() return false end,
                }}
                local stale_b = {{
                    IsValid = function() return true end,
                    GetAddress = function() return 9002 end,
                    DrinkData = d1,
                    IsSelectedByDrinker = function() return false end,
                    IsHidden = function() return false end,
                }}
                local stale_c = {{
                    IsValid = function() return true end,
                    GetAddress = function() return 9003 end,
                    DrinkData = d0,
                    IsSelectedByDrinker = function() return false end,
                    IsHidden = function() return false end,
                }}
                local orig_board = glass_handler.GlassesOnBoard
                glass_handler.GetGlassLeft = function() return g0 end
                glass_handler.GetGlassCenter = function() return g1 end
                glass_handler.GetGlassRight = function() return g2 end
                glass_handler.GlassesOnBoard = make_tarray({{ stale_a, g0, g0, stale_b, g1, stale_c, g2 }})
                local dedup_glasses, _ = reader:read_glasses(main_game, true, executor:get_runtime_context())
                assert(#dedup_glasses == 3, "6-glass transition MUST filter to exactly 3 canonical glasses, got " .. tostring(#dedup_glasses))
                assert(dedup_glasses[1].position == "left" and dedup_glasses[2].position == "center" and dedup_glasses[3].position == "right", "Canonical 3-glass positions must be left/center/right")
                glass_handler.GlassesOnBoard = orig_board

                -- Server session rotation resets next_cmd_seq to 1
                ipc_client.next_cmd_seq.player = 9
                ipc_client.next_cmd_seq.goddess = 7

                return path_fow, path_omni, path_hell, path_rule_sel, path_rule_act, ipc_client
            end
            """
        )
        path_fow_s, path_omni_s, path_hell_s, path_rule_sel_s, path_rule_act_s, lua_ipc_obj = lua_ue_mock()

        snap_fow = RawStateSnapshot.model_validate_json(Path(path_fow_s).read_text(encoding="utf-8"))
        snap_omni = RawStateSnapshot.model_validate_json(Path(path_omni_s).read_text(encoding="utf-8"))
        snap_hell = RawStateSnapshot.model_validate_json(Path(path_hell_s).read_text(encoding="utf-8"))
        raw_rule_sel = json.loads(Path(path_rule_sel_s).read_text(encoding="utf-8"))
        raw_rule_act = json.loads(Path(path_rule_act_s).read_text(encoding="utf-8"))
        snap_rule_sel = RawStateSnapshot.model_validate_json(Path(path_rule_sel_s).read_text(encoding="utf-8"))
        snap_rule_act = RawStateSnapshot.model_validate_json(Path(path_rule_act_s).read_text(encoding="utf-8"))
        assert raw_rule_sel["table"]["goddess_peek_blocked_reason"] == "rule_selection_turn"
        assert raw_rule_act["table"]["goddess_peek_blocked_reason"] == "rule_active_turn"
        assert json.loads(Path(path_fow_s).read_text(encoding="utf-8"))["table"]["goddess_peek_blocked_reason"] is None
        if hasattr(snap_rule_sel.table, "goddess_peek_blocked_reason"):
            assert snap_rule_sel.table.goddess_peek_blocked_reason == "rule_selection_turn"
            assert snap_rule_act.table.goddess_peek_blocked_reason == "rule_active_turn"
            assert snap_fow.table.goddess_peek_blocked_reason is None

        # Verify Protocol v1.1 Hell Mode snapshot schema (Pydantic validated!)
        assert snap_hell.protocol_version == "1.2"
        assert snap_hell.goddess_optional_window is not None and snap_hell.goddess_optional_window.open is True
        assert snap_hell.table.goddess_peeked_this_turn.shuffle is True
        assert snap_hell.table.goddess_peeked_this_turn.select is False
        assert snap_hell.table.reroll_cost == 0
        assert snap_hell.table.reroll_cost_schedule == [0, 40, 80, 120, 160, 200]
        assert snap_hell.table.rule_change_cost == 40
        assert snap_hell.table.dealt_drinks is not None and len(snap_hell.table.dealt_drinks) == 3
        assert [g.position for g in snap_hell.table.glasses] == ["left", "center", "right"]
        assert all(g.peeked_by_goddess is True and g.effects_known_by_goddess is False for g in snap_hell.table.glasses)
        assert snap_hell.table.glasses[2].drink_id == "DA_Drink_0030" and snap_hell.table.glasses[2].abv_default == 70
        assert snap_hell.goddess.shuffle_peek_memory is not None and len(snap_hell.goddess.shuffle_peek_memory["glasses"]) == 3
        assert any(ev.type == "goddess_peeked" and ev.data.get("window") == "shuffle" for ev in snap_hell.events)
        assert len(snap_hell.player.drink_history) == 1 and len(snap_hell.goddess.drink_history) == 1
        assert snap_hell.player.special_drinks_drunk == ["DA_Drink_0030"]
        assert len(snap_hell.player.tricks_used) >= 1 and snap_hell.player.tricks_used[0]["card_id"] == "DA_SkillItemV2_0001"

        # Verify source-level Fog of War + canonical 0/1/2 indices + live ABV/TP + pure_battle_mode + fast_forward=False!
        assert snap_fow.game.pure_battle_mode is True
        assert snap_fow.game.fast_forward is False, "pure_battle_mode=True MUST keep fast_forward=False by default!"
        assert len(snap_fow.table.glasses) == 3
        assert [g.index for g in snap_fow.table.glasses] == [0, 1, 2]
        assert snap_fow.table.glasses[0].drink_id == "DA_Drink_0010"
        assert snap_fow.table.glasses[0].drink_name == "龙舌兰"
        assert snap_fow.table.glasses[0].abv == 40
        assert snap_fow.table.glasses[0].tp == 80
        assert snap_fow.table.glasses[1].drink_id is None, "Unopened glass #1 with stale bIsKnownTo*=true MUST stay hidden!"
        assert snap_fow.table.glasses[1].known_by_player is False and snap_fow.table.glasses[1].known_by_goddess is False
        assert snap_fow.table.glasses[2].drink_id is None, "Hidden glass #2 MUST be stripped at Lua source when omniscient=false"
        assert snap_fow.table.glasses[2].abv is None
        assert snap_fow.table.glasses[2].tp is None
        assert snap_fow.table.glasses[2].effects == []

        # Verify omniscient=true reveals glass #2
        assert snap_omni.table.glasses[2].drink_id == "DA_Drink_0030"
        assert snap_omni.table.glasses[2].drink_name == "苦艾酒"
        assert snap_omni.table.glasses[2].abv == 70

        # Verify ui_settings_seq bidirectional sync + full 3-state cycle (hell -> off -> fair -> hell) + fast_forward anti-bounce-back!
        m_off = lua_ipc_obj.cycle_goddess_mode(lua_ipc_obj)
        assert m_off == "off" and lua_ipc_obj.goddess_can_peek is False
        m_fair = lua_ipc_obj.cycle_goddess_mode(lua_ipc_obj)
        assert m_fair == "fair" and lua_ipc_obj.goddess_can_peek is False
        mode1 = lua_ipc_obj.cycle_goddess_mode(lua_ipc_obj)
        assert mode1 == "hell" and lua_ipc_obj.goddess_can_peek is True
        lua_ipc_obj.toggle_global_pause(lua_ipc_obj)
        assert lua_ipc_obj.get_goddess_mode(lua_ipc_obj) == "hell"
        lua_ipc_obj.toggle_global_pause(lua_ipc_obj)
        assert lua_ipc_obj.is_fast_forward(lua_ipc_obj) is False
        ff_on = lua_ipc_obj.toggle_fast_forward(lua_ipc_obj)
        assert ff_on is True and lua_ipc_obj.is_fast_forward(lua_ipc_obj) is True
        pending_seq = int(lua_ipc_obj.ui_settings_seq)
        assert pending_seq >= 1

        # A previous run left ACK 7 on disk. It cannot acknowledge this game's first clicks.
        previous = ControlFile(
            server_session_id="srv_mock_A",
            updated_at=now2 - 86400,
            ui_settings_bridge_id="previous_game",
            ui_settings_ack_seq=7,
        )
        (tmp2_dir / "control.json").write_text(previous.model_dump_json(), encoding="utf-8")
        lua_ipc_obj.poll_control(lua_ipc_obj)
        assert lua_ipc_obj.get_goddess_mode(lua_ipc_obj) == "hell"
        assert lua_ipc_obj.is_fast_forward(lua_ipc_obj) is True

        # Stale control.json with lower ui_settings_ack_seq MUST NOT revert goddess_can_peek or fast_forward!
        ctrl_stale = ControlFile(
            server_session_id="srv_mock_A",
            updated_at=now2 + 0.5,
            ui_settings_bridge_id=lua_ipc_obj.bridge_session_id,
            pure_battle_mode=False,
            fast_forward=False,
            goddess_can_peek=False,
            ui_settings_ack_seq=pending_seq - 1,
            debug=DebugControl(omniscient=False),
            seats=ControlSeats(),
        )
        (tmp2_dir / "control.json").write_text(ctrl_stale.model_dump_json(), encoding="utf-8")
        lua_ipc_obj.poll_control(lua_ipc_obj)
        assert lua_ipc_obj.goddess_can_peek is True, "Stale control.json bounced back local UI goddess_can_peek!"
        assert lua_ipc_obj.is_fast_forward(lua_ipc_obj) is True, "Stale control.json bounced back local UI fast_forward!"

        # Once control.json acknowledges ui_settings_ack_seq >= pending_seq, server sync resumes cleanly
        ctrl_acked = ControlFile(
            server_session_id="srv_mock_A",
            updated_at=now2 + 0.8,
            ui_settings_bridge_id=lua_ipc_obj.bridge_session_id,
            pure_battle_mode=False,
            fast_forward=False,
            goddess_can_peek=False,
            ui_settings_ack_seq=pending_seq,
            debug=DebugControl(omniscient=False),
            seats=ControlSeats(),
        )
        (tmp2_dir / "control.json").write_text(ctrl_acked.model_dump_json(), encoding="utf-8")
        lua_ipc_obj.poll_control(lua_ipc_obj)
        assert lua_ipc_obj.goddess_can_peek is False
        assert lua_ipc_obj.is_fast_forward(lua_ipc_obj) is False

        # Verify server_session_id rotation resets next_cmd_seq to 1
        ctrl_rotated = ControlFile(
            server_session_id="srv_mock_B_restarted",
            updated_at=now2 + 1.0,
            ui_settings_ack_seq=pending_seq,
            debug=DebugControl(omniscient=False),
            seats=ControlSeats(),
        )
        (tmp2_dir / "control.json").write_text(ctrl_rotated.model_dump_json(), encoding="utf-8")
        lua_ipc_obj.poll_control(lua_ipc_obj)
        assert lua_ipc_obj.server_session_id == "srv_mock_B_restarted"
        assert lua_ipc_obj.next_cmd_seq["player"] == 1
        assert lua_ipc_obj.next_cmd_seq["goddess"] == 1

    print("[PASS] Mock UE 5.8 UObject suite (source-level Fog of War, trick/glass/rule actions, inline dialogue, session rotation) verified.")

    errors.extend(_run_hand_overflow_discard_suite(lua, RawStateSnapshot, ControlFile, ControlSeats, DebugControl, SeatLease))
    from verify_save_guard import run_save_guard_suite
    run_save_guard_suite(lua)
    errors.extend(_run_ui_immersion_suite(lua))
    errors.extend(_run_menu_entry_suite(lua))
    errors.extend(_run_directives_suite(lua))
    return errors


def check_ui_routing_static() -> list[str]:
    """UI immersion redesign static guards (docs/ui_immersion_redesign_spec.md §5)."""
    errors: list[str] = []
    hotkeys_src = (SCRIPTS_DIR / "hotkeys.lua").read_text(encoding="utf-8")
    ui_src = (SCRIPTS_DIR / "ui_immersion.lua").read_text(encoding="utf-8")

    if "show_fallback_subtitle(" in hotkeys_src:
        errors.append("hotkeys.lua must use show_system_toast, not show_fallback_subtitle(")

    def fn_body(src: str, signature: str) -> str:
        start = src.find(signature)
        if start < 0:
            return ""
        nxt = src.find("\nfunction ", start + len(signature))
        return src[start: nxt if nxt > 0 else len(src)]

    bar_body = fn_body(ui_src, "function ui_immersion:on_bar_button_clicked(")
    if not bar_body:
        errors.append("ui_immersion.lua: on_bar_button_clicked not found")
    elif "show_fallback_subtitle(" in bar_body:
        errors.append("ui_immersion.lua: on_bar_button_clicked must use show_system_toast, not show_fallback_subtitle(")

    dlg_body = fn_body(ui_src, "function ui_immersion:show_dialogue(")
    p_start = dlg_body.find('if seat == "player" then')
    p_end = dlg_body.find('if seat ~= "goddess" then', p_start + 1)
    if p_start < 0 or p_end < 0:
        errors.append("ui_immersion.lua: show_dialogue must route seat == \"player\" before the goddess path")
    else:
        player_branch = dlg_body[p_start:p_end]
        for banned in ("ChangeCurrentDialogueText", "SetDialogueVisible", "play_voice", "show_fallback_subtitle"):
            if banned in player_branch:
                errors.append(f"ui_immersion.lua: show_dialogue player branch must not call {banned}")
        if "show_player_line(" not in player_branch:
            errors.append("ui_immersion.lua: show_dialogue player branch must call show_player_line(")
    return errors


def _run_ui_immersion_suite(lua) -> list[str]:
    """UI redesign: seat routing (T1), goddess queue (T2), system toast (T3), UTF-8 typewriter (T4), peek hint (T5)."""
    with tempfile.TemporaryDirectory(prefix="tipsy_lua_ui_") as tmp4:
        tmp4_posix = str(Path(tmp4)).replace("\\", "/")
        run = lua.eval(
            f"""
            function()
                local saved = {{
                    FindFirstOf = _G.FindFirstOf, FindAllOf = _G.FindAllOf,
                    StaticFindObject = _G.StaticFindObject, StaticConstructObject = _G.StaticConstructObject,
                    FText = _G.FText, FName = _G.FName, clock = os.clock,
                }}
                local fake_now = 1000.0
                os.clock = function() return fake_now end

                local ok_all, err_all = pcall(function()
                    local function ftext(s) return {{ ToString = function() return s end }} end
                    _G.FText = ftext
                    _G.FName = ftext

                    -- Generic mock UMG widget: records SetText/SetVisibility/SetRenderOpacity, accepts any other UFunction
                    local function mk_widget(kind)
                        local w = {{ kind = kind, texts = {{}} }}
                        w.IsValid = function() return true end
                        w.SetText = function(self, ft)
                            local s = (type(ft) == "table" and ft.ToString) and ft:ToString() or tostring(ft)
                            self.text = s
                            self.texts[#self.texts + 1] = s
                        end
                        w.SetVisibility = function(self, v) self.vis = v end
                        w.SetRenderOpacity = function(self, v) self.opacity = v end
                        w.IsPressed = function() return false end
                        w.IsHovered = function() return false end
                        w.HasKeyboardFocus = function() return false end
                        w.GetText = function() return ftext("") end
                        return setmetatable(w, {{ __index = function(_, k)
                            if type(k) == "string" and k:find("^AddChild") then
                                return function() return mk_widget("slot") end
                            end
                            return function() return nil end
                        end }})
                    end

                    local wbl = {{ IsValid = function() return true end, Create = function() return mk_widget("UserWidget") end }}
                    _G.StaticFindObject = function(path)
                        if path == "/Script/UMG.Default__WidgetBlueprintLibrary" then return wbl end
                        if type(path) == "string" and path:find("^/Script/UMG%.") and not path:find("Default__") then
                            return {{ IsValid = function() return true end, path = path }}
                        end
                        return nil
                    end
                    _G.StaticConstructObject = function(cls) return mk_widget(cls.path) end

                    local waiting = false
                    local native = {{ change = 0, visible = 0, texts = {{}} }}
                    local dlg_sub = {{
                        IsValid = function() return true end,
                        IsWaitingForNext = function() return waiting end,
                        SetDialogueVisible = function() native.visible = native.visible + 1 end,
                        ChangeCurrentDialogueText = function(_, ft)
                            native.change = native.change + 1
                            native.texts[#native.texts + 1] = ft:ToString()
                        end,
                    }}
                    local pc = mk_widget("pc")
                    local in_game = false
                    local title_widget = nil
                    local main_sub = {{ IsValid = function() return true end, IsInGamePhase = function() return true end }}
                    _G.FindFirstOf = function(cls)
                        if cls == "BCS_DialogueSubsystem" then return dlg_sub end
                        if cls == "BP_PlayerController_MainGame_C" then return pc end
                        if cls == "BCS_MainGameSubsystem" and in_game then return main_sub end
                        if cls == "WB_Title_C" then return title_widget end
                        return nil
                    end
                    _G.FindAllOf = function() return {{}} end

                    local config = require("config")
                    local ipc_mod = require("ipc")
                    local ui_immersion = require("ui_immersion")
                    config.ipc.dir = "{tmp4_posix}"
                    local ipc_client = ipc_mod.new(config, {{}})
                    local ui = ui_immersion.new(config, ipc_client)
                    local voice_calls = {{}}
                    ui.play_voice = function(_, vap, vid)
                        voice_calls[#voice_calls + 1] = tostring(vid or vap)
                        return true, "stub"
                    end
                    local function tick_for(seconds, step)
                        step = step or 0.05
                        local t = 0
                        while t < seconds do
                            fake_now = fake_now + step
                            t = t + step
                            ui:tick_game_thread()
                        end
                    end
                    local function valid_utf8(s) return utf8.len(s) ~= nil end

                    -- (T4) pure UTF-8 helpers: never split CJK / emoji
                    local mixed = "中a文😀b"
                    local expect = {{ [0] = "", "中", "中a", "中a文", "中a文😀", "中a文😀b", "中a文😀b" }}
                    for k = 0, 6 do
                        local got = ui_immersion._utf8_prefix(mixed, k)
                        assert(got == expect[k], "utf8_prefix(" .. k .. ") = " .. tostring(got))
                        assert(valid_utf8(got), "utf8_prefix produced invalid UTF-8 at k=" .. k)
                    end
                    assert(ui_immersion._utf8_len("干杯🍸!") == 4, "utf8_len must count codepoints")
                    local long = string.rep("酒", 100)
                    assert(ui_immersion._utf8_truncate_units(long, 10) == string.rep("酒", 10) .. "…", "truncate must cut on codepoints + ellipsis")
                    assert(ui_immersion._utf8_truncate_units("short", 10) == "short", "short text must be untouched")

                    -- (T1) player seat: Darling subtitle only — no native box, no voice (even with voice_id)
                    local ok1, msg1 = ui:show_dialogue("player", "  来吧，干杯🍸！Cheers  ", "smug", "/Game/Bacchus/Audio/Voice/VO_X", "vo_player_1")
                    assert(ok1 == true and msg1 == "Dialogue displayed in Darling subtitle", "player route msg: " .. tostring(msg1))
                    assert(native.change == 0 and native.visible == 0, "player line must NOT call ChangeCurrentDialogueText / SetDialogueVisible")
                    assert(#voice_calls == 0, "player line must NOT play_voice")
                    assert(ui.player_line ~= nil and ui.player_line.full == "「来吧，干杯🍸！Cheers」", "player line text: " .. tostring(ui.player_line and ui.player_line.full))
                    assert(ui.player_line.mark == nil, "AI player line must not carry a target mark")

                    -- (T4) typewriter over real ticks: every frame is a valid UTF-8 prefix, ends on the full line
                    local pl_text = ui.player_line_text
                    local pl_border = ui.player_line_border
                    assert(pl_text ~= nil and pl_border ~= nil, "player line widgets must be mounted")
                    tick_for(1.5)
                    local full = "「来吧，干杯🍸！Cheers」"
                    local nonempty, prev_len = 0, -1
                    for _, s in ipairs(pl_text.texts) do
                        assert(valid_utf8(s), "typewriter frame is invalid UTF-8: " .. s)
                        assert(full:sub(1, #s) == s, "typewriter frame is not a prefix: " .. s)
                        if s ~= "" then
                            assert(#s > prev_len, "typewriter must only grow")
                            prev_len = #s
                            nonempty = nonempty + 1
                        else
                            prev_len = -1
                        end
                    end
                    assert(pl_text.text == full, "typewriter must end on the full line, got " .. tostring(pl_text.text))
                    assert(nonempty >= 6, "typewriter must reveal progressively (" .. nonempty .. " frames)")
                    assert(pl_border.vis == 3, "Darling subtitle must be visible (HitTestInvisible)")
                    tick_for(8.0, 0.1)
                    assert(ui.player_line == nil and pl_border.vis == 1, "Darling subtitle must fade out & collapse")

                    -- (T4) human echo: hidden while the chat box is open, faint target mark appended
                    ui.chat_open = true
                    ui:show_player_line("测试一下", {{ source = "human", target = "goddess" }})
                    tick_for(0.2)
                    assert(pl_border.vis == 1, "subtitle must stay hidden while chat input is open")
                    ui.chat_open = false
                    tick_for(0.5)
                    assert(pl_border.vis == 3 and pl_text.text == "「测试一下」", "subtitle must show after chat closes")
                    assert(ui.player_line_mark.text == "→ 女神" and ui.player_line_mark.vis == 3, "human line aimed at goddess needs the faint mark")

                    -- (T2) goddess queue: capacity 2 (oldest dropped), voice_id passes through on dequeue
                    waiting = true
                    for i = 1, 3 do
                        local okg, msgg = ui:show_dialogue("goddess", "女神台词" .. i, "smug", nil, "vo_g" .. i)
                        assert(okg == true and msgg:find("queued"), "busy goddess line must be queued: " .. tostring(msgg))
                    end
                    local q = ui.pending_dialogue_queue
                    assert(#q == 2 and q[1].text == "女神台词2" and q[2].voice_id == "vo_g3", "queue must keep the newest 2")
                    assert(native.change == 0 and #voice_calls == 0, "nothing may reach native box / voice while busy")
                    tick_for(0.3)
                    assert(#q == 2 and native.change == 0, "queue must hold while WaitNext is active")
                    waiting = false
                    tick_for(0.12, 0.12) -- exactly one tick (> 0.1 s queue-check throttle) -> exactly one dequeue
                    assert(native.change == 1 and native.texts[1] == "女神台词2", "first dequeue must inject line 2")
                    assert(voice_calls[1] == "vo_g2", "dequeue must pass voice_id through, got " .. tostring(voice_calls[1]))
                    tick_for(0.12, 0.12)
                    assert(native.change == 2 and native.texts[2] == "女神台词3" and voice_calls[2] == "vo_g3", "second dequeue")
                    assert(#q == 0, "queue must be empty")

                    -- (T2) expiry: lines older than goddess_line_max_queue_s are dropped silently
                    waiting = true
                    ui:show_dialogue("goddess", "过时的台词", nil, nil, "vo_old")
                    fake_now = fake_now + 4.5
                    waiting = false
                    tick_for(0.15)
                    assert(#q == 0 and native.change == 2 and #voice_calls == 2, "expired line must be dropped without speaking")

                    -- (T2) propose_rule style opts: prefer_subtitle queues, suppress_voice preserved, no re-enqueue
                    local okr, msgr = ui:show_dialogue("goddess", "规则提案台词", "smug", nil, "vo_rule", {{ suppress_voice = true, prefer_subtitle = true }})
                    assert(okr == true and #q == 1, "prefer_subtitle line must be queued: " .. tostring(msgr))
                    assert(q[1].opts.prefer_subtitle == nil and q[1].opts.suppress_voice == true, "queued opts must drop prefer_subtitle & keep suppress_voice")
                    tick_for(0.2)
                    assert(#q == 1, "prefer_subtitle line must wait for the cut-in grace period")
                    tick_for(0.8)
                    assert(#q == 0 and native.change == 3 and native.texts[3] == "规则提案台词", "prefer_subtitle line must reach the native box")
                    assert(#voice_calls == 2, "suppress_voice must be preserved on dequeue")

                    -- (T2) goddess line when idle goes straight to native (unchanged behaviour)
                    local okd, msgd = ui:show_dialogue("goddess", "直接说", "smug", nil, "vo_direct")
                    assert(okd == true and msgd == "Dialogue displayed in native dialogue widget", tostring(msgd))
                    assert(native.change == 4 and voice_calls[3] == "vo_direct", "idle goddess line must speak & inject immediately")

                    -- (T2b) Regression: on interactive tabletop turns (player_turn / PlayDrinkToBoard), lingering
                    -- WaitNext / ChobiScript with silent native voice MUST NOT queue & drop live Goddess chat replies!
                    waiting = true
                    ui.executor = {{ phase = "player_turn", active_abilities = {{}} }}
                    local ok_tt, msg_tt = ui:show_dialogue("goddess", "那就选中间那杯吧♡", "smug", nil, "vo_tt_chat")
                    assert(ok_tt == true and msg_tt == "Dialogue displayed in native dialogue widget", "tabletop chat reply must not be queued/dropped: " .. tostring(msg_tt))
                    assert(native.change == 5 and voice_calls[4] == "vo_tt_chat", "tabletop chat reply must inject text + play voice immediately")
                    ui.executor = {{ phase = "round_settlement", active_abilities = {{ play_drink_to_board = {{ IsValid = function() return true end, bIsActive = true }} }} }}
                    local ok_pdb, msg_pdb = ui:show_dialogue("goddess", "这三杯看着不错哦♡", "smug", nil, "vo_pdb_chat")
                    assert(ok_pdb == true and msg_pdb == "Dialogue displayed in native dialogue widget", "PlayDrinkToBoard tray reply must not be queued/dropped: " .. tostring(msg_pdb))
                    assert(native.change == 6 and voice_calls[5] == "vo_pdb_chat", "PlayDrinkToBoard reply must inject + voice immediately")
                    ui.executor = nil
                    waiting = false

                    -- (T3) system toast: no speaker name, replaces previous, fades & collapses
                    local toast_ok = ui:show_system_toast("AI 加速已开启", "info")
                    assert(toast_ok == true and ui.toast_text.text == "AI 加速已开启" and ui.toast_border.vis == 3, "toast must show")
                    ui:show_system_toast("MCP 服务状态：已停止", "warn")
                    assert(ui.toast_text.text == "MCP 服务状态：已停止", "new toast must replace the old one")
                    tick_for(2.3)
                    assert(ui.toast_border.vis == 3 and ui.toast_border.opacity < 1.0, "toast must be fading in its last 0.4 s")
                    tick_for(0.4)
                    assert(ui.toast_border.vis == 1, "toast must collapse after 2.5 s")

                    -- (T5) peek hint: narrative line, no system wording, fade in/out, per-turn residual marker
                    local fake_exec = {{ goddess_peeked_this_turn = {{ shuffle = true, select = false }} }}
                    ui:attach_executor(fake_exec)
                    local okb, msgb = ui:show_peek_banner("shuffle")
                    assert(okb == true, "peek hint must show: " .. tostring(msgb))
                    local hint = ui.peek_banner_text.text
                    assert(not hint:find("【") and not hint:find("偷看") and not hint:find("梵"), "peek hint must be narrative: " .. hint)
                    assert(ui.peek_banner_border.opacity == 0.0 and ui.peek_banner_border.vis == 3, "peek hint must start transparent")
                    tick_for(0.6)
                    assert(ui.peek_banner_border.opacity == 1.0, "peek hint must be fully faded in")
                    tick_for(3.0)
                    assert(ui.peek_hint == nil and ui.peek_banner_border.vis == 1, "peek hint must fade out & collapse")
                    for _ = 1, 10 do
                        local a = ui:pick_peek_line("shuffle")
                        local b = ui:pick_peek_line("shuffle")
                        assert(a ~= b, "peek lines must not repeat back-to-back")
                    end
                    local okc = ui:show_peek_banner("other", "自定义文案")
                    assert(okc == true and ui.peek_banner_text.text == "自定义文案", "custom_text must override the pool")
                    assert(ui:is_peek_marker_active() == true, "peek marker must persist during the turn")
                    fake_exec.goddess_peeked_this_turn = {{ shuffle = false, select = false }} -- reset_turn_peek_state()
                    assert(ui:is_peek_marker_active() == false, "peek marker must clear when the turn's peek flags reset")
                    ui:show_peek_banner("shuffle")
                    ui:clear_peek_marker()
                    assert(ui:is_peek_marker_active() == false, "clear_peek_marker must clear the marker")

                    -- (menu-entry redesign) no corner/bar; abnormal-state warn toasts once; pink peek eye
                    in_game = true
                    local fake_ipc = {{
                        alive = true, mode = "hell",
                        is_server_alive = function(s) return s.alive end,
                        get_goddess_mode = function(s) return s.mode end,
                        is_seat_connected = function(_, seat) return seat == "goddess" end,
                        is_seat_paused = function() return false end,
                        is_pure_battle_mode = function() return true end,
                        is_fast_forward = function() return false end,
                    }}
                    local ui2 = ui_immersion.new(config, fake_ipc)
                    ui2.load_directive_texture = function(_, key, path)
                        if key == "peek_eye" and path == "assets/peek-eye.png" then return mk_widget("Texture2D") end
                    end
                    local function tick2(seconds)
                        local t = 0
                        while t < seconds do
                            fake_now = fake_now + 0.05
                            t = t + 0.05
                            ui2:tick_game_thread()
                        end
                    end
                    tick2(0.6)
                    assert(ui2.in_match_ui == true, "in-match scene detection")
                    assert(ui2.bar_border == nil and ui2.corner_btn == nil and ui2.bar_buttons == nil, "no control bar / corner dot may be mounted")
                    assert(ui2.peek_eye ~= nil and ui2.peek_eye.vis == 1, "peek marker collapsed until a peek")
                    fake_ipc.alive = false
                    tick2(0.5)
                    assert(ui2.toast_text.text == "连接服务已停止" and ui2.toast_border.vis == 3, "service stop must raise a warn toast: " .. tostring(ui2.toast_text.text))
                    local toasts_before = #ui2.toast_text.texts
                    tick2(4.5)
                    assert(#ui2.toast_text.texts == toasts_before, "service-stop alert fires only once")
                    local exec2 = {{ goddess_peeked_this_turn = {{ shuffle = true, select = false }} }}
                    ui2:attach_executor(exec2)
                    ui2:show_peek_banner("shuffle")
                    tick2(0.5)
                    assert(ui2.peek_eye.kind == "/Script/UMG.Image" and ui2.peek_eye.vis == 3,
                        "a hit-test-invisible eye accompanies the peek banner")
                    tick2(3.3)
                    assert(ui2.peek_banner_border.vis == 1 and ui2.peek_eye.vis == 3,
                        "only the eye remains after the temporary banner fades")
                    exec2.goddess_peeked_this_turn = {{ shuffle = false, select = false }}
                    tick2(0.5)
                    assert(ui2.peek_eye.vis == 1, "peek marker clears on the next turn")
                    fake_ipc.mode = "fair"
                    ui2:show_peek_banner("shuffle")
                    tick2(0.5)
                    assert(ui2.peek_eye.vis == 1, "no peek marker outside Hell Mode")
                end)

                _G.FindFirstOf = saved.FindFirstOf
                _G.FindAllOf = saved.FindAllOf
                _G.StaticFindObject = saved.StaticFindObject
                _G.StaticConstructObject = saved.StaticConstructObject
                _G.FText = saved.FText
                _G.FName = saved.FName
                os.clock = saved.clock
                if not ok_all then
                    return tostring(err_all)
                end
                return "ok"
            end
            """
        )
        result = run()
    if result != "ok":
        return [f"UI immersion suite failed: {result}"]
    print("[PASS] UI immersion suite (T1 seat routing, T2 goddess queue, T3 toast, T4 UTF-8 typewriter, T5 peek hint/marker, no-corner status alerts) verified.")
    return []


def check_menu_entry_static() -> list[str]:
    """Menu-entry redesign static guards: no bar/corner code paths, no tofu glyphs, no slang copy."""
    errors: list[str] = []
    ui_src = (SCRIPTS_DIR / "ui_immersion.lua").read_text(encoding="utf-8")
    pb_src = (SCRIPTS_DIR / "pure_battle_ui.lua").read_text(encoding="utf-8")
    hk_src = (SCRIPTS_DIR / "hotkeys.lua").read_text(encoding="utf-8")
    for name, src in (("ui_immersion.lua", ui_src), ("pure_battle_ui.lua", pb_src)):
        for glyph in ("▾", "▴", "◉", "✓"):  # ▾ ▴ ◉ ✓ render as tofu in the game font
            if glyph in src:
                errors.append(f"{name}: contains glyph {glyph!r} that the game font cannot render")
    for name, src in (("ui_immersion.lua", ui_src), ("pure_battle_ui.lua", pb_src), ("hotkeys.lua", hk_src)):
        if "嘴炮" in src:  # 嘴炮
            errors.append(f"{name}: user-facing copy must not use the slang term 嘴炮")
    for ident in ("create_tavern_button", "corner_btn", "corner_dot", "bar_buttons_box", "update_corner_layout",
                  "toggle_corner_pin", "note_corner_hover", "set_bar_expanded", "pure_mode_badge"):
        if ident in ui_src:
            errors.append(f"ui_immersion.lua: legacy control-bar/corner identifier '{ident}' must be gone")
    for ident in ("docked", "toggle_btn", "[纯对战配置]", "[应用并重开对局]", "[关闭]", "[清空祝福]"):
        if ident in pb_src:
            errors.append(f"pure_battle_ui.lua: legacy standalone/docked layout or bracket label '{ident}' must be gone")
    if re.search(r'"\[[^"\]]*[一-鿿]', pb_src):
        errors.append("pure_battle_ui.lua: bracketed '[...]' CJK labels must be removed")
    # Page clicks must use GameThread PC LMB + viewport hit-testing (never off-GameThread RegisterKeyBind!)
    for needle in ("function ui_immersion:poll_page(", "GetMousePositionOnViewport", "poll_lmb_edge", "LeftMouseButton"):
        if needle not in ui_src:
            errors.append(f"ui_immersion.lua: robust page click path missing '{needle}'")
    if "modal.poll(" in ui_src or "modal.poll(" in pb_src:
        errors.append("legacy IsPressed-only modal.poll( must be gone")
    if "open_ai_settings_page" not in pb_src:
        errors.append("pure_battle_ui.lua: must delegate UI to ui_immersion's unified modal page")
    if 'SetInputMode_UIOnlyEx' in ui_src:
        errors.append("ui_immersion.lua: neither settings pages nor chat input may use UIOnly (softlock risk)")
    return errors


def _run_menu_entry_suite(lua) -> list[str]:
    """AI settings page / Pure Battle page / Title + Esc game-menu entries / F5 + Esc hotkeys (mock UMG)."""
    with tempfile.TemporaryDirectory(prefix="tipsy_lua_menu_") as tmp5:
        lua.globals().TIPSY_TEST_IPC_DIR = str(Path(tmp5)).replace("\\", "/")
        run = lua.eval(
            r"""
            function()
                local saved = {
                    FindFirstOf = _G.FindFirstOf, FindAllOf = _G.FindAllOf,
                    StaticFindObject = _G.StaticFindObject, StaticConstructObject = _G.StaticConstructObject,
                    FText = _G.FText, FName = _G.FName, clock = os.clock,
                    RegisterKeyBind = _G.RegisterKeyBind, Key = _G.Key, ExecuteInGameThread = _G.ExecuteInGameThread,
                }
                local fake_now = 5000.0
                os.clock = function() return fake_now end

                local ok_all, err_all = pcall(function()
                    local function ftext(s) return { ToString = function() return s end } end
                    _G.FText = ftext
                    _G.FName = ftext
                    _G.ExecuteInGameThread = nil

                    local constructed = {}
                    local function mk_widget(kind)
                        local w = { kind = kind, texts = {}, children = {} }
                        w.IsValid = function() return true end
                        w.SetColorAndOpacity = function(self, value) self.color = value.SpecifiedColor end
                        w.SetText = function(self, ft)
                            local s = (type(ft) == "table" and ft.ToString) and ft:ToString() or tostring(ft)
                            self.text = s
                            self.texts[#self.texts + 1] = s
                        end
                        w.SetVisibility = function(self, v) self.vis = v end
                        w.SetRenderOpacity = function(self, v) self.opacity = v end
                        w.IsPressed = function() return false end
                        w.IsHovered = function() return false end
                        w.HasKeyboardFocus = function() return false end
                        w.GetParent = function(self) return self._parent end
                        w.SetBrushColor = function(self, c) self.brush = c end
                        w.GetCachedGeometry = function(self) return self._geo end
                        w.AddChild = function(self, c)
                            if type(c) == "table" then c._parent = self end
                            self.children[#self.children + 1] = c
                            return mk_widget("slot")
                        end
                        return setmetatable(w, { __index = function(_, k)
                            if type(k) == "string" and k:find("^AddChild") then
                                return function(self, c)
                                    if type(c) == "table" then c._parent = self end
                                    return mk_widget("slot")
                                end
                            end
                            return function() return nil end
                        end })
                    end

                    local input_calls = {}
                    local wbl = {
                        IsValid = function() return true end,
                        Create = function() return mk_widget("UserWidget") end,
                        SetInputMode_UIOnlyEx = function() input_calls[#input_calls + 1] = "UIOnly" end,
                        SetInputMode_GameOnly = function() input_calls[#input_calls + 1] = "GameOnly" end,
                        SetInputMode_GameAndUIEx = function() input_calls[#input_calls + 1] = "GameAndUI" end,
                        SetFocusToGameViewport = function() input_calls[#input_calls + 1] = "FocusViewport" end,
                    }
                    -- Viewport 3840x2160 at DPI scale 2 -> canvas 1920x1080 (matches the live log)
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
                    local native_cls = { IsValid = function() return true end, path = "native" }
                    _G.StaticFindObject = function(path)
                        if path == "/Script/UMG.Default__WidgetBlueprintLibrary" then return wbl end
                        if path == "/Script/UMG.Default__WidgetLayoutLibrary" then return wll end
                        if path == "/Script/UMG.Default__SlateBlueprintLibrary" then return sbl end
                        if path == "/Game/Bacchus/Art/UI/UINav/WB_UINavButton_UseImage.WB_UINavButton_UseImage_C" then return native_cls end
                        if type(path) == "string" and path:find("^/Script/UMG%.") and not path:find("Default__") then
                            return { IsValid = function() return true end, path = path }
                        end
                        return nil
                    end
                    -- RE-UE4SS v4 safety: neither ui_immersion nor hotkeys may call RegisterKeyBind off GameThread!
                    local reg_keybind_calls = 0
                    _G.Key = setmetatable({}, { __index = function(_, k) return k end })
                    _G.RegisterKeyBind = function() reg_keybind_calls = reg_keybind_calls + 1 end
                    _G.StaticConstructObject = function(cls)
                        constructed[#constructed + 1] = cls.path
                        return mk_widget(cls.path)
                    end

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
                    pc.WasInputKeyJustPressed = function(_, k)
                        return key_just[key_id(k)] == true
                    end
                    local function pulse_key(ue_name)
                        key_just[ue_name] = true
                        key_down[ue_name] = true
                    end
                    local function release_key(ue_name)
                        key_down[ue_name] = false
                        key_just[ue_name] = false
                    end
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
                    local gm_open = false
                    local settings_sub = { IsValid = function() return true end, IsGameMenuOpen = function() return gm_open end }
                    local title_widget, game_menu = nil, nil
                    local find_calls = {}
                    _G.FindFirstOf = function(cls)
                        find_calls[cls] = (find_calls[cls] or 0) + 1
                        if cls == "BP_PlayerController_MainGame_C" then return pc end
                        if cls == "BCS_InputLockSubsystem" then return lock_sub end
                        if cls == "BCS_UserSettingsSubsystem" then return settings_sub end
                        if cls == "WB_Title_C" then return title_widget end
                        if cls == "BCS_GameMenuWidget" then return game_menu end
                        return nil
                    end
                    _G.FindAllOf = function() return {} end

                    local config = require("config")
                    local ipc_mod = require("ipc")
                    local ui_immersion = require("ui_immersion")
                    local pb_mod = require("pure_battle_ui")
                    local hotkeys_mod = require("hotkeys")
                    config.ipc.dir = TIPSY_TEST_IPC_DIR
                    local ipc_client = ipc_mod.new(config, {})
                    local order = {}
                    local real_set = ipc_client.set_ui_settings
                    ipc_client.set_ui_settings = function(selfx, opts)
                        if type(opts) == "table" and opts.pure_battle ~= nil then order[#order + 1] = "set_ui_settings" end
                        return real_set(selfx, opts)
                    end
                    local ui = ui_immersion.new(config, ipc_client, nil)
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
                    local launches = 0
                    ui.launch_pure_battle_from_title = function()
                        launches = launches + 1
                        order[#order + 1] = "launch"
                        return true
                    end
                    local executor_stub = { applied = 0 }
                    executor_stub.apply_pure_battle_config_now = function(s) s.applied = s.applied + 1 end
                    local pb = pb_mod.new(config, ipc_client, executor_stub)
                    local function tick(seconds)
                        local t = 0
                        repeat
                            fake_now = fake_now + 0.05
                            t = t + 0.05
                            ui:tick_game_thread()
                            pb:tick_game_thread()
                        until t >= (seconds or 0.05)
                    end
                    local function count(list, v)
                        local n = 0
                        for _, x in ipairs(list) do if x == v then n = n + 1 end end
                        return n
                    end

                    -- 0. No remaining code path creates the old bar/corner: the overlay mounts zero Buttons
                    tick(0.6)
                    assert(ui.host_widget ~= nil, "overlay must mount")
                    assert(count(constructed, "/Script/UMG.Button") == 0, "overlay must not construct any UMG Button (old bar/corner)")
                    assert(ui.page == nil and not ui.page_open, "settings page is lazily built, closed by default")

                    -- 0b. Regression: opening Pure Battle tab FIRST (before AI tab was ever opened)
                    --     MUST accept GameThread PC LMB clicks on Pure Battle rows WITHOUT RegisterKeyBind!
                    assert(pb:open_panel("title_start") == true, "pb:open_panel must open unified page on pure_battle tab")
                    assert(reg_keybind_calls == 0, "must NEVER call off-GameThread RegisterKeyBind")
                    assert(ui.page_open == true and ui.page_tab == "pure_battle" and pb:is_panel_open(), "unified page opens directly on pure_battle tab")
                    local page = ui.page
                    assert(page ~= nil and page.backdrop ~= nil, "page shell must exist")
                    assert(page.rows["pb:difficulty"] ~= nil and not page.rows["pb:difficulty"].hidden, "Pure Battle rows visible on pure_battle tab")
                    assert(page.rows.server ~= nil and page.rows.server.hidden, "AI rows hidden on pure_battle tab")
                    -- Styled bottom buttons must NEVER be unstyled white boxes (kind=="button" with dark/crimson idle brush)
                    for _, bid in ipairs({ "tab:ai", "tab:pure_battle", "primary", "back" }) do
                        local be = page.rows[bid]
                        assert(be ~= nil and be.kind == "button", bid .. " must be a styled modal button")
                        assert(be.bar.brush ~= nil and be.bar.brush.R < 0.6 and be.bar.brush.G < 0.6,
                            bid .. " idle brush must NOT be solid white")
                    end
                    assert(page.rows.primary.label.text == "开始纯对战", "title_start primary label: " .. tostring(page.rows.primary.label.text))
                    -- Click pb:difficulty via GameThread PC LMB + layout rect (no UButton IsPressed/IsHovered!)
                    tick(0.3)
                    local diff_before = pb.draft.difficulty
                    -- pb:difficulty = col 1, row 0: x = 960 - 640 = 320, y = 228, 620x56
                    mouse.vx, mouse.vy = 400.0, 250.0
                    tick(0.05)
                    assert(page.rows["pb:difficulty"].bar.brush.R > page.rows["pb:hp_mode"].bar.brush.R, "hover highlights only the targeted Pure Battle row")
                    pulse_key("LeftMouseButton")
                    tick(0.05)
                    release_key("LeftMouseButton")
                    assert(pb.draft.difficulty ~= diff_before, "GameThread PC LMB click MUST toggle Pure Battle difficulty on first open")
                    -- Click back button via GameThread PC LMB + layout rect
                    tick(0.3)
                    local back_idle = page.rows.back.bar.brush.R
                    mouse.vx, mouse.vy = 1700.0, 990.0
                    tick(0.05)
                    assert(page.rows.back.bar.brush.R > back_idle, "hovered back button has a visible tint")
                    pulse_key("LeftMouseButton")
                    tick(0.05)
                    release_key("LeftMouseButton")
                    assert(not ui.page_open and not pb:is_panel_open(), "clicking back closes unified page")
                    mouse.vx, mouse.vy = 0.0, 0.0

                    -- 1. Page open/close with a HIDDEN pre-open cursor (story / exploration) -> GameOnly + hidden
                    pc.bShowMouseCursor = false
                    input_calls = {}
                    locks.acquired, locks.released = 0, 0
                    assert(ui:open_ai_settings_page() == true, "page must open")
                    assert(ui.page_tab == "ai", "default tab is ai")
                    assert(page.backdrop.vis == 0, "backdrop must be Visible (0) while open to block clicks")
                    assert(page.host.vis == 4 and page.canvas.vis == 4, "page containers SelfHitTestInvisible")
                    assert(pc.bShowMouseCursor == true and input_calls[1] == "GameAndUI", "open shows the cursor + GameAndUI input (PC keeps LMB)")
                    assert(count(input_calls, "UIOnly") == 0, "page must not switch to UIOnly")
                    assert(locks.acquired == 1, "open must acquire the input lock")
                    local n_ai_bars, n_pb_bars = 0, 0
                    for _, e in ipairs(page.buttons) do
                        if e.kind == "bar" then
                            assert(e.layout and e.layout.size, "bar rows have an explicit layout rect")
                            assert(e.bar.vis == (e.hidden and 1 or 0), "bar rows are Visible unless hidden (" .. tostring(e.id) .. ")")
                            if e.tab == "control" then n_ai_bars = n_ai_bars + 1 end
                            if e.tab == "pure_battle" then n_pb_bars = n_pb_bars + 1 end
                        end
                    end
                    assert(n_ai_bars == 9, "9 connection rows (5 left + 4 right), got " .. n_ai_bars)
                    assert(n_pb_bars == 17, "17 Pure Battle bar rows (6 left + 11 temp souls), got " .. n_pb_bars)
                    assert(page.title_txt.text == "模式与纯对战" and page.title_txt ~= nil, "unified page title")
                    tick(0.4)
                    local gv = page.rows.goddess.txt.text
                    assert(gv == "原生" or gv == "混沌" or gv == "地狱", "goddess row value copy: " .. tostring(gv))
                    local sv = page.rows.server.txt.text
                    assert(sv == "○ 已停止" or sv == "● 已启动", "server row value copy: " .. tostring(sv))
                    assert(page.rows.player.txt.text == "开启" or page.rows.player.txt.text == "关闭", "player row copy")
                    assert(page.hotkey_hint.text == "T 开口说话 · F7 切换对话对象 · F5 打开本页", "hotkey hint: " .. tostring(page.hotkey_hint.text))
                    assert(ui:open_chat_input() == false, "chat must not open on top of a settings page")
                    input_calls = {}
                    assert(ui:close_ai_settings_page() == true, "page must close")
                    assert(page.backdrop.vis == 1 and page.host.vis == 1, "backdrop + host Collapsed after close")
                    assert(input_calls[1] == "GameOnly" and pc.bShowMouseCursor == false, "hidden pre-open cursor -> GameOnly + hidden cursor")
                    assert(count(input_calls, "GameAndUI") == 0, "must not force GameAndUI when the cursor was hidden")
                    assert(locks.released == 1, "close must release the input lock")

                    -- 2. VISIBLE pre-open cursor (Title / tabletop) -> GameAndUI + cursor kept
                    pc.bShowMouseCursor = true
                    ui:open_ai_settings_page()
                    input_calls = {}
                    ui:close_ai_settings_page()
                    assert(input_calls[1] == "GameAndUI" and pc.bShowMouseCursor == true, "visible pre-open cursor -> GameAndUI")
                    assert(count(input_calls, "GameOnly") == 0, "must not force GameOnly when the cursor was visible")

                    -- 3. Clicks WITHOUT any UButton IsPressed/IsHovered: GameThread PC LMB + layout-rect hover
                    ui:open_ai_settings_page()
                    tick(0.3) -- past the anti-click-through window
                    local function click(x, y)
                        mouse.vx, mouse.vy = x, y
                        tick(0.2)
                        pulse_key("LeftMouseButton")
                        tick(0.05)
                        release_key("LeftMouseButton")
                    end
                    click(570, 580)
                    assert(ipc_client:get_goddess_mode() == "off", "whole native column selects native")
                    local before = ipc_client.ui_settings_seq
                    mouse.vx, mouse.vy = 974, 318
                    tick(0.25)
                    assert(page.desc_txt.text:find("地狱") and page.rows["mode:hell"].bar.brush.A > 0, "mode hover previews without applying")
                    assert(ipc_client:get_goddess_mode() == "off", "hover cannot change the selected mode")
                    click(974, 318)
                    assert(ipc_client:get_goddess_mode() == "hell" and ipc_client.ui_settings_seq == before+1, "direct native to Hell without activating Chaos")
                    assert(logged("[PageClick]") and logged("pc_lmb=true"), "GameThread PC click diagnostic")
                    click(974, 523)
                    assert(ipc_client.ui_settings_seq == before+1, "clicking the selected column is idempotent")
                    mouse.vx = 570
                    fake_now = fake_now + 0.5
                    tick(0.05)
                    assert(ipc_client:get_goddess_mode() == "hell", "released button cannot select another column on cursor movement")
                    click(1450, 380)
                    assert(page.guide.title.txt.text == "催眠牌" and page.rows["guide:hyp"].hidden, "open hypnosis guide")
                    local function is_pink(widget)
                        return widget.color.R > widget.color.B and widget.color.B > widget.color.G
                    end
                    assert(is_pink(page.guide.quote.txt), "Femme's guide quote uses her dialogue colour")
                    click(1640, 812)
                    local function guide_has(text)
                        for _,line in ipairs(page.guide.lines) do
                            if line.txt.text:find(text, 1, true) then return line.txt end
                        end
                    end
                    assert(guide_has("200 金币") and guide_has("当场亮出"), "current hypnosis choices")
                    assert(guide_has("解除规则冷却") and guide_has("首次换酒也收费"), "taunt rules fit above pagination")
                    assert(is_pink(guide_has("阻止一个酒鬼喝酒")) and not is_pink(guide_has("你别喝了！")), "speaker and player have distinct colours")
                    click(1640, 812)
                    assert(guide_has("用催眠卡发送") and guide_has("换桌就散") and guide_has("入戏多深由她定"), "chat suggestion has a limited duration and no guaranteed move")
                    click(1200, 812)
                    click(1200, 812)
                    assert(page.guide.title.txt.text == "催眠牌", "previous chapter")
                    assert(guide_has("75%") and guide_has("4 次必得") and guide_has("弃掉重算"), "repeat pity")
                    ui:handle_escape()
                    assert(ui.page_open and not page.rows["guide:hyp"].hidden, "Esc returns to guide list without closing settings")
                    click(1650, 227)
                    assert(guide_has("主规则冷却") and guide_has("拒签") and guide_has("切换醉酒阶段")
                        and guide_has("你别喝了！") and guide_has("改签不受冷却") and guide_has("60%")
                        and guide_has("同签才算五倍") and guide_has("分开提案不叠加"), "cooldown, rerolls and combos")
                    click(1640, 812)
                    assert(guide_has("只在结算") and guide_has("混沌不封顶"), "balance guide shows the final rule above pagination")
                    click(1650, 227)
                    click(1450, 748)
                    click(1640, 812)
                    assert(guide_has("粉红眼睛") and guide_has("换桌"), "persistent peek marker explained")
                    click(1650, 227)
                    click(1450, 555)
                    assert(guide_has("不许偷看") and not guide_has("200 金币"), "trade guide replaces previous chapter")
                    click(1250, 155)
                    assert(ui.page_tab == "pure_battle" and pb:is_panel_open(), "open Pure Battle tab in place")
                    local difficulty = pb.draft.difficulty
                    click(400, 250)
                    click(675, 155)
                    assert(ui.page_tab == "ai" and not pb:is_panel_open() and not page.rows["guide:dare"].hidden, "return to guide list")
                    click(1250, 155)
                    assert(pb.draft.difficulty ~= difficulty, "keep unsaved edits while reading the guide")
                    click(960, 155)
                    assert(ui.page_tab == "control" and not page.rows.server.hidden, "show connection controls")
                    -- Exercise both click targets and the real launcher's seat selection without touching the clipboard.
                    local clipboard_seat
                    ui.launcher = require("server_launcher").new(config, ipc_client)
                    ui.launcher.run_vbs = function(_, helper, seat)
                        assert(helper == "copy_clipboard.vbs")
                        clipboard_seat = seat
                        return true
                    end
                    local paused = ipc_client:is_seat_paused("player")
                    local goddess_row, player_row = page.rows.copy, page.rows.copy_player
                    assert(goddess_row.label.text == "女神接入地址" and player_row.label.text == "玩家接入地址")
                    click(1220, 320)
                    assert(clipboard_seat == "goddess" and page.desc_txt.text:find(config.server.base_url .. "/mcp/goddess", 1, true))
                    assert(goddess_row.txt.text == "已复制" and player_row.txt.text == "复制")
                    click(1220, 385)
                    assert(clipboard_seat == "player" and page.desc_txt.text:find(config.server.base_url .. "/mcp/player", 1, true))
                    assert(player_row.txt.text == "已复制" and goddess_row.txt.text == "复制")
                    assert(ipc_client:is_seat_paused("player") == paused, "copying URLs must not change takeover")
                    ui.launcher = nil
                    click(1220, 320)
                    assert(goddess_row.txt.text == "复制" and player_row.txt.text == "复制", "no success on copy failure")
                    click(1220, 455)
                    assert(ui.page_tab == "pure_battle", "configuration remains reachable below the two seat URLs")
                    click(960, 155)
                    mouse.vx, mouse.vy = 5.0, 5.0
                    tick(0.05)
                    -- FGeometry path (only trusted when it reads back non-zero): chat target via platform mouse
                    local c_bar = page.rows.chat_target
                    c_bar.bar._geo = { tl = { X = 2000.0, Y = 400.0 }, size = { X = 1240.0, Y = 112.0 } }
                    mouse.px, mouse.py = 2100.0, 450.0
                    tick(0.3)
                    local tgt_before = ui.chat_target
                    pulse_key("LeftMouseButton")
                    tick(0.05)
                    release_key("LeftMouseButton")
                    assert(ui.chat_target ~= tgt_before, "PC LMB + geometry hit must click the chat-target row")
                    assert(ui.toast_text.text == "对话对象：女神", "chat target toast: " .. tostring(ui.toast_text.text))
                    c_bar.bar._geo = nil
                    mouse.px, mouse.py = 0.0, 0.0
                    ui:close_ai_settings_page()

                    -- 4. F5 toggles the page; Esc closes it (hotkeys.lua GameThread polling, ZERO RegisterKeyBind!)
                    local hk = hotkeys_mod.new(config, ipc_client, ui, nil)
                    hk:install()
                    assert(reg_keybind_calls == 0, "hotkeys:install() must NEVER call off-GameThread RegisterKeyBind")
                    local function has_hk(ue_name)
                        for _, b in ipairs(hk.bindings or {}) do
                            if b.ue_key_name == ue_name then return true end
                        end
                        return false
                    end
                    assert(has_hk("F5") and has_hk("Escape") and has_hk("T") and has_hk("F7"), "F5 / Esc / T / F7 must be bound on GameThread")
                    local function press_hk(ue_name)
                        fake_now = fake_now + 1.0
                        pulse_key(ue_name)
                        hk:tick_game_thread()
                        release_key(ue_name)
                        hk:tick_game_thread()
                    end
                    press_hk("F5")
                    assert(ui.page_open == true and page.backdrop.vis == 0, "F5 must open the page")
                    press_hk("F5")
                    assert(ui.page_open == false and page.backdrop.vis == 1, "F5 again must close the page")
                    press_hk("F5")
                    press_hk("Escape")
                    assert(ui.page_open == false and page.backdrop.vis == 1, "Esc must close the page")
                    press_hk("F7")
                    assert(ui.toast_text.text:find("^对话对象：") ~= nil, "F7 toast copy: " .. tostring(ui.toast_text.text))

                    -- 5. Title: single unified 「模式与纯对战」 button opens the unified modal;
                    --    does NOT launch until 「开始纯对战」 is clicked
                    local container = mk_widget("VerticalBox")
                    local function native_btn(name)
                        local b = mk_widget(name)
                        b._parent = container
                        b.GetClass = function() return { IsValid = function() return true end } end
                        return b
                    end
                    title_widget = mk_widget("WB_Title_C")
                    title_widget.Button_Challenge = native_btn("Button_Challenge")
                    title_widget.Button_Continue = native_btn("Button_Continue")
                    title_widget.Button_Setting = native_btn("Button_Setting")
                    local settings = title_widget.Button_Setting
                    settings.vis, settings.opacity = 4, 0
                    settings.RenderTransform = { Translation = { X = 0, Y = 50 } }
                    settings.GetVisibility = function(self) return self.vis end
                    settings.GetRenderOpacity = function(self) return self.opacity end
                    -- Fresh save: 挑战 is Collapsed until unlocked -> clone a VISIBLE entry instead
                    title_widget.Button_Challenge.GetVisibility = function() return 1 end
                    title_widget.Button_Continue.GetVisibility = function() return 0 end
                    title_widget.Button_Continue["Button Style"] = "continue_style"
                    tick(0.7)
                    assert(ui.title_menu_btn ~= nil and ui.title_ai_btn == nil, "Title must inject ONLY ONE unified mod button")
                    assert(ui.title_menu_btn["Button Style"] == "continue_style", "template must be the visible Continue, not hidden Challenge")
                    local entry = ui.title_menu_btn
                    assert(entry.vis == 2 and entry.opacity == 0, "no flash before the title fades in")
                    entry.GetVisibility = function(self) return self.vis end
                    entry.GetRenderOpacity = function(self) return self.opacity end
                    entry.SetRenderTranslation = function(self, p) self.offset = p end
                    entry.IsPressed = function() return true end
                    settings.opacity, settings.RenderTransform.Translation.Y = 0.5, 25
                    tick(0.05)
                    assert(entry.vis == 3 and entry.opacity == 0.5 and entry.offset.Y == 25,
                        "follow the native opacity and slide without accepting input")
                    settings.opacity, settings.RenderTransform.Translation.Y = 1, 0
                    tick(0.05)
                    assert(not ui.page_open and entry.vis == 4 and entry.opacity == 1 and entry.offset.Y == 0,
                        "a held click from the fade must not activate the entry")
                    entry.IsPressed = function() return false end
                    tick(0.05)
                    settings.opacity = 0.35
                    entry.IsPressed = function() return true end
                    tick(0.05)
                    assert(entry.opacity == 0.35 and entry.vis == 3 and not ui.page_open, "match native fade-out")
                    settings.vis = 1
                    tick(0.7)
                    assert(entry.vis == 1 and not ui.page_open, "native hide survives the discovery timer")
                    entry.IsPressed = function() return false end
                    settings.vis, settings.opacity = 4, 1
                    tick(0.05)
                    assert(logged("[TitleMenu]"), "Title menu child diagnostics logged")
                    assert(ui.title_menu_btn.text == "模式与纯对战", "Title unified option label: " .. tostring(ui.title_menu_btn.text))
                    pc.bShowMouseCursor = true
                    ui.title_menu_btn.IsPressed = function() return true end
                    tick(0.05)
                    ui.title_menu_btn.IsPressed = function() return false end
                    assert(ui.page_open == true and ui.page_tab == "ai", "Title button opens unified modal page")
                    assert(launches == 0 and #order == 0, "must NOT launch before 开始纯对战")
                    assert(page.rows.primary ~= nil and not page.rows.primary.hidden and page.rows.primary.label.text == "开始纯对战",
                        "开始纯对战 is available directly on Title screen")
                    -- Switch to Pure Battle tab and click 开始纯对战
                    ui:on_ai_settings_clicked("tab:pure_battle")
                    assert(pb:is_panel_open() and ui.page_tab == "pure_battle", "switching to pure_battle tab works")
                    tick(0.3)
                    assert(launches == 0, "still no launch while the page is open")
                    ui:on_ai_settings_clicked("primary")
                    assert(launches == 1 and order[1] == "set_ui_settings" and order[2] == "launch", "开始纯对战 = set_ui_settings THEN launch: " .. table.concat(order, ","))
                    assert(not ui.page_open and not pb:is_panel_open() and page.backdrop.vis == 1, "unified page collapsed after start")
                    assert(next(ui._modal_holders) == nil, "no modal hold may leak after start")
                    title_widget.IsInViewport = function() return false end
                    title_widget = nil

                    -- 6. In-match Pure Battle: AI tab -> 纯对战 tab (应用并重开对局) -> AI tab; one restore only
                    ipc_client:set_ui_settings({ pure_battle_mode = true })
                    pc.bShowMouseCursor = false
                    ui:open_ai_settings_page()
                    tick(0.4)
                    ui:on_ai_settings_clicked("tab:control")
                    assert(page.rows.pb_config.bar.vis == 0 and not page.rows.pb_config.hidden, "纯对战配置 row shown on connection tab")
                    local skin = page.rows.hypnosis_skin
                    assert(skin.bar.vis == 0 and skin.txt.text == "动态爱心", "control tab shows the default hypnosis skin")
                    ui:on_ai_settings_clicked("hypnosis_skin")
                    assert(skin.txt.text == "原版漩涡", "skin label updates immediately after switching")
                    assert(page.rows.primary.hidden == true, "primary CTA hidden on AI tab during match")
                    input_calls = {}
                    ui:on_ai_settings_clicked("pb_config")
                    assert(pb:is_panel_open() and ui.page_tab == "pure_battle" and ui.page_open, "pb_config switches to pure_battle tab in-place")
                    assert(#input_calls == 0, "switching tabs must not touch input mode")
                    assert(not page.rows.primary.hidden and page.rows.primary.label.text == "应用并重开对局",
                        "primary button copy (in-match pure battle): " .. tostring(page.rows.primary.label.text))
                    ui:on_ai_settings_clicked("tab:ai")
                    assert(ui.page_open == true and ui.page_tab == "ai" and not pb:is_panel_open(), "tab:ai returns to AI tab")
                    assert(#input_calls == 0, "still no input restore while page stays open")
                    ui:on_ai_settings_clicked("pb_config")
                    ui:on_ai_settings_clicked("primary")
                    assert(executor_stub.applied == 1 and not pb:is_panel_open() and not ui.page_open, "应用并重开对局 applies + closes")
                    assert(input_calls[1] == "GameOnly" and count(input_calls, "GameOnly") == 1, "exactly one restore to the pre-open state")
                    ipc_client:set_ui_settings({ pure_battle_mode = false })

                    -- 6b. In-match Story mode: Pure Battle tab shows 保存纯对战配置 (saves draft without rematch)
                    ui:open_ai_settings_page({ tab = "pure_battle" })
                    assert(not page.rows.primary.hidden and page.rows.primary.label.text == "保存纯对战配置",
                        "story in-match primary label: " .. tostring(page.rows.primary.label.text))
                    ui:on_ai_settings_clicked("primary")
                    assert(executor_stub.applied == 1 and not ui.page_open, "story save must NOT trigger rematch")
                    assert(ui.toast_text.text:find("纯对战配置已保存") ~= nil, "story save shows toast")

                    -- 6c. Chat input bar: gothic non-UIOnly mode, sticky focus (never auto-cancels on focus wobble),
                    --     IME-safe direct Enter (60ms text-delta check), clickable Send pill, Esc & click-outside close
                    pc.bShowMouseCursor = true
                    input_calls = {}
                    local pushed_chats = {}
                    local orig_push_chat = ui.ipc.push_human_chat
                    ui.ipc.push_human_chat = function(_, txt, tgt)
                        pushed_chats[#pushed_chats + 1] = { text = txt, target = tgt }
                        return #pushed_chats
                    end
                    ipc_client.paused_seats.goddess = true
                    assert(not ui:open_chat_input(), "native mode does not take chat focus")
                    ipc_client.paused_seats.goddess = false
                    assert(ui:open_chat_input() == true, "chat input opens cleanly")
                    assert(ui.chat_open == true and ui.chat_border.vis == 0, "chat bar visible")
                    assert(count(input_calls, "UIOnly") == 0, "chat input must NEVER use UIOnly")
                    assert(count(input_calls, "GameAndUI") >= 1, "chat input uses GameAndUI")
                    assert(ui.chat_input.kind == "/Script/UMG.EditableText", "chat uses transparent EditableText, got " .. tostring(ui.chat_input.kind))
                    -- Focus wobble (true -> false) MUST NOT cancel the chat input!
                    local chat_focus = true
                    ui.chat_input.HasKeyboardFocus = function() return chat_focus end
                    ui.chat_input.GetText = function(selfb) return selfb.text or "" end
                    tick(0.1)
                    chat_focus = false
                    tick(0.4)
                    assert(ui.chat_open == true, "focus wobble MUST NOT auto-cancel chat input")
                    assert(ui:handle_escape() == true and ui.chat_open == false, "Esc MUST close chat input")
                    assert(ui.chat_border.vis == 1, "chat bar collapsed after Esc")
                    -- Click outside the chat bar (top-left, well outside bottom-center 800x54) closes it
                    assert(ui:open_chat_input() == true, "chat reopens")
                    tick(0.2)
                    mouse.vx, mouse.vy = 200.0, 200.0
                    pulse_key("LeftMouseButton")
                    tick(0.05)
                    release_key("LeftMouseButton")
                    assert(ui.chat_open == false and ui.chat_border.vis == 1, "outside click MUST close chat input")
                    -- Direct Enter IME-delta guard: if text changes within 60ms (IME commit), stay open;
                    -- next Enter with stable text submits crisply in 60ms!
                    assert(ui:open_chat_input() == true, "chat reopens for Enter test")
                    tick(0.2)
                    ui.chat_input.text = "woxuan"
                    assert(ui:handle_chat_enter_key() == true, "Enter queued")
                    ui.chat_input.text = "我选左" -- IME commits Chinese right after Enter
                    tick(0.08)
                    assert(ui.chat_open == true and #pushed_chats == 0, "IME text change on Enter MUST NOT prematurely submit")
                    assert(ui:handle_chat_enter_key() == true, "second Enter queued")
                    tick(0.08)
                    assert(ui.chat_open == false and #pushed_chats == 1, "stable Enter MUST submit after 60ms guard")
                    assert(pushed_chats[1].text == "我选左", "submitted text must match")
                    -- Clicking right-side Send pill (x ~ 1320 on 1920x1080 bottom-center 800x54 bar) sends immediately
                    assert(ui:open_chat_input() == true, "chat reopens for Send button test")
                    tick(0.2)
                    ui.chat_input.text = "点击发送测试"
                    mouse.vx, mouse.vy = 1320.0, 982.0
                    pulse_key("LeftMouseButton")
                    tick(0.05)
                    release_key("LeftMouseButton")
                    assert(ui.chat_open == false and #pushed_chats == 2, "clicking Send pill MUST submit immediately")
                    assert(pushed_chats[2].text == "点击发送测试", "Send pill text must match")
                    ui.ipc.push_human_chat = orig_push_chat

                    -- 7. Esc game menu: injection attempted only when the native menu is open; re-injects on recreate
                    -- Native-like VerticalBox: GetChildrenCount / GetChildAt / RemoveChild / AddChildToVerticalBox with slots
                    local function mk_slot(pad)
                        local sl = mk_widget("VerticalBoxSlot")
                        sl.Padding = pad or { Left = 0.0, Top = 10.0, Right = 0.0, Bottom = 10.0 }
                        sl.HorizontalAlignment = 2
                        sl.SetPadding = function(selfs, p2) selfs.Padding = p2 end
                        return sl
                    end
                    local function mk_vbox()
                        local box = mk_widget("VerticalBox")
                        box.kids = {}
                        box.GetChildrenCount = function(selfb) return #selfb.kids end
                        box.GetChildAt = function(selfb, i) return selfb.kids[i + 1] end
                        box.GetChildIndex = function(selfb, c)
                            for i, k in ipairs(selfb.kids) do if k == c then return i - 1 end end
                            return -1
                        end
                        box.RemoveChild = function(selfb, c)
                            for i, k in ipairs(selfb.kids) do
                                if k == c then table.remove(selfb.kids, i); c._parent = nil; return true end
                            end
                            return false
                        end
                        box.AddChildToVerticalBox = function(selfb, c)
                            selfb.kids[#selfb.kids + 1] = c
                            c._parent = selfb
                            c.Slot = mk_slot({ Left = 0.0, Top = 0.0, Right = 0.0, Bottom = 0.0 })
                            return c.Slot
                        end
                        box.AddChild = box.AddChildToVerticalBox
                        return box
                    end
                    local function named(name)
                        local w = mk_widget("WB_UINavButton_UseImage_C")
                        w.GetFName = function() return { ToString = function() return name end } end
                        return w
                    end
                    local function mk_menu()
                        local panel = mk_vbox()
                        local m = mk_widget("BCS_GameMenuWidget")
                        for _, nm in ipairs({ "TrickListButton", "SettingButton", "TitleButton", "QuitButton", "BackButton" }) do
                            local w = named(nm)
                            panel.kids[#panel.kids + 1] = w
                            w._parent = panel
                            w.Slot = mk_slot()
                            m[nm] = w
                        end
                        m.SettingButton.GetClass = function() return { IsValid = function() return true end } end
                        m.SettingButton.GetDesiredSize = function() return { X = 300.0, Y = 60.0 } end
                        m.panel = panel
                        return m
                    end
                    game_menu = mk_menu()
                    find_calls = {}
                    tick(1.2)
                    assert((find_calls.BCS_GameMenuWidget or 0) == 0, "no FindFirstOf for the game menu while it is reported closed")
                    assert(ui.gm_btn == nil, "no injection while the menu is closed")
                    gm_open = true
                    find_calls = {}
                    tick(0.6)
                    assert(ui.gm_btn ~= nil and ui.gm_btn._parent == game_menu.panel, "game-menu entry injected next to SettingButton's panel")
                    assert(ui.gm_btn.text == "模式与纯对战", "game-menu entry label")
                    local kids = game_menu.panel.kids
                    assert(#kids == 6 and kids[2] == game_menu.SettingButton and kids[3] == ui.gm_btn
                        and kids[4] == game_menu.TitleButton and kids[5] == game_menu.QuitButton and kids[6] == game_menu.BackButton,
                        "entry must sit directly after 设置 with the rest re-added in original order")
                    assert(kids[4].Slot.HorizontalAlignment == 2, "re-added children keep their slot alignment")
                    -- 6 x (10+10) = 120 px padding; our button adds 60 + 20 -> scale (120-80)/120 = 1/3
                    for _, k in ipairs(kids) do
                        assert(math.abs(k.Slot.Padding.Top - 10.0 / 3.0) < 1e-3 and math.abs(k.Slot.Padding.Bottom - 10.0 / 3.0) < 1e-3,
                            "vertical padding compressed proportionally, got " .. tostring(k.Slot.Padding.Top))
                    end
                    assert(logged("[GameMenu] child order before: TrickListButton,SettingButton,TitleButton,QuitButton,BackButton"), "logs child order before")
                    assert(logged("[GameMenu] child order after:"), "logs child order after")
                    tick(1.0)
                    assert((find_calls.BCS_GameMenuWidget or 0) <= 1, "cached menu: no repeated FindFirstOf while it stays open")
                    local first_btn = ui.gm_btn
                    pc.bShowMouseCursor = true
                    input_calls = {}
                    ui.gm_btn.IsPressed = function() return true end
                    tick(0.6)
                    ui.gm_btn.IsPressed = function() return false end
                    assert(ui.page_open == true, "game-menu entry opens the page")
                    assert(count(input_calls, "UIOnly") == 0 and count(input_calls, "GameAndUI") == 0, "over the native game menu the input mode is left alone")
                    ui:close_ai_settings_page()
                    assert(count(input_calls, "GameAndUI") == 0 and count(input_calls, "GameOnly") == 0, "close over the game menu keeps its input mode")
                    game_menu.IsInViewport = function() return false end
                    game_menu = mk_menu() -- menu widget recreated
                    tick(0.6)
                    assert(ui.gm_btn ~= nil and ui.gm_btn ~= first_btn and ui.gm_btn._parent == game_menu.panel, "re-inject into a recreated game menu")
                    local broken = mk_widget("BCS_GameMenuWidget") -- no SettingButton: logs, never crashes
                    game_menu.IsInViewport = function() return false end
                    game_menu = broken
                    tick(0.6)
                    assert(ui.gm_btn == nil and ui._gm_failed_for == broken, "failed clone is logged and not retried")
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
        )
        result = run()
    if result != "ok":
        return [f"Menu-entry suite failed: {result}"]
    print("[PASS] Menu-entry suite (AI settings page cursor/input restore, backdrop only while open, Title Pure Battle -> config page -> set_ui_settings then launch, F5/Esc, in-match page swap, Esc game-menu injection) verified.")
    return []


def _run_hand_overflow_discard_suite(lua, RawStateSnapshot, ControlFile, ControlSeats, DebugControl, SeatLease) -> list[str]:
    """Hand-overflow discard: player_discard phase, SkillData-based widget mapping, validation, priority fallback."""
    with tempfile.TemporaryDirectory(prefix="tipsy_lua_discard_") as tmp3:
        tmp3_dir = Path(tmp3)
        tmp3_posix = str(tmp3_dir).replace("\\", "/")
        now3 = time.time()
        ctrl = ControlFile(
            server_session_id="srv_discard",
            updated_at=now3,
            pure_battle_mode=True,
            debug=DebugControl(omniscient=False),
            seats=ControlSeats(
                player=SeatLease(claimed=True, client_id="p1", heartbeat_at=now3, ttl_seconds=30.0),
            ),
        )
        (tmp3_dir / "control.json").write_text(ctrl.model_dump_json(), encoding="utf-8")

        run = lua.eval(
            f"""
            function()
                local function ftext(s) return {{ ToString = function() return s end }} end
                local function arr(items)
                    local a = {{}}
                    for i, v in ipairs(items) do a[i] = v end
                    return a
                end
                local function card(id_num, name, passive)
                    return {{
                        IsValid = function() return true end,
                        GetFName = function() return ftext(string.format("DA_SkillItemV2_%04d", id_num)) end,
                        SkillItemID = id_num, ItemName = ftext(name), RequiredAlcohol = 0,
                        bCanSelect = not passive, bAutoRemove = passive, bIsSealed = false,
                        bRequiresUnopenedGlass = false,
                    }}
                end
                local pukey = card(9, "呕吐之吻", false)
                local check1 = card(1, "查验", false)
                local brk = card(6, "碎杯破局", false)
                local check2 = card(1, "查验", false)
                local buzz = card(201, "烂醉", true)
                local cool = card(3, "冷静", false)
                local hand = {{ pukey, check1, brk, check2, buzz, cool }}  -- hand indices 0..5
                local hand_limit = 4

                local function card_widget(asset)
                    return {{ IsValid = function() return true end, IsVisible = function() return true end, SkillData = asset }}
                end
                -- Widget child order deliberately differs from hand order
                local w_check2, w_pukey, w_buzz, w_check1, w_brk, w_cool =
                    card_widget(check2), card_widget(pukey), card_widget(buzz), card_widget(check1), card_widget(brk), card_widget(cool)
                local children = {{ w_check2, w_pukey, w_buzz, w_check1, w_brk, w_cool }}
                local page = {{
                    IsValid = function() return true end,
                    GetChildrenCount = function() return #children end,
                    GetChildAt = function(_, i) return children[i + 1] end,
                }}
                local switcher = {{
                    IsValid = function() return true end,
                    GetActiveWidget = function() return page end,
                    GetNumWidgets = function() return 1 end,
                    GetWidgetAtIndex = function() return page end,
                }}
                local selected = {{}}
                local available = nil
                local required_override = nil
                local selection = {{ IsValid = function() return true end }}
                selection.GetSelectedCount = function() return #selected end
                selection.GetRequiredCount = function() return required_override or (#hand - hand_limit) end
                selection.CanConfirm = function() return #selected == selection.GetRequiredCount() end
                selection.Init = function(_, items, required)
                    assert(#items > 0)
                    selected = {{}}
                    required_override = required
                end
                selection.IsSelected = function(_, a)
                    for _, w in ipairs(selected) do if w.SkillData == a then return true end end
                    return false
                end
                setmetatable(selection, {{ __index = function(_, k)
                    if k == "AvailableItems" then return available end
                    return nil
                end }})
                local visible = true
                local leave_prompt_open = false
                local confirmed = {{}}
                local mutate_native_hand = false
                local prog
                local function remove_native_cards(assets)
                    for _, asset in ipairs(assets) do
                        for i, owned in ipairs(hand) do
                            if asset == owned then table.remove(hand, i); break end
                        end
                    end
                end
                local right_btn = {{ IsValid = function() return true end, IsVisible = function() return visible end }}
                local bs = {{
                    IsValid = function() return true end,
                    IsVisible = function() return visible end,
                    ["Is Draw Card"] = true,
                    WB_ChoiseHandItem_Right = right_btn,
                    WidgetSwitcher = switcher,
                    DiscardSelection = selection,
                }}
                bs.OnSelected_Event = function(_, w)
                    for i, s in ipairs(selected) do
                        if s == w then table.remove(selected, i); return end
                    end
                    selected[#selected + 1] = w
                end
                bs["BndEvt__WB_MainGame_BeforeStart_V2_WB_ChoiseHandItem_Right_K2Node_ComponentBoundEvent_1_OnPressedRight__DelegateSignature"] = function()
                    assert(selection.CanConfirm(), "native confirmation requires the native pick count")
                    local names = {{}}
                    for _, w in ipairs(selected) do names[#names + 1] = w end
                    confirmed[#confirmed + 1] = names
                    if mutate_native_hand then
                        local assets = {{}}
                        for _, w in ipairs(selected) do assets[#assets + 1] = w.SkillData end
                        prog:DiscardCurrentSkillItems(assets)
                    end
                    visible = leave_prompt_open
                end
                prog = {{
                    IsValid = function() return true end,
                    GetCurrentSkillItems = function() return arr(hand) end,
                    BaseHandLimit = hand_limit,
                    GetHandLimit = function(self) return self.BaseHandLimit end,
                    GetHandOverflowCount = function(self) return #hand - self:GetHandLimit() end,
                    DiscardCurrentSkillItems = function(self, assets)
                        if #assets == self:GetHandOverflowCount() then remove_native_cards(assets) end
                    end,
                    GetLP = function() return 3 end, GetMaxLP = function() return 3 end, GetCoin = function() return 0 end,
                    GetSkillRankByAsset = function() return 1 end,
                }}
                _G.FindFirstOf = function(cls)
                    if cls == "BCS_PlayerProgressSubsystem" then return prog end
                    return nil
                end
                _G.FindAllOf = function(cls)
                    if cls == "WB_MainGame_BeforeStart_V2_C" then return {{ bs }} end
                    return {{}}
                end

                local config = require("config")
                local ipc_mod = require("ipc")
                local state_reader = require("state_reader")
                local ui_immersion = require("ui_immersion")
                local action_executor = require("action_executor")
                config.ipc.dir = "{tmp3_posix}"
                local reader = state_reader.new(config)
                local ipc_client = ipc_mod.new(config, {{}})
                local ui = ui_immersion.new(config, ipc_client)
                local ex = action_executor.new(config, ipc_client, reader, ui)
                ipc_client:poll_control()
                -- Enable opt-in Player AI for hand-overflow player MCP test
                ipc_client:toggle_seat_pause("player")
                assert(ipc_client:is_seat_mcp_active("player"), "player seat must be MCP-active")

                local function reset_prompt()
                    if not visible then
                        ex.last_overflow_tick_clock = -100.0
                        ex:tick_hand_overflow()
                    end
                    selected = {{}}
                    required_override = nil
                    visible = true
                    ex.last_overflow_discard_clock = -100.0
                end
                local function open_decision()
                    ex:set_phase("round_settlement")
                    ex.overflow_first_seen_clock = os.clock() - 10.0
                    ex.last_overflow_tick_clock = -100.0
                    ex:tick_hand_overflow()
                end
                local function w_asset_ids(list)
                    if list == nil then return "<none>" end
                    local out = {{}}
                    for _, w in ipairs(list) do
                        if w == w_check1 then out[#out + 1] = "check1"
                        elseif w == w_check2 then out[#out + 1] = "check2"
                        elseif w == w_pukey then out[#out + 1] = "pukey"
                        elseif w == w_brk then out[#out + 1] = "break"
                        elseif w == w_buzz then out[#out + 1] = "buzz"
                        elseif w == w_cool then out[#out + 1] = "cool" end
                    end
                    table.sort(out)
                    return table.concat(out, ",")
                end
                local R = {{}}
                -- os.clock() is CPU time (may be < grace windows in a fresh VM); shift it forward for this suite.
                local real_clock = os.clock
                os.clock = function() return real_clock() + 1000.0 end

                -- A. MCP-held Player seat -> player_discard decision (no auto-discard)
                reset_prompt()
                open_decision()
                R.phase_a = ex.phase
                R.active_seat_a = ex.active_seat
                R.decision_type_a = ex.decision_type
                R.decision_id_a = ex.decision_id
                R.confirmed_after_open = #confirmed
                local rctx = ex:get_runtime_context()
                local snap = reader:read_snapshot(rctx, false)
                R.snapshot_json = require("json").encode(snap)

                -- B. Validation errors (Lua side)
                local ok1, c1 = ex:execute_discard_cards({{ 0 }})
                R.err_count = c1
                local ok2, c2 = ex:execute_discard_cards({{ 3, 3 }})
                R.err_dup = c2
                local ok3, c3 = ex:execute_discard_cards({{ 3, 9 }})
                R.err_range = c3
                local ok4, c4 = ex:execute_discard_cards({{ 3, 4 }})
                R.err_passive = c4
                R.selected_after_errors = #selected

                -- C. Valid MCP discard maps hand indices 3 (check2) + 2 (break) by SkillData, not child position
                local ok5, c5, m5 = ex:execute_discard_cards({{ 3, 2 }})
                R.ok_valid = ok5
                R.msg_valid = tostring(m5)
                R.discarded_valid = w_asset_ids(confirmed[#confirmed])
                R.phase_after_valid = ex.phase

                -- D. Timeout fallback (AvailableItems unreadable -> passive buzz excluded): dup check + cool
                reset_prompt()
                open_decision()
                local fb_ok = ex:execute_fallback_turn("player", ex.decision_id, "turn_timeout")
                R.fb_ok = fb_ok
                R.fb_discarded = w_asset_ids(confirmed[#confirmed])
                R.phase_after_fb = ex.phase

                -- E. AvailableItems readable and includes Bad Buzz -> buzz goes first, then dup check
                reset_prompt()
                available = arr(hand)
                open_decision()
                ex:execute_fallback_turn("player", ex.decision_id, "turn_timeout")
                R.fb2_discarded = w_asset_ids(confirmed[#confirmed])
                available = nil

                -- F. Released seat + fast_forward: auto-discard without a decision
                reset_prompt()
                ex:set_phase("round_settlement")
                ipc_client.seat_leases.player.effective_mcp = false
                ipc_client.fast_forward_override = true
                ex.overflow_first_seen_clock = os.clock() - 10.0
                ex.last_overflow_tick_clock = -100.0
                ex:tick_hand_overflow()
                R.ff_phase = ex.phase
                R.ff_discarded = w_asset_ids(confirmed[#confirmed])
                R.confirm_total = #confirmed

                -- G. A combined prompt accepts both native cards and the appended hypnosis index.
                local function grant_hypnosis()
                    ex.directives.mod_hand = {{ {{ id = "MOD_HYPNOSIS" }} }}
                end
                ipc_client.seat_leases.player.effective_mcp = true
                ipc_client.fast_forward_override = false
                mutate_native_hand = true
                reset_prompt()
                grant_hypnosis()
                open_decision()
                local combined_snap = reader:read_snapshot(ex:get_runtime_context(), false)
                R.combined_snapshot = require("json").encode(combined_snap)
                assert(ex:execute_discard_cards({{ 3, 2, 6 }}))
                assert(#ex.directives.mod_hand == 0 and #hand == hand_limit and #confirmed == 5)
                assert(w_asset_ids(confirmed[5]) == "break,check2")

                -- H. Keeping hypnosis in a native prompt increases its native selection quota.
                hand = {{ pukey, check1, brk, check2, buzz, cool }}
                reset_prompt()
                grant_hypnosis()
                open_decision()
                leave_prompt_open = true
                assert(ex:execute_discard_cards({{ 0, 1, 2 }}))
                assert(#ex.directives.mod_hand == 1 and #hand == hand_limit - 1 and #confirmed == 6)
                assert(w_asset_ids(confirmed[6]) == "break,check1,pukey" and prog:GetHandLimit() == hand_limit)
                ex.last_overflow_tick_clock = -100.0
                ex:tick_hand_overflow()
                assert(ex.phase == "round_settlement" and #confirmed == 6, "native burn cannot reopen its discard")
                visible = false

                -- I. At the native hand limit, hypnosis can cause overflow without a native widget.
                hand = {{ pukey, check1, brk, check2 }}
                ipc_client.pending_events = {{}}
                ex.last_overflow_tick_clock = os.clock()
                ex:publish_player_input("player_turn")
                assert(ex.phase == "player_discard" and ex.discard_ctx.required_count == 1)
                local discard_id = ex.decision_id
                ex:publish_player_input("player_turn")
                assert(ex.decision_id == discard_id and #ipc_client.pending_events == 1)
                assert(ipc_client.pending_events[1].type == "hand_overflow")
                assert(ex:execute_discard_cards({{ 4 }}))
                assert(#ex.directives.mod_hand == 0 and #hand == hand_limit and ex.phase == "player_turn")
                assert(ex.decision_id ~= discard_id and ipc_client.pending_events[2].type == "hand_overflow_discarded")
                assert(ipc_client.pending_events[4].data.phase == "player_turn")
                assert(#confirmed == 6, "the absent native prompt must not be confirmed")

                -- J. A full native hand plus hypnosis must use the game's discard selection.
                ipc_client.seat_leases.player.effective_mcp = false
                grant_hypnosis()
                local hyp = card(0, "催眠", false)
                ui.hypnosis_display_asset = function() return hyp end
                local fan
                bs.SyncHandCards = function(_, cards) fan = cards end
                bs.RefreshDiscardVisuals = function() end
                prog.RemoveCurrentSkillItem = function(_, asset) remove_native_cards({{ asset }}) end
                for _, pick in ipairs({{5, 1}}) do
                    if #ex.directives.mod_hand == 0 then grant_hypnosis() end
                    prog.CurrentSkillItems = hand
                    ex:reserve_draw_slot()
                    assert(prog:GetHandOverflowCount() == 1)
                    ex:bind_native_discard(bs)
                    assert(#fan == 5 and fan[5] == hyp and selection:GetRequiredCount() == 1)
                    assert(#hand == 4 and not selection:CanConfirm())
                    bs:OnSelected_Event(card_widget(fan[pick]))
                    ex:begin_native_discard(bs)
                    assert(prog:GetHandLimit() == hand_limit and hand[5] == hyp)
                    prog:DiscardCurrentSkillItems({{fan[pick]}})
                    ex:end_native_discard(bs)
                    assert(#hand + #ex.directives.mod_hand == hand_limit)
                    assert(#ex.directives.mod_hand == (pick == 5 and 0 or 1))
                    assert(not ex.native_discard and not ex.draw_reservation)
                end

                -- K. Only the actual hand ability opens a hypnosis play window.
                assert(not ex:is_hypnosis_hand_phase("player_turn"))
                ex.active_abilities.select_trick_card = {{ IsValid = function() return true end, bIsActive = true }}
                assert(ex:is_hypnosis_hand_phase("player_turn"))
                assert(not ex:is_hypnosis_hand_phase("player_select_glass"))
                ex.active_abilities.select_glass_player = {{ IsValid = function() return true end, bIsActive = true }}
                assert(not ex:is_hypnosis_hand_phase("player_turn"))
                os.clock = real_clock
                return R
            end
            """
        )
        r = run()
        snap_body = json.loads(r["snapshot_json"])
        snap_body.update({"protocol_version": "1.1", "bridge_session_id": "b", "seq": 1, "sent_at": now3})
        snap = RawStateSnapshot.model_validate(snap_body)

        assert r["phase_a"] == "player_discard", r["phase_a"]
        assert r["active_seat_a"] == "player"
        assert r["decision_type_a"] == "discard_cards"
        assert str(r["decision_id_a"]).endswith("player_discard")
        assert r["confirmed_after_open"] == 0, "MCP-held player seat must NOT auto-discard"
        assert snap.game.phase == "player_discard" and snap.game.active_seat == "player"
        assert snap.player.hand_limit == 4
        assert snap.player.discard_required == 2
        assert [c.index for c in snap.player.hand] == [0, 1, 2, 3, 4, 5]
        legal = snap.legal_actions.player
        assert len(legal) == 1 and legal[0]["tool"] == "discard_cards", legal
        assert legal[0]["required_count"] == 2
        assert legal[0]["valid_card_indices"] == [0, 1, 2, 3, 5], legal[0]  # passive 烂醉 (4) excluded
        assert legal[0]["hand_limit"] == 4

        assert r["err_count"] == "WRONG_DISCARD_COUNT", r["err_count"]
        assert r["err_dup"] == "DUPLICATE_CARD_INDEX", r["err_dup"]
        assert r["err_range"] == "INVALID_CARD_INDEX", r["err_range"]
        assert r["err_passive"] == "INVALID_CARD_INDEX", r["err_passive"]
        assert r["selected_after_errors"] == 0, "validation errors must not touch the widget"

        assert r["ok_valid"] is True, r["msg_valid"]
        assert r["discarded_valid"] == "break,check2", r["discarded_valid"]
        assert r["phase_after_valid"] == "round_settlement"

        assert r["fb_ok"] is True
        assert r["fb_discarded"] == "check2,cool", r["fb_discarded"]
        assert r["phase_after_fb"] == "round_settlement"
        assert r["fb2_discarded"] == "buzz,check2", r["fb2_discarded"]

        assert r["ff_phase"] == "round_settlement", r["ff_phase"]
        assert r["ff_discarded"] == "check2,cool", r["ff_discarded"]
        assert r["confirm_total"] == 4, r["confirm_total"]
        combined = json.loads(r["combined_snapshot"])
        assert combined["player"]["discard_required"] == 3
        assert combined["player"]["hand"][-1]["id"] == "MOD_HYPNOSIS"
        assert combined["player"]["hand"][-1]["index"] == 6
        assert combined["directives"]["hypnosis"]["mod_hand"][0]["index"] == 0
        assert combined["legal_actions"]["player"][0]["valid_card_indices"] == [0, 1, 2, 3, 5, 6]

    print("[PASS] Hand-overflow discard suite (player_discard decision, SkillData widget mapping, validation, priority fallback) verified.")

    return []


def _run_directives_suite(lua) -> list[str]:
    """Directive system v2.0 offline suites (design §12 「离线 Lua」): core rules, game-side integration and UI.

    Each lives in its own verify_directives_*.py (also runnable standalone) and is wired in here so this one
    command stays the single gate for every Lua change.
    """
    if str(MOD_DIR) not in sys.path:
        sys.path.insert(0, str(MOD_DIR))
    from verify_directives_core import run_directives_suite
    from verify_directives_integration import run_integration_suite
    from verify_directives_ui import run_directives_ui_suite

    errors = list(run_directives_suite(lua))
    errors.extend(run_integration_suite(lua))
    errors.extend(run_directives_ui_suite(lua))
    # real Lua bridge <-> real Python MCP server over the file IPC; needs the server's own dependencies
    try:
        import httpx  # noqa: F401
        import uvicorn  # noqa: F401

        from verify_directives_wire import run_wire_suite
    except ImportError as exc:
        print(f"[SKIP] Directive wire suite ('{exc.name}' missing). Run it with: uv run --locked --extra dev "
              'python ue4ss_mod/TipsyGoddessMCP/verify_directives_wire.py')
    else:
        if not errors:
            errors.extend(run_wire_suite())
        else:
            print("[SKIP] Directive wire suite (earlier directive suites failed).")
    return errors


def main() -> int:
    all_errors: list[str] = []
    all_errors.extend(check_static_hygiene())
    all_errors.extend(check_header_symbols())
    ui_static_errors = check_ui_routing_static()
    if not ui_static_errors:
        print("[PASS] UI routing static checks (no show_fallback_subtitle in hotkeys/on_bar_button_clicked; player seat never hits native box/voice).")
    all_errors.extend(ui_static_errors)
    menu_static_errors = check_menu_entry_static()
    if not menu_static_errors:
        print("[PASS] Menu-entry static checks (no bar/corner code, no tofu glyphs, no slang copy, no bracket labels).")
    all_errors.extend(menu_static_errors)
    all_errors.extend(run_lua54_runtime_suite())

    if all_errors:
        print("\n[FAIL] Offline validation found issues:")
        for e in all_errors:
            print(f"  - {e}")
        return 1

    print("\n[OK] All offline TipsyGoddessMCP Lua Bridge checks PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
