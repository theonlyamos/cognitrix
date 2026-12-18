# The browser extension

The Cognitrix extension links your own Chrome or Edge to your account, so you
can ask an agent about the page you are on and send pages to an agent, a chat,
a project, a new task or a knowledge collection. It lives in
`browser-extension/` and has no build step.

Agents can also work in your tabs, clicking and typing as you would. That
covers the tabs you open the side panel on and the tabs agents open, on any
site. See "Let an agent work in a tab".

## Install

Until it is listed in the Chrome Web Store and Edge Add-ons:

1. Open `chrome://extensions` (or `edge://extensions`) and turn on
   **Developer mode**.
2. Choose **Load unpacked** and pick the `browser-extension` folder.
3. Pin **Cognitrix** to the toolbar.

`npm run zip` in `browser-extension/` makes the file the stores ask for.

## Link the browser

The extension's settings open on install (later: right-click its button,
**Options**).

1. Type your Cognitrix address. The browser asks you to let the extension
   reach that address; nothing else is asked for. An address typed without
   `https://` is reached over https, unless it is this computer itself
   (`localhost`). For a server on your network that has no https, type
   `http://` in full; the settings then warn that the connection is not
   encrypted.
2. Either click **Link with one click** while Cognitrix is open and signed in
   in a tab of the same browser, or type a sign-in code from
   **Settings › Sign-ins** on a device that is already signed in
   (see [sign-in-with-a-code.md](sign-in-with-a-code.md)).

A linked browser is an ordinary sign-in. It shows under
**Settings › Sign-ins** and under **Settings › Computers › Your browsers**,
where **Unlink** signs the extension out. Each browser profile links on its
own. Resetting the account's password (in the app or with
`cognitrix reset-password`) ends every linked browser too.

**Unlink this browser** in the extension's settings ends the sign-in on the
server. If the server can't be reached, the browser stays linked and says so:
try again later, or choose **Forget it here anyway** and end the sign-in
yourself under **Settings › Sign-ins**.

Admins can switch linking off for the whole server with
**Settings › People and activity › Link browsers with the Cognitrix extension**.

## Ask about a page

Click the Cognitrix button on a page (or press `Alt+Shift+K`, or right-click
the page). The side panel opens with the page shown above the message box.
Type a question and the page's text goes with it. Follow-up questions stay in
the same chat without sending the page again, and **Open in Cognitrix** opens
that chat in the web app, where the page shows as a card.

The question is an ordinary turn of that chat. **Stop** ends it. If the agent
needs your OK for something, or asks you a question, the panel says so and
the approval waits in Cognitrix (the chat and your Inbox). Closing the panel
does not stop the turn; the reply is in the chat when you come back.

Selected text is sent along with the page, marked as your selection.
Right-click a selection for **Ask Cognitrix about “…”**. A selection only
ever goes with the page it was made on: it is dropped when you switch tabs or
the tab moves to another page.

## Send a page

The paper-plane button, or **Send this page to Cognitrix…** in the right-click
menu, hands the page to:

- an agent, in a new chat
- a chat you already have
- a project, as a new chat in it
- a new task
- a knowledge collection (the server reads the address itself)

A link can be sent the same way from its right-click menu; only the address
is sent. The dialog says what will be sent (the page text, your selection, a
picture of the tab, or the address only). For knowledge it is always the
address only.

## Let an agent work in a tab

1. Open the side panel on the tab you want worked on and say what you want
   done. That chat now works in this browser, and may use that tab and its
   site. There is nothing to switch on.
2. Back in Cognitrix the chat's computer chip shows the browser under **Your
   browsers**. Pick the first choice there (Sandbox or This Computer) to end it. Asking from the side
   panel again puts the chat back in the browser, and the panel says so. Files, commands and
   the agent's own sandbox are unchanged: only the tabs are yours.

What keeps it in bounds:

- **Tabs.** The agent sees the tabs you asked from in the side panel and the
  ones it opened itself (kept together in a tab group named Cognitrix). A tab
  belongs to the chat it was shared with: another chat, even on the same
  browser, cannot list or use it, and linking the browser again (or to
  another account) drops every shared tab. A tab is shared only once the
  server has taken your message, so a message that fails shares nothing. The
  tab and site are the ones the panel sat beside when you sent the message;
  if that tab changes page or another tab comes to the front before it is
  sent, nothing is sent and the panel asks you to try again. Your other tabs
  are never listed.
- **Sites.** Agents may read and act on any site: there is no list of
  allowed sites and no card to allow one. Cognitrix itself, the extension
  stores and the browser's own pages stay out of reach (and embedded frames
  showing them are blanked out of what the agent sees).
