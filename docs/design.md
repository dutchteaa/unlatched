# The design of unlatched

How unlatched works, and why. The hard rules always win. To work on it yourself, start with [CONTRIBUTING.md](../CONTRIBUTING.md).

Find out what your self-hosted apps leave open, before someone else does.

`unlatched docker-compose.yml` starts an app in an isolated sandbox, signs up and clicks around in it with an automatic browser, then replays those requests without a login and reports what still answers. It is for homelab users deciding whether to trust an app. They have no API spec and no security background, so never ask them for either.

## Hard rules

These protect the person running the tool. Don't work around them, even to make a test pass. If one blocks you, stop and ask.

1. **Only test what we started.** Requests go only to containers from the current run. There is no option to scan a URL, IP address or running app, and we don't add one.
2. **Never run the user's compose file directly.** Build a new one from an allowlist of keys (see Sandbox).
3. **Never touch their real data.** Don't mount their folders, reuse their volumes or load their `.env`.
4. **Only delete what we created.** Everything gets the label `dev.unlatched.run=<run-id>` and a name that starts with `unlatched-<run-id>`, and cleanup looks at both. A label alone proves nothing, because an image can have one too. `unlatched clean` only knows the runs that have a folder in our own state folder: each run makes that first and removes it last. Volumes from an image's own `VOLUME` line don't get the label, so remove containers with `docker rm -f -v`. No `docker system prune`, ever. That folder also keeps the ID of the Docker where the run is (`docker-id`). If we find nothing while another Docker is selected, or can't see which one it is, keep that file, or the run is forgotten. Only a network with our name and label proves that this is the right Docker, whatever its ID is. A clean-up may never hang on that ID.
5. **Listen on `127.0.0.1` by default.**
6. **Replay only GET and HEAD.** Never replay login, logout or anything that writes.
7. **Never call an app "safe" or "secure".** The best result is "Nothing found in the N requests we tested". Always show what was skipped.
8. **Keep real findings out of this repo.** It is public. No names, paths or details from real apps in code, tests, commits or docs. Test apps are generic and written from scratch.

## How a run works

The user answers one question and gets a report. By default, a browser in the sandbox does the work:

1. Read the compose file, show what will be removed or changed, and ask to continue (`--yes` skips the question).
2. Start the app.
3. **Before login:** open the start page and the login and sign-up pages. Anything loaded here is public by design. If the app starts with a setup, do this once more after the setup, as a new visitor: only then does it have a login page.
4. **Logged in:** log in, sign up or finish a setup page (see Getting in). Then create something with the canary (see Checks), upload the canary files and click around.
5. Run the logged-out check while the session is still valid. Then sign up a second time, let that account look around, and run the check for other accounts. It needs both sessions, so it also comes before the logout.
6. **After logout:** log out. Run the logout check.
7. **As a stranger:** come back without the account, and try to log in with a few well-known logins.
8. **Login by header:** ask for a few private pages without a login, with headers such as `Remote-User` and `X-Forwarded-For`.
9. Print the report, save it, and remove everything.

If the browser can't get in, say so and let the user do steps 3, 4 and 6 in their own browser. Remove its container first (`remove()`), or it can keep using the app. `--manual` does that from the start. Step 7 and the second account are then "not tested". In that mode they press Enter after each step and must use a private window: browsers share cookies between all ports on `127.0.0.1`, so cookies from their other apps would reach the sandbox and be recorded. Warn if the first request already has cookies. If the app started with a setup, ask for one more step: open the login page in another browser, because it did not exist before the login. What that browser opens is public, so in doubt use nothing of it (`by_a_visitor`): not if it has the name of the first browser, sends a cookie at once, has something of our session, or opened a page that doesn't open without a login. Over SSH, show the `ssh -L` command that brings the address to their own computer, instead of listening on another address (rule 5). For an app without a login, the text of the steps says what to do, and there is no check or question of its own.

Without a terminal to ask questions in, a failed login is a failure (exit code `2`), never a clean result. The same goes for an incomplete run — nothing behind the start page, every protected page the same with and without a login (`nothing_private`), a crashed part, `https://` addresses or internal container addresses (a name without a dot, or an IP) that didn't load, or a run that stopped early (time up, browser or proxy stopped, recording full, pages that we can't unpack, or the app stopped answering or started to refuse everything) — also with a terminal.

