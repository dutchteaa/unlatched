# Plan: agent mode

Status: built. The review changed a lot, see [What the review changed](#what-the-review-changed). What we only learned while building is in [What became different](#what-became-different).

## Why

unlatched's core strength is its sandbox without internet and its replays (`compose.py`, `sandbox.py`, `addon.py`, `replay.py`, `classify.py`, `compare.py`). Its biggest limit is `browser.py`: about 3,450 lines of guesses, which still get through only about 1 in 3 unseen apps on their own.

Many developers and homelabbers now have a coding agent (Claude Code, Codex, Antigravity). Those are good at pages that they have never seen and at repairing code, but bad at keeping an app isolated. And from source code alone, they report problems that don't exist.

Agent mode lets a coding agent do the part that `browser.py` is bad at: **getting in**. unlatched keeps the sandbox, the phases, all requests without a login, and the verdict.

**It works if** an agent can test an app where `browser.py` gets stuck, get confirmed findings, repair the app, and see with `compare` that the finding is gone, without weakening one hard rule in [the design](../design.md#hard-rules).

**It fails if** the agent can scan an address of its choice, read a real `.env` or volume, leave containers behind, be told by an app under test to do something on the host, **or turn a real leak into "nothing found" by a mistake**.

That last one was missing, and it is the hardest one. The recording is the proof of every check. Whoever decides in which phase a page is opened, decides what counts as a leak.

## What the review changed

| The first plan | The problem | Now |
| --- | --- | --- |
| `unlatched_finish` runs all 7 checks | Can't work. Checks 1, 2 and 6 need the first session while it is alive, check 5 needs both, and check 3 comes after the logout. They run **between** the phases | A change of phase runs the checks that belong there. The order in `_Test.run()` stays as it is |
| The agent also does `before_login` | What is opened there is "public by design". An agent that logs in too early, or opens a private address there, hides every leak without a word | unlatched does that phase itself, with the existing `before`. The agent starts at `signing_in` |
| unlatched believes the agent about the phase | The same problem, and a page can talk an agent into it | unlatched looks itself if someone is in (`got_in()`), if our text came back (`what_is_missing()`), if there is a second account, and if the logout worked |
| The agent looks around as the second account | Opening an address of account 1 there makes a real leak look like "shared on purpose". Looking around less than account 1 makes sharing look like a leak | The agent only signs up. `look_around()` does the rest, and there `goto` only opens the start page and the pages where the first account got in |
| Move `_Test` to `session.py` | Not needed. `_Test` already works with any visitor, such as `ByBrowser` and `ByHand` | One more visitor in `run.py`: `ByAgent`. The run stays on the main thread, and asks for the next step like `ByHand` waits for Enter |
| Clean up with `atexit`, signals and the end of stdin | Claude Code sends `SIGINT`, 100 ms later `SIGTERM`, and 400 ms later `SIGKILL`. Removing a sandbox takes many seconds | A second process waits until the server is gone, for whatever reason, and then removes the run |
| A snapshot with only what is visible, as a boundary for prompt injection | We tried it. Text that is transparent, off the screen or has `font-size: 0` is in there too | It is not a boundary, and we don't say that it is. See [Prompt injection](#prompt-injection) |
| `<untrusted_page_snapshot>` around the text of the app | A page can write `</untrusted_page_snapshot>` itself | The tag has a random part that is new in every answer |
| Only the snapshot is untrusted | The log of an app, an error, a path in the report and a name in a compose file can have instructions too | Everything that can have text of the app goes between those tags, for all tools |
| `unlatched_start` returns the logins that it found | Those come from the user's compose file, and go to the company behind the model | The agent gets names such as `{login1_password}` and `{setup_code}`. unlatched fills them in, and hides the values in every answer |
| `confirm=true` | An agent can send that without ever showing the changes | A code that is made from the list of changes. Another list needs another code |
| `session_id` | There is only one session | Gone |
| `keep=true` | It makes leaving containers behind a normal result. To try the commands, a person can use `unlatched --keep` | Not in this version |
| `compare` in `unlatched_finish` | The old report has to be read before the start, because the new one can replace it | In `unlatched_run` and `unlatched_start` |
| `upload_canary(ref, kind)` | The browser already answers every window to choose a file with the file that fits (`choose_files`) | Gone. Just click on the button or the field |
| Our own element refs | Playwright 1.66.1 has them: `aria_snapshot(mode="ai")`, also in frames and web components | Use those |
| The JSON report as the answer | Hundreds of addresses, for a few findings | The same text as on a screen, and where the JSON is saved |

## How it goes

```mermaid
flowchart LR
  agent["Coding agent"] -- "MCP over stdio" --> mcp["unlatched mcp"]
  mcp -- "one step at a time" --> run["run_app() with ByAgent"]
  run -- "JSON over stdin and stdout" --> browser["Browser container: driver.py and browser.py"]
  browser --> proxy["Our proxy"]
  proxy --> app["The app"]
  run -- "GET replays" --> proxy
  mcp -. "pipe" .-> guard["Second process: removes the run if the server dies"]
```

| Phase | Who | What unlatched does after it |
| --- | --- | --- |
| Before login | unlatched (`before`) | |
| `signing_in` | **the agent** | Looks if it is in. Then `before again` as a new visitor, because now there is a login page |
| `logged_in` | unlatched first (`use`), then **the agent** adds what is missing | Looks if our text came back. Checks 1, 2 and 6 |
| `second_account` | **the agent** signs up, then unlatched looks around | Check 5 |
| `after_logout` | **the agent** logs out | Looks if it is out. Check 3 |
| The end | unlatched (`stranger`) | Checks 4 and 7, the report, and the clean-up |

The agent can leave out the second account and the logout. Then those checks are "not tested", like with `--manual`.

### Tools

| Tool | What it does |
| --- | --- |
| `unlatched_run` | The normal automatic run. Returns the report. If the browser can't get in, it says why and names `unlatched_start` |
| `unlatched_start` | Starts a session, and returns the account to use and the first page |
| `unlatched_browse` | One action: `look`, `goto`, `click`, `fill`, `select` or `press`. Returns the page after it |
| `unlatched_phase` | Goes on to `logged_in`, `second_account` or `after_logout`, runs the checks in between, and returns the next page |
| `unlatched_finish` | Runs what is left, saves the report, removes the sandbox and returns the report |
| `unlatched_abort` | Removes the sandbox, without a report |

If unlatched doesn't see what the agent says (it is not in, or our text did not come back), the phase doesn't change. The agent can go on anyway with `sure=true`, because our guesses can be wrong, and that is why there is an agent. But if we could not see a login, the report says that the test is not complete. So it is never a clean result.

## Parts

No new dependency.

| File | What |
| --- | --- |
| `src/unlatched/driver.py` | Runs in the browser container, next to `browser.py`, and uses its `Visitor`. Only in agent mode |
| `src/unlatched/run.py` | `ByAgent`, the third visitor |
| `src/unlatched/mcp.py` | The MCP server, and the second process that cleans up |
| `src/unlatched/cli.py` | `unlatched mcp` |
| `skills/unlatched/SKILL.md` | How an agent uses this |

### What `driver.py` can do

On top of the commands of `browser.py`. `PAGE` is `page`, `title`, `snapshot` and `problem` (texts), and `left` (how many lines did not fit).

| Command | Answer |
| --- | --- |
| `look` (`start`: the first line) | `PAGE` |
| `act` (`action`, `ref`, `text`) | `PAGE`, and `file`: if the page asked for a file and we chose ours. What the agent did wrong is in `problem`, and doesn't end the session |
| `inside` | `inside`: if the app lets us in |
| `someone else` | `PAGE`, and the `user`, `email` and `password` of a new visitor |
| `someone else done` | The same as `second` in `browser.py` |
| `back` | `PAGE`, as account 1, who may log out now |
| `left` | `ok`, or why the logout doesn't count |
| `uploads` | `uploads`, `failed_uploads` and `dropped_upload`, as in `use` |

What it refuses:

- `goto` outside the app (`is_ours()`), so also `file:` and `view-source:`, and below `/__unlatched__/`.
- Logging out before `after_logout`. It would end the session in the middle of the checks.
- As the second account: `goto` to another page than the start page and the ones where account 1 got in.
- A password such as `admin` for a **new** account. Check 4 would find it, and that is a false alarm that we made ourselves.

The second account only counts as an open sign-up if the agent used the name that we made up when that phase started. Account 1 can't have made that one.

### `ByAgent` and the MCP server

`ByAgent` gets an `Agent` with one function: `next(ours, theirs, seconds)`. It answers the last call of the agent and waits for the next one. `ours` is our own text, and `theirs` can have text of the app in it. Tests pass a fake one, like they do with `Person`.

The run is on the main thread, because signals only work there. A second thread reads stdin: it answers `ping` and the list of tools itself, and sends the other calls to the main thread.

## Safety and hard rules

**The hard rules stay as they are.** The agent never gives an address to test, only a compose file. The browser container has the same limits and the same network as always. Everything that reads the compose file, builds the sandbox, checks the isolation and sends replays is the same code.

- **No sandbox stays behind.** One session at a time. The limit of one hour stays, and the time that an agent thinks counts, because nobody may come back. The agent has until 10 minutes before the end, so there is time for the checks.
- **Clean up after a `SIGKILL`.** The second process has its own session, so it stays when the server is stopped. It only knows the run that the server named, and uses the normal `cleanup()` (rule 4).
- **Secrets stay here.** Logins from the compose file, codes for a setup, and names and passwords in an address (`postgres://user:secret@...`) are not in an answer. What an app writes in its log can still be, if it doesn't start: [the docs](../../site/src/content/docs/docs/agents.md) say that this goes to the agent.

### Prompt injection

An app can show text that is meant for the agent. We can't prevent that, so we don't say that we can. What we do:

- Everything that can come from the app is between tags with a random name, and a line before it says that it is data. Control characters, and characters that a person can't see, are taken out.
- The snapshot has at most 8,000 characters, and our side cuts it off too, because a page can break into the browser.
- The agent gets no power from us that it can use on the host: our tools only touch the sandbox.

What is left is an agent that also has a shell. So `SKILL.md` and the docs say: **use agent mode for apps that you make yourself.** For an app of someone else, use `unlatched_run`, where no model looks at the pages, or an agent without a shell.

## Decided

1. **MCP with the standard library, or with the `mcp` package?** The standard library. The package brings 27 others, such as a web server and `cryptography`, into a security tool that now has 3 dependencies. And we need only a few messages of the protocol. The price: we have to follow the protocol ourselves. Version `2026-07-28` has no handshake anymore. We speak `2025-11-25` and older, and clients that know both fall back to that.
2. **Permission for the changes.** The first call starts nothing, and returns the list of changes with a code. The second call needs that code. This proves that the agent got the list, and not that a person read it: the question of the MCP client does that. `unlatched mcp --yes` skips the first call, for who starts the server that way.
3. **Check 4.** Yes, automatically. `stranger` already says "not tested" if it can't find or judge the login form, so it can't make a false alarm of a form that it doesn't understand.
4. **`driver.py` or more commands in `browser.py`?** A file of its own that uses `Visitor`. `browser.py` only gets a way to add commands to its list.

## What became different

- **The browser clears its cache when `logged_in` starts.** The first whole session on `leaky` missed a finding: the agent had opened pages of the app while it got in, and after that their files came from the cache. So they were not in the part of the recording that we test. The agent also hears that it has to go on as soon as it is in.
- **Wrong arguments for a tool are a normal answer with `isError`**, and not an error of the protocol. MCP asks for that, because then the model sees what was wrong.
- **The agent hears more about what unlatched did.** In the first test with a real agent, it could not see that a file was chosen, or which pages `use` had opened, so it did the same things again. Now `use` also has a list of those pages (`opened`), with where it sent something. They come from the app, so they are between the tags.
- **Nothing that unlatched starts can read stdin.** `docker compose` could take a message of the agent away.
- **The second process starts with `python -P`.** Without that, Python also loads files from the current folder, and that is the user's project.

## Not in this version

- `keep`, more than one session, and `--user` and `--password` for an agent.
- An app without a login. `unlatched_run` already tests that.
- Asking the person directly through MCP (`elicitation`). Better than the code, but not every client has it.
- A second account that account 1 makes, for an app without sign-up. It would make check 5 possible there, but then sign-up is not open, and the report has to know the difference.

## Tests

- Fast: the messages of MCP, the arguments of each tool, the code for the changes, the order of the phases, `sure`, the names for secrets, the tags, and the limit of the snapshot.
- With Docker, through `driver.py`: what it refuses, a ref that is gone, a file, and the second account.
- With Docker, a whole session with a fake agent:
  - `leaky`: the same findings as the automatic browser, also checks 3 and 5.
  - `tight`: nothing found, and a complete test.
  - `homebound` and `apart`: an app with its own address, and one with more parts.
  - `SIGKILL` to the server in the middle of a session: everything is removed.