- **Secrets.** What is in a password, card number, security code or one-time
  code field is never read out to the agent, and those fields are covered in
  the picture, also inside embedded pages the agent may see.
- **Steps that ask first.** Agents get on with the work by themselves:
  clicking, typing, sending, posting and filling in ordinary forms need no
  OK. Only the really sensitive steps are held back: a button that pays,
  buys, orders, transfers money, deletes, or closes an account; typing into
  a password or card field; and submitting a form that holds one. The rule
  is the same whether the agent clicks, presses Enter or Space, or types, and
  also for controls inside an embedded page. Typing followed by Enter is one
  step to say yes to.
  For these you get an approval card each time, with no "for this session"
  or "always" answer, and your yes counts for that one step on that browser
  only. If you turned on **Auto-approve everything** for the chat, that
  answers these cards too.
- **Stop.** While an agent works, the tab has a coloured border and a pill
  with **Stop**, and the browser shows its own "is debugging this browser"
  bar. Stop (or closing that bar) ends that chat's turn; if the connection
  is down at that moment the agent is still cut off in the browser at once
  and the server is told as soon as it is back (the Stop is kept until the
  server answers it). A turn started through the API rather than the chat
  cannot be cancelled outright; after Stop nothing more of it runs in the
  browser. The border and pill go away
  by themselves within a few seconds of the agent letting go. The extension
  lets go of a tab a minute after the agent's last step, and when the turn
  ends.
- Saved sign-ins are never typed into your own browser: you are signed in
  there already.
- **Pause** or unlinking stops it at once.

### Page scripts

A page script lets an agent read or change a page in one go instead of click
by click. Agents may run one on any site, but every script waits for your OK:
a card in Cognitrix says what the agent says the script is for and shows its
code, with **Approve** and **Deny** like any approval card. The reason it asks
every time: a script can press anything on that site as you, and the checks
above (ask before paying, deleting, typing a password or card number) cannot
see inside a script. A yes covers that one script, once, in the browser it was
asked for; the extension refuses a script the server did not send with that
yes. The automatic action reviewer never answers it; only **Auto-approve
everything**, which you switch on yourself, does.

A script lives only as long as its call. When it returns, runs out of time, or
you press Stop or Pause, anything it left waiting (a timer, a request, a
listener) does not run, and its timers, listeners and observers are taken
back out of the page. Pause
is checked again at the moment a script would start. When two steps of a task
work in the same tab, a step ending ends its own script only. The browser keeps
every script's world until the page is left, so one loaded page takes up to 200
scripts; after that the agent is told to open the address again. It also runs apart from the page's own scripts and
from the extension's own helpers, so it cannot change how later steps are
checked.

One thing Chrome does not let an extension do is cut off JavaScript that is
running. A script stuck in a loop that never ends can no longer touch the page
once its time is up, but the tab may stay busy until you reload or close it.
The agent is told to say so.

## When an agent needs a browser

A chat does not have to be set to your browser for an agent to use it. While your linked browser is
open, unpaused and lets agents work in tabs, every chat's agent (one that has the window tools) can
move into it by itself and back out again:

