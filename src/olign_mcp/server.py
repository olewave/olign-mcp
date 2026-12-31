"""olign's forced alignment as two MCP tools, align and get_alignment.

olign-mcp sits in front of olign's public v1 job API (POST /olign/v1, then
GET /olign/v1/{job_id}; docs/api_v1.md in the olign repo) and adds only what an
agent needs on top of it: a bounded wait, a copy of each finished result (v1
deletes a result once it has been fetched), a guard against paying twice for
the same upload, and replies small enough for a model's context.

It bills nothing. The caller's olign API key arrives as `Authorization: Bearer <key>`
(or OLIGN_KEY in local mode) and goes to v1 as X-API-Key, so the gateway decides and
bills, exactly as for a direct call. With OLIGN_MCP_OAUTH_SECRET set, the chat apps can
also sign in instead (oauth.py), and their token carries the key.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import ipaddress
import json
import logging
import os
import re
import tempfile
import threading
import time
from importlib.metadata import version
from pathlib import Path
from typing import IO, Annotated, Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx2 as httpx
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from olign_mcp import oauth

API = os.environ.get("OLIGN_API_BASE", "https://api.olewave.com/olign/v1").rstrip("/")
CACHE = Path(os.environ.get("OLIGN_MCP_CACHE") or Path(tempfile.gettempdir()) / "olign-mcp")
GATEWAY: httpx.AsyncBaseTransport | None = None  # tests put a fake gateway here
MAX_AUDIO = 100 * 1024**2  # v1 refuses a bigger upload
MAX_TRANSCRIPT = 2 * 1024**2
# Claude Code cuts a tool result at 25,000 tokens; 60,000 characters is about 15,000.
MAX_REPLY = int(os.environ.get("OLIGN_MCP_MAX_REPLY_CHARS", "60000"))
KEEP_S = 24 * 3600  # as long as v1 keeps a job
SWEEP_S = 600  # the remote server also sweeps this often, so nothing kept reaches KEEP_S
MAX_WAIT_S = 90  # Cloudflare cuts a request that stays silent for 100 s
FINAL = ("done", "failed")
JOB_ID = re.compile(r"[0-9a-f]{8,64}")
# The HTTP client logs every URL at INFO: customers' audio links (often signed) and job ids.
logging.getLogger("httpx2").setLevel(logging.WARNING)

INSTRUCTIONS = """\
olign times recorded speech in English, Spanish or Japanese: every word (and on request every phone),
in seconds, with a 0-100 alignment confidence per word, plus the pauses and the
phrases between them. Call align with the recording (and its transcript if you
have one); a long recording comes back as "running" with a job_id, which get_alignment
fetches later. Times are seconds from the start of the file."""

ALIGN_DOC = """\
Time every word and phone of a recording of speech in English (US or UK),
Spanish or Japanese with olign's forced aligner. Returns where each word starts and ends in seconds,
a 0-100 alignment confidence per word (low means worth a second look; it is
not a pronunciation grade), and the pauses and phrases. Send the transcript
when you have one; without it olign transcribes the audio first (English only).

Spanish and Japanese (language "es" or "ja") need the transcript and a recording
of at most 5 minutes. Japanese text needs no spaces; write its numbers in kanji.
Their phones use each language's own symbols, and their scores run lower than
English ones, so don't reuse a threshold chosen on English. olign does not check
the language: name the one spoken, or the times come back wrong.

Billed to the caller's olign account per second of audio, at least 10 s per
recording; timestamps="phone" costs twice as much. Sending the same recording
with the same options again within 24 hours returns the first job instead of paying twice.

