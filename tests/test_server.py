"""The two tools against a fake v1 gateway that behaves like the real one: X-API-Key,
202 on submit, Content-Length required, a result deleted once it has been fetched (410)."""

import asyncio
import json

import httpx2 as httpx
import pytest
from mcp import Client

from olign_mcp import server

KEY = "gvk_test"
# api_v1.md's 4.5 s example, "what is better a fruit or hamburger".
WORDS = [("what", 0.47, 0.75, 55.0), ("is", 0.84, 1.132, 83.0), ("better", 1.213, 1.89, 88.0),
         ("a", 2.173, 2.428, 99.0), ("fruit", 2.428, 3.05, 95.0), ("or", 3.05, 3.568, 98.0),
         ("hamburger", 3.568, 4.36, 94.0)]
RESULT = {
    "words": [{"word": w, "begin": b, "end": e, "score": s,
               "phones": [{"ph": "x", "begin": b, "end": e, "score": 50}]} for w, b, e, s in WORDS],
    "pauses": [{"begin": 0.0, "end": 0.47}, {"begin": 0.75, "end": 0.84}, {"begin": 1.132, "end": 1.213},
               {"begin": 1.89, "end": 2.173}, {"begin": 4.36, "end": 4.48}],
    "phrases": [{"begin": 0.47, "end": 1.89, "words": [0, 2]}, {"begin": 2.173, "end": 4.36, "words": [3, 6]}],
}


class Gateway:
    """v1 as the gateway serves it. A job whose audio is b"slow" stays running until
    `finish` is called; a key "gvk_broke" has no minutes left. As since API v1.2.1, a
    job has phones only when the upload asked for timestamps=phone."""

    def __init__(self) -> None:
        self.posts, self.jobs, self.gone, self.timestamps = [], {}, set(), {}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.headers.get("x-api-key") not in (KEY, "gvk_broke"):
            return httpx.Response(401, json={"detail": "invalid API key"})
        path = req.url.path.removeprefix("/olign/v1").strip("/")
        if req.method == "POST" and path == "":
            if "content-length" not in req.headers or "transfer-encoding" in req.headers:
                return httpx.Response(411, json={"detail": "Content-Length required"})
            if req.headers["x-api-key"] == "gvk_broke":
                return httpx.Response(402, json={"detail": "out of minutes: 0 s left; add more at /#billing"})
            body = req.read()
            self.posts.append(body)
            job_id = f"{len(self.posts):016x}"
            self.jobs[job_id] = "running" if b"slow" in body else "done"
            self.timestamps[job_id] = "phone" if b'name="timestamps"\r\n\r\nphone' in body else "word"
            return httpx.Response(202, json={"job_id": job_id})
        if req.method == "GET" and path in self.jobs:
            if path in self.gone:
                return httpx.Response(410, json={"detail": "result deleted"})
            job = {"job_id": path, "state": self.jobs[path], "audio_seconds": 4.48, "transcript_source": "client",
                   "timestamps": self.timestamps[path]}
            if job["state"] == "done":
                words = RESULT["words"] if job["timestamps"] == "phone" else [
                    {k: v for k, v in w.items() if k != "phones"} for w in RESULT["words"]]
                job["result"] = {**RESULT, "words": words}
                self.gone.add(path)  # fetched once, then deleted
            return httpx.Response(200, json=job, headers={"X-Olign-Version": "v1.0.11",
                                                          "X-Olign-API-Version": "v1.2.0"})
        return httpx.Response(404, json={"detail": "unknown job id"})

    def finish(self, job_id: str) -> None:
        self.jobs[job_id] = "done"


@pytest.fixture
def gw(monkeypatch, tmp_path):
    g = Gateway()
    monkeypatch.setattr(server, "API", "http://gateway/olign/v1")
    monkeypatch.setattr(server, "GATEWAY", httpx.MockTransport(g))
    monkeypatch.setattr(server, "CACHE", tmp_path / "cache")
    monkeypatch.setenv("OLIGN_KEY", KEY)
    return g


@pytest.fixture
def clip(tmp_path):
    p = tmp_path / "clip.wav"
    p.write_bytes(b"RIFF fake audio")
    return str(p)


def call(name: str, args: dict, local: bool = True):
    async def go():
        async with Client(server.build(local)) as c:
            return await c.call_tool(name, args)
    return asyncio.run(go())


def ok(r) -> dict:
    assert not r.is_error, r.content[0].text
    return r.structured_content


