// The latch, the doors, the steps and the copy button. Without this script, the page shows the
// hallway without a login and everything else opened.

const find = <T extends Element>(selector: string) => document.querySelector<T>(selector)!;
const all = <T extends Element>(selector: string) => [...document.querySelectorAll<T>(selector)];

const OPEN = 6; // The number of pictures of an opening door. 0 is closed.
const still = matchMedia('(prefers-reduced-motion: reduce)');

const hall = find<HTMLElement>('.hall');
const canvas = find<HTMLCanvasElement>('.hall canvas');
const pen = canvas.getContext('2d')!;
const latch = find<HTMLButtonElement>('.switch');
const latchPen = latch.querySelector('canvas')!.getContext('2d')!;
const said = find<HTMLElement>('.say');
const doors = all<HTMLButtonElement>('.doors button').map((button) => ({
  button,
  leaks: button.dataset.leaks === 'true',
  path: button.dataset.path!,
  about: button.dataset.about!,
  position: OPEN,
}));
type Door = (typeof doors)[number];

let loggedOut = false;
let chosen: Door | null = null;
let frame = 0;
let closedDoor: HTMLImageElement;
let light: HTMLCanvasElement[] = [];
let latchPictures: HTMLImageElement;
let lift = 0; // 0 is down, 1 is all the way up.
let lifting = 0;

// On a phone, some doors are hidden with CSS.
const visible = () => doors.filter((door) => door.button.offsetWidth > 0);
const target = (door: Door) => (loggedOut && !door.leaks ? 0 : OPEN);

async function load(url: string) {
  const image = new Image();
  image.src = url;
  await image.decode();
  return image;
}

/** Let the light fade out at the sides, so it falls over the neighbours without an edge. */
function softEdges(image: HTMLImageElement) {
  const copy = document.createElement('canvas');
  copy.width = image.width;
  copy.height = image.height;
  const context = copy.getContext('2d')!;
  context.drawImage(image, 0, 0);
  context.globalCompositeOperation = 'destination-in';
  const fade = context.createLinearGradient(0, 0, copy.width, 0);
  fade.addColorStop(0, 'transparent');
  fade.addColorStop(0.2, '#000');
  fade.addColorStop(0.8, '#000');
  fade.addColorStop(1, 'transparent');
  context.fillStyle = fade;
  context.fillRect(0, 0, copy.width, copy.height);
  return copy;
}

/** A picture is 5 metres wide and 4 high. Every door gets 1.5 metres of wall. */
function paint() {
  const row = visible();
  const width = canvas.width / row.length;
  const metre = width / 1.5;
  pen.globalCompositeOperation = 'source-over';
  row.forEach((door, i) => {
    const { width: w, height: h } = closedDoor;
    const left = Math.floor(i * width);
    pen.globalAlpha = 1;
    pen.drawImage(closedDoor, w * 0.35, 0, w * 0.3, h, left, 0, Math.ceil(width) + 1, metre * 4);
    // The closed door must not shine through the light of the open one.
    // On the floor, that slowly ends.
    const shade = pen.createLinearGradient(0, metre * 2.9, 0, metre * 3.9);
    shade.addColorStop(0, '#000');
    shade.addColorStop(1, 'transparent');
    pen.globalAlpha = Math.min(1, door.position);
    pen.fillStyle = shade;
    pen.fillRect((i + 0.5) * width - metre / 2, metre * 0.75, metre, metre * 3.15);
  });
  pen.globalCompositeOperation = 'screen';
  row.forEach((door, i) => {
    const before = Math.floor(door.position);
    const part = door.position - before;
    const draw = (picture: number, alpha: number) => {
      if (picture < 1 || alpha <= 0) return;
      pen.globalAlpha = alpha;
      pen.drawImage(light[picture - 1], (i + 0.5) * width - metre * 2.5, 0, metre * 5, metre * 4);
    };
    draw(before, 1 - part);
    draw(before + 1, part);
  });
}

/** The picture has the latch at nine heights, under each other. Mix the two nearest ones. */
function paintLatch() {
  const { width, height } = latchPen.canvas;
  const place = lift * 8;
  const before = Math.floor(place);
  const draw = (number: number, alpha: number) => {
    latchPen.globalAlpha = alpha;
    latchPen.drawImage(latchPictures, 0, number * height, width, height, 0, 0, width, height);
  };
  draw(before, 1);
  if (place > before) draw(before + 1, place - before);
}

