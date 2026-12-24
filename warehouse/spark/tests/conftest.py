import sys
from pathlib import Path

import pytest

pytest.importorskip("pyspark")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "jobs"))

from metrics_daily import get_spark  # noqa: E402


@pytest.fixture(scope="session")
def spark():
    session = get_spark()
    yield session
    session.stop()
