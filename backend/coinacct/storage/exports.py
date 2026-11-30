"""Type-aware CSV exports (architecture §2 and §6; THREAT_MODEL T-702, T-403, T-401).

`render` turns typed rows into CSV text. Each column has a kind, and every cell is checked
against it: a number column holds an exact `Decimal` or `int`, written as a plain number, so a
negative gain stays `-12.34`; a date column holds a `date`, written as `YYYY-MM-DD`; a text
column holds a `str`, and one that a spreadsheet could read as a formula is neutralised with a
leading `'` (the OWASP convention). That is a value whose first character is `= + - @`, a tab or
a CR, or whose first character after leading whitespace, invisible format characters (Unicode
category Cf: zero-width, bidi controls, the soft hyphen) and `"` is one of `= + - @`, or a compatibility
form of one (full-width U+FF1D, small U+FE62 and the like, which NFKC maps to them; a form that maps
to several characters counts by its first). The same check runs on each piece of the text after a
`;`, a tab, a CR or an LF, with the `'` put after the separator: a spreadsheet that splits on its
locale's list separator, or on tabs or lines, without honouring quotes in mid-field (a row that
starts with a number does that) could otherwise start a new cell there, even one written `""=`, which
reads as an empty quoted part and then a formula (T-702). Every text cell, the
header's included, is also quoted, with `"` doubled (RFC 4180); numbers and dates are never quoted,
so they are read as numbers and dates everywhere. `render` returns a `Rendered`, which can't be changed and is
the only thing `write_export` takes, so nothing reaches a file without these checks. Newlines inside text are
kept inside the quotes: a spreadsheet reads them as one cell. Lines end with CRLF (RFC 4180), the
last one included.

`write_export` writes that text to `<data>/exports/<name>`, and nowhere else. The data directory is
opened without following a link and must be the one verified at start (its device and inode, T-405);
`tmp/` and `exports/` are opened relative to it, never through a link, and checked on the descriptor.
The text is UTF-8 without a BOM: the file is read back by tools and diffed, and a BOM only helps Excel
guess the encoding, which plain ASCII reports don't need (a browser download can add one later if needed).
The file is written in `<data>/tmp` (0600, never through a link, on the verified device),
fsynced, then hard-linked into `exports/`, whose entry in `<data>` is synced on every write.
A link never replaces an existing name, so an export
is never overwritten: the caller picks a new name. A crash leaves at most a temp file, which
start-up clears; any other failure removes what it made, the linked export included, and only that
(the export is known by the temp file's identity, from the descriptor that wrote it); if that can't
be done, the error says a file may be left under the name. A file this same user swaps in at the name
between that check and the unlink would be removed: the directory is private to the user (#365). On
a filesystem without hard links (FAT, exFAT), the name is first claimed with an empty file
(`O_EXCL`), and the complete temp file is renamed over it: an export is never overwritten or seen
part-written, but the name holds an empty file until the rename, a crash between the two steps can
leave it there, and a file this same user swaps in at the name just before the rename is replaced
(#365).
Storage never reads the clock, so the caller names the file. Once shutdown has begun the caller's
`stopping` says so, and the write is refused (ADR 0045): before anything is staged in `<data>/tmp`,
which shutdown clears, and again before the staged file is moved in, which then removes it.

`render_json` makes a JSON export (the audit trail's, ADR 0045 §2), which T-702's escaping doesn't apply
to: a spreadsheet doesn't open it as cells. It is ASCII, indented and ends with a newline, and refuses
anything JSON can't hold exactly (a float's NaN, a value that isn't JSON). `join` puts several
rendered CSV parts in one file (a report's rows, then its envelope), each with its own header, a blank
line between them.

Errors are `ExportError`, with fixed messages: they name a row's index and a column, never a
cell's value or a path (T-403).
"""

from __future__ import annotations

import enum
import errno
import json
import os
import re
import secrets
import stat
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Final

