## Plans, boards and approvals - 2026-12-24 (no HARNESS_VERSION change: only the reviewer's request changed, not the agent's prompt)

- You see the whole action before you decide. A long argument is shown in full in the console, the command line, the
  terminal screen, Telegram (in numbered messages, up to 24,000 characters) and the editor link.
- The reviewer reads every argument whole and is told when older evidence was left out. An action too long for it goes
  to you.
- A model does not review its own actions. The models that really answered are compared at each review, also after a
  plan-limit switch. When they are the same, the action waits for you and says why. Saving a preset with one model in
  both roles asks first; applying one or switching to one says so.
- One approval gets one decision and is used once, also with two processes. The command line and the terminal screen
  say when your answer came too late. An approved merge now has the same protection as an approved push.
- What you were asked is recorded, and an approval that no longer matches its record is not carried out. You are told,
  and asked again if it is still needed. Approvals from before this version have no record, so they are asked for again.
- Pausing a board stops it before the next item. Resuming goes on from there.
- A board step waits for the steps it depends on, whatever the order of the list. If one of them is blocked, or can
  never be done, the step is blocked too and says why.
- Steps whose folders differ only in upper and lower case take turns.
- You can run the task of a paused board item yourself; the board uses its result.
- A board that ends with an unexpected error is marked as failed and counts against `limits.max_retries`.
- A plan with two steps of the same number is refused.
- Drafting a plan no longer makes other running tasks read-only.
- An approved plan cannot be rejected; pause or steer the task instead. Drafting the same plan again keeps its approval
  and, for a board, what is already done.
- Edits sent with an approval (`{"id": "2", "intent": "..."}`) are now part of the approved plan. An edit that cannot be
  applied approves nothing.
- Limiting a scheduled or channel task further keeps its ban on MCP tools, and a ban on a family of tools cannot be
  lifted later.
