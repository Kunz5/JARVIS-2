# JARVIS 2

A personal execution layer for this Windows laptop: a command palette, a voice, a durable task
engine with approvals, automations, Google Calendar/Gmail/Drive, a memory that learns how you
work, and a bridge that lets external agents run real operations here. Reasoning happens in the cloud;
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

An external agent connecting over MCP must also ask before reading your mail, calendar or Drive.
Agents cannot approve, change settings, or switch JARVIS on. JARVIS cannot modify its own program
folder or data. Every script that ever ran is kept in `data\scripts`.

## What JARVIS 2 changed

JARVIS 1 was a command-line agent: you opened a terminal, typed a sentence, and
it resolved that sentence into a Google Calendar, Gmail or Drive call. It worked,
but it only existed while that terminal was open, and it needed a real GPU to
think.

JARVIS 2 is not a larger version of that. It is a different kind of program.

| | JARVIS 1 | JARVIS 2 |
|---|---|---|
| **How you reach it** | a terminal you have to open first | always resident: `Ctrl+Shift+Space` palette, push-to-talk voice, hands-free on a double clap, tray icon, `Win+R` |
| **Where it thinks** | a local model on the GPU — unusable on CPU | hosted providers in rotation, so it runs on a laptop with no GPU at all |
| **If a provider fails** | the request fails | capacity-aware routing picks a provider with headroom, splits the request smaller, and waits and resumes rather than losing the task; retired models are detected and replaced |
| **A long task** | lives and dies with the process | a durable engine — state is written to disk *before* it acts, so a crash or a reboot comes back exactly as you left it, with tasks kept as *paused* |
| **Permissions** | three levels, keyed on the tool name | four tiers — read, reversible, consequential, destructive — showing exactly what will happen before it happens |
| **Does it do things on its own** | no | automations and triggers, including an always-on-top reminder card with snooze, actions that run at a set time, and a camera snapshot |
| **Memory** | nearest-neighbour recall over a vector store | facts and preferences you can review and delete, which app you work in and for how long (titles only, 45 days, local), the suggestion you pick ranked first next time, and solved multi-step tasks saved as reusable workflows |
| **Away from the laptop** | nothing | a private Telegram bot as a phone bridge — ask from your phone, have files sent to it |
| **Off** | close the terminal | **OFF means off.** Tasks stop, automations stop, the microphone closes, and no network request can be made. Nothing resumes on its own |
| **Tests** | 69 | 92, plus live checks for voice, resources and memory |

The honest summary: version 1 proved that a sentence could become a calendar
event without a cloud subscription. Version 2 is the part that was actually
hard — making it always there, making it survive being interrupted, and making
it safe enough to leave running.

## Where things are

```
D:\JARVIS\JARVIS.exe        launcher            D:\JARVIS\data\      settings, database, workflows, logs
D:\JARVIS\jarvis\           the program         D:\JARVIS\ui\        the interface
D:\JARVIS\original-backup\  your first JARVIS   D:\JARVIS\tests\     92 automated tests + live checks
```

Data lives next to the code on purpose: apps packaged for the Microsoft Store get their AppData writes redirected to a private copy, which would give
JARVIS two different memories depending on who launched it.

```
.venv\Scripts\python -m pytest tests -q            # automated tests
.venv\Scripts\python tests\profile_resources.py    # live CPU / memory
.venv\Scripts\python tests\check_voice.py          # silent check of speech, transcription, wake word
.venv\Scripts\python tests\check_brain.py          # live memory + conversation check (uses the cloud model)
```

---

JARVIS 1 — the original command-line version, its architecture write-up and its
test suite — is still here: **[github.com/Kunz5/jarvis](https://github.com/Kunz5/jarvis)**
