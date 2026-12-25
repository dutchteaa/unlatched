# Security

## A problem in unlatched

**Please don't open a public issue.** [Report it privately on GitHub](https://github.com/dutchteaa/unlatched/security/advisories/new) instead.

Tell what you did, what happened, and which versions of unlatched (`unlatched --version`), Docker (`docker --version`) and Compose (`docker compose version`) you used. A small compose file that shows the problem helps a lot.

These are examples of what we want to know:

- An app in the sandbox reaches the internet, your network or a service on your computer.
- unlatched reads, changes or removes something it didn't make, such as your volumes or your `.env`.
- unlatched sends a request to something it didn't start.
- A report contains a password or a working session.
- An app can run commands on your computer through its compose file, its log or its pages.

Containers share the kernel of your computer, so they are not a perfect wall. A problem in Docker or in the kernel itself is best reported to their makers.

Only the newest version gets fixes.

## A problem in an app that you tested

Tell the makers of that app, not us. Look for a security policy in their repository. [Read the report](https://unlatched.dev/docs/report/) explains what to send them.
