"""What ``approvals.deny`` globs are matched against: one simple command at a time.

A glob's ``*`` must not reach from one command into the next, into a heredoc nothing runs, or from a
quoted message into the command that carries it. The text is cut only at unquoted separators, so no
command text is dropped by the cut. Quoted text and heredoc bodies count as data only when EVERY
command in the script is one listed here as unable to run a file or its input, so nothing can carry
that text into a shell; anything not recognised keeps being matched. A glob that itself names a
separator (``*curl*|*sh*``) still reads the whole command.
"""

import os
import re
import sys
from fnmatch import fnmatchcase

from approval.detection import parser_budget as _budget
from approval.detection.ansi_c import expand_ansi_c_quotes
from approval.detection.env_split import _env_split_payload
from approval.detection.fetch_exec import heredoc_scan_sources
from approval.detection.patterns import (
    _MAX_EVAL_NESTING, _SHELL_NAMES_RE, _deobfuscate_shell_word_for_detection, _iter_shell_command_word_spans,
    _command_detection_variants, _nested_payloads, _normalize_command_for_detection, _replace_simple_command_substitutions,
    _shell_command_segment, _shell_segment_tokens,
)
from approval.detection.shell_heredoc import _scan_heredoc_command_unit, heredoc_body_spans

# Programs whose quoted arguments are text they print, search or file, never a command they run.
_TEXT_COMMANDS = frozenset({"echo", "printf", "grep", "egrep", "fgrep", "rg", "sqlite3"})
_GIT_TEXT_SUBCOMMANDS = frozenset({"commit", "log", "grep", "tag"})
_GH_TEXT_VERBS = frozenset({"create", "comment", "edit", "review"})
# Programs that never run a file or their standard input. One other program anywhere in a script and no
# quoted text or heredoc in it counts as data: it might run what the script wrote or printed.
_RUNS_NOTHING = _TEXT_COMMANDS | frozenset({
    "cat", "cd", "mkdir", "ls", "head", "tail", "wc", "cut", "sort", "uniq", "tr", "stat", "shasum", "diff",
    "jq", "rm", "cp", "mv", "chmod", "touch", "codesign", "true", "false", "pwd", "date", "sleep", "test", "["})
_GIT_SAFE_SUBCOMMANDS = _GIT_TEXT_SUBCOMMANDS | frozenset({
    "push", "status", "add", "diff", "show", "rev-parse", "fetch", "config", "worktree", "branch", "checkout",
    "switch", "remote", "ls-files", "merge-base"})
_GH_SAFE_GROUPS = frozenset({"pr", "issue", "run", "repo", "api"})
# Programs that only filter their input to standard output (``sort``/``uniq`` checked by ``_writes_input``).
_FILTERS = frozenset({"cat", "head", "tail", "wc", "cut", "tr", "grep", "egrep", "fgrep", "jq", "sort", "uniq"})
# Options and dot-commands through which a program listed above does run, or save for later, its argument.
_RUNS_TEXT_RE = re.compile(
    r"(?:^|\s)(?:--pre\b|--open-files-in-pager|-O|--exec\b|--compress-program\b|--ext-cmd\b)|\balias\.|"
    r"\bsubmodule\b.*\bforeach\b|\.(?:shell|system|once|output)\b|\bedit\s*\(|^\s*printf\s+-v\b|"
    r"--output\b")
_INTERPRETER_RE = re.compile(r"^(?:python[\d.]*|pypy[\d.]*|osascript)$")
# Interpreter source that can start a process. Without one of these it cannot run the command it quotes.
_SPAWNS_RE = re.compile(
    r"subprocess|\bos\b|system|popen|spawn|\bexec|\beval\b|\bpty\b|pexpect|do shell script|__import__|"
    r"do script|importlib|getattr|\bsh\b|plumbum|invoke|fabric|asyncio|multiprocessing|ctypes")
# A heredoc written to one of these is a document or a program in another language, not shell.
_DOCUMENT_TARGET_RE = re.compile(
    r">>?\s*[\"']?[^\s\"'<>|;&]+\.(?:md|markdown|rst|json|ya?ml|toml|plist|csv|html?)(?![\w.-])", re.IGNORECASE)
