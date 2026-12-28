"""Canned replies for two fictitious projects. No archive or external actions."""
from __future__ import annotations

import hashlib
from types import MappingProxyType

PROJECTS = (("Практикум", "p1", "area-a"), ("Практикум", "p2", "area-b"))
# The caller may mutate even the original examples. Keep independent rules.
_LOCAL = MappingProxyType(dict(project_id="p1", area_ref="area-a", actor="student",
                               recipient="student", branch="lesson", purpose="review"))
_TRANSFER = MappingProxyType(dict(_LOCAL, recipient="successor", purpose="handoff"))
_SECOND = MappingProxyType(dict(_LOCAL, project_id="p2", area_ref="area-b"))

LOCAL = dict(_LOCAL, generation=1)
TRANSFER = dict(_TRANSFER, generation=1)
SECOND = dict(_SECOND, generation=1)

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
        self._generation = 0
        self._binding = None

    def _current(self, request):
        """One sequential caller supplies the live context at both boundaries."""
        generation = request["generation"]
        if type(generation) is not int or generation <= 0 or generation < self._generation:
            return False
        binding = {key: request[key] for key in _LOCAL}
        if generation > self._generation:
            self._generation = generation
            self._binding = binding
        return binding == self._binding

    def prepare(self, request):
        if not self._current(request):
            return None
        ticket = object()
        self._tickets = {ticket: request.copy()}  # Only the last request is outstanding.
        return ticket

    def deliver(self, ticket, request):
        denied = {"status": "unavailable"}
        original = self._tickets.pop(ticket, None)
        if original is None or not self._current(request) or original != request or self.revoked:
            return denied
        action, ref = request["action"], request["ref"]

        def matches(binding, verb, term="", source=""):
            return request == dict(binding, generation=self._generation, version=self.version,
                                   action=verb, query=term, ref=source)

        if matches(_LOCAL, "search", "навес"):
            return {"status": "ok", "entries": _entries()[:1]}
        if matches(_SECOND, "search", "навес"):
            return {"status": "ok", "entries": [_entry("QUESTION", "Юрий", "Где хранить навес?")]}
        if ref in SOURCES and matches(_LOCAL, "read", source=ref):
            return {"status": "ok", "fragment": _fragment(ref)}
        if matches(_LOCAL, "handoff"):
            return {"status": "ok", "entries": _entries()}
        if action in ("handoff", "export") and matches(_TRANSFER, action):
            return {"status": "ok", "entries": [_entry("DECISION", "Мира", "Поставить лотки под навес.")]}
        return denied
