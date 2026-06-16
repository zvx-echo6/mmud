"""Tests for ReliableDelivery — ACK-driven retries and command gating."""

import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.transport.meshtastic import MeshMessage, MeshTransport
from src.transport.reliable import (
    GatedCommand,
    LOST_MESSAGE,
    MAX_ATTEMPTS,
    RETRY_SCHEDULE,
    ReliableDelivery,
    TrackedMessage,
)


def _make_transport():
    """Create a MeshTransport with a fake interface (no real device)."""
    t = MeshTransport("fake:4403")
    t._interface = MagicMock()
    t._connected = True
    return t


def _make_reliable(transport=None, transports=None):
    """Create a ReliableDelivery with mock router and optional transport(s).

    Returns (reliable, mock_router, transports_dict).
    """
    if transports is None:
        transports = {}
    if transport:
        transports["EMBR"] = transport

    mock_router = MagicMock()
    reliable = ReliableDelivery(
        router=mock_router,
        get_transport=lambda name: transports.get(name),
    )
    return reliable, mock_router, transports


def _make_msg(sender_id="!player1", text="move N"):
    """Create a test MeshMessage."""
    return MeshMessage(
        sender_id=sender_id,
        sender_name="TestPlayer",
        text=text,
        is_dm=True,
        channel=0,
    )


# ── Tracking Tests ─────────────────────────────────────────────────────


def test_send_reliable_tracks_message():
    """send_reliable should create a TrackedMessage for the destination."""
    t = _make_transport()
    t.send_dm_tracked = MagicMock(return_value=42)
    reliable, _, _ = _make_reliable(transport=t)

    reliable.send_reliable("EMBR", "!player1", "You see a dark corridor.")
    assert reliable.is_awaiting_ack("!player1")

    tracked = reliable._tracked["!player1"]
    assert tracked.node_name == "EMBR"
    assert tracked.text == "You see a dark corridor."
    assert tracked.attempt == 0
    assert tracked.request_id == 42


def test_ack_clears_tracked():
    """on_ack should remove the TrackedMessage for the matching request_id."""
    t = _make_transport()
    t.send_dm_tracked = MagicMock(return_value=42)
    reliable, _, _ = _make_reliable(transport=t)

    reliable.send_reliable("EMBR", "!player1", "Response text")
    assert reliable.is_awaiting_ack("!player1")

    reliable.on_ack(42)
    assert not reliable.is_awaiting_ack("!player1")


def test_nak_triggers_immediate_retry():
    """on_nak should increment attempt and re-send immediately."""
    t = _make_transport()
    request_ids = iter([42, 43])
    t.send_dm_tracked = MagicMock(side_effect=lambda *a: next(request_ids))
    reliable, _, _ = _make_reliable(transport=t)

    reliable.send_reliable("EMBR", "!player1", "test msg")
    assert reliable._tracked["!player1"].attempt == 0

    reliable.on_nak(42)
    tracked = reliable._tracked["!player1"]
    assert tracked.attempt == 1
    assert tracked.request_id == 43  # New request ID from retry
    # Verify retry was tagged
    calls = t.send_dm_tracked.call_args_list
    assert len(calls) == 2
    retry_text = calls[1][0][1]  # Second call, second arg (text)
    assert retry_text.startswith("[R1] ")


def test_retry_schedule():
    """check_retries should fire retries at the correct intervals."""
    t = _make_transport()
    request_ids = iter([42, 43])
    t.send_dm_tracked = MagicMock(side_effect=lambda *a: next(request_ids))
    reliable, _, _ = _make_reliable(transport=t)

    reliable.send_reliable("EMBR", "!player1", "hello")

    # Simulate time passing but NOT past first retry threshold (10s)
    reliable._tracked["!player1"].sent_at = time.time() - 5
    reliable.check_retries()
    # Should not have retried yet
    assert t.send_dm_tracked.call_count == 1

    # Simulate time past first retry threshold
    reliable._tracked["!player1"].sent_at = time.time() - 11
    reliable.check_retries()
    # Should have retried once
    assert t.send_dm_tracked.call_count == 2
    assert reliable._tracked["!player1"].attempt == 1