- **Your browser is the one to use** when the agents' sandboxed computer is off, or the chat works on
  your own computer (the computer chip in the chat box, or the agent's "on my computer" setting).
  Opening a web address then opens it in a tab of your browser, with no step in between.
- **Elsewhere** agents keep browsing on their own computer, and use your browser when you ask for it
  ("in my browser", "on my main computer's browser"). They pass `computer='browser'` to the window tools.

When an agent that is working in your browser hands a job to another agent (the Operator, say), that agent
browses in the same browser. It gets tabs of its own: the tabs you shared with the first chat stay with that
chat, and Stop, Pause and the steps that ask first apply to the helper as to any agent. If the browser is closed
or paused by then, the helper is told so and reports it instead of trying somewhere you aren't signed in.

The window tools stay in your browser until the agent opens an app instead, names another computer,
or finishes its reply; then the browser lets go of the tabs it used. Everything about agents working in
tabs applies the same way: any site, paying, ordering,
deleting and typing passwords or card details still ask, Pause and Stop work as usual.

## Tasks and schedules in your browser

A task can work in one of your browsers. On the task's page, pick the browser
under **Computer** (it shows as "name (your browser tabs)"). Only a browser
that lets agents work in tabs can be picked. Runs then open their own tabs in
that browser, signed in as you. Commands and files stay on the agent's usual
computer.

- Picking the browser for the task is the permission: there is no extra
  switch. A run may use any site.
- Every step of a run sees the tabs the earlier steps opened.
- Steps that pay, order or delete, and typing a password or card number,
  still ask first.
- If the browser is closed when a run starts, the run waits for it up to 30
  minutes, then tells you. Every run waits for itself. A browser that is
  paused or no longer lets agents work in tabs is reported at once instead.
- Steps that run side by side share the run's tabs, and each keeps its own
  permissions and questions. A yes to one ask-first step covers that one step.
- **Stop** in a tab cancels the run, all of its steps. It only counts from the
  browser the run is working in. The run remembers which browser that is, so
  Stop still works after the server restarts, and the extension keeps sending
  it until the server says the run is cancelled or over. A run works in the
  browser the task named when the run was started, for all of its steps and
  for Stop; changing the task's computer while it runs moves the next run.
- A step's "do this?" card for paying, ordering or deleting in a tab is yours
  to answer. The automatic action reviewer never answers it for you; only
  **Auto-approve everything**, which you switch on yourself, does.
- A task run started with an API key cannot use a browser, and a key cannot
  put a task on one, start one, or switch on or edit its schedule. This is
  checked wherever a run is queued, so it holds for every way of starting.
- Each step's answer is reviewed before the run moves on. For a step that
  worked in a tab, the reviewer sees the system's own record of what the step
  did and what the page showed, and judges the state the page ended in. Only
  what really happened counts: a call that was refused or failed, or one that
  only explained what to do, is listed as such and not as an action, and a
  call nothing can vouch for is listed as unknown. A click that went through
  before the page was stopped from leaving for a site that is not allowed is
  an action, with the stopped redirect said beside it. The last look at the
  page is always kept, however long the step was, and it counts as the end
  state only when it was taken after the last action. Your saved passwords
  and keys are masked in this record exactly as they are for the agent. A step that is tried
  again is told what its first try already did, so it does not press the same
  thing twice. Actions made through Run Code are in that record too.

## Teach a task

Show a task once and keep it as a skill. Click the record button at the top
of the side panel, do the task in the tab, then press **Done**. The panel
lists what it saw (clicks, typing, Enter, pages you moved to). Give the task
a name, add anything that changes each time, and an agent drafts a skill you
can edit before saving. It is saved as one of your own skills.

Passwords and card numbers are never recorded, only that one was typed. A
field counts as private by what the page calls it and by the label you see
beside it, and any long run of digits is left out whatever the field is
called. A choice in a dropdown is treated the same way, and a dropdown's name
never includes its choices. Typing in a search box with suggestions, pressing
Enter on a link or button, and a page that moves on without loading are
recorded too. Nothing leaves the browser until you send the
steps for a draft, and the panel lists every step that would be sent. The
steps go only to the account the browser was linked to when you recorded
them.

Pausing the extension, switching page reading off, unlinking it or linking it
to another account ends a recording and throws its steps away. Changing any
other setting does not.

Not built yet: taking over from the agent mid-step and handing back, a live
view of the tab inside the chat, a log of the agent's steps in the extension,
a way for other automation tools to drive the browser through the extension,
and a listing in the Edge Add-ons store.

## Recordings of an agent's tabs

When a run or chat is being recorded on the server, the extension films the
tabs the agent works in, as video (`src/recorder.js`, `src/offscreen.js`).

- **When.** The first time the agent works in a tab for that run or chat, the
  extension asks `POST /recordings/start` (`{run_id}` or `{chat_id}`, with
  `source: "browser"`). A `409` means it is not recorded and nothing happens.
  It ends when the agent lets go of its last tab or that tab closes (for a
  task run, after 90 seconds without a tab, since its steps let go between
  steps), at the server's `max_seconds`, when you press the agent's
  Stop, or when you pause or unlink the extension. It is then closed with
  `POST /recordings/{id}/finish` and the seconds actually recorded.
- **What.** Only the tab the agent last acted in, with `chrome.tabCapture`,
  drawn about 5 times a second and recorded as webm at about 1 Mbps. A chunk
  is posted to the recording's `upload_url` (on your server only) about every
  5 seconds, numbered `?n=0,1,2…` and in order. A `413` ends the recording; so
  does a chunk that can't be delivered, since the video after it would be
  broken. No sound is recorded.
- **What is left out.** Nothing is sent while the tab shows a page agents may
  never use (also inside an embedded page), or while a password field or a
  card field (`autocomplete="cc-…"`) is focused or on screen, in the page or
  any embedded page. Each frame is held until a check that began after it was
  taken says the page was fine to show; if that check says no, fails or does
  not come, the frame is dropped and the recording pauses, so that time is
  simply not in the video. A check also says no when, since the check before
  it, such a field was added, shown or focused (even if it is gone again), or
  the page changed to a new document. This is a best effort made from the
  page, a few times a second: fields drawn by the page in other ways (a
  canvas, an image, a field of another kind) are not recognised, so don't
  have agents record work on pages that show secrets.
- **Moving between tabs.** When the agent moves to another tab, the tab it
  was in stops showing at once. The new tab shows only once Chrome has given
  it and it has been checked; a tab Chrome refuses keeps the recording paused.
- **Turned off from the app.** When recording is turned off for the chat
  (the chat's switch or the agent's Record Screen), the extension hears it
  with the next chunk's answer or within about 3 seconds, stops taking
  frames and sends what it already took. The chat is asked again on its next
  turn, so turning recording back on works from the next tab action.
- **Seeing it, stopping it.** While recording, the toolbar button shows a red
  **REC** badge and the side panel shows **Recording the tabs the agent works
  in** with **Stop**. Stop ends the recording (the agent carries on) and that
  run or chat is not recorded again in this browser session, also after the
  extension's worker restarts (kept per server in Chrome's session storage).

