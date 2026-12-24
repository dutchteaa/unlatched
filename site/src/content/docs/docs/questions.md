---
title: Questions
description: Common questions about unlatched.
---

## Can I test a website, or an app that is already running?

No, and that won't be added. unlatched only sends requests to containers it started itself, so nobody can use it against someone else's server.

## Can it break my running app?

It doesn't touch it. unlatched starts a copy with its own name, network and empty volumes. Your app can keep running.

## Do I have to know anything about security?

No. The report explains each finding in plain words, and gives you a command to check it.

## How long does a test take?

Usually one to five minutes. The first time is longer, because Docker has to download the browser and the app.

## The browser can't log in. What now?

Give it a login with `--user` and `--password`, or use the app yourself with `--manual`. See [Options](../options/#getting-in).

## My compose file builds the image itself. Does that work?

Yes, if you run `docker compose build` first. unlatched never builds apps itself, because a build runs code of the app with internet access. See [The sandbox](../sandbox/#the-app-wont-start) for details and tips on `.env` files.

## My app only speaks HTTPS. Does that work?

Yes, also with a self-signed certificate. The sandbox speaks HTTPS to the app, and you open it with `http://`. See [What it does not test](../limits/#apps-that-speak-https) for a few exceptions.

## Can I use it on a server over SSH?

Yes, just run unlatched there. With `--manual`, it prints the command that makes the app open on your own computer.

## Does it work on Windows or macOS?

Not directly. It needs Linux and Docker Engine. A virtual machine with Linux works. Docker Desktop doesn't, also not on Linux.

## Does it send anything to the internet?

It downloads the app, the browser and the proxy, and nothing else. The report stays on your computer.

## How do I remove everything?

First remove leftovers, then the program:

```bash
unlatched clean
```

```bash
uv tool uninstall unlatched
```

The browser and proxy images stay in Docker until you remove them with `docker image rm`. The browser library is in `~/.cache/unlatched`.

## Was it made with AI?

Yes, AI wrote most of the code. The maker designed the sandbox and the rules it has to follow, read most of the code, and ran it on apps. The [design and the hard rules](https://github.com/dutchteaa/unlatched/blob/main/CLAUDE.md) are public, and so are [the tests](https://github.com/dutchteaa/unlatched/tree/main/tests).

## Where can I ask something else?

[On Discord](https://discord.gg/UuqkAwJURq). You can also tell there how a test went, and that helps a lot, also if it didn't work. Leave out findings about real apps, because everyone can join.

## I found a mistake in unlatched

Please [fill in the form](https://github.com/dutchteaa/unlatched/issues/new?template=bug.yml). You can name the app that unlatched has trouble with, but leave out what it found in that app, because everyone can read it.
