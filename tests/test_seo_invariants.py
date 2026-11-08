"""SEO invariants of the committed static site (the index.html files on disk, not an in-memory build):
every indexable page has a canonical and an og:description, the language alternates (hreflang) point at real pages and
link back, and every sitemap <loc> (and its xhtml alternates) maps to a file in the repo.
test_seo_baseline.py checks the build in memory; this file checks what is actually committed.
Run: python3 -m unittest discover -s tests"""
import html
import re
import sys
import unittest
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import build_site  # noqa: E402

SITE = build_site.SITE
CODES = set(build_site.CODES)
SKIP_DIRS = {".git", "src", "scripts", "tests", "assets", "shared", "locales", "node_modules"}


def tag(page, pattern):
    m = re.search(pattern, page, re.S)
    return html.unescape(m.group(1)) if m else None


def canonical_of(page):
    return tag(page, r'<link rel="canonical" href="(.*?)">')


def indexable(page):
    return "noindex" not in (tag(page, r'<meta name="robots" content="(.*?)">') or "")


def alternates_of(page):
    return dict(re.findall(r'<link rel="alternate" hreflang="([^"]+)" href="([^"]+)">', page))


def url_to_file(url):
    """https://draft.ipe.rest/ko/about/ -> ROOT/ko/about/index.html (None if the URL is on another host)."""
    u = urlparse(url)
    if u.netloc != urlparse(SITE).netloc:
        return None
    path = u.path.lstrip("/")
    return ROOT / (path + "index.html" if path == "" or path.endswith("/") else path)


class SeoInvariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = {}
        for f in ROOT.rglob("*.html"):
            rel = f.relative_to(ROOT)
            if rel.parts[0] in SKIP_DIRS:
                continue
            cls.html[rel.as_posix()] = f.read_text(encoding="utf-8")
        cls.pages = {k: v for k, v in cls.html.items() if indexable(v)}
        cls.sitemap = (ROOT / "sitemap.xml").read_text(encoding="utf-8")
        cls.by_url = {canonical_of(v): k for k, v in cls.pages.items()}

    def test_there_are_committed_pages_in_every_language(self):
        self.assertGreater(len(self.pages), 100)
        for code in CODES:
            self.assertTrue([r for r in self.pages if r.startswith(code + "/")], code)

    def test_every_indexable_page_has_a_canonical_and_og_description(self):
        for rel, p in self.pages.items():
            self.assertTrue(canonical_of(p), "%s: no canonical" % rel)
            self.assertTrue(tag(p, r'<meta property="og:description" content="(.*?)">'), "%s: no og:description" % rel)

    def test_canonical_urls_are_unique_and_resolve_to_their_own_file(self):
        self.assertEqual(len(self.by_url), len(self.pages))
        for rel, p in self.pages.items():
            self.assertEqual(url_to_file(canonical_of(p)), ROOT / rel, rel)

    def test_every_indexable_page_has_hreflang_for_each_language(self):
        for rel, p in self.pages.items():
            self.assertEqual(set(alternates_of(p)), CODES | {"x-default"}, rel)

    def test_hreflang_targets_are_committed_indexable_pages(self):
        for rel, p in self.pages.items():
            for lang, url in alternates_of(p).items():
                self.assertIn(url, self.by_url, "%s -> hreflang %s %s" % (rel, lang, url))

    def test_hreflang_is_reciprocal(self):
        for rel, p in self.pages.items():
            mine = canonical_of(p)
            for lang, url in alternates_of(p).items():
                back = alternates_of(self.pages[self.by_url[url]]) if url in self.by_url else {}
                self.assertIn(mine, back.values(), "%s -> %s (%s) does not link back" % (rel, url, lang))

    def test_hreflang_cluster_is_the_same_set_from_every_member(self):
        for rel, p in self.pages.items():
            mine = alternates_of(p)
            for lang, url in mine.items():
                if url in self.by_url:
                    self.assertEqual(alternates_of(self.pages[self.by_url[url]]), mine, "%s vs %s" % (rel, url))

    def test_hreflang_matches_the_page_language(self):
        for rel, p in self.pages.items():
            lang = tag(p, r'<html lang="(.*?)"')
            self.assertEqual(alternates_of(p).get(lang), canonical_of(p), "%s: own hreflang %s" % (rel, lang))

    def test_every_sitemap_loc_is_a_committed_file(self):
        locs = re.findall(r"<loc>(.*?)</loc>", self.sitemap)
        self.assertGreater(len(locs), 100)
        for loc in locs:
            f = url_to_file(html.unescape(loc))
            self.assertTrue(f and f.is_file(), "sitemap <loc> without a file: %s" % loc)

    def test_every_sitemap_alternate_is_a_committed_file(self):
        for href in re.findall(r'<xhtml:link rel="alternate" hreflang="[^"]+" href="([^"]+)"', self.sitemap):
            f = url_to_file(html.unescape(href))
            self.assertTrue(f and f.is_file(), "sitemap alternate without a file: %s" % href)

    def test_every_indexable_committed_page_is_in_the_sitemap(self):
        locs = {html.unescape(x) for x in re.findall(r"<loc>(.*?)</loc>", self.sitemap)}
        self.assertEqual(locs, set(self.by_url))


if __name__ == "__main__":
    unittest.main()
