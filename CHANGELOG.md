# Changelog

## 0.1.0 - not released yet

The first version.

- Starts a copy of an app from its `docker-compose.yml`, in a sandbox without internet and with empty data.
- An automatic browser signs up or logs in, saves test data, uploads files and clicks around. With `--manual`, you do that yourself.
- Finds pages and files that answer without a login.
- Finds open folder listings.
- Finds sessions that still work after logging out.
- Finds well-known logins, such as `admin / admin`, and sign-up that stays open to strangers.
- Shows what was not tested, including the other ports in the compose file.
- Writes the report to the screen, to Markdown and to JSON.
