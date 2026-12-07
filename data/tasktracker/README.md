<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/logo-wordmark-dark.svg" />
  <img src="docs/brand/logo-wordmark-light.svg" height="64" alt="TaskTracker" />
</picture>

<br />

### A local-first task board with a timeline and calendar

[![Local-first](https://img.shields.io/badge/local--first-one_SQLite_file-0f80cc?logo=sqlite&logoColor=white)](#-features)
[![Node](https://img.shields.io/badge/node-%E2%89%A522.13-3c873a?logo=node.js&logoColor=white)](https://nodejs.org)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](LICENSE)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-ff69b4.svg)](CONTRIBUTING.md)

<br />

<img src="docs/screenshots/home.png" alt="Task Tracker home with projects and upcoming deadlines" width="100%" />

</div>

<br />

## Quick start

```bash
git clone https://github.com/Parv17k/tasktracker.git
cd tasktracker
npm install      # installs dependencies and builds the UI
npm start        # → http://localhost:1717
```

That's it. No database to install and no config files. SQLite is built into Node 22.13+, so there's nothing native to compile either.

## 🎯 Features

### 🗂️ Every project at a glance

<img src="docs/screenshots/home.png" alt="Task Tracker home page with every project, its priority, tags and status at a glance" width="100%" />

- **Totals and status breakdown** for each project, with a progress ring, overdue and due-this-week counts
- **Priority and tags on projects**: mark what matters most, and filter the home page by tag (`work`, `personal`, `Q4`…)
- **Coming up**: everything due in the next 7 days across *all* projects; click a card to open that task
- **Drag projects to reorder them**, or **sort by priority** (urgent first); create, edit, archive or delete them. New projects start with four columns, or copy another project's

### 🗓️ Timeline: plan across time, drag to reschedule

<img src="docs/screenshots/timeline.png" alt="A project's timeline: bars from start date to deadline, diamonds for deadlines, today marked, overdue items in red" width="100%" />

Switch any board to **Timeline**. It's a Gantt chart without the clutter:

- **A bar from start to deadline**, or a ◆ when a task only has a deadline, grouped by column and coloured to match it
- **Drag to reschedule**: move a bar, drag its ends to change dates, or pull a ◆ out into a bar. Arrow keys work too, and times of day are kept
- **Today is always in view**; overdue items are red with "Overdue 2d"; finished ones fade
- **Weeks** or **Months** zoom, and the board's search, tag and deadline filters apply

<img src="docs/screenshots/home-timeline.png" alt="The home-page timeline: one row per project with a diamond for every deadline, one project expanded to its tasks" width="100%" />

On the home page, switch **Projects** to **Timeline** to see every project at once: one row each, with a ◆ for every deadline, so busy weeks stand out. Expand a project to see and reschedule its tasks right there.

### 📅 Calendar: block your time, then plan into what's free

<img src="docs/screenshots/calendar-plan.png" alt="The week view with working hours, a repeating standup, a client meeting and a day off, and a suggested plan shown as dashed sessions waiting to be booked" width="100%" />

Open **Calendar** from the home page (every project) or a board's **Board · Timeline · Calendar** switch (that project's tasks). Day, week and month views.

- **Working hours** for each day, with breaks (presets like *Mon–Fri 9–6, lunch 1–2*). Time outside them is shaded, and plans only use them.
- **Block time**: drag across empty time for a meeting or appointment, double-click the all-day row for time off. Drag a block to move it, pull its bottom edge to resize it. Blocks can repeat (every weekday, every week…) until a date; change or delete just one event, or the whole series.
- **Book time for a task**: drag it from **To plan** onto the calendar. It books what's left of its estimate (estimate − tracked − already booked), up to one session.
- **See what fits**: every day shows its free time; when more estimated work is due by a day than you have free time before it, the day says how much it's over.
- ✨ **Plan my week**: fits what's left of your tasks into free working time, most important first (priority, then deadline), never before a start date or after a deadline, in sessions of at most 2 hours (adjustable). The plan shows dashed; click a session to leave it out, then **Book**. It also says what didn't fit and which tasks need an estimate.
- **Reminders** a few minutes before meetings and task time (on by default, 5–30 min).

Your calendar lives in the same local database as your tasks. It doesn't sync with Google or Apple calendars.

### 📋 A board that adapts to you

<img src="docs/screenshots/board-paper.png" alt="A project board in the Paper theme with tags, priorities, deadlines and subtask progress" width="100%" />

<table>
<tr>
<td width="50%" valign="top">

#### Columns your way
- Default columns: **Open → In Progress → Follow-up → Done**
- Add, rename and recolour columns, **drag them by the header to reorder**, and choose which one means "done"
- **Removing a column that still has tasks asks first**: move them elsewhere, or hide the column for later
- Smooth drag & drop with clear grab handles

</td>
<td width="50%" valign="top">

#### Rich, frictionless cards
- Title, description, **subtasks** with a progress bar (drag to reorder), and a **Markdown note** with Mermaid diagrams
- **Priority** from Low to Urgent, colour **tags** (click one to filter the board), and an optional **estimate** (XS–XL or exact)
- **Archive** with one click (with Undo); restore or delete from the archive
- **Move to another project** from the panel's ⋯ menu; it keeps its status where the column names match
- **Search** finds text in any field, including tags

</td>
</tr>
<tr>
<td valign="top">

#### ⏰ Deadlines that speak human
- Pick a date with an optional time, or a preset: *Today*, *Tomorrow*, *In 2 days*, *Next week*
- Cards read **Due today**, **Due in 3h**, **Due next week** or **Overdue by 2d**, updated live
- An optional **start date** turns a task into a span on the timeline
- **Repeating tasks**: every day, weekday, week, 2 weeks, month or year. Finish one and the next appears with its dates moved on, never already overdue
- **Due this week** and **Overdue** filters, and a start/pause **time tracker** on every task

</td>
<td valign="top">

#### ⌨️ Keyboard-friendly quick add
Press <kbd>N</kbd> and type naturally:

```
Send invoice to Acme @fri !high #finance ~2h
```

- `@today` `@tomorrow` `@mon`…`@sun` `@nextweek` `@3d` `@2w` `@2026-12-01` set the deadline
- `!low` `!med` `!high` `!urgent` set the priority, `#finance` adds a tag, `~2h` or `~M` sets the estimate
- <kbd>/</kbd> to search, <kbd>Esc</kbd> to close

</td>
</tr>
</table>

<div align="center">
<img src="docs/screenshots/task-detail.png" alt="Task detail panel with status, priority, deadline, start date, time spent, tags and subtasks" width="100%" />
<br /><sub>Every field autosaves. Status, priority, deadline, start date, estimate, timer, tags, subtasks and note live in one calm panel.</sub>
</div>

### ⏱️ Estimates and cost, only where you want them

- **Size a task in one tap:** XS (30m) · S (1h) · M (4h) · L (1d) · XL (3d), or type an exact amount like `90m` or `2.5h`.
- **See it against reality:** the panel shows *"3h 10m tracked of ~4h"*, and the card's chip turns amber when you go over.
- **Totals where they help:** column headers show *~9h* of estimated work, project cards show *~32h left*.
- **Cost, if you bill by the hour:** give a project an hourly rate and currency, and estimates and tracked time turn into *~$320 est., $253 so far*. No rate, no money on screen.
- Tasks without an estimate look exactly as before.

### 📝 Notes in Markdown, with diagrams

- Notes are **formatted by default**: headings, lists, tables, code, links. **Click to write**, Esc to finish; it autosaves.
- **Checklists you can tick** right in the formatted note (`- [ ] item`).
- **Mermaid diagrams:** a ` ```mermaid ` block becomes a flowchart, sequence or Gantt diagram, themed to match.
- **Expand** for a roomy side-by-side writer: Markdown on the left, the result on the right.

### 🏷️ Tags that stay tidy
- Shared by tasks and projects, with suggestions as you type and a stable colour per tag
- Names ignore case, so `Design` and `design` are one tag; unused tags disappear on their own
- **Manage tags** to rename, recolour or delete one everywhere at once

### 📲 Install it, and get reminders

Task Tracker is a **Progressive Web App**: click **Install** in the top bar (Chrome, Edge, or Safari's *Add to Dock*) and it gets its own window and Dock/taskbar icon. Turn on reminders from the 🔔 bell:

| Reminder | When | Adjustable |
| --- | --- | --- |
| The day before | at your morning time (default 9:00) | on/off, time |
| The morning it's due | at your morning time | on/off |
| Before a due time | for tasks with a time, e.g. 1 hour before | on/off, 15 min to 1 day |
| When it becomes overdue | at the due time, or the next morning for all-day tasks | on/off |
| Before a calendar block | before meetings and booked task time | on/off, 5 to 30 min |

- **Works with the app closed**: the local server sends reminders through the browser's push service, signed with keys generated on your machine. No account needed.
- **Calm by design**: each reminder fires once, done tasks never remind you, and a burst (say, after your laptop wakes) arrives as one summary.
- **Click a notification** to jump straight to that task.

> Reminders while the app is closed need the Task Tracker server running and an internet connection for the browser's push service. Open windows also receive them over the local live-update stream.

## 🎨 Themes

Thirty-one themes designed for focus. Switch instantly from the brush icon; your choice applies everywhere and is remembered.

| | | |
|:-:|:-:|:-:|
| <img src="docs/screenshots/board-old-money.png" alt="Old Money theme" /><br/>**Old Money** · hunter green & brass | <img src="docs/screenshots/board-midnight.png" alt="Midnight Ink theme" /><br/>**Midnight Ink** · deep navy | <img src="docs/screenshots/board-terminal.png" alt="Terminal theme" /><br/>**Terminal** · neon green on black |
| <img src="docs/screenshots/board-rose-pine.png" alt="Rosé Pine theme" /><br/>**Rosé Pine** · soft rose on midnight | <img src="docs/screenshots/board-sakura.png" alt="Sakura theme" /><br/>**Sakura** · soft blush | <img src="docs/screenshots/board-dracula.png" alt="Dracula theme" /><br/>**Dracula** · purple after dark |
| <img src="docs/screenshots/board-solarized.png" alt="Solarized theme" /><br/>**Solarized** · precise and warm | <img src="docs/screenshots/board-gruvbox.png" alt="Gruvbox theme" /><br/>**Gruvbox** · retro and earthy | <img src="docs/screenshots/board-bubblegum.png" alt="Bubblegum theme" /><br/>**Bubblegum** · playful pink |
| <img src="docs/screenshots/board-grayscale.png" alt="Grayscale theme" /><br/>**Grayscale** · no colour, no glare | <img src="docs/screenshots/board-navy-gold.png" alt="Navy & Gold theme" /><br/>**Navy & Gold** · golden highlights | <img src="docs/screenshots/board-neon-orange.png" alt="Neon Orange theme" /><br/>**Neon Orange** · glowing amber |

Also included: **Catppuccin Latte** and **Mocha** · **Tokyo Night** · **Everforest** and **Everforest Light** · **Nord** · **Kanagawa** · **Paper** · **New York** · **Nordic Frost** · **Sage Garden** · **Espresso Library** · **Graphite** · **Grayscale Dark** · **Crimson** · **Ivy** · **Cardinal** · **Sunset Orange** · **Harbor Gold**

## 🏗️ How it works

```mermaid
flowchart LR
    UI[React: board, timeline, calendar] <-->|REST and SSE| API[Fastify]
    API --> STORE[server/db.js]
    STORE --> DB[(SQLite)]
    API --> PUSH[Web Push reminders]
    PUSH --> SW[Browser service worker]
```

The REST API uses the shared SQLite data layer for task, project and calendar operations. Server-Sent Events refresh open tabs after writes and deliver reminder events.

<details>
<summary><b>🔔 Reminders: from a deadline to your screen</b></summary>

```mermaid
sequenceDiagram
    autonumber
    participant REM as ⏰ Reminder engine
    participant DB as 🗄️ SQLite
    participant PUSH as ☁️ Browser push service
    participant SW as 🔔 Service worker
    actor You

    loop every minute
        REM->>DB: open tasks with deadlines
    end
    REM->>REM: due and not yet sent?
    REM->>DB: log it (each reminder fires once)
    REM->>PUSH: Web Push, signed with local VAPID keys
    PUSH->>SW: deliver, even if the app is closed
    SW->>You: "Due in 30 min · Send proposal"
    You->>SW: click
    SW-->>You: opens that task
```

</details>

| Layer | Tech |
| --- | --- |
| Frontend | React 19 · Vite · Tailwind CSS v4 · Radix UI · dnd-kit · Zustand · Sonner |
| Backend | Node.js · Fastify · `node:sqlite` · `web-push` |
| App | Web App Manifest · Service Worker · Push & Notifications |

<details>
<summary><b>Configuration</b></summary>

| Env var | Default | |
| --- | --- | --- |
| `PORT` | `1717` | Web server port |
| `HOST` | `127.0.0.1` | Bound to localhost only by default |
| `TASKTRACKER_DB` | `~/.tasktracker/tasktracker.db` | SQLite database file |

</details>

<details>
<summary><b>REST API</b></summary>

| Method | Endpoint | |
| --- | --- | --- |
| `GET` | `/api/home` | Every project with stats, tasks due soon, and all tags |
| `GET` / `POST` | `/api/projects` | List or create projects |
| `GET` | `/api/projects/:id/board` | A project's columns and active tasks, with subtasks and tags |
| `PATCH` / `DELETE` | `/api/projects/:id` | Edit (incl. priority and tags), archive or delete a project |
| `POST` | `/api/projects/:id/move` | `{ index }` to reorder |
| `GET` | `/api/timeline` | Active projects with their dated tasks, for the home-page timeline |
| `GET` | `/api/tasks?project=&q=&tag=&column=&overdue=&dueWithinDays=&archived=` | Search and filter |
| `POST` | `/api/tasks` | Create |
| `PATCH` | `/api/tasks/:id` | Update fields (incl. `startAt`, `dueAt`, `tags`), archive or restore |
| `POST` | `/api/tasks/:id/move` | `{ columnId, index }` |
| `POST` | `/api/tasks/:id/complete` | Move to the done column |
| `POST` | `/api/tasks/:id/timer/start` · `/stop` | Time tracking |
| `POST` | `/api/tasks/:id/subtasks` | Add a subtask |
| `PATCH` / `DELETE` | `/api/subtasks/:id` | Update or delete a subtask |
| `POST` / `PATCH` / `DELETE` | `/api/columns[/:id]` | Manage columns (`POST { projectId, … }`, `DELETE ?moveTo=<id>`) |
| `GET` | `/api/tags` | Every tag with its colour and usage counts |
| `PATCH` / `DELETE` | `/api/tags/:id` | Rename or recolour a tag everywhere, or delete it |
| `GET` / `PATCH` | `/api/settings/reminders` | Reminder preferences |
| `GET` | `/api/push/key` | Public VAPID key for subscribing |
| `POST` | `/api/push/subscribe` · `/unsubscribe` | Register or remove a browser for push |
| `POST` | `/api/push/test` | Send a test notification |
| `GET` | `/api/calendar?from=&to=` | Working hours, tasks and calendar blocks in a date range |
| `POST` | `/api/calendar/suggest` | Suggest task sessions based on free working time |
| `POST` | `/api/blocks/batch` | Book the selected calendar sessions |
| `GET` | `/api/events` | Server-Sent Events stream (`change`, `reminder`) |

</details>

## 🧭 Roadmap

Task Tracker is young and moving fast. Here's where it's heading, and **every item is open for contributors**. Comment on an issue (or open one) to claim it.

### ✅ Recently shipped
- 📅 **Calendar**: working hours, meetings, time off and booked task time, with *Plan my week* for fitting tasks into free time
- 🔁 **Repeating tasks**: daily to yearly, with the next one added when you finish
- 📦 **Move tasks between projects**, from the task panel
- ↕️ **Sort the home page by priority** and drag-to-reorder subtasks
- 🎨 **Seven new themes**: Catppuccin Latte & Mocha, Tokyo Night, Everforest (dark & light), Nord and Kanagawa
- ⏱️ **Estimates and cost**: XS–XL sizes or exact amounts, over-estimate hints, per-project hourly rate
- 📝 **Markdown notes** with tickable checklists and Mermaid diagrams
- 🗓️ **Timeline (Gantt)** per project and across projects, with drag to reschedule and optional start dates
- 🏷️ **Tags** on tasks and projects, and **project priority**
- 🗂️ Multiple projects with a home page, drag-to-reorder projects and columns
- 📲 Installable app with deadline reminders that work while it's closed
- 🎨 Thirty-one themes

### 📋 Planning and productivity

| Idea | Status |
| --- | --- |
| 🎯 **Goals**: link tasks to longer-term goals and track progress toward them | 📋 Planned |
| 🔗 **Task dependencies**: "blocked by #12", drawn as links on the timeline | 🧪 Exploring |
| 🔁 **Custom repeats**: "every 3 days", "every Mon and Thu", or ending after N times | 🙋 Help wanted |
| 💾 **Saved filters**: a tag + deadline + search combination one click away | 🙋 Help wanted |
| 🍅 **Focus mode**: one task, a Pomodoro timer, everything else hidden | 🙋 Help wanted |
| 📄 **Task templates** for repeatable checklists | 🙋 Help wanted |

### 🔄 Data and platforms

| Idea | Status |
| --- | --- |
| 📥 **Import** from Trello, Todoist and GitHub Issues | 🙋 Help wanted |
| 📤 **Export** a board as Markdown or JSON, and one-click backups | 🙋 Help wanted |
| 📱 **Phone access** on your local network with HTTPS, so phones can install the app | 🧪 Exploring |
| 🔄 **Optional sync** between your own devices, still with no cloud account | 🧪 Exploring |
| ⌨️ **Command palette** (<kbd>⌘K</kbd>) and a keyboard shortcuts sheet (<kbd>?</kbd>) | 🙋 Help wanted |
| 🌍 **Translations** and an accessibility audit | 🙋 Help wanted |

<sub>🧪 Exploring: open design question · 📋 Planned: agreed direction · 🙋 Help wanted: ready to pick up</sub>

## 🛠️ Development

```bash
npm run dev     # API on :1717 + Vite with hot reload on :5173
npm test        # data layer, calendar, reminders, tags, timeline and repeat tests (node:test)
npm run build   # production build of the UI
```

## 🤝 Contributing

**Contributions of every size are welcome**, from fixing a typo to adding a theme or improving the calendar. If this is your first open-source contribution, even better: we'd love to help you land it.

1. Read the **[Contributing Guide](CONTRIBUTING.md)**. It takes about 3 minutes.
2. Pick something from the [roadmap](#-roadmap), look for issues labelled [`good first issue`](https://github.com/Parv17k/tasktracker/labels/good%20first%20issue), or browse the [ideas list](CONTRIBUTING.md#-ideas-to-get-you-started).
3. Fork, branch, code, and open a pull request.

Not sure where to start? [Open an issue](https://github.com/Parv17k/tasktracker/issues/new/choose) and say hi. 👋

Please be kind, be patient, and assume good intent.

## ⭐ Support

If Task Tracker helps you stay focused, consider **starring the repo**. It helps others find it.

## License

[MIT](LICENSE) © Parv Khatri
