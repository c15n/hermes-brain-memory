# Hermes' base class and setup, as tested

`memory_provider.py` is `agent/memory_provider.py` from
[NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) at tag
`v0.22.5` (Hermes v0.22.5, commit `bf0203a794a07aac3ff764972ab9087baa4e4f4e`),
byte for byte. `LICENSE` is that repository's licence, which covers both files below.

`memory_setup.py` is `hermes_cli/memory_setup.py` from the same tag and commit, byte for
byte: where `hermes memory setup` hands a provider's `post_setup` the whole setup, and the
`.env` writer the plugin's setup saves through (ADR-0070 §7). It is read by AST only,
never imported; its SHA-256 is pinned in `tests/support.py` beside the base class's.

The tests load the plugin against `memory_provider.py`, so the plugin runs on the real base class without
Hermes installed, and `test_hermes_contract.py` reads its hooks by AST. Its SHA-256 is
pinned in `tests/support.py`; an edit here is red.

To test against another Hermes version, replace both files with that tag's copies and
update `HERMES_TAG`, `HERMES_VERSION`, `HERMES_COMMIT`, `HERMES_BASE_SHA256` and
`HERMES_SETUP_SHA256` in
`tests/support.py`, and the version named in the README and the changelog.
