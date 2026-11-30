"""Type-aware CSV exports (THREAT_MODEL T-702, T-403, T-401)."""

from __future__ import annotations

import csv
import errno
import io
import json
import os
import re
import secrets
import stat
from collections.abc import Iterable, Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from coinacct.storage import exports
from coinacct.storage.datadir import DataDir, open_data_dir
from coinacct.storage.exports import Column, ExportError, Kind, Rendered, join, render, render_json


def write_export(data_dir: DataDir, name: str, export: Rendered, *, stopping: bool = False) -> Path:
    """The write, before shutdown unless `stopping`."""
    return exports.write_export(data_dir, name, export, stopping=lambda: stopping)


SECRET = "zz-cell-9137"  # a marker that must never appear in an error message (T-403)
COLUMNS = (
    Column("Description", Kind.TEXT),
    Column("Count", Kind.INTEGER),
    Column("Gain", Kind.DECIMAL),
    Column("Sold", Kind.DATE),
)


@pytest.fixture
def dd(tmp_path: Path) -> DataDir:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    return open_data_dir(str(d))


def text_of(columns: Sequence[Column], rows: Iterable[Any]) -> str:
    return render(columns, rows).text  # rows of any shape, as the tests need


def doc(*lines: str) -> Rendered:
    """An export of one text column, `t`, with these lines."""
    return render([Column("t", Kind.TEXT)], [[line] for line in lines])


def body(*lines: str) -> bytes:
    return doc(*lines).text.encode("utf-8")


def parse(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text, newline="")))


def one_text(value: str) -> str:
    return parse(text_of([Column("t", Kind.TEXT)], [[value]]))[1][0]


# --- T-702: formula neutralising -------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "=1+1",
        "+1",
        "-1",
        "@SUM(A1)",
        "\tx",
        "\rx",
        '=HYPERLINK("http://example.invalid")',
        " =1+1",  # after leading whitespace
        "\u200b=1",  # after a zero-width space
        "\ufeff@x",
        "\uff1d1+1",  # full-width =
        "\uff0b1",  # full-width +
        "\uff0d1",  # full-width -
        "\uff20x",  # full-width @
        "\ufe621",  # small +
        "\u2a75x",  # NFKC maps it to "==": counted by its first character
        "\u200e=1",  # after a left-to-right mark
        "\u202e=1",  # after a right-to-left override
        "\u2066@x",  # after a bidi isolate
        "\u061c=1",  # after the Arabic letter mark (a bidi control)
        "\u00ad=1",  # after a soft hyphen
        "\u180e=1",  # after the Mongolian vowel separator
        "\u034f=1",  # after a combining grapheme joiner
        "\ufff9=1",  # after an interlinear annotation anchor
    ],
)
def test_a_text_cell_a_spreadsheet_could_run_is_neutralised_t702(value: str) -> None:
    assert one_text(value) == "'" + value


@pytest.mark.parametrize("value", ["label", "a=b", "1-2", "x@y", "", " plain", "'=already"])
def test_ordinary_text_is_written_unchanged_t702(value: str) -> None:
    assert one_text(value) == value


@pytest.mark.parametrize(
    ("value", "written"),
    [
        ("x;=1+1", "x;'=1+1"),
        ("x\t=1+1", "x\t'=1+1"),
        ("x;@SUM(A1)", "x;'@SUM(A1)"),
        ("a\n-1", "a\n'-1"),
        ("a\r\n+1", "a\r\n'+1"),
        ("a; =1", "a;' =1"),  # after leading whitespace
        ("a;\u200b=1", "a;'\u200b=1"),  # after an invisible character
        ("a;\uff1d1", "a;'\uff1d1"),  # a full-width =
        ("=1;=2", "'=1;'=2"),
        ("\n\t =1", "'\n\t' =1"),  # the start and the piece after the tab
        ("a;b\tc\nd", "a;b\tc\nd"),  # nothing to neutralise
        ("1;2-3", "1;2-3"),
        ('a;"=1+1;b', "a;'\"=1+1;b"),  # `""=1+1` after a split is an empty quoted part, then a formula
        ('a;" =1', "a;'\" =1"),
        ('a\t""@x', 'a\t\'""@x'),
        ('"=1', "'\"=1"),
        ('a;"b"', 'a;"b"'),  # a quote before ordinary text: unchanged
    ],
)
def test_each_piece_after_a_separator_is_neutralised_t702(value: str, written: str) -> None:
    # A spreadsheet that splits on its locale's list separator (`;`), on tabs or on lines, without
    # honouring quotes in mid-field, must not find a new cell starting with a formula.
    assert one_text(value) == written


def test_a_row_split_on_separators_has_no_formula_cell_t702() -> None:
    # A row that starts with a number: a `;`-splitting parser reads the opening quote as text.
    line = text_of(COLUMNS, [['a;=1+1\n@SUM(A1)\tb;-2;"=3;""+4', 3, Decimal("-1.5"), date(2025, 3, 1)]])
    for cell in re.split(r"[;,\t\r\n]", line):
        assert not cell.lstrip(' "').startswith(("=", "+", "@")), cell
        assert not re.match(r"^-[^0-9]", cell.lstrip(' "')), cell


def test_text_is_always_quoted() -> None:
    assert text_of([Column("t", Kind.TEXT)], [["x;y"]]) == '"t"\r\n"x;y"\r\n'


def test_numbers_and_dates_are_never_quoted() -> None:
    line = text_of(COLUMNS[1:], [[7, Decimal("-0.5"), date(2024, 2, 29)]]).split("\r\n")[1]
    assert line == "7,-0.5,2024-02-29"


