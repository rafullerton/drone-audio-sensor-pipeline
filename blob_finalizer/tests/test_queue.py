from __future__ import annotations

from types import SimpleNamespace

import pytest

from blob_finalizer.queue import (
    QueueAckRefused,
    QueueJob,
    QueueJobError,
    QueueRenewalError,
    VisibilityLease,
    parse_queue_job,
)


class Clock:
    def __init__(self) -> None:
        self.value = 100.0

    def __call__(self) -> float:
        return self.value


class FakeQueue:
    def __init__(self) -> None:
        self.receipt = "receipt-1"
        self.update_calls: list[tuple] = []
        self.delete_calls: list[tuple] = []
        self.fail_renewal: Exception | None = None

    def update_message(self, message_id, *, pop_receipt, visibility_timeout):
        self.update_calls.append((message_id, pop_receipt, visibility_timeout))
        if self.fail_renewal is not None:
            raise self.fail_renewal
        assert pop_receipt == self.receipt
        number = int(self.receipt.rsplit("-", 1)[1]) + 1
        self.receipt = f"receipt-{number}"
        return {"pop_receipt": self.receipt}

    def delete_message(self, message_id, *, pop_receipt):
        self.delete_calls.append((message_id, pop_receipt))
        assert pop_receipt == self.receipt


def message():
    return SimpleNamespace(id="message-7", pop_receipt="receipt-1")


def immutable_job() -> QueueJob:
    return QueueJob(
        account="govaccount",
        container="landing",
        name="folder/packet.zip",
        source_alias="gov-primary",
        etag='"etag-9"',
        version_id="",
        size_bytes=1234,
        uploaded_ms=1_700_000_000_000,
    )


def test_queue_job_round_trip_contains_full_immutable_identity_and_size():
    expected = immutable_job()
    actual = parse_queue_job(expected.to_json())

    assert actual == expected
    assert actual.source_alias == "gov-primary"
    assert actual.source.source_id == (
        "govaccount/landing/folder/packet.zip@etag-9"
    )


def test_archive_only_job_round_trip_is_explicit_and_typed():
    expected = QueueJob(**{**immutable_job().__dict__, "archive_only": True})
    assert parse_queue_job(expected.to_json()) == expected
    with pytest.raises(QueueJobError, match="archive_only"):
        parse_queue_job(
            expected.to_json().replace('"archive_only":true', '"archive_only":"true"')
        )


@pytest.mark.parametrize(
    "content,match",
    [
        ("folder/packet.zip", "bare names"),
        ('{"name":"packet.zip"}', "account"),
        (
            '{"account":"a","container":"c","name":"n","size_bytes":1,'
            '"etag":"e"}',
            "source_alias",
        ),
        (
            '{"account":"a","container":"c","name":"n",'
            '"source_alias":"gov-primary","size_bytes":1}',
            "ETag or version",
        ),
        (
            '{"account":"a","container":"c","name":"n",'
            '"source_alias":"gov-primary","size_bytes":-1,'
            '"etag":"e"}',
            "cannot be negative",
        ),
        (
            '{"account":"a","container":"c","name":"https://bad/sas?x=1",'
            '"source_alias":"gov-primary","size_bytes":1,"etag":"e"}',
            "credentials",
        ),
    ],
)
def test_queue_parser_rejects_mutable_or_incomplete_jobs(content, match):
    with pytest.raises(QueueJobError, match=match):
        parse_queue_job(content)


def test_visibility_renews_by_sixty_seconds_and_ack_uses_latest_receipt():
    queue = FakeQueue()
    clock = Clock()
    with VisibilityLease(
        queue,
        message(),
        visibility_timeout_s=180,
        monotonic=clock,
        background=False,
    ) as lease:
        clock.value += 59.9
        assert not lease.renew_if_due()
        clock.value += 0.1
        assert lease.renew_if_due()
        assert lease.pop_receipt == "receipt-2"
        lease.ack_when_safe(ledger_ack_allowed=lambda: True)

    assert queue.update_calls == [("message-7", "receipt-1", 180)]
    assert queue.delete_calls == [("message-7", "receipt-2")]
    assert lease.acked


