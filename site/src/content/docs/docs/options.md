---
title: Options
description: Every option of unlatched, with an example.
---

Most of the time you don't need any:

```bash
unlatched docker-compose.yml
```

## Getting in

### `--user` and `--password`

Log in with this account instead of signing up. They belong together. The sandbox starts empty, so this only works for a login that the app makes by itself, and not for an account of your real app.

```bash
unlatched docker-compose.yml --user admin --password changeme
```

Some apps want a new password right after the first login. The browser then chooses one, only in the test copy.

Other programs on your computer can see a password in a command. Set `UNLATCHED_PASSWORD` instead if you mind that.

### `--manual`

Use the app yourself, in your own browser. unlatched tells you what to do in three steps, and asks you to press Enter after each one. If the app starts with a setup, there is one more: open the login page as a visitor, in another browser. Without that, the report can ask you to look at some pages that are open on purpose. Use a private window, so cookies from your other apps stay out of the sandbox.

Does the app have no login? Then open the start page in the first step, and just press Enter in the last one.

Unlike the automatic browser, your own browser can still reach the internet and other servers on your network. unlatched blocks redirects that lead out of the sandbox, but a page can still send your browser elsewhere through a script or a link, so use `--manual` only for an app you would also open normally.

Type the address in yourself, because unlatched refuses a link from another website. Other programs on the same computer can open the app too, and [that can change the result](../limits/#in-your-own-browser).

```bash
unlatched docker-compose.yml --manual
```

Some apps send your browser to their own address, such as `http://localhost:3000`. That can be your real app instead of the test. unlatched suggests another address before it starts, and warns you if the app still uses its own one.

Does the setup ask for a code that the app saved in a file? If the log of the app names that file, unlatched shows the command to read it.

## Choosing what to test

### `--service` and `--port`

What to open, if the compose file has more than one web page and unlatched can't tell which one is the app. The port is the one inside the container, and not the one that you type in your browser. In `ports: ["8080:80"]`, that is `80`. If the app opens on an HTTP port that only sends visitors to HTTPS on another port, use `--port` to choose the HTTPS port.

Does the compose file have no port at all? Then look in the guide of the app for the port of its pages. With only one service, `--port` is enough.

```bash
unlatched docker-compose.yml --service web --port 8080
```

### `--env-file`

A file with test values, if the compose file needs variables or an `env_file`. unlatched tells you which ones are missing.

```bash
unlatched docker-compose.yml --env-file test.env
```

**Never use your real `.env`.** Make up new values. unlatched refuses the `.env` next to your compose file, and one in a folder above it.

## Before and after

### `--yes`, `-y`

Don't ask any questions, for example in a script. If the browser can't get in, the test fails instead of asking you to help. If one service has a plain HTTP port and another only has `443` or `8443`, `--yes` opens the plain HTTP port and says so (use `--service` and `--port` if you meant the other one).

```bash
unlatched docker-compose.yml --yes
```

### `--keep`

Leave the app running after the report, so you can try the `curl` commands. Remove it with `unlatched clean`. Until then, every program on your computer can open the app. If the proxy of the sandbox stopped during the test, the app can't be opened anymore and is still removed.

```bash
unlatched docker-compose.yml --keep
```

### `--compare`

Show what is new since an earlier report, for example after an update of the app. Give it the JSON file of that report.

```bash
unlatched docker-compose.yml --compare unlatched-report.json
```

New findings come first, with the full explanation. What stayed the same is one line. unlatched reads the old report before it starts, so the new one can have the same name.

With this option, the exit code is only `1` if something **new** was found. [Compare with an earlier report](../report/#compare-with-an-earlier-report) explains the rest.

### `--output`

The folder for the report, and for `unlatched-help.md` if the browser can't get in. Without this, it is the folder you are in, and a new run replaces an earlier report there.

```bash
unlatched docker-compose.yml --output reports
```

### `--version`

Show which version of unlatched you have. Please add it to a bug report.

```bash
unlatched --version
```

### `--help`

Show the commands and an example. Run `unlatched run --help` to see all options.

## Removing leftovers

```bash
unlatched clean
```

This removes what earlier tests left behind, and asks before every one of them. It never touches other containers.

## For a coding agent

```bash
unlatched mcp
```

You don't start this yourself: your agent does. See [With a coding agent](../agents/). With `--yes`, the agent can start an app without getting the list of changes first.

## Exit codes

For use in scripts:

| Code | Meaning |
| --- | --- |
| `0` | Nothing found in the requests that were tested. With `--compare`: nothing new |
| `1` | Something was found, confirmed or review. With `--compare`: something new |
| `2` | The test failed or was not complete (for example nothing behind the start page, no page that changes with a login, a part stopped, or the run ended early). It says nothing about the app |
