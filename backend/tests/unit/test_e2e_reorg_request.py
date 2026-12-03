"""The E2E harness's one request from a spec while the app runs (`harness.app_under_test._serve_reorg`,
#611): it reads one stdin line and always answers with exactly one JSON line on stdout, so the spec never
waits for nothing. The node and the reorg itself are stand-ins here (the reorg against a real node is in
tests/integration/test_harness_reorg_regtest.py). Synthetic data only."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest

from harness import app_under_test as aut
from harness import reorg

CHAIN = reorg.ReorgChain("aa" * 32, "bb" * 32, "cc" * 32, "bcrt1qwallet", "bcrt1qunknown")
NODE: Any = object()  # never called: `reorg.reorg` is replaced in each test


def _serve(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stdin: str) -> list[Any]:
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    aut._serve_reorg(NODE, CHAIN)
    out = capsys.readouterr().out
    return [json.loads(line) for line in out.splitlines()]


def test_a_reorg_request_answers_with_the_new_tip_611(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple[Any, reorg.ReorgChain]] = []

    def done(node: Any, chain: reorg.ReorgChain) -> reorg.Reorged:
        calls.append((node, chain))
        return reorg.Reorged(110, "dd" * 32)

    monkeypatch.setattr(reorg, "reorg", done)
    assert _serve(monkeypatch, capsys, "reorg\n") == [
        {"reorged": {"tip_height": 110, "cospend_block": "dd" * 32}}
    ]
    assert calls == [(NODE, CHAIN)]


@pytest.mark.parametrize("stdin", ["", "reorg", "reorg now\n", "REORG\n", "\n"])
def test_anything_but_the_one_request_is_refused_without_a_reorg_611(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stdin: str
) -> None:
    """EOF, a line with no newline, and any other line: one error answer, and no reorg."""

    def never(node: Any, chain: reorg.ReorgChain) -> reorg.Reorged:
        raise AssertionError("no reorg without the request")

    monkeypatch.setattr(reorg, "reorg", never)
    assert _serve(monkeypatch, capsys, stdin) == [{"error": "the harness takes one request, `reorg`"}]


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("the reorg runs once"),
        ValueError("not enough values"),
        KeyError("result"),
        OSError("refused"),
    ],
)
def test_a_failed_reorg_still_answers_once_naming_the_failure_611(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: Exception
) -> None:
    def broken(node: Any, chain: reorg.ReorgChain) -> reorg.Reorged:
        raise failure

    monkeypatch.setattr(reorg, "reorg", broken)
    (answer,) = _serve(monkeypatch, capsys, "reorg\n")
    assert answer == {"error": f"the reorg failed: {type(failure).__name__}: {failure}"}


def test_only_one_line_is_read_611(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A second request isn't served: the thread answers the first, then ends."""
    monkeypatch.setattr(reorg, "reorg", lambda node, chain: reorg.Reorged(110, "dd" * 32))
    answers = _serve(monkeypatch, capsys, "reorg\nreorg\n")
    assert answers == [{"reorged": {"tip_height": 110, "cospend_block": "dd" * 32}}]
