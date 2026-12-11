# Lorekeeper

A company memory Claude explores like a codebase. Design and decisions:
[Company Memory for Claude](Company%20Memory%20for%20Claude%20Decisions,%20Design%20and%20Build%20Plan.md).

```
src/lorekeeper/
├── __init__.py      # CLI: lorekeeper init | ingest | serve
├── accounts.py      # people, sessions, invites, tokens (SQLite in the --data folder)
├── web.py           # upload portal, ingest queue, token check on /mcp
├── server.py        # MCP tools (run, read_file, view_pages, write_file, history) and resources
├── media.py         # page images and pictures, sized for Claude
├── ingest.py        # upload -> raw/, Docling text, page images, summary, versions, log
├── sandbox.py       # allowlisted read-only commands for `run`
├── memory.py        # folder layout, safe paths, frontmatter, seq, git
└── templates/       # INSTRUCTIONS.md, CURRENT_STATE.md, TIMELINE.md
```

## Use

```sh
uv run lorekeeper init ~/Desktop/Company-Memory            # create the layout once
uv run lorekeeper ingest ~/Desktop/Company-Memory           # everything in inbox/, by name
uv run lorekeeper ingest ~/Desktop/Company-Memory 0*.pdf --batch initial   # first big upload
uv run lorekeeper serve ~/Desktop/Company-Memory           # stdio, for Claude Code
uv run lorekeeper serve ~/Desktop/Company-Memory --http --data ./data   # portal + /mcp, :8000
uv run pytest                                              # tests
```

Connect Claude: in the portal, Account → Create a new token shows the command for
Claude Code and the connector URL for the Claude app. Locally, without accounts:

```sh
claude mcp add lorekeeper -- uv run --directory ~/Desktop/lorekeeper lorekeeper serve ~/Desktop/Company-Memory
```

## Ingest settings

- Summaries run `claude -p` with Sonnet 5.5 (`LOREKEEPER_MODEL` to change it) and the uploader's own `claude setup-token` token,
  never a login of the server's: in the portal it is linked under Account, and uploads wait
  until it is; on the command line it is `LOREKEEPER_CLAUDE_TOKEN`. Set `LOREKEEPER_CLAUDE`
  if `claude` is not on the PATH.
- Page images for Word, PowerPoint and Excel files need LibreOffice (`soffice`) on the PATH;
  PDFs need nothing extra.
- Docling downloads its models on the first run, and converts each file in a child process:
  its memory is freed after every file, and running out of memory fails only that file.
- OCR is off: scanned pages are still read from their page images. Set `LOREKEEPER_OCR=1`
  to turn it on (more memory, and a model download that can fail).
- Uploads waiting when the server stops are picked up again when it starts.

## Deploy

The server runs it with Docker Compose behind Caddy: see [deploy/compose.yaml](deploy/compose.yaml)
for the stack and the setup steps. Accounts, the memory and caches all live in the stack's
`./state` folder on the server.
