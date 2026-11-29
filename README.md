# JARVIS 2

A personal execution layer for this Windows laptop: a command palette, a voice, a durable task
engine with approvals, automations, Google Calendar/Gmail/Drive, a memory that learns how you
work, and a bridge that lets Claude run real operations here. Reasoning happens in the cloud;
no model is loaded locally.

## Start, stop, control

| Action | How |
|---|---|
| Start | `JARVIS.exe`, or the Desktop shortcut. Run **`Register JARVIS.cmd` once** to add it to Installed apps, the Start menu and Win+R. |
| Command palette | `Ctrl+Shift+Space` |
| Talk (push to talk) | `Ctrl+Shift+J`, or the microphone button |
| Hands-free | Clap twice (Settings → Voice → Hands-free trigger: Off / Two claps / "Hey Jarvis") |
| Master switch | `Ctrl+Alt+Shift+J`, tray icon, the switch at the top right, or `jarvis off` / `jarvis on` |
| Quit completely | Tray icon → Quit JARVIS, or `jarvis quit` |
| Check for stray processes | `jarvis doctor` |

**OFF means off.** Tasks stop and are kept as *paused*, automations stop, the microphone closes,
activity observation stops, the agent bridge returns 503, and no network request can be made.
The state is written to disk first, so a crash or reboot comes back the way you left it. Nothing
resumes on its own.

## What you can ask

Typing is matched locally and instantly. Anything else goes to the cloud model, which can use
every tool, write and run its own scripts, press keys, and read web pages.

| You say or type | What happens |
|---|---|
| `chrome`, `find pdfs in downloads from this week`, `organize downloads` | instant, no AI |
| `what's on my calendar tomorrow?`, `draft a reply to the last email from …` | Google tools |
| `count the files of each type in Downloads` | the AI writes a script, shows it to you, runs it on approval |
| `why is my laptop slow?` | collects diagnostics, then explains them |
| `call me sir`, `remember my physics exam is on 3 December` | saved to memory and used from then on |

## Learning (Memory page)

- **Conversation** — follow-up questions keep the context of the last few exchanges.
- **Facts and preferences** — extracted after each exchange; you can add, review and delete them.
- **How you work** — which app and window is in front and for how long. Titles only: no screen
  contents, no keystrokes, nothing from private/incognito or sign-in windows. Kept 45 days, local.
- **Choices** — the suggestion you pick for a phrase ranks first next time.
- **Skills** — a solved multi-step task can be saved as a reusable workflow.

## Safety

| Tier | Examples | Default |
|---|---|---|
| Read | search, read, diagnostics | runs |
| Reversible | open an app, create a file, calendar event, email draft | runs |
| Consequential | run a script or command, send email, overwrite, batch move, type keys, upload | asks, showing exactly what will happen |
| Destructive | delete (to Recycle Bin), kill a process, delete an event | always asks |

An outside agent (Claude over MCP) must also ask before reading your mail, calendar or Drive.
Agents cannot approve, change settings, or switch JARVIS on. JARVIS cannot modify its own program
folder or data. Every script that ever ran is kept in `data\scripts`.

## Connect Claude

```
claude mcp add --scope user jarvis -- "D:\JARVIS\.venv\Scripts\python.exe" -m jarvis mcp
```

## Where things are

```
D:\JARVIS\JARVIS.exe        launcher            D:\JARVIS\data\      settings, database, workflows, logs
D:\JARVIS\jarvis\           the program         D:\JARVIS\ui\        the interface
D:\JARVIS\original-backup\  your first JARVIS   D:\JARVIS\tests\     92 automated tests + live checks
```

Data lives next to the code on purpose: apps packaged for the Microsoft Store (including the
Claude desktop app) get their AppData writes redirected to a private copy, which would give
JARVIS two different memories depending on who launched it.

```
.venv\Scripts\python -m pytest tests -q            # automated tests
.venv\Scripts\python tests\profile_resources.py    # live CPU / memory
.venv\Scripts\python tests\check_voice.py          # silent check of speech, transcription, wake word
.venv\Scripts\python tests\check_brain.py          # live memory + conversation check (uses the cloud model)
```
