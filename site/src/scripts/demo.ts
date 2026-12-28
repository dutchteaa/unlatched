// Steps through a recorded run in slices made by demo.astro. Never types its own terminal text,
// and never touches the page outside the terminal: nothing is sent and nothing runs.

type Run = {
  command: string;
  intro: string;
  beforeFindings: string;
  lines: string[];
  groups: string[][];
  findings: { text: string; guide: string }[];
  end: string;
};
type Data = {
  say: {
    start: string;
    question: string;
    result: string;
    no: string;
    end: string;
    phases: string[];
  };
  no: string;
  runs: { wide: Run; phone: Run };
};
type State = 'start' | 'question' | 'running' | 'result' | 'findings' | 'saidNo' | 'end';

const data: Data = JSON.parse(document.getElementById('demo-data')!.textContent!);
const phone = matchMedia('(max-width: 900px)');
const still = matchMedia('(prefers-reduced-motion: reduce)');

const unit = document.getElementById('demo-unit')!;
const term = unit.querySelector<HTMLElement>('.terminal')!;
const past = unit.querySelector<HTMLElement>('.past')!;
const now = unit.querySelector<HTMLElement>('.now')!;
const cursor = unit.querySelector<HTMLElement>('.cursor')!;
const say = unit.querySelector<HTMLElement>('.guide-say')!;
const count = unit.querySelector<HTMLElement>('.count')!;
const live = document.querySelector<HTMLElement>('[data-output-live]')!;

const buttons = {
  run: document.getElementById('run')!,
  yes: document.getElementById('yes')!,
  no: document.getElementById('no')!,
  skip: document.getElementById('skip')!,
  first: document.getElementById('first')!,
  next: document.getElementById('next')!,
  finish: document.getElementById('finish')!,
  all: document.getElementById('all')!,
  againNo: document.getElementById('again-no')!,
  endLink: document.getElementById('end-link')!,
  againEnd: document.getElementById('again-end')!,
};
const controls: HTMLElement[] = [...Object.values(buttons), count];

const PHASE_MS = 2600; // Each phase sentence is on screen for 2.6 s: 4 x 2.6 = 10.4 s, under 12 s.

let state: State = 'start';
let run: Run = data.runs.wide;
let timer: ReturnType<typeof setTimeout> | undefined;
let linePos = 0;
let shownFindings = 0;

function setSay(text: string) {
  if (say.textContent !== text) say.textContent = text;
}

function only(...visible: HTMLElement[]) {
  for (const el of controls) el.hidden = !visible.includes(el);
}

function focusMain(el: HTMLElement) {
  el.focus({ preventScroll: true });
}

function bottom() {
  term.scrollTop = term.scrollHeight;
}

function reset(moveFocus: boolean) {
  clearTimeout(timer);
  say.setAttribute('aria-live', 'polite');
  run = phone.matches ? data.runs.phone : data.runs.wide;
  state = 'start';
  linePos = 0;
  shownFindings = 0;
  past.replaceChildren(run.command);
  now.textContent = '';
  term.classList.remove('reading');
  cursor.hidden = false;
  term.scrollTop = 0;
  setSay(data.say.start);
  only(buttons.run);
  live.textContent = '';
  if (moveFocus) focusMain(buttons.run);
}

function runIt() {
  if (state !== 'start') return;
  reset(false); // Also chooses run-80 or run-40 here, once, for this run.
  past.append(run.intro);
  state = 'question';
  bottom();
  setSay(data.say.question);
  only(buttons.yes, buttons.no);
  live.textContent = run.intro;
  focusMain(buttons.yes);
}

function finishSteps() {
  if (state !== 'running') return;
  clearTimeout(timer);
  if (linePos < run.lines.length) {
    past.append(run.lines.slice(linePos).join(''));
    linePos = run.lines.length;
  }
  state = 'result';
  say.setAttribute('aria-live', 'polite');
  setSay(data.say.result.replace('{n}', String(run.findings.length)));
  only(buttons.first, buttons.all);
  bottom();
  live.textContent = run.beforeFindings;
  focusMain(buttons.first);
}