def test_tool_schemas():
    async def go(local):
        async with Client(server.build(local)) as c:
            return {t.name: t for t in (await c.list_tools()).tools}
    remote, local = asyncio.run(go(False)), asyncio.run(go(True))
    assert set(remote) == set(local) == {"align", "get_alignment"}
    assert remote["align"].input_schema["required"] == ["audio_url"]
    assert "audio_path" not in remote["align"].input_schema["properties"]
    assert {"audio_path", "out_path"} <= set(local["align"].input_schema["properties"])
    assert remote["get_alignment"].annotations.read_only_hint is True
    assert remote["align"].annotations.read_only_hint is False
    assert {n: (t.title, t.annotations.title) for n, t in remote.items()} == {
        "align": ("Align a recording",) * 2, "get_alignment": ("Fetch an alignment",) * 2}
    for t in remote.values():  # OpenAI's review wants all three set, true or false, on every tool
        a = t.annotations
        assert all(isinstance(v, bool) for v in (a.read_only_hint, a.destructive_hint, a.open_world_hint)), t.name
    assert remote["align"].input_schema["properties"]["language"]["enum"] == ["en", "es", "ja"]


def test_align_short_clip(gw, clip):
    out = ok(call("align", {"audio_path": clip, "transcript": "what is better a fruit or hamburger"}))
    assert out["state"] == "done" and out["olign_version"] == "v1.0.11"
    assert [w["word"] for w in out["result"]["words"]] == [w[0] for w in WORDS]
    assert "phones" not in out["result"]["words"][0]  # detail "words" drops phones
    assert out["summary"]["lowest_scores"][0]["word"] == "what"
    body = gw.posts[0]
    assert b'name="transcript"; filename="transcript.txt"' in body and b"word_edges" in body


def test_window_and_phones(gw, clip):
    job_id = ok(call("align", {"audio_path": clip, "timestamps": "phone", "detail": "summary"}))["job_id"]
    assert b'name="timestamps"\r\n\r\nphone' in gw.posts[0]
    out = ok(call("get_alignment", {"job_id": job_id, "detail": "phones", "from_s": 2.2, "to_s": 3.1}))
    assert [(w["i"], w["word"]) for w in out["result"]["words"]] == [(3, "a"), (4, "fruit"), (5, "or")]
    assert "phones" in out["result"]["words"][0] and "note" not in out
    assert out["result"]["phrases"] == [RESULT["phrases"][1]]


def test_phone_job_replies_with_phones(gw, clip):
    """Phones were paid for, so a phone-level job shows them unless detail says otherwise."""
    out = ok(call("align", {"audio_path": clip, "timestamps": "phone"}))
    assert "phones" in out["result"]["words"][0]
    out = ok(call("get_alignment", {"job_id": out["job_id"], "detail": "words"}))
    assert "phones" not in out["result"]["words"][0]


def test_word_job_has_no_phones(gw, clip):
    """A word-level job asked for phones says why there are none; a phone-level upload of the
    same audio is a new job, not a reuse of the word-level one."""
    out = ok(call("align", {"audio_path": clip, "detail": "phones"}))
    assert out["timestamps"] == "word" and "phones" not in out["result"]["words"][0]
    assert 'timestamps="phone"' in out["note"]
    out = ok(call("align", {"audio_path": clip, "timestamps": "phone", "detail": "phones"}))
    assert len(gw.posts) == 2 and "reused" not in out and "phones" in out["result"]["words"][0]


def test_result_kept_after_v1_deletes_it(gw, clip):
    job_id = ok(call("align", {"audio_path": clip}))["job_id"]
    assert job_id in gw.gone  # v1 has deleted it
    assert ok(call("get_alignment", {"job_id": job_id}))["state"] == "done"


def test_same_upload_twice_is_one_job(gw, clip):
    first = ok(call("align", {"audio_path": clip, "transcript": "t"}))
    again = ok(call("align", {"audio_path": clip, "transcript": "t"}))
    other = ok(call("align", {"audio_path": clip, "transcript": "t", "word_edges": "audible"}))
    assert len(gw.posts) == 2 and again["job_id"] == first["job_id"] and again["reused"]
    assert other["job_id"] != first["job_id"]