A short clip comes back in about a second. A long one takes about 0.14 times
its length, so beyond about wait_s / 0.14 seconds of audio this returns
state "running" with a job_id and retry_after_s: call get_alignment with that
job_id after about that many seconds, not in a tight loop."""

GET_DOC = """\
Fetch an alignment that align started, by its job_id. Free. Waits up to wait_s
for a job that is still running. Use detail, from_s and to_s to read a long
result in parts; each call can ask for a different part."""

Transcript = Annotated[str | None, Field(description=(
    "What is said, as plain text written normally (casing, punctuation and numbers are fine). "
    "Leave out to have olign transcribe the audio itself (English only)."))]
TranscriptURL = Annotated[str | None, Field(description=(
    "https URL of the transcript as UTF-8 plain text, instead of transcript, for long ones."))]
Untranscribed = Annotated[bool, Field(description=(
    "true to also align speech the transcript leaves out (fillers, repeated words); those words "
    "come back with untranscribed: true. English, plain-text transcripts only."))]
Language = Annotated[Literal["en", "es", "ja"], Field(description=(
    "The language spoken: en (US or UK English), es (Spanish) or ja (Japanese). es and ja need the "
    "transcript and a recording of at most 5 minutes."))]
WordEdges = Annotated[Literal["phonetic", "audible"], Field(description=(
    "phonetic: times words as phoneticians do; the silent closure before a word that starts with "
    "p t k b d g belongs to that word. audible: times words as a listener hears them, for dubbing "
    "and subtitles; silences and breaths stay outside the words. audible needs a clean recording "
    "with quiet silences; in noise or music it changes little."))]
WaitS = Annotated[int, Field(ge=0, le=MAX_WAIT_S, description=(
    "Seconds to wait for the result before returning state running."))]
Detail = Annotated[Literal["summary", "words", "phones"] | None, Field(description=(
    "summary: counts, the span of speech and the five lowest-scored words. words: also every word "
    "with begin, end and score, the pauses and the phrases. phones: words with their phones "
    "(lower-case ARPAbet for English, the language's own symbols for es and ja), for a job aligned "
    "with timestamps=\"phone\". Default: phones for such a job, words otherwise. For a long recording "
    "use from_s and to_s."))]
FromS = Annotated[float | None, Field(description=(
    "Return only words that end after this time (seconds); each word then carries i, its index "
    "in the full word list, which phrases refer to."))]
Timestamps = Annotated[Literal["word", "phone"], Field(description=(
    "word: each word with begin, end and score. phone: each word also carries its phones; costs "
    "twice as much. Ask for phone only when the phones are needed."))]
ToS = Annotated[float | None, Field(description="Return only words that begin before this time (seconds).")]
OutPath = Annotated[str | None, Field(description=(
    "Local file to write the whole v1 job JSON to, whatever detail is asked for."))]


def _key(ctx: Context) -> str:
    headers = ctx.headers
    if headers is None:  # stdio: the local user's own key
        key = os.environ.get("OLIGN_KEY", "")
    elif (token := get_access_token()) and token.claims:  # checked by the SDK: a sign-in token or a key
        key = token.claims["olign_key"]
    else:  # never fall back to the server's environment for a remote caller
        scheme, _, key = headers.get("authorization", "").partition(" ")
        key = key if scheme.lower() == "bearer" else ""
    if not key.strip():
        raise ToolError("no olign API key: connect with the header 'Authorization: Bearer <key>' "
                        "(create a key under Profile -> API keys at https://dashboard.olewave.com)")
    return key.strip()


def _gateway(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=GATEWAY, timeout=timeout)


def _fail(r: httpx.Response) -> ToolError:
    try:
        body = r.json()
        why = body.get("detail") or body.get("error") or r.text
    except (ValueError, AttributeError):
        why = r.text[:300]
    return ToolError(f"olign API {r.status_code}: {why if isinstance(why, str) else json.dumps(why)}")


async def _check_key(key: str) -> None:
    """A good key gets 404 for job 0, a bad one 401: nothing is fetched or billed for a bad key."""
    async with _gateway(15) as c:
        r = await c.get(f"{API}/0", headers={"X-API-Key": key})
    if r.status_code != 404:
        raise _fail(r)


def _public(ip: str) -> bool:
    a = ipaddress.ip_address(ip.split("%")[0])
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_global


async def _fetch(url: str, cap: int, what: str, into: IO[bytes]) -> str:
    """Download `url` into `into` and return a file name for it. https only, and only from
    public addresses: checked on the name before connecting, on the address actually
    connected to (DNS rebinding), and again after every redirect."""
    for _ in range(5):
        u = urlsplit(url)
        if u.scheme != "https" or not u.hostname:
            raise ToolError(f"{what} must be an https:// URL")
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(u.hostname, u.port or 443)
        except OSError as e:
            raise ToolError(f"{what}: cannot resolve {u.hostname}") from e
        if not all(_public(i[4][0]) for i in infos):
            raise ToolError(f"{what}: {u.hostname} is not a public address")
        # trust_env=False: through a proxy the peer would be the proxy, not the host.
        async with httpx.AsyncClient(timeout=60, trust_env=False) as c, c.stream("GET", url) as r:
            peer = r.extensions["network_stream"].get_extra_info("server_addr")
            if not peer or not _public(peer[0]):
                raise ToolError(f"{what}: {u.hostname} is not a public address")
            if r.is_redirect and "location" in r.headers:
                url = urljoin(url, r.headers["location"])
                continue
            if r.status_code != 200:
                raise ToolError(f"{what}: HTTP {r.status_code} from {u.hostname}")
            if int(r.headers.get("content-length") or 0) > cap:
                raise ToolError(f"{what} is over {cap // 1024**2} MB")
            n = 0
            async for chunk in r.aiter_bytes():
                n += len(chunk)
                if n > cap:
                    raise ToolError(f"{what} is over {cap // 1024**2} MB")
                into.write(chunk)
            return Path(u.path).name or "audio"
    raise ToolError(f"{what}: too many redirects")


def _sweep() -> None:
    """Delete every key's results and tickets before they are 24 h old, so a key that stops
    calling loses them on time too. Runs at each call and, in the remote server, every SWEEP_S."""
    # ponytail: a full scan each time; index by age if the cache grows to many thousand files.
    for f in CACHE.glob("*/*.json"):
        with contextlib.suppress(FileNotFoundError):
            if time.time() - f.stat().st_mtime > KEEP_S - SWEEP_S:
                f.unlink()


def _sweep_forever() -> None:
    while True:
        time.sleep(SWEEP_S)
        with contextlib.suppress(OSError):  # a full disk or a vanished dir must not end the loop
            _sweep()


def _dir(key: str) -> Path:
    """This key's own cache directory, so one caller never sees another's jobs."""
    _sweep()
    d = CACHE / hashlib.sha256(key.encode()).hexdigest()[:32]
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


async def _job(key: str, job_id: str) -> dict[str, Any]:
    """The job from this key's cache, or from v1; a finished job is kept, since v1 deletes it now."""
    if not JOB_ID.fullmatch(job_id):
        raise ToolError("olign API 404: unknown job id")
    kept = _dir(key) / f"{job_id}.json"
    if kept.exists():
        return json.loads(kept.read_text())
    async with _gateway(30) as c:
        r = await c.get(f"{API}/{job_id}", headers={"X-API-Key": key})
    if r.status_code == 410:
        raise ToolError("olign deleted this result after it was first fetched and olign-mcp has "
                        "no copy of it; submit the recording again")
    if r.status_code != 200:
        raise _fail(r)
    job = r.json()
    for name, field in (("x-olign-version", "olign_version"), ("x-olign-api-version", "api_version")):
        if name in r.headers:
            job[field] = r.headers[name]
    if job.get("state") in FINAL:
        kept.write_text(json.dumps(job))
    return job


