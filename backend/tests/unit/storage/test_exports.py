"""Type-aware CSV exports (THREAT_MODEL T-702, T-403, T-401)."""

from __future__ import annotations

import csv
import io
import os
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from coinacct.storage import exports
from coinacct.storage.datadir import DataDir, open_data_dir
from coinacct.storage.exports import Column, ExportError, Kind, render, write_export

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


def parse(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text, newline="")))


def one_text(value: str) -> str:
    return parse(render([Column("t", Kind.TEXT)], [[value]]))[1][0]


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
        "\n\t =1",
        "\u200b=1",  # after a zero-width space
        "\ufeff@x",
        "\uff1d1+1",  # full-width =
        "\uff0b1",  # full-width +
        "\uff0d1",  # full-width -
        "\uff20x",  # full-width @
        "\ufe621",  # small +
    ],
)
def test_a_text_cell_a_spreadsheet_could_run_is_neutralised_t702(value: str) -> None:
    assert one_text(value) == "'" + value


@pytest.mark.parametrize("value", ["label", "a=b", "1-2", "x@y", "", " plain", "'=already"])
def test_ordinary_text_is_written_unchanged_t702(value: str) -> None:
    assert one_text(value) == value


def test_a_negative_number_stays_a_number_t702() -> None:
    text = render(COLUMNS, [["x", -3, Decimal("-1.50"), date(2025, 3, 1)]])
    assert text == "Description,Count,Gain,Sold\r\nx,-3,-1.50,2025-03-01\r\n"


@pytest.mark.parametrize("value", ["=1+1", "-1.50", "+1", "@x", "\t1"])
def test_formula_text_is_refused_in_number_and_date_columns_t702(value: str) -> None:
    for kind in (Kind.INTEGER, Kind.DECIMAL, Kind.DATE):
        with pytest.raises(ExportError, match="column 0"):
            render([Column("n", kind)], [[value]])


def test_a_column_name_is_neutralised_too_t702() -> None:
    assert parse(render([Column("=x", Kind.TEXT)], []))[0] == ["'=x"]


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
        render([Column("c", kind)], [[_valid(kind)], [value]])
    assert str(e.value) == f"row 1, column 0 (c): {reason}"


def _valid(kind: Kind) -> object:
    return {Kind.TEXT: "x", Kind.INTEGER: 1, Kind.DECIMAL: Decimal(1), Kind.DATE: date(2025, 1, 1)}[kind]


