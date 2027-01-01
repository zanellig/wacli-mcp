# Changelog

All notable changes to wacli-mcp are listed here, newest first. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html). While the version is below 1.0, a minor release can change behavior; each change below says so when it does.

Every release has a page with these notes on the [releases page](https://github.com/zanellig/wacli-mcp/releases).

## [Unreleased]

### Changed

- New messages reach wacli's local copy as they arrive. While a session is open, the server runs `wacli sync --follow` in the background, one for all sessions, and stops it when the last one closes. Until now it ran a short sync before a read, at most once a minute.
- `WACLI_MCP_SYNC` turns the sync on or off. The old name, `WACLI_MCP_SYNC_BEFORE_READ`, still works. `WACLI_MCP_SYNC_MAX_AGE_SECONDS`, `WACLI_MCP_SYNC_IDLE_EXIT_SECONDS` and `WACLI_MCP_SYNC_TIMEOUT_SECONDS` have no effect any more.
- `whatsapp_status` reports the sync under `sync`, instead of `syncs_before_reads` and `last_pre_read_sync`.

### Fixed

- Transcription on Windows no longer opens a console window. When wacli-mcp was installed in a virtual environment, as uv and pipx do, one opened each time the shared transcription service started, and closing it stopped the service.
- A date in `before` or `after`, such as `2026-12-24`, is the start of that day in your time zone, and `after` includes the whole day. It was midnight UTC, so in Buenos Aires the messages of one day left out its last three hours.
- No tool returns a part of a result. One longer than `WACLI_MCP_MAX_OUTPUT_CHARS` was cut in the middle of its JSON. It is now an error that names the setting.
- Paging back through a chat with `before` no longer skips messages. WhatsApp times are whole seconds, so when a page ended between messages of the same second, such as photos sent together, the next page left out the rest of them. `list_messages` now returns all of that second, which can be a few messages more than `limit`. When the messages are too long for one result, it returns fewer of them and says that there are more.
- A message's `text` is only what its sender wrote. It started with the message being replied to, and only the first line of that was marked with `>`. When you replied to a longer message, the other person's remaining lines read as your own words. The quoted message is now in `reply_to_id`, `reply_to_sender_jid` and `reply_to_text`. The message a reaction is for is in `reaction_to_text`, and the reaction's `text` is empty.
- `send_text` and `get_media` refuse a phone number that isn't complete and international, because it could be someone else's. `(51) 91234-5678`, a number in Brazil, went to `+51 912 345 678` in Peru. A number needs `+`, a country code in use, a length that a complete number can have in that country, and none of the digits that are dialled only inside it, such as the 0 in `+44 (0)20 7946 0958`. The error says which of these is wrong. This changes behavior: write `5491112345678` as `+5491112345678`. Short numbers such as `+690 3101` in Tokelau now work.
- A read no longer takes 45 seconds when many messages are waiting, and those messages arrive. The sync before a read was stopped after 45 seconds, and the next one had to continue from there, so a store that was weeks behind stayed behind. `search_contacts` no longer waits for messages at all.
- `send_text` waits up to 15 seconds for a store that another wacli command has locked, instead of failing at once.
- `list_messages` and `search_messages` return an empty `messages` list when nothing matches. They returned `null` with wacli's internal paging fields. `list_chats` and `search_contacts` return an empty list instead of `null`.
- `send_text` says "Nothing was sent" only when wacli can't have sent anything. An error of the system after wacli had started could count as a missing wacli, or say nothing about the outcome, so an agent could send the message twice. It now also says it when a `wacli sync --send-spacing` of yours was too busy to take the message in time.
- When a wacli command fails, the error says what went wrong and what to do about it. It was the exit code followed by wacli's raw JSON. For example, `get_message_context` with an unknown id says "No message with this id in this chat" instead of "sql: no rows in result set".
- `send_text` says "Nothing was sent" when wacli failed before it could send. It said the outcome may be unknown after every failure.
- The read tools refuse a blank `chat`, `sender`, `before`, `after`, `query` or `message_id`. wacli took a blank filter as no filter, so `list_messages` and `search_messages` could read every chat. To search everything, leave the parameter out.
- `list_messages` and `search_messages` add a note to an empty result, because wacli answers the same for a chat it doesn't know.

## [0.1.2] - 2026-11-25

### Fixed

- The release workflow publishes the npm package. For 0.1.1 it passed the package file to `npm publish` in a form npm reads as a GitHub repository, so only the PyPI package went out. 0.1.2 is the first version on npm and the first MCP Registry entry that lists it.

## [0.1.1] - 2026-11-25

The npm package and the MCP Registry entry for this version were not published; see 0.1.2.

### Added

- An npm package, so `npx -y wacli-mcp` runs the server. It starts the PyPI release with the same version through uv. If uv is not on `PATH`, it downloads a pinned uv release from GitHub, checks its SHA-256, and caches it. `WACLI_MCP_EXTRAS` picks extras such as `transcribe`.
- The MCP Registry entry lists the npm package next to the PyPI one.

## [0.1.0] - 2026-11-25

First release. It is alpha software: it works with real accounts, and its interface can still change before 1.0. It needs [wacli](https://github.com/openclaw/wacli) 0.26 or later and Python 3.11 or later.

wacli is not an official WhatsApp client, and WhatsApp can block an account linked to an unofficial app. Read the [security section of the README](https://github.com/zanellig/wacli-mcp#security) for what this server does and does not protect against before you give an agent access to your messages.

### Added

- Eight MCP tools over stdio: `whatsapp_status`, `list_chats`, `list_messages`, `search_messages`, `get_message_context`, `search_contacts`, `get_media`, and `send_text`. The server opens no network port.
- Read tools run wacli with `--read-only`, and their results label message content, attachments and transcripts as untrusted text written by other people.
- A short `wacli sync --once` before reads, at most once a minute, so results are current. It can send delivery receipts but never read receipts.
- `send_text` sends to a chat JID or an international phone number and refuses contact names, which can match more than one chat.
- `WACLI_MCP_SEND_CONFIRMATION`: `client` (default) leaves the decision to the agent and its client, as with any tool. `server` makes the server ask you itself through an MCP elicitation, and it sends only after an explicit yes.
- Server confirmation prompt that shows the real recipient JID first and the full text with hidden characters made visible. One confirmation sends at most one message, even if the client resubmits it.
- `get_media` downloads the attachments of up to 20 messages (photos, voice notes, videos, stickers and documents) and returns their local paths. It also returns JPEG and PNG photos up to 1 MB each, and 4 MB in total, inline, so the model sees them directly. Files are saved in a cache folder, named by message id with an extension that matches their type, and reused on later calls for the same chat, message and wacli account.
- Local transcription with [faster-whisper](https://github.com/SYSTRAN/faster-whisper): `get_media` with `transcribe: true` returns the text of voice notes, audio and video up to an hour long, and `list_messages` with `transcribe_audio: true` adds transcripts to the newest 20 voice notes it returns. Audio stays on your computer. Install the `transcribe` extra, or `transcribe-cuda` for an NVIDIA GPU on Windows. Without it, both tools still return files and transcripts saved earlier, and say how to enable transcription.
- Long transcripts are shortened to keep a result under `WACLI_MCP_MAX_OUTPUT_CHARS`, with a path to the full text. A repeated request waits for a transcription that is still running instead of starting a second one.
- Agent sessions share one transcription service instead of each loading Whisper, so the model takes GPU memory once per machine. The first session that transcribes starts it in the background; it talks to sessions over a local, key-authenticated pipe or socket and exits after `WACLI_MCP_TRANSCRIBE_IDLE_MINUTES` without work. A file several sessions ask for at once is transcribed once. `WACLI_MCP_TRANSCRIBE_SHARED=false` keeps transcription in each session.
- Settings for the media folder, inline photo size, and the transcription model, device and language. `whatsapp_status` reports the media folder and whether transcription is available.
- `WACLI_MCP_READ_ONLY` hides `send_text` and skips the pre-read sync, so no tool connects to WhatsApp or writes wacli's local copy.
- Settings for the wacli path, account, store, link previews (off by default), sync timing, command timeouts, and output size. See the [configuration table](https://github.com/zanellig/wacli-mcp#configuration).
- Installation from PyPI with `uv tool install wacli-mcp` or `uvx wacli-mcp`, an [MCP Registry](https://registry.modelcontextprotocol.io/) entry named `io.github.zanellig/wacli-mcp`, and plugins for Claude Code and Codex.
- A [security policy](https://github.com/zanellig/wacli-mcp/security/policy) that lists what is in and out of scope for a report.

[Unreleased]: https://github.com/zanellig/wacli-mcp/compare/v0.1.2...HEAD
[0.1.2]: https://github.com/zanellig/wacli-mcp/releases/tag/v0.1.2
[0.1.1]: https://github.com/zanellig/wacli-mcp/releases/tag/v0.1.1
[0.1.0]: https://github.com/zanellig/wacli-mcp/releases/tag/v0.1.0
