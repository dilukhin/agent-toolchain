"""One local request at a time. The trusted provider owns all admission decisions."""
from __future__ import annotations

import hashlib
import unicodedata

VERSION = "0.1"
KINDS = {"DECISION", "QUESTION", "COMMITMENT", "CONSTRAINT", "VERIFICATION"}
FIELDS = {"project_id", "area_ref", "actor", "recipient", "branch", "purpose"}


def _ready():
    # Replaced only by the installed core launcher after checking the whole bundle.
    return False


def _text(value):
    return type(value) is str and bool(value.strip())


def _request(binding, action, query, ref):
    if type(binding) is not dict or binding.keys() != FIELDS | {"generation"}:
        return None
    if not all(_text(binding[k]) for k in FIELDS):
        return None
    if type(binding["generation"]) is not int or binding["generation"] <= 0:
        return None
    if not _text(action) or action not in ("search", "read", "handoff", "export"):
        return None
    if type(query) is not str or type(ref) is not str:
        return None
    if not (_text(query) if action == "search" else query == ""):
        return None
    if not (_text(ref) if action == "read" else ref == ""):
        return None
    return dict(binding, version=VERSION, action=action, query=query, ref=ref)


def _entry(item):
    return (type(item) is dict and item.keys() == {"kind", "author", "text", "evidence"}
            and _text(item["kind"]) and item["kind"] in KINDS
            and _text(item["author"]) and _text(item["text"])
            and type(item["evidence"]) is list and all(map(_text, item["evidence"])))


def _valid(reply, request):
    if type(reply) is not dict or reply.get("status") != "ok":
        return False
    if request["action"] != "read":
        return (reply.keys() == {"status", "entries"} and type(reply["entries"]) is list
                and bool(reply["entries"]) and all(map(_entry, reply["entries"])))
    if reply.keys() != {"status", "fragment"}:
        return False
    part = reply["fragment"]
    keys = {"ref", "revision", "start", "end", "normalization", "extractor", "sha256", "text"}
    if type(part) is not dict or part.keys() != keys:
        return False
    text, start, end = part["text"], part["start"], part["end"]
    return (part["ref"] == request["ref"] and _text(part["revision"])
            and part["normalization"] == "nfc-lf-v1" and part["extractor"] == "codepoints-v1"
            and type(start) is int and type(end) is int and 0 <= start < end
            and type(text) is str and len(text) == end - start
            and "\r" not in text and unicodedata.normalize("NFC", text) == text
            and hashlib.sha256(text.encode("utf-8")).hexdigest() == part["sha256"])


class Client:
    def __init__(self, provider, binding):
        self._provider = provider
        self._binding = binding
        self._pending = None

    def readiness(self):
        """No provider data call. A compatible interface alone does not prove access."""
        files = _ready()
        interface = "absent" if self._provider is None else "unchecked"
        if files and self._provider is not None:
            interface = "incompatible"
            try:
                if (self._provider.version == VERSION and callable(self._provider.prepare)
                        and callable(self._provider.deliver)):
                    interface = "compatible"
            except Exception:
                pass  # Do not expose diagnostics from the provider.
        return {"files": files, "provider": interface,
                "local_read": "unverified" if interface == "compatible" else "unavailable",
                "import": "unsupported", "services": "not_requested"}

    def prepare(self, action, *, query="", ref=""):
        self._pending = None
        request = _request(self._binding, action, query, ref)
        if request is None or self.readiness()["provider"] != "compatible":
            return None
        try:
            ticket = self._provider.prepare(request.copy())
        except Exception:
            return None
        if ticket is None:
            return None
        handle = object()
        self._pending = handle, ticket, request
        return handle

    def deliver(self, handle):
        denied = {"status": "unavailable"}
        pending = self._pending
        if pending is None or handle is not pending[0]:
            return denied
        self._pending = None  # Consume this handle before any call out.
        _, ticket, original = pending

        def current():
            return _request(self._binding, original["action"], original["query"], original["ref"])

        if self.readiness()["provider"] != "compatible":
            return denied
        request = current()
        if request is None:
            return denied
        try:
            # Even a changed, valid binding consumes the provider's one-use ticket.
            reply = self._provider.deliver(ticket, request.copy())
            if (request == original and _valid(reply, original)
                    and self.readiness()["provider"] == "compatible" and current() == original):
                return reply
        except Exception:
            pass
        return denied

    def request(self, action, *, query="", ref=""):
        return self.deliver(self.prepare(action, query=query, ref=ref))


def recover(executor, operation_id):
    """Ask the responsible executor about the existing effect. Never resubmit it."""
    if _ready() and _text(operation_id):
        try:
            result = executor.status(operation_id)
            if result in ("completed", "pending", "failed"):
                return result
        except Exception:
            pass
    return "unknown"
