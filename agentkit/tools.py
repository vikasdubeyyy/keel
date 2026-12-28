"""Built-in read-only tools and the ToolResult type.

Tools here never raise and never check policy: by the time a tool runs, the permission gate has
already approved the call. Every failure becomes a ToolResult with is_error=True.
"""

from __future__ import annotations

import codecs
import heapq
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from agentkit.output import capture

REPLACEMENT = "�"
REPLACEMENT_BYTES = REPLACEMENT.encode("utf-8")


@dataclass
class ToolResult:
    text: str
    is_error: bool = False
    note: str = ""  # written for the LLM: how to continue, what was cut


def error(msg: str) -> ToolResult:
    return ToolResult(text=msg, is_error=True)


@dataclass
class Tool:
    name: str
    fn: Callable[..., ToolResult]
    description: str
    parameters: dict[str, Any] = field(default_factory=dict)  # JSON schema, type "object"
    # What the tool touches, declared so the gate can decide. None = undeclared = always denied.
    access: str | None = None  # "read" | "list" | "write" | "command"
    path_arg: str = "path"     # argument holding the path (read/list/write tools)
    command_arg: str = "argv"  # argument holding the argv list (command tools)
    needs_redact: bool = False  # True: the kernel also passes `redact`, for tools that select text


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _decode_chunk(raw: bytes, at_eof: bool) -> tuple[str, int]:
    """Decode AFTER truncating. Returns (text, bytes held back as an incomplete last character).

    At end of file nothing is held back: a trailing partial character is invalid data.
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    text = decoder.decode(raw, final=at_eof)
    return text, len(decoder.getstate()[0])


def read_file(path: str, offset: int = 0, max_bytes: int = 20000) -> ToolResult:
    if not _is_int(offset) or offset < 0:
        return error("offset must be a non-negative integer")
    if not _is_int(max_bytes) or max_bytes <= 0:
        return error("max_bytes must be a positive integer")
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        return error("file not found")
    except IsADirectoryError:
        return error("path is a directory; use list_dir")
    except PermissionError:
        # Windows reports opening a directory as PermissionError; classify after the fact.
        if os.path.isdir(path):
            return error("path is a directory; use list_dir")
        return error("permission denied by the operating system")
    except OSError as e:
        return error(f"cannot open file ({type(e).__name__})")

    try:
        with f:
            size = os.fstat(f.fileno()).st_size
            if size == 0 and offset == 0:
                return ToolResult(text="", note="file is empty")
            if offset >= size:
                return error(f"offset {offset} is past end of file ({size} bytes)")
            f.seek(offset)
            raw = f.read(max_bytes)
            text, held = _decode_chunk(raw, at_eof=offset + len(raw) >= size)
            if text == "" and held:
                # Page smaller than one character: read at most 3 more bytes (a UTF-8
                # character is at most 4) so paging always makes progress without corruption.
                raw += f.read(3)
                text, held = _decode_chunk(raw, at_eof=offset + len(raw) >= size)
    except OSError as e:
        return error(f"cannot read file ({type(e).__name__})")

    if b"\x00" in raw:
        return error("binary file (contains NUL bytes); content not shown")

    end = offset + len(raw) - held

    notes = []
    replaced = text.count(REPLACEMENT) - raw[: len(raw) - held].count(REPLACEMENT_BYTES)
    if replaced > 0:
        notes.append(f"{replaced} invalid UTF-8 byte sequence(s) replaced with U+FFFD")
    if end < size:
        notes.append(f"showing bytes {offset}-{end} of {size}; call read_file with offset={end} for more")
    return ToolResult(text=text, note="; ".join(notes))


def _describe(entry: os.DirEntry) -> str:
    try:
        is_junction = getattr(entry, "is_junction", lambda: False)()
        if entry.is_symlink() or is_junction:
            return f"{entry.name} [symlink]"
        if entry.is_dir(follow_symlinks=False):
            return f"{entry.name}/"
        return f"{entry.name} ({entry.stat(follow_symlinks=False).st_size} bytes)"
    except OSError:
        return f"{entry.name} (unreadable)"


def _label(entry: os.DirEntry, mark: Callable[[str], bool] | None) -> str:
    line = _describe(entry)
    try:
        protected = mark is not None and mark(entry.path)
    except Exception:  # noqa: BLE001 - a failing marker must not hide the label: fail closed
        protected = True
    return f"{line} [protected]" if protected else line


def list_dir(path: str, max_entries: int = 200,
             mark: Callable[[str], bool] | None = None) -> ToolResult:
    """mark(child_path) -> True labels the entry [protected]. Injected by the kernel, never by
    the model (it is not in the schema). Labelling only: enforcement is the gate's job."""
    if not _is_int(max_entries) or max_entries <= 0:
        return error("max_entries must be a positive integer")
    try:
        it = os.scandir(path)
    except FileNotFoundError:
        return error("directory not found")
    except NotADirectoryError:
        return error("not a directory; use read_file")
    except PermissionError:
        return error("permission denied by the operating system")
    except OSError as e:
        return error(f"cannot list directory ({type(e).__name__})")

    total = 0

    def counted(entries):
        nonlocal total
        for e in entries:
            total += 1
            yield e

    try:
        with it:
            # Lazy scan + bounded heap: memory stays O(max_entries) however big the directory is.
            first = heapq.nsmallest(max_entries, counted(it), key=lambda e: e.name)
            lines = [_label(e, mark) for e in first]
    except OSError as e:
        return error(f"cannot list directory ({type(e).__name__})")

    if total == 0:
        return ToolResult(text="", note="directory is empty")
    note = ""
    if total > len(lines):
        note = f"first {len(lines)} of {total}, alphabetical; use a more specific path"
    return ToolResult(text="\n".join(lines), note=note)


