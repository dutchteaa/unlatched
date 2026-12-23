# Design: the unlatched website

Status: waiting for approval. Nothing is built yet.

## Why

People should try unlatched. The site shows in a few seconds what it does, and the documentation helps them through their first test.

**It works if** a visitor understands the tool from the first screen, can find the install command without scrolling, and can find any answer from the README in the docs.

**It fails if** it looks good but claims more than the tool does. The hard rules in [CLAUDE.md](../CLAUDE.md) also hold here:

- No form to test a website, an address or an app. The site never tests anything itself.
- Never "safe" or "secure" about a tested app. The limits are on the main page, not hidden in the docs.
- No names or findings of real apps. Every example comes from `leaky`.

## Approaches

| Approach | Good | Bad |
| --- | --- | --- |
| **One site, docs under `/docs`, made with [Starlight](https://starlight.astro.build/) (chosen)** | One menu, one search, one place to publish. Docs are Markdown. The main page can have its own design | Needs Node.js to build |
| Main page and `wiki.` as two sites | Can be changed apart from each other | Two setups, two repositories on GitHub Pages, and visitors switch between sites |
| MkDocs Material | Python, like unlatched | Its makers are moving to a successor that is still at version 0.1 |
| All by hand | No tools | We would have to make search and menus ourselves |

## Pages

| Address | Content |
| --- | --- |
| `/` | The main page, see below |
| `/docs/` | Install unlatched and test the first app |
| `/docs/report/` | Confirmed and review, how to check a finding, how to report it privately |
| `/docs/options/` | Every option with an example, and the exit codes |
| `/docs/sandbox/` | What happens to the compose file, and what to do if an app won't start |
| `/docs/limits/` | What is not tested, and why |
| `/docs/questions/` | Common questions |

The README stays complete enough to use the tool, and links to the docs for the details.

## The main page

The idea: **the latch from the logo is a switch. Lift it to take the login away, and see what still opens.**

1. **First screen.** The headline "See what your apps leave open", one sentence, the install command with a copy button, and a button to `/docs/`. Beside it is the switch, with three addresses from `leaky`: `/notes` closes, `/api/notes` and `/files/` stay open. It starts logged in, so the visitor makes the change.
2. **A report you can check yourself.** The five findings of a real run. Choose one to read it.
3. **It uses the app like you would.** A slider with five steps: start, use, ask again, log out, report. Each step shows the real output.
4. **Your own data stays out of it.** Lines from a compose file, and what happens to each.
5. **What it doesn't test.**
6. **Good to know.** Four questions, then the button to the docs again.

Look: brass `#ffb638`, ink `#1b2430`, white and one light grey. Red `#c8321f` only for "Still open". Large type, square corners, no gradients, shadows or icons. The font is free, rounded like the logo, and served from our own site. The mockup uses a stand-in.

## Rules for the build

- Everything is in `site/`. The Python package doesn't change and doesn't include the site.
- No cookies, tracking, or files from other websites.
- The main page is readable without JavaScript: it then shows the first finding, all five steps and all answers.
- Every control works with the keyboard, on a phone, and with reduced motion.
- The example comes from the JSON report of a real run on `leaky`, saved in `site/`. It is not typed by hand.
- Node.js runs in GitHub Actions, and locally in a container. It doesn't have to be installed. Versions are locked.

## Publishing

1. A new workflow builds the site for every pull request, and publishes `main` to GitHub Pages.
2. Before there is a domain, the address is `dutchteaa.github.io/unlatched`. The address is one setting, because links need `/unlatched` in front there and not on a domain.
3. After the domain is bought: change that setting, add the domain in the GitHub settings and at the domain seller, and link the site in the README and `pyproject.toml`. `wiki.` can forward to `/docs/`.

Done by the maintainer: turning on GitHub Pages, and buying and connecting the domain.

## Tests

- The build fails on a broken link.
- A test compares the options in the docs with `unlatched run --help`, so the docs can't fall behind.
- The main page is opened at 1440, 768 and 390 pixels: nothing is wider than the screen, headlines take two lines at most, and the switch, findings, slider and questions work with only a keyboard.
- The site has no requests to other websites.

## Not now

Blog, translations, accounts, a live demo, visitor numbers, and documentation for older versions.

## Left to the builder

The exact font, the texts of the docs (based on the README), small animations, and the picture that shows when someone shares the link.