from coinacct.storage.datadir import DataDir

TMP: Final = "tmp"
EXPORTS: Final = "exports"
NAME: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}\.(?:csv|json)")
FORMULA_START: Final = frozenset("=+-@\t\r")
# Where a spreadsheet that splits on its locale's list separator, on tabs or on lines could start a
# new cell inside a text value: each piece after one of these is checked like the value's start.
_SEPARATOR: Final = re.compile(r"([;\t\r\n])")
# Also skipped before the formula check: U+034F (format-like, but category Mn, not Cf), and `"`, since a
# piece after a separator that starts `""=` is read as an empty quoted part followed by a formula.
_SKIPPED: Final = frozenset('\u034f"')
# At most this many digits before the point, and this many after: no report needs more, and a
# Decimal such as 1E+999999 would otherwise render as a million digits.
MAX_DIGITS: Final = 40


class ExportError(Exception):
    """An export was refused or couldn't be written. The message never holds a cell or a path."""


class Kind(enum.Enum):
    TEXT = "text"
    INTEGER = "integer"
    DECIMAL = "decimal"  # USD and BTC amounts: an exact Decimal, never a float
    DATE = "date"


@dataclass(frozen=True, slots=True)
class Column:
    name: str
    kind: Kind
    optional: bool = False  # None is an empty, unquoted field (a gift's loss basis, a part's proceeds)


class _Refused(Exception):
    pass


_RENDER: Final = object()  # only `render` makes a `Rendered`


class Rendered:
    """An export's text, as `render` made it: the only thing `write_export` writes, so every file
    under `exports/` went through the type checks and the neutralising (T-702)."""

    __slots__ = ("_text",)
    _text: str

    def __init__(self, text: str, token: object) -> None:
        if token is not _RENDER:
            raise ExportError("an export's text comes only from render")
        object.__setattr__(self, "_text", text)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("a rendered export can't be changed")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("a rendered export can't be changed")

    @property
    def text(self) -> str:  # read-only: no edit after render skips the checks
        return self._text


def _skip_leading(text: str) -> str:
    """`text` without the characters a spreadsheet may skip before it looks for a formula: whitespace,
    invisible format characters (Unicode category Cf: zero-width, bidi controls, soft hyphen and the
    like) and `"`."""
    i = 0
    while i < len(text) and (
        text[i].isspace() or unicodedata.category(text[i]) == "Cf" or text[i] in _SKIPPED
    ):
        i += 1
    return text[i:]


def _formula_start(piece: str) -> bool:
    first = _skip_leading(piece)[:1]
    return piece[:1] in FORMULA_START or unicodedata.normalize("NFKC", first)[:1] in FORMULA_START


def neutralise(text: str) -> str:
    """`text`, with a `'` put before its start, and before each piece after a `;`, tab, CR or LF,
    wherever a spreadsheet could read that piece as a formula (T-702)."""
    parts = _SEPARATOR.split(text)  # pieces at even indexes, the separators between them at odd
    for i in range(0, len(parts), 2):
        if (parts[i] and _formula_start(parts[i])) or (i == 0 and _formula_start(text)):
            parts[i] = "'" + parts[i]
    return "".join(parts)


def _quoted(text: str) -> str:
    return '"' + text.replace('"', '""') + '"'


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise _Refused("a text column takes a str")
    if "\x00" in value:
        raise _Refused("text can't contain NUL")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _Refused("text must be valid Unicode (no lone surrogates)") from None
    return neutralise(value)


