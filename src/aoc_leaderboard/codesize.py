"""Code size of a submission: lines, tokens and bytes of its source files.

Measured on the web host from the uploaded tree, so it costs no worker time. Tokens are what the
code-size board ranks by; they are the hardest to game and the fairest across languages. Lines count
only lines with code (not blank or comment-only); bytes are the counted files' sizes on disk.

Which files count: the `source` list in submission.toml (paths or glob patterns) if given, else
every source file in the submission's language (plus C/C++ headers).
"""

import re
from dataclasses import dataclass
from pathlib import Path

# Source extensions by language. Headers count for both C and C++.
SOURCE_LANGUAGES = {
    ".c": "C", ".h": "C", ".cc": "C++", ".cpp": "C++", ".cxx": "C++", ".hpp": "C++", ".hh": "C++",
    ".hxx": "C++", ".rs": "Rust", ".zig": "Zig", ".go": "Go", ".py": "Python", ".js": "JavaScript",
    ".mjs": "JavaScript", ".ts": "TypeScript", ".java": "Java", ".kt": "Kotlin", ".cs": "C#",
    ".hs": "Haskell", ".ml": "OCaml", ".nim": "Nim", ".jl": "Julia", ".odin": "Odin", ".s": "Assembly",
    ".asm": "Assembly", ".f90": "Fortran", ".d": "D", ".swift": "Swift", ".rb": "Ruby", ".lua": "Lua",
    ".sh": "Shell",
}
HEADERS = {".h", ".hpp", ".hh", ".hxx"}

# Comment syntax by family: (line comment prefixes, block comment (open, close) pairs).
C_STYLE = ((r"//",), ((r"/*", r"*/"),))
FAMILIES = {
    **dict.fromkeys((".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".rs", ".go", ".js", ".mjs",
                     ".ts", ".java", ".kt", ".cs", ".d", ".swift", ".odin"), C_STYLE),
    ".zig": ((r"//",), ()),
    **dict.fromkeys((".py", ".rb", ".sh"), ((r"#",), ())),
    ".jl": ((r"#",), ((r"#=", r"=#"),)),
    ".nim": ((r"#",), ((r"#[", r"]#"),)),
    **dict.fromkeys((".s", ".asm"), ((r"#", r";"), ((r"/*", r"*/"),))),
    ".hs": ((r"--",), ((r"{-", r"-}"),)),
    ".lua": ((r"--",), ((r"--[[", r"]]"),)),
    ".ml": ((), ((r"(*", r"*)"),)),
    ".f90": ((r"!",), ()),
}
# Quote styles: Python and Julia triple quotes, double quotes, backticks (JS/Go raw strings), and
# single quotes. In C-like languages a single quote is a short character literal, so Rust lifetimes
# ('a) and C++ digit separators don't swallow the rest of the line.
TRIPLE = {".py", ".jl"}
BACKTICK = {".js", ".mjs", ".ts", ".go"}
SINGLE_STRINGS = {".py", ".js", ".mjs", ".ts", ".rb", ".sh", ".lua", ".jl", ".nim"}
OPERATORS = (r"<<=|>>=|\.\.\.|::|->|=>|==|!=|<=|>=|&&|\|\||\+\+|--|<<|>>|\+=|-=|\*=|/=|%=|&=|\|=|\^=|\.\.|\*\*")


def _pattern(extension: str) -> re.Pattern:
    lines, blocks = FAMILIES.get(extension, C_STYLE)
    comments = [re.escape(o) + r"[\s\S]*?(?:" + re.escape(c) + r"|\Z)" for o, c in blocks]
    comments += [re.escape(prefix) + r"[^\n]*" for prefix in lines]
    strings = []
    if extension in TRIPLE:
        strings += [r'"""[\s\S]*?(?:"""|\Z)', r"'''[\s\S]*?(?:'''|\Z)"]
    strings.append(r'"(?:\\.|[^"\\\n])*"')
    if extension in BACKTICK:
        strings.append(r"`(?:\\.|[^`\\])*`")
    # A character literal is one character or one escape ('\n', '\x41', '\u{1F600}').
    strings.append(r"'(?:\\.|[^'\\\n])*'" if extension in SINGLE_STRINGS else r"'(?:\\[^'\n]{1,10}|[^'\\\n])'")
    return re.compile(
        r"(?P<skip>\s+" + "".join("|" + c for c in comments) + r")"
        r"|(?P<token>" + "|".join(strings) + r"|\d(?:'?\w)*(?:\.\d\w*)?|[A-Za-z_]\w*|" + OPERATORS + r"|\S)"
    )


_PATTERNS: dict[str, re.Pattern] = {}


def count_text(text: str, extension: str) -> tuple[int, int]:
    """(lines with code, tokens) of one file's text. Comments and whitespace don't count."""
    pattern = _PATTERNS.get(extension) or _PATTERNS.setdefault(extension, _pattern(extension))
    tokens, lines = 0, set()
    line = 1
    position = 0
    for match in pattern.finditer(text):
        line += text.count("\n", position, match.start())
        position = match.start()
        if match.lastgroup == "token":
            tokens += 1
            span = match.group().count("\n")
            lines.update(range(line, line + span + 1))
    return len(lines), tokens


@dataclass(frozen=True)
class CodeSize:
    files: int
    lines: int
    tokens: int
    bytes: int


def select_files(root: Path, patterns: list[str] | None, language: str | None) -> list[Path]:
    """The files whose size counts. Raises ValueError if a `source` pattern matches nothing."""
    files = sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink())
    if patterns:
        chosen: dict[Path, None] = {}
        for pattern in patterns:
            matches = [p for p in files if p.relative_to(root).match(pattern) or
                       p.relative_to(root).as_posix() == pattern.strip("/")]
            if not matches:
                raise ValueError(f"source pattern {pattern!r} matches no file")
            chosen.update(dict.fromkeys(matches))
        return sorted(chosen)
    sources = [p for p in files if p.suffix.lower() in SOURCE_LANGUAGES]
    if language:
        wanted = language.casefold()
        own = [p for p in sources if SOURCE_LANGUAGES[p.suffix.lower()].casefold() == wanted
               or (p.suffix.lower() in HEADERS and wanted in ("c", "c++"))]
        if own:
            return own
    return sources


def measure(root: Path, patterns: list[str] | None = None, language: str | None = None) -> CodeSize:
    files = select_files(root, patterns, language)
    lines = tokens = size = 0
    for path in files:
        data = path.read_bytes()
        size += len(data)
        file_lines, file_tokens = count_text(data.decode("utf-8", errors="replace"), path.suffix.lower())
        lines += file_lines
        tokens += file_tokens
    return CodeSize(len(files), lines, tokens, size)


def source_patterns(config: dict) -> list[str] | None:
    """Validate the `source` key of submission.toml."""
    patterns = config.get("source")
    if patterns is None:
        return None
    if isinstance(patterns, str):
        patterns = [patterns]
    if not isinstance(patterns, list) or not patterns or len(patterns) > 100 or not all(
            isinstance(p, str) and p.strip("/") and not p.startswith("/") and ".." not in Path(p).parts
            for p in patterns):
        raise ValueError("source must be a list of relative file paths or glob patterns")
    return patterns
