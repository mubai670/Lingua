"""Read EPUB text and illustrations without rendering the book's markup."""

import base64
import posixpath
import re
import unicodedata
from dataclasses import dataclass
from html.entities import html5
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile
from zlib import error as InflateError


_XML_LIMIT = 24 * 1024 * 1024
_IMAGE_LIMIT = 12 * 1024 * 1024
_TEXT_TAGS = {
    "p", "li", "blockquote", "figcaption", "h1", "h2", "h3", "h4", "h5", "h6",
    "dt", "dd", "pre", "td", "th",
}
_HIDDEN_TAGS = {"head", "script", "style", "iframe", "nav", "object", "template"}
_EPUB_NS = "{http://www.idpf.org/2007/ops}"
_COVER_NAMES = {"cover", "coverimage", "coverimg", "frontcover", "bookcover"}
_COVER_DOCUMENT_TYPES = {"application/xhtml+xml", "text/html", "image/svg+xml"}
_COVER_DOCUMENT_EXTENSIONS = {".xhtml", ".html", ".htm", ".svg"}
_ZIP_ENTRY_ERRORS = (BadZipFile, InflateError, KeyError, OSError, RuntimeError)
_GENERATED_NAVIGATION = {
    f"{prefix}_{name}"
    for prefix in ("calibre", "e-magazines.top")
    for name in ("navbar", "feed_title", "feed_list")
}
_GENERATED_ARTICLES = {"calibre-nuked-tag-article", "e-magazines.top-nuked-tag-article"}
_ARTICLE_REFERENCE = re.compile(r"(?:\.{1,2}/)*(?:feed_\d+/)?article_\d+/[^/#]+\.x?html(?:#.*)?$")
_GENERATED_DATE = re.compile(
    r"\d{1,2}月 \d{1,2}, \d{4} \d{1,2}:\d{2} (?:上午|下午)(?:\s*\|\s*(.+))?"
)
_ARTICLE_END = re.compile(r"(?<=\S)\s*■$")
_DOWNLOAD_CREDIT = re.compile(
    r"this article was downloaded by (?:zlibrary|calibre|e-magazines\.top) from https?://",
    re.I,
)


@dataclass(frozen=True)
class _Block:
    kind: str
    text: str
    src: str = ""
    subtitle: bool = False


@dataclass(frozen=True)
class _Link:
    path: str
    fragment: str
    title: str
    section: str = ""


def _tag(element):
    return element.tag.rsplit("}", 1)[-1]


def _hidden(element):
    return (
        _tag(element) in _HIDDEN_TAGS
        or "hidden" in element.attrib
        or bool(_GENERATED_NAVIGATION.intersection(element.get("class", "").split()))
    )


def _plain(element):
    return " ".join(_plain_inner(element).split()) if element is not None else ""


def _plain_inner(element):
    if _hidden(element):
        return ""
    if _tag(element) == "br":
        return " "
    parts = [element.text or ""]
    for child in element:
        parts.extend((_plain_inner(child), child.tail or ""))
    text = "".join(parts)
    if _tag(element) == "a" and _ARTICLE_REFERENCE.fullmatch(element.get("href", "")):
        return re.sub(r"·(?=\s*$)", "", text)
    return text


def _resolve(document, href):
    try:
        url = urlsplit(href)
    except ValueError:
        return None
    if url.scheme or url.netloc:
        return None
    path = unquote(url.path)
    if path.startswith("/") or "\\" in path or "\x00" in path:
        return None
    path = posixpath.normpath(posixpath.join(posixpath.dirname(document), path)) if path else document
    if path in {"", ".", ".."} or path.startswith("../"):
        return None
    return path, unquote(url.fragment)


def _read_xml(book, name):
    info = book.getinfo(name)
    if info.file_size > _XML_LIMIT:
        raise ValueError("EPUB 内的文档过大。")
    data = book.read(info)
    try:
        return ET.fromstring(data)
    except ET.ParseError as error:
        if not str(error).startswith("undefined entity"):
            raise
        return ET.fromstring(re.sub(rb"&([a-zA-Z][a-zA-Z0-9]*;)", _named_entity, data))


