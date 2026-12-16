# The dashboard's style guide

The dashboard is where a developer manages many tasks and sessions at once. It answers three questions, in this
order:

1. **What needs me now?** One thing in front, the rest queued behind it.
2. **What is moving, and where?** Every open task, and the step it is at.
3. **What got done?** Today's finished work, so progress is visible.

Every choice below serves those three questions. When a page or component doesn't help answer one of them, it
goes on a secondary page or not at all.

`src/cfl/static/dashboard.css` implements this guide and `dashboard.py` builds every page from it;
`docs/design/board.html` is the board's mockup, with sample data, to open in a browser from the repo root.

## The idea: a factory floor, read from across the room

The factory's pipeline is literally a production line. Each step is a station (explore, plan, develop, review,
checks, pr, ready) and each task moves along it. The dashboard borrows the language of a factory's **andon
board**, the lit panel that tells everyone on the floor which station is moving, which is stopped and which needs
a person:

- **Green** means it is moving. A step is running; leave it alone.
- **Amber** means it stopped for you. A decision, a plan to approve, a PR to merge.
- **Red** means it stopped on a fault. Something failed; retry it or look.
- **Slate** means it is waiting its turn. Queued, waiting for a slot, or paused.
- **Ink** means it is done. Finished is quiet and solid; it no longer asks for attention.

The board is calm by default. Colour is used only where something needs attention or is moving, so it can be
read from across the room in under three seconds.

## Principles

- **One thing in front.** The single oldest or most blocking item is in front, raised, with its action on it.
  Everything else waits in a short list. This matters most when attention is scarce: you shouldn't have to
  choose where to start.
- **Colour is a signal, never decoration.** No gradients, no tinted cards, no colour for brand. If something is
  coloured, it is in a state that matters.
- **Shape and colour both carry state.** Running is a circle, needs-you a diamond, failed a square, waiting a
  ring, done a solid dot. Someone who can't tell amber from green can still read the board.
- **Say it in a sentence.** The top of the board says what's going on in plain words ("4 things need you. 2
  tasks are working."), not a row of big numbers.
- **Code names in code type.** Task names, ids, repos, branches, steps and paths are set in monospace, because
  they are things you would type. Everything else is in the system's sans.
- **Finished work stays visible.** Today's finished tasks have their own list, with what they produced (the
  merged PR) and what they cost. Clearing your plate should feel like something.
- **Quiet chrome.** Hairlines, not boxes in boxes. Regions get one radius; only the thing in front gets a
  larger one and a shadow.

## Colour

Two themes, both from the same roles. Light is the floor by day; dark is the floor at night. The neutral is a
cool green-grey (concrete), not blue-grey or warm cream, so the signal colours stand out against it.

| Role | Light | Dark | Use |
|---|---|---|---|
| `--floor` | `#e6eae5` | `#111614` | the page behind everything |
| `--panel` | `#f5f6f2` | `#181e1b` | regions: the line, the queue, finished today |
| `--raised` | `#ffffff` | `#202825` | the one thing in front; form fields |
| `--ink` | `#17201c` | `#e3e9e4` | text, done marks, the passed track, the main button |
| `--ink-2` | `#45514b` | `#a8b3ad` | secondary text: titles under names |
| `--ink-3` | `#5f6b64` | `#7b8780` | quiet text: ages, hints, column heads |
| `--rule` | `#d2d8d1` | `#29322e` | hairlines between rows; the track ahead |
| `--run` | `#1e9e57` | `#3dd68c` | moving |
| `--you` | `#e9a400` | `#ffc23d` | stopped for you |
| `--fail` | `#d2432f` | `#ff6b55` | stopped on a fault |
| `--wait` | `#6b7a90` | `#8a9bb5` | waiting its turn |

Each signal has an `-ink` variant for text (it meets 4.5:1 on `--panel`) and a `-wash` for a soft halo. Use the
plain signal colour only for lamps, edges and the button that acts on it; never for body text.

Links are ink with a quiet underline, not a brand colour. Focus is a 2px blue outline (`--focus`), the only blue
on the page, so keyboard focus is never mistaken for a state.

## Type

The CSP allows no web fonts, and the dashboard runs offline, so the type is the system's own faces:

- **Sans** (`--sans`): SF Pro on macOS, Segoe UI on Windows, Roboto elsewhere. For all prose and controls.
- **Mono** (`--mono`): SF Mono, Cascadia Mono, JetBrains Mono or Menlo. Only for names of things in code.

