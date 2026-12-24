import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from src.vkbot.membership import MembershipCache


@pytest.mark.asyncio
async def test_negative_cache_starts_on_repeat_and_allows_one_explicit_refresh(monkeypatch):
    clock = Mock(return_value=100)
    monkeypatch.setattr("src.vkbot.membership.monotonic", clock)
    vk = AsyncMock(side_effect=[False, False, False, True, False])
    membership = MembershipCache(negative_ttl=20)
    assert await membership.check(11, vk) is False
    assert await membership.check(11, vk) is False
    assert await membership.check(11, vk) is None
    assert vk.await_count == 2
    assert await membership.check(11, vk, refresh=True) is False
    assert await membership.check(11, vk, refresh=True) is None
    clock.return_value = 110
    assert await membership.check(11, vk) is None
    assert vk.await_count == 3
    clock.return_value = 120
    assert await membership.check(11, vk) is True
    assert await membership.check(11, vk) is False
    assert vk.await_count == 5


@pytest.mark.asyncio
async def test_subscription_event_clears_the_negative_cache():
    vk = AsyncMock(side_effect=[False, False, True])
    membership = MembershipCache(negative_ttl=20)
    assert await membership.check(11, vk) is False
    assert await membership.check(11, vk) is False
    membership.invalidate(11)
    assert await membership.check(11, vk) is True
    assert vk.await_count == 3


@pytest.mark.asyncio
async def test_first_negative_answer_does_not_delay_a_new_member():
    vk = AsyncMock(side_effect=[False, True])
    membership = MembershipCache(negative_ttl=20)
    assert await membership.check(11, vk) is False
    assert await membership.check(11, vk) is True
    assert vk.await_count == 2


@pytest.mark.asyncio
async def test_explicit_checks_are_independently_limited_even_for_members(monkeypatch):
    clock = Mock(return_value=100)
    monkeypatch.setattr("src.vkbot.membership.monotonic", clock)
    vk = AsyncMock(return_value=True)
    membership = MembershipCache(negative_ttl=0)
    assert await membership.check(11, vk, refresh=True) is True
    assert await membership.check(11, vk, refresh=True) is None
    assert await membership.check(22, vk, refresh=True) is True
    assert await membership.check(11, vk) is True
    clock.return_value = 109.99
    assert await membership.check(11, vk, refresh=True) is None
    assert vk.await_count == 3
    clock.return_value = 110
    assert await membership.check(11, vk, refresh=True) is True
    assert vk.await_count == 4


@pytest.mark.asyncio
async def test_independent_membership_checks_do_not_wait_for_each_other():
    started, release = asyncio.Event(), asyncio.Event()
    membership = MembershipCache(negative_ttl=20)

    async def slow() -> bool:
        started.set()
        await release.wait()
        return False

    async with asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(membership.check(11, slow))
        await started.wait()
        try:
            assert await asyncio.wait_for(membership.check(22, AsyncMock(return_value=True)), 1) is True
            assert not pending.done()
        finally:
            release.set()
