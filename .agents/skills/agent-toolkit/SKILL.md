---
name: agent-toolkit
description: Start here for any Intel Agent Toolkit question asked from the Toolkit Manager root: installing or removing it, its settings, connecting agent code to LiteLLM, Redis, pgvector, Agent Sandbox or OpenShell, or debugging it. Points to the toolkit's own skills in ext/enterprise.agent-toolkit/.
---
# Intel Agent Toolkit (pointer)

The Agent Toolkit keeps its assistant guidance in its own repository, which `init agent-toolkit` downloads into `ext/enterprise.agent-toolkit/`. This skill only points there.

1. Check (read-only): `ls ext/enterprise.agent-toolkit/AGENTS.md`.
2. If it exists, read `ext/enterprise.agent-toolkit/AGENTS.md` and follow it, using the skill in `ext/enterprise.agent-toolkit/.agents/skills/` that fits the request. This directory (the Toolkit Manager root) is `<root>` in those files.
3. If `ext/enterprise.agent-toolkit/` is missing, the toolkit is not initialised yet. `./toolkit_manager.sh init agent-toolkit` downloads it and adds `env/<env>/config.agent-toolkit.yaml`. It changes files, so ask the user first, then go to step 2.
4. If the directory exists but has no `AGENTS.md`, the pinned toolkit revision is older than the guidance. Use https://github.com/intel/agent-toolkit/blob/main/AGENTS.md and tell the user it may not match their revision.

Until you have read the toolkit's AGENTS.md: run only read-only checks, never print secret values, and ask before `install`, `teardown`, `init` or anything else that changes the cluster or files.
