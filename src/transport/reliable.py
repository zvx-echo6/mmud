"""
Reliable Delivery for MMUD — ACK-Driven Retries + Command Gating.

Provides proactive retry scheduling for outbound DMs using real
meshtastic ACK/NAK callbacks, plus command gating to prevent
processing new commands while a previous response is still in-flight.

Three threads interact with ReliableDelivery:
  - Meshtastic callback thread: on_ack() / on_nak()
  - Main loop thread: check_retries() every 5 seconds
  - Router callback thread: send_reliable() / gate_command()

All public methods acquire self._lock (RLock). RLock chosen because
_process_gated() re-enters router.route_message() which may call
send_reliable() within the same thread.
"""

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional, TYPE_CHECKING

from config import MSG_CHAR_LIMIT

if TYPE_CHECKING:
    from src.transport.meshtastic import MeshMessage, MeshTransport
    from src.transport.router import NodeRouter

logger = logging.getLogger(__name__)

# Retry backoff schedule in seconds (attempt 1 → 5)
RETRY_SCHEDULE = (10, 30, 60, 90, 120)
MAX_ATTEMPTS = len(RETRY_SCHEDULE) + 1  # First send + retries

LOST_MESSAGE = "[LOST] Last msg failed. Resend your command."


@dataclass
class TrackedMessage:
    """Outbound DM tracked for ACK-driven retry."""
    node_name: str        # Which node sent it (EMBR, GRST, etc.)
    dest_id: str          # Recipient mesh node ID
    text: str             # Message content
    sent_at: float        # time.time() of last send attempt
    attempt: int          # Current attempt (0 = first send)
    request_id: int       # meshtastic packet ID for ACK correlation
    schedule: tuple = field(default_factory=lambda: RETRY_SCHEDULE)


@dataclass
class GatedCommand:
    """Inbound command held back while awaiting ACK for previous response."""
    node_name: str        # Which node received it
    msg: object           # MeshMessage (typed loosely to avoid circular import)
    queued_at: float      # When it was queued


