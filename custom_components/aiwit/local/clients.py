"""Who may connect to the servers of the full-local mode, and how often."""

from __future__ import annotations

import asyncio

from .dns import is_local_client


class ClientLimit:
    """Keeps the connections of a server to local clients, in total and for each host."""

    def __init__(self, total: int, per_host: int) -> None:
        self._total = total
        self._per_host = per_host
        self._clients: dict[asyncio.Task, str] = {}

    def admit(self, writer: asyncio.StreamWriter) -> bool:
        """Count the connection that the current task serves unless it is one too many."""
        peer = writer.get_extra_info("peername")
        hosts = list(self._clients.values())
        if (
            not peer
            or not is_local_client(peer[0])
            or len(hosts) >= self._total
            or hosts.count(peer[0]) >= self._per_host
        ):
            return False
        self._clients[asyncio.current_task()] = peer[0]
        return True

    def release(self) -> None:
        """Forget the connection of the current task."""
        self._clients.pop(asyncio.current_task(), None)

    async def cancel(self) -> None:
        """End every connection."""
        tasks = list(self._clients)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
