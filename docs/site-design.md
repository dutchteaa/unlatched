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
| `/demo/` | A real run on `leaky` in one terminal, step by step with a guide, see below |
| `/docs/` | Install unlatched and test the first app |
| `/docs/report/` | Confirmed and review, how to check a finding, how to report it privately |
| `/docs/options/` | Every option with an example, and the exit codes |
| `/docs/release/` | For makers: test your own app before you release it |
| `/docs/agents/` | Let a coding agent get into the app, and what goes to that agent |
| `/docs/sandbox/` | What happens to the compose file, and what to do if an app won't start |
| `/docs/limits/` | What is not tested, and why |
| `/docs/questions/` | Common questions |
| `/llms.txt` | For agents: what unlatched is, when to use it and when not, and links to the docs |
| `/docs/.../index.md` | The same pages of the docs, as Markdown |

The README stays complete enough to use the tool, and links to the docs for the details.

## The main page

The idea: **every page of an app is a door in a dark hallway. Take the login away, and the doors close. Light still falls through the ones that stay open.**

1. **The hallway.** The headline "See which doors your apps leave open", one sentence, a button to `/docs/`, one to `/demo/`, and the latch from the logo as a switch. Below it are seven doors with addresses from a real run on `leaky`, three of them open. All doors start open, because the visitor is logged in. After a moment the latch lifts and four doors close. Choose a door to read what a stranger finds there. A phone shows four doors.
2. **The page is locked. The data isn't.** Two windows: `/notes` asks a stranger to log in, `/api/notes` just answers.
3. **One command, a few minutes.** Five steps next to the real output. Choosing a step lights up its lines.
4. **Every finding comes with proof.** The findings of the run as a list that opens, with the reason, the addresses and how to check it.
5. **Your own data stays out of it.** A compose file next to what unlatched starts instead.
6. **The doors it doesn't try.** The same hallway with closed doors, one for each thing that isn't tested, and why "nothing found" doesn't mean "safe".
7. **Good to know.** Six questions with their answers.
8. **Try it on one of your apps.** The two commands with a copy button, next to one large open door.

Look: night blue, white, a light grey, and one accent colour, the brass `#ffb638` of the light. The accent is only for light, the main button and what leaks. One free font, served from our own site; the mockup uses a stand-in. No other decoration: the hallway is the picture.

The hallway is made of our own images: one closed door, and the light of an open door at several angles. The page adds the light on top. The switch is a brass latch, made in the same way. The images come from a small script that calculates the light, saved in `site/` so anyone can make them again.

## The demo

One large terminal in which the visitor steps through a real recording of unlatched on `leaky` at their own pace, with a guide attached to it. Lower on the page is one short section "Now test your own app".

The old demo let the visitor play a stranger in a small fake app in the page; it was hard to follow, and it didn't look like the real program.

- The terminal shows exactly what the program printed in a real run: never typed, shortened, coloured or changed by hand, only the time is ours. All our explanations are outside the terminal, never mixed into it.
- Texts: `run-80.txt` (wide screens), `run-40.txt` (phones; chosen once at the start of a run, never switched halfway) and `run-no.txt` (after `n`, up to and including the new prompt). All come from real runs on `leaky` via `site/record_demo.py` and have no personal names, home folders, host names or IPs except `127.0.0.1`.
- `demo.astro` cuts the runs into parts at build time (`[y/N]: `, `Result:`, `CONFIRMED:`, `REVIEW:`, summary, and the four run phases). The build fails with a clear message if a part is missing or if the finding counts do not match `Result:` in either width.
- Guide rules:
  - Flow: prompt and Enter (or "Run it") -> changes up to `[y/N]: ` (`y` and `n`) -> run lines with "Skip the wait" -> stops after `Result:` ("Show the first finding") -> findings one per click ("Next finding" with "k of 10", "Show everything") -> summary, cleanup, saved report and empty prompt ("Test your first app" link to `/docs/`, "Run it again"). `n` shows `run-no.txt` and offers running again.
  - At the start Enter works even when nothing has the focus (the page body); we never take focus on load. At `[y/N]: ` Enter on the terminal does nothing (the real default is no); Enter on the focused `y` button answers yes. `y` and `n` keys only work while focus is inside the demo.
  - After `y`, terminal lines come one by one spread over four guide sentences (start copy with empty data and no internet; browser makes an account, saves random text, clicks around; asks pages again without login and compares; second account, old session after logout, well-known logins). Each guide sentence is on screen for about 2.7 seconds (at least 2 seconds, together under 12 seconds). The `result` guide then says how many things were found (number from the run), that a real run usually takes one to five minutes (longer the first time), and that the waiting is cut out here.
  - The guide says what happens now, plainly: `unlatched` in small letters or start with "It", at most 25 words (short sentences), no "string", "fetch", "session cookie" or "credentials", never "safe" or "secure" about an app, and true per `docs/design.md` and `src/unlatched/`.
- Layout: a short heading and two sentences (recording of a real run on our own test app; nothing runs here and nothing is sent), then the terminal and guide. Above 900 pixels the guide sits to the right of the terminal, attached and equally high: terminal width of 80 columns plus padding, guide with counter on top (only at findings), then the sentence in large text (22–26 px), then the buttons directly below, with the main button in a steady place and a taller terminal. On phones the guide is below the terminal. The terminal has a fixed height and scrolls inside (`white-space: pre-wrap`); terminal and guide are completely in view without page scrolling at 1440x780, 1366x650, 390x664 and 320x568. Colours and fonts from `tokens.css`; plain, no fake window buttons, glow or neon green.
- Findings: first line of each new finding is scrolled into view inside the terminal (also when taller than the terminal); older text softens to `--soft`.
- No text field and no free typing, so it never looks like a scanner. Nothing is sent.
- Accessibility: after each step focus moves to the next main control without the page jumping. With `prefers-reduced-motion` no blinking and no line by line: each part shows at once. For screen readers new text and guide are announced once per step (polite, atomic, guide live paused during the line-by-line phases), never line by line. Without JavaScript the full `run-80.txt` is in a `<pre>` with no dead buttons.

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
- The demo goes through the whole run with only a keyboard at 1440x780, 1366x650, 390x664 and 320x568 (also checked at 1024x700): Enter on the unfocused body starts it; at `[y/N]: ` Enter on the terminal does nothing; the four run sentences each stay on screen at least 2 seconds and the run finishes in under 12 seconds; at the end the terminal has exactly the text of the run file for that width; the guide is not empty and changes at every step; terminal and guide are completely in view (side by side above 900 px, below on phones); the first line of every finding is in view; `n`, "Run it again" and "Show everything" work; nothing is sent and nothing is wider than the screen. Reduced motion shows parts at once without blinking, and without JavaScript the full `run-80.txt` text is there.
- The site has no requests to other websites.

## Not now

Blog, translations, accounts, visitor numbers, and documentation for older versions.

## Left to the builder

The exact font, the texts of the docs (based on the README), other small animations, and the picture that shows when someone shares the link.
