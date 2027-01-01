// Every page of the docs as plain Markdown, such as /docs/options/index.md. Agents read that better
// than a web page. In the same folder as the page, so its links keep working.
import type { APIRoute, GetStaticPaths } from 'astro';
import { getCollection } from 'astro:content';

export const getStaticPaths = (async () =>
  (await getCollection('docs')).map((entry) => ({
    params: { page: entry.id },
    props: { entry },
  }))) satisfies GetStaticPaths;

export const GET: APIRoute = ({ props: { entry } }) =>
  new Response(`# ${entry.data.title}\n\n> ${entry.data.description}\n\n${entry.body.trim()}\n`);
