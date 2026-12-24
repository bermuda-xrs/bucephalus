## Telegram, web pages, the ChatGPT sign-in and the GitHub queue keep going after a failure - 2026-12-24 (no HARNESS_VERSION change: no prompt bytes)

- The Telegram bot keeps running when Telegram cannot be reached. It waits, tries again, and you are told once per break.
- A Telegram message that cannot be sent is tried again up to `limits.max_retries`, and you are told at every retry. It no
  longer stops the tasks behind it. The same holds for a task that cannot start.
- A task you approved in Telegram goes on after a restart of the bot, and when Telegram refuses the reply to the button.
- The bot hears messages again after a quiet week, when Telegram may start with lower message numbers.
- The question of a child task is shown in Telegram and in the editor, and can be answered there. The parent then goes on.
- Revoke in the console also works for a sender who is in the config. The refusal stays until you allow the sender again.
- The text of a failed Telegram request no longer holds the address of the request.
- `web_fetch` connects to the very address that was checked, for each redirect, for `robots.txt`, and through a proxy. More
  kinds of non-public addresses are refused. The name in the certificate is checked as before.
- When a site asks for more than 60 seconds between two pages, the page is skipped, and you are told what the site asked for.
- Pages without closing tags are read. The hash of a page is of the page as it arrived.
- A renewed ChatGPT sign-in is saved in one step, and two programs renew it one after the other. Signing out while it is
  renewed keeps you signed out. A server that asks us to wait no longer ends the sign-in.
- The local sign-in page answers each visitor separately, and only the answer that belongs to the sign-in counts.
- The editor link says which parts of a prompt were not used, and passes on links to files. After an error the session is
  free again and you see the reason.
- A GitHub task that breaks is retried with growing waits up to `limits.max_retries`. You are told at every retry, and the
  tasks after it run.
- A GitHub event that finds five tasks waiting is kept and started later. You are told once. Each person on the trigger list
  has room for 20 events; nothing of anyone else is kept.
- When more comments join a waiting repair round, the task names the file of each one.
