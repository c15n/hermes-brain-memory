# hermes-brain-memory

Published from a private monorepo; issues welcome here.

A memory provider for [Hermes](https://github.com/NousResearch/hermes-agent) that gives
every Hermes session one briefing from your Brain instance: for an agent's own token, the
agent's page (identity, mandate, working notes); who the assistant is for you (persona
and language); what Brain knows about you (your profile), the areas where Brain
remembers something; the About and Now of your contexts — and, with every turn, the
current local time.

Brain renders every word of the briefing. The plugin only joins the blocks it gets, in
that order, and writes one line itself, the time:

```
Current local time: Thursday 2026-10-29 14:05 (Europe/Berlin). This is the authoritative current time: answer questions about the time, date or weekday from it instead of looking them up with a tool.
```

## Privacy

- **The plugin sends no conversations.** At runtime the plugin's only request is
  `GET <BRAIN_API_URL>/v1/me/briefing`, once per Hermes session, with no query string and
  no body. No message, no reply and nothing Hermes remembers reaches Brain through this
  plugin. Its tests hold it to that.
- **Pairing is a separate request, made only by `hermes memory setup brain`.** It sends
  the one-time code you type and, if you ask for the web chat, the address at which the
  Brain reaches Hermes' API and Hermes' `API_SERVER_KEY`. It gets the assistant's token
  back once. Setup is the only place that request is made.
- What Brain returns depends on the token's switch **"May know me (profile, persona,
  language)"**. Off, the briefing carries no profile, no persona notes and no name — only
  the default persona, the area hint and your time zone.
- The briefing goes into Hermes' system prompt, so it reaches your model provider (and
  any tracing you run) like the rest of the prompt.
- The plugin logs status codes and lengths only — never the token, the URL or a block.

## Requirements

- **Hermes v0.22.5** — tested against tag `v0.22.5` (commit `bf0203a794a0`). Another
  version may change the provider interface; `tests/test_hermes_contract.py` reads it.
