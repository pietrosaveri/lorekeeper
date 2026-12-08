# Company Memory for Claude: Decisions, Design and Build Plan

Dec 8, 2026 · @Pietro

## Goal

Build a shared company memory that Claude can explore the way it explores a codebase in VS Code, so it answers company questions from current documents and can also explain how the company changed over time.

- Anyone on the team drags a file into an upload page; nothing else is typed by hand.
- Claude connects from Claude Code, the desktop app, the web and the phone through one MCP server.
- Claude reads documents, slides and images with no loss of accuracy compared with uploading them in a Claude chat.
- Old and new versions are kept, and Claude knows which is current.

## Core principle: no loss of accuracy

Claude must see a document the way it does when a file is uploaded in a Claude chat, and explore the folder the way it does in VS Code. A chat upload gives Claude the extracted text and an image of each page, so charts, tables and layout are read directly. Claude Code explores with grep, glob and read, not with a vector index.

This system copies both behaviours:

- **The original file is never replaced.** It is kept as the source of truth.
- **Converted text is a search aid.** It lets grep find the right file. A parsing error there costs search quality, not correctness.
- **Claude views the real pages.** The server returns PDF pages, slides and images as images, so figures, tables and charts are read from the page itself.
- **Verify before answering.** The server instructions tell Claude that parsed text can contain errors, so any figure, table or contract term is checked on the page image and cited with file and page.
- **Agentic search, not single-shot retrieval.** Claude searches, opens files, follows references and searches again, so a weak first result does not end the answer.

## Decisions taken

| Topic | Decision | Reason |
| --- | --- | --- |
| Storage | A git repository of files, with originals kept | Plain files are readable by Claude and by people; git gives history and rollback |
| Retrieval | Agentic search (ls, grep, find, read) inside a sandbox | Same method as Claude Code; never stale; no index to maintain |
| Connection | One remote MCP server over HTTPS | Works from Claude Code, desktop, web and phone, and for coworkers |
| Terminal access | A sandboxed `run` tool with an allowlist of read commands | Gives Claude freedom to explore without exposing the server |
| Writing | Separate controlled tools (write, edit, upload) that commit to git | Keeps structure and sequence numbers consistent |
| Documents | Original kept; text and page images generated at upload | Mirrors what a Claude chat upload provides |
| Converter | Docling for PDFs and Office files, tested on real documents first | Strong layout and table handling; accuracy is protected by the page images |
| Title | The filename | Nothing to detect or type |
| Summary | 2-3 lines written at upload by Claude Code with a small model (Haiku), on the uploader's own Claude login | Helps search and browsing |
| Time | An incrementing sequence number (`seq`) plus the upload date | Files are uploaded in the order things happen |
| Same filename again | A new version; the old one becomes superseded and moves to the archive | Needs no judgment |
| First big upload | Files sorted oldest to newest by the user; `seq` assigned in that order | Dates are unreliable for old material |
| Access | Accounts with login and a personal token per person | Audit trail and individual revocation |
| Network limits | No IP or VPN restriction | The company assets can be public; login is still required |

## Architecture

Claude reaches the folder through the MCP server, and uploads reach it through the ingest.

&#91;embedded content: architecture · 5 components\]

Claude never touches the folder directly: reads run inside the sandbox, and writes go through controlled tools that commit to git.

## Folder structure and file format

Each uploaded file produces three things: the untouched original, a markdown file with text and metadata, and cached page images.

```
company-memory/
├── INSTRUCTIONS.md      # rules Claude follows (also sent by the server)
├── CURRENT_STATE.md     # how the company is today
├── TIMELINE.md          # dated log of changes, by seq
├── knowledge/           # converted markdown, one per upload
├── raw/                 # original files, untouched
├── pages/               # rendered page images (PDF, slides)
├── archive/             # superseded versions
└── inbox/               # files waiting to be processed
```

Frontmatter of each markdown file:

