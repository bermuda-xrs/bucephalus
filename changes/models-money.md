## Model calls: errors, prices and token counts - 2026-12-23 (no HARNESS_VERSION change: no prompt bytes)

- **Claude setup.** `temperature` is never sent to a Claude model, by the API adapter or the `claude` program, whatever the config says. The current library has no such argument, so a config without `accepts_temperature: false` crashed on its first call. The lowest `anthropic` version is now 0.122; 0.40 lacks the fields the adapter sends.
- **Failed answers.** An error in mid-answer, or a stream that ends without its finish signal, is a failed call for OpenAI-style, Ollama and Claude models. It is tried again only when nothing had arrived yet. In native tool mode an empty reply, or one cut at the output limit, no longer finishes the task.
- **Refusals.** An OpenAI refusal or content filter is reported as a refusal and is not retried.
- **Stalls.** Normal and live speed are both counted in streamed pieces, so hidden thinking no longer makes a healthy answer look stalled. Replies under 24 pieces set no normal speed.
- **Prices.** Cached OpenAI tokens are counted once. A paid model with no known price is charged at the highest known price, marked as an estimate, and the user is told once per task in the console, the terminal, `bucephalus notifications` and Telegram. Subscriptions and local backends stay free, and a price set in the config (0 included) always wins. `opus`, `sonnet` and the other tier names use the model that the live list or the `claude` program named; offline, the newest in the price table. Claude Opus 5.6 and Sonnet 5.6 are in the table.
- **Cache-hit figure.** It now includes tokens written to the cache, in the run ledger, the task metrics and the usage page.
- **Room to think.** With `thinking: adaptive`, a request to an OpenAI-style or Ollama model may use the whole `max_output_tokens`, so a short review has tokens left for its answer. `thinking: disabled` keeps the small limit.
- **Token estimates** adjust for tier names such as `opus`.
- **Keys.** Spaces and line breaks around a key are removed when it is saved and when it is read, and known keys are removed from model error text.
- **Your own Ollama.** Port 11434 is refused for OpenAI-style and Claude addresses too.
