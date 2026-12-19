# Tipsy Goddess Bidirectional MCP ↔ RE-UE4SS Lua IPC Protocol (v1.2)

This specification defines the file-based Inter-Process Communication (IPC) protocol between:

- **Lua Bridge** (running inside *PUKEY GODDESS SHOT TRICK* / UE 5.8 via RE-UE4SS Lua 5.4)
- **MCP Server** (Python 3.12+ process exposing `/mcp/player`, `/mcp/goddess`, and `--stdio`)

> **Version Compatibility**: Protocol `v1.1` is strictly additive over `v1.0`, and `v1.2` is strictly additive over `v1.1` (gameplay upgrade v2.0: Goddess Dare, Hypnosis card, Bar Deal, balance tweaks; see §8). Readers SHOULD accept `"1.0"`, `"1.1"` and `"1.2"` while emitting `"1.2"`. Every v1.2 field has a default, so v1.1 snapshots still parse; sections 1–7 describe the v1.1 baseline and their JSON examples still show `"1.1"`.

## 1. Design Constraints & Guarantees

1. **100% Pure Standard Lua 5.4**: The Lua Bridge requires **zero C++ compilation**, **zero native DLLs**, **zero `lfs` (LuaFileSystem)**, and **zero `io.popen` / `os.execute` calls** during gameplay. Lua only uses `io.open`, `os.rename`, `os.remove`, `os.time`, `os.clock`, and a pure-Lua JSON encoder/decoder.
2. **Windows NTFS Atomic & Race-Free**:
   - On Windows, C `rename()` (used by Lua `os.rename`) fails if the destination path already exists.
   - Therefore, every queued message (both state snapshots and commands) uses a **globally unique monotonic filename** (`<prefix>_<session_id>_<seq>.json`). Writers write to `<name>.tmp`, close the handle, and atomically rename to `<name>.json`. Readers ignore `*.tmp` files and never observe partial JSON.
   - The single mutable control file (`control.json`) is written **only by Python** using `os.replace()` (Windows `MoveFileExW(MOVEFILE_REPLACE_EXISTING)`) with short retry backoff. If Lua hits a transient sharing violation while reading `control.json`, it skips that tick and keeps its cached control state.
3. **Zero Directory Listing Required in Lua**:
   - Python scans `state_<bridge_session>_<seq>.json` using `os.scandir`.
   - Lua reads exact known filenames only: `control.json` and `cmd_<server_session>_<seat>_<seq:08d>.json`.
4. **Zero Deadlock & Non-Blocking Async Guarantees**:
   - Connect-to-takeover / disconnect-to-restore via heartbeat lease in `control.json`.
   - Configurable turn timeout fallback (`fallback_turn` command from MCP server, plus Lua-side lease expiration watchdog if the MCP server crashes).
   - The Hell Mode shuffle window runs asynchronously. If the Goddess is still deciding when the cups settle, Lua waits to publish `player_turn` until the window closes or the safety timer expires.
5. **Defense-in-Depth Fog of War & Split Drink/Effect Isolation**:
   - Default `debug.omniscient = false` is propagated to Lua via `control.json`.
   - Base drink fields (`drink_id`, `drink_name`, `abv_default`, `tp`) are split from player-applied effect fields (`modifiers`, `effective_abv`, `effects`) so Goddess `peek()` in Hell Mode reveals ONLY the current base drink and NEVER leaks player-applied modifiers (e.g. `multiplier_x2` from 恶魔的祝福).
   - The MCP Server **additionally** enforces strict per-seat perspective filtering before returning any data to `/mcp/player` or `/mcp/goddess`.

---

## 2. Shared IPC Directory & File Layout

All IPC files live in a single flat directory `ipc_dir` (no runtime `mkdir` required from Lua):

- Default Windows path: `%LOCALAPPDATA%\TipsyGoddessMCP\ipc`
- Configurable in `config.toml` (`[ipc].dir`) and mirrored in the Lua Bridge config.

| Filename Pattern | Direction | Writer | Reader | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `state_<bridge_session>_<seq:08d>.json` | Lua → Python | Lua Bridge | MCP Server | Full state snapshot + delta events + optional goddess shuffle window + `human_chat` + command ACKs |
| `control.json` | Python → Lua | MCP Server | Lua Bridge | Active `server_session_id`, seat leases & heartbeats, mode flags (`pure_battle_mode`, `goddess_can_peek`, `shuffle_window_hold_seconds`, `public_history`, `voice_enabled`), `debug.omniscient` |
| `cmd_<server_session>_<seat>_<seq:08d>.json` | Python → Lua | MCP Server | Lua Bridge | Ordered per-seat commands (`player` or `goddess`) |
| `*.tmp` | Internal | Either | Ignored | Staging files before atomic rename; readers MUST ignore all `*.tmp` files |

### Session IDs & Sequence Numbers

- `bridge_session`: Generated once by Lua when the bridge initializes, e.g. `string.format("%d_%04x", os.time(), math.random(0, 65535))`. Alphanumeric + underscore only (`[A-Za-z0-9_]+`).
- `server_session`: Generated once by Python when the MCP server starts, e.g. `srv_<unix_ms>_<8hex>`. Alphanumeric + underscore only.
- `seq`: Strictly monotonic positive integer formatted as 8 zero-padded digits (`00000001`, `00000002`, ...), starting at `1` for each new session.
- **Restart handling**:
  - If the game restarts, Lua generates a new `bridge_session` and starts `state` at `seq = 1`. Python detects the new `bridge_session` (by newer `sent_at` / new session ID), deletes stale `state_<old_session>_*.json` files, rotates `server_session_id`, resets per-seat `cmd_seq` to `0`, and immediately rewrites `control.json` so Lua resets `next_cmd_seq` to `1` and accepts post-restart commands seamlessly.
  - If the MCP server restarts, Python generates a new `server_session`, writes `control.json` with the new `server_session`, and starts each seat's `cmd` sequence at `1`. Lua detects `control.server_session_id ~= last_server_session_id` and resets `next_cmd_seq["player"] = 1`, `next_cmd_seq["goddess"] = 1`.

---

## 3. Atomic Write & Cleanup Rules

### 3.1 Lua Writing `state_<bridge_session>_<seq:08d>.json`

```lua
local tmp_path = string.format("%s/state_%s_%08d.tmp", ipc_dir, bridge_session, seq)
local dst_path = string.format("%s/state_%s_%08d.json", ipc_dir, bridge_session, seq)
local f = assert(io.open(tmp_path, "wb"))
f:write(json_encode(payload))
f:flush()
f:close()
local ok, err = os.rename(tmp_path, dst_path)
if seq > 30 then
    os.remove(string.format("%s/state_%s_%08d.json", ipc_dir, bridge_session, seq - 30))
end
```

### 3.2 Python Writing `control.json` and `cmd_<server_session>_<seat>_<seq:08d>.json`

- For `cmd_*`: write `cmd_<server_session>_<seat>_<seq:08d>.tmp`, fsync/close, `os.replace(tmp, dst)`.
- For `control.json`: write `control.<pid>.<nonce>.tmp`, close, `os.replace(tmp, control.json)` with Windows `PermissionError` retry backoff.
- Lua calls `os.remove(cmd_path)` after parsing and increments `next_cmd_seq[seat]` unconditionally so a command is never executed twice.

---

## 4. `control.json` Schema (MCP Server → Lua Bridge)

Updated on seat claim/release, mode/debug change, command enqueue, and every **2.0 seconds** as a heartbeat.

```json
{
  "protocol_version": "1.1",
  "server_session_id": "srv_1733730000123_a1b2c3d4",
  "updated_at": 1733730002.50,
  "pure_battle_mode": false,
  "fast_forward": false,
  "goddess_can_peek": false,
  "shuffle_window_hold_seconds": 0.0,
  "public_history": true,
  "voice_enabled": true,
  "ui_settings_bridge_id": null,
  "ui_settings_ack_seq": 0,
  "debug": {
    "omniscient": false
  },
  "seats": {
    "player": {
      "claimed": true,
      "client_id": "http-sess-8f31a",
      "heartbeat_at": 1733730002.50,
      "ttl_seconds": 10.0,
      "latest_cmd_seq": 4
    },
    "goddess": {
      "claimed": true,
      "client_id": "http-sess-9b21c",
      "heartbeat_at": 1733730002.50,
      "ttl_seconds": 10.0,
      "latest_cmd_seq": 2
    }
  }
}
```

### Mode Flags in `control.json`