async def _wait(ctx: Context, key: str, job_id: str, wait_s: int) -> tuple[dict[str, Any], float]:
    t0, delay = time.monotonic(), 1.0
    while True:
        job = await _job(key, job_id)
        waited = time.monotonic() - t0
        if job.get("state") in FINAL or waited >= wait_s:
            return job, waited
        await ctx.report_progress(waited, total=wait_s, message=f"olign job {job_id}: {job.get('state')}")
        await asyncio.sleep(min(delay, wait_s - waited))
        delay = min(delay + 1.0, 5.0)


def _summary(words: list[dict[str, Any]], res: dict[str, Any]) -> dict[str, Any]:
    spoken = [w for w in words if w.get("spoken", True) and w["end"] > w["begin"]]
    scored = [{"i": i, "word": w["word"], "begin": w["begin"], "score": w["score"]}
              for i, w in enumerate(words) if w.get("score") is not None]
    return {
        "words": len(words),
        "speech": [spoken[0]["begin"], spoken[-1]["end"]] if spoken else None,
        "not_spoken": sum(w.get("spoken") is False for w in words),
        "untranscribed": sum(bool(w.get("untranscribed")) for w in words),
        "pauses": len(res.get("pauses", [])),
        "phrases": len(res.get("phrases", [])),
        "lowest_scores": sorted(scored, key=lambda w: w["score"])[:5],
    }