def _named_entity(match):
    name = match[1].decode("ascii")
    if name in {"amp;", "lt;", "gt;", "apos;", "quot;"} or name not in html5:
        return match[0]
    return "".join(f"&#{ord(character)};" for character in html5[name]).encode("ascii")


def _navigation(book, manifest, spine):
    nav_path = next(
        (item[0] for item in manifest.values() if "nav" in item[2]),
        "",
    )
    points = []
    if nav_path:
        try:
            document = _read_xml(book, nav_path)
            toc = next(
                (e for e in document.iter() if _tag(e) == "nav"
                 and ("toc" in e.get(_EPUB_NS + "type", "").split() or e.get("role") == "doc-toc")),
                None,
            )
            if toc is not None:
                _html_navigation(toc, nav_path, "", points)
        except (ET.ParseError, KeyError):
            pass
    if points:
        return points

    ncx = manifest.get(spine.get("toc"))
    if ncx is None:
        ncx = next(
            (item for item in manifest.values() if item[1] == "application/x-dtbncx+xml"),
            None,
        )
    if ncx is not None:
        ncx_path = ncx[0]
        try:
            toc = _read_xml(book, ncx_path).find(".//{*}navMap")
            if toc is not None:
                _ncx_navigation(toc, ncx_path, "", points)
        except (ET.ParseError, KeyError):
            pass
    return points


def _html_navigation(parent, path, section, points):
    for listing in parent:
        if _tag(listing) not in {"ol", "ul"}:
            continue
        for entry in listing.findall("{*}li"):
            anchor = entry.find("{*}a")
            label = anchor if anchor is not None else entry.find("{*}span")
            title = _plain(label)
            link = _resolve(path, anchor.get("href", "")) if anchor is not None else None
            if title and link:
                points.append(_Link(*link, title, section))
            _html_navigation(entry, path, title or section, points)


def _ncx_navigation(parent, path, section, points):
    for entry in parent.findall("{*}navPoint"):
        title = _plain(entry.find("{*}navLabel/{*}text"))
        source = entry.find("{*}content")
        link = _resolve(path, source.get("src", "")) if source is not None else None
        if title and link:
            points.append(_Link(*link, title, section))
        _ncx_navigation(entry, path, title or section, points)


def _image_source(book, path, images):
    if path in images:
        return images[path]
    images[path] = ""
    try:
        info = book.getinfo(path)
        if info.file_size > _IMAGE_LIMIT:
            return ""
        data = book.read(info)
    except _ZIP_ENTRY_ERRORS:
        return ""
    if data.startswith(b"\xff\xd8\xff"):
        kind = "jpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        kind = "png"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        kind = "gif"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        kind = "webp"
    else:
        return ""
    images[path] = f"data:image/{kind};base64,{base64.b64encode(data).decode('ascii')}"
    return images[path]


def _images(book, path, element, images):
    for img in element.iter():
        if _tag(img) not in {"img", "image"}:
            continue
        href = img.get("src") or img.get("href") or img.get("{http://www.w3.org/1999/xlink}href", "")
        link = _resolve(path, href) if href else None
        if not link:
            continue
        source = _image_source(book, link[0], images)
        if source:
            yield _Block("image", img.get("alt", "").strip(), source)


