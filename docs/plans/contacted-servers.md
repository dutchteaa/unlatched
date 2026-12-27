# Plan: show which servers the app tries to contact

Status: built. [The design](../design.md) describes how it works now, under Sandbox and Report.

Tried since then: the test apps work the same with "doesn't exist", and start faster. A lookup now fails in less than 0.1 seconds. Before, it took 5.

## Why

Someone who wonders if they can trust an app also wants to know who it talks to. The sandbox has no internet, so the app gets no answer, but it still asks. We only have to listen.

**It works if** the report says "This app looked up updates.example.com" for an app that does that.

**It fails if** it opens a hole in the sandbox, or makes a normal update check look like spying.

## How it works

Before an app contacts a server, it looks up the name. A small DNS server in the sandbox writes down every name, and always answers "this name doesn't exist". For the app that is about the same as now.

This was tried by hand on Docker 29.10.2, with `internal: true` and `gateway_mode_ipv4: isolated`:

| Question | Answer |
| --- | --- |
| Do lookups reach a server in the isolated network? | Yes, with the option `dns:` on the app's containers |
| Do containers still find each other by name? | Yes. With our own `resolv.conf` in the container they don't, so don't do that |
| Do we know which container asked? | Yes, by its address in the network |
| Does it show an app that uses a fixed IP address? | No. That fails with "network unreachable", and nothing is written down |

Not tried yet: whether some apps start slower or not at all when they get "doesn't exist". Test that with `leaky`, `tight` and `awkward` first.

## The DNS server

- **Its own container, only on the app's network.** The proxy can do DNS too, but it is also connected to a normal network. One mistake there would send the names to the internet. A container without a way out can't make that mistake.
- About forty lines of Python, mounted read-only, in the proxy image. That one is already pinned and downloaded.
- Docker chooses its address, so it has to start first. Then its address goes into `dns:` of the other containers. A fixed address could be in use on the user's network.
- It gets the label of the run, and starts and stops with it.
- What it wrote goes in the folder of the run, and is deleted with it.

## The other half: the pages

Pages can load fonts or scripts from other servers. Then it is not the app that contacts them, but the browser of everyone who opens it. The automatic browser sees those requests fail, so it can list their names. They belong in the same part of the report, on their own line.

## In the report

```text
Tried to contact, and we stopped it:
  notes: updates.example.com, telemetry.example.com
  pages in your browser: fonts.example.com
```

This is information, not a finding. It never changes the exit code, and the text doesn't say that it is bad: most of these are update checks. Leave out the names of the containers themselves.

Say what it can't show: servers with a fixed address, and what an app only does after a day or after you change a setting. So "nothing" becomes "The app looked up no names during this test", and not "contacts nobody".

## Test apps

- `tiny` gets a lookup of `updates.example.com` at its start, and a page with a script from `cdn.example.com`. Both must be in the report.
- `tight` looks up nothing, and the report must say that.
- `test_the_app_can_not_reach_the_internet_or_dns` stays as it is and must still pass.
- A new test: the DNS container itself can't reach the internet or the host.

## To decide

1. **Do we explain well-known names, such as "this is a service for error reports"?** Proposal: no. A list like that is never complete, and a missing name would look suspicious.
2. **Also in the README as a reason to use unlatched?** Proposal: yes, once it works. It is easy to understand, and useful even if there are no findings.
