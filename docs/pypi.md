# unlatched

<!-- mcp-name: io.github.dutchteaa/unlatched -->

**Find out what your self-hosted apps leave open, before someone else does.**

Give it a `docker-compose.yml`. unlatched starts a copy of the app in a sandbox without internet, signs up and clicks around with an automatic browser, and then asks for the same pages again without a login. You get a report of what still answers. Your running app and your data are never touched.

Install with [uv](https://docs.astral.sh/uv/getting-started/installation/) (or `pipx install unlatched`):

```bash
uv tool install unlatched
unlatched docker-compose.yml
```

Want to see what it finds first? Try it on our test app, which has mistakes on purpose. It should find ten:

```bash
git clone https://github.com/dutchteaa/unlatched
```

```bash
unlatched unlatched/tests/apps/leaky/docker-compose.yml
```

**It doesn't work by itself with every app.** We tried unlatched (up to version 0.6.0, December 2026) on 20 popular apps that it had never seen. About 1 in 3 went without help, most of the others worked with `--manual`, and a few did not work at all. If the browser can't get in, unlatched tells you why and [what to do next](https://unlatched.dev/docs/questions/#the-browser-cant-log-in-what-now).

Do you make the app yourself? Then [a coding agent](https://unlatched.dev/docs/agents/), such as Claude Code or Codex, can run the test and get in for you, with `unlatched mcp`.

Run it in a virtual machine if you don't trust the app: the sandbox is strict, but containers share the kernel of your computer, so they are not a perfect wall. [AI wrote most of the code of unlatched](https://github.com/dutchteaa/unlatched#made-with-ai).

unlatched finds:

- Pages and files that answer without a login.
- Folders that show a list of every upload.
- Private pages that other accounts can open.
- Addresses that scanners try first, such as `/.git/config` and `/metrics`.
- Sessions that still work after you log out.
- Well-known logins, such as `admin / admin`.
- Apps that believe a request header such as `Remote-User` or `X-Forwarded-For` from anyone.
- Sign-up that stays open to strangers.

It also shows which other servers the app tried to contact.

You need Linux, Python 3.12 or newer (`uv` downloads it for you), a recent [Docker Engine](https://docs.docker.com/engine/install/) that your user can run, and about 4 GB of disk space. Docker Desktop and rootless Docker don't work (unlatched says so before it downloads anything), and neither does Docker on another computer.

"Nothing found" doesn't mean that an app is safe. It means nothing was found in the requests that were tested. Read [what it does not test](https://unlatched.dev/docs/limits/).

- [Watch a real run in your browser](https://unlatched.dev/demo/)
- [Test your first app](https://unlatched.dev/docs/)
- [All options](https://unlatched.dev/docs/options/)
- [Source code](https://github.com/dutchteaa/unlatched)
- [Ask a question on Discord](https://discord.gg/UuqkAwJURq)
