import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';

// The only place with the address of the site. With an own domain, change it to that:
// links then no longer get /unlatched in front of them.
const ADDRESS = new URL('https://dutchteaa.github.io/unlatched');

export default defineConfig({
  site: ADDRESS.origin,
  base: ADDRESS.pathname,
  trailingSlash: 'always',
  integrations: [
    starlight({
      title: 'unlatched',
      description: 'Find out what your self-hosted apps leave open, before someone else does.',
      logo: {
        light: './src/assets/logo-light.svg',
        dark: './src/assets/logo-dark.svg',
        replacesTitle: true,
      },
      favicon: '/favicon.svg',
      customCss: ['@fontsource-variable/figtree', './src/styles/tokens.css', './src/styles/docs.css'],
      social: [
        { icon: 'github', label: 'GitHub', href: 'https://github.com/dutchteaa/unlatched' },
      ],
      editLink: { baseUrl: 'https://github.com/dutchteaa/unlatched/edit/main/site/' },
      sidebar: [
        { label: 'Test your first app', slug: 'docs' },
        { label: 'Read the report', slug: 'docs/report' },
        { label: 'Options', slug: 'docs/options' },
        { label: 'The sandbox', slug: 'docs/sandbox' },
        { label: 'What it does not test', slug: 'docs/limits' },
        { label: 'Questions', slug: 'docs/questions' },
      ],
    }),
  ],
});