function playPhase(index: number) {
  if (state !== 'running') return;
  const group = run.groups[index];
  setSay(data.say.phases[index]);
  // Spread the lines over the sentence's time, leaving one beat at the end to read them.
  const stepMs = PHASE_MS / (group.length + 1);
  let i = 0;
  const nextLine = () => {
    if (state !== 'running') return;
    past.append(group[i]);
    linePos += 1;
    i += 1;
    bottom();
    if (i < group.length) timer = setTimeout(nextLine, stepMs);
    else if (index + 1 < run.groups.length) timer = setTimeout(() => playPhase(index + 1), stepMs);
    else timer = setTimeout(finishSteps, stepMs);
  };
  timer = setTimeout(nextLine, stepMs);
}

function answerYes() {
  if (state !== 'question') return;
  state = 'running';
  // During the line-by-line run, read the whole new text and guide once at the end instead of all phases.
  say.setAttribute('aria-live', 'off');
  cursor.hidden = true;
  only(buttons.skip);
  // The first line is the terminal echoing the typed answer.
  past.append(run.lines[0]);
  linePos = 1;
  bottom();
  if (still.matches) finishSteps();
  else playPhase(0);
}

function answerNo() {
  if (state !== 'question') return;
  state = 'saidNo';
  past.append(data.no);
  cursor.hidden = false;
  bottom();
  setSay(data.say.no);
  only(buttons.againNo);
  live.textContent = data.no;
  focusMain(buttons.againNo);
}

function showFinding() {
  if ((state !== 'result' && state !== 'findings') || shownFindings >= run.findings.length) return;
  const item = run.findings[shownFindings];
  past.textContent += now.textContent;
  now.textContent = item.text;
  shownFindings += 1;
  state = 'findings';
  term.classList.add('reading');
  cursor.hidden = true;
  count.textContent = `${shownFindings} of ${run.findings.length}`;
  setSay(item.guide);
  if (shownFindings < run.findings.length) only(buttons.next, count, buttons.all);
  else only(buttons.finish, count, buttons.all);
  live.textContent = item.text;

  // Keep the first line of the new finding in view, even when the finding is taller than the terminal.
  const first = now.getClientRects()[0];
  if (first) {
    const box = term.getBoundingClientRect();
    const pad = parseFloat(getComputedStyle(term).paddingTop);
    term.scrollTop += first.top - (box.top + pad);
  }
  focusMain(shownFindings < run.findings.length ? buttons.next : buttons.finish);
}

function showEnd() {
  if (state !== 'result' && state !== 'findings') return;
  const left =
    run.findings
      .slice(shownFindings)
      .map((f) => f.text)
      .join('') + run.end;
  past.textContent += now.textContent + left;
  now.textContent = '';
  shownFindings = run.findings.length;
  state = 'end';
  term.classList.remove('reading');
  cursor.hidden = false;
  setSay(data.say.end);
  only(buttons.endLink, buttons.againEnd);
  bottom();
  live.textContent = left;
  focusMain(buttons.endLink);
}

buttons.run.addEventListener('click', runIt);
buttons.yes.addEventListener('click', answerYes);
buttons.no.addEventListener('click', answerNo);
buttons.skip.addEventListener('click', finishSteps);
buttons.first.addEventListener('click', showFinding);
buttons.next.addEventListener('click', showFinding);
buttons.finish.addEventListener('click', showEnd);
buttons.all.addEventListener('click', showEnd);
buttons.againNo.addEventListener('click', () => reset(true));
buttons.againEnd.addEventListener('click', () => reset(true));

// Listening on the unit itself means y and n only work while focus is inside the demo.
unit.addEventListener('keydown', (event) => {
  if (event.ctrlKey || event.metaKey || event.altKey) return;
  const key = event.key.toLowerCase();
  if (key === 'y' && state === 'question') {
    event.preventDefault();
    answerYes();
  } else if (key === 'n' && state === 'question') {
    event.preventDefault();
    answerNo();
  } else if (event.key === 'Enter' && !(event.target as HTMLElement).closest('button, a')) {
    event.preventDefault();
    if (state === 'start') runIt();
    else if (state === 'question') return; // At [y/N] the real program takes Enter as no; do nothing.
    else if (state === 'running') finishSteps();
    else if (state === 'result' || state === 'findings') {
      if (state === 'findings' && shownFindings >= run.findings.length) showEnd();
      else showFinding();
    } else if (state === 'saidNo') reset(true);
  }
});

// Enter on the page with nothing focused starts the run right away, without taking focus on load.
document.addEventListener('keydown', (event) => {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
  if (event.key === 'Enter' && state === 'start' && document.activeElement === document.body) {
    event.preventDefault();
    runIt();
  }
});

reset(false);
