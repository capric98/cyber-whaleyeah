#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: ./control.sh [restart|build|logs|status|backup] [--no-logs]

Commands:
  restart  Restart the existing bot container (default).
  build    Rebuild the image and apply it to the bot container.
  logs     Follow the last 100 lines of bot logs.
  status   Show all service containers, including stopped ones.
  backup   Save a dump of PostgreSQL in data/backup.

Options:
  --no-logs  Return after restart/build without following logs.
  -h, --help Show this help.

Restart and build affect only the bot. PostgreSQL must already be running and
healthy before build. Backup needs only PostgreSQL, and works while the bot
runs. Compose needs POSTGRES_PASSWORD in .env for every command; README.md
shows how to create it. The containers run with the IDs MYUID and MYGID. Each
of them comes from the environment, otherwise from .env, otherwise from the
current account.
EOF
}

# Save a dump of PostgreSQL. It gets its final name only when it is complete.
backup() {
    umask 077
    mkdir -p data/backup
    dump="data/backup/whaleyeah-$(date +%Y%m%d-%H%M%S).dump"
    # noclobber refuses the file of another backup that started in the same second.
    (set -o noclobber; : > "$dump.part")
    trap 'rm -f -- "$dump.part"' EXIT
    # Without this, Ctrl+C would not end the script if docker handles it and reports success.
    trap 'exit 130' INT
    if [[ -e "$dump" ]]; then
        printf '%s already exists.\n' "$dump" >&2
        exit 1
    fi
    if ! docker compose exec -T whaleyeah-postgres pg_dump -Fc -U whaleyeah -d whaleyeah >> "$dump.part"; then
        printf '%s\n' 'The backup failed. No dump was saved.' >&2
        exit 1
    fi
    mv -- "$dump.part" "$dump"
    printf 'Saved %s\n' "$PWD/$dump"
}

action=restart
if [[ $# -gt 0 && "$1" != -* ]]; then
    action="$1"
    shift
fi

follow_logs=true
for option in "$@"; do
    case "$option" in
        --no-logs) follow_logs=false ;;
        -h|--help) usage; exit 0 ;;
        *) printf 'Unknown option: %s\n' "$option" >&2; usage >&2; exit 2 ;;
    esac
done

case "$action" in
    help) usage; exit 0 ;;
    restart|build|logs|status|backup) ;;
    *) printf 'Unknown command: %s\n' "$action" >&2; usage >&2; exit 2 ;;
esac

if [[ "$follow_logs" == false && "$action" != restart && "$action" != build ]]; then
    printf '%s\n' '--no-logs is only supported with restart or build.' >&2
    exit 2
fi

if ! command -v docker >/dev/null 2>&1; then
    printf '%s\n' 'Docker is required. Install Docker with the Compose plugin.' >&2
    exit 1
fi

# Resolve Compose files and bind mounts relative to this script, from any cwd.
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
# Compose prefers the environment to .env, even if the variable there is empty. So leave an ID
# that only .env has unset: export does not pass on an unset variable.
if [[ -z "${MYUID:-}" ]]; then
    unset MYUID
    grep -qs '^MYUID=.' .env || MYUID="$(id -u)"
fi
if [[ -z "${MYGID:-}" ]]; then
    unset MYGID
    grep -qs '^MYGID=.' .env || MYGID="$(id -g)"
fi
export MYUID MYGID

case "$action" in
    restart) docker compose restart --no-deps whaleyeah ;;
    build) docker compose up -d --build --no-deps whaleyeah ;;
    logs) exec docker compose logs --tail 100 --follow whaleyeah ;;
    status) exec docker compose ps --all ;;
    backup) backup; exit ;;
esac

if [[ "$follow_logs" == true ]]; then
    exec docker compose logs --tail 100 --follow whaleyeah
fi