def _reply(job: dict[str, Any], detail: str | None, from_s: float | None, to_s: float | None,
           waited: float, local: bool) -> dict[str, Any]:
    detail = detail or ("phones" if job.get("timestamps") == "phone" else "words")
    out = {k: v for k, v in job.items() if k != "result"}
    if job.get("state") not in FINAL:
        secs = job.get("audio_seconds") or 0
        out["retry_after_s"] = max(5, round(0.14 * secs - waited)) if secs else 10
        return out
    res = job.get("result")
    if not res:
        return out
    words = res.get("words", [])
    out["summary"] = _summary(words, res)
    if detail == "phones" and job.get("timestamps") != "phone":
        out["note"] = ('this job was aligned with timestamps="word", so it has no phones; '
                       'align again with timestamps="phone"')
    if detail == "summary":
        return out
    windowed = from_s is not None or to_s is not None
    lo, hi = (-1e9 if from_s is None else from_s), (1e9 if to_s is None else to_s)
    shown = []
    for i, w in enumerate(words):
        if w["end"] >= lo and w["begin"] <= hi:
            w = {k: v for k, v in w.items() if detail == "phones" or k != "phones"}
            shown.append({"i": i, **w} if windowed else w)
    out["result"] = {
        "words": shown,
        "pauses": [p for p in res.get("pauses", []) if p["end"] >= lo and p["begin"] <= hi],
        "phrases": [p for p in res.get("phrases", []) if p["end"] >= lo and p["begin"] <= hi],
    }
    size = len(json.dumps(out))
    if size > MAX_REPLY:
        span = (min(hi, out["summary"]["speech"][1]) - max(lo, 0)) if out["summary"]["speech"] else 0
        fits = int(span * MAX_REPLY / size) if span else 0
        del out["result"]
        out["truncated"] = (f"the {detail} asked for are {size:,} characters, more than one reply holds "
                            f"({MAX_REPLY:,}); ask get_alignment for windows of about {max(fits, 1)} s "
                            f"with from_s and to_s" + (", or pass out_path to save it all" if local else ""))
    return out


async def _align(ctx: Context, *, audio_url: str | None, audio_path: str | None, transcript: str | None,
                 transcript_url: str | None, language: str, align_untranscribed: bool, word_edges: str,
                 timestamps: str, wait_s: int, detail: str | None, from_s: float | None, to_s: float | None,
                 out_path: str | None, local: bool) -> dict[str, Any]:
    if (audio_url is None) == (audio_path is None):
        raise ToolError("give the recording as audio_url" + (" or audio_path, not both" if local else ""))
    if transcript is not None and transcript_url is not None:
        raise ToolError("give the transcript as transcript or transcript_url, not both")
    if language != "en" and transcript is None and transcript_url is None:
        raise ToolError(f"language {language} needs the transcript: olign transcribes English only")
    if language != "en" and align_untranscribed:
        raise ToolError("align_untranscribed is for English only")
    key = _key(ctx)
    await _check_key(key)
    if transcript_url is not None:
        buf = tempfile.SpooledTemporaryFile()
        await _fetch(transcript_url, MAX_TRANSCRIPT, "transcript_url", buf)
        buf.seek(0)
        try:
            transcript = buf.read().decode("utf-8")
        except UnicodeDecodeError as e:
            raise ToolError("transcript_url is not UTF-8 text") from e
    with tempfile.TemporaryFile() as tmp:
        if audio_url is not None:
            name = await _fetch(audio_url, MAX_AUDIO, "audio_url", tmp)
            audio: IO[bytes] = tmp
        else:
            p = Path(audio_path).expanduser()  # type: ignore[arg-type]
            if not p.is_file():
                raise ToolError(f"audio_path: no such file: {p}")
            if p.stat().st_size > MAX_AUDIO:
                raise ToolError("audio_path is over 100 MB; compress it, e.g. to Opus")
            name, audio = p.name, p.open("rb")
        with audio:
            audio.seek(0)
            h = hashlib.sha256()
            for chunk in iter(lambda: audio.read(1 << 20), b""):
                h.update(chunk)
            # English hashes as before 0.3.0, so an English ticket from before still matches.
            for part in (transcript or "", word_edges, str(align_untranscribed), timestamps,
                         *([language] if language != "en" else [])):
                h.update(b"\0" + part.encode())
            ticket = _dir(key) / f"submit-{h.hexdigest()[:32]}.json"
            # ponytail: two identical calls at the same instant can both submit; lock per ticket if that matters.
            job_id = None
            if ticket.exists():  # the same upload in the last 24 h: reuse it unless it failed
                prior = json.loads(ticket.read_text())["job_id"]
                try:
                    if (await _job(key, prior)).get("state") != "failed":
                        job_id = prior
                except ToolError:
                    pass
            reused = job_id is not None
            if not reused:
                audio.seek(0)
                data = {"word_edges": word_edges, "timestamps": timestamps}
                if language != "en":  # an English request stays as it was before language existed
                    data["language"] = language
                if align_untranscribed:
                    data["align_untranscribed"] = "1"
                files: dict[str, Any] = {"audio": (name, audio)}
                if transcript is not None:  # never a *.json name: v1 would parse it as JSON
                    files["transcript"] = ("transcript.txt", transcript.encode(), "text/plain; charset=utf-8")
                async with _gateway(600) as c:
                    r = await c.post(API, headers={"X-API-Key": key}, data=data, files=files)
                if r.status_code not in (200, 202):
                    raise _fail(r)
                job_id = r.json()["job_id"]
                ticket.write_text(json.dumps({"job_id": job_id}))
    job, waited = await _wait(ctx, key, job_id, wait_s)
    if out_path and job.get("state") in FINAL:
        Path(out_path).expanduser().write_text(json.dumps(job, indent=1))
    out = _reply(job, detail, from_s, to_s, waited, local)
    if reused:
        out["reused"] = True
    if out_path and job.get("state") in FINAL:
        out["saved_to"] = str(Path(out_path).expanduser())
    return out


