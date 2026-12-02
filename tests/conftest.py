import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from caster import history


@pytest.fixture(autouse=True)
def _isolated_state_files(tmp_path, monkeypatch):
    """Tests cast and toggle favorites through the real code: keep them off the user's history/favorites/queue."""
    for name in ("HISTORY_FILE", "FAVORITES_FILE", "QUEUE_FILE"):
        monkeypatch.setattr(history, name, str(tmp_path / f"{name.lower()}.json"))
