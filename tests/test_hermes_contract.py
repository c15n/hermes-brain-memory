"""The plugin against Hermes' `agent/memory_provider.py` at the tested tag,
read by AST (ADR-0052 §10): every hook the plugin defines exists in the base
class with the same parameters, and every abstract method is implemented.

A Hermes whose interface moved breaks the plugin, not the Brain; this is where
that shows before the owner's Telegram does. Moving to another Hermes version
means replacing tests/hermes/memory_provider.py and the pins in support.py.
"""

from __future__ import annotations

import ast
import hashlib
import re
import unittest
from typing import Dict, List, Tuple

from tests.support import (
    HERMES_BASE,
    HERMES_BASE_SHA256,
    HERMES_SETUP,
    HERMES_SETUP_SHA256,
    HERMES_VERSION,
    PLUGIN,
)

Signature = Tuple[Tuple[str, ...], Tuple[str, ...], Tuple[str, ...], bool, bool]


def methods(path, class_name: str) -> Dict[str, ast.FunctionDef]:
    tree = ast.parse(path.read_text("utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return {
                item.name: item
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
    raise AssertionError(f"no class {class_name} in {path}")


def signature(fn: ast.FunctionDef) -> Signature:
    a = fn.args
    return (
        tuple(p.arg for p in a.posonlyargs),
        tuple(p.arg for p in a.args),
        tuple(p.arg for p in a.kwonlyargs),
        a.vararg is not None,
        a.kwarg is not None,
    )


def is_abstract(fn: ast.FunctionDef) -> bool:
    return any(
        (isinstance(d, ast.Name) and d.id == "abstractmethod")
        or (isinstance(d, ast.Attribute) and d.attr == "abstractmethod")
        for d in fn.decorator_list
    )


BASE = methods(HERMES_BASE, "MemoryProvider")

# Hooks Hermes' setup calls when a provider has them, not part of the base class:
# `hermes memory setup` hands the whole setup to `post_setup` (ADR-0070 §7).
SETUP_HOOKS = {"post_setup"}

SETUP_TREE = ast.parse(HERMES_SETUP.read_text("utf-8"))


def setup_function(name: str) -> ast.FunctionDef:
    for node in SETUP_TREE.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"no function {name} in {HERMES_SETUP}")
PLUGIN_METHODS = methods(PLUGIN / "__init__.py", "BrainMemoryProvider")


class HermesContract(unittest.TestCase):
    def test_the_base_class_is_the_tested_tag_unchanged(self) -> None:
        digest = hashlib.sha256(HERMES_BASE.read_bytes()).hexdigest()
        self.assertEqual(digest, HERMES_BASE_SHA256)

    def test_every_hook_the_plugin_defines_is_hermes_with_its_parameters(self) -> None:
        hooks: List[str] = [n for n in PLUGIN_METHODS if not n.startswith("_")]
        # The anchor: the hooks ADR-0052 §5 relies on are among them.
        for needed in (
            "name",
            "is_available",
            "initialize",
            "system_prompt_block",
            "prefetch",
            "get_tool_schemas",
            "recall_status",
            "on_turn_start",
            "on_session_switch",
        ):
            self.assertIn(needed, hooks)
        for hook in hooks:
            if hook in SETUP_HOOKS:
                continue  # Hermes finds these with hasattr; see the setup cases below.
            with self.subTest(hook):
                self.assertIn(hook, BASE, f"Hermes has no hook {hook}")
                self.assertEqual(signature(PLUGIN_METHODS[hook]), signature(BASE[hook]))

    def test_every_abstract_method_is_implemented(self) -> None:
        abstract = [n for n, fn in BASE.items() if is_abstract(fn)]
        self.assertIn("get_tool_schemas", abstract)
        for name in abstract:
            self.assertIn(name, PLUGIN_METHODS, name)

    def test_initialize_documents_platform_and_agent_context(self) -> None:
        doc = ast.get_docstring(BASE["initialize"]) or ""
        for kwarg in ("platform", "hermes_home", "agent_context"):
            self.assertIn(kwarg, doc)
        # The plugin gives the profile to "primary" alone and the persona to
        # every other value: the values Hermes names must include both kinds.
        for value in ('"primary"', '"subagent"', '"cron"'):
            self.assertIn(value, doc)

    def test_the_manifest_requires_a_hermes_the_tested_one_satisfies(self) -> None:
        # Hermes skips a plugin whose `requires_hermes` rejects the running
        # version before importing it; the floor is the oldest one tested.
        manifest = (PLUGIN / "plugin.yaml").read_text("utf-8")
        match = re.search(r'^requires_hermes: ">=(\d+)\.(\d+)\.(\d+)"$', manifest, re.M)
        self.assertIsNotNone(match, "plugin.yaml has no requires_hermes floor")
        assert match is not None
        floor = tuple(int(part) for part in match.groups())
        self.assertEqual(floor, (0, 21, 0))
        tested = tuple(int(part) for part in HERMES_VERSION.split("."))
        self.assertGreaterEqual(tested, floor)

    def test_the_hooks_the_plugin_leaves_alone_still_exist(self) -> None:
        # The plugin sends nothing of a conversation (ADR-0052 §12): these stay the
        # base class's, and a renamed one would be a hook Hermes calls that
        # the plugin never sees.
        for hook in ("sync_turn", "queue_prefetch", "on_session_end", "on_pre_compress",
                     "on_memory_write", "on_delegation", "identity_signature"):
            with self.subTest(hook):
                self.assertIn(hook, BASE)
                self.assertNotIn(hook, PLUGIN_METHODS)


class HermesSetupContract(unittest.TestCase):
    """`hermes memory setup brain` against Hermes' `hermes_cli/memory_setup.py` at the
    tested tag (ADR-0070 §7): the hook is called as the plugin defines it, and the two
    savers it uses exist with the parameters it passes."""

    def test_the_setup_file_is_the_tested_tag_unchanged(self) -> None:
        digest = hashlib.sha256(HERMES_SETUP.read_bytes()).hexdigest()
        self.assertEqual(digest, HERMES_SETUP_SHA256)

    def test_post_setup_is_found_by_hasattr_and_not_in_the_base_class(self) -> None:
        self.assertNotIn("post_setup", BASE)
        hook = setup_function("_post_setup_hook")
        checks = [
            node
            for node in ast.walk(hook)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "hasattr"
            and len(node.args) == 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "post_setup"
        ]
        self.assertEqual(len(checks), 1)

    def test_hermes_calls_post_setup_with_the_home_and_the_whole_config(self) -> None:
        hook = setup_function("_post_setup_hook")
        calls = [
            node
            for node in ast.walk(hook)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "post_setup"
        ]
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(len(call.args), 2)
        self.assertEqual(call.keywords, [])
        self.assertEqual(ast.unparse(call.args[0]), "str(get_hermes_home())")
        self.assertEqual(ast.unparse(call.args[1]), "config")
        # The plugin's hook takes exactly those two, positionally.
        self.assertEqual(
            signature(PLUGIN_METHODS["post_setup"]),
            ((), ("self", "hermes_home", "config"), (), False, False),
        )

    def test_both_setup_commands_stop_after_post_setup(self) -> None:
        # The plugin's hook owns the setup: Hermes returns when it took over, so
        # nothing of the schema path saves after it.
        for name in ("cmd_setup", "cmd_setup_provider"):
            with self.subTest(name):
                body = ast.unparse(setup_function(name))
                self.assertIn("if _post_setup_hook(provider, config):\n        return", body)

    def test_the_env_writer_takes_a_home_from_post_setup(self) -> None:
        fn = setup_function("_write_env_vars")
        self.assertEqual([a.arg for a in fn.args.args], ["env_writes", "hermes_home"])
        self.assertEqual(len(fn.args.defaults), 1)  # hermes_home is optional
        self.assertIn("post_setup", ast.get_docstring(fn) or "")

    def test_hermes_config_has_both_savers(self) -> None:
        # memory_setup.py imports them from hermes_cli.config: they exist under these
        # names at the tested tag, and save_config takes the config as one argument.
        names = {
            alias.name
            for node in ast.walk(SETUP_TREE)
            if isinstance(node, ast.ImportFrom) and node.module == "hermes_cli.config"
            for alias in node.names
        }
        self.assertIn("save_config", names)
        self.assertIn("save_env_value", names)
        one_argument = [
            node
            for node in ast.walk(SETUP_TREE)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "save_config"
            and len(node.args) == 1
        ]
        self.assertGreater(len(one_argument), 0)

    def test_the_plugin_saves_through_exactly_those_two(self) -> None:
        hook = PLUGIN_METHODS["post_setup"]
        imported = {
            (node.module, alias.name)
            for node in ast.walk(hook)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        self.assertEqual(
            imported,
            {
                ("hermes_cli.config", "save_config"),
                ("hermes_cli.memory_setup", "_write_env_vars"),
            },
        )


if __name__ == "__main__":
    unittest.main()
