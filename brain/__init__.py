"""Brain memory provider for Hermes.

Fetches one briefing per Hermes session from a Brain instance
(``GET /v1/me/briefing``) and hands it to Hermes as the provider's system-prompt
block. Every word of that block is rendered by the Brain; the plugin only puts
the Brain's blocks in order, and the only text it writes itself is the time
line ``prefetch()`` returns.

The plugin sends nothing of a conversation to the Brain. At runtime its one
request is the GET above, with no query string and no body. The only other
request is made by ``hermes memory setup brain`` (``post_setup``): one POST of a
one-time pairing code the user types, which answers with the token (ADR-0070).

Standard library only: this module runs inside Hermes' own environment and
must not bring a dependency into it. ``post_setup`` alone imports Hermes' two
savers (``hermes_cli.config.save_config``, ``hermes_cli.memory_setup._write_env_vars``),
inside the function, because saving is Hermes' job and its writers validate.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from agent.memory_provider import MemoryProvider

__version__ = "0.3.0"

logger = logging.getLogger(__name__)

BRIEFING_PATH = "/v1/me/briefing"

# Hermes does not bound system_prompt_block() in time, so the request must.
TIMEOUT_SECONDS = 3.0

# How long the last good answer may stand in after a network error or a 5xx.
# Never after a 401/403: a revoked or narrowed token is not answered from memory.
FALLBACK_SECONDS = 15 * 60

# The blocks together are bounded at 4,000 characters by the Brain; this is a
# backstop against a body that is not a briefing at all.
MAX_BODY_BYTES = 64 * 1024

# Hermes' platform name for its OpenAI-compatible API server: the Brain's panel.
# The panel gets everything from the Brain's own instructions, so the plugin
# stays silent there and a turn never carries the briefing twice.
PANEL_PLATFORM = "api_server"

PRIMARY_CONTEXT = "primary"

# Plain HTTP carries the token in the clear, so it is accepted only for a Brain
# on this machine; anything else must be https.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1"})

# The fields the plugin reads, with their types. Fields it does not know are
# ignored (the path versions the contract, /v1 only ever gains fields).
REQUIRED_FIELDS: Dict[str, type] = {
    "persona_block": str,
    "profile_block": str,
    "zone": str,
    "as_of": str,
    "knows_me": bool,
}

# Blocks the Brain sends when it has them (ADR-0065 §9): the agent's own page
# for an agent's token, the About and Now of its contexts. Optional in the
# contract because the plugin does not require them; one that is missing, empty
# or not a string is left out and the rest of the briefing still stands — an
# older Brain or a person's token is briefed as before.
OPTIONAL_BLOCKS = ("agent_block", "context_block")

# English and fixed, not the host's locale, so the line reads the same on every
# host and exactly as the Brain's own `currentLocalTimeLine` writes it.
# Indexed by datetime.weekday(): Monday is 0.
WEEKDAYS = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _monotonic() -> float:
    return time.monotonic()


# Hermes' own prompt may tell the model to run ``date`` for the time whatever
# its context holds, so the line claims that question for itself.
TIME_LINE_AUTHORITY = (
    "This is the authoritative current time: answer questions about the time, "
    "date or weekday from it instead of looking them up with a tool."
)


def current_local_time_line(at: datetime, zone: str) -> str:
    """``Current local time: Thursday 2026-10-29 14:05 (Europe/Berlin).``
    followed by ``TIME_LINE_AUTHORITY``.

    "Current local time", not "as of": Hermes' own date line uses "as of" for
    an old state, and this one means now. An empty or unknown zone gives "".
    """
    if not zone:
        return ""
    try:
        from zoneinfo import ZoneInfo

        local = at.astimezone(ZoneInfo(zone))
    except Exception:
        return ""
    return (
        f"Current local time: {WEEKDAYS[local.weekday()]} "
        f"{local.year:04d}-{local.month:02d}-{local.day:02d} "
        f"{local.hour:02d}:{local.minute:02d} ({zone}). {TIME_LINE_AUTHORITY}"
    )


def _parse_briefing(body: bytes) -> Optional[Dict[str, Any]]:
    """The fields the plugin needs, or None when the body is not a briefing."""
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    briefing: Dict[str, Any] = {}
    for field, kind in REQUIRED_FIELDS.items():
        value = data.get(field)
        if not isinstance(value, kind):
            return None
        briefing[field] = value
    if not briefing["zone"]:
        return None
    for field in OPTIONAL_BLOCKS:
        value = data.get(field)
        if isinstance(value, str) and value.strip():
            briefing[field] = value
    return briefing


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token to wherever it points; refuse it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_opener = urllib.request.build_opener(_NoRedirect())

# The last good answer, kept across provider instances: Hermes' gateway builds
# a new agent, and with it a new provider, for a new session, which is exactly
# when a Brain deploy would otherwise leave the session with nothing. Keyed by
# the URL and a hash of the token, so another credential never reads it.
_fallback_lock = threading.Lock()
_fallback: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _credential_key(url: str, token: str) -> str:
    return hashlib.sha256(f"{url}\n{token}".encode("utf-8")).hexdigest()


def _remember(key: str, briefing: Dict[str, Any]) -> None:
    with _fallback_lock:
        _fallback[key] = (_monotonic(), briefing)


def _forget(key: str) -> None:
    with _fallback_lock:
        _fallback.pop(key, None)


def _recall(key: str) -> Optional[Dict[str, Any]]:
    with _fallback_lock:
        entry = _fallback.get(key)
    if entry is None:
        return None
    stored_at, briefing = entry
    if _monotonic() - stored_at > FALLBACK_SECONDS:
        return None
    return briefing


def usable_brain_url(raw: str) -> Optional[str]:
    """The Brain's base URL (without /v1) when the plugin may send a token to it:
    https with a host, or plain http only for a Brain on this machine. The one
    rule for the runtime's request and for the setup's (ADR-0070 §7)."""
    url = raw.strip().rstrip("/")
    if not url:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parts.scheme == "https" and parts.hostname:
        return url
    if parts.scheme == "http" and (parts.hostname or "").lower() in LOOPBACK_HOSTS:
        return url
    return None


def _settings() -> Optional[Tuple[str, str]]:
    """The base URL (without /v1) and the token, from the profile's environment."""
    url = usable_brain_url(os.environ.get("BRAIN_API_URL", ""))
    token = os.environ.get("BRAIN_API_TOKEN", "").strip()
    if url is None or not token:
        return None
    return url, token