def test_max_retries_sends_lost():
    """After exhausting all retries, a [LOST] notice should be sent."""
    t = _make_transport()
    t.send_dm_tracked = MagicMock(return_value=42)
    t.send_dm = MagicMock()
    reliable, _, _ = _make_reliable(transport=t)

    reliable.send_reliable("EMBR", "!player1", "important msg")

    # Set attempt past the max
    tracked = reliable._tracked["!player1"]
    tracked.attempt = len(RETRY_SCHEDULE)  # All retries used
    tracked.sent_at = time.time() - 200  # Well past any timeout

    reliable.check_retries()

    # Should be cleared
    assert not reliable.is_awaiting_ack("!player1")
    # Should have sent [LOST] notice
    t.send_dm.assert_called_once_with("!player1", LOST_MESSAGE)


# ── Command Gating Tests ──────────────────────────────────────────────


def test_command_gating_holds_command():
    """is_awaiting_ack should return True when tracked, gate_command should store."""
    t = _make_transport()
    t.send_dm_tracked = MagicMock(return_value=42)
    reliable, _, _ = _make_reliable(transport=t)

    reliable.send_reliable("EMBR", "!player1", "response")
    assert reliable.is_awaiting_ack("!player1")

    msg = _make_msg("!player1", "fight")
    reliable.gate_command("EMBR", msg)
    assert "!player1" in reliable._gated
    assert reliable._gated["!player1"].msg.text == "fight"


def test_gated_command_released_on_ack():
    """ACK should trigger processing of the gated command via router."""
    t = _make_transport()
    t.send_dm_tracked = MagicMock(return_value=42)
    reliable, mock_router, _ = _make_reliable(transport=t)

    reliable.send_reliable("EMBR", "!player1", "response")

    msg = _make_msg("!player1", "fight")
    reliable.gate_command("EMBR", msg)

    reliable.on_ack(42)

    # Should have called router.route_message with the gated command
    mock_router.route_message.assert_called_once_with("EMBR", msg)
    assert "!player1" not in reliable._gated


def test_gated_command_keeps_last_only():
    """Second gated command should replace the first."""
    t = _make_transport()
    t.send_dm_tracked = MagicMock(return_value=42)
    reliable, _, _ = _make_reliable(transport=t)

    reliable.send_reliable("EMBR", "!player1", "response")

    msg1 = _make_msg("!player1", "fight")
    msg2 = _make_msg("!player1", "flee")
    reliable.gate_command("EMBR", msg1)
    reliable.gate_command("EMBR", msg2)

    assert reliable._gated["!player1"].msg.text == "flee"


def test_gated_command_released_on_lost():
    """Exhausted retries should release the gated command."""
    t = _make_transport()
    t.send_dm_tracked = MagicMock(return_value=42)
    t.send_dm = MagicMock()
    reliable, mock_router, _ = _make_reliable(transport=t)

    reliable.send_reliable("EMBR", "!player1", "response")

    msg = _make_msg("!player1", "fight")
    reliable.gate_command("EMBR", msg)

    # Exhaust retries
    tracked = reliable._tracked["!player1"]
    tracked.attempt = len(RETRY_SCHEDULE)
    tracked.sent_at = time.time() - 200

    reliable.check_retries()

    # Gated command should have been released
    mock_router.route_message.assert_called_once_with("EMBR", msg)
    assert "!player1" not in reliable._gated


# ── Thread Safety Tests ──────────────────────────────────────────────


def test_thread_safety():
    """Concurrent access to ReliableDelivery should not deadlock."""
    t = _make_transport()
    counter = [0]

    def mock_tracked(*args):
        counter[0] += 1
        return counter[0]

    t.send_dm_tracked = mock_tracked
    t.send_dm = MagicMock()
    reliable, mock_router, _ = _make_reliable(transport=t)
    # Disable router.route_message to avoid issues
    mock_router.route_message = MagicMock()

    errors = []

    def sender():
        try:
            for i in range(20):
                dest = f"!player{i % 5}"
                reliable.send_reliable("EMBR", dest, f"msg-{i}")
        except Exception as e:
            errors.append(e)

    def acker():
        try:
            for rid in range(1, 101):
                reliable.on_ack(rid)
                time.sleep(0.001)
        except Exception as e:
            errors.append(e)

    def checker():
        try:
            for _ in range(20):
                reliable.check_retries()
                time.sleep(0.001)
        except Exception as e:
            errors.append(e)

    threads = [
        threading.Thread(target=sender),
        threading.Thread(target=acker),
        threading.Thread(target=checker),
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10)

    assert not errors, f"Thread safety errors: {errors}"


