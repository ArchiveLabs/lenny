import sys
from pathlib import Path

# `scripts/` holds the operator CLI, which is worth testing like any
# other code path an operator depends on.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest


@pytest.fixture(params=["asyncio"])
def anyio_backend(request):
    return request.param

def pytest_addoption(parser):
    """`--lenny <url>` points the browser tests at a running node.

    Registered here because pytest only collects addoption hooks from conftest
    files. Without the flag those tests skip, so the default suite stays
    hermetic.
    """
    parser.addoption("--lenny", action="store", default=None,
                     help="base URL of a running Lenny node for browser tests")


@pytest.fixture(autouse=True)
def _forget_open_library_answers():
    """The Open Library guard is one per process and serves fresh answers from memory,
    so without this one test's answer would stand in for the next test's call."""
    yield
    from lenny.core.upstream import open_library
    with open_library._lock:
        open_library._stale.clear()
        open_library._failures = 0
        open_library._open_until = 0.0
