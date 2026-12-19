"""Async file-based IPC bridge implementing docs/protocol.md (v1.2)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import deque
from pathlib import Path
from typing import Any
from uuid import uuid4

from mcp_server.config import AppConfig, PureBattleSection, VALID_PURE_BATTLE_TEMP_SOULS_SET
from mcp_server.data_loader import DataLoader
from mcp_server.fog_of_war import (
    QUICK_RULES_CHEATSHEET,
    filter_events_for_seat,
    filter_human_chat_for_seat,
    format_turn_brief,
    project_directives,
    project_state_for_seat,
)
from mcp_server.match_logger import MatchLogger
from mcp_server.protocol import (
    DEAL_AWAITING_GODDESS_STATES,
    DEAL_MAX_ACCEPTED_PER_MATCH,
    DEAL_MAX_OFFERS_PER_DEAL,
    DEAL_AWAITING_PLAYER_STATES,
    DEAL_DECISIONS,
    DEAL_SETTLED_EVENT_TYPES,
    HYPNOSIS_CARD_ID,
    HYPNOSIS_EFFECTS,
    PROTOCOL_VERSION,
    CommandAck,
    CommandEnvelope,
    ControlFile,
    ControlSeats,
    DebugControl,
    DialoguePayload,
    GameEvent,
    HumanChatMessage,
    PendingDeal,
    PureBattleControl,
    RawStateSnapshot,
    Seat,
    SeatLease,
    VALID_SEATS,
)
from mcp_server.turn_decision import action_mutation_signature, turn_decision_candidate
from mcp_server.voice_catalog import VoiceCatalog

logger = logging.getLogger(__name__)

_STATE_FILE_RE = re.compile(r"^state_([A-Za-z0-9_]+)_(\d{8})\.json$")
_CMD_FILE_RE = re.compile(r"^cmd_([A-Za-z0-9_]+)_(player|goddess)_(\d{8})\.json$")


def _atomic_write_json(path: Path, payload: dict[str, Any], *, retries: int = 12) -> None:
    """Atomically write JSON via unique .tmp file + os.replace with Windows retry backoff."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp")
    with tmp_path.open("wb") as fh:
        fh.write(raw)
        fh.flush()
    last_err: OSError | None = None
    for attempt in range(retries):
        try:
            os.replace(tmp_path, path)
            return
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.005 * (attempt + 1))
        except OSError as exc:
            last_err = exc
            time.sleep(0.005 * (attempt + 1))
    # Cleanup orphaned temp file on failure
    try:
        tmp_path.unlink(missing_ok=True)
    except OSError:
        pass
    if last_err is not None:
        raise last_err


