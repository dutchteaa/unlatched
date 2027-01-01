import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';

// The only place with the address of the site. If it ever moves into a folder, such as
// example.github.io/unlatched, add that folder here: every link then gets it in front.
const ADDRESS = new URL('https://unlatched.dev');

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
      routeMiddleware: './src/routeData.ts',
      customCss: ['@fontsource-variable/figtree', './src/styles/tokens.css', './src/styles/docs.css'],
      social: [
        { icon: 'discord', label: 'Discord', href: 'https://discord.gg/UuqkAwJURq' },
        { icon: 'github', label: 'GitHub', href: 'https://github.com/dutchteaa/unlatched' },
      ],
      editLink: { baseUrl: 'https://github.com/dutchteaa/unlatched/edit/main/site/' },
      sidebar: [
        { label: 'Test your first app', slug: 'docs' },
        { label: 'Read the report', slug: 'docs/report' },
        { label: 'Options', slug: 'docs/options' },
        { label: 'Before you release', slug: 'docs/release' },
        { label: 'With a coding agent', slug: 'docs/agents' },
        { label: 'The sandbox', slug: 'docs/sandbox' },
        { label: 'What it does not test', slug: 'docs/limits' },
        { label: 'Questions', slug: 'docs/questions' },
      ],
    }),
  ],
});
