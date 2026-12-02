"""Decouples background job completion from duplex spoken result delivery.

Invariants:
1. Task completion != result delivery: finished results wait until the voice channel is idle
   and no checkout or HITL elicitation card is waiting on the driver.
2. Coalescing: multiple results finishing close together combine into one spoken update.
3. Receipt-tracked delivery: cancelling *before* audio starts re-queues the item without
   re-running the background work; interrupting *after* ``playback_started`` marks it delivered
   so Nova never repeats what the driver already heard started.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Literal

log = logging.getLogger("orchestration.delivery")

DeliveryState = Literal["pending", "claimed", "speaking", "delivered"]


@dataclass
class DeliveryItem:
    id: str
    job_id: str
    text: str
    state: DeliveryState = "pending"
    playback_started: bool = False
    created_at: float = field(default_factory=time.monotonic)


class DeliveryCoordinator:
    """Queues, coalesces, and reliably delivers spoken updates on an idle voice channel."""

    def __init__(self, engine, *, coalesce_s: float = 0.4) -> None:
        self.engine = engine
        self.coalesce_s = max(0.0, float(coalesce_s))
        self.items: list[DeliveryItem] = []
        self._speaking_item: DeliveryItem | None = None
        self._drain_task: asyncio.Task | None = None
        self._closed = False
        self._coalesce_next = False

    @property
    def is_speaking(self) -> bool:
        return self._speaking_item is not None and self._speaking_item.state in ("claimed", "speaking")

    def enqueue(self, text: str, *, job_id: str = "", should_coalesce: bool = False) -> DeliveryItem:
        item = DeliveryItem(id=uuid.uuid4().hex[:8], job_id=job_id, text=text)
        self.items.append(item)
        if should_coalesce:
            self._coalesce_next = True
        self.kick(wait_coalesce=should_coalesce)
        return item

    def queued(self, text: str) -> bool:
        return any(it.text == text and it.state == "pending" for it in self.items)

    def withdraw(self, text: str) -> bool:
        for i, it in enumerate(self.items):
            if it.text == text and it.state == "pending":
                del self.items[i]
                return True
        return False

    def drop_job(self, job_id: str) -> None:
        if not job_id:
            return
        self.items[:] = [it for it in self.items if not (it.job_id == job_id and it.state == "pending")]

    def pending_pairs(self) -> list[tuple[str, str]]:
        return [(it.job_id, it.text) for it in self.items if it.state == "pending"]

    def extend_pairs(self, pairs) -> None:
        for jid, txt in pairs:
            self.items.append(DeliveryItem(id=uuid.uuid4().hex[:8], job_id=str(jid), text=str(txt)))

    def can_deliver(self) -> bool:
        eng = self.engine
        if self._closed or getattr(eng, "state", "idle") != "idle" or self.is_speaking:
            return False
        pay = getattr(eng, "payment", None)
        if getattr(pay, "co", None) is not None:
            return False
        broker = getattr(getattr(eng, "orchestrator", None), "broker", None)
        if broker is not None and getattr(broker, "is_pending", False):
            return False
        gate = getattr(eng, "google_gate", None)
        pending_gate = getattr(gate, "_pending", None) if gate is not None else None
        if pending_gate is not None and not pending_gate.done():
            return False
        return True

    def stop_speaking(self) -> bool:
        task = self._drain_task
        if not self.is_speaking or task is None or task.done():
            return False
        task.cancel()
        return True

    def kick(self, *, wait_coalesce: bool = False) -> None:
        if self._closed:
            return
        if self._drain_task is not None and not self._drain_task.done():
            return
        try:
            self._drain_task = asyncio.get_running_loop().create_task(self._drain(wait_coalesce=wait_coalesce))
        except RuntimeError:
            pass

    def close(self) -> None:
        self._closed = True
        task, self._drain_task = self._drain_task, None
        if task is not None and not task.done():
            task.cancel()

    def _claim_batch(self, *, coalesce: bool = False) -> DeliveryItem | None:
        pending = [it for it in self.items if it.state == "pending"]
        if not pending:
            return None
        if not coalesce or len(pending) == 1:
            it = pending[0]
            it.state = "claimed"
            return it
        # Combine multiple pending completions into a single natural turn when coalescing is active.
        for it in pending:
            it.state = "delivered"
        combined_text = " Also, ".join(it.text.strip() for it in pending if it.text.strip())
        merged = DeliveryItem(
            id=uuid.uuid4().hex[:8],
            job_id=",".join(it.job_id for it in pending if it.job_id),
            text=combined_text,
            state="claimed",
        )
        self.items.append(merged)
        return merged

    async def _drain(self, *, wait_coalesce: bool = False) -> None:
        eng = self.engine
        if wait_coalesce and self.coalesce_s > 0:
            await asyncio.sleep(self.coalesce_s)
        while self.can_deliver() and not self._closed:
            coalesce, self._coalesce_next = self._coalesce_next, False
            item = self._claim_batch(coalesce=coalesce or wait_coalesce)
            if item is None:
                return
            claim = getattr(eng, "claim_voice", None)
            with (claim() if callable(claim) else contextlib.nullcontext(True)) as ok:
                if not ok:
                    item.state = "pending"
                    return
                self._speaking_item = item
                try:
                    eng.emit("reply", item.text)
                    item.state = "speaking"
                    item.playback_started = True
                    q: asyncio.Queue = asyncio.Queue()
                    q.put_nowait(item.text)
                    q.put_nowait(None)
                    await eng._speak_loop(q)
                    item.state = "delivered"
                    if getattr(eng, "messages", None) is not None:
                        eng.messages.append({"role": "assistant", "content": item.text})
                except asyncio.CancelledError:
                    if not item.playback_started:
                        item.state = "pending"
                    else:
                        item.state = "delivered"
                    raise
                except Exception:  # noqa: BLE001
                    log.exception("delivery coordinator playback failed")
                    if not item.playback_started:
                        item.state = "pending"
                    else:
                        item.state = "delivered"
                finally:
                    self._speaking_item = None
                    if not callable(claim) and getattr(eng, "state", "") == "speaking":
                        eng._set_state("idle", "")


__all__ = ["DeliveryCoordinator", "DeliveryItem", "DeliveryState"]
