#!/usr/bin/env python3
"""Claude Code PreToolUse hook: dependency compliance checker.

Intercepts Bash install commands and file writes to enforce package
policies defined in compliance_rules.json. Blocks tool execution when
a prohibited dependency is detected and provides remediation advice.

Exit codes:
    0 - Allow (no output)
    1 - Internal error (fail-open, non-blocking)
    2 - Block (violation message on stderr)
"""

import argparse
import json
import re
import shlex
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Install command detection
# ---------------------------------------------------------------------------

CMD_OPS = {"&&", "||", ";", "|"}

# Executables that install or run third-party packages. Used to fail closed
# when a command segment mentions one but cannot be parsed.
PM_NAME_RE = re.compile(
    r"\b(?:npm|npx|yarn|pnpm|bun|bunx|pip3?|pipx|uv|uvx|poetry"
    r"|go|cargo|gem|composer)\b")

# Normalise package name from version/extras specifiers
NPM_PKG_RE = re.compile(r"^(@[^@/]+/[^@/]+|[^@/]+)(?:@.*)?$")
PIP_PKG_RE = re.compile(r"^([a-zA-Z0-9][-a-zA-Z0-9_.]*[a-zA-Z0-9])(?:\[.*?\])?(?:[><=!~;].*)?$")
GO_PKG_RE = re.compile(r"^(.+?)(?:@.*)?$")
PIP_SEP_RE = re.compile(r"[-_.]+")
COMPOSER_PKG_RE = re.compile(r"^([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)(?:[:@].*)?$")

# URL / VCS install specs (pip git+https://..., npm github:user/repo, ...)
VCS_SCHEME_RE = re.compile(r"^(?:git|hg|svn|bzr)\+", re.IGNORECASE)
URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
HOST_SHORTHAND_RE = re.compile(r"^(?:github|gitlab|bitbucket|gist):", re.IGNORECASE)
USER_REPO_RE = re.compile(r"^[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+(?:[#@].*)?$")
EGG_FRAGMENT_RE = re.compile(r"[#&]egg=([A-Za-z0-9._-]+)")
PEP508_DIRECT_RE = re.compile(r"^\s*([A-Za-z0-9._-]+)\s+@\s+\S")
ARCHIVE_SUFFIXES = (".tar.gz", ".tar.bz2", ".tgz", ".tar", ".zip", ".whl")
VERSION_SUFFIX_RE = re.compile(r"-v?\d+(?:\.\d+)*(?:[-+][A-Za-z0-9.]+)?$")

# Flags that consume the next token (skip both flag and value)
PIP_SKIP_NEXT = {"-r", "--requirement", "-c", "--constraint",
                 "-f", "--find-links", "-i", "--index-url", "--extra-index-url",
                 "--target", "-t", "--spec"}

# Editable installs: the next token is a local path (allowed) or a VCS/URL
# target that must be checked like any other URL install.
PIP_EDITABLE = {"-e", "--editable"}
NPM_SKIP_NEXT = {"-p", "--package", "-c", "--call"}

# ---------------------------------------------------------------------------
# Import detection patterns
# ---------------------------------------------------------------------------

PY_IMPORT_RE = re.compile(
    r"^\s*(?:import\s+([a-zA-Z_]\w*)|from\s+([a-zA-Z_]\w*)\s+import)",
    re.MULTILINE,
)

JS_IMPORT_RE = re.compile(
    r"""(?:"""
    r"""import\s+(?:[\s\S]*?\s+from\s+)?['"]([^'"./][^'"]*)['"]"""
    r"""|require\s*\(\s*['"]([^'"./][^'"]*)['"]"""
    r"""|import\s*\(\s*['"]([^'"./][^'"]*)['"]"""
    r""")""",
)

GO_SINGLE_IMPORT_RE = re.compile(r'import\s+"([^"]+)"')
GO_BLOCK_IMPORT_RE = re.compile(r"import\s*\((.*?)\)", re.DOTALL)
GO_QUOTED_RE = re.compile(r'"([^"]+)"')

JS_EXTENSIONS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "compliance_rules.json"


