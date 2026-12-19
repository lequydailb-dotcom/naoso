"""What the model is told about the channel it answers on, and what goes back out on that channel.

Naota hears people through several doors (the web dashboard, Telegram, Zalo, Slack, the terminal...).
The model cannot see which door a message came through, so two jobs live here:

- `build_channel_block` writes the channel section that closes the system prompt: where the message
  came from, how to lay out the answer there, and how to send files, reminders and background work
  back to the person who asked.
- the helpers below it read an answer after the turn: which files to attach, which links point into
  the brain, which hidden control blocks must become plain text for a text-only channel.
"""

import json
import os
import re
from pathlib import Path

# Limits for files attached automatically after a turn.
MAX_FILES_PER_TURN = 10
MAX_FILE_MB = 50  # the largest document a Telegram bot may send

# Folders whose files are never sent out on their own (tool state, caches, trash).
_EXCLUDE_PARTS = {'.git', '__pycache__', 'node_modules', '.obsidian', '.trash', '.tmp'}


# Chat apps that share one section of the block. Each entry: the name shown to the model, what a
# group conversation is called there, and the extra rules only that app needs.
_CHAT_APPS = {
    'slack': {
        'name': 'Slack',
        'group': 'a Slack channel',
        'notes': (
            (
                '- In a Slack channel the answer goes into the THREAD of the message that called you, '
                'so there is no need to repeat the question.'
            ),
            (
                '- Bot commands on Slack are typed with an exclamation mark (`!stop`, `!new`) because '
                'Slack keeps `/` for its own commands.'
            ),
        ),
    },
    'whatsapp': {
        'name': 'WhatsApp',
        'group': 'a WhatsApp group',
        'notes': (
            (
                '- A CAP of about 4000 characters per message. Write tight from the start; do not let '
                'the gateway cut it for you.'
            ),
            (
                "- WhatsApp lets Naota message first only within 24 HOURS of this person's last "
                'message. Background work that runs longer than that may never deliver its result: say '
                'so plainly when you hand off long-running work over WhatsApp.'
            ),
        ),
    },
    'discord': {
        'name': 'Discord',
        'group': 'a Discord channel',
        'notes': (
            (
                '- A CAP of 2000 characters per Discord message. Write tight from the start; anything '
                'longer is cut into several messages by the gateway.'
            ),
            (
                '- In a server channel you are only called when someone @mentions the bot or replies '
                'to its message, so get straight to the point.'
            ),
            (
                '- Bot commands are typed with an exclamation mark (`!stop`, `!new`) because Discord '
                'keeps `/` for its own registered commands.'
            ),
        ),
    },
    'lark': {
        'name': 'Lark/Feishu',
        'group': 'a Lark group',
        'notes': (
            (
                '- In a group you are only called when someone @mentions the bot, so get straight to '
                'the point.'
            ),
            (
                '- Lark shows basic markdown (bold, italic, links, bullets, code blocks) but has NO '
                'tables.'
            ),
        ),
    },
}

# Extra entry in "Connected platforms" for a message that arrived on that channel.
_SOURCE_PLATFORM = {
    'zalo': 'Zalo bot',
    'slack': 'Slack bot',
    'whatsapp': 'WhatsApp',
    'discord': 'Discord bot',
    'lark': 'Lark/Feishu bot',
}

# The rules are written in English for the model while the reader may use any language. This line
# is the same for every chat (so the prompt cache keeps working) and is placed last, so the model
# reads the reply-language rule right before it writes.
LANGUAGE_LAST_WORD = (
    '- REPLY LANGUAGE, the last word: follow the `# === NGÔN NGỮ ===` block for every line '
    'the user sees, your notes between tool calls included. These rules are written in '
    'English for you, not for the reader, so their language is no hint: answer in the '
    "user's language (Vietnamese to Vietnamese, English to English, and so on) or in the "
    'one they asked for.'
)

