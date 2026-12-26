"""Which command words in a script provably call a function that script defined.

``approvals.deny`` uses this so that ``open(){ ...; }; open a b`` is not read as
the external ``open``. It is an allowlist of one script shape, not a shell
parser: anything it cannot prove returns no exemption, so the rule still blocks.
"""

import re

from tools.approval_detection import (
    _deobfuscate_shell_word_for_detection, _iter_shell_command_word_spans, _scan_shell)

_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
# Heredocs and line continuations change what is code; ``$'..'`` and the bash 5.3
# ``${ cmd; }`` form are not modeled by the scanner; FUNCNAME can spell the name.
_OPAQUE_RE = re.compile(r"<<|\\\n|\$'|\$\{[\s|]|FUNCNAME|[^\S \t\n]|[\x00-\x08\x0e-\x1f]")
# Commands that can remove the function or run unseen code, and compound syntax
# under which a definition might never execute.
_UNPROVABLE_WORDS = frozenset((
    ".", "source", "eval", "unset", "trap", "alias", "unalias", "shopt", "enable", "builtin",
    "mapfile", "readarray", "function", "coproc", "if", "then", "elif", "else", "fi", "for",
    "while", "until", "do", "done", "case", "esac", "select"))
_SEPARATORS = frozenset((";", "\n", "&&", "||", "|", "&"))


def _tokens(command: str) -> list[tuple[str, int]] | None:
    """Split into ``(text, offset)`` words and operators; None when unsure."""
    tokens: list[tuple[str, int]] = []
    start = None

    def flush(end: int) -> None:
        nonlocal start
        if start is not None:
            tokens.append((command[start:end], start))
            start = None

    skip_to = 0
    for kind, i, j, quote in _scan_shell(command, subst="uq", brace=True, comments=True):
        if i < skip_to:
            continue
        if kind == "subst":
            # A comment or ``case`` pattern (or a quote inside ``${...}``) can move the real closer.
            marks = ("#", "case", "'", '"') if command.startswith("${", i) else ("#", "case")
            if any(mark in command[i + 1:j] for mark in marks):
                return None
        char = command[i]
        if kind == "comment":
            flush(i)
        elif kind == "char" and quote is None and char in " \t\n;&|()<>":
            flush(i)
            if char in " \t":
                continue
            pair = command[i:i + 2]
            # ``>&``, ``<&``, ``>|`` and ``&>`` are redirections, not separators.
            width = 2 if pair in ("&&", "||", ">&", "<&", ">|", "&>") else 1
            tokens.append((command[i:i + width], i))
            skip_to = i + width
        elif start is None:
            start = i
    flush(len(command))
    return tokens


def local_function_call_offsets(command: str) -> frozenset[int]:
    """Offsets of words that are a same-script function's definition or a call to it.

    A definition counts only as a top-level statement that runs unconditionally
    in the current shell. A call counts only as the bare first word of a later
    top-level command, so wrappers, paths, quoting, substitutions, ``sh -c``
    strings and calls inside function bodies are never exempt.
    """
    if "(" not in command or _OPAQUE_RE.search(command):
        return frozenset()
    for _, _, word in _iter_shell_command_word_spans(command):
        name = _deobfuscate_shell_word_for_detection(word)
        if name in _UNPROVABLE_WORDS:
            return frozenset()
        # A computed command word could be any of the above, or the real program.
        if name not in ("[", "[[", "{", "}") and any(mark in word for mark in "$`*?[{"):
            return frozenset()

    tokens = _tokens(command)
    if tokens is None:
        return frozenset()
    texts = [text for text, _ in tokens]
    defined: set[str] = set()
    offsets: dict[int, str] = {}
    bodies: list[str] = []
    depth, index = 0, 0
    command_start, separator = True, ";"  # separator: last non-newline one seen
    while index < len(texts):
        text = texts[index]
        if command_start and texts[index + 1:index + 3] == ["(", ")"] and _NAME_RE.fullmatch(text):
            body = index + 3
            while texts[body:body + 1] == ["\n"]:
                body += 1
            if texts[body:body + 1] != ["{"]:
                return frozenset()
            if depth == 0 and separator == ";":
                # The body must close and then end the statement: a pipe, ``&``
                # or redirection there means this is not a plain definition.
                nesting, end, at_start = 1, body + 1, True
                while end < len(texts) and nesting:
                    if at_start and texts[end] in ("{", "}"):
                        nesting += 1 if texts[end] == "{" else -1
                    at_start = texts[end] in _SEPARATORS or texts[end] in ("{", ")")
                    end += 1
                if nesting or texts[end:end + 1] not in ([], [";"], ["\n"]):
                    return frozenset()
                defined.add(text)
                offsets[tokens[index][1]] = text
                bodies.append(command[tokens[body][1]:tokens[end - 1][1]])
            index = body
            command_start = True
            continue
        if text in ("(", ")"):
            return frozenset()  # subshell, array or case pattern
        if command_start and text in ("{", "}"):
            depth += 1 if text == "{" else -1
        elif text in _SEPARATORS:
            command_start = True
            if text != "\n":
                separator = text
        else:
            if command_start and depth == 0 and text in defined:
                offsets[tokens[index][1]] = text
            command_start = False
            separator = ";"
        index += 1
    # A body that mentions a defined name may run the external program through
    # something the matcher does not unwrap (``xargs open``, ``find -exec open``).
    unquoted = re.sub(r"""[\\'"]""", "", "\n".join(bodies))
    mentioned = {name for name in defined if re.search(rf"(?<![\w-]){name}(?![\w-])", unquoted)}
    return frozenset(o for o, name in offsets.items() if not depth and name not in mentioned)
