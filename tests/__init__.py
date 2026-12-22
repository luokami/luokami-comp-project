"""Keep offline tests away from local configuration and the live database."""
from pathlib import Path
from unittest.mock import patch

with patch.object(Path, "mkdir"), patch.object(Path, "exists", return_value=False):
    from server import config

config.DB_PATH = ":memory:"  # store.init_db runs on import, before individual fixtures
