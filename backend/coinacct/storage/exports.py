"""Type-aware CSV exports (architecture §2 and §6; THREAT_MODEL T-702, T-403, T-401).

`render` turns typed rows into CSV text. Each column has a kind, and every cell is checked
against it: a number column holds an exact `Decimal` or `int`, written as a plain number, so a
negative gain stays `-12.34`; a date column holds a `date`, written as `YYYY-MM-DD`; a text
column holds a `str`, and one that a spreadsheet could read as a formula is neutralised with a
leading `'` (the OWASP convention). That is a value whose first character is `= + - @`, a tab or
a CR, or whose first character after leading whitespace (including zero-width characters) is
one of `= + - @`, or a compatibility form of one (full-width U+FF1D, small U+FE62 and the like, which
NFKC maps to them; a form that maps to several characters counts by its first). Every text cell,
the header's included, is quoted, with `"` doubled (RFC 4180), so a `;` or a tab inside it can't
start a new cell in a spreadsheet that splits on its locale's list separator (T-702); numbers and
dates are never quoted, so they are read as numbers and dates everywhere. Newlines inside text are
kept inside the quotes: a spreadsheet reads them as one cell. Lines end with CRLF (RFC 4180), the
last one included.

`write_export` writes that text to `<data>/exports/<name>`, and nowhere else. The text is UTF-8
without a BOM: the file is read back by tools and diffed, and a BOM only helps Excel guess the
encoding, which plain ASCII reports don't need (a browser download can add one later if needed).
The file is written in `<data>/tmp` (0600, never through a link, on the verified device),
fsynced, then hard-linked into `exports/`. A link never replaces an existing name, so an export
is never overwritten: the caller picks a new name. A crash leaves at most a temp file, which
start-up clears; any other failure removes what it made, the linked export included. On a
filesystem without hard links (FAT, exFAT), the name is first claimed with an empty file
(`O_EXCL`), and the complete temp file is renamed over it: an export is still never overwritten or
seen part-written, but a crash between the two steps can leave an empty file under its name.
Storage never reads the clock, so the caller names the file.

Errors are `ExportError`, with fixed messages: they name a row's index and a column, never a
cell's value or a path (T-403).
"""

from __future__ import annotations

import enum
import errno
import os
import re
import secrets
import stat
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Final

from coinacct.storage.datadir import DataDir, DataDirError, ensure_private_subdir

EXPORTS: Final = "exports"
NAME: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}\.csv")
FORMULA_START: Final = frozenset("=+-@\t\r")
# Leading characters a spreadsheet may skip before it looks for a formula.
_LEADING: Final = re.compile(
    r"^[\s\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]*"
)  # also bidi controls
# Numbers wider than this are refused: no report needs them, and a Decimal such as 1E+999999
# would otherwise render as a million digits.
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


class _Refused(Exception):
    pass


def neutralise(text: str) -> str:
    """`text`, with a leading `'` if a spreadsheet could read it as a formula (T-702)."""
    first = _LEADING.sub("", text, count=1)[:1]
    if text[:1] in FORMULA_START or unicodedata.normalize("NFKC", first)[:1] in FORMULA_START:
        return "'" + text
    return text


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


def render(columns: Sequence[Column], rows: Iterable[Sequence[object]]) -> str:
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
            try:
                cells.append(_cell(column.kind, value))
            except _Refused as e:
                raise ExportError(f"row {i}, column {j} ({columns[j].name}): {e}") from None
        lines.append(",".join(cells))
    return "\r\n".join(lines) + "\r\n"


def _open_dir(path: Path, device: int) -> int:
    """A descriptor for a real, private directory of this user's on the verified device."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise ExportError(_DIR_REFUSED) from None
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_dev != device or st.st_uid != os.getuid() or st.st_mode & 0o077:
        os.close(fd)
        raise ExportError(_DIR_REFUSED)
    return fd


_DIR_REFUSED: Final = (
    "the exports and tmp directories must be your own private directories on the data volume, "
    "not links or mounts (T-401)"
)


def write_export(data_dir: DataDir, name: str, text: str) -> Path:
    """Write `text` to `<data>/exports/<name>` atomically, never over an existing file."""
    if not isinstance(name, str) or not NAME.fullmatch(name) or ".." in name:
        raise ExportError(
            "an export's name must be 5-104 characters of a-z, 0-9, '.', '_' or '-', start with a "
            "letter or digit, end in .csv, and contain no '..'"
        )
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        raise ExportError("the export's text must be valid Unicode") from None
    try:
        ensure_private_subdir(data_dir.root / EXPORTS, data_dir.device)
    except (DataDirError, OSError):
        raise ExportError(_DIR_REFUSED) from None
    tmp_fd = _open_dir(data_dir.tmp, data_dir.device)
    temp = f"export-{secrets.token_hex(8)}.tmp"
    try:
        exports_fd = _open_dir(data_dir.root / EXPORTS, data_dir.device)
        try:
            _write_and_link(tmp_fd, temp, exports_fd, name, data, data_dir.device)
        finally:
            os.close(exports_fd)
    finally:
        try:
            os.unlink(temp, dir_fd=tmp_fd)
        except FileNotFoundError:
            pass  # never created
        except OSError:
            pass  # left in <data>/tmp, which start-up and shutdown clear
        os.close(tmp_fd)
    return data_dir.root / EXPORTS / name


_NO_HARD_LINKS: Final = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.ENOSYS})
_EXISTS: Final = "an export with this name already exists; choose another name"
_UNWRITTEN: Final = "the export couldn't be written (is the data volume full or read-only?)"


def _write_and_link(tmp_fd: int, temp: str, exports_fd: int, name: str, data: bytes, device: int) -> None:  # noqa: PLR0913, PLR0917 - two directories, two names, the bytes and the device
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=tmp_fd)
        with os.fdopen(fd, "wb") as f:
            if os.fstat(fd).st_dev != device:
                raise ExportError(_DIR_REFUSED)
            f.write(data)
            f.flush()
            os.fsync(fd)
    except OSError:  # the temp name is random: an EEXIST here isn't the export's name
        raise ExportError(_UNWRITTEN) from None
    placed = False
    try:
        try:
            os.link(temp, name, src_dir_fd=tmp_fd, dst_dir_fd=exports_fd, follow_symlinks=False)
        except FileExistsError:
            raise ExportError(_EXISTS) from None
        except OSError as e:
            if e.errno not in _NO_HARD_LINKS:
                raise
            _claim_and_rename(tmp_fd, temp, exports_fd, name)
        placed = True
        os.fsync(exports_fd)
    except OSError:
        if placed:  # the export is in place, but its directory entry may not be durable: remove it
            _remove(name, exports_fd)
        raise ExportError(_UNWRITTEN) from None


def _claim_and_rename(tmp_fd: int, temp: str, exports_fd: int, name: str) -> None:
    """Without hard links: claim `name` with an empty file of our own, then rename the complete temp
    file over it. Neither step can replace a file someone else put there."""
    try:
        os.close(
            os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=exports_fd)
        )
    except FileExistsError:
        raise ExportError(_EXISTS) from None
    try:
        os.rename(temp, name, src_dir_fd=tmp_fd, dst_dir_fd=exports_fd)
    except OSError:
        _remove(name, exports_fd)
        raise


def _remove(name: str, exports_fd: int) -> None:
    try:
        os.unlink(name, dir_fd=exports_fd)
    except OSError:
        pass  # nothing more can be done; the caller reports the failure
