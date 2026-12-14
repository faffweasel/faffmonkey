---
name: dreaming
description: Dreams written overnight to memory/dreams/ by a cron job. Use for the morning briefing. If the user asks about dreams, read memory/dreams/. Never run it in conversation.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
timeout: 600
---

## When to use

The dreaming cron job runs `run` by itself. Never run it in conversation. If the user asks about dreams, read `memory/dreams/`.

## Morning briefing

Read today's file in `memory/dreams/`, which holds last night's dreams. Share only what is worth mentioning. Stay quiet if there is no file or nothing worth sharing.