class IPCBridge:
    """Manages bidirectional file IPC, seat leases, unread cursors, and turn timeouts."""

    def __init__(
        self,
        config: AppConfig,
        *,
        data_loader: DataLoader | None = None,
        voice_catalog: VoiceCatalog | None = None,
        match_logger: MatchLogger | None = None,
    ) -> None:
        self.config = config
        self.data_loader = data_loader
        self.voice_catalog = (
            voice_catalog
            if voice_catalog is not None
            else (
                VoiceCatalog(data_loader.data_dir)
                if data_loader is not None
                else None
            )
        )
        self.match_logger = (
            match_logger
            if match_logger is not None
            else MatchLogger(config.resolved_match_log_dir())
        )
        self.ipc_dir = config.resolved_ipc_dir()
        self.server_session_id = f"srv_{int(time.time() * 1000)}_{uuid4().hex[:8]}"
        self._initial_pure_battle_mode: bool = bool(config.game.pure_battle_mode)

        self._running = False
        self._poll_task: asyncio.Task[None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._scan_lock = asyncio.Lock()

        # State ingestion tracking
        self._bridge_session_id: str | None = None
        self._bridge_session_sent_at: float = 0.0
        self._last_state_seq: int = 0
        self._latest_snapshot: RawStateSnapshot | None = None
        self._last_bridge_monotonic: float = 0.0
        self._bridge_was_alive: bool = False

        # Buffered events & human_chat with per-seat read cursors
        self._events: deque[GameEvent] = deque(maxlen=500)
        self._max_event_id: int = 0
        self._seat_event_cursor: dict[Seat, int] = {"player": 0, "goddess": 0}

        self._human_chats: deque[HumanChatMessage] = deque(maxlen=500)
        self._max_chat_id: int = 0
        self._seat_chat_cursor: dict[Seat, int] = {"player": 0, "goddess": 0}
        # Synthetic cross-seat AI dialogue queue (BUG-05: ensures both seats hear each
        # other's spoken `dialogue`/`say_dialogue` even if Lua Bridge doesn't echo them
        # back into `events[]`, without colliding with Lua's positive `event_id` space).
        self._synth_dialogues: deque[dict[str, Any]] = deque(maxlen=200)
        self._synth_dlg_counter: int = 0
        self._seat_synth_dlg_cursor: dict[Seat, int] = {"player": 0, "goddess": 0}
        self._seat_turn_cache: dict[
            Seat, tuple[str | None, list[dict[str, Any]], list[dict[str, Any]]]
        ] = {
            "player": (None, [], []),
            "goddess": (None, [], []),
        }

        # Seat lease & command sequence state
        self._seat_leases: dict[Seat, SeatLease] = {
            "player": SeatLease(ttl_seconds=config.ipc.seat_lease_ttl_seconds),
            "goddess": SeatLease(ttl_seconds=config.ipc.seat_lease_ttl_seconds),
        }
        self._seat_sessions: dict[Seat, set[str]] = {"player": set(), "goddess": set()}
        self._seat_engaged: dict[Seat, bool] = {"player": False, "goddess": False}
        self._cmd_seq: dict[Seat, int] = {"player": 0, "goddess": 0}
        self._cmd_lock: dict[Seat, asyncio.Lock] = {
            "player": asyncio.Lock(),
            "goddess": asyncio.Lock(),
        }
        self._pending_acks: dict[str, asyncio.Future[CommandAck]] = {}
        self._pending_cmd_paths: dict[str, Path] = {}

        # Turn timeout watchdog tracking
        self._watchdog_tasks: dict[Seat, asyncio.Task[None] | None] = {
            "player": None,
            "goddess": None,
        }
        self._watchdog_decision: dict[Seat, str | None] = {
            "player": None,
            "goddess": None,
        }
        self._turn_deadlines: dict[Seat, tuple[str, float] | None] = {
            "player": None,
            "goddess": None,
        }
        self._timed_out_decisions: dict[Seat, set[str]] = {
            "player": set(),
            "goddess": set(),
        }
        self._last_timeout_notice: dict[Seat, dict[str, Any] | None] = {
            "player": None,
            "goddess": None,
        }
        self._seat_rules_sent: dict[Seat, bool] = {"player": False, "goddess": False}
        self._seat_last_souls_sig: dict[Seat, tuple[tuple[str, ...], tuple[str, ...]] | None] = {
            "player": None,
            "goddess": None,
        }
        self._goddess_dismissed_windows: set[str] = set()
        self._last_rule_offer: tuple[str, ...] | None = None
        # v1.2: accepted bar deals {match_id, deal_index, deal_id, kind, price} (from deal_accepted)
        self._deal_ledger: list[dict[str, Any]] = []
        self._last_ui_settings_seq: int = 0

        # Notification condition for blocking wait_for_turn
        self._condition = asyncio.Condition()

    @property
    def omniscient(self) -> bool:
        return self.config.debug.omniscient

    @property
    def pure_battle_mode(self) -> bool:
        return self.config.game.pure_battle_mode

    @property
    def pure_battle_config(self) -> PureBattleSection:
        return self.config.pure_battle

    @property
    def fast_forward(self) -> bool:
        return self.config.game.fast_forward

    @property
    def goddess_can_peek(self) -> bool:
        return self.config.goddess.can_peek

    @property
    def shuffle_window_hold_seconds(self) -> float:
        return self.config.goddess.shuffle_window_hold_seconds

    @property
    def public_history(self) -> bool:
        return self.config.info.public_history

    @property
    def voice_enabled(self) -> bool:
        return self.config.voice.enabled

    @property
    def directives_enabled(self) -> bool:
        return self.config.directives.enabled

    @property
    def ui_settings_ack_seq(self) -> int:
        return self._last_ui_settings_seq

    @property
    def latest_snapshot(self) -> RawStateSnapshot | None:
        return self._latest_snapshot

    @property
    def is_bridge_alive(self) -> bool:
        if self._latest_snapshot is None:
            return False
        return (
            time.monotonic() - self._last_bridge_monotonic
        ) <= self.config.ipc.bridge_stale_timeout_seconds

    def is_seat_claimed(self, seat: Seat) -> bool:
        return self._seat_leases[seat].claimed

    def is_seat_engaged(self, seat: Seat) -> bool:
        return self._seat_engaged[seat]

    def _mark_seat_engaged(self, seat: Seat) -> None:
        if self.is_seat_claimed(seat) and not self._seat_engaged[seat]:
            self._seat_engaged[seat] = True
            logger.info("Seat '%s' engaged (turn watchdog armed)", seat)
            self._sync_watchdog(seat)

    @staticmethod
    def _peek_blocked_reason(snap: RawStateSnapshot) -> str | None:
        raw = snap.table.goddess_peek_blocked_reason
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        if len(snap.goddess.active_rules) > 0:
            return "rule_active_turn"
        return None

    async def start(self) -> None:
        if self._running:
            return
        self.ipc_dir.mkdir(parents=True, exist_ok=True)
        self._running = True
        self._write_control_file()
        # Perform one immediate scan so state already on disk is visible immediately
        await self._scan_state_files()
        self._poll_task = asyncio.create_task(self._poll_loop(), name="ipc-poll")
        self._heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(), name="ipc-heartbeat"
        )
        logger.info(
            "IPCBridge started (dir=%s, server_session=%s, omniscient=%s)",
            self.ipc_dir,
            self.server_session_id,
            self.omniscient,
        )

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        for seat in VALID_SEATS:
            self._cancel_watchdog(seat)
            self._seat_leases[seat].claimed = False
            self._seat_leases[seat].client_id = None
            self._seat_sessions[seat].clear()
            self._seat_engaged[seat] = False

        for task in (self._poll_task, self._heartbeat_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._poll_task = None
        self._heartbeat_task = None

        # Cancel any waiting command ACKs
        for fut in list(self._pending_acks.values()):
            if not fut.done():
                fut.cancel()
        self._pending_acks.clear()

        # Publish final control.json with both seats released so Lua restores native control immediately
        try:
            self._write_control_file()
        except OSError:
            logger.exception("Failed to write shutdown control.json")

        async with self._condition:
            self._condition.notify_all()
        logger.info("IPCBridge stopped")

    # --- Seat Lease Lifecycle ---

    async def claim_seat(self, seat: Seat, client_id: str) -> dict[str, Any]:
        was_claimed = self._seat_leases[seat].claimed
        self._seat_sessions[seat].add(client_id)
        lease = self._seat_leases[seat]
        lease.claimed = True
        lease.client_id = client_id
        lease.heartbeat_at = time.time()
        lease.ttl_seconds = self.config.ipc.seat_lease_ttl_seconds
        if not was_claimed:
            self._seat_engaged[seat] = False
            self._seat_rules_sent[seat] = False
            self._seat_last_souls_sig[seat] = None
            if seat == "goddess":
                self._last_rule_offer = None
        self._write_control_file()
        self._sync_watchdog(seat)
        async with self._condition:
            self._condition.notify_all()
        logger.info("Seat '%s' claimed by client '%s'", seat, client_id)
        return {"seat": seat, "claimed": True, "client_id": client_id}

    async def release_seat(self, seat: Seat, client_id: str | None = None) -> dict[str, Any]:
        """Explicitly release a seat back to human / native AI."""
        if client_id is not None:
            self._seat_sessions[seat].discard(client_id)
        else:
            self._seat_sessions[seat].clear()
        lease = self._seat_leases[seat]
        lease.claimed = False
        lease.client_id = None
        lease.heartbeat_at = time.time()
        self._seat_engaged[seat] = False
        self._cancel_watchdog(seat)
        self._last_timeout_notice[seat] = None
        self._seat_rules_sent[seat] = False
        self._seat_last_souls_sig[seat] = None
        self._seat_turn_cache[seat] = (None, [], [])
        if seat == "goddess":
            self._goddess_dismissed_windows.clear()
        self._write_control_file()
        async with self._condition:
            self._condition.notify_all()
        logger.info("Seat '%s' explicitly released", seat)
        return {
            "ok": True,
            "seat": seat,
            "claimed": False,
            "message": f"Seat '{seat}' released back to human/native AI control.",
        }

    async def disconnect_client(self, seat: Seat, client_id: str) -> None:
        """Called when an MCP client session terminates or drops."""
        self._seat_sessions[seat].discard(client_id)
        lease = self._seat_leases[seat]
        if not self._seat_sessions[seat]:
            lease.claimed = False
            lease.client_id = None
            lease.heartbeat_at = time.time()
            self._seat_engaged[seat] = False
            self._cancel_watchdog(seat)
            self._seat_rules_sent[seat] = False
            self._seat_last_souls_sig[seat] = None
            self._seat_turn_cache[seat] = (None, [], [])
            if seat == "goddess":
                self._goddess_dismissed_windows.clear()
            self._write_control_file()
            async with self._condition:
                self._condition.notify_all()
            logger.info("Seat '%s' released on client '%s' disconnect", seat, client_id)
        elif lease.client_id == client_id:
            # Hand off to another remaining active session if any
            next_client = next(iter(self._seat_sessions[seat]))
            lease.client_id = next_client
            lease.heartbeat_at = time.time()
            self._write_control_file()

    def _write_control_file(self) -> None:
        now = time.time()
        for seat in VALID_SEATS:
            self._seat_leases[seat].heartbeat_at = now
            self._seat_leases[seat].latest_cmd_seq = self._cmd_seq[seat]
        ctrl = ControlFile(
            protocol_version=PROTOCOL_VERSION,
            server_session_id=self.server_session_id,
            updated_at=now,
            pure_battle_mode=self.config.game.pure_battle_mode,
            fast_forward=self.config.game.fast_forward,
            goddess_can_peek=self.config.goddess.can_peek,
            shuffle_window_hold_seconds=self.config.goddess.shuffle_window_hold_seconds,
            public_history=self.config.info.public_history,
            voice_enabled=self.config.voice.enabled,
            ui_settings_bridge_id=self._bridge_session_id,
            ui_settings_ack_seq=self._last_ui_settings_seq,
            pure_battle=PureBattleControl(**self.config.pure_battle.model_dump()),
            debug=DebugControl(omniscient=self.config.debug.omniscient),
            seats=ControlSeats(
                player=self._seat_leases["player"],
                goddess=self._seat_leases["goddess"],
            ),
        )
        _atomic_write_json(self.ipc_dir / "control.json", ctrl.model_dump())

    # --- Background Loops ---

    async def _poll_loop(self) -> None:
        interval = self.config.ipc.poll_interval_seconds
        while self._running:
            try:
                await self._scan_state_files()
                alive_now = self.is_bridge_alive
                if self._bridge_was_alive and not alive_now:
                    logger.warning(
                        "Lua Bridge keepalive expired (>%.2fs); marking bridge disconnected",
                        self.config.ipc.bridge_stale_timeout_seconds,
                    )
                    for seat in VALID_SEATS:
                        self._cancel_watchdog(seat)
                    async with self._condition:
                        self._condition.notify_all()
                self._bridge_was_alive = alive_now
            except Exception:
                logger.exception("Error during IPC state scan")
            await asyncio.sleep(interval)

    async def _heartbeat_loop(self) -> None:
        interval = self.config.ipc.heartbeat_interval_seconds
        while self._running:
            await asyncio.sleep(interval)
            if not self._running:
                break
            try:
                self._write_control_file()
            except Exception:
                logger.exception("Error writing control.json heartbeat")

    async def _scan_state_files(self) -> None:
        async with self._scan_lock:
            await self._scan_state_files_locked()

    async def _scan_state_files_locked(self) -> None:
        if not self.ipc_dir.exists():
            return

        sessions: dict[str, list[tuple[int, Path, float]]] = {}
        try:
            with os.scandir(self.ipc_dir) as it:
                for entry in it:
                    if not entry.is_file():
                        continue
                    match = _STATE_FILE_RE.match(entry.name)
                    if not match:
                        continue
                    sess_id = match.group(1)
                    seq = int(match.group(2))
                    try:
                        mtime = entry.stat().st_mtime
                    except OSError:
                        continue
                    sessions.setdefault(sess_id, []).append((seq, Path(entry.path), mtime))
        except OSError:
            return

        if not sessions:
            return

        # Determine target bridge_session_id (handle game restart cleanly)
        target_session = self._bridge_session_id
        best_other: tuple[float, str] | None = None
        other_sent_at: dict[str, float] = {}
        for sess_id, items in sessions.items():
            if sess_id == target_session:
                continue
            latest_item = max(items, key=lambda x: x[0])
            # Check sent_at inside JSON to reliably detect a newer bridge session
            try:
                data = json.loads(latest_item[1].read_text(encoding="utf-8"))
                sent_at = float(data.get("sent_at", latest_item[2]))
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                continue
            other_sent_at[sess_id] = sent_at
            if best_other is None or sent_at > best_other[0]:
                best_other = (sent_at, sess_id)

        if target_session is None:
            if best_other is not None:
                self._switch_bridge_session(best_other[1], best_other[0])
                target_session = best_other[1]
        elif best_other is not None and best_other[0] > self._bridge_session_sent_at:
            self._switch_bridge_session(best_other[1], best_other[0])
            target_session = best_other[1]

        if target_session is None or target_session not in sessions:
            return

        # Clean up stale state files belonging to obsolete previous bridge sessions
        for sess_id, stale_items in sessions.items():
            if sess_id == target_session:
                continue
            if other_sent_at.get(sess_id, 0.0) <= self._bridge_session_sent_at:
                for _, stale_path, _ in stale_items:
                    try:
                        stale_path.unlink(missing_ok=True)
                    except OSError:
                        pass

        items = sorted(sessions[target_session], key=lambda x: x[0])
        new_items = [item for item in items if item[0] > self._last_state_seq]
        changed = False

        for seq, path, _ in new_items:
            try:
                raw_text = path.read_text(encoding="utf-8")
                snapshot = RawStateSnapshot.model_validate_json(raw_text)
            except (OSError, ValueError):
                # Skip transient read issues; retry next tick
                break

            self._ingest_snapshot(snapshot)
            changed = True

        # Rolling cleanup of consumed state files
        retain = self.config.ipc.retain_state_files
        cutoff = self._last_state_seq - retain
        if cutoff > 0:
            for seq, path, _ in items:
                if seq <= cutoff:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass

        if changed:
            for seat in VALID_SEATS:
                self._sync_watchdog(seat)
            async with self._condition:
                self._condition.notify_all()

    def _switch_bridge_session(self, new_session_id: str, sent_at: float) -> None:
        prev_session = self._bridge_session_id
        logger.info(
            "Detected bridge session '%s' (prev=%s)",
            new_session_id,
            prev_session,
        )
        self._bridge_session_id = new_session_id
        self._bridge_session_sent_at = sent_at
        self._last_state_seq = 0
        self._events.clear()
        self._max_event_id = 0
        self._seat_event_cursor = {"player": 0, "goddess": 0}
        self._human_chats.clear()
        self._max_chat_id = 0
        self._seat_chat_cursor = {"player": 0, "goddess": 0}
        self._synth_dialogues.clear()
        self._synth_dlg_counter = 0
        self._seat_synth_dlg_cursor = {"player": 0, "goddess": 0}
        for seat in VALID_SEATS:
            self._cancel_watchdog(seat)
            self._timed_out_decisions[seat].clear()
            self._last_timeout_notice[seat] = None
            self._seat_rules_sent[seat] = False
            self._seat_last_souls_sig[seat] = None
            self._seat_turn_cache[seat] = (None, [], [])
        self._goddess_dismissed_windows.clear()
        self._last_rule_offer = None
        self._last_ui_settings_seq = 0

        # On a real game restart (switching from a previous session), rotate server_session_id,
        # reset transient in-game toggles (pure_battle_mode unless CLI/startup enabled, fast_forward),
        # and reset per-seat cmd_seq so the restarted Lua bridge (starting at next_cmd_seq=1)
        # immediately accepts new commands without sequence desynchronization or leaking Pure Battle
        # into vanilla Story / 3D Bar sessions.
        if prev_session is not None:
            self.config.game.pure_battle_mode = self._initial_pure_battle_mode
            self.config.game.fast_forward = False
            self.server_session_id = f"srv_{int(time.time() * 1000)}_{uuid4().hex[:8]}"
            self._cmd_seq = {"player": 0, "goddess": 0}
            for cmd_id, fut in list(self._pending_acks.items()):
                if not fut.done():
                    fut.set_result(
                        CommandAck(
                            cmd_id=cmd_id,
                            seat="player",
                            seq=0,
                            status="error",
                            error_code="BRIDGE_RESTARTED",
                            message="Lua Bridge restarted before command was acknowledged.",
                        )
                    )
            self._pending_acks.clear()
            for cmd_path in list(self._pending_cmd_paths.values()):
                try:
                    cmd_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self._pending_cmd_paths.clear()
            try:
                self._write_control_file()
            except OSError:
                logger.exception("Failed to rewrite control.json on bridge restart")

    def _ingest_snapshot(self, snapshot: RawStateSnapshot) -> None:
        self._last_state_seq = snapshot.seq
        self._latest_snapshot = snapshot
        self._bridge_session_sent_at = max(self._bridge_session_sent_at, snapshot.sent_at)
        self._last_bridge_monotonic = time.monotonic()

        # Bidirectional in-game UMG settings sync (never bounce back user clicks!)
        ui_cfg = snapshot.ui_settings
        if ui_cfg is not None and ui_cfg.seq > self._last_ui_settings_seq:
            self._last_ui_settings_seq = ui_cfg.seq
            if ui_cfg.goddess_can_peek is not None:
                self.config.goddess.can_peek = bool(ui_cfg.goddess_can_peek)
            if ui_cfg.pure_battle_mode is not None:
                self.config.game.pure_battle_mode = bool(ui_cfg.pure_battle_mode)
            if ui_cfg.fast_forward is not None:
                self.config.game.fast_forward = bool(ui_cfg.fast_forward)
            if ui_cfg.pure_battle is not None:
                pb_in = ui_cfg.pure_battle
                sanitized_temp: list[str] = []
                seen_temp: set[str] = set()
                for sid in pb_in.temp_souls:
                    s = str(sid).strip()
                    if s in VALID_PURE_BATTLE_TEMP_SOULS_SET and s not in seen_temp:
                        seen_temp.add(s)
                        sanitized_temp.append(s)
                        if len(sanitized_temp) >= 3:
                            break
                self.config.pure_battle = PureBattleSection(
                    difficulty="hard" if pb_in.difficulty == "hard" else "normal",
                    goddess_hp_mode="endless" if pb_in.goddess_hp_mode == "endless" else "fixed",
                    goddess_fixed_hp=max(6, min(999, int(pb_in.goddess_fixed_hp))),
                    endless_start_hp=max(6, min(999, int(pb_in.endless_start_hp))),
                    endless_start_round=max(0, min(99, int(pb_in.endless_start_round))),
                    virtue_souls_count=max(0, min(7, int(pb_in.virtue_souls_count))),
                    gold_silver_souls_count=max(0, min(2, int(pb_in.gold_silver_souls_count))),
                    temp_souls=sanitized_temp,
                    starting_coins=max(0, min(999, int(pb_in.starting_coins))),
                    reset_hand_on_rematch=bool(pb_in.reset_hand_on_rematch),
                )
            logger.info(
                "Applied in-game ui_settings seq=%d (goddess_can_peek=%s, pure_battle_mode=%s, fast_forward=%s, pb=%s)",
                ui_cfg.seq,
                self.config.goddess.can_peek,
                self.config.game.pure_battle_mode,
                self.config.game.fast_forward,
                self.config.pure_battle.model_dump(),
            )
            try:
                self._write_control_file()
            except OSError:
                logger.exception("Failed to write control.json after ui_settings sync")

        new_events: list[GameEvent] = []
        for ev in snapshot.events:
            if ev.event_id > self._max_event_id:
                self._max_event_id = ev.event_id
                self._events.append(ev)
                new_events.append(ev)
        if new_events:
            self._record_deal_ledger(snapshot, new_events)
        if self.match_logger.enabled:
            self.match_logger.record_snapshot_events(snapshot, new_events)

        for msg in snapshot.human_chat_events:
            if msg.chat_id > self._max_chat_id:
                self._max_chat_id = msg.chat_id
                self._human_chats.append(msg)

        for ack in snapshot.command_acks:
            fut = self._pending_acks.pop(ack.cmd_id, None)
            if fut is not None and not fut.done():
                fut.set_result(ack)
            cmd_path = self._pending_cmd_paths.pop(ack.cmd_id, None)
            if cmd_path is not None:
                try:
                    cmd_path.unlink(missing_ok=True)
                except OSError:
                    pass

    # --- Turn Timeout Watchdog ---

    def _cancel_watchdog(self, seat: Seat) -> None:
        task = self._watchdog_tasks.get(seat)
        if task is not None and not task.done():
            task.cancel()
        self._watchdog_tasks[seat] = None
        self._watchdog_decision[seat] = None
        self._turn_deadlines[seat] = None

    def _sync_watchdog(self, seat: Seat) -> None:
        snap = self._latest_snapshot
        should_watch = (
            self._running
            and self.is_bridge_alive
            and snap is not None
            and snap.game.in_match
            and snap.game.winner is None
            and snap.game.active_seat == seat
            and snap.game.decision_id is not None
            and self.is_seat_claimed(seat)
            and self._seat_engaged[seat]
            and not snap.takeover_control.is_seat_paused(seat)
            and snap.game.decision_id not in self._timed_out_decisions[seat]
        )
        if not should_watch:
            self._cancel_watchdog(seat)
            return

        assert snap is not None and snap.game.decision_id is not None
        decision_id = snap.game.decision_id
        if self._watchdog_decision[seat] == decision_id and self._watchdog_tasks[seat] is not None:
            if not self._watchdog_tasks[seat].done():
                return

        self._cancel_watchdog(seat)
        timeout = self.config.turn.timeout_seconds
        self._watchdog_decision[seat] = decision_id
        self._turn_deadlines[seat] = (decision_id, time.monotonic() + timeout)
        self._watchdog_tasks[seat] = asyncio.create_task(
            self._run_turn_timeout(seat, decision_id, timeout),
            name=f"turn-watchdog-{seat}-{decision_id}",
        )

    async def _run_turn_timeout(
        self, seat: Seat, decision_id: str, timeout_seconds: float
    ) -> None:
        try:
            await asyncio.sleep(timeout_seconds)
        except asyncio.CancelledError:
            return

        snap = self._latest_snapshot
        if (
            not self._running
            or snap is None
            or snap.game.active_seat != seat
            or snap.game.decision_id != decision_id
            or not self.is_seat_claimed(seat)
            or not self._seat_engaged[seat]
            or snap.takeover_control.is_seat_paused(seat)
        ):
            return

        logger.warning(
            "Turn timeout (%.2fs) for seat '%s' decision '%s'; dispatching fallback_turn",
            timeout_seconds,
            seat,
            decision_id,
        )
        self._timed_out_decisions[seat].add(decision_id)
        self._last_timeout_notice[seat] = {
            "decision_id": decision_id,
            "timeout_seconds": timeout_seconds,
            "timestamp": time.time(),
        }
        self._turn_deadlines[seat] = None
        try:
            await self._dispatch_command(
                seat=seat,
                action="fallback_turn",
                decision_id=decision_id,
                params={"reason": "turn_timeout"},
                dialogue=None,
                await_ack=False,
            )
        except Exception:
            logger.exception("Failed to dispatch fallback_turn for %s/%s", seat, decision_id)

        async with self._condition:
            self._condition.notify_all()

    # --- Event / Human Chat Cursors ---

    def _push_synthetic_dialogue(
        self,
        *,
        seat: Seat,
        action: str,
        text: str,
        in_shuffle_window: bool = False,
    ) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        self._synth_dlg_counter += 1
        self._synth_dialogues.append(
            {
                "seq": self._synth_dlg_counter,
                "event_id": -self._synth_dlg_counter,
                "type": "dialogue",
                "actor": seat,
                "summary": f"{seat}: {cleaned}",
                "data": {
                    "seat": seat,
                    "text": cleaned,
                    "action": action,
                    "in_shuffle_window": in_shuffle_window,
                },
                "visibility": "public",
            }
        )

    def _collect_unread_events(self, seat: Seat, *, mark_read: bool) -> list[dict[str, Any]]:
        cursor = self._seat_event_cursor[seat]
        unread = [ev for ev in self._events if ev.event_id > cursor]
        if mark_read and unread:
            self._seat_event_cursor[seat] = unread[-1].event_id
        filtered = filter_events_for_seat(unread, seat, omniscient=self.omniscient)

        # Merge unread opponent AI dialogues (BUG-05), deduplicating if Lua/Mock already echoed
        dlg_cursor = self._seat_synth_dlg_cursor[seat]
        unread_dlgs = [d for d in self._synth_dialogues if d["seq"] > dlg_cursor]
        if mark_read and unread_dlgs:
            self._seat_synth_dlg_cursor[seat] = unread_dlgs[-1]["seq"]

        existing_dlgs = {
            (ev.get("actor"), str((ev.get("data") or {}).get("text", "")).strip())
            for ev in filtered
            if ev.get("type") == "dialogue"
        }
        for d in unread_dlgs:
            if d["actor"] == seat:
                continue
            key = (d["actor"], d["data"]["text"])
            if key in existing_dlgs:
                continue
            existing_dlgs.add(key)
            filtered.append(
                {
                    "event_id": d["event_id"],
                    "type": d["type"],
                    "actor": d["actor"],
                    "summary": d["summary"],
                    "visibility": d["visibility"],
                    "data": dict(d["data"]),
                }
            )
        return filtered

    def _collect_unread_chats(self, seat: Seat, *, mark_read: bool) -> list[dict[str, Any]]:
        cursor = self._seat_chat_cursor[seat]
        unread = [m for m in self._human_chats if m.chat_id > cursor]
        if mark_read and unread:
            self._seat_chat_cursor[seat] = unread[-1].chat_id
        return filter_human_chat_for_seat(unread, seat)

    def _collect_turn_deltas(
        self, seat: Seat, decision_id: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return (recent_events, human_chat) idempotently per (seat, decision_id).

        Allows both 1-call-per-turn (act with wait_next=True) and legacy 2-call-per-turn
        (act + explicit wait_for_turn on the same decision_id) clients to receive the exact
        same turn's events & human_chat without dropping unread messages.
        """
        new_events = self._collect_unread_events(seat, mark_read=True)
        new_chats = self._collect_unread_chats(seat, mark_read=True)
        cached_id, cached_events, cached_chats = self._seat_turn_cache[seat]
        if cached_id == decision_id:
            if new_events:
                cached_events = cached_events + new_events
            if new_chats:
                cached_chats = cached_chats + new_chats
            self._seat_turn_cache[seat] = (decision_id, cached_events, cached_chats)
            return list(cached_events), list(cached_chats)
        self._seat_turn_cache[seat] = (decision_id, new_events, new_chats)
        return list(new_events), list(new_chats)

    def _remaining_turn_deadline(self, seat: Seat, decision_id: str | None) -> float | None:
        info = self._turn_deadlines.get(seat)
        if info is None or decision_id is None or info[0] != decision_id:
            return None
        return max(0.0, round(info[1] - time.monotonic(), 3))

    def _effect_lookup(self) -> dict[str, str] | None:
        if self.data_loader is None:
            return None
        return self.data_loader.get_effect_lookup()

    def _should_include_souls(self, seat: Seat, snap: RawStateSnapshot) -> bool:
        sig = (
            tuple(s.id for s in snap.player.souls),
            tuple(s.id for s in snap.goddess.souls),
        )
        if self._seat_last_souls_sig[seat] != sig:
            self._seat_last_souls_sig[seat] = sig
            return True
        return False

    def _goddess_voice_options(
        self, snap: RawStateSnapshot, context: str
    ) -> list[dict[str, str]] | None:
        if not self.voice_enabled or self.voice_catalog is None:
            return None
        return self.voice_catalog.list_voice_options(
            stage=snap.goddess.intoxication_stage,
            context=context,
            limit=8,
        )

    def _resolve_goddess_voice(
        self,
        snap: RawStateSnapshot | None,
        *,
        voice_id: str | None = None,
        dialogue: str | None = None,
        action: str | None = None,
        rule_id: str | None = None,
    ) -> dict[str, str] | None:
        if not self.voice_enabled or self.voice_catalog is None:
            return None
        stage = snap.goddess.intoxication_stage if snap is not None else "A"
        return self.voice_catalog.resolve_voice(
            enabled=self.voice_enabled,
            voice_id=voice_id,
            dialogue=dialogue,
            stage=stage,
            action=action,
            rule_id=rule_id,
        )

    def _format_brief(
        self,
        projected: dict[str, Any],
        recent_events: list[dict[str, Any]],
        human_chat: list[dict[str, Any]],
    ) -> str:
        return format_turn_brief(
            projected,
            recent_events,
            human_chat,
            deal_timeout_s=self.config.directives.deal_response_timeout_s,
        )

    def _project(
        self,
        snap: RawStateSnapshot,
        seat: Seat,
        *,
        include_souls: bool,
        voice_context: str | None = None,
    ) -> dict[str, Any]:
        voice_opts: list[dict[str, str]] | None = None
        if seat == "goddess" and snap.game.phase == "goddess_propose_rule":
            self._last_rule_offer = tuple(rule.id for rule in snap.goddess.rule_proposal_options)
        if seat == "goddess" and voice_context is not None:
            voice_opts = self._goddess_voice_options(snap, voice_context)
        return project_state_for_seat(
            snap,
            seat,
            omniscient=self.omniscient,
            include_souls=include_souls,
            effect_lookup=self._effect_lookup(),
            public_history=self.public_history,
            goddess_can_peek=self.goddess_can_peek,
            voice_options=voice_opts,
            deal_ledger=self._current_deal_ledger(snap),
        )

    # --- Public Tool Helpers ---

    async def get_state(self, seat: Seat, *, mark_read: bool = False) -> dict[str, Any]:
        """Non-blocking snapshot of the Fog-of-War filtered state for `seat`."""
        if self._running:
            await self._scan_state_files()
        snap = self._latest_snapshot
        if snap is None or not self.is_bridge_alive:
            return {
                "connected": False,
                "seat": seat,
                "seat_claimed": self.is_seat_claimed(seat),
                "message": "Lua Bridge is disconnected or keepalive expired.",
                "state": None,
                "recent_events": [],
                "human_chat": [],
            }

        vctx = None
        if seat == "goddess":
            if snap.game.phase == "goddess_propose_rule":
                vctx = "propose_rule"
            elif (
                snap.goddess_optional_window is not None
                and snap.goddess_optional_window.open
            ):
                vctx = "shuffle"
            else:
                vctx = "select_glass"

        projected = self._project(
            snap,
            seat,
            include_souls=True,
            voice_context=vctx,
        )
        recent_events = self._collect_unread_events(seat, mark_read=mark_read)
        human_chat = self._collect_unread_chats(seat, mark_read=mark_read)
        return {
            "connected": True,
            "seat": seat,
            "seat_claimed": self.is_seat_claimed(seat),
            "brief": self._format_brief(projected, recent_events, human_chat),
            "state": projected,
            "recent_events": recent_events,
            "human_chat": human_chat,
            "legal_actions": projected["legal_actions"],
            "turn_deadline_seconds": self._remaining_turn_deadline(
                seat, snap.game.decision_id
            ),
        }

    _ASYNC_COMMENTARY_EVENTS: frozenset[str] = frozenset(
        {
            "goddess_auto_selected_last_glass",
            "pukey_kiss_adjusted",
        }
    )

    # --- v1.2 Directive helpers ---

    @staticmethod
    def _deal_awaiting(snap: RawStateSnapshot, seat: Seat) -> PendingDeal | None:
        """Return the pending deal if it currently awaits an answer from `seat`."""
        deal = snap.directives.pending_deal
        if deal is None or not deal.deal_id:
            return None
        states = DEAL_AWAITING_GODDESS_STATES if seat == "goddess" else DEAL_AWAITING_PLAYER_STATES
        return deal if deal.state in states else None

    def _record_deal_ledger(self, snap: RawStateSnapshot, new_events: list[GameEvent]) -> None:
        """Remember accepted deals (price / kind) so briefs can quote 「你收下了 N 硬币」."""
        for ev in new_events:
            if ev.type != "deal_accepted":
                continue
            data = ev.data or {}
            deal_id = str(data.get("deal_id") or "")
            if deal_id and any(d.get("deal_id") == deal_id for d in self._deal_ledger):
                continue
            self._deal_ledger.append(
                {
                    "match_id": snap.game.match_id,
                    "deal_index": snap.directives.deal_index,
                    "deal_id": deal_id,
                    "kind": data.get("kind"),
                    "price": data.get("price"),
                }
            )
        if len(self._deal_ledger) > 20:
            self._deal_ledger = self._deal_ledger[-20:]

    def _current_deal_ledger(self, snap: RawStateSnapshot) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in d.items() if k != "match_id"}
            for d in self._deal_ledger
            if d.get("match_id") == snap.game.match_id
        ]

    @staticmethod
    def _dare_owed_via_deal(snap: RawStateSnapshot) -> bool:
        """True after a `dare` deal was accepted and the Goddess still has to push a glass."""
        return snap.directives.dare.status == "awaiting_push"

    def _push_glass_entry(self, snap: RawStateSnapshot) -> dict[str, Any] | None:
        """`push_glass` legal entry for the Goddess when 「这杯我敢留」 can be started now."""
        lua_entry = next(
            (dict(e) for e in snap.legal_actions.goddess if e.get("tool") == "push_glass"), None
        )
        if lua_entry is not None:
            return lua_entry
        dare = snap.directives.dare
        if not dare.enabled:
            return None
        if not self._dare_owed_via_deal(snap):
            if dare.uses_remaining + dare.bonus_uses_remaining <= 0 or dare.status != "none":
                return None
            win = snap.goddess_optional_window
            if not (win is not None and win.open and snap.table.goddess_peeked_this_turn.shuffle):
                return None
        return {
            "tool": "push_glass",
            "valid_glass_indices": [g.index for g in snap.table.glasses if not g.consumed],
            "uses_remaining": dare.uses_remaining,
            "bonus_uses_remaining": dare.bonus_uses_remaining,
            "via_deal": self._dare_owed_via_deal(snap),
        }

    def _goddess_async_legal(self, snap: RawStateSnapshot) -> list[dict[str, Any]]:
        """Off-turn Goddess legal actions: `respond_deal` / `push_glass` (when owed) + `say_dialogue`."""
        voice_opts = self._goddess_voice_options(snap, "select_glass")
        legal: list[dict[str, Any]] = []
        deal = self._deal_awaiting(snap, "goddess")
        if deal is not None:
            entry = next(
                (
                    dict(e)
                    for e in snap.legal_actions.goddess
                    if e.get("tool") == "respond_deal"
                ),
                None,
            ) or {"tool": "respond_deal"}
            entry.setdefault("deal_id", deal.deal_id)
            entry.setdefault("deal_kind", deal.kind)
            entry.setdefault("price", deal.price)
            if deal.text:
                entry.setdefault("text", deal.text)
            entry.setdefault("valid_decisions", list(DEAL_DECISIONS))
            entry.setdefault("min_counter_price", deal.price + 1)
            if voice_opts:
                entry.setdefault("voice_options", voice_opts)
            legal.append(entry)
        push_entry = self._push_glass_entry(snap)
        if push_entry is not None:
            if voice_opts:
                push_entry.setdefault("voice_options", voice_opts)
            legal.append(push_entry)
        say_entry: dict[str, Any] = {"tool": "say_dialogue", "optional_wait_next": True}
        if voice_opts:
            say_entry["voice_options"] = voice_opts
        legal.append(say_entry)
        return legal

    def _find_deal_outcome(self, deal_id: str) -> dict[str, Any] | None:
        """Latest settling `deal_*` event carrying `deal_id` (`data.deal_id`, or `data.deal.deal_id`)."""
        for ev in reversed(self._events):
            if ev.type not in DEAL_SETTLED_EVENT_TYPES and ev.type != "deal_countered":
                continue
            data = ev.data or {}
            deal_data = data.get("deal") if isinstance(data.get("deal"), dict) else {}
            if data.get("deal_id") == deal_id or deal_data.get("deal_id") == deal_id:
                return {"event": ev.type, "summary": ev.summary, "data": dict(data)}
        return None

    def _hypnosis_result(
        self, ack: CommandAck | None, event_cursor_before: int
    ) -> dict[str, Any] | None:
        """Roll result of play_hypnosis: ACK `data` first, else the newest `hypnosis_cast` event."""
        data = (ack.data if ack is not None else None) or {}
        if isinstance(data.get("cast"), dict):
            return dict(data["cast"])
        if "success" in data:
            return dict(data)
        for ev in reversed(self._events):
            if ev.event_id <= event_cursor_before:
                break
            if ev.type == "hypnosis_cast":
                return dict(ev.data)
        return None

    def _directives_view(self, seat: Seat) -> dict[str, Any] | None:
        snap = self._latest_snapshot
        if snap is None:
            return None
        return project_directives(
            snap.directives,
            seat,
            omniscient=self.omniscient,
            present="directives" in snap.model_fields_set,
            deal_ledger=self._current_deal_ledger(snap),
        )

    async def wait_for_turn(
        self,
        seat: Seat,
        *,
        timeout_seconds: float | None = None,
        exclude_decision_id: str | None = None,
        require_mutation_from: tuple[Any, ...] | None = None,
        same_decision_fallback_seconds: float = 2.5,
        wake_on_chat: bool = False,
        wake_on_async: bool = False,
    ) -> dict[str, Any]:
        """Block until it is `seat`'s decision point, match ends, optional live chat/async wake, or timeout."""
        if self._running:
            await self._scan_state_files()
        t0 = time.monotonic()
        mutation_seen_at: float | None = None
        wait_limit = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else self.config.turn.default_wait_seconds
        )
        if wait_limit <= 0:
            wait_limit = 0.05
        deadline = t0 + wait_limit

        if self.is_seat_claimed(seat):
            self._mark_seat_engaged(seat)

        while True:
            if not self.is_seat_claimed(seat):
                wait_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return {
                    "status": "seat_released",
                    "seat": seat,
                    "message": f"Seat '{seat}' is not currently claimed (released back to human/native AI).",
                    "state": (
                        self._project(
                            self._latest_snapshot,
                            seat,
                            include_souls=self._should_include_souls(
                                seat, self._latest_snapshot
                            ),
                        )
                        if self._latest_snapshot is not None and self.is_bridge_alive
                        else None
                    ),
                    "recent_events": self._collect_unread_events(seat, mark_read=True),
                    "human_chat": self._collect_unread_chats(seat, mark_read=True),
                    "legal_actions": [],
                    "latency_ms": {"wait_ms": wait_ms},
                }

            snap = self._latest_snapshot if self.is_bridge_alive else None
            if snap is not None:
                if snap.game.phase == "match_over" or snap.game.winner is not None:
                    projected = self._project(
                        snap,
                        seat,
                        include_souls=self._should_include_souls(seat, snap),
                    )
                    recent_events = self._collect_unread_events(seat, mark_read=True)
                    human_chat = self._collect_unread_chats(seat, mark_read=True)
                    wait_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    return {
                        "status": "match_ended",
                        "seat": seat,
                        "winner": snap.game.winner,
                        "brief": self._format_brief(projected, recent_events, human_chat),
                        "state": projected,
                        "recent_events": recent_events,
                        "human_chat": human_chat,
                        "legal_actions": [],
                        "latency_ms": {"wait_ms": wait_ms},
                    }

                # pass_window/peek can return the offer inside next_turn. Reading that
                # notification is not a reply. Keep the same request actionable until
                # Lua advances it, even if a client retries after losing the response.
                goddess_available = (
                    seat == "goddess"
                    and snap.game.in_match
                    and not snap.takeover_control.is_seat_paused("goddess")
                )
                offer = self._deal_awaiting(snap, "goddess") if goddess_available else None
                if goddess_available and (offer is not None or self._dare_owed_via_deal(snap)):
                    recent_events = self._collect_unread_events("goddess", mark_read=True)
                    human_chat = self._collect_unread_chats("goddess", mark_read=True)
                    projected = self._project(
                        snap,
                        "goddess",
                        include_souls=self._should_include_souls("goddess", snap),
                        voice_context="select_glass",
                    )
                    projected["legal_actions"] = self._goddess_async_legal(snap)
                    wait_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    payload_deal: dict[str, Any] = {
                        "status": "deal_offered" if offer else "dare_push_requested",
                        "seat": "goddess",
                        "decision_id": None,
                        "decision_type": "respond_deal" if offer else "push_glass",
                        "optional": offer is not None,
                        "brief": self._format_brief(projected, recent_events, human_chat),
                        "state": projected,
                        "recent_events": recent_events,
                        "human_chat": human_chat,
                        "legal_actions": projected["legal_actions"],
                        "turn_deadline_seconds": None,
                        "latency_ms": {"wait_ms": wait_ms},
                    }
                    if offer is not None:
                        payload_deal["deal"] = projected["directives"]["pending_deal"]
                        payload_deal["hint"] = (
                            "Darling offered a bar deal. Answer with respond_deal(deal_id, "
                            "decision='accept'|'reject'|'counter', counter_price?)."
                        )
                    else:
                        payload_deal["hint"] = (
                            "You accepted Darling's dare deal. Pick a glass with push_glass(glass_index)."
                        )
                    if not self._seat_rules_sent["goddess"]:
                        self._seat_rules_sent["goddess"] = True
                        payload_deal["quick_rules"] = QUICK_RULES_CHEATSHEET
                    return payload_deal

                # Hell Mode concurrent non-blocking optional shuffle window for Goddess
                opt_win = snap.goddess_optional_window
                if (
                    seat == "goddess"
                    and self.goddess_can_peek
                    and self._peek_blocked_reason(snap) is None
                    and snap.game.in_match
                    and opt_win is not None
                    and opt_win.open
                    and not snap.takeover_control.is_seat_paused("goddess")
                    and opt_win.window_id not in self._goddess_dismissed_windows
                    and opt_win.window_id != exclude_decision_id
                    and snap.game.active_seat != "goddess"
                ):
                    voice_opts = self._goddess_voice_options(snap, "shuffle")
                    projected = self._project(
                        snap,
                        "goddess",
                        include_souls=self._should_include_souls("goddess", snap),
                        voice_context="shuffle",
                    )
                    opt_legal: list[dict[str, Any]] = []
                    if opt_win.can_peek and not snap.table.goddess_peeked_this_turn.shuffle:
                        peek_entry: dict[str, Any] = {"tool": "peek", "window": "shuffle"}
                        if voice_opts:
                            peek_entry["voice_options"] = voice_opts
                        opt_legal.append(peek_entry)
                    # 「这杯我敢留」 after peek
                    push_entry = self._push_glass_entry(snap)
                    if push_entry is not None:
                        if voice_opts:
                            push_entry.setdefault("voice_options", voice_opts)
                        opt_legal.append(push_entry)
                    say_entry: dict[str, Any] = {
                        "tool": "say_dialogue",
                        "optional_wait_next": True,
                    }
                    if voice_opts:
                        say_entry["voice_options"] = voice_opts
                    opt_legal.append(say_entry)
                    opt_legal.append({"tool": "pass_window"})
                    projected["legal_actions"] = opt_legal

                    recent_events, human_chat = self._collect_turn_deltas(
                        "goddess", opt_win.window_id
                    )
                    wait_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    payload_opt: dict[str, Any] = {
                        "status": "your_turn",
                        "seat": "goddess",
                        "decision_id": opt_win.window_id,
                        "decision_type": "goddess_shuffle_window",
                        "optional": True,
                        "window": opt_win.window,
                        "brief": self._format_brief(projected, recent_events, human_chat),
                        "state": projected,
                        "recent_events": recent_events,
                        "human_chat": human_chat,
                        "legal_actions": opt_legal,
                        "turn_deadline_seconds": None,
                        "latency_ms": {"wait_ms": wait_ms},
                    }
                    if not self._seat_rules_sent["goddess"]:
                        self._seat_rules_sent["goddess"] = True
                        payload_opt["quick_rules"] = QUICK_RULES_CHEATSHEET
                    return payload_opt

                decision_id, needs_grace_period = turn_decision_candidate(
                    snap,
                    seat,
                    timed_out_decisions=self._timed_out_decisions[seat],
                    exclude_decision_id=exclude_decision_id,
                    require_mutation_from=require_mutation_from,
                )
                if needs_grace_period:
                    # Give Lua time to finish RunningSkillEffects and mint a new decision ID.
                    if mutation_seen_at is None:
                        mutation_seen_at = time.monotonic()
                    if time.monotonic() - mutation_seen_at < same_decision_fallback_seconds:
                        decision_id = None

                if decision_id is not None:
                    # Clear any prior timeout notice since a fresh turn is ready
                    self._last_timeout_notice[seat] = None
                    vctx = (
                        "propose_rule"
                        if snap.game.phase == "goddess_propose_rule"
                        else "select_glass"
                    )
                    projected = self._project(
                        snap,
                        seat,
                        include_souls=self._should_include_souls(seat, snap),
                        voice_context=vctx if seat == "goddess" else None,
                    )
                    recent_events, human_chat = self._collect_turn_deltas(
                        seat, decision_id
                    )
                    wait_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    payload: dict[str, Any] = {
                        "status": "your_turn",
                        "seat": seat,
                        "decision_id": decision_id,
                        "decision_type": snap.game.decision_type,
                        "brief": self._format_brief(projected, recent_events, human_chat),
                        "state": projected,
                        "recent_events": recent_events,
                        "human_chat": human_chat,
                        "legal_actions": projected["legal_actions"],
                        "turn_deadline_seconds": self._remaining_turn_deadline(
                            seat, decision_id
                        ),
                        "latency_ms": {"wait_ms": wait_ms},
                    }
                    if not self._seat_rules_sent[seat]:
                        self._seat_rules_sent[seat] = True
                        payload["quick_rules"] = QUICK_RULES_CHEATSHEET
                    return payload

                # Opt-in real-time off-turn wakeup on unread human_chat (enables live advance negotiation
                # during player_turn without blocking the player!)
                ai_goddess_disabled = seat == "goddess" and seat in snap.takeover_control.paused_seats
                if wake_on_chat and snap.game.in_match and not ai_goddess_disabled:
                    pending_chats = self._collect_unread_chats(seat, mark_read=False)
                    if pending_chats:
                        human_chat = self._collect_unread_chats(seat, mark_read=True)
                        recent_events = self._collect_unread_events(seat, mark_read=True)
                        vctx = "select_glass" if seat == "goddess" else None
                        voice_opts = (
                            self._goddess_voice_options(snap, "select_glass")
                            if seat == "goddess"
                            else None
                        )
                        projected = self._project(
                            snap,
                            seat,
                            include_souls=self._should_include_souls(seat, snap),
                            voice_context=vctx,
                        )
                        chat_legal: list[dict[str, Any]] = []
                        say_entry: dict[str, Any] = {
                            "tool": "say_dialogue",
                            "optional_wait_next": True,
                        }
                        if voice_opts:
                            say_entry["voice_options"] = voice_opts
                        chat_legal.append(say_entry)
                        projected["legal_actions"] = chat_legal
                        wait_ms = round((time.monotonic() - t0) * 1000.0, 2)
                        payload_chat: dict[str, Any] = {
                            "status": "human_chat",
                            "seat": seat,
                            "decision_id": None,
                            "decision_type": "human_chat",
                            "optional": True,
                            "brief": self._format_brief(
                                projected, recent_events, human_chat
                            ),
                            "state": projected,
                            "recent_events": recent_events,
                            "human_chat": human_chat,
                            "legal_actions": chat_legal,
                            "turn_deadline_seconds": None,
                            "latency_ms": {"wait_ms": wait_ms},
                        }
                        if not self._seat_rules_sent[seat]:
                            self._seat_rules_sent[seat] = True
                            payload_chat["quick_rules"] = QUICK_RULES_CHEATSHEET
                        return payload_chat

                # Opt-in commentary after an automatic glass selection or a Pukey Kiss result.
                if wake_on_async and seat == "goddess" and snap.game.in_match and not ai_goddess_disabled:
                    pending_ev = self._collect_unread_events("goddess", mark_read=False)
                    if any(
                        ev.get("type") in self._ASYNC_COMMENTARY_EVENTS
                        for ev in pending_ev
                    ):
                        recent_events = self._collect_unread_events(
                            "goddess", mark_read=True
                        )
                        human_chat = self._collect_unread_chats(
                            "goddess", mark_read=True
                        )
                        projected = self._project(
                            snap,
                            "goddess",
                            include_souls=self._should_include_souls("goddess", snap),
                            voice_context="select_glass",
                        )
                        async_legal = self._goddess_async_legal(snap)
                        projected["legal_actions"] = async_legal
                        wait_ms = round((time.monotonic() - t0) * 1000.0, 2)
                        return {
                            "status": "async_commentary",
                            "seat": "goddess",
                            "decision_id": None,
                            "decision_type": "async_commentary",
                            "optional": True,
                            "brief": self._format_brief(
                                projected, recent_events, human_chat
                            ),
                            "state": projected,
                            "recent_events": recent_events,
                            "human_chat": human_chat,
                            "legal_actions": async_legal,
                            "turn_deadline_seconds": None,
                            "latency_ms": {"wait_ms": wait_ms},
                        }

            # A native movie can stall with no active decision (and thus no turn watchdog).
            # Only wake the affected player for an unread fault from this settlement.
            probe_fault = None
            if (
                seat == "player" and snap is not None and snap.game.in_match
                and snap.game.phase == "round_settlement" and snap.game.decision_id is None
                and snap.game.active_seat is None and not snap.takeover_control.is_seat_paused(seat)
            ):
                for event in reversed(self._events):
                    if event.event_id <= self._seat_event_cursor[seat] or event.type == "trick_card_played":
                        break
                    if (
                        event.type == "trick_movie_probe_timeout" and event.visibility == seat
                        and event.data.get("match_id") == snap.game.match_id
                        and event.data.get("round_number") == snap.game.round_number
                        and event.data.get("turn_number") == snap.game.turn_number
                    ):
                        probe_fault = event
                        break

            remaining = deadline - time.monotonic()
            if remaining <= 0 or probe_fault is not None:
                wait_ms = round((time.monotonic() - t0) * 1000.0, 2)
                if snap is None:
                    status = "bridge_disconnected"
                    msg = "No state snapshot received from Lua Bridge before wait timeout."
                    projected = None
                elif snap.takeover_control.is_seat_paused(seat):
                    status = "takeover_paused"
                    msg = f"AI takeover is paused by in-game hotkey ({snap.takeover_control.hotkey})."
                    projected = self._project(
                        snap,
                        seat,
                        include_souls=self._should_include_souls(seat, snap),
                    )
                else:
                    status = probe_fault.type if probe_fault else "timeout"
                    msg = (
                        probe_fault.summary if probe_fault
                        else "Wait timed out before your next decision point; call wait_for_turn again."
                    )
                    projected = self._project(
                        snap,
                        seat,
                        include_souls=self._should_include_souls(seat, snap),
                    )
                recent_events = self._collect_unread_events(seat, mark_read=True)
                human_chat = self._collect_unread_chats(seat, mark_read=True)
                out: dict[str, Any] = {
                    "status": status,
                    "seat": seat,
                    "message": msg,
                    "state": projected,
                    "recent_events": recent_events,
                    "human_chat": human_chat,
                    "legal_actions": projected["legal_actions"] if projected else [],
                    "latency_ms": {"wait_ms": wait_ms},
                }
                if projected is not None:
                    out["brief"] = self._format_brief(projected, recent_events, human_chat)
                return out

            async with self._condition:
                try:
                    await asyncio.wait_for(
                        self._condition.wait(), timeout=min(remaining, 0.25)
                    )
                except TimeoutError:
                    pass

    async def say_dialogue(
        self,
        seat: Seat,
        text: str,
        emotion: str | None = None,
        *,
        voice_id: str | None = None,
        wait_next: bool = False,
        wait_timeout_seconds: float | None = None,
        wake_on_chat: bool = False,
        wake_on_async: bool = False,
    ) -> dict[str, Any]:
        """Inject dialogue text (and optional voice) into the in-game dialogue widget."""
        t_start = time.monotonic()
        if self._running:
            await self._scan_state_files()
        if not text or not text.strip():
            return {
                "ok": False,
                "error_code": "INVALID_ARGUMENT",
                "message": "Dialogue text must be non-empty.",
            }
        snap = self._latest_snapshot
        if snap is None or not self.is_bridge_alive:
            return {
                "ok": False,
                "error_code": "BRIDGE_DISCONNECTED",
                "message": "Lua Bridge is not connected.",
            }
        if seat == "goddess" and seat in snap.takeover_control.paused_seats:
            return self._derr("TAKEOVER_PAUSED", "The AI Goddess is disabled in-game.")

        cleaned = text.strip()
        resolved_voice = (
            self._resolve_goddess_voice(
                snap,
                voice_id=voice_id,
                dialogue=cleaned,
                action="say_dialogue",
            )
            if seat == "goddess"
            else None
        )
        params: dict[str, Any] = {"text": cleaned, "emotion": emotion}
        if resolved_voice is not None:
            params["voice_id"] = resolved_voice["voice_id"]
            params["voice_asset_path"] = resolved_voice["voice_asset_path"]

        in_shuffle = (
            seat == "goddess"
            and snap.goddess_optional_window is not None
            and snap.goddess_optional_window.open
        )
        if in_shuffle and wait_next:
            params["close_shuffle_window"] = True
        if self.match_logger.enabled:
            self.match_logger.record_command_dialogue(
                seat=seat,
                action="say_dialogue",
                text=cleaned,
                voice_id=resolved_voice["voice_id"] if resolved_voice else None,
                snap=snap,
                in_shuffle_window=in_shuffle,
            )

        ack = await self._dispatch_command(
            seat=seat,
            action="say_dialogue",
            decision_id=None,
            params=params,
            dialogue=DialoguePayload(
                text=cleaned,
                emotion=emotion,
                voice_id=resolved_voice["voice_id"] if resolved_voice else None,
                voice_asset_path=(
                    resolved_voice["voice_asset_path"] if resolved_voice else None
                ),
            ),
            await_ack=True,
        )
        ack_ms = round((time.monotonic() - t_start) * 1000.0, 2)
        res = self._format_ack_result(ack, dialogue_sent=True)
        if res.get("ok"):
            self._push_synthetic_dialogue(
                seat=seat,
                action="say_dialogue",
                text=cleaned,
                in_shuffle_window=in_shuffle,
            )
        if resolved_voice is not None:
            res["voice"] = resolved_voice
        res["latency_ms"] = {"ack_ms": ack_ms, "wait_ms": 0.0, "total_ms": ack_ms}

        if res.get("ok") and wait_next:
            # Dismiss any open shuffle window so Goddess advances cleanly to goddess_turn
            if (
                seat == "goddess"
                and snap.goddess_optional_window is not None
                and snap.goddess_optional_window.open
            ):
                self._goddess_dismissed_windows.add(snap.goddess_optional_window.window_id)
            t_wait = time.monotonic()
            next_turn = await self.wait_for_turn(
                seat,
                timeout_seconds=wait_timeout_seconds,
                wake_on_chat=wake_on_chat,
                wake_on_async=wake_on_async,
            )
            wait_ms = round((time.monotonic() - t_wait) * 1000.0, 2)
            total_ms = round((time.monotonic() - t_start) * 1000.0, 2)
            res["latency_ms"] = {
                "ack_ms": ack_ms,
                "wait_ms": wait_ms,
                "total_ms": total_ms,
            }
            res["next_turn"] = next_turn
        return res

    async def pass_window(
        self,
        seat: Seat,
        *,
        wait_next: bool = True,
        wait_timeout_seconds: float | None = None,
        wake_on_chat: bool = False,
        wake_on_async: bool = False,
    ) -> dict[str, Any]:
        """Close the post-shuffle Goddess perception window so the turn proceeds into player_turn."""
        t_start = time.monotonic()
        if self._running:
            await self._scan_state_files()
        self._mark_seat_engaged(seat)
        snap = self._latest_snapshot
        if seat == "goddess" and snap is not None and seat in snap.takeover_control.paused_seats:
            return self._derr("TAKEOVER_PAUSED", "The AI Goddess is disabled in-game.")
        dismissed_id: str | None = None
        ack_ms = 0.0
        if (
            seat == "goddess"
            and snap is not None
            and snap.goddess_optional_window is not None
            and snap.goddess_optional_window.open
        ):
            dismissed_id = snap.goddess_optional_window.window_id
            self._goddess_dismissed_windows.add(dismissed_id)
            if self.is_bridge_alive:
                await self._dispatch_command(
                    seat="goddess",
                    action="pass_window",
                    decision_id=dismissed_id,
                    params={},
                    dialogue=None,
                    await_ack=True,
                )
                ack_ms = round((time.monotonic() - t_start) * 1000.0, 2)

        res: dict[str, Any] = {
            "ok": True,
            "dismissed_window_id": dismissed_id,
            "message": "Post-shuffle perception window closed.",
        }
        if wait_next:
            t_wait = time.monotonic()
            next_turn = await self.wait_for_turn(
                seat,
                timeout_seconds=wait_timeout_seconds,
                exclude_decision_id=dismissed_id,
                wake_on_chat=wake_on_chat,
                wake_on_async=wake_on_async,
            )
            wait_ms = round((time.monotonic() - t_wait) * 1000.0, 2)
            res["latency_ms"] = {
                "ack_ms": ack_ms,
                "wait_ms": wait_ms,
                "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
            }
            res["next_turn"] = next_turn
        return res

    async def peek_glasses(
        self,
        *,
        dialogue: str | None = None,
        voice_id: str | None = None,
        wait_next: bool = False,
        wait_timeout_seconds: float | None = None,
        wake_on_chat: bool = False,
        wake_on_async: bool = False,
    ) -> dict[str, Any]:
        """Hell Mode (Balanced Single-Peek): Goddess voluntarily perceives base drinks ONCE per turn.

        Strictly allowed ONLY during `goddess_shuffle_window` (right after shuffle, before
        the player plays any trick cards). NOT allowed during `goddess_turn` or more than once
        per turn. Returns base drinks ONLY (never player-applied modifiers / effective_abv)
        and immediately triggers public `goddess_peeked` notification.
        """
        t_start = time.monotonic()
        if self._running:
            await self._scan_state_files()
        if not self.goddess_can_peek:
            return {
                "ok": False,
                "error_code": "PEEK_DISABLED",
                "message": "Goddess peek is disabled (enable [goddess].can_peek = true or --hell).",
            }

        snap = self._latest_snapshot
        if snap is None or not self.is_bridge_alive:
            return {
                "ok": False,
                "error_code": "BRIDGE_DISCONNECTED",
                "message": "Lua Bridge is not connected; no live game state available.",
            }

        if not self.is_seat_claimed("goddess"):
            return {
                "ok": False,
                "error_code": "SEAT_NOT_CLAIMED",
                "message": "Seat 'goddess' is currently released; reconnect to take over.",
            }

        self._mark_seat_engaged("goddess")

        if snap.takeover_control.is_seat_paused("goddess"):
            return {
                "ok": False,
                "error_code": "TAKEOVER_PAUSED",
                "message": (
                    f"Takeover is currently paused via in-game hotkey "
                    f"({snap.takeover_control.hotkey})."
                ),
            }

        blocked_reason = self._peek_blocked_reason(snap)
        if blocked_reason is not None:
            return {
                "ok": False,
                "error_code": "PEEK_DISABLED_ON_RULE_TURN",
                "reason": blocked_reason,
                "message": (
                    f"Goddess peek is disabled on this turn ({blocked_reason})."
                ),
            }

        # Strictly forbid peek during goddess_turn (only allowed post-shuffle before player acts!)
        if snap.game.in_match and snap.game.phase == "goddess_turn":
            return {
                "ok": False,
                "error_code": "PEEK_NOT_ALLOWED_IN_PHASE",
                "message": (
                    "Goddess can only peek once right after shuffle before the player plays any cards "
                    "(not during goddess_turn)."
                ),
            }

        # Require open post-shuffle perception window
        if not (
            snap.game.in_match
            and snap.goddess_optional_window is not None
            and snap.goddess_optional_window.open
        ):
            return {
                "ok": False,
                "error_code": "WINDOW_CLOSED",
                "message": "Post-shuffle peek window is closed (only open right after shuffle before player acts).",
            }

        # Strictly enforce at most ONE peek per turn
        if snap.table.goddess_peeked_this_turn.shuffle:
            return {
                "ok": False,
                "error_code": "ALREADY_PEEKED_THIS_TURN",
                "message": "Goddess has already peeked once this turn.",
            }

        window = "shuffle"
        target_decision_id = snap.goddess_optional_window.window_id

        cleaned_dialogue = dialogue.strip() if dialogue and dialogue.strip() else None
        resolved_voice = self._resolve_goddess_voice(
            snap,
            voice_id=voice_id,
            dialogue=cleaned_dialogue,
            action="peek",
        )
        params: dict[str, Any] = {"window": window}
        if wait_next:
            params["close_shuffle_window"] = True
        if resolved_voice is not None:
            params["voice_id"] = resolved_voice["voice_id"]
            params["voice_asset_path"] = resolved_voice["voice_asset_path"]

        dialogue_payload = (
            DialoguePayload(
                text=cleaned_dialogue,
                voice_id=resolved_voice["voice_id"] if resolved_voice else None,
                voice_asset_path=(
                    resolved_voice["voice_asset_path"] if resolved_voice else None
                ),
            )
            if cleaned_dialogue
            else None
        )

        if cleaned_dialogue and self.match_logger.enabled:
            self.match_logger.record_command_dialogue(
                seat="goddess",
                action="peek",
                text=cleaned_dialogue,
                voice_id=resolved_voice["voice_id"] if resolved_voice else None,
                snap=snap,
                in_shuffle_window=(window == "shuffle"),
            )

        ack = await self._dispatch_command(
            seat="goddess",
            action="peek",
            decision_id=target_decision_id,
            params=params,
            dialogue=dialogue_payload,
            await_ack=True,
        )
        ack_ms = round((time.monotonic() - t_start) * 1000.0, 2)
        result = self._format_ack_result(
            ack,
            decision_id=target_decision_id,
            dialogue_sent=dialogue_payload is not None,
        )
        result["window"] = window
        if resolved_voice is not None:
            result["voice"] = resolved_voice
        result["latency_ms"] = {"ack_ms": ack_ms, "wait_ms": 0.0, "total_ms": ack_ms}

        if not result.get("ok"):
            return result

        if cleaned_dialogue:
            self._push_synthetic_dialogue(
                seat="goddess",
                action="peek",
                text=cleaned_dialogue,
                in_shuffle_window=(window == "shuffle"),
            )

        # Refresh from latest snapshot (which carried the ACK & updated peek flags)
        latest = self._latest_snapshot or snap
        vctx = "shuffle" if window == "shuffle" else "select_glass"
        projected = self._project(
            latest,
            "goddess",
            include_souls=False,
            voice_context=vctx,
        )
        # Return base drinks ONLY for unconsumed glasses (strictly zero modifiers/effective_abv)
        peeked_glasses = [
            {
                "index": g["index"],
                **({"position": g["position"]} if "position" in g else {}),
                "drink_id": g.get("drink_id"),
                "drink_name": g.get("drink_name"),
                "abv_default": g.get("abv_default"),
                "tp": g.get("tp"),
            }
            for g in projected["glasses"]
            if not g.get("consumed") and g.get("known")
        ]
        # Fallback to shuffle_peek_memory when wait_next=True closed the shuffle window before state_reader emitted
        mem = projected["goddess"].get("shuffle_peek_memory")
        if not peeked_glasses and isinstance(mem, dict) and isinstance(mem.get("glasses"), list):
            peeked_glasses = [
                {
                    "index": g.get("index"),
                    **({"position": g["position"]} if "position" in g else {}),
                    "drink_id": g.get("drink_id"),
                    "drink_name": g.get("drink_name"),
                    "abv_default": g.get("abv_default"),
                    "tp": g.get("tp"),
                }
                for g in mem["glasses"]
                if isinstance(g, dict)
            ]
        result["peeked_glasses"] = peeked_glasses
        if mem is not None:
            result["shuffle_peek_memory"] = mem
        result["state"] = projected

        if wait_next:
            self._goddess_dismissed_windows.add(target_decision_id)
            t_wait = time.monotonic()
            next_turn = await self.wait_for_turn(
                "goddess",
                timeout_seconds=wait_timeout_seconds,
                exclude_decision_id=target_decision_id,
                wake_on_chat=wake_on_chat,
                wake_on_async=wake_on_async,
            )
            wait_ms = round((time.monotonic() - t_wait) * 1000.0, 2)
            result["latency_ms"] = {
                "ack_ms": ack_ms,
                "wait_ms": wait_ms,
                "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
            }
            result["next_turn"] = next_turn

        return result

    # --- v1.2 Directive System: shared validation (Lua re-validates and stays authoritative) ---

    @staticmethod
    def _derr(code: str, message: str, **extra: Any) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "error_code": code, "message": message}
        out.update(extra)
        return out

    @staticmethod
    def _glass_position(snap: RawStateSnapshot, glass_index: int) -> str | None:
        for g in snap.table.glasses:
            if g.index == glass_index:
                return g.position
        return None

    def _validate_turn_directive(
        self, snap: RawStateSnapshot, seat: Seat, action: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Fast-fail checks of in-turn v1.2 actions against the `directives` snapshot block."""
        d = snap.directives
        hyp = d.hypnosis
        if action in self._TURN_DIRECTIVE_ACTIONS:
            if not self.directives_enabled:
                return self._derr(
                    "DIRECTIVES_DISABLED",
                    "The directive system is disabled in the server config ([directives].enabled).",
                )
            if not d.enabled or not hyp.enabled:
                return self._derr(
                    "DIRECTIVES_DISABLED",
                    "The Hypnosis card requires an active AI Goddess in Chaos or Hell mode.",
                )

        if action == "play_hypnosis":
            if snap.game.phase != "player_turn":
                return self._derr(
                    "HYPNOSIS_NOT_PLAYABLE",
                    f"非出牌阶段：催眠卡只能在 player_turn 打出（当前 {snap.game.phase}）。",
                )
            if hyp.pending_effect_choice:
                return self._derr(
                    "HYPNOSIS_NOT_PLAYABLE",
                    "催眠已成功，先用 choose_hypnosis_effect 选择效果。",
                )
            if not hyp.mod_hand and hyp.mod_hand_count <= 0:
                return self._derr("HYPNOSIS_NOT_PLAYABLE", "没卡：你手里没有催眠卡。")
            card = hyp.mod_hand[0] if hyp.mod_hand else None
            if card is not None and not card.playable:
                return self._derr(
                    "HYPNOSIS_NOT_PLAYABLE",
                    card.unplayable_reason or "催眠卡现在不能打出。",
                )
            return None

        if action == "choose_hypnosis_effect":
            if snap.game.phase != "player_turn":
                return self._derr("WRONG_PHASE", "Choose the Hypnosis effect during player_turn.")
            if not hyp.pending_effect_choice:
                return self._derr(
                    "HYPNOSIS_NO_PENDING_CHOICE",
                    "No successful Hypnosis roll is waiting for an effect choice.",
                )
            effect = str(params.get("effect") or "")
            if effect not in HYPNOSIS_EFFECTS or (
                hyp.available_effects and effect not in hyp.available_effects
            ):
                return self._derr(
                    "EFFECT_NOT_ALLOWED",
                    f"Effect '{effect}' is not available now; available_effects="
                    f"{list(hyp.available_effects)}.",
                )
            if effect == "kiss_sync" and hyp.kiss_sync_used:
                return self._derr("EFFECT_NOT_ALLOWED", "吻我！每局只能生效 1 次，已经用过了。")
            if effect == "force_glass":
                pos = params.get("target_position")
                open_positions = {
                    g.position for g in snap.table.glasses if not g.consumed and g.position
                }
                if open_positions and pos not in open_positions:
                    return self._derr(
                        "EFFECT_NOT_ALLOWED",
                        f"target_position '{pos}' is not an untouched glass on this table "
                        f"(valid: {sorted(open_positions)}).",
                    )
            return None

        if action == "play_trick_card" and seat == "player":
            idx = params.get("card_index")
            card = next((c for c in snap.player.hand if c.index == idx), None)
            if card is not None and card.id == HYPNOSIS_CARD_ID:
                return self._derr("INVALID_CARD_INDEX", "Use play_hypnosis to play this card.")
            if card is not None and card.id in d.conflicting_native_cards:
                return self._derr(
                    "EFFECT_NOT_ALLOWED",
                    f"'{card.name}' conflicts with the active hypnosis effect this deal.",
                )
            return None

        if action == "select_glass" and seat == "goddess":
            allowed = d.goddess_allowed_positions
            idx = params.get("glass_index")
            if allowed and isinstance(idx, int):
                pos = self._glass_position(snap, idx)
                if pos is not None and pos not in allowed:
                    return self._derr(
                        "DIRECTIVE_VIOLATION",
                        f"You must pick one of {list(allowed)} this time (glass #{idx} is {pos}).",
                    )
            return None
        return None

    # --- v1.2 Directive System: async (turn-independent) actions ---

    _ASYNC_DIRECTIVE_ACTIONS: dict[str, Seat] = {
        "offer_deal": "player",
        "respond_deal_counter": "player",
        "respond_deal": "goddess",
    }

    def _directive_precheck(
        self, seat: Seat, *, require_enabled: bool = True
    ) -> tuple[RawStateSnapshot | None, dict[str, Any] | None]:
        """Shared gate for async directive actions: bridge alive, seat claimed, in_match, enabled.

        Deliberately does NOT check `active_seat == seat` (async like say_dialogue / peek).
        """
        snap = self._latest_snapshot
        if snap is None or not self.is_bridge_alive:
            return None, self._derr(
                "BRIDGE_DISCONNECTED", "Lua Bridge is not connected; no live game state available."
            )
        if not self.is_seat_claimed(seat):
            return None, self._derr(
                "SEAT_NOT_CLAIMED", f"Seat '{seat}' is currently released; reconnect to take over."
            )
        self._mark_seat_engaged(seat)
        if require_enabled and (not self.directives_enabled or not snap.directives.enabled):
            where = "server config [directives].enabled" if not self.directives_enabled else "game"
            return None, self._derr(
                "DIRECTIVES_DISABLED",
                f"The directive system is disabled ({where}). It is available with an active AI "
                "Goddess in Chaos or Hell mode, in story and Pure Battle.",
            )
        if not snap.game.in_match:
            return None, self._derr("WRONG_PHASE", "No match is in progress.")
        if snap.takeover_control.is_seat_paused(seat):
            return None, self._derr(
                "TAKEOVER_PAUSED",
                f"Takeover is currently paused via in-game hotkey ({snap.takeover_control.hotkey}).",
            )
        return snap, None

    def _validate_async_directive(
        self,
        snap: RawStateSnapshot,
        seat: Seat,
        action: str,
        params: dict[str, Any],
    ) -> dict[str, Any] | None:
        d = snap.directives
        if action == "offer_deal":
            if not d.goddess_is_mcp:
                return self._derr("DEAL_NOT_ALLOWED", "她现在听不懂讨价还价（女神不是 MCP 智能体）。")
            no_peek = params.get("deal_kind") == "no_peek"
            phase = "player_choose_drinks" if no_peek else "player_turn"
            if snap.game.phase != phase:
                return self._derr("WRONG_PHASE", f"This offer requires {phase}.")
            if no_peek and (d.mode != "hell" or self._peek_blocked_reason(snap)):
                return self._derr("DEAL_NOT_ALLOWED", "本桌不能偷看，无需交易。")
            price = int(params.get("price") or 0)
            entry = next(
                (e for e in snap.legal_actions.player if e.get("tool") == "offer_deal"), None
            )
            min_price = entry.get("min_price") if entry is not None else None
            if isinstance(min_price, int) and price < min_price:
                return self._derr("INVALID_PRICE", f"price must be >= {min_price} coins.")
            if price > snap.player.coins:
                return self._derr(
                    "INSUFFICIENT_COINS",
                    f"price {price} exceeds your coins ({snap.player.coins}).",
                )
            if d.pending_deal is not None:
                return self._derr("DEAL_NOT_ALLOWED", "Another deal is still pending.")
            if d.deals_this_deal >= DEAL_MAX_OFFERS_PER_DEAL:
                return self._derr("DEAL_NOT_ALLOWED", "You already offered a deal on this table.")
            if d.deals_accepted_this_match >= DEAL_MAX_ACCEPTED_PER_MATCH:
                return self._derr(
                    "DEAL_NOT_ALLOWED",
                    f"At most {DEAL_MAX_ACCEPTED_PER_MATCH} deals can be accepted per match.",
                )
            if params.get("deal_kind") == "dare":
                dare = d.dare
                eff = d.hypnosis.active_effect
                if not dare.enabled:
                    return self._derr("DARE_NOT_ALLOWED", "「这杯我敢留」 needs Hell Mode (peek).")
                if dare.uses_remaining <= 0:
                    return self._derr("DARE_NOT_ALLOWED", "她当前阶段的普通敢留已经用掉了。")
                if dare.status != "none":
                    return self._derr("DARE_NOT_ALLOWED", "她这桌已经推过杯了。")
                if eff is not None and eff.effect in ("force_glass", "goddess_first"):
                    return self._derr(
                        "DARE_NOT_ALLOWED", "本桌已生效强制杯位效果，不能再挑衅她推杯。"
                    )
            return None

        deal_id = str(params.get("deal_id") or "")
        pending = self._deal_awaiting(snap, seat)
        if pending is None or pending.deal_id != deal_id:
            current = d.pending_deal.deal_id if d.pending_deal is not None else None
            return self._derr(
                "DEAL_NOT_FOUND",
                f"Deal '{deal_id}' is not waiting for your answer (pending deal: {current}).",
            )
        if action == "respond_deal" and params.get("decision") == "counter":
            if pending.counter_price is not None:
                return self._derr("DEAL_NOT_ALLOWED", "You can counter only once per deal.")
            counter = int(params.get("counter_price") or 0)
            if counter <= pending.price:
                return self._derr(
                    "INVALID_PRICE",
                    f"counter_price must be greater than the offered price ({pending.price}).",
                )
        if action == "respond_deal_counter" and params.get("accept") is True:
            price = pending.counter_price if pending.counter_price is not None else pending.price
            if price > snap.player.coins:
                return self._derr(
                    "INSUFFICIENT_COINS", f"Counter price {price} exceeds your coins ({snap.player.coins})."
                )
        return None

    def _build_dialogue(
        self,
        snap: RawStateSnapshot,
        seat: Seat,
        action: str,
        dialogue: str | None,
        voice_id: str | None,
    ) -> tuple[str | None, DialoguePayload | None, dict[str, str] | None]:
        """Envelope `dialogue` (voice_id / voice_asset_path live in `dialogue`, never in params)."""
        cleaned = dialogue.strip() if dialogue and dialogue.strip() else None
        resolved_voice: dict[str, str] | None = None
        if seat == "goddess" and cleaned:
            resolved_voice = self._resolve_goddess_voice(
                snap, voice_id=voice_id, dialogue=cleaned, action=action
            )
        payload = (
            DialoguePayload(
                text=cleaned,
                voice_id=resolved_voice["voice_id"] if resolved_voice else None,
                voice_asset_path=resolved_voice["voice_asset_path"] if resolved_voice else None,
            )
            if cleaned
            else None
        )
        if cleaned and self.match_logger.enabled:
            self.match_logger.record_command_dialogue(
                seat=seat,
                action=action,
                text=cleaned,
                voice_id=resolved_voice["voice_id"] if resolved_voice else None,
                snap=snap,
                in_shuffle_window=False,
            )
        return cleaned, payload, resolved_voice

    async def submit_directive_action(
        self,
        seat: Seat,
        action: str,
        params: dict[str, Any],
        *,
        dialogue: str | None = None,
        voice_id: str | None = None,
        wait_response: bool = False,
        wait_timeout_seconds: float | None = None,
        wait_next: bool = False,
        wake_on_chat: bool = False,
        wake_on_async: bool = False,
    ) -> dict[str, Any]:
        """Dispatch an async bar-deal command (contract §1) and return the Lua ACK result.

        Not gated by `active_seat == seat` (never returns NOT_YOUR_TURN; does not block the
        player's glass lock). Lua error codes (contract §2) in the ACK are passed through.
        """
        t_start = time.monotonic()
        if self._running:
            await self._scan_state_files()
        expected_seat = self._ASYNC_DIRECTIVE_ACTIONS.get(action)
        if expected_seat is None or expected_seat != seat:
            return self._derr(
                "WRONG_PHASE", f"Action '{action}' is not an async directive action for seat '{seat}'."
            )
        snap, err = self._directive_precheck(seat)
        if err is not None:
            return err
        assert snap is not None
        err = self._validate_async_directive(snap, seat, action, params)
        if err is not None:
            return err

        enriched_params = dict(params)
        cleaned, dialogue_payload, resolved_voice = self._build_dialogue(
            snap, seat, action, dialogue, voice_id
        )
        ack = await self._dispatch_command(
            seat=seat,
            action=action,
            decision_id=None,
            params=enriched_params,
            dialogue=dialogue_payload,
            await_ack=True,
        )
        ack_ms = round((time.monotonic() - t_start) * 1000.0, 2)
        result = self._format_ack_result(ack, dialogue_sent=dialogue_payload is not None)
        result["action"] = action
        if result.get("ok") and cleaned:
            self._push_synthetic_dialogue(seat=seat, action=action, text=cleaned)
        if resolved_voice is not None:
            result["voice"] = resolved_voice
        result["latency_ms"] = {"ack_ms": ack_ms, "wait_ms": 0.0, "total_ms": ack_ms}

        if result.get("ok") and wait_response and action in ("offer_deal", "respond_deal_counter"):
            deal_id = self._resolve_deal_id(action, params, ack)
            if deal_id:
                t_wait = time.monotonic()
                result["deal_outcome"] = await self._wait_deal_settled(
                    deal_id,
                    waiting_states=(
                        DEAL_AWAITING_GODDESS_STATES
                        if action == "offer_deal"
                        else DEAL_AWAITING_PLAYER_STATES
                    ),
                    timeout_seconds=wait_timeout_seconds,
                    default_timeout=(
                        self.config.directives.deal_response_timeout_s
                        if action == "offer_deal"
                        else self.config.directives.deal_counter_timeout_s
                    ),
                )
                result["latency_ms"]["wait_ms"] = round((time.monotonic() - t_wait) * 1000.0, 2)
                result["latency_ms"]["total_ms"] = round(
                    (time.monotonic() - t_start) * 1000.0, 2
                )

        result["directives"] = self._directives_view(seat)

        if result.get("ok") and wait_next:
            t_wait = time.monotonic()
            result["next_turn"] = await self.wait_for_turn(
                seat,
                timeout_seconds=wait_timeout_seconds,
                wake_on_chat=wake_on_chat,
                wake_on_async=wake_on_async,
            )
            result["latency_ms"]["wait_ms"] = round((time.monotonic() - t_wait) * 1000.0, 2)
            result["latency_ms"]["total_ms"] = round((time.monotonic() - t_start) * 1000.0, 2)
        return result

    def _resolve_deal_id(
        self, action: str, params: dict[str, Any], ack: CommandAck | None
    ) -> str | None:
        if action != "offer_deal":
            return str(params.get("deal_id") or "") or None
        data = (ack.data if ack is not None else None) or {}
        deal = data.get("deal") if isinstance(data.get("deal"), dict) else {}
        deal_id = deal.get("deal_id") or data.get("deal_id")
        if deal_id:
            return str(deal_id)
        snap = self._latest_snapshot
        if snap is not None and snap.directives.pending_deal is not None:
            return snap.directives.pending_deal.deal_id or None
        for ev in reversed(self._events):
            if ev.type == "deal_offered" and ev.data.get("deal_id"):
                return str(ev.data["deal_id"])
        return None

    async def _wait_deal_settled(
        self,
        deal_id: str,
        *,
        waiting_states: frozenset[str],
        timeout_seconds: float | None,
        default_timeout: float,
    ) -> dict[str, Any]:
        """Block until deal `deal_id` leaves `waiting_states`; return its resulting state."""
        limit = float(timeout_seconds) if timeout_seconds is not None else default_timeout + 5.0
        deadline = time.monotonic() + max(0.05, limit)
        while True:
            snap = self._latest_snapshot if self.is_bridge_alive else None
            if snap is None:
                return {
                    "deal_id": deal_id,
                    "state": "unknown",
                    "settled": False,
                    "message": "Lua Bridge disconnected while waiting for the deal.",
                }
            pending = snap.directives.pending_deal
            if pending is not None and pending.deal_id == deal_id:
                if pending.state not in waiting_states:
                    awaiting_player = pending.state in DEAL_AWAITING_PLAYER_STATES
                    out = {
                        "deal_id": deal_id,
                        "state": "countered" if awaiting_player else pending.state,
                        "settled": False,
                        "awaiting_player_response": awaiting_player,
                        "deal": pending.model_dump(exclude_none=True),
                    }
                    if awaiting_player:
                        out["next_step"] = (
                            f"The Goddess countered at {pending.counter_price} coins: call "
                            f"respond_deal_counter(deal_id=\"{deal_id}\", accept=true|false)."
                        )
                    return out
            else:
                outcome = self._find_deal_outcome(deal_id)
                if outcome is not None and outcome["event"] in DEAL_SETTLED_EVENT_TYPES:
                    return {
                        "deal_id": deal_id,
                        "state": outcome["event"].removeprefix("deal_"),
                        "settled": True,
                        "event": outcome,
                    }
                if outcome is None and pending is None:
                    # Settled without a visible event yet; give the event a moment to arrive.
                    pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "deal_id": deal_id,
                    "state": pending.state if pending is not None and pending.deal_id == deal_id else "unknown",
                    "settled": False,
                    "message": "Timed out waiting for the deal to settle; check get_state.",
                }
            async with self._condition:
                try:
                    await asyncio.wait_for(self._condition.wait(), timeout=min(remaining, 0.25))
                except TimeoutError:
                    pass

    async def push_glass(
        self,
        glass_index: int,
        *,
        dialogue: str | None = None,
        voice_id: str | None = None,
        wait_next: bool = True,
        wait_timeout_seconds: float | None = None,
        wake_on_chat: bool = False,
        wake_on_async: bool = False,
    ) -> dict[str, Any]:
        """「这杯我敢留」: the Goddess pushes one glass to Darling using a stage or Kiss Sync use.

        Allowed in the post-shuffle `goddess_shuffle_window` after `peek()`, or right after a
        `dare` bar deal was accepted. Async like `peek` (the player's turn keeps running).
        """
        t_start = time.monotonic()
        if self._running:
            await self._scan_state_files()
        if not self.goddess_can_peek:
            return self._derr(
                "DARE_NOT_ALLOWED", "「这杯我敢留」 needs Hell Mode ([goddess].can_peek = true)."
            )
        snap, err = self._directive_precheck("goddess", require_enabled=False)
        if err is not None:
            return err
        assert snap is not None
        d = snap.directives
        dare = d.dare
        if not dare.enabled:
            return self._derr("DARE_NOT_ALLOWED", "「这杯我敢留」 is not enabled in this game.")
        if dare.status != "awaiting_push":
            if dare.uses_remaining + dare.bonus_uses_remaining <= 0:
                return self._derr(
                    "DARE_NOT_ALLOWED", "本阶段已没有可用的「这杯我敢留」次数。"
                )
            if dare.status != "none":
                return self._derr("DARE_NOT_ALLOWED", "这桌你已经推过杯了。")
        eff = d.hypnosis.active_effect
        if eff is not None and eff.effect in ("force_glass", "goddess_first"):
            return self._derr("DARE_NOT_ALLOWED", "本桌已生效强制杯位效果，不能推杯。")
        glass = next((g for g in snap.table.glasses if g.index == glass_index), None)
        if glass is None or glass.consumed:
            valid = [g.index for g in snap.table.glasses if not g.consumed]
            return self._derr(
                "DARE_NOT_ALLOWED", f"glass_index {glass_index} is not an untouched glass (valid: {valid})."
            )
        win = snap.goddess_optional_window
        window_open = win is not None and win.open
        owed = self._dare_owed_via_deal(snap)
        if not owed:
            if not window_open:
                return self._derr(
                    "WRONG_PHASE",
                    "push_glass is only available in the post-shuffle window after peek() "
                    "(or right after a dare deal was accepted).",
                )
            if not snap.table.goddess_peeked_this_turn.shuffle:
                return self._derr("WRONG_PHASE", "Call peek() first, then push_glass.")

        params: dict[str, Any] = {"glass_index": glass_index}
        cleaned, dialogue_payload, resolved_voice = self._build_dialogue(
            snap, "goddess", "push_glass", dialogue, voice_id
        )
        target_decision_id = (
            win.window_id if window_open and win is not None and not owed else None
        )
        if wait_next and target_decision_id is not None:
            params["close_shuffle_window"] = True
        ack = await self._dispatch_command(
            seat="goddess",
            action="push_glass",
            decision_id=target_decision_id,
            params=params,
            dialogue=dialogue_payload,
            await_ack=True,
        )
        ack_ms = round((time.monotonic() - t_start) * 1000.0, 2)
        result = self._format_ack_result(
            ack, decision_id=target_decision_id, dialogue_sent=dialogue_payload is not None
        )
        result["action"] = "push_glass"
        if resolved_voice is not None:
            result["voice"] = resolved_voice
        result["latency_ms"] = {"ack_ms": ack_ms, "wait_ms": 0.0, "total_ms": ack_ms}
        if not result.get("ok"):
            return result
        if cleaned:
            self._push_synthetic_dialogue(
                seat="goddess", action="push_glass", text=cleaned, in_shuffle_window=window_open
            )
        result["position"] = glass.position
        result["directives"] = self._directives_view("goddess")
        if wait_next:
            if target_decision_id is not None:
                self._goddess_dismissed_windows.add(target_decision_id)
            t_wait = time.monotonic()
            result["next_turn"] = await self.wait_for_turn(
                "goddess",
                timeout_seconds=wait_timeout_seconds,
                exclude_decision_id=target_decision_id,
                wake_on_chat=wake_on_chat,
                wake_on_async=wake_on_async,
            )
            result["latency_ms"]["wait_ms"] = round((time.monotonic() - t_wait) * 1000.0, 2)
            result["latency_ms"]["total_ms"] = round((time.monotonic() - t_start) * 1000.0, 2)
        return result

    @staticmethod
    def _validate_discard_cards(
        snap: RawStateSnapshot,
        seat_legal: list[dict[str, Any]],
        params: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Check `discard_cards` against the advertised legal action (exact count, valid indices)."""
        if snap.game.phase != "player_discard":
            return {
                "ok": False,
                "error_code": "ILLEGAL_ACTION_FOR_PHASE",
                "message": (
                    f"discard_cards is only legal in phase 'player_discard' "
                    f"(current phase '{snap.game.phase}')."
                ),
            }
        entry = next((e for e in seat_legal if e.get("tool") == "discard_cards"), None)
        indices = [int(i) for i in params.get("card_indices") or []]
        hand_indices = [c.index for c in snap.player.hand]
        required = None
        valid: list[int] = hand_indices
        if entry is not None:
            if isinstance(entry.get("required_count"), int):
                required = entry["required_count"]
            if isinstance(entry.get("valid_card_indices"), list):
                valid = [int(i) for i in entry["valid_card_indices"]]
        if required is None and snap.player.discard_required > 0:
            required = snap.player.discard_required
        if len(set(indices)) != len(indices):
            return {
                "ok": False,
                "error_code": "DUPLICATE_CARD_INDEX",
                "message": "card_indices must be distinct.",
            }
        bad = [i for i in indices if i not in valid]
        if bad:
            return {
                "ok": False,
                "error_code": "INVALID_CARD_INDEX",
                "message": (
                    f"card index(es) {bad} are not discardable; valid_card_indices={sorted(valid)}."
                ),
            }
        if required is not None and len(indices) != required:
            return {
                "ok": False,
                "error_code": "WRONG_DISCARD_COUNT",
                "message": f"Must discard exactly {required} card(s); got {len(indices)}.",
            }
        return None

    # In-turn v1.2 actions (carry decision_id; validated against the `directives` block instead of
    # the legal_actions tool list, Lua stays authoritative).
    _TURN_DIRECTIVE_ACTIONS: tuple[str, ...] = (
        "play_hypnosis",
        "choose_hypnosis_effect",
    )

    async def submit_action(
        self,
        seat: Seat,
        action: str,
        params: dict[str, Any],
        *,
        dialogue: str | None = None,
        voice_id: str | None = None,
        wait_next: bool = True,
        wait_timeout_seconds: float | None = None,
        wake_on_chat: bool = False,
        wake_on_async: bool = False,
    ) -> dict[str, Any]:
        """Validate turn ownership/timeouts, dispatch action, and optionally wait for next turn."""
        t_start = time.monotonic()
        if self._running:
            await self._scan_state_files()
        snap = self._latest_snapshot
        if snap is None or not self.is_bridge_alive:
            return {
                "ok": False,
                "error_code": "BRIDGE_DISCONNECTED",
                "message": "Lua Bridge is not connected; no live game state available.",
            }

        if not self.is_seat_claimed(seat):
            return {
                "ok": False,
                "error_code": "SEAT_NOT_CLAIMED",
                "message": f"Seat '{seat}' is currently released; reconnect to take over.",
            }

        self._mark_seat_engaged(seat)

        # Check if this seat's turn timed out and fallback_turn was already sent.
        # Since wait_for_turn() and release_seat() clear _last_timeout_notice, any
        # pending notice here means the agent has not yet called wait_for_turn() after
        # its turn expired (even if fast Native AI already wrapped the turn back around).
        timeout_notice = self._last_timeout_notice.get(seat)
        if timeout_notice is not None:
            timed_out_id = timeout_notice["decision_id"]
            self._last_timeout_notice[seat] = None
            return {
                "ok": False,
                "error_code": "TURN_TIMEOUT_FALLBACK",
                "decision_id": timed_out_id,
                "message": (
                    f"Turn '{timed_out_id}' timed out after "
                    f"{timeout_notice['timeout_seconds']}s; fallback_turn was sent to Lua "
                    "so the game did not deadlock. Call wait_for_turn() for your next turn."
                ),
            }

        if snap.takeover_control.is_seat_paused(seat):
            return {
                "ok": False,
                "error_code": "TAKEOVER_PAUSED",
                "message": (
                    f"Takeover is currently paused via in-game hotkey "
                    f"({snap.takeover_control.hotkey})."
                ),
            }

        decision_id = snap.game.decision_id
        if not snap.game.in_match or snap.game.active_seat != seat or decision_id is None:
            return {
                "ok": False,
                "error_code": "NOT_YOUR_TURN",
                "message": (
                    f"It is not '{seat}'s turn (phase={snap.game.phase}, "
                    f"active_seat={snap.game.active_seat}). Call wait_for_turn()."
                ),
            }

        if decision_id in self._timed_out_decisions[seat]:
            return {
                "ok": False,
                "error_code": "TURN_TIMEOUT_FALLBACK",
                "decision_id": decision_id,
                "message": (
                    f"Turn '{decision_id}' already expired and triggered fallback_turn. "
                    "Call wait_for_turn() for your next turn."
                ),
            }

        # v1.2 directive checks (hypnosis card, conflicting native cards, enforced Goddess glass)
        directive_err = self._validate_turn_directive(snap, seat, action, params)
        if directive_err is not None:
            directive_err["decision_id"] = decision_id
            return directive_err

        # Fast-fail validation against advertised legal_actions if present
        seat_legal = (
            snap.legal_actions.player if seat == "player" else snap.legal_actions.goddess
        )
        if seat_legal and action not in self._TURN_DIRECTIVE_ACTIONS:
            allowed_tools = {entry.get("tool") for entry in seat_legal}
            if action not in allowed_tools:
                return {
                    "ok": False,
                    "error_code": "ILLEGAL_ACTION_FOR_PHASE",
                    "decision_id": decision_id,
                    "message": (
                        f"Action '{action}' is not legal in phase '{snap.game.phase}'. "
                        f"Allowed: {sorted(str(t) for t in allowed_tools)}"
                    ),
                }

        if action == "discard_cards":
            discard_err = self._validate_discard_cards(snap, seat_legal, params)
            if discard_err is not None:
                discard_err["decision_id"] = decision_id
                return discard_err

        cleaned_dialogue = dialogue.strip() if dialogue and dialogue.strip() else None
        resolved_voice: dict[str, str] | None = None
        enriched_params = dict(params)
        if seat == "goddess":
            target_rule_id: str | None = None
            if action == "propose_rule":
                rid = enriched_params.get("rule_id")
                ridx = enriched_params.get("rule_index")
                if isinstance(rid, str) and rid:
                    target_rule_id = rid
                elif isinstance(ridx, int):
                    # The MCP client sends only the index. A fresh scan can already
                    # have advanced to a replacement proposal with different indices.
                    options = tuple(rule.id for rule in snap.goddess.rule_proposal_options)
                    if self._last_rule_offer is not None and options != self._last_rule_offer:
                        return self._derr(
                            "STALE_DECISION",
                            "Rule options changed. Refresh the turn before choosing an index.",
                            decision_id=decision_id,
                        )
                    if 0 <= ridx < len(options):
                        target_rule_id = options[ridx]
                        enriched_params["rule_id"] = target_rule_id
                        enriched_params.pop("rule_index")
            resolved_voice = self._resolve_goddess_voice(
                snap,
                voice_id=voice_id,
                dialogue=cleaned_dialogue,
                action=action,
                rule_id=target_rule_id,
            )
            if resolved_voice is not None:
                enriched_params["voice_id"] = resolved_voice["voice_id"]
                enriched_params["voice_asset_path"] = resolved_voice["voice_asset_path"]

        dialogue_payload = (
            DialoguePayload(
                text=cleaned_dialogue,
                voice_id=resolved_voice["voice_id"] if resolved_voice else None,
                voice_asset_path=(
                    resolved_voice["voice_asset_path"] if resolved_voice else None
                ),
            )
            if cleaned_dialogue
            else None
        )

        if cleaned_dialogue and self.match_logger.enabled:
            self.match_logger.record_command_dialogue(
                seat=seat,
                action=action,
                text=cleaned_dialogue,
                voice_id=resolved_voice["voice_id"] if resolved_voice else None,
                snap=snap,
                in_shuffle_window=False,
            )

        is_in_phase_mutation_action = action in (
            "play_trick_card",
            *self._TURN_DIRECTIVE_ACTIONS,
        ) or (
            action == "respond_rule_proposal"
            and str(enriched_params.get("decision", "")).lower() in ("reject", "reroll")
        )
        pre_action_sig = (
            action_mutation_signature(snap)
            if is_in_phase_mutation_action
            else None
        )

        event_cursor_before = self._max_event_id
        ack = await self._dispatch_command(
            seat=seat,
            action=action,
            decision_id=decision_id,
            params=enriched_params,
            dialogue=dialogue_payload,
            await_ack=True,
        )
        ack_ms = round((time.monotonic() - t_start) * 1000.0, 2)
        if ack is not None and ack.status == "ok":
            self._cancel_watchdog(seat)

        result = self._format_ack_result(
            ack,
            decision_id=decision_id,
            dialogue_sent=dialogue_payload is not None,
        )
        if result.get("ok") and cleaned_dialogue:
            self._push_synthetic_dialogue(
                seat=seat,
                action=action,
                text=cleaned_dialogue,
                in_shuffle_window=False,
            )
        if resolved_voice is not None:
            result["voice"] = resolved_voice
        result["latency_ms"] = {"ack_ms": ack_ms, "wait_ms": 0.0, "total_ms": ack_ms}
        if action in self._TURN_DIRECTIVE_ACTIONS and result.get("ok"):
            if action == "play_hypnosis":
                result["hypnosis_result"] = self._hypnosis_result(ack, event_cursor_before)
            result["directives"] = self._directives_view(seat)

        if result.get("ok") and wait_next:
            t_wait = time.monotonic()
            if pre_action_sig is not None:
                # In-phase actions (trick card play, rule reject/reroll) may stay on the
                # same decision_id while mutating hand/glasses/coins/pending_rule_proposal,
                # OR transition to a new decision_id.
                fallback_sec = 0.8 if action == "respond_rule_proposal" else 2.5
                next_turn = await self.wait_for_turn(
                    seat,
                    timeout_seconds=wait_timeout_seconds,
                    require_mutation_from=pre_action_sig,
                    same_decision_fallback_seconds=fallback_sec,
                    wake_on_chat=wake_on_chat,
                    wake_on_async=wake_on_async,
                )
            else:
                next_turn = await self.wait_for_turn(
                    seat,
                    timeout_seconds=wait_timeout_seconds,
                    exclude_decision_id=decision_id,
                    wake_on_chat=wake_on_chat,
                    wake_on_async=wake_on_async,
                )
            wait_ms = round((time.monotonic() - t_wait) * 1000.0, 2)
            total_ms = round((time.monotonic() - t_start) * 1000.0, 2)
            result["latency_ms"] = {
                "ack_ms": ack_ms,
                "wait_ms": wait_ms,
                "total_ms": total_ms,
            }
            result["next_turn"] = next_turn

        return result

    async def _dispatch_command(
        self,
        *,
        seat: Seat,
        action: str,
        decision_id: str | None,
        params: dict[str, Any],
        dialogue: DialoguePayload | None,
        await_ack: bool,
    ) -> CommandAck | None:
        async with self._cmd_lock[seat]:
            seq = self._cmd_seq[seat] + 1
            cmd_id = f"cmd_{self.server_session_id}_{seat}_{seq}"
            env = CommandEnvelope(
                protocol_version=PROTOCOL_VERSION,
                cmd_id=cmd_id,
                server_session_id=self.server_session_id,
                seat=seat,
                seq=seq,
                sent_at=time.time(),
                decision_id=decision_id,
                action=action,
                params=params,
                dialogue=dialogue,
            )
            cmd_path = (
                self.ipc_dir
                / f"cmd_{self.server_session_id}_{seat}_{seq:08d}.json"
            )
            _atomic_write_json(cmd_path, env.model_dump())
            # Commit the sequence and register the ACK before the poll task can run.
            self._cmd_seq[seat] = seq
            fut: asyncio.Future[CommandAck] | None = None
            if await_ack:
                loop = asyncio.get_running_loop()
                fut = loop.create_future()
                self._pending_acks[cmd_id] = fut
                self._pending_cmd_paths[cmd_id] = cmd_path

            # Update latest_cmd_seq hint in control.json
            try:
                self._write_control_file()
            except OSError:
                pass

        if not await_ack or fut is None:
            return None

        try:
            return await asyncio.wait_for(
                fut, timeout=self.config.ipc.command_ack_timeout_seconds
            )
        except TimeoutError:
            self._pending_acks.pop(cmd_id, None)
            self._pending_cmd_paths.pop(cmd_id, None)
            return CommandAck(
                cmd_id=cmd_id,
                seat=seat,
                seq=seq,
                status="error",
                error_code="COMMAND_ACK_TIMEOUT",
                message=(
                    f"Lua Bridge did not acknowledge command '{cmd_id}' within "
                    f"{self.config.ipc.command_ack_timeout_seconds}s."
                ),
            )

    @staticmethod
    def _format_ack_result(
        ack: CommandAck | None,
        *,
        decision_id: str | None = None,
        dialogue_sent: bool = False,
    ) -> dict[str, Any]:
        if ack is None:
            return {
                "ok": True,
                "decision_id": decision_id,
                "dialogue_sent": dialogue_sent,
            }
        if ack.status == "ok":
            out: dict[str, Any] = {
                "ok": True,
                "cmd_id": ack.cmd_id,
                "decision_id": decision_id,
                "message": ack.message or "Command executed.",
                "dialogue_sent": dialogue_sent,
            }
        else:
            out = {
                "ok": False,
                "cmd_id": ack.cmd_id,
                "decision_id": decision_id,
                "error_code": ack.error_code or "COMMAND_FAILED",
                "message": ack.message or "Command rejected by Lua Bridge.",
                "dialogue_sent": False,
            }
        if ack.data:
            # v1.2: structured ACK payload (directive preview / created directive / deal / roll)
            out["data"] = dict(ack.data)
        return out
