"""Experimental Codex chat add-on against a mocked backend and a fake auth.json."""

import base64
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from trailplanner.chat import (
    TOOLS,
    ChatError,
    CodexChat,
    diagnose,
    iter_sse,
    read_codex_login,
)
from trailplanner.web import create_app

FAKE_TOKEN_SECRET = "sig-SECRET"


def fake_jwt(exp_in_s: float = 3600, plan: str = "team") -> str:
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    claims = {"exp": time.time() + exp_in_s, "https://api.openai.com/auth": {
        "chatgpt_account_id": "acct-123", "chatgpt_plan_type": plan}}
    return f"{b64({'alg': 'none'})}.{b64(claims)}.{FAKE_TOKEN_SECRET}"


@pytest.fixture
def auth_file(tmp_path):
    path = tmp_path / "codex" / "auth.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "last_refresh": "x",
                                "tokens": {"access_token": fake_jwt(), "refresh_token": "rt-SECRET",
                                           "id_token": "id", "account_id": "acct-123"}}))
    return path


def sse(*events) -> str:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


class FakeCodex:
    """Scripted Codex backend: each request pops the next SSE response."""

    def __init__(self, responses, status=200):
        self.responses, self.status, self.requests = list(responses), status, []

    def client(self):
        def handler(request):
            self.requests.append(request)
            if request.url.path.endswith("/models"):
                return httpx.Response(200, json={"models": [{"slug": "gpt-5.4-mini"}, {"slug": "gpt-5.5"}]})
            if self.status != 200:
                return httpx.Response(self.status, text=f"denied for {fake_jwt()} acct-123")
            return httpx.Response(200, text=self.responses.pop(0), headers={"content-type": "text/event-stream"})
        return httpx.Client(transport=httpx.MockTransport(handler))


def tool_call(name, args, call_id="call_1"):
    return {"type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": call_id, "name": name, "arguments": json.dumps(args)}}


def text(t):
    return [{"type": "response.output_text.delta", "delta": t},
            {"type": "response.completed", "response": {"usage": {"total_tokens": 42}}}]


def test_read_login_and_info(auth_file):
    token, account, info = read_codex_login(auth_file)
    assert token.endswith(FAKE_TOKEN_SECRET) and account == "acct-123"
    assert info["plan_type"] == "team" and info["expires_in_h"] == pytest.approx(1.0, abs=0.1)
    d = diagnose(auth_file)
    assert d["ok"] and FAKE_TOKEN_SECRET not in json.dumps(d)


def test_login_problems_are_explained(tmp_path, auth_file):
    with pytest.raises(ChatError, match="codex login"):
        read_codex_login(tmp_path / "missing.json")
    data = json.loads(auth_file.read_text())
    data["tokens"]["access_token"] = fake_jwt(exp_in_s=-10)
    auth_file.write_text(json.dumps(data))
    with pytest.raises(ChatError, match="expired"):
        read_codex_login(auth_file)
    auth_file.write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-x"}))
    with pytest.raises(ChatError, match="API key"):
        read_codex_login(auth_file)


def test_auth_file_is_never_modified(svc, auth_file):
    before = auth_file.read_bytes()
    CodexChat(svc, http=FakeCodex([sse(*text("Hallo!"))]).client(), auth_path=auth_file).run(
        [{"role": "user", "content": "hi"}])
    assert auth_file.read_bytes() == before


