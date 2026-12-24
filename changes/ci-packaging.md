## CI and setup - 2026-12-24 (no HARNESS_VERSION change: no prompt bytes)

- The actions that CI takes from outside are named by their exact commit, so a moved tag cannot change what runs. Updating one
  means changing the commit and the version beside it.
- The checks may only read the repository, and the checkout leaves no token behind for the code it runs.
- `setup.ps1` takes its list of libraries from `pyproject.toml` and brings them to the newest allowed versions, as CI does.
  Run it again now and then: older versions on one PC have hidden failures before.
- The test for closing the window with an open stream no longer fails on a busy PC.