```yaml
title: Pricing sheet 2024      # taken from the filename
summary: 2-3 lines written by Claude
seq: 142                       # increments with every upload
uploaded: 2026-12-08           # automatic
uploaded_by: name              # from the login
status: current                # current | superseded
supersedes: pricing-sheet-2023 # filled in when applicable
superseded_by:                 # filled in when replaced
batch: initial                 # only for the first big upload
needs_review: false            # true when the system was unsure
original: raw/pricing-sheet-2024.pdf
```

## Time model

Upload order is the timeline: a higher `seq` means newer, and when sources conflict the highest `seq` wins. Git records when something was saved, not when it was true, so Claude relies on `seq` and the frontmatter and uses git only for "when did we record or change this".

- **Same filename uploaded again:** automatically a new version. The old file is marked superseded and moved to `archive/`.
- **Different filename, same topic:** Claude compares the new file with similar existing documents and proposes supersession. If unsure, it sets `needs_review: true` and replaces nothing.
- **Timeline and current state:** when a document describes a real change (price, hire, client), Claude adds a dated line to `TIMELINE.md` with the `seq` and upload date, and updates `CURRENT_STATE.md`.
- **First big upload:** the user sorts files from oldest to newest and the ingest assigns `seq` in that order. They share one upload date, so they carry `batch: initial` and Claude relies on `seq` for them.
- **Late old documents:** an optional field on the upload form ("older than X" or "place after file Y") covers a document uploaded out of order.
- **History in git:** every change is a commit with the uploader's name. Backfilling past commit dates is optional and not required for the system to work.

## Ingest pipeline

A user drops a file on the upload page and the server does the rest, in this order:

1. **Save the original** to `raw/`, untouched.
2. **Convert to text** with Docling for PDFs and Office files; spreadsheets stay as CSV; plain images get OCR text where it helps search.
3. **Render page images** for PDFs and slides into `pages/`, resized to a sensible maximum.
4. **Name it:** the title is the filename, minus any sorting prefix such as `001_`.
5. **Summarise:** Claude Code in headless mode, with Haiku and the uploader's own Claude login, reads the converted text (and key pages when needed) and writes the 2-3 line summary.
6. **Version check:** same filename means a new version; otherwise Claude compares with similar documents and proposes supersession, or flags `needs_review`.
7. **Update the log:** add a line to `TIMELINE.md` and refresh `CURRENT_STATE.md` when the document describes a change.
8. **Commit to git** with the uploader's name and the assigned `seq`.

An optional note field on the upload page lets the uploader say "this replaces the old price list" or "older than X". A weekly librarian job scans the folder for contradictions, stale entries and duplicates, and leaves a short report.

## MCP server and sandbox

The MCP server exposes a small set of tools. Reading is wide open inside the sandbox; writing goes through controlled tools.

| Tool | What it does | Notes |
| --- | --- | --- |
| `run` | Runs an allowlisted command in the sandbox | ls, cat, head, tail, rg/grep, find, tree, wc, sort, jq, git log/show/diff etc... |
| `read_file` | Returns a file; text as text, images as images | Line ranges for long files |
| `view_pages` | Returns chosen PDF or slide pages as images | A cap of 5-10 pages per call |
| `write_file`, `edit_file` | Create or change files under `knowledge/` | Enforce frontmatter, assign `seq`, commit to git |
| `history` | Git log and file-at-a-point-in-time | For "what did this say before" |

**Resources for @-mentions:** each current file in `knowledge/` is also exposed as an MCP resource, with its title and 2-3 line summary as the description, so it can be attached from the `@` picker in Claude Code or the attach menu in the desktop app. Originals and page images are exposed too, so an attached slide deck arrives as images. Superseded files are left out of the picker and stay reachable through search. If the folder grows too large for a picker, a search-style resource template narrows by typed name. Support in the mobile app is unknown and is tested first.

