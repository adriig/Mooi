"""Narrow command policy for read-only software-factory definition sessions."""

import ast
import re
import shlex
from pathlib import Path
from typing import Any

# Closed flag lists per read command. Anything not listed is rejected, including `--option=value`
# forms and (except for executables whose every flag is a harmless switch) grouped short flags.
_RG_SWITCHES = frozenset({
    "-n", "--line-number", "-N", "--no-line-number", "-i", "--ignore-case", "-S", "--smart-case",
    "-s", "--case-sensitive", "-w", "--word-regexp", "-x", "--line-regexp", "-F", "--fixed-strings",
    "-l", "--files-with-matches", "--files-without-match", "-c", "--count", "--count-matches",
    "-o", "--only-matching", "-v", "--invert-match", "-H", "--with-filename", "-I", "--no-filename",
    "-U", "--multiline", "--files", "--hidden", "--no-ignore", "--heading", "--no-heading", "--column",
})
_RG_PATTERN_FLAGS = frozenset({"-e", "--regexp"})
_RG_COUNT_FLAGS = frozenset({
    "-A", "--after-context", "-B", "--before-context", "-C", "--context", "-m", "--max-count",
    "-d", "--max-depth",
})
_RG_NAME_FLAGS = frozenset({"-g", "--glob", "--iglob", "-t", "--type", "-T", "--type-not"})
_SED_QUIET = frozenset({"-n", "--quiet", "--silent"})
_SED_SCRIPT = re.compile(r"[0-9]+(?:,[0-9]+)?p")
_RG_COUNT = re.compile(r"[0-9]+")
_HEAD_TAIL_COUNT = re.compile(r"[+-]?[0-9]+")


class _Plain:
    """Flag policy of a simple read command: switches, groupable letters and numeric-value flags."""

    def __init__(self, switches: set[str], letters: str = "", counts: set[str] | None = None,
                 stdin: bool = False, operands: bool = True) -> None:
        self.switches = frozenset(switches)
        self.letters = letters
        self.counts = frozenset(counts or ())
        self.stdin = stdin
        self.operands = operands


_PLAIN_COMMANDS = {
    "head": _Plain(set(), counts={"-n", "--lines", "-c", "--bytes"}, stdin=True),
    "tail": _Plain(set(), counts={"-n", "--lines", "-c", "--bytes"}, stdin=True),
    "cat": _Plain({"--number", "--number-nonblank", "--show-all", "--show-ends", "--show-tabs",
                   "--show-nonprinting", "--squeeze-blank"}, letters="nbAEsTv", stdin=True),
    "ls": _Plain({"--all", "--almost-all", "--human-readable", "--recursive", "--directory", "--classify"},
                 letters="laAhR1dFtrSip"),
    "file": _Plain({"--brief", "--mime", "--mime-type", "--mime-encoding"}, letters="bi"),
    "pwd": _Plain(set(), letters="LP", operands=False),
}


def definition_command_denial(api_prefix: str | None, workspace: Path | None) -> str:
    """Explain the same execution boundary for every adapter, including missing session context."""
    message = (
        "Define command denied. Use one read-only command whose paths are checkout-relative "
        "(no '..', absolute or '~' paths, symlinks resolving outside the checkout, or unquoted globs). "
        "Only these flags are accepted; any other flag, grouped short flags (except for ls, cat and file) "
        "and --option=value forms are rejected, so pass values as separate arguments: "
        f"rg [{' '.join(sorted(_RG_SWITCHES))}] "
        "[-g/--glob/--iglob GLOB] [-t/--type/-T/--type-not TYPE] "
        "[-A/-B/-C/-m/-d N] -e PATTERN [-e PATTERN...] [PATHS] "
        "(or a single leading PATTERN operand; use -e for a pattern starting with '-', no pattern with --files); "
        "sed [-n] 'N,Mp' [FILES] (also 'Np'); head/tail [-n N] [-c N] [FILES]; "
        "cat [-nbAEsTv] [FILES]; ls [-laAhR1dFtrSip] [PATHS]; "
        "file [-bi --brief --mime --mime-type --mime-encoding] [FILES]; pwd. "
        "Use '--' before paths starting with '-'; '-' (stdin) is accepted only for rg, sed, head, tail and cat. "
        "Use python -c with urllib only for GET definition, PUT definition/proposal "
        "or PATCH an existing task of this issue through this session's scoped API. "
        "File writes, shell composition, paths outside the checkout, other HTTP destinations, deployments, "
        "proposal acceptance and GitHub Issues operations are not allowed."
    )
    if workspace is None:
        message += " The checkout path is unavailable; reopen Define before reading repository files."
    if not api_prefix:
        message += " The definition API scope is unavailable; reopen Define before calling the API."
    return message


