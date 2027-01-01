// Tell agents where the Markdown of this page is.
import { defineRouteMiddleware } from '@astrojs/starlight/route-data';

const home = import.meta.env.BASE_URL.replace(/\/*$/, '/');

export const onRequest = defineRouteMiddleware(({ locals, site }) => {
  const { entry, head } = locals.starlightRoute;
  if (entry.id === '404') return;
  const href = new URL(`${home}${entry.id}/index.md`, site).href;
  head.push({ tag: 'link', attrs: { rel: 'alternate', type: 'text/markdown', href } });
});
