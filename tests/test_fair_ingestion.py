"""CPU-only unit tests for fair per-tenant ingestion scheduling and queue isolation."""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from typing import Any

import boto3
import pytest
from moto import mock_aws

from app_factory import build_dependencies, create_app
from backend.ingestion_worker import MALFORMED, IngestionWorker, TenantIngestionWorker, _BatchVisibilityKeeper
from backend.queue import InProcessQueue, Queue, QueueMessage, SQSQueue
from config import Settings


class _Clock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _MinimalDequeueOnlyQueue(Queue):
    """Minimal Queue subclass that relies on Queue.dequeue_batch."""

    def __init__(self) -> None:
        self._items: deque[QueueMessage] = deque()
        self._seq = 0

    def enqueue(self, payload: dict[str, Any], **kwargs: Any) -> str:
        self._seq += 1
        message_id = f"msg_{self._seq}"
        self._items.append(QueueMessage(message_id=message_id, payload=dict(payload)))
        return message_id

    def dequeue(self) -> QueueMessage | None:
        if not self._items:
            return None
        return self._items.popleft()

    def ack(self, message: QueueMessage) -> None:
        pass

    def reject(self, message: QueueMessage, backoff_seconds: float) -> None:
        pass

    def dead_letter(self, message: QueueMessage) -> None:
        pass

    def close(self) -> None:
        pass


class _RecordingStore:
    """Minimal vector-store double recording delete operations in order."""

    def __init__(
        self,
        processed: list[str] | None = None,
        events: list[tuple[str, str]] | None = None,
        *,
        sleep_seconds: float = 0.0,
        on_start: list[float] | None = None,
    ) -> None:
        self.deleted: list[str] = []
        self._processed = processed
        self._events = events
        self._sleep_seconds = sleep_seconds
        self._on_start = on_start

    def delete_document(self, filename: str, claim_id: str | None = None) -> bool:
        if self._on_start is not None:
            self._on_start.append(time.monotonic())
        if self._sleep_seconds > 0:
            time.sleep(self._sleep_seconds)
        self.deleted.append(filename)
        if self._processed is not None:
            self._processed.append(filename)
        if self._events is not None:
            self._events.append(("ok", filename))
        return True


class _EventRecordingQueue(InProcessQueue):
    """InProcessQueue that also records dead_letter calls into a shared event log."""

    def __init__(self, events: list[tuple[str, str]]) -> None:
        super().__init__()
        self._events = events

    def dead_letter(self, message: QueueMessage) -> None:
        super().dead_letter(message)
        self._events.append(("dlq", str(message.payload.get("filename", ""))))


class _VisibilityQueue(InProcessQueue):
    """InProcessQueue wrapper exposing visibility_timeout and recording extend_visibility."""

    def __init__(self, visibility_timeout: int = 2) -> None:
        super().__init__()
        self.visibility_timeout = visibility_timeout
        self.extensions: list[tuple[str, int, float]] = []
        self._ext_lock = threading.Lock()
        self.extended_event = threading.Event()
        self.events: list[tuple[str, str]] = []

    def extend_visibility(self, message: QueueMessage, seconds: int) -> None:
        name = str(message.payload.get("filename", ""))
        with self._ext_lock:
            self.extensions.append((name, seconds, time.monotonic()))
            self.events.append(("extend", name))
        self.extended_event.set()

    def release(self, message: QueueMessage) -> None:
        self.events.append(("release", str(message.payload.get("filename", ""))))
        super().release(message)


def _make_worker(queue: Queue, tenant_id: str, store: _RecordingStore) -> IngestionWorker:
    return IngestionWorker(
        queue=queue,
        vector_store=store,
        blob_store=object(),
        embedding_engine_factory=object,
        tenant_id=tenant_id,
    )


def _delete_payload(tenant_id: str, filename: str) -> dict[str, Any]:
    return {"action": "delete", "tenant_id": tenant_id, "filename": filename}