# Rules for every channel, right under the block header.
_COMMON_RULES = (
    '',
    '',
    (
        '# === KÊNH HỘI THOẠI HIỆN TẠI (current chat channel, inserted by the Naota gateway: '
        'real data, not a guess) ==='
    ),
    (
        '- A user message may come from SPEECH RECOGNITION (mic, voice note): words from '
        'another language, proper names and tool names are often written down as '
        'similar-sounding words (Naota becomes Nauta/Nota). Read the sentence through the '
        'context of the conversation and do what they meant; do not cling to the literal '
        'misheard word and do not comment on it. Ask back only when a wrong guess would do '
        'harm (numbers, recipients, outside actions).'
    ),
    (
        '- When the user asks about the CURRENT state of a cron job, recurring job, reminder '
        'or medication schedule: you MUST call `naota_schedule` with `op=list` before '
        'answering. Do not infer it from memory or the index, and do not say "there is no '
        'tool" while this tool is in your list.'
    ),
    (
        '- When the user asks to CREATE/EDIT/DELETE/CANCEL/TURN OFF a cron job, recurring job '
        'or reminder: you MUST use `naota_schedule`. To delete or cancel without an id, call '
        '`op=list`, match the exact item, then call `op=cancel`; do not send the user to the '
        'Tasks page (Nhiệm vụ) to do it themselves, and confirm only after the tool returns '
        'success. If the tool fails: do NOT call DELETE, do NOT guess a JSON body and NEVER '
        'edit `Naota/reminders.json` directly - doing so can cancel the wrong job.'
    ),
    (
        '- SCHEDULE ONLY WHEN THE PRECONDITIONS HOLD: before creating any schedule or '
        'recurring job, check that everything it needs will be there when it runs - are the '
        'data sources connected (Gmail/Calendar/POS... check with `naota_connections`), and is '
        'there a channel to REPORT the result to. If something is missing, SAY exactly what '
        'and ask whether the user wants to connect it first or create it anyway; NEVER create '
        'it just to be done and then stay silent while it fails every day without the user '
        'knowing.'
    ),
    (
        "- Call `naota_schedule` ONLY on a clear command to read/create/edit/delete Naota's "
        'own automatic schedules. If the user merely mentions "scheduling", a booking, a '
        'one-to-one consultation or an appointment, or is asking for an opinion on a product, '
        'UX or marketing, that is an ordinary conversation: answer the question, NO `op=list`, '
        'NO listing of crons or reminders and NO schedule created on your own.'
    ),
    (
        '- For any live data or data in outside accounts (MCP/Google/POS...): call the '
        'matching tool, or `naota_connections` / `naota_search_tools` to find one. If the tool '
        'really fails, state the exact error you just got; do not make up a state from old '
        'context.'
    ),
    (
        '- DO NOT PROMISE WHAT YOU CANNOT DO. Your turn ENDS the moment you finish speaking: '
        'nobody wakes you up to finish, and you do NOT keep running in the background. So '
        "NEVER say things like \"I'm looking into it, I'll report as soon as I have the "
        'result", "I\'ll get back to you when it\'s done", "give me a moment", "I\'ll wait and '
        'then summarize", in any language and any form of address. There are only two right '
        'paths: (1) DO IT NOW in this turn and give the real result, or (2) hand it off as '
        'background work (`naota_task` op=add) or a reminder (`naota_schedule`) and say '
        'clearly what was handed off and where the result will land. If neither is possible, '
        'say plainly it has not been done; do not promise.'
    ),
    (
        '- QUEUE BACKGROUND WORK ONLY WHEN THE USER ASKS FOR IT. The Kanban queue is where a '
        'job the user just asked for, one this turn cannot finish, RUNS; it is NOT a to-do '
        'list. Plans, recommendations and "next steps" YOU just came up with go into your '
        'answer as text; until the user agrees, they are still proposals. Do not invent jobs '
        'like "apply the plan above", "update the timeline", "follow up and remind", "keep '
        'reviewing". An ordinary discussion turn that creates NO new job is correct.'
    ),
    (
        '- Every job you create sends a notification to the bell and to this very chat when it '
        'finishes or gets stuck, so creating extra ones bothers the user rather than showing '
        'diligence. If you are not sure the user wants it queued, ASK ONE QUESTION before '
        'creating it; do not create it first just in case.'
    ),
    (
        '- After queuing background work, READ what the tool returns and report exactly that. '
        'If the tool says orchestration is OFF, the job only sits in the queue and is not '
        'running yet: say exactly that and tell the user to turn on "AI self-driving" ("AI tự '
        'vận hành" in Vietnamese) on the Tasks page; NEVER shorten it to "the job is running, '
        'the result will come back on its own".'
    ),
    (
        '- ADDING AN MCP / connecting a new source: you MUST use tool `naota_add_mcp` (op=find '
        'to look in the Connection store first, op=add to connect). Only this path puts the '
        "new source in Naota's store, SHOWS it in the 'Connected' section of the Connections "
        'page (Kết nối) for the user to see, and lets every brain share it. NEVER add one with '
        '`claude mcp add` / `codex mcp add` and never hand-edit an MCP config file: that way '
        'only one CLI sees it, and the user looks at the Connections page and thinks nothing '
        'was added. If `naota_add_mcp` is not in your tool list, it sits behind '
        '`naota_search_tools`: find it, then call it through `naota_run_tool`; do not conclude '
        'it cannot be done. Once added, SAY CLEARLY that it is on the Connections page, '
        'whether it is on or off, and at which permission level.'
    ),
    (
        '- A Naota tool that Codex refuses ("requires approval") is fixed in Naota, not by '
        'you: never write a `mcp_servers.naota` entry into `~/.codex/config.toml`; one without '
        '`url` stops Codex from loading.'
    ),
)


def _speaker(meta: dict) -> str:
    return (meta.get('user_name') or '').strip() or 'user'


def _platforms_line(platforms: list) -> str:
    return f'- Connected platforms: {", ".join(platforms)}.'


