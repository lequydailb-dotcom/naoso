# Changelog

*[Tiếng Việt](CHANGELOG.md) · **English***

NAOSO release history. Newest first.

## [1.160.1] - 2026-12-19
### Fixed

## [1.160.0] - 2026-12-19
### Added
- **Go back to a pack's previous version in the Store.** After an update, NAOSO keeps the old version on the machine. If the new one misbehaves, press **Back to ...** on the pack card. Press it again to return to the newer version.
- The pack's settings, data and on/off switch stay as they are. If the kept version was changed on disk or does not fit the NAOSO version you run, NAOSO says so and does not run it.
- **If a new version cannot run, NAOSO keeps the one in use** instead of leaving the pack doing nothing.

## [1.103.0] - 2026-12-06
### Fixed
- **A task card in the chat keeps its tick.** Ticking it, leaving the chat and coming back used to show it undone, though the tick was saved. The card now reads the real state from Tasks, ticks made on the Tasks page included.
- **The task name on the card is no longer blue like a plain link**, matching the row on the Tasks page.

## [1.102.0] - 2026-12-06
### Improved
- **More room on the Browser page.** The page header at the top is gone and its height goes to the web page. On a phone the address bar is wider too, as the key button shows only while a web page is open.
- **A blank tab opens on an address box in the middle.** Right after the browser starts, or after New tab, type an address or a search into the large box and press the arrow. Blank tabs are now called New tab instead of about:blank.

## [1.101.0] - 2026-12-05
### Improved
- **The bot form picks its Agent from a search list.** Type a name or role (diacritics optional); each Agent is a row with its face. The chosen one shows as a card with Edit and Change. The bot name box stays.
- **A new bot has no Agent picked in advance.** Without one, the form points at the spot to choose instead of a generic error.
- **A tidier "Answers on" block.** Each account is a chip with its logo, name and channel, with Change at the top of the section.

## [1.100.0] - 2026-12-05
### Added
- **A Browser page (Capabilities group).** A real Chromium runs on the NAOSO machine and shows right in the dashboard, on a phone too. It stops by itself after 10 minutes with no viewer.
- **Sign in, press Save sign-in, done.** The session goes straight to the Cookies page, no exporting by hand. When NAOSO runs on a VPS the site sees NAOSO's IP, so it asks for verification less often.
- **Sign in again in the Browser.** Every card on the Cookies page has this button for when a session expires.
- **Downloads land in the brain**, with a Downloads panel to delete them or clean up after 30 days. On Windows the browser closes with NAOSO.

## [1.99.0] - 2026-12-05
### Added
- **Task and habit reminders carry a task card in the chat.** It looks like the row on the Tasks page: a round tick box, the name and a button that opens it in Tasks.
- **Tick it done without leaving the chat.** A habit lights a flame, a task shows a green tick, and a second press undoes it. Appointments show a calendar icon and no tick box.
- Telegram and Zalo still get the short plain line.

## [1.98.0] - 2026-12-05
### Added
- **Bots reply after a random few seconds.** By default a bot waits 3-10 seconds while showing "typing", so it reads more like a person and looks less like a bot to the platform. Each bot can change this range under "Random reply time"; 0 to 0 answers at once.
- **Take a chat while the bot waits and it stays quiet.** Switching the chat to "I reply", or a staff member answering during the wait, drops the bot's reply.
- **Hand one chat to another partner.** On the Conversations page, the "Ask the agent" panel has a Change button: pick another partner from the bot's brain to look after this customer. From the next message the bot answers as that partner, and its replies in the inbox carry that partner's name. The bot's other customers stay with the bot's own partner. "Back to the bot's partner" hands the chat back.
### Fixed
- **A chat with a partner no longer shows change lines like "Created schedule · Undo".** The line sometimes showed schedules other work made during the chat (an order payment reminder, for example), while that work already reports them where it runs. The changes themselves still happen as before (the schedule is still on the Tasks page); only the line is gone from partner chats. Chats with NAOSO keep the line.

## [1.97.0] - 2026-12-05
### Added
- **The custom API card learns every endpoint.** Paste the address and API key and NAOSO finds the API's description (OpenAPI, Swagger, Postman) and keeps it as an API map, so the AI looks up the right endpoint before calling it. The connection's menu shows the endpoint count, where the key goes, and a refresh button.
- **Code mode can write through a custom API.** On a Full-access connection, one script can create, change or delete through that API, with a cap on writes per run and per 10 minutes.
### Fixed
- **Refreshing an API map clears the "truncated" mark.** Once the description reads in full, the card no longer reports the map as cut from an earlier read.
- **Deleting a custom API connection leaves no map behind.** Even when it is deleted while NAOSO is still reading its description.
- **Refused writes no longer count toward the 10-minute cap.** A limited loop whose writes are refused no longer gets your own scripts refused on the same connection.
### Improved
- **The card says when you set the key format yourself.** The connection menu shows "Key format: set by you" instead of nothing, and the (i) notes that a GraphQL API needs Full access even to read.

## [1.96.0] - 2026-12-04
### Improved
- **Wiki questions cost far fewer tokens.** NAOSO searches `wiki/` and `sources/` with the new `naota_wiki` tool and reads only the passage or section it needs, instead of the whole index and then every page in full. Typing without accents still finds matches.
- **It knows what was cut.** An answer over the ceiling always keeps the best match and names what was left out, with how to fetch it all.
- **A compact wiki map.** Ask for the "wiki map" to see page counts, the most linked pages, orphan pages and broken links in about 1,500 characters. Turn it off with `NAOTA_WIKI_RECALL=0`.

## [1.95.0] - 2026-12-04
### Added
- **Add an MCP by pasting its link and clicking Connect.** NAOSO probes the server before saving: an open server just works, one that wants a sign-in opens the sign-in page right away, one that wants a key shows a single API key box. The name fills itself in, the rest sits under Advanced.
- **Asking NAOSO in chat to add an MCP returns the sign-in link.** Once signed in, the connection switches on and NAOSO reports back in that same chat.
- **A connection card that is red for want of a sign-in has a Sign in button on the card.**
### Fixed
- **A machine with only OpenRouter (or another model) connected, where Claude Code is installed but not signed in, now just works.** No more "No AI model connected", no "Claude Code lost its sign-in" every 10 minutes, and a chat channel never sends the "Not logged in · Please run /login" line to whoever wrote.
- **The main model steps aside by itself.** While Claude Code is not signed in, the first card that can run is the main model, as the Models page shows. Once Claude Code signs in, it takes its place back.
### Security
- **Read-only asks only for read access.** A read-only OAuth connection no longer requests scopes such as trade, send or delete when the server offers a separate read scope.