With a coding agent, the order stays the same. See [With a coding agent](#with-a-coding-agent).

Not included: a web UI, replaying POST requests, linting compose files (other tools do that), CVE lookups.

## Getting in

The automatic browser tries this, in this order:

1. The login from `--user` and `--password`, and then nothing else. Without those: the logins from the compose file and `--env-file`, except for databases and mail, and a password that the app made up and printed in its log. Read the log of each container on its own (`find_logins`), and skip a database or mail by the name of its service, unless that is the one we open.
2. A login that the app already filled in.
3. Sign up. This can also be a setup of several pages, which asks to choose something first, starts the app again, or wants a code from a file (see Sandbox). Its address can also be after a `#` (`/#/setup`). Wait for a restart. If the app answered a sign-up (below `500`, and no `429`), don't send the same form again.
4. A few well-known logins, such as `admin` / `admin`.

- Some apps want a new password right after the first login, or also a new name. Choose them, and use only those from then on, because the old ones don't work anymore.
- Others want something else first, such as to accept their terms, and forget the login if you open another page. So `finish_login()` does that step before we look if we are in. Never decide by the words that this is such a step: look if there is nothing to fill in, and only a few things to press that the login page didn't have. The words only choose between two buttons, and if they don't say it, press neither. Never tick or press something that `DANGER` matches. It never decides that we are in. After a refused login it does nothing, except after a `403`, because some apps answer the right login with that.
- **Are we in?** Compare the start page with what a new visitor gets. Keep that visit out of the recording.
- An error (no answer, `429`, `5xx`) on our page or on the visitor's is no proof that we are in, and neither is a very small page on ours (`is_small()`). It is also no proof that we are out. Then wait and compare again.
- A small page can be a message such as "You are blocked". Never decide that by its words: there are always more words, and more languages. Look for a fact (`proves_login()`): "Log out" (`SURE_LOG_OUT`, so not `"Salir"`) in a menu that only we have, or a link that we can open while a visitor has to log in there. A page with something new to fill in is no message: many apps start with a small setup page.
- A link with "log in" in it doesn't prove that we are out: "Login settings" is for who is in. It does prove it if we still get all buttons and links to log in that a visitor gets, and so does a page where you can only log in.
- **"Can't tell" is never "no".** `got_in()` remembers it in `unclear`. Then a login doesn't count as tried or refused, and the line of that check says `"not tested: the app did not show if ..."`. Like every single check that is not tested, this doesn't change the exit code.
- `open()` in `browser.py` waits for a `429`, `502` or `503`, also if only a file of the page got one, and then opens the page again. It follows `Retry-After` and `RateLimit-Reset`, up to 60 seconds in total for each visitor. If the app says how long, there are 120 more for all visitors together (`LONG_WAITS`). A file that never worked can be turned off, so don't keep waiting for it. But if one that worked before still gets a `429` after that, the page counts as an error. If the login or sign-up itself gets a `429`, wait in the same way and send it once more (`may_send_again()`). But look if we are in first: a page can send other things too, such as statistics, and whoever is in finds no login page anymore. `has_login()` tells which request had our login in it. If we can't see that, for example because the page hashes the password, a `429` on anything that the page sent makes us wait.
- If the app counts our requests, load its files for everyone only once for each visitor (`keep_files`). Only a file that the app calls public and that is older than the run, never a page. A new visitor starts with none, or the file is not in the recording.
- Some start pages are the same for everyone. Then compare the page where the login brought us, and be more careful there: a page about a wrong password can also look different for a visitor. In step 7, that would be a false alarm.
- A page with a password field is a login page, unless you can also log out there. Then the field is for something else, such as a new email address. An app can have "setup" in its name, so in a setup a form with one password and a button to log in is a login page too, or we never find its sign-up link.
- Look for a normal login form everywhere first. Only without one: a login form in a same-origin iframe, or a two-step login that asks for the name or email first (wait up to 2 seconds for the password field; without one, the login doesn't count as tried). A login without a password never counts (mark unclear and forget cookies and storage). A sign-up without one only counts if we can log out and a visitor can't, on a page that is no message and asks for no code or email. A setup code counts as a password.
- The browser can also read Dutch, German, French and Spanish pages. The new languages may only add coverage, never block English: non-English words use whole-word boundaries (`words()`) except glued parts not in English; for buttons of our own form and links, only `UNSAFE` counts; "close", "back" and menu words only match the whole text (or clearly "back to ..."); loose add buttons need a clear pattern.
- Icon-only buttons are only clicked after controls with words, using safe clues (`hint`), and never if a clue matches `OTHER_ICON` or `DANGER` (for forms we filled ourselves and links, only `REMOVES` or `LOG_OUT` on icons; on words, `UNSAFE` or `LOG_OUT`).
- Many apps are made of web components. `innerText` and XPath don't look in a shadow root, and the words of a button can be outside of it. So read the words of a page only with `TEXT_OF` (`textOf`, `deep`, `outside`), or we press buttons that we can't read, such as one that deletes our account. A closed shadow root stays unreadable for every script.
- A form without a button is sent with Enter in the last single-line field we filled in, never if that could press a button we leave alone. Text fields without a form work the same way (a nearby button first, or else Enter).
- A setup can start with only a button, such as "Get started". `starts_setup()` allows that only in a setup and on the page where the app itself sends a visitor, because many apps show their normal page on an address that we choose. Never with a login on that page, or with a button that restores or imports something (`RESTORES`). A link only counts if its words say that it goes on.
- On a page of a setup without anything to fill in, `DANGER` counts for a submit button too, also in `is_sign_up()`. With a field to fill in, only `UNSAFE` counts there. `RESTORES` only puts a submit button last, so if it is the only one, we press it: "Run migrations" is a normal step of a setup.
- If the same filled-in sign-up form comes back and nothing was sent, the page itself refused it. Don't send it again (`is_filled_in()`).
- When getting in fails, `browser.py` returns fixed reasons (`VERIFY_EMAIL`, `CAPTCHA`, `ONLY_ERRORS`, `TOO_MANY_REQUESTS`, plus `NO_LOGIN`, `NEED_CODE`, `NO_START`, `BAD_LOGIN`) matched by `LOGIN_ADVICE` in `run.py` ("Could not verify" or a password line after login is not email verification). If the browser itself failed or stopped, that is our problem (`OUR_PROBLEMS`): give no advice about a login. Every run starts with an empty app, so never say that waiting before a new run helps against `TOO_MANY_REQUESTS`. unlatched doesn't solve captchas (an answer, a picture or a sum) and leaves recognised captcha fields empty; an ordinary checkbox ("I am not a robot") only gets ticked if the form marks it `required`.
- If every page that we opened gave an error, a `4xx` too, the reason is `EVERY_PAGE_FAILED` with the first status, and never "found no login". Some apps refuse the name `127.0.0.1` like that. A login page with a `401` or `403` is still a login page, and so is one on an address that we guessed (`login_page`), also if no page leads to it. What our own proxy blocked is no error of the app.
- Some pages say "One moment, please" before they send their form. So if nothing went out after the button of a form to get in, wait up to 3 seconds for it (`is_silent()`), but only once for the same form and button: the page can also have refused it. Something new to fill in is the next step, and needs no request. A form without a field never counts, because then it can be any button, such as an icon in a menu. If no form to get in sent anything, the reason is `NOTHING_SENT`, also with `--user` and `--password`, because then the app never saw that login.

### An app without a login

We can't prove that an app has no login, so never say that. Only say what happened: we found no login, one visitor saved something, and another visitor saw it. That is still true if there is a login that no page leads to.

- `enter` says `no_login` only if nothing made us doubt (`in_doubt()`): no login that we know, no code for a setup, no captcha, no sign-up form that we sent, no page with an error, no `401` or `403`, and nothing that did not load, because the login can be in that part.
- Then `use` makes things, and `visit` looks around as a new visitor for at most 60 seconds. It has to see our text on a page, and not only in its address.
- On every page that one of them opens, `watch()` looks for a login: words and icons about logging in or about an account, also in a closed menu, and a field for a password. One sign is enough to say nothing. The name of a company is only a sign if it is about a login (`is_other_login()`): on its own, after a word such as "with", or with an address such as `/auth/...`. "Microsoft Office" can be about files. Never name a field for a key or a token as the place where you can turn a login on. A field for a password is only fine if it can't be a login (`can_be_login()`): it asks for a new one or has three other fields next to it, and never with a field for a name or an email address.
- In doubt, or if the time is up, there is no proof. Then it stays "found no login or sign-up page", with exit code `2`.

### Looking around

- **Pages.** Open at most 4 of each kind, because a calendar or a long list never ends. `page_of()` tells what one kind is: only another number, code, search, order or language is the same page. A plain word after the `?` is another page (`?page=users`), because some apps have all their pages on one address. Not for a name such as `action` or `do`: better not open everything that does something. Pages with the canary go first, then one of each kind.
- **Closed menus.** Open at most 8 menus on the start page for their links (`open_menus`), and press nothing in them. The main parts of the app go first, and settings and the account come later. The second account opens the same menus, or what an app shares on purpose looks like a leak. The visitor before the login does it too, but last, after the search for the login and the other pages for visitors.
- Read the links of a page before and after we make something, because some are only there while it is empty. After a button that makes something, wait until the page shows something again: leaving too early can stop the app halfway.
- Choosing the next page has to stay fast, also with hundreds of links on each page: no sorting of all links for every page. There is a test for the time.
- **Buttons to add something.** The same word on another kind of page is another button, so press it there too, up to 4 times. The one that is on every page, such as in a menu, comes last and only once. In all, a button is pressed again at most 8 times for the same place in the page, whatever its words are.
- **Forms that the app doesn't take.** Send each form with our own text first, because then a leak is easy to see. Only if nothing was sent, or the answer was a `400` or `422`, fill it in in another way and send it once more (`choose()`): a number in a field for an amount, and something from a list. A list can also make what we typed, and that goes first.
- If a click opens a small menu, use up to 3 buttons in it that add something. The rules for what we never click count there too. Its links are for later, like all other links.
- An introduction can lie on top of a page, and then we would only look in that dialog. `close_tour()` closes a dialog with only something to read, with a button in that dialog. One with a field, a file or a button that adds something stays open, because some apps show a whole page in a dialog.
- **Big text fields without a form**, such as the one for a new note: put our test text in each of them once (`use_loose_texts`), and press the button near it that saves. Never in a search field or over a text that is already there.
- **Uploads.** A file counts only if the app took it: a request with our file in it got an answer below `400`. That can also be a `200` with an error on the page. If only our text was in it, or if we saw our file or text in one message of a live connection, we can't tell, so it counts as nothing. Our text alone only sets the file aside, because some apps save the text first: if the page sends the file after it, the answer to that one counts. If the page broke off the request with our file before there was an answer, such as by opening another page, we can't tell either (`dropped`): the screen says so, and the report doesn't say that every upload failed. Everything else failed: refused, not sent, a lost connection, or sent in parts over a live connection.
- If the app took no file on a page, but it did take our text there after that, try the file once more. Some apps only take a file if there is something that it can belong to.
- Read all of `accept`, and choose the file that fits (`files_for()`). If none does, still try the one that looks the most like it, because an app can take more than it says. If an address refused all files that we have for a field (`no_files_at`), choose nothing more for that field. Go by the address and not by the button, because the same button can send to another place on another page. After we made something, forget this once for each address.
- **Logging out.** The words in an open menu are not those of the menu itself. If the button did nothing, open the address of a logout link. Only say that the app still showed private pages if it really got a request to log out: an address with a word such as `logout`, or a `DELETE` with `session`, `login`, `token` or `auth` in its address. Otherwise it is `"we could not log out"`. Without a normal page after it, it is `"the app gave no normal page after the logout button"`, and without a button or link `"found no logout button"`.

### With a coding agent

`unlatched mcp` is an MCP server over stdin and stdout. A coding agent does what the browser is bad at, which is getting in (`ByAgent`, `driver.py`). [The plan](plans/agent-mode.md) says why it works like this.

- **The recording is the proof, so the agent doesn't decide what it means.** unlatched opens the pages before the login itself, because all of those count as public. It looks by itself if the agent is in, if our text came back, if there is a second account and if the logout worked. If it can't see a login, the agent may go on with `sure`, and then the test is not complete.
- The checks run between the phases, as always. After the agent is in, `use` does its normal work first, and the agent adds what is missing. For that it gets the list of pages that `use` opened, between the tags, because those addresses come from the app. Always do `before again`, because an app that needs an agent is one where our guesses about a setup fail. Before `use`, the browser clears its cache: the agent can open pages of the app while it gets in, and a file that comes from the cache after that is not tested.
- As the second account, the agent only signs up. It may not open an address that it knows from account 1, or a real leak looks like sharing. `look_around()` does the rest. That account only counts as an open sign-up if it has the name that we made up at that moment.
- The agent can't log out before its phase, and can't choose a well-known password for a new account: check 4 would find that one.
- It never gets a login from the compose file, or a code for a setup, but a name such as `{login1_password}`. `ByAgent` fills in the value, and takes it out of every answer.
- **Everything that can have text of the app is between tags with a new random name**, for every tool. Also errors, logs and the list of changes. That is a mark and no wall, so never say that it stops prompt injection. What a person can't see on a page can still be in the snapshot.
- Nothing starts before the agent got the list of changes: it has to send back a code made from that list, except with `--yes`.
- `run_app` stays on the main thread, because signals only work there. Nothing but messages may go to stdout.
- An MCP client can kill its server within a second, and cleaning up takes longer. So a second process (`Options.started`) waits until the server is gone, and then removes that one run. The time that an agent thinks counts for the hour, and it has to stop 10 minutes before the end, so there is time for the checks.

## Stack

- Python 3.12+, `uv`, `typer` for the CLI, `httpx` for replay, `pyyaml` to check the raw compose file, `pytest`, `ruff`. Ask before adding a runtime dependency.
- Docker through the `docker` CLI with `subprocess` and argument lists. Never `shell=True`.
- mitmproxy runs as a container, pinned by digest, with our addon mounted read-only. It is not a Python dependency.
- The automatic browser is Playwright's own image, pinned by digest, with our script mounted read-only. It is not a Python dependency either. The image lacks Playwright's Python library, so we download that once, check its hash and mount it too. Don't install it in a container: containers can't always reach the internet, for example with a VPN on the host.
- Linux only (on Windows itself, `cli.py` prints one sentence and exits `2` before importing Linux-only code). License: MIT.

```bash
uv sync
uv run unlatched path/to/docker-compose.yml
uv run pytest -m "not docker"   # fast, run after every change
uv run pytest -m docker         # needs Docker, run before every commit
uv run ruff check . && uv run ruff format .
```

## Layout

```
src/unlatched/
  cli.py        commands and prompts, no logic
  run.py        one complete run, by the automatic browser, by hand or by a coding agent
  mcp.py        the MCP server for a coding agent, and what cleans up if that is killed
  compose.py    read the compose file, build the sandbox version (pure functions)
  sandbox.py    start, wait until ready, clean up
  addon.py      mitmproxy addon, standalone: it runs inside the proxy container
  lookups.py    DNS server, standalone: it runs inside its own container
  automatic.py  start the automatic browser and give it commands
  browser.py    automatic browser, standalone: it runs inside the browser container
  driver.py     what a coding agent can do in the browser, next to browser.py in that container
  record.py     load recordings and DNS lookups, split requests by phase
  replay.py     send requests with, without and with old credentials
  classify.py   decide what a response means (pure functions)
  well_known.py the fixed list of addresses for check 6 (pure functions)
  login_headers.py the fixed list of headers for check 7 (pure functions)
  compare.py    read an earlier report and compare with it (pure functions)
  report.py     terminal, Markdown and JSON output
  help.py       the file to share when the automatic browser can't get in (pure functions)
tests/
  apps/leaky/      small app with bugs for checks 1 to 6
  apps/tight/      the same app done right. In trusting.yml, it believes a login header;
                   in https.yml (HTTPS=1), it only speaks HTTPS
  apps/sealed/     small app that only speaks HTTPS, with a test-only self-signed certificate
  apps/awkward/    no bugs, but hard for a browser to use
  apps/crowded/    no bugs, has all its pages on one address, and its logout and one of its pages
                   only in a menu. With open.yml, it has a few bugs. In shared-plans.yml,
                   everyone sees all plans on purpose; in leaky-plans.yml, you can open the plan
                   of someone else by its number
  apps/setup/      no bugs, needs a setup first and then starts again. In secret.yml,
                   that setup asks for a secret from a file
  apps/lobby/      no bugs, wants a new password first and hides if you are logged in
  apps/homebound/  only works on its own address on localhost
  apps/apart/      a page, an API on another port, and two ports that the pages don't use
  apps/homemade/   a tiny app built from a Dockerfile, with no `image:` line
  apps/parts/      no bugs, made of web components, and its setup starts with only a button
  apps/picky/      nobody can get in; repeats settings and input, for tests of help.py
  apps/tiny/       for the tests of the sandbox and the recorder
  data/            an earlier report on `leaky`, for the tests of `--compare`
  in_parts.py      runs tests in parts at the same time, for the slow ones on GitHub
  test_agent_mode.py  whole sessions with a fake coding agent
  test_logins_in_logs.py  tests for finding logins in container logs
skills/unlatched/  tells a coding agent when and how to use unlatched
server.json        what the MCP registry shows
docs/plans/        ideas that were worked out first, and what became different
docs/              this file (design.md), the page on PyPI (pypi.md) and the design of the website
site/              the website and the docs, see site/README.md
```

Waiting for the user goes through a function passed in as an argument, so tests can run the whole flow with `httpx` in place of a person.

## Sandbox

This network setup was tested on Docker 29.10 and works:

- The app's networks are `internal: true` **and** use the driver option `com.docker.network.bridge.gateway_mode_ipv4: isolated`. `internal` alone is not enough: the app can still reach services on the host through the bridge address.
- The proxy container joins the app's network plus a bridge network without masquerading (`PORT_NETWORK`), and is the only one with a published port. So it gets no answer from the internet, but it can still send something. It runs `mitmdump --mode reverse:http://<service>:<port> --set keep_host_header=true`.
- **The proxy never trusts a name.** It is also on a normal network. If the app stops, Docker forgets its name, and a DNS server on the user's network can know their live app by that same name. So the proxy only asks our DNS server, like the app. For every request, the addon looks up the container itself, and only accepts an address inside the network of the app. It connects to exactly that address, and to nothing else. If anything is unclear, it doesn't connect. Look it up every time, because an app that starts again can get another address. `connection_strategy=lazy` keeps mitmproxy from connecting by name before that, and an app with HTTPS from waiting for a silent connection. Set it only on the command line (`add_proxy`): the addon could only do that when mitmproxy already listens.
- The proxy refuses connections from the containers of the app, except from the automatic browser (it asks Docker which container has the address, and refuses IPv6 unless Docker says it is our browser), so the app can't write into our recording and make a private page look public. It passes uploads on in parts (`requestheaders` handles every check; `request` runs after the upload reaches the app), except packed uploads with `Content-Encoding` which stay in memory. A refused request with a body is ended without an answer, because mitmproxy would first keep the whole body in memory.
- While the automatic browser works, the proxy also refuses everyone from outside, except our own requests (`only_browser`): one request of a stranger can make a private page look public. `let_people_in()` opens the door (only with a `POST`, because an app can choose where our replays go) when the user takes over, and after the test with `--keep`. With `--manual`, it is open from the start.
- With the door open, the proxy refuses requests from other websites (`from_another_website`): with an `Origin` or `Referer` that isn't `localhost`, `127.0.0.1` or `[::1]`, with `Sec-Fetch-Site: cross-site`, or with `Sec-Purpose` on a page that nobody asked for. Look at `Origin` first, because Chromium sends no `Sec-Fetch-Site` with a WebSocket. A closed-off frame of the app itself looks the same as another website, so it is refused too.
- The automatic browser joins only the app's network, so the pages it opens can't reach the internet or the host either, and its pages can only open localhost (through our proxy), never a container directly. Chromium runs with `--force-webrtc-ip-handling-policy=disable_non_proxied_udp` so video calls can't reach containers directly. It asks our DNS server too (`--dns`), and `load_lookups` leaves those questions out. It opens the same `127.0.0.1` address as the user would and goes through the same proxy. Only an app that needs its own address on localhost gets that one instead (see below).
- A page can break into the container of the browser. So `automatic.py` reads at most 10 MB from it, keeps 1 MB of its errors, and treats an answer or a step in another form (`is_answer`, `is_step`) as a browser that stopped. A new answer in `browser.py` has to be in `ANSWERS` too, and a new kind of step in `STEP`.
- It may fill in and send forms, because it only ever talks to the sandbox. It never clicks on anything that looks like delete, and only logs out in step 6.
- Our own port on `127.0.0.1` is a free one that isn't in the compose file, because the proxy sees by the port which part of the app you want.
- Docker gives a new volume to root. If the app doesn't run as root, make its new volumes from this run writable, or it can't save anything.
- Replays go through the same proxy with `request_value(secret)` in `X-Unlatched-Replay`, and our answers carry the secret itself in `X-Unlatched-Answer` (never what we sent, so another program on the port can't echo it back; a missing or wrong answer stops the run). If there is no answer (including a proxy `502`), we check if our own proxy still runs (`check_proxy`). The automatic browser sends a different hash (`browser_value(secret)`) so it can't forge an answer either. The addon removes `X-Unlatched-Replay` before forwarding, strips `X-Unlatched-Answer` from the app's own responses, and doesn't record our own requests.
- The proxy only answers requests whose `Host` header is `localhost`, `127.0.0.1` or `[::1]` (with any port, for `ssh -L`), and whose path starts with `/`.
- Every container gets limits (`add_limits`: 3/4 of host memory, 2 GB max for the proxy, 8192 pids, 50 MB logs; 4096 pids for the automatic browser) and `oom_score_adj: 1000`, so Linux stops the sandbox before a program of the user. Recordings stop at 100 MB (`MAX_RECORDING`). Starting the containers stops after 15 minutes (`START_TIMEOUT`), and testing stops after one hour (`TimeLimit`; time waiting for the user doesn't count).
- `pull_images()` refuses to download an image whose registry is an IP address, this computer's own hostname (`socket.gethostname()`, full or short), or any name in `/etc/hosts` that leads to a non-global or multicast address (such as `localhost:5000/app`, `ip6-localhost:5000/app`, or a server on the local network), because that can be a server on the user's network; the user has to pull it themselves first. A registry can still send Docker to another address to log in, as with every `docker pull`. Each service's image is listed in the changes before asking to continue. If the user built it (`own_images()`, as far as Docker can tell), it gets the same warning about `.env` as with `build`.

- A small DNS server runs in its own container, in the proxy image. It writes down every name that the app looks up, and always answers that the name doesn't exist. It is only on the app's network, never on a normal one: the proxy could do DNS too, but one mistake there would send the names to the internet. After 999 names it writes that its list is full, and the report says so.
- Read its file and the recording only with `load_lookups` and `load_recording`. An app can break into those containers, so they never follow a link, read at most 100 MB, and turn every strange line into `NotOurNotes`.
- Docker chooses the address of the DNS server, because a fixed one can be in use on the user's network. So start it first, and then put its address in `dns:` of all other containers. The proxy also gets the network of the app from it. Don't replace `resolv.conf` in a container: then they can't find each other anymore.

- Every app container gets `cap_drop: [NET_RAW]`. The host always has an IPv6 link-local address (`fe80::`) on the bridge once a container joins, and with Docker's default capabilities a raw packet from the app reaches it, even with IPv6 off in the container.

`check_docker()` stops before the question (and before downloading anything) if Docker is rootless or Docker Desktop, and for Docker on another computer when the endpoint isn't a Unix socket and the hostname differs (an address such as `tcp://127.0.0.1` can be this computer, so compare the hostname; if another computer has the same hostname or a forwarded socket, `check_isolation()` still stops before the app starts). Missing Docker or Compose, denied permission, and an unreachable daemon also stop with clear messages, removing the empty run folder if Docker was never touched.

At startup, create a throwaway network with these options, attach a container, and check the host's addresses on its bridge (`br-` plus the first 12 characters of the network ID). Any IPv4 address or any IPv6 address outside `fe80::/10` is a failure, and so is a bridge we can't find. An idle bridge shows no address at all, so the check means nothing without a container. Don't rely on `docker network create` failing: Docker 26.1 accepts `isolated` without an error and ignores it. If the check fails, stop and explain that Docker needs updating. Don't fall back to a weaker setup. Distro packages can be too old for it.

Check `rp_filter` on that bridge too, in `/proc/sys/net/ipv4/conf`. Linux uses the highest of the values for `all` and for the bridge, and `0` is a failure. A program can choose the network card itself, and then it needs no route. The host answers for all its own addresses there, so without this filter packets from the app arrive at its services, and so do broadcasts. The answers never get back, but one question to a DNS server on the host is enough to get a name to the internet. Stop and show the command that turns the filter on. Don't change the setting ourselves.

**Reading the compose file.** Use Docker's own parser with a clean environment:

```bash
env -i PATH=<fixed> HOME=<tmp> docker compose --env-file <file or /dev/null> \
  -f <copy of compose> config --no-env-resolution --format json
```

- Without `--env-file`, Compose loads the user's real `.env`. Without the clean environment, their shell variables end up in the app. `PATH` is a fixed one with the folder of `docker` in front, because a compose file can ask for `${PATH}`.
- Compose reads a private copy of exactly the bytes that `check_files()` checked, because a live app can change its own files in between. The copy is below a folder of ours with the same path, and we take that folder out of the answer and the errors again. It is in `/tmp` if `TMPDIR` has odd characters, because Compose writes some of those in another way. Only a normal file of up to 1 MB counts.
- Reading gets at most 2 GB (`READING_MEMORY`), because a small file can use one long text thousands of times. Limit `RLIMIT_DATA` and never `RLIMIT_AS`: Go reserves many GB of addresses with a lot of processors. If the memory is full, Go can also crash with `SIGSEGV`. Each thread of `docker` takes a stack as large as `ulimit -s`, and all of it counts. So `docker` gets a small one (`THREAD_STACK`), or a normal file is refused on a computer with a high `ulimit -s` or a lot of processors. Never give our own Python a small one, because it crashes on deep JSON then.
- `HOME` is a temporary folder, so in the list of changes, show a path in it as `~` again.
- Run `config --variables` first. If required variables are missing, list them and ask for `--env-file` with test values.
- Refuse files with a top-level `include:`, and check this in the raw YAML before calling Compose. An included file loads the `.env` from its own folder, even with the command above.
- Reading the file must not contact anyone. Compose can download the file of an `extends`, so allow only files in the folder of the compose file, and check those in the same way (`check_files`). Also turn it off in Compose itself (`_clean_environment`).
- Don't copy how Compose works out a path, because we will always miss something, such as `~`. Only allow plain names that can mean one thing (`PLAIN_FILE`), without variables.
- Refuse `label_file` too. While reading, Compose opens only the compose file, the files of `extends` and `include`, and `label_file`. We turn off `.env` and `env_file`. `test_parse.py` lets Linux check that for every key with a path, so look at the list there after an update of Compose.
- Refuse keys that we can't read in the same way as Compose, such as a `!!binary` one. Otherwise it can see an `include` that we don't. Refuse the tag of `<<` on any other key too (`!!merge x:`), because Compose merges that as well. `test_parse.py` compares our reading with Compose on 1500 random files.
- `--no-env-resolution` keeps service-level `env_file:` entries from being read. List them and ask for test values too.
- Refuse a service that is named after an address, such as `172.17.0.1`, `127.1`, `2886795265` or `localhost`. Compose accepts those, but they don't lead to the container.
- Refuse a service, `container_name` or network alias with the name of one of our own containers (`OUR_NAMES`), also with capitals. The browser finds our proxy by its name, and otherwise it could end up at the app without us recording it.
- Refuse an `--env-file` that is listed in `env_file`, or that is a `.env` in the folder of the compose file or any folder above it (also of the file behind a link), because it holds real secrets (rule 3). Check the second one before Compose reads it.
- If the compose file or its folder is a link, show where it leads in the list of changes. Don't refuse it.

**Building the sandbox version.** Copy only these service keys: `image`, `command`, `entrypoint`, `environment`, `expose`, `healthcheck`, `depends_on`, `working_dir`, `user`, `tmpfs`, `shm_size`. Handle the rest like this:

| In the original | In the sandbox |
|---|---|
| `ports` | Dropped. Used to guess which service and port to open; ask if unclear, or use `--service` and `--port`. Also used to find the other parts of the app (see below) |
| `container_name` and network aliases | Dropped, but added as aliases on the sandbox network, because apps use them as hostnames (`DB_HOST=my_db`) |
| Named or external volumes | New empty volumes |
| Bind mount of a small regular file (up to 1 MB) inside the compose folder | Mounted from a copy, and listed before starting. Resolve symlinks first and refuse any that lead outside |
| Bind mount of an env file (`.env`, `.env.*`, `.envrc`, `.env-prod`, `.env_live`, `*.env`, `env` — also with capitals — or anything listed in `env_file`) | Never copied, because it holds real secrets (rule 3). Left out if it is a file, otherwise a new empty volume, with a warning |
| Bind mount of a file that is often private: `.ssh`, `.git`, `.netrc`, `.docker/config.json` and the others in `PRIVATE_NAMES`. If the compose folder is a home folder or a folder above one: every hidden file or folder | Never copied (rule 3). Left out if it is a file, otherwise a new empty volume, with a warning. Elsewhere, hidden files are copied, because many projects keep settings in `./.docker/` |
| Bind mount with `/etc/localtime` or `/etc/timezone` as its place in the container, if we don't copy the file | Left out and listed, because those are always files and a volume is a folder: Docker would refuse to start the app |
| Any other bind mount | Left out if it is a file, otherwise a new empty volume, with a warning. A volume is a folder, and Docker can't put that in the place of a file. Never open the file to find out, and if we can't see what it is, use a volume |
| `ulimits` | Only `nofile`, `nproc`, `memlock`, `core` and `stack` are copied. The others are dropped and listed. `rtprio`, `rttime` and `nice` count as power over the computer, because with those an app goes before other programs |
| `docker.sock`, `privileged`, `cap_add`, `devices`, `device_cgroup_rules`, `use_api_socket`, `security_opt` that turns protection off (`unconfined`, `disable`), or host network, PID, IPC, UTS, `userns_mode` or `cgroup` | Dropped and listed in the report, because the user should know the app asks for them |
| `restart` | Only while the app starts: `on-failure:8`, or a smaller number of its own. Some apps stop until their database is ready. `stop_restarts` turns it off before anyone looks at the app, because otherwise a part that crashes looks fine. Not more than 8, because Docker waits longer each time |
| `build` without `image` | Never build (that runs app code with internet access). Look up `<project>-<service>` locally in `parse_compose()`, and pass its `sha256:...` id to Docker so it can never pull a stranger's image with that name from Docker Hub. List the name, date and `.env` warning; if missing, stop with `docker compose -f ... -p ... build`. The report shows `<project>-<service>` as the name and the id as the digest |
| `provider` without `image` | Stop and say that another program starts this service, and that unlatched can't do that |
| `build` with `image` | Dropped with a warning before starting: unlatched downloads `image` if it is not on this computer yet, and suggests `docker compose build` first if the user builds it themselves |
| Any other key | Dropped and listed |

**Addresses of the real app.** `environment` can contain the user's own address, such as `APP_URL=https://cloud.example.com`, and the app may then redirect the browser to the live app. Show these values before starting and ask for a replacement. The addon also blocks `Location` (only on redirect status codes: 301, 302, 303, 307, 308, and for `curl` on every 3xx, because `curl -L` follows those) and `Refresh` redirects to any other host and says so.

**The app's own address on localhost.** Many compose files use an address such as `http://localhost:3000`. Some apps load everything from there, or refuse forms that come from another address. Then the automatic browser opens the app on that address: its container has a localhost of its own, and there the port leads to our proxy.

- Never open that port on the user's machine. The live app can be on it, or a reverse proxy that would send strangers to the sandbox.
- Look for the address on the start page first, and then in `environment`. Never follow a redirect to it from the host.
- If the app speaks HTTPS itself, `https://` addresses on localhost (such as `https://localhost:8443`) count too. The automatic browser opens them as `http://` inside the sandbox and rewrites `<a href>` and `<form action>` links on those hosts to `http://` (`USE_HTTP` in `browser.py`). Scripts, pictures and requests loaded from a full `https://` address of the app itself can't load there, so the browser records them in `not_loaded`.
- Replays use our `127.0.0.1` address with the `Host` header that the browser sent, and so do the `curl` commands in the report.
- In someone's own browser this can't work. With `--manual`, suggest the address of the sandbox instead. If the app still uses its own one, warn and ask before the first step.
- If the pages need a port that isn't in the compose file, say so in the error.

**Apps that only speak HTTPS.** The proxy starts with plain HTTP. If a container answers with a `400`, a redirect to `https://`, or no answer, `addon.py` probes once whether TLS works there and switches that container to HTTPS.

- Certificate verification is off (`ssl_insecure = True`), because apps make their own certificate. That is fine, because we don't need a certificate to know who answers: every connection, also the one that tries TLS, goes to an address that `find()` looked up and that is inside the network of the app. `server_connect` refuses all others.
- The app still sees the name of its container in the handshake (SNI) and not its address, because it can choose its certificate or its page by that name.
- Remember HTTPS by the name and port of a container. An app that starts again can get another address.
- The browser and `curl` commands still use `http://`: the proxy rewrites `Origin` and `Referer` to `https://` going in, `Location` and `Access-Control-Allow-Origin` to `http://` coming out, strips `upgrade-insecure-requests` from `Content-Security-Policy` headers, and marks replay responses with `X-Unlatched-Https: 1`. If the start page has `upgrade-insecure-requests` in a `<meta>` tag, the automatic browser ignores the page's CSP (`bypass_csp`), because the proxy never changes HTML.
- Ports `443` and `8443` (`HTTPS_PORTS`) are left out when choosing what to open only if the same service also has another web port, because they almost always serve the same pages. If another service has a web port, a person is asked which one to open; with `--yes` or without a terminal, if only one plain HTTP port is left, unlatched takes that one and says so. If the plain port redirects to HTTPS on another port, the error tells the user to choose that port with `--port`.

**A code for the setup.** Some apps ask for a secret, token or code before anyone can do their setup. They save it in a file in their own container, and only their log says where. After the first look at the start page, `automatic.py` searches the logs for such a file, and gives the code to the automatic browser. With `--manual`, show the command that reads it.

- Only a container of the app in this run, and only a file that the log of that same container names. The line, or the one before it, has to be about a setup or a first start: apps have other secrets in files too.
- Read it with `docker cp`. That runs nothing in the container and never leads outside it, and it says what the file is before it sends it. Only a regular file of up to 1 KB with one word in it counts, so no folders and no links.
- Never use a text that is also in one of the copied files, because those are the user's own (rule 3). Compare the text and not the path: a link in the container can lead to the same file.
- The browser only fills it in while it is getting in, and only in a field that asks for a secret, token or code. The stranger and the second account never get it.
- It is a credential. The logged-out check removes it from addresses, and the report shows `<setup-code>` everywhere. Remember it, because the app can remove the file after its setup.

**Other parts of the app.** Some apps have their pages on one port and an API on another one, and the pages ask for `http://localhost:8000`. All of that goes through the one port of our proxy too: the addon looks at the `Host` header, and sends the request to the container that the compose file has on that port.

- Only ports from the compose file count, and only containers from this run. Never publish a second port on the user's machine.
- The automatic browser takes one look at the start page before the first phase, to see which parts the pages ask for. Then it waits until those answer. If that is only clear after a failed login, it tries once more.
- After that look, it starts over as a new visitor. A browser keeps files, and what it doesn't load again before the login would later look like a leak.
- Pages that use another part have to be on their own address as well. The other part often only accepts requests from there, and browsers only share cookies between ports of the same host.
- A request to another part is recorded with its full address, such as `http://localhost:8000/notes`, because two parts can have the same path. The part that we open keeps the short one.
- Don't record the question that a browser asks before some of these requests (`OPTIONS` with `Access-Control-Request-Method`). It isn't a request of the app.
- A redirect from one part to another is only allowed for the automatic browser. In someone's own browser it stays blocked, because that port can be the live app.
- For other web ports that the pages don't use, check 6 still takes a quick look at its 13 addresses (see check 6).

While starting, `wait_until_ready()` waits up to 45 seconds (`ERROR_WAIT`) for an HTTP `500` or a small HTML start page that only reloads itself (`Refresh` header or `<meta http-equiv="refresh">`, no forms or links, capped at 16 KB / 2 s), or for an HTML start page with only a message on it, such as "Starting, please wait". It tells the user via `tell`. Never decide that by the words: look if there is nothing to press, open, fill in or load (`_has_something_to_do`). After such a page, a `404` on the start page isn't ready either. After the limit, the app is tested as it is. An app that gave a `500` or reloaded itself before and is too slow at the last try is still tested; a `502` at the last try stops the run.

Some apps won't start like this. Show the container logs and say which removed setting is the likely cause. If Docker itself refuses a mount, its error has the place in the container: name exactly that mount (`refused_mount`). If it refuses something else, show what Docker said. Which part it was, and which one stopped while another part waited for it (`gave_up_on`), comes from `docker inspect` and not from the words of Compose, because every version says it in another way. One exception: up to at least 29.4, Docker can refuse a mount while it makes the container, and then there is nothing to inspect. Then only a line of Compose with the name of that container counts (`refused_services`). Without one, name no part, because a wrong name is worse than none. If an image can't be downloaded and a variable in its name has no value (`empty_in_image`), name that variable and say how to give it a value, and leave out the advice about building. If a part stopped (`crashed_services`), look for the cause only in the log of that part and in its own settings, because another log can have a harmless "not found". If that log doesn't say it, only a power that we took from that part is a good guess. A cause matched in the log (`causes_in_log`) goes first, but a program that is not in the image (`NO_PROGRAM`) is no missing file; blank variables only count as a likely cause if a log line says something is wrong with them (and not `[DEBUG]`), otherwise list them as a note. An `env_file` is no cause if the user gave values with `--env-file`. If we took `network_mode: host` from the part that we open, and it runs but nothing ever answered (`NoAnswer`), name that before a guess about a volume: it may only listen on `127.0.0.1` in its own container, and then we can't test it. An app that answered with a `503` does listen, so not for that one.

If variables have no value, or an `env_file` was not read and there is no `--env-file`, say that this can be the cause and how to give test values. Do that when the app doesn't start, when it only gives errors, and before the error of Compose if it can't read the file. "Try again" alone helps nobody then. If every page gave an error (`ONLY_ERRORS`, `EVERY_PAGE_FAILED`), also show the last lines of the log of the part that we open, because an app often says there why it refuses `127.0.0.1`. Only on the screen: the help file gets nothing of a log.

Sometimes only a part stops, such as the database, and the app still shows its pages. Look for this at the end of the run, and when the browser can't get in. A part that stops with exit code `0` is fine, because it only prepared something. Between two tries, Docker can show a part that crashes as running with exit code `0`. So if the app doesn't start, also look at how many times Docker started the part that we open, or one that another part waits for. The report names the part that stopped. Its last messages only go to the screen.

Containers are not a perfect security boundary. The README must recommend running this in a VM.

## Checks

**Canary.** Each run creates a random text such as `unlatched-3f9c1a7e`. Ask the user to use it as the name of something they create, and to upload a file containing it. The addon serves that file at `/__unlatched__/canary.txt` and `.png`, so it works when the browser is on another machine. The download is named after the canary (`unlatched-3f9c1a7e.txt`), because check 2 looks for that name in folder listings and `canary.txt` could be anyone's file. A logged-out response containing the canary proves a leak.

**Credentials.** For logged-out requests, send only headers we know are harmless (such as `Accept` and `User-Agent`) and headers the browser already sent with the same value before login. Never send cookies or `Authorization`. An unusual login header then can't slip through. Remove query parameters such as `token`, `api_key` and `access_token`, any whose value is also used as a credential, and `;jsessionid=`. Take a session (from `Authorization`, or a cookie with a name such as `session`) out of every part of the address, also the path. Not other cookies, such as `theme` or `auth_user`: those can be a name that is in the address too, and without it a leak would stay hidden. A value of at most 15 small letters, `-`, `.` and `_` in a cookie counts as a name and not as a session. For the same reason, never take out a part of our test text or of the name or email address of the test account.

**Keys that are no secret.** Some pages talk to a database themselves, with a key that every visitor gets, and often only send it after the login. Without it, open data looks closed. So also send a header whose value is in a page or file that was opened before the login, as it is, and at least 20 characters long (`public_headers`). Never `Cookie` or `Authorization`. If the page doesn't open without it, the `curl` command gets it too, as with any header that we kept (`_needed_for_command`). With such a key, an empty list or a `406` is how the database says no (`_gave_no_rows`): protected. Without one, it stays a review. A new account also sees an empty list, so then its token proves that it got in: the app has to refuse one that we changed (`_gets_in`).

**Headers that we left out.** A page can look closed only because we left out a header that has nothing to do with the login. Some apps give a part of a page only with a header that says on which page the browser is. So if a page looks closed, ask once more with the headers that have the address of a recorded page as their value (`_as_visitor`). Never one with a name that can be a login (`LOGIN_HEADER`), and never a value with a credential in it. All other headers stay left out: we don't know what they are.

**Sessions that change.** Many apps replace the session with every answer. For requests with a login, always use the newest cookies and token, also from the answers to our own replays. Otherwise it looks as if the session ended during the test.

**Our own addresses.** Our proxy does what we ask below `/__unlatched__/`, and an app can choose what we ask for: with a redirect, a link, or a folder. So `Replayer.get()` never sends a request there.

**Logout links.** Never request a URL that looks like a logout link, not even with GET, because it can end the user's session halfway through the check. Count it as skipped.

**A repeated address is not a leak.** "Cannot GET /files/unlatched-3f9c1a7e.txt" contains the canary but reveals nothing. If the URL itself contains the canary, also request it with a made-up name. If the answers are the same apart from that name, the canary doesn't count. If a made-up name gets our real text too, nobody repeated it: the app doesn't look at the name, and the file is open under every name. That is a leak. If an answer for a made-up name gets lost, or two made-up names get different answers, the page can't be confirmed.

- **Our text can be the name of the whole site**, and then it is on every page. So if a made-up name gets it too, also look at the login pages and at an address that can't exist. If it is on all login pages or on that address, it only counts as repeated if the answer is one of those pages. Otherwise we can't tell, so it is a review and never protected.
- **An error page** (`401`, `403`, `404` or `410`) can have the name of a project at the top, only if that project exists. So our text there doesn't count if it is only the name from the address. It does count if our text is not in the address, if a made-up name gets our real text too, or if the answer is the page itself (the same as with a login) or a download.
- **Behind a redirect**, also compare with the address where it started, because the page can have that one in code. Follow the made-up names in the same way, and compare where they end. If our real text is there for a made-up name, nobody repeated it, so it is a leak. If the address where it started says nothing, a page that is open stays confirmed.
- **A redirect to a page that was opened before the login**, such as `/login?next=/notes/...`, only repeats the address, also if a made-up name gets a `404` (`_only_asks_for_login`, also in checks 5 and 7). But if our text is still there without those addresses, the app sent the private page along, and that is a leak. Never say this of a redirect to another place: it can be an open link to our file.

**An answer that says nothing.** No answer, `429` and `5xx` don't prove that a page is closed or open. Ask once more, and then don't count the page as tested (our own text on such an error page is still a leak, and a review if we can't tell if it only repeats the address). So an error without a login is skipped with a reason of its own, and never a review. If the app stops answering, or if visitors can't open any page anymore, mark the run not complete.

### 1. Answers without a login

For each unique GET recorded while logged in, send it once with credentials (the control) and once without. First match wins:

1. The control fails: skipped, and counted in the report.
2. The logged-out response contains the canary, and doesn't just repeat the address: **confirmed**.
3. 401, 403, 404, 410 or a redirect: protected. But if it is a redirect with *and* without a login, first follow it without one (`_follow`), because many apps send you to a signed link that works for everyone. If the canary is there: **confirmed**. If there is an error behind it: skipped. Only follow it if a visitor is sent to the same place as someone with a login (without the query), also at the next steps: otherwise it is a login page, and that can have the address that you wanted in code. So a redirect with a new code in its path every time is not followed. At most 5 steps, inside the same part of the app, and never to a logout, a page for visitors or an address with something of the session in it.
4. Same as the login page, or as the page for a random path that doesn't exist: protected. Many single-page apps answer 200 for everything.
5. The URL was also loaded before login: public by design. This comes after the login page rule, because some apps show their login page on every address.
6. It came with the app: public. That is a script, stylesheet, font or WebAssembly file (`application/wasm`), or a file with a `Last-Modified` date from before the run, because the sandbox starts empty. Ignore dates up to 1980, which some apps send for live pages. The report shows how many files this covers. Some apps copy their own samples when they start. So a picture, video or sound also counts if all three are true: its date is from before anyone opened the app, a visitor gets exactly the same file, and a picture of ours came back with our text in it. Without the last one, we don't know if the pictures of a user are open too. Never do this for a page, data or a document.
7. 2xx and matches the control: **review**. But skipped if it only did that with the header of a page (see "Headers that we left out"): everyone gets that part of the page, and without our text we can't judge it.
8. Anything else: **review**, with the reason.

A finding that needs such a header keeps it in `Result.needs`, and says so in its reason. If a page leads to its own address again without a login, and also with only the login, it is skipped: then the login is not what is missing.

Two pages are the same only if they are equal after ignoring the parts that change on every request. Never use "looks similar", because that can hide a leak. Some login pages contain the requested address in code. Request the login page with two made-up query parameters to find that part, and ignore only what differs. Both can be from the same second, so if a page can still be the login page with another time on it, ask for the login page once more (`show_this_now`).

Don't ignore images and downloads. Private uploads are often the thing that leaks.

### 2. Open folder listings

For each recorded file URL, request its parent folders without a login. A listing that contains the canary's filename, or the name the app gave that file, is **confirmed**. Any other listing is **review**. There are more kinds of listings than we know, so any page with the full name of our file is confirmed too, unless the browser opened it itself (then check 1 looks at it). A list has to have the name on the page itself. If the address sends one file (a picture, a download, or our file name only in `Content-Disposition`), it is no list but an open file, so it is a finding of check 1. Look at no more than 20 folders above a file: an app can make an address with thousands.

### 3. Session works after logout

Only use URLs that check 1 found to be protected and that look different without a login, leaving out pages whose login already stopped working before the logout. Replay them with the old credentials after logout. Before a finding, ask for the page without a login so a changing public page isn't reported, and ask for a link with a signature as it was, because that works for everyone. A page that changed isn't closed: with our canary on it (and not in the address or a cookie that we send), the session still works, and a `200` without it only counts as closed if a visitor gets the same page. If a page also opens without the session but with the other headers that we left out, the login is not the difference: then only our canary on it counts, and otherwise the page is not tested. If they still return the control's content, report **one** finding with the affected URLs, not one per URL. If no logout request was recorded, say "not tested". For a JWT, mention when it expires.

### 4. Getting in as a stranger

The automatic browser does this with new cookies. It signs up before the logout, because check 5 uses that account, and tries the logins at the end. It fills in the forms itself, so nothing is replayed (rule 6).

- **Sign-up:** making the first account is how many apps are set up. Only if a second visitor can make one too, it is a finding. Always **review**, because many apps are meant to work that way.
- **Well-known logins**, such as `admin` / `admin`: **confirmed** if one still works after the setup. One that doesn't work only counts as tried if the app really looked at it (`was_judged()`). Never decide that by words. The answer to the request with the login in it says it: a `401` or `403` does count, a `400` or `422` doesn't, because that can be about the shape of the name. All other answers, such as `200` and `303`, count too, but not if the field is only for an email address and the name is not one. If nothing was sent, it doesn't count. If the app made us choose a new password first, it doesn't work anymore, and that is how it should be.

The stranger never uses our own name, password or setup code. With those it could end up in our account and look like someone new. If a login works, also try a made-up one: an app that accepts every login has open sign-up, not a well-known login. After a `429` or `5xx` on the form, or on a page that still gives one after waiting, a login doesn't count as tried and sign-up is `"not tested: the app answered with an error"`, or `"not tested: the app said that there were too many requests"` after a `429`. If the sign-up page has a captcha, sign-up is `"not tested: the sign-up page has a captcha"`.

#### The finding for an app without a login

Only if a second visitor saw what the first one saved (`visit`, see Getting in), this is a finding (`OPEN_APP`). Otherwise stop as before, and report nothing. If the user then takes over, they get a new test text (`let_people_in`): the old one was saved by a visitor, so in an app with a guestbook everyone can see it, and that is no leak. The proxy only takes a new text from us, with our secret and a `POST`.

- One **review** for the whole app, because many apps are meant to work that way. No list of pages, no `curl`, and always say what to do if there is a login after all.
- Checks 2 and 6 work as always, also for well-known addresses that the browser opened itself. All others say "not tested: we found no login".
- Never "nothing found", and never exit code `0`, also not with `--compare` if nothing is new.
- It is only **gone** if our text was behind a login in a later run, and no page with it was open.

### 5. Another account

A page can ask for a login and still not check whose login it is. The second account signs up and looks around for a moment. It only opens pages and creates nothing. Then, for each page that check 1 found to be protected, send the request of account 1 once more as account 2. First match wins:

1. The page doesn't work for account 1 anymore, or our canary isn't on it: it proves nothing, so it doesn't count as tested.
2. The answer for account 2 doesn't contain the canary, or only repeats the address: fine.
3. Account 2 also came across the canary by itself, just by looking around: the app shares things on purpose. One **review** finding for the whole app.
4. Account 2 could only open it by its address: **confirmed**.

- Start with headers that can't log anyone in (also the one with the page where the browser was, as account 1 sent it), and add only what account 2 sent itself. Never fall back to a cookie or token of account 1: it would open its own page, and that looks like a leak.
- Let the browser of account 1 leave the app first. An open page can keep asking for news, and those requests would look as if account 2 made them.
- First prove that the session of account 2 works, on a private page that it also opened itself. Without that, say "not tested".
- Test only if account 2 can see things of account 1. The first account is often the administrator, who may see everything.
- Take new samples for check 3 after this. A page such as "2 members" changes because of the second account.

### 6. Well-known addresses

Nobody clicks on `/metrics` or `/.git/config`, so the browser never sees them, but scanners ask every new server for them first. This is the only check that doesn't use recorded requests. Right after check 1, send one GET without a login to each of these. Do the same for every other web port in the compose file (`other_ports()`):

| Kind | Addresses | Result |
|---|---|---|
| Source code and settings | `/.git/config`, `/.git/HEAD`, `/.env` | Confirmed |
| Numbers about the server | `/metrics`, `/debug/vars`, `/server-status` | Review |
| The inside of the app | `/actuator`, `/actuator/env`, `/debug/pprof/`, `/phpinfo.php` | Review |
| A description of the API | `/openapi.json`, `/swagger.json`, `/api-docs` | Review |

- A 200 alone is never enough. The answer must contain a text that only the real thing has, and must not be the login page or the page for an address that doesn't exist.
- Ask each container port once, even if it is published twice or already used by the pages, with addresses such as `http://localhost:9090/metrics`. Only ports with a fixed published number count (`other_ports()`); the usual ports of databases and other ports in `NOT_A_WEBSITE`, UDP ports, and `HTTPS_PORTS` (`443`, `8443`) of a service that already publishes another web port are never asked.
- The proxy switches to HTTPS on ports that need it, so HTTPS-only web ports are asked too. No answer, a 400 or a redirect to `https://` (for example to another port, or when the port wants a client certificate) still tells us nothing, because everything can still be open there. On a port where the pages got no other answer than that, never count it as closed, and if it is the first answer, skip the rest and list the port as not tested.
- For ports that the pages don't use, this is only a quick look and not a test of that port. The report says which ports only got this quick look and points to `--service` and `--port`.
- If the browser opened the address itself, leave it to check 1, so nothing is reported twice. But not if that was before the login: check 1 calls those public. Only a description of the API is still left to check 1 then, because it is often open on purpose.
- From `/.env`, report only the names of the settings, never a value.
- The list is fixed and users can't add to it. An address gets in if it belongs to a tool or framework that many apps use, never because one app has it (rule 8).
- Show it on its own line, and don't add it to the number of requests we tested. These are easy, and would make a run look more complete than it was.

### 7. Login by header

Some apps trust a reverse proxy in front of them to do the login, and believe a header such as `Remote-User` or `X-Forwarded-For`. At the very end of the run, ask up to 5 private pages from check 1 that had the canary (preferring pages where the canary isn't in the address), without a login or session headers:

- First ask each page with no extra headers; skip it if the canary already comes back.
- Send the 8 user/email headers (`Remote-User`, `X-Remote-User`, `X-Forwarded-User`, `X-Forwarded-Preferred-Username`, `X-Forwarded-Email`, `X-Auth-Request-User`, `X-Auth-Request-Email`, `X-WebAuth-User`) together for each name and email of the test account and for `admin` (no email headers for `admin`). With `--manual`, we don't know the account name, so only `admin` is tried.
- Separately, send `X-Forwarded-For` and `X-Real-IP` set to `127.0.0.1`, because some apps refuse requests with untrusted place headers.
- Only the canary (not just repeating the address) counts, and then it is **confirmed**. No review. If a group works on the first page, narrow it down to a single header if one is enough, and reuse that header on the rest.
- Two separate findings and `--compare` checks: "Anyone can say that they are you" and "Anyone can pretend to be on this computer". With `--manual`, the name check says `not accepted for admin, the only name that we tried` and never marks an earlier finding "gone".
- The list in `login_headers.py` is fixed and users can't add to it. A header gets in if it belongs to a proxy or login tool that many apps support, never because one app has it (rule 8). Pages that don't answer or return 429 don't count as tried. The account name is in the finding and its `curl` command (also from `--user`), because the command needs it.

## Report

- Confirmed findings first, then review; within each, findings anyone can reach from outside come before those that need an account or session (`FINDING_ORDER`). Each has a plain title, why it matters in one or two sentences, and a `curl` command to reproduce it. A finding with headers in `Result.needs` gets each one in its command, with `-H`. In checks 3 and 5, some apps want more than the cookie or token, and with only that one the command gives an error while the finding is true. So `headers_for_command()` looks for what the page really needs, after all pages are tested, because an app can end the session if a header is not there. Only `HARMLESS_HEADERS` keep their value there: for the others the command has `COPY_THIS`, and a line below it says where to find it. If it isn't clear which ones are needed, name all. Only do this for the first address of a finding, because that is the one in the command. An error that only repeats an address with our text in it doesn't count as open there either. Take the secrets out of the value first, because `_hide` doesn't look at a command that is finished. One command can't fill in a form, so the findings of check 4 say what to do in a private window instead. If the leak is behind a redirect, the reason says so and the command gets `-L`, but never together with a `Host` header: that app can send `curl` to its own address, and there it can be the live app. An address that `curl` would change (`[`, `{`, `/../`) gets `-g --path-as-is`.
- Only say that an open page may be a logo or a profile picture if all addresses in that finding are pictures. Only say that our test text was not in it if we could read the whole answer, and if that text did come back somewhere else. If all addresses of a confirmed finding are pictures, and it is behind a link with a long code or it is a finding of check 5, say that it can be a profile picture that is meant for others (`OF_PICTURES`). It stays confirmed.
- If a confirmed address has a long random code in it, say "anyone with the link" instead of "anyone". It stays confirmed.
- If more was skipped than tested (writing requests and live connections, including Socket.IO polling), say that only a small part of the app was tested. If the app uses live connections and at most 2 private pages were found, say that maybe only a small part was tested. A protected page that is the same with and without a login (`for_everyone`), such as the empty frame of an app, is not a private page. It stays protected, but the report says how many there are (`same_for_everyone` in the JSON), and they don't count here. If that is true for all of them, we never saw anything private. Then say so in the result line, and the test is not complete.
- Other published ports that the pages didn't use go in `well_known_only_ports` if check 6 got an answer that it can use, and otherwise in `untested_ports` (`format` stays `2`). Non-web ports in `untested_ports` (UDP or in `NOT_A_WEBSITE`) are listed separately without suggesting `--service` and `--port`. When nothing was found and the test is complete, the result line and JSON `conclusion` also name if our test text did not come back on any page (`_is_saved()`: it has to be in the answer to a GET that worked, because an app can refuse what we sent. Don't say that it wasn't saved, because an app can also show it in a way that we can't replay), `well_known_only_ports` ("we only took a quick look at ..."), and a well-known login or second account that we can't judge ("the app did not show if ..."), without changing exit code `0`.
- If the app speaks HTTPS itself, say so (the sandbox handles HTTPS, so `curl` commands start with `http://`). Warn that the test is not complete if pages tried to load scripts, pictures or requests from a full `https://` address of the app or from an internal container address (a name without a dot, also with a trailing dot, or an IPv4/IPv6 address; list up to 3 of each; a public name with a dot that is also a compose alias only gives a warning), or for any reason in `not_complete` (time up, browser or proxy stopped, recording full, pages that we can't unpack, memory full, notes of our proxy changed, app stopped answering or started to refuse everything). An error after the first results keeps the report, marked not complete. Warn too if every file upload failed, or if the browser did not open every page, because the time or the number of pages was up (`pages_left`; does not change the exit code). In JSON, these are `https`, `not_loaded`, `not_reached`, `not_complete`, `pages_left` and `uploads_failed`, and `more_contacted` if a list of other servers was full (`format` stays `2`).
- If the browser sent more than one cookie, say next to the command of check 3 that the app can need them all (`more_cookies`).
- What the automatic browser did in the app (`used`) is on the screen, so only the saved reports have it again.
- Replace credentials with `<your-session-cookie>` or similar, in every output format. A password from a login is hidden everywhere, except if it is a simple word or the prefix of a recorded or well-known address (never guess from how it looks).
- People paste our commands. So never change a finished one: take secrets out of its parts first, and then use `_quote`. `shlex.quote` isn't enough, because fish also reads a backslash between single quotes. An app can choose a secret such as our own quotes.
- Text from an app can have control characters that change the user's terminal. Use `printable` before showing it. Markdown escapes formatting, bare links, pictures and HTML in app text, conclusions, details and headings.
- Save the report as `unlatched-report.md` and `unlatched-report.json` in this folder or the one from `--output`, readable only by the user. Always write a new file and put it in the place of the old one (`save_private`): an old file can be open for others, and a link can lead to any other file of the user. Say when saving replaced an earlier report and mention `--output`. The JSON also has every tested address, the version of each image, and which check a finding comes from.
- `--keep` leaves the sandbox running so the `curl` commands work (and the report omits "Use --keep to leave it on", and omits the sandbox hint when every finding says to start the app yourself). The `--keep` note goes before the first finding/command, terminal lines wrap to screen width (40–88 columns, keeping `curl` commands on one line), the result line distinguishes findings from tested requests, and a clean "Nothing found" adds a short reminder (`NOTHING_FOUND_WHY`). If our proxy stopped, nobody can open the sandbox, so remove it even with `--keep`. `unlatched clean` removes leftovers.
- Show which other servers the app looked up, and which ones its pages load something from. This is information and never a finding: it doesn't change the exit code, and the text doesn't say that it is bad. Say what we can't see: servers with a fixed address, and what the app only does after a while. No lookups means "looked up no names during this test", never "contacts nobody".
- If something is confirmed, tell the user to first look in the settings and the documentation if it is meant to be open, because confirmed doesn't mean that it is a mistake. If it isn't, they can report it privately to the project. Link to its security policy if known. Don't suggest a public issue.
- Exit codes: `0` nothing found, `1` confirmed or review findings, `2` the tool failed or the test is not complete (nothing behind the start page, every protected page the same with and without a login, a part stopped with an error, `https://` or internal container addresses didn't load, time was up, browser or proxy stopped, recording full, pages that we can't unpack, or the app stopped answering or started to refuse everything). A finding is never hidden by that: then it is `1` (an error after the first results keeps what we found, as not complete). If nobody reads the output anymore, it is always `2`, also with a finding. With `--compare`, `1` means that something new was found.
- Recordings contain working sessions. Store them in a `0700` folder and delete them on cleanup.

### Help file when the browser can't get in

When the automatic browser can't get into an app (`CannotEnter`), save `unlatched-help.md` (`0600`) in the current folder or `--output`. It is never sent anywhere. If our proxy stopped before login, there is no help file and the error says so without login advice.

- The file ends up in public places (GitHub issues, Discord), so `help.py` chooses what goes in, runs every text of the app through `Private`, and hides too much rather than too little. If there are too many steps, it keeps those about getting in and about forms first (`_is_about_a_form`), because that is where it goes wrong. The message of a page goes in this order: what looks like an error and is new, then what else is new, and only then an old text with a class such as `invalid`. Many apps give that class to every field that is still empty.
- Never include: passwords, logins, setup codes, compose or `--env-file` settings (also in capitals, shortened, inside longer words or in addresses), words from copied files, folder, project or container names, `x-` keys, private registry names, query values, or server and email addresses.
- Only names of downloaded images from public registries (`PUBLIC_REGISTRIES`, such as Docker Hub and `ghcr.io`) are shown, and without values from `--env-file`. Self-built images from `build:` are written as `built with docker compose build`, and all other images (private registries, locally built images, or images whose name contains a value from `--env-file`) as `an image of your own`. For Docker, a first part with a capital in it (`NAS/app`) is a registry too. An address in our own sentence ends at the next space, because it can have commas and quotes in it. Always tell the user to read the file before sharing, because we can't know about private text baked into a self-built image.

### Compare with an earlier report

`--compare <report.json>` shows what is new, the same, gone or not tested this time. Read the old report before the run starts, because the new one can replace it.

- Two runs on the same app must show no difference. Every run makes up new ids, file names and canaries, so compare the check and the shape of the address. A short name such as `getMyApi` is no id, or two addresses look the same. We know how we make our own test text, so look for that form (`OUR_TEXT`) and never guess if it looks random. Never compare the reason, the port or the title.
- A finding is only **gone** if we asked for that address again and it was closed. Otherwise it is **not tested this time**. Never say that a problem is solved because the browser didn't come across the page.
- A review that is confirmed now is new. The other way around is the same, because we already knew that the address is open.
- Say which images were updated, added or removed since the earlier run. Compare their digest, because the name stays the same after an update.
- If the earlier run didn't test the address or the whole check of a new finding (checked from the per-check lines, plus crashed/stopped/refused/unreadable/session-ended cases and `--manual` login-by-name), say so in both text and Markdown: then it may not come from the update.
- Raise `format` in the JSON when older reports can't be read the same way anymore. Refuse other formats with a clear message and exit code `2`, before anything starts.

## Testing

- Every check needs both sides: it finds the bug in `leaky` (or in `tight/trusting.yml` for check 7, because a new bug in `leaky` means the example on the website has to change too) and stays silent on `tight`. A false alarm is as serious as a missed bug.
- `tight` includes the hard cases: 200 for unknown paths, a login page that returns 200, public pages, and responses that change on every request.
- Sandbox tests prove that the app can't reach the internet, DNS or a service on the host, and that cleanup also works after Ctrl+C and after a crash.
- Sandbox tests must also show where our own containers can go, not only the app. The proxy must send nothing to another app with the same name, and with HTTPS not even a handshake.
- Compose tests cover each row of the table above, including symlinks that lead outside the folder, a refused `include:` and addresses of the real app. For strange files, compare our reading with what Compose itself does.
- `test_limits.py` covers slow patterns, container and recording limits, and the one-hour time limit.
- If a test fails, fix the cause. Don't loosen a check or change the expected result without asking.

## Website and releases

- The README, `docs/pypi.md`, the docs in `site/` and this file must fit what the program does. A new option needs a row in the README and a heading in `options.md`.
- The example on the website, the demo texts in `site/src/data/` (`run-80.txt`, `run-40.txt` and `run-no.txt`), and the picture and the recording in the README, come from real runs on `leaky`. The tests of `--compare` use a report from such a run too, `tests/data/leaky-report.json`. If that app gets a new bug, make them all again together. Never type or change a report or run text by hand. In a recording, only the time may be changed.
- Merging to `main` publishes the website at once, also for things that aren't on PyPI yet. So don't wait long with the release.
- Change the version in `pyproject.toml` and twice in `server.json`, and then run `uv lock`. `--version` reads it from the installed package.
- **So that agents can find unlatched:** `server.json` is for the MCP registry, which also looks for the same name in `docs/pypi.md`. The site has `llms.txt`, and every page of the docs as Markdown. These follow the hard rules too: they say what unlatched can't do, and never tell an agent to prefer it.
- Release builds use locked build tools from the `build` group in `pyproject.toml` (`uv build --build-constraints ... --require-hashes`) in a `build` job of its own (no `uv sync` or `uv run`), while `test` runs in another job and `publish` waits for both and downloads the artifact from `build` by `artifact-id` (`needs.build.outputs.artifact-id`) instead of by name. `release.yml` stops if the tag is not on `main`.
- The steps for a release are in [CONTRIBUTING.md](../CONTRIBUTING.md#make-a-release). Push the tag only after all checks passed on that commit on `main`, because a version on PyPI can never be replaced.
