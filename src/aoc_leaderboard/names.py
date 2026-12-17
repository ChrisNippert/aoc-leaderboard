"""How a participant's name is shown to a viewer, honoring anonymous puzzles."""

import hashlib
import hmac

from .models import Puzzle, User

ADJECTIVES = ("amber", "brisk", "calm", "dapper", "eager", "fuzzy", "gentle", "hasty", "icy", "jolly", "keen",
              "lucky", "mellow", "nimble", "odd", "plucky", "quiet", "rapid", "sly", "tidy", "upbeat", "vivid",
              "witty", "zesty", "bold", "crisp", "deft", "fleet", "grand", "humble", "lively", "merry")
ANIMALS = ("otter", "lynx", "heron", "badger", "falcon", "gecko", "ibis", "koala", "lemur", "marten", "newt",
           "ocelot", "panda", "quokka", "raven", "stoat", "tapir", "urchin", "vole", "walrus", "yak", "zebra",
           "bison", "crane", "dingo", "egret", "ferret", "gopher", "hare", "jackal", "kiwi", "moose")


def pseudonym(secret: str, scope: str, user: User) -> str:
    """Stable within a scope (one puzzle, or the overall standings) and unlinkable across scopes."""
    mac = hmac.new(secret.encode(), f"{scope}:{user.id}".encode(), hashlib.sha256).digest()
    return f"{ADJECTIVES[mac[0] % len(ADJECTIVES)]}-{ANIMALS[mac[1] % len(ANIMALS)]}-{mac[2]:02x}"


class Namer:
    def __init__(self, viewer: User, secret: str, standings_anonymous: bool = False):
        self.viewer, self.secret, self.standings_anonymous = viewer, secret, standings_anonymous

    def hidden(self, user: User, puzzle: Puzzle | None) -> bool:
        anonymous = puzzle.anonymous if puzzle is not None else self.standings_anonymous
        return anonymous and not self.viewer.is_admin and user.id != self.viewer.id

    def __call__(self, user: User, puzzle: Puzzle | None = None) -> str:
        """Name for a user on a puzzle's pages (puzzle=None means the overall standings)."""
        if self.hidden(user, puzzle):
            return pseudonym(self.secret, f"puzzle:{puzzle.id}" if puzzle else "standings", user)
        label = user.display_name or user.login
        if user.id == self.viewer.id and (puzzle.anonymous if puzzle else self.standings_anonymous):
            return f"{label} (you)"
        return label
