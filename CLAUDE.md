# avwx-bot

A Discord bot for aviation weather, written in Python with discord.py. It runs on
a Raspberry Pi 5 next to the pinball and folklore bots, and deploys over MQTT
on every push to main (see deploy/README.md). README.md has the features and
the layout.

## Conventions

- Every query and every piece of stored state is scoped by `guild_id`. A
  server's configuration is stored as one JSON document (`guild_config`), and
  `bot/guildcfg.py:effective()` lays it over the schema's defaults.
- `schema/config.schema.json` is the only definition of the settings. Changing
  it means changing `site/app.js` (the form) too. `tests/test_site_codec.py`
  checks that the JS validator agrees with `jsonschema`.
- The link format (`encode_fragment` / `decode_fragment`) is shared with
  `site/codec.js`. Keep both in step; the Node-driven tests catch drift.
- Discord IDs in configs are strings, because they don't fit in a JavaScript number.
- All HTTP goes through `bot/sources/http.py:Http`, which caches by URL with a
  TTL per product and retries passing failures (timeouts, 5xx, 429) twice after
  short waits. Never cache anything per guild there, and don't add retries
  around it.
- Rendering is CPU-bound. Run renderers through `asyncio.to_thread` from
  command handlers.
- Detect channel kinds by `channel.type`, not `isinstance`. That way
  announcement channels count as text, and the test fakes in `tests/fakes.py`
  work.
- Tests run offline against `tests/fixtures/`, which are real API responses.
  When the code needs a new field, refresh a fixture from the live API rather
  than inventing one.
- Comments explain *why*, the same as in the sibling repos.

## Club chat (`bot/chat/`)

- Claude never produces a number. Positions, winds, times, fuel, W&B and
  performance all come from tools backed by tested code (`route.py`,
  `flightwx.py`, `bot/wx/navlog.py`, `wb.py`, `perf.py`). A new capability is a
  new tool, not a prompt instruction to calculate.
- Every tool is read-only and reaches only fixed sources. Don't add one that
  fetches arbitrary URLs, reads arbitrary paths, or posts anywhere: that is what
  keeps prompt injection harmless. Re-validate inputs in code even though the
  schemas are strict.
- Each tool result carries an `attention` list decided in code
  (`bot/chat/summary.py`). Replies lead with it and stay brief, because members
  still get a full briefing elsewhere.
- Messages in an open thread that don't mention the bot pass `bot/chat/gate.py`
  (Haiku, yes/no) before the main model. It fails open: an error means reply.
  Daily limits and the typing indicator come after it, so chatter triggers
  neither.
- Conversation history is append-only and replayed byte for byte. Thinking
  blocks are only valid in the exact conversation that produced them, so never
  edit, reorder or trim stored messages. A tool call and its results are stored
  together.
- Aircraft profiles never get default values. A missing number rejects the
  profile. Performance lookups never extrapolate past a table.
- Each server's aircraft are in `CLUB_DIR/<guild id>/` (`fleet.Fleets`) and
  never answer for another server. A server without aircraft is offered
  `tools.definitions()` without the POH tools (W&B, takeoff and landing,
  manuals), and those refuse in code too. Its flight plans use the TAS and
  fuel flow members give.
- `tests/fakeclaude.py` scripts API responses. `scripts/chat_smoke.py` hits the
  real API and costs money: run it only by hand.

## Commands

```bash
.venv/bin/python -m pytest -q                       # full suite, under 2 s
.venv/bin/python -m bot.render.preview preview/     # render every card from fixtures
python scripts/build_site.py && python -m http.server -d _site 8000
```

## Secrets

`~/.emqx-logins.env` holds broker passwords. Never read it. The Discord token
and the Anthropic API key are in `.env` (gitignored), and the Pi's MQTT login
is in `deploy/.env.mqtt` (gitignored).
