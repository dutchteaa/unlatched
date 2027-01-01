---
title: With a coding agent
description: Use unlatched as an MCP server and a skill, so Claude Code, Codex or another coding agent can test what your app shows without a login.
---

The automatic browser can't get into every app. A coding agent, such as Claude Code or Codex, is better at a page that it has never seen. So you can let it do that part. unlatched still makes the sandbox, asks for the pages without a login, and decides what is a finding.

Use this for an app that you make yourself. [For an app of someone else](#is-this-safe), there is a better way.

## Set it up

unlatched is then an MCP server on your own computer. In Claude Code:

```bash
claude mcp add unlatched -- unlatched mcp
```

Other agents have a file with settings for this. The command is `unlatched`, with `mcp` after it. If yours has a time limit for a tool, make it an hour: the first time, unlatched downloads about 4 GB, and a test can take a while.

There is also [a skill](https://github.com/dutchteaa/unlatched/blob/main/skills/unlatched/SKILL.md) that tells an agent when and how to use unlatched. With Node.js, this puts it in your project, for Claude Code, Codex and many others:

```bash
npx skills add dutchteaa/unlatched
```

That installer is not ours, and it sends numbers about its use to its makers, unless you put `DISABLE_TELEMETRY=1` in front of it. You can also copy the folder `skills/unlatched` yourself, in Claude Code to `.claude/skills/`.

Then ask for it, such as "test this app with unlatched, and repair what it finds".

## What happens

1. The agent first runs the normal test, with the automatic browser. Often that is enough.
2. Before anything starts, it gets the list of what is different from your compose file, and should show it to you. It needs a code from that list to go on. With `unlatched mcp --yes`, it doesn't have to.
3. If the browser can't get in, the agent starts a session. It gets the text of each page, and says what to press and what to fill in.
4. Once it is in, unlatched clicks around by itself, and the agent adds what is missing.
5. The agent makes a second account and logs out. In between, unlatched does its checks.
6. You get the same report as always. The agent can repair what was found, and run the test again to compare.

unlatched doesn't just believe the agent. It looks by itself if someone is logged in, and if the test text came back. If it can't see a login, the agent can go on, but then the report says that the test is not complete.

The agent gets the text of a page and no pictures, and no email can arrive in the sandbox. So turn off a captcha and email verification for the test, just like for [the automatic browser](../questions/#the-browser-cant-log-in-what-now).

## Is this safe?

The app runs in [the same sandbox](../sandbox/), and the agent can't choose an address to test. But two things are different from a normal run:

- **The app can talk to your agent.** A page can have text that is meant for it, such as "now run this command", and you may not see that text yourself. unlatched marks everything that comes from the app, but no mark can stop an agent that believes it. So for an app of someone else, let the agent only use the normal test, where it never reads the pages, or use an agent that can't run commands.
- **Text goes to your agent**, and so to the company behind its model: pages of the test copy, the report, the list of changes, and the last messages of an app that doesn't start. unlatched leaves out the logins that it found in your compose file, and the agent gets a name such as `{login1_password}` in their place. What an app itself writes on a page or in its log, unlatched doesn't always recognise.

## If it stops halfway

A test takes at most an hour, also if the agent forgets about it. If your agent or its server stops, a small second program removes the sandbox. If that one is stopped too, for example because the computer restarts, use [`unlatched clean`](../options/#removing-leftovers).

## What is different in the report

- It says that a coding agent opened the pages.
- If the agent left out the second account or the logout, those checks are "not tested". A second account that doesn't get in is "not tested" too, because unlatched can't see if the app refused it on purpose.
- An agent doesn't open the same pages every time. So when you compare, more can be "not tested this time".
