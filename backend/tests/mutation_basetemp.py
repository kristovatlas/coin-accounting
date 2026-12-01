"""A temporary directory of its own for each pytest run during mutation testing (#499).

mutmut runs the tests in several forked children at once, each calling `pytest.main` in-process.
Without `--basetemp`, each run takes the next numbered directory under the user's shared pytest
root and deletes the oldest ones, so a run could delete another's directory while that run was still
using it. A test that failed that way counted as a kill, and a mutant no test catches went unlisted.

`mutation-pytest.ini` loads this plugin, so only mutation runs use it, and `make test` is unchanged.
A run given `--basetemp` keeps it. pytest empties a given basetemp when the run starts but leaves it
in place at the end, so this plugin removes only the directory it created, at the end of the run.
"""

from __future__ import annotations

import shutil
import tempfile

import pytest

_own: list[str] = []


# tryfirst: the tmp_path factory reads `basetemp` in pytest's own `pytest_configure`.
@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    if config.option.basetemp is None:
        config.option.basetemp = tempfile.mkdtemp(prefix="coinacct-mutation-")
        _own.append(config.option.basetemp)


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config: pytest.Config) -> None:
    if _own and config.option.basetemp == _own[-1]:
        shutil.rmtree(_own.pop(), ignore_errors=True)
