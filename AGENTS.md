# AGENTS.md

A Telegram bot built on python-telegram-bot (PTB), with plugins, scheduled jobs and Chinese chat-history search (PostgreSQL).

## Commits

- Use Conventional Commits: `feat: ...`, `fix: ...`, `docs: ...`.
- Keep commits small. Each one should be a single change that can be verified on its own; run the tests first.
- Commit directly on the current branch. Do not create a new branch by default, and push only when asked.

## Code

- Use modern Python 3.15+ syntax and built-ins, such as `X | None`, `def f[T](...)`, `type` aliases, `match`, `lazy import`, unpacking in comprehensions (`[*row for row in rows]`), `frozendict` and `sentinel`. Do not add `from __future__ import annotations` or support for older versions.
- Do not block the event loop. Use async clients for I/O and `asyncio.to_thread` for CPU-bound work. A `lazy import` loads the module at its first use, so make sure that slow modules are loaded before the bot receives updates.
- Write bot replies in Chinese, and code, comments, docs and commits in English.

## Dependencies

- Manage dependencies with uv (`uv add`, `uv remove`), and commit `pyproject.toml` and `uv.lock` together.
- For complex features, look for an existing library first and weigh the benefit of adopting it against the cost. Simple features can be written in-house.

## Test and deploy

- Run tests with `uv run --frozen python -m unittest discover -s tests`. They must not need Telegram or network access. Those that need PostgreSQL 19 are skipped unless `TEST_DATABASE_URL` names a throwaway server, as `README.md` explains.
- Docker Compose is the default deployment; design for it first. Source code is baked into the image, so `./control.sh build` applies code changes and `restart` does not.
- When config or behavior changes, update `config.sample.json` and `README.md`.

## Sensitive information

- Never commit it to git. This includes `.env`, `etc/config.json`, API keys, bot tokens and chat exports.
- Redact it in logs and in error text sent to chats. For example, Telegram file URLs contain the bot token; `remove_credentials` strips it.