@pytest.mark.parametrize("kind", list(Kind))
def test_an_error_never_echoes_the_cell_t403(kind: Kind) -> None:
    bad: object = SECRET if kind is not Kind.TEXT else SECRET + "\x00"
    with pytest.raises(ExportError) as e:
        render([Column("c", kind)], [[bad]])
    assert SECRET not in str(e.value) and SECRET not in repr(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_the_column_named_in_an_error_is_the_cells_own() -> None:
    with pytest.raises(ExportError, match=r"^row 0, column 2 \(Gain\): a decimal column takes a Decimal$"):
        render(COLUMNS, [["x", 1, 0.5, date(2025, 1, 1)]])


@pytest.mark.parametrize("row", [["x", 1, Decimal(1)], ["x", 1, Decimal(1), date(2025, 1, 1), "y"], "abcd"])
def test_a_row_with_the_wrong_number_of_cells_is_refused(row: list[object]) -> None:
    with pytest.raises(ExportError, match=r"^row 0: needs exactly 4 cells$"):
        render(COLUMNS, [row])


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
        render(columns, [])  # type: ignore[arg-type]  # deliberately malformed


def test_decimals_are_written_exactly_and_without_an_exponent() -> None:
    values = [Decimal("0.00000001"), Decimal("1E+3"), Decimal("1.5E-7"), Decimal("-0.00"), Decimal("12.340")]
    text = render([Column("v", Kind.DECIMAL)], [[v] for v in values])
    assert [r[0] for r in parse(text)[1:]] == ["0.00000001", "1000", "0.00000015", "0.00", "12.340"]


# --- Round trip ------------------------------------------------------------------------------


def test_text_round_trips_with_quoting() -> None:
    values = ["a,b", 'say "hi"', "line1\nline2", "cr\r\nlf", "café ₿"]
    text = render([Column("t", Kind.TEXT)], [[v] for v in values])
    assert [r[0] for r in parse(text)[1:]] == values
    assert '"a,b"' in text and '"say ""hi"""' in text and '"line1\nline2"' in text
    assert text.startswith("t\r\n") and text.endswith("\r\ncafé ₿\r\n")


def test_a_full_document_round_trips() -> None:
    rows = [
        ["Sold 0.5 BTC, lot 3", 2, Decimal("-12.34"), date(2025, 12, 31)],
        ["=cmd|' /C calc'!A0", 0, Decimal("100000.00"), date(2025, 1, 2)],
    ]
    text = render(COLUMNS, rows)
    assert text.endswith("\r\n") and "\n" not in text.replace("\r\n", "")
    assert parse(text) == [
        ["Description", "Count", "Gain", "Sold"],
        ["Sold 0.5 BTC, lot 3", "2", "-12.34", "2025-12-31"],
        ["'=cmd|' /C calc'!A0", "0", "100000.00", "2025-01-02"],
    ]


def test_a_header_alone_ends_with_crlf() -> None:
    assert render(COLUMNS, []) == "Description,Count,Gain,Sold\r\n"


# --- The writer ------------------------------------------------------------------------------


def test_an_export_is_written_privately_under_exports(dd: DataDir) -> None:
    text = render(COLUMNS, [["café", 1, Decimal("-1.50"), date(2025, 3, 1)]])
    path = write_export(dd, "form-8949_2025.csv", text)
    assert path == dd.root / "exports" / "form-8949_2025.csv"
    assert path.read_bytes() == text.encode("utf-8")
    assert not path.read_bytes().startswith(b"\xef\xbb\xbf")  # no BOM
    assert path.stat().st_mode & 0o777 == 0o600
    assert (dd.root / "exports").stat().st_mode & 0o777 == 0o700
    assert os.listdir(dd.tmp) == []


def test_the_exports_directory_is_created_if_missing(dd: DataDir) -> None:
    (dd.root / "exports").rmdir()
    write_export(dd, "a.csv", "x\r\n")
    assert (dd.root / "exports").stat().st_mode & 0o777 == 0o700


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
        write_export(dd, name, "x\r\n")
    assert os.listdir(dd.root / "exports") == []
    assert os.listdir(dd.tmp) == []


def test_the_longest_name_is_accepted(dd: DataDir) -> None:
    name = "a" * 100 + ".csv"
    assert write_export(dd, name, "x\r\n").name == name


def test_an_existing_export_is_never_overwritten(dd: DataDir) -> None:
    write_export(dd, "a.csv", "first\r\n")
    with pytest.raises(ExportError, match=r"^an export with this name already exists"):
        write_export(dd, "a.csv", "second\r\n")
    assert (dd.root / "exports" / "a.csv").read_bytes() == b"first\r\n"
    assert os.listdir(dd.tmp) == []


def test_a_link_at_the_target_is_refused_and_not_followed(dd: DataDir, tmp_path: Path) -> None:
    outside = tmp_path / "outside.csv"
    (dd.root / "exports" / "a.csv").symlink_to(outside)
    with pytest.raises(ExportError, match="already exists"):
        write_export(dd, "a.csv", "x\r\n")
    assert not outside.exists()


def test_a_link_at_exports_is_refused(dd: DataDir, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (dd.root / "exports").rmdir()
    (dd.root / "exports").symlink_to(elsewhere)
    with pytest.raises(ExportError, match="not links or mounts") as e:
        write_export(dd, "a.csv", "x\r\n")
    assert os.listdir(elsewhere) == []
    assert str(dd.root) not in str(e.value)  # T-403: no path


def test_a_link_at_tmp_is_refused(dd: DataDir, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    dd.tmp.rmdir()
    dd.tmp.symlink_to(elsewhere)
    with pytest.raises(ExportError, match="not links or mounts"):
        write_export(dd, "a.csv", "x\r\n")
    assert os.listdir(elsewhere) == []
    assert os.listdir(dd.root / "exports") == []


def test_an_exports_directory_others_can_read_is_refused(dd: DataDir) -> None:
    (dd.root / "exports").chmod(0o755)
    with pytest.raises(ExportError, match="private"):
        write_export(dd, "a.csv", "x\r\n")
    assert os.listdir(dd.root / "exports") == []


def test_an_exports_directory_on_another_device_is_refused_t401(dd: DataDir) -> None:
    other = DataDir(root=dd.root, volume=dd.volume, device=dd.device + 1, inode=dd.inode)
    with pytest.raises(ExportError, match="not links or mounts"):
        write_export(other, "a.csv", "x\r\n")
    assert os.listdir(dd.root / "exports") == []


@pytest.mark.parametrize("fault", ["device", "mode"])
def test_the_open_directory_is_checked_not_just_the_path_t401(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    # With the path check skipped, the open directory's own check must still refuse, before any
    # file is created: a directory swapped in after the path check is never written to.
    monkeypatch.setattr(exports, "ensure_private_subdir", lambda path, device: None)

    def never(*args: object) -> None:
        pytest.fail("a file was written into a refused directory")

    monkeypatch.setattr(exports, "_write_and_link", never)
    target = dd
    if fault == "device":
        target = DataDir(root=dd.root, volume=dd.volume, device=dd.device + 1, inode=dd.inode)
    else:
        (dd.root / "exports").chmod(0o750)
    with pytest.raises(ExportError, match="not links or mounts"):
        write_export(target, "a.csv", "x\r\n")


@pytest.mark.parametrize("failing", ["fsync", "link"])
def test_a_failed_write_leaves_no_file_behind_t403(
    dd: DataDir, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    real = getattr(os, failing)

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError(28, f"No space left: {dd.root}")

    monkeypatch.setattr(os, failing, fail)
    with pytest.raises(ExportError, match=r"^the export couldn't be written") as e:
        write_export(dd, "a.csv", "x\r\n")
    monkeypatch.setattr(os, failing, real)
    assert str(dd.root) not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__
    assert os.listdir(dd.tmp) == []
    assert os.listdir(dd.root / "exports") == []


def test_text_that_isnt_valid_unicode_is_refused(dd: DataDir) -> None:
    with pytest.raises(ExportError, match="valid Unicode"):
        write_export(dd, "a.csv", "\ud800")
    assert os.listdir(dd.root / "exports") == []
