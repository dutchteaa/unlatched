---
title: Read the report
description: What confirmed and review mean, how to check a finding, and what to do with it.
---

Every finding has a title, the reason, the addresses, and a command to check it yourself.

```text
CONFIRMED: Anyone can list the uploaded files
  The app shows a list of files in this folder, including the one we uploaded. That
  makes private files easy to find.

  What we saw: the list of files contains 14ed8b4ac271.txt
    /files/
  Try it: curl http://127.0.0.1:43937/files/
```

## Confirmed or review

**Confirmed** means there is proof. While it was logged in, unlatched saved a random text such as `unlatched-0f8702a8` in the app. If that text comes back without a login, then a stranger can read what you save too.

**Review** means it looks odd, but unlatched can't be sure. The app gave the same answer with and without a login, for example. Only you can decide if that is fine.

## What it looks for

| Finding | What it means |
| --- | --- |
| **Anyone can read this without logging in** | The address gives your data to anyone who knows it |
| **Anyone with the link can read this without logging in** | The same, but the address has a long random code in it that is hard to guess |
| **Anyone can list the uploaded files** | A folder shows the names of all files, so nobody has to guess them |
| **You stay logged in after logging out** | The old session still works. Someone who copied it stays logged in |

## Is it a real problem?

Not always. Many apps have things that are public on purpose: share links, a status page, profile pictures. Ask yourself two questions:

1. Would I mind if a stranger saw this?
2. Did I choose to make it public, or did the app do that without telling me?

You can look for yourself. The commands in the report only work while the app is running, so start the test with `--keep`:

```bash
unlatched docker-compose.yml --keep
```

Then run the `curl` command from the report, or open the address in a private window. Remove the app when you are done:

```bash
unlatched clean
```

## You found something real

**Tell the makers of the app privately.** Look for a security policy in their repository, often a file called `SECURITY.md`. Don't open a public issue: that tells everyone before it is fixed.

Send them the address, the `curl` command and the version of the app. Until there is a fix, keep the app off the internet, or put another login in front of it.

## Nothing found

That is good news, but it doesn't mean the app is safe. It means nothing was found in the requests that were tested. The end of the report shows how many that were, and what was skipped:

```text
Tested without a login: 1 public before login, 5 protected, 3 came with the app, 5
confirmed, 1 review
Skipped: 8 can change something
```

If more was skipped than tested, the report warns you. [What it does not test](../limits/) explains why things are skipped.

## Before you share a report

Your session is replaced with `<your-session-cookie>`. The names and addresses inside the app are still in the report, so read it before you send it to someone.
