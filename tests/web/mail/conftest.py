"""Fixtures of the Mail tests."""

from __future__ import annotations

import pytest_asyncio

from ..harness import WebFactory
from .helpers import Mail


@pytest_asyncio.fixture
async def mail_web(make_web: WebFactory):
    """``(harness, mail)``: a signed-in user (alice) with a mailbox to fill."""
    harness = await make_web()
    return harness, Mail(harness)