def test_spanish_and_japanese(gw, clip):
    """es and ja go to v1 as language; English sends no language field, as before 0.3.0.
    What v1 would refuse (no transcript, align_untranscribed) fails before anything is uploaded."""
    ok(call("align", {"audio_path": clip, "transcript": "hola", "language": "es"}))
    assert b'name="language"\r\n\r\nes' in gw.posts[0]
    out = ok(call("align", {"audio_path": clip, "transcript": "hola"}))  # same audio, English: a new job
    assert len(gw.posts) == 2 and "reused" not in out and b'name="language"' not in gw.posts[1]
    for args, why in (({"language": "ja"}, "needs the transcript"),
                      ({"language": "es", "transcript": "t", "align_untranscribed": True}, "English only")):
        r = call("align", {"audio_path": clip, **args})
        assert r.is_error and why in r.content[0].text
    assert len(gw.posts) == 2


def test_running_then_done(gw, tmp_path):
    slow = tmp_path / "slow.wav"
    slow.write_bytes(b"slow")
    out = ok(call("align", {"audio_path": str(slow), "wait_s": 0}))
    assert out["state"] == "running" and out["retry_after_s"] >= 5 and "result" not in out
    gw.finish(out["job_id"])
    assert ok(call("get_alignment", {"job_id": out["job_id"], "wait_s": 0}))["state"] == "done"


def test_api_errors_come_back_verbatim(gw, clip, monkeypatch):
    monkeypatch.setenv("OLIGN_KEY", "gvk_wrong")
    r = call("align", {"audio_path": clip})
    assert r.is_error and "olign API 401: invalid API key" in r.content[0].text
    monkeypatch.setenv("OLIGN_KEY", "gvk_broke")
    r = call("align", {"audio_path": clip})
    assert r.is_error and "olign API 402: out of minutes" in r.content[0].text
    monkeypatch.delenv("OLIGN_KEY")
    assert "no olign API key" in call("align", {"audio_path": clip}).content[0].text


@pytest.mark.parametrize("url", ["http://example.com/a.wav", "file:///etc/passwd", "https://localhost/a.wav",
                                 "https://127.0.0.1/a.wav", "https://169.254.169.254/latest/meta-data",
                                 "https://10.1.2.3/a.wav", "https://[::1]/a.wav", "https://[::ffff:10.0.0.1]/a"])
def test_url_guard(gw, url):
    r = call("align", {"audio_url": url}, local=False)
    assert r.is_error and ("must be an https://" in r.content[0].text or "not a public address" in r.content[0].text)
    assert gw.posts == []


def test_job_id_is_checked(gw):
    r = call("get_alignment", {"job_id": "../../etc/passwd"})
    assert r.is_error and "unknown job id" in r.content[0].text


def test_reply_cap(gw, clip, monkeypatch):
    monkeypatch.setattr(server, "MAX_REPLY", 800)
    out = ok(call("align", {"audio_path": clip, "detail": "phones"}))
    assert "result" not in out and "windows of about" in out["truncated"] and out["summary"]["words"] == 7


def test_out_path(gw, clip, tmp_path):
    dest = tmp_path / "job.json"
    out = ok(call("align", {"audio_path": clip, "timestamps": "phone", "detail": "summary", "out_path": str(dest)}))
    assert out["saved_to"] == str(dest) and json.loads(dest.read_text())["result"] == RESULT