def test_a_negative_number_stays_a_number_t702() -> None:
    text = text_of(COLUMNS, [["x", -3, Decimal("-1.50"), date(2025, 3, 1)]])
    assert text == '"Description","Count","Gain","Sold"\r\n"x",-3,-1.50,2025-03-01\r\n'


@pytest.mark.parametrize("value", ["=1+1", "-1.50", "+1", "@x", "\t1"])
def test_formula_text_is_refused_in_number_and_date_columns_t702(value: str) -> None:
    for kind in (Kind.INTEGER, Kind.DECIMAL, Kind.DATE):
        with pytest.raises(ExportError, match="column 0"):
            text_of([Column("n", kind)], [[value]])


def test_a_column_name_is_neutralised_too_t702() -> None:
    assert parse(text_of([Column("=x", Kind.TEXT)], []))[0] == ["'=x"]


# --- Type checks -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "value", "reason"),
    [
        (Kind.DECIMAL, 1.5, "a decimal column takes a Decimal"),
        (Kind.DECIMAL, Decimal("NaN"), "the number isn't finite"),
        (Kind.DECIMAL, Decimal("sNaN"), "the number isn't finite"),
        (Kind.DECIMAL, Decimal("Infinity"), "the number isn't finite"),
        (Kind.DECIMAL, Decimal("-Infinity"), "the number isn't finite"),
        (Kind.DECIMAL, 1, "a decimal column takes a Decimal"),
        (Kind.DECIMAL, "1.50", "a decimal column takes a Decimal"),
        (Kind.DECIMAL, None, "a decimal column takes a Decimal"),
        (Kind.DECIMAL, Decimal("1E+40"), "the number is too large or too precise"),
        (Kind.DECIMAL, Decimal("1E-41"), "the number is too large or too precise"),
        (Kind.INTEGER, True, "an integer column takes an int"),
        (Kind.INTEGER, False, "an integer column takes an int"),
        (Kind.INTEGER, 1.0, "an integer column takes an int"),
        (Kind.INTEGER, Decimal(1), "an integer column takes an int"),
        (Kind.INTEGER, "1", "an integer column takes an int"),
        (Kind.INTEGER, 10**40, "the number is too large"),
        (Kind.INTEGER, -(10**40), "the number is too large"),
        (Kind.DATE, datetime(2025, 1, 1), "a date column takes a date"),  # a datetime is refused as a date
        (Kind.DATE, "2025-01-01", "a date column takes a date"),
        (Kind.TEXT, 1, "a text column takes a str"),
        (Kind.TEXT, Decimal(1), "a text column takes a str"),
        (Kind.TEXT, b"x", "a text column takes a str"),
        (Kind.TEXT, None, "a text column takes a str"),
        (Kind.TEXT, "a\x00b", "text can't contain NUL"),
        (Kind.TEXT, "\ud800", "text must be valid Unicode (no lone surrogates)"),
    ],
)
def test_a_cell_of_the_wrong_type_is_refused(kind: Kind, value: object, reason: str) -> None:
    # Row 0 is valid, so the refusal is the bad cell's own, and is named by its row.
    with pytest.raises(ExportError) as e:
        text_of([Column("c", kind)], [[_valid(kind)], [value]])
    assert str(e.value) == f"row 1, column 0 (c): {reason}"


def _valid(kind: Kind) -> object:
    return {Kind.TEXT: "x", Kind.INTEGER: 1, Kind.DECIMAL: Decimal(1), Kind.DATE: date(2025, 1, 1)}[kind]


