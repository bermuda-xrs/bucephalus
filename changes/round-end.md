## Review round close - 2026-12-25 (HARNESS_VERSION 31; the prompt digest is that of 30)

- HARNESS_VERSION 31 closes the review round that began on 2026-12-23. A review of the whole code found 256 things, and a
  second review by fresh readers, of what the fixes had changed, found 68 more. All are fixed, each with a test.
- The fixed prompt text is the same as in 30. What a model reads can still differ: cut text says that it was cut, a refused
  or lost call is named, a check says why it failed, and a retry names the failure before it. So a run on 31 does not
  compare exactly with one on 30.
- The Changes view and `bucephalus diff` keep the calls of each run apart when a task ran more than once.
- The Config page names the file and the line of a damaged config, and no text from it.
