// Everyone may read everything, also the crawlers of AI companies.
import type { APIRoute } from 'astro';

const home = import.meta.env.BASE_URL.replace(/\/*$/, '/');

export const GET: APIRoute = ({ site }) =>
  new Response(`User-agent: *\nAllow: /\n\nSitemap: ${new URL(`${home}sitemap-index.xml`, site)}\n`);