def build(local: bool, signin: oauth.Provider | None = None, resource: str = "") -> MCPServer:
    """The server: `local` (stdio) also takes files on this machine and writes results to them.
    With `signin`, every MCP request needs a bearer token, and one without gets the 401 that
    starts a chat app's sign-in."""
    auth = signin and AuthSettings(issuer_url=signin.issuer, resource_server_url=resource,
                                   validate_token_resource=False)  # the token is ours: only we can open it
    mcp = MCPServer("olign", title="Olign speech recognition and forced alignment", instructions=INSTRUCTIONS,
                    website_url="https://dashboard.olewave.com", version=version("olign-mcp"),
                    token_verifier=signin, auth=auth or None)
    align_ann = ToolAnnotations(title="Align a recording", read_only_hint=False, destructive_hint=False,
                                idempotent_hint=False, open_world_hint=True)
    get_ann = ToolAnnotations(title="Fetch an alignment", read_only_hint=True, destructive_hint=False,
                               open_world_hint=False)
    if local:
        async def align(ctx: Context,
                        audio_path: Annotated[str | None, Field(description=(
                            "Path of the recording on this machine: any common audio format, at most "
                            "100 MB and 3 hours."))] = None,
                        audio_url: Annotated[str | None, Field(description=(
                            "https URL of the recording, instead of audio_path."))] = None,
                        transcript: Transcript = None, transcript_url: TranscriptURL = None, language: Language = "en",
                        align_untranscribed: Untranscribed = False, word_edges: WordEdges = "phonetic",
                        timestamps: Timestamps = "word", wait_s: WaitS = 45, detail: Detail = None,
                        from_s: FromS = None, to_s: ToS = None, out_path: OutPath = None) -> dict[str, Any]:
            return await _align(ctx, audio_url=audio_url, audio_path=audio_path, transcript=transcript,
                                transcript_url=transcript_url, language=language,
                                align_untranscribed=align_untranscribed,
                                word_edges=word_edges, timestamps=timestamps, wait_s=wait_s, detail=detail,
                                from_s=from_s, to_s=to_s, out_path=out_path, local=True)

        async def get_alignment(ctx: Context, job_id: str, wait_s: WaitS = 30, detail: Detail = None,
                                from_s: FromS = None, to_s: ToS = None,
                                out_path: OutPath = None) -> dict[str, Any]:
            job, waited = await _wait(ctx, _key(ctx), job_id, wait_s)
            out = _reply(job, detail, from_s, to_s, waited, True)
            if out_path and job.get("state") in FINAL:
                Path(out_path).expanduser().write_text(json.dumps(job, indent=1))
                out["saved_to"] = str(Path(out_path).expanduser())
            return out
    else:
        async def align(ctx: Context,  # type: ignore[misc]
                        audio_url: Annotated[str, Field(description=(
                            "https URL of the recording: any common audio format, at most 100 MB and "
                            "3 hours. Downloaded once to send to olign, and not kept."))],
                        transcript: Transcript = None, transcript_url: TranscriptURL = None, language: Language = "en",
                        align_untranscribed: Untranscribed = False, word_edges: WordEdges = "phonetic",
                        timestamps: Timestamps = "word", wait_s: WaitS = 45, detail: Detail = None,
                        from_s: FromS = None, to_s: ToS = None) -> dict[str, Any]:
            return await _align(ctx, audio_url=audio_url, audio_path=None, transcript=transcript,
                                transcript_url=transcript_url, language=language,
                                align_untranscribed=align_untranscribed,
                                word_edges=word_edges, timestamps=timestamps, wait_s=wait_s, detail=detail,
                                from_s=from_s, to_s=to_s, out_path=None, local=False)

        async def get_alignment(ctx: Context, job_id: str, wait_s: WaitS = 30,  # type: ignore[misc]
                                detail: Detail = None, from_s: FromS = None,
                                to_s: ToS = None) -> dict[str, Any]:
            job, waited = await _wait(ctx, _key(ctx), job_id, wait_s)
            return _reply(job, detail, from_s, to_s, waited, False)

    mcp.add_tool(align, name="align", title="Align a recording", description=ALIGN_DOC, annotations=align_ann)
    mcp.add_tool(get_alignment, name="get_alignment", title="Fetch an alignment", description=GET_DOC,
                 annotations=get_ann)
    return mcp


