# Changelog

## 0.7.0 - 2027-01-01

- **Let a coding agent get in for you, over MCP (`unlatched mcp`).** This is new and experimental: with a real agent, we only tried it on two small test apps of our own so far. For apps that you make yourself, a coding agent such as Claude Code or Codex can run the normal automatic test, or step in when the automatic browser can't get in. unlatched keeps the sandbox, runs all checks between phases, verifies login and canary data itself, hides compose logins and setup codes behind placeholders, and cleans up even if the MCP server is killed mid-session.
- **Agent skill and discoverability.** Added `skills/unlatched/SKILL.md` (`npx skills add dutchteaa/unlatched`), `server.json` for the MCP registry, `/llms.txt`, `/robots.txt`, plain-Markdown docs at `/docs/.../index.md`, and the [With a coding agent](https://unlatched.dev/docs/agents/) guide.

## 0.6.0 - 2026-12-27

**Two things are different from 0.5.3, and can give another result for the same app:**

- **If a login changes nothing on all protected pages, this is no clean result anymore.** Then unlatched only saw the empty frame of the app, and no private data. The report now says "Nothing private was tested", and the exit code is `2`. In 0.5.3, such a run could end with "Nothing found" and exit code `0`. If something was found, it is still `1`.
- **Apps without a login can be tested too.** If unlatched finds no login, it now looks if one visitor can see what another one saved. If so, that is one thing to review for the whole app, with exit code `1`. It also still looks for open folder listings and the well-known addresses. In 0.5.3, it stopped with "found no login or sign-up page" and exit code `2`. With `--manual`, the steps now say what to do if there is no login.

Less to review that says nothing:

- A page that only gives an error without a login, such as a `500`, is no longer something to review. It is skipped, and the report says how many there were. Test text on such a page is still a leak.
- Some apps copy their own pictures, videos and sounds to an empty folder when they start. Those are no longer something to review, but only if a picture that we uploaded came back. Otherwise we don't know if the pictures of a user are open too.

The automatic browser tries more. That doesn't mean that it now gets into every app, so also look at what the report says that was not tested:

- Some apps ask for something right after the login, such as to accept their terms. The automatic browser now ticks the boxes and presses the button that goes on. Before, it could say that it could not log in. It still can't do this if you have to fill something in there, or if the page doesn't show which button goes on.
- The automatic browser now waits up to 3 seconds for a form that the page only sends a moment later, such as one of a setup. If the page still sends nothing, unlatched says so, and no longer gives advice about a login.
- If an app doesn't take a form with only our test text, the browser sends it once more with a number or a choice from a list, if the form has a field for that.
- The automatic browser now chooses the file that an upload field asks for, if it has one like that. It also stops sending files that a field refuses. Before, it could send the same ones again on every page.
- If a page took no file, the browser tries it once more after it made something there. Some apps only take a file if there is something that it can belong to.

Clearer messages if something goes wrong:

- If every page of an app gives an error, unlatched now says that, with the last messages of the app on your screen. Before, it could say that it found no login page. Some apps only accept their own address, and then the advice says what to look for.
- If the automatic browser can't log in, the advice now says that the sandbox starts empty. So an account of your real app doesn't work there, but some apps can make one from a setting in the compose file.
- If an app stops because a program is not in its image, unlatched no longer takes that for a missing file or folder.
- If your compose file uses the network of your computer (`network_mode: host`) and the app runs but never answers, unlatched now says that this is the likely cause. Without that network, some apps can only be reached from inside their own container.
- If your compose file has one service and no port, the message now names that service, and says where to find the port for `--port`.

And in the report:

- If the browser sent more than one cookie, the command for "You stay logged in after logging out" now says that you may need to copy them all. With only one, it could look as if the finding was wrong.
- The saved report now also says how many pages, forms and files the automatic browser used, and if a file was sent without an answer.

## 0.5.3 - 2026-12-27

**Three mistakes are in every earlier version. Test your app again if one of them fits:**

- **unlatched could miss an open file.** If an app gives your file under every name, such as `/logo/anything.png`, the report said that it was protected. This goes for apps where you can upload files.
- **It could miss that strangers can create an account.** On an app with a word such as "setup" or "wizard" in its name, the browser could take the login page for the sign-up page.
- **The automatic browser could press a button that it couldn't read**, such as one that deletes the test account. Some apps build their buttons in a way (web components) that hid the words from unlatched, and then our list of words that it never clicks on didn't help. It only happened inside the sandbox, so never to something of yours. But without the test account, the rest of the test could miss things. Now the browser reads those words too. A few apps hide them from every program, and there it can still happen.

Gets into more apps. That doesn't mean that it can test all of such an app, so also look at what the report says that was not tested:

- **Apps that need a `.env` or another file that unlatched doesn't copy**, such as `/etc/localtime`. That file is now left out. Before, the app got an empty folder in that place, and then Docker often refused to start it.
- **Apps that stop until their database is ready.** If your compose file has `restart`, Docker now starts such a part again while the app starts, at most 8 times. After that, a part that stops stays stopped, so the report can say so. It can take about half a minute longer before you hear that an app is really broken.
- **Apps that first show only a message, such as "Starting, please wait".** Now unlatched waits up to 45 seconds if nobody can do anything on the start page. With `--manual`, "The app is ready" comes later too.
- **Apps that allow only so many requests per minute.** unlatched waits if the app says for how long, and then opens the page or sends the login once more. If that is not enough, it says so, and what you can do. It also no longer sends the same sign-up again and again.
- **Apps made of web components.** The browser now reads their buttons, fields and messages too.
- **More kinds of setup:** one that starts with only a button, such as "Get started", and one with its address after a `#`, such as `/#/setup`. If there is another button, it doesn't choose one that restores a backup. On a page with nothing to fill in, it no longer presses a button such as "restart" in another language.
- The automatic browser no longer crashes if a page sends something before the first click. In some apps, the test ended there.

Finds more in an app. A test can take longer now, because there is more to open:

- Opens many more pages of an app that has them on one address, such as `?page=users`. Before, it opened at most four of each kind.
- Opens the closed menus on the start page, and looks at the main parts of the app before its settings. In a big app, it can now miss a page with settings that it opened before.
- Saves its test text in big text fields that are not in a form, such as the one for a new note. Without that text, a leak could only show up as something to review.
- Presses the "add" button on up to four kinds of pages, and the ones in a small menu. Before, it often only used the button in the menu that is on every page.
- Closes an introduction that lies on top of a page, and waits until the app is done after a button that makes something. Before, it missed what came after that.
- Finds a logout button in more menus. If the button does nothing, it opens the address of the logout link.

Fewer false alarms:

- **`--compare` no longer calls old findings "new" because of our own test text.** This happened in about 1 of 13 reports, if that text is in an address, and then the exit code was `1`. This is in every earlier version with `--compare`. Your earlier reports still work.
- "You stay logged in after logging out" is no longer reported if everyone gets that part of a page.
- A page that says "not found" or "no access", with the name of your project at the top, is no longer called a leak. A page like that with more private text on it is now also called protected, unless it is the same page as with a login or a download.
- One open file is no longer called a list of files. It is still reported, as a file that anyone can read.
- With `--manual`, there is one more step for an app that starts with a setup: open the login page in another browser, as a visitor. Before, the report could ask you to look at pages that are open on purpose.

The report is more honest about what was tested:

- Parts of pages that are the same for everyone are now skipped, and the report says how many. Before, they counted as protected.
- Says how many protected pages are the same with and without a login, such as the frame of an app that a script fills in. These no longer count as private pages, so the warning about live connections comes more often.
- Only counts a well-known login if the app really looked at it. Many apps answer a wrong password with a `400` or `422`. They also do that for a name that is no email address, so unlatched can't tell the difference. For those apps, the report now says "not tested" and no longer "none of the 4 we tried works".
- Only counts a file as uploaded if the app took it. If the app refused all of them, the report warns you.
- Says that it could not log out if the app never got a request for that. Before, it said that the app still showed private pages.
- Says that pages were left out if there were too many of them, and not only if the time was up.
- If a finding needs a special header, that header is in its `curl` command, also for an old session after a logout and for a second account. Before, that command could give an error while the finding was true. A value that can be a secret is never in the report, but it says where you find it.
- If only a picture is open for everyone with the link, or for another account, the report says that it can be a profile picture that is meant for others. It only says that something may be a logo if it is a picture.
- If our test text was not in a page to review, the report says that too.

Better help if something goes wrong:

- If an app misses its settings, or its image has no version because a variable is empty, unlatched says which value is missing or how to give test values with `--env-file`. Before, it often only said "Try again".
- If a part of the app stops, unlatched names that part, also if another one waits for it. Only its own messages count for the likely cause. Before, it could blame something that had nothing to do with it.
- If Docker refuses a volume or a file, unlatched names the one that caused it. If it refuses something else, you see what Docker said.
- If the automatic browser can't get in, `unlatched-help.md` now has the steps of the sign-up and the logins, and more often the real message of the page. Before, the step that went wrong was often missing.
- If unlatched itself makes a mistake, it says so and where to report it. Before, it gave advice about your login.

## 0.5.2 - 2026-12-26

Small repairs, after we checked 0.5.1 once more.

- **Fewer false alarms:** a login page that repeats the address you wanted, such as `/login?next=/notes/...`, is no longer called a leak in two common cases. One is an app that first looks if the page exists. The other is an app that sends everyone past its login page.
- A leak behind a redirect is now confirmed, and not only something to review, if the app gives an error for a name that doesn't exist.
- With `--manual`, finds leaks on pages with your name in the address, such as `/users/jane-austen/`, also if the app keeps only that name in a login cookie.
- **`unlatched clean` no longer forgets a sandbox if another Docker is selected.** Before, it said "Removed" while the sandbox was still there. Now it says what to do. This only works for tests that you start with this version or a newer one.
- Ctrl+C right after the start no longer leaves a network behind.
- If one run can't be removed, `unlatched clean` goes on with the others.

## 0.5.1 - 2026-12-26

**Please update.** We looked for mistakes in unlatched itself again, and found serious ones. For most of them, someone has to give you a harmful compose file or app on purpose. We don't know of anyone who did that.

- **A compose file could still load the real `.env` of another app.** The fix of 0.2.4 wasn't complete: there was one more way to write `include:` and `extends:` that our check didn't see. The maker of a compose file had to guess the folder of your other app. Its passwords could then end up in the report. This is in every earlier version. unlatched now refuses that way of writing.
- The same could happen if a compose file changed while unlatched was reading it, for example by an app that is running and can write in that folder. Now Docker only gets a copy of what unlatched checked.
- **A command from the report could do something else too.** The maker of a harmful app could hide a command of their own in a "Try it" line. It ran if you pasted that line in your terminal. This is in 0.3.0 up to 0.5.0. Text of an app can't change our commands anymore, in bash, zsh and fish.
- **`unlatched-help.md` could show a password from your compose file or `--env-file`.** That happened if the app used it in the address of another server, after a comma, a quote or a bracket. This is in 0.3.0 up to 0.5.0. Did you share such a file? Then look for your own values in it, and change those passwords.
- Never copies files that are often private, such as `.ssh` or `.netrc`, and no hidden files at all if the compose file is in your home folder. Before, a compose file could ask for them. They were only in the list that you see before the start.
- Warns if an `image:` is one that you built yourself, as far as Docker can tell, because your `.env` can be in it.
- Refuses a `.env` from a folder above the compose file as `--env-file`, because it probably has real passwords.
- While the automatic browser tests an app, other programs and websites can't open it anymore. Before, they could change the result, and even hide a finding. With `--manual` and `--keep`, other websites can't use it, but other programs on your computer still can.
- An app can't fill the memory of your computer anymore with a very long address or by breaking into the automatic browser, and neither can a strange compose file. If your computer runs out of memory, Linux stops the sandbox first.
- Only copies `ulimits` that give an app no power over your computer.
- The proxy of the sandbox can't get answers from the internet anymore.
- Your `PATH` isn't given to the app anymore, only the folder of `docker` and the normal ones of the system.
- Commands in the advice are safe to paste, whatever the name of the image is.

Some apps got "Nothing found" while something was open. unlatched now also finds:

- Private files behind a redirect, such as one to a signed link that works for everyone. The report says so, and its command follows the redirect too, except if the app needs its own address. A redirect to another address or port is still not followed, and neither is one with a new code in its path every time.
- Sessions that still work after logging out, if the page changed in between. A page with the time on it was enough to miss them.
- Lists of files from apps made with Go, and every other list with the name of our file in it.
- `/.git/config`, `/metrics` and the like if the start page has a link to them.
- Pages with the name of the test account after a `?`, such as `/notes?owner=<name>`, if the app also keeps that name in a cookie. Not with `--manual`, because then unlatched doesn't know the name.

And the rest:

- No more false alarms for signed links, for session tokens in an address, and for login pages with the time on them.
- Says that our test text did not come back on any page if the app refused it. Before, sending it was enough to count as saved.
- The commands in the report ask for exactly the address that was found, also if it has `[`, `{` or `/../` in it.
- Says what is wrong with a service that has a `provider:` and no image.
- `--compare` doesn't mix up short names in an address anymore, such as `getMyApi` and `setMyUrl`.
- The report says so if an app looked up more names than unlatched writes down.
- Shows where a compose file leads if it is a link, and refuses one of more than 1 MB.
- Keeps the results if the memory is full during the test. The report says that the test is not complete.
- A start page with a very long `Refresh` header doesn't slow down the start anymore, and strange characters in the log of an app don't stop unlatched.

## 0.5.0 - 2026-12-25

- The automatic browser can also read Dutch, German, French and Spanish pages.
- Gets into more apps: two-step login pages (name first, password next), login forms inside an iframe, and buttons that only show an icon.
- Sends forms without a button with Enter, as in many to-do lists, also when the field isn't in a form.
- Waits up to 45 seconds when a starting app answers with a `500` error or a page that keeps reloading itself, and says so while waiting.
- Finds more passwords that apps print in their log (such as `Pass:` or with the name on another line), and skips passwords of a database or mail server (unless that is the app you test).
- A login that only asks for a name, and then for a code from an email, doesn't count as a login anymore, and a sign-up without a password only counts if the app clearly shows that it worked.
- When the browser can't get in, it gives matching advice, and says when it sees email verification, a captcha or only errors. unlatched doesn't solve captchas (an answer, a picture or a sum), and leaves a captcha field that it recognises empty.
- Stops before downloading anything for rootless Docker and Docker Desktop (and usually for Docker on another computer, or else before the app starts), and gives clear errors when Docker or Compose is missing, stopped or denied.
- On Windows itself, prints one sentence with exit code `2` instead of a Python error with exit code `1`.
- Reports put findings anyone can reach from outside first, show the `--keep` note before the first command, wrap to your screen width, and distinguish findings from the number of tested requests.
- When nothing is found, the result line also says if our test text could not be saved, and adds a short reminder of what isn't tested.
- Warns when an app uses live connections and at most 2 private pages were found, and stops suggesting `--service` and `--port` for database or UDP ports.
- Tells you when saving a report replaces an earlier one, and shows the image name and a progress message while downloading without a terminal.
- Before starting, warns to check copied small files for passwords or keys, confirms which `--env-file` was loaded, and shows `(it is a folder)` for mounted folders.
- Gives plain errors for missing files, folders and bad YAML, and only blames a blank variable on startup failure when the log says something is wrong with it.
- Mentions what address to replace if the SSH tunnel command doesn't connect, shows an example in `--help`, and updates the browser disk size to 4 GB.

## 0.4.0 - 2026-12-25

- An app that stops answering, keeps returning errors, or starts refusing everyone during the test (with an error, a redirect, or the same "you are blocked" page everywhere) no longer ends with "Nothing found". The report now marks the test as not complete (exit code `2`, unless something was found).
- A lost answer or server error (`429` or `5xx`) no longer counts as a closed page, no longer causes a false "confirmed" finding, and makes a login or sign-up check say "not tested" instead of "refused".
- An app that limits the number of requests, or shows an error or a message after a wrong login, is no longer reported as open to strangers.
- Pages, folder listings, and well-known addresses that are packed in a way unlatched can't unpack now mark the test as not complete.
- A public page that changes on every request is no longer reported as a session that still works after logging out, and pages whose login already ended before logout no longer count for the logout check.
- Apps with `upgrade-insecure-requests` in a `<meta>` tag are now tested completely.
- Very large uploads no longer stop the test, because the proxy passes them on in parts.
- An app can no longer make a private page look public by asking for it from its own container, and video calls on a page can no longer reach containers directly.
- Internal container names with a trailing dot (such as `notes.`) and IPv6 addresses (such as `[::ffff:172.18.0.3]`) now count as internal container addresses instead of public servers.
- Images from this computer's own hostname or from `/etc/hosts` names that point to a private address on your network are no longer downloaded automatically.
- Warns before starting when a service has both `build:` and `image:`, explaining that unlatched downloads the image if it is not on this computer yet and suggesting `docker compose build` first if you build it yourself.
- When nothing is found and the test is complete, the result line itself now names other web ports that only got a quick look at the 13 well-known addresses.
- When nothing is found, the result line now also says if the app did not show whether a well-known login or a second account worked. Those checks then say "not tested" instead of "refused", and the exit code stays the same.
- `--compare` now warns when the earlier run didn't finish a check (such as logout, sign-up, well-known logins, sharing, or login-by-name headers), shows those notes in `unlatched-report.md` too, and lists added and removed services separately from updated ones.
- Passwords that start with `/` are now hidden in the report too (unless they match an address of the app).
- Markdown reports now keep formatting, pictures, HTML, and most bare links from app text as plain text. Only `ftp://` links, email addresses, and links to a name without a dot (such as `http://notes/`) can still be clickable.
- If the proxy of the sandbox stops, unlatched notices within seconds. If it stops before login, the error says so without saving a help file or advising another login; with `--keep`, unlatched removes the sandbox instead of saying it keeps running.
- Reports run with `--keep` no longer tell you to use `--keep`, and leave out the sandbox hint when every finding tells you to start the app yourself.

## 0.3.0 - 2026-12-25

- Tests apps and other web ports that only speak HTTPS, including ones with a self-signed certificate. The sandbox handles HTTPS, so you open the app and run the `curl` commands with `http://`. If pages try to load scripts or requests from a full `https://` address of the app, the report warns that the test is not complete (exit code `2`, unless something was found).
- Checks if an app believes request headers that say who is asking or where the request comes from, such as `Remote-User` or `X-Forwarded-For`, without a login.
- Also tries the 13 fixed well-known addresses, such as `/metrics`, on the other web ports in your compose file, and says which ports only got this quick look. The usual ports of databases, and ports `443` or `8443` next to another web port of the same service, are skipped.
- Works with compose files that use `build:` without an `image:` line, using the image you built with `docker compose build`. unlatched never builds apps itself, and warns that copied files such as `.env` can be inside the image.
- Saves `unlatched-help.md` when the automatic browser can't get into an app, with the steps it took so you can share it when asking for help. It leaves out passwords, settings and addresses as well as it can, and reminds you to read the file before you share it.
- Shows the image of each service before it asks to continue. An image that comes from an address or this computer, such as `localhost:5000/app` or `ip6-localhost:5000/app`, is not downloaded anymore. If you trust it, download it yourself first.
- Every container has wide limits for memory, programs and logs, to limit what one container can use (an app with many parts can still use a lot). Normal apps don't notice them.
- Stops waiting if the containers of an app are not started after 15 minutes, and stops testing after one hour. The time that you need yourself in your own browser doesn't count. The report then says that the test is not complete (exit code `2`, unless something was found).
- Keeps what it already found if something breaks during the test, such as the automatic browser or the sandbox itself. The report says why it is not complete (exit code `2`, unless something was found).
- Names it if the pages of an app load something from the address of a container. A browser normally can't reach that, so the automatic browser can't either anymore, and that part is not tested.
- The sandbox only answers on `127.0.0.1` and `localhost`. Another name for this computer doesn't work anymore. The `ssh -L` command still does.
- More names count as files with secrets, such as `.envrc`, `.env-prod` and `env`, so those are never copied. A file that changes between the check and the start is not copied either.
- More settings that give an app power over your machine are at the top of the list of changes, such as `security_opt` and `userns_mode`.
- Refuses a compose file that gives a service, `container_name` or alias the name of one of unlatched's own containers, such as `unlatched-proxy`. Before, a part of the test could go wrong without a warning.
- Notices it if another program answers in place of the sandbox, and then stops. The app also can't keep requests out of the test anymore.
- Gives exit code `2` if nobody reads the output anymore, such as with `| head`.
- The report and the help file are only readable by you, also if there was an older one that others could open.
- Passwords in an address are replaced in the report and in its `curl` commands.
- Text of an app or a compose file can't look like a line of unlatched itself anymore, in the report or in a question.
- Shows and saves the report, also if something goes wrong while removing the sandbox. `Ctrl+\` cleans up too.

## 0.2.4 - 2026-12-24

**Please update.** Earlier versions had mistakes that someone could use by giving you a compose file, an image or a project folder. Some of them worked before unlatched asked you anything.

- Reading a compose file doesn't contact any server anymore. With `extends`, a compose file could make unlatched send requests to any address, also in your own network. unlatched now refuses `extends` with an address, and with a file outside the folder of the compose file, because that can have the settings of a real app. Only plain names are allowed, such as `./base.yml`.
- Refuses `label_file:`. Docker reads that file before unlatched can leave it out, and it could be any file of yours, such as the `.env` of a real app. You can remove that line for the test.
- Refuses `include:` in every way that it can be written. In an unusual form it got through, and could then load the real `.env` of another app into the sandbox.
- `unlatched clean` only removes what unlatched made itself. An image can have the same label as our containers. Then `clean` offered to remove a real app with that label, with its data. Now it leaves those alone and names them.
- Saving a report never changes another file. If the folder had a link with the name of the report, unlatched wrote the report over the file behind that link.
- Always removes the sandbox, also if your terminal closes or the SSH connection is lost during a test. Before, the app could keep running.
- Works with an app whose start page never ends, such as a live stream. Before, unlatched kept reading it until the memory was full.

## 0.2.3 - 2026-12-24

**Please update. All earlier versions could go on testing a real app of yours.** If the app in the sandbox stopped during the test, unlatched could continue with another app on your network that has the same name and port. There it did what it does with every app: open pages, make an account or log in, save test data, upload small files, and try a few well-known logins. An address as the name of a service, such as `192.168.1.10`, had the same result, also if nothing stopped.

Do you have a real app with the same name and port as one that you tested? Then look in it for an account called `unlatched` or `guest` with a code behind it, and for things with a name such as `unlatched-3f9c1a7e`. You can remove those. If a password doesn't work anymore, unlatched may have changed it, so set a new one.

- Only sends requests to the containers of the test itself. If the app stops, unlatched doesn't look for it anywhere else.
- Refuses a compose file with a service that is named after an address, such as `192.168.1.10` or `localhost`.

## 0.2.2 - 2026-12-24

- Stops before it starts an app if a filter in Linux (`rp_filter`) is off, and shows the command that turns it on. Without that filter, an app in the sandbox could send packets to services on your computer. It never got an answer.
- Notices when a part of the app stops with an error, such as a database without a password. The report names it and shows its last messages on the screen. Before, the result could still be "Nothing found". Now the exit code is `2`, unless something was found.
- Gets into apps whose setup asks for a secret or code that they only save in a file. If the log of the app names that file, unlatched reads it inside the sandbox and fills in the code. The code is never in the report. With `--manual`, you get the command to read it yourself.
- If the setup asks for a code that unlatched can't find, the message now says so.
- Gets through a setup where the button on the second page only works after you choose something.
- Gets into apps that want a new password, or also a new name, right after the first login. The browser chooses them.
- Gets into apps whose start page is the same before and after logging in, or that ask for your password again on the page after that, for example to add an email address.
- Works if you test two apps at the same time on first use. Before, one of the two could stop with an error, because both download the same files for the automatic browser.
- Doesn't ask you to review WebAssembly files (`application/wasm`) anymore. They are code that came with the app, just like its scripts.

## 0.2.1 - 2026-12-23

- A test that got no further than the start page doesn't end with "Nothing found" anymore. It says that too little was tested, with exit code `2`.
- After a confirmed finding, the report first asks you to check if the app is meant to work that way, before you report it to its makers.
- `--version` shows which version you have.

## 0.2.0 - 2026-12-23

- Makes a second account, and finds private pages that other accounts can open.
- Finds open addresses that scanners try first, such as `/.git/config` and `/metrics`.
- Shows which other servers the app and its pages tried to contact.
- `--compare` shows what is new, the same, gone or not tested since an earlier report. The exit code is then only `1` for something new.
- The JSON report has a new format, `2`. It has every tested address, the versions of the images, and which check a finding comes from.
- Keeps up with apps that replace the session with every answer. Before, the report could say that the session ended during the test.
- Gets into more apps: with a login from `--env-file`, with one form for both logging in and signing up, and with a setup that asks to choose something and then starts the app again.
- Works with apps that only work on their own address, such as `http://localhost:3000`. With `--manual`, it suggests another address for them, or warns that the app can send you to your real one.
- Works with apps whose pages use another port of the compose file, such as an API on `http://localhost:8000`, and tests that part too.
- Notices that it is logged in if the start page only has a button to log in, and no form.
- Doesn't report the login page anymore if the app started with a setup.
- Apps that look for updates at their start are ready sooner, because the sandbox answers at once that the server doesn't exist.

## 0.1.0 - 2026-12-23

The first version.

- Starts a copy of an app from its `docker-compose.yml`, in a sandbox without internet and with empty data.
- An automatic browser signs up or logs in, saves test data, uploads files and clicks around. With `--manual`, you do that yourself.
- Finds pages and files that answer without a login.
- Finds open folder listings.
- Finds sessions that still work after logging out.
- Finds well-known logins, such as `admin / admin`, and sign-up that stays open to strangers.
- Shows what was not tested, including the other ports in the compose file.
- Writes the report to the screen, to Markdown and to JSON.