def test_configuration_cannot_renew_less_often_than_sixty_seconds():
    with pytest.raises(ValueError, match="within 60"):
        VisibilityLease(
            FakeQueue(),
            message(),
            visibility_timeout_s=300,
            renew_interval_s=61,
            background=False,
        )


def test_renewal_failure_is_raised_and_prevents_ack():
    queue = FakeQueue()
    queue.fail_renewal = RuntimeError("queue unavailable")
    clock = Clock()
    lease = VisibilityLease(
        queue,
        message(),
        visibility_timeout_s=180,
        renew_interval_s=10,
        monotonic=clock,
        background=False,
    )

    with pytest.raises(QueueRenewalError, match="renewal failed"):
        with lease:
            clock.value += 10
            lease.renew_if_due()

    assert isinstance(lease.renewal_error, RuntimeError)
    assert queue.delete_calls == []


def test_ack_refusal_and_poison_quarantine_failure_leave_message_for_retry():
    queue = FakeQueue()
    with VisibilityLease(
        queue,
        message(),
        visibility_timeout_s=30,
        renew_interval_s=10,
        background=False,
    ) as lease:
        with pytest.raises(QueueAckRefused):
            lease.ack_when_safe(
                ledger_ack_allowed=lambda: False,
                quarantine_verified=lambda: False,
            )
    assert queue.delete_calls == []

    queue = FakeQueue()
    expected = RuntimeError("quarantine verification failed")
    with pytest.raises(RuntimeError, match="quarantine verification failed"):
        with VisibilityLease(
            queue,
            message(),
            visibility_timeout_s=30,
            renew_interval_s=10,
            background=False,
        ) as lease:
            lease.ack_when_safe(
                ledger_ack_allowed=lambda: False,
                quarantine_verified=lambda: (_ for _ in ()).throw(expected),
            )
    assert queue.delete_calls == []


def test_verified_quarantine_is_the_only_poison_alternative_to_ledger_ack():
    queue = FakeQueue()
    calls = []
    with VisibilityLease(
        queue,
        message(),
        visibility_timeout_s=30,
        renew_interval_s=10,
        background=False,
    ) as lease:
        lease.ack_when_safe(
            ledger_ack_allowed=lambda: False,
            quarantine_verified=lambda: calls.append("verified") or True,
        )

    assert calls == ["verified"]
    assert queue.delete_calls == [("message-7", "receipt-1")]


def test_handoff_sends_before_ack_and_uses_the_current_receipt():
    queue = FakeQueue()
    calls = []
    with VisibilityLease(
        queue,
        message(),
        visibility_timeout_s=30,
        renew_interval_s=10,
        background=False,
    ) as lease:
        lease.handoff_and_ack(
            lambda: calls.append("sent")
            if not queue.delete_calls
            else pytest.fail("source ACK preceded destination send")
        )

    assert calls == ["sent"]
    assert queue.delete_calls == [("message-7", "receipt-1")]
    assert lease.acked


def test_failed_handoff_send_leaves_the_source_message_unacknowledged():
    queue = FakeQueue()
    with pytest.raises(RuntimeError, match="destination unavailable"):
        with VisibilityLease(
            queue,
            message(),
            visibility_timeout_s=30,
            renew_interval_s=10,
            background=False,
        ) as lease:
            lease.handoff_and_ack(
                lambda: (_ for _ in ()).throw(
                    RuntimeError("destination unavailable")
                )
            )

    assert queue.delete_calls == []
    assert not lease.acked


def test_handoff_ack_failure_leaves_a_safe_destination_duplicate():
    class DeleteFailureQueue(FakeQueue):
        def delete_message(self, message_id, *, pop_receipt):
            super().delete_message(message_id, pop_receipt=pop_receipt)
            raise RuntimeError("source delete failed")

    queue = DeleteFailureQueue()
    calls = []
    with pytest.raises(RuntimeError, match="source delete failed"):
        with VisibilityLease(
            queue,
            message(),
            visibility_timeout_s=30,
            renew_interval_s=10,
            background=False,
        ) as lease:
            lease.handoff_and_ack(lambda: calls.append("sent"))

    assert calls == ["sent"]
    assert queue.delete_calls == [("message-7", "receipt-1")]
    assert not lease.acked