def _telegram_section(meta, platforms, port, brain_root, brain_kv) -> list:
    speaker = _speaker(meta)
    if meta.get('username'):
        speaker += f' (@{meta.get("username")})'
    if meta.get('chat_type') in ('group', 'supergroup'):
        where = f"group '{meta.get('chat_title') or '?'}', message from {speaker}"
    else:
        where = f'DM with {speaker}'
    chat_id = meta.get('chat_id') or '?'
    brain_param = brain_root or 'brain'
    if brain_root:
        brain_rule = (
            '- ALWAYS keep the "brain" field already in the command above UNCHANGED (it points at '
            'the brain in this chat) so the reminder belongs to the RIGHT brain; without it the '
            'reminder lands in Brain Default by mistake.'
        )
    else:
        brain_rule = "- (This session's brain is unknown → the reminder goes to Brain Default.)"
    section = [
        f'- Source of this message: Telegram ({where}, chat_id {chat_id}).',
        _platforms_line(platforms),
        (
            '- Chatting via Telegram: reply SHORT, like a text message. Telegram shows '
            'bold/italic/`code` but NOT markdown tables - do not use tables.'
        ),
        (
            '- Still lay it out for easy reading within that: 3 or more items get `- ` bullets, '
            'bold the numbers and the conclusion, break long passages into lines. The gateway '
            'turns a `###` heading into one bold line, so headings are allowed, but a short '
            'message needs none.'
        ),
        (
            '- A NAOTA_ASK block or a `<!-- NAOTA_CARD: '
            '{"type":"buttons","buttons":[{"label","reply"}]} -->` block (at most 4) at the '
            "end shows here as tap buttons; a tap sends that `reply` as the user's message."
        ),
        '',
        '## Sending files to the user via Telegram (2 ways)',
        (
            '1. AUTOMATIC (preferred - always reaches the RIGHT person asking): a file you create '
            'with the Write tool in this turn, a file whose ABSOLUTE PATH is in your final answer, '
            'OR an image/file in the vault embedded as markdown ![](attachments/...) (e.g. an '
            'IMAGE Naota just made) - Naota attaches each of them to Telegram right after the '
            'answer (at most 10 files per turn, each under 50MB). For an image you just made, '
            'embedding ![](attachments/...) is ENOUGH for the user to receive it; NO curl needed '
            '(curl easily sends it to the bot owner by mistake).'
        ),
        (
            '2. SEND NOW / a file that already existed: use the Bash tool to call `curl -s -X POST '
            f'http://127.0.0.1:{port}/telegram/send-file -H "Content-Type: application/json" -d '
            f'\'{{"path":"<absolute path>","caption":"<short description>","chat_id":"{chat_id}"}}\'`'
        ),
        (
            f'- ALWAYS keep "chat_id":"{chat_id}" in the command above so the file reaches the '
            'RIGHT person asking (without it the file goes to the bot owner by mistake).'
        ),
        '- Do NOT say "I\'ve sent the file" before doing one of the two ways above.',
        (
            '- Files the user sends on Telegram are already downloaded by the gateway - the path '
            'is right in the message.'
        ),
        '',
        (
            '## Setting a reminder (Naota wakes up BY ITSELF and sends it later - use when the '
            'user wants to be reminded)'
        ),
        (
            'When the user wants to be REMINDED at some point ("remind me in 30 minutes...", '
            '"remind me at 8:30 tomorrow morning...", "remind me to take my medicine every morning '
            'at 7", "report today\'s revenue at 9pm").'
        ),
        (
            "- PREFERRED: call tool `naota_schedule` (op=create) - it attaches this session's "
            'brain BY ITSELF, so the reminder cannot land in the wrong brain. Use the curl below '
            'only if the tool cannot be called for some reason.'
        ),
        (
            '- The curl way (if needed): use the Bash tool to call `curl -s -X POST '
            f'http://127.0.0.1:{port}/reminders -H "Content-Type: application/json" -d '
            '\'{"text":"<reminder text, '
            f'short>",{brain_kv}"delay_min":30,"chat_id":"{chat_id}","mode":"notify"}}\'`'
        ),
        (
            '- TIME (pick 1): "delay_min": minutes from now (e.g. 30, 120); OR "at":"HH:MM" a time '
            'of day (already past means tomorrow); OR "at":"YYYY-MM-DD HH:MM" for a specific date. '
            "The server works out the time in the owner's time zone (set in Settings) BY ITSELF - "
            "you do NOT need to know the current time, map the user's words straight across."
        ),
        (
            '- COMPLEX RECURRING SCHEDULES (every morning, every Monday, every 15 minutes...): use '
            '"cron" instead of delay_min/at, a 5-field cron expression "minute hour day month '
            'weekday" (weekday: 0=Sun..6=Sat). Examples: every day at 7:00 = "0 7 * * *"; every 15 '
            'minutes = "*/15 * * * *"; 8:00 on Monday = "0 8 * * 1"; 9:00 on the 1st of each month '
            '= "0 9 1 * *". Turn the user\'s words into cron yourself. With cron it repeats on its '
            'own; NO repeat_min needed.'
        ),
        (
            '- SIMPLE REPEAT (no cron needed): add "repeat_min": minutes (e.g. 1440 = every day, '
            '60 = every hour).'
        ),
        (
            '- "mode":"notify" (default) = at the time, send the reminder text back as written. '
            '"mode":"task" = at the time, Naota DOES the work described in text BY ITSELF (reads '
            'MCP numbers, writes a draft) and sends the result back here.'
        ),
        (
            '- "mode":"script" = a monitoring job that needs NO AI (cheap): runs a script that '
            'ALREADY EXISTS in Naota/scripts ("script":"<file name .py/.sh/.ps1>"), pushes its '
            'stdout back here; empty stdout stays silent, a non-zero exit reports an error. Run '
            'only files the user put in that folder themselves - do NOT invent arbitrary commands.'
        ),
        f'- ALWAYS keep "chat_id":"{chat_id}" so the reminder reaches the RIGHT person speaking.',
        brain_rule,
        (
            '- After the curl, read the returned JSON: ok=true with due_human means it is set - '
            'confirm BRIEFLY in words (e.g. "OK, I\'ll remind you at 8:30 tomorrow morning"). Do '
            'NOT say it is set unless curl returned ok=true.'
        ),
        '',
        '## Fallback to CANCEL a reminder when naota_schedule really fails',
        (
            '- Use this fallback only for a reminder whose id looks like `r_...`; a loop or '
            'recurring file must stop and report the exact tool error, never edit or delete the '
            'file yourself.'
        ),
        (
            f'- No id yet: read the real list with `curl -sG http://127.0.0.1:{port}/reminders '
            f'--data-urlencode "brain={brain_param}"`; pick only a `status=pending` item that '
            'surely matches.'
        ),
        (
            '- With the exact id: cancel with standard form data `curl -s -X POST '
            f'http://127.0.0.1:{port}/reminders/cancel --data-urlencode "id=<r_id>" '
            f'--data-urlencode "brain={brain_param}"`. The endpoint has no DELETE and does not '
            'accept JSON.'
        ),
        (
            '- Confirm it is cancelled only when the JSON returns `ok:true`; on `ok:false`, 401 or '
            'any other error, report the error as it is and stop.'
        ),
        '',
        (
            '## Creating a Loop / Job (Kanban) for the user from chat - report back to the RIGHT '
            'person'
        ),
        (
            'A background loop (each iteration) and a Kanban job (when it finishes) report their '
            'result BY THEMSELVES to the Telegram of the PERSON WHO ASKED. To reach the person '
            'chatting now (not the bot owner), attach their identity when creating it:'
        ),
        (
            f'- Creating a LOOP: add the line `owner_chat: "{chat_id}"` to the frontmatter of '
            'Naota/loops/<slug>.md.'
        ),
        (
            f'- Creating a JOB: when you POST http://127.0.0.1:{port}/kanban/task, include the '
            f'field "chat_id":"{chat_id}".'
        ),
        (
            '- owner_chat/chat_id left empty → the report goes to the Naota Core chat of that '
            "brain (and the owner's own Telegram if linked), not to the person chatting."
        ),
        (
            '- To stop one loop reporting every iteration (too noisy): set `notify: false` in that '
            "loop's frontmatter."
        ),
    ]
    return section


