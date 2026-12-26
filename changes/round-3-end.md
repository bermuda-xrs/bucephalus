## Third review close - 2026-12-27 (HARNESS_VERSION 32; the prompt digest is that of 31)

- HARNESS_VERSION 32 closes a third review, of what version 31 had changed. It found 34 things. All but one part are fixed,
  each with a test: without a skill in use a task now starts without a search through the whole history, but with one in
  use the search still grows with it.
- The fixed prompt text is the same as in 31. A run can still end differently: the pytest check passes only when pytest
  reached its end, and a program's version of a database that is open elsewhere is not written back.
- Version 31 can open data from 32. After a rewind of the conversation it shows the model only the newest part.
