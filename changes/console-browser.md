## The console is tested in a real browser; page races and lost text fixed - 2026-12-23 (no HARNESS_VERSION change: no prompt bytes)

- `tests/test_browser_console.py` drives the console in the Chrome or Edge already installed: every page, a task in every state, and the main buttons. Any page error or failed request fails the test. CI runs it on Ubuntu; elsewhere it runs when Playwright is installed.
- A running task outside a conversation is updated in place. It reopened itself every two seconds and closed any page that was open.
- Unsaved edits in Files are asked about before another task opens or the tab closes.
- An answer that arrives after the user moved on no longer replaces the page they moved to.
- Sending twice makes one task, and text typed while a message is sent stays.
- A comment being typed, and the focus, survive a refresh.
- Allowing something that was already decided says so. A signed plan that did not start has a Run button. A task outside a conversation updates after a decision.
