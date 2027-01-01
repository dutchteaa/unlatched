---
title: Read the report
description: What confirmed and review mean, how to check a finding, and what to do with it.
---

Every finding has a title, the reason, the addresses, and a way to check it yourself.

```text
CONFIRMED: Anyone can list the uploaded files
  The app shows a list of files in this folder, including the one we uploaded. That
  makes private files easy to find.

  What we saw: the list of files contains 0cbfae279af9.txt
    /files/
  Try it: curl http://127.0.0.1:45389/files/
```

## Confirmed or review

**Confirmed** means there is proof. While it was logged in, unlatched saved a random text such as `unlatched-0f8702a8` in the app. If that text comes back without a login, then a stranger can read what you save too. It doesn't count if the app only repeats the address, or if a page such as "not found" only has the name from the address on it. The same goes for a second account that can open it.

**Review** means it looks odd, but unlatched can't be sure. The app gave the same answer with and without a login, for example, or it lets anyone make an account. Only you can decide if that is fine.

Confirmed findings come before review findings. Within each group, problems anyone can reach from outside come before those that need an account or an old session.

## What it looks for

| Finding | What it means |
| --- | --- |
| **Anyone can read this without logging in** | The address gives your data to anyone who knows it |
| **Anyone with the link can read this without logging in** | The same, but the address has a long random code in it that is hard to guess |
| **Anyone can list the uploaded files** | A folder shows the names of all files, so nobody has to guess them |
| **Other accounts can open your private pages** | The page asks for a login, but doesn't check whose login it is |
| **Every account can see what the others make** | A second account came across the test text just by looking around, so the app probably shares it on purpose |
| **Anyone can read the source code or settings** | An address such as `/.git/config` or `/.env` is open. Scanners ask every new server for it |
| **Anyone can see numbers about the server** | A page for monitoring tools is open, such as `/metrics` |
| **Anyone can look inside the app** | A page for developers is open, with settings or memory of the app |
| **Anyone can read the description of the API** | A list of all addresses of the app. Often on purpose |
| **You stay logged in after logging out** | The old session still works. Someone who copied it stays logged in |
| **Anyone can log in with a well-known name and password** | The app has a login such as `admin / admin`, and nobody had to change it |
| **Anyone can say that they are you** | The app believes a line in the request such as `Remote-User` from everyone, instead of only from a proxy |
| **Anyone can pretend to be on this computer** | The app skips the login if a request sends `X-Forwarded-For: 127.0.0.1` or `X-Real-IP: 127.0.0.1` |
| **Strangers can create an account** | After the first account was made, a second visitor could make one too |

## Is it a real problem?

Not always. Many apps have things that are public on purpose: share links, a status page, profile pictures. Ask yourself two questions:

1. Would I mind if a stranger saw this?
2. Did I choose to make it public, or did the app do that without telling me?

You can look for yourself. The commands in the report only work while the app is running, so start the test with `--keep`:

```bash
unlatched docker-compose.yml --keep
```

Then run the `curl` command from the report, or open the address in a private window. For a login or a sign-up page, the report says what to fill in.

Is there `<your-session-cookie>` or `<copy-from-your-browser>` in the command? Those are secrets, so unlatched leaves them out. Copy them from your own browser: press F12, open **Network** and look for a request that has all the headers of the command. Some apps want more than a cookie, and the command then has all the headers that the page needs. If the app uses more than one cookie, copy the whole `Cookie` header, because it can need them all.

Does the command have something like `Host: localhost:3000` in it? Then only use the command. That app has an address of its own, and it can send your browser to your real app instead of the test. If the command also has a header such as `Next-Url`, keep it: without it, the app doesn't show what we saw. If the report says "after a redirect", that command only shows the first step, and not the page behind it.

Remove the app when you are done:

```bash
unlatched clean
```

### A well-known login

Change the password in the app before you open it to others. Is it in your compose file? Then change it there too.

### Strangers can create an account

That is normal for an app that is meant for others, such as a forum. If the app is only for you or your family, look in its settings for something like "allow registration" and turn it off after you made the accounts you need. unlatched tests a copy with the settings from your compose file, so a switch that you changed inside your real app doesn't show up.

### Anyone can use this app without logging in

unlatched found no login. It saved something as one visitor, and a second visitor could see it. Many apps for use at home work this way on purpose. But everyone who can reach the app can see what is saved in it without a login, so put one in front of it before you open it to others, for example in your reverse proxy. If the report says that a page has a field for a password, look there first: maybe you can turn a login on.

