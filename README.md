# cyber-whaleyeah

## Usage

1. Copy `config.sample.json` to `etc/config.json` and edit it.
2. With the account that will run the services, create the directories of
   PostgreSQL, and `.env` with the IDs of this account and a new password for the
   database. Values that `.env` already contains stay as they are:

   ```bash
   mkdir -p data/postgres data/backup && chmod 700 data
   touch .env && chmod 600 .env
   grep -q '^MYUID=.' .env || printf '\nMYUID=%s\n' "$(id -u)" >> .env
   grep -q '^MYGID=.' .env || printf '\nMYGID=%s\n' "$(id -g)" >> .env
   grep -q '^POSTGRES_PASSWORD=.' .env || printf '\nPOSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)" >> .env
   ```

3. Build and start the services:

   ```bash
   docker compose up -d --build
   ```

4. Follow the application logs:

   ```bash
   ./control.sh logs
   ```

An installation from before PostgreSQL was added needs step 2 before the update.
Without `POSTGRES_PASSWORD`, Compose refuses every command, and without
`data/postgres`, Docker creates the directory for root, where PostgreSQL cannot
write. After the update, start the new service, then rebuild the bot:

```bash
docker compose up -d --wait whaleyeah-postgres
./control.sh build
```

The image runs `python -m whaleyeah run`, which reads `/config.json`. Without
Docker, name another file with `-c FILE`.

The bot checks its configuration when it starts. After a mistake at the top
level or in `database` it does not start, and names all such mistakes at once.
A mistake in an entry of `plugins` or `jobs` disables only that entry, with a
warning in the log.
`plugins` and `jobs` may be left out. The former options `markdown_customize`
and `database.use_text_search` no longer have any effect. Keys that start with
`↓` are notes for the reader.

`log_level` applies to the bot itself. Libraries log nothing below `info`,
because their debug lines contain messages and prompts. Secrets from the
configuration appear as stars in the log.

With `webhook` in the configuration, `secret` is mandatory: Telegram sends it
with every update, and the bot rejects requests without it as forged. Generate
one with `openssl rand -hex 32`. Telegram allows 1 to 256 characters out of
`A-Z`, `a-z`, `0-9`, `_` and `-`. The bot refuses to start if the secret is
missing, invalid or the value from `config.sample.json`. Polling mode, without
`webhook`, needs no secret.

Use `control.sh` to control the bot after the initial deployment:

| Command | Action |
| --- | --- |
| `./control.sh` or `./control.sh restart` | Restart the existing bot container and follow its logs. |
| `./control.sh build` | Rebuild and apply the bot image, then follow its logs. |
| `./control.sh build --no-logs` | Rebuild and apply the bot image, then return. |
| `./control.sh logs` | Follow the last 100 lines of bot logs. |
| `./control.sh status` | Show all service containers, including stopped ones. |
| `./control.sh backup` | Save a dump of PostgreSQL in `data/backup`. |
| `./control.sh --help` | Show command help. |

`--no-logs` also works with `restart`. Restart and build target only the bot;
MongoDB must already be running and healthy before build. The script works from
any working directory and defaults `MYUID`/`MYGID` to the current account's IDs,
while honoring exported overrides. For example,
`MYUID=1000 MYGID=1000 ./control.sh build` uses those IDs for the rebuilt bot.
Press Ctrl+C to leave the log view while the bot continues running.

Python dependencies are locked in `uv.lock` and installed into the application image at build time. Container restarts do not download or reinstall dependencies. Source-only rebuilds reuse the cached dependency layer.

The bot uses OpenAI SDK 3.71 and Gemini SDK 3.11 with HTTPX2 for SDK requests.
Telegram and the existing HTTP helpers continue to use HTTPX 0.28. Gemini is
pinned to a reviewed release because the bot reconstructs Interactions API
streams. `tool.uv.constraint-dependencies` bounds selected transitive
dependencies to the tested major or pre-1.0 minor series. Tests cover Gemini
tool history, OpenAI Chat Completions and Responses, Telegram webhooks and
scheduling, streaming JSON, Motor client initialization, and streamed draft rate
limits.

The AI commands require the sender to be an administrator of at least one chat
in the `whitelist_chat` list of the command. The bot remembers a chat's
administrators for five minutes, so role changes can take up to five minutes to
take effect. If Telegram times out, the bot retries once. A failed lookup leaves
other chats eligible and is never cached. If no chat confirms access, the bot
skips that command.

When an AI command has no prompt, the bot sends a usage example and deletes it
15 seconds later in both groups and private chats. The original command and any
message it replies to stay in the chat.

