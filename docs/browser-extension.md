# The browser extension

The Cognitrix extension links your own Chrome or Edge to your account, so you
can ask an agent about the page you are on and send pages to an agent, a chat,
a project, a new task or a knowledge collection. It lives in
`browser-extension/` and has no build step.

Agents cannot click, type or open tabs in a linked browser. This first version
only sends pages you choose to share.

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
  and the powers `page` and (reserved, unused) `act`; it can never be a
  chat's, project's or task's computer.
- The extension signs in with `POST /auth/code-sign-in`, registers with
  `POST /browser/link`, and swaps its device token for a fresh sign-in token
  with `POST /browser/session` when the short one runs out.
- While the side panel is open the extension keeps the paired-device socket
  open, which is what shows the browser as online. With panels open in two
  windows, the one last used holds the connection.
- Tests: `tests/test_browser_companion.py`, `npm test` in
  `browser-extension/` (Node's test runner, no dependencies), and
  `frontend/src/lib/pageContent.test.ts`.
