import os as _os

__version__ = "0.1.0"

HARNESS_VERSION = 31


TOOLSET_VERSION = 8

if _os.environ.get("BUCEPHALUS_TESTGUARD") == "1":
    from . import testguard as _testguard

    _testguard.from_env()