The AI commands stream their answers as Telegram
drafts, updated at most once every 2.5 seconds; text generated in between is
kept and sent with the next update. Drafts work in private chats only; groups
see the typing action instead. Telegram counts drafts and typing actions
together, at most 20 calls in 5 seconds and 40 in 30 seconds per chat, so each
answer also keeps its typing actions 2.5 seconds apart from its drafts, and all
answers in one chat keep their calls at least 0.8 seconds apart. These gaps
allow up to three concurrent answers in a chat to update every 2.5 seconds;
more of them take turns in arrival order and update less often instead of
hitting flood control.
Their final replies in one chat are sent in order, at least one second apart,
or 3.2 seconds in groups, which allow 20 messages a minute. On flood control,
these answers pause in that chat for the time Telegram asks, and the final
reply is retried after the wait. A reply that would have to wait more than a
minute is dropped, and an answer for a chat paused that long, or one that has
blocked or removed the bot, is not generated, or stops being generated. All
other messages, such as the answers to other commands and scheduled
notifications, wait their turn in the same way.

Use the same host account and UID/GID settings for subsequent `docker compose up`
commands, including rebuilds. All services run as `${MYUID:-1000}:${MYGID:-1000}`;
omitting these variables uses `1000:1000`, which may lose access to the
bind-mounted configuration files and the data of the databases. The configured
user needs read access to `etc/config.json`, `etc/mongod.conf` and
`etc/postgres-init.sql`, and read/write access to the directories `database` and
`data/postgres` and the files in them.

Compose reads `MYUID` and `MYGID` from the project's `.env` file automatically;
shell environment values take precedence.

MongoDB is reachable only through the Compose network at `whaleyeah-mongodb:27017`; its port is not published to the host.

## PostgreSQL

The service `whaleyeah-postgres` runs PostgreSQL 19 next to MongoDB. The bot
stores nothing in it; the chat history is in MongoDB. The files are in
`data/postgres`. Only the Compose network reaches the server, at
`whaleyeah-postgres:5432`.

The first start creates the database `whaleyeah` and its owner, a role of the same
name with the password from `.env`. The superuser `postgres` has no password, so it
can log in only from inside the container. Check this once after the first start:

```bash
docker compose exec -T whaleyeah-postgres psql -U postgres -d whaleyeah -Atc \
    'SELECT rolname, rolsuper, rolpassword IS NOT NULL FROM pg_authid WHERE rolcanlogin ORDER BY rolname'
```

The answer has to be `postgres|t|f` and `whaleyeah|f|t`. Another answer, or an
error that the database does not exist, means that the first start was interrupted.
Later starts do not repeat it. As nothing is stored yet, stop the service with
`docker compose stop whaleyeah-postgres`, empty `data/postgres` and start it again.

PostgreSQL reads the password from `.env` only during this first start. To change
it later, enter a new one here. `psql` sends only its hash, so it appears in no
history and no log:

```bash
docker compose exec whaleyeah-postgres psql -U postgres -c '\password whaleyeah'
```

Then write the same password into `.env`, in single quotes if it contains more than
letters and digits, and run `docker compose up -d` to hand it to the bot.

### Back up PostgreSQL

`./control.sh backup` saves the database as
`data/backup/whaleyeah-<date>-<time>.dump`. The bot can keep running. The dump
does not contain the chat history, which is in MongoDB. A backup that fails exits
with an error and leaves no file. Old dumps are never deleted. This line for
`crontab -e` makes a backup every night, and cron mails only errors. cron looks for
`docker` only in `/usr/bin` and `/bin`; set `PATH` in the crontab if it is elsewhere:

```
30 4 * * * /path/to/cyber-whaleyeah/control.sh backup > /dev/null
```

### Restore a dump

Restore into a new, empty database first, so that nothing is lost if it fails:

```bash
docker compose exec -T whaleyeah-postgres createdb -U postgres -O whaleyeah whaleyeah_restored
docker compose exec -T whaleyeah-postgres pg_restore -U whaleyeah -d whaleyeah_restored \
    --single-transaction < data/backup/whaleyeah-20261223-043000.dump
```

If `pg_restore` reports an error, `whaleyeah_restored` is still empty, and the same
command can be repeated. Otherwise let it take the place of the present database.
This works only while nothing is connected to either of them:

```bash
docker compose exec -T whaleyeah-postgres psql -U postgres --single-transaction -v ON_ERROR_STOP=1 \
    -c 'ALTER DATABASE whaleyeah RENAME TO whaleyeah_old' \
    -c 'ALTER DATABASE whaleyeah_restored RENAME TO whaleyeah'
```

When everything is as it should be, delete the former database:

```bash
docker compose exec -T whaleyeah-postgres dropdb -U postgres whaleyeah_old
```

### Update PostgreSQL

A new release of PostgreSQL 19 only needs the new image:

