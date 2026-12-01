from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def read(*parts: str) -> str:
    return PROJECT_ROOT.joinpath(*parts).read_text(encoding="utf-8")


def test_component_loader_deduplicates_body_assets() -> None:
    source = read("webui", "js", "components.js")

    assert 'const componentAssetSelector = "style, script, link[rel=\'stylesheet\']";' in source
    assert "...doc.querySelectorAll(componentAssetSelector)" in source
    assert "...Array.from(doc.body.childNodes).filter(" in source
    assert "(node) => !node.matches?.(componentAssetSelector)" in source


def test_component_loader_single_flights_fetches_by_url() -> None:
    """Sibling rows must share one request per component URL.

    The import lock is keyed on the target element, so every row starts its own
    load. The chat tree renders one row per chat and includes itself recursively:
    measured 215-255 fetches of chat-tree.html in one page load before this.
    """
    source = read("webui", "js", "components.js")

    assert "const inFlightComponents = new Map();" in source
    assert "let inflight = inFlightComponents.get(componentUrl);" in source
    assert "inFlightComponents.set(componentUrl, inflight);" in source
    assert "html = await inflight;" in source
    # The in-flight entry must be released so a later miss can retry.
    assert "inFlightComponents.delete(componentUrl);" in source
    # The resolved HTML still lands in the permanent cache.
    assert "componentCache[componentUrl] = text;" in source
