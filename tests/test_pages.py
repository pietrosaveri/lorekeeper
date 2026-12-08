"""Phase 3: page images, view_pages and resources."""

import asyncio

import pytest
from PIL import Image as PILImage

from lorekeeper import media, memory, server


@pytest.fixture
def root(tmp_path):
    memory.init(tmp_path)
    pages = tmp_path / "pages" / "deck"
    pages.mkdir()
    for n in (1, 2, 3):
        PILImage.new("RGB", (800, 600), "white").save(pages / f"page-{n:03}.png")
    (tmp_path / "raw" / "deck.pdf").write_bytes(b"%PDF-1.4")
    (tmp_path / "knowledge" / "deck.md").write_text(
        "---\ntitle: Deck\nsummary: Our deck.\nstatus: current\noriginal: raw/deck.pdf\npages: pages/deck\n---\n\nText")
    (tmp_path / "knowledge" / "old.md").write_text("---\ntitle: Old\nstatus: superseded\n---\n\nOld")
    PILImage.new("RGB", (4000, 3000), "white").save(tmp_path / "raw" / "photo.jpg")
    return tmp_path


def test_page_numbers():
    assert media.page_numbers("2", 5) == [2]
    assert media.page_numbers("1-3, 5", 5) == [1, 2, 3, 5]
    for bad in ["6", "0", "1-9"]:
        with pytest.raises(ValueError):
            media.page_numbers(bad, 5 if bad != "1-9" else 20)


def test_pages_dir_from_any_path(root):
    for path in ["knowledge/deck.md", "raw/deck.pdf", "pages/deck"]:
        assert media.pages_dir(root, path) == root / "pages" / "deck"


def test_large_images_are_downscaled(root):
    data, mime = media.image_bytes(root / "raw" / "photo.jpg")
    with PILImage.open(__import__("io").BytesIO(data)) as img:
        assert max(img.size) == media.MAX_PX and mime == "image/jpeg"


def test_resources_list_current_documents_and_pages(root):
    app = server.build(root)
    uris = [r.uri for r in asyncio.run(app.list_resources())]
    assert uris == ["memory://knowledge/deck.md", "memory://pages/deck"]  # superseded left out

    pages = asyncio.run(app.read_resource("memory://pages/deck"))
    assert [p.mime_type for p in pages] == ["image/png"] * 3
    text = asyncio.run(app.read_resource("memory://knowledge/deck.md"))
    assert "Text" in text[0].content


def test_resources_stay_inside_the_folder(root):
    from mcp.server.mcpserver.exceptions import ResourceError
    with pytest.raises(ResourceError):
        asyncio.run(server.build(root).read_resource("memory://../../etc/passwd"))