```bash
docker compose pull whaleyeah-postgres
docker compose up -d --wait whaleyeah-postgres
```

PostgreSQL 20 cannot read the files of 19, and its image refuses to start on them.
Such an update needs a dump and a restore: run `./control.sh backup`, stop the
service, move `data/postgres` away and create an empty one, change the image in
`docker-compose.yml`, start the service, and restore the dump as above. Keep the
old directory until the new database works.

## Search chat history

Administrators of the group in `IWAKU_GROUP_ID` can search its messages through
inline queries to the bot. The search covers only this group, including its
imported history. `IWAKU_GROUP_ID` must be the numeric chat id, such as
`-1001145141919`. The bot refuses to start with anything else, such as an
@username.

The bot records texts and captions that people write. It leaves out forwards,
messages sent through inline bots or as a channel or the group itself, and
commands that it answers. Commands for other bots are recorded.

A message is found if it contains all words of the query. The former option
`use_text_search`, with which one word was enough, no longer has any effect and
can be removed from the configuration.

Picking a result makes the bot quote the message in the current chat. Only
administrators of the group can do this; a change of its administrators takes
effect within five minutes.

## Import chat history

There are two commands for this, because the history is about to move from
MongoDB to PostgreSQL:

| Command | Imports into | Used by the bot |
| --- | --- | --- |
| `recover.py` | MongoDB | now |
| `python -m whaleyeah import-history` | PostgreSQL | after the move |

### Into MongoDB

`recover.py` adds older messages to the search history from a Telegram Desktop
export. Import only exports of the group in `IWAKU_GROUP_ID`, since the search
covers no other chat. Export a single chat as JSON, then run the import in a
one-off container while MongoDB is running:

```bash
MYUID="$(id -u)" MYGID="$(id -g)" docker compose run --rm --no-deps \
    -v /path/to/result.json:/result.json:ro \
    whaleyeah python recover.py -c /config.json -f /result.json
```

The script first asks whether to drop the history. `Y` deletes the stored
messages of every chat before the import. `N` keeps them and adds only messages
that are not stored yet. Like live indexing, the import skips service messages,
forwards, messages sent through inline bots or as a channel, and messages
without text. Messages it cannot read are logged and skipped.

### Into PostgreSQL

The bot does not search this database yet. Export the group with Telegram
Desktop in the format JSON; media files are not needed. Then:

```bash
python -m whaleyeah import-history --to postgresql://user@host/name result.json
```

`--to` may be left out once `database.uri` in the configuration names the
PostgreSQL database. The password can also stand in the environment variable
`PGPASSWORD`. `-c FILE` names another configuration than `/config.json`.

The command accepts only the export of the supergroup in `IWAKU_GROUP_ID`. In
private chats and basic groups Telegram numbers the messages differently for
every account, so an export cannot be matched with what the bot sees. The same
is true for messages from before the group became a supergroup. They are
imported only with `--complete`, by which you say that the export covers the
whole chat, and then replace all such messages that are stored already. If some
message of the export cannot be read, those that are stored stay. Apart from
these, an import never deletes anything.

Like the bot, the import leaves out forwards, messages sent through inline bots
or as a channel or the group itself, commands that the bot answers, and messages
without text. An export does not tell who is a bot, nor the name of this one:
messages of other bots are left out only if you name each bot with
`--skip-sender ID`, and `/help@any_bot` counts as a command if this bot answers
`/help`. Of messages with rich content the text cannot be read; they are left
out too.

If a message is stored already, the later edit stays, and what the bot itself
has recorded wins over an import of the same version. So the command can run
while the bot runs, and again after an interruption. At the end it reports how
many messages are new, changed, unchanged or left out, and why, and names those
that it could not read.

## Notifications

An entry of `jobs` runs on a schedule. `type` names the method of
python-telegram-bot's `JobQueue` that sets it, without `run_`, and the other
keys next to it are the arguments of that method. `settings` belongs to the job.

`bilivestalker` announces when a room on live.bilibili.com starts to stream:

```json
"bilivestalker": {
    "type": "repeating",
    "interval": 60,
    "settings": {"rooms": [12345, 678910], "chat_id": [-1001145141919810]}
}
```

`chat_id` is one chat or a list. Each stream is announced once in every chat. A
chat that cannot be reached is tried again at the next check, as long as the
stream runs. After a restart, the bot announces running streams again.

`pizzint` announces when the Pentagon pizza index of www.pizzint.watch changes:

```json
"pizzint": {
    "type": "repeating",
    "interval": 600,
    "settings": {"chat_id": [-1001145141919810]}
}
```

`description` in its `settings` may be a list of other texts for the levels,
beginning with level 1, the highest risk. They are shown as they are, without
formatting. The first level after a start is not announced. A chat that cannot
be reached is told at the next check, if the level still differs from the last
one that it knows.