def _cover_links(book, package_path, package, manifest):
    for path, _, properties in manifest.values():
        if "cover-image" in properties:
            yield path, "", False
    for meta in package.findall("{*}metadata/{*}meta"):
        if meta.get("name", "").casefold() == "cover":
            item = manifest.get(meta.get("content", "").strip())
            if item:
                yield item[0], "", False
    for reference in package.findall("{*}guide/{*}reference"):
        if "cover" in reference.get("type", "").split():
            link = _resolve(package_path, reference.get("href", ""))
            if link:
                yield *link, False
    for path, _, properties in manifest.values():
        if "nav" not in properties:
            continue
        try:
            document = _read_xml(book, path)
        except (ET.ParseError, ValueError, *_ZIP_ENTRY_ERRORS):
            continue
        for nav in document.iterfind(".//{*}nav"):
            if "landmarks" not in nav.get(_EPUB_NS + "type", "").split():
                continue
            for anchor in nav.iterfind(".//{*}a"):
                if "cover" in anchor.get(_EPUB_NS + "type", "").split():
                    link = _resolve(path, anchor.get("href", ""))
                    if link:
                        yield *link, False
    for identifier, (path, _, _) in manifest.items():
        stem = posixpath.splitext(posixpath.basename(path))[0]
        if _normalized(identifier) in _COVER_NAMES or _normalized(stem) in _COVER_NAMES:
            yield path, "", True


def _cover(book, package_path, package, manifest, images):
    media_types = {path: media_type for path, media_type, _ in manifest.values()}
    seen = set()
    for path, fragment, named in _cover_links(book, package_path, package, manifest):
        if (path, fragment) in seen:
            continue
        seen.add((path, fragment))
        if (
            media_types.get(path) not in _COVER_DOCUMENT_TYPES
            and posixpath.splitext(path)[1].casefold() not in _COVER_DOCUMENT_EXTENSIONS
        ):
            source = _image_source(book, path, images)
            if source:
                return {"src": source, "text": ""}
            continue
        try:
            document = _read_xml(book, path)
        except (ET.ParseError, ValueError, *_ZIP_ENTRY_ERRORS):
            continue
        if fragment:
            document = next(
                (node for node in document.iter() if fragment in (
                    node.get("id"), node.get("{http://www.w3.org/XML/1998/namespace}id"),
                )),
                None,
            )
            if document is None:
                continue
        if named:
            body = document.find(".//{*}body")
            if body is not None and _plain(body):
                continue
        choices = _images(book, path, document, images)
        image = next(choices, None)
        if image and (not named or next(choices, None) is None):
            return {"src": image.src, "text": image.text}
    return None


def _collect(book, path, node, blocks, positions, images, in_quote=False):
    tag = _tag(node)
    if _hidden(node):
        return
    for identifier in (node.get("id"), node.get("{http://www.w3.org/XML/1998/namespace}id")):
        if identifier:
            positions.setdefault((path, identifier), len(blocks))

    in_quote = in_quote or tag == "blockquote"
    has_block_children = tag in {"li", "blockquote"} and any(_tag(child) in _TEXT_TAGS for child in node)
    if tag in _TEXT_TAGS and not has_block_children:
        for child in node.iter():
            for identifier in (child.get("id"), child.get("name") if _tag(child) == "a" else None):
                if identifier:
                    positions.setdefault((path, identifier), len(blocks))
        text = _plain(node)
        if text:
            kind = "heading" if re.fullmatch(r"h[1-6]", tag) else "quote" if in_quote else "paragraph"
            roles = (node.get("class", "") + " " + node.get(_EPUB_NS + "type", "")).split()
            emphasis = len(node) == 1 and _tag(node[0]) in {"i", "em"} and _plain(node[0]) == text
            subtitle = emphasis or bool({"subtitle", "standfirst", "dek"}.intersection(roles))
            blocks.append(_Block(kind, text, subtitle=subtitle))
        blocks.extend(_images(book, path, node, images))
        return
    if tag in {"img", "svg", "image"}:
        blocks.extend(_images(book, path, node, images))
        return

    if _GENERATED_ARTICLES.intersection(node.get("class", "").split()):
        header_end = _collect_generated_header(book, path, node, blocks, positions, images)
    else:
        header_end = 0
    lead = " ".join((node.text or "").split())
    if lead:
        blocks.append(_Block("quote" if in_quote else "paragraph", lead))
    for child in node[header_end:]:
        _collect(book, path, child, blocks, positions, images, in_quote)
        tail = " ".join((child.tail or "").split())
        if tail:
            blocks.append(_Block("quote" if in_quote else "paragraph", tail))


