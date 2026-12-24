# Plan: try a few well-known addresses

Status: built. `CLAUDE.md` describes how it works now, under check 6.

Different from this plan:

- Other ports: check 6 now also takes a quick look at the 13 fixed addresses on every other web port in the compose file, not only the ports that the pages use. The report says which ports only got this quick look (`well_known_only_ports` in JSON), and skips the usual ports of databases and ports that seem to only speak HTTPS. Since 0.3.0, ports that only speak HTTPS are asked too (except `443` and `8443` next to another web port of the same service).

## Why

Check 1 only repeats pages that the browser opened. Nobody clicks on `/metrics` or `/.git/config`, so unlatched never sees them, but the scanners that visit every new server on the internet ask for them first.

**It works if** it finds an open `/metrics` or `/.git/config` in the sandbox, and says in plain words why that matters.

**It fails if** it reports a page that isn't really there. Many apps answer 200 to every address.

## The list

Thirteen addresses, fixed, in one table in the code. An address gets in if it belongs to a tool or framework that many apps use. An address of one app doesn't, because of hard rule 8.

| Kind | Addresses | The answer must contain | Result |
| --- | --- | --- | --- |
| Source code and settings | `/.git/config`, `/.git/HEAD`, `/.env` | `[core]`, `ref:`, lines such as `NAME=value` | Confirmed |
| Numbers about the server | `/metrics`, `/debug/vars`, `/server-status` | `# HELP` or `# TYPE`, `memstats`, `Server uptime` | Review |
| The inside of the app | `/actuator`, `/actuator/env`, `/debug/pprof/`, `/phpinfo.php` | A text that only that page has | Review |
| A description of the API | `/openapi.json`, `/swagger.json`, `/api-docs` | `"openapi"` or `"swagger"`, with `"paths"` | Review |

`/health` and `/robots.txt` are not in the list. They are meant for everyone.

## How it decides

For each address, send one GET without a login. First match wins:

1. 401, 403, 404 or a redirect: closed.
2. Same as the login page, or as the page for an address that can't exist: closed. `_KnownPages.like()` does this already.
3. The text from the table is not in it: closed. **A 200 alone is never enough.**
4. It was opened before login, or something links to it: leave it to check 1, so nothing is reported twice.
5. Otherwise: the result from the table.

An open description of the API is often on purpose, and so are numbers on a home network. That is why those are only review.

The report gets its own line, "Well-known addresses: none of the 13 answered", and doesn't add them to "the requests we tested". Thirteen easy ones would make a run look more complete than it was.

It runs right after check 1, without any session, so it can't end the login.

## The hard rules

Rule 1 stays as it is: these requests also go only to our own containers. This is not a scanner for websites, and no option makes it one. The list is not something the user can add to, because then unlatched slowly turns into a scanner with a sandbox around it.

`CLAUDE.md` says that all checks use recorded requests, so it needs a new "check" with this table before we build it.

## Test apps

- `leaky` gets `/metrics` and `/.git/config`.
- `tight` answers 200 with its login page to both, as it does now for every address. It also gets a public page that *writes about* `# HELP`, at an address that is not in the list.
- One test per row: the right text gives a finding, and the same address with other text gives nothing.

## To decide

1. **Is `/.env` confirmed or review?** Proposal: confirmed, but only if at least two lines look like `NAME=value`. The values never go in the report, only the names.
2. **Other ports.** Numbers for monitoring are often on their own port. Proposal: leave that for a later plan about testing every port. The report already names the ports that were skipped.
