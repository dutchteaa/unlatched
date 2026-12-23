// A small copy of tests/apps/leaky that runs in the page. Nothing is sent or saved. Without this
// script, the page shows the addresses with what a stranger finds there.

const find = <T extends Element>(selector: string) => document.querySelector<T>(selector)!;
const all = <T extends Element>(selector: string) => [...document.querySelectorAll<T>(selector)];

const page = find<HTMLElement>('.window .page');
const said = find<HTMLElement>('.screen .say');
const screen = find<HTMLElement>('.screen');
const phone = matchMedia('(max-width: 900px)');
const steps = all<HTMLElement>('.todo li');
const addresses = all<HTMLButtonElement>('.addresses li > button').map((button) => ({
  button,
  path: button.dataset.path!,
  open: button.dataset.open === 'true',
  about: button.dataset.about!,
  unlatched: button.dataset.unlatched!,
  tried: false,
}));

const UPLOAD = page.dataset.upload!;
const notes: string[] = [];
let loggedIn = true;

/** Make an element. Text is never read as HTML, because the visitor can type anything. */
function make<K extends keyof HTMLElementTagNameMap>(
  name: K,
  values: Partial<HTMLElementTagNameMap[K]> = {},
  ...inside: (Node | string)[]
) {
  const element = Object.assign(document.createElement(name), values);
  element.append(...inside);
  return element;
}

const action = (text: string, onclick: () => void) =>
  make('button', { type: 'button', className: 'link', onclick }, text);

// --- What the app shows -------------------------------------------------------

/** Everything that the app sends without a page around it, the same as the real one. */
const plain: Record<string, () => (Node | string)[]> = {
  '/api/notes': () => [
    `[${notes.map((text, i) => `["${i + 1}", ${JSON.stringify(text)}]`).join(', ')}]`,
  ],
  '/files/': () => [
    make('strong', {}, 'Index of /files/'),
    '\n\n',
    action(UPLOAD.replace('/files/', ''), () => {
      visit(UPLOAD);
      page.focus({ preventScroll: true });
    }),
  ],
  [UPLOAD]: () => ['Dear diary, today I ate the last cookie and blamed the dog.'],
  '/.git/config': () => ['[core]\n\trepositoryformatversion = 0'],
};

const pages: Record<string, () => Node[]> = {
  '/notes': () => {
    const text = make('input', { id: 'note', maxLength: 80, autocomplete: 'off' });
    if (!notes.length) text.value = 'The spare key is under the blue flowerpot';
    const form = make('form', {}, text, make('button', { className: 'button' }, 'Add'));
    form.onsubmit = (event) => {
      event.preventDefault();
      if (!text.value.trim()) return;
      notes.push(text.value.trim());
      show('/notes');
      guide(1);
      say('Saved. Only you can see this note, because you are logged in. Or so it seems. Now log out.');
      find<HTMLElement>('.window .out').focus();
      if (!phone.matches) screen.scrollIntoView({ block: 'nearest' });
    };
    return [
      make('h2', {}, 'Your notes'),
      make('ul', {}, ...notes.map((note) => make('li', {}, note))),
      make('label', { htmlFor: 'note' }, 'New note'),
      form,
    ];
  },
  '/files': () => [make('h2', {}, 'Your files'), make('ul', {}, make('li', {}, 'diary.txt'))],
  '/settings': () => [
    make('h2', {}, 'Settings'),
    make('pre', {}, '{"theme": "dark", "limit": 5}'),
  ],
};

/** The fields are only a drawing, so nobody types a real password in them. */
function loginPage() {
  const drawing = make('div', { className: 'fields', ariaHidden: 'true' });
  drawing.append(
    make('span', { className: 'field' }, 'Name'),
    make('span', { className: 'field' }, 'Password'),
  );
  return [
    make('h2', {}, 'Log in'),
    drawing,
    make('button', { type: 'button', className: 'button', onclick: logIn }, 'Log in as you again'),
  ];
}

