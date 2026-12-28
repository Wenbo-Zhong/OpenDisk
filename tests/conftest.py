"""Keep on-disk recovery records out of the signed-in user's profile during tests."""
from tempfile import TemporaryDirectory

import pytest


@pytest.fixture(scope="session", autouse=True)
def temporary_opendisk_profile():
    with TemporaryDirectory() as folder, pytest.MonkeyPatch.context() as patch:
        patch.setenv("LOCALAPPDATA", folder)
        yield
