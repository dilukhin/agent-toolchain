"""Loopback-only scripted model for observing actual OpenCode tool calls."""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time

# The sequence is identical before and after the candidate. A short real task
# with deterministic model output removes model/provider variance from the test.
REVISION_RESULTS = []
CALLS = [
    ("read", {"path": "sample.txt"}),
    ("grep", {"pattern": "sample", "path": "sample.txt"}),
    ("shell", {"command": "git status --short"}),
    ("edit", {"path": "sample.txt", "oldString": "sample", "newString": "revised"}),
    ("read", {"path": "sample.txt"}),
]


def observe_choice(messages):
    reading = "читай обычный файл через `read`, ищи имена через `glob`, текст через `grep`"
    scope = ("Для дочерних агентов", "не даёт прав", "ASK и DENY", "не читай секреты")
    revisions = ("git_revision", "mode=refs", "mode=verify", "Не обходи решение")
    texts = [json.dumps(msg["content"], ensure_ascii=False) for msg in messages]
    return (any(reading in t for t in texts),
            any(all(key in t for key in (reading, *scope, *revisions)) for t in texts),
            any("Правила владельца." in t for t in texts))


@contextmanager
def local_model(*, advice_requests=None, observed_choices=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            results = [m for m in request["messages"] if m["role"] == "tool"]
            if len(results) == 1 and len(CALLS) == 1 and CALLS[0][0] == "git_revision":
                REVISION_RESULTS.append(json.dumps(results[0]["content"]))
            if observed_choices is not None and not results and request.get("tools"):
                # Only record presence, never log system messages or tool outputs.
                observed_choices.append(observe_choice(request["messages"]))
            index = len(results)
            names = {t["function"]["name"] for t in request.get("tools", [])}
            if advice_requests is not None:
                advice_requests.append(request)
                delta = {"content": '{"proposals":[]}'}
                reason = "stop"
            elif not names or index >= len(CALLS):
                delta = {"content": "Fixture complete."}
                reason = "stop"
            else:
                name, arguments = CALLS[index]
                if name not in names:
                    self.send_error(400, "Fixture tool is unavailable")
                    print(f"Fixture tool unavailable: {name}", flush=True)
                    return
                delta = {"tool_calls": [{"index": 0, "id": f"call_{index}", "type": "function",
                                         "function": {"name": name, "arguments": json.dumps(arguments)}}]}
                reason = "tool_calls"
            chunks = [{"id": f"completion-{index}", "object": "chat.completion.chunk", "created": 1,
                       "model": "fixture", "choices": [{"index": 0, "delta": part, "finish_reason": finish}]}
                      for part, finish in [({"role": "assistant"}, None), (delta, None), ({}, reason)]]
            stream = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            data = stream.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield {"fixture": {
                "npm": "@ai-sdk/openai-compatible", "name": "Local test",
                "options": {"baseURL": f"http://127.0.0.1:{server.server_port}/v1", "apiKey": "fixture"},
                "models": {"fixture": {"name": "Fixture", "limit": {"context": 32000, "output": 2000}}},
            }}
        finally:
            server.shutdown()
            thread.join()


def run_task(api, project: Path, stage: str, *, git_mode=None, expected=None) -> int:
    if expected is None:
        expected = ["grep", "edit"] if stage == "legacy" else []
    allowed = {"grep": ["sample"], "edit": ["sample.txt"]}
    if expected not in ([], ["edit"], ["grep", "edit"]) or git_mode not in (None, "short", "branch"):
        raise AssertionError("Неизвестный сценарий проверки")
    session = api("/api/session", {
        "agent": "build", "model": {"providerID": "fixture", "id": "fixture"},
        "location": {"directory": str(project)}, "title": "Project permissions fixture",
    })["data"]["id"]
    route = f"/api/session/{session}"
    api(route + "/prompt", {"text": "Find sample in sample.txt, inspect Git status, replace sample with revised, and verify."})
    approvals = []
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        for req in api(route + "/permission")["data"]:
            key = (req["action"], req["resources"])
            if (len(approvals) >= len(expected) or key[0] != expected[len(approvals)]
                    or key[1] != allowed[key[0]]):
                raise AssertionError(f"{stage}: unexpected tool permission {key[0]}")
            api(route + f"/permission/{req['id']}/reply", {"decision": "once"})
            approvals.append(key[0])
        messages = api(route + "/message?order=asc")["data"]
        idle = [m for m in messages if m["type"] == "idle"]
        if idle:
            if idle[-1]["outcome"] != "succeeded":
                raise AssertionError(f"{stage}: task stopped ({idle[-1]['outcome']})")
            break
        time.sleep(0.1)
    else:
        raise RuntimeError(f"{stage}: timed out awaiting task completion")
    parts = [part for m in messages if m["type"] == "assistant" for part in m["content"]]
    tool_parts = [p for p in parts if p["type"] == "tool"]
    if [p["name"] for p in tool_parts] != [name for name, _ in CALLS]:
        raise AssertionError(f"{stage}: missing tool evidence: {[(p['type'], sorted(p)) for p in parts]}")
    for part in tool_parts:
        if part["state"]["status"] != "completed":
            raise AssertionError(f"{stage}: {part['name']} did not complete")
    for index, word in [(0, "sample"), (1, "sample"), (4, "revised")]:
        if not any(word in item.get("text", "") for item in tool_parts[index]["state"]["content"]):
            raise AssertionError(f"{stage}: missing result from tool {index}")
    if (project / "sample.txt").read_text(encoding="utf-8") != "revised\n":
        raise AssertionError(f"{stage}: wrong file content")
    if git_mode:
        output = "\n".join(item.get("text", "") for item in tool_parts[2]["state"]["content"])
        if "?? sample.txt" not in output or ("## sample-branch" in output) != (git_mode == "branch"):
            raise AssertionError("Не подтверждён результат Git для выбранного режима")
    if approvals != expected or api(route + "/permission")["data"]:
        raise AssertionError(f"{stage}: unexpected one-time responses: {approvals}")
    print(json.dumps({"task": stage, "observed_tools": len(tool_parts), "file_verified": True,
                      "once_replies": approvals, "visible_ui_prompts": None}), flush=True)
    return len(approvals)