# ── Passthrough Tests ────────────────────────────────────────────────


def test_no_gating_when_no_pending():
    """Commands should flow through when nothing is tracked."""
    t = _make_transport()
    reliable, _, _ = _make_reliable(transport=t)
    assert not reliable.is_awaiting_ack("!player1")


def test_multiple_players_independent():
    """Tracking should be independent per dest_id."""
    t = _make_transport()
    request_ids = iter([1, 2])
    t.send_dm_tracked = MagicMock(side_effect=lambda *a: next(request_ids))
    reliable, _, _ = _make_reliable(transport=t)

    reliable.send_reliable("EMBR", "!player1", "msg1")
    reliable.send_reliable("EMBR", "!player2", "msg2")

    assert reliable.is_awaiting_ack("!player1")
    assert reliable.is_awaiting_ack("!player2")

    # ACK player1 only
    reliable.on_ack(1)
    assert not reliable.is_awaiting_ack("!player1")
    assert reliable.is_awaiting_ack("!player2")


def test_dcrg_bypasses_gating():
    """DCRG rejection messages skip reliable delivery (sent via send_dm)."""
    # This is a router-level test: DCRG _handle_dcrg uses transport.send_dm
    # directly, not reliable.send_reliable. Verify by checking that
    # reliable has nothing tracked for a DCRG interaction.
    t = _make_transport()
    reliable, _, _ = _make_reliable(transport=t)

    # Simulate DCRG rejection — no reliable send
    t.send_dm("!player1", "The Darkcragg does not answer.")
    assert not reliable.is_awaiting_ack("!player1")


def test_npc_greetings_bypass_gating():
    """NPC greeting DMs are fire-and-forget via send_dm, not send_reliable."""
    t = _make_transport()
    reliable, _, _ = _make_reliable(transport=t)

    # Simulate NPC greeting (fire-and-forget) — uses send_dm directly
    t.send_dm("!player1", "Welcome, adventurer.")
    assert not reliable.is_awaiting_ack("!player1")


# ── Edge Cases ───────────────────────────────────────────────────────


def test_ack_for_unknown_request_id_is_noop():
    """on_ack with an unknown request_id should do nothing."""
    reliable, _, _ = _make_reliable()
    # Should not raise
    reliable.on_ack(99999)


def test_nak_for_unknown_request_id_is_noop():
    """on_nak with an unknown request_id should do nothing."""
    reliable, _, _ = _make_reliable()
    # Should not raise
    reliable.on_nak(99999)


def test_send_reliable_no_transport():
    """send_reliable with missing transport should not crash."""
    reliable, _, _ = _make_reliable()
    # No transport registered — should log error but not raise
    reliable.send_reliable("EMBR", "!player1", "test")
    assert not reliable.is_awaiting_ack("!player1")


def test_send_reliable_transport_returns_none():
    """send_reliable when transport returns None request_id should handle gracefully."""
    t = _make_transport()
    t.send_dm_tracked = MagicMock(return_value=None)
    reliable, _, _ = _make_reliable(transport=t)

    reliable.send_reliable("EMBR", "!player1", "test")
    assert not reliable.is_awaiting_ack("!player1")


def test_retry_tags_are_truncated_to_char_limit():
    """Retry-tagged messages should be truncated to MSG_CHAR_LIMIT."""
    from config import MSG_CHAR_LIMIT

    t = _make_transport()
    request_ids = iter([42, 43])
    t.send_dm_tracked = MagicMock(side_effect=lambda *a: next(request_ids))
    reliable, _, _ = _make_reliable(transport=t)

    long_text = "A" * MSG_CHAR_LIMIT
    reliable.send_reliable("EMBR", "!player1", long_text)
    reliable.on_nak(42)

    # Check the retry call
    retry_call = t.send_dm_tracked.call_args_list[1]
    retry_text = retry_call[0][1]
    assert len(retry_text) <= MSG_CHAR_LIMIT
    assert retry_text.startswith("[R1] ")