_CODE_TARGET_RE = re.compile(r">>?\s*[\"']?[^\s\"'<>|;&]+\.(?:py|mjs|cjs|js|ts)(?![\w.-])", re.IGNORECASE)
_QUOTED_DELIMITER_RE = re.compile(r"<<-?\s*[\"'\\]")
_STDIN_MESSAGE_RE = re.compile(r"(?:-F|--file|--body-file)[ =]-(?![\w-])")
_SHELL_PROGRAMS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "source", ".", "eval", "ssh", "su"})
# Quoted strings of another language, JavaScript template literals included.
_STRING_RE = re.compile(r"""\"((?:\\.|[^\"\\\n])*)\"|'((?:\\.|[^'\\\n])*)'|`((?:\\.|[^`\\])*)`""")
_IMPORT_RE = re.compile(r"^\s*(?:from\s+([.\w]+)\s+import\b|import\s+([\w., ]+))", re.MULTILINE)
_ASSIGNS_RE = re.compile(r"^\s*[A-Za-z_]\w*\+?=")
_REDIRECT_WORD_RE = re.compile(r"^(?:\d*(?:<|>)|&>)")
_BARE_REDIRECT_RE = re.compile(r"^\d*(?:<{1,3}-?|>>?|&>>?)$")
# ``<`` and ``<<<`` hand a command input; a ``<<`` heredoc is read on its own.
_INPUT_REDIRECT_RE = re.compile(r"(?<!<)<(?!<)|<<<")
_SPANNING_GLOB_RE = re.compile(r"[;&|\n]")
_DISCARD_REDIRECT_RE = re.compile(r"(?:[12]?>>?|&>>?)\s*/dev/null(?![\w./-])|[12]>&[12](?![\w./-])")
_FLAG_RE = re.compile(r"^['\"]?(?:--[A-Za-z0-9-]+|-[A-Za-z0-9]+)['\"]?$")
# Globs that name a command to run, as core.hooksPath ones also do (not a path, app or word to keep out of any command).
_COMMAND_GLOB_RE = re.compile(r"^\*+(?:git|gh|rm) ")
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"})


def fold(text: str) -> str:
    """Lowercase everything but option words: ``-F`` is not ``-f``."""
    return "".join(part if _FLAG_RE.match(part) else part.lower() for part in re.split(r"(\s+)", text))


def _split(source: str):
    """``(piece, piped_to_next, substitution_bodies)`` for each stretch between unquoted separators.
    Substitution bodies are lifted out, so a glob cannot join two commands through ``$( )``."""
    piece, subs, last = [], [], 0
    redirect_end = -1
    for kind, i, j, quote in _budget._scan_shell(source, subst="uq", comments=True):
        if i < last:
            continue
        if kind == "subst":
            end = len(source) if j is None else j
            text = source[i:end]
            literal = _replace_simple_command_substitutions(text)
            if literal == text:
                opener = 1 if source[i] == "`" else 2
                subs.append(source[i + opener:end if j is None else end - 1])
                literal = "$()"
            piece.append(source[last:i] + literal)
            last = end
            continue
        if kind == "comment":
            piece.append(source[last:i])
            last = len(source) if j is None else j
            continue
        if kind != "char" or quote is not None:
            continue
        char = source[i]
        if (char == "&" and (redirect_end == i or source.startswith(">", j))) or (
                char == "|" and redirect_end == i and source[i - 1] == ">"):
            continue
        redirect_end = j if char in "<>" else -1
        if char in ";&|\n":
            piece.append(source[last:i])
            piped = char == "|" and not source.startswith("|", i + 1) and not (i and source[i - 1] == "|")
            yield "".join(piece).strip(), piped, subs
            piece, subs, last = [], [], j
    piece.append(source[last:])
    yield "".join(piece).strip(), False, subs


def _words(piece: str) -> list[str]:
    """The piece from its executable on, as the words the shell would pass."""
    for start, _end, _word in _iter_shell_command_word_spans(piece):
        return [_deobfuscate_shell_word_for_detection(t) for t in (_shell_segment_tokens(piece[start:], 0) or [])]
    return []


def _unquoted(piece: str) -> str:
    """*piece* with the content of every quoted string removed."""
    return "".join(piece[i:j] for kind, i, j, quote in _budget._scan_shell(piece)
                   if kind == "quote" or quote is None)