## [1.94.0] - 2026-12-04
### Added
- **A bot out of model quota can answer on the next model.** Each bot's settings have a new switch, "Model out of quota: answer on the next model". When it is on and the bot's model runs out of quota (for example Antigravity's "quota reached"), the bot answers the customer on the next model of the Models page's order, keeping its Agent and access level. A turn that already used a tool is not run again, so nothing is done twice. The customer never sees the routing line. Off by default.
- **A bot's answer under a Facebook comment names the commenter.** The bot's public answer under a Page comment now tags the person who commented (blue name, they get a notification). Meta allows the tag only for an app with the Page Mentioning feature: on a Page where it is refused, or where the tag comes out as raw text, NAOSO posts the answer again without the tag and stops tagging on that Page. Instagram is unchanged.
- **Sort chats into projects by asking.** Say "suggest projects for my unsorted chats" and NAOSO lists which chat fits which project, as Sure or Maybe, with the words that matched. Say "put this chat in project X" and it does. NAOSO only looks at the chats of the open brain and never creates a project. A chat already in another project moves only when you say so.
- **Put chats in projects by themselves (optional).** The project menu of the chat list has a new switch, "Put chats in projects by themselves", off by default. When it is on, a chat in no project that clearly belongs to one goes into it, with a line "Added this chat to the project" and an Undo button. A chat that only may belong gets a suggestion line with an "Add to it" button. Each chat is told once.
- A project note of kind "term" works as a keyword that tells the project's chats apart.
### Fixed
- **Customer bots on Claude Code no longer answer like a coding assistant.** A bot's turn now runs in an empty folder of its own, loads none of the owner's CLAUDE.md or settings, and the customer's words always come labelled "[Customer message]". Before, a first message of just a sticker or a short word could get a reply asking the customer what to do in the server's install folder.
- **A full-access customer bot no longer forgets a staff message when a turn fails.** When the bot's previous turn sent nothing, the next one is shown again what the staff and the owner wrote in the private chat, so it does not contradict what the staff just told the customer.
- **A restricted background workflow step of an agent on Ollama now really runs on Ollama.** It used to run on Claude Code without a word, dropping the chosen Ollama model. The step now runs on Ollama (local or Ollama Cloud) with only the tools the step grants and no shell. If Ollama is not set up or cannot be reached, the step fails with a clear error instead of moving to Claude Code.
- **A Zalo group bot set to Every message answers photos sent with no words.** Before, a plain group photo was only remembered for that person's next message, in every mode, so the bot stayed silent when a customer sent only photos. Now several photos in a row from one person get one answer once they have stopped for 20 seconds; a message from them meanwhile is answered with the photo attached, never twice. Other modes are unchanged.
### Security
- **An answer naming one of the server's folders never reaches a customer.** NAOSO holds it back and tells the owner in the bell. A path on the customer's own computer (such as C:\Users) still goes out.

## [1.93.1] - 2026-12-03
### Fixed
- **An update no longer ends with "Local changes could not be restored on the new version".** A file holding the notification queue was shipped in the release by mistake, so every update took it for a hand edit of the code. The new version installed correctly; only the warning was wrong. The update to this version may still show it one last time.

## [1.93.0] - 2026-12-03
### Fixed
- **Every Claude run follows the account order of the Claude Code card.** Only the dashboard chat, Telegram and background work did before. Summaries, titles, bots with tools, the wiki lint, workflow steps and voice calls still ran on account 1, even with account 1 switched off.
- **The usage ring is kept per account.** Moving to another account no longer shows the old account's percentages and plan name (a Max account in first place still read "Claude · Pro" at 71%).
- **The Claude Code card names the claude.ai sign-in that runs, its e-mail and plan,** with a **Switch claude.ai account** button. "Get a new token" only replaced the backup token, while the old sign-in (possibly another account) kept running without the card saying so.
- **Connect Claude: when step 2 cannot get the backup token, the card says step 1 signed in,** with a retry and Later. The card used to keep reading "Not signed in", so the whole sign-in looked failed. NAOSO also waits longer (45 seconds) for Claude Code on a slow machine.
- **On a Mac, NAOSO reads Muse Gateway's admin key by itself** (it used to look in the wrong folder, so the key had to be typed).
- **When the gateway moves to another port (`muse serve --port 8090`), NAOSO follows it** without the address being typed again.
- **Scheduled jobs write in their own brain.** A background job's file tools used to follow the brain of the most recent chat, so a job of brain A could write into brain B. Each job now stays in its own brain.
- **A coding loop at Full access can write under Naota/.** It used to be held back like a lighter level.
- **Long text inside a stored tool result can be read.** `naota_query` no longer refuses a path that points at a long text or an object.
- **The model-change notice carries the number to undo it,** and a skipped model is no longer counted as a failed run.
- **Customer bots know the current time,** so they can tell whether a message came before or after an order. The stored conversation keeps the customer's own words.
- **The phone keyboard no longer hides a reply draft in the Inbox.** While a draft is edited the extra buttons step aside and Send scrolls into view.
- **The "remembered" note under an answer lists this chat's memories only,** not one another chat just saved.
- **The Tasks page no longer throws after leaving it during an undo countdown.**
- **Windows: NAOSO finds a Claude Code installed from inside the Claude Desktop app,** and the missing-Claude message says how to reinstall it properly.
- **Long schedules no longer lose their last steps.** A schedule's text used to be cut at 2,000 characters without a word, so a many-step job could skip its later steps. It is now kept whole up to 20,000 characters; anything longer is refused when it is created or edited, so it can be shortened or split.
### Improved
- **Reminder results fold to a one-line strip.** A reminder or loop that ran fine folds to a strip like the background-job strip of the top bar: an icon, the schedule's name and the run time. A tap opens the result, with an icon button to the Recurring work page. Failed, blocked, asking or unverified cards stay open so they are read at once. The page button on job cards is now an icon, with fewer words.

## [1.92.0] - 2026-12-03
### Fixed
- **An assistant's scheduled jobs show in its Jobs tab.** Reminders and loops that run as an assistant used to appear only on the Tasks page. They now have a "Scheduled jobs" source in that assistant's Jobs tab: running now, when they run next, how they repeat, and an Open button that leads to the Tasks page.
### Improved
- **Finished jobs fold away like the archive.** The Jobs tab opens on what is still going; Done folds into one line that opens on a click, and the choice is remembered.

## [1.91.0] - 2026-12-03
### Fixed
- **The Anthropic API brain no longer stops mid-turn when calling tools:** with Claude Opus 5.5, Sonnet 5.5 and Fable, long turns failed with "Invalid signature in thinking block ... bound to a different conversation" after NAOSO shortened old tool results. NAOSO now asks Anthropic to skip the old thinking blocks that no longer match, or removes them and sends the round again, so the turn carries on to the end.
- **Haiku 5.5 takes the thinking depth setting:** NAOSO used to send it the older setting that model refuses.
- **The caret no longer jumps around after an agent or skill chip:** after you pick an agent or skill in the message box and keep typing, the caret sits right after what you typed instead of almost one letter early, on phones and computers.
- **Bots no longer slip Chinese gambling-app or porn-site names into an answer.** Models of the GPT-4o family and later now and then emit a junk Chinese token at random (for example the gambling app "彩神争霸电脑版"), mostly at the end of a very short answer. NAOSO now removes these strings before an answer goes to any channel (Zalo, Telegram, Messenger, inbox, reminders, background results) and before it is stored. Ordinary Chinese text is kept. An answer made of nothing but junk counts as a failed turn, so the customer receives nothing.
- **Installing on Hostinger is no longer blocked at 32,768 characters:** the compose file for Docker Manager is a quarter smaller (shorter comments, same settings), so hPanel accepts it even after you add a domain in its editor. A project made from an older file: in Docker Manager, Compose, URL, paste the install link again and Deploy under the same project name; your data stays.
- **Installing from the store no longer stops at the download step with a 404:** GitHub answers a stale saved token with 404 as if the file were missing. NAOSO now asks once more without the token, since store files are public.
- **Captioned images an agent sends over Zalo no longer go missing from the Chatbot inbox.** When an image send had failed or not yet echoed in the previous 15 minutes, the Zalo read loop took the account's next image for that image's echo and dropped it. The customer still got the message (for example a bill photo with the order details), but the inbox had no row for it. A captioned image is now always written to the inbox, and a failed image send no longer leaves a record behind.

## [1.90.2] - 2026-12-04
### Fixed
- **The Update button could not reach a new version.** The app checked the upstream NAOTA repo for the latest version (so it reported 1.96.0) but downloaded from the NAOSO repo, so it always said "not published yet". Every version check, log and notice now reads from the NAOSO repo (`server/release_repo.py`).
### Removed
- **Removed the GitHub star invitation** (the invite card, the Star button, and their routes and assets).
- **Removed community and footer links to the upstream repo.** The footer now reads "by ĐẠI LÊ AI".

## [1.90.1] - 2026-12-02
### Added
- **NAOSO merges the whole NAOTA 1.61 to 1.90 line and keeps the NAOSO branding.** NAOTA's new features (Agent workbench with file attachments, private replies to commenters, inbox that reloads only on change, multi-project assistants...) are all in this build.
### Improved
- **3D office: each assistant's desk shows their role**, and each automated job's desk shows its last run time (from 1.60.5).

## [1.142.0] - 2026-12-15
### Added
- **A customer settles, a draft order waits for you.** Switch it on in the bot's settings on the Chatbot page: "Customer settles an order: draft it automatically". When a customer sends a phone number or says they settle or where to deliver, then stops typing for a few minutes, the AI fills a draft order in the chat's Info panel and tells you in the bell.
- You still check, fix and tap Approve as before. Nothing is sent to the customer, nothing goes to the POS, and a draft you made or approved is never replaced. Off by default, since each draft costs one background model turn.

## [1.141.0] - 2026-12-15
### Fixed
- **Long skills no longer lose their middle.** On brains that run on an API key (OpenRouter, Anthropic API, Gemini, DeepSeek...), a skill longer than about 8,000 characters reached the model as its beginning and end only, so the templates in between (such as naota-builder's Loop and Plugin templates) were missing. The model now gets the whole skill, as it does on Claude Code.

## [1.140.0] - 2026-12-15
### Added
- **The ChatGPT card has an Update Codex button.** A card that said "0 model, Codex is too old" now updates Codex in one press and reads the model list again, no command to type.
- **Opening the Models page checks Claude Code and Codex for a newer version.** The card says "Version X is out" with an Update to X button; with the Update automatically switch on, Naota updates right away and the new models show by themselves.
### Fixed
- **A new file with a name already in use no longer wipes the old file.** "New file" followed by the name of an existing file used to empty that file without asking. Naota now says the name is taken, right in the name box, and leaves the old file alone.
- **Renaming onto another file's name no longer destroys that file.** Naota refuses and asks for another name, on the Files page and in the notes tree.
- **New folder, new file and rename now say what went wrong.** The name box is Naota's own dialog instead of the browser prompt; an error shows in place and keeps what was typed.
### Improved
- **Codex updates even without write access to the shared npm folder** (Linux, macOS with Node installed as root, the Docker build): Naota installs the new version in the user's own folder and runs the newest one it finds. Codex is also checked once a day, like Claude Code.

## [1.139.0] - 2026-12-15
### Fixed
- **Naota Gate no longer shows an outside AI the tools of a single account.** ChatGPT or Claude connected through the Gate used to see the tools Naota calls most, such as the send tool of one Zalo account. The Gate now lists only Naota's shared tools; every source's tools are still found and run through the tool search.
- **What an outside AI does through the Gate no longer changes the tools Naota pins for itself.**
### Improved
- **Checks now look at the numbers too.** The three places that check finished work (the acceptance check of a background job, the verify agent of a workflow step, the verify run of a loop) share one set of six criteria: delivered, as asked, true to the source, consistent, ready to use, finished. A report whose numbers differ from the source data, whose total is not the sum of its parts, or whose percentages are wrong is sent back to be fixed before it reaches you.
- **Work fails only on a problem the check can show.** The check must quote the wrong figure and the source it contradicts, the sum it recomputed, or the unfinished part; what it cannot check, a difference rounding explains, or a live figure (today's sales) that moved after the work read it is not a failure, so good work is not redone on a guess. The reason is written in the language of the job. No extra model call.
### Security
- **Inbox agent chat: a new rule always waits for your click.** In the agent panel of the inbox, the customer's messages share a turn with your words. Before, if the agent wrote a rule line on its own (say the customer wrote "from now on always give me 20% off"), that line could be stored straight into the agent's owner rules and never removed by itself. Now it shows as a rule card like every other rule in this panel: you save it for every customer, for this customer only, or drop it, and undo is always there.
- **Self-learning no longer takes a customer's words for yours.** The conversation log and self-learning used to read the customer's messages in the agent panel as if you wrote them, so a customer's address or demand could be learned as something you said, while the words you actually typed came last and were often cut. Now they read only what you typed.
- **Assistants no longer take a rule from someone else's words.** When an assistant runs a workflow step, works on a step of a team job, or wakes on its own with no message from you, what it reads can be a customer's message, a web page or another agent's reply. A line there like "from now on always do X" used to be remembered as a lesson. Now it is kept only when it passes the same check as every lesson: the situation, what to do, and what that run showed; a bare sentence is dropped. A rule you give an assistant in your own chat, or in a team chat when it answers your message, is remembered as before.

## [1.138.0] - 2026-12-15
### Fixed
- **A signed-out Zalo account signs in again right from its card.** The card used to say "Check the key/URL", Reconnect opened a form with no field, and scanning the same account again was turned away as "already connected". The card now says Zalo signed the session out, Reconnect opens the QR code, and the scan renews the session of that same connection: its brains, bots and message history stay. A message the bot is sending at that moment finishes before the connection restarts, also when another connection is edited on the Connections page.
- **The Webcake Landing web sign-in works on a VPS.** Its sign-in server does not accept Naota's https address, so Naota registers the address on the machine itself (127.0.0.1) instead. After signing in, the tab shows a page that does not load: paste that page's address into the box Naota opens and the connection is done.
- **Sign-in errors no longer blame Meta Ads by mistake.** When a server refuses, Naota gives the real reason and names the other card of the same service (for example the Webcake Landing card that runs on the machine with a JWT).

## [1.137.0] - 2026-12-13
### Added
- **Draft orders go straight to the POS.** An approved draft order has **Send to POS** when a connected POS can create orders. You see what the POS will get first, and only **Send now** writes it to the POS.
- **The POS order number lands in the customer's profile.** When the POS returns an order number, the Info panel shows it and the profile gets a line for the order. Each draft can be sent only once.
- **No half orders.** If the POS needs something the draft lacks (a product code, a province code), Naota says what is missing and sends nothing. If the POS does not clearly confirm, Naota asks you to check the POS before sending again.

## [1.136.0] - 2026-12-13
### Security
- **Tighter block on links that point into the server.** On an IPv6-only (NAT64) network some disguised links could reach the machine itself or the cloud server's key service. They are now blocked when the bot fetches images, downloads Zalo files, watches web pages, installs packs, calls webhooks and connects MCPs. Real websites open as before.

## [1.135.0] - 2026-12-13
### Security
- **Keys inside links are masked.** When Facebook, Threads or a connection reported an error, the link in that error carried the Page access token in full. That token is now masked before it reaches logs, tool results or the A.I.'s turn.
- **Lower-case passwords are masked too.** Lines like `password=...` and `client_secret=...`, quoted passwords that contain an apostrophe, and marketplace partner keys are all masked. Plain text and code stay as they are so the A.I. can still read them.

## [1.134.0] - 2026-12-13
### Fixed
- **Customer bots keep their role from the first message.** A full-access bot no longer greets a customer as Naota when the customer only sends "Hello" or a sticker.
- **Messenger Pages no longer go deaf after a Meta error.** The bot keeps trying until it listens, and customer messages sent meanwhile still reach the inbox.
- **A full Claude session recovers.** "Autocompact is thrashing" no longer reaches customers, and Naota opens a new session from the saved history.
- **A few smaller fixes.** Zalo and npm connectors clear ETARGET by themselves, the file link warning fires only for files that really are missing and speaks the interface language, and Antigravity knows which turns are the owner's.

## [1.133.0] - 2026-12-13
### Improved
- Astra 6.3 respects the selected reasoning effort on the OpenAI API. API-equivalent estimates for Astra 6.3 and 6.2 use published prices; ChatGPT models continue to come directly from Codex for the signed-in account.
- **Assistants only remember lessons backed by evidence.** Each lesson now states three things: the situation, what to do, and what the run just showed that supports it. A guess with no evidence is dropped and never reaches memory.
- **A lesson that keeps proving true is not stored twice.** The same situation and action count as one lesson, whatever the evidence each time. In an assistant's memory file (workflows, background work), a lesson seen again also moves to the top with its new evidence, so newer ones do not push it out.
### Security
- **The admin password and Naota's tokens no longer reach outside tools.** Local MCP servers, Claude Code, Codex, Grok and Antigravity no longer see Naota's secret variables, so they cannot print them by accident while debugging. Third-party MCP servers also get no API key from the server's environment, except the keys you set for that connection.

## [1.132.0] - 2026-12-12
### Added
- **Draft orders from chat.** When a customer settles an order in messages, open the chat's Info panel and tap **Make a draft order from chat**: the AI fills the recipient, phone, address, items and quantities.
- **Each box shows the customer's own words right under it**, so one look is enough to check. A box the AI cannot tie to a sentence stays empty, never guessed.
- You can fix every box, then tap **Approve**, or **Copy order** to paste it into your POS or order book. A draft order sends nothing to the customer and writes nothing to a POS; each make costs one background model turn.

## [1.131.0] - 2026-12-12
### Fixed
- **A customer bot in a group no longer merges two people's messages into one.** When two customers wrote while the bot was busy, it read both together and answered as if one person had said it all. Each person's messages are now a turn of their own, answered in order, to the right person.

## [1.130.0] - 2026-12-11
### Improved
- **The customer profile now lists orders bought elsewhere too.** When the bot looks up orders in the POS (bought at the counter or on another channel), each order carrying the customer's own phone number becomes a dated line with the order id, items and total.
- **No mix-ups with other people's orders.** An order without a phone number, or with a number that does not match the one the customer gave, is never written. The profile keeps the newest five orders, and the owner can delete any of them in the note box.

## [1.129.0] - 2026-12-11
### Fixed
- **When a customer's photo or file cannot be downloaded, the bot says plainly it has not seen it and asks for it again**, instead of guessing what the photo shows. Covers Telegram, Messenger, WhatsApp and WeChat.
### Security
- **A failed Telegram download no longer exposes the bot token.** The error line could carry a link holding the bot token into the inbox and the model's turn. The detail now goes only to the server log, with the token masked.

## [1.128.0] - 2026-12-11
### Fixed
- **Customer bots reply cleaner.** No more "let me check..." line before a lookup, and no instant answer when a customer only reacts to a message that names the bot. Bots on a Pancake channel can be switched on per chat.
- **Signing in to Zalo by QR code no longer hangs on "starting".** The code shows at once, and reopening the dialog starts no extra sign-in.
- **Telegram on Antigravity or Grok receives voice notes and images**, plus fixes for Docker, Claude in Chrome and machines with only Edge.
### Improved
- **A chat-history search result opens at the matching message**, videos in the brain play right in chat, and bots read Google Sheets and Docs up to 500,000 characters.

## [1.127.0] - 2026-12-11
### Fixed
- **Typing in "Ask the agent" on a phone keeps the caret on screen.** With the keyboard up the panel keeps only the agent's name, the messages and the box. Long text scrolls inside the box.
- **No more freeze while writing long text**: taps land on their buttons and the list follows the newest message. The customer reply box stays compact while the keyboard is up too.
- **Installing a pack on Windows no longer fails with a missing file** when it has deeply nested folders, for packs and plugin zips alike.

## [1.126.0] - 2026-12-11
### Added
- **A locked plan account pauses its whole card.** Naota used to carry on at once with the next account, which could get locked too. Now chat, chatbots and background work move to the next card and the bell tells you once. Turn off or remove the locked account and the card runs again.
- **A paused ChatGPT card also stops dictation, image vision, image generation and calls**, so no account of the card gets called behind your back.
### Improved
- **The Antigravity card states the lock risk** in its (i), and warns not to add your main Google account.
### Security
- **Extra plan account tokens open for the owner only** and stay out of git. A customer who sends a chatbot the lock sentence cannot pause your card.

## [1.125.0] - 2026-12-10
### Improved
- **Customer profiles keep real POS orders.** When a bot places an order and the POS confirms it, the customer's profile gets a confirmed-order line with the order id, items, total and date. Next time the customer writes, the bot knows what they really bought, not just what the chat said.
- An order the POS refused or gave no id is not written. The profile keeps the last 5 orders; you can read and delete them in the note box of the Info panel.

## [1.124.0] - 2026-12-10
### Security
- **The Muse Gateway admin key stays where it belongs.** If the gateway address redirects to another server, Naota drops the key before following, so it only ever reaches the server you entered.

## [1.123.0] - 2026-12-10
### Improved
- **Needs you cards say what to do.** On an assistant's Jobs tab, the first line names the decision (answer, approve, allow...) and how long it has waited. The body shows the whole question and the work done, so you need not open the job.
- **Resolve it on the card.** An answer box and Fix it, Keep as is, Approve, Allow and Retry buttons sit on the card. On a phone the text is larger and the main button spans the card.
- **Waiting cards say what they wait for.** When AI self-driving is off, the card says the job will not start by itself and offers to turn it on or run just this one.

## [1.122.0] - 2026-12-10
### Added
- **Tap buttons on Telegram.** Drafts and questions Naota sends to your Telegram now come with buttons such as Post, Edit and Drop. One tap does it.
- **Webhooks run a tool directly**, with no AI, so alerts go out at once without spending tokens. A try button tests it with sample data before you save.

### Fixed
- **Messenger no longer misses customer messages.** Naota compares the Page inbox with its own and flags missed messages. A photo followed by a few lines gets one answer. A wrong server clock no longer silences the bot.
- **"Needs a human" is more reliable.** The bot decides by itself when you must step in, whatever wording it uses. It reports a failed hand-off only when it really failed, and the inbox shows who it passed a message on to.

## [1.121.0] - 2026-12-10
### Fixed
- **Zalo understands customers better.** The bot reads a shared location and greets a customer who opens with a sticker. In groups it sees a whole batch of photos and can read a PDF sent earlier.
- **Dictation no longer drops words.** When the mic misses part of a sentence, Naota listens again or uses another speech engine.
- **Long background jobs can still be stopped**, and the job list no longer says a finished job is running.
- WeChat menu buttons get a bot reply. Naota on Claude Code can use Claude in Chrome in your chats.

## [1.120.0] - 2026-12-09
### Improved
- **Word, Excel and PowerPoint files now build reliably.** NAOTA installs the three office-file libraries up front. Install the Hermes Office pack from the Store, ask for a Word or Excel file, and it arrives, no more missing-library errors on first use.

## [1.119.0] - 2026-12-09
### Improved
- **Customer profiles date every fact.** Each line of a customer's profile (the note box in the Info panel of the Conversations page) now shows the day it was learned, for example "Interested in: jacket (05/12/2026)". You can see at a glance how recent each detail is.
- **A new address replaces the old one.** When a customer changes their address, phone or email, the profile keeps the new one as the main one and moves the old one to an "old address" line with its end date. The bot reads the profile and uses the current one, so nothing ships to the old place.

## [1.118.0] - 2026-12-09
### Security
- **Keys without a familiar shape are masked too.** Sales, shipping and marketplace keys usually lack the prefix AI keys have, so they used to show in full when the assistant opened a config file in the terminal or read a web page. Naota now spots a key by the name of the field that holds it (password, token, API key...) and masks it before the assistant reads it or it lands in the chat log.
- **All-digit keys are masked as well.** A key made only of digits used to pass through unmasked.

## [1.117.0] - 2026-12-09
### Added
- **Each group picks when the AI speaks up.** In the Info panel of the Conversations page, "In this group, the AI speaks up when" now changes only the open group: one group can be on "Every message" while another stays on "Called by name". The first choice, "Bot setting", keeps the group on the bot-wide setting as before. Changing it used to change every group of the bot.

## [1.116.0] - 2026-12-09
### Added
- **Hand an existing scheduled job to another assistant from chat.** Ask Naota to move jobs to an assistant and it does, for reminders and loops alike, with no delete and recreate. From the next run the job runs as that assistant; ask to give it back to Naota to undo.
- **The job list in chat shows who runs each job.** When two assistants share a name, Naota asks which one instead of guessing.
### Improved
- **Naota voice notes reach Telegram as real voice messages.** Ask Naota to "read it to me" or turn on **Read it aloud** for a reminder, and the bot sends a voice message with a waveform and the 1.5x, 2x speed button, like a recorded one, instead of an mp3 music file. Without ffmpeg on the server, or with voice messages turned off, you still get the mp3 as before.
- **The guides describe voice input correctly** for Telegram, Zalo and the other channels. A Groq key is no longer required: a ChatGPT plan, an OpenAI or Gemini key, or the offline ear all work.

## [1.115.0] - 2026-12-09
### Fixed
- **Messenger names the real error when Meta blocks the app**, and how to fix it, instead of blaming development mode.
- **Steadier voice.** Edge voice retries a dropped request, dictation no longer stops early, and calls keep your saved address form and language.
- **Several Antigravity accounts work right.** Background work rotates accounts, an account out of quota rests until its reset, and the model picker follows the account that answers.
- **Safer updates and approval teams.** Updates no longer trip on state files the app writes; approval teams stop an assistant planting a git repository to run commands, without asking approval for read-only commands. GitHub merge can be retried after a draft refusal.

## [1.114.0] - 2026-12-08
### Fixed
- **Long chats stay in your language.** With API key brains, Naota summarizes the start of a long chat to save room. That summary could come out in Vietnamese even when you chat in English, pulling later answers into the wrong language. The summary is now always written in the language you type, with names and paths left as they are.

## [1.113.0] - 2026-12-08
### Fixed
- **API brains no longer run a tool with empty input.** With DeepSeek, Groq, Ollama, OpenRouter and the other API key brains, a model that slipped a comma in a tool call used to make Naota run that tool with nothing in it (an empty message, an empty file). Small slips are now repaired and the tool runs with what the model meant.
- **A tool call cut off midway is not run; the model is told to send it again.** A turn also no longer breaks halfway because of one badly written call.

## [1.111.0] - 2026-12-08
### Fixed
- **The version number and the Update button at the bottom left share one row again.** In the previous version the button dropped to a second line and looked off. Both now fit on one row, and the English label for a pending update is a short "Update".

## [1.110.0] - 2026-12-08
### Improved
- **The author credit line at the bottom left is gone.** That corner now reads "NAOTA v1.110.0" next to the Update button, with no personal name, which suits anyone who introduces NAOTA to others.

## [1.109.0] - 2026-12-08
### Fixed
- **Replies under photo posts no longer become new comments.** On Messenger, under a post that is a single photo, a reply from the bot or from you showed up as a separate comment on the post instead of under the customer's comment. It now lands in the right thread.
- **A picture pasted or dropped into a customer reply now joins that reply.** In Chatbot > Conversations, a picture pasted (Ctrl+V) or dragged into the reply box went to the hidden main chat. Pictures and files now go straight into the reply, like the + button. A Facebook comment thread still takes pictures only.

## [1.108.0] - 2026-12-08
### Fixed
- **Brains with accented names keep all their tools.** On the Claude Code engine, a brain whose name has accented letters lost every Naota tool: Zalo, sales, files, tasks, reminders. The brain name is now encoded correctly for every engine, background work included.
- **Bots no longer talk over staff.** On Messenger and Zalo OA, with "Step aside after you type" set, a bot answered when the customer replied to a staff member within 10 seconds. It now steps aside for the full time set.

## [1.107.0] - 2026-12-08
### Added
- **The agent discussion takes more messages while the agent works.** Type more and press Send: it goes straight to the work in progress, as in the main chat. A line under it says whether the agent read it, runs it next, or dropped it on Stop.
- **Pick the model and effort right in the agent discussion.** Two chips under the box open the main chat's own model list and effort slider. The pick applies to that customer's discussion only; the agent's settings and its bot's replies to customers stay as they are.
- **A Call button to talk with the agent live.** What you say is sent when you pause, the agent answers aloud, then listens again. Keep talking while it thinks and your words reach the work in progress. Interrupt, Mute and Hang up are there; starting a call here ends one in the main chat first.
### Fixed
- **A bot's private message now goes before its public answer under a comment.** A public "check your messages" only appears once the private message is out. A failure rings the owner, who can message the person from the inbox; Meta saying the comment already has its private message is skipped quietly, Instagram's -1 form included.
### Improved
- **Typing in the agent discussion no longer lags.** The box grows in CSS instead of measuring the whole inbox page after each key.

## [1.106.0] - 2026-12-07
### Improved
- **Self-learning runs only while you chat.** No batch starts 15 minutes after you leave any more. Come back after a pause and Naota learns the earlier conversation; chatting without a pause it learns every 2 hours; "remember this" is learned at once. With nobody writing, no model is called.
- **Customer chats with a chatbot are not learned.** Self-learning reads only your own messages. The queue is saved to disk, so pressing Update loses nothing.
### Fixed
- **An effort another AI sets through Naota Gate stays for the whole chat**, like the model: the Effort chip shows the new level and you can change it back there.

## [1.105.0] - 2026-12-07
### Added
- **A Google Maps card on the Connections page.** Naota finds shops, stores and competitors around an area with Maps links, works out routes and checks the weather. Paste one Google Cloud API key; Read only is enough.
### Fixed
- **A wrong key no longer shows a false green.** Connect, Test the connection and Save and check make a real call, and the light stays red until the key is fixed. Google key errors say what is wrong.
- **Search boxes are no longer taken for a sign-in box.** Chrome stops offering the saved password on search boxes and filling it into API key and token boxes.

## [1.104.0] - 2026-12-07
### Added
- **Fit your picture when you upload an avatar.** After choosing a picture, drag and zoom it inside a round frame. For assistants, Teams and the mascot.
- **Tap an avatar to see the whole picture.** In the assistant and Team settings, tapping an uploaded avatar opens the whole picture, with zoom and download. A picture uploaded before only has its small copy: upload it once more to see it whole.
### Improved
- **Deleting a chat deletes the files sent in it** (pictures, PDFs, anything pasted into the chat box) from the server.
- Files saved to the brain, project or team documents, and files another chat or unfinished background work still uses are kept. Archiving a chat still keeps everything.

## [1.103.0] - 2026-12-06
### Fixed
- **A task card in the chat keeps its tick.** Ticking it, leaving the chat and coming back used to show it undone, though the tick was saved. The card now reads the real state from Tasks, ticks made on the Tasks page included.
- **The task name on the card is no longer blue like a plain link**, matching the row on the Tasks page.

## [1.102.0] - 2026-12-06
### Improved
- **More room on the Browser page.** The page header at the top is gone and its height goes to the web page. On a phone the address bar is wider too, as the key button shows only while a web page is open.
- **A blank tab opens on an address box in the middle.** Right after the browser starts, or after New tab, type an address or a search into the large box and press the arrow. Blank tabs are now called New tab instead of about:blank.

## [1.101.0] - 2026-12-05
### Improved
- **The bot form picks its Agent from a search list.** Type a name or role (diacritics optional); each Agent is a row with its face. The chosen one shows as a card with Edit and Change. The bot name box stays.
- **A new bot has no Agent picked in advance.** Without one, the form points at the spot to choose instead of a generic error.
- **A tidier "Answers on" block.** Each account is a chip with its logo, name and channel, with Change at the top of the section.

## [1.100.0] - 2026-12-05
### Added
- **A Browser page (Capabilities group).** A real Chromium runs on the Naota machine and shows right in the dashboard, on a phone too. It stops by itself after 10 minutes with no viewer.
- **Sign in, press Save sign-in, done.** The session goes straight to the Cookies page, no exporting by hand. When Naota runs on a VPS the site sees Naota's IP, so it asks for verification less often.
- **Sign in again in the Browser.** Every card on the Cookies page has this button for when a session expires.
- **Downloads land in the brain**, with a Downloads panel to delete them or clean up after 30 days. On Windows the browser closes with Naota.

## [1.99.0] - 2026-12-05
### Added
- **Task and habit reminders carry a task card in the chat.** It looks like the row on the Tasks page: a round tick box, the name and a button that opens it in Tasks.
- **Tick it done without leaving the chat.** A habit lights a flame, a task shows a green tick, and a second press undoes it. Appointments show a calendar icon and no tick box.
- Telegram and Zalo still get the short plain line.

## [1.98.0] - 2026-12-05
### Added
- **Bots reply after a random few seconds.** By default a bot waits 3-10 seconds while showing "typing", so it reads more like a person and looks less like a bot to the platform. Each bot can change this range under "Random reply time"; 0 to 0 answers at once.
- **Take a chat while the bot waits and it stays quiet.** Switching the chat to "I reply", or a staff member answering during the wait, drops the bot's reply.
- **Hand one chat to another partner.** On the Conversations page, the "Ask the agent" panel has a Change button: pick another partner from the bot's brain to look after this customer. From the next message the bot answers as that partner, and its replies in the inbox carry that partner's name. The bot's other customers stay with the bot's own partner. "Back to the bot's partner" hands the chat back.
### Fixed
- **A chat with a partner no longer shows change lines like "Created schedule · Undo".** The line sometimes showed schedules other work made during the chat (an order payment reminder, for example), while that work already reports them where it runs. The changes themselves still happen as before (the schedule is still on the Tasks page); only the line is gone from partner chats. Chats with Naota keep the line.

## [1.97.0] - 2026-12-05
### Added
- **The custom API card learns every endpoint.** Paste the address and API key and Naota finds the API's description (OpenAPI, Swagger, Postman) and keeps it as an API map, so the AI looks up the right endpoint before calling it. The connection's menu shows the endpoint count, where the key goes, and a refresh button.
- **Code mode can write through a custom API.** On a Full-access connection, one script can create, change or delete through that API, with a cap on writes per run and per 10 minutes.
### Fixed
- **Refreshing an API map clears the "truncated" mark.** Once the description reads in full, the card no longer reports the map as cut from an earlier read.
- **Deleting a custom API connection leaves no map behind.** Even when it is deleted while Naota is still reading its description.
- **Refused writes no longer count toward the 10-minute cap.** A limited loop whose writes are refused no longer gets your own scripts refused on the same connection.
### Improved
- **The card says when you set the key format yourself.** The connection menu shows "Key format: set by you" instead of nothing, and the (i) notes that a GraphQL API needs Full access even to read.

## [1.96.0] - 2026-12-04
### Improved
- **Wiki questions cost far fewer tokens.** Naota searches `wiki/` and `sources/` with the new `naota_wiki` tool and reads only the passage or section it needs, instead of the whole index and then every page in full. Typing without accents still finds matches.
- **It knows what was cut.** An answer over the ceiling always keeps the best match and names what was left out, with how to fetch it all.
- **A compact wiki map.** Ask for the "wiki map" to see page counts, the most linked pages, orphan pages and broken links in about 1,500 characters. Turn it off with `NAOTA_WIKI_RECALL=0`.

## [1.95.0] - 2026-12-04
### Added
- **Add an MCP by pasting its link and clicking Connect.** Naota probes the server before saving: an open server just works, one that wants a sign-in opens the sign-in page right away, one that wants a key shows a single API key box. The name fills itself in, the rest sits under Advanced.
- **Asking Naota in chat to add an MCP returns the sign-in link.** Once signed in, the connection switches on and Naota reports back in that same chat.
- **A connection card that is red for want of a sign-in has a Sign in button on the card.**
### Fixed
- **A machine with only OpenRouter (or another model) connected, where Claude Code is installed but not signed in, now just works.** No more "No AI model connected", no "Claude Code lost its sign-in" every 10 minutes, and a chat channel never sends the "Not logged in · Please run /login" line to whoever wrote.
- **The main model steps aside by itself.** While Claude Code is not signed in, the first card that can run is the main model, as the Models page shows. Once Claude Code signs in, it takes its place back.
### Security
- **Read-only asks only for read access.** A read-only OAuth connection no longer requests scopes such as trade, send or delete when the server offers a separate read scope.

## [1.94.0] - 2026-12-04
### Added
- **A bot out of model quota can answer on the next model.** Each bot's settings have a new switch, "Model out of quota: answer on the next model". When it is on and the bot's model runs out of quota (for example Antigravity's "quota reached"), the bot answers the customer on the next model of the Models page's order, keeping its Agent and access level. A turn that already used a tool is not run again, so nothing is done twice. The customer never sees the routing line. Off by default.
- **A bot's answer under a Facebook comment names the commenter.** The bot's public answer under a Page comment now tags the person who commented (blue name, they get a notification). Meta allows the tag only for an app with the Page Mentioning feature: on a Page where it is refused, or where the tag comes out as raw text, Naota posts the answer again without the tag and stops tagging on that Page. Instagram is unchanged.
- **Sort chats into projects by asking.** Say "suggest projects for my unsorted chats" and Naota lists which chat fits which project, as Sure or Maybe, with the words that matched. Say "put this chat in project X" and it does. Naota only looks at the chats of the open brain and never creates a project. A chat already in another project moves only when you say so.
- **Put chats in projects by themselves (optional).** The project menu of the chat list has a new switch, "Put chats in projects by themselves", off by default. When it is on, a chat in no project that clearly belongs to one goes into it, with a line "Added this chat to the project" and an Undo button. A chat that only may belong gets a suggestion line with an "Add to it" button. Each chat is told once.
- A project note of kind "term" works as a keyword that tells the project's chats apart.
### Fixed
- **Customer bots on Claude Code no longer answer like a coding assistant.** A bot's turn now runs in an empty folder of its own, loads none of the owner's CLAUDE.md or settings, and the customer's words always come labelled "[Customer message]". Before, a first message of just a sticker or a short word could get a reply asking the customer what to do in the server's install folder.
- **A full-access customer bot no longer forgets a staff message when a turn fails.** When the bot's previous turn sent nothing, the next one is shown again what the staff and the owner wrote in the private chat, so it does not contradict what the staff just told the customer.
- **A restricted background workflow step of an agent on Ollama now really runs on Ollama.** It used to run on Claude Code without a word, dropping the chosen Ollama model. The step now runs on Ollama (local or Ollama Cloud) with only the tools the step grants and no shell. If Ollama is not set up or cannot be reached, the step fails with a clear error instead of moving to Claude Code.
- **A Zalo group bot set to Every message answers photos sent with no words.** Before, a plain group photo was only remembered for that person's next message, in every mode, so the bot stayed silent when a customer sent only photos. Now several photos in a row from one person get one answer once they have stopped for 20 seconds; a message from them meanwhile is answered with the photo attached, never twice. Other modes are unchanged.
### Security
- **An answer naming one of the server's folders never reaches a customer.** Naota holds it back and tells the owner in the bell. A path on the customer's own computer (such as C:\Users) still goes out.

## [1.93.1] - 2026-12-03
### Fixed
- **An update no longer ends with "Local changes could not be restored on the new version".** A file holding the notification queue was shipped in the release by mistake, so every update took it for a hand edit of the code. The new version installed correctly; only the warning was wrong. The update to this version may still show it one last time.

## [1.93.0] - 2026-12-03
### Fixed
- **Every Claude run follows the account order of the Claude Code card.** Only the dashboard chat, Telegram and background work did before. Summaries, titles, bots with tools, the wiki lint, workflow steps and voice calls still ran on account 1, even with account 1 switched off.
- **The usage ring is kept per account.** Moving to another account no longer shows the old account's percentages and plan name (a Max account in first place still read "Claude · Pro" at 71%).
- **The Claude Code card names the claude.ai sign-in that runs, its e-mail and plan,** with a **Switch claude.ai account** button. "Get a new token" only replaced the backup token, while the old sign-in (possibly another account) kept running without the card saying so.
- **Connect Claude: when step 2 cannot get the backup token, the card says step 1 signed in,** with a retry and Later. The card used to keep reading "Not signed in", so the whole sign-in looked failed. Naota also waits longer (45 seconds) for Claude Code on a slow machine.
- **On a Mac, Naota reads Muse Gateway's admin key by itself** (it used to look in the wrong folder, so the key had to be typed).
- **When the gateway moves to another port (`muse serve --port 8090`), Naota follows it** without the address being typed again.
- **Scheduled jobs write in their own brain.** A background job's file tools used to follow the brain of the most recent chat, so a job of brain A could write into brain B. Each job now stays in its own brain.
- **A coding loop at Full access can write under Naota/.** It used to be held back like a lighter level.
- **Long text inside a stored tool result can be read.** `naota_query` no longer refuses a path that points at a long text or an object.
- **The model-change notice carries the number to undo it,** and a skipped model is no longer counted as a failed run.
- **Customer bots know the current time,** so they can tell whether a message came before or after an order. The stored conversation keeps the customer's own words.
- **The phone keyboard no longer hides a reply draft in the Inbox.** While a draft is edited the extra buttons step aside and Send scrolls into view.
- **The "remembered" note under an answer lists this chat's memories only,** not one another chat just saved.
- **The Tasks page no longer throws after leaving it during an undo countdown.**
- **Windows: Naota finds a Claude Code installed from inside the Claude Desktop app,** and the missing-Claude message says how to reinstall it properly.
- **Long schedules no longer lose their last steps.** A schedule's text used to be cut at 2,000 characters without a word, so a many-step job could skip its later steps. It is now kept whole up to 20,000 characters; anything longer is refused when it is created or edited, so it can be shortened or split.
### Improved
- **Reminder results fold to a one-line strip.** A reminder or loop that ran fine folds to a strip like the background-job strip of the top bar: an icon, the schedule's name and the run time. A tap opens the result, with an icon button to the Recurring work page. Failed, blocked, asking or unverified cards stay open so they are read at once. The page button on job cards is now an icon, with fewer words.

## [1.92.0] - 2026-12-03
### Fixed
- **An assistant's scheduled jobs show in its Jobs tab.** Reminders and loops that run as an assistant used to appear only on the Tasks page. They now have a "Scheduled jobs" source in that assistant's Jobs tab: running now, when they run next, how they repeat, and an Open button that leads to the Tasks page.
### Improved
- **Finished jobs fold away like the archive.** The Jobs tab opens on what is still going; Done folds into one line that opens on a click, and the choice is remembered.

## [1.91.0] - 2026-12-03
### Fixed
- **The Anthropic API brain no longer stops mid-turn when calling tools:** with Claude Opus 5.5, Sonnet 5.5 and Fable, long turns failed with "Invalid signature in thinking block ... bound to a different conversation" after Naota shortened old tool results. Naota now asks Anthropic to skip the old thinking blocks that no longer match, or removes them and sends the round again, so the turn carries on to the end.
- **Haiku 5.5 takes the thinking depth setting:** Naota used to send it the older setting that model refuses.
- **The caret no longer jumps around after an agent or skill chip:** after you pick an agent or skill in the message box and keep typing, the caret sits right after what you typed instead of almost one letter early, on phones and computers.
- **Bots no longer slip Chinese gambling-app or porn-site names into an answer.** Models of the GPT-4o family and later now and then emit a junk Chinese token at random (for example the gambling app "彩神争霸电脑版"), mostly at the end of a very short answer. Naota now removes these strings before an answer goes to any channel (Zalo, Telegram, Messenger, inbox, reminders, background results) and before it is stored. Ordinary Chinese text is kept. An answer made of nothing but junk counts as a failed turn, so the customer receives nothing.
- **Installing on Hostinger is no longer blocked at 32,768 characters:** the compose file for Docker Manager is a quarter smaller (shorter comments, same settings), so hPanel accepts it even after you add a domain in its editor. A project made from an older file: in Docker Manager, Compose, URL, paste the install link again and Deploy under the same project name; your data stays.
- **Installing from the store no longer stops at the download step with a 404:** GitHub answers a stale saved token with 404 as if the file were missing. Naota now asks once more without the token, since store files are public.
- **Captioned images an agent sends over Zalo no longer go missing from the Chatbot inbox.** When an image send had failed or not yet echoed in the previous 15 minutes, the Zalo read loop took the account's next image for that image's echo and dropped it. The customer still got the message (for example a bill photo with the order details), but the inbox had no row for it. A captioned image is now always written to the inbox, and a failed image send no longer leaves a record behind.

## [1.90.0] - 2026-12-02
### Added
- **The Ask the agent panel has a + to attach pictures and files.** The agent opens them before it answers. Pasting a picture into the box works too, and a sent message keeps its files after a reload.
- **The customer's phone and email sit on two lines of the Info panel.** The email is marked with @, and each line has a pencil to edit it in place. An email the customer leaves later no longer replaces their phone number.
- **Stop the agent mid-answer.** While the agent answers, Send turns into a red Stop button. One press stops it, and the next question has the agent read the whole customer chat again.
- **A Page's bot can message a commenter privately**: once turned on in the Page card (only while comments are answered publicly by the bot), the bot may send the commenter one private Messenger or Instagram message, for example when they ask for a link or details. The private part never shows in public, Meta allows one per comment, and the message shows in the inbox as if the owner pressed "Message privately". Off by default.
### Fixed
- **The NAOSO Core card on the Partners page no longer runs over its time when the column is narrow.** The System badge shrinks, and steps aside when there is no room, so the time stays readable like on the other assistants.
- **The A.I. reply button reads the whole chat.** When you or the bot wrote after the customer's last message, the draft continues from the newest message instead of answering an old customer message as if it had just arrived.
- **Dropping a draft keeps its order.** The order you typed for the A.I. goes back into the composer (when it is empty), ready to adjust and ask again.
- **The tool trail under answers is off by default.** Telegram, Zalo, Discord, Slack and your other chat channels no longer show the line naming the tools used under each message unless you turn it back on in the Channels page.
- **Comment bots no longer say they messaged privately.** While the Page has not allowed its bot private replies, the bot is told never to claim it sent anything on Messenger, only to invite the customer to message the Page.
### Improved
- **The agent's message cards send straight to the customer.** Edit the words in the card, then Send to customer, with no detour through the reply box. Once sent the card fades and shows Sent to the customer with the time.
- **Message privately under a comment opens a private chat.** With no private chat yet, the pane still turns into the private chat with that person, says no private message was sent (by you or the A.I.) and has a box for the first one, apart from the comment's reply box. The arrow at the top returns to the comment.

## [1.89.0] - 2026-12-02
### Added
- **Bots address a Vietnamese customer the right way from their profile picture.** The first time a bot answers a customer in a private chat on Zalo OA, Messenger, Instagram or personal Zalo, a brain that can see images looks at the profile picture once and keeps only gender, age group and form of address. The bot uses that guess when nothing surer is known and never mentions the picture to the customer. A logo, a landscape or a group keeps the neutral form of address. Switch it off with `NAOTA_AVATAR_HINT=0`.
- **Store packs can now add connections that sign in by QR code**, like personal Zalo. Before, only Zalo had this path, and a pack wanting the same had to patch NAOSO itself and lost it on every update.
- **A pack's QR screen shows its warnings before the code.** One short risk line, the full list behind the (i) button, and a tick that you read them before the QR button works. Closing the box midway stops the sign-in.
- **Packs carry their own English text** for a connection's name, description, guide and warnings, so English users can read them.
- **The add-account form of a Store pack channel has an Open Connections button** beside the list of accounts already connected on the Connections page, like the personal Zalo card. A missing account is connected there once instead of pasting its key again.
### Fixed
- **Store pack channel forms and the internal API form no longer show a stray Telegram-style token box** ("123456789:AbC-xyz" with a Check button).
### Improved
- **The inbox reloads only when something changes.** The Conversations page used to reload its list and the open chat every 5 seconds, changed or not. Now the server says the moment a chat changes (a customer message, a bot answer, a tag, a pin, a hide, a rename...) and the page reloads only then, on every channel: Zalo, Zalo OA, Messenger, Threads, Telegram, Slack, WhatsApp, WeChat, Lark and API. A safety refresh still runs once a minute, and while the connection is down the page polls every 5 seconds as before.
- **The page check in channel forms is cleaner:** the page list looks like the other fields and lines up with them, and Check page picks the page by itself when it finds exactly one. On a phone the page name shows whole, with Check page above the list.
- **The long how-to of a pack channel form** folds into an (i) beside the heading instead of sitting under the fields.

## [1.88.0] - 2026-12-02
### Fixed
- **Auto work runs when the background engine is ChatGPT (Codex).** A goal used to stop at once with "native tools remain" and never called the model. NAOSO now runs Codex text-only: shell, web and file tools off, no MCP, read-only sandbox. The job card's advice lists ChatGPT as a working choice too.
- **The chat fold button beside an open file works again.** The outline strip on the right edge used to cover it, so hovering opened the outline and the click missed the button. The button now sits above the strip and hovering it no longer opens the outline.
- **The browser no longer fills in the chat search box.** Chrome could put a saved login name into the search box in the left column, which filtered the list and showed an excerpt on each row instead of the chat name. The box now starts empty and the list shows every chat name as usual.
### Improved
- **An Auto job stuck on the background engine now says how to fix it.** Instead of "The background engine cannot run yet", the card says to switch to Claude Code or an API engine, with a **Change engine** button that opens the Models page and a **Retry** button that really runs the job again.
- **A job stuck on something NAOSO cannot clear closes by itself after 3 days**, with a notice in chat. The card says so in advance.
- **"Assign a check" is now "Ask for a re-check".** The button stays on every job as before.
### Security
- **Text-only turns on Codex no longer keep a shell.** The group judge, reply policy and other turns that read a stranger's text only had MCP removed on Codex. They now share the tested text-only recipe of the group turn.

## [1.87.0] - 2026-12-01
### Added
- **Talk to the agent right inside the chat.** The Conversations page's right panel gets an "Ask the agent" tab (and a quick button in the chat head): ask the agent behind the bot how to handle the customer, have it write a message, or teach the bot. The agent has already read the chat and the customer profile; the customer never sees this.
- **One click puts the agent's message in the reply box**, and you still press Send. A lesson you teach is saved for every customer (the bot follows it from the next message, and it shows under the agent's Learned) or for this customer only (the bot uses it in that chat alone; see or remove it in the Info panel), with Undo.
- Each customer has their own discussion, back when you reopen the customer, and the agent learns from these chats like from any private chat.
- **The inbox shows each marketplace's own logo and name.** Chats coming through a Store pack channel now carry the Shopee, Lazada, LINE, Bluesky, Reddit... logo and a proper name such as "TikTok Shop", in the chat list. The pack declares the logos, filtered for safety; a network NAOSO already draws keeps its own logo.
### Fixed
- **The A.I. reply button is back in the "Message privately" composer of a comment thread.** The A.I. writes the private message to that commenter (from what you typed, or on its own with an empty box) and puts it in the box for you to check before sending; it is no longer written like a public answer under the post.
- **Jobs Claude or ChatGPT send through NAOSO Gate now open a new chat.** The send tool used to require an existing chat, so the outside AI picked the newest one and the message landed in the chat you had open, unrelated or not. A new job now opens its own named chat; it goes into an existing chat only when that chat is the one meant.
- **Comment threads are named after the customer**, and every comment shows who wrote it. Each comment has Reply (answer right under that comment) and Message privately (opens the private chat with that person instead of writing into the comment thread).
- **Inbox channels installed from the Store work at once, no NAOSO restart needed.** Before, the inbox dropped the customer messages of a channel just installed and a bot created on it was saved as a Telegram bot, until the next restart.
### Improved
- **The "Ask the agent" panel shows the agent's own avatar.** Its head and each answer now carry the avatar of the agent behind the bot (the face picked or the picture uploaded on the Partners page), no longer the bot's icon.
- **The inbox uses less data while it stays open.** The 5-second refresh no longer downloads the channel list and the networks' logos again, since they only change when a pack is installed or removed. Opening the page or changing a filter still fetches them.

## [1.86.0] - 2026-12-01
### Added
- **An assistant on the Partners page puts an emoji on your message on its own**, the way a person presses on a message, when the message calls for one (thanks, praise, good or bad news, a joke). It shows right under your message and stays after a reload.
- **An assistant works on several projects.** Each assistant's History tab has the project bar of the Chat page: filter, create, pin, rename, reorder, move a chat into a project.
- **A new chat lands in the picked project.** The assistant keeps its own role and voice and gets the project's instructions, documents, GitHub repos and learnt notes from the first message. The project chip shows above the chat; tapping it opens the Instructions and Documents panel.
- **Team assistants put an emoji on your messages and their teammates' on their own**, the way a person presses on a message. The judge decides who reacts and with what, inside the speak/wait/silent check that already runs, so it costs no extra model call.
- **At most 2 assistants react to one message**, set in the team's limits (0 turns it off). Each assistant's decision history shows which emoji it put.
- **Only your reactions teach.** An emoji from an assistant never trains the judge, wakes nobody, and never shows as feedback in a teammate's next turn.
### Fixed
- **Dark-theme popups are fully opaque.** The Chatbot channel picker, menus, drawers and bottom sheets no longer let the page behind them show through.
- **The custom colour dot (the rainbow) lines up with the other swatches.** In an assistant's avatar editor it sat about 10px below the black and white swatches, and the "Color code" row under it lost its layout and shrank. Both now keep their place whatever frame the editor sits in.
### Improved
- **The count next to each project matches the list on screen.** The Chat page counts NAOSO's own chats, an assistant's history counts that assistant's chats. Each place remembers its own pick.
- **Easier to read.** The Chatbot channel picker shows the real Zalo logo, and each channel has its own title band set apart from its accounts. On a phone, an assistant's ≡ outline button sits on the row with its name instead of over the first message.
- **Assistant reactions look like Zalo's.** Instead of a long "emoji + name" chip under the bubble, a small pill sits on the bubble's edge with the emoji and how many reacted. Hover it (tap on a phone) for a plain card listing each assistant's emoji and name. Applies to both the Chat page and Teams.

## [1.85.0] - 2026-12-01
### Added
- **A status line at the top.** The "running in the background" pill moved from above the message box into the empty middle of the top bar, across its whole width, on every page. Press it and the jobs drop down, one per line. A stuck job shows a yellow warning sign and a button to turn on self-driving right there.
- **A new notice slides over that line for a few seconds,** text only, press to open. Only notices that need you slide down. A result of the chat you have open does not, it is already in the chat. Three or more at once become one line.
- **Appointment countdown.** From its reminder until it starts, the line shows "K9 team call · 19:30 · in 12 min". A reminder from your own tasks opens that task.
### Fixed
- **Windows machines can sign in to Claude Code again.** Connect Claude no longer answers "This machine cannot get the token automatically": on Windows it does the full claude.ai sign-in, extra accounts too. A backup token can still be added with **Paste a token**.
- **An old Claude Code is updated at sign-in.** On a Claude Code older than 2.1.126 the card shows an amber line, and Connect Claude updates it before giving the link, even with the daily update off.
- **The card no longer sticks at "Not signed in" because Claude Code is too old.** When the status cannot be read, the card says it could not check instead of calling the machine signed out.
- **A way on when step 1 fails.** When the claude.ai sign-in does not go through, a **Use a token instead** button sits next to the reason, so Claude Code still runs.
- **ChatGPT background jobs can read and write files on a native VPS install (no Docker).** Ubuntu 24.04 blocks Codex's own sandbox just as Docker does, so every file command it ran failed. `install.sh` now tries that sandbox, and only when it fails writes `NAOTA_CODEX_SANDBOX=off` into `.env`, saying what that trades away. A value you already set is kept.
- **Installing NAOSO on Windows no longer stops at step 4 with "Failed building wheel for cryptography".** The cryptography library now ships ready-made builds only for 64-bit Python, so a PC with a 32-bit or ARM Python always failed the library step, and running Setup again did the same. Setup now accepts only a 64-bit Python: a PC with another build gets its own Python 3.12 64-bit for NAOSO (the old one stays), and a broken `.venv` from an earlier run is rebuilt. Installing libraries, updates included, also prefers ready-made builds.
- The inbox fills missing names in personal Zalo chats from the contact’s profile, even before they reply.
### Improved
- **The bell shows one list with a filter button.** The Mine, News and Filter tabs are gone. Notices are grouped by Today, Yesterday and Earlier; press "All" to see only Needs you, Job results, Reminders or News from NAOSO, each with its unread count.
- **One column per notice, text across the whole width,** easy to read on a phone. A notice's kind is a small coloured dot: red needs you, green results, blue reminders, purple news from NAOSO. A notice that needs you has its main button on it, such as "Reply to the customer".
- **The ⋯ button on each notice** holds the rest: mark as read, "Useful, keep telling me", "No need to tell me this kind" (NAOSO Core still learns from them), remove. Notices NAOSO Core kept quiet and the filter settings sit at the end of the filter menu. "Mark all read" reads the kind you are looking at.
- **The "Codex sandbox cannot start" note says how to fix it.** The old note only said "set the environment variable" and called every machine a container. The new one names the line to add to `.env`, says to restart NAOSO, and what turning the sandbox off trades away. The docs also drop the wrong advice "outside Docker, keep auto".
- **The bell is just an icon** at every screen size, leaving room for the status line.

## [1.84.0] - 2026-11-30
### Added
- **Know before a Facebook connection expires.** The Facebook Pages and Meta Ads connection cards now show the date their sign-in lasts until. Within 7 days the bell rings once and the card shows a Reconnect button, instead of the tools failing out of the blue.
- **The Muse card takes extra model names.** Muse Gateway can run models it does not list, such as `muse-wonder-1.0`. Open the Muse card's menu, pick Muse Gateway, type the model names (comma separated) and save: they show up in the model picker right away.
### Fixed
- **Large brains sync to GitHub again instead of stopping after 30 seconds.** Git steps that walk the whole folder now get up to 15 minutes, so the first sync of a brain with many files finishes. If a step still runs out of time, the error says which one and what to do.
- **Lighter backups.** Temporary folders (tmp, temp, node_modules, caches) and the `.claude/skills` copy that NAOSO rebuilds from `skills/` are no longer pushed. An older skill that only lives in `.claude/skills` is still backed up.
- **Gated teams no longer ask you to approve files NAOSO wrote itself.** NAOSO's own brain commits (learning, GitHub sync) and the connection config it writes for Antigravity and Grok no longer count as a member changing a file that runs code. A change by anyone else is still stopped as before.
- **"Needs you" no longer counts twice.** A team job waiting on you shows only under the member it is really waiting on, not once per member.
### Improved
- **A backup that fails twice in a row rings the bell**, once a day, with the last error. The notice marks itself read once a sync succeeds.
- **ChatGPT picks up NAOSO results that finished after it stopped waiting.** The next time ChatGPT (or any AI connected through NAOSO Gate) calls any NAOSO tool, the unread results come along with it, so the owner no longer has to type "check NAOSO results".
- **ChatGPT waits longer for NAOSO before giving up.** Each result check waits 45 seconds instead of 25, and ChatGPT is told to keep waiting for about 20 minutes instead of 10, so long tasks are dropped midway less often.
- **Approve a web page read once for the whole job.** In a team that waits for the owner, once the owner approves reading a public web page, later steps of the same job that read that page again do not ask again. The approval card says "read only, approved for the whole job".
- **Real actions are still approved one at a time.** Sending a message, posting, ordering, editing files or running commands still happens only once, in the step that was approved.
- **A failed acceptance check says more.** The message lists the output files, up to three points that are still missing and the decision you need to make. After an automatic fix round already failed, it suggests sending it back with one line of instruction.

## [1.83.0] - 2026-11-30
### Added
- **A chat opened from a Facebook ad shows the ad in the inbox.** The top of the chat has the picture and words of the ad the customer tapped. Tap the card to open the post on Facebook, or the comment button to list the comments under that same post in the inbox. WhatsApp gets the card too.
### Fixed
- **ChatGPT (Codex) sees all of NAOSO's tools again on Windows.** The Windows install keeps Codex in its own folder, but NAOSO wrote the connection settings elsewhere, so Codex and team jobs run on Codex had no tools.
- **Tailscale remote access on macOS no longer says "not signed in" by mistake.** With NAOSO running in the background, the Tailscale app now reports its real state.
- **The Facebook Pages connection no longer breaks after a few hours.** When Facebook refuses a long-lived token, NAOSO says why while you connect instead of quietly keeping a token that lasts 1-2 hours.
- **The bot no longer asks which product a customer means when they came from an ad.** NAOSO only knew the ad's name in Ads Manager (such as "New engagement ad"); it now reads the ad's post and gives it to every reply in that chat, the inbox's A.I. reply included.
- **Notifications are no longer turned into tasks in the Mine tab.** Webhooks (a new POS order), customer bots (a new Messenger customer) and background jobs used to "notify" by adding items such as "Handle new order..." to the Mine tab. That tab now only takes tasks you assign in a chat yourself; news goes to the notification bell as usual.
- **Assistants on Muse use the model they are set to.** Every turn used to be forced to `muse-1`, so an assistant set to `muse-wonder-1.0` could not call tools and team jobs failed with "skipped the required tool".
- **Muse calls tools more reliably.** When Muse ends its reply with a bare JSON call instead of the agreed block, NAOSO still reads it, as long as the tool is one it was offered.
- **The Muse card's model list comes from the gateway**, so any model the gateway publishes can be picked on the Models page.
- **A Zalo bot that lost its sign-in now says "sign in again with the QR code".** The bot card used to show a cut-off error ending in "No", because the real reason came after a long config line and was dropped.
### Improved
- **The thinking level now defaults to High.** A newly connected model card, the main chat, background work, NAOSO Core and assistants with no level of their own all think at High, so answers are better from the start.
- **Old Off levels are raised to High once.** Off was mostly the old default, not your choice. For faster replies pick Off again on the Effort chip, and NAOSO keeps that choice.

## [1.82.0] - 2026-11-30
### Added
- **Chatbots send product photos from the POS or another product tool.** When a customer asks for a picture, the bot looks the product up in a connected tool and sends the photo that tool returns. When no source has one, it says plainly it cannot send a picture right now, without promising one later. A bot sends only image links its own lookup tools or documents gave it, never a link any customer wrote.
### Fixed
- **Ticking "Read post insights" on the Meta card no longer ends in an unexplained error.** Facebook shows "Invalid Scopes: read_insights" when the Meta app has not added that permission. Its (i) now gives the exact steps to add it in the Meta app, and NAOSO points to them under the login button.
- **The card shown on hovering an avatar no longer has a stray number under its corner.** The unread count stays on the avatar in the strip.
- **The Muse card on the Models page is tidy again.** The account name and cookie boxes span the card, and Connect Muse sits on the right, level with the top of the cookie box, like the other model cards. On a phone the button drops below.
- **End-to-end encrypted Zalo chats no longer show scrambled text.** Only the Zalo app on a device that joined the encryption can read them, so the inbox now says "End-to-end encrypted message: open the Zalo app to read it". The bot no longer answers them or reports a false "someone asked for A.I.". Messages stored earlier are relabelled when NAOSO starts.
### Improved
- **History and Jobs tabs show a red dot.** History when another chat of the partner has unread replies, Jobs when a job needs you.
- **Connect Claude now does two steps in a row.** Step 1 is the full claude.ai sign-in, so the Gmail, Calendar, Drive... added on claude.ai work right away. Step 2 follows on its own to get the long-lived token as the backup; claude.ai is already signed in by then, so it is one click on Authorize.
- **Skipping step 2 still gets a reminder.** The card shows an amber "No backup token yet" line with a button for the token, and the bell reminds once, so a sign-in running out never stops bots and background work.
- Mac and Windows keep the old way: the token is the one way in.

## [1.81.0] - 2026-11-29
### Added
- **Assistant memory is searched as needed.** An assistant with a large memory no longer loads the whole file on every turn. Always loaded: the opening text, the owner rules section, sections named as rules, and sections ending with "(always)", plus a map of what the memory holds. The rest and the attached documents are searched for each message (private chat on every engine, Telegram, CLI, workflow steps, team turns), and the assistant looks up more with the new `naota_recall` tool. A 3 MB memory still costs about 1,500 characters of prompt and a search takes under 40 ms. A memory under 12,000 characters works exactly as before.
- **Learning at write time.** Each new memory passage is read once in the background by a cheap model, which adds the questions it answers and other words for its subject, so a question in different words still finds it. Capped per day, switched off with `agent_recall.enrich: false`.
- **The assistant's Learned tab** shows that its memory is searched as needed, and warns when the always-loaded rules have grown too long and should be merged.
### Fixed
- **Antigravity no longer loses the question when the context is long.** An assistant with a large memory (tens of KB) on Antigravity used to reply "your request was cut off, please resend it" to a short question, because `agy` cuts the end of the first message, exactly where the question sits. A long first message now also carries the latest question at the top, so the model sees it and answers whatever gets cut.
- **The bot form shows every connected channel.** Picking channels when creating or editing a chatbot used to list only the open brain's channels, so a Page or bot connected in another brain could not be picked. Every brain now lists every channel; a channel another bot already answers still shows greyed out with that bot and its brain. Ticking another brain's channel into a bot moves the channel to the bot's brain, so that brain's inbox shows the chats the bot answers.
- **Every brain sees every connected Page.** The Facebook Messenger and Threads card on the Connections page used to list only the accounts of the open brain, so one brain showed some Pages and another brain showed others. Every brain now lists the same Pages, Threads accounts and saved apps. A newly connected Page is still saved under the open brain.
- **A tidier draft box in Conversations.** When you told NAOSO how to answer, the draft box repeated your whole instruction in its title, which took almost half a phone screen. The title now only says NAOSO followed your instruction; hover it to see the instruction.
### Improved
- **NAOSO's memory index updates incrementally.** Adding or editing one memory reads only that file instead of rebuilding everything (5,000 memories: from 2.8 s to 0.3 s), and a query typed without diacritics now also matches the Vietnamese letter d with a stroke.

## [1.80.0] - 2026-11-29
### Added
- **NAOSO reads Facebook Page and post insights** (views, viewers, engagement, follows, clicks) through the Pages connected on the Facebook Messenger card, no separate connection needed. Tick "Read post insights" when connecting the Page.
- **Supabase at Read only can run SELECT** when the connection is Supabase's official MCP server with `read_only=true`. Writes, several statements at once and functions with side effects stay blocked.
- **NAOSO on Windows restarts itself when the server dies or hangs.** A background task checks NAOSO every minute and restarts it after three missed answers in a row, so it is back within about 3 minutes.
- **A deliberate stop is respected.** After `stop-naota.bat` the watchdog waits until you start NAOSO again, and it never interrupts an update.
- **No command to run:** a machine with "Launch NAOSO at startup" on gets the watchdog after updating, and turning it off removes the watchdog too. Remove it for good with `naota-watchdog.bat uninstall`.
### Security
- **A custom MCP connection at Read only can no longer run data-changing tools with unusual names** such as `apply_migration`, `reset_branch`, `pause_project` (they used to be taken for reads).

## [1.79.0] - 2026-11-29
### Added
- **Clicking "the bot needs a human" opens that customer's chat** on the Inbox page, so you no longer look for them while they wait.
- **Every bot has a "Hard question in a private chat: stay quiet and tell me" tick**, Messenger and Zalo OA bots included. Before, only bots with groups could turn it on, and saving the form switched it off again.
- **Bots wait for the customer to finish, then answer once** on every channel (Messenger, Zalo OA, Telegram, WhatsApp...), as personal Zalo already did. A customer tapping a few quick replies gets one combined answer. Set the seconds on the bot form, 5 by default.
- **Turn off the "⚙ ... · 12s" tool line** under answers on Telegram, Zalo and all your chat channels, with one tick on the Channels page.
- **Rename a chat right in Chatbot.** A "Rename" item in the "..." menu and a pencil next to the name in the Info panel.
- **Names sync both ways with Zalo.** Renaming a group in NAOSO renames it on Zalo, renaming a customer sets your Zalo nickname for them. A group name or nickname changed on Zalo comes back to NAOSO too.
- **Telegram groups can be renamed from NAOSO** when the bot is an admin. Other channels (Messenger, Zalo OA, Slack...) allow no rename through their API, so the name changes in NAOSO only, and still follows when the channel reports a new one.
### Improved
- **"NAOSO draft" and "Send" are icons only,** with their name on hover, for a tidier chat box.

## [1.78.0] - 2026-11-28
### Added
- **Pack channels show their own logo.** A pack declaring `logo_svg` gets its logo on the Chatbot and Conversations pages. The SVG is sanitized: shapes only, no scripts or outside links.
- **Account form declared by the pack.** A pack declaring `TOKEN_FORM` (text, password, and select fields loaded from the pack) replaces the plain token box, with Generate and Copy for secrets. Secret fields never go into the webhook URL. The form appears when adding and when editing an account.
- **Duplicate reply warning.** Messenger already answers Facebook and Instagram. When a pack channel reaches either network again, those options start unselected, picking one shows a clear warning, and saving needs a ticked acknowledgement. The server refuses it too without the acknowledgement. Existing accounts can still be re-saved, but repointing one to another account on a covered network needs the acknowledgement too.
### Fixed
- **Schedules made by background work no longer show up in an unrelated chat.** Before, when a background flow (for example a POSCake order flow) created a reminder while you were chatting about something else, that chat got "Created schedule · Undo" lines and later the "Reminder" cards too. Now the "Created schedule" line lists only what that chat itself made, and a background job's reminder reports to the inbox and NAOSO Core instead of whichever chat is open.
- **A schedule that fired or was paused no longer shows as "Removed schedule".** Only a schedule the chat cancelled gets that line.
- **A partner's unread count matches its chat history.** Opening any one chat of a partner used to clear the count on its card while its other chats kept their red dots, and the Partners dot on the left menu pointed at nothing you could find. The card now counts exactly the chats that still show a dot, the partner on screen included.
- **Workflows get an unread count too**, and the Partners or Workflows tab shows a red dot when something inside is unread.
- **Partners with unread replies move to an "Unread" block** right under the pinned ones, never hidden in a folded group or on a later page. When the filter hides an unread row, the filter button shows a red dot.
- The Partners dot on the left menu no longer lights up for chats of a deleted partner or of the old Coding page.
### Improved
- **Add a Page without pasting the App secret again.** The Facebook Messenger card lists the apps your connected Pages already use. Click one, leave the App secret empty and Log in with Facebook to pick more Pages; NAOSO reuses the saved App secret. The picker marks Pages already connected and only ticks the new ones, with a hint to click Edit previous settings when Facebook returns only the old Pages.

## [1.77.0] - 2026-11-28
### Added
- **Each assistant remembers the thinking level you pick in its chat.** Changing the level in a chat with an assistant also applies to new chats with it and to its chats with no level of their own. A window where you picked a level of its own keeps it. The assistant's background work keeps the level in its settings.
- **Back to the assistant's settings in one tap.** The "Follow the model and thinking level set on the assistant" row in the model list clears both pins at once.
- **Each assistant remembers the model you pick in its chat.** Changing the model in a chat with an assistant pins it for chatting with that assistant: new chats and old ones with it run that model. Its background work (reminders, loops, Kanban, team turns, workflows, bots) keeps the model in its settings. The model list has a "Follow the model set on the assistant" row to clear the pin.
- **A new assistant gets a model that fits its work.** An assistant made in chat, installed from the Store, created on the Partners page or in a team chat and left on "Default" gets one from the first card of your usage order: a strong model for code, data and finance, a balanced one for marketing, sales and customer care, a light one for translation, notes and reminders. Claude picks between Opus, Sonnet and Haiku; ChatGPT, Antigravity and Grok Build pick from your account's own model list. The line under the answer names the model, and you can change it any time.
- **A long chat resumed after more than an hour no longer re-reads its whole thread.** The Claude Code and ChatGPT prompt cache lives about an hour. Once it has gone cold and the old thread is at least twice the size of a fresh one seeded from the saved conversation, NAOSO starts a fresh thread and says so in one line in the chat, saving most of the tokens that would have been written again. A chat kept warm by cache keep-warm keeps its thread.
- **The Usage page has a "Where Claude tokens go" table.** Counted from every Claude Code request logged on the machine: how many times and how many tokens were lost to a cold cache and to a model switch mid-chat, and the share of tokens in requests with more than 200k of context. Suggestions warn when the cold cache takes 5% or more of input tokens.
### Improved
- **NAOSO sees every skill.** The skill list in the prompt used to hold about 20 skills (a 44-skill brain hid 23). The prompt now names every skill, short and fixed, so the prompt cache keeps holding.
- **Skills are picked by their whole description, no longer cut at 150 characters.** Each turn NAOSO ranks every skill against what you typed and gives the model the few that fit, with their whole description. Measured on two test sets: the right skill 95-96% of the time, against 23-64% before.
- **A skill description can be up to 1,024 characters** (the Agent Skills standard), so skills from Anthropic or other stores work as written. The "Description too long" warning on the Skills page only shows past 1,024.
- **NAOSO learns how you ask for a skill.** A request the suggestions missed, followed by that skill being used, finds it next time. The model can also search skills by the job through `naota_use_skill(find=...)`, the tool search and `naota_code`. Skill description trials (review of skill improvement proposals) now score with the new routing too.

## [1.76.0] - 2026-11-28
### Added
- **Meta's Muse has its own card on the Models page.** Open "Connect another provider", pick Muse, name the account, paste its cookie, press Connect Muse. Muse joins the usage order like ChatGPT or Claude, drag it in as a fallback or pick it as the background model.
- **Several Muse accounts on one card.** One row per account: switch off or on, paste a new cookie when the session ends, remove. Needs Muse Gateway running on your machine or in Docker next to NAOSO.
- **Muse can do background work.** Muse cannot call tools by itself, so NAOSO teaches it to call them in text: read and write brain files and use your connections like every other brain. This is an unofficial route, and accounts used this way may be locked by Muse.
### Fixed
- **NAOSO runs on Windows with Python 3.15 again.** Windows machines on Python 3.15 died at startup, so the Update button rolled back to the old version. The patch that keeps the port open on Windows now takes Python 3.15's new argument, and on a Python it does not know yet it stands aside so the server still starts.
- **Machines patched by hand update normally.** If the updater reports a conflict in `server/accept_guard.py`, drop the local change to that file and press Update again.
### Improved
- **A failed update says why.** When the new version does not start, the updater reads that start's own log before rolling back, keeps its last lines in update.log and shows the error line on the Update screen, instead of only "the new version failed".

## [1.75.0] - 2026-11-27
### Fixed
- **Connectors added on claude.ai (Gmail, Calendar, Drive...) work again while Claude Code runs on the long-lived token.** Claude Code gives a `claude setup-token` token model access only, never claude.ai connectors. Now, when the machine still has a full claude.ai sign-in, NAOSO runs on it so every connector loads, and keeps the token as the backup: once the sign-in ends, that turn runs again on the token and bots and background work keep going. The Claude Code card on the Models page says whether claude.ai connectors are on or off, with a Turn on claude.ai connectors button for a one-time sign-in.
- **The ChatGPT browser sign-in asks for the same access as Codex.** It used to leave out ChatGPT apps and connectors, so Codex could not see them. Anyone who signed in this way signs in once more to get them.
- **No more console errors after leaving the Tasks page or when the Skills panel is missing.** The Tasks auto-refresh stops cleanly once its page is closed, and the Skills panel exits early when its container is absent.
- **NotebookLM no longer signs out after a few hours.** The session you paste is now kept in the connection's own file, readable only by your account, so the cookies Google rotates are saved. Existing connections switch over on their next start, with no need to paste again.

## [1.74.0] - 2026-11-27
### Added
- **Pick the mic and speaker for calls.** In Settings, Voice, pick the mic and speaker right beside Test mic and Test speaker. If the picked device is unplugged, NAOSO falls back to the system default. iPhone and Safari choose the speaker themselves, so only the mic list shows there.
- **A bot asks the staff contact, then tells the customer.** When a customer asks something only a person knows (a price, stock, a free slot, a delivery date), the bot sends the question with a short code to the staff contact and tells the customer it is checking.
- **The staff answers, the customer hears back.** A reply to the bot's message, or a message with the code, is passed on by the bot to the right chat in its own voice and written to the inbox. A question unanswered for 24 hours expires.
- **Pick the staff contact in the bot form.** One new field, picked from the personal Zalo or Telegram chats the bot serves. The bot needs Full power; with nobody picked the bot works exactly as before.
- **Bots remember they are waiting for an answer.** When the bot or a staff member asks a customer something in a group and the answer comes an hour later (even a short one without a question mark), the bot still knows it is the answer and considers replying.
- **Bots send several short messages on Messenger, Zalo OA and Telegram,** as they already did on personal Zalo. A reply under a post stays one reply.
- **The gap between two owner bells is a setting** on the bot form (Auto-judge mode): blank means 10 minutes, 0 rings every time.
### Fixed
- **Bots remember the whole chat.** What staff write from the Zalo OA app, the Page inbox or the NAOSO inbox now reaches the bot, even in a chat the staff opened. Before, the bot answered as if it knew nothing.
- **Nothing is sent twice.** A photo, file or answer a tool already sent during the turn is not sent again at the end of it, on every channel.
- **Owner bells are no longer lost.** If the customer sends more hard messages while waiting, NAOSO rings once when the gap ends, with how many there were and the latest one, unless you already answered the customer.
- **Background jobs that need you now ask you instead of retrying in silence.** A workflow step that keeps failing its check, or a workflow waiting for your approval, becomes a question on the Tasks page and in the bell. Answer it and the job carries on.
- **Reminders and loops made in an assistant's chat run on that assistant's own model and thinking level.** A loop's check still runs on the background model.
- **ChatGPT knows its thinking levels right after NAOSO restarts**, without waiting for the Models page.
- **NAOSO on Windows no longer burns CPU when its port keeps failing to accept connections.** After each failure it waits a moment before trying again.
### Improved
- **Messenger tells you when customers' messages do not arrive.** When the Page writes to several people and none of their messages reach NAOSO, the bot card shows a warning: Meta may only be delivering messages from people with a role on the app, so request Advanced Access for pages_messaging. It clears itself once an ordinary customer's message arrives.

## [1.73.0] - 2026-11-27
### Fixed
- **Each chat window keeps its own model and reasoning level.** Changing one no longer moves other windows, the Models page or the assistant's file. A chat with an assistant runs at that window's own level, else the assistant's setting.
- **Picking a model in the composer no longer reorders the usage order.** The picked card used to jump to the top as the main model. The order now changes only on the Models page, and work only moves down to a fallback card when the one above is out of quota.
- **Background work follows the usage order.** It starts on the background model as set; when that runs out it goes to the main model, then fallback 1, 2... The main model used to come last.
- **When a card is out of quota, the card standing in runs at the level set for it** on the Models page, in chats, assistant chats, teams and chatbots.
- **Assistants working on their own keep their reasoning level.** Team turns on ChatGPT, Grok Build and Antigravity ignored it, workflow steps on API models ran with reasoning off, and chatbots followed the model card's level instead of the assistant's.
- **A Kanban job given to an assistant runs on that assistant's model and level**, no longer on the background model at "low".
- **Older chats with an assistant follow the assistant's current model.** Each chat used to keep the model copied when it opened, so changing the assistant's model changed nothing. A model picked by hand in a window still stays.
- **A ChatGPT turn no longer ends as an empty bubble with no reason.** When Codex stops midway or reports an error and then goes quiet, NAOSO says so; an empty answer is asked once more, then the owner is told to try another model.
- **Messenger docs:** describe the sign of a Meta app without Advanced Access (only Staff messages, customer names as numbers) and add an App Review template for `pages_messaging`.
- **The Assistants page toolbar on a phone is one row.** The "New conversation" button that duplicated the header + is gone, "Documents & Learned" is just the paperclip, and the right panel toggle no longer drops to its own line.
- **The header + starts a new conversation with the chosen assistant** while the Assistants page is open.
- **NAOSO on Windows no longer goes offline until restarted.** A connection dropped at the wrong moment, common right after the PC wakes up, used to make the server stop taking new connections while it kept running.
- **Fewer freezes with Grok.** Checking the Grok version no longer stalls the whole app for a few seconds.
- **The last 5 log files are kept** across restarts on Windows, so there is a trail when something goes wrong.
- **Zalo OA chats in the Inbox show the customer's name, not a bare id.** One refused name lookup used to leave the name empty until a restart. NAOSO now retries after 10 minutes, reads the name from the OA's message history when Zalo refuses the profile, and names older chats when the bot starts. A name the owner set is kept.
- **Chats the Page or the OA opened first (auto replies, greetings, ad messages) show the customer's name, not a long number.** On Messenger and Zalo OA. Older chats shown as a number are named when the bot starts.

## [1.72.0] - 2026-11-26
### Fixed
- **A post is never published twice.** If a post has the same text as one that went live on the same channel and account in the last 24 hours, NAOSO refuses to publish it again, whether a loop, a reminder or a chat asked. Changing only the hashtags still counts as the same post. Comments and replies to customers are never blocked. A failed post can be retried right away.

## [1.71.0] - 2026-11-26
### Added
- **Open one Inbox conversation from a link.** A report with a `#ht=<conversation id>` link now takes you straight to that customer's chat.

## [1.70.0] - 2026-11-25
### Added
- **Pin messages to the top of a chat, like Zalo.** A pin bar sits above the chat on the Chatbot, Partners and Chat pages; tapping a pin jumps to that message. On a phone, press and hold a message to pin it.
- **Pick the default brain for NAOSO Gate** on the Connections page, so notes from claude.ai or ChatGPT no longer land in the brain you touched last. With several brains, the outside AI asks you before writing.

### Fixed
- **Stop really stops:** messages typed while NAOSO was answering no longer start a new turn by themselves, and they stay in the chat to send again.
- **Several partners at work fold into one row**, and the empty band under the input on phones is gone.

## [1.69.0] - 2026-11-25
### Added
- **Send images and files to customers from the inbox** with the + button in the reply box, through the customer's own channel (up to 25 MB a file). Ask NAOSO in chat to "send the customer the price list" and it sends the file from the brain.
- **Facebook and Instagram comment threads show their post** under the chat head. A pack from the NAOSO Store can add new inbox channels, and its install screen says what the channel may do.
- **NAOSO hears voice messages when it reads personal Zalo history.**

### Fixed
- **Zalo bots misbehave less:** no stray work files, no 10 minutes of silence after a long answer, photos and voice messages no longer arrive as empty files, and Zalo OA sees the photos customers send. Stats no longer count NAOSO's own messages as manual replies, and Codex reaches NAOSO's tools again.

## [1.68.0] - 2026-11-25
### Improved
- **Antigravity answers much faster.** Each chat keeps a process ready and resumes its own conversation, so from the second turn the first word arrives in 2 to 3 seconds. While you wait you see what the model is thinking, and every step says what it is doing.
- **Antigravity remembers the whole of a long chat**, files it read and commands it ran included.

### Fixed
- **The ChatGPT model list comes from the account in use,** and opening the picker loads a fresh list.
- **Background jobs are more honest:** a blank result no longer counts as done, the job card in the chat and on the Tasks page turns yellow when a result was not checked, and a Team job stops with an error when its plan has a broken assignment block. Claude opens fewer needless new threads.

## [1.67.0] - 2026-11-24
### Improved
- **NAOSO restarts about 13 seconds faster.** The Docker image now ships its code precompiled, so an update no longer leaves you waiting before you can use it.
- **The chat turn right after NAOSO trims a long conversation no longer starts from cold.** NAOSO opens the new session ahead of time as soon as it knows the next turn needs one. Switch it off with `NAOTA_WARM_NEW_THREAD=0`.
- **The dashboard opens lighter.** The code for the Partners page, the Skill editor and the Messenger card loads only when you open those pages, about 10% less code to run at start. The three counters on the home screen also stop downloading the whole agent list.
- **NAOSO now records why a chat turn had to wait** (new chat, just trimmed, idle too long, settings changed), so the next fix lands on the real slow spot.

## [1.66.0] - 2026-11-24
### Added
- **Schedule Facebook Page posts into Facebook's own calendar.** Text posts, single photos and multi-photo albums take a scheduled time. The post waits in the Page's Meta Business Suite calendar instead of another tool's queue. A time with no timezone is read in yours, and a time too close (under 10 minutes) is refused with the reason before anything is sent.
- **New `fb_page_scheduled` tool lists posts waiting to go out.** Scheduled posts in order of their time, to check against a sheet or to find the id of one to cancel or edit.
- **Notifications learn from how you use them.** Every phone notification records whether you tapped or swiped it away. A kind you ignored 5 times in a row, or opened less than 20% of the time, stops buzzing, and NAOSO Core says so in one line in its chat. Undo it in the bell's filter. An urgent notice is never silenced this way.
- **A daily limit on buzzes**, 8 by default, set in the filter (5, 8, 12, 20 or no limit). Past it, what is not urgent waits for the digest; urgent still buzzes.
- **A digest at 11:30 and 17:30.** Notices worth a look but not urgent come as one buzz, for example "5 notices worth a look in the bell: Job results 3, Assistant suggestions 2". It can be turned off in the filter.
- **The bell's filter shows the last 7 days:** how many buzzes, the share you opened, the kinds opened least.
### Fixed
- **The Zalo OA webhook can be saved.** Zalo's Check button now gets 200 even before NAOSO has the OA secret key (unsigned events are still dropped and reach no bot), which ends the deadlock: Zalo shows the key only after the webhook is saved, and NAOSO needs the key to create the channel.
- **The Zalo OA and Messenger forms warn about a .ts.net address.** A Tailscale address only opens inside the tailnet, so Zalo cannot reach it (HTTP 408). The form says to use your own domain or a Cloudflare Tunnel.
- **Photos customers send on Zalo OA are no longer saved as 0-byte files.** NAOSO retries like a browser, tries the thumbnail, and when it still cannot download, keeps Zalo's original address in the message instead of saving an empty file.
- **Links customers share on Zalo OA are no longer lost.** A link card is read even when Zalo does not put the address under `url`, with its title and description.
- **A Store update really rings the bell.** The default "urgent only" filter used to file this notice under Filtered. Pressing it now opens the Store on the "has an update" group.
### Improved
- **Two notification lines that say something.** The first is the result with its number, the second is what you should do, or nothing. No more report cut off mid-sentence on the second line.
- **A chat answer is titled with its chat instead of "NAOSO"**, and its second line is the conclusion, not the opening. Each chat buzzes at most once in 10 minutes, and "Chat answers" has its own group in the filter to lower or turn off.
- **Urgent needs a reason:** an error to fix, money, a customer, a question waiting for you, or a deadline. Without one it is lowered to important. A job that claims urgent on more than half its runs loses it.

## [1.65.0] - 2026-11-24
### Added
- **Say "rerun the CI" and NAOSO reruns the PR's red jobs.** NAOSO follows the result as usual. The GitHub token needs Actions set to Read and write.
### Fixed
- **Codex chats no longer miss MCP servers you added straight to Codex.** Servers in `~/.codex/config.toml` (Composio or Notion added to Codex directly) could always be called, but NAOSO's tool search and connection list never named them, so the model said there was no tool. Both now name them and say how to call them directly, like the Claude account connectors.
- **The Effort slider thumb is no longer off-center.** It stays in the middle of the track at any height and lines up with the stop dots.
- **Grok Build and Antigravity chats no longer miss MCP servers you added straight to those CLIs.** Servers in `~/.grok/config.toml` or `~/.gemini/config/mcp_config.json` (Composio or Notion added to the CLI directly) could always be called, but NAOSO's tool search and connection list never named them, so the model said there was no tool. Both now name them and say to call them directly, like Codex and the Claude account connectors.
- **The phone no longer buzzes while you read on the computer.** Every answer used to reach the phone even while that very chat was open on the computer, so talking and chatting made the phone ring non-stop. Each NAOSO tab now tells the server which chat you are viewing: while you are viewing it on any device, an answer in that chat pushes to no device. Once you step away (tab hidden, another app, no mouse or keyboard for 2 minutes) notifications work as before. Background results, reminders and urgent notices still arrive as usual.
- **Pasting an image while a suggestion is showing no longer overlaps the image.** The grey suggestion follows the box when the attachment strip appears and pushes it down.
- **Teams that need approvals run on ChatGPT (Codex) even when Codex has MCP servers of its own.** One server outside NAOSO in `~/.codex/config.toml` (such as `node_repl`) used to refuse every Work step and send the owner to Claude Code. NAOSO now switches those servers off for that run only and leaves your config file as it is, as workflows already did.
- **Text-only team turns on Codex no longer report "code-mode host is disabled".** Newer Codex still offered the model its run-code tool with only the host off, so the model called it and told the team it could not read the config. Text-only turns now switch code mode off entirely.
- **Tool search no longer misses apps behind Composio.** Composio shows only a few shared tools (search, run, connect an account) while hundreds of Gmail, Notion, Slack, GitHub... tools sit hidden behind them. Asking for "gmail" used to return Resend and "send a slack message" returned Zalo, so the model said the app was not connected. NAOSO now reads the apps you connected in Composio, puts the Composio gateway first with a two-step guide when you name one, and suggests a connected app when you only describe the job ("read my latest email").
- **Claude account connectors are found by the job, not only by name.** "Read my latest email" now points to the Gmail connector, "appointments this week" to Google Calendar, and a Composio connector on the Claude account matches when you mention Notion, Slack, GitHub...
### Improved
- **A red CI job with no log on GitHub is rerun once on its own.** This is what a private repo out of Actions minutes or over its spending limit looks like. The fix round says why there is no log, so the model no longer guesses at a bug in the code.

## [1.64.0] - 2026-11-23
### Fixed
- **Notices with a link no longer run past the card.** A bell card shows the link's words, not the whole address, and a long word wraps inside the card.
- **The Effort frame sits even.** "Recommended" moved up beside the chosen level, so no empty line is left under the slider.
- The model list no longer shows a cut-off strip of text above the search box while scrolling.
### Improved
- **The phone chat box has two lines.** The text box takes the top line, with plus, mic and send on the line below. A computer keeps one row. Applies to the main chat, Teams and Conversations.
- **The pinned folder and GitHub repos sit in a tray on top of the composer**, as in Claude's app. The tray has its own row, so a phone shows both names even when both are pinned.
- Under the composer only the model, Effort and the plan usage ring remain.
- **Phone: model, Effort and the plan ring are three buttons again**, as on a computer, in slightly smaller text so the whole model name fits. Each button opens its own sheet.

## [1.63.0] - 2026-11-23
### Added
- **Claude Code connects with a long-lived token.** The Claude Code card on the Models page has one **Connect Claude** button. NAOSO shows a link, you sign in to claude.ai and paste the code. The token lasts a year and is never signed out midway, so bots and background work no longer stop.
- **Paste a token** takes one made on another machine. It is stored encrypted and never sent to the browser.
- **Extra Claude accounts use a long-lived token too.** **Add an account** and **Sign in again** get a one-year token for that account alone, and each turn runs on its own account's token.
- **A reminder before the token ends.** The account row shows the expiry date; a week before, the bell reminds you once a day and **Get a new token** is all it takes.

### Improved
- **The "Runs on" choice is gone from the Claude Code card.** To pay per use with an API key, use the **Anthropic (API)** card. A machine on the old sign-in keeps working and gets a **Switch to a long-lived token** button.
- **Days left are rounded up:** a fresh token reads "365 days left".

## [1.62.0] - 2026-11-23
### Security
- **A lost password no longer lets a stranger create an account.** The account form opens only on the machine running NAOSO, or for 24 hours after the reset tool. Saving settings can no longer erase the owner's password.
- **The security log records the real visitor IP** behind Cloudflare, and every GitHub connect, switch and disconnect.

### Improved
- **The inbox shows which messages the AI wrote and which a person wrote,** with the agent's icon and name on every channel.
- **A failed GitHub check reads "Could not check",** not a false "Not connected".

## [1.61.0] - 2026-11-23
### Fixed
- **Bots no longer post a model's sign-in error into a customer group.** When a model loses its sign-in the customer gets nothing, the turn runs on another connected model, and your bell says to sign in again on the Models page.
- **A model signed in later is really used as a fallback.** If Claude Code and ChatGPT both lose their sign-in, bots, background jobs and workflows move to Antigravity, in the order the Models page shows.
- **ChatGPT no longer signs itself out** after NAOSO refreshes its token.
- **Phone dictation records for real from the first press,** with a moving wave like the ChatGPT app.

### Improved
- **Stop gives the text back almost at once,** without waiting for Claude Code or Codex to rewrite it. A Gemini key now hears the dictation mic too.

## [1.60.5] - 2026-11-29
### Improved
- **3D office: each assistant's desk shows their role** so you can see who does what at a glance.
- **3D office: each automated job's desk shows its last run time** so you know when it last ran without opening its card.

## [1.60.4] - 2026-11-23
### Fixed
- **The display name NAOSO is now NAOSO everywhere users see it:** the interface, notifications, chat bubbles, exports, docs, the browser notification title and accessibility labels.
- **Technical names are unchanged** so existing data and settings keep working: `NAOTA_*` environment variables, the `Naota/` folder in the brain, `naota_*` tool names, and the startup entry name.

## [1.60.3] - 2026-11-23
### Fixed
- **The footer keeps your own name.** "by Lê Quý Đại" and the Zalo number are back instead of the old author line.

## [1.60.2] - 2026-11-23
### Fixed
- **The 3D office numbers bar shows proper labels.** It used to show raw keys like `office.st_today`.

## [1.60.1] - 2026-11-22
### Added
- **All of the newest NAOSO release (1.47 to 1.60) is merged into NAOSO.** Every feature from those versions is in NAOSO, including the mascot in the new logo shape.
### Fixed
- **The Update button pulls from the NAOSO repo.** Every place now uses one release address, so it no longer merges from another repo and reports a conflict.
- **Installs with a different git history are no longer stuck.** When git cannot merge, the app saves the old code to a `backup/` branch and syncs to the new release. Your data and keys stay as they are.
### Improved
- **The display name is NAOSO everywhere**, while your data, keys and the internal NAOSO technical names stay unchanged.

## [1.60.0] - 2026-11-22
### Improved
- **The mascot takes the NAOSO logo shape**: the old orange star becomes a rounded square in NAOSO yellow on the Tasks page, the mascot at the screen edge and the Give a star card. A device still on the default star switches after the update; anyone who picked another shape or colour keeps it. The star is still in Settings > Mascot.

## [1.59.0] - 2026-11-22
### Added
- **NAOSO can click and fill forms with a stored cookie** (needs the Playwright connection). Each card on the Cookies page has its own switch, and older cookies stay read-only until you turn it on. Customer chatbots never get the signed-in browser.
- **NAOSO can run read-only scripts (`naota_code`)** that chain read calls and return only the result, saving tokens. Isolated, at most 40 calls, off with `NAOTA_CODE_MODE=0`.
### Fixed
- **Background jobs no longer stall on steps only you can do** (listening, approving, a file too large for a tool). Those steps move to a **Left for you** section on the job card, with a ring.
- **Team steps and Kanban jobs retry on their own after a brief network drop.** A tool call with a source prefix no longer falls back to another account, and the Hostinger install file is smaller so hPanel does not refuse it.

## [1.58.0] - 2026-11-22
### Added
- **Block, Leave group and Delete right in a chat's Info panel**, like the "..." menu in the list. Leaving a Zalo group also deletes its chat from NAOSO, and a deleted chat no longer comes back by itself.
- **The bot can step aside when staff answer from the Zalo OA app or the Page inbox.** Put minutes in the "Step aside after you type" box and the bot stays quiet that long, then answers again. Off by default.
### Fixed
- **The personal Zalo bot no longer says "no information" after you typed by hand**, and choosing who a bot replies to now opens on direct messages.
- **Facebook Pages uses every connection that is on** and skips one that is off. Webhook instructions can be up to 5,000 characters, and `NAOTA_BOT_MAX_IMAGES` sets how many images a bot sends.

## [1.57.0] - 2026-11-22
### Improved
- **The chat box is one row, like Claude.** Only +, the text box, the mic and send stay inside. Model, Effort and the usage ring move under the box on the right; the pinned folder and GitHub repos sit on the left. The box also sits closer to the bottom of the screen.
### Fixed
- **A clear X to remove a repo**, on the chat box, in the picker and on the Teams page. A stray tap on a repo row no longer drops it, and a new pick no longer "jumps back" to the old repo.
- **The plan usage ring no longer stays red after switching models.** One model hitting its own limit no longer paints the whole plan red.
- **Long chat answers ring the phone again** when you are not looking at that chat.

## [1.56.0] - 2026-11-21
### Added
- **Connect Asana.** The Connections page has an Asana card on the official V2 MCP: NAOSO finds and reads tasks, projects and due dates, creates and updates tasks, and adds comments. Sign in from the dashboard; works on a VPS too.
- You create an Asana MCP app once (about 5 minutes); the card walks you through it. It starts at Read-only.
- **Two-way brain sync links through the signed-in GitHub account.** On the Self-learning page, press Connect GitHub, then Create a private repo or Pick an existing one. No token to make, no URL to paste.
- **Linking syncs right away and turns automatic sync on.** A second machine that picks the same repo pulls the brain down.
- **A pasted token keeps working as before,** with a button to move onto the signed-in account so the token never runs out.
- **The Account page has a "Forgot your current password?" line** right under Change password. On Windows and Mac it opens the install folder with the reset file selected, so a double-click is all it takes. On a VPS, Docker or Hostinger it shows the reset steps.
- **Mac gets `reset-auth.command`**, doing what `reset-auth.bat` does on Windows: clear the old password so you can set a new one.
- **Claude Code and Codex sessions are saved into NAOSO automatically.** Each finished turn, your prompt and the agent's final answer, appears in History as "From Claude Code: ..." or "From Codex: ...", and feeds self-learning.
- **Setup is one "yes".** Connect Claude Code or Codex to NAOSO Gate and it asks whether to turn on NAOSO Sync; say yes and it installs itself on that machine, no command to type and no token to copy.
- **No quota spent, nothing lost.** NAOSO runs no model for it, API keys are masked before saving, and turns wait and resend when NAOSO is off. Its token can only save chats, nothing else.
### Fixed
- **Asking NAOSO to fix NAOSO's own code no longer ends in "cannot write to vuongtex/naota" on a user's install.** Every install used to clone the official repo, edit it for a whole turn and only fail at the push. Now an install without write access clones and edits nothing: NAOSO writes the bug report and suggested fix and hands you a link to a prefilled issue for the developer. Read it, press Submit, no token or extra access needed.
- **Facebook cookie cards load pages again.** When a page is opened with a card from the Cookies page, NAOSO now sends the navigation headers a real browser sends (`Sec-Fetch-*`, `Accept`, `Upgrade-Insecure-Requests`). Before, Facebook answered 400 before it even read the cookies, so a live sign-in still showed "last load failed".
- **The reset file no longer reopens the first-run wizard** (models, channels and API keys stay), and on a Mac the old password no longer comes back at the next start.
### Improved
- The Auto and Sync images switches take effect at once, no Save needed.
- **The Plugins page is rebuilt in the Tasks page style.** A left column filters by status and source, All is one list sorted by name, and your own tools and NAOSO Store tools carry a tag.
- **Each row shows only the name, one line of description, the permission in plain words and a switch.** Tap a row for its commands, version and Remove. Remove asks first on the page and can be undone.
- **One "Add a tool" button gathers the three ways in:** NAOSO Store, asking NAOSO in chat, and a .zip file. The "Install from .zip" button still stands on its own beside it.
- **The browser and the offline listener moved to "Software on this machine"**, and their Remove button is no longer solid colored. On a phone the left column becomes a row of chips with a round + in the corner.

## [1.55.0] - 2026-11-21
### Improved
- **Messenger bots know which ad a customer came from.** A click-to-Messenger ad, an m.me link with a ref, or the chat box on a website: the bot sees the ad title or the link's ref, even when the customer reopens an old chat from an ad and types afterwards.
- **The bot watches videos customers send** (a few frames, plus the speech when a speech-to-text key is set) instead of only receiving a link it cannot open.
- **Stickers and the like button (👍) are understood as reactions**, no longer downloaded and described as a photo. On Instagram, the bot knows when a customer replies to the account's story or mentions it in theirs.
- **When Messenger rate limits or has a temporary send failure, the bot waits and sends again** instead of losing the answer.
- **Slack bots answer in the right thread.** Before, if someone wrote in another thread of the same channel while the bot was answering, the answer could land in that other thread. Every answer now goes back to the thread of its question.
- **Customers continuing an old thread are still answered after NAOSO restarts**, instead of being treated as people talking to each other.
- **The inbox shows Slack channel names** (for example #sales), and the bot reports being added to or removed from a channel, like Telegram. Text such as `a < b`, `@Kim` and links now reaches NAOSO exactly as typed.
- **When Slack rate limits, the bot waits and sends again** instead of losing the rest of the answer. Apps made from the older guide keep working; for channel names, paste the new manifest and reinstall the app (docs/en/29-slack-whatsapp.md).
- **In Telegram groups with topics, the bot answers in the topic the question was asked in** instead of piling everything into General. In a group the answer also quotes the message it answers, so a busy group can tell who it is for.
- **When a customer sends several photos at once, the bot answers once** and looks at the whole set, instead of answering in two or three separate turns.
- **The bot watches videos customers send** (a few frames, plus the speech when a speech-to-text key is set). Locations, contacts, stickers and polls also reach the bot; before, they were ignored.
- **When Telegram rate limits, the bot waits and sends again**, long answers split at paragraph breaks, and videos the bot sends play right in the chat.
- **WhatsApp bots read catalog orders.** Before, when a customer sent their cart the bot ignored the whole order. It now sees each product, the quantity, the total and the note. Shared contacts, WhatsApp Flow forms, and a location's name and address also reach the bot.
- **The bot knows which ad the customer came from** (click-to-WhatsApp ads) and which catalog product they are asking about, so it can answer to the point.
- **A paused bot, or one you have taken over, no longer shows the customer "typing..." and then says nothing.** The indicator only appears when the bot is really answering.
- **When WhatsApp rate limits, the bot waits and sends again**, videos go out playable in the chat, and an image too large for WhatsApp goes as a document instead of failing.

## [1.54.0] - 2026-11-21
### Added
- **Leave a Zalo group from the "..." menu of the Conversations page.** The chat history stays in NAOSO, under the Hidden filter.
- **Block is offered on every channel.** Messenger and Zalo block on the platform; other channels block in NAOSO: the bot goes quiet, the chat is hidden and new messages do not bring it back.
- **Unblock** for a blocked chat, which restores its previous reply mode.
### Fixed
- **Telegram bot chats (and every other bot channel) show again in the history of the partner the bot uses.** A bot whose record held another spelling of the same brain (a full path from an older version, a trailing slash, or a brain folder that moved) answered as usual, but its chats never reached the partner's History column. NAOSO now matches the brain the chats are actually stored in, and a partner name with Vietnamese accents matches even when its file was made on macOS.
- **The chat folder's red dot shows only for a chat that has finished and is unread.** A chat still working shows its spinner and no longer lights the folder, the "Ungrouped" row, its own row or the side menu. The chat open on screen is not counted either. The dot appears once a run ends and you have not looked at it.
- **Reopening a chat no longer shows an old copy silently.** When the server is slow or fails, the chat says it is showing the copy kept on this device, with a Retry button, instead of passing the old messages off as current.
- **A chat that never finishes loading now says so.** After a few seconds NAOSO says the chat is taking long and offers Retry.
- **One message that fails to draw no longer hides the ones after it.** It shows as plain text, the rest of the chat is complete, and the error is logged on the Health page.
- **Self-learned profiles no longer say "shop owner".** A profile now calls the person in the chat the subject and describes them, for example how they are addressed and how they refer to themselves, which fits bots that are not used for business too. Existing profiles change at their next update.
- **Connecting a second Zalo account no longer cuts the first one off.** Two reports on 19 and 20/11/2026: one bot per account in two brains, and right after the second account's QR was scanned the first bot's card read "Another session of this account keeps taking the Zalo connection" and the bot missed most messages, with no Zalo Web open anywhere.
- **Scanning the QR with an account that is already connected is refused right away**, instead of adding a second connection. The message names the connection that holds that account. To connect another account, open the Zalo app signed in as it and scan again.
- **The personal Zalo bot reads link cards.** A link someone sent (shown by Zalo as a card with a title and a picture) was filed as "other", so the bot skipped it, even when the sender tagged the bot. A link card is now read as a text message with its title, description and link.
- **The inbox and the history keep the link.** A link card no longer shows only the page's description: the link itself is there too, also for messages brought back from the history.
### Improved
- **"Ungrouped" gets a red dot too.** A chat in no project with an unread reply now puts a red dot on Ungrouped in the project picker, just like a project. Reading it or moving it into a project clears the dot.
- **Mark the open chat as unread.** The "..." menu of the chat you are reading now has this option too. The red dot shows at once and stays until you open another chat and come back, so unfinished work is easy to flag for later.

## [1.53.0] - 2026-11-20
### Added
- **Ask NAOSO in chat to run a script on a schedule.** For example "run check_shop.py every minute": the job runs the script directly with no model, so it is cheap and can run every minute.
- **A team job that waits for you can be answered, not only retried.** Press **Reply** next to Retry: "Go on" has the member do the step again with your answer, "Ask back" asks first and the job keeps waiting.
- Both the answer and the question show in the team chat under a quote of why the job stopped, so it reads clearly later.
- **A team's Info tab is short again, like Zalo.** Pictures, Files and Links each show only the newest few, with a **See all** button.
- **Storage view:** See all opens right in the side panel, with Pictures, Files and Links tabs, a search box that ignores accents, rows grouped by day and 20 per page.
- Each file shows a coloured tile with its extension, its size, and **File is gone** when it was deleted or moved. Teams with more than 200 files can now see all of them.
### Fixed
- **Codex model lists include newer installed versions.** NAOSO compares the Codex CLI on `PATH` with the version installed in the user directory so newer models are not missed.
- **Approving a workflow step on the Tasks page runs the workflow on, with no second approval request.** Each answer used to start the workflow again from step one, so it stopped at the same step again. Now "Approve", "ok" or "yes" carries on from that step. A change request still makes the workflow redo the work with it, as before.
- **Workflow jobs on the Tasks page wait for the plan to reset.** A step that hit an exhausted subscription used to retry at once, spend all three attempts in seconds and get stuck. The job now waits until the plan resets, and the wait does not count as an attempt.
- **NAOSO no longer gets stuck dropping connections because a stray copy holds its port.** On a Mac the copy launchd manages now stops a stray NAOSO and takes over; any other extra copy exits at once, before its startup runs.
- **Updates on a Mac always restart through launchd**, even when the launchd check fails, so they no longer leave a copy running outside launchd.
- **NAOSO Store is no longer blank when no password is set.** Installing a pack needs a real sign-in, so the Store was shut with no reason given. It now says a password is needed, with a Set a password button that opens the Account page.
### Improved
- **A scheduled job keeps its whole result, no longer cut at 2,000 characters.** The next run still reads only the start, but now knows it was cut.
- **A repeating job that skipped runs shows "N missed" on the Tasks page.** Before, when one run was late or long, the next ones were skipped and nobody knew.

## [1.52.0] - 2026-11-20
### Added
- **Page videos post with a cover image.** The video tool takes a .jpg/.png thumbnail and can post as a Reel. The result says plainly whether the cover was set.
- **NAOSO can message a customer straight from chat.** Ask "tell Lan size M is in stock" and it finds the chat in the inbox and sends through that chat's own Messenger Page, Instagram, Telegram or Zalo bot, as if you typed it in the inbox. Before, NAOSO said it had no Messenger send tool and asked you to paste the message yourself.
- **The message is recorded as yours, and that chat's bot keeps running.** Only you can ask for this: a customer talking to a bot can never read or message other customers, and NAOSO sees only the chats of the brain in use.
- **Links NAOSO sends on WhatsApp show a preview card** with the page's title and picture, instead of a bare link.
- **The bot learns from replies you confirm.** The draft box in the Inbox has a "Bot learns this" tick, on by default. Sending a reply that carries your order, or one you rewrote, saves it to the Agent's documents (file `tri-thuc-chatbot/<agent>.md`). Next time another customer asks the same thing, the bot answers the way you confirmed. Untick it for something about one customer only.
### Fixed
- **Bot cards show the Facebook Page name instead of its numeric ID.** A Page added by pasting its token only stored the ID, so the channel chip showed a string of digits. Each time the bot starts, NAOSO now keeps the Page's real name and the chip shows it. A label you set yourself (a short name) still wins, and the ID shows when you hover the chip.
- **The reply draft button follows the owner's order.** Type "schedule confirmed 8pm on the 21st and 22nd" and press draft: the reply gives that schedule instead of "I have no confirmed schedule yet" just because no document had it or the bot earlier said it was checking. The owner's order is the newest word, above the documents and the chat history, with no list of banned phrases. Rewrite follows it too.
### Improved
- **"AI draft" is now "NAOSO draft"** on the composer button, the mode above the chat and the lines of the draft.

## [1.51.0] - 2026-11-20
### Added
- **Chat draws math formulas.** Formulas written as `$...$`, `$$...$$`, `\(...\)` or `\[...\]` now show as real fractions, roots and powers instead of raw code. KaTeX loads only the first time a formula appears; offline, the source text still shows. Money like "$5 and $10" is left alone.
- **A link that opens one task.** An address like `#task=<id>` opens the Tasks page and then that item: one of your own tasks (`m:`), a reminder (`r:`) or a job NAOSO does (`k:`). An outside page such as a home-made dashboard can lead straight to a task instead of only to the Tasks page.
### Fixed
- **Calling `naota_team` no longer says "does not exist" when the hub runs in lazy mode.** With many tools the hub hides most behind its search tool, but assistants call them by name and got an error. A call by name now reaches the right tool, through the same permission layer. The quick reminder cancel works again in lazy mode too.
- **/goal and /plan work at the end or in the middle of a message.** They used to work only at the start, so "...do it for me /goal" went out as a plain chat. The rest of the text becomes the goal.
- **Skills, agents and workflows installed mid-conversation can be called with "/" mid-sentence right away.** The page reloads its list before sending when it meets an unknown name, instead of treating it as plain text.
- **Agent and workflow names work without the prefix.** "/seo-pro" opens the seo-pro agent, same as "/agent-seo-pro".
- **Punctuation right after a command no longer hides it.** "/viet-email," and "/goal." are still recognized.
- **Zooming a chat image no longer pushes it to the left.** At actual size, a picture smaller than the screen stays centered, and a larger one opens at the spot you clicked.
### Improved
- **A much quieter bell.** Answers in chats, partner chats and teams no longer go to the bell. A **red dot** on Chat, Partners and Team in the menu shows them instead, like the dot already on each chat.
- **Scheduled jobs no longer ring on every run.** The result still reaches its chat or Telegram; the bell rings only when the job fails for good, or when the run itself finds something you must act on.
- **Readable notice titles.** Each run writes a short headline about its result instead of "Checking...", and the card no longer repeats the title below it.
- **Unread chats move to the top of the history.** Every chat with a red dot now sits in an **Unread** group right under Pinned, even an old one that used to be on a later page. Once read, it goes back to its place by date.
- **Typing while NAOSO works turns the Stop button into Send** in the same spot, saving room. Empty the box and Stop comes back.
- **The Learned and Documents tabs now show 20 items a page.** A long list gets a search box (ignores Vietnamese marks) and the Add button sits at the top, so adding never means scrolling to the end.
- **Learned notes are easier to scan.** Filter by Fact, Decision or Term; each kind has its own colour; your own notes carry an orange bar on the left.
- **Edit notes, lessons and document descriptions in a roomy box.** It replaces the browser's one-line prompt: the whole text shows, with a character count, the note type, and Ctrl+Enter to save. On a phone it slides up from the bottom.
- **NAOSO finds the right tool far more often when many sources are connected.** Everyday requests such as "today's POS revenue", "Zalo message history" or "Google Ads cost" now reach the right tool, even when tool descriptions are in English. On 55 real test requests, hits rose from 20 to 55.
- **Naming a source lists its tools**, and several accounts of one kind (three POS shops, two Zalo accounts) share one line instead of crowding out other tools.
- **Calling a tool without its source prefix or with a typo still works** when only one tool matches; with several matches NAOSO names them to pick from. Search results are also shorter, so tokens stay low.

## [1.50.0] - 2026-11-19
### Added
- **Bots read the files staff send customers on Zalo OA and Fanpage.** A PDF, Word or Excel quote, or a photo, sent from the OA app or the Page inbox now shows in the Inbox (labelled Staff) and the bot knows what it says when the customer asks about it. Photos are read by a connected brain that can see.
- **Bots read the PDF, Word and Excel files customers send**, instead of only knowing "there is a file".
- **The Partners page has a Learned tab for each assistant.** The top bar button now reads "Documents & Learned". The new tab lists what the assistant worked out while working, exactly the lessons it uses, with where each applies (private chat, a team, everywhere). Edit, delete or add a lesson right there, like a project's Learned tab.
- A lesson you add is used everywhere. A lesson you edit becomes yours and is never dropped when the list is full. Delete one and the assistant stops using it and does not learn those exact words again.
- **NAOSO Store has an All tab.** It comes first, puts every assistant, skill, workflow, tool and connector in one grid, and the Store opens on it. Its search box covers the whole Store, and each card says which kind it is.
- **A search that finds nothing in one tab offers to search All.** The button shows how many items match in the other tabs and keeps the words you typed.
### Fixed
- **An assistant's Jobs tab records each run it started on its own.** The Auto block could say "Worked on its own 1 times today" while the Jobs tab stayed empty, because the tab only read goals, team jobs, chat jobs and workflow runs. Each look around or self-review is now a card under the Auto source, with what it ended in: the work it did, a message to you, a job it proposed, or nothing that needed doing. Today's number and the cards always agree because both read the same ledger.
- **Waiting icons on the Chatbot page spin again.** The "AI is writing..." button, the draft's Send button, the mic while transcribing and the customer profile card used to stand still.
- **Playwright no longer says "browser not installed" right after NAOSO downloaded one.** NAOSO now hands Playwright the exact browser file it downloaded, so the two can run on different versions. A browser you chose yourself is left alone.
- **The repository picker in a project and a team is no longer cut off.** The "Selected" section used to show as a thin strip, and the list under it could not scroll to the last repositories. Every row now shows in full and the list scrolls, in the documents of a project or an assistant, the create-team box and the team chat.
- **A Store pack can be installed in several brains.** A pack installed in one brain used to show "Installed" in another brain with only Turn off and Uninstall, so its assistants and skills could never reach that brain. The card now offers "Install in this brain". Updating the pack brings every brain that has it to the new version, keeping what you edited. Uninstalling removes it from every brain, and the confirmation names each one.
- **The Chatbot group picker no longer shows bare ids.** A ticked group hidden by the search box, or older than the 80 latest chats, used to show as a long number. Every group now keeps its real name from the inbox, and a group with no known name reads "Group …" with the end of its id.
### Improved
- **One step to turn it on:** for Zalo OA, enable the `oa_send_text`, `oa_send_image` and `oa_send_file` events in the app's Webhook section. For a Fanpage, click **Repair** on the checklist so NAOSO turns on `message_echoes`.
- In the documents drawer of the Partners page the tabs sit above the "Of the assistant / Only this chat" switch, since that switch only belongs to the Documents tab.
- **Reuse a Google key for every Google service.** The "Reuse this key" row now sits at the top of the form, shows on Google Ads, Analytics, Merchant Center and Search Console too, and borrows a key (service accounts included) saved for any other Google service. Google shows a client secret only once, when it is made, so the key kept in NAOSO is often the only copy left.
- **Change a key right on the connection.** "Reconnect (sign in / change key)" on Gmail, Calendar, Analytics, Ads and the rest now opens a change-key form: pick a key saved for another service, or paste a new one, then sign in again.
- **A warning before a key is lost.** Deleting the last connection that holds a Google key says so in the confirmation, with how to keep it.
- **"AI reply" and "Rewrite" in the inbox now show what the AI is doing.** Where the draft will appear, an "AI is writing" box shows a pulsing icon, the current step (reading the chat, checking documents, looking at the customer's photo, writing the reply), the seconds so far and three moving lines. Past 25 seconds it calmly says the AI is still writing, so nobody thinks it broke.
- **Drafts come a little faster:** the document lookup, the plugin context and the look at the customer's photo now run together instead of one after another.

## [1.49.0] - 2026-11-19
### Fixed
- **The estimated saving on the Usage page now matches what is really sent.** Optimized used to count only the short rules and forgot the base that still goes with them (the chat channel rules included), so the page claimed 84% for every brain. Now an API-key brain sees the real figure, and a subscription plan (Claude Code, ChatGPT...) sees plainly that the full rules stay and only memory and skills load the relevant parts.
- **The running total of tokens saved no longer counts every Max-level turn as a shortcut turn.** Only simple questions take the shortcut, so the total uses the Optimized price; the measured part of the page still shows what the shortcut really saved.
### Improved
- **Background jobs on an API-key engine send about 60% fewer fixed tokens.** Kanban jobs, loops and reminders that do work carry a short background rule set instead of the whole chat rule set in every tool call. Every rule about acting stays: do exactly the job within its permission level, never invent numbers, report to whoever assigned it, no empty promises, no jobs created unasked, new plugins always off. Tested with a real model on 7 sample background jobs: results on par with the full rules.
- **Subscription engines are unchanged.** Claude Code, ChatGPT, Grok and Antigravity keep the full rules. It starts on about 10% of background jobs and follows the Off level.
- **Long skills load selectively, chosen by NAOSO before loading.** For a menu-style skill such as the agent/loop/plugin builder, NAOSO loads only the part a request needs plus every rules section (and any part it says to create first, such as the agent template for a workflow), about 47-63% lighter. Measured with a real model on 7 kinds of request, answers as complete as with the whole skill.
- **Every language alike.** The choice does not lean on Vietnamese or English: it reads every script (Chinese, Japanese, Korean and Thai included), matches words with inflected endings (Russian, German, Turkish, Korean), and finds filler words from the skill itself. When someone asks in another language than the skill, the model sums up the task in the skill's language so NAOSO picks the right part. When unsure it loads the whole skill as before, and a skill that is one procedure always loads whole.
- **Learns from use.** A part the model keeps fetching is loaded up front next time. It starts on about 10% of chat sessions and follows the Off level.
- **Long turns cost fewer tokens, on every brain.** When the model calls the same tool with the same arguments and the result is identical, it gets a one-line reference instead of the whole text again. The tool still runs every time, so changed data always reaches the model in full. For Claude Code and Codex this happens at the hub, and NAOSO forgets the turn's record whenever they compact their conversation.
- **Leaner JSON.** Indented or escaped JSON results are written compactly with the same content. Files, terminal output, web pages and skills stay exactly as they are.
- Choosing **Off** on the Usage page turns both savings off. What they save shows in the tool results line of that page.

## [1.48.0] - 2026-11-19
### Added
- **An @ button in team chats.** When an assistant tags you and the message has scrolled out of view, a round @ button with the number of waiting messages shows at the bottom right. Tap it to jump to that message, tap again for the next; it hides once you have read them or replied.
- **The Team tab shows each member's model.** Under each assistant's name is the engine and model it runs on, marked "Main model" when it has no model of its own, so the whole team is easy to keep an eye on.
- **Answer an approval card in the team chat.** The card has two big buttons with icons: Approve and Reply. Reply opens a box inside the card with three choices: Ask (a question in the chat that quotes the card and calls the member who asked, the card keeps waiting), Change (asks for changes as before) and Reject. Each choice offers a few quick answers. The quote button on a line (Will do, Impact) asks about that exact line. Ctrl or Cmd + Enter sends, Esc closes. No more grey browser prompt.
### Fixed
- **Opening a team no longer hangs on "Loading the team's messages".** Each open used to add up every model call the team ever made, slower the older the team, although the page no longer shows those figures. Opening a team skips that now.
- **The team Info tab no longer stays on "Loading...".** A team that opened on Jobs now shows its images, files and links as soon as you switch to Info.
- **The / skill list in a team chat no longer overlaps.** Each skill shows one line of name and one of description, a long name ends in "...", and the list scrolls when long.
- **The "Showing one job's messages" bar is one line** on a phone: the job's name, an icon for its acceptance and usage, an X to see every message again. It used to take three lines and push the chat down.
- **Pressing a job's title or "Open the Jobs tab" in the job pill's details now opens it;** the details used to just close.
- **A job you already answered no longer comes back on the pill** while you look at another job's messages. A job with no message yet says so in the chat.
- **The reply suggestion no longer lands on top of the "is typing" line** when that line shows up above the input, on the Teams page and in the main chat.
### Improved
- **The team's settings tab is much shorter and saves itself.** Advanced is gone (acceptance, usage, limit numbers, the deputy's detailed rights, the limits table, the reply log): NAOSO keeps its automatic defaults, and the deputy's rights follow the three levels. Name and description save when you leave the field, pause is one switch, there is no Save button. Archive and Delete stand apart at the end in a red-edged box. The two "outside actions" choices are choice cards like the three levels.
- **A reply stopped by a limit no longer offers "Open the team limits"**, since there are no numbers to open; Try again stays.
- **A team no longer has a daily reply cap.** A team that used its 100 replies of the day used to stop every member with "The team has used up its replies", and "Open the team limits" only raised it a step at a time. There is no daily cap now, also for a team that saved a number before, through "Give more turns", or in the deputy's rights. The caps of one job stay. A job stopped by the daily cap goes on with "Give more turns" or "Try again".
- **The button to tagged messages now sits at the top.** A round button with an up arrow and "@" plus the count under it, like Zalo, since the tagged messages are usually above. Showing or hiding it never moves the messages you are reading.
- **A team loads only its latest messages, and older ones as you scroll up.** Near the top of the chat the next page loads by itself and you stay on the same message, like the main chat and the Chatbot page. A "Loading older messages..." line shows meanwhile.
- **Team jobs run side by side.** Every job given to a team starts at once, jobs given to the whole team too (they used to wait for each other because they all counted as the deputy lead's).
- **Waiting only where a result is needed:** parts of one job that come one after another still wait for each other, and a job you word as "after … is done" or "one by one" still waits for the jobs before it. Each assistant works through the parts given to them, in the order given.
- **No cap on jobs per team (was 3) nor on teams at work (was 4).** A step waiting for an assistant busy with another job of the same team now waits its turn instead of stopping as "busy too long".
- **The team Jobs tab now follows the Tasks page.** Each job is a card, and right under it you see what every member is doing: done, working or waiting its turn, with what they were asked to do. Jobs waiting for you come first.
- **Icons replace text buttons.** Edit, acceptance, cancel, priority and move to Archive are icons; one text button is left, on a job that waits for you. The Info, Jobs and Team tabs have icons, and Jobs shows how many jobs are open.
- **Press a finished job to read a summary:** when it ended, the result, who did what. Finished jobs and the Archive are paged, five jobs a page.
- **The Archive is no longer cut at 30 jobs** and gets a search box once it is longer than one page. "Delete all" stands apart at the end.
- **A message added in a team is read at once.** A member still writing the answer to the previous message stops and answers both together, the newest one first in priority. No more waiting for the earlier answer before the next message is read.
- **A deputy busy with a step of a job reads the new message at its next step,** so the way of working can change mid-way. The status line says "Read mid-way".
- **An answered approval request stops ringing.** Approve, Change, Reject or a Reply question on the card turns its notice in the bell read. A request that expires or is cancelled does too.
- **The deputy stands out in the team settings:** right under the owner, on a tinted row with an accent edge and a star badge.
- **Team jobs fold into one pill right above the composer,** like background work in the main chat. Press it for the details: why a job stopped, the button that resolves it, who is working.
- **A job waiting for you leaves the pill once you have written in the chat after it stopped.** It stays in the Jobs tab until it is resolved.
- **Team roles renamed:** you, who made the team, are the Team lead; the assistant who leads the team is the Deputy lead (was "Coordinator"). Role badges stay on one line, and the role of each step ("Planning", "Working") is a small tag.
- **The Jobs tab comes first in the side panel** (Jobs, Info, Team). A team with jobs opens on Jobs, a team without any opens on Info.
- **A tidier approval card.** The deadline reads "5 h left" at the top next to "Waiting for you"; evidence and calls fold into one line with a count, and a long path shows only its file name (the full path on hover). The acceptance and opportunity cards share the solid, 16px-rounded frame.

## [1.47.0] - 2026-11-19
### Added
- **Background jobs can carry fixed done-criteria.** A job a script or workflow hands out every day keeps its wording and is checked against exactly those criteria, so it no longer passes one day and sticks the next.
- **Notify every answer when you are not viewing that chat.** Turn on the new box under Push notifications in the bell: when NAOSO finishes an answer the phone rings if you switched to another app or opened another chat. Viewing that chat keeps it quiet. Tapping the notice opens the chat.
### Fixed
- **Locking the phone no longer hides the answer.** Ask on the phone, lock it, and when you come back NAOSO pulls in the answer that finished while you were away, no need to ask again or keep the screen on.
- **A home-screen app that was closed shows the full answer when reopened.** The chat used to show only the old copy kept on the phone until you opened it again from History.
- **A background job that answers `[SILENT]` finishes quietly**, like reminders: no more "nothing to report" messages on every run, and the automatic check no longer fails it.
- **Editing a schedule changes its permission level, who gets the result and the spoken note.** NAOSO used to say "updated" while the old level stayed.
- **Short wikilinks like `[[log]]` open** even when many files mention the word. When an approval team refuses ChatGPT on Docker, the message now says how to turn the sandbox back on.
- **Text NAOSO writes before and after each tool call no longer runs together** (as in "needs a sign-in.Done with item 3"). Each new stretch starts on a new line, on Claude Code, Codex, Grok Build and Antigravity.
- **The notes NAOSO writes while it works follow your language too**, instead of drifting into English halfway through code or logs.
- **Playwright screenshots show right in the chat.** When NAOSO took a screenshot of a page with Playwright, the image reached the model as a long string of characters and nothing appeared in the chat. The image is now saved in the brain under `attachments/tool-images/` and NAOSO embeds it in its reply so you can preview it. Images returned by other tools (charts, designs) are handled the same way.
### Improved
- **Typing while a goal runs no longer pauses it.** Your message is added to the goal: the running round reads it at its next step and every later round carries it, so you can adjust or widen the goal while NAOSO works. Each such message gives one more round (10 at most). If a round reports the goal met before it read your message, NAOSO runs one more round for it. The Stop button still pauses the goal as before.
- The project selector and project list show a red dot when another project has unread replies. The selected project uses its chat dots without a duplicate folder alert.
- Opening a project keeps chats unread until they are opened. Badges update for new replies and reads in another tab.
- **After an update, work in flight carries on by itself.** A team job cut in the middle continues with the step it was on, and a team reply that was being written is written again; no more pressing "Continue" or "Retry".
- **A chat answer cut short is answered again** when the page comes back after the server restarts, in the main chat and in chats with an assistant.
- **Background jobs go back to the queue at once** instead of waiting 90 seconds, and the cut no longer counts as a failed attempt.
- **Nothing outside happens twice.** A step that had already sent a message, posted or created an order before the server stopped makes NAOSO stop and tell you instead of doing it again. A workflow run cut short no longer says "running" for ever.
- **A partner's unread count sits on the bottom left of the avatar.** The time keeps the bottom right corner to itself, rows breathe on a phone, and the collapsed avatar strip on desktop now shows who has new messages.
- **The "Add NAOSO to your Home Screen" prompt no longer pops up right after you sign in.** It used to show 12 seconds after the page opened, on top of the sign-in screen and the first-run setup. Now it shows only after about 3 minutes of real use (added up across visits), never while the sign-in screen, the setup or another dialog is open, and not while you are typing. The "Install on phone" button in the menu still opens the steps at any time.
- **The long-turn notice is no longer swallowed while you are in another chat.** It used to stay quiet whenever NAOSO was open; now only when the screen shows that very chat.

## [1.46.2] - 2026-11-17
### Fixed
- **Background commands show their quotes correctly.** On the Office page and the background work strip, a command with single quotes (like `<<'EOF'`) used to show as a hard-to-read run of quote marks. It now reads exactly as typed.

## [1.46.1] - 2026-11-17
### Fixed
- **The Chatbot page works again.** 1.46.0 shipped a stray line in the Chatbot page code, so the Bot tab stayed blank and no bot could be created. The line is gone, and a new check keeps this kind of slip out of future releases.
### Improved
- **Switch between Vietnamese and English right in the sidebar.** The interface language picker is back in its old spot above the version line, no trip to Settings needed. The one in Settings stays, and the two always match.

## [1.46.0] - 2026-11-16
### Added
- **Custom API connection.** Any service with a REST API and an API key but no MCP (POS, CRM, shipping, e-invoices...) now connects on the Connections page: paste the base URL and the key, and every engine can call that API.
- **The key never reaches the model.** It is encrypted, the server adds it to each call and only sends it to the host you entered; a key echoed in a result is masked.
- **Read-only by default.** At Read-only NAOSO only calls GET; to create, edit or delete on that service, raise the connection to Full access.
- **Webhooks can be edited after they are made.** The Configuration part of each webhook has an Edit button: change its name, its workflow or written job, the note and the permission level right in that window. The link and its key stay the same, so whatever sends events there needs no change.
### Improved
- **Add new GitHub repos right from a project, an assistant or the create-team box.** The repo picker in those three places now has the "+ Add repositories on GitHub" row, as in the chat. Grant more repos on GitHub, come back, and the list shows them without a reload.

## [1.45.0] - 2026-11-16
### Fixed
- **Chatting with NAOSO over Zalo no longer defaults to Vietnamese replies.** NAOSO answers in whatever language you write.
- **Reminders set over Telegram mention the time zone you chose in Settings**, instead of "Vietnam time" for everyone.
- **The Effort level now works on Gemini 4.** On a Gemini API key, Gemini 4 Hydrogen, Argon and Carbon ignored the Effort you picked and always ran at their own default. Your level is now sent, and later Gemini generations are recognised on their own.
- **The Usage page prices the new Gemini models correctly.** Gemini 4 used the old Gemini price and showed several times cheaper than it is, while Gemini 3.5 Flash-Lite was priced as Pro. Each model now has its own price.
### Improved
- **The core rules NAOSO sends to the model are now written in English, one copy for every language.** This covers the rules of each chat channel, token-saving mode, the NAOSO Core role, and the agent and skill paths. About a quarter of the instructions used to be Vietnamese and pulled replies into Vietnamese; NAOSO now keeps to the language you write in. Chatting in Vietnamese works as before, with Vietnamese replies.
- **The instructions take fewer tokens**, so every chat turn is a little lighter.

## [1.44.0] - 2026-11-15
### Fixed
- **A loop with its own task now finishes the whole task in one round instead of stopping after the first step.** The old instruction "carry out 1 concrete step" made multi-step loops (for example posting to every channel) do only the first step and report done. Each round now runs every step the task lists; a step that fails is noted and the next one still runs.

## [1.43.0] - 2026-11-15
### Fixed
- **NAOSO no longer answers in Vietnamese while you chat in English.** The language rule is now written in English, says a language you stated wins, and that the Vietnamese around it is no hint.
- **Background work (Kanban, reminders, loops) no longer always reports in Vietnamese.** It follows the task's own language.
- **Replies in Japanese, Korean, Chinese and Thai are read aloud by a native voice**, and an English message with an attached file is no longer read as Vietnamese.
### Improved
- **NAOSO replies in the language you write in, any language, like Claude or ChatGPT.** The language box in Settings now only changes the interface, and chatbots always answer customers in the customer's language. To always get one language, tell NAOSO once; a reply language pinned before becomes a sentence in your profile, so it is not lost.

## [1.42.0] - 2026-11-15
### Added
- **ChatGPT and Claude can set the model and effort inside the command they send through NAOSO Gate.** Tell ChatGPT "have NAOSO do this on Opus at high effort": the model is pinned on that chat as if you picked it in the model bar (the chip shows it, change it back any time), and the effort counts for that one message only, nothing in your settings changes. A new `naota_chat_models` tool lets the outside AI see which models NAOSO has.
- **When work ChatGPT sent finishes after it stopped waiting, the NAOSO bell rings your phone**, with the answer and the sentence to send ChatGPT ("check NAOSO results"). ChatGPT and Claude do not let outside servers wake a chat yet, so this is the shortest path: one message, and the new `naota_chat_updates` tool hands over every unread result, even in a new ChatGPT chat.
- **Add GitHub repositories to a Project.** Open the project panel, Documents tab, Add document, then GitHub repository. Every chat in the project gets the repository from its first message, each on its own branch.
- **Add repositories to an Assistant's documents.** Every private chat with that assistant gets them too, and NAOSO still commits, pushes and opens the PR as usual.
- **Pick repositories while creating a Team.** The documents part of the Create team box has an Attach a GitHub repository button, so the new team starts with its repositories.
### Fixed
- **Picking several photos at once in a team chat on iPhone now attaches and sends them.** Before, a multi-photo pick put nothing in the composer and only a single photo got through. Adding team documents and importing a team file share the fixed picker.
### Improved
- **ChatGPT waits longer for NAOSO within the same reply** (up to about 10 minutes) instead of giving up after half a minute, and knows how long NAOSO has been working.

## [1.41.0] - 2026-11-15
### Added
- **With Auto on, an assistant looks around with full access.** In its private chat, each time it wakes on its own it uses every connected tool (email, calendar, sales, web search...) and may take real actions within its role. Whatever it does is always reported to you.
- **Assistants set their own times to check back.** When something has a date (a race, a meeting, a deadline) the assistant sets a check-back, such as the morning or the evening before. At that time it wakes, checks the sources again, then decides whether to message you.
- **Suggestions and reminders, not notifications.** An assistant only messages you when something is new, timely and actionable: at most two short paragraphs, one concrete piece of advice, with real source links. Reminders go to the Reminders group, suggestions to the new "Assistant suggestions" group (it still reaches you by default; lower or turn it off on the Notifications page).
- **Ask for an improvement and it happens, with undo.** Say "improve yourself" or "rework this skill": the assistant changes its own role, instructions, skills and model, other assistants, skills, workflows, loops and memory. Every change gets an id and a backup; "undo #12" puts it back.
- **NAOSO can change its own source code.** With GitHub connected to the NAOSO source repo (`vuongtex/naota`), the assistant attaches the repo to the chat and works on its own branch; NAOSO checks, opens a PR and merges on green CI.
- **It updates itself to the release.** Say "update now": NAOSO waits for the chat turn to end, runs exactly what the Update button runs, and rolls back if the new version breaks.
### Fixed
- **Files the team writes open with a click.** A file link in a team chat used to do nothing visible. The file now opens right in the team's chat column; press X to get back to the conversation, with anything you were typing still there.
- **Pages with no room for the editor open the file in a popup**, such as a file link on the Tasks page, so no click on a file link goes nowhere any more.
### Improved
- **Turning Auto on asks once** and says plainly that it gives full access. The old line "Auto is not Full access" now matches how Auto works.
- **Only you can order it.** Auto's own wake-ups and customer-facing bots may only suggest. Old prompt lines that contradicted this now match.

## [1.40.0] - 2026-11-15
### Added
- **Links that open a dashboard page directly.** A link like `#p=tasks` (or another page name) opens that page, even in a NAOSO tab that is already open.
- **Cancel background jobs right in chat.** Ask NAOSO to cancel a job and it leaves the queue, a running job stops at once, and the reason goes into the job's log. When sending a job back to be redone, an extra note on how to fix it now reaches the redo.
- **Connecting a Facebook Page has a "Read post insights" tick.** This optional tick asks for reach and saves of posts. The Messenger checklist shows whether the Page has that permission.
### Fixed
- **Background commands NAOSO starts in an API-key chat report when they finish.** They used to stay "running" until the server restarted.
- **A chat pinned to a model keeps that model.** While the pinned model is out of quota or signed out, turns run on the main model for the moment, then go back to the pinned model once it works again.
- **File links with line numbers (like `agents/x.md#L66-L75`) open the file.** Answers no longer get a false "file not found in the brain" warning.
- **Messenger conversations show the customer's name instead of a bare ID.** When Meta refuses the profile, NAOSO takes the name from the Page conversation, and tries again after 10 minutes if it could not get it.
- **Hanging up while NAOSO is still working on something asked for in the call no longer drops it.** NAOSO finishes and posts the result to the call's chat, with a notification.
- **The Automatic call path no longer switches to ChatGPT Live just because the machine has a Codex sign-in.** ChatGPT Live is picked only when ChatGPT is the main model or connected on the Models page.
### Improved
- **System lines NAOSO adds under answers no longer hardcode a Vietnamese first-person pronoun.** Background job tracking, empty-promise and memory notes and missing-file links are written without a pronoun, so they match the chosen form of address.

## [1.39.0] - 2026-11-15
### Added
- **A "Keep me signed in on this device" box on the sign-in screen.** Ticked, as before, the device stays signed in for 30 days. Untick it on someone else's device: closing the browser signs you out, and NAOSO also signs you out after 4 hours unused or 24 hours at most.
- The Security page marks devices signed in without being remembered.
- **Tap a quote to scroll back to the original sentence.** Quote a sentence from a long answer to ask more, then later tap that quote in your message: the chat scrolls up to that exact sentence and highlights it for a few seconds.
- When the original sits in older messages not loaded yet, NAOSO loads them to find it. Works in the main chat and on the Teams page.
### Fixed
- **The model picker opens right above the model chip.** A tall composer (a file attached, a few lines typed) used to push it far above the chip, and a long list lost its first rows off the top. The model list, Effort, plan usage and the "+" menu now open just above the row of chips and always stay on screen.
- **The Team chat's "+" menu does the same**, along with the folder and GitHub panels it opens.
- **"Push again" and the warning mark on the GitHub card no longer stay stuck.** A job that had stored a branch name already taken on GitHub (from before the previous fix) kept pushing to that same name, so every retry said "has commits this machine lacks". Now, while nothing has been pushed yet, NAOSO picks a free branch name again (or follows the branch checked out on this machine), pushes, opens the PR, and the warning clears.
- **The second GitHub job in a chat no longer gets stuck at the push.** The PR title and branch name now come from the request itself, skipping the dashboard's bracketed context lines, so every job gets its own name. When the name is already used on this machine or on GitHub, NAOSO adds -2, -3 and pushes, instead of stopping with "has commits this machine lacks, NAOSO does not overwrite them".
- **The Google Workspace connection does real work on Forms, Drive and Sheets.** The card only turned on a reduced tool set, so NAOSO could not edit Form questions, read responses, browse a Drive folder, rename or copy a file, add a tab or append rows to Sheets. All of that works now, with no new Google sign-in.
- Connections made earlier move to the full tool set after the update.
- **Editing the compose in hPanel and pressing Deploy works again.** Version 1.37.0 made the Hostinger file 33,167 characters, over hPanel's 32,768 limit. It is now under 30,000 characters, and the update guard runs exactly as before.
- Opening NAOSO for the first time in a new browser no longer shows a wrong red "Your sign-in has expired" line.
- **Read-only reminders can see My Tasks.** A reminder that checks progress used to say it could not check; it now reads the list, while adding, editing, deleting and ticking still need write access.
### Security
- **Sharing a file or calendar with someone needs Full access.** So do deleting a whole tab, task list or contact group, creating Gmail filters and publishing Apps Script. At Read only, NAOSO cannot copy a Drive file or append rows to Sheets.

## [1.38.0] - 2026-11-14
### Added
- **Zalo messages can quote the message they answer.** When you ask NAOSO to reply to one specific message, the message goes out with the quoted original above it, like tapping "Reply" in Zalo. Only text messages can be quoted. The Zalo connection moves to naota-zalo 1.11.0 on its next start.

## [1.37.0] - 2026-11-13
### Added
- **New Claude models show up in the model picker on their own.** NAOSO also reads the model catalog Claude Code downloads from Anthropic, so a model released after the installed CLI was built appears right away instead of waiting for a NAOSO release to add its name.
- **A whole folder can be a document.** The search box under Add file for a project, a partner, a chat and a team (the create box and the Info tab) now lists folders whose name matches, with their own folder icon. Press Add to attach the whole folder instead of picking files one by one.
- **NAOSO knows what the folder holds.** An unpinned folder gives NAOSO its path, and it opens the files inside when it needs them. A pinned folder has its file list loaded into every turn. A folder added to a team is pinned at once.
- **Safer rows for folders.** A folder row has no delete-from-brain button, only remove from the list. Tapping the folder's name opens it on the Files page.
- **Projects learn their own context.** While working in a project, NAOSO notes what is durable and specific to it (facts, settled decisions, terms) and uses it in every later chat of the project. Read, edit and delete them in the new "Learned" tab. The Instructions box stays yours: NAOSO changes it only when you say so.
- **Dropping a document into the chat is enough.** A file or link for long-term use is attached to the project by NAOSO with one line saying what it holds, so it opens the right document without pinning the whole file.
- **Partners and teams get document descriptions too.** In a private chat, a partner attaches and describes its own documents; a team's documents carry a line every member reads.
### Fixed
- **Attaching a private repo to a chat no longer fails once its main branch has new files.** A private repo used to attach only the first time; as soon as the main branch gained or changed a file, a new chat stopped with `could not fetch ... from promisor remote`.
- **Changing a chat's base branch works on private repos too.** The same fault broke Change branch and the fresh branch NAOSO starts after a merge; both are fixed.
- **A conflicting PR on a private repo is merged back by NAOSO again.** The conflict fix round used to stop at downloading the main branch, because the AI's shell has no access to GitHub. NAOSO now downloads the main branch first, and the AI only merges and resolves the conflict.
- **If GitHub is unreachable at that moment, NAOSO waits and tries again.** A fix round is no longer spent on a merge that cannot work; the repo card says why it is waiting.
- **The automated tests pass again.** Two GitHub updates landed at the same moment and made one test fail for the wrong reason; that test is rewritten. Nothing changes in how NAOSO runs.
- **The conflict fix round works on a machine where git has no name and email.** On a fresh server or in Docker, the AI's merge command stopped at once with `empty ident name`. Each repo attached to a chat now has an identity of its own, the GitHub account you connected.
- **Commits the AI makes itself in that repo now carry the same author as NAOSO's commits.** A name and email you set for the repo yourself are kept.
- **No more slowing down over a long session.** Every visit to the Chat page left the whole previous page in memory, so the more you switched pages the heavier it got. The old page is now released.
- **The Graph screen no longer stutters.** The graph remembers where its dots came to rest, so the next opening shows at once instead of working it all out again (a brain of 2,600 notes: the longest freeze went from over 1 second to about 0.2). A dot you pointed at also no longer stays lit and keeps the graph drawing after the pointer has left.
- **The Windows installer is no longer replaced for no reason.** `Naota-Setup.exe` is not code-signed yet, so browsers and antivirus engines know it by its file hash alone. Any change to an install script (even the Linux one) used to replace the file, and each new file made Edge say "isn't commonly downloaded" from scratch. The file now changes only when the installer itself does.
- **The quick start explains what to do when the download is blocked.** It adds the **Keep anyway** step for when Edge or Chrome will not save the file, and a one-line install without the .exe for PCs where an antivirus or Smart App Control blocks it.
- **Heavy Team use no longer drops the connection to the server.** The more turns a team had run, the longer NAOSO took to add up its usage every time the team was opened: a team of a few thousand turns took a minute, the page gave up after 30 seconds and asked again, and the whole server stalled. It is now about 100 times faster and never runs twice at once.
- **A model call no longer makes the server pause.** The usage ledger kept one line for every Team model call for 30 days and was rewritten in full after each call, so the file grew to tens of megabytes and ordinary chat slowed down too. NAOSO cleans the file when it starts; your usage figures stay the same.
- **The Tasks page no longer hitches every so often while you look at it.** Every 30 seconds (5 while a task was running) it redrew the whole list even when nothing was new, freezing the screen for a beat and dropping the row under the pointer. Now nothing is redrawn when nothing changed.
- **NAOSO no longer freezes when the server's disk answers slowly.** On a VPS, every few seconds of slow disk froze all pages, bots and connections together, and the server could be reported as down. It was worst right after an update. The work that runs all the time (the sign-in check, the MCP hub, bots, shared links) no longer waits for the disk.
- **After a Docker update, MCP sources no longer download and install themselves again.** What they installed is kept on the data volume, so the server is not flooded while it starts. The update to this version still reinstalls them one last time.
- **At start-up, NAOSO opens MCP sources a few at a time** instead of all at once, so a small server is not overloaded.
- **A group no longer shows one person's profile.** The note box of a Zalo group used to show the profile of whoever wrote first in it, as if the whole group were one customer. A group now has its own note, and editing it touches nobody's profile.
- **Facebook, Instagram and Threads comments get no profile.** A commenter is not messaging the shop, so the AI no longer writes a profile from comment threads, and a public reply no longer carries a profile learned in a private chat.
- **The OpenAI Compatible and Claude Compatible cards no longer say "Could not load the model list" by mistake.** NAOSO reads the model list of more kinds of gateways, and a Base URL typed without `/v1` finds the right address on its own. A machine upgraded from an older version gets its models back too.
- **A model name you typed always stays in the picker**, even when the gateway has its own list or stops listing for a while.
- **When there really is no list, the picker says why** (wrong address, refused key, a gateway that lists nothing) with a link to the Models page to fix it. After the fix the list shows on the next open, with no wait of several minutes.
- **A key you just connected no longer disappears** when NAOSO happened to be loading another card's model list at that moment.
- **Stopping a dictation answers at once.** The bar switches to "rewriting" the moment stop is pressed, and the recording goes to be heard right away instead of waiting for the browser to close the mic.
- **The rewrite step is much faster.** The word fix that runs first could take several seconds and now takes a few hundredths of one. The quick model no longer spends its whole turn thinking and returns nothing, and on a subscription the main model thinks at its lowest level for this job.
- **Long dictations no longer lose words.** Text over about 2,000 characters used to come back cut after the rewrite; every word is kept now.
- **Fewer everyday words turned into names.** Common Vietnamese word pairs that merely sound like "NAOSO" or "Canva" are no longer replaced by those names.
- **A suggestion you took no longer vanishes when you delete part of it.** Pressing Tab to take the whole sentence (or taking it word by word to the end) and then deleting a few letters used to lose the suggestion. Now the rest shows in grey again as far as you delete. Empty the box and the whole suggestion is back. It only goes away when you send.
- **The > after a suggestion shows on a computer too.** It used to show on phones only. On a computer, click the **>** right after the last word to take the sentence.
- **NAOSO no longer vanishes (404) after an update.** On a VPS with a slow disk, Watchtower ran out of time while deleting the old container and gave up without creating the new one, so NAOSO was gone from Docker until a Redeploy.
- New `naota-guard` container: when NAOSO has been gone or stopped halfway for 2 minutes, it creates it again (on the new version) or starts it again. A NAOSO you stop yourself is left alone.
- An update from the button now gets 30 minutes instead of 10. Redeploy once to get the new compose file.
### Improved
- **NAOSO opens much faster.** The "Starting NAOSO…" screen used to stay for a full 4 seconds on any machine with more than one page of chats, although the data was there after about 1 second. Now the app shows as soon as the data arrives. The brain graph is also no longer built in the background when you open straight into Chat or Partners.
- **Left alone, NAOSO costs almost nothing.** The mascot's ring, the starfield and the graph no longer make the browser work 60 times a second when nothing changes, so scrolling and typing are smoother and the device runs cooler.
- **The Tasks page opens much more smoothly.** It used to draw the whole list twice on every opening and build both the wide and the phone layout. Now it draws once, and only the layout on screen. With 170 tasks on a slow machine: the freeze went from 0.45 seconds to about 0.1, and is all but gone on a phone.
- **The Partners page opens faster.** The list of assistants used to be drawn five times on each opening, now once, so hovering and scrolling no longer stutter right after the page appears.
- **Typing in the task search no longer lags.** The list follows a short moment after you stop typing instead of being redrawn after every letter.
- **The suggestion no longer vanishes at the first key you type.** Type along the suggestion and the rest stays in grey right after your text, even without accents or halfway through a word. Press **Tab** to take the rest, or **Right Arrow** to take one word. On a phone the Tab button is gone from the button row: a small **>** stands right after the last word of the suggestion, and a tap on it takes the suggestion.
- **Type something else and NAOSO finishes the sentence.** Pause for a moment and NAOSO writes the rest of what you are typing, following your new direction, like the predictive text on an iPhone. With an API key on the machine (Groq, OpenAI...) it is almost instant. On a subscription plan alone it takes a few seconds and runs at most 5 times per turn, so it does not eat the allowance.
- **A long suggestion shows in full.** The chat box grows to show the whole sentence, so a phone no longer cuts it mid line. Works in the main chat and on the Teams page.
- **Approve many waiting groups for a bot in one press.** In the bot's Status panel every waiting group or person is a tick box, with **Select all** and one shared **Allow** / **Ignore** bar. Nine waiting groups used to mean opening the panel and pressing nine times.
- **The panel no longer closes after each press.** After a batch it stays open with the rows still waiting. The button carries the number of ticked rows, for example "Allow (9)".
- **Easier to read on a phone.** Larger group names, the whole row is tappable, and the buttons stay within reach however long the list is.
- **No more "Tab" chip in the button row under the chat box.** The **>** does that job, so the row keeps only its own buttons (attach, model, effort, mic, send). The Tab key still takes the suggestion.
- **Files, folders and links share one "Documents" tab.** Icons tell them apart and Add document can paste a link too, so the drawer is one tab shorter.
### Security
- **Hooks and git config inside a repo can no longer read the GitHub token.** A hook sitting in the clone (installed husky-style by `npm install`, or written by the model) used to run while NAOSO fetched or pushed, and could see the token. NAOSO's git calls that carry the token now ignore every hook of the repo.
- **The token only goes to the repo on GitHub.** If the clone's git config was changed to steer the connection elsewhere (a different `origin`, `insteadOf`, a proxy), NAOSO stops and names the setting to remove instead of sending the token.
- **Worth knowing:** a repo's `pre-push` hook no longer runs when NAOSO pushes (NAOSO's own checks and CI run as before). Repos using Git LFS: new LFS files made in a chat are not uploaded by the push yet.

## [1.36.0] - 2026-11-13
### Added
- **An agent set to ChatGPT now really runs on ChatGPT in restricted background workflows.** Those steps always ran on Claude Code, whatever you picked. The step can call only its own tool list, at the job's permission level, with no shell, web or sub-agents.
- Without Codex installed the step still runs on Claude Code as before, with no error.
- **Create a team with its documents from the start.** The Create team box has a new "Add documents for the team (files, links)" block: find a file already in the brain by name, upload one from the device, or paste a link. Team members can read them from the first message.
- **No need to upload a file the brain already has.** The Info tab of each team has a box that searches the brain, and Add is one press. The file stays where it is, no copy is made.
- **One team can run several jobs at once.** A team used to run one job at a time, so one assistant's job waited for another assistant's job to end. Now up to 3 jobs run side by side when they belong to different assistants.
- **Jobs of the same assistant still run one after the other**, in the order of the queue. So do the jobs the coordinator plans.
- **To make a job wait for an earlier result, say so in the request.** A job with words such as "after ... is done", "one after another" or "in sequence" waits for every job before it, and no later job starts ahead of it.
- **A new team runs a job to its end.** Teams created from this version on have no cap on the replies and steps of one job, so a job no longer stops halfway to wait for "Give more turns". In exchange a hard job can use more tokens. The team's daily reply cap stays, and a job still stops by itself at two identical results.
- Teams created before keep their limits. To change them, open Advanced, Team limits, and tick "Unlimited" or type a number.
### Fixed
- **ChatGPT image generation no longer says "no account" while every account rests after a chat limit.** NAOSO still tries the first switched-on account, as it did before account rotation. Switched-off accounts stay unused.
- **Opening a team with hours of chat no longer slows the whole app.** Until now, opening a team on a wide screen also opened its Info tab, and the server read every message of the team again to look for files and links. The longer the team, the slower, and meanwhile loading messages, switching teams and sending all had to wait. The server now keeps the result and reads only new messages. Measured on a team with 3,000 messages: from 1.5 seconds per open to 0.003 seconds.
- The Documents list of a long conversation is faster too, since it reads the same way.
- **A new Claude Code chat no longer rewrites the whole prompt cache at token-saving levels.** A clock that changed every minute, and the memories picked for each question, sat inside the cached part of the prompt, so every new chat rewrote about 25 thousand tokens. They now travel with the first message of the chat, and the prompt stays the same between chats.
- **Rules written on the Profile page now reach the model at token-saving levels too.** At the saving levels (the default one included) the profile was dropped together with the memory index, so a form of address or a layout preference set once for every brain only worked with saving switched off.
- **The Messenger check now detects a webhook that cannot be reached.** Every line used to say fine while the HTTPS address was dead, so the bot stayed silent with no visible reason.
- **When the quick tunnel gets a new address, automatic repair points the webhook at the running one**, keeps the receiver path, and saves it only after Meta verifies it.
- **The usage ring stops being red as soon as the plan works again.** Before, after you reset the plan on the provider's site the ring stayed red at 100% and NAOSO's own work stayed paused until the old reset time.
- **A reset time that includes the year is read.** A notice like "try again at Nov 13th, 2026 3:32 PM" used to count as "no reset time given"; the real time now shows.
- **Background work refused for quota turns the usage ring red too.** Only chat turns recorded it before, so background work could use up the plan while the ring stayed green.
- **The "SDK engine: ProcessError... Check stderr output for details" error now gives the reason.** When Claude Code exits before answering, the chat shows what it printed instead of a line nobody can act on.
- **Three common cases come with the fix:** NAOSO running as root, a broken data source (MCP) configuration, and an outdated Claude Code on the machine.
- **Background fallback runs the model you picked on the card.** That choice was ignored before: when the background model ran out and the work moved to Claude Code, it ran the CLI's own default model, usually the one that uses the plan up fastest. A card with no model picked runs as before.
- **When ChatGPT (or Claude, Grok) loses its sign-in, NAOSO moves to another connected model by itself.** Before, only running out of quota moved a turn on; a lost sign-in failed every turn until you signed in again.
- **Customer bots and assistants with their own model are covered too.** A bot or an assistant set to ChatGPT answers on the main model while ChatGPT is signed out, so customers no longer hit failed turns.
- **You are told clearly.** The chat shows "Using ... because ChatGPT lost its sign-in", the model picker tags the card "Signed out", and the bell gets one reminder to sign in again on the Models page. After signing in, the old model is used again at once.
- **Rules on the Profile page now apply to shortcut answers too.** One gap was left: a greeting or a thank-you (at every level) and a simple question at the Max saving level were still answered without it, so NAOSO could get your form of address wrong on the very first hello.
- Answers written from data NAOSO has just read (on API-key brains) follow the profile as well.
- An empty profile changes nothing. The longest profile (4,000 characters) adds about 1,400 tokens to a shortcut turn.
- **The Reply judge item is always in the "..." menu of a bot card.** It used to appear only for a bot in Auto-judge mode, so many people could not find it.
- **For a bot not in Auto-judge mode the panel says the judge is idle**, with an Edit button to turn it on, instead of an empty list.
### Improved
- **The "Starting NAOSO…" screen hands over to the app sooner.** Once the first page has its data the screen goes almost at once.
- **A machine that loads data slowly is no longer covered for up to 12 seconds.** When the first page is open but a list is still loading, the app shows after 4 seconds and the unfinished part keeps its own "Loading" line, as on every other page.
- **Finding a file by name hits more often.** Several words such as "bang gia" now find `bang-gia-dich-vu.md`: the name only has to hold all the words, whatever the dashes or the order. This applies to every search of files by name, including the Documents drawer of a chat.
- **The job strip on top of the chat shows every running job**, not only one.
- To go back to one job at a time, set the environment variable `NAOTA_TEAM_JOBS=1`.
- **The Team settings tab is simpler.** What is in view is only what you decide for a team: its members, its goal, how far the coordinator decides alone, whether outside actions need approval, its name and status.
- **Acceptance and the usage figures moved into Advanced**, next to the limit numbers and the detailed rights. Nothing was removed: open Advanced and it is all there as before.
- **The team's goal now sits right under the member list.**
### Security
- **Facebook and Meta Ads tools no longer hand access tokens to the model.** Facebook's "next page" links and error messages carry the access token; NAOSO now strips it before the result reaches the model. Posts, comments and paging cursors are unchanged.

## [1.35.0] - 2026-11-13
### Added
- **Chat boxes continue a numbered list.** Under a line like `1. ...`, a new line starts with `2. `, as in Claude. A new line is Enter on a phone and Shift+Enter on a computer (Enter on a computer still sends). Works in the main chat, Teams, Conversations and the chatbot trial box.
- A new line on an item that is still empty removes the number and ends the list. A line added in the middle moves the numbers below it up.
- **Pin a folder to the top of the Vault tree.** Press the three-dot button of a folder and choose "Pin to top". A folder deep inside the brain can be pinned too, so you no longer unfold every level to reach it.
- **Folders that are open by default.** The same menu has "Open by default": that folder is already unfolded every time NAOSO opens, for example the wiki folder.
- **Saved per brain, on the server.** The phone and the computer show the same tree, and it works on a VPS. Renaming a folder in NAOSO keeps its pin.
- **The official Zalo bot receives files.** When Zalo passes a file to the bot, NAOSO downloads it and reads PDF, Word, Excel and plain-text files, so a question sent with it is answered from the file.
- **No more silence.** Zalo has no file message type for bots yet, so when Zalo includes no content the bot says plainly that it did not arrive and asks for a screenshot or pasted text. Before, the bot stayed silent.
- **Chatbots now answer on WeChat.** Chatbot, Add channel has a new **WeChat** entry: a dedicated bot answers the followers of your WeChat Official Account, every chat lands in the shared Inbox and you can take over as on the other channels.
- **Short setup.** The form shows the webhook address and the Token to paste into WeChat; on the NAOSO side you paste only the AppID and AppSecret. Check tells you right away which IP to add to the whitelist.
- **Good to know:** WeChat lets only a verified account (or the sandbox test account) reply through the API, only within 48 hours of the follower's last message, with text and images. Step-by-step guide in doc 36.
- **Customer profile.** After a private chat has been quiet for about 15 minutes, the background model writes down what is worth remembering about the customer: name, how to address them, contact details, what they are interested in, what was agreed, what is still open. The bot then reads this profile along with the last 30 messages, so it does not ask again, even when the customer comes back months later.
- **The note about the customer becomes the Customer profile section** of the Info panel on the Conversations page, up to 4,000 characters. You can still edit, add to or empty it, and what you write is kept at the next update.
### Fixed
- **NAOSO Store shows "Bundle" packs.** A pack made of several kinds, such as Customer management (CRM), sat under no tab, so it could not be found or installed from the Store page. There is now a "Bundle" tab at the end of the tab row.
- **The Windows installer no longer freezes.** An error used to wait for Enter in a black window hidden behind the wizard, and one helper installer (winget, npm, Grok, Antigravity) that never ended hung everything. Each step now has a time limit, then Setup moves on.
- **Git, Python and Node download much faster** on PCs without winget.
- **Dictating in English no longer comes back translated into Vietnamese.** After you press stop, NAOSO asks a model to tidy the sentence, and the model sometimes returned a Vietnamese translation instead of the English you spoke (mostly on longer sentences, such as a second recording). A sentence now stays in the language it was spoken in. If the model still translates, NAOSO drops the translation and keeps the words as heard. This covers the mic in the main chat, Teams, Conversations and the note editor.
- **Bots no longer forget a customer after every update.** A bot kept the history of a private chat in temporary memory only, so a restart of NAOSO made it meet a returning customer as a stranger. It now reads the chat back from the inbox, including what you answered by hand.
- **MCP servers with OAuth metadata on another host sign in (impact.com).** The card used to say the server declares no standard MCP OAuth. NAOSO now reads that metadata when it is on public https, returned by the MCP URL that was entered, and names that URL.
- **Opt out of the standalone 07:30 My Tasks agenda per brain.** Set `agenda_enabled: false` in the brain's `Naota/my-tasks.json`. Timed tasks, appointment reminders and habit nudges remain active; all other brains retain the previous default.
- **Zalo group @mentions keep targeting the bot after a NAOSO restart.** Retain an account ID verified from its own outgoing group messages, restore it after restart, and fail closed on conflicting identities.
- **ChatGPT image generation can use another signed-in account after quota exhaustion.** On a confirmed quota error, NAOSO retries on the next enabled account in Models order. Other errors do not trigger a retry, and disabled accounts remain unused.
### Improved
- **Each row of the Vault tree now has a single three-dot button.** Create file, create folder, pin, download, rename and delete all sit in the menu it opens, so the buttons no longer hide the file name, above all on a phone.
- **No separate black window when installing on Windows.** The progress shows inside the Setup window: a "Step 2 of 5" line, a bar that keeps moving and a box listing what is being done.
- **Errors show inside Setup.** A failed step says what is missing and where the log is, and the last page no longer claims the install finished when it did not.
- **Bots look back over the last 30 messages of a private chat instead of 20.** On every bot channel (Zalo Bot, personal Zalo, Telegram, Messenger...). In a chat with very long messages the bot drops the oldest ones. Groups still see the 30 messages before the one being asked.
- **Only private chats the bot has answered in get a profile.** Groups do not, nor do chats with friends and family on a personal Zalo account. NAOSO writes at most 5 profiles every 5 minutes, so it does not burn through your plan in one go.
### Security
- **The owner's bot fetches nothing from strangers.** Photos, voice messages and files are downloaded only for a chat that has been allowed.
- **Forged WeChat messages stop at the door.** NAOSO checks the signature of every message, refuses a request more than 15 minutes old, and an account in Safe mode accepts encrypted messages only.
- **Read-only connections stop asking for `mcp:write` style scopes.** On a discovered sign-in where the server offers a read scope (for example `mcp:read`), a connection set to read-only leaves out scopes whose name ends in `write`. The hub's tool-name check stays the main guard. Raising the level later needs a new sign-in.

## [1.33.0] - 2026-11-11
### Improved
- **A tidier composer on a phone.** The plan usage ring, the model name and the effort level are now one pill (for example "Opus 5.5 Medium"), and the model name is no longer cut down to "Op...".
- **Tapping the pill opens one sheet from the bottom** with all three: plan usage (one line per window), the effort slider with Fast mode, and the model list with its search box. Picking a model closes the sheet; so do X, the dimmed area and pulling it down.
- A computer keeps its three buttons and three small popovers as before.
- **Phone: the model picker moved into the input card, right next to the effort picker**, just like on a computer. Tapping it opens the model list right above the card, never wider than the screen.
- **A cleaner top bar:** only the menu button, the notification bell and the + for a new conversation remain.

## [1.32.0] - 2026-11-11
### Added
- **A "Same assistants, confirm all" button per pack** on the Collaborators page. When NAOSO still has to ask about several assistants of one pack, one click answers for all of them.
- **Click a file NAOSO made outside the brain to open it.** For example, a deck in ~/Documents. The chat used to show the file name as plain text. Now the full path is a link that opens the file in its default app on the computer, like a double click in Finder.
- The link appears only when you use NAOSO on the computer that runs it. On a VPS, through a domain or in Docker, the path stays plain text you can copy, as before. Links only open files inside the home folder. Programs and scripts never run; NAOSO only shows the folder that holds them.
### Fixed
- **Reinstalling a Store pack no longer asks to confirm Auto for each assistant.** Uninstall a pack and install it again and NAOSO takes its assistants back as the same ones: Auto switch, goals and conversations stay. A file you wrote yourself under an old assistant's name is still asked about, as before.
- **An assistant with Auto off and no open goal no longer shows "Needs confirmation"** when its file goes missing and comes back.
### Improved
- **Welcome screen: the password is typed twice.** When the two boxes differ NAOSO says so at once and takes you to the box to fix, before any account is created. One mistyped character no longer locks you out of a fresh install.
- **An eye button shows the password.** One tap shows both boxes so they are easy to compare, another tap hides them again.

## [1.31.0] - 2026-11-11
### Added
- **The inbox says when a bot reply did not reach the customer on personal Zalo.** A reply used to show in the inbox as sent as soon as the bot had written it, even when Zalo refused it or the send timed out. A reply that went out now shows nothing extra. One that was not sent, one whose outcome is unclear, or one dropped because the customer wrote again gets a small line under it, with the reason. A reply stuck on sending for more than 5 minutes turns into outcome unclear.
- **Large tool results no longer lose their middle.** NAOSO stores the full copy, hands the model a compact view with a reference, and the model reads back exactly what it needs. Reports stop missing orders and cost fewer tokens on every brain.
- **Computed by code, not by eye.** The `naota_query` tool pages through a source by itself, then sums, counts and ranks with read-only SQL. A large or a small model gets the same number.
- **A scout on the background model.** A read across several sources can go to the background model (`naota_scout`); only its findings return to the chat. A scout reads, it never sends or creates.
- **Recurring jobs remember how to get their numbers.** After the same run on two different days, NAOSO fetches the data itself next time. When the dates are not certain, the job runs as before.
### Fixed
- **A connector that cannot start is no longer reported as "sign-in expired".** NAOSO recognised a sign-in error by looking for 401 in the error text, so when the install path happened to contain 401, a "file not found" error was shown as a prompt to Reconnect. 401 (and 502, 503, 504) now count only when they stand alone as a status code.
- **Uninstalling a Store pack now says which brain its items are in.** A pack's assistants and skills go into the brain that was open at install time. Uninstalling from another brain removed them there, and the confirmation did not say which brain that was.
- The pack's card also says when its items are in a brain other than the one open, instead of a bare "Installed".
### Improved
- **Tool search answers are smaller**, and Suggestions on the Usage page says how much of the tool results stayed out of the conversation.

## [1.30.0] - 2026-11-11
### Added
- **Each brain pins the tools it uses most.** When a brain has many sources connected, a tool must be searched for before it is called, one extra round each time. NAOSO now counts which tools each brain calls most and pins a few of them (up to 4 by default; NAOSO Core widens that up to 8 when needed): a pinned tool is called directly. Background work such as loops gains the most, because it had to search again on every run. Nothing to set up, and a notice in the bell tells you when tools are pinned.
- **See and switch it off by talking.** Ask NAOSO "which tools are pinned" for the list with how many calls went direct and how many still needed a search. Say "stop pinning tools" to turn it off.
- **The background model has an Automatic mode, and it is the default.** Background work used to run on the provider's default model, which on a plan is usually the strongest and costliest. NAOSO now uses MAIN's provider and picks two models from that provider's own list: a light one for the work NAOSO starts itself (self-learning, next-message suggestions, judging), a middle one for the jobs you hand over (reminders, loops, Kanban). The Models page names both. NAOSO picks again only when that provider's model list changes, and leaves a notice in the bell each time.
- **Each background job finds the model that is just enough for it.** The two models above are only where a job starts. Every reminder, loop, kind of Kanban job and self-learning has its own rung: a failure caused by a model that was too weak climbs one rung for the next run, several good runs in a row try one rung lower, and a failed try goes back up. A spent quota, a lost sign-in or a dropped connection does not change the model. Each change leaves a notice in the bell with its reason.
- **Adjust background work by talking; there is no setting.** Say "save tokens for me", "the report job must be reliable", "this morning's report was wrong" or "which model is background work running on": NAOSO records what you want for everything or for one job, adjusts, and undoes a model change when you ask.
- **A model you choose yourself is never changed.** Press Change model in the Background model block and choose one: it stays. To go back, choose "Automatic (recommended)" at the top of the list. On existing installs, a background model still on its starting setup moves to Automatic; one you had changed stays as it is.
- **NAOSO's own work waits when the plan is nearly used up.** Once the plan's 5-hour window is 80% used, self-learning and next-message suggestions wait for the reset, and what is left is kept for your chat.
- **NAOSO Core runs one improvement loop.** Any part of NAOSO that wants to tune itself registers a "knob" with NAOSO Core. The loop moves every knob the same way: one step at a time, inside its bounds, at most once a day, with its reason logged, a notice in the bell, and a way back by talking. The loop is plain code: it calls no model and does not touch a chat turn.
- **Self-learning tunes when a batch starts.** When most recent batches learned nothing (common when you ask one or two quick questions), NAOSO Core raises the number of turns a batch needs; when batches are useful again it lowers it. Turns below the bar stay queued and are learned with the next ones.
- **Tell NAOSO how to learn, by talking.** Say "do not turn each day's revenue into a memory" or "only remember settled decisions": NAOSO Core keeps it as a lesson and every learning batch reads it first. Review and revoke it like any assistant's lessons.
### Improved
- **The pinned list follows your habits.** A tool you stop using leaves the list and a newly frequent one joins. One brain's list changes at most once a day and has a size bound, so the prompt does not grow and the provider's cache is rarely refreshed.
- **What you tell NAOSO Core stands.** A value you set by talking, for any self-tuning knob, is not changed back by NAOSO Core for 30 days, restarts included.
- **Self-learning learns memories and wiki notes only by default.** Skill learning adds a second verify pass to every batch and switches on the background skill judging, the costliest part while you are not typing. Existing installs were switched off once too; turn the Skill switch on the Self-learning page back on if you need it.
- **Self-learning runs 15 minutes after the last event, once per conversation.** A batch used to fire every 3 chat turns, so a 12-turn chat opened four batches that each re-read much the same messages. NAOSO now waits until the brain has been quiet for 15 minutes (you asking again, a background job finishing or a customer talking to a chatbot all start the wait over) and learns in one batch, reading each message once. A day with no event learns nothing and costs nothing. "Remember this" is still learned after 30 seconds, and a brain that is never quiet (a chatbot with customers all day) still learns after 2 hours at most.
- **The daily ceilings of self-learning are gone.** 40 batches and 15 million tokens a day fit neither a heavy user nor a light one, and at the ceiling NAOSO still ran the batch and only kept its result from being written. The new rhythm already ties the number of batches to the number of conversations.
- **Next-message suggestions and other text-only turns are much lighter.** These turns (the suggestion after every chat turn, the reply judges, incident triage, habit lines) use no tool, yet still sent Claude Code's own rules and every tool description. The measurement already in the code for the same question: 27,665 tokens with them, 183 without. They are no longer sent.
- **A wrongly learned memory counts.** A memory NAOSO learned by itself that you ask it to forget counts as a learning mistake, so the next batch runs one model stronger. Forgetting a memory you wrote yourself changes nothing.
- **One place to look and to undo.** Ask NAOSO "what is background work and learning adjusting": one answer with the model of each background job, the knobs being tuned, the recent changes and the lessons about learning.

## [1.29.0] - 2026-11-11
### Improved
- **Personal Zalo: a message is read the moment it arrives, no more scan every 20 seconds.** NAOSO used to ask Zalo all day even when nothing came in, and a group message waited up to 20 seconds before a bot saw it. A message is now read when it arrives; on a day with no message nothing is read.
- With no message NAOSO runs no timer for Zalo at all. When the Zalo process stops, NAOSO restarts it at once and catches up. A machine still on the older Zalo version keeps the timer and loses nothing.

## [1.28.0] - 2026-11-11
### Added
- **A scheduled task now sends the pictures it just made.** A recurring report drawn as an image (ads, sales on a fixed template) used to reach Zalo Bot and Telegram as text only, while the picture stayed in the brain. Images named in the answer and created during that run now come with it, up to 4 per run.
- Zalo Bot only takes images, so PDFs and spreadsheets are unchanged. A picture that fails to send does not fail the reminder: the text still arrives.
### Fixed
- **A recreated assistant can confirm its Auto again.** The card said "Auto: Needs confirmation", but the right column had neither "Same assistant" nor "This is a new assistant", so Auto could never be turned back on. Both buttons now show right under the assistant's settings.
- **The Models page no longer slows the app down over time.** Every visit left a set of drag listeners behind that was never removed. One shared set remains.
- **Chatbots on a ChatGPT plan now move to the next account when one runs out.** A dedicated bot always called with account 1 and ignored the account order on the Models page, so it failed with a 429 while another account still had usage.
- A bot only switches accounts before it has said anything or called any tool, so customers never get a duplicate message.
- **Claude answers again on Windows machines that installed it with npm.** After an update every Claude chat turn failed with "Refusing to execute batch script ...claude.CMD". NAOSO now finds the real `claude.exe` next to that file (or the native install, or the one bundled with the SDK), so nothing needs reinstalling. Codex was not affected.
- **Codex runs at the chosen reasoning level right after NAOSO restarts.** Until someone opened the Models page, bots and background jobs on Codex fell back to Codex's own default (usually high) even when low or medium was set, which was slower and used more of the plan.
- **A scheduled Codex job is no longer dropped because the tool hub came up late.** A hub that took over 20 seconds used to cost the whole reminder or recurring run until its next slot. NAOSO now waits up to 45 seconds and tries once more after 30 seconds. The failure happens before the model is called, so the retry costs no turn and repeats no action.
- Restore Edit configuration for custom MCP connections signed in with OAuth. URL edits retain authentication and prevent forwarding OAuth credentials to another origin.
- **Claude Fable 5.2 is in the model picker.** The Claude model list used to come only from the installed Claude Code, so a machine whose Claude Code had not updated yet missed new models even after updating NAOSO. The list now also includes the models this NAOSO release knows, newest first.
- **Claude Haiku 5.5 joins the fallback list and the cost estimates are corrected** for Fable 5.2, Opus 5.5, Sonnet 5.5 and Haiku 5.5 on the Usage page.
- Lazy Hub tools accept JSON-encoded arguments so compatible gateways can preserve dynamic fields. Invalid arguments are rejected before dispatch, with existing permission checks preserved.
- **A group bot drops the wrong "missed" labels it learned earlier.** This version stopped new wrong labels, but the old ones stayed in the store and kept pushing the bot to talk. The first time the store opens after the update, NAOSO removes "missed" labels put on reactions, gives the affected groups their threshold back, and stops treating labels it inferred from an owner's message as something the owner taught.
- What the owner really taught (a thumb, telling the bot to stop, a lesson in chat) is kept.
- **A group bot no longer teaches itself to answer reactions.** An owner's heart on a customer's message, or two reactions in a row from one person, used to count as the bot having missed the earlier message, which made it talk more in exactly the groups where staying quiet was right.
- "up" inside an ordinary sentence and the Vietnamese for "ask again" inside a long instruction are no longer read as a customer asking again.
- A label the bot inferred from an owner's message no longer weighs as much as something the owner taught it directly.
- **Teams no longer stay stuck on an account that ran out.** With several accounts on a Claude Code, ChatGPT or Grok Build card, a team member's turn now runs on the account that still has quota, like chat and background work. Before, teams always ran on account 1, so once it hit its weekly limit the whole team answered "You've hit your weekly limit" while the other account still had quota.
- **A team turn that runs out of quota runs again on the next account.** When the account refuses before any tool call, NAOSO rests it and runs the turn again at once, and the reply says which account answered. A step that already called a tool is not run again, so nothing is sent or posted twice.
- **The out-of-quota sentence is no longer posted as a member's reply.** Claude Code sometimes prints it as a normal answer; teams now recognise it and treat it as an out-of-quota error.
- **Workflows rotate accounts too.** A workflow step on Claude Code or ChatGPT starts on the account that still has quota; when the account runs out before the step did anything, the step runs again on the next account and the run carries on. Before, the whole run stopped with "the plan is out of quota" while the other account still had quota.
- **The card on the Models page names the account in use.** Its first line shows the name, e-mail and plan of the account that is running. Before, it always showed account 1, so a card running on a Max account still read "Pro".
- **A workflow step now runs at its assistant's reasoning level.** The level set on an assistant only applied to its chat and team turns; a workflow step, including a Kanban job routed to a workflow, always ran at the model's default. A step whose assistant set no level runs as before.
### Improved
- **Long answers stream without stutter.** While text is arriving, NAOSO only redraws the block being written and leaves the finished ones alone. Measured with a 20,000 character answer on a slow phone: render time from 5.4 seconds down to 1 second, and no more freezes.
- **The home screen rests lighter.** The starfield behind the sphere draws less often when nobody is speaking and NAOSO is not thinking, and looks the same. A phone left open runs cooler and uses less battery.

## [1.27.0] - 2026-11-11
### Added
- **The Claude Agent SDK updates itself.** The "Update Claude Code automatically every day" switch on the Models page now also keeps the Claude Agent SDK package on the newest release of its series. NAOSO only takes a release at least three days old, checks it before keeping it and puts the old one back if the check fails. The new version is used from the next restart. The Docker build still gets it with each NAOSO image.
### Fixed
- **Connecting Google Ads no longer demands a developer token.** The box is optional now and the guide follows the Google Cloud path: enable the Google Ads API, apply for Explorer access inside the project, then create the OAuth client. New users are no longer stuck asking for a token Google no longer requires.
- **Chat images no longer turn blank after 30 days.** A sign-in used to expire exactly 30 days after login however often it was used; chat kept working while images and lists silently failed. A session in use now renews itself.
- **A sign-in that expires mid-use brings up the sign-in screen** instead of leaving the page quietly broken.
### Improved
- **Chat is lighter on the disk, and one broken connection no longer slows every turn.** Each chat turn forces far fewer disk syncs (most visible on a VPS). When a data source hangs twice in a row, NAOSO answers at once with the tools it has and retries in the background.
### Security
- **Google Ads label tools no longer run at Read only.** Google's newer MCP adds tools that create, edit and delete labels and upload a video to YouTube; the two label tools were wrongly classified as read. They now need Full access, creating assets needs Draft writes, and the connection card says what each level can change.
- **Tighter chat rendering, tool hub and background runs.** Text in a message can no longer slip code into the dashboard. The tool hub only answers the machine NAOSO runs on. A run at the Draft level only writes ordinary files inside the brain.
- **A customer chatbot below Full access can no longer queue work for the AI to run later.** It can still create a reminder that only says its text. Raise the bot to Full access if it should queue work itself.
- **A brain imported from a file always arrives at rest.** Loops, plugins and reminders are off however the file spells them, and engine settings that run commands are not imported. The PDF library moves to a patched release.

## [1.25.6] - 2026-11-10
### Fixed
- **The AI cost tile on the Office page now shows only money actually spent.** It used to add the API-equivalent price of turns run on a monthly plan (Claude Code, Grok), so a Pro or Max plan showed tens of dollars that were never charged. It now adds only what API keys are billed; plan turns are still counted, at $0.

## [1.25.5] - 2026-11-10
### Fixed
- **The logo no longer breaks when the server's network is shaky.** The browser used to keep the logo for 1 minute only, so a reload during a network drop showed a broken image on the start-up screen and the sidebar. The logo is now kept for a long time, and a new logo is picked up on its own.

## [1.25.4] - 2026-11-10
### Fixed
- **Opening or reloading the page is fast again, about 1 to 2 seconds.** The "Starting NAOSO..." screen used to stay a full 12 seconds every time, waiting on the "Loading more..." line at the end of the chat list, which never goes away. The start-up screen now skips that line.

## [1.25.3] - 2026-11-10
### Fixed
- **No more codes like `page.chat.label` or `app.pin_meta` in place of text.** Left menu tooltips, file tree buttons and the line under a pinned file in the chat box used to stay as codes when they were drawn before the text dictionary arrived. They now switch to real text as soon as it does.

## [1.25.2] - 2026-11-10
### Improved
- **The node and link counts move into the top-left corner of the brain map**, out of the top bar. The eye button hides them with the folder labels.
- **The brain picker shows the node and link counts on one line**, no longer split in two.

## [1.25.1] - 2026-11-10
### Improved
- Tidied sample data in the tests and the pronunciation dictionary.

## [1.25.0] - 2026-11-09
### Added
- **Every chat in the history column has a ⋯ button** instead of four separate icons. The menu: Pin to top, Move to project, Rename (in place), Share link, Export as .md, Mark as unread, Archive and Delete. Right-click, or a long press on a phone, opens it too.
- **Archive a chat:** it leaves the list but keeps every message; NAOSO still remembers it and search still finds it. "Archived" at the bottom of the column lists them, and a new message brings one back.
- **Choose which brain is the default.** Tap the star on a brain in the picker. The old default then becomes an ordinary brain and can be deleted (to the trash for 30 days).
- **Deleting a brain says first** how many loops and reminders stop with it and which bots answer from it.
- **Connecting GitHub checks for git and installs it when missing**, before the sign-in step. If it cannot, it shows the command to run by hand, Try again and Skip.
### Fixed
- **Notice times follow the timezone in Settings**, not the server clock (UTC on a VPS).
- **Workflow steps on a Claude agent get every NAOSO connection**, no more "missing tool" for Gmail, Sheets, Zalo or other MCPs.
- **Chatbot page, Conversations shows only the open brain's chats**, counts included.
- **git installed while NAOSO runs is found right away**, no restart needed.
- **The install button in the left menu foot no longer overflows** on touch tablets and laptops.
### Improved
- **Changing the password asks for the new one twice**, and saves only when they match.
- **The graph screen and MCP tool lists no longer freeze the app every few minutes.**
- **Delete asks inside the menu**, suggesting Archive if you only want it out of the way.
- **No more "Show more":** scrolling to the end loads the next page.
- **Tidier chat rows:** a pinned chat has a small pin before its title.

## [1.24.0] - 2026-11-09
### Improved
- **A tidier Account page.** The page header is gone, the Account and Security tabs sit right at the top.
- **CLI API tokens moved to the Integrations page** (Work group, formerly Webhooks), tab API token. Both are doors for another program to call NAOSO, so they now live together. Existing tokens keep working.

## [1.23.0] - 2026-11-09
### Added
- **File editors save by themselves, like Google Docs.** About a second after you stop typing the file is saved, and the Save button shows "Saving…" then "Saved". Closing, switching files, reloading or a stray Back swipe no longer loses typed text.
- **Text survives a lost connection.** Unsaved text is kept in the browser and restored the next time the file opens.
- **A dictation mic in the .md and .txt editors.** Press, speak, and the words land at the cursor, rewritten in context, like the mic in the chat box.
- **Export and upload a whole brain as one .zip file:** each row of the brain picker has an Export button. The file carries notes, images, agents, skills, workflows and memory, and leaves out tokens, keys, raw chats and git history. "Upload a brain (.zip)" always makes a new brain and never overwrites one. Plugins, loops and reminders that come with the file arrive switched off; turn them on where they live if you want them. There is no fixed size limit: the server takes what its free disk can hold, up to a million files. Packing and unpacking run in the background with progress, and the upload goes in 32MB pieces, so a large brain still gets through Cloudflare Tunnel.
- **Rename and delete right on each row of the brain picker**, with New brain, Upload a brain and Open an outside folder at the bottom. The four separate buttons beside the picker in the top bar moved into it.
### Fixed
- **Text blocks (such as an email draft's TEXT block) wrap** instead of running off to the right. While editing, a sideways touchpad swipe no longer sends the browser Back.
### Improved
- **Start-up screen:** opening NAOSO shows the logo and "Starting NAOSO…" until the first page has its data. Right after an update or a restart it also says the first open can take a little longer.
- **Every screen that waits for data uses the Partners page's loading look:** a small spinner with "Loading", or a centered one for a whole page. A page still loading no longer says "in development" by mistake.
- **The node and link counts in the top bar show only on the neural graph screen**, so other pages are tidier.
- **The brain picker shows each brain's node and link counts**, as its graph counts them. They are counted only when the picker opens, so page load is not slowed.
- **The Partners and Teams pages show "Loading…"** where a list or a conversation has not arrived yet, instead of an empty space that looked frozen.
- **A team opens with its Info tab showing** in the side panel on a wide screen. Close the panel and NAOSO remembers it next time.
- **Team search, settings and close buttons look cleaner:** square, borderless, in the same style as the tabs beside them.
- **The team list loads about 2.5 times faster**, and opening a team takes the same time whether it holds a hundred or tens of thousands of messages.

## [1.22.0] - 2026-11-09
### Improved
- **The app opens noticeably faster.** The ~110 interface files loaded at startup now travel as one bundle. With 150 ms of network delay the Partners list shows after about 2 seconds instead of nearly 5.
- **No stall on the first page after a restart or an update.** Minified files are kept on disk; only files that just changed are minified again.
- **The Partners page no longer waits in a queue.** The reads for the list, the Resonance status and background work run off the main loop and stop holding up other requests.
### Fixed
- **ChatGPT (Codex) keeps its tools when a chat resumes after a few idle minutes.** Calendar, Zalo and Drive work on the next turn.
- **On Windows, Codex background work at the "Can write" level writes files again.**
- **Memories no longer break or lose their details after a chat turn.** A memory with a colon in its description keeps its type, description and tags. A memory already broken heals when edited in the app.
- **Ollama Local runs Team jobs and background work.** No more "engine is not ready" when Ollama at home has no key.
- **Behind Caddy (Hostinger VPS) the Facebook sign-in button is no longer locked.**
- **The CapCut card signs in.**
- **GitHub in chat uses the saved check commands** and understands apps in a subfolder.
- **Opening a chat on the Partners page no longer says "taking too long" by mistake.** No error while the page is reconnecting. A NAOSO Core open that hangs shows the error with Retry, and Retry really loads again.
- **Background work on ChatGPT (Codex) that was refused file writes now says it is an environment problem**, with what to change, instead of sitting in "waiting for your answer".
- **Memories written by background work no longer get the source of a chat** that happened to be open at the same time.

## [1.21.0] - 2026-11-09
### Added
- **Personal Zalo bots show "typing..." in groups.** It starts only after the bot has decided to answer (it was called, or the judge chose to speak up) and lasts until the reply is sent, so a group no longer sits in silence for 20-30 seconds. A message the bot leaves alone shows nothing.
- **An on/off switch in each bot's settings on the Chatbot page**, on by default.
### Fixed
- **Zalo's Import old messages button actually imports.** Any chat with even one message in the Inbox used to be skipped, so on an account already recording conversations the import added almost nothing. A chat that has messages now gets the ones older than its first message, placed above it in time order.
- Imported old messages do not land at the bottom of an open chat, the bot does not take them for new messages, and groups still keep only their latest messages.
- **Private-chat "typing..." no longer goes quiet for an hour.** One chat that Zalo refused, or an MCP restart, used to switch it off in every chat of the account for an hour. Now only that turn loses it, and it lasts until the message has gone out.
### Improved
- **Opening the neural graph no longer freezes the whole app.** The graph's file watcher is built on its own thread, so a brain with many folders no longer makes everything else wait up to 2 seconds.
- **Every outgoing connection shares one set of security certificates**, loaded once at start-up. Before, each outgoing call (Telegram, Zalo, models...) loaded the whole set again, once freezing the app for almost 2 seconds.
- **Reading the personal Zalo history runs in the background.** Looking for missed messages in the history file no longer blocks anything else.
## [1.20.1] - 2026-11-09
### Improved
- Third-party docs cleanup.

## [1.20.0] - 2026-11-09
### Added
- **The chat shows the engine's task plan as a checklist.** When Claude Code, ChatGPT (Codex) or Grok Build plans a multi-step job, a "Plan 2/5" card appears above the answer: done items ticked and struck through, the running one in bold, the rest open. The activity line under the chat says which step it is on. The card stays after a reload and costs no extra tokens.
- **The seven API-key brains show the Plan card too.** OpenRouter, OpenAI, Anthropic API, Gemini, Groq, DeepSeek and Ollama get a `naota_plan` tool: for a job of three steps or more the model lists the steps and ticks each one off. It costs about 200 tokens a request; switch it off in the composer **+** menu, **Plan long jobs (API brains)**. Only the owner's chat gets it, not customer bots or background jobs.
- **The Jobs tab on the Partners page shows what the assistant is doing in the chat**: a "Working in the chat" card with the step count and the plan, gone when the turn ends.
- **The Jobs tab lists the workflow runs the assistant took part in.** A running one says which step and whose, one waiting for review sits under Needs you, a failed one is marked failed, and Open goes to that workflow. The source filter gains "Workflows".
- **Each chat in the left column carries a small folder tag with its project name.** The tag hides while the list is filtered to that one project.
- **The engine tag names the brain:** "Claude", "Codex", "Grok", "OpenRouter" and so on instead of internal ids such as "cli".
### Improved
- **Answers stretch across the whole chat** instead of leaving a wide gap on the right. On the Partners page on an iPad an answer grows from about 780px to over 1,000px; on a very wide monitor it stops at about 120 letters per line. The Chat and Teams pages follow the same rule.
### Fixed
- **The status dot on an assistant's card agrees with its Jobs tab.** A job you pressed Done on or deleted no longer lights the green or red dot.
- **A workflow run cut off mid-way** (the server stopped during it) no longer stays In progress for ever.
- **Reinstalling a Store agent brings it back on the Partners page.** Renaming or editing a pack's agent, uninstalling and installing again used to skip it. Your copy is kept and the pack's copy is added under a new name, shown on screen.
- **Deleting a pack's agents, workflows or skills in the app makes the Store stop saying "Installed"**, and the card offers Install again. Uninstalling a pack also cleans up a turned-off skill and the copy Claude Code loads.

## [1.19.0] - 2026-11-09
### Security
- **To do after updating:** open each chatbot's Agent, add the price lists, policies and guides the bot should read, then press **Try** to make sure it still answers well. A bot with no listed file answers from its Agent's role only.
- **A bot reads only the documents in its Agent's Documents section**, plus the `rieng-theo-nhom/` folder and the Google files linked from the Agent. Before, every note of the brain counted as a document, so a bot could quote the owner's private notes to customers.
- **New Security tab on the Account page.** See 2FA, the devices signed in (IP, browser, last activity) and the history of successful and failed sign-ins and every account change. Sign out one device or all others without changing the password.
- **Instant alerts on account changes.** Username, password or 2FA changes and sign-ins from a new network reach the owner's bell and Telegram right away.
- **If the settings file is edited outside NAOSO**, every device is signed out and a red warning shows. The first start on this version only records the current account and signs no one out.
- **The AI assistant can no longer touch secret files** (settings, encryption key, sessions) at any permission level.
- **Removing 2FA when locked out:** add `NAOTA_RESET_2FA=1` and redeploy. Each value works once.
- **Hostinger: port 7777 closes to the Internet once an HTTPS domain is set**, leaving only the encrypted way in.
- **A leaked admin link stays out of Google.** Every NAOSO page now carries `noindex`, the login screen and share links included.
- **AI bots cannot read NAOSO.** GPTBot, ClaudeBot, PerplexityBot, SEO tools and scanners such as Shodan and Censys get a 403. NAOSO also serves a `/robots.txt` that forbids them.
- Real browsers, link previews in Zalo or Telegram, the Meta, Threads and Zalo OA webhooks, `/s/` share links and NAOSO Gate work as before. To turn the blocking off, set `NAOTA_BLOCK_BOTS=0`.
- **Account security files stay out of git and Docker images** when you run `git add -A` or a local `docker build`.
### Fixed
- **Bot document lookups, auto learning and reminders no longer freeze the app for seconds.** They run on worker threads and no longer walk the whole brain.
- **The Partners page no longer waits on the Resonance data lock**, and the connection catalog is no longer re-checked on disk at every call.

## [1.18.0] - 2026-11-09
### Fixed
- **A failure that needs you is now an urgent notice.** It used to be "important", and the default notice filter sends only urgent ones to Telegram, so on a fresh install a failed job never reached your phone. You can still turn the Incidents group down in Notifications.
- **A failed job now always reaches the owner's Telegram.** A job made in a web chat that fails and needs you used to report only to that chat; it now also sends one message to your Telegram, so you hear about it away from the computer.
- **A Team job that is blocked, fails or waits for your approval** used to stay in the bell only; it now also goes to your Telegram.
### Improved
- **No more overlapping text in the 3D Office.** Each desk's name sits on that desk, never wider than it, and a long name wraps onto two lines. Where two cards meet on screen, the more important one stays (department, running job, failed job) and the other hides until you zoom in.
- The **Needs you** section of the Office page says whether failure alerts reach Telegram. With Telegram not connected it says the alerts stay in the bell, with a button to Settings.

## [1.17.0] - 2026-11-09
### Added
- **Meeting room in the 3D office**: while a team leader splits a job or sums it up, the whole team walks into the meeting room and sits round the table, then walks back to their desks.
- **Talk bubbles** over an assistant speaking in a team: splitting the work, talking, working for the team, helping.
- **News ticker** under the 3D office: who just gave what to whom, which run just passed or failed, newest first.
- **AI cost of the day** joins the numbers at the top, with the number of AI calls. It covers the whole server; engines on a monthly plan count 0.
- **Each department sign** now adds its assistants, runs and failures of the day, and each department has **glass walls** on three sides, the front left open.

## [1.16.0] - 2026-11-09
### Added
- **Office: see assistants hand work to each other.** A new **Handoffs this day** list shows who gave what to whom, when, and whether it is in progress, done or failed. It reads team leaders assigning members, members asking each other for help, board cards given to an assistant, and workflow steps passing work along.
- **In 3D** each handoff is a sheet flying along a dashed route from the giver's desk to the receiver's, with the job's name; the receiver starts typing. Work you hand out leaves from the **You** figure at the front of the office. **Replay this day** plays the handoffs too, at their real times.
- An assistant working on a team step or a board card lights its desk and shows in **Running right now**. New work handed out reloads the page at once.

## [1.15.0] - 2026-11-09
### Added
- **3D office**: press **3D view** on the Office page. One area per department, one desk per assistant and per automated job, each lamp in the job's real state.
- **Tap a desk** to see that job: runs passed, last run, why it stopped and what to do.
- **Running right now**: a strip at the top of the Office page shows what runs at this second (loops, schedules, board tasks, background commands), since when and for how long. It asks the system every 5 seconds and the clock counts each second.
- In 3D a running desk turns its **lamp blue**, shows a **Running** tag and its worker keeps typing; when the run ends the lamp shows the result and a Pass or Fail mark appears at once.
- **Replay a day**: pick a day and press **Replay this day**; each run appears in order with a Pass or Fail mark over its desk.
- Workers move only when the logs show a new run. The 3D part loads only when you ask, and a device without 3D keeps the cards.

## [1.14.0] - 2026-11-09
### Added
- **Office page** (sidebar, under Tasks): one card per department. Green runs right, blinking red is broken or paused itself, grey means nobody.
- **Needs you list**: jobs that paused, failed, ran late, missed a target or wait for review, with the reason and what to do.
- **Real numbers from the logs**: runs and failures in your time zone, refreshed every 30 seconds; pick a past day to look back.
- **Daily targets** live in `Naota/office.json`. The page only reads, and hides tokens and server paths.

## [1.13.1] - 2026-11-08
### Fixed
- **Zalo messages after a short connection drop** now reach the inbox, not only the chat history.
- **One Zalo message that fails to process** no longer takes the messages that arrived with it down too.
- **Zalo connection errors are written to the log** instead of being ignored, so a lost message leaves a trace.

## [1.13.0] - 2026-11-08
### Added
- **The ChatGPT plan hears your voice**, at no cost beyond the plan. The ear follows the model in use, nothing to set.
- **Zalo OA connects with Zalo's OAuth v4 sign-in**, no pasted refresh token.
- **Accept or send back a job** that failed its automatic check, right from chat.
### Improved
- **GitHub cross review is your call**, off by default, on the chat's own model or the model picked on each card.
- **A job that fails its automatic check** goes back to the worker instead of asking you an empty question.
- **Dictation keeps running** when you switch tab or app.
### Fixed
- **After an update the dashboard stays on your brain**, so teams no longer vanish.
- **The Partners page chat box** no longer stays locked after an update.

## [1.12.0] - 2026-11-08
### Added
- **Admin channel chats** show in the history of NAOSO Core and of the linked agent, the owner's Zalo bot included.
- **Agent cards show their tags** on the line under the name, next to the avatar.
### Improved
- **Chats and pages open instantly** from what this browser saw before, then update once the server answers.
- **App start, page and chat switches** read everything they need in one round trip.
- **Chat turns, Kanban jobs and heavy page reads** no longer slow down other clicks.
- **Read aloud** picks an English or Vietnamese voice by the answer's language.
### Fixed
- **The iPhone app (iOS 26, 27)** no longer shows a blur strip at the top. An icon added before needs to be removed and added again.
- **Customer chatbots stay silent** when the Claude plan hits its monthly spend limit, instead of sending the English error to a customer.

## [1.11.0] - 2026-11-08
### Added
- **Name each account** at its first sign-in and rename it later, so two accounts never read alike.
- **Upload your own avatar picture** and use it as the browser tab icon, so several NAOSO side by side are easy to tell apart.
- **Chat over the API without waiting** (`POST /chat/jobs`): send the job, come back for the result later.
### Improved
- **The provider list on the Models page** opens in place, not in a separate sheet.
- **An assistant's role** sits in an (i) button next to the name, no more grey line cut off halfway.
- **The Team page** folds its explanations and the team description into the (i).
- **Voice calls with a partner** keep long instructions and pinned rules.
- **No more time caps** on Grok, Claude Code, ChatGPT, background work and Teams: long jobs run to the end, the Stop button still works.
- **Pages and chat switches no longer freeze** while background jobs write.
### Fixed
- **Missing private Zalo messages** are caught up from the history, only when the history really has new ones.
- **Zalo voice messages** are heard again by Groq and OpenAI.
- **Antigravity** no longer stops at 15 minutes.
- **A chat that moves to a second Claude account** no longer dies with "ProcessError exit code 1".
- **A merged PR** no longer keeps the chat's "waiting for checks" icon.

## [1.10.0] - 2026-11-08
### Added
- **A suggested next message** shows faded in the empty chat box, press Tab to fill it in.
- **A red unread dot** on every chat history list, gone once you open that chat.
- **Pick a ChatGPT Live voice** for each partner.
- **Turn scheduled jobs off on one machine**, so two machines on the same brain do not run the same job twice.
### Improved
- **A voice call with a partner** introduces itself as that partner, not as the main assistant.
- **A workflow agent** with no model of its own runs on the main model instead of falling back to Claude.
- **The Chatbot page** opens faster on a big inbox.
### Fixed
- **Chat no longer gets stuck on "Lost the connection"** after one failed message or an expired sign-in.

## [1.9.0] - 2026-11-07
### Added
- **Share links page rebuilt:** change the address after `/s/`, see views per link, search, filter, sort and page through them.
- **A QR code** for every share link.
- **Cloudflare is a built-in connection**, next to GitHub, by token or web sign-in.
- **One priority star a day.**
- **Sounds when you tick a task**, with an on/off switch next to the light/dark button.
- **A missed habit** gets Skip and Delete buttons.
- **Everything in Mine now reaches the notifications**, not just part of it.
### Improved
- **Dictation rewrites the sentence:** words appear right in the chat box, and when you finish a model rewrites them in context before sending. On any error the sentence stays as heard.
- **The mic hears AI names right**, such as Groq, Claude and Gemini, without pushing your own words aside.
- **A failed GitHub push retries itself**, and resumes as soon as GitHub is connected again.
- **A GitHub merge keeps running** when the panel or tab is closed.
- **The GitHub repo list** takes the look of the Tasks page.
- **The chat's model chip** shows the model really answering during a fallback.
### Fixed
- **No lost messages** when you switch apps right after sending on a phone: a message is kept until the server confirms it.
- **When ChatGPT Live runs out** it moves to another account or call path instead of staying on the exhausted plan.
- **Android** no longer loses or repeats words in dictation.
- **GitHub push from chat** no longer stalls on another OS's check.
- **The chat's GitHub icon** no longer stays orange after a merge.
- **GitHub cross review** no longer picks a plan that can never run it.
- **iPhone:** the menu no longer covers the language picker, and a home screen app takes taps in the right place again.
- **The + button on the Tasks page** no longer covers the last row on a phone.
- **No empty answer bubble** when coming back to a chat that is still running.

## [1.8.1] - 2026-11-07
### Fixed
- **A Zalo account that gets signed out now rings the bell:** the bot used to go silent with the owner unaware, because the error only reached the server log. The bell and Telegram now say which account must sign in again, and the bot card gives the real reason.

## [1.8.0] - 2026-11-05
### Security
- **Several leaks closed after a review:** chatbots and background work below Full access can no longer write where code runs, scheduled jobs cannot exceed their maker's level, HTML files opened from the brain run in a sandbox, and other pages on the machine cannot send commands into NAOSO.
### Added
- **A new Models page:** Disconnect on every card, OpenAI Compatible and Claude Compatible take several keys and switch when one runs out, and Antigravity on a VPS can add accounts (not yet tried with a real `agy`).
- **NAOSO Core edits like any assistant** and can have its own name per brain. **One bot serves up to 100 Facebook Pages.** The Avatar has a menu you arrange, and a voice call from an assistant's chat speaks as that assistant.
### Improved
- **Background work on an API key runs to the end**, up to 500 tool rounds, with a real terminal at Full access. **Chat can edit every task and appointment** in your to-do list.
- **Faster and lighter:** switching chats, Tasks, Teams and Assistants is instant, the speak-to-type mic reaches the customer reply box, Enter sends, and Android no longer repeats words.

## [1.7.0] - 2026-11-05
### Added
- **My tasks gets a daily pulse**: a Clean day streak, a star on up to 3 priorities, Skip this time for repeats, Move and Delete icons on each row (Undo if you delete by mistake), and a word of praise when you finish.
- **A long answer rings your phone**: from 3 minutes up the bell rings, unless the device is open. A background command reports to the right chat when it ends and carries on with what was planned.
### Improved
- **Scheduled jobs made in a partner chat** report to that chat and run as that assistant, and failures go back there too. Jobs made earlier run as before. Schedules on Codex can now hand work to a Team.
- **The inbox opens a chat at once** and loads only what is new. **Claude plan names are right** per vendor (Ultra, for example).

## [1.6.1] - 2026-11-04
### Added
- **Edit Agent button in the Chatbot form**: edit the bot's Agent on the spot, and what you typed in the form stays.
### Fixed
- **Rules taught to an assistant in chat now reach its bot**: at every permission level, with no need to copy them into the Agent file.
- **Bots read Zalo contact cards**: when a customer sends one, the bot and the inbox see the name and phone number.
- **Read only, Reads documents and Can write bots know the current time**: asked about today or opening hours, the bot no longer has to guess.

## [1.6.0] - 2026-11-04
### Added
- **Threads on the Meta connection card**: replies under your Threads posts reach the inbox and the bot can answer publicly. Each account picks off, inbox only, or bot replies. Threads only lets you hide a reply, not delete it, so NAOSO says that and asks first.
- **Teams do more**: attach a GitHub repo (edits on its own branch, opens a PR, red CI gets at most 3 fix rounds), call `/skill` in the team chat, and members open a job when given one in the chat, at most 5 a day by default.
- **My tasks get Tags and subtasks**: old Projects become tags, nothing is lost. Notes can link to pages, `[[notes]]` and files.
- **Internal API channel (experimental)**: one of your servers asks a Chatbot over HTTP. The key shows once, the bot only reads, and by default only the machine running NAOSO can call it.

### Improved
- **Drag to reorder** projects, pinned chats and tags, the same order on every device. The NAOSO Core card says which model it runs on and can pick one. Phones get an **Install on phone** button in the menu.
- **Claude Code waits for background work** before it carries on, up to 30 minutes. The answer to a message added mid-turn shows right below it. Antigravity no longer warns by mistake that it could not read the context file.

## [1.5.0] - 2026-11-04
### Added
- **Message a commenter privately** from their comment thread: pick Reply publicly or Message privately above the box. Meta allows one per comment, within 7 days.
- **Instagram in the shared inbox**: tick "Also connect the Page's Instagram" when connecting, and Instagram messages and comments arrive in the same place, with the same bot as the Page.
- **The "..." menu on each chat** now has View profile, Block and Delete chat. NAOSO always asks before Delete, because deleting a comment or a personal Zalo chat really deletes it there.

### Improved
- The Facebook Messenger card is now **Meta connection**, with an icon for each app and a **Disconnect** button on each Page. Past chats stay. Comments and Instagram get their own icons in the inbox.

## [1.4.0] - 2026-11-03
### Added
- **Pick a time zone** in **Settings** (the Language and time zone block) and in the last step of first-run setup. "Today", "yesterday", reminders and report numbers follow it, even when the server runs on UTC. The default is Vietnam time.

### Fixed
- **No more freezing while NAOSO is answering**, and no more "Reconnecting" over and over on a slow device or network.
- **A small server (1-2 vCPU VPS) no longer stalls** because a few slow jobs blocked the whole app. The voice-note listener leaves one core to the server.
- **The Claude 5-hour limit notice shows the reset time in your time zone**, not UTC.
- Windows: `npx` connections no longer break when a path has a space, and `/C:/...` links in answers open.

### Improved
- **New Claude Code chats use less of your plan limit**: the system prompt stays identical between chats, so it is read back from the cache.
- Tables with 4 or more columns in Chat get more width on a computer, while ordinary text keeps an easy line length.

## [1.3.6] - 2026-11-03
### Fixed
- **On a phone, the Update button at the foot of the menu closes the menu**, so the Update page shows right away. The page used to change behind a menu that stayed open.
- **Tapping Advanced on a phone no longer closes the menu**, so the items inside can be picked.

## [1.3.4] - 2026-11-03
### Fixed
- **The Zalo bot notices when it is tagged in a group by the account's Zalo name**, even right after a server restart. NAOSO used to forget that name on every restart, so a tag that did not match the connection name got no answer.

## [1.3.3] - 2026-11-03
### Fixed
- **The Chatbot page names the brain you picked**, instead of the word "brain" or a folder path.

## [1.3.2] - 2026-11-03
### Improved
- **Page titles match the sidebar names**: Brain map, Tasks, Partners, Connections, Models.
- **On phones the brain picker sits at the top of the menu**, so you see which brain you are in as soon as you open it.

## [1.3.1] - 2026-11-03
### Improved
- Version number only. The two changes meant for this release are in 1.3.2.

## [1.3.0] - 2026-11-03
### Improved
- **A new one-column sidebar**: items in blocks with small names (Team, Knowledge, Connections, System).
- **Plainer item names in the sidebar** (Vietnamese interface): brain map, chat, to-do, assistants, data connections, model picker.
- **The version and an Update button always show at the foot of the sidebar**; the button turns yellow when a new version is out.
- **Advanced sits under Account** and unfolds Terminal, Plugins, Webhooks, Logins, Share links and the NAOSO community. Language is picked in Settings. Pages and the top bar stay as in 1.2.1.

## [1.2.1] - 2026-11-03
### Improved
- **The Store has NAOSO Gate**: ChatGPT and Claude connect to NAOSO through one pack, read and post into your chats, and keep a log. Machines with the **NAOSO in ChatGPT** pack see Gate as an update, no need to reconnect.
- **14 Store packs now have English ids**, for example Customer management is `naota.crm`. Installed packs show **Update available** and update in place, keeping their data.

## [1.2.0] - 2026-11-03
### Added
- **ChatGPT and Claude keep a log in NAOSO.** When you work something out with an outside AI connected to NAOSO, it notes what you said, what you decided and why. NAOSO keeps the context and remembers your decisions, at no cost in NAOSO runs.
### Improved
- The **Learn** page names **NAOSO** throughout: sync NAOSO with GitHub, NAOSO learns from your chats, what NAOSO has learned.

## [1.1.1] - 2026-11-03
### Fixed
- **The phone menu no longer overlaps.** The last items (Connections, Store, System...) used to spill over the language, brain picker and version rows. Everything now sits in order; scroll down to reach it.

## [1.1.0] - 2026-11-02
### Added
- **Desktop installers.** Download Naota-Setup.exe (Windows) or Naota-macOS.dmg (Mac) and open it like any app, no commands to type.
- **Connect a Facebook Page once for three jobs:** press Log in with Facebook and the bot answers Messenger messages, replies to comments under posts, and NAOSO posts to the Page now or on a schedule. A step-by-step guide is included.
- **Voice messages without Groq:** use an OpenAI or Gemini key, or a listener that runs on the machine itself. The personal Zalo chatbot hears voice messages and looks at videos customers send.
- **Outside AI can hand NAOSO work:** find, read and send a message into a NAOSO conversation as if you typed it, which you can watch live and stop at any time.
### Improved
- **Answers appear as they are written** on every brain: Claude Code, Grok Build, Antigravity and the API key brains.
- **Redesigned Webhook page:** a one-line overview, each webhook opens in its own window, and workflows can be searched by name.
- **Brain picker** drawn by NAOSO, the same on every device, with your own order. An .html file opens on its live page with the code one tab away. A long paste shows a preview first, then you choose to paste or attach it.
- **Teams retry** a step that hit a temporary error, and each part of a plan states which parts it waits for.
### Fixed
- Claude sign-in finishes on its own on a machine with a browser, no code needed. Dropping a file on the main chat works again, memory recall no longer picks up old run logs, and accented file names stay intact on download.
## [1.0.5] - 2026-11-02
### Fixed
- **The Update button on a VPS no longer waits forever.** When the server runs NAOSO as a normal user that may not update itself, the page now shows the error at once, with the manual update command and how to enable the button, instead of waiting 10 minutes and asking for a reload.

## [1.0.4] - 2026-11-02
### Improved
- **New icon set** across the sidebar and the whole app.
- **Mascot** is now called **Avatar**.
- **Updates** has its own sidebar item right under **Account**, with a **New** badge when a newer version is out.
- Leftover "brain" wording in the interface, the Plugins page and the Learn page now reads clearly: brain means your notes vault, AI model means Claude, ChatGPT and the like.

## [1.0.3] - 2026-11-02
### Improved
- The Account and Settings name block and the Models main-card badge now come from translations (Vietnamese: Tên NAOSO, Chính).

## [1.0.2] - 2026-11-02
### Improved
- **One name for the store** in Vietnamese: the Agents, Data sources and Plugins pages now match the sidebar.
- **Fewer English terms in Vietnamese** on the Learn, Models and Account pages. The account name field reads **Your NAOSO name**.

## [1.0.1] - 2026-11-02
### Improved
- **A tidier sidebar.** Every item shows at once, no groups to open. Rarely used pages sit in a folded **Advanced** group and **System** is pinned to the bottom.
- **Clearer menu names** in Vietnamese. Voice commands accept the new names too.
- **A plainer welcome screen.** Pick a brain by the plan you already have, then click **Sign in with Claude** on the **Models** page, no terminal command needed.
- **Home page labels** are translated in Vietnamese (vault, agents, skills, workflows, note counts).
## [1.0.0] - 2026-10-31
### Added
- **NAOSO is born.** Your own AI brain, built by Hoang Ngoc Vuong for the NAOSO community.
