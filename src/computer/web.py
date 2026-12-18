"""Herramientas agénticas de búsqueda y lectura web para COMPUTER."""

from __future__ import annotations

import re
import subprocess
import sys
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from ddgs import DDGS

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def extract_readable_text(html: str, max_chars: int = 6000) -> str:
    """Extrae texto limpio de un documento HTML eliminando scripts y estilos."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "header", "footer"]):
        tag.decompose()
    text = soup.get_text(separator="\n")
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    if len(cleaned) > max_chars:
        return cleaned[:max_chars].rstrip() + "\n[...contenido truncado]"
    return cleaned


def web_search(query: str, max_results: int = 5) -> str:
    """Busca en internet y devuelve títulos, enlaces y resúmenes."""
    q = query.strip()
    if not q:
        return "ERROR: La consulta de búsqueda está vacía."
    limit = max(1, min(10, int(max_results)))
    try:
        results = DDGS().text(q, max_results=limit, backend="bing,yahoo,wikipedia")
    except Exception:
        try:
            results = DDGS().text(q, max_results=limit)
        except Exception as exc:
            return f"ERROR en búsqueda web: {exc}"

    if not results:
        return f"No se encontraron resultados para: {q}"

    lines: list[str] = []
    for idx, item in enumerate(results, start=1):
        title = str(item.get("title", "")).strip()
        href = str(item.get("href", item.get("link", ""))).strip()
        body = str(item.get("body", item.get("snippet", ""))).strip()
        lines.append(f"{idx}. {title}\n   URL: {href}\n   Resumen: {body}")
    return "\n".join(lines)


def web_fetch(url: str, max_chars: int = 6000) -> str:
    """Descarga una página web y devuelve su texto legible."""
    target = url.strip()
    parsed = urlparse(target)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return f"ERROR: URL inválida: {target!r}"

    limit = max(500, min(15000, int(max_chars)))
    try:
        with httpx.Client(
            follow_redirects=True,
            timeout=15.0,
            headers={"User-Agent": _USER_AGENT},
        ) as client:
            resp = client.get(target)
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "").lower()
            if "html" in ctype or "<html" in resp.text[:500].lower():
                content = extract_readable_text(resp.text, max_chars=limit)
            else:
                content = resp.text[:limit]
            return f"URL: {resp.url}\n\n{content}"
    except Exception as exc:
        return f"ERROR al leer {target}: {exc}"


def open_url(url: str, dry_run: bool = False) -> str:
    """Abre una URL en el navegador predeterminado de macOS."""
    target = url.strip()
    parsed = urlparse(target)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return f"ERROR: URL inválida: {target!r}"
    if dry_run:
        return f"[simulación] open_url({target!r})"
    if sys.platform != "darwin":
        return "ERROR: open_url solo está soportado en macOS."
    proc = subprocess.run(["open", target], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return f"ERROR al abrir URL: {err}"
    return f"URL abierta en el navegador: {target}"
