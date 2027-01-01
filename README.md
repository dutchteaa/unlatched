<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/logo-dark.svg">
    <img src="docs/images/logo-light.svg" alt="unlatched" height="80">
  </picture>
</h1>

<p align="center">
  <strong>Find out what your self-hosted apps leave open, before someone else does.</strong><br>
  Give it a <code>docker-compose.yml</code>. It tests a copy of the app and shows what answers without a login.
</p>

<p align="center">
  <a href="https://unlatched.dev/">Website</a> |
  <a href="https://unlatched.dev/docs/">Docs</a> |
  <a href="https://discord.gg/UuqkAwJURq">Discord</a> |
  <a href="#quickstart">Quickstart</a> |
  <a href="#how-it-works">How it works</a> |
  <a href="#what-it-finds">What it finds</a> |
  <a href="#what-it-does-not-test">Limits</a> |
  <a href="#questions">Questions</a> |
  <a href="#contributing">Contributing</a>
</p>

<div align="center">

[![Tests](https://github.com/dutchteaa/unlatched/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/dutchteaa/unlatched/actions/workflows/test.yml)
[![License](https://img.shields.io/github/license/dutchteaa/unlatched?label=License)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776ab)
![Linux](https://img.shields.io/badge/Platform-Linux-555)

</div>

<p align="center">
  <img src="docs/images/example.png" alt="unlatched tests an app and reports that anyone can read /api/notes and four uploaded files without logging in" width="720"><br>
  <sub>Part of a real run on <a href="tests/apps/leaky">leaky</a>, a test app in this repository with mistakes on purpose.</sub>
</p>

## What is unlatched?

You found a nice app, you have its `docker-compose.yml`, and you wonder what it leaves open. A login page doesn't tell you much: the page can be locked while the data behind it is open to anyone who knows the address.

unlatched finds out by trying. It starts a copy of the app in an isolated sandbox, and an automatic browser signs up, saves some test data, uploads files and clicks around. Then it asks for the same pages again **without a login**, and shows you what still answers.

Your running app and your data are never touched.

## Who is it for?

unlatched is made for people who run apps at home and want to know:

- What could a stranger see if I open this app to the internet?
- What does this small project that I found yesterday leave open?
- Does logging out really log me out?
- Which other servers does this app talk to?

You don't need an API description, a config file or a security background.

If you make an app yourself, read [Before you release your app](https://unlatched.dev/docs/release/). [Your coding agent](#with-a-coding-agent) can use unlatched too.

## How it works

```mermaid
flowchart LR
  file[docker-compose.yml] --> unlatched
  unlatched --> report[Report]
  subgraph sandbox [Sandbox without internet]
    browser[Automatic browser] --> proxy[Recording proxy]
    proxy --> app[Copy of the app]
  end
  unlatched -- "same pages, no login" --> proxy
```

1. **Start.** unlatched makes a safer version of your compose file and starts it with empty data.
2. **Use.** The browser looks around as a visitor, then signs up or logs in and uses the app. The proxy records every request.
3. **Ask again.** unlatched repeats the recorded page requests without a login and compares the answers. Then it makes a second account, and tries to open the private pages of the first one.
4. **Log out.** The browser logs out, and unlatched checks if the old session still works. Then it comes back as a stranger, and tries to get in with a well-known login.
5. **Report and clean up.** You get the report, and the sandbox is removed.

## What it finds

| Check | Example |
| --- | --- |
| **Pages and files that answer without a login** | Your notes are behind a login page, but `/api/notes` gives them to anyone |
| **Open folder listings** | `/files/` shows the name of every upload |
| **Private pages that other accounts can open** | `/notes/7` asks for a login, but doesn't check whose note it is |
| **Addresses that scanners try first** | `/.git/config` gives away the source code, and nobody noticed because no page links to it |
| **Sessions that survive a logout** | Someone with a copied cookie is still logged in after you log out |
| **Well-known logins** | `admin / admin` works, and the app never asked you to change it |
| **Apps that believe who you say you are** | Sending `Remote-User: admin` or `X-Forwarded-For: 127.0.0.1` opens private pages without a login |
| **Sign-up that stays open** | You made your account, and the next stranger can make one too |
| **Apps without a login** | One visitor saves something, and every other visitor can see it |

It also shows **which other servers the app tried to contact**, such as one for updates or statistics. The sandbox has no internet, so nothing is sent.

Every finding has a label:

- **Confirmed:** there is proof that it is open. For example, the answer contains the random text that unlatched saved while it was logged in. It can still be meant that way.
- **Review:** it looks odd, but only you can decide. Open it in a private window and see for yourself.

## Features

- Signs up, logs in, finishes setup pages and logs out by itself. The browser can also read Dutch, German, French and Spanish pages.
- Finds the login in your compose file, the password that some apps print in their log, or the code for their setup that they save in a file.
- Works with apps that only speak HTTPS, apps you built with `docker compose build`, apps that need their own address on `localhost`, and apps whose pages and API are on different ports.
- Lets you take over in your own browser if the automatic one can't get in, and saves `unlatched-help.md` so you can share where it got stuck.
- Lets [a coding agent](#with-a-coding-agent) get in for you, over MCP, for apps that you make yourself.
- Says how to check every finding yourself, mostly with one `curl` command.
- Writes the report to your screen, to Markdown and to JSON.
- Shows what is new since an earlier report, for example after an update of the app.
- Always says how much was tested and what was skipped.
- Has exit codes for use in scripts.

## Quickstart

### Requirements

- Linux, with Python 3.12 or newer (`uv` downloads Python 3.12 for you if your system has an older one).
- A recent [Docker Engine](https://docs.docker.com/engine/install/) with Docker Compose, and permission for your user to run `docker` (usually through the `docker` group). Packages from your Linux distribution can be too old. unlatched checks this and tells you. Docker Desktop and rootless Docker don't work (unlatched says so before it downloads anything), and neither does Docker on another computer, because unlatched can't check there if the app is isolated.
- About 4 GB of disk space, plus the app itself. Most of that is the automatic browser, which is downloaded once.

### 1. Install unlatched

With [uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
uv tool install unlatched
```

Or with [pipx](https://pipx.pypa.io/):

```bash
pipx install unlatched
```

### 2. Test an app

```bash
unlatched docker-compose.yml
```

You first see what is different from your compose file, and nothing starts until you say yes. A run usually takes one to five minutes, and longer the first time.

> [!NOTE]
> **It doesn't work by itself with every app.** We tried unlatched (up to version 0.6.0, December 2026) on 20 popular apps that it had never seen. About 1 in 3 went without help, most of the others worked with `--manual`, and a few did not work at all. If the browser can't get in, unlatched tells you why and [what to do next](https://unlatched.dev/docs/questions/#the-browser-cant-log-in-what-now).

**Want to see what it finds first?** Watch [the demo](https://unlatched.dev/demo/) of a real run in your browser, without installing anything. Or try unlatched on [leaky](tests/apps/leaky), a small app with mistakes on purpose. It should find ten:

```bash
git clone https://github.com/dutchteaa/unlatched
```

```bash
unlatched unlatched/tests/apps/leaky/docker-compose.yml
```

<p align="center">
  <img src="docs/images/leaky-run.gif" alt="Recording of a run on leaky: unlatched asks if it may start, tries the app step by step, and shows 6 confirmed findings and 4 to review, such as notes that anyone can read and a login with admin / admin that works" width="720"><br>
  <sub>This whole run on leaky is real. Only the speed is different: the waiting is shorter, and the report scrolls slower.</sub>
</p>

> [!IMPORTANT]
> Run it in a virtual machine if you don't trust the app. The sandbox is strict, but containers share the kernel of your computer, so they are not a perfect wall.

### 3. Read the report

It is on your screen, and in `unlatched-report.md` and `unlatched-report.json`.

**Not every finding is a mistake.** Many apps have things that are public on purpose, such as share links, a status page or profile pictures. unlatched can't know what you want to be public. You can.

**Found something real?** First look in the settings and the documentation of the app, because it can be meant to work this way. If it isn't, report it privately to the makers of the app. Look for a security policy in their repository. A public issue would tell everyone before it is fixed.

## Options

| Option | What it does |
| --- | --- |
| `--user`, `--password` | Log in with this account instead of signing up |
| `--manual` | Use the app yourself, in your own browser. unlatched tells you what to do, step by step |
| `--service`, `--port` | Choose what to open, if unlatched can't tell. The port is the one inside the container |
| `--env-file` | Test values for variables in the compose file. **Never use your real `.env`** |
| `--keep` | Leave the app running, so you can try the `curl` commands. `unlatched clean` removes it |
| `--compare` | An earlier `unlatched-report.json`, to see what is new since then. For example after an update |
| `--output` | Folder for the report and `unlatched-help.md` |
| `--yes` | Don't ask any questions, for example in a script |
| `--version` | Show which version you have |

`unlatched clean` removes what earlier tests left behind, and `unlatched mcp` is for [a coding agent](#with-a-coding-agent).

Exit codes: `0` nothing found, `1` something found, `2` the test failed or was not complete (for example nothing behind the start page, a part stopped, or the run ended early). With `--compare`, `1` means that something new was found.

## With a coding agent

Do you make the app yourself? Then a coding agent, such as Claude Code or Codex, can run the test, repair what it finds, and test again. It can also sign up and log in if the automatic browser can't. unlatched still makes the sandbox, asks for the pages without a login, and decides what is a finding.

In Claude Code:

```bash
claude mcp add unlatched -- unlatched mcp
```

And [the skill](skills/unlatched/SKILL.md) that tells an agent when and how to use unlatched:

```bash
npx skills add dutchteaa/unlatched
```

Then ask for it, such as "test this app with unlatched, and repair what it finds". [With a coding agent](https://unlatched.dev/docs/agents/) explains the rest, also for other agents.

> [!WARNING]
> If the agent logs in for you, it reads the pages of the app, and a page can have text that tries to make it do something. unlatched marks that text, but can't stop an agent that believes it. So only do this with an app that you make yourself. What the agent reads also goes to the company behind its model.

## What it does not test

**"Nothing found" doesn't mean the app is safe.** It means nothing was found in the requests that were tested. unlatched does not test:

- Requests that change something, such as `POST`. Some apps use those for almost everything, and then the report warns you.
- Live connections, such as WebSockets. If the app uses them and unlatched found at most 2 private pages, the report warns you.
- Whether one user can see the data of another user, if the app doesn't let a second person sign up.
- Pages that the browser didn't open, apart from [13 well-known addresses](https://unlatched.dev/docs/limits/#pages-it-didnt-open) such as `/metrics`.
- Other ports in the compose file that the pages don't use: on other web ports, unlatched only takes a quick look at those 13 fixed addresses, and the usual ports of databases or non-web ports are not asked at all. The report says which ports only got this quick look and which were not tested, and you can test another web page with `--service` and `--port`.
- Known vulnerabilities in the software. Use a scanner such as [Trivy](https://github.com/aquasecurity/trivy) for that.

## How the sandbox protects you

unlatched never runs your compose file. It makes a new one, with only the parts that are known to be harmless.

| | In the sandbox |
| --- | --- |
| **Network** | The app can't reach the internet, your network or your computer. You can only open it on your own computer, on `127.0.0.1` |
| **Your data** | Volumes are new and empty, and your `.env` is not read. Only small files next to the compose file are copied, such as a config file, and you see which ones first. Files that are often private, such as `.ssh`, never are |
| **Extra power** | `privileged`, access to `docker.sock`, some `ulimits` and similar settings are removed. The report mentions that the app asks for them |
| **Cleaning up** | Only things that unlatched made are removed, also after Ctrl+C |

An app that can't work this way won't start. unlatched then shows the last messages of the app and what probably caused it.

## Questions

<details>
<summary><strong>Can I test a website, or an app that is already running?</strong></summary>

No, and that won't be added. unlatched only sends requests to containers it started itself, so nobody can use it against someone else's server.
</details>

<details>
<summary><strong>My compose file builds the image itself. Does that work?</strong></summary>

Yes, if you run `docker compose build` first. unlatched never builds apps itself, because a build runs code of the app with internet access. See [The sandbox](https://unlatched.dev/docs/sandbox/#the-app-wont-start) for details.
</details>

<details>
<summary><strong>Can I use it on a server over SSH?</strong></summary>

Yes, just run unlatched there. With `--manual`, it prints the command that makes the app open on your own computer.
</details>

<details>
<summary><strong>How do I remove everything?</strong></summary>

Remove leftovers with `unlatched clean`, then `uv tool uninstall unlatched`. The browser and proxy images (`mcr.microsoft.com/playwright/python` and `mitmproxy/mitmproxy` in `docker images`) stay in Docker until you remove them with `docker image rm`. The browser library is in `~/.cache/unlatched`.
</details>

## Made with AI

AI wrote most of the code of unlatched. I designed the sandbox and the rules it has to follow, read most of the code, and ran it on apps myself.

You don't have to take my word for it:

- [docs/design.md](docs/design.md) has the design and the hard rules, such as never touching your real data.
- The [tests](tests) check that an app in the sandbox can't reach the internet or your computer.
- They also run unlatched on an app with mistakes, and on [the same app without them](tests/apps/tight). It must find the first ones, and stay silent on the second.

## Contributing

Bug reports, ideas and code are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) explains how to start. **Please leave out findings about real apps**, because this repository is public.

Tried unlatched on an app? Tell how it went in [the form on GitHub](https://github.com/dutchteaa/unlatched/issues/new?template=tester.yml), also if it didn't work. You can name the app there, but leave out what it found in that app, because everyone can read it. You can also talk about it [on Discord](https://discord.gg/UuqkAwJURq) and ask questions there. Everyone can join Discord, so leave out findings about real apps there as well.

Found a security problem in unlatched itself? Report it privately, see [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE)
