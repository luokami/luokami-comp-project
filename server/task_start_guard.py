"""Shared admission lock; never hold it during paid work or record processing."""
import threading


start_lock = threading.Lock()


def legacy_running():
    # Lazy import avoids the pipeline/blind-review/router import cycle.
    from .pipeline import RUNNERS
    return any(not runner.done and runner.params.get("_legacy_review")
               for runner in tuple(RUNNERS.values()))
