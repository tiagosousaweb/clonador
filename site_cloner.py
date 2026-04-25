#!/usr/bin/env python3
"""
Clonador simples de sites para uso offline.

Uso:
    python3 site_cloner.py
    python3 site_cloner.py https://exemplo.com --output ./saida
    python3 site_cloner.py https://exemplo.com --inline

Observacoes:
    - Nao burla login, paywall, CAPTCHA, DRM, CORS ou conteudo montado apenas
      por APIs privadas no navegador.
    - Use apenas em sites que voce tem permissao para copiar.
"""

from __future__ import annotations

import argparse
import hashlib
import mimetypes
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlparse, urlunparse

try:
    import requests
    from bs4 import BeautifulSoup, UnicodeDammit
except ImportError as exc:
    missing = exc.name or "requests/beautifulsoup4"
    print(f"Dependencia ausente: {missing}")
    print("Instale com: python3 -m pip install requests beautifulsoup4")
    raise SystemExit(1)


DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

TEXT_EXTENSIONS = {
    ".css",
    ".js",
    ".json",
    ".map",
    ".svg",
    ".txt",
    ".xml",
    ".webmanifest",
}

IMAGE_EXTENSIONS = {
    ".apng",
    ".avif",
    ".bmp",
    ".gif",
    ".ico",
    ".jpeg",
    ".jpg",
    ".png",
    ".svg",
    ".webp",
}

VIDEO_EXTENSIONS = {
    ".m3u8",
    ".m4v",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".ogv",
    ".ts",
    ".webm",
}

FONT_EXTENSIONS = {
    ".eot",
    ".otf",
    ".ttf",
    ".woff",
    ".woff2",
}

HTML_URL_ATTRS = {
    "audio": ("src",),
    "embed": ("src",),
    "iframe": ("src",),
    "img": ("src",),
    "input": ("src",),
    "link": ("href",),
    "object": ("data",),
    "script": ("src",),
    "source": ("src",),
    "track": ("src",),
    "video": ("src", "poster"),
}

CSS_URL_RE = re.compile(r"url\(\s*(['\"]?)(?!data:|#|about:)([^'\"\)]+)\1\s*\)", re.I)
CSS_IMPORT_RE = re.compile(r"@import\s+(?:url\(\s*)?(['\"])(?!data:|#|about:)([^'\"]+)\1\s*\)?", re.I)
JS_ASSET_STRING_RE = re.compile(
    r"(?P<quote>['\"])(?P<url>(?:https?:)?//[^'\"]+\.(?:png|jpe?g|webp|gif|svg|ico|mp4|webm|mov|m4v|woff2?|ttf|otf|css|js)(?:\?[^'\"]*)?|(?:\.\.?/)?(?:media|assets|images|img|static)/[^'\"]+\.(?:png|jpe?g|webp|gif|svg|ico|mp4|webm|mov|m4v|woff2?|ttf|otf|css|js)(?:\?[^'\"]*)?)(?P=quote)",
    re.I,
)
ESM_SYNTAX_RE = re.compile(r"(^|[;\s])(?:import\s*(?:\(|[\"'{*])|export\s+(?:default|const|let|var|function|class|\{)|import\.meta)", re.M)


@dataclass
class Asset:
    url: str
    local_rel: str
    path: Path
    content_type: str = ""