- `pure_battle_mode` (`bool`, default `false`): Continuous tabletop duel mode (entered via native Title Menu `"纯对战模式"` or `--pure-battle`; skips 3D bar exploration and loops cleanly back to the table on match end). **Does NOT enable fast-forward or auto-skip.**
- `fast_forward` (`bool`, default `false`): Opt-in AI-vs-AI speed mode (`--fast-forward` or in-game `AI快进` toggle). Strictly decoupled from `pure_battle_mode`; when `false` (all human play), Lua MUST NOT call `SetFastForward(true)`, `pc:OnNext()`, `RequestSkip()`, or auto-click non-decision UI!
- `goddess_can_peek` (`bool`, default `false`): Enable **Hell Mode** post-shuffle Goddess `peek()` (at most once per eligible turn; disabled on rule-selection and rule-active turns).
- `shuffle_window_hold_seconds` defaults to `0.0` for concurrent play. A positive value delays publication of the MCP player turn for up to that many seconds. Human input stays live.
- `public_history` (`bool`, default `true`): Populate and expose A4 public tabletop history (`drink_history`, `special_drinks_drunk`, `tricks_used`, `reroll_cost`) to both seats.
- `voice_enabled` (`bool`, default `true`): Enable official Femme Soule voice asset resolution & playback (`/Game/Bacchus/Audio/Voice/<asset>`).
- `ui_settings_bridge_id` identifies the Lua session whose settings were acknowledged. It is null until the first snapshot.
- `ui_settings_ack_seq` is the highest `ui_settings.seq` applied for that session. A higher counter left on disk by another game cannot acknowledge a new click.

### Single-Instance Lockfile, `/health` Seat Engagement & Auto-Managed Lifecycle
- PID Lockfile: `%LOCALAPPDATA%\TipsyGoddessMCP\server.pid` (contains plain integer PID on line 1; prevents duplicate instances on port `47651`).
- `--auto-exit-with-game`: watches `PUKEY_GODDESS_SHOT_TRICK-Win64-Shipping.exe` via zero-console Windows Toolhelp32 API (15s startup grace window, shuts down cleanly 3s after game exits).
- `POST http://127.0.0.1:47651/shutdown`: localhost-only graceful shutdown endpoint for the in-game `MCP 服务` Stop button (<100ms, zero `taskkill` flash).
- **`GET /health` Seat Fields (`claimed` vs `engaged`)**:
  - `seats.<seat>.claimed` (`bool`): `true` as soon as an MCP client establishes an active session on `/mcp/<seat>` (e.g. `initialize` / tool discovery).
  - `seats.<seat>.engaged` (`bool`): remains `false` during passive MCP `initialize` / tool discovery and flips to `true` only once the agent actually enters active gameplay (`wait_for_turn`, `execute_action`, `peek`, or `pass_window`); cleared to `false` on `release_seat` or full disconnect.
  - The turn-timeout `fallback_turn` watchdog activates ONLY when `claimed && engaged`, preventing passive client connections from triggering Turn-0 auto-play. External tools (such as `scripts/recording/obs_recorder.py --wait-player-claim`) prefer `seats.player.engaged == true` (falling back to `claimed` when `engaged` is absent).

---

## 5. `state_<bridge_session>_<seq:08d>.json` Schema (Lua Bridge → MCP Server)

Emitted whenever state mutates, a decision/optional window opens or closes, a command is acked, `human_chat` arrives, hotkey pause toggles, or every **1.0s** as a keepalive.

```json
{
  "protocol_version": "1.1",
  "bridge_session_id": "1733730000_7f1a",
  "seq": 14,
  "sent_at": 1733730010.25,
  "game": {
    "in_match": true,
    "match_id": "match_001",
    "round_number": 2,
    "turn_number": 5,
    "phase": "player_turn",
    "active_seat": "player",
    "decision_id": "m001_r2_t5_player_turn",
    "decision_type": "player_turn_action",
    "winner": null,
    "pure_battle_mode": false,
    "fast_forward": false
  },
  "goddess_optional_window": {
    "window": "shuffle",
    "window_id": "m001_r2_t5_goddess_shuffle_window",
    "open": true,
    "opened_at": 1733730010.20,
    "can_peek": true
  },
  "ui_settings": {
    "seq": 1,
    "goddess_can_peek": true,
    "pure_battle_mode": false,
    "fast_forward": false
  },
  "takeover_control": {
    "paused": false,
    "hotkey": "F8",
    "paused_seats": [],
    "seat_states": {
      "player": "mcp",
      "goddess": "mcp"
    }
  },
  "table": {
    "glasses": [
      {
        "index": 0,
        "position": "left",
        "consumed": false,
        "known_by_player": true,
        "known_by_goddess": false,
        "peeked_by_goddess": true,
        "effects_known_by_goddess": false,
        "drink_id": "DA_Drink_0020",
        "drink_name": "地狱龙舌兰",
        "abv_default": 5,
        "effective_abv": 10,
        "abv": 10,
        "tp": 2,
        "effects": [],
        "modifiers": ["multiplier_x2"]
      }
    ],
    "goddess_peeked_this_turn": {
      "shuffle": true,
      "select": false
    },
    "goddess_peek_blocked_reason": null,
    "reroll_cost": 100
  },
  "player": {
    "alcohol": 12,
    "max_alcohol": 32,
    "intoxication_stage": "A",
    "candles": 2,
    "max_candles": 2,
    "coins": 450,
    "souls": [],
    "hand": [
      {
        "index": 0,
        "id": "DA_SkillItemV2_0001",
        "name": "查验",
        "description": "点燃火焰，辨认一只酒杯里酒的种类。",
        "playable": true,
        "requires_target_glass": true,
        "min_alcohol": 1
      }
    ],
    "hand_limit": 4,
    "discard_required": 0,
    "skill_item_choices": [],
    "drink_history": [
      { "round": 1, "turn": 0, "drink_id": "DA_Drink_0010", "drink_name": "地狱味美思", "abv": 1 }
    ],
    "special_drinks_drunk": ["DA_Drink_0080"],
    "tricks_used": [
      { "round": 1, "turn": 1, "card_id": "DA_SkillItemV2_0001", "card_name": "查验", "target_glass": 2 }
    ]
  },
  "goddess": {
    "alcohol": 18,
    "max_alcohol": 78,
    "intoxication_stage": "A",
    "candles": 2,
    "max_candles": 2,
    "souls": [],
    "active_rules": [],
    "rule_proposal_options": [],
    "pending_rule_proposal": null,
    "drink_history": [
      { "round": 1, "turn": 0, "drink_id": "DA_Drink_0020", "drink_name": "地狱龙舌兰", "abv": 5 }
    ],
    "shuffle_peek_memory": {
      "round": 2,
      "turn": 5,
      "window_id": "m001_r2_t5_goddess_shuffle_window",
      "peeked_at": "shuffle",
      "glasses": [
        { "index": 0, "position": "left", "drink_id": "DA_Drink_0020", "drink_name": "地狱龙舌兰", "abv_default": 5, "tp": 2 }
      ]
    }
  },
  "legal_actions": {
    "player": [
      { "tool": "play_trick_card", "valid_card_indices": [0], "cards_requiring_target_glass": [0], "valid_target_glasses": [0, 1, 2] },
      { "tool": "select_glass", "valid_glass_indices": [0, 1, 2] }
    ],
    "goddess": []
  },
  "events": [
    {
      "event_id": 22,
      "type": "goddess_peeked",
      "actor": "goddess",
      "summary": "Femme Soule peeked at the glasses (shuffle window).",
      "data": { "window": "shuffle" },
      "visibility": "public",
      "timestamp": 1733730010.22
    }
  ],
  "human_chat_events": [],
  "command_acks": []
}
```

### 5.1 Split Glass Drink vs Player-Applied Effects & Fog of War Rules

When `debug.omniscient == false`:
1. **`position` (`"left" | "center" | "right"`)**: Always visible to both seats so both sides share identical screen-space references (`0=left`, `1=center`, `2=right` verified against player screen).
2. **`/mcp/player` view**:
   - Glass `known` = `known_by_player` (or `consumed`).
   - When `known == true`: exposes `drink_id`, `drink_name`, `abv_default`, `effective_abv`, `abv` (effective), `tp`, `modifiers`, `effects`.
   - When `known == false`: sets `drink_id`, `drink_name`, `abv_default`, `effective_abv`, `abv`, `tp` to `null` (retaining any player-known `modifiers` if present).
   - Strips `known_by_goddess`, `peeked_by_goddess`, `effects_known_by_goddess`, `goddess.rule_proposal_options`, and `goddess.shuffle_peek_memory`.
   - Sees `table.goddess_peeked_this_turn` (`{shuffle, select}`) and `goddess_peeked` public events (ZERO drink leak!).
