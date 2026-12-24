# cyber-whaleyeah

## Usage

1. Copy `config.sample.json` to `etc/config.json` and edit it. For the search,
   turn on the inline mode of the bot with `/setinline` at @BotFather. The bot
   also has to receive all messages of the group: make it an administrator, or
   turn off its privacy mode with `/setprivacy` before you add it.
2. Create the directories of PostgreSQL, and `.env` with the IDs of your account
   and a new password for the database. Values that `.env` already contains stay as
   they are:

   ```bash
   mkdir -p data/postgres data/backup && chmod 700 data
   touch .env && chmod 600 .env
   grep -q '^MYUID=.' .env || printf '\nMYUID=%s\n' "$(id -u)" >> .env
   grep -q '^MYGID=.' .env || printf '\nMYGID=%s\n' "$(id -g)" >> .env
   grep -q '^POSTGRES_PASSWORD=.' .env || printf '\nPOSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)" >> .env
   ```

   The containers run as this account. If you work as root, give them
   [an account of their own](#the-account-of-the-containers) now.

3. Build and start the bot, together with PostgreSQL:

   ```bash
   docker compose up -d --build whaleyeah
   ```

4. Follow the application logs:

   ```bash
   ./control.sh logs
   ```

Messages from before the bot can be [imported](#import-chat-history). If the bot
answers slowly, [a Bot API server of your own](#a-bot-api-server-of-your-own) may help.

### Update an installation with MongoDB

Earlier versions kept the chat history in MongoDB. This version does not start as
long as `database.uri` names MongoDB. Leave it like that until the tools have moved
the history and checked it: with the address of an empty PostgreSQL, the bot starts
as a new installation. The running bot can stay as it is until then. Prepare
PostgreSQL with step 2 above, and let the tools explain the move:

```bash
docker compose up -d --wait whaleyeah-postgres
docker compose build whaleyeah
docker compose run --rm --no-deps whaleyeah python -m whaleyeah.legacy.history --help
```

Only this needs the service `whaleyeah-mongodb` and `database.db_name`, the name
of the old database. A new installation needs neither of them.

### Configuration and control

The image runs `python -m whaleyeah run`, which reads `/config.json`. Without
Docker, name another file with `-c FILE`.

The bot checks its configuration when it starts. After a mistake at the top
level or in `database` it does not start, and names all such mistakes at once.
A mistake in an entry of `plugins` or `jobs` disables only that entry, with a
warning in the log. A key that the bot does not know is ignored, also with a
warning, but next to the `type` of a job it counts as a mistake.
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

Telegram sends updates only to an HTTPS address, but the bot itself speaks plain
HTTP. So a webhook needs a web server in front, which forwards its address to
`127.0.0.1:10000`. Compose opens this port to the same computer alone, and expects
`0.0.0.0:10000` in `listen`.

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
PostgreSQL must already be running and healthy before build, and so must
[a Bot API server of your own](#a-bot-api-server-of-your-own), if you use one. The
script works from any working directory. It takes `MYUID` and `MYGID`, the IDs of
[the account of the containers](#the-account-of-the-containers), each on its own
from the environment, otherwise from `.env`, otherwise from the current account.
An empty variable counts as not set.
Press Ctrl+C to leave the log view while the bot continues running.

Python dependencies are locked in `uv.lock` and installed into the application image at build time. Container restarts do not download or reinstall dependencies. Source-only rebuilds reuse the cached dependency layer.

The bot uses OpenAI SDK 3.71 and Gemini SDK 3.11 with HTTPX2 for SDK requests.
Telegram and the existing HTTP helpers continue to use HTTPX 0.28. Gemini is
pinned to a reviewed release because the bot reconstructs Interactions API
streams. `tool.uv.constraint-dependencies` bounds selected transitive
dependencies to the tested major or pre-1.0 minor series. Tests cover Gemini
tool history, OpenAI Chat Completions and Responses, Telegram webhooks and
scheduling, streaming JSON, and streamed draft rate limits.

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

### The account of the containers

All services run with the user ID `MYUID` and the group ID `MYGID`. Keep both in
`.env`, so that every command uses the same ones. Compose prefers variables of the
shell to `.env`, and uses `1000` for an ID that it finds in neither of them.

This account has to own the directory `data/postgres` and the files in it, and to be
able to read `etc/config.json` and `etc/postgres-init.sql`. As long as MongoDB is in
use, the same applies to `database` and `etc/mongod.conf`. With
[a Bot API server of your own](#a-bot-api-server-of-your-own), it also has to own
`data/bot-api` and the files in it.

The containers should not run as root. If you work as root, create an account for
them, without a password, a login or a home directory:

```bash
useradd --system --user-group --no-create-home --shell /usr/sbin/nologin whaleyeah
```

Then stop the services, hand the files over, change `.env`, and create the
containers again. This also changes the account of an existing installation. One that
still uses MongoDB [moves its history](#update-an-installation-with-mongodb) first,
and changes the account afterwards:

```bash
docker compose stop
chown -R whaleyeah:whaleyeah data/postgres
if [ -d data/bot-api ]; then chown -R whaleyeah:whaleyeah data/bot-api; fi
chgrp whaleyeah etc/config.json && chmod 640 etc/config.json
sed -i '/^MYUID=/d; /^MYGID=/d' .env
printf '\nMYUID=%s\nMYGID=%s\n' "$(id -u whaleyeah)" "$(id -g whaleyeah)" >> .env
docker compose up -d whaleyeah
```

A new installation needs neither the first nor the last command; go on with step 3
instead. root can still call `control.sh`.

### A Bot API server of your own

Usually, the bot talks to `api.telegram.org`. This Bot API server is in Amsterdam,
and passes everything on to the data center of the bot, which is that of the account
that created it. Far from Amsterdam, this detour slows down all that the bot does,
above all the search. A [server of your own](https://github.com/tdlib/telegram-bot-api)
next to the bot talks to the data center directly. `docker-compose.bot-api.yml` adds
one, from an image of the community, as Telegram offers none. Without the lines of
step 5 in `.env`, Compose does not read this file, and nothing changes.

1. Create an application at <https://my.telegram.org/apps>. It has an `api_id` and an
   `api_hash`, which are as secret as the token of the bot.
2. Create the directory of the server. As root, also hand it over to
   [the account of the containers](#the-account-of-the-containers), such as with
   `chown whaleyeah:whaleyeah data/bot-api`:

   ```bash
   mkdir -p data/bot-api
   ```

3. Make sure that the image of the bot is as new as these files. The bot keeps
   running meanwhile:

   ```bash
   docker compose build whaleyeah
   ```

4. Stop the bot, and log it out of the server of Telegram. Otherwise it may miss
   messages. For the next 10 minutes, the server of Telegram refuses the bot:

   ```bash
   docker compose stop whaleyeah &&
   docker compose run --rm --no-deps whaleyeah python -m whaleyeah log-out
   ```

   If this fails, change nothing else. `docker compose up -d whaleyeah` starts the
   bot again as it was.

5. Only after "The bot is logged out", add these lines to `.env`, with your own values:

   ```
   COMPOSE_FILE=docker-compose.yml:docker-compose.bot-api.yml
   TELEGRAM_API_ID=12345
   TELEGRAM_API_HASH=0123456789abcdef0123456789abcdef
   ```

6. Start the server and the bot. `./control.sh` does not start the server:

   ```bash
   docker compose up -d whaleyeah
   ```

To go back to the server of Telegram, log the bot out of your own server, and remove
that:

```bash
docker compose stop whaleyeah &&
docker compose run --rm --no-deps whaleyeah python -m whaleyeah log-out &&
docker compose rm --stop --force whaleyeah-bot-api
```

Only after "The bot is logged out", remove the three lines from `.env`, and run
`docker compose up -d whaleyeah`.

The bot never changes the server by itself, because that needs the logout. If your
own server fails, Docker starts it again, and the bot waits for it.

The server keeps its state in `data/bot-api`, and for about a day also the files that
the bot needed for the AI commands and `/saucenao`. The name of a directory there is
the token of the bot, so keep all of it private. A backup is not necessary.

For a new version of the server, change the tag of its image in
`docker-compose.bot-api.yml` and run `docker compose up -d whaleyeah-bot-api`.

Without Docker, the environment variable `TELEGRAM_API_URL` names the server, such as
`http://127.0.0.1:8081`. The server has to run with `--local` on the same computer,
and the bot has to be able to read its files. Run it with `--memory-verbosity=0`,
because it prints the token of the bot otherwise if it crashes.

## PostgreSQL

The service `whaleyeah-postgres` runs PostgreSQL 19, which contains the chat
history. The files are in `data/postgres`. Only the Compose network reaches the
server, at `whaleyeah-postgres:5432`. `database.uri` in the configuration is its
address. The password is not part of it: the bot takes it from the environment
variable `PGPASSWORD`, which Compose sets to `POSTGRES_PASSWORD` from `.env`.

If the database is away for a moment, new messages wait for it, up to a minute.
A message that could not be saved is named in the log by its number and that of
its chat, and an import can add it later.

The first start creates the database `whaleyeah` and its owner, a role of the same
name with the password from `.env`. The superuser `postgres` has no password, so it
can log in only from inside the container. Check this once after the first start:

```bash
docker compose exec -T whaleyeah-postgres psql -U postgres -d whaleyeah -Atc \
    'SELECT rolname, rolsuper, rolpassword IS NOT NULL FROM pg_authid WHERE rolcanlogin ORDER BY rolname'
```

The answer has to be `postgres|t|f` and `whaleyeah|f|t`. Another answer, or an
error that the database does not exist, means that the first start was interrupted.
Later starts do not repeat it. As nothing is stored yet, stop everything with
`docker compose stop`, empty `data/postgres` and repeat step 3.

PostgreSQL reads the password from `.env` only during this first start. To change
it later, enter a new one here. `psql` sends only its hash, so it appears in no
history and no log:

```bash
docker compose exec whaleyeah-postgres psql -U postgres -c '\password whaleyeah'
```

Then write the same password into `.env`, in single quotes if it contains more than
letters and digits, and run `docker compose up -d whaleyeah` to hand it to the bot.

### Back up PostgreSQL

`./control.sh backup` saves the database as
`data/backup/whaleyeah-<date>-<time>.dump`. The bot can keep running. The dump
contains the whole chat history, the conversations with AI services, including the
pictures that these have made, and what the jobs have announced. So keep it as safe
as the database. A backup that fails exits with an error and leaves no file. Old
dumps are never deleted.

This line for `crontab -e` makes a backup every night, and cron mails only errors.
cron looks for `docker` only in `/usr/bin` and `/bin`; set `PATH` in the crontab if
it is elsewhere:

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
This works only while nothing is connected to either of them, so stop the bot for
this moment. It gets the messages that arrive meanwhile afterwards:

```bash
docker compose stop whaleyeah
docker compose exec -T whaleyeah-postgres psql -U postgres --single-transaction -v ON_ERROR_STOP=1 \
    -c 'ALTER DATABASE whaleyeah RENAME TO whaleyeah_old' \
    -c 'ALTER DATABASE whaleyeah_restored RENAME TO whaleyeah'
docker compose start whaleyeah
```

The restored database lacks what the bot has recorded since the backup. An
[import](#import-chat-history) can add those messages. When everything is as it
should be, delete the former database:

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
Such an update needs a dump and a restore: stop the bot with
`docker compose stop whaleyeah`, so that nothing is missing in the dump, run
`./control.sh backup`, stop PostgreSQL, move `data/postgres` away and create an
empty one that belongs to [the account of the containers](#the-account-of-the-containers),
change the image in `docker-compose.yml`, start only PostgreSQL with
`docker compose up -d --wait whaleyeah-postgres`, and restore the dump as above.
Keep the old directory until the new database works.

## Search chat history

`database.IWAKU_GROUP_ID` names the group whose messages the bot keeps, by its
numeric id such as `-1001145141919`, or several groups:

```json
"IWAKU_GROUP_ID": [-1001145141919, -1009810114514]
```

Telegram Desktop shows the id of a supergroup without the `-100` in front. The bot
does not start with a positive number or an @username.

The bot records new and edited texts and captions that people write in these groups.
It leaves out forwards, messages sent through inline bots or as a channel or the
group itself, and commands that it answers. Commands for other bots are recorded. If
an edit removes the text, the message is no longer found.

To search, type `@name_of_the_bot` and some words in any chat. Only
administrators get an answer, and only with messages of the groups that they
administer. The first row tells how many messages were found, counted up to 1,000,
and the messages follow, the newest first. Scroll down for more.

Picking a message makes the bot quote it in the current chat. A message from
before the group became a supergroup cannot be quoted, so its text is inserted
instead. A change of administrators takes effect within five minutes.

The bot divides a query into parts. A message is found if it contains all of
them, in any order. Capital and small letters are the same, and so are `GPT-4`,
`GPT 4` and `gpt4` in a message.

| Rule | Example |
| --- | --- |
| A space separates two parts. So does the place where Chinese meets letters or digits, but a single letter or digit stays with the Chinese next to it. | `docker一直重启` is `docker` and `一直重启`; `b站` is one part |
| Three or more letters are also found inside a word, one or two only as a whole word. After a number, though, the word may go on. | `postgres` finds `PostgreSQL`; `pg` finds `PG 19`, not `jpg`; `16g` finds `16GB` |
| A number is found only as a whole. | `15` finds `iPhone 15`, not `2015` |
| Up to three Chinese characters are found as typed. | `小明` finds `王小明`; `猫` finds `猫粮` |
| From four Chinese characters on, it is enough if each occurs next to one of its neighbours in the query. So the words may stand apart or in another order. | `数据库迁移` finds `昨天迁移了数据库` |
| Signs inside a name count, and so does the end of `C++` or `C#`. Other signs next to a word are ignored. Signs that stand alone, such as an emoji, are found as typed. | `node.js` does not find `node_js`; `重启？` finds `重启了` |
| Single letters from `a` to `z`, digits and signs such as `?` are only searched together with something else. | `plan b` is searched; `b` and `a b` get no answer |

If no message contains all parts, the bot shows up to 20 messages that come
closest, under the title `没有完全匹配，以下是最接近的消息`. They contain as many parts as
possible, and each part may have one mistake:

| In | One mistake is | Example |
| --- | --- | --- |
| five or more letters | a letter that is wrong, missing or too many, or two neighbours that are swapped | `postgers` finds `PostgreSQL` |
| four letters | a letter that is missing, or two neighbours that are swapped | `hhbk` finds `HHKB` |
| three Chinese characters | one that is wrong or missing | `王晓明` finds `王小明` |
| two Chinese characters | one or two others between them | `睡觉` finds `睡个大觉` |

The first character of a word, digits and signs have to be right, and so does a
word of more than 20 characters. Single characters do not count here. A query of
more than about eight words, or ten Chinese characters in a row, gets no such answer.

## Import chat history

Messages that the bot has not seen can be added from an export. Open the group in
Telegram Desktop, choose "Export chat history" and the format JSON; media files are
not needed. [The account of the containers](#the-account-of-the-containers) has to be
able to read the file. Then, while PostgreSQL runs:

```bash
docker compose run --rm --no-deps -v /path/to/result.json:/result.json:ro \
    whaleyeah python -m whaleyeah import-history /result.json
```

The bot may run meanwhile. After an interruption, run the command again. At the end
it reports how many messages are new, changed, unchanged or left out, and why, and
names those that it could not read, up to 50 of them.

- The export has to be that of one supergroup in `IWAKU_GROUP_ID`. In private chats
  and basic groups Telegram numbers the messages differently for every account, so
  they cannot be matched with what the bot sees.
- The same is true for messages from before the group became a supergroup. If the
  export covers the whole chat, `--complete` imports them too. They replace all such
  messages of this group that are stored already, unless the export has none or some
  message of it cannot be read. Apart from these, an import never deletes anything.
- If a message is stored already, the later edit wins, and what the bot itself has
  recorded wins over the same version in an export.
- The import leaves out what the bot does not record either, and messages with rich
  content, whose text it cannot read. An export does not tell who is a bot, so name
  each other bot in the group with `--skip-sender ID`. Nor does it tell the name of
  this bot, so `/help@any_bot` counts as a command if this bot answers `/help`.

`--to postgresql://user@host/name` names another database than `database.uri` in the
configuration, and `-c FILE` another configuration than `/config.json`. The password
can also stand in the environment variable `PGPASSWORD`.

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

`chat_id` is one chat or a list. Each stream is announced once in every chat, and
also if it began while the bot was away. A chat that cannot be reached is tried
again at the next check, as long as the stream runs. A restart repeats nothing.

The job keeps in the database what it has announced. While that is away, it
announces nothing and tries again at its next run. An announcement may come twice
if the bot crashes right after it, or ends before it could be saved.

The former job `pizzint` is gone, because www.pizzint.watch now charges for its
data. An entry for it does no harm, but the log asks to remove it.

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
| `command` | the name of the entry, but `openai` for `openai_compatible` | the command, or a list of commands |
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
input are sent. Of the files that users send, the bot remembers the Telegram ids,
not the contents, and downloads them again whenever the conversation goes on.
Failed and empty answers are reported, but not remembered.

The newest `memory_size` answers of each command are stored in PostgreSQL, each
with all prompts and answers that led to it, including the pictures that the
service has made. So a restart ends no conversation, and backups contain them as
well. A conversation does end if the command loses the name that came first when it
answered, or if the address, the `extra_query` or the `api_type` of the service
changes; what was said to one service never reaches another one by itself. Further
names, another model, other `extra_headers` or a new `api_key` change nothing. A
smaller `memory_size` counts from the next answer. A command that is removed from
the configuration leaves its conversations behind. This deletes those of all
commands:

```bash
docker compose exec -T whaleyeah-postgres psql -U postgres -d whaleyeah -c 'TRUNCATE ai_memory'
```

An answer of more than 32768 characters goes to [shz.al](https://shz.al/), with the
beginning of the question as its title. The bot sends the link, with which everybody
can read both for three days. For another service of the same kind, set `paste_url`
at the top level of the configuration to its address. If `paste_url` is empty, or if
the service fails, the bot sends the answer as a file, `answer.md`. If Telegram
refuses a shorter answer, the bot sends it without formatting, or as such a file if
it has more than 4096 characters.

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

Run the tests with `uv run --frozen python -m unittest discover -s tests`. Those
that need a database are skipped unless `TEST_DATABASE_URL` names a throwaway
PostgreSQL 19 server and its superuser, such as
`postgresql://postgres:test@127.0.0.1:55432/postgres`.
After changing source code or dependencies, with PostgreSQL already running and
healthy, run `./control.sh build` to rebuild and apply the application image.
Use `./control.sh restart` for a process restart with the existing image.