def test_plain_reply_and_request_shape(svc, auth_file):
    backend = FakeCodex([sse(*text("Hallo! "), {"type": "response.output_text.delta", "delta": "Wie weit?"})])
    out = CodexChat(svc, http=backend.client(), auth_path=auth_file, model="gpt-5.5").run(
        [{"role": "user", "content": "Hoi"}])
    assert out["reply"] == "Hallo! Wie weit?" and out["tool_calls"] == [] and out["usage"]["total_tokens"] == 42
    req = backend.requests[0]
    assert str(req.url) == "https://chatgpt.com/backend-api/codex/responses"
    auth = req.headers["authorization"]
    assert auth.startswith("Bearer ") and auth.endswith(FAKE_TOKEN_SECRET)
    assert req.headers["chatgpt-account-id"] == "acct-123"
    body = json.loads(req.content)
    assert body["store"] is False and body["stream"] is True and body["model"] == "gpt-5.5"
    assert body["input"] == [{"role": "user", "content": "Hoi"}]
    assert {t["name"] for t in body["tools"]} == {t["name"] for t in TOOLS}
    assert "delete_route" not in {t["name"] for t in body["tools"]}


def test_tool_loop_plans_and_marks(svc, auth_file):
    backend = FakeCodex([sse(tool_call("plan_loop", {"start": "47.35,8.49", "distance_km": 5, "candidates": 1}))])
    chat = CodexChat(svc, http=backend.client(), auth_path=auth_file)
    # run the first round by hand to learn the planned id, then script the next turn
    first = chat._call([{"role": "user", "content": "plan 5 km"}])
    assert first["calls"][0]["name"] == "plan_loop"
    output, ok = chat._run_tool(first["calls"][0])
    assert ok
    route_id = json.loads(output)["routes"][0]["id"]
    assert "coords" not in output  # compact tool results

    backend.responses = [sse(tool_call("update_route", {"route_id": route_id, "status": "favorite"}, "call_2")),
                         sse(*text("Done."))]
    out = chat.run([{"role": "user", "content": "mark it as favourite"}])
    assert out["reply"] == "Done." and out["tool_calls"][0]["name"] == "update_route" and out["tool_calls"][0]["ok"]
    assert svc.get(route_id)["status"] == "favorite"
    # round 2 resent the call and its output (store=false: no server-side state)
    second = json.loads(backend.requests[-1].content)["input"]
    assert second[-2]["type"] == "function_call" and second[-1]["type"] == "function_call_output"
    assert second[-1]["call_id"] == "call_2"


def test_tool_errors_go_back_to_the_model(svc, auth_file):
    backend = FakeCodex([sse(tool_call("get_route", {"route_id": "nope"})), sse(*text("Not found, sorry."))])
    out = CodexChat(svc, http=backend.client(), auth_path=auth_file).run([{"role": "user", "content": "show nope"}])
    assert out["tool_calls"][0]["ok"] is False
    sent = json.loads(backend.requests[-1].content)["input"][-1]
    assert "Unknown route id" in sent["output"]


def test_backend_rejection_is_scrubbed(svc, auth_file):
    chat = CodexChat(svc, http=FakeCodex([], status=401).client(), auth_path=auth_file)
    with pytest.raises(ChatError) as exc:
        chat.run([{"role": "user", "content": "hi"}])
    assert "codex login" in str(exc.value)
    assert FAKE_TOKEN_SECRET not in str(exc.value) and "acct-123" not in str(exc.value)


def test_web_chat_endpoint(svc, auth_file):
    chat = CodexChat(svc, http=FakeCodex([sse(*text("Hoi!"))]).client(), auth_path=auth_file)
    api = TestClient(create_app(svc, chat=chat))
    assert api.get("/api/health").json()["chat"] is True
    r = api.post("/api/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200 and r.json()["reply"] == "Hoi!"
    assert api.post("/api/chat", json={"messages": [{"role": "assistant", "content": "x"}]}).status_code == 400


def test_list_models(svc, auth_file):
    assert CodexChat(svc, http=FakeCodex([]).client(), auth_path=auth_file).list_models() == ["gpt-5.4-mini", "gpt-5.5"]


def test_sse_parser_handles_noise():
    lines = ["event: x", "data: {\"type\": \"a\"}", "", ": keepalive", "", "data: [DONE]", "", "data: not json", ""]
    assert list(iter_sse(iter(lines))) == [{"type": "a"}]