/** The latch lifts a little when you point at it, and drops into the hook with a small bounce. */
function moveLatch(pointing = false) {
  cancelAnimationFrame(lifting);
  const from = lift;
  const to = loggedOut ? (pointing ? 0.88 : 1) : pointing ? 0.14 : 0;
  const falls = !loggedOut && from > 0.5;
  const start = performance.now();
  const step = (now: number) => {
    const done = still.matches ? 1 : Math.min(1, Math.max(0, now - start) / (falls ? 520 : 380));
    if (falls) {
      const bounce = done < 0.6 ? 1 - (done / 0.6) ** 2 : 0.1 * Math.sin((Math.PI * (done - 0.6)) / 0.4);
      lift = to + (from - to) * bounce;
    } else {
      lift = from + (to - from) * (1 - (1 - done) ** 3);
    }
    paintLatch();
    if (done < 1) lifting = requestAnimationFrame(step);
  };
  lifting = requestAnimationFrame(step);
}

function resize() {
  const sharp = Math.min(devicePixelRatio || 1, 2);
  canvas.width = Math.round(hall.clientWidth * sharp);
  canvas.height = Math.round(hall.clientHeight * sharp);
  if (chosen && !visible().includes(chosen)) chosen = null;
  paint();
  describe();
}

function describe() {
  const stillOpen = visible().filter((door) => door.leaks).length;
  latch.setAttribute('aria-checked', String(!loggedOut));
  find('.switch strong').textContent = loggedOut ? 'Logged out' : 'Logged in';
  find('.switch small').textContent = loggedOut
    ? `${stillOpen} doors are still open`
    : 'Every door is open';
  for (const door of doors) {
    door.button.classList.toggle('lit', target(door) === OPEN);
    door.button.setAttribute('aria-pressed', String(door === chosen));
  }
  find('.hero').classList.toggle('out', loggedOut);
  if (!chosen) {
    said.textContent = loggedOut
      ? 'Choose a door to see what a stranger finds behind it.'
      : 'With your login, every door opens. Lift the latch to log out.';
    return;
  }
  const path = document.createElement('code');
  path.textContent = chosen.path;
  const about = document.createElement('span');
  about.textContent = loggedOut ? chosen.about : 'Open. You are logged in.';
  said.replaceChildren(path, about);
}

function move() {
  cancelAnimationFrame(frame);
  const from = doors.map((door) => door.position);
  const start = performance.now();
  const step = (now: number) => {
    let busy = false;
    doors.forEach((door, i) => {
      const time = (now - start - i * 85) / (loggedOut ? 620 : 900);
      const done = still.matches ? 1 : Math.min(1, Math.max(0, time));
      if (done < 1) busy = true;
      // Doors fall shut faster and faster, and open gently.
      const eased = loggedOut ? done ** 3 : 1 - (1 - done) ** 3;
      door.position = from[i] + (target(door) - from[i]) * eased;
    });
    paint();
    if (busy) frame = requestAnimationFrame(step);
  };
  frame = requestAnimationFrame(step);
}

function turn(out: boolean) {
  loggedOut = out;
  describe();
  move();
  moveLatch();
}

async function startHallway() {
  const pictures = await Promise.all((JSON.parse(hall.dataset.pictures!) as string[]).map(load));
  closedDoor = pictures[0];
  light = pictures.slice(1).map(softEdges);
  latchPictures = await load(latch.dataset.picture!);
  hall.classList.add('ready');
  paintLatch();
  resize();
  new ResizeObserver(resize).observe(hall);
  const byItself = setTimeout(() => turn(true), 1500);
  latch.addEventListener('click', () => {
    clearTimeout(byItself);
    turn(!loggedOut);
  });
  latch.addEventListener('pointerenter', () => moveLatch(true));
  latch.addEventListener('pointerleave', () => moveLatch());
  for (const door of doors) {
    door.button.addEventListener('click', () => {
      chosen = door;
      describe();
    });
  }
}

function startSteps() {
  const steps = all<HTMLButtonElement>('.steps button');
  const choose = (number: number) => {
    steps.forEach((step, i) => step.setAttribute('aria-pressed', String(i === number)));
    for (const line of all<HTMLElement>('.term [data-step]')) {
      line.classList.toggle('dim', line.dataset.step !== String(number));
    }
  };
  steps.forEach((step, i) => step.addEventListener('click', () => choose(i)));
  choose(3);
}

function startCopy() {
  const button = find<HTMLButtonElement>('.copy');
  button.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(find('.install').textContent!.trim());
      button.textContent = 'Copied';
    } catch {
      button.textContent = 'Select the text to copy it';
    }
  });
}

startSteps();
startCopy();
startHallway().catch(() => {
  // The pictures did not load. Show the page as it is without this script.
  document.documentElement.classList.remove('js');
});
