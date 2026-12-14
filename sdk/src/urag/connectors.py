"""Connector contract. Checkpoint is durable only after an entire successful scan."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from croniter import croniter

from .runtime import digest, dump
from .types import Change, Error, Source, Text


@dataclass
class Page:
    changes: list[Change]
    next_page: str | None
    checkpoint: str | None
    authoritative: bool = False


class Connector(Protocol):
    """Raise DocumentError only for permanent file faults. Owned adapters may define async aclose/close."""

    async def test(self, spec: Source) -> None: ...
    async def page(
        self, spec: Source, since: str | None, token: str | None, external_id: str | None
    ) -> Page: ...
    async def read(self, spec: Source, change: Change) -> bytes: ...


def next_run(schedule, now=None):
    now = now or datetime.now(UTC)
    if schedule.mode == "interval":
        return now + timedelta(seconds=schedule.seconds)
    if schedule.mode == "cron":
        local = now.astimezone(ZoneInfo(schedule.timezone))
        return croniter(schedule.cron, local).get_next(datetime)
    return None


class Sample:
    """Small public-data connector. It cannot access URLs, environment secrets or arbitrary files."""

    def records(self, spec):
        records = spec.options.get("documents", [])
        if not isinstance(records, list) or len(records) > 500:
            raise Error("invalid_sample")
        ids = set()
        for record in records:
            if record.get("deleted"):
                change, body = Change.model_validate(record), b""
            else:
                text = Text.model_validate(record)
                fields = text.model_dump(mode="json")
                value = fields.pop("text")
                body = (value if isinstance(value, str) else dump(value)).encode()
                change = Change(**fields, digest=digest(body))
            if change.external_id in ids:
                raise Error("duplicate_source_id")
            ids.add(change.external_id)
            if change.external_id.startswith(spec.scope):
                yield change, body

    async def test(self, spec):
        list(self.records(spec))

    async def page(self, spec, since, token, external_id):
        old = json.loads(since) if since else {}
        current = {}
        changes = []
        for ch, _ in self.records(spec):
            previous = old.get(ch.external_id, [0, False])
            if isinstance(previous, int):
                previous = [previous, False]
            # Deletion wins when the source retracts the published version itself.
            revision = [ch.version, ch.deleted]
            current[ch.external_id] = max(previous, revision)
            if external_id and external_id != ch.external_id:
                continue
            if external_id or revision > previous:
                changes.append(ch)
        if external_id and not changes:
            raise Error("source_document_missing", 404)
        start = int(token or "0")
        end = start + 32
        return Page(
            changes[start:end],
            str(end) if end < len(changes) else None,
            dump(current),
            authoritative=since is None and external_id is None,
        )

    async def read(self, spec, change):
        for ch, body in self.records(spec):
            if ch == change:
                return body
        raise Error("source_changed", 409)
