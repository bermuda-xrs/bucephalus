## Rewind and checkpoints: nothing lost in silence, and much less to store - 2026-12-26 (no HARNESS_VERSION change: no prompt bytes)

- Undoing a rewind first saves what is there. Work done after the rewind comes back with a second `rewind --undo`, and the
  command says so. A rewind of only the conversation no longer hides the undo of an earlier rewind of the files.
- A rewind deletes or replaces only files that it saved just before. A file that could not be read, is too big, or is open in
  another program stays as it is and is named. Files that the checkpoint could not hold and that are gone now are named too.
- The files of a git repository inside the task's folder are saved and rewound like all others. Its `.git` folder is left alone
  and named.
- Installed packages (`node_modules` and Python environments) are no longer saved in checkpoints. A rewind leaves them in place
  and names them.
- A checkpoint that took longer than 120 seconds no longer stops all later ones: the next one goes on where it stopped. After
  three in a row that took too long, the task tries no more in that run. `rewind` says why a task has no checkpoints.
- A rewind that stops half way, for example on a full disk, can be undone.
- A task that changes nothing makes no checkpoint. The first checkpoint of a folder with 1,000 files took 2 seconds in place of
  10, and left 49 files on disk in place of 1,047.
- The list of changes of a task starts the same few git programs for any number of checkpoints.
- The conversation stored with each checkpoint holds only what is new since the one before. Everything that older versions stored
  still loads. An older version can open a task made by this one and rewind its files, but after a rewind of the conversation it
  shows the model only the newest part.
- What you change while a task waits for your approval is saved before the approved action runs.