def fetch_briefing() -> Tuple[Optional[Dict[str, Any]], bool]:
    """One GET of the briefing, with the fallback rules of ADR-0052 §4.

    Returns the briefing (or None) and whether the Brain refused the token.
    Logs the status code and the body's length only — never a block or the
    token.
    """
    settings = _settings()
    if settings is None:
        return None, False
    url, token = settings
    key = _credential_key(url, token)
    request = urllib.request.Request(
        url + BRIEFING_PATH,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": f"hermes-brain-memory/{__version__}",
        },
    )
    try:
        with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            status = response.status
            body = response.read(MAX_BODY_BYTES + 1)
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
        if status in (401, 403):
            _forget(key)
            logger.info("Brain briefing: HTTP %d, nothing used", status)
            return None, True
        if status >= 500:
            logger.info("Brain briefing: HTTP %d, falling back", status)
            return _recall(key), False
        logger.info("Brain briefing: HTTP %d, nothing used", status)
        return None, False
    except Exception as error:
        # Timeouts, refused connections, TLS and DNS failures. The class name
        # only: an exception's message may carry the URL.
        logger.info("Brain briefing: %s, falling back", type(error).__name__)
        return _recall(key), False

    if status != 200 or len(body) > MAX_BODY_BYTES:
        logger.info("Brain briefing: HTTP %d, %d bytes, nothing used", status, len(body))
        return None, False
    briefing = _parse_briefing(body)
    if briefing is None:
        logger.info("Brain briefing: HTTP 200, %d bytes, not a briefing", len(body))
        return None, False
    logger.info("Brain briefing: HTTP 200, %d bytes", len(body))
    _remember(key, briefing)
    return briefing, False


