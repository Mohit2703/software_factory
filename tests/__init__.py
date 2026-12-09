"""Point the factory at a throwaway state root before anything imports `factory.config`.

`config.RUNS` and `config.DB_PATH` are fixed at import time from FACTORY_STATE. Without this, any test
that submits a ticket through a real Driver writes into the repo's own runs/ (it overwrote runs/T-1/brief.md).
"""

import atexit
import os
import shutil
import tempfile

_state = tempfile.mkdtemp(prefix="factory-test-state-")
os.environ["FACTORY_STATE"] = _state
atexit.register(shutil.rmtree, _state, ignore_errors=True)