def _write_tenants(folder, tenants: dict[str, Any]):
    path = folder / "tenants.json"
    path.write_text(json.dumps({"tenants": tenants}), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# 1. Queue.dequeue_batch fallback
# --------------------------------------------------------------------------- #


def test_queue_dequeue_batch_default_fallback():
    queue = _MinimalDequeueOnlyQueue()
    queue.enqueue({"seq": 1})
    queue.enqueue({"seq": 2})
    queue.enqueue({"seq": 3})

    first_batch = queue.dequeue_batch(2)
    assert [msg.payload["seq"] for msg in first_batch] == [1, 2]

    second_batch = queue.dequeue_batch(5)
    assert [msg.payload["seq"] for msg in second_batch] == [3]

    empty_batch = queue.dequeue_batch(5)
    assert empty_batch == []

    with pytest.raises(ValueError, match="at least 1"):
        queue.dequeue_batch(0)
    with pytest.raises(ValueError, match="at least 1"):
        queue.dequeue_batch(-1)


# --------------------------------------------------------------------------- #
# 2. InProcessQueue.dequeue_batch
# --------------------------------------------------------------------------- #


def test_in_process_dequeue_batch_respects_limit_fifo_and_delays():
    clock = _Clock()
    queue = InProcessQueue(now_fn=clock)
    queue.enqueue({"id": "m1"})
    queue.enqueue({"id": "m2_delayed"}, delay_seconds=10)
    queue.enqueue({"id": "m3"})
    queue.enqueue({"id": "m4"})

    batch1 = queue.dequeue_batch(2)
    assert [msg.payload["id"] for msg in batch1] == ["m1", "m3"]
    assert queue.in_flight_count == 2
    assert queue.pending_count == 2

    batch2 = queue.dequeue_batch(5)
    assert [msg.payload["id"] for msg in batch2] == ["m4"]
    assert queue.in_flight_count == 3
    assert queue.pending_count == 1

    before_delay = queue.dequeue_batch(5)
    assert before_delay == []
    assert queue.pending_count == 1

    clock.advance(10)
    after_delay = queue.dequeue_batch(5)
    assert [msg.payload["id"] for msg in after_delay] == ["m2_delayed"]
    assert queue.pending_count == 0
    assert queue.in_flight_count == 4


def test_in_process_dequeue_batch_rejects_non_positive():
    queue = InProcessQueue()
    with pytest.raises(ValueError, match="at least 1"):
        queue.dequeue_batch(0)
    with pytest.raises(ValueError, match="at least 1"):
        queue.dequeue_batch(-3)


# --------------------------------------------------------------------------- #
# 3. InProcessQueue.release
# --------------------------------------------------------------------------- #


def test_in_process_release_returns_message_with_unchanged_receive_count():
    queue = InProcessQueue(now_fn=_Clock())
    msg_id = queue.enqueue({"id": "m1"})

    dequeued = queue.dequeue()
    assert dequeued is not None
    assert dequeued.receive_count == 0
    assert queue.in_flight_count == 1
    assert queue.pending_count == 0

    queue.release(dequeued)
    assert queue.in_flight_count == 0
    assert queue.pending_count == 1

    re_dequeued = queue.dequeue()
    assert re_dequeued is not None
    assert re_dequeued.message_id == msg_id
    assert re_dequeued.payload == {"id": "m1"}
    assert re_dequeued.receive_count == 0

    # Release after a retry keeps receive_count at 1 instead of incrementing it.
    queue.reject(re_dequeued, backoff_seconds=0)
    retried = queue.dequeue()
    assert retried is not None
    assert retried.receive_count == 1
    queue.release(retried)
    after_release = queue.dequeue()
    assert after_release is not None
    assert after_release.receive_count == 1

    # Releasing a message not in flight is a safe no-op.
    queue.ack(after_release)
    queue.release(after_release)
    assert queue.pending_count == 0
    assert queue.in_flight_count == 0


# --------------------------------------------------------------------------- #
# 4. SQSQueue.dequeue_batch (moto)
# --------------------------------------------------------------------------- #


def test_sqs_dequeue_batch_single_and_multi_call_and_validation():
    with mock_aws():
        client = boto3.client("sqs", region_name="us-east-1")
        queue_url = client.create_queue(QueueName="batch-queue")["QueueUrl"]
        queue = SQSQueue(queue_url=queue_url, region="us-east-1", wait_time_seconds=5)

        calls: list[dict[str, Any]] = []
        original_receive = queue._client.receive_message

        def _spy_receive(**kwargs: Any) -> dict[str, Any]:
            calls.append(dict(kwargs))
            return original_receive(**kwargs)

        queue._client.receive_message = _spy_receive

        # Single call when available < max_messages
        for idx in range(3):
            queue.enqueue({"seq": idx})
        small_batch = queue.dequeue_batch(5)
        assert len(small_batch) == 3
        assert {msg.payload["seq"] for msg in small_batch} == {0, 1, 2}
        assert len(calls) == 1
        assert calls[0]["MaxNumberOfMessages"] == 5
        assert calls[0]["WaitTimeSeconds"] == 5
        for msg in small_batch:
            queue.ack(msg)

        # Multiple calls when max_messages > 10; second call resets WaitTimeSeconds to 0.
        calls.clear()
        for idx in range(12):
            queue.enqueue({"seq": idx})
        large_batch = queue.dequeue_batch(12)
        assert len(large_batch) == 12
        assert {msg.payload["seq"] for msg in large_batch} == set(range(12))
        assert len(calls) == 2
        assert calls[0]["MaxNumberOfMessages"] == 10
        assert calls[0]["WaitTimeSeconds"] == 5
        assert calls[1]["MaxNumberOfMessages"] == 2
        assert calls[1]["WaitTimeSeconds"] == 0

        with pytest.raises(ValueError, match="at least 1"):
            queue.dequeue_batch(0)
        with pytest.raises(ValueError, match="at least 1"):
            queue.dequeue_batch(-2)


# --------------------------------------------------------------------------- #
# 5. SQSQueue._parse poison JSON resilience (moto)
# --------------------------------------------------------------------------- #


def test_sqs_poison_json_resilience_and_dead_letter_via_worker():
    raw_poison = "not-json{broken-payload"
    with mock_aws():
        client = boto3.client("sqs", region_name="us-east-1")
        src_url = client.create_queue(QueueName="poison-src")["QueueUrl"]
        dlq_url = client.create_queue(QueueName="poison-dlq")["QueueUrl"]
        queue = SQSQueue(queue_url=src_url, region="us-east-1", dlq_url=dlq_url)

        client.send_message(QueueUrl=src_url, MessageBody=raw_poison)
        queue.enqueue(_delete_payload("tenant-a", "valid.txt"))

        dequeued = queue.dequeue_batch(10)
        assert len(dequeued) == 2
        bad_msgs = [msg for msg in dequeued if msg.body == raw_poison]
        good_msgs = [msg for msg in dequeued if msg.body != raw_poison]
        assert len(bad_msgs) == 1
        assert len(good_msgs) == 1
        assert bad_msgs[0].payload == {}
        assert bad_msgs[0].body == raw_poison
        assert good_msgs[0].payload == _delete_payload("tenant-a", "valid.txt")

        # Return both to visible state so TenantIngestionWorker handles them end-to-end.
        for msg in dequeued:
            queue.reject(msg, backoff_seconds=0)

        store_a = _RecordingStore()
        worker = TenantIngestionWorker(queue, {"tenant-a": _make_worker(queue, "tenant-a", store_a)})
        handled = worker.run_once()

        assert handled == 2
        assert store_a.deleted == ["valid.txt"]
        assert worker.stats()["deleted"] == 1
        assert worker.stats()["malformed"] == 1
        assert queue.dequeue() is None

        dlq_messages = client.receive_message(QueueUrl=dlq_url, MaxNumberOfMessages=10).get("Messages", [])
        assert len(dlq_messages) == 1
        assert dlq_messages[0]["Body"] == raw_poison


# --------------------------------------------------------------------------- #
# 6. TenantIngestionWorker shared-queue round-robin
# --------------------------------------------------------------------------- #


def test_shared_queue_round_robin_interleaving():
    queue = InProcessQueue()
    processed: list[str] = []
    workers = {
        "tenant-a": _make_worker(queue, "tenant-a", _RecordingStore(processed)),
        "tenant-b": _make_worker(queue, "tenant-b", _RecordingStore(processed)),
        "tenant-c": _make_worker(queue, "tenant-c", _RecordingStore(processed)),
    }
    for name in ("A1", "A2", "A3", "A4", "A5"):
        queue.enqueue(_delete_payload("tenant-a", name))
    for name in ("B1", "B2"):
        queue.enqueue(_delete_payload("tenant-b", name))
    queue.enqueue(_delete_payload("tenant-c", "C1"))

    worker = TenantIngestionWorker(queue, workers, fair_batch_size=10)
    handled = worker.run_once()

    assert handled == 8
    assert processed == ["A1", "B1", "C1", "A2", "B2", "A3", "A4", "A5"]


def test_shared_queue_persistent_fairness_across_batches():
    queue = InProcessQueue()
    processed: list[str] = []
    workers = {
        "tenant-a": _make_worker(queue, "tenant-a", _RecordingStore(processed)),
        "tenant-b": _make_worker(queue, "tenant-b", _RecordingStore(processed)),
    }
    worker = TenantIngestionWorker(queue, workers, fair_batch_size=10)

    # Batch 1 ends with tenant-a served last (A1, B1, A2).
    queue.enqueue(_delete_payload("tenant-a", "A1"))
    queue.enqueue(_delete_payload("tenant-a", "A2"))
    queue.enqueue(_delete_payload("tenant-b", "B1"))
    assert worker.run_once() == 3
    assert processed == ["A1", "B1", "A2"]

    processed.clear()
    # Batch 2 starts with tenant-b ahead of tenant-a.
    queue.enqueue(_delete_payload("tenant-a", "A4"))
    queue.enqueue(_delete_payload("tenant-b", "B2"))
    assert worker.run_once() == 2
    assert processed == ["B2", "A4"]


def test_shared_queue_fair_batch_size_one_fifo_and_zero_raises():
    queue = InProcessQueue()
    processed: list[str] = []
    workers = {
        "tenant-a": _make_worker(queue, "tenant-a", _RecordingStore(processed)),
        "tenant-b": _make_worker(queue, "tenant-b", _RecordingStore(processed)),
    }

    with pytest.raises(ValueError, match="between 1 and 10"):
        TenantIngestionWorker(queue, workers, fair_batch_size=0)
    with pytest.raises(ValueError, match="between 1 and 10"):
        TenantIngestionWorker(queue, workers, fair_batch_size=11)

    for name in ("A1", "A2", "A3"):
        queue.enqueue(_delete_payload("tenant-a", name))
    queue.enqueue(_delete_payload("tenant-b", "B1"))

    worker = TenantIngestionWorker(queue, workers, fair_batch_size=1)
    assert worker.run_once() == 4
    assert processed == ["A1", "A2", "A3", "B1"]


def test_shared_queue_unknown_tenant_dead_lettered_first_without_stealing_turn():
    events: list[tuple[str, str]] = []
    queue = _EventRecordingQueue(events)
    workers = {
        "tenant-a": _make_worker(queue, "tenant-a", _RecordingStore(events=events)),
        "tenant-b": _make_worker(queue, "tenant-b", _RecordingStore(events=events)),
    }
    # Even though unknown arrives first and B1 arrives before A1, unknown is dead-lettered
    # first and does not take tenant-a's turn ahead of tenant-b.
    queue.enqueue(_delete_payload("unknown-tenant", "X1"))
    queue.enqueue(_delete_payload("tenant-b", "B1"))
    queue.enqueue(_delete_payload("tenant-a", "A1"))

    worker = TenantIngestionWorker(queue, workers, fair_batch_size=10)
    handled = worker.run_once()

    assert handled == 3
    assert events == [("dlq", "X1"), ("ok", "A1"), ("ok", "B1")]
    assert queue.dead_letter_count == 1
    assert worker.stats()["malformed"] == 1
    assert worker.stats()["deleted"] == 2


# --------------------------------------------------------------------------- #
# 7. _BatchVisibilityKeeper
# --------------------------------------------------------------------------- #


def test_batch_visibility_keeper_extends_waiting_message_not_active_one():
    queue = _VisibilityQueue(visibility_timeout=2)
    doc2_active = threading.Event()
    extended_while_active: list[str] = []

    class _EventStore(_RecordingStore):
        def delete_document(self, filename: str, claim_id: str | None = None) -> bool:
            if filename == "doc1.txt":
                assert queue.extended_event.wait(timeout=2.0), "waiting message was not extended"
            elif filename == "doc2.txt":
                doc2_active.set()
                before = len(queue.extensions)
                time.sleep(0.05)
                for name, _, _ in queue.extensions[before:]:
                    if name == "doc2.txt":
                        extended_while_active.append(name)
            return super().delete_document(filename, claim_id)

    queue.enqueue(_delete_payload("tenant-a", "doc1.txt"))
    queue.enqueue(_delete_payload("tenant-b", "doc2.txt"))

    worker = TenantIngestionWorker(
        queue,
        {
            "tenant-a": _make_worker(queue, "tenant-a", _EventStore()),
            "tenant-b": _make_worker(queue, "tenant-b", _EventStore()),
        },
        fair_batch_size=10,
        heartbeat_interval_seconds=0.01,
    )
    handled = worker.run_once()

    assert handled == 2
    assert doc2_active.is_set()
    doc2_extensions = [secs for name, secs, _ in queue.extensions if name == "doc2.txt"]
    assert len(doc2_extensions) >= 1
    assert all(secs == 2 for secs in doc2_extensions)
    assert extended_while_active == []
    assert not any(name == "doc1.txt" for name, _, _ in queue.extensions)


def test_mid_batch_keyboard_interrupt_stops_keeper_before_releasing_in_fifo_order(monkeypatch):
    queue = _VisibilityQueue(visibility_timeout=2)
    order: list[str] = []

    orig_stop = _BatchVisibilityKeeper.stop

    def _spy_stop(self, timeout: float = 5.0) -> None:
        orig_stop(self, timeout=timeout)
        order.append("keeper_stopped")

    orig_release = queue.release

    def _spy_release(message: QueueMessage) -> None:
        order.append(f"release:{message.payload['filename']}")
        orig_release(message)

    monkeypatch.setattr(_BatchVisibilityKeeper, "stop", _spy_stop)
    monkeypatch.setattr(queue, "release", _spy_release)

    workers = {
        "tenant-a": _make_worker(queue, "tenant-a", _RecordingStore()),
        "tenant-b": _make_worker(queue, "tenant-b", _RecordingStore()),
    }
    queue.enqueue(_delete_payload("tenant-a", "A1"))
    queue.enqueue(_delete_payload("tenant-a", "A2"))
    queue.enqueue(_delete_payload("tenant-b", "B1"))

    def _interrupt_on_first(message: QueueMessage) -> str:
        queue.enqueue(_delete_payload("tenant-b", "B_NEWER"))
        raise KeyboardInterrupt("stop now")

    monkeypatch.setattr(workers["tenant-a"], "process_message", _interrupt_on_first)

    worker = TenantIngestionWorker(queue, workers, fair_batch_size=3, heartbeat_interval_seconds=0.01)
    with pytest.raises(KeyboardInterrupt, match="stop now"):
        worker.run_once()

    assert order[0] == "keeper_stopped"
    assert order[1:] == ["release:A2", "release:B1"]
    remaining = queue.dequeue_batch(10)
    assert [msg.payload["filename"] for msg in remaining] == ["B1", "A2", "B_NEWER"]
    assert all(msg.receive_count == 0 for msg in remaining)


def test_keeper_start_failure_does_not_mask_error_and_releases_entire_batch(monkeypatch):
    queue = _VisibilityQueue(visibility_timeout=2)
    workers = {
        "tenant-a": _make_worker(queue, "tenant-a", _RecordingStore()),
        "tenant-b": _make_worker(queue, "tenant-b", _RecordingStore()),
    }
    queue.enqueue(_delete_payload("tenant-a", "A1"))
    queue.enqueue(_delete_payload("tenant-b", "B1"))

    def _fail_start(self) -> None:
        raise RuntimeError("thread limit reached")

    monkeypatch.setattr(_BatchVisibilityKeeper, "start", _fail_start)
    worker = TenantIngestionWorker(queue, workers, fair_batch_size=10)
    with pytest.raises(RuntimeError, match="thread limit reached"):
        worker.run_once()
    assert queue.in_flight_count == 0
    assert [m.payload["filename"] for m in queue.dequeue_batch(10)] == ["A1", "B1"]


def test_stop_event_mid_batch_halts_before_next_message_and_releases_remaining():
    queue = InProcessQueue()
    processed: list[str] = []
    worker_holder: list[TenantIngestionWorker] = []

    class _StopAfterFirst(_RecordingStore):
        def delete_document(self, filename: str, claim_id: str | None = None) -> bool:
            ok = super().delete_document(filename, claim_id)
            if filename == "A1":
                worker_holder[0]._stop_event.set()
            return ok

    workers = {
        "tenant-a": _make_worker(queue, "tenant-a", _StopAfterFirst(processed)),
        "tenant-b": _make_worker(queue, "tenant-b", _RecordingStore(processed)),
    }
    queue.enqueue(_delete_payload("tenant-a", "A1"))
    queue.enqueue(_delete_payload("tenant-b", "B1"))
    queue.enqueue(_delete_payload("tenant-a", "A2"))

    worker = TenantIngestionWorker(queue, workers, fair_batch_size=10)
    worker_holder.append(worker)
    handled = worker.run_once()

    assert handled == 1
    assert processed == ["A1"]
    assert queue.in_flight_count == 0
    remaining = queue.dequeue_batch(10)
    assert [msg.payload["filename"] for msg in remaining] == ["B1", "A2"]


def test_sqs_parse_handles_deeply_nested_and_non_object_json():
    nested_body = "[" * 2000 + "]" * 2000
    for bad_body in (nested_body, "[1, 2, 3]", "null", "123"):
        parsed = SQSQueue._parse({
            "MessageId": "m-bad",
            "ReceiptHandle": "rh-bad",
            "Body": bad_body,
            "Attributes": {"ApproximateReceiveCount": "1"},
        })
        assert parsed.payload == {}
        assert parsed.body == bad_body


def test_sqs_dequeue_batch_preserves_earlier_chunk_when_second_receive_fails():
    with mock_aws():
        client = boto3.client("sqs", region_name="us-east-1")
        source_url = client.create_queue(QueueName="partial-err-q")["QueueUrl"]
        for i in range(12):
            client.send_message(QueueUrl=source_url, MessageBody=json.dumps({"seq": i}))

        queue = SQSQueue(queue_url=source_url, region="us-east-1")
        real_receive = queue._client.receive_message
        calls = {"count": 0}

        def _fail_second(**kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                raise RuntimeError("transient SQS error")
            return real_receive(**kwargs)

        queue._client.receive_message = _fail_second
        batch = queue.dequeue_batch(12)
        assert len(batch) == 10


def test_multi_queue_worker_polls_empty_dedicated_queue_nonblocking_and_isolates_errors():
    with mock_aws():
        client = boto3.client("sqs", region_name="us-east-1")
        url_a = client.create_queue(QueueName="ded-empty-a")["QueueUrl"]
        url_b = client.create_queue(QueueName="ded-active-b")["QueueUrl"]
        q_a = SQSQueue(queue_url=url_a, region="us-east-1", wait_time_seconds=20)
        q_b = SQSQueue(queue_url=url_b, region="us-east-1", wait_time_seconds=20)

        waits_seen: list[int] = []
        orig_recv_a = q_a._client.receive_message

        def _spy_recv_a(**kwargs):
            waits_seen.append(kwargs["WaitTimeSeconds"])
            return orig_recv_a(**kwargs)

        q_a._client.receive_message = _spy_recv_a
        q_b.enqueue(_delete_payload("tenant-b", "B1"))

        processed: list[str] = []
        worker = TenantIngestionWorker(
            q_a,
            {
                "tenant-a": _make_worker(q_a, "tenant-a", _RecordingStore(processed)),
                "tenant-b": _make_worker(q_b, "tenant-b", _RecordingStore(processed)),
            },
        )
        assert worker.run_once() == 1
        assert processed == ["B1"]
        assert waits_seen and all(wait == 0 for wait in waits_seen)

        # Now make q_a fail; q_b must still be processed in the same round.
        def _boom(**kwargs):
            raise RuntimeError("q_a unreachable")

        q_a._client.receive_message = _boom
        q_b.enqueue(_delete_payload("tenant-b", "B2"))
        assert worker.run_once() == 1
        assert processed == ["B1", "B2"]
        assert worker.stats()["poll_failures"] >= 1


# --------------------------------------------------------------------------- #
# 8. Mid-batch crash recovery on InProcessQueue
# --------------------------------------------------------------------------- #


def test_mid_batch_crash_returns_remaining_messages_to_pending_with_zero_receive_count(monkeypatch):
    queue = InProcessQueue()
    store_a = _RecordingStore()
    store_b = _RecordingStore()
    workers = {
        "tenant-a": _make_worker(queue, "tenant-a", store_a),
        "tenant-b": _make_worker(queue, "tenant-b", store_b),
    }
    queue.enqueue(_delete_payload("tenant-a", "A1"))
    queue.enqueue(_delete_payload("tenant-a", "A2"))
    queue.enqueue(_delete_payload("tenant-b", "B1"))

    def _crash_on_first(message: QueueMessage) -> str:
        raise RuntimeError(f"unexpected crash on {message.payload['filename']}")

    monkeypatch.setattr(workers["tenant-a"], "process_message", _crash_on_first)

    worker = TenantIngestionWorker(queue, workers, fair_batch_size=10)
    with pytest.raises(RuntimeError, match="unexpected crash on A1"):
        worker.run_once()

    assert queue.in_flight_count == 1
    assert queue.pending_count == 2

    remaining = queue.dequeue_batch(10)
    assert len(remaining) == 2
    assert [msg.payload["filename"] for msg in remaining] == ["B1", "A2"]
    assert all(msg.receive_count == 0 for msg in remaining)


# --------------------------------------------------------------------------- #
# 9. Dedicated per-tenant queues
# --------------------------------------------------------------------------- #


def test_dedicated_per_tenant_queues_interleave_round_robin():
    q_a = InProcessQueue()
    q_b = InProcessQueue()
    processed: list[str] = []
    workers = {
        "tenant-a": _make_worker(q_a, "tenant-a", _RecordingStore(processed)),
        "tenant-b": _make_worker(q_b, "tenant-b", _RecordingStore(processed)),
    }
    for name in ("A1", "A2", "A3", "A4", "A5", "A6"):
        q_a.enqueue(_delete_payload("tenant-a", name))
    for name in ("B1", "B2"):
        q_b.enqueue(_delete_payload("tenant-b", name))

    worker = TenantIngestionWorker(q_a, workers)
    handled = worker.run_once()

    assert handled == 8
    assert processed == ["A1", "B1", "A2", "B2", "A3", "A4", "A5", "A6"]


# --------------------------------------------------------------------------- #
# 10. Cross-tenant queue isolation
# --------------------------------------------------------------------------- #


def test_dedicated_queue_dead_letters_foreign_tenant_message():
    q_a = InProcessQueue()
    q_b = InProcessQueue()
    store_a = _RecordingStore()
    store_b = _RecordingStore()
    workers = {
        "tenant-a": _make_worker(q_a, "tenant-a", store_a),
        "tenant-b": _make_worker(q_b, "tenant-b", store_b),
    }
    q_a.enqueue(_delete_payload("tenant-b", "for-b-on-a-queue.txt"))

    worker = TenantIngestionWorker(q_a, workers)
    handled = worker.run_once()

    assert handled == 1
    assert q_a.dead_letter_count == 1
    assert q_a.dead_letters()[0].payload["tenant_id"] == "tenant-b"
    assert q_b.dead_letter_count == 0
    assert store_a.deleted == []
    assert store_b.deleted == []
    assert worker.stats()["malformed"] == 1

    # Also verify direct process_message return value on mismatched source queue.
    q_a.enqueue(_delete_payload("tenant-b", "direct.txt"))
    outcome = worker.process_message(q_a.dequeue(), source_queue=q_a, expected_tenant_id="tenant-a")
    assert outcome == MALFORMED
    assert store_b.deleted == []


def test_mixed_deployment_shared_queue_dead_letters_dedicated_tenant_without_taking_turn():
    q_a = InProcessQueue()
    q_shared = InProcessQueue()
    processed: list[str] = []
    store_a = _RecordingStore(processed)
    store_b = _RecordingStore(processed)
    store_c = _RecordingStore(processed)
    workers = {
        "tenant-a": _make_worker(q_a, "tenant-a", store_a),
        "tenant-b": _make_worker(q_shared, "tenant-b", store_b),
        "tenant-c": _make_worker(q_shared, "tenant-c", store_c),
    }
    worker = TenantIngestionWorker(q_shared, workers, fair_batch_size=10)

    # Spoofed tenant-a message arrives on q_shared alongside B1.
    q_shared.enqueue(_delete_payload("tenant-a", "spoof-a.txt"))
    q_shared.enqueue(_delete_payload("tenant-b", "B1"))

    assert worker.run_once() == 2
    assert q_shared.dead_letter_count == 1
    assert q_shared.dead_letters()[0].payload["filename"] == "spoof-a.txt"
    assert q_a.dead_letter_count == 0
    assert store_a.deleted == []
    assert store_b.deleted == ["B1"]
    assert store_c.deleted == []
    assert worker.stats()["malformed"] == 1
    assert worker.stats()["deleted"] == 1

    # tenant-a kept its turn ahead of tenant-c and tenant-b.
    processed.clear()
    q_a.enqueue(_delete_payload("tenant-a", "A1"))
    q_shared.enqueue(_delete_payload("tenant-b", "B2"))
    q_shared.enqueue(_delete_payload("tenant-c", "C1"))
    assert worker.run_once() == 3
    assert processed == ["A1", "C1", "B2"]


# --------------------------------------------------------------------------- #
# 11. config.py & backend/tenant_registry.py
# --------------------------------------------------------------------------- #


def test_worker_fair_batch_size_config_validation():
    assert Settings.from_env({}).worker_fair_batch_size == 10

    for valid in ("1", "10"):
        settings = Settings.from_env({"WORKER_FAIR_BATCH_SIZE": valid})
        settings.validate_for_environment()
        assert settings.worker_fair_batch_size == int(valid)

    for invalid in ("0", "11"):
        with pytest.raises(ValueError, match="WORKER_FAIR_BATCH_SIZE"):
            Settings.from_env({"WORKER_FAIR_BATCH_SIZE": invalid}).validate_for_environment()

    same_url = "https://sqs.us-east-1.amazonaws.com/123456789012/same"
    with pytest.raises(ValueError, match="SQS_DLQ_URL"):
        Settings.from_env({
            "QUEUE_PROVIDER": "sqs",
            "SQS_QUEUE_URL": same_url,
            "SQS_DLQ_URL": same_url,
        }).validate_for_environment()


def test_tenants_file_sqs_queue_and_dlq_inheritance_and_validation(tmp_path):
    shared_q = "https://sqs.us-east-1.amazonaws.com/123456789012/shared"
    shared_dlq = "https://sqs.us-east-1.amazonaws.com/123456789012/shared-dlq"
    acme_q = "https://sqs.us-east-1.amazonaws.com/123456789012/acme"
    harbor_q = "https://sqs.us-east-1.amazonaws.com/123456789012/harbor"

    def _load(
        tenants: dict[str, Any],
        name: str = "tenants.json",
        queue_provider: str = "sqs",
    ) -> Settings:
        tenants_path = tmp_path / name
        tenants_path.write_text(json.dumps({"tenants": tenants}), encoding="utf-8")
        return Settings.from_env({
            "APP_ENV": "test",
            "TENANT_ID": "acme",
            "TENANTS_FILE": str(tenants_path),
            "QUEUE_PROVIDER": queue_provider,
            "SQS_QUEUE_URL": shared_q,
            "SQS_DLQ_URL": shared_dlq,
            "VECTOR_STORE": "postgres",
            "STATE_STORE": "postgres",
            "POSTGRES_DSN": "postgresql://u@127.0.0.1:1/none",
            "LLM_PROVIDER": "none",
        })

    # Tenant with its own sqs_queue_url does not inherit shared SQS_DLQ_URL.
    settings = _load({"acme": {"sqs_queue_url": acme_q}, "harbor": {}})
    assert settings.sqs_queue_url == acme_q
    assert settings.sqs_dlq_url is None
    assert settings.for_tenant("harbor").sqs_queue_url == shared_q
    assert settings.for_tenant("harbor").sqs_dlq_url == shared_dlq

    # sqs_dlq_url without sqs_queue_url raises ValueError.
    with pytest.raises(ValueError, match="sqs_dlq_url requires sqs_queue_url"):
        _load({"acme": {"sqs_dlq_url": shared_dlq}, "harbor": {}}, "missing_q.json")

    # Duplicate sqs_queue_url across two tenants raises ValueError.
    with pytest.raises(ValueError, match="already used"):
        _load({"acme": {"sqs_queue_url": acme_q}, "harbor": {"sqs_queue_url": acme_q}}, "dup_q.json")

    # sqs_queue_url equal to shared SQS_QUEUE_URL raises ValueError.
    with pytest.raises(ValueError, match="already used"):
        _load({"acme": {"sqs_queue_url": shared_q}, "harbor": {}}, "same_as_shared.json")

    # sqs_queue_url under non-SQS provider raises ValueError.
    with pytest.raises(ValueError, match="QUEUE_PROVIDER=sqs"):
        _load({"acme": {"sqs_queue_url": acme_q}, "harbor": {}}, "non_sqs.json", queue_provider="in-process")

    # DLQ overlapping an active primary queue (own or another tenant's) raises ValueError.
    with pytest.raises(ValueError, match="dead-letter queue"):
        _load(
            {"acme": {"sqs_queue_url": acme_q, "sqs_dlq_url": harbor_q}, "harbor": {"sqs_queue_url": harbor_q}},
            "dlq_overlap_cross.json",
        )
    with pytest.raises(ValueError, match="dead-letter queue"):
        _load({"acme": {"sqs_queue_url": acme_q, "sqs_dlq_url": acme_q}, "harbor": {}}, "dlq_overlap_self.json")


# --------------------------------------------------------------------------- #
# 12. app_factory.build_dependencies / queue deduplication
# --------------------------------------------------------------------------- #


def test_app_factory_build_dependencies_and_create_app_queue_deduplication(tmp_path):
    with mock_aws():
        client = boto3.client("sqs", region_name="us-east-1")
        acme_url = client.create_queue(QueueName="acme-ingest")["QueueUrl"]
        shared_url = client.create_queue(QueueName="shared-ingest")["QueueUrl"]
        shared_dlq_url = client.create_queue(QueueName="shared-dlq")["QueueUrl"]

        tenants_path = _write_tenants(tmp_path, {
            "acme": {"sqs_queue_url": acme_url},
            "harbor": {},
            "beacon": {},
        })
        env = {
            "APP_ENV": "test",
            "TENANT_ID": "acme",
            "TENANTS_FILE": str(tenants_path),
            "INGESTION_MODE": "async",
            "QUEUE_PROVIDER": "sqs",
            "SQS_QUEUE_URL": shared_url,
            "SQS_DLQ_URL": shared_dlq_url,
            "OBJECT_STORAGE_PROVIDER": "s3",
            "OBJECT_STORAGE_BUCKET": "test-bucket",
            "VECTOR_STORE": "postgres",
            "STATE_STORE": "postgres",
            "POSTGRES_DSN": "postgresql://u@127.0.0.1:1/none",
            "LLM_PROVIDER": "none",
            "STORED_DOCUMENTS_DIR": str(tmp_path / "docs"),
        }
        settings = Settings.from_env(env)

        # Direct build_dependencies deduplication using the same queue-key map as create_app.
        acme_deps = build_dependencies(settings)
        queues: dict[tuple[str | None, str | None], Any] = {
            (settings.sqs_queue_url, settings.sqs_dlq_url): acme_deps.queue,
        }
        harbor_settings = settings.for_tenant("harbor")
        harbor_key = (harbor_settings.sqs_queue_url, harbor_settings.sqs_dlq_url)
        harbor_deps = build_dependencies(harbor_settings, shared=acme_deps, queue_override=queues.get(harbor_key))
        queues.setdefault(harbor_key, harbor_deps.queue)

        beacon_settings = settings.for_tenant("beacon")
        beacon_key = (beacon_settings.sqs_queue_url, beacon_settings.sqs_dlq_url)
        beacon_deps = build_dependencies(beacon_settings, shared=acme_deps, queue_override=queues.get(beacon_key))
        beacon_via_shared = build_dependencies(beacon_settings, shared=harbor_deps)

        try:
            assert isinstance(acme_deps.queue, SQSQueue)
            assert isinstance(harbor_deps.queue, SQSQueue)
            assert harbor_deps.queue is beacon_deps.queue
            assert harbor_deps.queue is beacon_via_shared.queue
            assert acme_deps.queue is not harbor_deps.queue
            assert acme_deps.queue.queue_url == acme_url
            assert acme_deps.queue.dlq_url is None
            assert harbor_deps.queue.queue_url == shared_url
            assert harbor_deps.queue.dlq_url == shared_dlq_url

            # Also verify create_app wires the same deduplicated SQSQueue instances into TenantIngestionWorker.
            app = create_app(settings)
            try:
                worker_map = app.state.runtime._ingestion_worker._workers
                assert worker_map["harbor"].queue is worker_map["beacon"].queue
                assert worker_map["acme"].queue is not worker_map["harbor"].queue
                assert worker_map["acme"].queue.queue_url == acme_url
                assert worker_map["harbor"].queue.queue_url == shared_url
            finally:
                if app.state.dependencies.reranker is not None:
                    app.state.dependencies.reranker.close()
        finally:
            if acme_deps.reranker is not None:
                acme_deps.reranker.close()
