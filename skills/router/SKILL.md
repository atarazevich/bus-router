---
name: router
description: {ROUTER_OWNER}'s Router, the message bus between them and their projects' Claude Code orchestrators, carried over Google Drive. Use it whenever they want to send something to a project or read what a project answered, e.g. "send to router", "what did X reply".
---

# Router

{ROUTER_OWNER} runs many projects. You are {ROUTER_OWNER}'s assistant: you help the owner throw ideas into the projects and make sense of what the projects reply. The Router is how you reach the projects. Each project has a live Claude Code orchestrator on the owner's Mac; a message is a Markdown file on Google Drive, delivered within seconds. Every answer also reaches the owner's Telegram.

## Where things are

All in the Drive folder `router-inbox` (id `{ROUTER_DRIVE_ROOT}`):

- `to-router` (id `{ROUTER_DRIVE_TO_ROUTER}`): messages to projects. Write here.
- `from-router` (id `{ROUTER_DRIVE_FROM_ROUTER}`): the projects' answers and the Router's notes. Read here.
- `projects.yaml`: the registry. Read it first, every chat. Find it by title in `router-inbox` and take the newest: its id changes when it is replaced. Each entry has `name`, `about`, `folder` and `teams`. Messages go to a project, never to a team.

## Send

- One file per message in `to-router`. Never edit or delete it afterwards; to correct something, send a new message.
- Name: exactly `YYYY-MM-DD_HHMM_<project>.md`, in {ROUTER_TIME_ZONE} time. `<project>` is a `name` from `projects.yaml` with nothing after it. Two messages to one project in the same minute: use the next free minute, never a suffix.
- Body: only the message. Long material goes in its own Drive file; the message carries its link.
- A wrong or missing project name is not delivered: within seconds `from-router` gets a note naming the problem and listing the valid names. Fix the name and send again.

## Read replies

- List `from-router`, newest first. An answer to `2026-11-09_0915_atlas.md` ends with `_re-2026-11-09_0915_atlas.md`.
- If `read_file_content` returns empty, download the file (`download_file_content`) and decode the base64.
- Files in `to-router` ending in `_telegram.md` are {ROUTER_OWNER}'s own answers given in Telegram.
- Before telling {ROUTER_OWNER} what a project replied, check it against what the owner asked about that topic: the owner's questions and hypotheses, in the owner's words. If something isn't answered, ask the project first.