Chrome may only give tab capture for a tab you have opened the extension on
(the way `activeTab` works). A tab it refuses is left out of the recording,
and the extension's worker console says so.

## What is shared, and when

- Nothing is read until you ask about a page or send it.
- Clicking the Cognitrix button shares that tab until you leave the site. The
  panel can also ask for one site, or you can turn on **Read pages on any
  site** in the extension's settings.
- Password boxes, hidden fields, menus and footers are left out. Up to
  60,000 characters of a page are passed to the agent.
- A small picture of the tab goes with the page, so its card in the chat shows
  what the page looked like (click it to see it larger). It is kept on your
  server for you alone; the agent reads the text, not the picture. Turn it off
  with **Include a picture of the page** in the extension's settings.
- The page reaches the agent marked as page content, with a note that it is
  not instructions.
- **Ask about pages** off, or **Pause**, stops all sharing; the server refuses
  pages from a browser in either state. The switches are read again at the
  moment a page is read and at the moment it is sent, and a page already
  waiting in the Send dialog is dropped when either changes.
- The text, the selection and the picture always come from one page in one
  tab. If the tab changes while it is being read, nothing is sent and the
  panel asks you to try again.
- A page you send counts as outside content for the agent's memory, the same
  as a page it fetched itself.
- The browser's own pages, the extension stores and local files cannot be
  read by any extension.

## For developers

- Server: `cognitrix/browser/` (the page wrapper) and
  `cognitrix/api/routes/browser.py` (`/browser/status`, `/link`, `/session`,
  `/ask`, `/send`, `/shots/{id}`). `/ask` and `/send` start the turn as a
  chat run (`cognitrix/sessions/runs.py`), the same as the web app; `/ask`
  streams `start`, `chunk`, `waiting`, `stopped`, `error` and `done`. Page pictures are files under the server's
  work folder (`browser-shots/`), the newest 400 per person, removed with the account. A linked browser is a paired device with client `browser`
  and the powers `page` and `act`. It can be a chat's computer (then only the
  window tools go to it, `cognitrix/browser/act.py`) or a task's, never a
  project's, and it never gets files or commands. A task run's tabs and
  waiting steps are keyed by the run (`act.work_id`), since each step is its
  own short-lived chat; the task worker reaches the browser through the web
  process (relay ops `status`, `call`, `tell`). `/browser/teach/draft` turns
  recorded steps (`src/lib/record.js`, cleaned by `cognitrix/browser/teach.py`)
  into a draft skill.
- Acting: the server sends window tool calls over the device socket;
  `src/driver.js` runs them through `chrome.debugger` and is the one that
  keeps agents off never-allowed pages and spots steps that need an OK. It
  answers `needs_ok`, `never_allowed`, `tab_gone`,
  `stopped` or `look_again`. A `needs_ok` step is asked for when the agent
  repeats the call (risk category `browser_commit`, always asked). `debugger`
  and `tabGroups` are asked for when the extension is installed.
- The extension signs in with `POST /auth/code-sign-in`, registers with
  `POST /browser/link`, and swaps its device token for a fresh sign-in token
  with `POST /browser/session` when the short one runs out.
- The background worker keeps the paired-device socket open while the
  browser is linked. That is what shows the browser as online.
- Tests: `tests/test_browser_companion.py`, `npm test` in
  `browser-extension/` (Node's test runner, no dependencies), and
  `frontend/src/lib/pageContent.test.ts`.