## AI commands

Each entry of `plugins` for an AI service is a command of its own. There can be any
number of them, for Gemini, OpenAI and services that imitate OpenAI:

```json
"openai": {
    "api_key": "YOUR_OPENAI_API_KEY",
    "model": "gpt-4o",
    "whitelist_chat": [-1001145141919810]
},
"gemini": {
    "api_key": "YOUR_GEMINI_API_KEY",
    "generation_config": {"thinking_level": "high"},
    "tools": ["google_search", "url_context", "code_execution"],
    "whitelist_chat": [-1001145141919810]
},
"llama": {
    "__module_name__": "openai_compatible",
    "api_key": "YOUR_API_KEY",
    "endpoint": "https://ai.example.com/v1",
    "api_type": "chat",
    "model": "llama",
    "whitelist_chat": [-1001145141919810]
}
```

All of them have these options:

| Option | Default | Use |
| --- | --- | --- |
| `api_key` | required | any word will do for a service without keys |
| `model` | required, but `gemini-3.5-flash-lite` for Gemini | |
| `command` | the name of the entry | the command, or a list of commands |
| `whitelist_chat` | nobody | a chat or a list of chats, whose administrators may use the command |
| `memory_size` | `10` | how many answers can be continued; `0` disables the memory |
| `max_attachment_size` | `10MiB` | the limit for each file |

They also behave alike. A prompt may contain, or reply to, a file: a photo, a
sticker, a voice message, a video or any other document. Gemini gets files of every
kind, the other services only pictures. An animated sticker is sent as its preview
picture, and so is a video sticker if the service takes only pictures. If the
service does not take a file, or if it is too large or cannot be downloaded, the
bot says so and asks nothing. A request fails after ten minutes without a sign of
life.

A new command starts a separate conversation; replying to an answer continues the
conversation behind it. Replies to the same answer create independent branches. If
the bot no longer knows the answer, only the replied-to message and the current
input are sent. The bot remembers the Telegram ids of files, not their contents,
and downloads them again whenever the conversation goes on. The memory is in the
bot process, so restarting the bot clears it. The oldest answers are forgotten
first. Failed and empty answers are reported, but not remembered.

An answer of more than 32768 characters goes to [shz.al](https://shz.al/), and
the bot sends the link, with which everybody can read it for three days. For
another service of the same kind, set `paste_url` at the top level of the
configuration to its address. If `paste_url` is empty, or if the service fails,
the bot sends the answer as a file, `answer.md`. If Telegram refuses a shorter
answer, the bot sends it without formatting, or as such a file if it has more than
4096 characters.

### OpenAI and compatible services

| Option | Default | Use |
| --- | --- | --- |
| `endpoint` or `base_url` | OpenAI | the address of the service, usually with `/v1` at the end |
| `api_type` or `message_format` | `responses` | `chat` for the Chat Completions API, which most other services have |
| `create_params` | `{}` | more parameters for each request, such as `temperature`, `tools` or `extra_headers` |
| `stream` | `true` | `false` for services that cannot stream |
| `enable_vision`, `multimodal` or `support_vision` | `true` | `false` for models that take no pictures |

`"use_responses_api": false` still means `"api_type": "chat"`. The bot checks the names
in `create_params` when it starts, and disables the command if the SDK does not know
one. Use `extra_body` for parameters that only your service has.

### Gemini

The command uses the Interactions API with `google-genai==3.11.0`. The default model
accepts text, images, audio, and PDF documents and produces text; image generation
requires a model that supports image output.

The client explicitly uses `v1beta` to preserve existing model aliases and API
behavior across the SDK 3 upgrade. Code-execution results may contain text or
multimodal content; both forms are retained in conversation memory, with text
and the last inline image delivered to Telegram.

`generation_config` is passed to every Interactions API request, including
follow-up turns. Omit it to use the model defaults. Supported `thinking_level`
values depend on the model; `gemini-3.5-flash-lite` accepts `minimal`, `low`,
`medium`, and `high`. The `tools` are `google_search`, `url_context`, `code_execution`
and `google_maps`. Their names may use a `tool_` prefix, so `tool_code_execution` and
`code_execution` enable the same tool.

Each request sends its full conversation history with `store=false`. Complete model
steps, tool results, citations, and thought signatures are retained for subsequent
turns; Telegram formatting is kept out of the API history.

## Tests and updates

Run the tests with `uv run --frozen python -m unittest discover -s tests`.
After changing source code or dependencies, with MongoDB already running and
healthy, run `./control.sh build` to rebuild and apply the application image.
Use `./control.sh restart` for a process restart with the existing image.
