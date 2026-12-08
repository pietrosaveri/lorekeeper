"""The MCP server: the tools Claude uses to explore and write the memory,
and the documents exposed as resources for the @ picker."""

import functools
from pathlib import Path

from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp_types import Resource

from . import media, memory, sandbox

URI = "memory://"


def explained(tool):
    """Pass expected errors to Claude with their message, so it can adjust."""
    @functools.wraps(tool)
    def wrapper(*args, **kwargs):
        try:
            return tool(*args, **kwargs)
        except (sandbox.Refused, ValueError, RuntimeError, OSError) as e:
            raise ToolError(str(e)) from e
    return wrapper


def as_image(path: Path) -> Image:
    data, mime = media.image_bytes(path)
    return Image(data=data, format=mime.split("/")[1])


class MemoryServer(MCPServer):
    """Lists the memory's current documents as resources, read fresh from the
    folder on every request, so new uploads appear without a restart."""

    def __init__(self, root: Path, **kwargs):
        super().__init__(**kwargs)
        self.root = root

    async def list_resources(self) -> list[Resource]:
        found = []
        for md in sorted((self.root / "knowledge").glob("*.md")):
            meta, _ = memory.split_frontmatter(md.read_text(errors="replace"))
            if meta.get("status") == "superseded":
                continue
            title, summary = meta.get("title", md.stem), meta.get("summary", "")
            found.append(Resource(uri=f"{URI}knowledge/{md.name}", name=title,
                                  description=summary, mime_type="text/markdown"))
            if meta.get("pages"):
                found.append(Resource(uri=f"{URI}{meta['pages']}", name=f"{title} (pages)",
                                      description=f"Page images. {summary}", mime_type="image/png"))
            original = meta.get("original", "")
            if Path(original).suffix.lower() in media.IMAGE_TYPES:
                found.append(Resource(uri=f"{URI}{original}", name=f"{title} (image)",
                                      description=summary, mime_type="image/*"))
        return found

    async def read_resource(self, uri, context=None) -> list[ReadResourceContents]:
        uri = str(uri)
        if not uri.startswith(URI):
            raise ResourceError(f"unknown resource {uri}")
        try:
            path = memory.resolve(self.root, uri[len(URI):])
        except ValueError as e:
            raise ResourceError(str(e)) from e
        if path.is_dir():  # a document's pages: every page image, in order
            pages = sorted(path.glob("page-*.png"))
            return [ReadResourceContents(*media.image_bytes(p)) for p in pages]
        if path.suffix.lower() in media.IMAGE_TYPES:
            return [ReadResourceContents(*media.image_bytes(path))]
        if path.is_file():
            return [ReadResourceContents(path.read_text(errors="replace"), "text/markdown")]
        raise ResourceError(f"{uri} does not exist")


def build(root: Path, default_user: str = "") -> MCPServer:
    """The MCP server. Over HTTP the person comes from their token (see web.py);
    over stdio it is `default_user`, with owner rights."""
    root = root.resolve()
    server = MemoryServer(root, name="lorekeeper",
                          instructions=(root / "INSTRUCTIONS.md").read_text())

    def person(ctx: Context) -> dict:
        request = ctx.request_context.request
        if request is not None and "lorekeeper.user" in request.scope:
            return request.scope["lorekeeper.user"]
        return {"name": default_user or "unknown", "role": "owner"}

    @server.tool(description="Company memory only: run a read-only command in the company's "
                 "memory folder, as in a terminal. " + sandbox.describe())
    @explained
    def run(command: str) -> str:
        return sandbox.run(command, root)

    @server.tool()
    @explained
    def read_file(path: str, offset: int = 1, limit: int = 500) -> str | Image:
        """Company memory only: read a file in the memory folder. Text comes back
        with line numbers (use offset and limit for long files); images come back
        as images. For PDF and slide pages, use view_pages."""
        file = memory.resolve(root, path)
        if file.is_dir():
            raise ValueError(f"{path} is a folder; use run with ls or tree")
        if file.suffix.lower() in media.IMAGE_TYPES:
            return as_image(file)
        data = file.read_bytes()
        if b"\0" in data[:8000] or data.startswith(b"%PDF"):
            raise ValueError(f"{path} is a binary file; use view_pages for its pages, "
                             "or read its markdown in knowledge/")

        lines = data.decode(errors="replace").splitlines()
        start = max(offset, 1)
        chunk = lines[start - 1 : start - 1 + limit]
        text = "\n".join(f"{n:>6}\t{line}" for n, line in enumerate(chunk, start))
        if start > 1 or len(chunk) < len(lines):
            text += f"\n[lines {start}-{start + len(chunk) - 1} of {len(lines)}]"
        return text or "(empty file)"

    @server.tool()
    @explained
    def view_pages(path: str, pages: str = "1") -> list:
        """Company memory only: see pages of a PDF or slide deck as images, to read
        figures, tables, charts and layout exactly. `path` is the document's
        knowledge/ file or its original; `pages` is like "3", "1-4" or "2,5"
        (at most 8 per call). Cite the file and page in your answer."""
        folder = media.pages_dir(root, path)
        count = len(list(folder.glob("page-*.png")))
        result = []
        for n in media.page_numbers(pages, count):
            result += [f"{path}, page {n} of {count}:", as_image(folder / f"page-{n:03}.png")]
        return result

    @server.tool()
    @explained
    def write_file(path: str, content: str, ctx: Context, summary: str = "") -> str:
        """Create or replace a markdown file under knowledge/ and commit it.
        The server sets the frontmatter (title, seq, date, author, status);
        pass a 2-3 line summary for new files."""
        user = person(ctx)
        if user["role"] != "owner" and memory.resolve(root, path).exists():
            raise ValueError("only the owner can change existing files; write a new file instead")
        meta = memory.write_note(root, path, content, user["name"], summary)
        return f"Saved {path} as seq {meta['seq']} and committed."

    @server.tool()
    @explained
    def history(path: str = "", rev: str = "", limit: int = 20) -> str:
        """Git history of the memory, or of one file. With rev (a commit hash
        from the log, or e.g. HEAD~3), returns the file as it was then."""
        return memory.history(root, path, rev, limit)

    return server
