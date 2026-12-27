---
title: The sandbox
description: What happens to your compose file, and what to do if an app won't start.
---

unlatched never runs your compose file. It makes a new one, with only the parts that are known to be harmless, and shows you the differences before anything starts.

## What changes

| In your file | In the sandbox |
| --- | --- |
| `image` | Shown in the list before starting. An image from an IP address, this computer, or a private name in `/etc/hosts` (such as `localhost:5000/app` or a server on your network) is not downloaded automatically; run `docker pull` yourself first if you trust it. As with every `docker pull`, a registry can send Docker to another address to log in. If Docker can tell that you built the image yourself, unlatched says so, because your `.env` can be in it |
| `ports` | Not published. You can only open the app on your own computer, on `127.0.0.1` |
| Volumes | New and empty |
| `restart` | Only used while the app starts, and at most 8 times. After that, a part that stops stays stopped, so the report can say so |
| A small file next to the compose file, such as a config file | Mounted from a copy. You see which files first, with a reminder to check that they hold no passwords or keys |
| Files that are often private, such as `.ssh`, `.git`, `.netrc` and `.docker/config.json`. In a home folder: every hidden file | Never copied. A file is left out, so the app has the one from its image, if there is one. A folder is new and empty |
| Any other folder of yours | New and empty |
| Any other file of yours, such as one that is too big or in another folder | Left out, so the app has the one from its image, if there is one |
| The time zone of your computer (`/etc/localtime` and `/etc/timezone`) | Left out, so the app can use another time zone |
| `.env`, `env_file` and similar files (`.envrc`, `.env-prod`, `.env_live`, `env`, also with capitals) | Not read and not copied. If your compose file mounts one, it is left out |
| `docker.sock`, `privileged`, `cap_add`, `devices`, `security_opt` that turns protection off, host network, `ulimits` that let an app go before your other programs, and similar settings | Removed. The report mentions that the app asks for them |
| Addresses of your real app, such as `APP_URL` | Replaced with the address of the sandbox |
| The app's own address on your computer, such as `http://localhost:3000` | Only used by the automatic browser, inside the sandbox. Nothing opens on that port of your computer |
| Apps that only speak HTTPS | The sandbox speaks HTTPS to the app, even with a self-signed certificate, and you open it with `http://` |
| Everything else that isn't known to be harmless | Removed and listed |

## What the app can reach

Nothing outside the sandbox. The app can't reach the internet, your network or services on your computer. The automatic browser is locked in too, and its pages can't reach another container by its internal name either (your own browser normally can't do that, and the report names any address a page tried to open that way). And unlatched itself only sends requests to the containers of this test, also if the app stops halfway.

While the automatic browser tests the app, nobody else can open it: other programs and websites get an error. In your own browser, that is [a bit different](../limits/#in-your-own-browser).

unlatched tests this before it starts an app. If your version of Docker can't isolate it, unlatched stops and tells you to update.

It also checks a filter in Linux, called `rp_filter`. If that is off, an app could still send packets to services on your computer, although it never gets an answer. unlatched then stops and shows the command that turns the filter on. That lasts until you restart your computer. To keep it on:

```bash
echo 'net.ipv4.conf.default.rp_filter = 2' | sudo tee /etc/sysctl.d/60-unlatched.conf
```

With [`--manual`](../options/#--manual), your own browser can still reach the internet and other servers on your network. unlatched stops redirects out of the sandbox, but a page can still send your browser elsewhere through a script or a link, so use `--manual` only for an app you would also open normally.

Every container also gets wide limits for memory, processes and logs, to limit what one container can use (an app with many parts can still use a lot). If your computer runs out of memory, Linux stops the sandbox first. Starting the containers stops after 15 minutes, and testing stops after one hour (time waiting for you in your own browser doesn't count).

While waiting for the app to start, unlatched waits up to 45 seconds if the app answers with a `500` error (for example while a database is still starting), with a start page that keeps reloading itself, or with one that only has a message on it, such as "Starting, please wait". It tells you while it waits. If a part stops with an error and your compose file has `restart` for it, Docker starts it again, because some apps stop until their database is ready.

## What is removed afterwards

Everything unlatched made: containers, volumes, networks and recordings. This also happens after Ctrl+C. Things that unlatched didn't make are never removed. If `unlatched clean` finds something with its label that it can't be sure about, it only tells you the name.

If your computer switched off halfway, run `unlatched clean`.

Do you use more than one Docker? Then select the one where the test ran before you run `unlatched clean`. With another one selected, the sandbox stays, and unlatched tells you how to go on.

:::note
Containers are not a perfect wall. Use a virtual machine for an app that you don't trust.
:::

## The app won't start

Some apps can't work with these limits. unlatched then shows the last messages of the app, and the most likely cause if it can find one. These are the usual ones:

**A value is missing.** Make a file with made-up values, and pass it with `--env-file test.env`. If a variable in the compose file has no value, unlatched lists it before starting. It mentions it again if the app fails to start or only gives errors. The same goes for an `env_file`, because unlatched never reads that.

**The app needs the internet**, for example to download something at the first start. That can't work in the sandbox, and there is no option to allow it.

**The app needs power over your computer**, such as `docker.sock`. unlatched never gives that to an app.

**The app uses the network of your computer** (`network_mode: host`). The sandbox removes that. Then an app that only listens on `127.0.0.1` can only be reached from inside its own container, so it runs but never answers. If the app has a setting for the address where it listens, try `0.0.0.0` there, in a copy of your compose file. Use that copy only for this test: in your real app, it can let others in.

**Docker refuses a volume or a file.** That happens if the app has a file in a place where the sandbox puts an empty folder, for example because the file in your compose file doesn't exist on this computer. unlatched names the one that caused it. Make a copy of your compose file without that line, and test the copy. If Docker refuses something else, you see what it said.

**The app needs files of yours.** Folders are empty in the sandbox. Small config files next to the compose file are copied, but not the ones that are often private. Is your compose file in your home folder? Then no hidden files are copied. Put the app in a folder of its own.

**The compose file uses `build`.** Run `docker compose build` first, and then run unlatched again. unlatched never builds apps itself, because a build runs the app's code with internet access, outside the sandbox. Before starting, unlatched names the local image and the date it was built: check that name, because two folders with the same name produce the same image name. Everything your Dockerfile copied is inside that image, so maybe also a real `.env`; unlatched warns you instead of stopping, and you can put `.env` in `.dockerignore` and build again. If your image has another name than Compose normally gives it (such as `myapp_web` with `COMPOSE_COMPATIBILITY`), add an `image:` line with that name to the compose file. If a service has both `build:` and `image:`, unlatched warns before starting and downloads that image if it is not on this computer yet; run `docker compose build` first if you build it yourself.

**The image comes from an IP address, this computer, or a private name**, such as `localhost:5000/app` or a name in `/etc/hosts` for a server on your network. unlatched won't download from an address that could be on your own network. If you trust that registry, run `docker pull` yourself first.

**A service is named after an address**, such as `192.168.1.10` or `localhost`. unlatched refuses this, because that name can lead to a real app. Give the service another name.

**The compose file uses `include`.** unlatched refuses this, because the included file can load a real `.env` file. Put everything in one file.

**The compose file uses `extends` with a file from somewhere else.** Only files in the folder of the compose file are allowed, with a plain name such as `./base.yml`. An address would make your computer contact a server, and a file in another folder can have the settings of a real app. Copy what you need into your compose file.

**The compose file uses `label_file`.** Docker reads that file at once, and it can be any file of yours. Remove the line, because the test doesn't need it.
