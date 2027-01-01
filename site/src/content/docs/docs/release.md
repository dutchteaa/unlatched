---
title: Before you release your app
description: Test your own app with unlatched before you publish it, and repair what it finds.
---

Before you release `my-app`, run unlatched on a test copy to find pages that answer without a login. You know which pages should be public, so the report is quick for you to read.

## 1. Build first

unlatched never builds an app. A build runs app code with internet access outside the sandbox. Build it yourself first:

```bash
docker compose build
unlatched docker-compose.yml
```

Compose names your image `<project>-<service>`, such as `my-app-web`, using the top-level `name:` or your folder name. For `build:` without `image:`, unlatched looks for that image on your computer. It uses its ID, so Docker never downloads another image with that name. If it is missing, unlatched prints the `docker compose -f ... -p ... build` command you have to run.

Add an `image:` line if your image has another name. Build first too if a service has both `build:` and `image:`. Otherwise unlatched uses `image` and downloads it if it is not on this computer yet. [The sandbox](../sandbox/#the-app-wont-start) explains how `docker compose build` puts your build under that name.

Also put `.env` in `.dockerignore` before building. Otherwise your Dockerfile can copy a real `.env` into the image, and unlatched warns you about it.

## 2. Make test values

Pass a new file of made-up `NAME=value` lines with [`--env-file`](../options/#--env-file), never your real `.env`. unlatched never reads `.env` or `env_file:`, and it refuses a real `.env` next to or above your compose file.

```bash
unlatched docker-compose.yml --env-file test.env
```

:::note
If your app sends an email to verify a new account, turn that off in `test.env`, because no email can arrive in the sandbox. Find that setting in your app's documentation.
:::

## 3. If the browser can't get in

This happens often with an app that unlatched has not seen. The automatic browser cannot get in, and unlatched tells you why. In a terminal you can take over yourself. Without a terminal, or with `--yes`, it stops with exit code `2`. Exit code `2` is not a good result. It means the test failed or was not complete.

One way out is [`--user` and `--password`](../options/#getting-in) for a first account. The sandbox starts empty, so an account of your running app does not exist there. Pass a login the app makes on a fresh start, such as a default login or one from `test.env` settings. Never reuse a real password.

```bash
unlatched docker-compose.yml --user admin --password changeme
```

Or use [`--manual`](../options/#--manual) in a private window to do setup and sign-up yourself. Then the second account and well-known logins, such as `admin / admin`, are not tested. See [Questions](../questions/#the-browser-cant-log-in-what-now).

Or let [a coding agent](../agents/) do it. It can make the second account too, and unlatched still tries the well-known logins.

## 4. Read the result

Look first at confirmed findings that strangers can open from outside. A stranger needs no account, so those are the most urgent doors to close. The [report](../report/) puts confirmed before review. Inside each group, findings open from outside come first.

- **Confirmed:** there is proof, for example unlatched's saved text came back without a login.
- **Review:** it looks odd, but unlatched is not sure, for example the same answer with or without a login.

A page public on purpose still appears and stays in later reports, because unlatched has no ignore list. If you meant it to be public, you can leave it.

## 5. Repair, build again, run again

Save the first report with `--output` so the next run cannot replace it:

```bash
unlatched docker-compose.yml --env-file test.env --output before
```

Repair the code, build again, and compare with the old report in a new folder, so the old one stays untouched:

```bash
docker compose build
unlatched docker-compose.yml --env-file test.env --compare before/unlatched-report.json --output after
```

With `--compare`, exit code `1` means something **new** was found, not that old findings remain. [Compare with an earlier report](../report/#compare-with-an-earlier-report) explains the comparison.

## 6. In a script

Run unlatched with `--yes` in a script:

```bash
unlatched docker-compose.yml --yes --env-file test.env
```

`--yes` answers yes to every yes/no question. It does not type values or make login work. Missing `--env-file` values, a failed login, or a service or port it cannot pick still stop the run. Pass `--service` and `--port` yourself. `--manual` is refused.

- `0`: nothing found and test complete, or nothing new with `--compare`.
- `1`: confirmed or review findings, even if not complete, or new ones with `--compare`.
- `2`: failed or not complete. It says nothing about the app.

A run needs Linux with the normal Docker Engine. Docker Desktop and rootless Docker do not work. It downloads a browser of a few GB once, about 4 GB on disk. Our own tests run on GitHub Actions, but we have not tried unlatched as a step in the workflow of another app, there or at another hosted service.

## What it does not prove

unlatched only repeats requests that read and can miss pages. "Nothing found" is not proof, as [What it does not test](../limits/) explains. A result is about the requests of one run, so please don't use it as a badge or say "tested by unlatched, so it is safe".

## Found something in somebody else's app?

Found something in an app of somebody else? Read [You found something real](../report/#you-found-something-real). Check whether it is meant to be public, and report it privately, not in a public issue.
