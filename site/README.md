# The website of unlatched

Made with [Starlight](https://starlight.astro.build/). The design is in [docs/site-design.md](../docs/site-design.md). You need Docker and uv, not Node.js.

```bash
site/node.sh npm ci --ignore-scripts     # once
site/node.sh npm run dev                 # see changes at once, on http://localhost:4321/unlatched/
site/node.sh npm run build
uv run python site/check.py              # links, keyboard, phone and no outside requests
```

| Where | What |
| --- | --- |
| `astro.config.mjs` | The address of the site, and the menu of the docs |
| `src/content/docs/docs/` | The docs, in Markdown |
| `src/pages/index.astro` | The main page |
| `src/pages/llms.txt.ts`, `robots.txt.ts` and `[...page]/index.md.ts` | What agents and search engines read. The Markdown comes from the docs by itself |
| `src/routeData.ts` | Puts a link to the Markdown in every page of the docs |
| `src/pages/demo.astro` | The demo page. Cuts the run files into parts at build time and fails the build if a part is missing or the finding counts do not match `Result:` |
| `src/scripts/demo.ts` | The steps of the demo: keys, buttons, scrolling and focus |
| `src/styles/demo.css` | The styles of the terminal and the guide bar |
| `src/data/` | For the main page, `report.json` and `output.txt` of one real run on [leaky](../tests/apps/leaky) (replace together). For the demo, `run-80.txt`, `run-40.txt` and `run-no.txt` (see below) |
| `record_demo.py` | Records a real run on `leaky` in a PTY and writes a plain text file for the demo (not part of the Python package) |
| `hallway/` | Makes the pictures of the doors |

## Making the demo run files again

`run-80.txt`, `run-40.txt` and `run-no.txt` are verbatim output of real runs of unlatched on `leaky`: only ANSI escape codes and `\r` are removed from the terminal recording (`run-no.txt` is only what comes after `[y/N]: `). Never type or edit them by hand. Make all three again if `leaky` or the program's output changes (`docs/design.md`, "Website and releases").

Do the recordings on Linux with Docker (for example the Debian test machine) with the unlatched version you want to show installed (`uv tool install unlatched`, or `unlatched==<version>`), one fresh `/tmp/leaky` per run so `unlatched` does not print `(replaced the earlier report...)` and so the mounted file path is `/tmp/leaky`, not a home folder. Run from the repository root (`~/.local/bin` on `PATH`):

```bash
ROOT=$PWD
mkdir -p "$ROOT/.tmp-run"
for spec in "80 y run-80" "40 y run-40" "80 n run-no"; do
  set -- $spec
  mkdir /tmp/leaky || break   # stop if it was already there, because it is removed below
  cp tests/apps/leaky/docker-compose.yml tests/apps/leaky/server.py /tmp/leaky/
  (cd /tmp/leaky && python3 "$ROOT/site/record_demo.py" "$1" "$2" "$ROOT/.tmp-run/$3.txt")
  rm -rf /tmp/leaky      # only the folder this loop just made
done
mv .tmp-run/run-80.txt .tmp-run/run-40.txt .tmp-run/run-no.txt site/src/data/
rm -rf "$ROOT/.tmp-run"
! grep -nE '/home/|/Users/' site/src/data/run-*.txt
```

For `run-40.txt`, `unlatched` wraps its report to 40 columns (`_screen_width()` in `report.py` has 40 as its minimum), while its hard-coded intro lines keep their own breaks. After replacing the files, run `site/node.sh npm run build`, `uv run python site/check.py` and `uv run pytest -m "not docker" tests/test_site.py tests/test_release.py`. The build stops with a clear error if a marker is missing or if the number of `CONFIRMED:` and `REVIEW:` findings does not match `Result:` in either width.

## The address

The site is at `unlatched.dev`. To move it, change `ADDRESS` in `astro.config.mjs`, the links in the main README and in `pyproject.toml`, and the domain in the settings of the repository, under Pages.