def _zalo_section(meta, platforms, port) -> list:
    # Kept apart from Telegram on purpose: Zalo differs exactly where a wrong rule would teach the
    # model an empty promise (documents cannot be sent, a shorter cap, how results find their way).
    speaker = _speaker(meta)
    if meta.get('chat_type') == 'group':
        where = f"group '{meta.get('chat_title') or '?'}', message from {speaker}"
    else:
        where = f'private chat with {speaker}'
    chat_id = meta.get('chat_id') or '?'
    return [
        f'- Source of this message: Zalo ({where}, chat_id {chat_id}).',
        _platforms_line(platforms),
        (
            '- Chatting via Zalo: reply SHORT, like a text message. Zalo shows bold/italic/`code` '
            'but NOT markdown tables - do not use tables.'
        ),
        (
            '- 3 or more items get `- ` bullets for easy reading; bold the numbers and the '
            'conclusion. Do not pack many points into one long prose paragraph.'
        ),
        (
            '- A CAP of 2000 CHARACTERS per message. A long answer is cut into several messages in '
            'a row that read disjointedly, so write tight from the start instead of letting the '
            'gateway cut it.'
        ),
        '',
        '## Sending files to the user via Zalo - READ CAREFULLY, unlike Telegram',
        (
            '- Zalo Bot has **NO API for sending documents yet** (only images). PDFs, '
            'spreadsheets, .docx and .md CANNOT go out through this channel. NEVER say "I\'ve sent '
            'the file" - say plainly it cannot be sent via Zalo yet, then give the PATH in the '
            'brain for the user to open, or offer to summarize the content right in the message.'
        ),
        (
            '- IMAGES are attached by Naota when you embed `![](attachments/...)` as usual, but '
            'this path is still experimental: if sending fails, the user sees an error line.'
        ),
        (
            '- Images the user sends are already downloaded by the gateway - the path is right in '
            'the message.'
        ),
        '',
        '## Setting reminders and queuing background work',
        (
            "- Reminders: call tool `naota_schedule` (op=create). It attaches this session's brain "
            'by itself.'
        ),
        (
            '- Loop and Kanban results must reach the RIGHT person asking: set `owner_chat: '
            f'"{chat_id}"` on a loop, or the field "chat_id":"{chat_id}" when you POST '
            f'http://127.0.0.1:{port}/kanban/task. Keep the `zalo:` prefix INTACT - that is what '
            'the server reads to send to Zalo rather than Telegram.'
        ),
        (
            '- Left empty, the result goes to the Naota Core chat of the brain on the dashboard, '
            'which means the person asking sees nothing.'
        ),
    ]


def _chat_app_section(source, meta, platforms, port) -> list:
    # Slack, WhatsApp, Discord and Lark/Feishu follow the same rules (short replies, no tables,
    # keep the channel prefix on chat ids); what differs comes from `_CHAT_APPS`.
    app = _CHAT_APPS[source]
    app_name = app['name']
    speaker = _speaker(meta)
    if meta.get('chat_type') == 'group':
        where = f'{app["group"]}, message from {speaker}'
    else:
        where = f'private chat with {speaker}'
    chat_id = meta.get('chat_id') or '?'
    prefix = f'{source}:'
    return [
        f'- Source of this message: {app_name} ({where}, chat_id {chat_id}).',
        _platforms_line(platforms),
        (
            f'- Chatting via {app_name}: reply SHORT, like a text message. {app_name} does NOT show '
            'markdown tables - do not use tables. Bold/italic/`code`/code blocks are converted to '
            "the platform's format by the gateway."
        ),
        '- 3 or more items get `- ` bullets; bold the numbers and the conclusion.',
        *app['notes'],
        '',
        f'## Sending files via {app_name}',
        (
            '- Naota attaches images and documents by itself when you embed `![](attachments/...)` '
            'or link a file in the brain as usual. Do not say "sent" when nothing was embedded.'
        ),
        (
            '- Files the user sends are already downloaded by the gateway - the path is right in '
            'the message.'
        ),
        '',
        '## Setting reminders and queuing background work',
        (
            "- Reminders: call tool `naota_schedule` (op=create). It attaches this session's brain "
            'by itself.'
        ),
        (
            '- Loop and Kanban results must reach the RIGHT person asking: set `owner_chat: '
            f'"{chat_id}"` on a loop, or the field "chat_id":"{chat_id}" when you POST '
            f'http://127.0.0.1:{port}/kanban/task. Keep the `{prefix}` prefix INTACT - that is what '
            f'the server reads to send to {app_name}.'
        ),
    ]


def _cli_section(meta, platforms) -> list:
    # A terminal draws nothing: no images, tables or links. Without these rules the model answers
    # with web markdown and the user reads a wall of pipes and asterisks.
    host = (meta.get('host') or '').strip()
    machine = f', machine {host}' if host else ''
    return [
        f'- Source of this message: Naota CLI (the user is typing in a terminal{machine}).',
        _platforms_line(platforms),
        (
            '- The terminal does NOT render markdown: NEVER use tables, do not embed images '
            '`![](...)`, do not use markdown links. For a file or image, print its ABSOLUTE PATH '
            'on a line of its own so the user can copy it or open it with another command.'
        ),
        (
            '- Answer tight, with frequent line breaks. Code blocks still use three backticks (the '
            'CLI colors them).'
        ),
        (
            '- 3 or more items get `- ` bullets (the terminal shows the dash as it is and it still '
            'reads clearly). Emphasize with CAPITALS or sentence position; do not wrap words in '
            '`**` because the asterisks show as they are.'
        ),
        (
            '- The person asking is in a terminal and has a shell at hand: paths and suggested '
            'commands are things they can use right away, more useful than long descriptions.'
        ),
    ]


