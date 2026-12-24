## Damaged records are found, and a deletion and a start no longer cross - 2026-12-25 (no HARNESS_VERSION change: no prompt bytes)

- A record that cannot be read is reported as a break in its task's chain, with its number. Before, one such record stopped the whole check, so no other finding was shown. A task with such a record is stopped when it starts, like after any other break.
- Reading a damaged record says that it is damaged and names `bucephalus verify`.
- The check now covers the very text and form in which a record is stored, not only what it means. Records from every earlier version still verify, and a long record is checked no slower than before.
- A record with numbered names, such as 9 and 10, no longer counts as changed.
- A task that starts while it is being deleted is either deleted and never runs, or runs and is not deleted, and you are told which. The same holds when a new task joins the conversation, or a finished one is steered, at that moment. Other tasks can go on writing while a long record is checked before its deletion.
- A task that you delete while a check is running is no longer reported as "history rewritten". A task that disappears in any other way is reported at once, also when it had no checkpoint yet.
- The console notices a changed record also while another part of the program is reading.
