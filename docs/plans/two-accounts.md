# Plan: compare two accounts

Status: built. [The design](../design.md) describes how it works now, under check 5.

Different from this plan: only the canary counts as proof, and not the email address. Many apps show a list of members to everyone with an account, so an address there would be a false alarm. The browser also puts the canary in empty fields on a profile page, so that page is still tested.

## Why

Version 1 shows what a stranger can see. In an app for a family or a club, the next question is: can my brother-in-law open my files if he has his own account? A page can ask for a login and still not check *whose* login it is.

**It works if** it finds a private page of the first account that the second account can open by its address.

**It fails if** it calls sharing a mistake. In a wiki or a photo album for the family, everyone is meant to see everything.

## What we have already

- `Phase` and `Result` know which account they belong to.
- `Visitor.someone_else()` makes a second visitor with its own name, password and cookies.
- `Visitor.create_account()` signs that visitor up. The report already says if that worked.

## How it goes

1. Account 1 uses the app, and checks 1 and 2 run, as now.
2. **Before the logout**, account 2 signs up and looks around for a moment. It only opens pages, and creates nothing. The check needs both sessions, so the second sign-up moves from the end of the run to here. Trying well-known logins stays at the end.
3. For every page that check 1 found to be **protected**, send the request of account 1 once more, with the session of account 2. Only GET, as always. A page that is already open to strangers is already in the report.
4. Go on with the logout check.

The proof is the canary again. The email address of account 1 can be a second one, because it shows up on profile pages. First match wins:

1. The page doesn't work for account 1 anymore: skipped.
2. The answer has nothing of account 1 in it, or only repeats the address: fine. Many pages, such as the settings, look the same for everyone.
3. Account 2 also came across the canary by itself, just by looking around: the app shares things on purpose. One **review** finding for the whole app: "Every account can see what the others make".
4. Account 2 could only open it by its address: **confirmed**, "Other accounts can open your private pages".

Rule 3 is what keeps this check quiet on a wiki.

The first account is often the administrator. So we test if account 2 can see things of account 1, and never the other way around: an administrator who sees everything is normal.

## When it can't

If the app has no sign-up, or it closes after the first account, the report says "not tested: could not create a second account". The copy starts empty, so a login from the user's real app doesn't exist there. An administrator could make the second account in the app itself, but every app does that in another way.

## Test apps

- Both apps keep one list of notes for everyone now. That has to become a list per account, or `tight` gets the "shares things" finding.
- `leaky` gets a page per note, `/notes/<number>`, that asks for a login but doesn't check whose note it is. In `tight`, that page answers 404 to others.
- `tight` closes its sign-up after the first account. To test this check it must allow a second one, so the closed sign-up has to move behind its own switch.
- A third case: an app that shares on purpose must give one review finding and nothing confirmed.

## To decide

1. **Is "every account can see everything" worth a finding?** Proposal: yes, as review. People don't expect it from every app, and it is one line in the report.
2. **What about `--manual`?** Proposal: not in the first version. It asks people to do all steps twice, in two private windows.
