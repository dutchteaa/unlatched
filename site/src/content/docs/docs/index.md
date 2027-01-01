---
title: Test your first app
description: Install unlatched, and find out in a few minutes what a self-hosted app from a docker-compose.yml shows without a login.
---

You need the `docker-compose.yml` of an app. unlatched starts a copy of that app with empty data, uses it with an automatic browser, and shows you what still answers without a login.

## What you need

- **Linux**, with Python 3.12 or newer (`uv` downloads Python 3.12 for you if your system has an older one).
- **A recent [Docker Engine](https://docs.docker.com/engine/install/)** with Docker Compose, and permission for your user to run `docker` (usually through the `docker` group). The version from your Linux distribution can be too old. unlatched checks this and tells you. Docker Desktop and rootless Docker don't work (unlatched says so before it downloads anything), and neither does Docker on another computer, because unlatched can't check there if the app is isolated.
- **About 4 GB of disk space**, plus the app itself. Most of that is the automatic browser, which is downloaded once.

:::caution[Don't trust the app?]
Then run unlatched in a virtual machine. The sandbox is strict, but containers share the kernel of your computer, so they are not a perfect wall.
:::

## 1. Install unlatched

With [uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
uv tool install unlatched
```

Or with [pipx](https://pipx.pypa.io/):

```bash
pipx install unlatched
```

## 2. Start the test

Go to the folder with the compose file, and run:

```bash
unlatched docker-compose.yml
```

You first see what will be different from your compose file. Nothing starts until you say yes.

Then you can sit back. unlatched signs up, saves some test data, uploads files, clicks around and logs out again. The automatic browser can also read Dutch, German, French and Spanish pages. This usually takes one to five minutes, and longer the first time.

### Try it on our test app first

[The demo](../demo/) shows what unlatched looks for, without installing anything.

Want to see a real report before you test an app of your own? [leaky](https://github.com/dutchteaa/unlatched/tree/main/tests/apps/leaky) is a small notes app with mistakes on purpose. Download it, and run unlatched on it. It should find ten:

```bash
git clone https://github.com/dutchteaa/unlatched
```

```bash
unlatched unlatched/tests/apps/leaky/docker-compose.yml
```

### If the browser can't get in

We tried unlatched (up to version 0.6.0, December 2026) on 20 popular apps that it had never seen. With about 1 in 3 it did everything by itself, most of the others worked with `--manual`, and a few did not work at all.

Some apps ask to verify an email address (no email can arrive in the sandbox), have a captcha (unlatched doesn't solve captchas), or have a sign-up page that is too unusual for the automatic browser. unlatched tells you why it stopped and what to do next. In a terminal, it lets you do that part in your own browser and tells you what to click (without a terminal, or with `--yes`, it stops with exit code `2`, which means that the test was not complete). It also saves `unlatched-help.md` so you can share where the browser got stuck; see [Questions](questions/#the-browser-cant-log-in-what-now). If you make the app yourself, [a coding agent](agents/) can do that part for you.

Does the app have a fixed login, such as `admin` with a password you know? Then give it to unlatched:

```bash
unlatched docker-compose.yml --user admin --password changeme
```

Never use a password that you also use somewhere else.

Some apps ask for a secret or a code in their setup, which they saved in a file in their own container. If the log of the app names that file, unlatched reads it from the test copy and fills in the code for you. If you take over in your own browser, it shows the command to read the code.

## 3. Read the report

The report is on your screen, and saved as `unlatched-report.md` and `unlatched-report.json`. Re-running in the same folder replaces them; use [`--output`](options/#--output) to keep separate runs. After that, unlatched removes the copy of the app.

**Not every finding is a mistake.** Some things are public on purpose. [Read the report](report/) explains how to tell the difference.

If you make an app yourself, read [Before you release your app](release/) and [With a coding agent](agents/).