class ReliableDelivery:
    """ACK-driven retry manager with command gating.

    Tracks outbound DMs and retries on NAK or timeout. Gates inbound
    commands while a previous response is in-flight (keeps only the
    last queued command per player).
    """

    def __init__(
        self,
        router: "NodeRouter",
        get_transport: Callable[[str], Optional["MeshTransport"]],
    ):
        """Initialize reliable delivery.

        Args:
            router: The NodeRouter for re-entering route_message on gated release.
            get_transport: Callable that returns a MeshTransport by node name.
        """
        self._router = router
        self._get_transport = get_transport
        self._lock = threading.RLock()

        # dest_id → TrackedMessage
        self._tracked: dict[str, TrackedMessage] = {}

        # dest_id → GatedCommand
        self._gated: dict[str, GatedCommand] = {}

    def send_reliable(self, node_name: str, dest_id: str, text: str) -> None:
        """Send a DM with ACK tracking and retry scheduling.

        Args:
            node_name: Which node to send from (EMBR, GRST, etc.).
            dest_id: Destination mesh node ID.
            text: Message text.
        """
        with self._lock:
            transport = self._get_transport(node_name)
            if not transport:
                logger.error(f"No transport for {node_name} — cannot send reliable DM")
                return

            request_id = transport.send_dm_tracked(dest_id, text)
            if request_id is None:
                logger.error(f"send_dm_tracked returned None for {node_name} → {dest_id}")
                return

            self._tracked[dest_id] = TrackedMessage(
                node_name=node_name,
                dest_id=dest_id,
                text=text,
                sent_at=time.time(),
                attempt=0,
                request_id=request_id,
            )
            logger.debug(
                f"Tracking DM to {dest_id} via {node_name} "
                f"(req={request_id}, attempt=0)"
            )

    def on_ack(self, request_id: int) -> None:
        """Handle ACK callback from meshtastic.

        Removes the tracked message and processes any gated command
        for the same destination.
        """
        with self._lock:
            # Find which dest_id this request_id belongs to
            dest_id = None
            for did, tracked in self._tracked.items():
                if tracked.request_id == request_id:
                    dest_id = did
                    break

            if dest_id is None:
                return  # Not our tracked message (or already cleared)

            logger.debug(f"ACK received for {dest_id} (req={request_id})")
            del self._tracked[dest_id]

            # Release any gated command
            self._process_gated(dest_id)

    def on_nak(self, request_id: int) -> None:
        """Handle NAK callback from meshtastic.

        Immediately retries the message (resets timer, increments attempt).
        """
        with self._lock:
            dest_id = None
            for did, tracked in self._tracked.items():
                if tracked.request_id == request_id:
                    dest_id = did
                    break

            if dest_id is None:
                return

            tracked = self._tracked[dest_id]
            logger.info(
                f"NAK received for {dest_id} (req={request_id}, "
                f"attempt={tracked.attempt})"
            )
            self._retry_send(tracked)

    def is_awaiting_ack(self, dest_id: str) -> bool:
        """Check if a tracked message is pending for this player."""
        with self._lock:
            return dest_id in self._tracked

    def gate_command(self, node_name: str, msg: "MeshMessage") -> None:
        """Hold back an inbound command while awaiting ACK.

        Replaces any existing gated command for the same dest_id
        (keeps only the last command).
        """
        with self._lock:
            old = self._gated.get(msg.sender_id)
            if old:
                logger.debug(
                    f"Replacing gated command for {msg.sender_id}: "
                    f"'{old.msg.text[:40]}' → '{msg.text[:40]}'"
                )

            self._gated[msg.sender_id] = GatedCommand(
                node_name=node_name,
                msg=msg,
                queued_at=time.time(),
            )
            logger.info(
                f"Gated command from {msg.sender_id} on {node_name}: "
                f"{msg.text[:60]}"
            )

    def check_retries(self) -> None:
        """Check all tracked messages for retry timeouts.

        Called from the main loop every 5 seconds.
        """
        with self._lock:
            now = time.time()
            to_remove = []

            for dest_id, tracked in list(self._tracked.items()):
                if tracked.attempt >= len(tracked.schedule):
                    # All retries exhausted — mark as lost
                    logger.warning(
                        f"Max retries exhausted for {dest_id}: "
                        f"{tracked.text[:60]}..."
                    )
                    self._send_lost_notice(tracked)
                    to_remove.append(dest_id)
                    continue

                # Check if it's time to retry
                delay = tracked.schedule[tracked.attempt]
                if now - tracked.sent_at >= delay:
                    logger.info(
                        f"Retry timeout for {dest_id} "
                        f"(attempt={tracked.attempt}, delay={delay}s)"
                    )
                    self._retry_send(tracked)

            for dest_id in to_remove:
                del self._tracked[dest_id]
                self._process_gated(dest_id)

    def _retry_send(self, tracked: TrackedMessage) -> None:
        """Retry sending a tracked message.

        Increments attempt, sends via transport, updates request_id and sent_at.
        """
        tracked.attempt += 1

        if tracked.attempt > len(tracked.schedule):
            # Safety check — shouldn't happen but prevent infinite retry
            return

        transport = self._get_transport(tracked.node_name)
        if not transport:
            logger.error(
                f"No transport for {tracked.node_name} — cannot retry to {tracked.dest_id}"
            )
            return

        # Tag the retry
        tag = f"[R{tracked.attempt}] "
        tagged_text = tag + tracked.text
        if len(tagged_text) > MSG_CHAR_LIMIT:
            tagged_text = tag + tracked.text[:MSG_CHAR_LIMIT - len(tag)]

        request_id = transport.send_dm_tracked(tracked.dest_id, tagged_text)
        if request_id is not None:
            tracked.request_id = request_id
            tracked.sent_at = time.time()
            logger.info(
                f"Retry {tracked.attempt} sent to {tracked.dest_id} "
                f"via {tracked.node_name} (req={request_id})"
            )
        else:
            logger.error(
                f"Retry send failed for {tracked.dest_id} on {tracked.node_name}"
            )

    def _send_lost_notice(self, tracked: TrackedMessage) -> None:
        """Send a [LOST] notice to the player when retries are exhausted."""
        transport = self._get_transport(tracked.node_name)
        if transport:
            transport.send_dm(tracked.dest_id, LOST_MESSAGE)
            logger.warning(
                f"Sent [LOST] notice to {tracked.dest_id} via {tracked.node_name}"
            )

    def _process_gated(self, dest_id: str) -> None:
        """Process the gated command for a destination, if any.

        Re-enters the router's route_message() pipeline.
        Called while holding _lock (RLock allows reentrant acquire).
        """
        gated = self._gated.pop(dest_id, None)
        if gated:
            logger.info(
                f"Releasing gated command for {dest_id} on {gated.node_name}: "
                f"{gated.msg.text[:60]}"
            )
            # Re-enter routing pipeline
            self._router.route_message(gated.node_name, gated.msg)
