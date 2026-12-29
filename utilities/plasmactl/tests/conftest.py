import pytest

from plasma_cli import api


@pytest.fixture(autouse=True)
def _new_opener():
    """The opener lives as long as its process; each test replaces it."""
    api._opener.cache_clear()