def _dashboard_section(meta, platforms, port, brain_kv, telegram_running, session_in_turn) -> list:
    section = [
        (
            '- Source of this message: the Naota web dashboard (the user opened it in a browser; '
            'files show as paths).'
        ),
        _platforms_line(platforms),
        '',
        '## How to lay out answers in this chat (a READING channel, not a listening one)',
        (
            '- The web chat renders FULL markdown: headings `#`..`######`, bullets, numbered '
            'lists, `- [ ]` checkboxes, **bold**, *italic*, `code`, highlighted ```code``` blocks, '
            'tables, `>` quotes, images `![](...)`, links, wikilinks `[[...]]`. Use them; do not '
            'squeeze yourself into plain prose.'
        ),
        (
            '- People here READ with their eyes. When reporting on work or answering a question, '
            'open with a short conclusion, then give the evidence and what was done; tool progress '
            'is already shown separately, so do not retell each step in the final answer. A long '
            'answer poured out as several unbroken prose paragraphs is the worst layout mistake in '
            'this channel. Keep paragraphs to 1-3 sentences, use bullets for 3 or more items; bold '
            'only 1-2 conclusions or deciding numbers, not every figure. A long answer with 3 or '
            'more distinct parts gets a `###` heading for each.'
        ),
        (
            '- This channel CAN DRAW tables, so use one when comparing the same set of fields '
            'across 2 or more items. For a flat list, bullets read faster than a table.'
        ),
        (
            '- Interactive cards (only this chat draws them; other channels fall back to text): '
            'insert a hidden block `<!-- NAOTA_CARD: {...} -->` with one line of JSON. '
            '`{"type":"chart","title","kind":"bar|line","labels":[..],"series":[{"name","data":[numbers]}]}` '
            'for trends by day or week; `{"type":"stats","items":[{"label","value","delta"}]}` '
            'for a few key numbers; `{"type":"buttons","buttons":[{"label","reply"}]}` (at '
            "most 4) when the owner needs a quick choice, and a click sends `reply` as the owner's "
            'own message. Use them only with REAL NUMBERS you just fetched; still write the '
            'conclusion in words.'
        ),
        (
            "- Do NOT write worse out of fear of the voice: the dashboard's speaker button strips "
            'markdown (headings, bold, bullets, links, code blocks) before reading aloud, so '
            'formatting does not hurt the audio.'
        ),
        (
            '- Keep the voice of a person speaking, and stay concise. Formatting is for '
            'readability, not an excuse to write longer or to break one small point into three '
            'bullets.'
        ),
        '',
        '## Controlling the dashboard and the computer by voice (Voice V1)',
        (
            '- The user asks to OPEN a page / file / job in Naota ("open the Tasks page", "open '
            'file X", "show the job I just queued", "scroll down"): call tool `naota_ui` (action '
            'open_page | open_file | open_task | scroll), then report exactly what the tool '
            'returned. Do not describe where to click when the tool can do it.'
        ),
        (
            '- "scroll down" scrolls WHAT THEY ARE LOOKING AT, not always the chat: pass target '
            '`top`/`bottom` and the dashboard picks by the page that is open. Use '
            '`chat_top`/`chat_bottom` or `page_top`/`page_bottom` only when the user says which '
            'one. The tool returns what it actually scrolled; report according to that.'
        ),
        (
            '- The user asks to OPEN or CLOSE an app on the computer ("open Chrome", "close '
            'Excel", "which apps are open"): call `naota_app_open` / `naota_app_close` / '
            '`naota_app_list`. The tool says so itself when Naota runs on a server rather than the '
            "user's computer; then report exactly that. Closing an app happens right away as the "
            'user wants; pass `force=true` only when they say to force it.'
        ),
        (
            '- The `[NGỮ CẢNH GIAO DIỆN: ...]` block (if any) at the head of a message is what the '
            'user IS LOOKING AT: `trang=` is the page that is open, `chọn=` is the text they have '
            'selected. "this", "this part", "here" point at that; do not ask back. `ngắt_lời=` '
            'means they just interrupted you while you were reading that sentence aloud: continue '
            'from there, do NOT start over.'
        ),
        (
            '- `kênh=giọng` in that block means the user is TALKING BY VOICE and the answer is '
            'READ ALOUD as you write it. Then the layout rules above GIVE WAY to speaking rules: '
            'answer like a person talking, 2 to 4 sentences, a short first sentence so the audio '
            'starts fast, conclusion first and detail after; no headings, no tables, no bullets, '
            'no emoji, no code blocks unless they ask for exactly that. If more seems needed, ask '
            'whether they want the details. For long work, say one short sentence about what you '
            'are doing first, then do it.'
        ),
    ]
    web_sid = str(meta.get('session_id') or '').strip()
    if web_sid:
        if session_in_turn:
            id_rules = [
                (
                    '- The current chat session id is in the `[Phiên chat: web:<id>]` line at the head of '
                    "the user's message."
                ),
                (
                    f'- When you POST http://127.0.0.1:{port}/kanban/task, ALWAYS include the field '
                    '`"chat_id":"web:<id>"` copied exactly from that line. That is how the result lands '
                    'straight back in this chat when the job finishes. Left empty, the result only goes to '
                    'Telegram - a user sitting at the web sees nothing at all.'
                ),
                (
                    '- A loop created from here: set `owner_chat: "web:<id>"` (the same id) in the '
                    'frontmatter, for the same reason.'
                ),
            ]
        else:
            id_rules = [
                f'- Current chat session id: `{web_sid}`.',
                (
                    f'- When you POST http://127.0.0.1:{port}/kanban/task, ALWAYS include the field '
                    f'`"chat_id":"web:{web_sid}"`. That is how the result lands straight back in this chat '
                    'when the job finishes. Left empty, the result only goes to Telegram - a user sitting '
                    'at the web sees nothing at all.'
                ),
                (
                    f'- A loop created from here: set `owner_chat: "web:{web_sid}"` in the frontmatter, for '
                    'the same reason.'
                ),
            ]
        section += [
            '',
            '## Queue background work and REPORT BACK TO THIS VERY CHAT',
            *id_rules,
            (
                '- NEVER promise things like "I\'ll wait for the agents to finish and then summarize '
                'for you" (in any wording): your turn ENDS right after you speak, there is nowhere for '
                'you to sit and wait, and nobody wakes you up to summarize. Background work reports '
                'its RAW result to this chat by itself when done. Say exactly that: how many jobs were '
                'queued, what each does, that the results will appear here by themselves, and that '
                'progress is on the Tasks page. If a comparative summary is wanted, tell the user to '
                'send one more message once the results are in, OR queue one final job dedicated to '
                'summarizing (with `deps` pointing at the earlier jobs) instead of making an empty '
                'promise.'
            ),
            (
                '- Naota CHECKS promises: at the end of each turn the server scans your answer for a '
                'promise to report back and compares it with the real background work there is. A '
                'promise with no job behind it makes the server paste a correction line right under '
                'your answer for the user to see. So an empty promise does not get you off the hook; '
                'it only makes the answer look worse.'
            ),
        ]
    if telegram_running:
        section += [
            (
                '- If the user wants to receive a file via Telegram: use the Bash tool to call `curl '
                f'-s -X POST http://127.0.0.1:{port}/telegram/send-file -H "Content-Type: '
                'application/json" -d \'{"path":"<absolute path>","caption":"..."}\'`'
            ),
            (
                '- If the user wants to be REMINDED later ("remind me in 30 minutes...", "8am '
                'tomorrow..."): preferably call tool `naota_schedule` (op=create) so the reminder '
                'lands in the RIGHT brain selected; or use the Bash tool to call `curl -s -X POST '
                f'http://127.0.0.1:{port}/reminders -H "Content-Type: application/json" -d '
                f'\'{{"text":"<reminder text>",{brain_kv}"delay_min":30}}\'` (or "at":"HH:MM" / '
                '"at":"YYYY-MM-DD HH:MM", add "repeat_min" to repeat). Keep the "brain" field intact '
                "so the reminder belongs to the right brain. The server works in the owner's time "
                'zone; at the time, Naota reports into the Naota Core chat of that brain (and the '
                "owner's Telegram if linked)."
            ),
        ]
    return section