def definition_api_command(command: Any, api_prefix: str | None, workspace: Path | None = None) -> bool:
    """Allow bounded repository reads and one-line Python calls to scoped definition API routes.

    Define sessions cannot rely on bwrap: some supported hosts disable unprivileged user namespaces.
    This predicate is therefore the execution boundary for shell access when the provider sandbox is
    disabled. Keep it deliberately narrow: no shell composition, interpreters other than the API
    client form below, or commands that can write or execute repository content.
    """
    if not isinstance(command, str) or not command.strip() or "\n" in command or "\r" in command:
        return False
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>$`()")
        lexer.whitespace_split = True
        # The shell keeps '#' inside a word literal; validating it as data never hides an argument.
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return False
    if not tokens or any(token and all(char in ";&|<>$`()" for char in token) for token in tokens):
        return False
    executable = tokens[0]
    # Codex reports shell commands to its approval hook as a login-shell wrapper. Validate
    # the single inner command with the same closed policy; do not allow shell composition
    # or arbitrary bash options through this adapter-specific representation.
    if executable == "/bin/bash" and len(tokens) == 3 and tokens[1] == "-lc":
        try:
            inner_tokens = shlex.split(tokens[2])
        except ValueError:
            return False
        if not inner_tokens or inner_tokens[0] in ("bash", "/bin/bash"):
            return False
        return definition_api_command(tokens[2], api_prefix, workspace)
    if executable == "rg" or executable == "sed" or executable in _PLAIN_COMMANDS:
        # Unquoted globs, braces and tildes expand in the shell into arguments this filter never saw
        # (for instance `.*` can yield `..`), so the validated tokens must be exactly what runs.
        if _unquoted_expansion(command):
            return False
        args = tokens[1:]
        if executable == "rg":
            paths = _rg_paths(args)
            stdin = True
        elif executable == "sed":
            paths = _sed_paths(args)
            stdin = True
        else:
            policy = _PLAIN_COMMANDS[executable]
            paths = _plain_paths(args, policy)
            stdin = policy.stdin
        return paths is not None and _checkout_paths(paths, workspace, stdin)
    if executable not in ("python", "python3") or not api_prefix:
        return False
    if len(tokens) != 3 or tokens[1] != "-c":
        return False
    source = tokens[2]
    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError:
        return False

    allowed_nodes = {
        ast.Module, ast.Import, ast.ImportFrom, ast.alias, ast.Assign, ast.Name, ast.Load, ast.Store,
        ast.Call, ast.Attribute, ast.Constant, ast.keyword, ast.Dict, ast.List, ast.Tuple, ast.Expr,
        ast.With, ast.withitem, ast.Subscript, ast.BinOp, ast.Add,
    }
    if any(type(node) not in allowed_nodes for node in ast.walk(tree)):
        return False
    allowed_attributes = {"request", "Request", "urlopen", "dumps", "loads", "encode", "read", "decode"}
    if any(isinstance(node, ast.Attribute) and node.attr not in allowed_attributes for node in ast.walk(tree)):
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(alias.name not in ("urllib.request", "json")
                                                or alias.asname for alias in node.names):
            return False
        if isinstance(node, ast.ImportFrom) and (
            node.module != "urllib.request" or any(alias.name not in ("Request", "urlopen") for alias in node.names)
        ):
            return False

    def dotted(node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) \
                    and node.value.func.id == "__import__":
                module = literal(node.value.args[0]) if node.value.args else None
                return f"{module}.{node.attr}" if module == "urllib.request" else ""
            parent = dotted(node.value)
            return f"{parent}.{node.attr}" if parent else ""
        return ""

    def literal(node: ast.expr | None) -> Any:
        return node.value if isinstance(node, ast.Constant) else None

    requests: list[tuple[ast.Call, str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = dotted(node.func)
        if function == "__import__":
            module = literal(node.args[0]) if node.args else None
            fromlist_node = next((item.value for item in node.keywords if item.arg == "fromlist"), None)
            fromlist = ([literal(item) for item in fromlist_node.elts]
                        if isinstance(fromlist_node, ast.List) else None)
            if module != "urllib.request" or fromlist != ["Request"]:
                return False
        elif function in ("urllib.request.Request", "Request"):
            url = literal(node.args[0]) if node.args else None
            method = next((literal(item.value) for item in node.keywords if item.arg == "method"), "GET")
            if not isinstance(url, str) or not isinstance(method, str):
                return False
            issue_prefix = api_prefix.removesuffix("/definition")
            task_route = (re.fullmatch(re.escape(f"{issue_prefix}/tasks/") + r"[0-9a-fA-F-]{36}", url)
                          if "/issues/" in api_prefix else None)
            allowed = ((url == api_prefix and method == "GET")
                       or (url == f"{api_prefix}/proposal" and method == "PUT")
                       or (task_route is not None and method == "PATCH"))
            if not allowed:
                return False
            requests.append((node, url, method))
        elif function not in (
            "urllib.request.urlopen", "urlopen", "json.dumps", "json.loads", "print", "encode", "read", "decode",
        ) and not (isinstance(node.func, ast.Attribute) and node.func.attr in {"encode", "read", "decode"}):
            return False
    if len(requests) != 1:
        return False
    request_call = requests[0][0]
    allowed_names = {target.id for statement in ast.walk(tree)
                     if isinstance(statement, ast.Assign) and statement.value is request_call
                     for target in statement.targets if isinstance(target, ast.Name)}
    open_calls = [node for node in ast.walk(tree)
                  if isinstance(node, ast.Call) and dotted(node.func) in ("urllib.request.urlopen", "urlopen")]
    if not open_calls:
        return False
    for node in open_calls:
        if not node.args or not (
            (isinstance(node.args[0], ast.Name) and node.args[0].id in allowed_names)
            or node.args[0] is request_call
        ):
            return False
    return True


def _unquoted_expansion(command: str) -> bool:
    """Whether the shell would expand a glob, brace or tilde outside quotes."""
    quote = ""
    escaped = False
    for char in command:
        if escaped:
            escaped = False
        elif quote == "'":
            quote = "" if char == "'" else quote
        elif char == "\\":
            escaped = True
        elif quote == '"':
            quote = "" if char == '"' else quote
        elif char in "'\"":
            quote = char
        elif char in "*?[{~":
            return True
    return False


def _is_flag(item: str) -> bool:
    return item.startswith("-") and item != "-"


def _rg_paths(args: list[str]) -> list[str] | None:
    """Paths searched by an rg call made only of listed flags, or None when it must be denied."""
    patterns = 0
    files_only = False
    operands: list[str] = []
    index = 0
    while index < len(args):
        item = args[index]
        index += 1
        if item == "--":
            operands.extend(args[index:])
            break
        if not _is_flag(item):
            operands.append(item)
        elif item in _RG_SWITCHES:
            files_only = files_only or item == "--files"
        elif item in _RG_PATTERN_FLAGS | _RG_COUNT_FLAGS | _RG_NAME_FLAGS:
            if index >= len(args):
                return None
            value = args[index]
            index += 1
            if item in _RG_PATTERN_FLAGS:
                patterns += 1
            elif ((item in _RG_COUNT_FLAGS and not _RG_COUNT.fullmatch(value))
                  or (item in _RG_NAME_FLAGS and (not value or value.startswith("-")))):
                return None
        else:
            return None
    if patterns or files_only:
        return operands
    # Without -e the first operand is the pattern; every other operand is a path.
    return operands[1:] if operands else None


def _sed_paths(args: list[str]) -> list[str] | None:
    """Only `sed [-n] N[,M]p FILES`: other scripts or flags (-i, -f, -e, w, r, e...) can write or execute."""
    if args[:1] and args[0] in _SED_QUIET:
        args = args[1:]
    if not args or not _SED_SCRIPT.fullmatch(args[0]):
        return None
    return _operands(args[1:])


def _plain_paths(args: list[str], policy: _Plain) -> list[str] | None:
    paths: list[str] = []
    index = 0
    while index < len(args):
        item = args[index]
        index += 1
        if item == "--":
            paths.extend(args[index:])
            break
        if not _is_flag(item):
            paths.append(item)
        elif item in policy.counts:
            if index >= len(args) or not _HEAD_TAIL_COUNT.fullmatch(args[index]):
                return None
            index += 1
        elif item in policy.switches:
            continue
        elif not (policy.letters and len(item) > 1 and item[1] != "-"
                  and all(char in policy.letters for char in item[1:])):
            return None
    if paths and not policy.operands:
        return None
    return paths


def _operands(args: list[str]) -> list[str] | None:
    """Operands when no flag remains, honouring one end-of-options marker."""
    for index, item in enumerate(args):
        if item == "--":
            return args[:index] + args[index + 1:]
        if _is_flag(item):
            return None
    return args


def _checkout_paths(paths: list[str], workspace: Path | None, stdin: bool) -> bool:
    """Every final path resolves inside the checkout, symlinks included; '-' only as stdin."""
    if workspace is None:
        return False
    root = workspace.resolve()
    for item in paths:
        if item == "-":
            if not stdin:
                return False
        elif (not item or item.startswith(("/", "~")) or ".." in Path(item).parts
              or not (root / item).resolve().is_relative_to(root)):
            return False
    return True


def definition_api_prefix(instructions: str) -> str | None:
    match = re.search(
        r"GET (http://127\.0\.0\.1:\d+/sessions/[^/\s]+/work/agent/(?:issues/\d+/)?definition)",
        instructions,
    )
    return match.group(1) if match else None