@pytest.mark.parametrize("kind", list(Kind))
def test_an_error_never_echoes_the_cell_t403(kind: Kind) -> None:
    bad: object = SECRET if kind is not Kind.TEXT else SECRET + "\x00"
    with pytest.raises(ExportError) as e:
        text_of([Column("c", kind)], [[bad]])
    assert SECRET not in str(e.value) and SECRET not in repr(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_the_column_named_in_an_error_is_the_cells_own() -> None:
    with pytest.raises(ExportError, match=r"^row 0, column 2 \(Gain\): a decimal column takes a Decimal$"):
        text_of(COLUMNS, [["x", 1, 0.5, date(2025, 1, 1)]])


@pytest.mark.parametrize(
    "row",
    [
        ["x", 1, Decimal(1)],
        ["x", 1, Decimal(1), date(2025, 1, 1), "y"],
        "abcd",
        b"abcd",
        bytearray(b"abcd"),
        {"a": 1, "b": 2, "c": 3, "d": 4},  # has a length, but isn't a row
        (x for x in ["x", 1, Decimal(1), date(2025, 1, 1)]),  # no length
    ],
)
def test_a_row_with_the_wrong_number_of_cells_is_refused(row: list[object]) -> None:
    with pytest.raises(ExportError, match=r"^row 0: needs exactly 4 cells$"):
        text_of(COLUMNS, [row])


@pytest.mark.parametrize(
    ("columns", "message"),
    [
        ([], "an export needs at least one column"),
        ([Column("", Kind.TEXT)], "column 0: not a named Column with a Kind"),
        ([("a", Kind.TEXT)], "column 0: not a named Column with a Kind"),
        ([Column("a", Kind.TEXT), Column("b", "text")], "column 1: not a named Column with a Kind"),  # type: ignore[arg-type]  # a str, not a Kind
        ([Column("a\x00", Kind.TEXT)], "column 0's name: text can't contain NUL"),
    ],
)
def test_bad_columns_are_refused(columns: list[object], message: str) -> None:
    with pytest.raises(ExportError, match=f"^{re.escape(message)}$"):
        text_of(columns, [])  # type: ignore[arg-type]  # deliberately malformed


def test_decimals_are_written_exactly_and_without_an_exponent() -> None:
    values = [Decimal("0.00000001"), Decimal("1E+3"), Decimal("1.5E-7"), Decimal("-0.00"), Decimal("12.340")]
    text = text_of([Column("v", Kind.DECIMAL)], [[v] for v in values])
    assert [r[0] for r in parse(text)[1:]] == ["0.00000001", "1000", "0.00000015", "0.00", "12.340"]


# --- Round trip ------------------------------------------------------------------------------


def test_text_round_trips_with_quoting() -> None:
    values = ["a,b", 'say "hi"', "line1\nline2", "cr\r\nlf", "café ₿"]
    text = text_of([Column("t", Kind.TEXT)], [[v] for v in values])
    assert [r[0] for r in parse(text)[1:]] == values
    assert '"a,b"' in text and '"say ""hi"""' in text and '"line1\nline2"' in text
    assert text.startswith('"t"\r\n') and text.endswith('\r\n"café ₿"\r\n')


def test_a_full_document_round_trips() -> None:
    rows = [
        ["Sold 0.5 BTC, lot 3", 2, Decimal("-12.34"), date(2025, 12, 31)],
        ["=cmd|' /C calc'!A0", 0, Decimal("100000.00"), date(2025, 1, 2)],
    ]
    text = text_of(COLUMNS, rows)
    assert text.endswith("\r\n") and "\n" not in text.replace("\r\n", "")
    assert parse(text) == [
        ["Description", "Count", "Gain", "Sold"],
        ["Sold 0.5 BTC, lot 3", "2", "-12.34", "2025-12-31"],
        ["'=cmd|' /C calc'!A0", "0", "100000.00", "2025-01-02"],
    ]


def test_a_header_alone_ends_with_crlf() -> None:
    assert text_of(COLUMNS, []) == '"Description","Count","Gain","Sold"\r\n'


# --- The writer ------------------------------------------------------------------------------


def test_an_export_is_written_privately_under_exports(dd: DataDir) -> None:
    export = render(COLUMNS, [["café", 1, Decimal("-1.50"), date(2025, 3, 1)]])
    text = export.text
    path = write_export(dd, "form-8949_2025.csv", export)
    assert path == dd.root / "exports" / "form-8949_2025.csv"
    assert path.read_bytes() == text.encode("utf-8")
    assert not path.read_bytes().startswith(b"\xef\xbb\xbf")  # no BOM
    assert path.stat().st_mode & 0o777 == 0o600
    assert (dd.root / "exports").stat().st_mode & 0o777 == 0o700
    assert os.listdir(dd.tmp) == []


def test_the_exports_directory_is_created_if_missing(dd: DataDir, monkeypatch: pytest.MonkeyPatch) -> None:
    (dd.root / "exports").rmdir()
    real, synced = os.fsync, []

    def note(fd: int) -> None:
        synced.append(os.fstat(fd).st_ino)
        real(fd)

    monkeypatch.setattr(os, "fsync", note)
    write_export(dd, "a.csv", doc("x"))
    assert (dd.root / "exports").stat().st_mode & 0o777 == 0o700
    assert synced[0] == dd.inode  # the new entry in <data> is synced first


def test_a_new_exports_directory_that_cant_be_synced_is_a_failed_write(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    (dd.root / "exports").rmdir()
    real = os.fsync

    def root_fails(fd: int) -> None:
        if os.fstat(fd).st_ino == dd.inode:
            raise OSError(5, "I/O error")
        real(fd)

    monkeypatch.setattr(os, "fsync", root_fails)
    with pytest.raises(ExportError, match=r"^the export couldn't be written"):
        write_export(dd, "a.csv", doc("x"))
    assert os.listdir(dd.tmp) == []


def test_an_exports_directory_made_at_start_is_synced_into_data_on_the_first_write(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (dd.root / "exports").is_dir()  # made before the write, as start-up does, with no sync
    real, synced = os.fsync, []

    def note(fd: int) -> None:
        synced.append(os.fstat(fd).st_ino)
        real(fd)

    monkeypatch.setattr(os, "fsync", note)
    write_export(dd, "a.csv", doc("x"))
    assert synced[0] == dd.inode  # its entry in <data> is synced before the export is reported written
    write_export(dd, "b.csv", doc("x"))
    assert synced.count(dd.inode) == 2  # on every write, not only the first


def test_an_existing_exports_directory_that_cant_be_synced_into_data_is_a_failed_write(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.fsync

    def root_fails(fd: int) -> None:
        if os.fstat(fd).st_ino == dd.inode:
            raise OSError(5, "I/O error")
        real(fd)

    monkeypatch.setattr(os, "fsync", root_fails)
    with pytest.raises(ExportError, match=r"^the export couldn't be written"):
        write_export(dd, "a.csv", doc("x"))
    assert os.listdir(dd.root / "exports") == []
    assert os.listdir(dd.tmp) == []


def test_a_data_directory_that_is_gone_is_reported_as_that_t405(dd: DataDir, tmp_path: Path) -> None:
    dd.root.rename(tmp_path / "moved")  # a dismounted volume looks the same: nothing at the path
    with pytest.raises(ExportError, match="is the volume still mounted"):
        write_export(dd, "a.csv", doc("x"))


@pytest.mark.parametrize(
    "name",
    [
        "../x.csv",
        "a/b.csv",
        ".x.csv",
        "x.txt",
        "",
        "a" * 101 + ".csv",
        "A.csv",
        "a..b.csv",
        "a.csv\n",
        "a.csv/",
        "-a.csv",
        "a b.csv",
        "a\x00.csv",
        "\u0430.csv",  # Cyrillic a
        ".csv",
    ],
)
def test_a_bad_name_is_refused(dd: DataDir, name: str) -> None:
    with pytest.raises(ExportError, match=r"^an export's name must be"):
        write_export(dd, name, doc("x"))
    assert os.listdir(dd.root / "exports") == []
    assert os.listdir(dd.tmp) == []


def test_the_longest_name_is_accepted(dd: DataDir) -> None:
    name = "a" * 100 + ".csv"
    assert write_export(dd, name, doc("x")).name == name


def test_an_existing_export_is_never_overwritten(dd: DataDir) -> None:
    write_export(dd, "a.csv", doc("first"))
    with pytest.raises(ExportError, match=r"^an export with this name already exists"):
        write_export(dd, "a.csv", doc("second"))
    assert (dd.root / "exports" / "a.csv").read_bytes() == body("first")
    assert os.listdir(dd.tmp) == []


def test_a_link_at_the_target_is_refused_and_not_followed(dd: DataDir, tmp_path: Path) -> None:
    outside = tmp_path / "outside.csv"
    (dd.root / "exports" / "a.csv").symlink_to(outside)
    with pytest.raises(ExportError, match="already exists"):
        write_export(dd, "a.csv", doc("x"))
    assert not outside.exists()


def test_a_link_at_exports_is_refused(dd: DataDir, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (dd.root / "exports").rmdir()
    (dd.root / "exports").symlink_to(elsewhere)
    with pytest.raises(ExportError, match="not links or mounts") as e:
        write_export(dd, "a.csv", doc("x"))
    assert os.listdir(elsewhere) == []
    assert str(dd.root) not in str(e.value)  # T-403: no path


def test_a_link_at_tmp_is_refused(dd: DataDir, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    dd.tmp.rmdir()
    dd.tmp.symlink_to(elsewhere)
    with pytest.raises(ExportError, match="not links or mounts"):
        write_export(dd, "a.csv", doc("x"))
    assert os.listdir(elsewhere) == []
    assert os.listdir(dd.root / "exports") == []


def test_an_exports_directory_others_can_read_is_refused(dd: DataDir) -> None:
    (dd.root / "exports").chmod(0o755)
    with pytest.raises(ExportError, match="private"):
        write_export(dd, "a.csv", doc("x"))
    assert os.listdir(dd.root / "exports") == []


@pytest.mark.parametrize("field", ["device", "inode"])
def test_a_data_directory_that_isnt_the_verified_one_is_refused_t401(dd: DataDir, field: str) -> None:
    other = DataDir(
        root=dd.root,
        volume=dd.volume,
        device=dd.device + (field == "device"),
        inode=dd.inode + (field == "inode"),
    )
    with pytest.raises(ExportError, match="isn't the one checked at start"):
        write_export(other, "a.csv", doc("x"))
    assert not (dd.root / "exports").exists() or os.listdir(dd.root / "exports") == []
    assert os.listdir(dd.tmp) == []


def test_a_data_directory_swapped_in_at_the_path_is_never_written_to_t401(
    dd: DataDir, tmp_path: Path
) -> None:
    # The verified directory is moved away and another private one, with tmp/ and exports/, put at its
    # path: the subdirectories are opened from the root's descriptor, checked by inode, so it is refused.
    moved = tmp_path / "moved"
    dd.root.rename(moved)
    dd.root.mkdir(mode=0o700)
    (dd.root / "tmp").mkdir(mode=0o700)
    (dd.root / "exports").mkdir(mode=0o700)
    with pytest.raises(ExportError, match="isn't the one checked at start"):
        write_export(dd, "a.csv", doc("x"))
    assert os.listdir(dd.root / "exports") == []


@pytest.mark.parametrize("fault", ["device", "mode"])
def test_the_open_directory_is_checked_not_just_the_path_t401(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    # With the path check skipped, the open directory's own check must still refuse, before any
    # file is created: a directory swapped in after the path check is never written to.
    def never(*args: object) -> None:
        pytest.fail("a file was written into a refused directory")

    monkeypatch.setattr(exports, "_write_temp", never)
    target = dd
    if fault == "device":  # tmp/'s open descriptor (the second fstat, after the root's) is elsewhere
        real, calls = os.fstat, []

        def tmp_elsewhere(fd: int) -> os.stat_result:
            st = real(fd)
            calls.append(fd)
            if len(calls) == 2:
                fields = list(st)
                fields[stat.ST_DEV] = st.st_dev + 1
                return os.stat_result(fields)
            return st

        monkeypatch.setattr(os, "fstat", tmp_elsewhere)
    else:
        (dd.root / "exports").chmod(0o750)
    with pytest.raises(ExportError, match="not links or mounts"):
        write_export(target, "a.csv", doc("x"))


@pytest.mark.parametrize("failing", ["fsync", "link"])
def test_a_failed_write_leaves_no_file_behind_t403(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    real, failed = getattr(os, failing), []

    def fail(*args: object, **kwargs: object) -> None:
        if failing == "fsync" and os.fstat(args[0]).st_ino == dd.inode:  # type: ignore[arg-type]
            real(*args, **kwargs)  # <data>'s own sync passes, so the temp file's is the one that fails
            return
        failed.append(args)
        raise OSError(28, f"No space left: {dd.root}")

    monkeypatch.setattr(os, failing, fail)
    with pytest.raises(ExportError, match=r"^the export couldn't be written") as e:
        write_export(dd, "a.csv", doc("x"))
    monkeypatch.setattr(os, failing, real)
    assert failed  # the temp file was made and its sync (or the link) failed: tmp/ below proves the cleanup
    assert str(dd.root) not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__
    assert os.listdir(dd.tmp) == []
    assert os.listdir(dd.root / "exports") == []


@pytest.mark.parametrize("text", ['"t"\r\n"=1+1"\r\n', b"x\r\n", None])
def test_only_renders_output_is_written_t702(dd: DataDir, text: object) -> None:
    # Text built any other way never went through the type checks and the neutralising.
    with pytest.raises(ExportError, match="comes only from render"):
        write_export(dd, "a.csv", text)  # type: ignore[arg-type]  # the point of the test
    assert os.listdir(dd.root / "exports") == []


@pytest.mark.parametrize("attr", ["text", "_text", "other"])
def test_a_rendered_exports_text_cant_be_changed_t702(attr: str) -> None:
    export = render([Column("t", Kind.TEXT)], [["x"]])
    with pytest.raises(AttributeError):
        setattr(export, attr, '"=1+1"\r\n')
    with pytest.raises(AttributeError):
        delattr(export, attr)
    assert export.text == '"t"\r\n"x"\r\n'


def test_a_rendered_export_cant_be_made_outside_render_t702() -> None:
    with pytest.raises(ExportError, match="comes only from render"):
        Rendered('"=1+1"\r\n', object())


def test_a_failed_directory_sync_after_the_link_removes_the_export(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, calls = os.fsync, []

    def second_fails(fd: int) -> None:
        if os.fstat(fd).st_ino == dd.inode:  # <data>'s own sync, before the export's: not counted
            real(fd)
            return
        calls.append(fd)
        if len(calls) == 2:  # the file's sync passes; the directory's, after the link, fails
            raise OSError(5, "I/O error")
        real(fd)

    monkeypatch.setattr(os, "fsync", second_fails)
    with pytest.raises(ExportError, match=r"^the export couldn't be written"):
        write_export(dd, "a.csv", doc("x"))
    assert len(calls) == 3  # the file, the directory (failed), the directory after the removal
    assert os.listdir(dd.root / "exports") == []
    assert os.listdir(dd.tmp) == []
    monkeypatch.setattr(os, "fsync", real)
    write_export(dd, "a.csv", doc("x"))  # a retry under the same name works
    assert (dd.root / "exports" / "a.csv").read_bytes() == body("x")


def test_the_link_never_follows_a_link_at_the_temp_name(dd: DataDir, monkeypatch: pytest.MonkeyPatch) -> None:
    real, seen = os.link, []

    def spy(*args: object, **kwargs: object) -> None:
        seen.append(kwargs.get("follow_symlinks", True))
        real(*args, **kwargs)  # type: ignore[arg-type]  # passed through unchanged

    monkeypatch.setattr(os, "link", spy)
    write_export(dd, "a.csv", doc("x"))
    assert seen == [False]


def test_a_clash_on_the_temp_name_isnt_reported_as_an_existing_export(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(secrets, "token_hex", lambda n: "0" * (2 * n))
    stale = dd.tmp / ("export-" + "0" * 16 + ".tmp")
    stale.write_bytes(b"stale")
    with pytest.raises(ExportError, match=r"^the export couldn't be written"):
        write_export(dd, "a.csv", doc("x"))
    assert os.listdir(dd.root / "exports") == []
    assert stale.read_bytes() == b"stale"  # not this call's file: left for start-up's clear


def _no_hard_links(monkeypatch: pytest.MonkeyPatch, errno_: int) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError(errno_, "Operation not permitted")

    monkeypatch.setattr(os, "link", refuse)


@pytest.mark.parametrize(
    "errno_", sorted({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.ENOSYS})
)
def test_without_hard_links_the_export_is_claimed_then_renamed_in(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch, errno_: int
) -> None:
    _no_hard_links(monkeypatch, errno_)
    path = write_export(dd, "a.csv", doc("x"))
    assert path.read_bytes() == body("x")
    assert path.stat().st_mode & 0o777 == 0o600
    assert os.listdir(dd.tmp) == []
    with pytest.raises(ExportError, match="already exists"):
        write_export(dd, "a.csv", doc("y"))  # the claim is O_EXCL: never over an existing file
    assert path.read_bytes() == body("x")
    assert os.listdir(dd.tmp) == []


def test_without_hard_links_a_failed_rename_leaves_no_file(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_hard_links(monkeypatch, errno.EPERM)

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError(28, "No space left")

    monkeypatch.setattr(os, "rename", fail)
    with pytest.raises(ExportError, match=r"^the export couldn't be written"):
        write_export(dd, "a.csv", doc("x"))
    assert os.listdir(dd.root / "exports") == []
    assert os.listdir(dd.tmp) == []


def test_another_link_error_is_a_failed_write_not_a_fallback(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_hard_links(monkeypatch, errno.EIO)
    monkeypatch.setattr(os, "rename", lambda *a, **k: pytest.fail("fell back on an I/O error"))
    with pytest.raises(ExportError, match=r"^the export couldn't be written"):
        write_export(dd, "a.csv", doc("x"))
    assert os.listdir(dd.root / "exports") == []


def test_the_exports_directory_descriptor_is_checked_for_its_device_t401(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    # tmp is opened and passes; only the exports directory's open descriptor reports another
    # device, so its own check must refuse before any file is made.
    write_export(dd, "warm.csv", doc("x"))  # makes exports/ first
    monkeypatch.setattr(exports, "_write_temp", lambda *a: pytest.fail("wrote into a refused directory"))
    real, calls = os.fstat, []

    def other_device(fd: int) -> os.stat_result:
        st = real(fd)
        calls.append(fd)
        if len(calls) == 3:  # the root, tmp/, then exports/
            fields = list(st)
            fields[stat.ST_DEV] = st.st_dev + 1
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(os, "fstat", other_device)
    with pytest.raises(ExportError, match="not links or mounts"):
        write_export(dd, "a.csv", doc("x"))
    assert len(calls) == 3


def test_without_hard_links_a_failed_directory_sync_removes_the_export(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_hard_links(monkeypatch, errno.EPERM)
    real, calls = os.fsync, []

    def second_fails(fd: int) -> None:
        if os.fstat(fd).st_ino == dd.inode:  # <data>'s own sync, before the export's: not counted
            real(fd)
            return
        calls.append(fd)
        if len(calls) == 2:  # the file's sync passes; the directory's, after the rename, fails
            raise OSError(5, "I/O error")
        real(fd)

    monkeypatch.setattr(os, "fsync", second_fails)
    with pytest.raises(ExportError, match=r"^the export couldn't be written"):
        write_export(dd, "a.csv", doc("x"))
    assert len(calls) == 3  # the file, the directory (failed), the directory after the removal
    assert os.listdir(dd.root / "exports") == []
    assert os.listdir(dd.tmp) == []
    monkeypatch.setattr(os, "fsync", real)
    assert write_export(dd, "a.csv", doc("x")).read_bytes() == body("x")  # a retry works


def test_without_hard_links_a_claim_swapped_out_is_never_replaced_or_removed(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_hard_links(monkeypatch, errno.EPERM)
    real_open = os.open

    def swap_after_claim(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if path == "a.csv":  # the claim: someone puts another file at the name right after it
            os.unlink(path, dir_fd=dir_fd)
            theirs = real_open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
            os.write(theirs, b"theirs")
            os.close(theirs)
        return fd

    monkeypatch.setattr(os, "open", swap_after_claim)
    monkeypatch.setattr(os, "rename", lambda *a, **k: pytest.fail("renamed over a file it didn't claim"))
    with pytest.raises(ExportError, match="already exists"):
        write_export(dd, "a.csv", doc("x"))
    monkeypatch.setattr(os, "open", real_open)
    assert (dd.root / "exports" / "a.csv").read_bytes() == b"theirs"
    assert os.listdir(dd.tmp) == []


def test_a_temp_on_another_device_is_removed(dd: DataDir, monkeypatch: pytest.MonkeyPatch) -> None:
    real, calls = os.fstat, []

    def temp_elsewhere(fd: int) -> os.stat_result:
        st = real(fd)
        calls.append(fd)
        if len(calls) == 4:  # the root, tmp/, exports/, then the temp file
            fields = list(st)
            fields[stat.ST_DEV] = st.st_dev + 1
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(os, "fstat", temp_elsewhere)
    with pytest.raises(ExportError, match="not links or mounts"):
        write_export(dd, "a.csv", doc("x"))
    assert os.listdir(dd.tmp) == []
    assert os.listdir(dd.root / "exports") == []


def test_a_failed_sync_never_removes_a_file_swapped_in_at_the_name(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, calls = os.fsync, []
    exports_dir = dd.root / "exports"

    def swap_then_fail(fd: int) -> None:
        if os.fstat(fd).st_ino == dd.inode:  # <data>'s own sync, before the export's: not counted
            real(fd)
            return
        calls.append(fd)
        if len(calls) == 2:  # after the link: another file takes the name, then the sync fails
            (exports_dir / "a.csv").unlink()
            (exports_dir / "a.csv").write_bytes(b"theirs")
            raise OSError(5, "I/O error")
        real(fd)

    monkeypatch.setattr(os, "fsync", swap_then_fail)
    with pytest.raises(ExportError, match=r"^the export couldn't be written"):
        write_export(dd, "a.csv", doc("x"))
    assert (exports_dir / "a.csv").read_bytes() == b"theirs"


@pytest.mark.parametrize("hard_links", [True, False])
def test_a_failed_cleanup_says_a_file_may_be_left(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch, hard_links: bool
) -> None:
    # The directory's sync fails after the export is placed, and so does its removal: the caller is
    # told a file may be left, never only "couldn't be written".
    if not hard_links:
        _no_hard_links(monkeypatch, errno.EPERM)
    real_fsync, real_unlink, calls = os.fsync, os.unlink, []

    def second_fails(fd: int) -> None:
        if os.fstat(fd).st_ino == dd.inode:  # <data>'s own sync, before the export's: not counted
            real_fsync(fd)
            return
        calls.append(fd)
        if len(calls) == 2:
            raise OSError(5, "I/O error")
        real_fsync(fd)

    def export_unlink_fails(path: str, *, dir_fd: int | None = None) -> None:
        if path == "a.csv":
            raise OSError(30, "Read-only file system")
        real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "fsync", second_fails)
    monkeypatch.setattr(os, "unlink", export_unlink_fails)
    with pytest.raises(ExportError, match="may be left under this name") as e:
        write_export(dd, "a.csv", doc("x"))
    assert "/" not in str(e.value)
    assert (dd.root / "exports" / "a.csv").exists()


def test_without_hard_links_a_failed_rename_and_cleanup_says_a_file_may_be_left(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_hard_links(monkeypatch, errno.EPERM)
    real_unlink = os.unlink

    def fail(*a: object, **k: object) -> None:
        raise OSError(5, "I/O error")

    def export_unlink_fails(path: str, *, dir_fd: int | None = None) -> None:
        if path == "a.csv":
            raise OSError(30, "Read-only file system")
        real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "rename", fail)
    monkeypatch.setattr(os, "unlink", export_unlink_fails)
    with pytest.raises(ExportError, match="may be left under this name"):
        write_export(dd, "a.csv", doc("x"))
    assert (dd.root / "exports" / "a.csv").read_bytes() == b""  # the claim


@pytest.mark.parametrize(
    ("errno_", "message"),
    [
        (errno.EROFS, "couldn't be written"),
        (errno.ENOSPC, "couldn't be written"),
        (errno.EIO, "couldn't be written"),
        (errno.ELOOP, "not links or mounts"),
    ],
)
def test_a_directory_that_cant_be_made_is_reported_by_its_cause(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch, errno_: int, message: str
) -> None:
    # A read-only, full or failing volume isn't a link or mount problem (T-401's message).
    def fail(*a: object, **k: object) -> None:
        raise OSError(errno_, os.strerror(errno_))

    monkeypatch.setattr(os, "mkdir", fail)
    with pytest.raises(ExportError, match=message):
        write_export(dd, "a.csv", doc("x"))


@pytest.mark.parametrize(
    ("errno_", "message"),
    [
        (errno.EACCES, "couldn't be written"),
        (errno.ELOOP, "not links or mounts"),
        (errno.ENOTDIR, "not links or mounts"),
    ],
)
def test_a_directory_that_cant_be_opened_is_reported_by_its_cause(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch, errno_: int, message: str
) -> None:
    real = os.open

    def tmp_fails(path: object, flags: int, *a: object, **k: object) -> int:
        if flags & os.O_DIRECTORY and path == "tmp":
            raise OSError(errno_, os.strerror(errno_))
        return real(path, flags, *a, **k)  # type: ignore[arg-type]  # passed through unchanged

    monkeypatch.setattr(os, "open", tmp_fails)
    with pytest.raises(ExportError, match=message):
        write_export(dd, "a.csv", doc("x"))


def test_without_hard_links_a_claim_that_cant_be_checked_says_a_file_may_be_left(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_hard_links(monkeypatch, errno.EPERM)
    real_open, real_fstat, claims = os.open, os.fstat, []

    def note_claim(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if path == "a.csv":
            claims.append(fd)
        return fd

    def claim_fstat_fails(fd: int) -> os.stat_result:
        if fd in claims:
            raise OSError(5, "I/O error")
        return real_fstat(fd)

    monkeypatch.setattr(os, "open", note_claim)
    monkeypatch.setattr(os, "fstat", claim_fstat_fails)
    monkeypatch.setattr(os, "rename", lambda *a, **k: pytest.fail("renamed over an unchecked claim"))
    with pytest.raises(ExportError, match="may be left under this name"):
        write_export(dd, "a.csv", doc("x"))
    assert os.listdir(dd.tmp) == []


def test_a_file_swapped_in_right_after_the_link_is_never_removed(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The placed file's identity is the temp file's, taken before the link, never read back by name.
    real_link, real_fsync, calls = os.link, os.fsync, []
    exports_dir = dd.root / "exports"

    def link_then_swap(*a: object, **k: object) -> None:
        real_link(*a, **k)  # type: ignore[arg-type]  # passed through unchanged
        (exports_dir / "a.csv").unlink()
        (exports_dir / "a.csv").write_bytes(b"theirs")

    def second_fails(fd: int) -> None:
        if os.fstat(fd).st_ino == dd.inode:  # <data>'s own sync, before the export's: not counted
            real_fsync(fd)
            return
        calls.append(fd)
        if len(calls) == 2:
            raise OSError(5, "I/O error")
        real_fsync(fd)

    monkeypatch.setattr(os, "link", link_then_swap)
    monkeypatch.setattr(os, "fsync", second_fails)
    with pytest.raises(ExportError, match=r"^the export couldn't be written"):
        write_export(dd, "a.csv", doc("x"))
    assert (exports_dir / "a.csv").read_bytes() == b"theirs"


@pytest.mark.parametrize("hard_links", [True, False])
def test_an_unsynced_removal_says_a_file_may_be_left(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch, hard_links: bool
) -> None:
    # The directory's sync fails after placement, the export is unlinked, and that removal's own sync
    # fails too: a crash could bring the name back, so the caller is told a file may be left.
    if not hard_links:
        _no_hard_links(monkeypatch, errno.EPERM)
    real, calls = os.fsync, []

    def after_first_fails(fd: int) -> None:
        if os.fstat(fd).st_ino == dd.inode:  # <data>'s own sync, before the export's: not counted
            real(fd)
            return
        calls.append(fd)
        if len(calls) >= 2:
            raise OSError(5, "I/O error")
        real(fd)

    monkeypatch.setattr(os, "fsync", after_first_fails)
    with pytest.raises(ExportError, match="may be left under this name"):
        write_export(dd, "a.csv", doc("x"))
    assert len(calls) == 3


def test_a_name_that_cant_be_checked_is_never_taken_for_absent(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    # After placement the directory's sync fails, and the export's identity can't be read back (EIO):
    # the export isn't assumed gone, and the caller is told a file may be left.
    real_stat, real_fsync, calls = os.stat, os.fsync, []

    def export_stat_fails(path: object, *a: object, **k: object) -> os.stat_result:
        if path == "a.csv":
            raise OSError(5, "I/O error")
        return real_stat(path, *a, **k)  # type: ignore[arg-type]  # passed through unchanged

    def second_fails(fd: int) -> None:
        if os.fstat(fd).st_ino == dd.inode:  # <data>'s own sync, before the export's: not counted
            real_fsync(fd)
            return
        calls.append(fd)
        if len(calls) == 2:
            raise OSError(5, "I/O error")
        real_fsync(fd)

    monkeypatch.setattr(os, "stat", export_stat_fails)
    monkeypatch.setattr(os, "fsync", second_fails)
    with pytest.raises(ExportError, match="may be left under this name"):
        write_export(dd, "a.csv", doc("x"))
    assert (dd.root / "exports" / "a.csv").exists()


def test_without_hard_links_a_claim_whose_name_cant_be_checked_says_a_file_may_be_left(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_hard_links(monkeypatch, errno.EPERM)
    real_stat = os.stat

    def export_stat_fails(path: object, *a: object, **k: object) -> os.stat_result:
        if path == "a.csv":
            raise OSError(13, "Permission denied")
        return real_stat(path, *a, **k)  # type: ignore[arg-type]  # passed through unchanged

    monkeypatch.setattr(os, "stat", export_stat_fails)
    monkeypatch.setattr(os, "rename", lambda *a, **k: pytest.fail("renamed over an unchecked claim"))
    with pytest.raises(ExportError, match="may be left under this name"):
        write_export(dd, "a.csv", doc("x"))
    monkeypatch.setattr(os, "stat", real_stat)
    assert os.listdir(dd.tmp) == []
    assert (dd.root / "exports" / "a.csv").read_bytes() == b""  # the claim is what is left


# --- JSON exports, joined parts and the shutdown refusal (ADR 0045) ------------------------------------


def test_a_json_export_is_ascii_indented_in_the_order_given(dd: DataDir) -> None:
    value = {"tax_year": 2025, "b": [1, True, None], "a": "café", "nested": {"k": "=1+1"}}
    out = render_json(value)
    assert out.text.endswith("}\n")
    assert out.text.isascii()  # é is escaped
    assert list(json.loads(out.text)) == ["tax_year", "b", "a", "nested"]
    assert json.loads(out.text) == value  # no formula escaping: JSON isn't read as cells
    path = write_export(dd, "audit-trail-2025.json", out)
    assert path.read_bytes() == out.text.encode("ascii")


@pytest.mark.parametrize(
    "value",
    [
        1.5,  # architecture §2: no floats
        {"x": float("nan")},
        (1, 2),  # a tuple would be written as a list: one way only
        {1: "a"},  # a key JSON would turn into text
        {"x": Decimal("1.00")},
        {"x": date(2025, 1, 1)},
        {"x": b"\x00"},
    ],
)
def test_a_json_export_refuses_what_json_cant_hold_one_way(value: object) -> None:
    with pytest.raises(ExportError, match=r"^a JSON export holds only"):
        render_json(value)


def test_joined_parts_are_one_export_with_a_blank_line_between(dd: DataDir) -> None:
    rows = render([Column("gain", Kind.DECIMAL)], [[Decimal("-1.50")]])
    envelope = render([Column("field", Kind.TEXT), Column("value", Kind.TEXT)], [["ruleset", "=x"]])
    out = join(rows, envelope)
    assert out.text == '"gain"\r\n-1.50\r\n\r\n"field","value"\r\n"ruleset","\'=x"\r\n'
    assert write_export(dd, "a.csv", out).read_bytes() == out.text.encode("utf-8")


@pytest.mark.parametrize("parts", [(), ("text",), (doc("x"), "text")])
def test_only_rendered_parts_are_joined(parts: tuple[object, ...]) -> None:
    with pytest.raises(ExportError, match=r"^an export's text comes only from render$"):
        join(*parts)  # type: ignore[arg-type]


def test_an_export_is_refused_once_shutdown_has_begun_nothing_staged(dd: DataDir) -> None:
    with pytest.raises(ExportError, match=f"^{exports.STOPPING}$"):
        write_export(dd, "a.csv", doc("x"), stopping=True)
    assert os.listdir(dd.tmp) == []
    assert not (dd.root / "exports" / "a.csv").exists()


def test_shutdown_begun_while_an_export_is_written_removes_it(dd: DataDir) -> None:
    """The second check, after the temp file is written and before it is moved in."""
    asked: list[int] = []

    def stopping() -> bool:
        asked.append(len(os.listdir(dd.tmp)))
        return len(asked) > 1  # shutdown begins once the temp file is staged

    with pytest.raises(ExportError, match=f"^{exports.STOPPING}$"):
        exports.write_export(dd, "a.csv", doc("x"), stopping=stopping)
    assert asked == [0, 1]  # asked before staging, and again with the temp file there
    assert os.listdir(dd.tmp) == []
    assert not (dd.root / "exports" / "a.csv").exists()


def test_a_json_name_is_allowed_and_other_endings_are_not(dd: DataDir) -> None:
    assert write_export(dd, "a.json", render_json({})).name == "a.json"
    for name in ("a.txt", "a.csv.txt", "a.jsonl"):
        with pytest.raises(ExportError, match=r"end in \.csv or \.json"):
            write_export(dd, name, doc("x"))


def test_an_optional_columns_none_is_an_empty_field_and_only_there() -> None:
    columns = [Column("basis", Kind.DECIMAL, optional=True), Column("on", Kind.DATE)]
    assert render(columns, [[None, date(2025, 1, 1)], [Decimal("1.00"), date(2025, 1, 2)]]).text == (
        '"basis","on"\r\n,2025-01-01\r\n1.00,2025-01-02\r\n'
    )
    with pytest.raises(ExportError, match=r"^row 0, column 1 \(on\): a date column takes a date$"):
        render(columns, [[None, None]])