def http_app():
    """The remote server: Streamable HTTP at OLIGN_MCP_PATH, plus /healthz, and the sign-in for
    the chat apps when OLIGN_MCP_OAUTH_SECRET is set."""
    path = os.environ.get("OLIGN_MCP_PATH", "/olign/mcp")
    resource = os.environ.get("OLIGN_MCP_PUBLIC_URL", "https://api.olewave.com").rstrip("/") + path
    secret = os.environ.get("OLIGN_MCP_OAUTH_SECRET", "").strip()
    signin = secret and oauth.Provider(secret, resource + "/oauth", CACHE / "oauth", _check_key) or None
    mcp = build(local=False, signin=signin, resource=resource)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    challenge = os.environ.get("OPENAI_APPS_CHALLENGE", "").strip()

    @mcp.custom_route("/.well-known/openai-apps-challenge", methods=["GET"])
    async def openai_apps_challenge(request: Request) -> PlainTextResponse:
        """OpenAI's domain check for the ChatGPT app directory: the token alone, as plain text."""
        return PlainTextResponse(challenge) if challenge else PlainTextResponse("not found", status_code=404)

    hosts = os.environ.get("OLIGN_MCP_ALLOWED_HOSTS", "api.olewave.com,localhost:*,127.0.0.1:*")
    app = mcp.streamable_http_app(
        streamable_http_path=path,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[h.strip() for h in hosts.split(",") if h.strip()],
            allowed_origins=[o.strip() for o in os.environ.get("OLIGN_MCP_ALLOWED_ORIGINS", "").split(",")
                             if o.strip()],
        ),
    )
    if signin:
        app.router.routes.extend(signin.routes())
    threading.Thread(target=_sweep_forever, name="cache-sweep", daemon=True).start()
    return app


def main() -> None:
    p = argparse.ArgumentParser(prog="olign-mcp", description=__doc__.splitlines()[0])
    p.add_argument("--stdio", action="store_true",
                   help="local mode for one user: speak MCP on stdin/stdout, key from OLIGN_KEY")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    a = p.parse_args()
    if a.stdio:
        build(local=True).run("stdio")
    else:
        import uvicorn

        uvicorn.run(http_app(), host=a.host, port=a.port, proxy_headers=True)


if __name__ == "__main__":
    main()
