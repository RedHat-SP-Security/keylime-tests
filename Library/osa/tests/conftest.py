import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from osa import token_factory  # noqa: E402  pylint: disable=wrong-import-position


@pytest.fixture(scope="session")
def minted(tmp_path_factory):
    """One fixture set (ES256) shared by the tests: (directory, manifest)."""
    out = tmp_path_factory.mktemp("fixtures")
    manifest = token_factory.mint_fixtures(str(out))
    return str(out), manifest