def _collect_generated_header(book, path, node, blocks, positions, images):
    """Read the title and standfirst in a magazine article's generated header."""
    if len(node) < 3 or _tag(node[0]) != "div" or _tag(node[1]) != "h1":
        return 0
    date_index = 2
    date = _GENERATED_DATE.fullmatch(_plain(node[date_index]))
    if date is None and len(node) > 3:
        date_index = 3
        date = _GENERATED_DATE.fullmatch(_plain(node[date_index]))
    if date is None:
        return 0
    _collect(book, path, node[1], blocks, positions, images)
    if date_index == 3:
        subtitle = _plain(node[2])
        if subtitle and subtitle.casefold() != "none":
            blocks.append(_Block("paragraph", subtitle, subtitle=True))
    kicker = _plain(node[0])
    if kicker:
        blocks.append(_Block("kicker", kicker))
    if date[1]:
        blocks.append(_Block("paragraph", date[1]))
    return date_index + 1


def _normalized(text):
    return "".join(char for char in unicodedata.normalize("NFKC", text).casefold() if char.isalnum())


_DATE = re.compile(r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}(?:st|nd|rd|th)? \d{4}")


def _headline_span(blocks, title, pdf_layout):
    """Locate an EPUB title repeated at the start of its content."""
    target = _normalized(title)
    for start in range(min(len(blocks), 2 if pdf_layout else 1)):
        candidate = ""
        for end in range(start, min(len(blocks), start + (4 if pdf_layout else 1))):
            if blocks[end].kind == "image":
                break
            text = _DATE.sub("", blocks[end].text) if pdf_layout else blocks[end].text
            candidate += _normalized(text)
            if candidate == target:
                return start, end + 1
            if not target.startswith(candidate):
                break
    return None


def _pdf_blocks(blocks):
    """Restore paragraphs broken across columns in this converted issue."""
    result = []
    footer = False
    for block in blocks:
        if block.kind == "image":
            result.append(block)
            continue
        if _DOWNLOAD_CREDIT.match(block.text):
            footer = True
        if footer or _DATE.fullmatch(block.text):
            continue
        if (
            result and result[-1].kind == block.kind == "paragraph"
            and not result[-1].text.rstrip('”"’\')]').endswith((".", "?", "!", ":", "■", "▪"))
            and block.text[0].islower()
        ):
            previous = result[-1].text
            separator = "" if previous.endswith("-") else " "
            result[-1] = _Block("paragraph", previous + separator + block.text)
        else:
            result.append(block)
    return result


def _article(link, blocks, pdf_layout, economist_issue):
    section = link.section
    headline = _headline_span(blocks, link.title, pdf_layout)
    if headline:
        start, end = headline
        if pdf_layout and start and not section:
            section = blocks[0].text.partition(" | ")[0]
        blocks = blocks[end:]
    subtitle = ""
    if headline and blocks and blocks[0].subtitle:
        subtitle = blocks[0].text
        blocks = blocks[1:]
    if blocks and blocks[0].kind == "kicker" and _normalized(blocks[0].text) in {
        _normalized(section), _normalized(link.title),
    }:
        blocks = blocks[1:]
    if pdf_layout:
        blocks = _pdf_blocks(blocks)
    blocks = [block for block in blocks if block.kind == "image" or not _DOWNLOAD_CREDIT.match(block.text)]
    end_marker = None
    if economist_issue:
        end_marker = next(
            (index for index in range(len(blocks) - 1, -1, -1)
             if blocks[index].kind == "paragraph" and _ARTICLE_END.search(blocks[index].text)),
            None,
        )
    return section, {
        "id": f"{link.path}#{link.fragment}" if link.fragment else link.path,
        "title": link.title,
        "subtitle": subtitle,
        "blocks": [
            {"kind": block.kind, "text": block.text, "src": block.src}
            if block.src else {
                "kind": "heading" if block.kind == "kicker" else block.kind,
                "text": _ARTICLE_END.sub("", block.text) if index == end_marker else block.text,
            }
            for index, block in enumerate(blocks)
        ],
    }