def _program(words: list[str]) -> str:
    return os.path.basename(words[0]) if words else ""


def _is_text_command(piece: str) -> bool:
    words = _words(piece)
    # ``GIT_EDITOR='...' git commit`` hands its quoted value to a program to run.
    if not words or _RUNS_TEXT_RE.search(piece) or _ASSIGNS_RE.match(piece):
        return False
    name = _program(words)
    if name in _TEXT_COMMANDS:
        return True
    if name == "git":
        return len(words) > 1 and words[1] in _GIT_TEXT_SUBCOMMANDS
    return name == "gh" and len(words) > 2 and words[1] in ("pr", "issue") and words[2] in _GH_TEXT_VERBS


def _redirects_nothing(piece: str) -> bool:
    return ">" not in _DISCARD_REDIRECT_RE.sub("", _unquoted(piece))


def _quoted_is_data(piece: str) -> bool:
    """For a script that runs nothing: whether this command's quoted words are only text."""
    if _is_text_command(piece):
        return _redirects_nothing(piece)
    words = _words(_DISCARD_REDIRECT_RE.sub("", piece))
    # ``python -c SOURCE`` only: arguments after the source are the script's to run.
    return bool(_INTERPRETER_RE.match(_program(words))) and "-c" in words and words.index("-c") + 2 == len(words) \
        and not _SPAWNS_RE.search(piece)


def _without_bodies(source: str, heredocs) -> str:
    """*source* minus each heredoc body and its terminator line, neither of which is a command."""
    shell, previous = "", 0
    for _unit, start, end in heredocs:
        newline = source.find("\n", end)
        shell += source[previous:start]
        previous = len(source) if newline < 0 else newline + 1
    return shell + source[previous:]


def _output_stays(shell: str, piece: str) -> bool:
    """Whether what *piece* prints reaches only the caller or a filter: no file, group, function or
    program that could run it. *piece* is matched within *shell* by text; every same-text command
    must qualify."""
    pieces = list(_split(shell))
    for text, piped, _subs in pieces:
        bare = _unquoted(text)
        # A group or function sends on everything inside it, and ``exec`` redirects what follows.
        if ">(" in bare or bare.startswith(("(", "{")) or re.search(r"\bexec\b|\bfunction\b|\(\s*\)", bare):
            return False
        # A group or loop that sends on everything inside it.
        if re.match(r"(?:[})]|(?:done|fi|esac)\b)", text) and (piped or not _redirects_nothing(text)):
            return False
    for index, (text, piped, _subs) in enumerate(pieces):
        if text != piece:
            continue
        if not _redirects_nothing(text):
            return False
        while piped and index + 1 < len(pieces):
            index += 1
            text, piped, _subs = pieces[index]
            words = _words(text)
            if not text:
                piped = True  # a newline or comment after ``|`` continues the pipeline
            elif _program(words) not in _FILTERS or _writes_input(words) or not _redirects_nothing(text) \
                    or _RUNS_TEXT_RE.search(text):
                return False
    return True


def _is_search(piece: str) -> bool:
    """A read that prints what it finds, not what it was asked: its query is never a command."""
    words = _words(piece)
    name = _program(words)
    if _RUNS_TEXT_RE.search(piece) or _ASSIGNS_RE.match(piece):
        return False
    return name in ("grep", "egrep", "fgrep", "rg") or (name == "sqlite3" and "-readonly" in words) \
        or (name == "git" and len(words) > 1 and words[1] in ("log", "grep"))


