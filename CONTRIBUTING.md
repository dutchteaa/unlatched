# Contributing

Bug reports, ideas and code are welcome.

> [!IMPORTANT]
> **Name the app, or tell about a finding, never both.** This repository is public. Tell findings about a real app to its makers instead, privately. Does unlatched fail to log in? Then you can name the app, without any findings. Think a finding is a mistake? Check it with `--keep` first, and describe it without the name of the app, its image, or its addresses. In code, tests, commits and docs, don't name real apps at all.

Found a way around the sandbox, or another security problem in unlatched itself? Don't open an issue. See [SECURITY.md](SECURITY.md).

## Report a bug

[Fill in the form](https://github.com/dutchteaa/unlatched/issues/new?template=bug.yml). It asks for:

- What you did, and what you expected.
- The message on your screen, without passwords, keys, your own addresses and what unlatched found.
- Your version of unlatched (`unlatched --version`), Docker (`docker --version`) and Compose (`docker compose version`).

Think a finding is a mistake? Check it yourself first with `--keep`. To report it here, describe it without the name of the app, its image, or its addresses.

Is an app hard to get into? Then paste `unlatched-help.md` into the form (read it first to check that nothing private is in it), or describe its login page, such as "the password field is on a second page".

## Set up

You need Linux, [uv](https://docs.astral.sh/uv/getting-started/installation/) and a recent [Docker Engine](https://docs.docker.com/engine/install/).

```bash
git clone https://github.com/dutchteaa/unlatched
cd unlatched
uv sync
uv run unlatched tests/apps/leaky/docker-compose.yml
```

The last command tests an app with mistakes on purpose. It should find ten.

## Where things are

| Where | What |
| --- | --- |
| [src/unlatched](src/unlatched) | The program |
| [tests/apps/leaky](tests/apps/leaky) | A small app with mistakes on purpose (checks 1 to 6). unlatched must find them all |
| [tests/apps/tight](tests/apps/tight) | The same app without the mistakes. unlatched must stay silent. Its `trusting.yml` turns on a login-header mistake, and `https.yml` makes it speak HTTPS only |
| [tests/apps/sealed](tests/apps/sealed) | A small app that only speaks HTTPS, with a test-only self-signed certificate |
| [tests/apps/awkward](tests/apps/awkward) | An app without mistakes that is hard for a browser to use |
| [tests/apps/setup](tests/apps/setup) | An app without mistakes that needs a setup first, and then starts again. In `secret.yml`, that setup asks for a secret from a file |
| [tests/apps/lobby](tests/apps/lobby) | An app without mistakes that starts with `admin / admin`, wants a new password first, and has the same start page for everyone |
| [tests/apps/homebound](tests/apps/homebound) | An app with one mistake that only works on its own address, `http://localhost:3000` |
| [tests/apps/apart](tests/apps/apart) | A page, an API on another port, and two ports that the pages don't use. It has two mistakes: one in the API, and an open `/metrics` on another port |
| [tests/apps/homemade](tests/apps/homemade) | A tiny app built from a Dockerfile, with no `image:` line |
| [tests/apps/crowded](tests/apps/crowded) | An app that has all its pages on one address. In `open.yml`, it has a few mistakes |
| [tests/apps/parts](tests/apps/parts) | An app without mistakes, made of web components. Its setup starts with only a button |
| [tests/apps/keyed](tests/apps/keyed) | A page that talks to its database with a public key. It has one mistake: the rows are open to anyone with that key. In `locked.yml`, they are not |
| [tests/apps/picky](tests/apps/picky) | An app that nobody can get into and that repeats settings and input, to test `unlatched-help.md` |
| [docs/plans](docs/plans) | Plans for what may come next |
| [site](site) | The website and the docs |
| [docs/design.md](docs/design.md) | The design, and the rules that keep users safe |

## Test your change

```bash
uv run pytest -m "not docker"   # fast, after every change
uv run pytest -m docker         # needs Docker, before every commit
uv run ruff check . && uv run ruff format .
```

If a test fails, fix the cause. Don't make a check less strict to get it to pass.

## The rules

**The hard rules in [docs/design.md](docs/design.md#hard-rules) always win.** They protect the person who runs unlatched. For example, it only tests containers that it started itself, so an option to test a website won't be added.

**Every check needs both sides.** It finds the mistake in `leaky`, and stays silent on `tight`. Both apps run the same `server.py`, and `LEAKY` switches the mistakes on. A false alarm is as serious as a missed bug, so give `tight` something that looks like the mistake but isn't.

**Be honest about what wasn't tested.** The report says what was skipped, and never calls an app safe.

**Keep it simple.** Write code that a student can read and explain. Comments say why, not what. Ask before you add a dependency.

## Send your change

Open a pull request to `main` with small commits, one change each. Do you change an option or a finding? Then change the README and [the docs](site/src/content/docs/docs) too. [site/README.md](site/README.md) explains how to build the website. If you rename a job or a part of the matrix in `.github/workflows/test.yml` or `site.yml`, update the branch rule on GitHub too, or nothing can be merged into `main`.

For something big, open an issue first, so you don't do work for nothing.

## Make a release

Only for maintainers. The workflow [release.yml](.github/workflows/release.yml) publishes to PyPI when a version tag is pushed.

Once, before the first release:

1. On PyPI, add a [pending trusted publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/): project `unlatched`, owner `dutchteaa`, repository `unlatched`, workflow `release.yml`, environment `pypi`.
2. On GitHub, make an environment called `pypi` in the settings of the repository, and add yourself as a required reviewer. Then nothing is published before you approve it.

For every release (`main` only changes through a pull request with all checks passing):

1. Set the version in `pyproject.toml` and twice in `server.json`, and run `uv lock`.
2. In [CHANGELOG.md](CHANGELOG.md), write what changed, with the version and the date: `## 0.2.0 - 2027-01-31`.
3. Open a pull request to `main`, wait until all checks pass, merge it, and wait until the checks pass on `main` too.
4. Push the tag, such as `v0.2.0`, on a commit on `main`, and approve the release on GitHub. The release job stops if the commit is not on `main`. A GitHub rule also blocks moving or deleting `v*` tags, so a mistake in a tag means a new version.
5. When the new version is on PyPI, tell the [MCP registry](https://registry.modelcontextprotocol.io), where agents and other lists look for servers. With [mcp-publisher](https://github.com/modelcontextprotocol/registry/releases), run `mcp-publisher login github` and `mcp-publisher publish` in this folder. A version there can't be changed anymore either.

The release job builds with locked tools from the `build` group in `pyproject.toml`. To update them, run `uv lock --upgrade-package hatchling`. When you update `setup-uv` in the workflows, update the `version` of `uv` next to it in the same commit.
