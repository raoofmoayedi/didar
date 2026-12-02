"""Keep test-only work cheap without changing production settings or coverage."""

import pytest
from django.contrib.auth.hashers import PBKDF2PasswordHasher, PBKDF2SHA1PasswordHasher


def pytest_addoption(parser):
    parser.addoption(
        "--real-password-cost",
        action="store_true",
        help="Use the unmodified Django PBKDF2 work factor in authentication tests.",
    )


@pytest.fixture(scope="session", autouse=True)
def fast_test_password_hashes(pytestconfig):
    # Our account tests assert authentication, password changes, session rotation
    # and authorization. They do not benchmark password cracking resistance.
    # Keep the actual hashing algorithm and Django's verification flow, reducing
    # only the costly iteration count for the duration of this pytest process.
    if pytestconfig.getoption("--real-password-cost"):
        yield
        return
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(PBKDF2PasswordHasher, "iterations", 1000)
        patch.setattr(PBKDF2SHA1PasswordHasher, "iterations", 1000)
        yield
