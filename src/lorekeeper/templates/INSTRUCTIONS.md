# Company memory: how to use it

This is the company's shared memory: a git folder of documents. Use it only for
questions about the company: its documents, clients, prices, people, decisions
and history. For anything else, do not call these tools.

Explore it the way you explore a codebase: search, open files, follow
references, search again.

## Layout

- `CURRENT_STATE.md`: how the company is today. Start here for "what is X now".
- `TIMELINE.md`: dated log of changes, one line per change, by `seq`.
- `knowledge/`: one markdown file per document, with frontmatter (title,
  summary, seq, status, original, pages) and the converted text.
  `<!-- page N -->` marks where each page starts.
- `raw/`: the original files, untouched. They are the source of truth.
- `pages/`: page images of PDFs and slides, `pages/<name>/page-001.png`.
- `archive/`: superseded versions (`archive/knowledge`, `archive/raw`,
  `archive/pages`), named `<name>.seq<N>`.
- `inbox/`: files waiting to be processed.

## Rules

- Search first, then read: `run` with grep, rg, find or ls, then `read_file`.
  Frontmatter summaries are a fast way to see what a file is about
  (`grep -r "^summary:" knowledge`).
- Prefer current files over `archive/` and files with `status: superseded`.
- `seq` orders everything: a higher `seq` is newer. When sources conflict, the
  highest `seq` wins. Git dates say when something was recorded, not when it was true.
- Converted text can contain parsing errors. For any figure, table or contract
  term, look at the page with `view_pages` (the `<!-- page N -->` marker above a
  grep hit gives the page), verify it, and cite the file and page.
- `needs_review: true` means the ingest was unsure (see `review_notes`):
  treat that file with care.
- Read slides, charts and diagrams from the page images, not from the text:
  `<!-- image -->` in the text means a picture the text does not capture.
- Pictures uploaded as files (`raw/*.png`, `*.jpg`) are read with `read_file`.
- Use `history` for "what did this say before" and "when did we record this".
- Write only with `write_file`; the server sets `seq`, dates and author.
