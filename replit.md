# Discord Answer Bot

A Python Discord bot that answers questions in Spanish with an original, dryly sarcastic supercomputer persona.

## Run & Operate

- `uv run python -m discord_bot` — run the Discord bot
- `pnpm --filter @workspace/api-server run dev` — run the API server (port 5000)
- `pnpm run typecheck` — full typecheck across all packages
- `pnpm run build` — typecheck + build all packages
- `pnpm --filter @workspace/api-spec run codegen` — regenerate API hooks and Zod schemas from the OpenAPI spec
- `pnpm --filter @workspace/db run push` — push DB schema changes (dev only)
- Required secrets: `DISCORD_BOT_TOKEN`, `GEMINI_API_KEY`
- Slash commands are synced only to joined servers to avoid duplicate global entries.

## Stack

- pnpm workspaces, Node.js 24, TypeScript 5.9
- Python 3.13, `discord.py`, Google `google-genai` SDK
- API: Express 5
- DB: PostgreSQL + Drizzle ORM
- Validation: Zod (`zod/v4`), `drizzle-zod`
- API codegen: Orval (from OpenAPI spec)
- Build: esbuild (CJS bundle)

## Where things live

_Populate as you build — short repo map plus pointers to the source-of-truth file for DB schema, API contracts, theme files, etc._

## Architecture decisions

_Populate as you build — non-obvious choices a reader couldn't infer from the code (3-5 bullets)._

## Product

- `/preguntar` lets a server member ask the bot a question.
- Mentioning or replying to the bot triggers a text reply; it also participates in `#general` with a 45-second channel cooldown.
- `/llamar` and `/salir` control voice connection; role `Owners:purple_heart:` auto-joins when its member enters voice.
- `/escuchar` and `/callar` toggle voice conversation, limited to the Owners role. Audio is processed in memory and sent to Gemini; the bot writes no local recordings.
- `/probarvoz` checks the TTS and Discord audio output independently from microphone input.
- Spoken replies use Gemini TTS and announce voice joins/listening state in `#general`.
- `/ayuda` lists the bot commands. The application description is updated with the command list at startup.
- Every third reply may contain a mild, situational joke; sensitive topics remain serious and insults never target protected or vulnerable traits.
- Answers prioritize accuracy and clearly state uncertainty; the bot does not have live web access.
- The bot uses a playful, sarcastic voice without slurs, identity-based insults, or imitating a named character.

## User preferences

- The user wants a sarcastic, ironic personality that still prioritizes correct answers.

## Gotchas

- Enable the Message Content Intent in Discord's Developer Portal for mention-based replies.
- Gemini requests use the quota and billing associated with `GEMINI_API_KEY`.
- Voice features require DAVE-compatible receive support, Discord Connect/Speak permissions, ffmpeg, and a writable `#general` channel.
- Conversation context is temporary and isolated by user and channel; it resets when the bot restarts.

## Pointers

- See the `pnpm-workspace` skill for workspace structure, TypeScript setup, and package details
