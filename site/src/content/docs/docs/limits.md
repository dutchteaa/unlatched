---
title: What it does not test
description: What unlatched skips, and why nothing found doesn't mean safe.
---

**"Nothing found" doesn't mean the app is safe.** It means nothing was found in the requests that were tested. These things are not tested, or only partly.

## Requests that change something

unlatched only repeats requests that read, not requests that save or delete, such as `POST`. Repeating those could break the app halfway through the test.

Some apps use `POST` for almost everything. The report then warns you that only a small part of the app was tested.

## Pages that come in parts

Some apps send only a part of a page if the browser asks for it with a special header. If a visitor gets the same part, and our test text is not in it, unlatched can't tell if there is something private in it. It skips those parts, and the report shows how many there were.

## Error pages with a name on them

A page such as "not found" or "no access" can have the name of your project on it. unlatched doesn't call that a leak if the name is also in the address. If such a page shows more than the name, unlatched can miss that.

## Live connections

Such as WebSockets, which chat apps and live dashboards use. If the app uses them and unlatched found at most 2 private pages, the report warns you that maybe only a small part was tested.

## Other users' data

unlatched makes a second account, and tests if that one can open the private pages of the first. This only works if the app lets a second person sign up. Many apps don't, and then the report says "not tested". With [`--manual`](../options/#--manual) it isn't tested either.

It can only recognise pages with the test text in them. It also doesn't test if a second account can change or delete something.

## Apps without a login

unlatched can never be sure that an app has no login. It only says that it found none, and only if a second visitor can see what the first one saved. Otherwise it stops and says that it could not get in. With `--compare`, a second run on such an app still ends with exit code `2` if there is nothing new, because there can be private pages that it didn't find.

## Pages it didn't open

The browser clicks around, but it can miss a page. It opens at most four pages that only differ in a number or a code, and about 60 pages in total. In a big app, it starts with the main parts, so it can miss a page with settings. It also never clicks on anything that looks like delete. But a few apps hide the words of a button from every program, and then unlatched can't see what it does. That button is still in the sandbox, so it can't delete anything of yours. If an important part of the app is missing, use the app yourself with [`--manual`](../options/#--manual).

There is one exception. unlatched also asks for 13 addresses that scanners try on every new server, because no page links to them: `/.git/config`, `/.git/HEAD`, `/.env`, `/metrics`, `/debug/vars`, `/server-status`, `/actuator`, `/actuator/env`, `/debug/pprof/`, `/phpinfo.php`, `/openapi.json`, `/swagger.json` and `/api-docs`. You can't add your own. It asks for them on the other web ports in the compose file too.

## Other ports

Some compose files open more than one port, such as a page to manage the database or numbers for monitoring. unlatched opens one of them per run, and prefers a plain HTTP port over `443` or `8443` when the same service has both. If its pages use another port, such as an API, that part is tested too.

On the other web ports, unlatched only takes a quick look at the 13 fixed addresses above, which is not a test of that port. That includes ports that only speak HTTPS. The usual ports of databases and other ports that are not a website are not asked, and ports `443` and `8443` are skipped if the same service also publishes another web port. A port without a fixed host port in the compose file, such as `ports: ["9090"]` instead of `ports: ["9090:9090"]`, is not asked either.

The report says which ports only got this quick look and which were not tested. To really test another web page, use [`--service` and `--port`](../options/#--service-and---port).

Pages can only use another port if they ask for it on `localhost` or `127.0.0.1`, and if the port is in the compose file. An app in two parts that each have their own real address, such as `app.example.com` and `api.example.com`, can't be tested yet. With [`--manual`](../options/#--manual), the pages can't use another port at all.

## Apps that speak HTTPS

unlatched can test apps that only speak HTTPS, even with a self-signed certificate. A few things still don't work:

- Scripts, pictures or requests that a page loads from a full `https://` address of the app itself. The report lists them and warns that the test is not complete.
- Apps that only speak HTTP/2, or that ask visitors for a client certificate of their own.
- An app that starts in plain HTTP and only switches to HTTPS after its setup.

## Everything the app contacts

The report shows which names the app looked up during the test. It misses servers with a fixed address, and what an app only does after a while. With [`--manual`](../options/#--manual), it can't see what the pages load from other servers. It writes down up to 999 names, and up to 300 servers for the pages. If there were more, the report says that the list is not complete.

## In your own browser

With [`--manual`](../options/#--manual), if you take over from the automatic browser, and after the test with [`--keep`](../options/#--keep), other programs on the same computer can open the app too. During the test, what they do can change the result. Websites can't open it. That also has a downside: if the app shows something in a closed-off frame, such as an email, that part can stay empty.

## Weak passwords

unlatched only tries a few logins that many apps start with, such as `admin / admin`. It doesn't guess passwords. If the app doesn't show that it looked at a login, the report says "not tested".

## Login by header

unlatched tries 10 fixed headers, such as `Remote-User` and `X-Forwarded-For`, on up to 5 private pages that have our test text on them. You can't add your own, so an app that only listens to another header name won't show up. With [`--manual`](../options/#--manual), unlatched doesn't know the name of your account and only tries `admin`. If an app blocks our address during the test, for example after the wrong logins, unlatched sees that visitors can't open any page anymore. It then marks the test as not complete (exit code `2`), instead of calling this check "not accepted". It can miss this if the block ends again before unlatched looks, or if the app has only one page for visitors and answers with a normal page (status `200`) that says you are blocked.

## Public keys

Some pages talk to a database themselves, with a key that every visitor gets. unlatched sends that key without a login too, if it is in a page or script for visitors, exactly as the app sends it. It doesn't see a key that the app puts together in code, that only comes after the login, or that is sent in `Authorization`. Then data that anyone can read can look closed. The sandbox has no internet, so the database has to run in your compose file.

## Known vulnerabilities

unlatched doesn't check if the software has known problems. Use a scanner such as [Trivy](https://github.com/aquasecurity/trivy) for that.

## Your own settings

The test uses a copy with empty data. A mistake in your reverse proxy, your firewall or the settings of your real app doesn't show up.

## Websites and running apps

There is no option to test an address, and it won't be added. unlatched only sends requests to containers it started itself, so nobody can use it against someone else's server.