def _runs_nothing(source: str) -> bool:
    """Whether no command of *source*, substitutions included, can run a file or piped text."""
    heredocs = _heredocs(source)
    grouped = False  # input piped into a group or loop reaches every command after it
    # An unquoted delimiter leaves ``$( )`` in the body running.
    if any(not _QUOTED_DELIMITER_RE.search(unit) and ("$(" in source[a:b] or "`" in source[a:b])
           for unit, a, b in heredocs):
        return False
    # A heredoc program that starts processes can run any file the script wrote.
    if any(_INTERPRETER_RE.match(_program(_words(unit))) and _SPAWNS_RE.search(source[a:b])
           for unit, a, b in heredocs):
        return False
    fed = False  # whether the previous command pipes into this one
    for piece, piped, subs in _split(_without_bodies(source, heredocs)):
        bare = _unquoted(piece)
        if "<(" in bare or ">(" in bare or _RUNS_TEXT_RE.search(piece):
            return False
        words = _words(piece)
        name = _program(words)
        fed_here = fed or grouped or bool(_INPUT_REDIRECT_RE.search(bare))
        grouped = grouped or (fed and bool(re.match(r"\s*(?:[({]|(?:while|until|for|if|case)\b)", bare)))
        if name == "git":
            args = words[1:]
            while args and args[0].startswith("-"):
                args = args[2 if args[0] in _GIT_VALUE_OPTIONS else 1:]
            safe = bool(args) and args[0] in _GIT_SAFE_SUBCOMMANDS
        elif name == "gh":
            safe = len(words) > 1 and words[1] in _GH_SAFE_GROUPS
        elif _INTERPRETER_RE.match(name):
            # A script or module given input may run it line by line.
            safe = not _SPAWNS_RE.search(piece) and (not fed_here or not _runs_a_program_file(words) and _is_self_contained(words))
        else:
            safe = not words or name in _RUNS_NOTHING and not _writes_input(words)
        if not safe or not all(_runs_nothing(sub) for sub in subs):
            return False
        fed = piped or (fed and not piece)
    return True


def _runs_a_program_file(words: list[str]) -> bool:
    """Whether an interpreter's source is a file or module, not ``-c``, ``-`` or its input."""
    skip = False
    for word in words[1:]:
        if skip:
            skip = False
        elif _REDIRECT_WORD_RE.match(word):
            skip = bool(_BARE_REDIRECT_RE.match(word))
        elif found := re.match(r"-[bBdEhiIOPqRsSuv]*[WX](.*)", word):
            skip = not found[1]  # its value is attached, or is the next word
        elif word == "-":
            return False
        elif not word.startswith("-"):
            return True
        elif found := re.match(r"-[A-Za-z]*?([mc])", word):
            return found[1] == "m"
    return False


def _is_self_contained(words: list[str]) -> bool:
    """``-c`` source using only the standard library: it has no other code that could run its input."""
    if "-c" not in words[:-1]:
        return False
    return not _imports_local(re.sub(r"[;:]", "\n", words[words.index("-c") + 1]))


def _writes_input(words: list[str]) -> bool:
    """A filter told, however the option is spelled, to save what it reads into a file."""
    name, args = _program(words), [w.rstrip(")}") for w in words[1:]]
    if name == "sort":
        return any(re.match(r"-[A-Za-z]*o|--o", a) for a in args)
    if name == "uniq":
        return "-" in args or len([a for a in args if not a.startswith("-") and not _REDIRECT_WORD_RE.match(a)]) > 1
    return name in ("cp", "mv") and any(a.startswith("/dev/") and a != "/dev/null" for a in args)


def _has_shell(shell: str) -> bool:
    for piece, _piped, subs in _split(shell):
        if _program(_words(piece)) in _SHELL_PROGRAMS or any(_has_shell(sub) for sub in subs):
            return True
    return False


def _imports_local(code: str) -> bool:
    """Whether Python source imports a module outside the standard library, which may run its strings."""
    for match in _IMPORT_RE.finditer(code):
        for name in (match[1] or match[2]).split(","):
            top = name.split()[0].split(".")[0] if name.split() else ""
            if top not in sys.stdlib_module_names:
                return True
    return False


def _heredocs(source: str):
    """``(owning command, body start, body end)`` per heredoc body, by position: the same text may also
    stand elsewhere as a command. Empty when any heredoc cannot be read, so all of it stays visible."""
    spans = heredoc_body_spans(source)
    if not spans:
        return []
    found, cursor = [], 0
    while cursor < len(source) and len(found) < len(spans):
        end, specs, _unknown, _operators, owner = _scan_heredoc_command_unit(source, cursor)
        for _spec in specs:
            start, stop = spans[len(found)]
            found.append((source[owner:end], start, stop))
        cursor = found[-1][2] if specs else end + 1
    return found


def _heredoc_is_data(unit: str, body: str, inert: bool, data_parent: bool) -> bool:
    """Whether this body is a message or document nothing in the script could run."""
    if not inert or not _QUOTED_DELIMITER_RE.search(unit):
        return False
    words = _words(unit)
    if _program(words) in ("git", "gh"):
        return _is_text_command(unit) and bool(_STDIN_MESSAGE_RE.search(unit))
    if _program(words) != "cat":
        return False
    if _DOCUMENT_TARGET_RE.search(unit):
        return True
    return data_parent and _redirects_nothing(unit)


