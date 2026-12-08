"""Page images and pictures, sized so Claude can read them."""

import io
from pathlib import Path

from PIL import Image as PILImage

from . import memory

IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
MAX_PX = 1568  # Claude downscales anything larger, so sending more only costs time
MAX_BYTES = 3_500_000  # stays under the 5 MB per-image limit once base64-encoded
MAX_PAGES = 8  # pages per view_pages call


def image_bytes(path: Path) -> tuple[bytes, str]:
    """An image's bytes and MIME type, downscaled and re-encoded only if too large."""
    data = path.read_bytes()
    with PILImage.open(io.BytesIO(data)) as img:
        if max(img.size) <= MAX_PX and len(data) <= MAX_BYTES:
            return data, PILImage.MIME.get(img.format, "image/png")
        img = img.convert("RGB")
        img.thumbnail((MAX_PX, MAX_PX))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=85)
        return out.getvalue(), "image/jpeg"


def pages_dir(root: Path, path: str) -> Path:
    """The page-image folder for a document, given any of its paths:
    knowledge/x.md, raw/x.pdf, pages/x, or their archive/ versions."""
    target = memory.resolve(root, path)
    if target.is_dir():
        folder = target
    elif target.suffix == ".md":
        meta, _ = memory.split_frontmatter(target.read_text(errors="replace"))
        if not meta.get("pages"):
            raise ValueError(f"{path} has no page images; read its text instead")
        folder = memory.resolve(root, meta["pages"])
    else:  # an original: raw/x.pdf -> pages/x, archive/raw/x.seq1.pdf -> archive/pages/x.seq1
        folder = target.parent.parent / "pages" / target.stem
    if not folder.is_dir():
        raise ValueError(f"no page images found for {path}")
    return folder


def page_numbers(spec: str, count: int) -> list[int]:
    """'3', '1-4' or '2,5,7' -> page numbers, checked against the page count."""
    numbers = []
    for part in spec.replace(" ", "").split(","):
        first, _, last = part.partition("-")
        numbers += range(int(first), int(last or first) + 1)
    wrong = [n for n in numbers if not 1 <= n <= count]
    if wrong:
        raise ValueError(f"page {wrong[0]} does not exist; the document has {count} pages")
    if len(numbers) > MAX_PAGES:
        raise ValueError(f"at most {MAX_PAGES} pages per call; ask for fewer")
    return numbers
