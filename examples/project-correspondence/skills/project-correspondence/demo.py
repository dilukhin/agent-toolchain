"""Canned replies for two fictitious projects. No archive or external actions."""
from __future__ import annotations

import hashlib

PROJECTS = (("Практикум", "p1", "area-a"), ("Практикум", "p2", "area-b"))
LOCAL = dict(project_id="p1", area_ref="area-a", actor="student", recipient="student",
             branch="lesson", purpose="review", generation=1)
TRANSFER = dict(LOCAL, recipient="successor", purpose="handoff")
SECOND = dict(LOCAL, project_id="p2", area_ref="area-b")

SOURCES = {
    "e-01": ("r2", "Первый опыт. ", "В тени ростки сохнут медленнее."),
    "e-02": ("r1", "Второй опыт. ", "Под навесом почва осталась влажной."),
    "e-03": ("r1", "План. ", "Сравнить полив утром и вечером."),
}


def _entry(kind, author, text, *refs):
    return {"kind": kind, "author": author, "text": text, "evidence": list(refs)}


def _entries():
    return [
        _entry("DECISION", "Мира", "Поставить лотки под навес.", "e-01", "e-02"),
        _entry("QUESTION", "Илья", "Когда лучше поливать?", "e-02", "e-03"),
        _entry("COMMITMENT", "Мира", "Сравню два режима полива.", "e-03"),
    ]


def _fragment(ref):
    revision, prefix, text = SOURCES[ref]
    return {"ref": ref, "revision": revision, "start": len(prefix), "end": len(prefix + text),
            "normalization": "nfc-lf-v1", "extractor": "codepoints-v1",
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "text": text}


class Provider:
    version = "0.1"

    def __init__(self):
        self.revoked = False
        self._tickets = {}

    def prepare(self, request):
        ticket = object()
        self._tickets = {ticket: request.copy()}  # Only the last request is outstanding.
        return ticket

    def deliver(self, ticket, request):
        denied = {"status": "unavailable"}
        if self._tickets.pop(ticket, None) != request or self.revoked:
            return denied
        action, ref = request["action"], request["ref"]

        def matches(binding, verb, term="", source=""):
            return request == dict(binding, version=self.version, action=verb, query=term, ref=source)

        if matches(LOCAL, "search", "навес"):
            return {"status": "ok", "entries": _entries()[:1]}
        if matches(SECOND, "search", "навес"):
            return {"status": "ok", "entries": [_entry("QUESTION", "Юрий", "Где хранить навес?")]}
        if ref in SOURCES and matches(LOCAL, "read", source=ref):
            return {"status": "ok", "fragment": _fragment(ref)}
        if matches(LOCAL, "handoff"):
            return {"status": "ok", "entries": _entries()}
        if action in ("handoff", "export") and matches(TRANSFER, action):
            return {"status": "ok", "entries": [_entry("DECISION", "Мира", "Поставить лотки под навес.")]}
        return denied
