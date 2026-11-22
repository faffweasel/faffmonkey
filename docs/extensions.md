# Extensions

An extension is one Python module in `$FAFF_HOME/extensions/` that
implements a seam Protocol from `src/faffmonkey/seams/`: a channel, a
model provider, a search provider, a transcriber or a synthesiser. The
container mounts `extensions/` read-only, so extensions are installed
from the host. Modules sit at the top level: wiring refuses a package
directory under `extensions/`, and refuses to start if
`extensions/__init__.py` exists.

The implementations faffmonkey ships are in the checkout's `contrib/`:

```
contrib/
  channel_telegram.py              Telegram channel (python-telegram-bot)
  channel_discord.py               Discord channel (discord.py)
  search_provider_brave.py         Brave Search (stdlib only)
  transcriber_openai.py            OpenAI-compatible speech-to-text (stdlib only)
  synthesiser_openai.py            OpenAI-compatible text-to-speech (stdlib only)
  skills/                          Optional skills, see skills.md
  providers/openai-compatible/     Provider presets
```

`contrib/skills/` holds skills, installed with `faff skill install`
([skills.md](skills.md)). `contrib/providers/` holds the presets
`faff setup provider` offers; the provider itself is built in
([Adding a preset](configuration.md#adding-a-preset)).

## The wizards

The wizards run on the host, from the checkout, and refuse inside the
container. Each copies its module from `contrib/` into
`$FAFF_HOME/extensions/`, records it in `extensions/.origin.json`, and
writes the key to `state/.env` and its settings to `state/config.json`.

Re-running a wizard replaces its whole block in `state/config.json`:
`allowed_users` added by hand go back to the one id you enter, Discord's
`group_policy` goes back to `mention`, and a voice re-run that turns on
only one side removes the other.

### Telegram

```bash
./bin/faff setup telegram
docker compose build
docker compose up -d
```

1. Copies `channel_telegram.py` and adds `python-telegram-bot>=21,<22`
   to the image's pip requirements, hence the build.
2. Walks through creating a bot with @BotFather and checks the token
   with Telegram.
3. Writes `TELEGRAM_BOT_TOKEN` to `state/.env`.
4. Asks for your Telegram user id (from @userinfobot) and makes you the
   only allowed user.
5. Adds any missing [default daily jobs](operating.md#cron).

Scheduled messages start once you have sent the bot a direct message.
At startup the bot's command menu is set to faffmonkey's slash
commands, replacing whatever a reused bot had. The Start button's
`/start` is answered as `/help`.

### Discord

```bash
./bin/faff setup discord
docker compose build
docker compose up -d
```

1. Copies `channel_discord.py` and adds `discord.py>=2,<3`.
2. Walks through creating an application in the Discord Developer
   Portal, including the Message Content privileged intent, and checks
   the token.
3. Writes `DISCORD_BOT_TOKEN` to `state/.env`.
4. Asks for your Discord user id and makes you the only allowed user,
   with `group_policy: "mention"`: in a server (a guild, in Discord's
   terms) the bot answers only when @mentioned.
5. Adds any missing [default daily jobs](operating.md#cron).
6. Prints the steps to generate the invite URL in the Developer Portal.

Scheduled messages start once you have sent the bot a direct message.
Who the bot answers in a server or a Telegram group, and what a group
conversation can see, is under [Channels](operating.md#channels).

### Search

```bash
./bin/faff setup search
docker compose up -d
```

1. Offers Brave Search, the only search provider.
2. Copies `search_provider_brave.py`.
3. Asks for the Brave API key (brave.com/search/api) unless
   `state/.env` already has `BRAVE_API_KEY`, and writes it there.
4. Writes the `search` block.

No pip dependency, so no build. `docker compose up -d` applies a new
key; when the wizard saved none and the agent is running,
`docker compose restart` applies the rest.

### Voice

```bash
./bin/faff setup voice
docker compose up -d
```

1. Asks whether to turn on transcription, synthesis, or both.
2. Asks for the API base URL (default `https://api.openai.com/v1`; any
   OpenAI-compatible audio API works). For plain `http://` to a host
   other than this machine, asks whether to allow plain HTTP; no stops
   without writing anything.
3. Asks for the name of the API key variable. For `api.openai.com`,
   Enter gives `OPENAI_API_KEY`; for any other host, Enter means no
   key. A named variable is asked for unless `state/.env` already has
   it.
4. Copies `transcriber_openai.py`, `synthesiser_openai.py` or both.
5. Asks for the models (defaults `whisper-1`, `tts-1`, voice `alloy`)
   and writes the `voice` block.

Transcribed voice notes reach the agent marked as transcripts; replies
to voice notes come back as audio as well as text. No build; apply it
as for search.

## Updating an extension

`./bin/faff update` on the host ([Upgrading](operating.md#upgrading))
compares each extension in `.origin.json` with the checkout's
`contrib/` and lists the stale ones with the command to refresh each.
It also flags a file edited since it was installed, an entry it cannot
verify (reinstall it with its wizard), and one whose source is missing
or outside `contrib/`. A module you wrote yourself is not in
`.origin.json`, and update says nothing about it.

To refresh one, on the host:

```bash
./bin/faff update-extension telegram
docker compose restart
```

The name is the filename without its `channel_`, `search_provider_`,
`transcriber_` or `synthesiser_` prefix and `.py`. Both voice files
come out as `openai`, so name each by its full filename
(`transcriber_openai.py`); update's stale list gives the name to use.
The current copy is kept as `.bak` (`.bak2`, `.bak3` on later updates).
`update-extension` copies only the module; it does not change pip
requirements. A file that did not come from `contrib/` cannot be
updated this way.

## Writing your own

The Protocol files in `src/faffmonkey/seams/` are the spec:
`channel.py`, `provider.py`, `search_provider.py`, `transcriber.py`
and `synthesiser.py`. The message and result types they use are in
`src/faffmonkey/types.py`. Every public method is required, including
ones with a default body: wiring checks method names, and a missing one
fails the load with `missing methods: [...]` (step 4 says what a failed
load does). For an example, copy the
`contrib/` file for the same seam; for a provider, read
`src/faffmonkey/seams/provider_openai_compat.py`.

1. Put the module at the top level of `$FAFF_HOME/extensions/`.
2. If it needs a pip package, add the requirement to
   `$FAFF_HOME/requirements.extra.txt`, the file the wizards write.
   The build reads the checkout's copy, which `./bin/faff update`
   refreshes from it; a line added only to the checkout's copy is lost
   at the next update. The image installs the package for the whole
   container, so skill scripts can import it too.
   ```bash
   docker compose stop
   ./bin/faff update
   docker compose build
   ```
3. Point config at the class with a `module` field: a channel in
   `channels.<name>.module` (below), a provider in the model slot's
   `module` ([example](configuration.md#a-provider-that-is-not-openai-compatible)),
   search in [`search.module`](configuration.md#search), voice in
   [`voice.transcriber_module` and `voice.synthesiser_module`](configuration.md#voice).
   A provider, search or voice class receives as `api_key` the value
   `state/.env` gives the block's `api_key_env`.
4. Start it: `docker compose up -d` after a build,
   `docker compose restart` otherwise. Then
   `docker compose logs --tail=30 faffmonkey`. A search or voice module
   that fails to load stops startup with one line, saying whether the
   file or a dependency is missing. A channel that fails is logged as a
   warning and skipped. A provider module loads at the first model
   request, and a failure fails that request.
   `docker compose exec faffmonkey faff doctor` loads channel modules
   too, and no others.

Constructor keyword arguments the runtime passes:

| Seam | Always | Only if the constructor declares it |
|---|---|---|
| Channel | `allowed_users` (list of str), `workspace` (Path) | `group_policy` (str) |
| Provider | `base_url`, `api_key`, `timeout` | `allow_insecure` (bool), `max_image_mib` (int) |
| SearchProvider | `api_key` | |
| Transcriber | `api_key`, `base_url`, `model` | |
| Synthesiser | `api_key`, `base_url`, `model`, `voice` | |

Config for a custom channel:

```json
{
  "channels": {
    "my-channel": {
      "enabled": true,
      "allowed_users": ["123456"],
      "module": "extensions.my_channel.MyChannel"
    }
  }
}
```

`telegram` and `discord` need no `module`: the runtime maps those
names to their modules in `extensions/`.

Module paths must start with `extensions.`, `contrib.` or
`faffmonkey.seams.`. A symlinked directory on the way to the module is
refused; a symlinked module file is accepted when it resolves inside
one of those directories.
