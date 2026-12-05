"""Process-local approval admission. No database and no waiting."""

import asyncio

import pytest
from forgeflow.approval_admission import ApprovalAdmission, approval_admission_limit
from forgeflow.errors import ApprovalOverloadedError, ApprovalUnavailableError


def test_default_pool_admits_seven_approvals() -> None:
    assert approval_admission_limit(5, 10) == 7
    admission = ApprovalAdmission(5, 10)
    permits = [admission.acquire() for _ in range(7)]
    with pytest.raises(ApprovalOverloadedError) as caught:
        admission.acquire()
    assert caught.value.status_code == 503
    assert caught.value.code == "approval_overloaded"
    assert caught.value.message == "Approval processing is at capacity"
    for permit in permits:
        permit.release()
    assert admission.in_use == 0
    replacement = admission.acquire()
    replacement.release()
    replacement.release()
    assert admission.in_use == 0


def test_pool_of_two_admits_one_approval() -> None:
    assert approval_admission_limit(2, 0) == 1


def test_pool_of_one_is_unavailable() -> None:
    assert approval_admission_limit(1, 0) == 0
    admission = ApprovalAdmission(1, 0)
    with pytest.raises(ApprovalUnavailableError) as caught:
        admission.acquire()
    assert caught.value.status_code == 503
    assert caught.value.code == "approval_unavailable"
    assert admission.in_use == 0


def test_limiters_do_not_share_counters() -> None:
    first = ApprovalAdmission(5, 10)
    second = ApprovalAdmission(5, 10)
    permit = first.acquire()
    assert first.in_use == 1
    assert second.in_use == 0
    permit.release()


def test_release_runs_when_the_body_fails() -> None:
    admission = ApprovalAdmission(5, 10)

    def decide() -> None:
        permit = admission.acquire()
        try:
            raise RuntimeError("decision failed")
        finally:
            permit.release()

    with pytest.raises(RuntimeError, match="decision failed"):
        decide()
    assert admission.in_use == 0


@pytest.mark.asyncio
async def test_cancellation_before_acquire_takes_no_permit() -> None:
    admission = ApprovalAdmission(5, 10)
    started = asyncio.Event()

    async def wait_then_acquire() -> None:
        started.set()
        await asyncio.sleep(30)
        admission.acquire()

    task = asyncio.create_task(wait_then_acquire())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert admission.in_use == 0


@pytest.mark.asyncio
async def test_cancellation_after_acquire_releases_the_permit() -> None:
    admission = ApprovalAdmission(5, 10)
    held = asyncio.Event()

    async def hold() -> None:
        permit = admission.acquire()
        held.set()
        try:
            await asyncio.sleep(30)
        finally:
            permit.release()

    task = asyncio.create_task(hold())
    await held.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert admission.in_use == 0
