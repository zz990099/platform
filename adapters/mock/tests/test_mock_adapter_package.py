"""Package-local checks for the in-memory mock adapter."""

from __future__ import annotations

import pytest

import mock_adapter

pytestmark = pytest.mark.unit


def test_mock_adapter_exports_version() -> None:
    """The package exposes one locked version."""
    assert mock_adapter.__version__ == "0.1.0"
    assert mock_adapter.__all__ == ["__version__"]
