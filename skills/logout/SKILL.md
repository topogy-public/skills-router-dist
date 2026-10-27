---
name: logout
description: Sign this machine out of Topogy. The skills library stops updating until the next /skills-router:login.
disable-model-invocation: true
allowed-tools: Bash(python3 *)
---

Run this and show the user its output verbatim, with nothing added:

```bash
python3 "${CLAUDE_SKILL_DIR}/../../hooks/topogy_login.py" logout "${CLAUDE_PLUGIN_DATA}"
```
