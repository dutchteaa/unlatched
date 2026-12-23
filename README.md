# unlatched

**Find out what your self-hosted apps leave open, before someone else does.**

You found a nice app, you have its `docker-compose.yml`, and you wonder if you can trust it. Give the file to unlatched:

```bash
unlatched docker-compose.yml
```

It starts a copy of the app in an isolated sandbox. An automatic browser signs up, saves some test data, uploads a file and clicks around. Then unlatched asks for the same pages again **without a login**, and shows you what still answers.

You don't need an API description, a config file or a security background. It never touches your running app or your data.

```text
Trying to get in...
  created an account
Saving test data and clicking around. This can take a few minutes...
  opened 9 pages, sent 6 forms, uploaded 4 files

Asking for the same pages without a login...
Logging out, to test if the session really ends...

Result: 3 confirmed and 1 to review, in the 12 requests we tested.

CONFIRMED: Anyone can read this without logging in
  The answer contains the text we saved in the app while logged in, so other private
  data is probably readable too. Some apps make new things public unless you choose
  otherwise. Is that what you want? Then you can ignore this.

  What we saw: the answer contains unlatched-4190250d
    /api/notes
    /files/afa0b0d97b54.txt
  Try it: curl http://127.0.0.1:43011/api/notes
```

*Shortened output from the [leaky test app](tests/apps/leaky) in this repository.*

## What it finds

| Check | Example |
|---|---|
| **Pages and files that answer without a login** | Your notes are behind a login page, but `/api/notes` gives them to anyone |
| **Open folder listings** | `/files/` shows the name of every upload |
| **Sessions that survive a logout** | Someone with a copied cookie is still logged in after you log out |

A finding is **confirmed** if the answer contains the random text that unlatched saved while it was logged in. Everything else that looks odd is marked **review**: open it yourself and decide. Every finding comes with a `curl` command to see it with your own eyes.

## Install

You need:

- Linux, with Python 3.12 or newer
- A recent [Docker Engine](https://docs.docker.com/engine/install/) with Docker Compose. Packages from your Linux distribution can be too old. unlatched checks this and tells you.
- About 3 GB of disk space. Most of that is the automatic browser, which is downloaded once.

With [uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
uv tool install git+https://github.com/dutchteaa/unlatched
```

Or with [pipx](https://pipx.pypa.io/):

```bash
pipx install git+https://github.com/dutchteaa/unlatched
```

> [!IMPORTANT]
> Run it in a virtual machine if you don't trust the app. The sandbox is strict, but containers share the kernel of your computer, so they are not a perfect wall.

## Use

```bash
unlatched docker-compose.yml
```

You first see what is different from your compose file, and nothing starts until you say yes. A run usually takes one to five minutes, and longer the first time. The report is on your screen, and in `unlatched-report.md` and `unlatched-report.json`.

| Option | What it does |
|---|---|
| `--user`, `--password` | Log in with this account instead of signing up. For apps with a default login |
| `--manual` | Use the app yourself, in your own browser. unlatched tells you what to do in three steps |
| `--service`, `--port` | Choose what to open, if unlatched can't tell |
| `--env-file` | Test values for variables in the compose file. **Never use your real `.env`** |
| `--keep` | Leave the app running, so you can try the `curl` commands. `unlatched clean` removes it |
| `--output` | Folder for the report |
| `--yes` | Don't ask any questions, for example in a script |

If the automatic browser can't get in, it says why and lets you take over in your own browser.

Exit codes for scripts: `0` nothing found, `1` something found, `2` the test failed.

## How to read the result

**Not every finding is a mistake.** Many apps have things that are public on purpose, such as share links, a status page or profile pictures. unlatched can't know what you want to be public. You can.

**"Nothing found" doesn't mean the app is safe.** It means nothing was found in the requests that were tested. The report always says how many that were, and what was skipped. unlatched does not test:

- Requests that change something, such as `POST`. Some apps use those for almost everything, and then the report warns you.
- Live connections, such as WebSockets
- Whether one user can see the data of another user
- Pages that the browser didn't open
- Known vulnerabilities in the software. Use a scanner such as [Trivy](https://github.com/aquasecurity/trivy) for that.

**Found something real?** Report it privately to the makers of the app. Look for a security policy in their repository. A public issue would tell everyone before it is fixed.

## What happens to your compose file

unlatched never runs your compose file. It makes a new one, with only the parts that are known to be harmless.

- **No connection to the outside.** The app can't reach the internet, your network or your computer. It only opens on your own computer, on `127.0.0.1`.
- **None of your data.** Volumes are new and empty, and your `.env` is not read. Only small files next to the compose file are copied, such as a config file. You see which ones before the start.
- **No extra power.** Things like `privileged` and access to `docker.sock` are removed. The report mentions that the app asks for them.
- **It cleans up after itself.** Only things that unlatched made are removed, also after Ctrl+C.

An app that can't work this way won't start. unlatched then shows the last messages of the app and what probably caused it.

## Questions

**Can I test an app that is already running, or a website?**
No, and that won't be added. unlatched only sends requests to containers it started itself, so nobody can use it against someone else's server.

**My compose file builds the image itself.**
That isn't supported yet. The app needs a published image.

**The app isn't on my own computer, but on a server I use with SSH.**
Just run unlatched there. With `--manual`, it prints the command that makes the app open on your own computer.

**How do I remove everything?**
Remove leftovers with `unlatched clean`, then `uv tool uninstall unlatched`. The browser and proxy images stay in Docker until you remove them with `docker image rm`. The browser library is in `~/.cache/unlatched`.

## Contributing

Bug reports and ideas are welcome. **Please leave out findings about real apps**, because this repository is public.

```bash
uv sync
uv run pytest -m "not docker"   # fast
uv run pytest -m docker         # needs Docker
uv run ruff check . && uv run ruff format .
```

Every check is tested on two versions of the same small app: [leaky](tests/apps/leaky) has the bugs, and [tight](tests/apps/tight) doesn't. A false alarm is as serious as a missed bug. [CLAUDE.md](CLAUDE.md) describes the design and the rules that keep users safe.

## License

[MIT](LICENSE)
