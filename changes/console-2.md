## Console: saving, schedules, presets, many live tasks, and a page that rests - 2026-12-24 (no HARNESS_VERSION change: no prompt bytes)

- Saving a file from the Files page keeps the line endings it had, also when they are mixed, and a blank first line. It turned every ending into a Unix one.
- What is typed while a file is being saved stays, as an unsaved change, with the cursor where it was.
- Leaving a schedule edit ends it. The next schedule added replaced the one that was being edited.
- A task names a preset only while the models still match it. Switching the model on the Models page kept the label.
- A rename, pin, archive or export that fails says so.
- Deleting the conversation on screen shows the start page and clears its files, also when it was deleted somewhere else. Deleting an empty one says "no records".
- All live tasks share one connection (`GET /stream?task=<id>:<last event>`). Eight live tasks used eight, more than a browser opens to one address, and the page stopped answering. `/tasks/{id}/stream` is unchanged.
- An idle page rests: with nothing running and nobody at the page for a minute, it asks every 30 seconds instead of every 6, and at once when someone is back. Measured on a finished conversation, per minute: 63 requests, 690 timer callbacks and 10 redraws before; 10, 13 and at most 1 after. The spinner is a CSS animation, and stands still under "reduce motion".
- A task outside a conversation shows its real folder and time.
- Sign and Allow stay off until the integrity check has been read, and go off again when it cannot be. They come back with the next check that passes.
- A call that never returned says "no answer" once its run has ended.
- Leaving the graph page always stops its timer. A page opened while the console is still starting stays open.