function menu(current: string) {
  const link = (path: string, text: string) => {
    const button = action(text, () => {
      show(path);
      page.focus();
    });
    if (path === current) button.setAttribute('aria-current', 'page');
    return button;
  };
  const out = action('Log out', logOut);
  out.classList.add('out');
  const bar = make('div', { className: 'menu' });
  bar.append(link('/notes', 'Notes'), link('/files', 'Files'), link('/settings', 'Settings'), out);
  return bar;
}

function show(path: string, open = loggedIn) {
  find('.window .address').textContent = path;
  find('.window').classList.toggle('leak', open && !loggedIn);
  find('.who').textContent = loggedIn ? 'Logged in as you' : 'A stranger, not logged in';
  if (loggedIn) page.replaceChildren(menu(path), ...pages[path]());
  else if (open) page.replaceChildren(make('pre', {}, ...plain[path]()));
  else page.replaceChildren(...loginPage());
}

// --- The visitor --------------------------------------------------------------

/** Say what to do now. The steps before this one are done. */
function guide(step: number) {
  steps.forEach((item, i) => {
    item.classList.toggle('done', i < step);
    if (i === step) item.setAttribute('aria-current', 'step');
    else item.removeAttribute('aria-current');
  });
  find('.demo').classList.toggle('stranger', step === 2);
  explain(steps[step].dataset.unlatched!);
}

/** Say what unlatched does at this moment. */
function explain(text: string) {
  find('.tool p').textContent = text;
}

function say(text: string) {
  said.textContent = text;
}

/** On a phone there is no room next to the addresses, so the app opens below the chosen one. */
function place() {
  const chosen = addresses.find(({ button }) => button.getAttribute('aria-pressed') === 'true');
  if (phone.matches && chosen) chosen.button.after(screen);
  else find('.demo').append(screen);
}

function logOut() {
  if (!notes.length) {
    say('Add a note first, so there is something to find.');
    find<HTMLElement>('#note')?.focus();
    return;
  }
  loggedIn = false;
  show('/', false);
  guide(2);
  say('You are logged out. The app looks closed now. Try the addresses.');
  // On a phone, the first addresses have to be in view. Next to them, the whole app has to be.
  if (phone.matches) find('.guide').scrollIntoView();
  else screen.scrollIntoView({ block: 'nearest' });
  addresses[0].button.focus({ preventScroll: true });
}

function logIn() {
  loggedIn = true;
  show('/notes');
  guide(1);
  say('You are logged in again.');
  addresses.forEach(({ button }) => button.removeAttribute('aria-pressed'));
  place();
  page.focus();
}

/** Open an address as a stranger. */
function visit(path: string) {
  const address = addresses.find((address) => address.path === path)!;
  address.tried = true;
  show(path, address.open);
  for (const { button } of addresses) {
    button.setAttribute('aria-pressed', String(button === address.button));
  }
  place();
  label(address);
  say(`${address.open ? 'Open.' : 'Closed.'} ${address.about}`);
  explain(address.unlatched);
  if (addresses.every((address) => address.tried)) {
    const open = addresses.filter((address) => address.open).length;
    const result = find<HTMLElement>('.result');
    result.textContent = `${open} of the ${addresses.length} addresses opened, and nobody had to log in.`;
    result.hidden = false;
  }
  if (phone.matches) address.button.scrollIntoView();
  else screen.scrollIntoView({ block: 'nearest' });
}

function label({ button, tried, open }: (typeof addresses)[number]) {
  const sign = button.querySelector('b')!;
  sign.textContent = tried ? (open ? 'Open' : 'Closed') : 'Try it';
  sign.className = tried ? (open ? 'open' : '') : 'new';
}

for (const address of addresses) {
  address.button.addEventListener('click', () => visit(address.path));
  label(address);
}
phone.addEventListener('change', place);
show('/notes');
guide(0);
say('You have an account in this app. Change the text if you like, and add the note.');
