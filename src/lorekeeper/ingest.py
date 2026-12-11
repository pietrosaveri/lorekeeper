"""Ingest: turn an uploaded file into memory, in the order the plan lists.

1. save the original to raw/        5. summarise (Claude Code, Sonnet)
2. convert it to text (Docling)     6. version check, archive what it replaces
3. render page images to pages/     7. update TIMELINE.md and CURRENT_STATE.md
4. name it from the filename        8. commit with the uploader's name and seq
"""

import json
import multiprocessing
import os
import shutil
import subprocess
import tempfile
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import date
from pathlib import Path

from . import memory

TEXT_TYPES = {".md", ".txt", ".csv", ".json"}
OFFICE_TYPES = {".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls", ".odt", ".odp", ".ods", ".rtf"}
PAGE_MAX_PX = 1568  # long side of a page image; larger images are downscaled by Claude anyway
SUMMARY_CHARS = 40_000  # how much converted text the summariser reads
PAGES_TO_CHECK = 3  # page images the summariser looks at
CLAUDE = os.environ.get("LOREKEEPER_CLAUDE", "claude")
MODEL = os.environ.get("LOREKEEPER_MODEL", "claude-sonnet-5-5")  # summaries and CURRENT_STATE.md
OCR = os.environ.get("LOREKEEPER_OCR") == "1"  # off: page images cover scanned pages


def ingest(root: Path, file: Path, user: str, note: str = "", batch: str = "",
           token: str = "") -> dict:
    """Add one file to the memory and commit it. Returns its frontmatter."""
    root = root.resolve()
    slug = memory.slug_from(file)
    original = f"raw/{slug}{file.suffix.lower()}"
    problems = []

    with memory.write_lock(root):
        seq = memory.next_seq(root)
        knowledge = f"knowledge/{slug}.md"

        # 6a. same name: a new version of the same document
        supersedes = None
        if (root / knowledge).exists():
            supersedes = memory.supersede(root, slug, knowledge)

        # 1. original, 2. text, 3. pages
        shutil.copyfile(file, root / original)
        text = ""
        try:
            text = convert(root / original)
        except Exception as e:
            problems.append(f"conversion failed: {e}")
        pages = render_pages(root / original, root / "pages" / slug)

        # 5. summary, 6b. different name but same topic, 7. timeline line
        found = {}
        try:
            found = analyse(root, file.name, text, note, token, exclude=slug,
                            pages=root / "pages" / slug if pages else None)
        except Exception as e:
            problems.append(f"summary failed: {e}")

        maybe = found.get("supersedes")
        if maybe and maybe != slug and (root / f"knowledge/{maybe}.md").exists():
            if found.get("confident"):
                supersedes = memory.supersede(root, maybe, knowledge)
            else:
                problems.append(f"may replace knowledge/{maybe}.md; nothing was replaced")

        # 7. log the change and refresh the current state
        if found.get("change"):
            log_change(root, seq, found["change"], knowledge)
            try:
                refresh_current_state(root, found, knowledge, seq, token)
            except Exception as e:
                problems.append(f"CURRENT_STATE.md not updated: {e}")

        meta = {
            "title": memory.title_from(file),
            "summary": found.get("summary", ""),
            "seq": seq,
            "uploaded": date.today().isoformat(),
            "uploaded_by": user,
            "status": "current",
            "supersedes": supersedes,
            "batch": batch or None,
            "needs_review": bool(problems),
            "review_notes": problems or None,
            "original": original,
            "pages": f"pages/{slug}" if pages else None,
            "page_count": pages or None,
        }
        meta = {k: v for k, v in meta.items() if v is not None}
        (root / knowledge).write_text(memory.join_frontmatter(meta, text))

        # 8. commit
        memory.commit(root, [], f"seq {seq}: Upload {file.name} - {user}", user)
    return meta


def ingest_inbox(root: Path, user: str, **options) -> list[dict]:
    """Ingest every file in inbox/, oldest name first, removing each when done."""
    files = sorted(p for p in (root / "inbox").iterdir() if p.is_file() and not p.name.startswith("."))
    results = []
    for file in files:
        results.append(ingest(root, file, user, **options))
        file.unlink()
    return results


# --- 2. convert ---------------------------------------------------------------

def convert(path: Path) -> str:
    """Markdown text of a file, with a <!-- page N --> marker before each page.

    Docling runs in a child process: its memory is freed after each file, and if
    it runs out of memory only this conversion fails, not the whole server.
    """
    if path.suffix.lower() in TEXT_TYPES:
        return path.read_text(errors="replace")
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
        try:
            return pool.submit(_docling, str(path)).result()
        except BrokenProcessPool:
            raise RuntimeError("Docling stopped, most likely out of memory") from None


def _docling(path: str) -> str:
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    # One page at a time keeps memory low on a small server. OCR is off by default:
    # its models need more memory and a download that often fails.
    options = PdfPipelineOptions(do_ocr=OCR, ocr_batch_size=1, layout_batch_size=1,
                                 table_batch_size=1)
    converter = DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})
    doc = converter.convert(path).document

    if len(doc.pages) <= 1:
        return doc.export_to_markdown()
    return "\n\n".join(f"<!-- page {n} -->\n\n{doc.export_to_markdown(page_no=n)}"
                       for n in sorted(doc.pages))


# --- 3. page images -----------------------------------------------------------

