# Bucephalus in an editor (ACP)

`bucephalus acp` speaks the Agent Client Protocol on stdio. The editor starts it and talks to it; you do not run it
yourself.

Install the extra once: `pip install "bucephalus[ide]"` (or rerun `setup.ps1`). Without it, `bucephalus acp` exits 2
and says so.

## What you get

- Each editor thread is a conversation in the console, so a follow-up sees the earlier turns. Its tasks have origin
  `ide`: attended, the same tool policy as a task you type at the console.
- The folder the editor opens must sit inside the config's `root`. It becomes the task's scope; a folder outside
  `root` is refused.
- With `autonomy.plan_required` on, the plan appears in the editor and you approve or reject it there.
- Anything the gate parks for a human asks you in the editor: **Allow once** or **Reject**. There is no "always";
  the next call asks again.
- Stop in the editor pauses the task after the step it is on. It stays in the console, paused.
- The model's working output streams as thoughts; the answer arrives as the message. Files are read and written
  by Bucephalus's own tools and gate, not through the editor.

## Zed

In `settings.json` (Zed: `zed: open settings`):

```json
{
  "agent_servers": {
    "Bucephalus": {
      "type": "custom",
      "command": "C:\\Users\\you\\.bucephalus-venv\\Scripts\\bucephalus.exe",
      "args": ["--config", "C:\\path\\to\\config.yaml", "acp"],
      "env": {}
    }
  }
}
```

Open the agent panel, start a new thread and pick Bucephalus.

## JetBrains

In `~/.jetbrains/acp.json` (AI Assistant: *Add custom agent* opens it):

```json
{
  "agent_servers": {
    "Bucephalus": {
      "command": "C:\\Users\\you\\.bucephalus-venv\\Scripts\\bucephalus.exe",
      "args": ["--config", "C:\\path\\to\\config.yaml", "acp"]
    }
  }
}
```

On macOS and Linux the command is `~/.bucephalus-venv/bin/bucephalus`. Always pass `--config`: the editor starts
the process in the project folder, not in Bucephalus's.