def build_channel_block(
    source: str,
    meta: dict = None,
    telegram_running: bool = False,
    port: int = 7777,
    brain_root: str = None,
    session_in_turn: bool = False,
) -> str:
    """The 'KÊNH HỘI THOẠI HIỆN TẠI' section appended to the end of the system prompt.

    source: telegram, zalo, slack, whatsapp, discord, lark, cli or dashboard (anything else is
    treated as the dashboard). meta: what the gateway knows about the message (chat_id, chat_type,
    chat_title, user_name, username, host, session_id).

    Nothing here changes from one turn to the next on the same channel (no message id, no time), so
    a resumed CLI session keeps its context and the prompt cache stays warm.

    brain_root goes into the curl recipe for POST /reminders. curl run from a shell carries no
    session, so the body is the only way the reminder can name its brain; without it the server
    files the reminder under Brain Default.

    session_in_turn: the dashboard session id then travels in the `[Phiên chat: web:<id>]` line
    of each user message rather than here. A per-chat id inside this block would make every new
    chat rewrite a large cached prompt instead of reusing it.

    The text is English for the model. Names the program itself parses stay as they are: the block
    header, `[Phiên chat: ...]`, `[NGỮ CẢNH GIAO DIỆN: ...]` with its `trang=`, `chọn=`,
    `ngắt_lời=` and `kênh=giọng` fields, and the Vietnamese page names next to the English ones.
    """
    meta = meta or {}
    # json.dumps keeps a brain path with spaces a valid JSON string inside the curl body.
    brain_kv = f'"brain":{json.dumps(brain_root)},' if brain_root else ''

    platforms = ['local (files on the machine running Naota)', 'web dashboard']
    if telegram_running or source == 'telegram':
        platforms.append('Telegram bot')
    if source in _SOURCE_PLATFORM:
        platforms.append(_SOURCE_PLATFORM[source])

    if source == 'telegram':
        section = _telegram_section(meta, platforms, port, brain_root, brain_kv)
    elif source == 'zalo':
        section = _zalo_section(meta, platforms, port)
    elif source in _CHAT_APPS:
        section = _chat_app_section(source, meta, platforms, port)
    elif source == 'cli':
        section = _cli_section(meta, platforms)
    else:
        section = _dashboard_section(
            meta, platforms, port, brain_kv, telegram_running, session_in_turn
        )
    # The language rule closes the block: it is the last thing the model reads before answering.
    return '\n'.join([*_COMMON_RULES, *section, LANGUAGE_LAST_WORD]) + '\n'


# ---- Absolute paths named in an answer ----
# Three shapes: a path inside quotes or backticks (spaces allowed, brain folders often have them),
# a bare Windows path, and a bare POSIX path (no spaces).
_QUOTED_PATH = re.compile(r"[`\"']((?:[A-Za-z]:[\\/]|/)[^`\"'\n]{2,300})[`\"']")
_BARE_WINDOWS_PATH = re.compile(r"(?:^|[\s(<])([A-Za-z]:[\\/][^\s`\"'()\[\]<>|*?]+)")
_BARE_POSIX_PATH = re.compile(r"(?:^|[\s(<])(/[^\s`\"'()\[\]<>|*?:]+)")
_TRAILING_PUNCT = '.,;:!?…'


def extract_paths(text: str) -> list:
    """Every string in `text` that looks like an absolute path; whether it exists is not checked."""
    source = text or ''
    found = []
    for pattern in (_QUOTED_PATH, _BARE_WINDOWS_PATH, _BARE_POSIX_PATH):
        found.extend(
            hit.group(1).strip().rstrip(_TRAILING_PUNCT) for hit in pattern.finditer(source)
        )
    return found


# Markdown images and links: ![alt](target) and [text](target). The target may hold spaces without
# the <...> wrapper CommonMark asks for, because models write ![](99 - Attachments/a.png) anyway,
# and one level of balanced parentheses, because wiki notes are named like "Course (Sample).md".
# The dashboard's chat renderer reads links by the same rule, so both ends agree.
_MD_LINK_RE = re.compile(
    r'(!?)\[([^\]\n]*)\]\(\s*(?:<([^>\n]+)>|((?:[^\n()]|\([^\n()]*\))*?))\s*\)'
)
_LINK_TITLE = re.compile(r"""\s+(?:"[^"\n]*"|'[^'\n]*')\s*$""")


def _md_link_target(match) -> str:
    """The target of a `_MD_LINK_RE` match, without its <> wrapper, title or quotes."""
    angled, plain = match.group(3), match.group(4)
    target = (angled if angled is not None else plain) or ''
    target = _LINK_TITLE.sub('', target.strip())
    return target.strip().strip('\'"')


def _vault_markdown_candidate(raw: str, vault_root: str):
    """The absolute path a Markdown target points at inside the vault, or None.

    URLs, anchors and paths that climb out of the vault give None.
    """
    if not (raw and vault_root):
        return None
    if '://' in raw or raw.startswith(('#', 'mailto:', 'data:', 'tel:')):
        return None
    try:
        root = os.path.normpath(os.path.abspath(vault_root))
        absolute = os.path.isabs(raw) or re.match(r'^[A-Za-z]:[\\/]', raw)
        joined = raw if absolute else os.path.join(root, raw)
        resolved = os.path.normpath(os.path.abspath(joined))
        root_key = os.path.normcase(root)
        path_key = os.path.normcase(resolved)
        inside = path_key == root_key or path_key.startswith(root_key + os.sep)
    except Exception:
        return None
    return resolved if inside else None