def _cell(kind: Kind, value: object) -> str:
    if kind is Kind.TEXT:
        return _quoted(_text(value))
    if kind is Kind.INTEGER:
        if type(value) is not int:  # a bool is an int subclass: refused
            raise _Refused("an integer column takes an int")
        if abs(value) >= 10**MAX_DIGITS:
            raise _Refused("the number is too large")
        return str(value)
    if kind is Kind.DECIMAL:
        if type(value) is not Decimal:
            raise _Refused("a decimal column takes a Decimal")
        if not value.is_finite():
            raise _Refused("the number isn't finite")
        exponent = value.as_tuple().exponent  # an int, since the value is finite
        if not isinstance(exponent, int) or value.adjusted() >= MAX_DIGITS or exponent < -MAX_DIGITS:
            raise _Refused("the number is too large or too precise")
        return format(value.copy_abs() if value.is_zero() else value, "f")  # never an exponent
    if type(value) is not date:  # a datetime is a date subclass: refused
        raise _Refused("a date column takes a date")
    return value.isoformat()


def render(columns: Sequence[Column], rows: Iterable[Sequence[object]]) -> Rendered:
    """CSV text: a header of the columns' names, then one line per row, each cell checked
    against its column's kind. Rows are numbered from 0 in errors."""
    if not columns:
        raise ExportError("an export needs at least one column")
    header = []
    for j, column in enumerate(columns):
        if not isinstance(column, Column) or not isinstance(column.kind, Kind) or not column.name:
            raise ExportError(f"column {j}: not a named Column with a Kind")
        try:
            header.append(_quoted(_text(column.name)))
        except _Refused as e:
            raise ExportError(f"column {j}'s name: {e}") from None
    lines = [",".join(header)]
    for i, row in enumerate(rows):
        if (
            not isinstance(row, Sequence)
            or isinstance(row, (str, bytes, bytearray))
            or len(row) != len(columns)
        ):
            raise ExportError(f"row {i}: needs exactly {len(columns)} cells")
        cells = []
        for j, (column, value) in enumerate(zip(columns, row, strict=True)):
            if value is None and column.optional is True:
                cells.append("")
                continue
            try:
                cells.append(_cell(column.kind, value))
            except _Refused as e:
                raise ExportError(f"row {i}, column {j} ({columns[j].name}): {e}") from None
        lines.append(",".join(cells))
    return Rendered("\r\n".join(lines) + "\r\n", _RENDER)