def read_policy(path: Path) -> dict:
    """Load a policy without folding an invalid file into an empty policy."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("blocked_packages"), dict):
        raise ValueError("expected an object containing a blocked_packages object")
    return data["blocked_packages"]


def load_rules() -> dict[str, str]:
    try:
        return {k.lower(): v for k, v in read_policy(DEFAULT_CONFIG).items()}
    except (OSError, ValueError) as exc:
        print(f"check_dependencies: config warning: {exc}", file=sys.stderr)
        return {}


def doctor(path: Path) -> int:
    try:
        packages = read_policy(path)
        for name, advice in packages.items():
            if not name.strip() or not isinstance(advice, str) or not advice.strip():
                raise ValueError("each package needs a nonempty name and remediation string")
        if len({name.lower() for name in packages}) != len(packages):
            raise ValueError("package names must be unique ignoring case")
    except FileNotFoundError:
        problem = "missing file"
    except OSError as exc:
        problem = f"unreadable file: {exc}"
    except ValueError as exc:
        problem = f"malformed policy: {exc}"
    else:
        detail = f"{len(packages)} blocked package(s)" if packages else "empty policy; no packages blocked"
        print(f"{path}: OK ({detail})")
        return 0
    print(f"{path}: {problem}", file=sys.stderr)
    return 1


def _normalise_npm(token: str) -> str | None:
    m = NPM_PKG_RE.match(token)
    return m.group(1).lower() if m else None


def _normalise_pip(token: str) -> str | None:
    if token in (".", "-e", "--editable"):
        return None
    m = PIP_PKG_RE.match(token)
    if not m:
        return None
    return PIP_SEP_RE.sub("-", m.group(1).lower())


def _normalise_go(token: str) -> list[str]:
    m = GO_PKG_RE.match(token)
    if not m:
        return []
    path = m.group(1)
    if path.startswith("."):
        return []  # relative imports (./foo, ../bar) are always allowed
    parts = path.rstrip("/").split("/")
    names = [parts[-1].lower()]
    if len(parts) > 1:
        names.append(path.lower())
    return names


def _normalise_composer(token: str) -> list[str]:
    m = COMPOSER_PKG_RE.match(token)
    if not m:
        return []
    name = m.group(1).lower()
    parts = name.split("/")
    names = [parts[-1]]
    if len(parts) > 1:
        names.append(name)
    return names


def _is_urlish(token: str) -> bool:
    return bool(
        VCS_SCHEME_RE.match(token)
        or URL_SCHEME_RE.match(token)
        or HOST_SHORTHAND_RE.match(token)
        or USER_REPO_RE.match(token)
        or (PEP508_DIRECT_RE.match(token) and ("://" in token or "git+" in token))
    )


def _name_from_urlish(token: str) -> str | None:
    t = token.strip()
    m = EGG_FRAGMENT_RE.search(t)
    if m:
        return m.group(1).lower()
    m = PEP508_DIRECT_RE.match(t)
    if m:
        return m.group(1).lower()
    t = VCS_SCHEME_RE.sub("", t)
    t = HOST_SHORTHAND_RE.sub("", t)
    t = t.split("#", 1)[0].split("?", 1)[0].rstrip("/")
    if "://" in t:
        t = t.split("://", 1)[1]
    segments = [s for s in t.split("/") if s]
    if not segments:
        return None
    if (URL_SCHEME_RE.match(token) or VCS_SCHEME_RE.match(token)) and len(segments) < 2:
        return None  # bare host with no path, identity unknowable
    last = segments[-1]
    if last.endswith(".git"):
        last = last[:-4]
    lower = last.lower()
    for suffix in ARCHIVE_SUFFIXES:
        if lower.endswith(suffix):
            last = last[: -len(suffix)]
            break
    last = VERSION_SUFFIX_RE.sub("", last)
    return last.lower() or None


def _split_command_segments(command: str) -> list[str]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars="|;&")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return [command]

    segments: list[str] = []
    current: list[str] = []
    for tok in tokens:
        if tok in CMD_OPS:
            if current:
                segments.append(" ".join(current).strip())
                current = []
            continue
        current.append(tok)
    if current:
        segments.append(" ".join(current).strip())
    return segments


def _strip_env_prefix(tokens: list[str]) -> list[str]:
    i = 0
    while i < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", tokens[i]):
        i += 1
    return tokens[i:]


def _strip_sudo_prefix(tokens: list[str]) -> list[str]:
    if not tokens or tokens[0] != "sudo":
        return tokens
    i = 1
    while i < len(tokens) and tokens[i].startswith("-"):
        i += 1
    return tokens[i:]


def _basename(token: str) -> str:
    return Path(token).name


def _parse_install_invocation(tokens: list[str]) -> tuple[str, list[str]] | None:
    if not tokens:
        return None

    cmd = _basename(tokens[0])
    rest = tokens[1:]

    if cmd in {"npm", "npx"} and rest and rest[0] in {"install", "i", "add"}:
        return "npm", rest[1:]
    if cmd == "yarn" and rest and rest[0] in {"add", "install"}:
        return "npm", rest[1:]
    if cmd == "pnpm" and rest and rest[0] in {"add", "install", "i"}:
        return "npm", rest[1:]
    if cmd == "bun" and rest and rest[0] in {"add", "install", "i"}:
        return "npm", rest[1:]

    # Execute-without-install runners: npx <pkg>, bunx <pkg>, pnpm dlx <pkg>...
    if cmd in {"npx", "bunx"} and rest:
        return "npm", rest
    if cmd == "npm" and rest and rest[0] == "exec":
        return "npm", rest[1:]
    if cmd == "bun" and rest and rest[0] == "x":
        return "npm", rest[1:]
    if cmd in {"pnpm", "yarn"} and rest and rest[0] == "dlx":
        return "npm", rest[1:]

    if cmd in {"pip", "pip3", "pipx"} and rest and rest[0] == "install":
        return "pip", rest[1:]
    if cmd == "pipx" and rest and rest[0] == "run":
        return "pip", rest[1:]
    if cmd == "uvx" and rest:
        return "pip", rest
    if cmd == "uv" and rest:
        if rest[0] == "add":
            return "pip", rest[1:]
        if len(rest) >= 2 and rest[0] == "pip" and rest[1] == "install":
            return "pip", rest[2:]
        if len(rest) >= 2 and rest[0] == "tool" and rest[1] == "run":
            return "pip", rest[2:]
    if cmd == "poetry" and rest and rest[0] == "add":
        return "pip", rest[1:]
    if cmd.startswith("python") and len(rest) >= 3 and rest[0] == "-m" and rest[1] == "pip" and rest[2] == "install":
        return "pip", rest[3:]

    if cmd == "go" and rest and rest[0] in {"get", "install"}:
        return "go", rest[1:]
    if cmd == "cargo" and rest and rest[0] == "add":
        return "npm", rest[1:]
    if cmd == "gem" and rest and rest[0] == "install":
        return "npm", rest[1:]
    if cmd == "composer" and rest:
        if rest[0] == "require":
            return "composer", rest[1:]
        if len(rest) >= 2 and rest[0] == "global" and rest[1] == "require":
            return "composer", rest[2:]

    return None


def analyze_command(command: str) -> tuple[list[str], list[str]]:
    """Extract package identities from a shell command.

    Returns (package names, conservative block reasons). Reasons are
    produced when a package operation is detected but its identity
    cannot be determined (unparseable command, opaque URL install).
    """
    packages: list[str] = []
    reasons: list[str] = []
    segments = _split_command_segments(command)
    for segment in segments:
        if not segment:
            continue
        try:
            tokens = shlex.split(segment, posix=True)
        except ValueError:
            if PM_NAME_RE.search(segment):
                reasons.append(
                    f"unable to parse package manager command: {segment!r}")
            continue

        tokens = _strip_sudo_prefix(_strip_env_prefix(tokens))
        invocation = _parse_install_invocation(tokens)
        if not invocation:
            continue

        manager, args = invocation

        skip_next = False
        editable_next = False
        for tok in args:
            if editable_next:
                editable_next = False
                if _is_urlish(tok):
                    name = _name_from_urlish(tok)
                    if name:
                        packages.append(PIP_SEP_RE.sub("-", name))
                    else:
                        reasons.append(
                            f"unable to determine package identity from '{tok}'")
                continue
            if skip_next:
                skip_next = False
                continue
            if tok.startswith("-"):
                if manager == "pip" and tok in PIP_EDITABLE:
                    editable_next = True
                    continue
                if manager == "pip" and tok.startswith("--editable="):
                    tok = tok.split("=", 1)[1]
                else:
                    if manager == "pip" and tok in PIP_SKIP_NEXT:
                        skip_next = True
                    if manager == "npm" and tok in NPM_SKIP_NEXT:
                        skip_next = True
                    continue

            if manager in ("npm", "pip") and _is_urlish(tok):
                name = _name_from_urlish(tok)
                if name:
                    packages.append(
                        PIP_SEP_RE.sub("-", name) if manager == "pip" else name)
                else:
                    reasons.append(
                        f"unable to determine package identity from '{tok}'")
                continue

            if manager == "npm":
                name = _normalise_npm(tok)
                if name:
                    packages.append(name)
            elif manager == "pip":
                name = _normalise_pip(tok)
                if name:
                    packages.append(name)
            elif manager == "go":
                packages.extend(_normalise_go(tok))
            elif manager == "composer":
                packages.extend(_normalise_composer(tok))

    return packages, reasons


def extract_packages_from_command(command: str) -> list[str]:
    packages, _ = analyze_command(command)
    return packages


def _strip_python_comments(content: str) -> str:
    content = re.sub(r'"""[\s\S]*?"""', "", content)
    content = re.sub(r"'''[\s\S]*?'''", "", content)
    return re.sub(r"(?m)^\s*#.*$", "", content)


def _strip_c_style_comments(content: str) -> str:
    content = re.sub(r"/\*.*?\*/", "", content, flags=re.DOTALL)
    # (?<!:) keeps URL strings like 'https://...' intact
    return re.sub(r"(?m)(?<!:)//.*$", "", content)


def extract_packages_from_content(content: str, file_path: str) -> list[str]:
    ext = Path(file_path).suffix.lower()
    packages: list[str] = []

    if ext == ".py":
        for m in PY_IMPORT_RE.finditer(_strip_python_comments(content)):
            name = (m.group(1) or m.group(2)).lower()
            packages.append(name)

    elif ext in JS_EXTENSIONS:
        for m in JS_IMPORT_RE.finditer(_strip_c_style_comments(content)):
            raw = m.group(1) or m.group(2) or m.group(3)
            # @scope/pkg/subpath -> @scope/pkg
            if raw.startswith("@"):
                parts = raw.split("/")
                name = "/".join(parts[:2]).lower()
            else:
                name = raw.split("/")[0].lower()
            packages.append(name)

    elif ext == ".go":
        content_wo_comments = _strip_c_style_comments(content)
        for m in GO_SINGLE_IMPORT_RE.finditer(content_wo_comments):
            packages.extend(_normalise_go(m.group(1)))
        for block in GO_BLOCK_IMPORT_RE.finditer(content_wo_comments):
            for m in GO_QUOTED_RE.finditer(block.group(1)):
                packages.extend(_normalise_go(m.group(1)))

    return packages


def check_violations(
    packages: list[str], rules: dict[str, str]
) -> list[tuple[str, str]]:
    seen: set[str] = set()
    violations: list[tuple[str, str]] = []
    for pkg in packages:
        key = pkg.lower()
        if key in rules and key not in seen:
            seen.add(key)
            violations.append((pkg, rules[key]))
    return violations


def format_violation_message(violations: list[tuple[str, str]]) -> str:
    lines = ["", "Policy Violation: Blocked dependencies detected", ""]
    for pkg, advice in violations:
        lines.append(f'  ✗ "{pkg}": {advice}')
    lines.append("")
    lines.append("Remove or replace the blocked packages to proceed.")
    return "\n".join(lines)


def format_unverifiable_message(reasons: list[str]) -> str:
    lines = ["", "Policy Violation: Unverifiable package operations detected", ""]
    for reason in reasons:
        lines.append(f"  ✗ {reason}")
    lines.append("")
    lines.append("Package operations that cannot be verified against policy are blocked.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError) as exc:
        print(f"check_dependencies: invalid input: {exc}", file=sys.stderr)
        sys.exit(1)

    rules = load_rules()
    if not rules:
        sys.exit(0)

    tool_name = data.get("tool_name", "")
    tool_input = data.get("tool_input", {})
    packages: list[str] = []
    reasons: list[str] = []

    if tool_name == "Bash":
        command = tool_input.get("command", "")
        if command:
            packages, reasons = analyze_command(command)

    elif tool_name in ("Write", "Edit"):
        file_path = tool_input.get("file_path", "")
        content = tool_input.get("content", "") or tool_input.get("new_string", "")
        if content and file_path:
            packages = extract_packages_from_content(content, file_path)
    else:
        sys.exit(0)

    violations = check_violations(packages, rules)
    if violations:
        print(format_violation_message(violations), file=sys.stderr)
        sys.exit(2)

    if reasons:
        print(format_unverifiable_message(reasons), file=sys.stderr)
        sys.exit(2)

    sys.exit(0)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
        parser.add_argument("--doctor", action="store_true", required=True,
                            help="validate the policy without reading a hook event")
        parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                            help="policy to validate (default: installed policy)")
        sys.exit(doctor(parser.parse_args().config))
    main()