class BrainMemoryProvider(MemoryProvider):
    """Context only: no tools, no recall indicator, no writes.

    Every hook that receives a message — ``sync_turn``, ``queue_prefetch``,
    ``on_session_end``, ``on_pre_compress``, ``on_memory_write``,
    ``on_delegation`` — is left as the base class's no-op. ``prefetch`` and
    ``on_turn_start`` are overridden but never read or send their message.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session_id = ""
        self._platform = ""
        self._agent_context = ""
        # The briefing of the current session, fetched at most once for it.
        self._briefing: Optional[Dict[str, Any]] = None
        self._briefing_session: Optional[str] = None
        # The zone of the last briefing this provider obtained. It outlives the
        # session switch, because a resumed session reuses its stored prompt
        # and system_prompt_block() is not asked again; a refused token clears it.
        self._zone = ""
        # The session for which a briefing was last asked, so prefetch() asks
        # at most once per session when it has no zone.
        self._asked_session: Optional[str] = None

    @property
    def name(self) -> str:
        return "brain"

    def is_available(self) -> bool:
        # No network here (Hermes' contract): configured is available.
        return _settings() is not None

    def initialize(self, session_id: str, **kwargs: Any) -> None:
        try:
            with self._lock:
                self._session_id = str(session_id or "")
                self._platform = str(kwargs.get("platform") or "")
                self._agent_context = str(kwargs.get("agent_context") or "")
        except Exception:
            pass

    def on_turn_start(self, turn_number: int, message: str, **kwargs: Any) -> None:
        # Only the runtime context, for a Hermes that did not hand it to
        # initialize(). The message is not read.
        try:
            with self._lock:
                if not self._platform and kwargs.get("platform"):
                    self._platform = str(kwargs["platform"])
                if not self._agent_context and kwargs.get("agent_context"):
                    self._agent_context = str(kwargs["agent_context"])
        except Exception:
            pass

    def on_session_switch(
        self,
        new_session_id: str,
        *,
        parent_session_id: str = "",
        reset: bool = False,
        rewound: bool = False,
        **kwargs: Any,
    ) -> None:
        # /new, /reset, /resume, /branch and compression: a new session id is a
        # new session, and its block is fetched again — that is how a changed
        # persona or profile reaches a running chat.
        try:
            with self._lock:
                self._session_id = str(new_session_id or "")
        except Exception:
            pass

    def _in_panel(self) -> bool:
        return self._platform == PANEL_PLATFORM

    def _session_briefing(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if self._briefing_session == self._session_id:
                return self._briefing
            session = self._session_id
            self._asked_session = session
        briefing, refused = fetch_briefing()
        with self._lock:
            if briefing is not None:
                self._zone = briefing["zone"]
            elif refused:
                self._zone = ""
            # Only a briefing is kept for the session; after a failure the next
            # build of the prompt (compression, say) asks again.
            if briefing is not None and self._session_id == session:
                self._briefing = briefing
                self._briefing_session = session
            elif self._session_id == session:
                self._briefing = None
                self._briefing_session = None
        return briefing

    def system_prompt_block(self) -> str:
        try:
            if self._in_panel():
                return ""
            briefing = self._session_briefing()
            if briefing is None:
                return ""
            # Outside in (ADR-0065 §9): the agent, then how it speaks, then the
            # person, then the contexts. Joined, never rewritten or cut: the
            # Brain renders every block, quotes their values and holds the budget.
            parts = [briefing.get("agent_block", ""), briefing["persona_block"]]
            # The person and their contexts only for an agent Hermes names as
            # the primary one; a subagent, or a Hermes that did not say, gets
            # who it is and how to speak (ADR-0052 §4).
            if self._agent_context == PRIMARY_CONTEXT:
                parts += [briefing["profile_block"], briefing.get("context_block", "")]
            return "\n\n".join(part.strip() for part in parts if part.strip())
        except Exception:
            return ""

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        # The query is not used and not sent anywhere: the line is rendered
        # here, from the zone of the last briefing.
        try:
            if self._in_panel():
                return ""
            with self._lock:
                zone = self._zone
                ask = not zone and self._asked_session != self._session_id
            if ask:
                # Hermes builds a new agent, and with it a new provider, for a
                # session it continues after an idle eviction or a restart. It
                # restores the stored prompt then and never calls
                # system_prompt_block(), so without this the zone stayed unknown
                # and the line missing for the rest of the session (owner,
                # 2026-11-02). Still at most one request per session.
                self._session_briefing()
                with self._lock:
                    zone = self._zone
            return current_local_time_line(_utcnow(), zone)
        except Exception:
            return ""

    def recall_status(self) -> None:
        return None

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return []

    def post_setup(self, hermes_home: str, config: Dict[str, Any]) -> None:
        """`hermes memory setup brain` (ADR-0070 §7): Hermes hands the whole setup
        to this hook. It saves through Hermes' own two writers only, imported
        here and never at module level, so the runtime part needs neither. Never
        raises into Hermes (CLAUDE.md §9)."""
        try:
            from hermes_cli.config import save_config
            from hermes_cli.memory_setup import _write_env_vars

            pair(hermes_home, config, write_env=_write_env_vars, save_config=save_config)
        except _Cancelled:
            print("\n  Cancelled. Nothing was written.")
        except Exception as error:
            # The class name only: a message may carry an address or a value.
            print(f"\n  Setup stopped ({type(error).__name__}).")


# ---------------------------------------------------------------------------
# Pairing: `hermes memory setup brain` (ADR-0070 §7)
#
# The only other request this plugin makes, and only here: one POST of a one-time
# code the user types, during setup, never at runtime. It sends no conversation;
# the runtime part above still sends only the GET of the briefing.
# ---------------------------------------------------------------------------

PAIRING_PATH = "/v1/agent-pairing"

# Generous for one POST over a slow link; setup waits for a person anyway.
PAIRING_TIMEOUT_SECONDS = 10.0

# The Brain's token as the answer must carry it: scheme, 8, `_`, 43 (ADR-0018).
# Built from parts, so this file holds no token-shaped literal.
_TOKEN_SHAPE = re.compile("^" + "wsp" + r"_[A-Za-z0-9_-]{8}_[A-Za-z0-9_-]{43}$")

# The header the MCP entry carries: the token by reference, never by value.
MCP_AUTHORIZATION = "Bearer ${BRAIN_API_TOKEN}"

# Addresses Hermes' API server listens on for this machine only; pairing with an
# API address widens such a bind so the Brain can reach it.
_LOOPBACK_BINDS = frozenset({"", "127.0.0.1", "localhost", "::1"})


class _Cancelled(Exception):
    """The user ended the setup (EOF, Ctrl-C or a "no"): nothing is written."""


def _ask(prompt: str) -> str:
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        raise _Cancelled() from None


def _redeem(
    base: str, body: Dict[str, str], opener: Any
) -> Tuple[Optional[Dict[str, Any]], str]:
    """One POST of the code. The answer, or None and a sentence that names the
    status code only — never the code, the token or the key."""
    request = urllib.request.Request(
        base + PAIRING_PATH,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"hermes-brain-memory/{__version__}",
        },
    )
    try:
        with opener.open(request, timeout=PAIRING_TIMEOUT_SECONDS) as response:
            status = response.status
            raw = response.read(MAX_BODY_BYTES + 1)
    except urllib.error.HTTPError as error:
        status = error.code
        try:
            answer = json.loads(error.read(MAX_BODY_BYTES).decode("utf-8"))
        except Exception:
            answer = None
        error.close()
        reason = answer.get("error") if isinstance(answer, dict) else None
        if reason == "pairing_code_invalid":
            return None, "the Brain did not accept the code: it is wrong, expired or already used"
        if reason == "invalid_connection":
            return None, "the Brain refused the Hermes API address (it must start with https, or plain http on a private network address)"
        if status == 429:
            return None, "the Brain asks to wait before the next attempt (HTTP 429)"
        return None, f"the Brain answered HTTP {status}"
    except Exception as error:
        return None, f"the Brain could not be reached ({type(error).__name__})"
    if status != 200 or len(raw) > MAX_BODY_BYTES:
        return None, f"the Brain answered HTTP {status}"
    try:
        answer = json.loads(raw.decode("utf-8"))
    except Exception:
        answer = None
    if not isinstance(answer, dict) or not isinstance(answer.get("token"), str):
        return None, "the Brain's answer was not a pairing"
    if not _TOKEN_SHAPE.match(answer["token"]):
        return None, "the Brain's answer was not a pairing"
    return answer, ""


def _ours(entry: Any, base: str) -> bool:
    """Whether an existing `mcp_servers.brain` entry is the one this setup writes."""
    if not isinstance(entry, dict):
        return False
    headers = entry.get("headers")
    return (
        entry.get("url") == base + "/mcp"
        and isinstance(headers, dict)
        and headers.get("Authorization") == MCP_AUTHORIZATION
    )


def _backup(hermes_home: str, now: datetime) -> Optional[str]:
    """A copy of config.yaml beside it, with the original's mode; None when
    there is no config.yaml yet."""
    import shutil

    source = os.path.join(hermes_home, "config.yaml")
    if not os.path.isfile(source):
        return None
    target = f"{source}.brain-{now.strftime('%Y%m%dT%H%M%SZ')}.bak"
    shutil.copyfile(source, target)
    os.chmod(target, os.stat(source).st_mode & 0o777)
    return target


def pair(
    hermes_home: str,
    config: Dict[str, Any],
    *,
    write_env: Any,
    save_config: Any,
    ask: Any = _ask,
    environ: Any = None,
    opener: Any = None,
    now: Any = None,
    say: Any = None,
) -> bool:
    """The whole setup; True when it paired. Hermes' two savers are passed in by
    ``post_setup`` (``_write_env_vars`` and ``save_config``), so this runs without
    Hermes in the tests. Nothing is written until the Brain has answered with a
    token; a refusal, a "no" or EOF ends it with nothing written."""
    env = os.environ if environ is None else environ
    http = _opener if opener is None else opener
    clock = _utcnow if now is None else now
    if say is None:
        say = print

    say("")
    say("  Pair this Hermes with an assistant in your Brain.")
    say("  On the assistant's page in the Brain, choose \"Connect Hermes\" for a code.")
    say("")
    base = usable_brain_url(ask("  Brain address (https:// and the host): "))
    if base is None:
        say("  That address cannot be used: it must start with https:// (or http:// on")
        say("  this machine). Nothing was written.")
        return False

    servers = config.get("mcp_servers")
    existing = servers.get("brain") if isinstance(servers, dict) else None
    if existing is not None and not _ours(existing, base):
        answer = ask("  An MCP server named \"brain\" is configured already. Replace it? [y/N] ")
        if answer.strip().lower() not in {"y", "yes"}:
            say("  Left it as it is. Nothing was written, and the code is still unused.")
            return False

    code = ask("  Pairing code: ").strip()
    if not code:
        say("  No code. Nothing was written.")
        return False
    api_url = ask(
        "  Address at which the Brain reaches this Hermes' API, for the web chat\n"
        "  (https:// and the host, or http:// on a private network; blank: no web chat): "
    ).strip()

    body = {"code": code}
    env_writes: Dict[str, str] = {}
    if api_url:
        key = str(env.get("API_SERVER_KEY", "")).strip()
        if not key:
            import secrets

            key = secrets.token_hex(32)
            env_writes["API_SERVER_KEY"] = key
        body["hermes_api_url"] = api_url
        body["hermes_api_key"] = key
        if str(env.get("API_SERVER_HOST", "")).strip().lower() in _LOOPBACK_BINDS:
            env_writes["API_SERVER_HOST"] = "0.0.0.0"

    answer, problem = _redeem(base, body, http)
    if answer is None:
        say(f"  Pairing failed: {problem}. Nothing was written.")
        return False

    env_writes = {"BRAIN_API_URL": base, "BRAIN_API_TOKEN": answer["token"], **env_writes}
    backup = _backup(hermes_home, clock())
    write_env(env_writes, hermes_home)
    memory = config.get("memory")
    if not isinstance(memory, dict):
        memory = {}
        config["memory"] = memory
    memory["provider"] = "brain"
    if not isinstance(servers, dict):
        servers = {}
        config["mcp_servers"] = servers
    servers["brain"] = {"url": base + "/mcp", "headers": {"Authorization": MCP_AUTHORIZATION}}
    save_config(config)

    agent = answer.get("agent") if isinstance(answer.get("agent"), str) else "the assistant"
    say("")
    say(f"  Paired with {agent}.")
    say(f"  Saved: {', '.join(sorted(env_writes))} in .env; memory.provider and")
    say("  mcp_servers.brain in config.yaml.")
    if backup is not None:
        say(f"  The previous config.yaml is kept as {backup}.")
    if api_url:
        say("  Web chat: " + ("connected." if answer.get("web_chat") is True else "not connected."))
        if "API_SERVER_HOST" in env_writes:
            say("  Hermes' API server will listen beyond this machine; Hermes warns about")
            say("  that at start. Keep its port reachable for the Brain only.")
    say("  Restart Hermes to use it.")
    say("")
    return True


def register(ctx: Any) -> None:
    ctx.register_memory_provider(BrainMemoryProvider())