class SiteCloner:
    def __init__(
        self,
        start_url: str,
        output_dir: Path,
        inline: bool = False,
        timeout: int = 30,
        max_pages: int = 1,
        same_domain: bool = True,
    ) -> None:
        self.start_url = self.normalize_url(start_url)
        self.output_dir = output_dir
        self.inline = inline
        self.timeout = timeout
        self.max_pages = max_pages
        self.same_domain = same_domain
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        self.assets: dict[str, Asset] = {}
        self.downloaded_pages: set[str] = set()
        self.root_host = urlparse(self.start_url).netloc.lower()

    @staticmethod
    def normalize_url(url: str) -> str:
        url = url.strip()
        if not url:
            raise ValueError("URL vazia.")
        if not re.match(r"^https?://", url, re.I):
            url = "https://" + url
        parsed = urlparse(url)
        if not parsed.netloc:
            raise ValueError(f"URL invalida: {url}")
        return url

    @staticmethod
    def clean_url(url: str) -> str:
        parsed = urlparse(url)
        query = urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=True)))
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", "", query, ""))

    def is_http_url(self, url: str) -> bool:
        return urlparse(url).scheme in {"http", "https"}

    def should_skip_url(self, url: str) -> bool:
        if not url:
            return True
        lowered = url.strip().lower()
        return lowered.startswith(("data:", "mailto:", "tel:", "javascript:", "about:", "#"))

    def same_site(self, url: str) -> bool:
        return urlparse(url).netloc.lower() == self.root_host

    def request(
        self,
        url: str,
        stream: bool = False,
        headers: dict[str, str] | None = None,
    ) -> requests.Response | None:
        try:
            response = self.session.get(
                url,
                timeout=self.timeout,
                allow_redirects=True,
                stream=stream,
                headers=headers,
            )
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            print(f"[aviso] Falha ao baixar {url}: {exc}")
            return None

    def output_subdir_for(self, url: str, content_type: str = "") -> str:
        ext = Path(urlparse(url).path).suffix.lower()
        content_type = content_type.split(";")[0].strip().lower()
        if ext in IMAGE_EXTENSIONS or content_type.startswith("image/"):
            return "images"
        if ext in VIDEO_EXTENSIONS or content_type.startswith("video/"):
            return "videos"
        if ext == ".css" or content_type == "text/css":
            return "css"
        if ext == ".js" or "javascript" in content_type:
            return "js"
        if ext in FONT_EXTENSIONS or content_type.startswith("font/"):
            return "fonts"
        return "assets"

    def accept_header_for_asset(self, url: str) -> str:
        ext = Path(urlparse(url).path).suffix.lower()
        if ext in IMAGE_EXTENSIONS:
            return "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"
        if ext in VIDEO_EXTENSIONS:
            return "video/mp4,video/*,*/*;q=0.8"
        if ext == ".css":
            return "text/css,*/*;q=0.8"
        if ext == ".js":
            return "application/javascript,text/javascript,*/*;q=0.8"
        if ext in FONT_EXTENSIONS:
            return "font/woff2,font/woff,font/ttf,font/otf,*/*;q=0.8"
        return "*/*"
    

    def invalid_asset_response(self, url: str, content_type: str) -> bool:
        ext = Path(urlparse(url).path).suffix.lower()
        media_type = content_type.split(";")[0].strip().lower()
        if media_type in {"text/html", "application/xhtml+xml"} and ext in (
            IMAGE_EXTENSIONS | VIDEO_EXTENSIONS | FONT_EXTENSIONS | {".css", ".js"}
        ):
            return True
        return False

    def fallback_asset_url(self, absolute_url: str) -> str:
        ext = Path(urlparse(absolute_url).path).suffix.lower()
        if ext in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS:
            print(f"[embed] Usando asset remoto incorporado: {absolute_url}")
        return absolute_url

    def filename_for(self, url: str, content_type: str = "") -> str:
        parsed = urlparse(url)
        raw_name = Path(unquote(parsed.path)).name
        ext = Path(raw_name).suffix
        media_type = content_type.split(";")[0].strip().lower()
        guessed_ext = mimetypes.guess_extension(media_type) if media_type else None
        if media_type == "image/jpeg":
            guessed_ext = ".jpg"
        if media_type == "image/svg+xml":
            guessed_ext = ".svg"
        if guessed_ext and media_type.startswith(("image/", "video/", "font/")):
            if media_type == "image/jpeg" and ext.lower() not in {".jpg", ".jpeg"}:
                ext = guessed_ext
            elif not ext:
                ext = guessed_ext
        if not ext:
            ext = guessed_ext or ".bin"
        base = Path(raw_name).stem if raw_name else "asset"
        base = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-._") or "asset"
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
        return f"{base}-{digest}{ext}"

    def local_path_for(self, url: str, content_type: str = "") -> tuple[Path, str]:
        subdir = self.output_subdir_for(url, content_type)
        filename = self.filename_for(url, content_type)
        rel = f"{subdir}/{filename}"
        return self.output_dir / rel, rel

    def should_download_html_attr(self, tag_name: str, attr: str, tag) -> bool:
        if tag_name != "link" or attr != "href":
            return True

        rel = {item.lower() for item in tag.get("rel", [])}
        if rel & {"canonical", "alternate", "dns-prefetch", "preconnect", "me", "search"}:
            return False
        if rel & {"stylesheet", "icon", "apple-touch-icon", "manifest", "modulepreload"}:
            return True
        if "preload" in rel:
            return str(tag.get("as", "")).lower() in {"style", "script", "font", "image", "video", "audio"}
        return False

    def local_page_rel(self, target_url: str, current_page_path: Path) -> str:
        target_path = self.output_page_path(target_url, first=(self.clean_url(target_url) == self.clean_url(self.start_url)))
        rel = os.path.relpath(target_path, current_page_path.parent)
        fragment = urlparse(target_url).fragment
        return f"{rel}#{fragment}" if fragment else rel

    def download_asset(self, url: str, base_url: str) -> str:
        absolute = self.clean_url(urljoin(base_url, url))
        if not self.is_http_url(absolute):
            return url
        if absolute in self.assets:
            return self.assets[absolute].local_rel

        headers = {"Accept": self.accept_header_for_asset(absolute)}
        response = self.request(absolute, stream=True, headers=headers)
        if response is None:
            return self.fallback_asset_url(absolute)

        content_type = response.headers.get("Content-Type", "")
        if self.invalid_asset_response(absolute, content_type):
            print(f"[aviso] Resposta invalida para asset {absolute}: {content_type}")
            response.close()
            return self.fallback_asset_url(absolute)

        path, rel = self.local_path_for(absolute, content_type)
        path.parent.mkdir(parents=True, exist_ok=True)

        try:
            with path.open("wb") as file:
                for chunk in response.iter_content(chunk_size=1024 * 64):
                    if chunk:
                        file.write(chunk)
        finally:
            response.close()

        asset = Asset(absolute, rel, path, content_type)
        self.assets[absolute] = asset
        print(f"[asset] {absolute} -> {rel}")

        if rel.startswith("css/") or Path(rel).suffix.lower() == ".css":
            self.rewrite_css(asset)
        elif rel.startswith("js/") or Path(rel).suffix.lower() == ".js":
            self.rewrite_js(asset)

        return rel

    def rewrite_css(self, asset: Asset) -> None:
        text = self.read_text(asset.path)
        if text is None:
            return

        def replace_url(match: re.Match[str]) -> str:
            quote_char = match.group(1) or ""
            original = match.group(2).strip()
            local = self.download_asset(original, asset.url)
            if self.is_http_url(local):
                return f"url({quote_char}{local}{quote_char})"
            relative = os.path.relpath(self.output_dir / local, asset.path.parent)
            return f"url({quote_char}{relative}{quote_char})"

        def replace_import(match: re.Match[str]) -> str:
            quote_char = match.group(1)
            original = match.group(2).strip()
            local = self.download_asset(original, asset.url)
            if self.is_http_url(local):
                return f"@import {quote_char}{local}{quote_char}"
            relative = os.path.relpath(self.output_dir / local, asset.path.parent)
            return f"@import {quote_char}{relative}{quote_char}"

        rewritten = CSS_IMPORT_RE.sub(replace_import, text)
        rewritten = CSS_URL_RE.sub(replace_url, rewritten)
        asset.path.write_text(rewritten, encoding="utf-8")

    def rewrite_js(self, asset: Asset) -> None:
        text = self.read_text(asset.path)
        if text is None:
            return

        def replace_asset_string(match: re.Match[str]) -> str:
            quote_char = match.group("quote")
            original = match.group("url")
            if original.startswith("//"):
                original = f"{urlparse(asset.url).scheme}:{original}"
            base_url = asset.url
            if re.match(r"^(media|assets|images|img|static)/", original, re.I):
                base_url = self.start_url
            local = self.download_asset(original, base_url)
            return f"{quote_char}{local}{quote_char}"

        rewritten = JS_ASSET_STRING_RE.sub(replace_asset_string, text)
        asset.path.write_text(rewritten, encoding="utf-8")

    def read_text(self, path: Path) -> str | None:
        data = path.read_bytes()
        for encoding in ("utf-8", "latin-1"):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        print(f"[aviso] Nao consegui reescrever arquivo texto: {path}")
        return None

    def decode_response_text(self, response: requests.Response, is_html: bool = False) -> str:
        content_type = response.headers.get("Content-Type", "")
        match = re.search(r"charset=([^\s;]+)", content_type, re.I)
        data = response.content

        if match:
            encoding = match.group(1).strip("\"'")
            try:
                return data.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                pass

        dammit = UnicodeDammit(data, is_html=is_html)
        if dammit.unicode_markup is not None:
            return dammit.unicode_markup

        return data.decode("utf-8", errors="replace")

    def rewrite_srcset(self, value: str, base_url: str) -> str:
        parts = []
        for item in value.split(","):
            item = item.strip()
            if not item:
                continue
            tokens = item.split()
            local = self.download_asset(tokens[0], base_url)
            parts.append(" ".join([local, *tokens[1:]]))
        return ", ".join(parts)

    def maybe_inline_css_js(self, soup: BeautifulSoup) -> None:
        if not self.inline:
            return

        for tag in soup.find_all("link", href=True):
            rel = [item.lower() for item in tag.get("rel", [])]
            href = str(tag.get("href", ""))
            if "stylesheet" not in rel or not href.startswith("css/"):
                continue
            path = self.output_dir / href
            text = self.read_text(path)
            if text is None:
                continue
            style = soup.new_tag("style")
            style.string = text
            tag.replace_with(style)

        for tag in soup.find_all("script", src=True):
            src = str(tag.get("src", ""))
            if not src.startswith("js/"):
                continue
            path = self.output_dir / src
            text = self.read_text(path)
            if text is None:
                continue
            script = soup.new_tag("script")
            script.string = text
            tag.replace_with(script)

    def maybe_make_script_file_friendly(self, tag) -> None:
        if str(tag.get("type", "")).lower() != "module":
            return
        src = str(tag.get("src", ""))
        if not src.startswith("js/"):
            return
        path = self.output_dir / src
        text = self.read_text(path)
        if text is None or ESM_SYNTAX_RE.search(text):
            return
        del tag["type"]
        tag["defer"] = ""

    def rewrite_html(self, html: str, page_url: str, page_path: Path) -> str:
        soup = BeautifulSoup(html, "html.parser")

        for tag in soup.find_all(True):
            if tag.name in {"a", "area"} and tag.get("href"):
                href = str(tag.get("href", ""))
                if not self.should_skip_url(href) and self.max_pages > 1:
                    absolute = self.clean_url(urljoin(page_url, href))
                    if self.is_http_url(absolute) and (not self.same_domain or self.same_site(absolute)):
                        tag["href"] = self.local_page_rel(absolute, page_path)

            attrs = HTML_URL_ATTRS.get(tag.name, ())
            for attr in attrs:
                value = tag.get(attr)
                if not value or self.should_skip_url(str(value)):
                    continue
                if not self.should_download_html_attr(tag.name, attr, tag):
                    continue
                local = self.download_asset(str(value), page_url)
                tag[attr] = local

            if tag.name == "script" and tag.get("src"):
                self.maybe_make_script_file_friendly(tag)

            for srcset_attr in ("srcset", "imagesrcset"):
                value = tag.get(srcset_attr)
                if value:
                    tag[srcset_attr] = self.rewrite_srcset(str(value), page_url)

            style = tag.get("style")
            if style:
                tag["style"] = CSS_URL_RE.sub(
                    lambda match: f"url('{self.download_asset(match.group(2).strip(), page_url)}')",
                    str(style),
                )

        for tag in soup.find_all("style"):
            if not tag.string:
                continue
            tag.string.replace_with(
                CSS_URL_RE.sub(
                    lambda match: f"url('{self.download_asset(match.group(2).strip(), page_url)}')",
                    str(tag.string),
                )
            )

        self.maybe_inline_css_js(soup)
        return str(soup)

    def output_page_path(self, page_url: str, first: bool = False) -> Path:
        if first:
            return self.output_dir / "index.html"
        parsed = urlparse(page_url)
        path = parsed.path.strip("/")
        if not path or path.endswith("/"):
            path += "index"
        if Path(path).suffix.lower() not in {".html", ".htm"}:
            path += ".html"
        return self.output_dir / quote(path, safe="/.-_")

    def discover_internal_links(self, soup: BeautifulSoup, page_url: str) -> Iterable[str]:
        for tag in soup.find_all(["a", "area"], href=True):
            href = str(tag.get("href", ""))
            if self.should_skip_url(href):
                continue
            absolute = self.clean_url(urljoin(page_url, href))
            if self.is_http_url(absolute) and (not self.same_domain or self.same_site(absolute)):
                yield absolute

    def clone(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        for folder in ("images", "videos", "css", "js", "fonts", "assets"):
            (self.output_dir / folder).mkdir(parents=True, exist_ok=True)

        queue = [self.start_url]
        page_count = 0

        while queue and page_count < self.max_pages:
            page_url = self.clean_url(queue.pop(0))
            if page_url in self.downloaded_pages:
                continue
            response = self.request(page_url)
            if response is None:
                continue

            content_type = response.headers.get("Content-Type", "")
            if "html" not in content_type.lower():
                print(f"[aviso] Ignorando pagina que nao parece HTML: {page_url}")
                continue

            html = self.decode_response_text(response, is_html=True)
            soup_for_links = BeautifulSoup(html, "html.parser")
            if page_count + 1 < self.max_pages:
                for link in self.discover_internal_links(soup_for_links, page_url):
                    if link not in self.downloaded_pages and link not in queue:
                        queue.append(link)

            path = self.output_page_path(page_url, first=(page_count == 0))
            rewritten = self.rewrite_html(html, page_url, path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(rewritten, encoding="utf-8")

            self.downloaded_pages.add(page_url)
            page_count += 1
            print(f"[pagina] {page_url} -> {path.relative_to(self.output_dir)}")

        print()
        print(f"Concluido: {self.output_dir.resolve()}")
        print(f"Arquivo principal: {(self.output_dir / 'index.html').resolve()}")
        print(f"Assets baixados: {len(self.assets)}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Clona uma pagina/site para rodar offline com assets locais.",
    )
    parser.add_argument("url", nargs="?", help="URL do site que sera clonado.")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="Pasta de saida. Padrao: ./clone-<dominio>",
    )
    parser.add_argument(
        "--inline",
        action="store_true",
        help="Embute CSS e JS baixados dentro do index.html.",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=1,
        help="Quantidade maxima de paginas HTML internas para baixar. Padrao: 1.",
    )
    parser.add_argument(
        "--allow-external-pages",
        action="store_true",
        help="Permite seguir links HTML de outros dominios quando --max-pages > 1.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=30,
        help="Timeout de cada requisicao em segundos. Padrao: 30.",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    url = args.url or input("URL do site para clonar: ").strip()
    try:
        normalized_url = SiteCloner.normalize_url(url)
    except ValueError as exc:
        print(exc)
        return 2

    host = urlparse(normalized_url).netloc.replace(":", "-")
    output_dir = args.output or Path(f"clone-{host}")

    cloner = SiteCloner(
        start_url=normalized_url,
        output_dir=output_dir,
        inline=args.inline,
        timeout=args.timeout,
        max_pages=max(1, args.max_pages),
        same_domain=not args.allow_external_pages,
    )
    cloner.clone()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