def load_issue(path: str | Path) -> dict:
    """Return the issue's cover and its sections, articles, and safe display blocks."""
    source = Path(path)
    try:
        with ZipFile(source) as book:
            container = _read_xml(book, "META-INF/container.xml")
            rootfile = container.find(".//{*}rootfile")
            package_link = _resolve("", rootfile.get("full-path", "")) if rootfile is not None else None
            if package_link is None:
                raise ValueError("找不到 EPUB 的书目文件。")
            package_path = package_link[0]
            package = _read_xml(book, package_path)
            title = _plain(package.find("{*}metadata/{*}title")) or source.stem
            spine = package.find("{*}spine")
            if spine is None:
                raise ValueError("找不到 EPUB 的正文目录。")
            manifest = {}
            for item in package.findall("{*}manifest/{*}item"):
                location = _resolve(package_path, item.get("href", ""))
                if location and item.get("id"):
                    manifest[item.get("id")] = (
                        location[0], item.get("media-type", ""), item.get("properties", "").split(),
                    )
            positions = {}
            image_cache = {}
            blocks = []
            chapters = []
            for entry in spine.findall("{*}itemref"):
                item = manifest.get(entry.get("idref"))
                if not item or item[1] not in {"application/xhtml+xml", "text/html"}:
                    continue
                chapter_path = item[0]
                try:
                    document = _read_xml(book, chapter_path)
                except (ET.ParseError, KeyError):
                    continue
                body = document.find(".//{*}body")
                if body is None:
                    continue
                start = len(blocks)
                positions.setdefault((chapter_path, ""), start)
                _collect(book, chapter_path, body, blocks, positions, image_cache)
                chapter_title = _plain(document.find("{*}head/{*}title"))
                leading = next((block for block in blocks[start:] if block.kind != "image"), None)
                if leading and leading.kind == "heading":
                    chapter_title = leading.text
                chapters.append((start, _Link(
                    chapter_path, "", chapter_title or f"第 {len(chapters) + 1} 章",
                )))

            if not any(block.text and block.kind != "image" for block in blocks):
                raise ValueError("这本 EPUB 没有可翻译的文本。")

            navigation = {}
            for link in _navigation(book, manifest, spine):
                position = positions.get((link.path, link.fragment))
                if position is not None:
                    navigation[position] = link
            articles = sorted(navigation.items()) if navigation else chapters
            economist_issue = _normalized(title).startswith("theeconomist")
            pdf_layout = bool(navigation) and economist_issue and any(
                block.text.casefold().startswith("this article was downloaded by zlibrary from ")
                for block in blocks
            )
            sections = []
            group = "目录"
            for index, (start, link) in enumerate(articles):
                end = articles[index + 1][0] if index + 1 < len(articles) else len(blocks)
                section, article = _article(link, blocks[start:end], pdf_layout, economist_issue)
                if not article["blocks"] and not article["subtitle"]:
                    continue
                group = section or (group if pdf_layout else "目录")
                if not sections or sections[-1]["title"] != group:
                    sections.append({"title": group, "articles": []})
                sections[-1]["articles"].append(article)
            if not sections:
                raise ValueError("这本 EPUB 没有可显示的文章。")
            cover = _cover(book, package_path, package, manifest, image_cache)
            return {"title": title, "cover": cover, "sections": sections}
    except (BadZipFile, ET.ParseError, KeyError, NotImplementedError, OSError, RuntimeError) as error:
        raise ValueError("无法读取 EPUB 文件。") from error