def render_pages(path: Path, out: Path) -> int:
    """Render each page of a PDF (or an Office file, via LibreOffice) as PNG.

    Returns the number of pages rendered; 0 when the file has no pages.
    """
    import pypdfium2

    with tempfile.TemporaryDirectory() as tmp:
        pdf = path if path.suffix.lower() == ".pdf" else to_pdf(path, Path(tmp))
        if pdf is None:
            return 0
        out.mkdir(parents=True, exist_ok=True)
        document = pypdfium2.PdfDocument(pdf)
        for n, page in enumerate(document, 1):
            scale = PAGE_MAX_PX / max(page.get_size())
            page.render(scale=scale).to_pil().save(out / f"page-{n:03}.png")
        count = len(document)
        document.close()
    return count


def to_pdf(path: Path, tmp: Path) -> Path | None:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if path.suffix.lower() not in OFFICE_TYPES or not soffice:
        return None
    subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", tmp, path],
                   capture_output=True, timeout=180)
    pdf = tmp / f"{path.stem}.pdf"
    return pdf if pdf.exists() else None


# --- 5-7. Claude --------------------------------------------------------------

ANALYSE_PROMPT = """You file documents into a company's shared memory.
A new document was uploaded with the filename: {filename}
{note}
Documents already in the memory (slug: title - summary):
{catalogue}

Reply with JSON only, no prose, with these keys:
- "summary": 2-3 lines saying what the document is and what it contains (names, dates, figures).
- "supersedes": the slug of one listed document that this one replaces (a newer
  version of the same thing), or null.
- "confident": true only if it clearly replaces that document.
- "change": if the document records a real change at the company (a new price,
  hire, client, policy, decision), one short line stating it; otherwise null.
Write "summary" and "change" in the language the document's text is written in.
Do not mention the filename.

<document>
{text}
</document>"""

STATE_PROMPT = """You keep CURRENT_STATE.md, a short description of how the company is today.
A new document ({source}, seq {seq}) records this change:
{change}

The document's summary, for detail the change line leaves out:
{summary}

Return the complete updated file and nothing else. Keep every line that is still
true, change or add only what this change affects, keep the "# Current state"
heading, and end each changed or new line with ({source}, seq {seq}).

<current_file>
{state}
</current_file>"""


def analyse(root: Path, filename: str, text: str, note: str, token: str, exclude: str,
            pages: Path | None = None) -> dict:
    catalogue = []
    for md in sorted((root / "knowledge").glob("*.md")):
        if md.stem != exclude:
            meta, _ = memory.split_frontmatter(md.read_text(errors="replace"))
            catalogue.append(f"- {md.stem}: {meta.get('title', '')} - {meta.get('summary', '')}")
    prompt = ANALYSE_PROMPT.format(
        filename=filename,
        note=f"The uploader's note: {note}" if note else "",
        catalogue="\n".join(catalogue) or "(none yet)",
        text=text[:SUMMARY_CHARS] or "(no text could be extracted)",
    )
    if pages:
        shown = ", ".join(p.name for p in sorted(pages.glob("page-*.png"))[:PAGES_TO_CHECK])
        prompt += (f"\n\nThe text above was extracted automatically and can garble tables. "
                   f"Page images are in the current folder ({shown}): read them with the "
                   f"Read tool and take figures from the images, not from the text.")
    reply = ask_claude(prompt, token, pages)
    start, end = reply.find("{"), reply.rfind("}")
    return json.loads(reply[start : end + 1])


def log_change(root: Path, seq: int, change: str, source: str) -> None:
    line = f"- seq {seq} · {date.today().isoformat()} · {change.strip()} · {source}\n"
    with open(root / "TIMELINE.md", "a") as timeline:
        timeline.write(line)


def refresh_current_state(root: Path, found: dict, source: str, seq: int, token: str) -> None:
    state = root / "CURRENT_STATE.md"
    prompt = STATE_PROMPT.format(source=source, seq=seq, change=found["change"],
                                 summary=found.get("summary", ""), state=state.read_text())
    updated = unfence(ask_claude(prompt, token))
    if not updated.startswith("# Current state"):
        raise ValueError("the reply was not a CURRENT_STATE.md file")
    state.write_text(updated + "\n")


def unfence(reply: str) -> str:
    """Drop a ```markdown ... ``` wrapper around a reply, if there is one."""
    reply = reply.strip()
    if reply.startswith("```"):
        reply = reply.split("\n", 1)[-1].rsplit("```", 1)[0]
    return reply.strip()


def ask_claude(prompt: str, token: str, images: Path | None = None) -> str:
    """One headless Claude Code call with MODEL and no MCP servers. With `images`,
    it runs in that folder and may use only the Read tool, to look at page images.

    `token` is the uploader's `claude setup-token` token: usage always counts on
    the uploader's own plan, never on a login of the server's.
    """
    if not token:
        raise RuntimeError("the uploader has not linked a Claude login")
    env = {k: v for k, v in os.environ.items() if k != memory.TOKEN_VAR}
    env["CLAUDE_CODE_OAUTH_TOKEN"] = token  # the GitHub token stays out of Claude's reach
    tools = ["--tools", "Read", "--allowedTools", "Read"] if images else ["--tools", ""]
    done = subprocess.run(
        [CLAUDE, "-p", "--model", MODEL, "--strict-mcp-config", *tools],
        input=prompt, capture_output=True, text=True, timeout=600,
        cwd=images or tempfile.gettempdir(), env=env,
    )
    if done.returncode:
        raise RuntimeError((done.stderr or done.stdout).strip()[:500])
    return done.stdout
