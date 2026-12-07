"""Stage 12: Qdrant collection snapshots (a fake client, no server)."""

from __future__ import annotations

from types import SimpleNamespace

from hr_assistant.scripts.qdrant_snapshot import run


class Client:
    def __init__(self):
        self.items = [SimpleNamespace(name=f"s{n}", creation_time=f"2026-12-0{n}", size=1) for n in (1, 3, 2)]
        self.deleted: list[str] = []

    async def create_snapshot(self, collection_name):
        return SimpleNamespace(name=f"{collection_name}-new")

    async def list_snapshots(self, collection_name):
        return list(self.items)

    async def delete_snapshot(self, collection_name, snapshot_name):
        self.deleted.append(snapshot_name)


async def test_create_list_and_prune_keep_the_newest():
    client = Client()
    assert await run(client, "c", "create", 1) == ["created c-new"]
    assert [line.split()[0] for line in await run(client, "c", "list", 1)] == ["s3", "s2", "s1"]
    await run(client, "c", "prune", 2)
    assert client.deleted == ["s1"]