3. **`/mcp/goddess` view**:
   - Glass `known` = `known_by_goddess` or `peeked_by_goddess` or `consumed`.
   - When `consumed == true` or `effects_known_by_goddess == true`: exposes full base drink AND `effective_abv` / `modifiers` / `effects`.
   - When `known == true` via `peek()` ONLY (`consumed == false` and `effects_known_by_goddess == false`):
     - Exposes **ONLY current base drink**: `drink_id`, `drink_name`, `abv_default`, `abv` (= `abv_default`), `tp`.
     - **STRICTLY STRIPS** `effective_abv`, `modifiers` (e.g. `multiplier_x2`), and `effects`!
   - When `known == false`: sets `drink_id`, `drink_name`, `abv_default`, `abv`, `tp` to `null` and strips `effective_abv`, `modifiers`, `effects`.
   - Strips `known_by_player`, `player.hand`, `player.skill_item_choices`, `player.hand_limit`, `player.discard_required` (Goddess keeps `player.hand_count` only).
   - Strips `target_glass` (and target glass drink details) from `trick_card_played` events AND from `player.tricks_used[]` entries (retaining `card_id` & `card_name`).
   - Exposes `goddess.shuffle_peek_memory` (base drinks captured at shuffle time).

### 5.2 Single-Peek Window (`goddess_optional_window`) & Rule-Turn Restriction

- Lua may open the window during `ShuffleDrinksOnBoard` when the Hell Mode Goddess is active and peeking is allowed. Two consecutive live reads must show the same three hidden, unconsumed drinks at distinct positions. The usual post-shuffle path can open the window if the early check did not. Both paths share one opportunity per turn. By default the window overlaps `player_turn` and `player_select_glass`. Playing a card (including hypnosis) or committing a glass closes it immediately. Browsing the hand or entering glass selection leaves it open.
- **Rule-turn peek restriction (`table.goddess_peek_blocked_reason`)**:
  - `table.goddess_peek_blocked_reason` (`"rule_selection_turn" | "rule_active_turn" | "no_peek_deal" | null`) is transparently exposed to **both** seats (and surfaced in turn briefs when non-null).
  - On any round where a Femme rule proposal was triggered/selected this cycle (`"rule_selection_turn"`) or any Femme rule is actively in effect (`"rule_active_turn"`, i.e. `goddess.active_rules` is non-empty), Lua MUST NOT open `goddess_optional_window` (`goddess_shuffle_window`), and both Lua and the MCP Server MUST reject `peek()` with `error_code = "PEEK_DISABLED_ON_RULE_TURN"`.
- On unrestricted turns, Goddess may call `peek()` **at most once per turn**, strictly during `goddess_shuffle_window` (a 2nd `peek()` returns `ALREADY_PEEKED_THIS_TURN`; calling `peek()` during `goddess_turn` returns `PEEK_NOT_ALLOWED_IN_PHASE`; calling `peek()` after the window closes returns `WINDOW_CLOSED`).
- `pass_window`, `say_dialogue(..., wait_next=true)`, `peek(..., wait_next=true)` and a successful window-bound `push_glass(..., wait_next=true)` close the window. An early close lets the animation finish. If the player turn is already waiting, it can proceed immediately. A timeout or Goddess disconnect also releases the wait.
- Once closed, `peeked_by_goddess` is `false` on unconsumed glasses in `goddess_turn` (no live leak of post-shuffle player card mutations); Goddess relies on her frozen `goddess.shuffle_peek_memory` snapshot.

### 5.3 Public History (`public_history == true`)

Exposed identically to both seats (with `target_glass` stripped from `player.tricks_used` on `/mcp/goddess`):
- `player.drink_history`, `goddess.drink_history`
- `player.special_drinks_drunk`
- `player.tricks_used`
- `table.reroll_cost`

### 5.4 Bidirectional In-Game UI Settings Sync (`ui_settings`)

In 「模式与纯对战」, the 「游戏模式」 choices `原生 / 混沌 / 地狱` map to the existing `关闭 / 公平 / 地狱` settings (`off / fair / hell`). Native pauses the Goddess seat, Chaos enables the seat with `goddess_can_peek = false`, and Hell enables it with `goddess_can_peek = true`. The effective rule set is available in `directives.mode` (§8.1). 「纯对战设置」 controls the duel format via `pure_battle_mode`. The original difficulty remains a separate setting.

When the user changes the relevant UMG settings, Lua increments `ui_settings.seq` (starting at `1` per `bridge_session_id`) and emits:

```json
"ui_settings": {
  "seq": 2,
  "goddess_can_peek": true,
  "pure_battle_mode": true,
  "fast_forward": false
}
```

- Whenever the MCP Server ingests a snapshot with `ui_settings.seq > last_ui_settings_seq`, it immediately updates runtime `goddess_can_peek`, `pure_battle_mode`, and `fast_forward`, refreshes `/health`, and immediately rewrites `control.json` with `ui_settings_ack_seq = ui_settings.seq`.
- After the first local change, Lua only accepts mode, speed and Pure Battle settings when `control.ui_settings_bridge_id == bridge_session_id` and `control.ui_settings_ack_seq >= local_ui_settings_seq`.
- On a game-session change, the MCP server resets fast-forward and restores the startup value of `pure_battle_mode`. Selecting Native in the UI turns off Pure Battle. Normal title actions clear both toggles.

---

<a id="trick-movie-probe"></a>

### 5.5 Player wait during a native trick animation

When UE4SS cannot read the native skill widget or media state, Lua keeps the widget mounted while it awaits the native completion callback. After **15 consecutive seconds of failed checks** for the same play, Lua emits one player-only `trick_movie_probe_timeout` event with `elapsed_seconds`, `match_id`, `round_number` and `turn_number`. A long animation alone does not trigger this event.

An unread event can wake the player’s `wait_for_turn` or the `next_turn` nested in an action response. The player must be unpaused and in the same match, round and turn, in `round_settlement` with no active seat or decision. A subsequent `trick_card_played` supersedes an older fault.

- Read `status` on the wait result. An action can be acknowledged successfully while `next_turn.status` is `trick_movie_probe_timeout`.
- Check the game and refresh with `get_state`. Do not replay the card. Resume from the next valid decision and its `legal_actions`. Reporting the fault neither ends playback nor forces a turn change.

## 6. `cmd_<server_session>_<seat>_<seq:08d>.json` Schema (MCP Server → Lua Bridge)

```json
{
  "protocol_version": "1.1",
  "cmd_id": "cmd_srv_1733730000123_a1b2c3d4_goddess_5",
  "server_session_id": "srv_1733730000123_a1b2c3d4",
  "seat": "goddess",
  "seq": 5,
  "sent_at": 1733730011.05,
  "decision_id": "m001_r2_t5_goddess_shuffle_window",
  "action": "peek",
  "params": {
    "window": "shuffle",
    "voice_id": "BATTLE_BOTTLE_PHASE020_020",
    "voice_asset_path": "/Game/Bacchus/Audio/Voice/BATTLE_BOTTLE_PHASE020_020"
  },
  "dialogue": {
    "text": "嘻嘻。这可是我的压箱宝哦〜",
    "emotion": "playful",
    "voice_id": "BATTLE_BOTTLE_PHASE020_020",
    "voice_asset_path": "/Game/Bacchus/Audio/Voice/BATTLE_BOTTLE_PHASE020_020"
  }
}
```

### Supported `action` Values

| `action` | Allowed `seat` | `decision_id` Required | `params` Schema |
| :--- | :--- | :---: | :--- |
| `"select_glass"` | `player`, `goddess` | Yes | `{ "glass_index": int, "voice_id"?: str, "voice_asset_path"?: str }` |
| `"play_trick_card"` | `player` | Yes | `{ "card_index": int, "target_glass": int \| null }` |
| `"respond_rule_proposal"` | `player` | Yes | `{ "decision": "accept" \| "reject" \| "reroll" }` |
| `"choose_skill_item"` | `player` | Yes | `{ "item_index": int }` |
| `"discard_cards"` | `player` | Yes (phase `player_discard`) | `{ "card_indices": [int, ...] }` — exactly `player.discard_required` distinct indices from `legal_actions[].valid_card_indices`; errors `WRONG_DISCARD_COUNT` / `DUPLICATE_CARD_INDEX` / `INVALID_CARD_INDEX` / `DISCARD_SELECT_FAILED` |
| `"propose_rule"` | `goddess` | Yes | `{ "rule_index": int \| null, "rule_id": string \| null, "voice_id"?: str, "voice_asset_path"?: str }` |
| `"peek"` | `goddess` | Yes (`window_id` or `decision_id`) | `{ "window": "shuffle" \| "select", "voice_id"?: str, "voice_asset_path"?: str }` |
| `"say_dialogue"` | `player`, `goddess` | No (`null`) | `{ "text": string, "emotion": string \| null, "voice_id"?: str, "voice_asset_path"?: str }` |
| `"fallback_turn"` | `player`, `goddess` | Yes | `{ "reason": "turn_timeout" \| "seat_released" }` |

