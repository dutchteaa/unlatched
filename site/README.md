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
| `src/pages/demo.astro` | The demo. The app in it is `src/scripts/demo.ts` |
| `src/data/` | The report and output of a real run on [leaky](../tests/apps/leaky). Replace both together |
| `hallway/` | Makes the pictures of the doors |

## The address

The site is at `unlatched.dev`. To move it, change `ADDRESS` in `astro.config.mjs`, the links in the main README and in `pyproject.toml`, and the domain in the settings of the repository, under Pages.