The scale is small and stepped: 11, 12, 13, 14 (body), 15, 17, 20, 28px. Weights are 400 and 600, with 500 for
task names and buttons. Numbers are tabular everywhere, so ages and costs line up. Headings are sentence case. No
all-caps labels, no letter-spaced eyebrows.

## Space and shape

- Spacing steps: 4, 8, 12, 16, 24, 32, 48px (`--s1`…`--s7`). Regions are 24px apart; rows have 12px of padding.
- Radius has meaning: 4px for tags and chips, 6px for buttons and fields, 10px for regions, 14px for the one
  thing in front. Lamps are their own shapes.
- Only the thing in front has a shadow (`--lift`). Everything else lies flat on the floor.

## Components

### Lamps

The single vocabulary for state, used on every page: in the line, the queue, task headers and the bar.

| Lamp | Shape | Means |
|---|---|---|
| `lamp-run` | green circle, slow glow | a step is running |
| `lamp-you` | amber diamond | it waits for you |
| `lamp-fail` | red square | it failed, or a step was lost |
| `lamp-wait` | slate ring | queued, or next to start |
| `lamp-paused` | slate bars | paused (by you or the factory) |
| `lamp-done` | solid ink dot | finished |
| `lamp-off` | dashed ring | a station not reached yet |

The running glow is the only motion on the board; it stops for `prefers-reduced-motion`. A lamp that carries
meaning on its own gets an `aria-label`.

### The line

One lane per open task; one column per station. The track runs through the stations: solid ink for what's
passed, a hairline for what's ahead. The station it is at is lit, with a short note under it: the time it has
run (`4m`), what it needs (`approve`, `merge #4`) or what went wrong (`failed`). Stations not in the task's
pipeline have no track.

Lanes are grouped in the order you act on them: **Waiting for you**, **Working**, **Stopped**, **Starting**,
**Paused**. A lane that waits for you or failed carries a 3px edge in its colour. The name is a link to the task.
Filters above the line narrow it by group and by project.

### The thing in front ("Next for you")

The oldest open decision, or a failed task when nothing else waits. It says what kind of thing it is and how
long it has waited, then states the action as the heading ("Approve the plan"), the task's name under it, and
two lines on what it is about. It has one amber button (the main action), at most one plain button, and a quiet
"Ask it something".

### The queue ("Then")

The rest of what needs you, oldest first. Each row: a lamp, the action as a verb phrase ("Merge PR #4 on
GitHub"), the task and why underneath, and the age on the right. The whole row is a link.

### Finished today

What finished since midnight: name, what it produced, cost. The header has the day's total cost. Older finished
work is on History.

### The bar

The brand (a lamp and `cfl`), the places (Board, History, Pull requests, Claims, Costs) with an amber count on
Board when something needs you, and on the right the factory's own state: its lamp, slots in use, the next tick,
Tick now, and the theme switch.

### Buttons

| Class | Looks | For |
|---|---|---|
| `btn-you` | amber fill | the action that clears something waiting for you |
| `btn-go` | ink fill | the main action on a form that isn't waiting for you (Tell, Resume) |
| `btn` | outline | a second action |
| `btn-quiet` | text only | a minor action (Ask it something, Tick now) |
| `btn-stop` | red text and outline | Stop, and nothing else |

A page has at most one filled button in view. A button says what happens: "Approve the plan", not "Submit".

### Tags

A small outlined monospace label for an id, repo, branch or model: `t-22752f`, `splitbill-try`.

### Logs

Always the dark of a terminal, in both themes, in mono at 12px, scrolling inside a fixed height.

## Words

- Speak to the developer as "you", and about the factory's work in the active voice: "It stopped where you asked."
- Sentence case everywhere. No exclamation marks, no emoji in the interface.
- Actions are verbs that say what happens, and keep their name through the flow: "Retry" leads to "Retried".
- Times are short and relative (`9m`, `1h 4m`). A cost is always marked notional where it is summed.
- An empty region tells you what will appear there: "Nothing needs you. New decisions show up here."
- Errors say what happened and what to do, in the interface's voice. They don't apologise.

## What we don't do

- Gradients, glass, glowing borders, or colour as brand.
- Emoji as icons. Lamps and words carry the meaning.
- A dozen equal cards. The board has one thing in front and regions behind it.
- Big-number tiles. A sentence says the same thing and reads faster.
- Motion other than the running glow, and things that move when you didn't touch them.