def _git_and_rm_forms(piece: str):
    """``git push`` with global options dropped and a forced push spelled ``-f``; ``rm -R`` as ``-r``."""
    tokens = [_deobfuscate_shell_word_for_detection(t) for t in (_shell_segment_tokens(piece, 0) or [])]
    for index, token in enumerate(tokens):
        name = os.path.basename(token.lstrip("({!")).lower()
        rest = tokens[index + 1:]
        if name == "rm":
            yield "rm " + " ".join(t.lower() if re.fullmatch(r"-[A-Za-z]+", t) else t for t in rest)
        if name != "git":
            continue
        while rest and rest[0].startswith("-"):
            rest = rest[2 if rest[0] in _GIT_VALUE_OPTIONS else 1:]
        if not rest or rest[0].rstrip(")}") != "push":
            continue
        args = [a.rstrip(")}") for a in rest[1:]]
        yield " ".join(["git", "push", *args])
        if any(a.startswith("+") and len(a) > 1 for a in args) or any(
                re.fullmatch(r"-[46dnquv]*f[A-Za-z0-9]*", a) for a in args):
            yield "git push -f"
            yield " ".join(["git", "push", "-f", *args])


def _forms(text: str):
    """The spellings of one command that globs read: collapsed, quote-removed, deobfuscated."""
    parts, bare = [], []
    for kind, i, j, quote in _budget._scan_shell(text):
        if kind == "char" and quote is None and text[i].isspace():
            if parts and parts[-1] != " ":
                parts.append(" ")
                bare.append(" ")
            continue
        parts.append(text[i:j])
        if kind == "esc":
            char = text[i + 1:i + 2]
            bare.append("" if char == "\n" else char if quote is None or char in '$`"\\' else "\\" + char)
        elif kind != "quote":
            bare.append(text[i:j])
    joined = "".join(parts).strip()
    yield joined
    yield "".join(bare).strip()
    yield _normalize_command_for_detection(joined)


def _command_candidates(piece: str):
    """The whole piece, and it again from each executable word (path-qualified and by basename)."""
    yield from _forms(piece)
    for start, end, word in _iter_shell_command_word_spans(piece):
        segment = _shell_command_segment(piece, start)
        executable = _deobfuscate_shell_word_for_detection(word)
        for name in dict.fromkeys((executable, os.path.basename(executable))):
            yield from _forms(name + segment[end - start:])


def _matches(candidate: str, globs):
    folded = fold(_DISCARD_REDIRECT_RE.sub("", candidate).strip())
    for pattern, folded_pattern in globs:
        if fnmatchcase(folded, folded_pattern):
            return pattern
    return None


