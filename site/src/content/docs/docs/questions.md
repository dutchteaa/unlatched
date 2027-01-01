---
title: Questions
description: Which apps unlatched works with, what to do if it can't log in, what it sends, and how to remove it.
---

## Can I test a website, or an app that is already running?

No, and that won't be added. unlatched only sends requests to containers it started itself, so nobody can use it against someone else's server.

## Can it break my running app?

It doesn't touch it. unlatched starts a copy with its own name, network and empty volumes. Your app can keep running.

## Do I have to know anything about security?

No. The report explains each finding in plain words, and gives you a command to check it.

## How long does a test take?

Usually one to five minutes. The first time is longer, because Docker has to download the browser and the app. An app that allows only so many requests per minute can take a few minutes more, because unlatched waits for it.

## Does it work with every app?

Not by itself. We tried unlatched (up to version 0.6.0, December 2026) on 20 popular apps that it had never seen. With about 1 in 3 it did everything by itself, most of the others worked with `--manual`, and a few did not work at all.

When the browser can't get in, unlatched says why and what to do next. In a terminal it offers to go on in your own browser. Without a terminal, or with `--yes`, it stops with exit code `2`. Exit code `2` means failed or not complete, it does not mean that the app is fine. See [The browser can't log in](#the-browser-cant-log-in-what-now) for what to do then.

## The browser can't log in. What now?

The automatic browser can also read Dutch, German, French and Spanish pages, and handles two-step login pages, login forms inside a frame, and buttons that only show an icon.

When it still can't get in, unlatched tells you why and what to do next:

- **Email verification or a sign-in link:** no email can arrive in the sandbox, also not in your own browser or for a coding agent. Turn off email verification or set a login in `--env-file`.
- **A captcha:** unlatched doesn't solve captchas (an answer, a picture or a sum). An ordinary checkbox "I am not a robot" only gets ticked if the form says that it is required. Sign up yourself in your own browser with `--manual`.
- **The app only gives errors:** often it misses its settings. If your compose file has an `env_file` or variables without a value, unlatched names them. Give made-up values with [`--env-file`](../options/#--env-file).
- **No login or sign-up page:** if the app really has none, unlatched looks if one visitor can see what another one saved, and reports that. If it says that it could not get in, it could not prove that. Then open the app yourself with `--manual`.
- **Every page gave an error, such as a `400`:** some apps only accept their own address, and refuse `127.0.0.1`. The last messages of the app are on your screen. Look for a setting for the names or hosts that are allowed, and add `127.0.0.1` in a copy of your compose file.
- **The page sent nothing:** the browser filled in a form and pressed the button, but the page sent nothing to the app. Maybe the page needs more time, or wants something else first. Do that step in your own browser with `--manual`.
- **Too many requests:** the app allows only so many per minute, and waiting was not enough. Many apps have a setting for this limit, so make it higher for the test. Or use `--manual`, because your own browser is a bit slower.
- **Anything else:** the sandbox starts empty, so an account of your real app is not there. Some apps always start with the same login, and that is often in their documentation. Give it to unlatched with `--user` and `--password`. Other apps can make a first account from a setting in the compose file. Make a copy of your compose file for that, with a made-up password. Or log in and click around in your own browser with `--manual`. See [Options](../options/#getting-in).

Do you make the app yourself? Then [a coding agent](../agents/) can do this part for you.

When the automatic browser can't get in, unlatched also saves a file called `unlatched-help.md` in your current folder (or the folder from `--output`), readable only by you. Nothing is ever sent anywhere by itself.

**What is in `unlatched-help.md`:** the versions of unlatched, Docker and Compose, the image digests and names of images that everyone can download (such as from Docker Hub or `ghcr.io`; `build:` images only say `built with docker compose build`, and all others say `an image of your own`), which keys were changed or removed in the compose file, why the browser stopped, and the steps it took (paths without query values, field and button labels, and short messages the page showed).

**What it tries to leave out:** passwords, logins, setup codes, settings from your compose file and `--env-file`, words from copied files, folder and container names, query values, and server or email addresses.

**Read the file before you share it.** unlatched hides too much rather than too little, but it can't know everything that is private to you — for example, private text baked into an image you built yourself. Once you checked it, paste it into [the bug form on GitHub](https://github.com/dutchteaa/unlatched/issues/new?template=bug.yml) or share it [on Discord](https://discord.gg/UuqkAwJURq).

## Can my coding agent use it?

Yes, with `unlatched mcp`. The agent can run the test, repair what was found in your app, and test again. It can also log in if the automatic browser can't, but only let it do that with an app that you make yourself. [With a coding agent](../agents/) explains why, and how to set it up.

## My compose file builds the image itself. Does that work?

Yes, if you run `docker compose build` first. unlatched never builds apps itself, because a build runs code of the app with internet access. See [The sandbox](../sandbox/#the-app-wont-start) for details and tips on `.env` files.

## My app only speaks HTTPS. Does that work?

Yes, also with a self-signed certificate. The sandbox speaks HTTPS to the app, and you open it with `http://`. See [What it does not test](../limits/#apps-that-speak-https) for a few exceptions.

## Can I use it on a server over SSH?

Yes, just run unlatched there. With `--manual`, it prints the command that makes the app open on your own computer. If the server's address in that command doesn't connect, replace it with the address you use for SSH.

## Does it work on Windows or macOS?

Not directly. It needs Linux and the normal Docker Engine. A virtual machine with Linux works. If you start it in Windows itself, it only tells you this.

Docker Desktop, rootless Docker and Docker on another computer don't work either. unlatched can't check there if the app is isolated. For Docker Desktop and rootless Docker, it says so before it downloads anything; for Docker on another computer, it stops either then or before the app starts. If you also have the normal Docker Engine on the same machine, start unlatched like this:

```bash
DOCKER_HOST= DOCKER_CONTEXT=default unlatched docker-compose.yml
```

Put the same words in front of `unlatched clean`.

## Does it send anything to the internet?

It downloads the app, the browser, the small browser library from PyPI, and the proxy, and nothing else. The report stays on your computer.

If you let [a coding agent](../agents/#is-this-safe) use unlatched, that agent does send something: what it reads goes to the company behind its model, such as the report and pages of the test copy.

## How do I remove everything?

First remove leftovers, then the program:

```bash
unlatched clean
```

```bash
uv tool uninstall unlatched
```

The browser and proxy images (`mcr.microsoft.com/playwright/python` and `mitmproxy/mitmproxy` in `docker images`) stay in Docker until you remove them with `docker image rm`. The browser library is in `~/.cache/unlatched`.

## Was it made with AI?

Yes, AI wrote most of the code. The maker designed the sandbox and the rules it has to follow, read most of the code, and ran it on apps. The [design and the hard rules](https://github.com/dutchteaa/unlatched/blob/main/docs/design.md) are public, and so are [the tests](https://github.com/dutchteaa/unlatched/tree/main/tests).

## Where can I ask something else?

To tell how a test went on an app, use [the form on GitHub](https://github.com/dutchteaa/unlatched/issues/new?template=tester.yml), also if it didn't work. You can name the app there, but leave out what it found in that app, because everyone can read it. To ask a question, go [on Discord](https://discord.gg/UuqkAwJURq), where you can also tell how a test went. Everyone can join Discord, so leave out findings about real apps there too.

## I found a mistake in unlatched

Please [fill in the form](https://github.com/dutchteaa/unlatched/issues/new?template=bug.yml). You can name the app that unlatched has trouble with, but leave out what it found in that app, because everyone can read it.
