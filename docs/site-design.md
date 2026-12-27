# Design: the unlatched website

Status: approved and built. How to change the site is in [site/README.md](../site/README.md).

## Why

People should try unlatched. The site shows in a few seconds what it does, and the documentation helps them through their first test.

**It works if** a visitor understands the tool from the first screen, can get to the install steps with one click from the first screen, and can find any answer from the README in the docs.

**It fails if** it looks good but claims more than the tool does. The hard rules in [the design](design.md#hard-rules) also hold here:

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
| `/demo/` | A small app with mistakes to try yourself, see below |
| `/docs/` | Install unlatched and test the first app |
| `/docs/report/` | Confirmed and review, how to check a finding, how to report it privately |
| `/docs/options/` | Every option with an example, and the exit codes |
| `/docs/release/` | For makers: test your own app before you release it |
| `/docs/sandbox/` | What happens to the compose file, and what to do if an app won't start |
| `/docs/limits/` | What is not tested, and why |
| `/docs/questions/` | Common questions |

The README stays complete enough to use the tool, and links to the docs for the details.

## The main page

The idea: **every page of an app is a door in a dark hallway. Take the login away, and the doors close. Light still falls through the ones that stay open.**

1. **The hallway.** The headline "See which doors your apps leave open", one sentence, a button to `/docs/`, one to `/demo/`, and the latch from the logo as a switch. Below it are seven doors with addresses from a real run on `leaky`, three of them open. All doors start open, because the visitor is logged in. After a moment the latch lifts and four doors close. Choose a door to read what a stranger finds there. A phone shows four doors.
2. **The page is locked. The data isn't.** Two windows: `/notes` asks a stranger to log in, `/api/notes` just answers.
3. **One command, a few minutes.** Five steps next to the real output. Choosing a step lights up its lines.
4. **Every finding comes with proof.** The findings of the run as a list that opens, with the reason, the addresses and how to check it.
5. **Your own data stays out of it.** A compose file next to what unlatched starts instead.
6. **The doors it doesn't try.** The same hallway with closed doors, one for each thing that isn't tested, and why "nothing found" doesn't mean "safe".
7. **Good to know.** Four questions with their answers.
8. **Try it on one of your apps.** The two commands with a copy button, next to one large open door.

Look: night blue, white, a light grey, and one accent colour, the brass `#ffb638` of the light. The accent is only for light, the main button and what leaks. One free font, served from our own site; the mockup uses a stand-in. No other decoration: the hallway is the picture.

The hallway is made of our own images: one closed door, and the light of an open door at several angles. The page adds the light on top. The switch is a brass latch, made in the same way. The images come from a small script that calculates the light, saved in `site/` so anyone can make them again.

## The demo

The visitor plays the stranger: save something private in a small app, log out, and open six addresses. Reading your own secret on `/api/notes` explains more than a text about it.

- Next to every step and address, it says what unlatched does at that moment. This has to fit what the program does.
- The app is a copy of a part of `leaky`, and only exists in the page. Nothing is sent or saved.
- If an address is open comes from the same JSON report as the main page. The build fails if that report doesn't have the address.
- The answer, the reason and what unlatched does are in view together, without scrolling. On a phone, they open right below the address.
- It has no field for an address, because that looks like a scanner. It also has no fields for a name and password, so nobody types a real one.
- Without JavaScript, the page lists the addresses with what a stranger finds there.
- It never runs unlatched itself. That needs a server that starts apps from strangers.

## Rules for the build

- Everything is in `site/`. The Python package doesn't change and doesn't include the site.
- No cookies, tracking, or files from other websites.
- The main page is readable without JavaScript: it then shows a picture of the hallway without a login, and all steps and findings.
- Every control works with the keyboard, on a phone, and with reduced motion: the doors then change at once, without moving.
- The example comes from the JSON report of a real run on `leaky`, saved in `site/`. It is not typed by hand.
- Node.js runs in GitHub Actions, and locally in a container. It doesn't have to be installed. Versions are locked.

## Publishing

1. A new workflow builds the site for every pull request, and publishes `main` to GitHub Pages.
2. The address is `unlatched.dev`. It is one setting in `site/astro.config.mjs`.
3. The domain is set in the GitHub settings under Pages, and points to GitHub at the domain seller. `wiki.` can forward to `/docs/`.

Done by the maintainer: turning on GitHub Pages, and buying and connecting the domain.

## Tests

- The build fails on a broken link.
- A test compares the options in the docs with those of the program, so the docs can't fall behind.
- The main page is opened at 1440, 768 and 390 pixels: nothing is wider than the screen, headlines take two lines at most (three on a phone for the first one), and the latch, doors, steps and findings work with only a keyboard.
- The demo works with only a keyboard at 1440, 1366, 390 and 320 pixels, says the same as the report, and sends nothing. After opening an address, the explanation is in view, also on a small laptop and a phone.
- The site has no requests to other websites.

## Not now

Blog, translations, accounts, visitor numbers, and documentation for older versions.

## Left to the builder

The exact font, the texts of the docs (based on the README), other small animations, and the picture that shows when someone shares the link.
