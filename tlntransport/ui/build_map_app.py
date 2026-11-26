"""Ehitab iseseisva (single-file) MCP App HTML faili tlntransport/static/map_app.html.

Kompileerib kokku (SHA-256 tervikluskontrolliga):
- Leaflet 1.9.4 JS + CSS (ilma väliste PNG-viidete ja sourceMappingURL-ita)
- @modelcontextprotocol/ext-apps 2.0.4 (app-with-deps.js)
- tlntransport/ui/map_app.template.html
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
import httpx

VENDOR_ASSETS = {
    "leaflet_js": (
        "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js",
        "db49d009c841f5ca34a888c96511ae936fd9f5533e90d8b2c4d57596f4e5641a",
    ),
    "leaflet_css": (
        "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css",
        "a7837102824184820dfa198d1ebcd109ff6d0ff9a2672a074b9a1b4d147d04c6",
    ),
    "ext_apps_js": (
        "https://unpkg.com/@modelcontextprotocol/ext-apps@2.0.4/dist/src/app-with-deps.js",
        "d24b6ae50dbc989539db8287e217f41f0833f2b0a81ac4c6dbde444715ef5cd0",
    ),
}

MAX_HTML_BYTES = 1 * 1024 * 1024  # 1 MiB MCP App piirang

ROOT_DIR = Path(__file__).resolve().parent.parent
TEMPLATE_PATH = ROOT_DIR / "ui" / "map_app.template.html"
OUTPUT_PATH = ROOT_DIR / "static" / "map_app.html"


def _fetch_verified(client: httpx.Client, url: str, expected_sha256: str) -> str:
    content = client.get(url).raise_for_status().content
    actual = hashlib.sha256(content).hexdigest()
    if actual != expected_sha256:
        raise RuntimeError(
            f"SHA-256 kontroll ebaõnnestus ({url}): oodati {expected_sha256}, saadi {actual}"
        )
    return content.decode("utf-8")


def _strip_source_maps(code: str) -> str:
    code = re.sub(r"(?m)^\s*//[#!/]\s*sourceMappingURL=.*$", "", code)
    code = re.sub(r"/\*#\s*sourceMappingURL=.*?\*/", "", code)
    return code


def _escape_script_close(js_code: str) -> str:
    return re.sub(r"</(script)", r"<\/\1", js_code, flags=re.IGNORECASE)


def _escape_style_close(css: str) -> str:
    return re.sub(r"</(style)", r"<\/\1", css, flags=re.IGNORECASE)


def _strip_leaflet_image_urls(css: str) -> str:
    return re.sub(r"background-image\s*:\s*url\(images/[^)]+\)\s*;?", "", css)


def _rewrite_ext_apps_exports(js_code: str) -> str:
    """Isoleerib @modelcontextprotocol/ext-apps IIFE sisse, et minimeeritud muutujad (nt 'L') ei varjutaks globaale nagu window.L."""
    cleaned = _strip_source_maps(js_code).rstrip()
    m = re.search(r"export\s*\{([^}]+)\}\s*;?\s*$", cleaned)
    if not m:
        raise RuntimeError("Ei leidnud @modelcontextprotocol/ext-apps lõpu export plokki!")
    export_body = m.group(1)
    mapping: dict[str, str] = {}
    for item in export_body.split(","):
        spec = item.strip()
        if not spec:
            continue
        parts = re.split(r"\s+as\s+", spec)
        if len(parts) == 2:
            mapping[parts[1].strip()] = parts[0].strip()
        elif len(parts) == 1:
            mapping[parts[0].strip()] = parts[0].strip()

    needed = ["App", "applyDocumentTheme", "applyHostStyleVariables", "applyHostFonts"]
    return_entries = []
    for sym in needed:
        if sym not in mapping:
            raise RuntimeError(f"Sümbol '{sym}' puudub ext-apps ekspordist!")
        return_entries.append(f"{sym}: {mapping[sym]}")

    body = cleaned[: m.start()].rstrip()
    return (
        "const { App, applyDocumentTheme, applyHostStyleVariables, applyHostFonts } = (() => {\n"
        f"{body}\n"
        f"return {{ {', '.join(return_entries)} }};\n"
        "})();\n"
    )


def build() -> Path:
    with httpx.Client(timeout=30.0, follow_redirects=True) as client:
        leaflet_js = _fetch_verified(client, *VENDOR_ASSETS["leaflet_js"])
        leaflet_css = _fetch_verified(client, *VENDOR_ASSETS["leaflet_css"])
        ext_apps_js = _fetch_verified(client, *VENDOR_ASSETS["ext_apps_js"])

    leaflet_css_clean = _escape_style_close(_strip_source_maps(_strip_leaflet_image_urls(leaflet_css)))
    ext_apps_inlined = _escape_script_close(_rewrite_ext_apps_exports(ext_apps_js))
    leaflet_js_clean = _escape_script_close(_strip_source_maps(leaflet_js))

    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    for placeholder in ("/* __LEAFLET_CSS__ */", "/* __LEAFLET_JS__ */", "/* __EXT_APPS_JS__ */"):
        if placeholder not in template:
            raise RuntimeError(f"Mallist puudub kohatäitja: {placeholder}")

    html = (
        template.replace("/* __LEAFLET_CSS__ */", leaflet_css_clean)
        .replace("/* __LEAFLET_JS__ */", leaflet_js_clean)
        .replace("/* __EXT_APPS_JS__ */", ext_apps_inlined)
    )

    size_bytes = len(html.encode("utf-8"))
    if size_bytes >= MAX_HTML_BYTES:
        raise RuntimeError(f"Kompileeritud map_app.html ({size_bytes} baiti) ületab 1 MiB piirangu!")

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(html, encoding="utf-8")
    print(f"Built {OUTPUT_PATH} ({size_bytes:,} bytes)")
    return OUTPUT_PATH


if __name__ == "__main__":
    build()