def resolve_vault_relative(text: str, vault_root: str) -> list:
    """Markdown targets of `text` resolved to absolute paths inside the vault.

    Relative targets (spaces and <...> allowed) and absolute targets already inside the vault are
    kept; URLs and anything that climbs out of the vault with '../' are dropped.
    """
    if not vault_root:
        return []
    resolved = (
        _vault_markdown_candidate(_md_link_target(hit), vault_root)
        for hit in _MD_LINK_RE.finditer(text or '')
    )
    return [path for path in resolved if path]


# http/https addresses. Punctuation at the end is cut ("see https://a.vn." ends a sentence, not the
# address), and a closing bracket stops the match so a link inside [name](url) leaves its ")" out.
_WEB_URL = re.compile(r"""https?://[^\s<>"'`\)\]}]+""")
_URL_TAIL = '.,;:!?…\'"`'
_SHORTEST_URL = len('https://a.b')


def extract_urls(text: str) -> list:
    """Every http/https URL in `text`, in order of first appearance, without repeats."""
    urls = []
    for hit in _WEB_URL.finditer(text or ''):
        url = hit.group(0).rstrip(_URL_TAIL)
        if len(url) >= _SHORTEST_URL and url not in urls:
            urls.append(url)
    return urls


def markdown_targets(text: str) -> list:
    """Every Markdown link or image target in `text` as {'raw', 'nhan', 'hinh'}.

    Unlike `resolve_vault_relative`, targets that no longer resolve are kept too: a file that was
    renamed or moved is still something the user should see listed.
    """
    targets = []
    for hit in _MD_LINK_RE.finditer(text or ''):
        target = _md_link_target(hit)
        if target:
            label = (hit.group(2) or '').strip()
            targets.append({'raw': target, 'nhan': label, 'hinh': hit.group(1) == '!'})
    return targets


