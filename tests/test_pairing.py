"""`hermes memory setup brain` against a local Brain (ADR-0070 §7): one POST of the
code, nothing written until the Brain answered with a token, Hermes' two savers and
nothing else, and the runtime part unchanged."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import types
import unittest
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from unittest import mock

from tests.support import FakeBrain, load_plugin

brain = load_plugin()

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
# Token-shaped, built from parts so the folder holds no such literal (test_boundary).
PAIRED = "ws" + "p_" + "AbCdEfGh" + "_" + "t" * 43
CODE = "wpc_" + "a1B2c3D4" + "_" + "c" * 43


class Answers:
    """The person at the keyboard: scripted answers, then end of input."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.asked: List[str] = []

    def __call__(self, prompt: str) -> str:
        self.asked.append(prompt)
        if not self.answers:
            raise brain._Cancelled()
        return self.answers.pop(0)


class PairingCase(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FakeBrain()
        self.addCleanup(self.server.close)
        self.server.answer(200, {"token": PAIRED, "agent": "Metis", "web_chat": False})
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = home.name
        with open(os.path.join(self.home, "config.yaml"), "w", encoding="utf-8") as f:
            f.write("model: x\n")
        os.chmod(os.path.join(self.home, "config.yaml"), 0o640)
        self.env_writes: List[Dict[str, str]] = []
        self.saved: List[Dict[str, Any]] = []
        self.said: List[str] = []
        self.config: Dict[str, Any] = {"memory": {}}

    def pair(self, answers: Answers, environ: Optional[Dict[str, str]] = None) -> bool:
        return brain.pair(
            self.home,
            self.config,
            write_env=lambda env, home: self.env_writes.append(dict(env)),
            save_config=lambda config: self.saved.append(json.loads(json.dumps(config))),
            ask=answers,
            environ={} if environ is None else environ,
            now=lambda: NOW,
            say=self.said.append,
        )

    def assertNothingWritten(self) -> None:
        self.assertEqual(self.env_writes, [])
        self.assertEqual(self.saved, [])
        self.assertEqual(os.listdir(self.home), ["config.yaml"])

    def output(self) -> str:
        return "\n".join(self.said)


class NothingWrittenUnlessPaired(PairingCase):
    def test_a_refused_code_writes_nothing(self) -> None:
        self.server.answer(400, {"error": "pairing_code_invalid"})
        self.assertFalse(self.pair(Answers(self.server.url, CODE, "")))
        self.assertNothingWritten()
        self.assertIn("wrong, expired or already used", self.output())

    def test_any_other_answer_or_none_writes_nothing(self) -> None:
        for status, body in (
            (500, {"error": "x"}),
            (429, {"error": "rate_limited"}),
            (200, {"token": "not a token"}),
            (200, b"not json"),
        ):
            with self.subTest(status=status, body=body):
                self.server.answer(status, body)
                self.assertFalse(self.pair(Answers(self.server.url, CODE, "")))
                self.assertNothingWritten()

    def test_an_unreachable_brain_writes_nothing(self) -> None:
        url = self.server.url
        self.server.close()
        self.assertFalse(self.pair(Answers(url, CODE, "")))
        self.assertNothingWritten()

    def test_a_brain_address_the_runtime_would_not_use_ends_before_anything(self) -> None:
        for address in ("http://brain.example.com", "ftp://brain.example.com", "", "brain"):
            with self.subTest(address):
                self.assertFalse(self.pair(Answers(address, CODE, "")))
                self.assertNothingWritten()
        self.assertEqual(self.server.requests, [])

    def test_a_foreign_mcp_entry_is_replaced_only_after_a_yes(self) -> None:
        self.config["mcp_servers"] = {"brain": {"url": "https://other.example.com/mcp"}}
        self.assertFalse(self.pair(Answers(self.server.url, "n")))
        self.assertNothingWritten()
        self.assertEqual(self.server.requests, [], "the code stays unspent")

        self.assertTrue(self.pair(Answers(self.server.url, "y", CODE, "")))
        self.assertEqual(
            self.saved[-1]["mcp_servers"]["brain"]["url"], self.server.url + "/mcp"
        )

    def test_its_own_entry_is_replaced_without_asking(self) -> None:
        self.config["mcp_servers"] = {
            "brain": {
                "url": self.server.url + "/mcp",
                "headers": {"Authorization": "Bearer ${BRAIN_API_TOKEN}"},
            }
        }
        answers = Answers(self.server.url, CODE, "")
        self.assertTrue(self.pair(answers))
        self.assertEqual(len(answers.asked), 3)

    def test_end_of_input_through_post_setup_writes_nothing(self) -> None:
        provider = brain.BrainMemoryProvider()
        with HermesSavers() as savers, mock.patch("builtins.input", side_effect=EOFError):
            provider.post_setup(self.home, self.config)
        self.assertEqual(savers.env_writes, [])
        self.assertEqual(savers.saved, [])
        self.assertEqual(os.listdir(self.home), ["config.yaml"])


class Paired(PairingCase):
    def test_it_saves_through_hermes_writers_exactly_this(self) -> None:
        self.assertTrue(self.pair(Answers(self.server.url, CODE, "")))
        self.assertEqual(
            self.env_writes,
            [{"BRAIN_API_URL": self.server.url, "BRAIN_API_TOKEN": PAIRED}],
        )
        self.assertEqual(len(self.saved), 1)
        self.assertEqual(self.saved[0]["memory"], {"provider": "brain"})
        self.assertEqual(
            self.saved[0]["mcp_servers"],
            {
                "brain": {
                    "url": self.server.url + "/mcp",
                    "headers": {"Authorization": "Bearer ${BRAIN_API_TOKEN}"},
                }
            },
        )

    def test_one_post_of_the_code_and_nothing_else(self) -> None:
        self.assertTrue(self.pair(Answers(self.server.url, CODE, "")))
        self.assertEqual(len(self.server.requests), 1)
        request = self.server.requests[0]
        self.assertEqual((request.method, request.path), ("POST", "/v1/agent-pairing"))
        self.assertEqual(json.loads(request.body), {"code": CODE})
        self.assertNotIn("Authorization", request.headers)

    def test_a_redirect_is_not_followed(self) -> None:
        self.server.location = "http://127.0.0.1:9/elsewhere"
        self.server.answer(302, {"token": PAIRED})
        self.assertFalse(self.pair(Answers(self.server.url, CODE, "")))
        self.assertEqual(len(self.server.requests), 1)
        self.assertNothingWritten()

    def test_config_yaml_is_kept_beside_it_with_its_mode_and_named(self) -> None:
        self.assertTrue(self.pair(Answers(self.server.url, CODE, "")))
        backup = os.path.join(self.home, "config.yaml.brain-20261201T120000Z.bak")
        self.assertTrue(os.path.isfile(backup))
        self.assertEqual(stat.S_IMODE(os.stat(backup).st_mode), 0o640)
        with open(backup, encoding="utf-8") as f:
            self.assertEqual(f.read(), "model: x\n")
        self.assertIn(backup, self.output())

    def test_the_closing_message_asks_for_a_restart_and_names_no_secret(self) -> None:
        self.assertTrue(self.pair(Answers(self.server.url, CODE, "")))
        out = self.output()
        self.assertIn("Restart Hermes", out)
        self.assertIn("Metis", out)
        self.assertNotIn(PAIRED, out)
        self.assertNotIn(CODE, out)


class WebChat(PairingCase):
    def test_an_existing_api_key_is_reported_and_never_overwritten(self) -> None:
        existing = "k" * 40
        self.server.answer(200, {"token": PAIRED, "agent": "Metis", "web_chat": True})
        self.assertTrue(
            self.pair(
                Answers(self.server.url, CODE, "https://hermes.example.com"),
                {"API_SERVER_KEY": existing},
            )
        )
        sent = json.loads(self.server.requests[0].body)
        self.assertEqual(
            sent,
            {
                "code": CODE,
                "hermes_api_url": "https://hermes.example.com",
                "hermes_api_key": existing,
            },
        )
        self.assertNotIn("API_SERVER_KEY", self.env_writes[0])
        self.assertEqual(self.env_writes[0]["API_SERVER_HOST"], "0.0.0.0")
        self.assertNotIn(existing, self.output())
        self.assertIn("Web chat: connected.", self.output())

    def test_a_key_is_created_only_when_there_is_none(self) -> None:
        self.assertTrue(
            self.pair(Answers(self.server.url, CODE, "https://hermes.example.com"))
        )
        created = self.env_writes[0]["API_SERVER_KEY"]
        self.assertRegex(created, r"^[0-9a-f]{64}$")
        self.assertEqual(json.loads(self.server.requests[0].body)["hermes_api_key"], created)

    def test_a_host_that_is_not_loopback_stays(self) -> None:
        self.assertTrue(
            self.pair(
                Answers(self.server.url, CODE, "https://hermes.example.com"),
                {"API_SERVER_KEY": "k" * 40, "API_SERVER_HOST": "hermes.example.com"},
            )
        )
        self.assertNotIn("API_SERVER_HOST", self.env_writes[0])

    def test_without_an_address_no_key_and_no_host(self) -> None:
        self.assertTrue(self.pair(Answers(self.server.url, CODE, "")))
        self.assertEqual(set(self.env_writes[0]), {"BRAIN_API_URL", "BRAIN_API_TOKEN"})

    def test_a_refused_address_writes_nothing(self) -> None:
        self.server.answer(400, {"error": "invalid_connection", "reason": "invalid-url"})
        self.assertFalse(
            self.pair(Answers(self.server.url, CODE, "http://hermes.example.com"))
        )
        self.assertNothingWritten()


class HermesSavers:
    """`hermes_cli.config` and `hermes_cli.memory_setup` as Hermes has them, recording."""

    def __init__(self, fail: bool = False) -> None:
        self.env_writes: List[Dict[str, str]] = []
        self.saved: List[Dict[str, Any]] = []
        self.fail = fail

    def __enter__(self) -> "HermesSavers":
        package = types.ModuleType("hermes_cli")
        config = types.ModuleType("hermes_cli.config")
        setup = types.ModuleType("hermes_cli.memory_setup")

        def save_config(value: Dict[str, Any]) -> None:
            if self.fail:
                raise OSError("disk full")
            self.saved.append(value)

        config.save_config = save_config  # type: ignore[attr-defined]
        setup._write_env_vars = (  # type: ignore[attr-defined]
            lambda env, home=None: self.env_writes.append(dict(env))
        )
        self._patch = mock.patch.dict(
            sys.modules,
            {"hermes_cli": package, "hermes_cli.config": config, "hermes_cli.memory_setup": setup},
        )
        self._patch.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._patch.stop()


class PostSetup(PairingCase):
    def test_post_setup_uses_hermes_savers_and_never_raises(self) -> None:
        provider = brain.BrainMemoryProvider()
        answers = iter([self.server.url, CODE, ""])
        with HermesSavers() as savers, mock.patch(
            "builtins.input", side_effect=lambda prompt="": next(answers)
        ), mock.patch.object(brain, "_utcnow", lambda: NOW), mock.patch(
            "builtins.print"
        ):
            provider.post_setup(self.home, self.config)
        self.assertEqual(savers.env_writes[0]["BRAIN_API_TOKEN"], PAIRED)
        self.assertEqual(savers.saved[0]["memory"]["provider"], "brain")

    def test_a_failing_saver_ends_with_a_line_not_an_exception(self) -> None:
        provider = brain.BrainMemoryProvider()
        answers = iter([self.server.url, CODE, ""])
        printed: List[str] = []
        with HermesSavers(fail=True), mock.patch(
            "builtins.input", side_effect=lambda prompt="": next(answers)
        ), mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            provider.post_setup(self.home, self.config)
        self.assertTrue(any("Setup stopped (OSError)" in line for line in printed))
        self.assertFalse(any("disk full" in line for line in printed))


class RuntimeUnchanged(PairingCase):
    def test_a_whole_session_still_sends_only_the_briefing_get(self) -> None:
        # Pairing is setup's alone: a provider used at runtime never posts a code.
        self.server.answer(200, None)
        with mock.patch.dict(
            os.environ, {"BRAIN_API_URL": self.server.url, "BRAIN_API_TOKEN": PAIRED}
        ):
            provider = brain.BrainMemoryProvider()
            provider.initialize("s1", platform="telegram", agent_context="primary")
            provider.system_prompt_block()
            provider.prefetch("anything")
            provider.on_turn_start(1, "anything")
        self.assertEqual(
            [(r.method, r.path) for r in self.server.requests], [("GET", "/v1/me/briefing")]
        )


if __name__ == "__main__":
    unittest.main()