**Sandbox:** a container or jail (Docker, bubblewrap or firejail) that sees only the memory folder, mounted read-only for `run`, with no network access, a timeout and an output limit. Commands come from an allowlist, and the list can be widened later.

**Server instructions** (sent to Claude on connection, so every surface gets the same rules):

- Search first, then read; prefer current files over `archive/`.
- When sources conflict, the highest `seq` wins.
- Parsed text can be wrong: for any figure, table or contract term, open the page image, verify, and cite file and page.
- Slides, charts and diagrams are read from the page images, not from the text description.

## Accounts and access

Every person has their own account, and every request to the server is authenticated. No IP or VPN restriction is used, because the company assets can be public; the exposed risk is writing and command execution, which login and the sandbox cover.

- **Accounts:** a coworker creates an account on the upload site, logs in, and receives a personal token or sign-in for connecting Claude. They also link their Claude login once (a token from claude setup-token, stored encrypted), and the ingest uses it for summaries of their uploads, so usage counts against their own plan.
- **Connecting Claude:** the server URL is added as a custom connector in the Claude app (or with `claude mcp add` in Claude Code). Whether an organization owner can add it once for everyone depends on the plan and should be checked.
- **Roles:** full access for the owner; read and upload for coworkers, with no edit or delete of existing files unless granted. Read-only access can be a separate setting.
- **Attribution:** each git commit records who uploaded or changed the file.
- **Revocation:** one person's token can be removed without affecting anyone else.
- **Transport and writes:** HTTPS only; one write at a time so `seq` numbers stay unique and in order; path checks so no tool can leave the memory folder.

## Build plan

The build runs in five phases, each ending with something that can be tested before the next starts.

1. **Core server:** the git folder, the MCP server with `run`, `read_file`, `write_file` and `history`, and the sandbox. Test: Claude explores sample files from Claude Code.
2. **Ingest:** Docling conversion, page rendering, summaries, `seq`, same-filename versioning and git commits. Test: ten to twenty real company documents, compared with the originals.
3. **Images and slides:** `view_pages` and image return through MCP. Also expose the files as MCP resources and test the @ picker in Claude Code and the desktop app. Test: ask Claude about a chart or a table and confirm it reads the page image, including from the phone app.
4. **Accounts and upload page:** login, personal tokens, drag-and-drop upload, the optional note field. Test: a coworker creates an account and connects Claude.
5. **Deploy and first big upload:** HTTPS on the server, then the sorted initial batch, then the weekly librarian job.

**Accuracy check before going live:** ask questions whose answers are known (a figure in a table, a date in a contract, a value in a chart) and confirm Claude answers from the page image and cites file and page. If the converter fails on a document type, switch the converter; the page images keep answers correct meanwhile.

## Open questions and risks

- [ ] Server: operating system, and is Python acceptable for the server and ingest?
- [ ] Summaries and supersession checks: decided: Claude Code in headless mode on the server, with Haiku and the uploader's own Claude login. No API key.
- [ ] Plan limits: confirm whether custom connectors can be added by an organization owner for all coworkers, and that the phone app shows image results from MCP tools.
- [ ] Authentication method: personal token first, or full OAuth sign-in?
- [ ] Size limit per uploaded file, and the cap on pages returned per call.

* [ ] Resources: confirm that @ mentions of MCP resources work in the user's Claude Code and desktop app versions, and whether the phone app supports them.

**Risks and mitigations**

- **Wrong date or supersession guess:** the system flags uncertain cases with `needs_review` and never replaces on a guess; git makes every change reversible.
- **Parsing errors:** Claude verifies figures on the page image, and the converter is tested on real documents before launch.
- **Cost at scale:** agentic search uses more tokens as the folder grows; keep summaries good and add a semantic index later only if keyword search stops finding things.
- **Out-of-order uploads:** the optional note field handles an old document uploaded late.
- **Summaries on personal logins:** confirm the plan's terms allow unattended Claude Code use; if a login is missing or over its limit, the file is saved without a summary and marked needs\_review.
