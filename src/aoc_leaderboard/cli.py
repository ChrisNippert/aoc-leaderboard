"""Admin command line, mainly to bootstrap the first admin in key mode.

    AOC_LB_CONFIG=config.toml uv run python -m aoc_leaderboard.cli create-user chris --admin
    AOC_LB_CONFIG=config.toml uv run python -m aoc_leaderboard.cli reset-key chris
    AOC_LB_CONFIG=config.toml uv run python -m aoc_leaderboard.cli list-users
    AOC_LB_CONFIG=config.toml uv run python -m aoc_leaderboard.cli code-size [--all]
"""

import argparse
import sys
import tempfile
import tomllib
from pathlib import Path

from sqlalchemy import select

from . import codesize
from .config import load_settings
from .db import init_db, make_engine
from .models import Submission, User
from .storage import Storage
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
    sizes = commands.add_parser("code-size", help="measure code size of stored versions that lack it")
    sizes.add_argument("--all", action="store_true", help="remeasure every version")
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
        if args.command == "code-size":
            return measure_code_size(session, Storage(settings.data_dir), args.all)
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


def measure_code_size(session, storage: Storage, everything: bool) -> int:
    query = select(Submission) if everything else select(Submission).where(Submission.code_tokens.is_(None))
    for submission in session.scalars(query.order_by(Submission.id)).all():
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "tree"
            storage.extract_tree(submission.tree_hash, root)
            try:
                config = tomllib.loads((root / "submission.toml").read_text()) \
                    if (root / "submission.toml").is_file() else {}
                size = codesize.measure(root, codesize.source_patterns(config), submission.language)
            except (ValueError, tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
                print(f"#{submission.id}: skipped ({error})")
                continue
        submission.code_files, submission.code_lines = size.files, size.lines
        submission.code_tokens, submission.code_bytes = size.tokens, size.bytes
        print(f"#{submission.id} {submission.entry.name} v{submission.version}: "
              f"{size.tokens} tokens, {size.lines} lines, {size.bytes} bytes in {size.files} files")
    session.commit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
