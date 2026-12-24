## The agent loop: one clock, one meaning of done, and clean stops - 2026-12-24 (no HARNESS_VERSION change: no fixed prompt text; a failed check is now labelled untrusted)

- **Time is charged once.** Parking, stalling, crashing and running out of budget charged the whole run a second time; finishing did not charge the last step. One place now owns the time that is not yet charged, and every way to stop uses it.
- **A finished task is not started again.** Every client says so and offers a follow-up: a new request in the same conversation, or `steer`. A failed task can still be retried, a paused one resumes, and a GitHub repair round still reopens its task. Pausing or steering a finished task leaves it finished.
- **A task that waits for an answer keeps its question.** Starting it again returns the same question instead of asking twice.
- **A task always ends.** A failing or slow last checkpoint or commit, a crash before the first step, and a crash inside the clean-up no longer leave a task "running".
- **"Done, but not announced" is done** in every client, in evals, in delegation and for GitHub tasks. One function decides.
- **Reading a reply.** A tag inside the text of a file or a program belongs to that text. A fetched file ends at its own closing fence. A file cut at the output limit is not written; the model is told and sends smaller parts. A tool name that is not text gets an error instead of a crash.
- **A checklist the tool refused is not drawn**, so an unknown status no longer crashes the task.
- **The reviewer and the drift check see the plan step that is running**, worked out from the tools and paths used so far, not always step 1.
- **Resuming.** A pause for a new plan keeps what the model had seen, and an older plan is dropped when a new one is approved. Conversation history is shown once however often a task resumes.
- **Trust labels.** A final answer carries the trust of what it was built from. The words of a checker or the judge are marked untrusted; the model sees that label on the failure note.
- **Programs.** `run_code` and `run_command` get at most the time the task has left. `run_code` has a receipt, so a program is not run twice after a crash; if its outcome is unknown, that is what is reported.
