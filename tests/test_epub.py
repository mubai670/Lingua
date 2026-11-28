import base64
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from issue_reader.epub import load_issue


GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
HTML_NS = 'xmlns="http://www.w3.org/1999/xhtml"'


def item(identifier, path, media_type="image/gif", properties=""):
    attributes = f' properties="{properties}"' if properties else ""
    return f'<item id="{identifier}" href="{path}" media-type="{media_type}"{attributes}/>'


class EpubCoverTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def issue(self, name, *, manifest="", metadata="", guide="", files=None, cover_in_spine=False, epub2=False):
        path = self.folder / f"{name}.epub"
        first = '<itemref idref="jacket-page" linear="no"/>' if cover_in_spine else ""
        version = "2.0" if epub2 else "3.0"
        nav_item = (item("ncx", "toc.ncx", "application/x-dtbncx+xml") if epub2
                    else item("nav", "nav.xhtml", "application/xhtml+xml", "nav"))
        spine = '<spine toc="ncx">' if epub2 else "<spine>"
        with ZipFile(path, "w") as book:
            book.writestr("mimetype", "application/epub+zip")
            book.writestr("META-INF/container.xml", """
                <container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
                  <rootfiles><rootfile full-path="OPS/book.opf"/></rootfiles>
                </container>""")
            book.writestr("OPS/book.opf", f"""
                <package xmlns="http://www.idpf.org/2007/opf" version="{version}">
                  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
                    <dc:title>Sample journal</dc:title>{metadata}
                  </metadata>
                  <manifest>
                    {nav_item}
                    {item('a', 'first.xhtml', 'application/xhtml+xml')}
                    {item('b', 'second.xhtml', 'application/xhtml+xml')}
                    {item('illustration', 'cover-story.gif')}
                    {manifest}
                  </manifest>
                  {spine}{first}<itemref idref="a"/><itemref idref="b"/></spine>
                  {guide}
                </package>""")
            if epub2:
                book.writestr("OPS/toc.ncx", """
                    <ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>
                      <navPoint id="a"><navLabel><text>First article</text></navLabel><content src="first.xhtml"/></navPoint>
                      <navPoint id="b"><navLabel><text>Second article</text></navLabel><content src="second.xhtml"/></navPoint>
                    </navMap></ncx>""")
            else:
                book.writestr("OPS/nav.xhtml", f"""
                    <html {HTML_NS} xmlns:epub="http://www.idpf.org/2007/ops"><body>
                      <nav epub:type="toc"><ol>
                        <li><a href="first.xhtml">First article</a></li>
                        <li><a href="second.xhtml">Second article</a></li>
                      </ol></nav>
                    </body></html>""")
            book.writestr("OPS/first.xhtml", f"""
                <html {HTML_NS}><body><h1>First article</h1>
                  <p>An original paragraph.</p>
                  <img src="cover-story.gif" alt="Editorial illustration"/>
                </body></html>""")
            book.writestr("OPS/second.xhtml", f"""
                <html {HTML_NS}><body><h1>Second article</h1><p>More original text.</p></body></html>""")
            book.writestr("OPS/cover-story.gif", GIF)
            for entry, content in (files or {}).items():
                book.writestr(entry, content)
        return load_issue(path)

    def assert_cover(self, issue, original=GIF, alt=""):
        self.assertEqual(issue["cover"], {
            "src": f"data:image/gif;base64,{base64.b64encode(original).decode('ascii')}",
            "text": alt,
        })

    def test_epub3_cover_is_independent_of_the_article_tree(self):
        original = self.issue("without-cover")
        cover = self.issue(
            "epub3",
            manifest=(item("image-9", "art.gif", properties="cover-image")
                      + item("jacket-page", "front.xhtml", "application/xhtml+xml")),
            files={
                "OPS/art.gif": GIF,
                "OPS/front.xhtml": f'<html {HTML_NS}><body><img src="art.gif"/></body></html>',
            },
            cover_in_spine=True,
        )
        self.assert_cover(cover)
        self.assertIsNone(original["cover"])
        self.assertEqual(cover["sections"], original["sections"])
        articles = [entry for section in cover["sections"] for entry in section["articles"]]
        self.assertEqual([entry["id"] for entry in articles], ["OPS/first.xhtml", "OPS/second.xhtml"])
        self.assertEqual(articles[0]["blocks"][1]["text"], "Editorial illustration")

    def test_epub2_metadata_resolves_manifest_id_in_ncx_issue(self):
        issue = self.issue(
            "epub2",
            epub2=True,
            manifest=item("legacy-id", "001.gif"),
            metadata='<meta name="cover" content="legacy-id"/>',
            files={"OPS/001.gif": GIF},
        )
        self.assert_cover(issue)
        self.assertEqual([article["title"] for article in issue["sections"][0]["articles"]],
                         ["First article", "Second article"])

    def test_epub2_metadata_can_replace_bad_primary_image(self):
        issue = self.issue(
            "epub2-metadata",
            manifest=item("primary", "bad.gif", properties="cover-image") + item("legacy-id", "001.gif"),
            metadata='<meta name="cover" content="legacy-id"/>',
            files={"OPS/bad.gif": b"not an image", "OPS/001.gif": GIF},
        )
        self.assert_cover(issue)

    def test_guide_extracts_local_image_from_named_svg_wrapper_fragment(self):
        issue = self.issue(
            "guide-wrapper",
            guide='<guide><reference type="cover" href="text/opening.xhtml#jacket"/></guide>',
            files={
                "OPS/text/opening.xhtml": f"""
                    <html {HTML_NS}><body>
                      <img src="../cover-story.gif" alt="Ignore the earlier image"/>
                      <svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"
                           id="jacket"><image xlink:href="../001.gif" alt="Front cover"/></svg>
                    </body></html>""",
                "OPS/001.gif": GIF,
            },
        )
        self.assert_cover(issue, alt="Front cover")

    def test_remote_and_escaping_cover_paths_do_not_pick_article_images(self):
        issue = self.issue(
            "unsafe-cover",
            manifest=(item("remote", "https://invalid.example/cover.gif", properties="cover-image")
                      + item("escape", "../../outside.gif", properties="cover-image")),
            guide='<guide><reference type="cover" href="wrapper.svg"/></guide>',
            files={
                "../outside.gif": GIF,
                "OPS/wrapper.svg": """<svg xmlns="http://www.w3.org/2000/svg">
                    <image href="https://invalid.example/image.gif"/>
                    <image href="%2e%2e/%2e%2e/outside.gif"/>
                    </svg>""",
            },
        )
        self.assertIsNone(issue["cover"])
        self.assertEqual(issue["sections"][0]["articles"][0]["blocks"][0]["text"],
                         "An original paragraph.")