def test_chat_app_signin(gw, monkeypatch):
    """The OAuth sign-in a chat app goes through, end to end, then the token on a tool call."""
    import base64
    import hashlib
    from urllib.parse import parse_qs, urlsplit

    from cryptography.fernet import Fernet

    monkeypatch.setenv("OLIGN_MCP_OAUTH_SECRET", Fernet.generate_key().decode())
    app = server.http_app()
    issuer = "https://api.olewave.com/olign/mcp/oauth"
    back = "https://claude.ai/api/mcp/auth_callback"
    verifier = "v" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "get_alignment", "arguments": {"job_id": "00000000000000aa", "wait_s": 0}}}
    mcp_headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}

    def tool_text(r) -> str:
        body = r.text.split("data: ", 1)[-1] if "data: " in r.text else r.text
        return json.loads(body)["result"]["content"][0]["text"]

    async def go():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://api.olewave.com") as c:
            prm = (await c.get("/.well-known/oauth-protected-resource/olign/mcp")).json()
            assert prm["authorization_servers"] == [issuer]
            meta = (await c.get("/.well-known/oauth-authorization-server/olign/mcp/oauth")).json()
            assert meta["issuer"] == issuer and meta["authorization_endpoint"] == issuer + "/authorize"
            assert meta["authorization_response_iss_parameter_supported"] is True
            assert meta["grant_types_supported"] == ["authorization_code"]
            assert "none" in meta["token_endpoint_auth_methods_supported"]

            r = await c.post("/olign/mcp", json=rpc, headers=mcp_headers)  # no token: start the sign-in
            assert r.status_code == 401 and "resource_metadata" in r.headers["www-authenticate"]

            r = await c.post("/olign/mcp/oauth/register", json={"redirect_uris": ["https://evil.example/cb"]})
            assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"
            for asked in ({"grant_types": ["authorization_code", "refresh_token"]}, {}):  # explicit, SDK default
                r = await c.post("/olign/mcp/oauth/register", json={"redirect_uris": [back], **asked})
                assert r.status_code == 201 and r.json()["grant_types"] == ["authorization_code"]
            reg = (await c.post("/olign/mcp/oauth/register", json={
                "redirect_uris": [back], "client_name": "Claude", "token_endpoint_auth_method": "none"})).json()

            r = await c.get("/olign/mcp/oauth/authorize", params={
                "response_type": "code", "client_id": reg["client_id"], "redirect_uri": back, "state": "s1",
                "code_challenge": challenge, "code_challenge_method": "S256"})
            assert r.status_code == 302
            signin = r.headers["location"]
            assert signin.startswith(issuer + "/signin?r=")
            r_token = parse_qs(urlsplit(signin).query)["r"][0]
            page = await c.get(signin)
            assert page.status_code == 200 and "Claude" in page.text and "claude.ai" in page.text

            bad = await c.post("/olign/mcp/oauth/signin", data={"r": r_token, "key": "gvk_wrong"})
            assert bad.status_code == 400 and "did not accept" in bad.text
            r = await c.post("/olign/mcp/oauth/signin", data={"r": r_token, "key": KEY})
            assert r.status_code == 302
            q = parse_qs(urlsplit(r.headers["location"]).query)
            assert r.headers["location"].startswith(back) and q["state"] == ["s1"] and q["iss"] == [issuer]

            form = {"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": back,
                    "client_id": reg["client_id"], "code_verifier": verifier}
            tok = (await c.post("/olign/mcp/oauth/token", data=form)).json()
            assert KEY not in tok["access_token"] and tok["token_type"] == "Bearer"
            again = await c.post("/olign/mcp/oauth/token", data=form)
            assert again.status_code == 400 and again.json()["error"] == "invalid_grant"

            # the token reaches the gateway as the key: a good key gets 404 for an unknown job, a bad one 401
            for bearer in (tok["access_token"], KEY):
                r = await c.post("/olign/mcp", json=rpc, headers={**mcp_headers, "Authorization": f"Bearer {bearer}"})
                assert r.status_code == 200 and "olign API 404" in tool_text(r)
            stale = Fernet(Fernet.generate_key()).encrypt(b'{"t": "access"}').decode()
            r = await c.post("/olign/mcp", json=rpc, headers={**mcp_headers, "Authorization": f"Bearer {stale}"})
            assert r.status_code == 401  # signed with another secret: sign in again

    asyncio.run(go())


def test_old_results_go_for_every_key(gw):
    """Another key's results go before they are 24 h old, even if that key never calls again:
    within one sweep interval of 24 h counts, since the timed sweep may come only that late."""
    import os
    other = server.CACHE / ("0" * 32)
    other.mkdir(parents=True)
    old, nearly, new = other / "old.json", other / "nearly.json", other / "new.json"
    for f in (old, nearly, new):
        f.write_text("{}")
    os.utime(old, (server.time.time() - server.KEEP_S - 60,) * 2)
    os.utime(nearly, (server.time.time() - server.KEEP_S + server.SWEEP_S - 60,) * 2)
    server._dir(KEY)
    assert not old.exists() and not nearly.exists() and new.exists()


def test_openai_apps_challenge(monkeypatch):
    """The domain check answers with the bare token as text/plain, and 404 when none is set."""
    async def get(token):
        monkeypatch.setenv("OPENAI_APPS_CHALLENGE", token)
        app = server.http_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.olewave.com") as c:
            return await c.get("/.well-known/openai-apps-challenge")
    r = asyncio.run(get("tok-123_x"))
    assert (r.status_code, r.text, r.headers["content-type"].split(";")[0]) == (200, "tok-123_x", "text/plain")
    assert asyncio.run(get("")).status_code == 404
