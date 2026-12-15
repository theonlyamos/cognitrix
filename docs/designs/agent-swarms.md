# Agent swarms

A swarm is a group of workers that one agent (the lead) starts for one job.
The workers run at the same time, each in its own context with its own brief,
and the lead gets one combined report instead of one message per worker.
Code: `cognitrix/swarms/` (engine), `cognitrix/tools/swarm.py` (agent tools),
`cognitrix/api/routes/swarms.py` (the chat page).

## What the lead does
Two tools are added to a chat's agent for each turn (web chats of a signed-in
person; not incognito, group or API-key chats, and not agents with
"can create sub agents" turned off):

* **Spawn Workers** starts a swarm. Either `workers` (a list of
  `{brief, name, role, model, edit, depends_on}`), or `items` plus a `brief`
  with `{item}` in it (one worker per item), or `attempts` plus a `brief`
  (best of N). `review` turns the quality gate on, `wait` says when to report:
  `all` (default), `any`, a number, or `failure`.
* **Swarm** looks in and steers: `status`, `wait`, `result`, `message`, `stop`,
  `merge`.

A worker's `role` is the name of a saved agent (it then runs as that agent,
including agents on installed coding CLIs) or a made-up role, which runs as a
copy of the lead told its role. `model` gives one worker another model
(`provider/model`, or a model name on the lead's provider).

Each worker is a background chat (`sessions/agent_chats.py`) marked
`started_by.swarm_id`. Worker chats do not show in the chat list; they open
from the Swarm card. A worker cannot start workers (depth 1).

## The report
When the swarm is due to report, the lead's chat gets one turn with every
finished worker's summary (the first lines of its reply, after "Summary:").
The full reply is saved to `~/.cognitrix/swarms/<swarm id>/<worker>/result.md`
with any files the worker left in its scratch folder, and the lead reads it
with Swarm (action `result`). The data folder is not a working folder, so
results are read through the tool, not through file access. If the lead is in
the middle of a turn the report is steered into it; if the lead calls Swarm
(action `wait`), the report is that call's result.

## The board
Every worker is a row on the swarm's board (`SwarmWorker`): queued, running,
reviewing, done, failed or stopped, with what it depends on. The engine, not
the models, decides what starts: a worker starts when a slot is free and
everything it depends on is done, and gets those workers' summaries in its
brief. A worker whose dependency failed fails too.

Workers get one tool, **Swarm Team**: `board`, `result` (a teammate's result),
`message` (a teammate or the lead) and `add_work` (put a job it found on the
board for another worker). Messages are capped at 6 per worker and 3 per pair,
and a worker is told not to reply just to acknowledge.

The lead sees a ledger line in each report (done, failed, running, waiting,
tokens). A running worker that produces nothing for 5 minutes
(`COGNITRIX_SWARM_STALL_SECONDS`) is flagged once and the lead is told.

## Quality gate and best of N
With `review` on, a finished worker's result is checked against its brief by
the person's Reviewer agent's model (the lead's model when there is none). A
result that fails is sent back once with what to fix. With `attempts`, the
same brief runs N times (optionally on different models) and a judge picks one;
the report names the pick and why.

## Workers that change files
Workers read the chat's working folders but cannot change files or run
commands unless their spec says `edit`. One editor works in the folders
directly. With several editors and a git repository as the working folder,
each gets its own worktree on its own branch
(`cognitrix-swarm/<swarm>/<worker>`), next to the repository, or inside it in
`.cognitrix-swarm/` (ignored through `.git/info/exclude`) when the server only
allows folders under the project. The worker's changes are committed when it
finishes, and the lead merges with Swarm (action `merge`), which refuses when
the folder has uncommitted changes and backs out on a conflict. Without a
separate copy (no git, the sandbox, a paired PC), editors work in the same
folders at the same time and only a file is taken in turns: a Write or Edit by
one waits while another working editor is changing that file
(`cognitrix/common/file_turns.py`). The holder is told at once (steered into
a swarm worker's running turn, otherwise a note on its next tool result) and
hands the file over with Done With Files as soon as it is finished with it;
the waiter goes on that moment. A holder's files are also free when its turn
ends. Two agents that would wait for each other are told straight away.
`COGNITRIX_SWARM_FILE_WAIT_SECONDS` (900) is only a guard against a holder
that never lets go. Team members answering an @all message together share
the chat's folders the same way.

A whole-file Write is refused when the file changed after this agent last
read it (versions per file, `_VERSIONS`/`_SEEN`), even when this agent made
the last change: a narrow Edit lands on the file without its author seeing
the rest, so only a Read of the newest version (or a whole-file Write)
brings an agent up to date. It reads again and writes on top. Claims are keyed by the real file where
the tools work (`file_key`: in the sandbox a chat folder and its copy are one
key; on a paired PC a relative path starts in the project's first PC folder,
case-insensitively; on this machine relative paths are resolved), and the wait happens before the per-path tool
lock in `agents/base.py`, so a waiter never blocks the holder.

### Where workers work
`SwarmRun.target` keeps where the lead chat worked when the swarm began
(its project, its paired PC but never a linked browser, and its sandbox
choice), and every worker turn, first or later, works there. Worktrees are
only made when workers work on this server's folders. A dependent editor's
worktree merges in the branches of all the work it waited for, also through
a part in between (builder, reviewer, builder); a look-only worker waiting on
unmerged branches gets a read-only copy with them in. Look-only workers carry
`read_only` in their tool context, inline task-run workers too, so the shared
sandbox refuses their Write, Edit, Bash, Coding Agent and copy tools.

### Plans
A plan is saved as `drafting` and only becomes `planned` once every part is
saved. Start checks the whole request first (Swarms still on, limits of
now, every kept part's agent still in the project, picked by id), and the
same request can be sent again after a failure (a part already left out
is out of every wait list too). Only then is the plan claimed in the
database (`planned` -> `starting`, a conditional update), so of two Starts
from two tabs or two server processes only one runs it. Drop (`POST
/swarms/{id}/drop`) claims `planned` -> `stopped` the same way, before it
ends any part. Start-up leaves `drafting`/`starting` rows alone for ten
minutes after their last change (another process may be writing them);
older ones are deleted (drafting) or become a plan again (starting). Only a
Project team's plan gets a roster on its card; the card edits the whole
brief, not a preview. `plan=true` is
refused inside task runs, and a Team chat whose project has fewer than two
agents gets no swarm tools and no account-wide fallback.

### Cleaning up
Cleanup, Merge and expiry ask git, not what was written down. Merge refuses
a copy with uncommitted changes and merges a branch with commits past its
start even when no changed files were recorded (the app stopped in between).
A repository that can't be reached is never taken as "the branch is gone":
expiry waits and a follow-up refuses instead of deleting. A copy whose leftover
changes cannot be committed (a hook, a full disk) is kept as it is; a branch
is kept while it has commits past its start, with its tip recorded. Expiry
only deletes a branch still at that tip (new commits start its clock again)
and only records the deletion when git did it. Cleanup, Merge, Discard and a worker asked
for more take the same lock (`_tidy_lock`), and Merge and Discard leave a
worker that is working again alone, so a working worker's copy is
never removed; merged, discarded or expired copies are made again from the
project for a follow-up. File handoff notes are advisory
(`runs.ADVISORY_SOURCES`): one the turn never read starts no new turn, and
Stop reaches the turn running in the worker's chat now. Team members are
keyed by agent id for file claims (names only in messages), and waits in a
circle of any length are told at once.

When a swarm is over (`_retire` -> `tidy_swarm`) its workers' copies go:
whatever a worker left is committed, the folder is removed, and the branch is
deleted unless it holds changes nobody merged yet (Merge still works from the
branch; Discard deletes it). A worker that changed nothing loses its copy as
soon as it finishes. A worker asked for more after that gets its copy back
(`worktrees.reopen`). At start-up `sweep` tidies swarms that ended while the
app was down and deletes kept branches older than
`COGNITRIX_SWARM_KEEP_UNMERGED_DAYS` (30; 0 keeps them). File holds of a
swarm are forgotten when it ends, and those of a team chat when its last
member's turn ends. A dropped plan leaves no folder.

## Limits
Per person, in Settings > Swarms (`SwarmSettings`): on/off, workers at once
(20), workers per swarm (100), how many may start without asking (5) and a token
limit per swarm (60,000,000). Above the "without asking" number the lead asks
the person with a question card, unless the message was sent with the Swarm
switch on. An admin can cap a person's workers at once and per swarm in
Settings > People. Server ceilings: `COGNITRIX_SWARM_MAX_CONCURRENCY` (40),
`COGNITRIX_SWARM_MAX_WORKERS` (200), `COGNITRIX_SWARM_MAX_TOKENS` (100,000,000).
A worker's turn is limited by `COGNITRIX_SWARM_WORKER_TIMEOUT` (1,800 seconds,
long enough for a full test run); inside a task run, by what is left of the
step's wait less 4 minutes to hand back. Every worker (chat or task run) is told
to wrap up at 80% of that time. Wrap-up notes only matter while the turn works:
one that arrives as the model gives its answer never asks it for another.

**Small hosts.** These defaults suit a well-sized server, not a small
self-hosted one. 20 workers at once means up to 20 worker turns in one process
(and, for editors, 20 git worktrees and possibly 20 coding agent CLI
processes), which can exhaust memory on a 2 GB VPS. Each worker may use 1,000,000
tokens before it is told to wrap up and 3,000,000 before it is stopped, and the
60,000,000-token swarm budget only stops *new* workers from starting: workers
already running finish their turns, so one swarm can spend past it. On a small
host, lower `COGNITRIX_SWARM_MAX_CONCURRENCY` (e.g. 2-4),
`COGNITRIX_SWARM_MAX_WORKERS` and `COGNITRIX_SWARM_MAX_TOKENS`; people's
settings are held inside those. Admins can also cap a person in Settings >
People, and each person can lower workers at once, the token limit per swarm
and the reader/editor caps in Settings > Swarms. Saved settings accept numbers
up to 100,000,000 or a ceiling set higher than that.

A worker always hands back what it did:
* **Cut off at its time limit or token cap**: an answer the turn already wrote
  (a "Summary:" or a long reply, e.g. a coding agent CLI that answered and then
  waited on a background command) is its result. Otherwise one plain model call
  (the Reviewer agent's or the lead's model, never the worker's own model or
  effort, not counted on its cap) writes its result up from the work this turn
  did: its own messages, tool calls and results; the brief alone is no work. A
  written-up result is **partial** (`cut_short`): the lead is told, and workers
  that depend on it fail ("cut short") instead of starting on missing work.
  Nothing done at all = failed.
* **Stopped by the lead or the person**: an answer already written counts as
  done. Otherwise what this turn had written is kept as `stopped_partial`
  (partial.md); a result an earlier turn gave stays apart and is never shown as
  this turn's. A stop that lands while a finished worker's result is being saved
  keeps that result and starts no retry, fallback or revision.
* **Coding agent CLIs** tell their tokens only once their answer is written, so
  past the cap they are not stopped (that would lose the answer) and not sent a
  note; they get no further turns.
* **Its own copy**: the result is saved first (`branch_state` 'pending'), then
  its changes are committed under the swarm's copy lock. While pending it counts
  as still working for scheduling, waits and reports (also after a restart, which
  commits it before anything else). Past 3 minutes its branch counts as failed:
  dependents fail instead of running on the old code, and a commit that lands
  later is recorded. Merge and follow-up messages wait until it is done.
A worker that hits a provider's rate limit is retried with a growing delay.

## In the app
* The composer's + menu has a **Swarm** switch: the agent is told to split the
  job, and may start workers without asking.
* A **Swarm card** in the chat and a **Swarm** section in the chat's right
  sidebar show progress and one row per worker (what it is doing, its summary,
  Open its chat, Stop, Merge), with Stop all.
* Stop all on an agent's page stops its swarms too.

## Team group chats
A message to the whole team (`@all`, `@team`, `@everyone`) is answered by the
members at the same time, each seeing the chat as it was. Their answers are
shown whole, one after another, and the team lead speaks last with all of them
in front of it (`teams/group_chat.py`).

## Swarm tasks
A task with **Run as a swarm** (`Task.swarm`, also on Create Task and Update
Task) gives its step agents Spawn Workers. Inside a task run the workers are
copies of the step's agent, the call waits for all of them and returns the
whole report, and their tokens count for the run. The run is an ordinary
durable task run, so it survives restarts and can be scheduled. When a step is
run again after a restart or a retry, workers that already finished keep their
results.

Chat swarms that were running when the engine stopped are picked up at
startup (`service.recover`).

## Measuring it
`cognitrix swarm-evals <email> --agent Assistant --jobs 4 --baseline` runs a
set of 20 jobs (`cognitrix/swarms/evals.py`: lists, multi-part jobs, best-of
jobs and small jobs that should not use workers) with and without workers, and
a judge model scores each answer. It makes real model calls.

## Project team
In a project chat with two or more project agents, the **Team** switch next
to the project chip in the chat box (`Session.project_team`, set with
`project_team` on a new chat's first message or `PUT
/projects/chats/{id}/team`) makes the chat's agent the lead of the project's
agents (`cognitrix/projects/team.py`). Every turn it is told who its team is
and how to run a feature: look at the code, plan with Spawn Workers and
`plan=true`, one part per team agent, `may_edit`, `depends_on` and review.
In a team chat a worker's role must be a project agent (or "self").

A planned swarm (`SwarmRun.status = 'planned'`, `project_id` set) only writes
its workers down. The Swarm card shows the plan: the person can give a part to
another project agent, change its job or leave it out, then **Start**
(`POST /swarms/{id}/start` with the changes, `service.begin_plan`) or **Drop
plan** (stop). Nothing runs before Start; the report comes to the lead as for
any swarm, and the lead merges and checks the work.

Worker chats of a lead chat in a project join the project (`project_id`, and
the lead's paired PC as `computer`), so they get its instructions, knowledge,
board channel and shared sandbox. A worker that may not edit only looks at
the lead's PC (`device_read_only`). Separate branches (worktrees) are made
only on this server; in the shared sandbox or on a PC the editors work in the
same folders at once, taking only the same file in turns.

## Workers with their own model, effort and tools

A lead does not have to hand work to a saved agent. Spawn Workers takes, per
worker, `instructions` (a short prompt: the worker becomes a temporary one,
made for this swarm), `kind` (research, extract, code, review, write, vision,
reason), `model`, `effort`, `tools` and `max_tokens`. Swarm (action "models")
shows the menu.

- **Models across providers** (`cognitrix/providers/catalog.py`): curated notes
  (size, tags, efforts) for each provider's models, filtered to providers with a
  working key and the person's rules (Settings, Swarms providers; an admin's
  list in Settings, People), with list prices from the usage price table.
  OpenRouter's copy of a model shows only when its maker can't be used. A
  model on another provider without a working key is refused.
- **Who picks**: what the lead wrote; else a saved agent's own model; else the
  person's model for that kind of work (Settings, Swarms); else the lead's
  helpers' model (its agent page); else picked by kind (readers go small and
  cheap, reviewers large and from another maker than the lead's). The lead's
  provider wins a tie, for its key and prompt cache.
- **Effort** follows the kind, clamped to what the model takes.
- **Tools** (`cognitrix/swarms/tool_sets.py`): sets (read, web, edit, code,
  computer, knowledge, artifacts, media) or names, never beyond the lead's own
  tools. Personal tools (Memory, Follow Up Later, Search Chats...) stay with the
  lead unless named.
- **Fallback**: a picked model that fails before using any tokens is dropped
  and the worker runs once more on its agent's own model; the card says so.

## Keeping workers cheap

- **Token caps**: 1,000,000 for readers and editors by default (Settings). At
  the cap the worker is told to wrap up; at 3x it (3,000,000 by default) an
  API-model worker is stopped and
  hands back what it did (see above); a coding agent CLI, which counts its tokens
  only after its answer, keeps that answer and gets no more turns.
- **Lean context**: workers get no saved memories, cards or awareness block,
  and temporary workers get a short prompt instead of the lead's.
- **Prompt cache**: the agent's own prompt is a separate cached block on
  Anthropic, the last tool gets a cache marker, and workers that share a prompt
  start a moment after the first so the cache is warm.
- **Fair budget**: cache reads count at their price (about a tenth) and a
  worker on a cheaper model counts less, scaled to the lead's model; the card
  shows about what each worker cost.
- **Shared fetch cache** (`cognitrix/swarms/fetch_cache.py`): WebFetch and the
  search tools keep public pages and searches in the swarm's folder for six
  hours; teammates get the saved copy, and each brief lists what is already
  fetched.
- **Structured summaries**: workers start with Summary (Answer, Key facts,
  Gaps); summaries shrink as swarms grow, many results are merged by a small
  model, and the lead can read a section or search a result instead of the
  whole file.
