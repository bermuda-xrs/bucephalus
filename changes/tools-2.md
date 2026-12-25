## Tools, plans and approvals, second round - 2026-12-25 (no HARNESS_VERSION change: no prompt bytes)

- A rewind goes to the checkpoint that you choose, also when the task ran more than once. Each run counts its steps from
  0 again, so one step number can stand for several checkpoints. `bucephalus rewind <task> --list` now shows a number
  and a time for each one, and `--at NUMBER` picks it. `--step N` still works when only one checkpoint has that step;
  otherwise it changes nothing and names the numbers to choose from. The console shows the time where a step occurs
  twice. Tasks from before this version list and rewind in the same way.
- A rewind withdraws every unused approval that was asked for after the checkpoint, whichever run asked, and also those
  of a part that the task handed out after it. An approval that was asked for before the checkpoint stays valid.
- A rewind gives back every byte of a file. Line endings no longer change when the project has a `.gitattributes`.
  Checkpoints made by an older version keep the line endings that they were saved with.
- The names inside an object argument of a tool are checked like the values: for text that came from outside, and for
  paths outside the task's scope. Ordinary field names such as `title` or `Due date` are not affected.
- In git mode, a board item is done only when its work is merged. If its commit or its merge fails, the item is tried
  again or blocked, and you are told why and in which folder or on which branch the work is.
- Running a board with blocked items again starts those items again. If none of them can go on, no retry is used, and
  you are told to raise `limits.max_retries` or to make a new plan.
- Correcting a scheduled task while it works no longer stops its schedule.
- When you refuse an action and the run then crashes, the model is told of the refusal when the task goes on.
- A tool result that cannot be written out, such as a number with thousands of digits, is an error that the model sees.
  It no longer ends the run.
- `bucephalus exec` prints only the command that works when a task pauses with nothing to approve.
- A required argument of an MCP tool is shown to the model as required, also when its name has a hyphen.
- A task whose record is found damaged before its run opens ends as failed, with the reason `integrity_halt`, like one
  whose damage is found later. A finished task stays finished.
