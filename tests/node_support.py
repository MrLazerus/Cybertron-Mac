"""Running the web UI modules under Node in tests."""

from pathlib import Path

# Leaves out only Node's ExperimentalWarning that localStorage is unavailable without --localstorage-file.
NODE_FILTER = ("--require", str(Path(__file__).resolve().with_name("node_storage_warning.cjs")))
