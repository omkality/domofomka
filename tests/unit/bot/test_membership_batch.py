import asyncio
from unittest.mock import Mock, call

import pytest

from src.vkbot.membership import MembershipBatch


@pytest.mark.asyncio
async def test_batch_matches_user_ids_and_does_not_cache_subscription():
    vk = Mock(side_effect=[[{"user_id": 22, "member": 0}, {"user_id": 11, "member": 1}], 1])
    membership = MembershipBatch(vk, "100")
    try:
        assert await asyncio.gather(membership.check(11), membership.check(22)) == [True, False]
        assert await membership.check(22) is True
        assert vk.call_args_list == [call(group_id="100", user_ids="11,22"), call(group_id="100", user_id=22)]
    finally:
        await membership.close()


@pytest.mark.asyncio
async def test_batch_checks_a_missing_user_separately_and_never_uses_an_unrelated_result():
    vk = Mock(side_effect=[[{"user_id": 11, "member": 1}, {"user_id": 33, "member": 1}], 0])
    membership = MembershipBatch(vk, "100")
    try:
        assert await asyncio.gather(membership.check(11), membership.check(22)) == [True, False]
        assert vk.call_args_list == [call(group_id="100", user_ids="11,22"), call(group_id="100", user_id=22)]
    finally:
        await membership.close()


@pytest.mark.asyncio
async def test_batch_rate_limit_is_not_followed_by_per_user_calls():
    class RateLimit(RuntimeError):
        code = 6

    error = RateLimit()
    vk = Mock(side_effect=error)
    membership = MembershipBatch(vk, "100")
    try:
        assert await asyncio.gather(membership.check(11), membership.check(22), return_exceptions=True) == [
            error,
            error,
        ]
        vk.assert_called_once_with(group_id="100", user_ids="11,22")
    finally:
        await membership.close()
