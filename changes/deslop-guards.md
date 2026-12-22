## Fewer pointless guards - 2026-12-23 (no harness version change)

- Removed `getattr` and `hasattr` fallbacks on fields that our own config, context, task and tool classes always define. In the policy gate, a misspelled field used to mean "no check"; it is now an error.
- Removed a catch-all that hid a broken library list from the tool manual, and `type: ignore` tags that no type checker reads. Behaviour is unchanged.