SEARCH_MAX_MATCHES = 50
SEARCH_QUERY_MAX_CHARS = 200
SEARCH_LINE_CHARS = 200                 # shown per matching line, cut around the match
SEARCH_FILE_MAX_BYTES = 2 * 1024 * 1024  # larger files are skipped and counted, never half-searched
SEARCH_MAX_FILES = 50_000
SEARCH_TIMEOUT_S = 30.0                 # checked between files


def _query_problem(query: object) -> str | None:
    if not isinstance(query, str) or not query.strip():
        return "query must be a non-empty string"
    if len(query) > SEARCH_QUERY_MAX_CHARS:
        return f"query is longer than {SEARCH_QUERY_MAX_CHARS} characters"
    if any(c in query for c in "\r\n\x00"):
        return "query must be a single line of text"
    try:
        query.encode("utf-8")
    except UnicodeEncodeError:
        return "query is not valid text"
    return None


def _walk(top: str, blocked: Callable[[str], bool], skipped: dict[str, int]) -> Iterator[str]:
    """Regular files under top, alphabetically. A blocked folder is not entered; links are not followed."""
    if os.path.isfile(top):
        if blocked(top):
            skipped["protected"] += 1
        else:
            yield top
        return
    pending = [top]
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            skipped["unreadable"] += 1
            continue
        folders = []
        for e in entries:
            try:
                is_link = e.is_symlink() or getattr(e, "is_junction", lambda: False)()
                is_dir, is_file = e.is_dir(follow_symlinks=False), e.is_file(follow_symlinks=False)
            except OSError:
                skipped["unreadable"] += 1
                continue
            if is_link:
                skipped["link"] += 1
            elif blocked(e.path):
                skipped["protected"] += 1
            elif is_dir:
                folders.append(e.path)
            elif is_file:  # pipes, sockets and devices are ignored: opening one can hang
                yield e.path
        pending.extend(reversed(folders))