def find_denied(command: str, patterns: list[str], capped: list[str]) -> tuple[str, str] | None:
    """``(glob, matched command text)`` for the first deny glob that a command which would run matches.
    Source left unread (nesting or projection budget) is appended to *capped*: refuse it."""
    every = [(p, fold(p)) for p in patterns if not _SPANNING_GLOB_RE.search(p)]
    whole = [(p, fold(p)) for p in patterns if _SPANNING_GLOB_RE.search(p)]
    command_globs = [g for g in every if _COMMAND_GLOB_RE.match(g[1]) or "core.hookspath" in g[1]]
    other_globs = [g for g in every if g not in command_globs]
    anywhere = [g for g in every if g[1].startswith("*")]

    def check(text: str, globs):
        for candidate in _command_candidates(text):
            if pattern := _matches(candidate, globs):
                return pattern, candidate.strip()
        for candidate in _git_and_rm_forms(text):
            if pattern := _matches(candidate, globs):
                return pattern, text.strip()
        return None

    def check_strings(code: str, globs):
        strings = [m[1] or m[2] or m[3] or "" for m in _STRING_RE.finditer(code)]
        # Every line after any backtick too: a stray one (comment, regex) must not unpair the templates.
        after = [line for part in code.split("`")[1:] for line in part.splitlines()]
        for text in (*strings, *after):
            if found := check(text, globs):
                return found
        return None

    def check_code(code: str, could_run: bool, printed_runs: bool = False):
        """Another language's source, never split like shell. ``*``-led globs on each line (command globs
        only if something could run them); every glob on each string when it can start a process, the
        command globs when what it prints may be run."""
        spawns = bool(_SPAWNS_RE.search(code))
        globs = anywhere if could_run or spawns else [g for g in anywhere if g in other_globs]
        for line in code.splitlines():
            if pattern := _matches(line, globs):
                return pattern, line.strip()
        if spawns or printed_runs:
            return check_strings(code, every if spawns else command_globs)
        if _imports_local(code):
            return check_strings(code, command_globs)
        return None

    seen: set[tuple[str, bool]] = set()
    work = 4 * (_MAX_EVAL_NESTING + 1) * len(command) + 4096
    inert = True

    def walk(source: str, depth: int, eval_depth: int, data_parent: bool):
        nonlocal work, inert
        if (source, data_parent) in seen:
            return None
        seen.add((source, data_parent))
        if depth:
            work -= len(source)
            if work < 0 or depth > _MAX_EVAL_NESTING + 2:
                capped.append(source)
                return None
        source = expand_ansi_c_quotes(source)
        # Bodies are read on their own below: left in place, a quote in one hides what follows.
        heredocs = _heredocs(source)
        shell = _without_bodies(source, heredocs)
        if not depth:
            inert = _runs_nothing(source)
        for unit, start, end in heredocs:
            body = source[start:end]
            words = _words(unit)
            if _INTERPRETER_RE.match(_program(words)):
                printed_runs = not inert and (depth > 0 or not _output_stays(shell, next(_split(unit))[0]))
                # Given a script file, the body is that script's input, which it may run line by line.
                fed = _runs_a_program_file(words)
                if found := check_code(body, not inert or fed, printed_runs):
                    return found
                continue
            if _heredoc_is_data(unit, body, inert, data_parent):
                continue
            if _program(words) == "cat" and _CODE_TARGET_RE.search(unit):
                # A source file: its lines are matched as they stand, not split as shell, unless the
                # script also has a shell that could run it as one.
                runs_as_shell = body.startswith("#!") or _has_shell(shell)
                for line in body.splitlines():
                    if pattern := _matches(line, every):
                        return pattern, line.strip()
                if found := check_code(body, False, not inert):
                    return found
                if not runs_as_shell:
                    continue
            for text in (body, *body.splitlines()):
                if found := walk(text, depth + 1, eval_depth, False):
                    return found
        for piece, _piped, subs in _split(shell):
            data = (inert and _quoted_is_data(piece)) or (
                not depth and _is_search(piece) and _output_stays(shell, piece))
            if data:
                found = check(piece, other_globs) or check(_unquoted(piece), command_globs)
            else:
                found = check(piece, every)
                words = _words(piece)
                # A program that runs a language of its own quotes commands twice over
                # (``do script "..."``, sqlite ``.once``): read those with every quote gone too.
                if not found and (_RUNS_TEXT_RE.search(piece)
                                  or _INTERPRETER_RE.match(_program(words)) and _SPAWNS_RE.search(piece)):
                    found = check(piece.replace('"', "").replace("'", ""), every)
            if found:
                return found
            for sub in subs:
                # A substitution's cat heredoc is only data when what receives it is.
                if found := walk(sub, depth + 1, eval_depth, data):
                    return found
        for payload, payload_depth in _nested_payloads(shell, eval_depth, capped):
            if payload != source and (found := walk(payload, depth + 1, payload_depth, False)):
                return found
        for start, _end, word in _iter_shell_command_word_spans(shell):
            if os.path.basename(_deobfuscate_shell_word_for_detection(word)) == "env":
                tokens = _shell_segment_tokens(_shell_command_segment(shell, start), 0)
                payload = tokens and _env_split_payload(tokens, unresolved=True, capped=capped)
                if isinstance(payload, str) and payload:
                    if found := walk(payload, depth + 1, eval_depth, False):
                        return found
        return None

    if found := walk(command, 0, 0, False):
        return found
    if whole:
        for variant in _command_detection_variants(command, floors=True, capped=capped):
            if pattern := _matches(variant, whole):
                return pattern, variant.strip()
    return None
