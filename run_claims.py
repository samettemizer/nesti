"""
run_claims.py – the orchestrator's own issue locks, recorded in Redis.

Key schema:
    nesti:claim:{host/project}:{issue_id}  →  JSON {"instance", "run_id", "workspace", "t"}
    (the project is ``forge.identity()``: iids repeat across projects)

node_setup records a claim after its verified lock and node_cleanup deletes it
once the lock is gone, so a claim that outlives its process marks a lock the
orchestrator took and never finished (SIGKILL, container recreate). MCP clients
set the same label but never record a claim, so recovery never releases theirs.

No TTL: a claim must survive any downtime; recovery deletes stale ones. No
in-memory fallback either: a claim that dies with the process is worthless.
Nothing here raises; without Redis every call reports failure.

The current run id (TaskEngine sets it around graph.invoke) labels every sandbox
container and network the runners create as ``nesti.run=<run_id>``, so recovery
can remove a killed run's leftovers by that label alone. MCP processes never set it.

The orchestrator lease makes one orchestrator per project on one Redis:
    nesti:lease:{host/project}  →  instance id, PX LEASE_TTL_SECONDS
TaskEngine takes it before every poll and renews it from a daemon thread; every
write compares the holder first, so no instance ever extends or deletes another's
lease. MCP processes never take it.
"""

import json
import logging
import os
import time

import redis

import forge

logger = logging.getLogger(__name__)

_DEFAULT_REDIS_URL = "redis://nesti-redis:6379/0"
_KEY_PREFIX = "nesti:claim:"
_LEASE_PREFIX = "nesti:lease:"
LEASE_TTL_SECONDS = 60

# KEYS[1] lease key, ARGV[1] instance id, ARGV[2] TTL in ms. Take a free lease or
# extend our own; returns the holder.
_LEASE_ACQUIRE = """
if redis.call('set', KEYS[1], ARGV[1], 'NX', 'PX', ARGV[2]) then return ARGV[1] end
local holder = redis.call('get', KEYS[1])
if holder == ARGV[1] then redis.call('pexpire', KEYS[1], ARGV[2]) end
return holder
"""
# Extend the lease only while it is still ours; never sets a missing key. 1 = extended.
_LEASE_RENEW = """
if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('pexpire', KEYS[1], ARGV[2]) end
return 0
"""
# Delete the lease only while it is still ours.
_LEASE_RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end
return 0
"""

_redis = None  # None = not tried yet, False = unavailable for this process
RUN_LABEL = "nesti.run"
_current = ""  # run id of the orchestrator run in progress; one issue at a time, one thread


def set_current(run_id: str) -> None:
    """Mark *run_id* as the run in progress ("" when none)."""
    global _current  # pylint: disable=global-statement
    _current = run_id


def sandbox_labels() -> dict[str, str]:
    """Docker labels for a sandbox resource of the run in progress; {} outside a run."""
    return {RUN_LABEL: _current} if _current else {}


def _client():
    global _redis  # pylint: disable=global-statement
    if _redis is None:
        try:
            _redis = redis.from_url(os.environ.get("REDIS_URL", _DEFAULT_REDIS_URL),
                                    decode_responses=True, socket_connect_timeout=3)
            _redis.ping()
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("Run claims disabled – Redis unavailable: %s", exc)
            _redis = False
    return None if _redis is False else _redis


def _prefix() -> str:
    return f"{_KEY_PREFIX}{forge.identity()}:"


def record(issue_id: int, instance: str, run_id: str, workspace: str = "") -> bool:
    """Record this run's claim on *issue_id* with its *workspace*; False without Redis."""
    client = _client()
    if client is None:
        return False
    try:
        client.set(f"{_prefix()}{issue_id}", json.dumps(
            {"instance": instance, "run_id": run_id, "workspace": workspace, "t": time.time()}))
        return True
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("Run claim for issue #%s not recorded: %s", issue_id, exc)
        return False


def get(issue_id: int) -> dict | None:
    """The claim on *issue_id*, or None (none recorded, or no Redis)."""
    client = _client()
    if client is None:
        return None
    try:
        raw = client.get(f"{_prefix()}{issue_id}")
        claim = json.loads(raw) if raw else None
        return claim if isinstance(claim, dict) else None
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("Run claim for issue #%s unreadable: %s", issue_id, exc)
        return None


def delete(issue_id: int) -> bool:
    """Delete the claim on *issue_id*; False without Redis."""
    client = _client()
    if client is None:
        return False
    try:
        client.delete(f"{_prefix()}{issue_id}")
        return True
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("Run claim for issue #%s not deleted: %s", issue_id, exc)
        return False


def _lease_key() -> str:
    return f"{_LEASE_PREFIX}{forge.identity()}"


def lease_acquire(instance: str) -> str | None:
    """Take this project's orchestrator lease (or extend our own); the holder's id, None without Redis."""
    client = _client()
    if client is None:
        return None
    try:
        holder = client.eval(_LEASE_ACQUIRE, 1, _lease_key(), instance, LEASE_TTL_SECONDS * 1000)
        return holder or None
    except Exception as exc:  # pylint: disable=broad-except
        logger.debug("Orchestrator lease not acquired: %s", exc)
        return None


def lease_renew(instance: str) -> bool | None:
    """Extend *instance*'s lease; False when it is no longer ours (expired or taken), None without Redis."""
    client = _client()
    if client is None:
        return None
    try:
        return bool(client.eval(_LEASE_RENEW, 1, _lease_key(), instance, LEASE_TTL_SECONDS * 1000))
    except Exception as exc:  # pylint: disable=broad-except
        logger.debug("Orchestrator lease not renewed: %s", exc)
        return None


def lease_release(instance: str) -> bool:
    """Delete *instance*'s lease when it is still ours; False otherwise or without Redis."""
    client = _client()
    if client is None:
        return False
    try:
        return bool(client.eval(_LEASE_RELEASE, 1, _lease_key(), instance))
    except Exception as exc:  # pylint: disable=broad-except
        logger.debug("Orchestrator lease not released: %s", exc)
        return False


def claims() -> dict[int, dict] | None:
    """Every recorded claim of this project by issue id; None without Redis."""
    client = _client()
    if client is None:
        return None
    prefix = _prefix()
    found: dict[int, dict] = {}
    try:
        for key in client.scan_iter(match=f"{prefix}*"):
            suffix = key[len(prefix):]
            if not suffix.isdigit():
                continue
            raw = client.get(key)
            try:
                claim = json.loads(raw) if raw else {}
            except ValueError:
                claim = {}
            found[int(suffix)] = claim if isinstance(claim, dict) else {}
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("Run claims unreadable: %s", exc)
        return None
    return found