def _cut_around(line: str, at: int, length: int) -> str:
    start = max(0, min(at - (SEARCH_LINE_CHARS - length) // 2, len(line) - SEARCH_LINE_CHARS))
    end = start + max(SEARCH_LINE_CHARS, length)
    return ("..." if start else "") + line[start:end] + ("..." if end < len(line) else "")


def _search_file(raw: bytes, query: str, redact: Callable[[str], str]) -> list[str] | None:
    """Matching lines, already redacted. None: the file matches, but redaction changed its line count.

    The whole file is redacted BEFORE matching and cutting. So a cut cannot split a secret into a
    piece no pattern knows, and searching for a secret looks the same as searching for nothing.
    """
    text = redact(raw.decode("utf-8", errors="replace"))
    if query not in text:
        return []
    raw_lines, lines = raw.split(b"\n"), text.split("\n")
    if len(raw_lines) != len(lines):
        return None
    hits, offset = [], 0
    for number, (raw_line, line) in enumerate(zip(raw_lines, lines), 1):
        at = line.find(query)
        if at >= 0:
            hits.append(f"  {number} (offset {offset}): {_cut_around(line.rstrip(chr(13)), at, len(query))}")
        offset += len(raw_line) + 1
    return hits


def search_text(path: str, query: str, max_matches: int = SEARCH_MAX_MATCHES, *,
                mark: Callable[[str], bool], redact: Callable[[str], str]) -> ToolResult:
    """Find a literal text in one file or every file under a folder.

    mark(path) -> True means the model may not read it: the file is never opened. mark and redact
    are injected by the kernel, never by the model, and have no default: without them the call
    fails. Literal on purpose: a regex from the model can take exponential time.
    """
    problem = _query_problem(query)
    if problem:
        return error(problem)
    if not os.path.exists(path):
        return error("path not found")

    def blocked(p: str) -> bool:
        try:
            return mark(p) is not False
        except Exception:  # noqa: BLE001 - fail closed
            return True

    needle = query.encode("utf-8")
    skipped = dict.fromkeys(("protected", "link", "binary", "too large", "unreadable",
                             "with multi-line secrets"), 0)
    out: list[str] = []
    notes: list[str] = []
    matches = files = 0
    deadline = time.monotonic() + SEARCH_TIMEOUT_S
    for file in _walk(path, blocked, skipped):
        if files >= SEARCH_MAX_FILES or time.monotonic() > deadline:
            notes.append(f"incomplete: stopped after {files} file(s); search a more specific path")
            break
        files += 1
        try:
            with open(file, "rb") as f:
                raw = f.read(SEARCH_FILE_MAX_BYTES + 1)
        except OSError:
            skipped["unreadable"] += 1
            continue
        if len(raw) > SEARCH_FILE_MAX_BYTES:
            skipped["too large"] += 1
            continue
        if b"\x00" in raw:
            skipped["binary"] += 1
            continue
        if needle not in raw:
            continue  # cheap check first: only files that can match are redacted
        hits = _search_file(raw, query, redact)
        if hits is None:
            skipped["with multi-line secrets"] += 1
            continue
        if hits:
            room = max_matches - matches
            if room > 0:
                out.append(file)
                out.extend(hits[:room])
            matches += len(hits)
            if matches > max_matches:
                notes.append(f"stopped at {max_matches} matches; there are more: "
                             "use a longer query or a more specific path")
                break
    if not matches and not notes:
        notes.append(f"no match in {files} file(s)")
    left_out = ", ".join(f"{n} {why}" for why, n in skipped.items() if n)
    if left_out:
        notes.append(f"not searched: {left_out}")
    return ToolResult(text="\n".join(out), note="; ".join(notes))


def _atomic_write(path: str, data: bytes) -> None:
    """Write to a temp file in the same directory, then os.replace: readers never see half a file."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(parent, f".{os.path.basename(path)}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def write_file(path: str, content: str, max_bytes: int) -> ToolResult:
    """Create or replace a text file. The gate already approved the path (write scope)."""
    if "\x00" in content:
        return error("content contains NUL characters; only text files can be written")
    data = content.encode("utf-8")
    if len(data) > max_bytes:
        return error(f"content is {len(data)} bytes; the limit is {max_bytes}")
    if os.path.isdir(path):
        return error("path is a directory")
    try:
        _atomic_write(path, data)
    except OSError as e:
        return error(f"cannot write file ({type(e).__name__})")
    return ToolResult(text=f"wrote {len(data)} bytes")


def edit_file(path: str, old: str, new: str, max_bytes: int) -> ToolResult:
    """Replace exactly one occurrence of `old` with `new`."""
    if not old:
        return error("old must not be empty")
    try:
        with open(path, "rb") as f:
            raw = f.read(max_bytes + 1)
    except FileNotFoundError:
        return error("file not found")
    except (IsADirectoryError, PermissionError):
        return error("cannot open file for editing")
    except OSError as e:
        return error(f"cannot read file ({type(e).__name__})")
    if len(raw) > max_bytes:
        return error(f"file is larger than {max_bytes} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return error("file is not valid UTF-8 text")
    if "\x00" in text or "\x00" in new:
        return error("binary content cannot be edited")
    count = text.count(old)
    if count == 0:
        return error("old text not found; read the file and copy the exact text")
    if count > 1:
        return error(f"old text matches {count} times; include more surrounding text")
    data = text.replace(old, new, 1).encode("utf-8")
    if len(data) > max_bytes:
        return error(f"result would be {len(data)} bytes; the limit is {max_bytes}")
    try:
        _atomic_write(path, data)
    except OSError as e:
        return error(f"cannot write file ({type(e).__name__})")
    return ToolResult(text="replaced 1 occurrence")


@dataclass(frozen=True)
class CommandContext:
    """Injected by the kernel into command tools; never supplied by the model."""
    cwd: str
    env: dict[str, str]
    timeout_s: float
    max_bytes: int
    head_chars: int
    tail_chars: int
    output_dir: str | None
    redact: Callable[[str], str]


def _save_output(text: str, output_dir: str) -> str:
    os.makedirs(output_dir, exist_ok=True)
    path = os.path.join(output_dir, f"{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:8]}.txt")
    with open(path, "x", encoding="utf-8", newline="") as f:
        f.write(text)
    try:
        return os.path.relpath(path)
    except ValueError:  # different drive on Windows
        return path


def run_command(argv: list[str], ctx: CommandContext) -> ToolResult:
    """argv was already resolved and approved by the gate. Order: capture (capped) -> redact the
    whole capture -> save the redacted text -> cut head and tail for the model."""
    captured = capture(argv, ctx.cwd, ctx.env, ctx.timeout_s, ctx.max_bytes)
    if captured.error:
        return error(captured.error)
    text = ctx.redact(captured.data.decode("utf-8", errors="replace"))

    if captured.timed_out:
        status = f"timed out after {ctx.timeout_s:g}s; process tree killed"
    elif captured.overflowed:
        status = f"output exceeded {ctx.max_bytes} bytes; process tree killed"
    elif captured.exit_code is None:
        status = "process did not report an exit code"
    else:
        status = f"exit code: {captured.exit_code}"

    notes = []
    if len(text) > ctx.head_chars + ctx.tail_chars:
        omitted = len(text) - ctx.head_chars - ctx.tail_chars
        tail = text[-ctx.tail_chars:] if ctx.tail_chars else ""
        body = f"{text[:ctx.head_chars]}\n... [{omitted} chars omitted] ...\n{tail}"
        if ctx.output_dir:
            pointer = _save_output(text, ctx.output_dir)
            notes.append(f"full redacted output ({len(text)} chars) saved for human review: {pointer}")
        else:
            notes.append("full output not saved (no output directory)")
    else:
        body = text
    if captured.stream_left_open:
        notes.append("a child process kept the output stream open; reading stopped")
    is_error = captured.exit_code != 0
    return ToolResult(text=f"{status}\n{body}", is_error=is_error, note="; ".join(notes))


BUILTIN_TOOLS: dict[str, Tool] = {
    "read_file": Tool(
        name="read_file",
        fn=read_file,
        description="Read a UTF-8 text file. Large files are returned in pages; "
                    "the note tells you which offset to request next.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path."},
                "offset": {"type": "integer", "description": "Byte offset to start at (default 0)."},
            },
            "required": ["path"],
        },
        access="read",
    ),
    "list_dir": Tool(
        name="list_dir",
        fn=list_dir,
        description="List one directory (not recursive), alphabetically. "
                    "Directories end with '/', symlinks are marked and not followed.",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Directory path."}},
            "required": ["path"],
        },
        access="list",
    ),
}

# Opt-in, not part of BUILTIN_TOOLS: a profile adds it when its agent has to find code by itself.
SEARCH_TOOLS: dict[str, Tool] = {
    "search_text": Tool(
        name="search_text",
        fn=search_text,
        description="Find an exact, case-sensitive text (not a pattern) in one file or in every file "
                    "under a folder. Returns each file with its matching line numbers; pass a "
                    "line's offset to read_file to read from there.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File or folder; \".\" is the workspace root."},
                "query": {"type": "string", "description": "Exact text on one line, e.g. a name from "
                                                           "a stack trace or an error message."},
            },
            "required": ["path", "query"],
        },
        access="list",  # the start path is gated; the kernel's `mark` decides every file below it
        needs_redact=True,
    ),
}

WRITE_TOOLS: dict[str, Tool] = {
    "write_file": Tool(
        name="write_file",
        fn=write_file,
        description="Create or replace a text file with the given content. Only files in this "
                    "task's write scope can be written.",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
        access="write",
    ),
    "edit_file": Tool(
        name="edit_file",
        fn=edit_file,
        description="Replace one exact occurrence of `old` with `new` in a text file. `old` must "
                    "match exactly once; include surrounding lines to make it unique.",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}, "old": {"type": "string"},
                           "new": {"type": "string"}},
            "required": ["path", "old", "new"],
        },
        access="write",
    ),
}

COMMAND_TOOLS: dict[str, Tool] = {
    "run_command": Tool(
        name="run_command",
        fn=run_command,
        description="Run one allowed command in the workspace root. argv is a list of arguments, "
                    "never a shell string. Long output is cut to its start and end.",
        parameters={
            "type": "object",
            "properties": {"argv": {"type": "array", "description": "Command and arguments, e.g. "
                                    "[\"tool\", \"--flag\"]."}},
            "required": ["argv"],
        },
        access="command",
        command_arg="argv",
    ),
}