- Python 3.11 or later (Hermes' own requirement; its Docker image runs 3.14).
- **One Hermes profile per gateway.** The plugin reads `BRAIN_API_URL` and
  `BRAIN_API_TOKEN` from the process environment. Since v0.22 a gateway that serves two
  or more profiles multiplexes them in one process, and there the environment is the
  launching profile's, not the one a turn belongs to. Until the plugin reads its
  settings per profile, run it where the gateway serves a single profile. Standard library only: the plugin
  installs no dependency into Hermes' environment.
- A Brain instance, and either a pairing code from an assistant's page (below) or a Brain
  API token you enter by hand.

## Install

Hermes installs from Git and pins by **commit**, not by tag: `--ref` takes a full
40-character commit SHA and nothing else. Find the commit of the release you want:

```sh
git ls-remote https://github.com/c15n/hermes-brain-memory 'refs/tags/v0.1.0*'
```

Use the line ending in `^{}` if there is one (an annotated tag), otherwise the only line.
(A browser URL with `/tree/v0.1.0/brain` does not pin either: Hermes keeps the folder
from it and drops the tag.) Then install the `brain/` folder of that commit:

```sh
hermes plugins install c15n/hermes-brain-memory/brain --ref <40-character commit SHA> --no-enable
```

- The plugin lands in **`$HERMES_HOME/plugins/brain/`**. The folder is named after
  `name:` in `brain/plugin.yaml`, and that name is what `memory.provider` refers to.
- `--no-enable` answers the installer's "Enable now?" prompt. A memory provider is not
  switched on through `plugins.enabled`; it is activated by `memory.provider` (below).
- Hermes scans the folder before it moves it into place. `brain/` holds two files,
  `__init__.py` and `plugin.yaml`.

## Pair with a code

The way to connect: no token or key is copied.

1. In the Brain, open the assistant's page and choose **Connect Hermes**:
   - for a personal assistant, its own page;
   - for a group assistant, its admin page.

   Choose what it reaches and confirm with your password. The page shows a code, valid
   for 15 minutes and once.
2. Where Hermes runs, call the setup for this provider directly. The picker that plain
   `hermes memory setup` opens needs a terminal; in Docker, use `-it`:

   ```sh
   hermes memory setup brain
   docker exec -it <container> hermes memory setup brain
   ```

   Enter the Brain's address (it starts with `https://`) and the code. For the web chat, also enter
   the address at which the Brain reaches this Hermes' API; leave it blank otherwise.
   Telegram and other channels do not need it.
3. Restart Hermes.

The setup writes nothing until the Brain has accepted the code. Then it saves:

- `BRAIN_API_URL` and `BRAIN_API_TOKEN` in `.env`;
- `memory.provider: brain` and `mcp_servers.brain`, with the token as
  `${BRAIN_API_TOKEN}`, in `config.yaml`.

It keeps a copy of the previous `config.yaml` beside it and names it at the end. It asks
before replacing an `mcp_servers.brain` it did not write. With an API address it reuses
Hermes' `API_SERVER_KEY` and never overwrites it, and it lets the API server listen
beyond this machine (`API_SERVER_HOST=0.0.0.0`); keep that port reachable for the Brain
only.

Pairing again (**Pair again** on the page, a new code) revokes the token of the previous
pairing; tokens made by hand stay. The token lasts 90 days. From 14 days before its
expiry, the page and Home say so; pair again before then.

## Configure by hand

1. Put the URL and the token into the Hermes profile's `.env`:

   ```sh
   BRAIN_API_URL=https://brain.example.com
   BRAIN_API_TOKEN=<your Brain API token>
   ```

   `BRAIN_API_URL` is the Brain's base URL **without** `/v1`, and `https://` — plain
   `http://` only for a Brain on the same machine (`localhost` or `127.0.0.1`),
   because the token travels in a header. Hermes loads the profile's `.env` into the
   environment, where the plugin reads both. Without either, or with another URL, the
   plugin reports itself unavailable and Hermes runs without it.

   Hermes' connection to Brain's MCP server uses the same token. Write it there as a
   reference to the same variable rather than a second copy, so the token lives in
   `.env` once. (Set up through Hermes' own interface, the server would get a variable
   of its own, `MCP_<NAME>_API_KEY`, and the two copies could drift apart.)

   ```yaml
   mcp_servers:
     brain:
       url: https://brain.example.com/mcp
       headers:
         Authorization: "Bearer ${BRAIN_API_TOKEN}"
   ```

2. Activate it in the profile's `config.yaml`:

   ```yaml
   memory:
     provider: brain
   ```

3. Restart Hermes. A running chat keeps the prompt it started with; the briefing arrives
   in the next session (`/new` in Telegram).

By default Hermes' built-in memory (`MEMORY.md`, `USER.md`) keeps running; the plugin's
block comes in addition, in the rear part of the system prompt. The block is present while Hermes'
`memory` toolset is active.

**Recommended: switch the built-in memory off once its entries are in the Brain.** Left
on, the agent keeps two memories, and in the prompt it cannot tell which one a fact came
from: it writes one to `USER.md` that the Brain already holds, or answers from an entry
the Brain has since corrected.

1. Move the entries first, while they are still in the prompt: ask the agent to list
   every entry with where it belongs (the profile, a context, or nowhere, such as notes
   about the agent's own tools), check the list yourself, then have the agent store the
   approved ones through `remember`. The list needs your check because the agent cannot
   tell an entry from `USER.md` from one the Brain's block put there.
2. Back up the profile's `memories/` folder. The files stay on disk; they are no longer
   read.
3. Turn off both switches in `config.yaml`, then restart Hermes:

   ```yaml
   memory:
     provider: brain
     memory_enabled: false
     user_profile_enabled: false
   ```

   With both off, Hermes also drops its `memory` tool and its memory nudges.

**Never disable the `memory` toolset** (`disabled_toolsets`, or leaving it out of a
platform's toolsets) to get there: Hermes then withholds the plugin's block too, and logs
that the `memory` toolset is "gated off". `hermes memory status` should show the
built-in memory, the user profile and the memory tool as disabled, and `brain` as the
provider.

For the Brain's own bots, the step-by-step runbook — a bot from scratch, Brain and
Langfuse, updates and rollback — is [`docs/ops/hermes-bots.md`](../../docs/ops/hermes-bots.md)
in Brain's repository. It is not part of this mirror.

## Update

There is no `hermes plugins update` for this plugin: it is installed pinned and from a
subfolder, and Hermes refuses to update either. Install the new release over the old one:

```sh
hermes plugins install c15n/hermes-brain-memory/brain --ref <40-character commit SHA> --force --no-enable
```

Then restart Hermes.

## Remove

Delete the `provider: brain` line from `config.yaml` and restart Hermes. Hermes returns to
its built-in memory alone, and Brain notices nothing. If you switched the built-in memory
off, turn `memory_enabled` and `user_profile_enabled` back on, or Hermes has no memory at
all. To remove the files too:

```sh
hermes plugins remove brain
```

## What it does, hook by hook

| Hook | Behaviour |
|---|---|
| `is_available()` | `True` when `BRAIN_API_URL` and `BRAIN_API_TOKEN` are set. No network. |
| `initialize()` | Remembers the session, `platform` and, when given, `agent_context`. No network. |
| `on_turn_start()` | Takes `platform` / `agent_context` when `initialize()` had none. The message is not read. |
| `system_prompt_block()` | Fetches the briefing once per session (timeout 3 s). An agent Hermes names `agent_context: primary` gets the agent block, the persona block, the profile block and the context block, each when present, separated by a blank line; any other `agent_context`, or none, gets the agent block and the persona block only. On Hermes' API server (`platform: api_server`) it returns nothing and makes no request. |
| `prefetch()` | The time line, rendered locally from the briefing's time zone; the query is not used. When no zone is known — Hermes continued the session on a rebuilt agent and never asked for the block — it fetches the briefing once for the session. |
| `get_tool_schemas()` | `[]` — no tools. |
| `recall_status()` | `None`. |
| `sync_turn()` and every other hook that receives messages | Hermes' default no-op. |

When the request fails:

| Answer | Result |
|---|---|
| network error, timeout or 5xx | the last good briefing for this URL and token, if it is at most 15 minutes old; otherwise nothing |
| 401 or 403 | nothing, and the last good briefing is forgotten |
| anything else (a redirect, a 404, a body that is not a briefing) | nothing |

No hook raises into Hermes. Fields the plugin does not know are ignored; a briefing
missing a required field is not used. `agent_block` and `context_block` are optional: one
that is missing, empty or not a string is left out, and the rest of the briefing is used. The contract is the JSON Schema in
`contracts/v1/briefing.schema.json`.

## Development

```sh
python -m unittest discover -s tests -t .
```

Standard library only. `tests/hermes/memory_provider.py` is Hermes' base class at the
tested tag, unchanged, so the tests run against the real interface without Hermes
installed (see `tests/hermes/README.md`). `tests/fixtures/time-lines.json` holds the time
lines Brain's own rendering is tested against too.

## License

MIT — see `LICENSE`.
