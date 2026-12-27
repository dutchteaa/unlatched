# Plan: compare with an earlier report

Status: built, except the GitHub Action. [The design](../design.md) describes how it works now, under Report.

Different from this plan:

- Findings are compared by the name of their check, and not by their title. Then a better title doesn't make every finding look new. The JSON has this name as `check`.
- `tight` against a report of `leaky` has one finding that is "not tested": a second account can't sign up there, so nobody could check if it can open private pages. Saying "gone" would be a guess.
- A new finding says so if the earlier run never tested that address. That is what the list of pages in the old report is for.

## Why

People update their apps all the time, and nobody reads a whole report twice. "What did this update open up?" is a reason to run unlatched again. For the makers of an app, it is a reason to run it for every change.

**It works if** two runs on the same version show no difference, and a new leak is the first line on the screen.

**It fails if** it says that a problem is solved, while the browser just didn't come across the page this time.

## How you use it

```bash
unlatched docker-compose.yml --compare unlatched-report.json
```

```text
Compared with 2026-12-23: 1 new, 5 the same, 1 gone, 1 not tested this time

NEW, CONFIRMED: Anyone can read this without logging in
```

New findings come first, with the full explanation. Findings that stayed the same are one line each. The saved report always has everything.

The old report has the same name as the new one, so read it before the run starts. That also shows a wrong file name before someone waits three minutes.

## What makes this hard

Every run makes up new names. These are the same finding:

```text
/files/540360d933b9.txt        the answer contains unlatched-872b3628
/files/14ed8b4ac271.txt        the answer contains unlatched-0f8702a8
```

So compare the **title** and the **shape** of each address, and never the reason or the port. `shape()` in `browser.py` already turns numbers and codes into `N`. It has to move to a place that both sides can use, and it must replace the canary as well.

## Gone, or not tested?

A finding from the old report that is missing now is only **gone** if we asked for the same address again and it was closed. Otherwise it is **not tested this time**. The report only counts what it tested, so it needs a list of addresses with their result.

That list makes a report more personal, because it names every page that was opened. The docs already say to read a report before you share it, and this has to be mentioned there.

## Changes to the JSON

| New | Why |
| --- | --- |
| `format` | So a later version can say "this report is too old to compare" and not guess. Reports have this since 0.1.0 |
| `pages` | Every address that was tested, with its result |
| `images` | Which version of the app this was, as an image name and digest |

Raise `format` when `pages` and `images` are added, because a report without them can't be compared completely.

## Test apps

- `leaky` against `leaky`: nothing new, nothing gone. This is the most important test.
- `tight` against a report of `leaky`: everything is gone, and nothing is "not tested".
- `leaky` against a report of `tight`: everything is new.
- A report where one page was not opened: "not tested this time", and never "gone".
- A file that isn't a report, or has another `format`: a clear message and exit code `2`, before anything starts.

## To decide

1. **The exit code.** Now `1` means that something was found. Proposal: with `--compare`, `1` means that something **new** was found. Then it works in a script, because known findings don't fail every run. The docs have to say this clearly.
2. **A ready-made GitHub Action.** Proposal: later, and only if makers of apps ask for it. The exit code and the JSON are enough to build one.
