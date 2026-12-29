---
name: login
description: Sign this machine in to Topogy so the skills library can install and keep itself up to date.
disable-model-invocation: true
allowed-tools: Bash(python3 *)
---

Run this and show the user its output verbatim, with nothing added:

```bash
python3 "${CLAUDE_SKILL_DIR}/../../hooks/topogy_login.py" start "${CLAUDE_PLUGIN_DATA}"
```

If that output has no sign-in link, stop there.

Then run this and show its output verbatim, with nothing added. If it says it's still waiting, run it again:

```bash
python3 "${CLAUDE_SKILL_DIR}/../../hooks/topogy_login.py" wait "${CLAUDE_PLUGIN_DATA}"
```
