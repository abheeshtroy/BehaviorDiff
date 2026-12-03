"""Identity tests log at ERROR only: the matcher's warnings are expected in the hard cases.

Scoped to this directory and restored afterwards, so tests elsewhere that
capture warnings still see them.
"""

import logging
from collections.abc import Iterator

import pytest
import structlog


@pytest.fixture(autouse=True)
def _quiet_structlog() -> Iterator[None]:
    previous = structlog.get_config()
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))
    try:
        yield
    finally:
        structlog.configure(**previous)
