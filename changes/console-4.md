## Console: one click does one thing, and only to what you see - 2026-12-25 (no HARNESS_VERSION change: no prompt bytes)

- "Allow this once" and "Refuse" on a delegated task or on an item of a run board now start the task that waits for it. Before, both stayed paused while the page said "It carries on". The page now says so when a task does not go on, and why.
- A double click on "Draft a plan" makes and pays for one plan, also when two windows ask at the same moment. A double click on "Sign and run", "Run", "Resume", "Send back" or "Allow this once" is quiet instead of an error.
- "Draft a plan" on a task outside a conversation shows that it is at work.
- While a conversation loads, or when it cannot be loaded, the page no longer shows the one before it. Pin, archive, merge, export, rename and send wait until it is there, and there is a button to try again.
- When you keep an unsaved edit, Files goes back to the task of that edit, and saving records it on that task. Before, the page was blank and the edit could be recorded on another task.
- The secret of a new webhook is kept until it was on the screen. Before, it was lost when you opened another page too soon.
- An open Rewind or Changes box no longer stops updates in other conversations.
- A link shows its real address in two more cases in which its text looked like another address. An underscore or a star after a link no longer breaks it.
- A Markdown file with very many brackets no longer freezes the page.
- Importing a suite says in plain words which file has a wrong type or names a check that does not exist, and refuses two files with the same key. Nothing is imported then.
- A program that connects to the live stream of a task again gets everything after the last recorded event, also the end. Live output no longer carries a number of its own.
- One damaged record no longer takes the graph, its conversation or the live output of the other tasks down. The damaged task says what is wrong with it.
- A task that is started again is followed live also when its old connection closes at that moment.