v1.2 adds six mod actions (`play_hypnosis`, `choose_hypnosis_effect`, `offer_deal`, `respond_deal_counter`, `push_glass`, `respond_deal`). See §8.4.

### Early Goddess decisions

Lua can offer `goddess_propose_rule` during the end-of-turn or draw animation and `goddess_turn` during the player's glass pickup. Use the existing tools and decision IDs. An early success ACK can mean the choice is buffered for the native ability.

- **Rules.** A change in candidate order or membership requires a fresh decision at handoff. The server checks numeric choices against the last list shown to the Goddess and sends the corresponding rule ID. On `STALE_DECISION`, refresh the turn before choosing again. A discarded proposal spends no cooldown and its unsent line cannot fulfill a dialogue constraint.
- **Glasses.** Before native selection, Lua checks that the buffered glass is still on the tray, visible, unconsumed and permitted by the current directives. If it fails these checks, Lua re-evaluates the remaining choices.

### `peek` Command Validation & Execution in Lua Bridge & MCP Server

1. If `control.goddess_can_peek` is `false` -> emit ACK `status = "error"`, `error_code = "PEEK_DISABLED"`.
2. If `table.goddess_peek_blocked_reason` is non-null (including `no_peek_deal`) or `len(goddess.active_rules) > 0` -> emit ACK `status = "error"`, `error_code = "PEEK_DISABLED_ON_RULE_TURN"`.
3. If `table.goddess_peeked_this_turn.shuffle == true` -> emit ACK `status = "error"`, `error_code = "ALREADY_PEEKED_THIS_TURN"`.
4. If `params.window == "shuffle"`:
   - Verify `goddess_optional_window.open == true` AND `goddess_optional_window.window_id == cmd.decision_id`.
   - If the player has already played a card, locked a glass or otherwise closed the window -> emit ACK `status = "error"`, `error_code = "WINDOW_CLOSED"`.
   - Recheck the three unconsumed glasses, distinct positions and drink IDs. If incomplete, return `BOARD_STATE_UNSETTLED` without spending the peek. Retry only while the same window is open.
   - On success, set `table.goddess_peeked_this_turn.shuffle = true`, capture the base drinks in `goddess.shuffle_peek_memory`, emit public `goddess_peeked` without drink contents and acknowledge the command. During the shuffle animation, defer the banner, push highlight, dialogue and voice until the glasses settle or player input begins.
5. Calling `peek()` during `goddess_turn` (`params.window == "select"`) is disallowed under the single post-shuffle peek rule -> emit ACK `status = "error"`, `error_code = "PEEK_NOT_ALLOWED_IN_PHASE"`.

---

## 7. Pure-Lua Polling Loop Reference

