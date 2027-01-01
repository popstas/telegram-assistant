# `messages send` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, 11-step
algorithm, protected accounts, `/tmp` rules, exit codes, and shared
`--chat-name` vs `--entity` / `telegram.access` rules in [SKILL.md](../SKILL.md)
apply to every command here.

## Contents

- [Extraction and flag rules (`messages` / `send`)](#extraction-and-flag-rules)
  - [Rich markdown (`--rich-markdown`), spacing, line breaks, local media, grouping](#messages--send)
- [Scenarios](#scenarios)
  - [`messages send` — targeted](#messages-send--targeted)
  - [`messages send` — mass mode](#messages-send--mass-mode)
  - [`messages send` — media / scheduled](#messages-send--media--scheduled)
  - [`messages send` — rich message (article)](#messages-send--rich-message-article)

## Extraction and flag rules

#### `messages` / `send`

- Extract: `--text`, chat/topic references (`--chat-id` / `--chat-name` / `--entity`,
  optional `--folder-name` / `--folder-id` for `--chat-name`, optional
  `--topic-id` / `--topic-name`), optional `--operation-id`,
  optional attachments (`--file` for a local file path, `--file-url`
  for an http(s) URL — both repeatable), optional media/delivery flags
  (`--parse-mode plain|md|markdown|html`, `--silent`,
  `--link-preview/--no-link-preview`, `--voice` for a single audio voice note,
  `--video-note` for a round video message, `--force-document` for raw
  uncompressed files, `--spoiler` for photo/video media spoilers,
  `--invert-media` for caption above media), optional scheduling
  (`--schedule-at` ISO-8601 datetime, or `--delay` relative duration
  like `10m`, `2h`, `1d`), optional `--reply-to <message_id>` to
  thread the send as a reply (targeted-only; in a forum it wins over the
  topic root, keeping the reply inside the topic), and optional
  `--rich-markdown <file.md>` to send an article instead of plain text
  (with its own knobs: `--spaced-paragraphs`/`--no-spaced-paragraphs`,
  `--line-breaks`/`--no-line-breaks`, `--rich-file <reference>=<path>`,
  `--vault-dir <dir>`, `--media-group <index>=<collage|slideshow|none>`).
- Required flags: exactly one targeting shape — targeted
  (`--chat-id` / `--chat-name` / `--entity` + optional `--topic-id`/`--topic-name`;
  remember `--chat-name` searches inside `--folder-name` while `--entity` searches
  all dialogs) or mass (`--mass` or no chat ref, plus `--topic-name` and
  `--folder-name`). `--text` is required unless at least one
  `--file`/`--file-url` is supplied (in which case `--text` is the
  caption) or `--rich-markdown` is used. Attachments, scheduling,
  `--reply-to`, and `--rich-markdown` are targeted-only — never combine
  them with `--mass`.
- From config: `--folder-name` default for both targeted resolution and
  mass mode.
- `--approved`: **never pass it.** Only an interface sets it, after a person
  confirmed the exact text; an agent never does — not on request, not to get
  past «requires human approval» (exit 3, a chat granted only `write_ask`).
  Show the text to the human instead of sending it. It applies to targeted
  text sends only (no `--mass`, `--file`, `--file-url`, `--schedule-at`,
  `--delay`, `--rich-markdown`) and always sends literally: `--parse-mode
  md|markdown|html` with it is an input error.
- `--parse-mode plain` sends `--text` literally (`**`, `__init__`, `[a](b)`
  arrive as typed). Without `--parse-mode`, Telethon still parses markdown
  (except with `--approved`, which is always literal).
- Temp file: **only** for newly drafted `--rich-markdown` articles — plain
  message text goes via `--text`, attachments via repeated `--file`/`--file-url`.
  `--file` points at a path that exists on the machine running the CLI (on
  Windows quote paths with backslashes like `"D:\notes\weekly.md"`; in
  Docker/WSL the path must exist inside the container). An audio `--file`
  (`.mp3`, `.m4a`, `.ogg`…) is sent as a playable track (duration via `ffprobe`,
  title = file name), not as a bare document. If the human pastes a long
  multi-line message, escape it for the shell; do not write it to a file the
  CLI cannot read. A newly drafted rich article *must* be written to a UTF-8
  `.md` file (e.g. `/tmp/telegram-assistant-article.md`, or `%TEMP%\telegram-assistant\`
  on native Windows) and passed as `--rich-markdown <path>`.
  An existing note (an Obsidian file, a report, e.g. `"D:\notes\weekly.md"`)
  must be passed **as-is** — its local `![](image.png)` / `![[Pasted image.png]]`
  embeds are resolved relative to that file's own directory, so **never copy it
  to `/tmp`** when it has local media; point `--rich-markdown` at the original.
  A leading `---` … `---` YAML frontmatter block is dropped on read, so a
  vault note needs no hand-editing; do not strip it yourself.
- Automation: pass service commands (`/task 123456`) verbatim. Pass at
  most one of `--schedule-at` / `--delay`. Map «отправь через 2 часа» →
  `--delay 2h`, «запланируй на 2026-06-07T09:00» → `--schedule-at`. The
  dry-run JSON echoes `files`, `file_urls`, `schedule_at`, `scheduled`,
  and `reply_to_message_id` so the plan can show attachments, the resolved
  send time, and any reply target. For a rich send it echoes the article
  as markers only — `rich_markdown: true`, `rich_markdown_chars`
  (post-normalization), `rich_markdown_blocks`, `rich_markdown_media`,
  `rich_markdown_wikilinks`, `rich_markdown_unwrapped_links`,
  `rich_markdown_file`, `spaced_paragraphs`
  (the effective decision), `spaced` (what the pass actually did),
  `line_breaks`, `media_grouping`, `rich_markdown_groups` and
  `rich_files` — never the body; show the human those, plus the file
  path they can re-read.
- Rich markdown (`--rich-markdown`): use it when the human asks for a
  post/article/статья with formatting Telegram's plain text cannot carry
  — headings, tables, quotes, long-form (>4096 chars, up to 32 768). The
  server parses the markdown itself; the dialect is `#`…`######`
  headings, tables with alignment, task lists, `>` quotes, fenced code
  with a language, `---` dividers, `~~strike~~`, `==marked==`,
  `||spoiler||`, footnotes, math, and media — by **public https URL**
  (`![](https://…jpg "caption")`) or, on the CLI only, by **local file**
  (see below). Limits: 1..32 768 characters, ~500 blocks and 50 media
  attachments; the first is checked before any Telegram call, the other
  two are reported as warnings. Never combine it with
  `--text`/`--file`/`--file-url`/`--mass`. **No auto-fallback:** if a rich
  send fails, do **not** fall back to a plain `--text` message automatically —
  **even if the human said upfront «если упадёт, отправь обычным текстом»**.
  Report the exact CLI error, stop, and ask; if the human confirms switching to
  plain `--text`, prepare a separate `--dry-run` plan (noting the 4096-char
  limit, loss of headings/tables/wikilinks expansion, and separate `--file`
  attachments).
- Wikilinks (**always on, no flag**): Obsidian `[[target]]` /
  `[[target|alias]]` links are expanded to plain text before any other
  pass runs — the alias wins when present, otherwise the target reads
  as Obsidian renders it (a leading `#` drops, every other `#` becomes
  ` > `). Only the first `|` splits target from alias, so further pipes
  stay in the alias; an empty half falls back to the other; `[[]]`/
  `[[|]]` are not links and ship verbatim. `![[…]]` embeds and anything
  inside code (inline or fenced) are left alone. This runs on every
  surface, not just the CLI — unlike frontmatter stripping and local
  media, a wikilink is meaningless in Telegram whoever sent it. Nesting
  (`[[[[a]]]]`) expands too, up to a bounded depth — an unrealistic note
  past that ships the remainder verbatim. The
  dry-run reports the count as `rich_markdown_wikilinks`.
- Links with `&` in the URL (**always on, no flag**): Telegram's own
  parser HTML-escapes `&` (→ `&amp;`) and `'` (→ `&#39;`) inside a link
  destination, so `[Справочник](https://…/?action=view&handbook=235)`
  would arrive pointing at `…&amp;handbook=235` — a broken link. No
  spelling of the link avoids it, and a bare URL in the text is the one
  form that survives, so such links are rewritten to `text: url`
  (`[269 - AWRA](https://…&key=269)` → `269 - AWRA: https://…&key=269`).
  Links whose URL has none of those characters stay markdown links;
  `![…](…)` media and anything inside code are never touched. Runs on
  every surface. The dry-run reports the count as
  `rich_markdown_unwrapped_links`. If the human asks why a link in their
  note lost its title, this is why — say so and do not "fix" it back.
- Paragraph spacing (**on by default**): the server renders neighbouring
  paragraphs tight against each other, so the CLI/HTTP/MCP insert a
  U+00A0-only spacer paragraph between two paragraphs and before every
  heading. Add `--no-spaced-paragraphs` (HTTP/MCP: `spaced_paragraphs:
  false`) only when the human asks for the markdown to go unchanged,
  e.g. because they hand-tuned the spacing. It switches off the spacer
  pass only — media grouping and local-media rewriting are independent,
  so mention `--media-group <i>=none` if they want the source truly
  byte-for-byte, and note wikilinks are always expanded and links with `&`/`'` in the URL
  always demoted regardless (no knob) — an article carrying either can
  never go byte-for-byte. The flag is an error
  (exit 2 / 422) without `--rich-markdown`. The default also comes from
  `telegram.defaults.rich_markdown_spaced_paragraphs`. Spacers count
  toward both the character and the block limit; if spacing would push
  the article past 500 blocks the CLI sends it unspaced and warns.
- Line breaks (**on by default**): Telegram parses the markdown itself and
  folds a *single* newline inside a paragraph into a space, so two lines an
  author wrote under one another (the usual Obsidian «ссылка, ссылка» pair)
  would arrive as one run-on line. Each line of a paragraph is split into its
  own paragraph instead — the clients render those tight, so the result is two
  lines with no blank line between them, and the U+00A0 spacer above is
  deliberately not inserted there. Only top-level paragraphs are split; a
  quote, a list item or an HTML container keeps the author's shape. Add
  `--no-line-breaks` (HTTP/MCP: `line_breaks: false`) only when the human wants
  the paragraph left as written; the default also comes from
  `telegram.defaults.rich_markdown_line_breaks`. Like `--spaced-paragraphs`, it
  is an error (exit 2 / 422) without `--rich-markdown`.
- Local media (**CLI-only** — HTTP/MCP articles still take https URLs
  only): local `![](photo.png)`, `![](../img/clip.mp4)` and Obsidian
  `![[Pasted image 1.png|caption|300]]` embeds are resolved by default
  against the article's own directory, uploaded, and referenced from the
  markdown, so an Obsidian note can be sent unedited. `.jpg/.jpeg/.png/
  .webp` are photos, `.mp4/.mov/.webm/.mkv/.avi/.m4v/.gif` video,
  `.mp3/.ogg/.oga/.opus/.m4a/.wav/.flac` audio; any other suffix is an
  error. Captions come from the media
  title (`"caption"`), falling back to the alt text. For a file that
  does not live next to the article use `--rich-file
  <reference>=<path>` (repeatable; the reference is the target as
  written in the markdown, its URL-decoded form, or its bare file
  name), and `--vault-dir <dir>` to search a whole directory tree by
  file name — motivated by an Obsidian vault whose attachments sit
  elsewhere, but it applies to plain `![](photo.png)` targets too.
  A media line with its caption on the next line is resolved like any
  other. Unresolvable or ambiguous media is an **error naming the file** — the
  send is never made with the media silently dropped. The dry-run lists
  every resolved file under `rich_files` (`id`, `path`, `kind`,
  `caption`) without reading a byte. A chat that forbids media rejects
  the whole article (see the error list).
- Local media in an article needs `ffmpeg`/`ffprobe` on the box for correct
  playback metadata. An animated `.gif` is **converted to mp4** automatically;
  without `ffmpeg` a `.gif` is rejected (exit 2) with a message naming the fix.
  Videos without a probe still send — they may just show as an empty
  rectangle — and the reason is in the server log at `WARNING`. The Docker
  image ships both binaries, so this only bites on a host install without
  them.
- Media grouping (**default `collage`**): a run of 2+ consecutive media
  blocks with no text between them is wrapped in `<tg-collage>`, so the
  usual two or three Obsidian screenshots render as one collage instead
  of stretching the article. The dry-run reports every run under
  `rich_markdown_groups` (`index`, `size`, `mode`, `preceding_text`,
  `caption`).
  Override one run with `--media-group <index>=<collage|slideshow|none>`
  (repeatable; the index is the 0-based `index` from that list, an
  unknown one is exit 2). Media the author already wrapped in
  `<tg-collage>`/`<tg-slideshow>`/`<details>` is never re-grouped. The
  default comes from `telegram.defaults.rich_markdown_grouping`; HTTP
  and MCP get that default but have no per-group override.
- Group caption: Telegram shows **no** caption on a medium inside a
  collage/slideshow, only one caption for the group, so the captions of a
  grouped run are listed comma-separated as the group's caption
  (`Отлив, Прилив`) — that is the `caption` field of each
  `rich_markdown_groups` entry. Media without a caption adds nothing, and
  a run where nobody has one gets no caption at all. Quote the caption in
  the plan: it is what the human will actually see under the collage, and
  the per-image captions they wrote will not be shown. Switching a run to
  `none` brings the individual captions back.
- Grouping dialogue: when the dry-run reports a non-empty
  `rich_markdown_groups`, ask the human with `AskUserQuestion` whether
  any group should change before confirming the send — see the
  «`messages send` — rich message (article)» recipe for the exact
  question shape. A single group the human leaves as-is needs no second
  question.
- Confirmation: required after dry-run. Mass mode plans must list every
  resolved chat row and call out `would_skip` rows with their reason
  (`topic_not_found`, `topic_ambiguous`, `list_topics_failed: ...`).
- Typical errors: `messages send requires non-empty --text,
  --rich-markdown, or at least one --file/--file-url attachment`, `--mass cannot be
  combined with --chat-id or --chat-name`, `--file/--file-url/--schedule-at/--delay/--reply-to are
  only supported for targeted sends`, `provide only one of --schedule-at or
  --delay`, past-schedule rejection (exit code 2), missing/empty
  attachment file, non-http(s) `--file-url`, `MessageSendNeedsReview`.
  Rich-specific (all exit code 2, printed to stderr):
  `--rich-markdown cannot be combined with --text, --file, or --file-url`,
  `--rich-markdown is only supported for targeted sends, not mass mode`,
  `--rich-markdown file cannot be read: ...`, `--rich-markdown file is
  not valid UTF-8: ...`, `--rich-markdown file is empty: ...`,
  `--rich-markdown exceeds 32768 characters (N given)`,
  `--spaced-paragraphs/--no-spaced-paragraphs is only meaningful with
  --rich-markdown`, `--rich-file/--vault-dir are only meaningful with
  --rich-markdown`, `--media-group is only meaningful with
  --rich-markdown`, `--line-breaks/--no-line-breaks is only meaningful with
  --rich-markdown`, `--rich-file must be <reference>=<path> (... given)`,
  `--media-group must be <index>=<collage|slideshow|none> (... given)`.
  Media-specific (also exit code 2): `media file not found: <ref>
  (searched <dir>); pass --rich-file <name>=<path> or --vault-dir`,
  `media reference '<ref>' matches N files: ...; pass --rich-file
  <name>=<path> to choose one`, `unsupported media type for rich
  message: <path> (a rich message carries photo, video or audio only)`,
  `rich file override(s) match no media in the article: ...`, `rich file
  override '<ref>' points at a missing file: <path>`, `rich_files
  exceeds Telegram's 50 media attachments (N given)`, `unknown media
  group index N: the article has M media group(s)`, and — from Telegram
  itself — `chat <id> does not allow the media in this rich message:
  ChatSendMediaForbiddenError: ...` (the chat forbids media; the whole
  article is rejected, so ask the human for another chat or an article
  without media rather than retrying).
  Warnings (printed to stderr as `warning: ...`, the send still runs):
  `spaced_paragraphs disabled: N blocks would exceed the 500-block
  limit`, `article has N blocks, over Telegram's 500-block limit`,
  `article has N media attachments, over Telegram's 50 limit`. Relay
  them to the human — the last two mean Telegram may reject the send.


## Scenarios

### `messages send` — targeted

Request: «Отправь /task 123456 в топик "Документы" чата
Клиент / проект.»

1. Resource/action: `messages` / `send`.
2. Dry-run:

   ```bash
   telegram-assistant messages send \
     --text "/task 123456" \
     --chat-name "Клиент / проект" \
     --topic-name "Документы" \
     --dry-run
   ```

3. Show resolved chat id, topic id, planned action.
4. Wait for confirmation, then re-run without `--dry-run`.

### `messages send` — mass mode

Request: «Напомни во всех чатах Planfix clients в топике "Оплата"
прислать акт.»

1. Resource/action: `messages` / `send`. Warn the human up front that
   this fans out to every chat in the folder.
2. Dry-run:

   ```bash
   telegram-assistant messages send \
     --text "Пришлите, пожалуйста, акт сверки" \
     --topic-name "Оплата" \
     --mass \
     --dry-run
   ```

3. Show the full per-chat table from the dry-run: which chats will
   receive the message, which will be skipped (`topic_not_found`,
   `topic_ambiguous`, `list_topics_failed: ...`) and how many sends
   would actually happen.
4. Require an explicit confirmation that names the chat count before
   re-running without `--dry-run`.

### `messages send` — media / scheduled

Request: «Отправь файл /srv/exports/report.pdf в чат Клиент / проект
через 2 часа.»

1. Resource/action: `messages` / `send`. Targeted send with one
   attachment and a relative delay.
2. Dry-run:

   ```bash
   telegram-assistant messages send \
     --chat-name "Клиент / проект" \
     --folder-name "Planfix clients" \
     --file /srv/exports/report.pdf \
     --text "Отчёт" \
     --delay 2h \
     --dry-run
   ```

3. Show resolved chat id, the `files` / `file_urls` lists, and the
   resolved `schedule_at` / `scheduled` fields from the dry-run JSON.
   For URL attachments use `--file-url https://...` (repeatable); for an
   absolute send time use `--schedule-at 2026-06-07T09:00:00`. Pass at
   most one of `--schedule-at` / `--delay`.
4. Wait for confirmation, then re-run without `--dry-run`.

### `messages send` — rich message (article)

Request: «Опубликуй в чате Клиент / проект статью по итогам недели —
с заголовками и таблицей.»

1. Resource/action: `messages` / `send`. This is the one send shape that
   needs a temp file: plain `--text` cannot carry headings or tables.
2. Write the article to a UTF-8 markdown file (`/tmp/telegram-assistant-article.md`) using
   the Telegram rich dialect — `#`/`##` headings, aligned tables, `>`
   quotes, fenced code, `---`, and images as public https URLs
   (`![](https://…jpg "caption")`) or local files. Keep it under 32 768
   characters. Do not hand-insert blank-line tricks for spacing — the
   CLI inserts U+00A0 spacer paragraphs itself. If the human points at
   an existing note with local embeds (an Obsidian file), pass **that
   file** rather than copying the text: the media is resolved relative
   to the article's own directory.
3. Dry-run:

   ```bash
   telegram-assistant messages send \
     --chat-name "Клиент / проект" \
     --rich-markdown /tmp/telegram-assistant-article.md \
     --dry-run
   ```

4. Show the resolved chat id and the article markers from the dry-run
   JSON (`rich_markdown: true`, `rich_markdown_chars`,
   `rich_markdown_blocks`, `rich_markdown_media`, `rich_markdown_wikilinks`,
`rich_markdown_unwrapped_links`,
   `rich_markdown_file`, `spaced_paragraphs`, `spaced`, `line_breaks`,
   `media_grouping`, `rich_markdown_groups`, plus `rich_files` when the
   article carries local media) — the body is deliberately not echoed, so
   quote the file path and, if the human wants to review the text, show
   the file contents yourself. Relay any `warnings` verbatim.
5. If the dry-run reports a non-empty `rich_markdown_groups`, ask about
   the grouping **before** asking for the send confirmation. One
   `AskUserQuestion` call: «В статье N групп подряд идущих медиа, все
   будут отправлены как `<mode>`. Изменить группировку?» — `<mode>` is
   the `mode` the dry-run reported for those groups (`collage` unless
   `telegram.defaults.rich_markdown_grouping` says otherwise) — with
   options
   `Оставить как есть` / `Изменить`. Only if the human picks
   `Изменить`, ask one question per group — «После текста
   `<preceding_text>` как сгруппировать медиа?» with options
   `Collage` / `Slideshow` / `Ungrouped` — and re-run the dry-run with
   the chosen `--media-group <index>=<collage|slideshow|none>` flags
   (the `index` is the one from `rich_markdown_groups`). A single group
   the human leaves as-is needs no second question. Carry the same
   `--media-group` flags into the real send. Name each group's `caption`
   in the question when it is non-empty («подпись: `Отлив, Прилив`»):
   that one caption replaces the per-image captions, which a collage or
   slideshow does not show — a reason a human may pick `Ungrouped`.
6. Wait for confirmation, then re-run without `--dry-run`. Never add
   `--text`/`--file`/`--file-url`/`--mass` to a rich send. If it fails,
   report the error verbatim — do not fall back to a plain text send
   without asking, and do not strip the media to work around a
   `does not allow the media in this rich message` error without asking.

