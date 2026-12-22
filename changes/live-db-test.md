## The local-record check reads a copy - 2026-12-22 (no harness version change)

- `test_the_live_database_has_an_empty_critical_channel` opened the checkout's own `agent.local.db`, which the test sandbox blocks, so the suite failed in any checkout that has one. It now checks a copy.
