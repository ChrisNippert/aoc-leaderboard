"""Admin command line, mainly to bootstrap the first admin in key mode.

    AOC_LB_CONFIG=config.toml uv run python -m aoc_leaderboard.cli create-user chris --admin
    AOC_LB_CONFIG=config.toml uv run python -m aoc_leaderboard.cli reset-key chris
    AOC_LB_CONFIG=config.toml uv run python -m aoc_leaderboard.cli list-users
"""

import argparse
import sys

from sqlalchemy import select

from .config import load_settings
from .db import init_db, make_engine
from .models import User
from .web.auth import LOGIN, issue_key


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="AoC leaderboard admin tool")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-user", help="create a user and print their access key")
    create.add_argument("login")
    create.add_argument("--display-name")
    create.add_argument("--admin", action="store_true")
    reset = commands.add_parser("reset-key", help="issue a new access key (signs the user out everywhere)")
    reset.add_argument("login")
    commands.add_parser("list-users")
    args = parser.parse_args(argv)

    settings = load_settings()
    maker = init_db(make_engine(settings.database_url))
    with maker() as session:
        if args.command == "list-users":
            for user in session.scalars(select(User).order_by(User.login)):
                flags = [f for f, on in (("admin", user.is_admin), ("disabled", user.disabled),
                                         ("no-key", not user.key_hash)) if on]
                print(user.login, *flags)
            return 0
        if not LOGIN.match(args.login):
            parser.error("name: letters, digits, '-' or '_', up to 39 characters")
        user = session.scalar(select(User).where(User.login == args.login))
        if args.command == "create-user":
            if user is not None:
                parser.error(f"user {args.login!r} already exists; use reset-key")
            user = User(login=args.login, display_name=args.display_name, is_admin=args.admin)
            session.add(user)
            session.flush()
        elif user is None:
            parser.error(f"no user {args.login!r}")
        key = issue_key(session, user)
    print(f"Access key for {args.login} (shown once):\n{key}", file=sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
