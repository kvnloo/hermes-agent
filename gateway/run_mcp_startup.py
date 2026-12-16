"""Bound concurrent startup discovery while preserving per-profile context."""

import asyncio
import contextlib
import time
from collections import defaultdict


async def discover_profile_tools(homes, profile_scope, discover_mcp_tools, logger):
    """Wait for all homes, logging each failure without skipping the remaining profiles."""
    from hermes_startup_watchdog import report_startup_progress
    from tools.mcp.runtime import discovery_pass_lease_seconds

    from tools.mcp.manager import shareable_route_keys

    lease_s = discovery_pass_lease_seconds()
    limit = asyncio.Semaphore(4)
    # A connection is borrowable only once live, so profiles that could share one take turns.
    route_locks = defaultdict(asyncio.Lock)

    def scoped(home, call):
        with profile_scope(home):
            return call()

    async def discover_one(profile_name, profile_home):
        started = time.monotonic()
        try:
            async with contextlib.AsyncExitStack() as held:
                for key in await asyncio.to_thread(scoped, profile_home, shareable_route_keys):
                    await held.enter_async_context(route_locks[key])
                async with limit:
                    report_startup_progress(lease_s, phase=f"mcp_discovery:{profile_name}")
                    started = time.monotonic()
                    logger.info("MCP tool discovery starting for profile '%s'", profile_name)
                    await asyncio.to_thread(scoped, profile_home, discover_mcp_tools)
        except Exception:
            logger.warning("MCP tool discovery failed for profile '%s' after %.2fs", profile_name, time.monotonic() - started, exc_info=True)
        else:
            logger.info("MCP tool discovery finished for profile '%s' in %.2fs", profile_name, time.monotonic() - started)

    async with asyncio.TaskGroup() as group:
        for profile_name, profile_home in homes:
            group.create_task(discover_one(profile_name, profile_home))
