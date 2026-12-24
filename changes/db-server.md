## Database and server: records that hold together, deletes that finish, clear answers - 2026-12-24 (no HARNESS_VERSION change: no prompt bytes)

- **One task, several programs.** Two programs that write to one task's record at the same moment both get through, and
  the hash chain stays valid. Before, one of them failed, and its run ended as crashed (D1, Z65).
- **A change and its record are saved in one step** for a new task, a status, time spent, a task opened again, a comment,
  a session, a plan drafted, approved or rejected, a message with its conversation, approvals undone by a rewind, and a
  delegated task with its tool limits. A crash in between leaves neither (Z15).
- **A busy database is waited for**, also in two cases where SQLite answers at once: a read still open in the same
  program, and a new database that another program is still making (D9).
- **An old database is upgraded once, by one program, in one step.** A second program waits for it, and a crash halfway
  leaves the old database as it was (Z26). The same step puts tasks from before the search index into it (D16).
- **A start no longer reads the whole search table** (50,500 rows: about 80 ms before, 1 ms now) (D7).
- **The console checks only new records during a run** (100,000 records: about 970 ms per check before, 50 ms now). It
  reads everything again when an old record was changed or removed, every 30 seconds (less often when that takes long),
  and each time you open Integrity (D8).
- **Deleting a conversation** also deletes the cached summaries of its tool results, its notices, its boards, and copies
  of its text that the database had kept in unused space. Read-only checkpoint files on Windows go too. What could not be
  deleted at that moment is deleted at the next start, and the console says so. The question before a delete and the
  README list what goes and what stays (D3, D4).
- **Finished stays finished.** Pause works only on a running task and says why otherwise; a comment on a failed or halted
  task no longer turns it into a paused one (D11, D15). Watching a finished task ends after a few seconds (D12).
- A task that runs in another program is reported as busy, not as failed (D10). A model cannot be switched in the
  moment a run starts (D13).
- **Shortened evidence** drops the lines without ids first (D5). Two texts that differ only in capitals or indentation
  each get their own summary, and so does each model (D6).
- **Memory:** Accept takes only the text you were shown, in the console and with `bucephalus memory --accept
  <fingerprint>`; `bucephalus memory` prints the fingerprint (Z45). When memory is busy, the answer says so (Z46).
- **Search** says which words it left out because they are too short or too common, on the command line and to the model
  in the result of `find` (Z27).
- **Broken input gets a clear answer** from every route instead of an internal error, and the console shows it as a
  sentence. A budget that is not a number makes no task (Z4). One broken link no longer hides a folder (D14).
- **Access:** the token is read from the request headers only, never from the address, and is left out of the server log
  if an old link still carries it (Z17). The login check looks at the path the server uses and at the whole Host header,
  whatever version of the web framework is installed (Z19).
- Closing the console or the app while a task is still writing no longer crashes the program. Closing waits for the call in
  flight; before, Python could end at once. Saved records were never at risk.
