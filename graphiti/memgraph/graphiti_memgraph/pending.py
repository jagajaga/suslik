# SPDX-License-Identifier: AGPL-3.0-only
"""What the assistant saves to memory, kept on disk until it is in the graph.

graphiti-mcp's add_memory answers at once and extracts in the background from a queue held in memory: a restart
lost whatever was queued, and an episode whose extraction failed was gone. patch_graphiti.py swaps the server's
QueueService for `durable(QueueService)`:

  * every episode is first written to the spool (GRAPH_MCP_PENDING_DIR, default /pending, a volume), one 0600
    JSON file, and the file goes only once graphiti has saved the episode;
  * at start the server queues what the spool still holds, oldest first, each in its own group as before;
  * before an episode starts, `hold()` may make it wait: on the Claude subscription while the memory jobs' share
    of the week is used up, past the hard stop, after a 429 or a rejection (subscription.held). It waits until the
    pause ends, looking again every GRAPH_MCP_PENDING_POLL_S (300 s), so a cap the owner raises takes effect;
  * an episode refused part-way by the cap (a call refused for the hard stop or a 429) starts again from the top
    once the pause ends: graphiti writes nothing before the episode's last step;
  * an episode with no extraction model (no key) stays in the spool and is tried again at the next start, when a
    key may have been added;
  * any other failure moves the file to failed/ (kept, never retried: one bad episode must not block its queue).

Standard library only at import time; graphiti's EpisodeType is imported when a spooled episode is replayed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid as uuidlib
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("graphiti_memgraph.pending")

DEFAULT_DIR = "/pending"
DEFAULT_POLL_S = 300.0
RETRY_AFTER_REFUSAL_S = 30.0
# graphiti_memgraph.clients.ExtractionKeyMissing and subscription_llm.CapPausedCall, by name: neither module is
# importable here without graphiti-core (the tests of this module run without it).
NO_KEY_ERRORS = frozenset({"ExtractionKeyMissing"})
CAP_ERRORS = frozenset({"CapPausedCall"})


class Spool:
    """One JSON file per episode not yet in the graph. A spool that cannot be written still lets the episode
    through, in memory only, as before (logged)."""

    def __init__(self, root, clock=time.time):
        self.root = Path(root)
        self.clock = clock

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        return cls(env.get("GRAPH_MCP_PENDING_DIR") or DEFAULT_DIR)

    def put(self, item: dict) -> Path | None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            os.chmod(self.root, 0o700)
            path = self.root / f"{time.time_ns():020d}-{uuidlib.uuid4().hex[:8]}.json"
            tmp = path.with_name("." + path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(item, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return path
        except OSError as exc:
            log.error("memory save not kept on disk (%s): it is queued in memory only, and lost on a restart", exc)
            return None

    def items(self) -> list[tuple[Path, dict]]:
        """What the spool holds, oldest first; unreadable files move to failed/."""
        try:
            paths = sorted(p for p in self.root.glob("*.json") if p.is_file())
        except OSError:
            return []
        out = []
        for path in paths:
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(item, dict) or not isinstance(item.get("episode_body"), str):
                    raise ValueError("not an episode")
            except (OSError, ValueError) as exc:
                self.fail(path, f"unreadable: {exc}")
                continue
            out.append((path, item))
        return out

    def done(self, path: Path | None) -> None:
        if path is not None:
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def fail(self, path: Path | None, why: str) -> None:
        if path is None:
            return
        failed = self.root / "failed"
        try:
            failed.mkdir(exist_ok=True)
            os.replace(path, failed / path.name)
            (failed / (path.stem + ".error.txt")).write_text(why[:2000] + "\n", encoding="utf-8")
        except OSError as exc:
            log.error("could not move %s to failed/: %s", path.name, exc)


def _default_hold():
    from . import subscription
    return subscription.held()


def _default_done():
    from . import subscription
    subscription.episode_done()


def episode_item(group_id, name, content, source_description, episode_type, uuid, queued_at: float) -> dict:
    return {"group_id": group_id, "name": name, "episode_body": content, "source_description": source_description,
            "source": getattr(episode_type, "name", None) or str(episode_type or "text"), "uuid": uuid,
            "queued_at": queued_at}


def episode_type_of(name: str):
    from graphiti_core.nodes import EpisodeType
    try:
        return EpisodeType[str(name or "text").lower()]
    except KeyError:
        return EpisodeType.text


async def run_episode(client, item: dict, path, spool: Spool, *, episode_type=None, entity_types=None,
                      hold=_default_hold, done=_default_done, sleep=asyncio.sleep, clock=time.time,
                      poll_s: float = DEFAULT_POLL_S) -> str:
    """Wait while the cap holds, then extract and save one episode. 'saved', 'kept' (no key: tried at the next
    start) or raises (moved to failed/)."""
    said = None
    while True:
        while (h := hold()) is not None:
            reason, until = h
            if said != (reason, until):
                log.warning("memory save %r waits: %s; goes on %s", item.get("name"), reason,
                            time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(until)) if until else "when it allows")
                said = (reason, until)
            left = (until - clock()) if until else poll_s
            await sleep(max(1.0, min(poll_s, left)))
        try:
            await client.add_episode(
                name=item.get("name") or "memory",
                episode_body=item["episode_body"],
                source_description=item.get("source_description") or "",
                source=episode_type if episode_type is not None else episode_type_of(item.get("source")),
                group_id=item["group_id"],
                reference_time=datetime.fromtimestamp(float(item.get("queued_at") or clock()), timezone.utc),
                entity_types=entity_types,
                uuid=item.get("uuid") or None,
            )
        except Exception as exc:  # noqa: BLE001 - every failure is sorted below
            kind = type(exc).__name__
            if kind in CAP_ERRORS:
                log.warning("memory save %r refused by the subscription cap part-way: %s; it starts again when "
                            "the cap allows", item.get("name"), exc)
                await sleep(RETRY_AFTER_REFUSAL_S)
                continue
            if kind in NO_KEY_ERRORS:
                log.error("memory save %r kept for later: %s", item.get("name"), exc)
                return "kept"
            spool.fail(path, f"{kind}: {exc}")
            raise
        spool.done(path)
        try:
            done()
        except Exception as exc:  # noqa: BLE001 - counting is a statistic, never a reason to fail the save
            log.warning("could not count the episode on the subscription cap: %s", exc)
        return "saved"


def durable(base, *, spool: Spool | None = None, hold=None, done=None, sleep=None, clock=time.time,
            poll_s: float | None = None):
    """graphiti-mcp's QueueService, with every episode kept on disk until it is saved and held while the cap is."""

    class DurableQueueService(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._spool = spool or Spool.from_env()
            self._hold = hold or _default_hold
            self._done = done or _default_done
            self._sleep = sleep or asyncio.sleep
            self._poll_s = poll_s if poll_s is not None else float(
                os.environ.get("GRAPH_MCP_PENDING_POLL_S") or DEFAULT_POLL_S)

        async def initialize(self, graphiti_client):
            await super().initialize(graphiti_client)
            kept = self._spool.items()
            for path, item in kept:
                await self._queue(item, path)
            if kept:
                log.info("queued %d memory save(s) kept from before the restart", len(kept))

        async def add_episode(self, group_id, name, content, source_description, episode_type, entity_types,
                              uuid):
            if self._graphiti_client is None:
                raise RuntimeError("Queue service not initialized. Call initialize() first.")
            item = episode_item(group_id, name, content, source_description, episode_type, uuid, clock())
            path = self._spool.put(item)
            return await self._queue(item, path, episode_type=episode_type, entity_types=entity_types)

        async def _queue(self, item, path, episode_type=None, entity_types=None):
            async def process():
                await run_episode(self._graphiti_client, item, path, self._spool, episode_type=episode_type,
                                  entity_types=entity_types, hold=self._hold, done=self._done, sleep=self._sleep,
                                  clock=clock, poll_s=self._poll_s)
            return await self.add_episode_task(item["group_id"], process)

    DurableQueueService.__name__ = DurableQueueService.__qualname__ = base.__name__
    return DurableQueueService