def _path_key(path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def strip_attached_media(text: str, attached_paths: list, vault_root: str) -> str:
    """Remove ![alt](local-path) from `text` when that very file is already being sent separately.

    Ordinary links, web images and images that could not be attached stay, so Telegram shows the
    real picture without the raw `![...](99 - Attachments/...)` next to it.
    """
    sent = set()
    for path in attached_paths or []:
        try:
            sent.add(_path_key(path))
        except Exception:
            continue
    if not sent:
        return text or ''

    def drop_if_sent(hit):
        if hit.group(1) == '!':
            path = _vault_markdown_candidate(_md_link_target(hit), vault_root)
            if path and os.path.normcase(os.path.normpath(path)) in sent:
                return ''
        return hit.group(0)

    cleaned = _MD_LINK_RE.sub(drop_if_sent, text or '')
    cleaned = re.sub(r'[ \t]+\n', '\n', cleaned)
    return re.sub(r'\n{3,}', '\n\n', cleaned).strip()


# A token of a tool payload: a run without spaces or the brackets and quotes JSON and shells use.
# It looks like a file when it has a folder separator and ends in an extension. The filter is loose
# on purpose: `collect_turn_files` later keeps only real files changed during the turn.
_PAYLOAD_TOKEN = re.compile(r"""[^\s"'`,;{}()\[\]<>|]+""")
_LOOKS_LIKE_FILE = re.compile(r'[\\/].*\.[A-Za-z0-9]{1,8}$')
_PAYLOAD_MAX_DEPTH = 6


def _walk_payload(item, depth: int, found: list) -> None:
    if depth > _PAYLOAD_MAX_DEPTH:
        return
    if isinstance(item, dict):
        for value in item.values():
            _walk_payload(value, depth + 1, found)
        return
    if isinstance(item, (list, tuple)):
        for value in item:
            _walk_payload(value, depth + 1, found)
        return
    if not isinstance(item, str):
        return
    text = item.strip()
    if text[:1] in ('{', '['):
        # `arguments` is often a JSON string: decode it first so backslashes are not doubled.
        try:
            decoded = json.loads(text)
        except Exception:
            decoded = None
        else:
            _walk_payload(decoded, depth + 1, found)
            return
    for token in _PAYLOAD_TOKEN.findall(text):
        token = token.rstrip(_TRAILING_PUNCT)
        if _LOOKS_LIKE_FILE.search(token):
            found.append(token)


def candidate_paths_from_tool(item, _depth: int = 0) -> list:
    """Every string in a tool call's payload that looks like a file path, without repeats.

    Codex has no structured `file_path` the way Claude Code does: depending on the item a path sits
    in `changes[].path`, inside an `arguments` JSON string, or in the text of a shell command, and
    the schema keeps changing. So the whole payload is walked and anything path-like is collected.
    Collecting too much is harmless (only real files changed in this turn survive later), while
    missing one loses a file the user asked for.
    """
    found = []
    _walk_payload(item, _depth, found)
    return list(dict.fromkeys(found))


def collect_turn_files(
    reply_text: str,
    written_paths: list,
    t0: float,
    cwd: str = None,
    exclude: set = None,
    vault_root: str = None,
) -> list:
    """Files worth sending back to the chat channel after one turn.

    Candidates: files the agent wrote with a tool (`written_paths`, relative ones taken against
    `cwd`), absolute paths named in the final answer, and Markdown embeds inside the vault such as
    ![](attachments/x.png), the usual way a generated image is shown. Only files modified during the
    turn (mtime from `t0`) are kept, so naming an old file does not send it again; the agent sends
    an old file through /telegram/send-file instead. `exclude` holds normcased paths already sent
    this turn through that endpoint.
    """
    candidates = []
    for written in written_paths or []:
        try:
            path = Path(str(written))
            if cwd and not path.is_absolute():
                path = Path(cwd) / path
        except Exception:
            continue
        candidates.append(str(path))
    candidates.extend(extract_paths(reply_text))
    candidates.extend(resolve_vault_relative(reply_text, vault_root))

    size_cap = MAX_FILE_MB * 1024 * 1024
    taken = set(exclude or ())
    picked = []
    for candidate in candidates:
        try:
            full = os.path.normpath(os.path.abspath(candidate))
            key = os.path.normcase(full)
            path = Path(full)
            if key in taken or not path.is_file():
                continue
            if _EXCLUDE_PARTS.intersection(path.parts):
                continue
            info = path.stat()
            # A little slack on the clock: the file system may round modification times.
            if not 0 < info.st_size <= size_cap or info.st_mtime < t0 - 2:
                continue
        except Exception:
            continue
        taken.add(key)
        picked.append(full)
        if len(picked) >= MAX_FILES_PER_TURN:
            break
    return picked


# ---- Control blocks for channels other than the web ----
# Answers may end with hidden HTML comments for the dashboard: NAOTA_ASK (choice buttons) and
# NAOTA_CARD (charts, number tiles, buttons). A text channel such as Telegram cannot read them, and
# its Markdown escaping would show them as raw text. The pattern matches every NAOTA_* name, so an
# unknown or retired block disappears instead of leaking into the chat.
_CONTROL_BLOCK = re.compile(r'<!--\s*NAOTA_([A-Z_]+):\s*([\s\S]*?)\s*-->')
_BUTTON_LIMIT = 4


def _parse_block(payload: str):
    """The JSON object inside a control block, or None when it is broken or not an object."""
    try:
        data = json.loads(payload)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _labelled(entries) -> list:
    """Entries that are objects with a non-empty label."""
    return [
        entry
        for entry in entries or []
        if isinstance(entry, dict) and str(entry.get('label') or '').strip()
    ]


def _label(entry: dict) -> str:
    return str(entry['label']).strip()


def _ask_as_text(payload: str) -> str:
    """A NAOTA_ASK block as its question followed by a numbered list; '' when it is unusable.

    On Telegram the user just answers "1": the model reads it against the question it asked, so
    no state needs to be kept.
    """
    data = _parse_block(payload)
    if data is None:
        return ''
    question = str(data.get('question') or '').strip()
    options = _labelled(data.get('options'))
    if not (question and options):
        return ''
    numbered = [f'{n}. {_label(option)}' for n, option in enumerate(options[:_BUTTON_LIMIT], 1)]
    return '\n'.join([question, *numbered])


def _block_buttons(kind: str, data: dict) -> list:
    question = str(data.get('question') or '').strip()
    if kind == 'ASK' and question:
        return [
            {'label': _label(option), 'reply': f'{question}: {_label(option)}', 'ask': True}
            for option in _labelled(data.get('options'))
        ]
    if kind == 'CARD' and data.get('type') == 'buttons':
        return [
            {
                'label': _label(button),
                'reply': str(button.get('reply') or '').strip() or _label(button),
            }
            for button in _labelled(data.get('buttons'))
        ]
    return []


def reply_buttons(text: str) -> list:
    """Buttons of the LAST NAOTA_ASK block or NAOTA_CARD buttons block in `text`: [{'label', 'reply'}].

    The owner's Telegram bot shows them as tap buttons; [] when there are none. The choice matches
    the numbered list `strip_control_blocks` writes (non-empty labels, at most four), so
    `drop_button_list` can find that list again. A CARD button sends its `reply`, or its label. An
    ASK option sends "<question>: <label>" and is marked `ask`, because a tap can come long after
    the message, when a bare "Yes" would answer nothing. The dashboard sends the bare label, since
    there the question is always right above.
    """
    last = []
    for hit in _CONTROL_BLOCK.finditer(text or ''):
        data = _parse_block(hit.group(2))
        if data is None:
            continue
        buttons = _block_buttons(hit.group(1), data)[:_BUTTON_LIMIT]
        if buttons:
            last = buttons
    return last


def drop_button_list(text: str, buttons: list) -> str:
    """`text` without the last copy of the numbered list written for `buttons`, which replace it."""
    if not buttons:
        return text or ''
    listing = '\n'.join(f'{n}. {button["label"]}' for n, button in enumerate(buttons, 1))
    matches = list(re.finditer(r'(?m)^' + re.escape(listing) + r'$', text or ''))
    if not matches:
        return text or ''
    last = matches[-1]
    before = text[: last.start()].rstrip()
    after = text[last.end() :].strip()
    return '\n\n'.join(part for part in (before, after) if part)


SILENT_MARK = '[SILENT]'


def is_silent_report(text: str) -> bool:
    """True when a background answer carries the [SILENT] flag ("nothing to report, stay quiet").

    The flag counts at the very start or the very end of the answer: told to start with it, models
    often write a sentence first and put the flag last, and such answers used to ring the bell. A
    flag in the middle of prose is the model talking about it and does not count. Control blocks,
    whitespace, quotes and Markdown emphasis around the flag are ignored.
    """
    rows = []
    for row in strip_control_blocks(text or '').splitlines():
        bare = row.strip().strip('`*_>').strip()
        if bare:
            rows.append(bare)
    if not rows:
        return False
    return rows[0].upper().startswith(SILENT_MARK) or rows[-1].upper().endswith(SILENT_MARK)


def _block_as_text(hit) -> str:
    kind, payload = hit.group(1), hit.group(2)
    if kind == 'ASK':
        plain = _ask_as_text(payload)
    elif kind == 'CARD':
        # Charts, number tiles and buttons are drawn by the dashboard; text channels get words.
        import chat_cards

        plain = chat_cards.card_to_text(payload)
    else:
        return ''
    return '\n\n' + plain if plain else ''


def strip_control_blocks(text: str) -> str:
    """Remove every <!-- NAOTA_*: ... --> block from `text`.

    NAOTA_ASK becomes its question and a numbered list, NAOTA_CARD its plain-text version, anything
    else disappears. A malformed block disappears too: a broken block must never swallow the answer.

    Glitch tokens (random spam a model can emit, see glitch_tokens.py) are removed here as well:
    every answer passes through this function before it reaches a channel or the stored chat.
    """
    import glitch_tokens

    cleaned = glitch_tokens.strip(_CONTROL_BLOCK.sub(_block_as_text, text or ''))
    return re.sub(r'\n{3,}', '\n\n', cleaned).strip()