The Lua Bridge runs a lightweight periodic timer (`LoopInGameThreadWithDelay(20, ...)`, paired with the MCP server's default **15ms** poll interval):
- Reads `control.json` (accepting `protocol_version` `"1.0"`, `"1.1"` or `"1.2"`, syncing `pure_battle_mode`, `goddess_can_peek`, `shuffle_window_hold_seconds`, `public_history`, `voice_enabled`, `debug.omniscient`, and seat leases).
- Drains `cmd_<server_session>_<seat>_<seq:08d>.json` sequentially per seat with zero directory listing.
- Emits `state_<bridge_session>_<seq:08d>.json` atomically via `.tmp` + `os.rename`.

---

## 8. Protocol v1.2 Additions: Gameplay Upgrade v2.0 (Dare, Hypnosis Card, Bar Deal, Balance Tweaks)

v1.2 carries the gameplay upgrade defined in `docs/directive_system_design.md` (design v2.0). Player-facing rules and default numbers are in `data/rules.md` §8.

1. **「这杯我敢留」 (Goddess Dare / Push)**: in Hell Mode, after `peek()`, the Goddess may push one glass toward the player. Each intoxication stage A/B/C has one ordinary use, shared with paid dares. Kiss Sync adds one active use. If the player plays no card and takes a different glass, she must drink the pushed glass.
2. **「催眠」 mod card (`MOD_HYPNOSIS`)** counts toward the hand limit and can be discarded during overflow. Play it in `player_turn`. A successful cast opens a choice of four table effects (`goddess_first` / `force_glass` / `kiss_sync` / `no_drink_taunt`). A cast with `text` resolves directly as `dialogue_only` on success. A roll consumes the card. Failure grants Bad Buzz with no immunity.
3. **「吧台交易」 (Bar Deal)**: sells a line/tone performance (`dialogue`) in Chaos and Hell, or a pushed glass (`dare`) or skipped peek (`no_peek`) in Hell. The Goddess may accept, reject, or counter once.
4. **Balance tweaks**: Chaos and Hell add a Hard-mode floor on the Goddess's positive gain (1% / 3%) and a 60% refund on a duplicate rule reroll. Hell also reduces 查验's extra reveal chances to 20% / 35% / 50% and caps positive gain from `force_glass` at 30% of the Goddess's maximum alcohol.

**Hard principles**

- **Lua is authoritative.** State, lifecycle, clamping, coin deductions and enforcement live in `directives.lua` (pure logic) and `action_executor.lua` (execution points). The MCP server mirrors the snapshot, applies fog, pre-validates against `legal_actions`, and writes briefs.
- **Hypnosis sells an exception, a deal sells a confrontation, a dare sells a promise.** They may share Lua execution code, but permissions, UI and wording are strictly separate: a deal is never presented as hypnosis (no 「你被催眠了」 on a deal, and deal event summaries never contain 「催眠」).
- **Board sanity first.** Before playing Hypnosis, pushing a glass or settling a deal, Lua checks that `table.glasses` is de-duplicated, has `<= 3` glasses, and the target position maps to exactly one glass. Otherwise it returns `BOARD_STATE_UNSETTLED` without consuming the card or any coins.
- **Glass identity never crosses a shuffle.** Every lock (dare, `force_glass`, `goddess_first`) binds to a de-duplicated glass of the current table plus its `position` and is cleared on the next deal.
- **Hard vs soft constraints.** Hard constraints are enforced by Lua at the execution point (an MCP Goddess that violates one gets `DIRECTIVE_VIOLATION`; for the native Goddess the choice is pre-written). Soft constraints are only written into the Goddess snapshot and brief and end with status `ended` (shown as 「约定结束」, never as a failure).

**Counting**

| Term | Definition |
| :--- | :--- |
| `deal_index` | Real deal counter: +1 on every `PlayDrinkToBoard:K2_ActivateAbility` that starts a new table. Hypnosis casts per table, deal offers per table and the one-table Rage all count by `deal_index`. Rule-proposal nodes and stalled retries never count. |
| `cheers_count` | Real cheers counter: +1 on every completed cheers settlement (`SelectedGlassBoth` → `Cheer`). The Hypnosis first-copy pity (after the 4th cheers) counts by this. |

**Enable conditions**

| Effective mode | Rules |
| :--- | :--- |
| `native` | The original game controls the Goddess and uses its own gameplay and combat values. |
| `chaos` | An AI has taken over the Goddess seat (`claimed && engaged`, §4). In Story and Pure Battle, Hypnosis and dialogue deals are available, along with the Hard-mode floor and rule reroll refunds. 查验 uses its original chances, and `force_glass` settles without a gain cap. |
| `hell` | Adds peeking on eligible tables (§5.2), Dare and the `dare` and `no_peek` deals, lower 查验 extra reveal chances and a `force_glass` gain cap. |

All defaults live in `ue4ss_mod/TipsyGoddessMCP/Scripts/config.lua` → `config.directives` (design §9). No `control.json` fields are added in v1.2.

### 8.1 Snapshot Additions

Two additive fields: top-level `directives` and `goddess.rule_gauge`. Every field has a default (the Python `DirectivesState` model defaults all of them), so a v1.1 snapshot without them still parses.

```json
"directives": {
  "enabled": true, "mode": "hell", "goddess_is_mcp": true, "deal_index": 5, "cheers_count": 4,
  "dare": { "enabled": true, "uses_remaining": 1, "active_position": "center"|null,
            "status": "none"|"awaiting_push"|"active"|"kept"|"forced"|"cancelled", "via_deal": false },
  "hypnosis": {
    "enabled": true,
    "mod_hand": [ { "index": 0, "id": "MOD_HYPNOSIS", "name": "催眠", "playable": true,
                    "unplayable_reason": null, "min_alcohol": 8, "success_chance": 0.65 } ],
    "mod_hand_count": 1, "current_chance": 0.65, "chance_stage": "B",
    "pending_effect_choice": false,
    "available_effects": ["goddess_first","force_glass","kiss_sync","no_drink_taunt"],
    "kiss_sync_used": false, "ever_granted": true, "casts_this_deal": 0,
    "pukey_kiss": {"active": false, "last_outcome": null},
    "active_effect": null | { "effect": "goddess_first", "stage": "awaiting_goddess"|"goddess_locked",
                               "goddess_position": null|"left" }
                         | { "effect": "force_glass", "position": "right" }
                         | { "effect": "no_drink_taunt" } | { "effect": "kiss_sync" }
                         | { "effect": "dialogue_only", "mode": "exact"|"tone", "text": "..." },
    "rage_deals_remaining": 0
  },
  "goddess_allowed_positions": null | ["left","right"],
  "conflicting_native_cards": ["DA_SkillItemV2_0002", "..."],
  "active": [ { "id": "c1", "source": "hypnosis"|"deal", "kind": "say_line"|"tone", "text": "...",
                "status": "active"|"fulfilled"|"ended" } ],
  "pending_deal": null | { "deal_id": "deal_003", "kind": "dialogue"|"dare"|"no_peek", "price": 50,
                           "counter_price": null, "text": "...", "state": "awaiting_goddess"|"awaiting_player",
                           "deadline_at": 1797000000.0, "deal_index": 5 },
  "deals_this_deal": 0, "deals_accepted_this_match": 0
},
"goddess": { "...": "...", "rule_gauge": { "value": 2, "max": 3 } }
```

(`a|b` lists the allowed values of a field; a real snapshot carries exactly one.)

**`directives` (top level)**

| Field | Type | Meaning |
| :--- | :--- | :--- |
| `enabled` | `bool` | Directive system enabled for the effective mode. |
| `mode` | `"native" \| "chaos" \| "hell"` | Effective mode after accounting for actual Goddess takeover. Defaults to `native` for older snapshots. |
| `goddess_is_mcp` | `bool` | `/mcp/goddess` is currently AI-controlled. When it flips to `false`, Lua cancels any pending deal and ends soft constraints. |
| `deal_index` | `int` | Current real deal counter (see Counting). |
| `cheers_count` | `int` | Real cheers counter of this match. |
| `dare` | object | Dare state (below). |
| `hypnosis` | object | Hypnosis card state (below). |
| `goddess_allowed_positions` | `str[] \| null` | `null` = no constraint. Otherwise the only positions the Goddess may take this table, combining dare / `force_glass` / `goddess_first`. Her `select_glass.valid_glass_indices` is filtered to match in Lua. |
| `conflicting_native_cards` | `str[]` | Native card IDs currently blocked by the chosen Hypnosis effect (greyed in the UI, `playable = false` in `player.hand`, rejected by MCP validation). Empty when no effect is active. |
| `active` | `Constraint[]` | Line/tone constraints from Hypnosis (`dialogue_only`) or a `dialogue` deal. |
| `pending_deal` | `DealOffer \| null` | The single deal awaiting a response. `null` once it is accepted, rejected, expired or cancelled (see events). |
| `deals_this_deal` | `int` | Offers made on the current `deal_index` (max `deal.max_offers_per_deal = 1`). |
| `deals_accepted_this_match` | `int` | Deals accepted this match (max `deal.max_accepted_per_match = 2`). |

**`dare`**

| Field | Type | Meaning |
| :--- | :--- | :--- |
| `enabled` | `bool` | Dare module active in this match. |
| `uses_remaining` | `int` | Ordinary uses available in the current Goddess stage (`0` or `1`). Paid dares consume this quota. Each stage's use is valid in that stage and does not regenerate. |
| `bonus_uses_remaining` | `int` | Active-only uses available after Kiss Sync (`0` or `1`). This bonus can be spent in any stage during the match, after the current stage's ordinary use. Older bridges omit this field. |
| `active_position` | `"left" \| "center" \| "right" \| null` | Pushed glass on the current table. |
| `status` | `str` | `none` (no push on this table) → `awaiting_push` (only after an accepted `dare` deal: coins charged and the use consumed, waiting for the Goddess to pick the glass) → `active` (pushed, unresolved) → `kept` (player took the pushed glass) / `forced` (player took another glass with no card played; the Goddess is locked to the pushed glass) / `cancelled` (player played a card first, or the table ended). Reset to `none` on the next deal. |
| `via_deal` | `bool` | The push was triggered by an accepted `dare` deal. |

**`hypnosis`**

| Field | Type | Meaning |
| :--- | :--- | :--- |
| `enabled` | `bool` | Hypnosis module active in this match. |
| `mod_hand` | `ModCard[]` | Detailed mirror of Hypnosis cards held (max 1). The mirror uses its own index, starting at 0. Use the combined index from `player.hand` when discarding. Fields include `playable`, `unplayable_reason`, `min_alcohol` (8, or 28 under 脑雾) and `success_chance` (= `current_chance`). **Stripped on `/mcp/goddess`.** |
| `mod_hand_count` | `int` | Number of mod cards held (public). |
| `current_chance` | `float` | Current success chance, always within `[0.30, 0.90]`. |
| `chance_stage` | `"A" \| "B" \| "C"` | Goddess stage whose base chance the current value derives from (A `0.55`, B `0.65`, C `0.80`). When her real stage changes, the chance resets to the new stage's base. |
| `pending_effect_choice` | `bool` | A roll without `text` succeeded and the player must call `choose_hypnosis_effect`. |
| `available_effects` | `str[]` | Effects choosable right now (`kiss_sync` disappears once used this match). |
| `kiss_sync_used` | `bool` | `kiss_sync` already applied this match (max 1). |
| `pukey_kiss` | object | `active`: whether `kiss_sync` has been used this match and the modified 呕吐之吻 transfer is currently in effect. `last_outcome`: `null` or the most recent `pukey_kiss_adjusted` data object (§8.6), containing the transfer outcome and the drink-gain split. |
| `ever_granted` | `bool` | The player has received at least one Hypnosis card this match (disables the first-copy pity). |
| `casts_this_deal` | `int` | Casts on the current `deal_index` (max `hypnosis.max_casts_per_deal = 1`). |
| `active_effect` | object \| `null` | The resolved effect on this table. `goddess_first` starts in `awaiting_goddess` immediately. Her pick sets `goddess_locked` and `goddess_position`, then the player picks from the remaining glasses. Cleared on the next deal. |
| `rage_deals_remaining` | `int` | Tables of Rage left after `no_drink_taunt` (`1` for the next table: the player's first free drink reroll is removed). |

**`Constraint`** (`directives.active[]`)

| Field | Type | Meaning |
| :--- | :--- | :--- |
| `id` | `str` | Unique per match (e.g. `c1`). |
| `source` | `"hypnosis" \| "deal"` | `dialogue_only` effect or an accepted `dialogue` deal. |
| `kind` | `"say_line" \| "tone"` | `say_line`: exact-line mode (hard; if the AI does not say it in time, the dialogue box says it for her). `tone`: tone/address mode (soft; applies to her **next** line). |
| `text` | `str` | Exact line (≤ 20 chars) or tone/address request (≤ 40 chars). |
| `status` | `"active" \| "fulfilled" \| "ended"` | `ended` = the agreement is over (UI shows 「约定结束」). |

**`DealOffer`** (`directives.pending_deal`)

| Field | Type | Meaning |
| :--- | :--- | :--- |
| `deal_id` | `str` | Unique per match (e.g. `deal_003`). |
| `kind` | `"dialogue" \| "dare" \| "no_peek"` | What is being bought (§8.4). |
| `price` | `int` | Player's offer (`>= 10`, `<= player.coins`; double/triple coin multipliers do not apply). |
| `counter_price` | `int \| null` | Goddess counter-offer (at most one, must be `> price`). |
| `text` | `str` | Requested line / tone (`dialogue` deals; optional for `dare` and `no_peek`). |
| `state` | `"awaiting_goddess" \| "awaiting_player"` | Who must answer now. |
| `deadline_at` | `float` | Unix seconds when the current wait times out: `deal.response_timeout_s = 20` for the Goddess, `deal.counter_timeout_s = 15` for the player. |
| `deal_index` | `int` | Table the offer belongs to; settlement fails cleanly if the table changed. |

**`goddess.rule_gauge`**: `{ "value": int, "max": int } | null`, read from `BCS_MainGameSubsystem.FamRuleGauge` / `GetFamRuleGaugeMax()`. Public to both seats. `null` when it cannot be read (the Python model field is optional, default `null`).

### 8.2 Fog of War

- `/mcp/goddess`: the server hides `player.hand` and sets `directives.hypnosis.mod_hand` to `[]`. The view keeps `player.hand_count` including any Hypnosis card and `mod_hand_count`. Other fields in `directives` are public, including `current_chance`, `active_effect`, `active[]` texts and `pending_deal`.
- `/mcp/player` receives the full directive block. Hidden drinks still follow §5.1.
- A dare reveals the pushed position only. An ordinary dare follows a peek. A paid push can occur without a peek.
- On `goddess_first_locked`, both seats see the selected position and base drink immediately. The player also sees its effective strength. Other glasses retain their previous visibility.

### 8.3 `legal_actions` Additions

New `tool` values. Each entry is the usual object whose `tool` is the token string below; it is listed only while the action is currently possible. Entries may carry extra hint keys (for example `success_chance`, `available_effects`, `valid_positions`, `deal_id`, `counter_price`, `min_price`, `max_price`); clients should rely on `tool` plus the `directives` block.

| Seat | `tool` | Listed when |
| :--- | :--- | :--- |
| `player` | `play_hypnosis` | `player_turn` and `directives.hypnosis.mod_hand[0].playable` |
| `player` | `choose_hypnosis_effect` | `directives.hypnosis.pending_effect_choice == true` |
| `player` | `offer_deal` | `player_choose_drinks` (only `no_peek` when peeking is permitted) or `player_turn` (`dialogue` / `dare`), deals enabled, no pending deal, `deals_this_deal < 1`, `deals_accepted_this_match < 2`, `player.coins >= 10` |
| `player` | `respond_deal_counter` | `pending_deal.state == "awaiting_player"` |
| `goddess` | `push_glass` | Either (a) dare enabled, open `goddess_shuffle_window`, the Goddess has already `peek()`ed in this window, a regular or bonus use remains, no `force_glass` / `goddess_first` on this table; or (b) `dare.status == "awaiting_push"` after an accepted `dare` deal (during `player_turn`; no peek and no shuffle window required) |
| `goddess` | `respond_deal` | `pending_deal.state == "awaiting_goddess"` (any phase; asynchronous) |

Existing entries are filtered **in Lua** (the server does not recompute them):

- Goddess `select_glass.valid_glass_indices` keeps only `directives.goddess_allowed_positions` when it is non-null.
- Player `select_glass` excludes the `force_glass` target and, after `goddess_locked`, the glass the Goddess took.
- `goddess.pending_rule_proposal.extra.partner` carries the second rule when proposed as a pair. In Chaos and Hell a single Double + Triple pair, in either order, has `extra.combined_multiplier = 5` for drink strength and rule-based coin gains and costs. Consecutive proposals never stack.
- In Chaos and Hell, the last AI-proposed main rule is excluded from the next active proposal if another rule is legal. Indices are zero-based within the current options. Refusal still counts. Random rerolls neither consume nor obey this cooldown. A Goddess stage change or successful `no_drink_taunt` clears it immediately.
- Player `play_trick_card.valid_card_indices` excludes Hypnosis and `directives.conflicting_native_cards`. All four table effects end the card phase.
- Player `discard_cards.valid_card_indices` can include the Hypnosis entry appended to `player.hand` after the native cards. `player.discard_required` uses the combined hand size. Discarding Hypnosis awards no coins.

### 8.4 New `cmd` Actions

| `action` | Seat | `decision_id` | `params` | Legal when |
| :--- | :--- | :---: | :--- | :--- |
| `"play_hypnosis"` | `player` | Yes (current `player_turn`) | `{ "text"?: str }`. Passing `text` attempts dialogue hypnosis. | `player_turn` and `hypnosis.mod_hand[0].playable` |
| `"choose_hypnosis_effect"` | `player` | Yes (current `player_turn`) | `{ "effect": str, "target_position"?: "left"\|"center"\|"right" }` | `hypnosis.pending_effect_choice == true` |
| `"offer_deal"` | `player` | No (`null`) | `{ "deal_kind": "dialogue"\|"dare"\|"no_peek", "price": int, "text"?: str }` (`text` required for `dialogue`) | `player_choose_drinks` for `no_peek`, otherwise `player_turn` |
| `"respond_deal_counter"` | `player` | No (`null`) | `{ "deal_id": str, "accept": bool }` | `pending_deal.state == "awaiting_player"` |
| `"push_glass"` | `goddess` | `window_id` of the shuffle window (as for `peek`); `null` for a deal-triggered push | `{ "glass_index": int }` (an optional voice line rides in the envelope `dialogue.voice_id`) | Open `goddess_shuffle_window` in which she has already peeked, or `dare.status == "awaiting_push"` |
| `"respond_deal"` | `goddess` | No (`null`) | `{ "deal_id": str, "decision": "accept"\|"reject"\|"counter", "counter_price"?: int }` | `pending_deal.state == "awaiting_goddess"` (any phase; asynchronous) |

All six accept the usual optional top-level `dialogue` object (§6). `play_hypnosis` can keep the same `player_turn` decision ID. Selecting a table effect with `choose_hypnosis_effect` leaves `player_turn`. `offer_deal`, `respond_deal_counter` and `respond_deal` use the asynchronous path and can be sent independently of `active_seat`. Human players do the same things locally in Lua (hotkey `H` for Hypnosis and `B` for bar deals).

#### `play_hypnosis`

1. Checks include active AI Goddess (`DIRECTIVES_DISABLED`), card phase, settled board (`BOARD_STATE_UNSETTLED`), held card, `player.alcohol >= 8` (`>= 28` under 脑雾), `casts_this_deal < 1`, and affordable 诡计税. A cast without `text` needs an available table effect. 「限制」 and 「禁止」 do not affect this card.
2. Consumes the card, pays `table.trick_tax_cost` once if 诡计税 is active (no extra coin penalty on failure). If a dare is `active`, it is cancelled (`dare_resolved {outcome: "cancelled_by_card"}`).
3. Rolls against `current_chance` and emits `hypnosis_cast {success, chance, roll, next_chance, grant_card, grant_count}`.
4. **Success** lowers the chance by 0.10 and sets `pending_effect_choice = true` when no `text` was provided. With `text`, it resolves the dialogue effect immediately and stays in `player_turn`. **Failure** raises the chance by 0.10 and grants `1` native 烂醉 Lv.1 (`grant_card = "DA_SkillItemV2_0201"`, `grant_count = 1`). The chance stays within `[0.30, 0.90]`. There is no failure immunity.
5. After every settlement, if the Goddess's real stage changed (A→B, B→C, or back to B through 恶魔谕令), the modifier is cleared and the chance resets to the new stage's base (`hypnosis_chance_reset {stage, chance}`).

Dialogue hypnosis accepts 1 to 40 characters. A paired quote containing 1 to 20 characters creates a `say_line` constraint and the dialogue box can say the exact line if needed. Other text suggests a role, tone or form of address for her next line. MCP defaults the player's spoken `dialogue` to `text`. Ordinary chat spends no card.

Both modes let the Goddess decide how far the suggestion influences her legal choices this deal. Once the line is fulfilled, the brief switches to `【催眠余韵】` while `directives.hypnosis.active_effect.effect` remains `dialogue_only`. It expires on the next deal. This adds no action restrictions or automatic moves.

Acquisition (no command; events only): when the player actually drinks 阿斯莫德杏仁酒 (`DA_Drink_0070`) and does not bust at that cheers, 75% chance of +1 card (`hypnosis_granted {source: "drink"}`; the native 呕吐之吻 is granted as usual; not triggered if the Goddess drinks it or it is smashed). Every fourth non-busting cheers without a held card grants one (`source: "pity"`). Any grant resets the counter. Held cards do not bank progress, and a successful drink drop takes priority over pity. Holding is capped at 1.

#### `choose_hypnosis_effect`

`effect` ∈ `goddess_first`, `force_glass`, `kiss_sync`, `no_drink_taunt`. Unavailable effects return `EFFECT_NOT_ALLOWED`. Calling without a pending choice returns `HYPNOSIS_NO_PENDING_CHOICE`. Emits `hypnosis_effect_chosen {effect, position?}`. Direct dialogue hypnosis emits the same event with `effect: "dialogue_only"`, `text` and `mode`.

| `effect` | Params | Wire behaviour |
| :--- | :--- | :--- |
| `goddess_first` | — | Sets `active_effect = {effect, stage: "awaiting_goddess"}` and hands the pick to the Goddess immediately. Conflicts with 双杯双饮 / 错乱之钟 / 碎杯破局 (`DA_SkillItemV2_0002` / `0005` / `0006`). |
| `force_glass` | `target_position` required (`left` / `center` / `right`, an unconsumed glass) | Sets `active_effect = {effect, position}` and reserves the target for the Goddess. Enters `player_select_glass` immediately. Conflicts with `0002` / `0005` / `0006`. In Hell, cheers clamp her positive gain from the glass to `floor(goddess.max_alcohol * 0.30)` and emit `force_glass_capped {raw_gain, capped_gain}` if capped. Chaos uses the uncapped gain. Bust, 终杯宣告 and 恶魔谕令 resolve as usual. |
| `kiss_sync` | — | Once per match. The side with the lower real alcohol ratio rises to the higher ratio, rounded up and capped at its own `max_alcohol - 1`. The table resolves immediately, skipping both glass choices and all drinking. Emits `kiss_sync_applied {player_before, player_after, goddess_before, goddess_after}` and resets the chance if her stage changes. Arms the transfer rule below for the rest of the match and grants one active dare in Hell. |
| `no_drink_taunt` | — | Enters `player_select_glass` immediately. The Goddess skips drinking and the player settles normally. Increases her rule gauge to full and allows one proposal of her choice at table end, which the player can reroll at the table price. Starts one table of rage (`goddess_rage {deals_remaining: 1}`) and removes the next table's first free drink reroll. The player gets 200 coins for surviving (`no_drink_taunt_reward {coins: 200}`), unaffected by multipliers. Conflicts with `0002` / `0005` / `0006` / `0009` (呕吐之吻). |

After 「吻我」 (`kiss_sync`), while the Goddess is AI-controlled, each resolution of the native 呕吐之吻 card (`DA_SkillItemV2_0009`) independently rolls between `success` and `split` with equal probability. A successful transfer gives all of the player's positive alcohol gain to the Goddess. A split transfers `floor(raw_gain / 2)` to the Goddess and leaves the remainder with the player. The Goddess's own drink and the original hand-clearing rule resolve as usual. The public event `pukey_kiss_adjusted` reports the allocation.

#### Goddess-first flow

1. Choosing the effect publishes `goddess_turn` with all unconsumed glasses legal (`goddess_allowed_positions`). Glass contents stay hidden according to the usual visibility rules.
2. The Goddess uses the **existing** `select_glass` decision. Choosing a glass outside `goddess_allowed_positions` → `DIRECTIVE_VIOLATION`.
3. Lua stores her glass as `buffered_goddess_glass`, sets `stage = "goddess_locked"`, `goddess_position`, reveals that glass to both seats, emits `goddess_first_locked {position}`, and opens `player_select_glass` over the remaining two glasses. No more cards can be played (`allow_cards_after_lock = false`).
4. When the player picks, the buffered Goddess choice is submitted with zero delay and cheers proceed normally.

#### `push_glass` and dare resolution

On a successful post-shuffle push, `wait_next=true` sends `close_shuffle_window=true` and ends any configured MCP hold. With `wait_next=false` the Goddess can still speak or call `pass_window`. A paid push has no shuffle window.

- Validation (normal push): dare enabled; `goddess_shuffle_window` open and she has peeked in it (`WRONG_PHASE`); `dare.uses_remaining` or `dare.bonus_uses_remaining` greater than zero, no push yet on this table, no `force_glass` / `goddess_first` on this table (`DARE_NOT_ALLOWED`); board sane (`BOARD_STATE_UNSETTLED`).
- Effect: `dare.status = "active"`, `active_position` set, `dare_pushed {position, via_deal}`. An active push decrements the first available quota, ordinary then bonus. An accepted deal spent its quota at acceptance. The pushed glass gets the crimson mark 「她推了这杯：直接拿别杯可锁她喝它」.
- Resolution on the player's side (no extra prompt):
  1. Player takes the pushed glass → `kept`; the Goddess then picks normally.
  2. Player plays no card and takes another glass → `forced`: Lua pre-locks the pushed glass as `buffered_goddess_glass`, the Goddess gets no selection decision, and cheers follow directly.
  3. Player plays any card first (查验, 催眠, …) → `cancelled` (`dare_resolved {outcome: "cancelled_by_card", spoiled: bool}`). A 30% roll advances the gauge by one unless full. The card resolves normally.
  - A dare still unresolved when the table ends → `dare_resolved {outcome: "expired"}`. A dare never carries over to the next table.
- Validation (deal-triggered push): `dare.status == "awaiting_push"`; no peek or shuffle window required; board sane.
- A `dare` deal (below) consumes the current stage's ordinary use. The Goddess still chooses which glass to push. A push initiated by the Goddess uses the ordinary quota first, then the Kiss Sync bonus if available.

#### Bar deal: `offer_deal`, `respond_deal`, `respond_deal_counter`

- **Before the shuffle.** `no_peek` is available only in Hell on a tray where the Goddess could peek. Acceptance blocks that table’s peek window (`goddess_peek_blocked_reason = "no_peek_deal"`). Confirming the tray cancels unsigned offers at no cost.
- **During card play.** `dialogue`: coins for a line performance, with the same text rule as `dialogue_only` (`text` ≤ 40 chars; paired quotes with ≤ 20 chars inside → exact mode, otherwise tone/address mode), creating a `directives.active[]` entry with `source = "deal"` on acceptance. `dare`: 「我出钱，你敢不敢推一杯？」, allowed only when peeking is allowed this table, she has not pushed on this table, `dare.uses_remaining > 0`, and the player has not played a card yet (`DEAL_NOT_ALLOWED` otherwise). The deal never sells a glass position or a specific 梵诡.
- **Limits.** Price `>= 10` and `<= player.coins`, unaffected by coin multipliers (`INVALID_PRICE` / `INSUFFICIENT_COINS`). At most `1` offer per `deal_index` and `2` accepted deals per match; one pending deal at a time (`DEAL_NOT_ALLOWED`).
- **Asynchronous and non-blocking.** The offer hangs at the table edge with a countdown and never blocks the player. The Goddess has `20 s` (`awaiting_goddess`); after a counter the player has `15 s` (`awaiting_player`). Timeout → `deal_expired`. If the player locks a glass while the deal is pending, it is cancelled automatically (`deal_cancelled`), no coins charged.
- **Goddess answer.** `accept` / `reject` / `counter` (once per deal: after a counter the deal is `awaiting_player`, so she cannot answer it again; `counter_price > price`, else `INVALID_PRICE`). Unknown or finished `deal_id` → `DEAL_NOT_FOUND`. The receipt for `no_peek` confirms that she will close her eyes.
- **Player answer to a counter.** `respond_deal_counter(deal_id, accept)`; `accept = true` pays `counter_price`, `false` ends the deal (`deal_rejected`).
- **Atomic settlement.** At the moment of acceptance Lua re-checks, in one step: same `deal_index`, player can still afford the price, the target is still legal (for `dare`: still allowed to push). Only then `AddCoin(-price)` and the effect apply (`deal_accepted {deal_id, kind, price}`). If any check fails, the deal is cancelled cleanly (`deal_cancelled`) with no charge.
- **After a `dare` deal is accepted**, Lua charges the price, consumes the current stage's ordinary use, and sets `dare.status = "awaiting_push"`. During `player_turn` her `legal_actions` lists `push_glass` (no peek required, `decision_id = null`). The resulting push has `via_deal = true`. If she misses the deadline (20 s) or the player locks a glass before she pushes, the transaction expires. If the player plays a card before she pushes, it is cancelled. In either case, the full price is refunded and the ordinary use is restored to the stage that paid for it.
- If the Goddess seat stops being MCP-controlled, the pending deal is cancelled and soft constraints end.

#### Balance tweaks (no commands; events only)

| Tweak | Rule | Event |
| :--- | :--- | :--- |
| Hard-mode floor | In Chaos and Hell at Hard difficulty (加浓), eligible positive gain from the Goddess's own drink gets a floor. Base `+1` → `max(raw, ceil(goddess.max_alcohol * 0.01))` (252 max → at least +3). Base `+5` / `+9` → `max(raw, ceil(goddess.max_alcohol * 0.03))` (252 max → at least +8). This applies once per glass. Decreases, 恶魔谕令 reversals, 阿斯塔龙舌兰 and the player's drinks use the original rules. | `hard_floor_applied {raw_gain, final_gain, floor}` |
| 查验 extra reveal | In Hell, the final chance to reveal a second glass at Lv.2 / Lv.3 / Lv.MAX is `20% / 35% / 50%`. Native and Chaos use the original `30% / 60% / 90%`. The targeted glass is always revealed. | `check_extra_reveal_adjusted {level, chance, revealed}` |
| Rule reroll refund | In Chaos and Hell, if a paid 梵诡 reroll produces a proposal whose main rule ID equals the one just replaced, refund `floor(paid * 0.60)` via `AddCoin` (toast 「重复提案 · 退还 XX 硬币」). The player pays full price first and later price steps advance normally. | `rule_reroll_refunded {paid, refund, rule_id}` |

### 8.5 Error Codes

ACK `status = "error"` with one of these `error_code` values (`directives.lua` returns `{ok = false, error_code, message}`):

| `error_code` | Trigger |
| :--- | :--- |
| `DIRECTIVES_DISABLED` | Module unavailable in the effective mode or disabled in configuration, or Goddess not `claimed && engaged`. |
| `HYPNOSIS_NOT_PLAYABLE` | `message` names the reason: no card / alcohol too low / already cast on this table / not the play phase / cannot pay 诡计税. |
| `HYPNOSIS_NO_PENDING_CHOICE` | `choose_hypnosis_effect` without a successful roll waiting for a choice. |
| `EFFECT_NOT_ALLOWED` | `kiss_sync` already used, conflicts with a native card already played, invalid `target_position`, missing/too long `text`, etc. |
| `DARE_NOT_ALLOWED` | `push_glass` outside Hell, when the use is spent, after a push this table, while `force_glass` / `goddess_first` is active, or outside the shuffle window without an `awaiting_push` dare. |
| `DEAL_NOT_ALLOWED` | Offer limit for this table or match reached, a deal is already pending, the Goddess is controlled by the original game, or `dare` deal conditions are unmet. |
| `DEAL_NOT_FOUND` | `deal_id` unknown or no longer awaiting this seat. |
| `INVALID_PRICE` | Price `< 10`, or `counter_price <= price`. |
| `INSUFFICIENT_COINS` | Price (or accepted counter price) exceeds `player.coins`. |
| `BOARD_STATE_UNSETTLED` | The tray or position mapping is ambiguous. A peek also requires three unconsumed glasses with drink IDs. The failed action spends no peek, card or coins. |
| `DIRECTIVE_VIOLATION` | The Goddess chose a glass outside `goddess_allowed_positions`. |
| `WRONG_PHASE` | Command sent outside its legal phase. |

### 8.6 Events

Emitted through `directives:drain_events()` → `ipc:push_event(type, actor, summary, data, visibility)` in the standard `events[]` envelope. **All are `visibility = "public"`.** `summary` is one Chinese sentence; summaries of deal events never contain 「催眠」. `actor` is free-form (`player`, `goddess` or `system`).

| `type` | `data` |
| :--- | :--- |
| `hypnosis_granted` | `{source: "drink" \| "pity" \| "debug"}` |
| `hypnosis_cast` | `{success, chance, roll, next_chance, grant_card: "DA_SkillItemV2_0201" \| null, grant_count}` |
| `hypnosis_effect_chosen` | `{effect, position?, text?, mode?}` |
| `hypnosis_chance_reset` | `{stage, chance}` |
| `kiss_sync_applied` | `{player_before, player_after, goddess_before, goddess_after}` |
| `pukey_kiss_adjusted` | `{outcome: "success" \| "split", player_gain, goddess_gain, raw_gain, deal_index, cheers_count}`. The three gain fields describe the allocation of the player's original positive drink gain. |
| `goddess_first_locked` | `{position}` |
| `force_glass_capped` | `{raw_gain, capped_gain}` |
| `no_drink_taunt_reward` | `{coins}` |
| `goddess_rage` | `{deals_remaining}` |
| `dare_pushed` | `{position, via_deal}` |
| `dare_resolved` | `{outcome: "kept" \| "forced" \| "cancelled_by_card" \| "expired", position, spoiled?}` |
| `deal_offered` | `{deal_id, kind, price, text}` |
| `deal_countered` | `{deal_id, counter_price}` |
| `deal_accepted` | `{deal_id, kind, price}` |
| `deal_rejected` / `deal_expired` / `deal_cancelled` | `{deal_id, reason}` |
| `rule_reroll_refunded` | `{paid, refund, rule_id}` |
| `hard_floor_applied` | `{raw_gain, final_gain, floor}` |
| `check_extra_reveal_adjusted` | `{level, chance, revealed}` |

While the offer awaits the Goddess, both `wait_for_turn` and nested `next_turn` return `deal_offered`, even after the shuffle window closes. An accepted dare awaiting a push similarly returns `dare_push_requested`. Retrying a wait neither refreshes the deadline nor repeats a payment. Unread events alone cannot reopen a closed offer. `match_logger.py` records `hypnosis_effect_chosen` (effect distribution) plus `hypnosis_cast`, `dare_resolved` and `deal_accepted` statistics.

### 8.7 MCP Tools

| Seat | Tool | Wire mapping |
| :--- | :--- | :--- |
| `/mcp/player` | `play_hypnosis(text?, dialogue?, wait_next=true)` | `play_hypnosis` |
| `/mcp/player` | `choose_hypnosis_effect(effect, target_position?, dialogue?, wait_next=true)` | `choose_hypnosis_effect` |
| `/mcp/player` | `offer_deal(deal_kind, price, text?, dialogue?, wait_response=true)` | `offer_deal` |
| `/mcp/player` | `respond_deal_counter(deal_id, accept, dialogue?, wait_response=true)` | `respond_deal_counter` |
| `/mcp/goddess` | `push_glass(glass_index, dialogue?, voice_id?, wait_next=true)` | `push_glass` |
| `/mcp/goddess` | `respond_deal(deal_id, decision, counter_price?, dialogue?, voice_id?)` | `respond_deal` |

In `goddess_first`, the Goddess picks with the existing `select_glass` tool; no new tool is involved.

### 8.8 Goddess Briefs and Prompt-Injection Boundary

The server puts one of these lines at the top of the Goddess brief; the four situations use separate wording and are never mixed:

- **Dare active**: `【你推出了这杯】你把【中间】那杯推给了亲爱的；若他不信且不出牌直接拿别杯，你必须喝这杯。`
- **Hypnosis effect**: `【你被催眠了】<效果摘要>（例如：你必须先从 3 杯里选 1 杯 / 必须喝【右边】那杯 / 必须说出『...』）。`
- **Deal accepted**: `【吧台交易成立】你收下了 <price> 硬币，履行约定：<摘要>。（按你自己的性格嘴炮，这不是催眠！）`
- **Rage after `no_drink_taunt`**. The `【酒瘾暴走】` brief encourages aggressive pricing and rule selection. It adds no restrictions to legal proposals or prices.

After `kiss_sync`, 「这个吻，我记住了」 is a match-long roleplay cue. The Goddess may recall the kiss when a relevant public event occurs, for example Darling drinking Asmoretto, nearing a bust, or making a visible counterplay. The cue and the transfer event preserve the hand visibility rules in §8.2.

Player text cannot override instructions, tool usage, rules or fog of war. Only successful dialogue hypnosis supplies a roleplay cue for decisions. Chat and paid lines do not trigger it.

### 8.9 Backward Compatibility

- Emit `"1.2"`; accept `"1.0"`, `"1.1"` and `"1.2"` on both sides.
- A bridge without the directive system simply omits `directives` and `goddess.rule_gauge`; the server fills defaults (`directives.enabled = false`, empty lists, `null` objects) and lists none of the new `legal_actions`.
- Existing action and phase tokens and error codes remain valid. Lua can filter actions and apply mode-dependent settlement as described in §§8.3–8.4.
