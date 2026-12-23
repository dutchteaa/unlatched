# Design: the unlatched website

Status: waiting for approval. Nothing is built yet.

## Why

People should try unlatched. The site shows in a few seconds what it does, and the documentation helps them through their first test.

**It works if** a visitor understands the tool from the first screen, can get to the install steps with one click from the first screen, and can find any answer from the README in the docs.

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

The idea: **every page of an app is a door. Take the login away, and the doors slam shut. Some stay open.**

1. **A wall of doors.** The headline "See which doors your apps leave open", one sentence, a button to `/docs/`, and one coloured door for each of the 17 requests in a real run on `leaky`. All doors start open, because the visitor is logged in. After two seconds the latch from the logo lifts, and the doors close one after another. The private ones that stay open turn red, and a large number counts them. The visitor can work the latch, and choose a door to read what a stranger finds behind it.
2. **A stranger gets the same answer.** Two windows side by side, "You, logged in" and "A stranger", with the same private note in both. Three addresses to choose from.
3. **It moves in and looks around.** Five coloured scenes: moves in, signs up, hides a note, comes back as a stranger, logs out and leaves.
4. **Don't trust us, try it.** A finding from the report, with its `curl` command and the answer.
5. **A locked room for the test.** A drawing of the sandbox, cut off from the internet, your files, your `.env` and `docker.sock`.
6. **Doors it doesn't try.** Five closed doors with what isn't tested, and why "nothing found" doesn't mean "safe".
7. **Good to know.** Four questions with their answers, all visible.
8. **Try your first door.** The two commands with a copy button, the links, and the logo across the full width.

Look: every section has its own strong colour. Brass `#ffb638`, ink `#1b2430`, teal `#0a6b66`, blue `#2450a4`, green `#2b7a4b`, pink `#ee9ab8` and red `#d92d1c`. Red is for what stayed open, and for the story about it. The large headlines use letters drawn like the logo, and are real text for screen readers and search engines. Other text uses one free font, served from our own site; the mockup uses a stand-in. Flat colours and square corners, no gradients or shadows.

## Rules for the build

- Everything is in `site/`. The Python package doesn't change and doesn't include the site.
- No cookies, tracking, or files from other websites.
- The main page is readable without JavaScript: the doors then show the result without a login, and the two windows show the first address.
- Every control works with the keyboard, on a phone, and with reduced motion: the doors then change at once, without moving.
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
- The main page is opened at 1440, 768 and 390 pixels: nothing is wider than the screen, headlines take two lines at most (four on a phone for the first one), and the latch, doors and addresses work with only a keyboard.
- The site has no requests to other websites.

## Not now

Blog, translations, accounts, a live demo, visitor numbers, and documentation for older versions.

## Left to the builder

The exact font, the texts of the docs (based on the README), other small animations, and the picture that shows when someone shares the link.