Does the app have a login after all? Then unlatched missed it, and the private pages were not tested. Run it again with [`--user` and `--password`, or with `--manual`](../options/#getting-in).

Without a login, unlatched can only look for open folder listings and the 13 well-known addresses. The report says "not tested" for the rest.

### Every account can see what the others make

That is how a wiki or a family photo album should work. But if you want to give someone an account and keep your own things private, look for a setting first, or make something and look at it from the other account.

### Anyone can say that they are you

Some apps let a reverse proxy in front of them do the login, and believe a line in the request such as `Remote-User` or `X-Forwarded-For`. If anyone can reach the app's port directly, they can send that line themselves. Make sure that only the proxy can reach the app, or turn this setting off.

## You found something real

**First check that it isn't meant to be this way.** Confirmed means that unlatched saw it happen, not that it is a mistake. Many apps make new things public unless you choose otherwise. Look in the settings and the documentation of the app, or search its issues for words such as "public" or "guest".

**Tell the makers of the app privately.** Look for a security policy in their repository, often a file called `SECURITY.md`. Don't open a public issue: that tells everyone before it is fixed.

Send them the address, the `curl` command and the version of the app. Until there is a fix, keep the app off the internet, or put another login in front of it.

## Nothing found

That is good news, but it doesn't mean the app is safe. It means nothing was found in the requests that were tested. The end of the report shows how many that were, and what was skipped:

```text
Tested without a login: 1 public before login, 13 protected (1 the same for everyone), 3
came with the app
Skipped: 8 can change something
After logout: the old session stopped working (9 pages tested)
Well-known logins: none of the 4 we tried works
Login by header: not accepted
Sign-up as a stranger: could not create a second account
Second account: not tested: could not create a second account
Well-known addresses: none of the 13 answered
```

Does it say **Too little was tested**? Then the browser got no further than the start page, for example because the app keeps everything in your browser. Use the app yourself with [`--manual`](../options/#--manual).

Does it say **A part of the app stopped with an error**? Often that is a database without a password. The last messages of that part are on your screen, above the report. If it misses a value, pass a made-up one with [`--env-file`](../options/#--env-file) and test again. If it needs something that the sandbox never gives, such as `docker.sock`, then unlatched can't test the pages that use it.

Does it say **The app speaks HTTPS itself**? That is only information. The sandbox speaks HTTPS to the app for you, so the `curl` commands in the report start with `http://`.

Does it say **the test is not complete**? Something stopped part of the test from running, and the exit code is `2` unless something was found (anything found before that is still in the report). The report names the reason:

- **The time was up, or the browser stopped:** the app was too slow or too big, or the browser ran into a problem. Use [`--manual`](../options/#--manual) and open the pages you care about yourself.
- **The agent took too long, or we could not see that it was logged in:** this is only with [a coding agent](../agents/). Let it start again. If it did log in, the checks that need a login can have missed something.
- **The proxy stopped, or the recording grew too large:** open fewer pages with [`--manual`](../options/#--manual), or test again.
- **The app stopped answering, or started to refuse everything:** the app quit, kept answering with errors, or blocked the test (for example after the wrong logins). Try again, or use [`--manual`](../options/#--manual).
- **There was not enough memory:** the answers of the app were too large. Close other programs, or test on a computer with more memory.
- **The notes of our own proxy or DNS server were changed:** a normal app doesn't do that. Be careful with this app, and don't trust the result.
- **Some pages are packed in a way that unlatched can't open:** unlatched can't read those answers to see what is in them.
- **Pages tried to load a full `https://` address of the app, or the address of a container:** the report names up to three addresses. Look in the app's settings to see if it should use another address (pages normally can't reach a container by its internal name in your own browser either).

Does it say **the automatic browser stopped clicking around**? It ran out of time, or the app has more pages than unlatched opens. That doesn't change the exit code; use [`--manual`](../options/#--manual) if you want to open more pages yourself.

Does it say **gave only a part of a page that is the same for everyone**? Some apps send a page in parts, and a visitor gets those parts too. Such a part without the test text can be an empty frame, or it can have something private in it. unlatched can't tell, so it skips them and doesn't call them protected. If the test text is in one, it is still a finding.

Does it say **protected (13 the same for everyone)**? Then a login changed nothing on 13 of those pages. Often that is the frame of the app, and a script gets everything on it. The frame is open, but there is nothing private in it. So these pages say nothing about your data, and they don't count as private pages.

Does it say **Nothing private was tested**? Then that was true for every protected page. unlatched only saw the frame of the app, and never your data. So this is no clean result, and the exit code is `2` unless something was found. Use the app yourself with [`--manual`](../options/#--manual), or log in with an account that can see more.

Does it say **gave an error without a login**? The app broke on that request, also when unlatched asked once more. That doesn't mean that the page is closed, and it doesn't show anything private either. So unlatched skips it.

Does it say **led to the same address again**? The app sent the visitor back to the same page, and a login alone didn't open it either. So unlatched can't tell if the login is what protects it.

Does it say **the app did not show if a well-known login works**? Then the app looked at none of the logins that unlatched tried, or it didn't show that it did. Some apps only accept an email address as a name, and others give the same error for a wrong name and a wrong password. So try a login such as `admin / admin` yourself. Does it say **the only one that we could try does not work**? Then this is true for all the others. If the app said that there were **too many requests**, try it yourself. Or look for a setting for that limit, and make it higher for the test.

Does it say **every upload failed**? The app has a field for files, but it took none of ours, or it sent them in a way that unlatched can't recognise. So unlatched doesn't know who can open uploaded files. Upload one yourself with [`--manual`](../options/#--manual).

Does it say **we could not log out**? The browser found a button or link for it, but the app never got a request to log out. So unlatched can't tell if the old session still works after a logout.

If more was skipped than tested, the report warns you. It also warns you if the app uses live connections and at most 2 private pages were found. Because unlatched opens one web page at a time, it also says which other ports only got a quick look at the 13 well-known addresses (right in the result line when nothing was found), which other web ports were not tested, and which ports are not a web page (such as databases or UDP ports). To really test another web page, use [`--service` and `--port`](../options/#--service-and---port). [What it does not test](../limits/) explains why things are skipped.

Does it say **the app did not show if admin / admin works**? After that login, the app showed nothing that proves if it worked or not. So it isn't a finding, but you can't rule it out either: try that login yourself. The report can say the same about a second account. When nothing was found, this is right in the result line too, and it doesn't change the exit code. The result line also says when our test text did not come back on any page that unlatched opened. Without it, a leak can only show up as something to review. Maybe the app didn't save it, or it only shows it in a way that unlatched can't repeat, such as with `POST`.

Does it say **not tested: the private pages also open without the login, if we send the other headers**? Then those pages say nothing about your session: everyone gets them. Without the test text on them, unlatched can't tell if there is something private in them.

Does it say **not tested: the private pages look different now**? Those pages changed in between, so unlatched can't tell if the old session still works after the logout. That says nothing about the app, and it doesn't change the exit code.

## Compare with an earlier report

After an update of an app, you want to know what that update opened up. Keep `unlatched-report.json`, and give it to the next run with [`--compare`](../options/#--compare):

```text
Compared with 2026-12-23 14:02 UTC: 1 new, 5 the same, 1 gone, 1 not tested this time
Updated since then: notes
```

- **New:** the earlier run didn't find this. If it also didn't test that address or that check, the report says so, because then the problem can be older than the update.
- **The same:** it was in the earlier report too. It is still a problem.
- **Gone:** unlatched asked for the same address again, and now it is closed.
- **Not tested this time:** the browser didn't come across it. It can still be there, so don't count on it being solved.

Ids and file names are different in every run. unlatched ignores those, so `/notes/7` and `/notes/12` count as the same address.

A report from version 0.1.0 is too old to compare. Run the test once without `--compare` to make a new one.

## Other servers it tried to contact

```text
Other servers it tried to contact:
  notes: telemetry.example.com, updates.example.com
  pages in your browser: fonts.example.com
```

The first line is what the app itself looked up. The last one is what its pages load, so that server would see the browser of everyone who opens the app. The sandbox has no internet, so nothing was sent.

This is not a finding, and most of it is normal, such as a check for updates. If you don't expect a name, look in the settings or the documentation of the app.

An empty list doesn't mean that the app contacts nobody. unlatched can't see servers with a fixed address, or what an app only does after a day or after you change a setting.

## Before you share a report

Your session is replaced with `<your-session-cookie>`, and a code from the setup of the app with `<setup-code>`. A password that an app writes in an unusual way (for example in HTML, base64, or with different capitals) can still stay in the report. If a login header worked, the name of the test account is in the finding and its `curl` command, also if it came from `--user`. The names and addresses inside the app are still in the report, so read it before you send it to someone. The JSON file even has every address that was opened, also the ones without a problem.