def _open_root(data_dir: DataDir) -> int:
    """A descriptor for the data directory itself, checked to be the one verified at start (its device
    and inode, T-401, T-405): the subdirectories are opened relative to it, never by path."""
    try:
        fd = os.open(data_dir.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        raise ExportError(_ROOT_REFUSED if e.errno in _NOT_A_DIR else _UNWRITTEN) from None
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise ExportError(_UNWRITTEN) from None
    if (st.st_dev, st.st_ino) != (data_dir.device, data_dir.inode):
        os.close(fd)
        raise ExportError(_ROOT_REFUSED)
    return fd


def _ensure_exports(root_fd: int) -> None:
    """Make `exports/` (0700) if it isn't there, and sync its entry in `<data>` on every write, not
    only after a `mkdir` here: start-up makes `exports/` without a sync, so the first export after
    it would otherwise rest on an unsynced entry. `_open_dir` then checks whatever is there."""
    try:
        os.mkdir(EXPORTS, 0o700, dir_fd=root_fd)
    except FileExistsError:
        pass
    except OSError as e:
        raise _dir_error(e) from None
    try:
        os.fsync(root_fd)  # the entry in <data>: unsynced, a crash could lose it and the export
    except OSError:
        raise ExportError(_UNWRITTEN) from None


def _open_dir(name: str, root_fd: int, device: int) -> int:
    """A descriptor for `<data>/<name>`: a real, private directory of this user's on the verified
    device, never through a link."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
    except OSError as e:
        raise _dir_error(e) from None
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise ExportError(_UNWRITTEN) from None
    if not stat.S_ISDIR(st.st_mode) or st.st_dev != device or st.st_uid != os.getuid() or st.st_mode & 0o077:
        os.close(fd)
        raise ExportError(_DIR_REFUSED)
    return fd


_ROOT_REFUSED: Final = (
    "the data directory isn't the one checked at start (is the volume still mounted?); "
    "restart the app (T-405)"
)
_DIR_REFUSED: Final = (
    "the exports and tmp directories must be your own private directories on the data volume, "
    "not links or mounts (T-401)"
)
# What a link or a non-directory at the path gives: anything else (read-only, full, failing) isn't.
_NOT_A_DIR: Final = frozenset({errno.ELOOP, errno.ENOTDIR, errno.ENOENT, errno.EXDEV})


def _dir_error(e: OSError) -> ExportError:
    return ExportError(_DIR_REFUSED if e.errno in _NOT_A_DIR else _UNWRITTEN)


def render_json(value: object) -> Rendered:
    """A JSON export of `value` (dicts, lists, strings, ints, bools and None only): ASCII, indented, in
    the order given, ending with a newline."""
    try:
        text = json.dumps(_plain(value), ensure_ascii=True, indent=2, allow_nan=False)
    except (TypeError, ValueError):
        raise ExportError(
            "a JSON export holds only dicts with text keys, lists, text, ints, bools and None"
        ) from None
    return Rendered(text + "\n", _RENDER)


def _plain(value: object) -> object:
    """`value`, checked to hold only what JSON writes one way: no float (architecture §2), no tuple."""
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return {k: _plain(v) for k, v in value.items()}
    raise TypeError(type(value).__name__)


def join(*parts: Rendered) -> Rendered:
    """Rendered CSV parts as one export, a blank line between each."""
    if not parts or not all(isinstance(p, Rendered) for p in parts):
        raise ExportError("an export's text comes only from render")
    return Rendered("\r\n".join(p.text for p in parts), _RENDER)


STOPPING: Final = "the app is shutting down, so the export wasn't written"


def write_export(data_dir: DataDir, name: str, export: Rendered, *, stopping: Callable[[], bool]) -> Path:
    """Write `export` (`render`'s, `render_json`'s or `join`'s output) to `<data>/exports/<name>`
    atomically, never over an existing file; refused once `stopping()` is true (shutdown has begun)."""
    if not isinstance(export, Rendered):
        raise ExportError("an export's text comes only from render")
    if not isinstance(name, str) or not NAME.fullmatch(name) or ".." in name:
        raise ExportError(
            "an export's name must be 5-104 characters of a-z, 0-9, '.', '_' or '-', start with a "
            "letter or digit, end in .csv or .json, and contain no '..'"
        )
    data = export.text.encode("utf-8")  # render refused lone surrogates
    if stopping():  # nothing is staged in <data>/tmp once shutdown, which clears it, has begun
        raise ExportError(STOPPING)
    root_fd = _open_root(data_dir)
    try:
        _ensure_exports(root_fd)
        tmp_fd = _open_dir(TMP, root_fd, data_dir.device)
        temp = f"export-{secrets.token_hex(8)}.tmp"
        created = False
        try:
            exports_fd = _open_dir(EXPORTS, root_fd, data_dir.device)
            try:
                made = _write_temp(tmp_fd, temp, data, data_dir.device)
                created = True
                if stopping():  # shutdown began while it was written: the temp file is removed below
                    raise ExportError(STOPPING)
                _place(tmp_fd, temp, exports_fd, name, made)
            finally:
                os.close(exports_fd)
        finally:
            if created:  # never a file this call didn't make
                _unlink_temp(temp, tmp_fd)
            os.close(tmp_fd)
    finally:
        os.close(root_fd)
    return data_dir.root / EXPORTS / name


_NO_HARD_LINKS: Final = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.ENOSYS})
_EXISTS: Final = "an export with this name already exists; choose another name"
_UNWRITTEN: Final = "the export couldn't be written (is the data volume full or read-only?)"
_LEFT: Final = (
    "the export couldn't be written, and an incomplete or unsynced file may be left under this name"
    " in the exports folder; delete it before trying again"
)


def _write_temp(tmp_fd: int, temp: str, data: bytes, device: int) -> tuple[int, int]:
    """The export's bytes in a new 0600 file in `<data>/tmp`, never through a link, on the verified
    device, fsynced; its identity, from the descriptor that wrote it. The temp name is random: an
    EEXIST here isn't the export's name."""
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=tmp_fd)
    except OSError:
        raise ExportError(_UNWRITTEN) from None
    try:
        with os.fdopen(fd, "wb") as f:
            st = os.fstat(fd)
            if st.st_dev != device:
                raise ExportError(_DIR_REFUSED)
            f.write(data)
            f.flush()
            os.fsync(fd)
    except OSError:
        _unlink_temp(temp, tmp_fd)
        raise ExportError(_UNWRITTEN) from None
    except ExportError:
        _unlink_temp(temp, tmp_fd)
        raise
    return (st.st_dev, st.st_ino)


def _unlink_temp(temp: str, tmp_fd: int) -> None:
    try:
        os.unlink(temp, dir_fd=tmp_fd)
    except OSError:
        pass  # left in <data>/tmp, which start-up and shutdown clear


def _place(tmp_fd: int, temp: str, exports_fd: int, name: str, made: tuple[int, int]) -> None:
    """Put the complete temp file at `exports/<name>`, never over an existing file. If anything fails
    once it is there (the directory's sync), it is removed, if it is still this call's file (`made`: a
    link or a rename keeps the inode): a failure leaves no export, or says one may be left."""
    placed: tuple[int, int] | None = None
    try:
        try:
            os.link(temp, name, src_dir_fd=tmp_fd, dst_dir_fd=exports_fd, follow_symlinks=False)
        except FileExistsError:
            raise ExportError(_EXISTS) from None
        except OSError as e:
            if e.errno not in _NO_HARD_LINKS:
                raise
            _claim_and_rename(tmp_fd, temp, exports_fd, name)
        placed = made
        os.fsync(exports_fd)
    except OSError:
        if placed is not None and not _remove_if(name, exports_fd, placed):
            raise ExportError(_LEFT) from None
        raise ExportError(_UNWRITTEN) from None


def _claim_and_rename(tmp_fd: int, temp: str, exports_fd: int, name: str) -> None:
    """Without hard links: claim `name` with an empty file of our own (`O_EXCL`), then rename the
    complete temp file over it, if the name still holds our claim. A file swapped in by this same user
    between that check and the rename would be replaced: the directory is the user's own and private
    (`_open_dir`), so only the user can do that."""
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=exports_fd)
    except FileExistsError:
        raise ExportError(_EXISTS) from None
    try:  # from here on, a failure that can't be cleaned up says the empty claim may be left
        try:
            st = os.fstat(fd)
        finally:
            os.close(fd)
        claim = (st.st_dev, st.st_ino)
        current = _identity(name, exports_fd)
    except OSError:
        raise ExportError(_LEFT) from None
    if current != claim:
        raise ExportError(_EXISTS)
    try:
        os.rename(temp, name, src_dir_fd=tmp_fd, dst_dir_fd=exports_fd)
    except OSError:
        if not _remove_if(name, exports_fd, claim):
            raise ExportError(_LEFT) from None
        raise


def _identity(name: str, dir_fd: int) -> tuple[int, int] | None:
    """The file at `name`'s identity, or None if nothing is there. Any other error is raised: an
    unreadable name is never taken for an absent one."""
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino)


def _remove_if(name: str, exports_fd: int, identity: tuple[int, int]) -> bool:
    """Remove `exports/<name>` only if it is still the file this call made. False if this call's file
    is still there: the caller must say so, since the user may need to delete it."""
    try:
        if _identity(name, exports_fd) != identity:
            return True  # gone, or someone else's: never removed
        os.unlink(name, dir_fd=exports_fd)
        os.fsync(exports_fd)  # unsynced, a crash could bring the name back
    except OSError:
        return False
    return True
